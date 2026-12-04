"""Google Calendar connector — Aria's first external-app connector.

The owner's standing instruction (2026-06-11): every personal event goes on BOTH
calendars — their personal one ('primary', where their default notifications live)
and, once one is configured, the calendar they share with a partner (so they see it), color-coded
YELLOW (Google colorId 5, "Banana") on the shared one. Their work calendar is
deliberately NOT connected.

That rule is enforced IN CODE (create_calendar_event always dual-writes), not
left to prompt memory — deterministic behaviors belong in tools, not vibes.

Auth: reuses the primary Google token (token.json); requires the calendar
scopes added 2026-06 (ADR 0006) — delete token.json and re-auth once after
pulling this change. The shared calendar's id lives in calendar_config.json
(gitignored), set conversationally: list_my_calendars -> configure_shared_calendar.
"""
import json
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from langchain_core.tools import tool

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, 'calendar_config.json')
YELLOW = '5'  # Google Calendar colorId "Banana"


def _load_config() -> dict:
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_config(cfg: dict):
    with open(CONFIG_PATH, 'w') as f:
        json.dump(cfg, f, indent=2)


def get_calendar_service():
    """Calendar API client on the primary Google token (same file as Gmail's)."""
    token_path = os.path.join(BASE_DIR, 'token.json')
    if not os.path.exists(token_path):
        return None
    try:
        creds = Credentials.from_authorized_user_file(token_path)
        if creds.expired and creds.refresh_token:
            import google.auth.transport.requests
            creds.refresh(google.auth.transport.requests.Request())
            # Persist the refreshed token (atomically) so we don't re-refresh every call.
            import token_store
            token_store.atomic_write_text(token_path, creds.to_json())
        return build('calendar', 'v3', credentials=creds)
    except Exception as e:
        print(f"Failed to build Calendar service: {e}")
        return None


def _start_at(start: dict) -> datetime:
    """When an event starts, as an aware moment (an all-day one at their local midnight)."""
    if 'dateTime' in start:
        return datetime.fromisoformat(start['dateTime'])
    return datetime.fromisoformat(start.get('date') or '1970-01-01').astimezone()


def _start_key(start: dict) -> str:
    """An event's start as a value every copy of it shares. Google writes a timed start in
    the time zone of the calendar it was read from, so with one calendar set to Tokyo and
    the other to New York, the two copies of one event read 18:00+09:00 and 04:00-05:00.
    Compare the moment, never the text: the text made every copy look like a different
    event."""
    if 'dateTime' in start:
        return _start_at(start).astimezone(timezone.utc).isoformat()
    return start.get('date', '')


def _event_body(title, date_iso, start_time=None, end_time=None, description=None,
                location=None):
    """Build the event payload; timed events carry the machine's local timezone."""
    body = {'summary': title}
    if description:
        body['description'] = description
    if location:
        body['location'] = location
    if start_time:
        start_dt = datetime.fromisoformat(f"{date_iso}T{start_time}:00")
        if end_time:
            end_dt = datetime.fromisoformat(f"{date_iso}T{end_time}:00")
        else:
            end_dt = start_dt + timedelta(hours=1)
        body['start'] = {'dateTime': start_dt.astimezone().isoformat()}
        body['end'] = {'dateTime': end_dt.astimezone().isoformat()}
    else:  # all-day
        next_day = (datetime.fromisoformat(date_iso) + timedelta(days=1)).strftime('%Y-%m-%d')
        body['start'] = {'date': date_iso}
        body['end'] = {'date': next_day}
    return body


def _gcal_link(title, date_iso, start_time=None, end_time=None, description=None,
               location=None) -> str:
    """A Google Calendar 'add event' template URL the user taps to add the event to
    THEIR OWN calendar — no OAuth, no token, lands in whatever account they're signed
    into. Used for guests (Path A): Aria never touches their calendar credentials.
    Naive times are interpreted in the user's own Google Calendar timezone."""
    if start_time:
        start_dt = datetime.fromisoformat(f"{date_iso}T{start_time}:00")
        end_dt = (datetime.fromisoformat(f"{date_iso}T{end_time}:00") if end_time
                  else start_dt + timedelta(hours=1))
        dates = f"{start_dt.strftime('%Y%m%dT%H%M%S')}/{end_dt.strftime('%Y%m%dT%H%M%S')}"
    else:  # all-day: end date is exclusive (next day)
        end = (datetime.fromisoformat(date_iso) + timedelta(days=1)).strftime('%Y%m%d')
        dates = f"{date_iso.replace('-', '')}/{end}"
    params = {'action': 'TEMPLATE', 'text': title, 'dates': dates}
    if description:
        params['details'] = description
    if location:
        params['location'] = location
    return "https://calendar.google.com/calendar/render?" + urlencode(params)


