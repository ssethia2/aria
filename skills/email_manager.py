"""Email skill — the shared Gmail gateway for the whole project.

Owns OAuth/token handling (get_gmail_service), restricted scopes, the allowlist-enforced
send_email (see docs/adr/0003), and run_email_summary (fetch + LLM-classify + label junk).
Other skills import get_gmail_service from here rather than re-authenticating.
"""
import os
import re
import base64
import html
from email.message import EmailMessage
from google.cloud import storage
import google.auth.transport.requests
class ForceHTTP(google.auth.transport.requests.Request):
    def __call__(self, url, method="GET", body=None, headers=None, **kwargs):
        if url and "metadata.google.internal" in url:
            url = url.replace("https://", "http://")
        return super().__call__(url, method=method, body=body, headers=headers, **kwargs)
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from langchain_core.prompts import PromptTemplate
import json
# Security: Restricted scopes.
# gmail.modify allows reading, labeling, and moving, but NOT permanent deletion.
# gmail.send restricts sending securely.
# calendar.events + calendar.readonly (ADR 0006): event CRUD and calendar listing,
# but NOT calendar sharing/ACL changes or calendar deletion.
SCOPES = [
    'https://www.googleapis.com/auth/gmail.modify',
    'https://www.googleapis.com/auth/gmail.send',
    'https://www.googleapis.com/auth/calendar.events',
    'https://www.googleapis.com/auth/calendar.readonly',
]
# Guests connect their OWN Gmail READ-ONLY (ADR 0007) — strictly less power than the owner:
# read/triage only, never modify/send/delete. Tokens are per-tenant + encrypted (token_store).
GUEST_GMAIL_SCOPES = ['https://www.googleapis.com/auth/gmail.readonly']
# Cache for the allowlist so we don't query GCS every time
_cached_allowlist = None
def _load_local_allowlist():
    """The send allowlist for self-hosters: allow.json if present, else [USER_EMAIL]
    from .env (so a separate file isn't required). Returns None if neither exists."""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "allow.json")
    try:
        with open(path) as f:
            return json.load(f).get("allowed_emails", [])
    except Exception:
        pass
    user_email = os.getenv("USER_EMAIL")
    return [user_email] if user_email else None


def get_allowed_recipients():
    """Fetches the send allowlist: GCS bucket if configured, else local allow.json.

    On GCS failure, falls back to the local allow.json (laptop hosting — see ADR 0005);
    if that's also unavailable, fail-safes to an empty list so nothing sends.
    """
    global _cached_allowlist
    if _cached_allowlist is not None:
        return _cached_allowlist

    bucket_name = os.getenv("ALLOWLIST_BUCKET_NAME")
    if not bucket_name:
        local = _load_local_allowlist()
        if local is not None:
            print("🔒 Using local allow.json send allowlist.")
            _cached_allowlist = local
            return _cached_allowlist
        print("⚠️ No ALLOWLIST_BUCKET_NAME and no allow.json — failing safe to empty allowlist.")
        return []

    try:
        import google.auth
        credentials, project_id = google.auth.default()
        
        auth_request = ForceHTTP()
        credentials.refresh(auth_request)
        
        print(f"🔒 Fetching secure allowlist from GCS bucket: {bucket_name} (Project: {project_id})...")
        client = storage.Client(credentials=credentials, project=project_id)
        bucket = client.bucket(bucket_name)
        blob = bucket.blob("allowlist.json")
        
        content = blob.download_as_text()
        data = json.loads(content)
        _cached_allowlist = data.get("allowed_emails", [])
        return _cached_allowlist
    except Exception as e:
        print(f"❌ Failed to fetch allowlist from GCS: {e}")
        local = _load_local_allowlist()
        if local is not None:
            print("🔒 Falling back to local allow.json send allowlist (ADR 0005).")
            _cached_allowlist = local
            return _cached_allowlist
        # Fail safe to an empty list so no emails can be sent if security checks fail
        return []
