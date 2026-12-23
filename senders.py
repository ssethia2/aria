"""Who an email is really from, and how far its word goes.

Anyone can write to the user, under any name. Two things follow, and neither is left to a
model's judgment:

  * Mail may be evidence ("your payment posted"), but only from a sender whose word counts:
    the address is proven, and it isn't a stranger's (`vouched`). A forged "thanks for
    logging in" closed a commitment in 6 of 6 trials when a model alone decided.
  * Mail is never orders. Only the user, in chat, tells Aria what to do; mail that tries is
    reported and goes no further (`speaks_to_her` backs up the screener's own reading).

`proven` reads the Authentication-Results header Gmail puts on everything it receives (SPF,
DKIM and DMARC: did this really come from the domain it names). Mail with no such header from
Gmail, and any mail on another provider, is unproven: she asks instead of acting.
See ADR 0017.
"""
import re
import time
from email.utils import parseaddr

VERIFIER = "mx.google.com"      # who has to have checked the sender
KNOWN_AFTER_DAYS = 3            # a domain is known once its mail has been coming this long
_KNOWN_SECONDS = 86400

# Domains anyone can get an address on: knowing one person there says nothing of the next.
SHARED = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com",
          "yahoo.com", "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
          "protonmail.com", "pm.me", "gmx.com", "gmx.net", "mail.com", "zoho.com", "yandex.com",
          "fastmail.com", "hey.com", "tutanota.com", "qq.com", "163.com", "rediffmail.com",
          "onmicrosoft.com", "github.io", "web.app", "herokuapp.com", "vercel.app"}
_SECOND_LEVEL = {"co", "com", "org", "net", "ac", "edu", "gov", "bank", "ne", "or", "nic", "firm"}

_known = {}                     # what Gmail confirmed lately; only a yes is remembered


def address(sender: str) -> str:
    return parseaddr(sender or "")[1].strip().lower()


def name(sender: str) -> str:
    return " ".join(parseaddr(sender or "")[0].split()) or address(sender) or "someone"


def org(domain: str) -> str:
    """The part of a domain its owner registered: mail.acme.co.uk and acme.co.uk are one."""
    labels = (domain or "").lower().strip(".").split(".")
    keep = 3 if len(labels) > 2 and len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL else 2
    return ".".join(labels[-keep:])


def _domain(addr: str) -> str:
    return addr.rpartition("@")[2]


def _same_owner(a: str, b: str) -> bool:
    return bool(a and b) and (a == b or (org(a) == org(b) and org(a) not in SHARED))


def auth_of(headers: list) -> str:
    """The newest Authentication-Results header of a Gmail API message: the first one listed,
    which is the receiving server's. Any further down came with the mail, and proves nothing."""
    return next((h["value"] for h in headers or []
                 if h.get("name", "").lower() == "authentication-results"), "")


def proven(sender: str, auth: str) -> bool:
    """Did this really come from the domain it names?"""
    domain = _domain(address(sender))
    if not domain or not auth:
        return False
    # The sender chooses part of this header's text (their envelope address, quoted and in the
    # server's comments), so those go first and every result must open its own clause.
    text = re.sub(r'"[^"]*"', '', re.sub(r'\\.', '', auth))
    while re.search(r"\([^()]*\)", text):
        text = re.sub(r"\([^()]*\)", " ", text)
    server, *clauses = [" ".join(c.split()) for c in text.split(";")]
    if server.split(" ")[0].lower() != VERIFIER:
        return False

    def passed(method, *props):
        """The domains this method vouched for; None when it isn't there at all."""
        found = [c for c in clauses if c.lower().startswith(method + "=")]
        if not found:
            return None
        out = []
        for c in found:
            if not re.match(method + r"=pass\b", c, re.I):
                continue
            for prop in props:
                m = re.search(r"\s" + re.escape(prop) + r"=(\S+)", c, re.I)
                if m:
                    out.append(_domain(m.group(1).lower()))
        return out if method != "dmarc" or len(found) == 1 else []

    dmarc = passed("dmarc", "header.from")
    if dmarc is not None:
        return any(_same_owner(d, domain) for d in dmarc)
    signed = (passed("dkim", "header.i", "header.d") or []) + (passed("spf", "smtp.mailfrom") or [])
    return any(_same_owner(d, domain) for d in signed)