# --- Agent tools ---

@tool
def add_to_calendar(title: str, date_iso: str, start_time: str = None,
                    end_time: str = None, description: str = None,
                    location: str = None) -> str:
    """Give the user a tap-to-add Google Calendar link for an event. Use this when they
    want something on their calendar (appointment, dinner, flight, meeting) — reminders
    and promises belong in add_commitment instead. The link adds the event to THEIR own
    calendar when they tap it; share the link back to them.

    Args:
        title: Event title (e.g. "Dinner with Lena").
        date_iso: Event date YYYY-MM-DD (compute from words like "Saturday").
        start_time: HH:MM 24h. Omit for an all-day event.
        end_time: HH:MM 24h. Defaults to one hour after start.
        description: Optional details.
        location: Optional location.
    """
    try:
        datetime.strptime(date_iso, '%Y-%m-%d')
        if start_time:
            datetime.strptime(start_time, '%H:%M')
        if end_time:
            datetime.strptime(end_time, '%H:%M')
    except ValueError as e:
        return f"Error: bad date/time format ({e}). Use YYYY-MM-DD and HH:MM."
    link = _gcal_link(title, date_iso, start_time, end_time, description, location)
    when = date_iso + (f" {start_time}" + (f"–{end_time}" if end_time else "")
                       if start_time else " (all day)")
    return f"Here's a link to add '{title}' ({when}) to your calendar — tap it:\n{link}"


@tool
def list_my_calendars() -> str:
    """List the user's Google calendars with their ids. Use during setup to find the
    calendar they share with someone (a partner, family), then save it with
    configure_shared_calendar."""
    service = get_calendar_service()
    if not service:
        return "Calendar isn't connected yet — the Google token needs the calendar scopes (re-auth required)."
    items = service.calendarList().list().execute().get('items', [])
    lines = [f"- {c.get('summary', '?')}  (id: {c['id']}, access: {c.get('accessRole', '?')})"
             for c in items]
    return "Your calendars:\n" + "\n".join(lines)


@tool
def configure_shared_calendar(calendar_id: str, label: str = "shared") -> str:
    """Save which calendar is the one the user shares with someone (a partner, family). From then on,
    create_calendar_event mirrors every event there (color-coded yellow)."""
    cfg = _load_config()
    cfg['shared_calendar_id'] = calendar_id
    cfg['shared_calendar_label'] = label
    _save_config(cfg)
    return f"Saved — events will now be mirrored to '{label}' ({calendar_id}) in yellow."


def _today():
    return datetime.now().date()


def _past_date_refusal(date_iso: str, verb: str):
    """None if date_iso is today or later; otherwise a message telling the agent to recompute.
    (Caught live: on a Friday, "monday" became the Monday already gone.)"""
    day = datetime.strptime(date_iso, '%Y-%m-%d').date()
    today = _today()
    if day >= today:
        return None
    return (f"Not {verb}: {day:%A %Y-%m-%d} is in the past — today is {today:%A %Y-%m-%d}. "
            f"Recompute the date (a bare weekday means the next one that hasn't passed), or "
            f"pass allow_past=true only if the user explicitly wants a past date.")