def _guest_gmail_service():
    """Build a READ-ONLY Gmail client for the current guest from their own stored, encrypted
    token (ADR 0007). Returns None when this guest hasn't connected — fail-closed, never
    falls back to the owner's token.json."""
    import token_store
    from tenant import get_current_user
    data = token_store.load(get_current_user())
    if not data:
        return None
    try:
        creds = Credentials.from_authorized_user_info(data, GUEST_GMAIL_SCOPES)
        if creds.expired and creds.refresh_token:
            import google.auth.transport.requests
            creds.refresh(google.auth.transport.requests.Request())
            token_store.save(get_current_user(), json.loads(creds.to_json()))
        return build('gmail', 'v1', credentials=creds)
    except Exception as e:
        print(f"Guest Gmail init failed: {e}")
        return None


def get_gmail_service():
    """Gmail client for the CURRENT principal. Owner → token.json (full scopes, ADR 0003);
    guest → their own read-only connected token (ADR 0007), or None if not connected."""
    from tenant import is_guest
    if is_guest():
        return _guest_gmail_service()
    creds = None
    # The file token.json stores the user's access and refresh tokens
    token_path = os.path.join(os.path.dirname(__file__), '..', 'token.json')
    creds_path = os.path.join(os.path.dirname(__file__), '..', 'credentials.json')
    if os.path.exists(token_path):
        try:
            creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        except (ValueError, json.JSONDecodeError) as e:
            # Empty/corrupt token.json (e.g. an interrupted write) — treat as "no creds"
            # and fall through to re-auth, rather than crashing with a cryptic JSON error.
            print(f"⚠️ token.json unreadable ({e}); re-authenticating.")
            creds = None

    # If there are no (valid) credentials available, refresh — but NEVER launch interactive
    # browser OAuth from here. This runs under launchd/cron and the engine; a blocking
    # run_local_server() would hang the morning briefing forever waiting for a click (it did).
    # Interactive bootstrap is auth_google.py's job; allow it here only behind an explicit flag.
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            import google.auth.transport.requests
            try:
                creds.refresh(google.auth.transport.requests.Request())
            except Exception as e:
                print(f"⚠️ Gmail token refresh failed ({e}). Re-auth: python3 auth_google.py")
                return None
        elif os.getenv("ARIA_ALLOW_INTERACTIVE_AUTH") == "1":
            flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
            creds = flow.run_local_server(port=0)
        else:
            print("⚠️ No usable Gmail credentials and interactive auth is disabled "
                  "(headless). Re-auth: python3 auth_google.py")
            return None
        # Persist the refreshed/new token atomically (never leaves an empty token.json).
        import token_store
        token_store.atomic_write_text(token_path, creds.to_json())
    try:
        service = build('gmail', 'v1', credentials=creds)
        return service
    except HttpError as error:
        print(f'An error occurred initializing Gmail: {error}')
        return None
def fetch_recent_emails(service, max_results=10):
    """Fetch the latest emails from INBOX (via IMAP if app-password mode, else Gmail API)."""
    import email_backend
    if email_backend.using_app_password():
        print(f"Fetching last {max_results} emails via IMAP...")
        return email_backend.imap_fetch_recent(max_results)
    print(f"Fetching last {max_results} emails from INBOX...")
    try:
        results = service.users().messages().list(userId='me', labelIds=['INBOX'], maxResults=max_results).execute()
        messages = results.get('messages', [])
        if not messages:
            print('No new messages.')
            return []
        
        email_data = []
        for message in messages:
            msg = service.users().messages().get(userId='me', id=message['id']).execute()
            
            # Extract basic info
            headers = msg['payload'].get('headers', [])
            subject = next((header['value'] for header in headers if header['name'] == 'Subject'), 'No Subject')
            sender = next((header['value'] for header in headers if header['name'] == 'From'), 'Unknown Sender')
            snippet = msg.get('snippet', '')

            email_data.append({
                'id': message['id'],
                'subject': subject,
                'sender': sender,
                'snippet': snippet,
                'list_unsubscribe': next(
                    (h['value'] for h in headers if h['name'].lower() == 'list-unsubscribe'), ''),
                'thread_id': msg.get('threadId'),
            })
            
        return email_data
    except HttpError as error:
        print(f'An error occurred fetching emails: {error}')
        return []
