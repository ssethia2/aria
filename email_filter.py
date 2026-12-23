"""Deterministic pre-filter — discard obvious bulk mail before the LLM screens it.

The email-digest LLM ran on EVERY new message every ~15 min. But a large share of inbox
volume is bulk (newsletters, marketing, social notifications) that is never a reply owed
or worth flagging. Bulk mail carries the RFC-standard List-Unsubscribe header;
transactional mail that DOES matter (bills, security alerts, travel) does not. So one
deterministic header check cuts the most frequent LLM call with high precision — and zero
quality cost, since nothing flag-worthy is dropped.

One exception: some airlines put that header on their travel notices too, so a mail that
reads like a changed flight or booking goes through to the screener whatever it carries.

Conservative by design: only List-Unsubscribe triggers a discard. Sender-pattern guessing
(no-reply@, notifications@) is deliberately avoided — important transactional mail uses
those too.
"""


import re

_JOURNEY_RE = re.compile(r"\b(?:flights?|trains?|trips?|itinerary|departure|gate|platform|boarding|"
                         r"journey|booking|reservation|bus|ferry)\b", re.IGNORECASE)
_CHANGED_RE = re.compile(r"\b(?:delay(?:s|ed)?|cancel(?:s|led|ed|lation)|reschedul\w+|rebooked|"
                         r"changed?|revised|retimed|disrupt\w+|diverted|new (?:departure )?time)\b",
                         re.IGNORECASE)


def may_change_a_trip(email: dict) -> bool:
    """Whether the subject and opening words could be a delayed flight or a changed booking."""
    text = f"{email.get('subject') or ''} {email.get('snippet') or ''}"
    return bool(_JOURNEY_RE.search(text) and _CHANGED_RE.search(text))


def is_bulk(email: dict) -> bool:
    """True if the email is bulk mail safe to skip LLM screening on."""
    return bool((email.get('list_unsubscribe') or '').strip()) and not may_change_a_trip(email)


_NOREPLY_RE = re.compile(
    r"(no-?reply|do-?not-?reply|notifications?@|alerts?@|automated|mailer-daemon|"
    r"noreply|updates@|info@|support@.*\.zendesk\.)", re.IGNORECASE)


def is_noreply_sender(from_header: str) -> bool:
    """True when the From address is an automated/no-reply sender — mail that can still be
    WORTH FLAGGING (bank alert, booking change) but can never be a reply the user OWES.
    Used only to gate reply_owed tracking, never digest screening (see module docstring:
    important transactional mail legitimately uses these addresses)."""
    return bool(_NOREPLY_RE.search(from_header or ""))


_INVITE_RE = re.compile(
    r"^\s*(?:(?:updated|new)\s+)?invitation(?:\s+from an unknown sender)?\s*:|"
    r"^\s*(?:accepted|declined|tentatively accepted)\s*:", re.IGNORECASE)
_PAYMENT_REQUEST_RE = re.compile(r"\brequests?\s+\$\s?\d", re.IGNORECASE)


def is_never_a_reply(subject: str) -> bool:
    """Mail whose answer is never an email: calendar invites (the user RSVPs in the calendar) and
    payment requests like "Sam requests $36.00" (the user pays or declines in the app). In Aria's
    whole history none of these got an email reply — every one was dropped by hand.
    Still worth flagging in the digest; just never a tracked reply."""
    subject = subject or ""
    return bool(_INVITE_RE.search(subject) or _PAYMENT_REQUEST_RE.search(subject))