@tool
def create_calendar_event(title: str, date_iso: str, start_time: str = None,
                          end_time: str = None, description: str = None,
                          location: str = None,
                          calendars: str = 'both', allow_past: bool = False) -> str:
    """Create an event on the user's calendar(s). Use this for appointments/events
    with a date — commitments/promises belong in add_commitment instead.

    Args:
        title: Event title (e.g. "Dinner with Lena").
        date_iso: Event date YYYY-MM-DD (compute from words like "Saturday").
        start_time: HH:MM 24h. Omit for an all-day event.
        end_time: HH:MM 24h. Defaults to one hour after start.
        description: Optional details.
        location: Where it is (a place name or address), when the user says.
        calendars: 'both' (DEFAULT — follow the user's standing instruction: personal
            + shared-in-yellow), 'personal_only', or 'shared_only'. Deviate from
            'both' ONLY when the user explicitly asks (e.g. "just my personal").
        allow_past: True only when the user explicitly wants an event on a past date.
    """
    if calendars not in ('both', 'personal_only', 'shared_only'):
        return f"Error: calendars must be 'both', 'personal_only', or 'shared_only', got {calendars!r}."
    try:
        datetime.strptime(date_iso, '%Y-%m-%d')
        if start_time:
            datetime.strptime(start_time, '%H:%M')
        if end_time:
            datetime.strptime(end_time, '%H:%M')
    except ValueError as e:
        return f"Error: bad date/time format ({e}). Use YYYY-MM-DD and HH:MM."
    if not allow_past:
        refusal = _past_date_refusal(date_iso, "created")
        if refusal:
            return refusal

    service = get_calendar_service()
    if not service:
        return "Calendar isn't connected yet — the Google token needs the calendar scopes (re-auth required)."

    body = _event_body(title, date_iso, start_time, end_time, description, location)
    cfg = _load_config()
    shared_id = cfg.get('shared_calendar_id')
    created, notes = [], []

    try:
        if calendars in ('both', 'personal_only'):
            service.events().insert(calendarId='primary', body=body).execute()
            created.append("personal")

        if calendars in ('both', 'shared_only') and shared_id:
            shared_body = dict(body, colorId=YELLOW)
            service.events().insert(calendarId=shared_id, body=shared_body).execute()
            created.append(f"{cfg.get('shared_calendar_label', 'shared')} (yellow)")
    except Exception as e:
        print(f"Calendar create failed: {e}")
        return "I couldn't add that to your calendar just now — want me to try again?"

    if calendars in ('both', 'shared_only') and not shared_id:
        if calendars == 'shared_only':
            return ("The shared calendar isn't configured yet — run calendar setup "
                    "(list_my_calendars, then configure_shared_calendar) first.")
        else:
            notes.append("shared calendar not configured yet — set it up so events reach it too")

    when = date_iso + (f" {start_time}" + (f"–{end_time}" if end_time else "") if start_time else " (all day)")
    msg = f"Created '{title}' ({when}) on: {', '.join(created)}."
    if notes:
        msg += f" (Note: {'; '.join(notes)}.)"
    return msg


def _search_events(service, query, date_iso=None, window_days=120):
    """Find events matching `query` across both calendars (NO stored IDs — the calendar
    is the source of truth, so we fetch at edit time; this finds events however they
    were created and never drifts). Returns [{calendar_id, event_id, summary, start}]."""
    if date_iso:
        day = datetime.fromisoformat(f"{date_iso}T00:00:00").astimezone()
        time_min, time_max = day.isoformat(), (day + timedelta(days=1)).isoformat()
    else:
        now = datetime.now().astimezone()
        time_min, time_max = now.isoformat(), (now + timedelta(days=window_days)).isoformat()

    cal_ids = ['primary']
    shared = _load_config().get('shared_calendar_id')
    if shared:
        cal_ids.append(shared)

    out = []
    for cal_id in cal_ids:
        try:
            items = service.events().list(
                calendarId=cal_id, q=query, timeMin=time_min, timeMax=time_max,
                singleEvents=True, orderBy='startTime').execute().get('items', [])
        except Exception as e:
            print(f"Calendar search failed for {cal_id}: {e}")
            continue
        for ev in items:
            start = ev.get('start', {})
            out.append({'calendar_id': cal_id, 'event_id': ev['id'],
                        'summary': ev.get('summary', ''),
                        'start': start.get('dateTime', start.get('date', '')),
                        'key': _start_key(start), 'at': _start_at(start),
                        'all_day': 'dateTime' not in start})
    return out


def _at_time(matches, at_time):
    """Only the events that start at `at_time` (HH:MM, their local time)."""
    return [m for m in matches
            if not m['all_day'] and m['at'].astimezone().strftime('%H:%M') == at_time]


def _group_copies(matches):
    """Group matches by (summary, start moment) — dual-write copies of one logical event."""
    groups = {}
    for m in matches:
        groups.setdefault((m['summary'].lower(), m['key']), []).append(m)
    return groups


def _label(m) -> str:
    if m['all_day']:
        return m['at'].strftime('%a %b %-d') + " (all day)"
    return m['at'].astimezone().strftime('%a %b %-d, %-I:%M %p')


def _listing(groups) -> str:
    return "\n".join(f"- {ms[0]['summary']} ({_label(ms[0])})"
                     for ms in sorted(groups.values(), key=lambda ms: ms[0]['at']))


def _ambiguous_msg(groups):
    return ("Several events match — which one? Call again with its date_iso, and at_time "
            "(HH:MM) if two share a day.\n" + _listing(groups))


def _find_one(service, query, date_iso=None, at_time=None):
    """(copies of the one event matching, None) or (None, what to tell them)."""
    matches = _search_events(service, query, date_iso)
    if not matches:
        return None, f"No event matching '{query}' found."
    if at_time:
        timed = _at_time(matches, at_time)
        if not timed:
            return None, (f"Nothing matching '{query}' starts at {at_time}. These do:\n"
                          + _listing(_group_copies(matches)))
        matches = timed
    groups = _group_copies(matches)
    if len(groups) > 1:
        return None, _ambiguous_msg(groups)
    return next(iter(groups.values())), None