def get_or_create_label(service, label_name="To Be Deleted"):
    """Gets the ID of a label, or creates it if it doesn't exist."""
    results = service.users().labels().list(userId='me').execute()
    labels = results.get('labels', [])
    for label in labels:
        if label['name'] == label_name:
            return label['id']
            
    # Create it
    label_object = {
        'messageListVisibility': 'show',
        'name': label_name,
        'labelListVisibility': 'labelShow'
    }
    created_label = service.users().labels().create(userId='me', body=label_object).execute()
    return created_label['id']
def apply_label_to_email(service, email_id, label_id):
    """Applies a label to an email (and theoretically removes INBOX to archive)."""
    body = {
        'addLabelIds': [label_id],
        'removeLabelIds': ['INBOX']
    }
    service.users().messages().modify(userId='me', id=email_id, body=body).execute()
import sys
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import outside
from memory import load_profile, update_profile
from langchain_core.tools import tool
@tool
def update_memory(key: str, value: str) -> str:
    """Use this tool to save a new preference or fact about the user.
    For example, if the user mentions they hate newsletters, save key='hates_newsletters', value='true'.
    """
    update_profile(key, value)
    from tenant import is_guest
    if key.strip().lower() == 'location' and not is_guest():
        import clock
        zone = clock.follow(value)
        if zone and clock.hosted():
            from datetime import datetime
            return (f"Memory successfully updated. Their clock now keeps {zone}: "
                    f"it is {datetime.now().strftime('%-I:%M %p')} there.")
    return "Memory successfully updated."
def send_email(service, to_email, subject, body_text):
    """Sends an email using the Gmail API, strictly enforcing the allowlist."""
    allowed_recipients = get_allowed_recipients()
    
    if to_email not in allowed_recipients:
        print(f"❌ SECURITY BLOCK: Cannot send email to {to_email}. Not in GCS allowlist.")
        return None

    import email_backend
    if email_backend.using_app_password():
        print(f"Sending email to {to_email} via SMTP...")
        try:
            email_backend.smtp_send(to_email, subject, body_text)
            print("✅ Email sent (SMTP).")
            return {'id': 'smtp-sent'}
        except Exception as e:
            print(f"❌ SMTP send failed: {e}")
            return None

    print(f"Sending email to {to_email}...")
    message = EmailMessage()
    message.set_content(body_text)
    message['To'] = to_email
    message['From'] = 'me'
    message['Subject'] = subject
    # base64url encode the message bytes
    encoded_message = base64.urlsafe_b64encode(message.as_bytes()).decode()
    create_message = {'raw': encoded_message}
    try:
        sent_message = service.users().messages().send(userId="me", body=create_message).execute()
        print(f"✅ Email sent successfully! (Message ID: {sent_message['id']})")
        return sent_message
    except HttpError as error:
        print(f"❌ An error occurred sending the email: {error}")
        return None
@tool
def draft_email_reply(search_query: str, body: str) -> str:
    """Write a reply to an email as a DRAFT in the user's Gmail — nothing is sent;
    the user reviews and hits send themselves. Use when the user asks you to draft/answer/respond
    to an email (often one you flagged as a reply owed).

    Args:
        search_query: Gmail search to find the email being replied to
            (e.g. 'from:theo trip plans', 'subject:"apartment listings"').
        body: The reply text, written in the user's voice — concise, no signature.
    """
    import email_backend
    if email_backend.using_app_password():
        # IMAP mode: search the inbox loosely and draft against the best match.
        matches = [e for e in email_backend.imap_fetch_recent(30)
                   if any(t.lower() in (e['subject'] + e['sender']).lower()
                          for t in search_query.split())]
        if not matches:
            return f"Couldn't find an email matching {search_query!r}."
        m = matches[0]
        subj = m['subject'] if m['subject'].lower().startswith('re:') else f"Re: {m['subject']}"
        ok = email_backend.imap_create_draft(m['sender'], subj, body,
                                             in_reply_to=m.get('message_id'))
        return (f"Draft reply to {m['sender']} saved to your Drafts folder for review."
                if ok else "Couldn't save the draft to your Drafts folder.")

    service = get_gmail_service()
    if not service:
        return "Gmail isn't available right now."

    found = _search(service, 'messages', search_query, 1)
    if not found:
        return f"Couldn't find an email matching {search_query!r}."

    msg = service.users().messages().get(
        userId='me', id=found[0]['id'], format='metadata',
        metadataHeaders=['From', 'Subject', 'Message-ID']).execute()
    headers = {h['name']: h['value'] for h in msg['payload'].get('headers', [])}
    sender = headers.get('From', '')
    subject = headers.get('Subject', '')
    message_id = headers.get('Message-ID', '')

    reply = EmailMessage()
    reply.set_content(body)
    reply['To'] = sender
    reply['Subject'] = subject if subject.lower().startswith('re:') else f"Re: {subject}"
    if message_id:  # keeps Gmail threading the reply correctly
        reply['In-Reply-To'] = message_id
        reply['References'] = message_id

    raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()
    service.users().drafts().create(
        userId='me',
        body={'message': {'raw': raw, 'threadId': msg.get('threadId')}}).execute()
    return (f"Draft reply to {sender} created — it's sitting in Gmail Drafts "
            f"for review. Nothing was sent.")