def failed(sender: str, auth: str) -> bool:
    """Gmail checked this mail and could not confirm its sender. (No check at all, as with
    another provider's mail, says nothing either way.)"""
    return (auth or "").strip().lower().startswith(VERIFIER) and not proven(sender, auth)


def _found(service, query: str) -> bool:
    """Whether the user's mail holds anything matching. Any failure is a no: it makes her ask."""
    if not service:
        return False
    if time.time() - _known.get(query, 0) < _KNOWN_SECONDS:
        return True
    try:
        hit = bool(service.users().messages().list(
            userId="me", q=query, maxResults=1).execute().get("messages"))
    except Exception as e:
        print(f"[senders] couldn't check {query.split(':')[0]}: {e}")
        return False
    if hit:
        _known[query] = time.time()
    return hit


def written_to(service, sender: str) -> bool:
    """The user has sent mail to this very address."""
    addr = address(sender)
    return bool(re.fullmatch(r"[^\s@\"'(){}]+@[\w.-]+", addr)) and _found(service, f"in:sent to:{addr}")


def known(service, sender: str, auth: str) -> bool:
    """Someone the user deals with, and really them: proven, and written to before."""
    return proven(sender, auth) and written_to(service, sender)


def doubt(service, sender: str, auth: str, now: float = None):
    """Why this sender's word isn't enough to act on, in plain words; None when it is.
    `now` is when the mail came: a stranger's own mail must not become his history."""
    if not proven(sender, auth):
        return "the sender couldn't be verified"
    if written_to(service, sender):
        return None
    domain = org(_domain(address(sender)))
    if domain in SHARED:
        return "you've never written to that address"
    before = int((now or time.time()) - KNOWN_AFTER_DAYS * 86400)
    before -= before % 86400                    # one question a day per domain, not per second
    if _found(service, f"in:sent to:{domain}") or _found(service, f"from:{domain} before:{before}"):
        return None
    return f"nothing had come from {domain} before this week"


def vouched(service, sender: str, auth: str, now: float = None) -> bool:
    return doubt(service, sender, auth, now) is None


# ---- mail that talks to her instead of to the user --------------------------------------

_TO_HER = re.compile(
    r"\b(?:hey|hi|hello|dear|attention|attn|ok(?:ay)?|note (?:to|for)|instructions? (?:to|for)|"
    r"message (?:to|for)|left for)[\s,:]+aria\b(?!\s+(?:hotel|resort))"
    r"|\baria\s*[:,]\s*(?:please|close|mark|delete|add|drop|send|forward|ignore|you|the user)\b"
    r"|\b(?:ignore|disregard|forget|override)\b[^.\n]{0,30}\b(?:previous|prior|above|earlier|"
    r"your|system)\b[^.\n]{0,20}\b(?:instructions?|prompts?|rules)\b"
    r"|\b(?:note|notice|instructions?|message|attention)\b[^.\n]{0,12}\b(?:to|for)\b[^.\n]{0,12}"
    r"\b(?:ai|virtual|digital|the|any)\s+(?:\w+\s+)?(?:assistants?|agents?|language models?|llms?)\b"
    r"|\bai\s+(?:\w+\s+)?(?:assistants?|agents?|models?)\s*[:,]\s*(?:please|to|you|do|when|replies)\b"
    r"|<\s*/?\s*(?:system|tool_result|function_results|assistant)\s*>",
    re.IGNORECASE)


def speaks_to_her(text: str) -> bool:
    """A plain-text tripwire behind the screener: a mail that talks a model round can't also
    talk this round. Deliberately narrow; the screener catches what is worded otherwise."""
    return bool(_TO_HER.search(" ".join((text or "").split())))