@tool
def update_calendar_event(query: str, date_iso: str = None, at_time: str = None,
                          new_title: str = None, new_date_iso: str = None,
                          new_start_time: str = None, new_end_time: str = None,
                          new_location: str = None, new_description: str = None,
                          allow_past: bool = False) -> str:
    """Edit an existing calendar event. Finds it by searching both calendars for `query`
    (narrowed by date_iso and at_time when given), then applies the change to EVERY copy
    (personal + shared) together. Use to rename, reschedule, or set where it is or its
    notes. Several events matching the same words (two lessons on different days) are
    edited one call each: pass date_iso to pick each one. If several still match, it lists
    them with their times.

    Args:
        query: Text to find the event by (e.g. "dentist", "dinner with Lena").
        date_iso: YYYY-MM-DD the event is on now, to pick one (optional).
        at_time: HH:MM 24h the event starts at now, their local time, to pick one when two
            share a day (optional).
        new_title: New event title.
        new_date_iso / new_start_time / new_end_time: New date/time (HH:MM 24h). Omit
            start_time to make it all-day on the new date.
        new_location: Where it is (e.g. "Blue Door Studio").
        new_description: New notes for the event.
        allow_past: True only when the user explicitly wants to move it to a past date.
    """
    try:
        if at_time:
            datetime.strptime(at_time, '%H:%M')
        for t in (new_start_time, new_end_time):
            if t:
                datetime.strptime(t, '%H:%M')
        if new_date_iso and not allow_past:
            refusal = _past_date_refusal(new_date_iso, "moved")
            if refusal:
                return refusal
    except ValueError as e:
        return f"Error: bad date/time format ({e}). Use YYYY-MM-DD and HH:MM."
    service = get_calendar_service()
    if not service:
        return "Calendar isn't connected yet."
    copies, why = _find_one(service, query, date_iso, at_time)
    if why:
        return why

    body = {}
    if new_title:
        body['summary'] = new_title
    if new_location is not None:
        body['location'] = new_location
    if new_description is not None:
        body['description'] = new_description
    if new_date_iso or new_start_time:
        # The day as the user lives it: each copy's text is in its own calendar's time zone, and
        # a late-evening event is already tomorrow on a calendar set hours east of them.
        base_date = new_date_iso or (copies[0]['start'][:10] if copies[0]['all_day'] else
                                     copies[0]['at'].astimezone().strftime('%Y-%m-%d'))
        eb = _event_body(new_title or copies[0]['summary'], base_date, new_start_time, new_end_time)
        # Explicitly null the counterpart key so a type change (all-day <-> timed) doesn't
        # leave the event with BOTH date and dateTime, which Google rejects with a 400.
        start, end = dict(eb['start']), dict(eb['end'])
        start['date' if 'dateTime' in start else 'dateTime'] = None
        end['date' if 'dateTime' in end else 'dateTime'] = None
        body['start'], body['end'] = start, end
    if not body:
        return "Nothing to change — give a new title, date/time, location or notes."

    try:
        for c in copies:
            service.events().patch(calendarId=c['calendar_id'], eventId=c['event_id'], body=body).execute()
    except Exception as e:
        print(f"Calendar update failed: {e}")
        return "I couldn't update that event just now — want me to try again?"
    changed = ", ".join(k for k, v in (("title", new_title), ("location", new_location),
                                       ("notes", new_description),
                                       ("time", new_date_iso or new_start_time))
                        if v is not None)
    return (f"Updated {changed} of '{new_title or copies[0]['summary']}' "
            f"({_label(copies[0])}) on {len(copies)} calendar(s).")


@tool
def delete_calendar_event(query: str, date_iso: str = None, at_time: str = None) -> str:
    """Delete a calendar event from every calendar it's on. Finds it by searching both
    calendars for `query` (narrowed by date_iso and at_time when given). If several
    distinct events match, it lists them so you can confirm which.

    Args:
        query: Text to find the event by.
        date_iso: YYYY-MM-DD the event is on, to pick one (optional).
        at_time: HH:MM 24h it starts at, their local time, when two share a day (optional).
    """
    if at_time:
        try:
            datetime.strptime(at_time, '%H:%M')
        except ValueError as e:
            return f"Error: bad time format ({e}). Use HH:MM."
    service = get_calendar_service()
    if not service:
        return "Calendar isn't connected yet."
    copies, why = _find_one(service, query, date_iso, at_time)
    if why:
        return why
    summary = copies[0]['summary']
    try:
        for c in copies:
            service.events().delete(calendarId=c['calendar_id'], eventId=c['event_id']).execute()
    except Exception as e:
        print(f"Calendar delete failed: {e}")
        return "I couldn't remove that event just now — want me to try again?"
    return f"Deleted '{summary}' from {len(copies)} calendar(s)."