def _gather_bodies(payload, plains, htmls):
    """Recurse a Gmail message payload, collecting decoded text/plain and text/html parts."""
    data = payload.get('body', {}).get('data')
    if data:
        try:
            text = base64.urlsafe_b64decode(data.encode()).decode('utf-8', errors='replace')
        except Exception:
            text = ''
        mime = payload.get('mimeType', '')
        if mime == 'text/plain':
            plains.append(text)
        elif mime == 'text/html':
            htmls.append(text)
    for part in payload.get('parts', []) or []:
        _gather_bodies(part, plains, htmls)


_INVISIBLE = re.compile(r'[\u200b-\u200f\u00ad\u034f\u2060\ufeff]')


def _readable(text: str) -> str:
    """Entities decoded, invisible preheader padding dropped, one line per line."""
    text = _INVISIBLE.sub('', html.unescape(text)).replace('\u00a0', ' ')
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


_STRUCK = re.compile(r'text-decoration[\w-]*\s*:[^;]*line-through', re.IGNORECASE)


def _html_text(raw: str) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw, "lxml")
    for tag in soup(["style", "script", "head", "title", "noscript"]):
        tag.decompose()
    # An airline's retiming gave "11:55 10:00" with the old time struck through; as bare text
    # the two read the wrong way round.
    for tag in soup.find_all(lambda t: t.name in ("s", "strike", "del")
                             or _STRUCK.search(t.get("style") or "")):
        old = " ".join(tag.get_text(" ").split())
        if old and tag.parent is not None:
            tag.replace_with(f"\n[crossed out: {old}]\n")
    return _readable(soup.get_text("\n"))


def _body_text(payload) -> str:
    """Readable body of a Gmail message: text/plain unless it's a stub of the HTML.

    Booking mail is the hard case. A travel site sent HTML only, and stripping tags kept
    its CSS, so the flight never showed; an airline's plain part was &zwnj;&nbsp; padding."""
    plains, htmls = [], []
    _gather_bodies(payload, plains, htmls)
    plain = _readable("\n".join(plains))
    rich = _html_text("\n".join(htmls)) if htmls else ""
    return plain if len(plain) * 2 >= len(rich) else rich


# Aria's own morning email (main.py) quotes every open commitment, so searching for any of
# them found her briefing first. Searches skip it unless it's the only match.
_OWN_BRIEFING = '-subject:"Daily Assistant Summary"'
_THREADS_SHOWN = 5


def _search(service, kind, query, n):
    """Up to `n` Gmail `messages` or `threads` matching `query`, newest first, leaving out
    Aria's own briefings unless nothing else matches."""
    api = getattr(service.users(), kind)()
    for q in (f'({query}) {_OWN_BRIEFING}', query):
        found = api.list(userId='me', q=q, maxResults=n).execute().get(kind, [])
        if found:
            return found
    return []


@tool
def read_email_thread(search_query: str) -> str:
    """Search the user's Gmail and read what comes back: the top matching threads (newest
    first, each with sender, subject, date and a snippet), then the newest one in full.
    Use it for "what's the X email about?" / "what did Theo say?", and to CHECK whether
    something happened (a test taken, an application moving forward, a payment going
    through) — the proof is often a different sender further down the list, like a test
    platform's "thanks for taking" email or an interview invite. To read another match in
    full, search again with its subject. READ-ONLY: nothing is sent, drafted, labeled, or
    deleted. Prefer this (not `read_and_summarize_emails`) for specific emails, and never
    claim you can't access email — search for it.

    Args:
        search_query: a Gmail search, in the user's words
            (e.g. 'launch plan', 'from:theo trip', 'subject:"apartment listings"').
    """
    import email_backend
    if email_backend.using_app_password():
        terms = [t.lower() for t in search_query.split()]
        matches = [e for e in email_backend.imap_fetch_recent(40)
                   if any(t in (e.get('subject', '') + e.get('sender', '') +
                                e.get('snippet', '')).lower() for t in terms)]
        matches = [e for e in matches
                   if 'Daily Assistant Summary' not in e.get('subject', '')] or matches
        if not matches:
            return f"I searched your inbox for {search_query!r} but found nothing matching."
        return outside.mark("\n\n".join(
            f"From: {m.get('sender', '?')}\nSubject: {m.get('subject', '?')}\n\n"
            f"{m.get('snippet', '')}" for m in matches[:_THREADS_SHOWN]))

    service = get_gmail_service()
    if not service:
        return "Gmail isn't available right now."

    threads = _search(service, 'threads', search_query, _THREADS_SHOWN)
    if not threads:
        return f"I searched your Gmail for {search_query!r} but found no matching email."

    def headers(msg):
        return {h['name']: h['value'] for h in msg['payload'].get('headers', [])}

    listing, newest = [], []
    for i, t in enumerate(threads):
        fmt = {'format': 'full'} if i == 0 else {
            'format': 'metadata', 'metadataHeaders': ['From', 'Subject', 'Date']}
        msgs = service.users().threads().get(
            userId='me', id=t['id'], **fmt).execute().get('messages', [])
        if not msgs:
            continue
        if i == 0:
            newest = msgs
        h = headers(msgs[-1])
        count = f"{len(msgs)} message{'s' if len(msgs) != 1 else ''}"
        listing.append(f"{len(listing) + 1}. {h.get('Date', '?')} — {h.get('From', '?')} — "
                       f"{h.get('Subject', '?')} ({count})\n"
                       f"   {html.unescape(re.sub(r'</?b>', '', t.get('snippet', '')))}")

    parts = []
    recent = newest[-5:]                            # last few messages in the thread
    for j, msg in enumerate(recent):
        h = headers(msg)
        # The newest gets room: a booking's flights sit below the greeting and the hotel.
        text = _body_text(msg['payload'])[:6000 if j == len(recent) - 1 else 1500]
        parts.append(f"From: {h.get('From', '?')}\n"
                     f"Subject: {h.get('Subject', '?')}\n"
                     f"Date: {h.get('Date', '?')}\n\n{text}")
    return outside.mark(
        f"Matching threads for {search_query!r}, newest first:\n" + "\n".join(listing)
        + "\n\nThread 1 in full, most recent messages first:\n\n"
        + "\n\n--- earlier ---\n\n".join(reversed(parts)))


def user_has_replied(subject, since=None):
    """Gmail-API only: did the user SEND mail on this subject's thread AFTER `since`?
    `since` is a 'YYYY-MM-DD HH:MM:SS' (or 'YYYY-MM-DD') string — converted to an epoch
    for second-precision, so a reply to an EARLIER message doesn't falsely resolve a
    still-unanswered LATER message on the same thread. False on IMAP / no Gmail."""
    import email_backend
    if email_backend.using_app_password():
        return False
    service = get_gmail_service()
    if not service:
        return False
    core = subject.split(': ', 1)[-1].strip()
    if not core:
        return False
    query = f'in:sent subject:"{core}"'
    if since:
        from datetime import datetime as _dt
        dt = None
        try:
            dt = _dt.strptime(since.strip(), '%Y-%m-%d %H:%M:%S')
        except ValueError:
            try:
                dt = _dt.strptime(since.strip()[:10], '%Y-%m-%d')
            except ValueError:
                dt = None
        if dt:
            query += f' after:{int(dt.timestamp())}'
    try:
        res = service.users().messages().list(userId='me', q=query, maxResults=1).execute()
        return bool(res.get('messages'))
    except Exception as e:
        print(f"user_has_replied check failed: {e}")
        return False