@tool
def get_calendar_events(days: int = 1, calendar: str = 'both') -> str:
    """The user's upcoming events. days=1 means today; 7 the next week; 90 for ~3 months.

    Args:
        days: How far ahead to look.
        calendar: 'both' (default — merged, dual-written copies collapsed, events only on
            the shared calendar tagged '[shared only]' — those are the other person's or joint events),
            'personal' (their calendar only), or 'shared' (the shared calendar only — use
            when asked what's ON the shared calendar or about the other person's events).
    """
    if calendar not in ('both', 'personal', 'shared'):
        return "Error: calendar must be 'both', 'personal', or 'shared'."
    events = fetch_events(days, calendar=calendar)
    if events is None:
        return "Calendar isn't connected yet — the Google token needs the calendar scopes (re-auth required)."
    if not events:
        return f"Nothing on the {calendar if calendar != 'both' else ''} calendar in that window.".replace("  ", " ")
    label = {"both": "Calendar", "personal": "Personal calendar", "shared": "Shared calendar"}[calendar]
    return f"{label}:\n" + "\n".join(f"- {e}" for e in events)


def fetch_events(days: int = 1, calendar: str = 'both', hours: int = None,
                 dated: bool = False, back_days: int = 0):
    """Event lines for tools and the briefing. Returns None when the service isn't there.

    The window runs from now through the end of the day `days` ahead, or exactly `hours`
    ahead when given (the briefing's "next 24 hours"). Times are in the host's timezone,
    which follows them when the user travels: an invite set in New York reads as their own time.

    calendar='both' (default): personal + shared merged, dual-written copies collapsed to
    one line, and events that exist ONLY on the shared calendar tagged '[shared only]' —
    per the user's rule those are the other person's or joint events, and the tag preserves what the
    dedup used to erase. 'personal' / 'shared' scope to a single calendar (no dedup —
    what's on that calendar is exactly what you get). dated=True adds the date to each
    label ("Thu Nov 12, 2:00 PM"): a weekday alone is ambiguous past a week. back_days
    starts the window that many days in the past (what already happened)."""
    service = get_calendar_service()
    if not service:
        return None
    now = datetime.now().astimezone()
    time_min = (now - timedelta(days=back_days)).isoformat()
    end = (now + timedelta(hours=hours) if hours else
           (now + timedelta(days=days)).replace(hour=23, minute=59))
    time_max = end.isoformat()

    shared_id = _load_config().get('shared_calendar_id')
    sources = []
    if calendar in ('both', 'personal'):
        sources.append(('personal', 'primary'))
    if calendar in ('both', 'shared'):
        if shared_id:
            sources.append(('shared', shared_id))
        elif calendar == 'shared':
            return []          # shared not configured — nothing to show, not an error

    found = {}                 # key -> {"when","summary","start","cals":set}
    for cal_name, cal_id in sources:
        try:
            items = service.events().list(
                calendarId=cal_id, timeMin=time_min, timeMax=time_max,
                singleEvents=True, orderBy='startTime').execute().get('items', [])
        except Exception as e:
            print(f"Calendar fetch failed for {cal_id}: {e}")
            continue
        for ev in items:
            start = ev.get('start', {})
            when = start.get('dateTime', start.get('date', ''))
            # Dual-written events collapse to one entry. On the moment, not the text: each
            # calendar writes the time in its own zone, and a copy left uncollapsed showed up
            # twice, once tagged as hers.
            key = (ev.get('summary'), _start_key(start))
            entry = found.setdefault(key, {"when": when, "start": start,
                                           "summary": ev.get('summary', '(no title)'),
                                           "cals": set()})
            entry["cals"].add(cal_name)

    lines = []
    for e in sorted(found.values(), key=lambda x: _start_at(x["start"])):   # chronological
        if 'dateTime' in e["start"]:
            label = datetime.fromisoformat(e["when"]).astimezone().strftime(
                '%a %b %-d, %-I:%M %p' if dated else '%a %-I:%M %p')
        else:
            label = (datetime.fromisoformat(e["when"]).strftime('%a %b %-d' if dated else '%a')
                     + " (all day)")
        tag = " [shared only]" if (calendar == 'both' and e["cals"] == {'shared'}) else ""
        lines.append(f"{label} — {e['summary']}{tag}")
    return lines