def run_email_summary():
    """Fetches and triages recent emails (Gmail API, or IMAP in app-password mode)."""
    print("Running Pilot Skill: Email Summary...")
    import email_backend
    app_pw = email_backend.using_app_password()
    service = get_gmail_service()
    if not service and not app_pw:
        print("Failed to start Gmail service. Check credentials.json.")
        return None, None

    emails = fetch_recent_emails(service)
    if not emails:
        return [], []
    # Same deterministic pre-filter as the engine digest: don't pay the LLM to
    # re-classify bulk mail (newsletters/marketing) — it's deterministically "cleaned up".
    from email_filter import is_bulk
    bulk = [e for e in emails if is_bulk(e)]
    emails = [e for e in emails if not is_bulk(e)]
    if bulk:
        print(f"Pre-filtered {len(bulk)} bulk email(s) before LLM triage.")
    if not emails:
        return [], []
    # Get the LLM from our unified router
    print("Initializing LLM Router...")
    from llm_router import get_llm, reply_text
    try:
        llm = get_llm(temperature=0, tier="daily")
    except Exception as e:
        print(f"Failed to intialize LLM. Error: {e}")
        return [], []
        
    # Load User Profile (Memory Layer 1)
    profile_data = load_profile()
    profile_text = json.dumps(profile_data, indent=2) if profile_data else "No specific personal context available."
    # The same picture the engine's screener gets: each email with its thread so far and
    # what she remembers about it, plus their calendar, commitments and standing rules. The
    # briefing used to judge from sender, subject and snippet alone.
    import situation
    from instructions import render_for_prompt
    judged = [dict(e) for e in emails]
    situation.enrich_mail(judged, None if app_pw else service)
    for e in emails:
        e.pop('thread_id', None)
    motion = situation.in_motion()
    prompt = PromptTemplate(
        input_variables=["email_data", "profile_data", "rules", "guide", "calendar",
                         "commitments", "matters"],
        template='''You are the user's personal assistant, writing the email part of their morning
        briefing. For each email, decide if it is "IMPORTANT", "NEWS", or "JUNK/PROMOTION".

        What you know about them:
        {profile_data}

        Their standing rules (follow them; they override your defaults):
        {rules}

        {guide}

        Their calendar, next 30 days:
        {calendar}

        Their open commitments:
        {commitments}

        {matters}

        Emails:
        {email_data}

        Write each summary for them, saying where the matter stands, not just what the
        email says: connect it to the thread, their calendar, their commitments and what you
        remember ("Kim confirmed Thursday 2 PM; it's already on your calendar, nothing to
        do"). Never state a detail that isn't in front of you.

        Return ONLY a raw JSON array of objects with the following keys:
        - "id": the email id
        - "category": the category you chose
        - "summary": a 1-2 sentence summary (if important/news. If junk, leave blank)
        - "action": "KEEP" or "DELETE"

        Do not output markdown code blocks. Just the raw JSON array.
        '''
    )
    chain = prompt | llm

    response = chain.invoke({
        "email_data": json.dumps(judged, indent=2),
        "profile_data": profile_text,
        "rules": render_for_prompt() or "(none)",
        "guide": situation.MAIL_GUIDE,
        **motion,
    })

    try:
        # Clean potential markdown from output
        cleaned_response = reply_text(response).strip().strip('```json').strip('```')
        classifications = json.loads(cleaned_response)

        # Auto-labelling needs the Gmail API; in IMAP/app-password mode we triage
        # and report but don't move messages (no label step).
        label_id = get_or_create_label(service, "To Be Deleted") if service else None

        print("\n--- Daily Email Summary ---\n")

        for item in classifications:
            email_info = next((e for e in emails if e['id'] == item['id']), None)
            if not email_info: continue

            if item['action'] == 'DELETE':
                print(f"[TRASHING] {email_info['subject']}")
                if label_id:
                    apply_label_to_email(service, item['id'], label_id)
            else:
                print(f"[{item['category']}] {email_info['sender']}")
                print(f"Subject: {email_info['subject']}")
                print(f"Summary: {item['summary']}\n")
                
        return classifications, emails
                
    except json.JSONDecodeError:
        print("Failed to parse LLM response. Raw output:")
        print(reply_text(response))
        return [], []

