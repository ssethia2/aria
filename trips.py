"""News about a trip that can't wait for the user to open their mail.

A flight delay comes from an address the user has never written to, so nothing about the
sender marks it as worth a text. What marks it is the trip: the screener knows from the
calendar, the matters and memory where the user is going and with whom, and says when an email
changes such a trip (`trip` in its answer: the user's own, or the trip of someone the user is
travelling with or meeting). Code does the rest here: what counts, when it is worth waking
the user, the caution when the sender isn't vouched for, and never telling the same change twice.
"""
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import clock
import senders

KINDS = ("cancelled", "time", "gate", "booking")
HEAD_START = timedelta(hours=4)     # up, packed and at the airport after quiet hours end
GATE_SOON = timedelta(hours=3)      # a gate matters once the user is on the way there
REMEMBER_DAYS = 4


def read(claim, now: datetime = None):
    """The screener's `trip` as {"what", "whose", "now", "departs"}, or None when it isn't one."""
    if not isinstance(claim, dict) or claim.get("what") not in KINDS:
        return None
    departs = None
    try:
        departs = datetime.fromisoformat(str(claim.get("departs"))[:16])
        zone = str(claim.get("zone") or "")
        departs = departs.replace(tzinfo=ZoneInfo(zone)) if zone else departs.astimezone()
    except Exception:       # no time given, or not a real one
        departs = None
    return {"what": claim["what"], "whose": str(claim.get("whose") or "user").strip(),
            "now": " ".join(str(claim.get("now") or "").split())[:60], "departs": departs}


_CROSSED = re.compile(r"\[crossed out:[^\]]*\]")
_CLOCK = re.compile(r"\b(\d{1,2})(?:[:.h]([0-5]\d))?\s*([ap])\.?m\b|\b(\d{1,2})[:.h]([0-5]\d)\b"
                    r"|\b([01]\d|2[0-3])([0-5]\d)\b", re.IGNORECASE)
UNSURE = ("The time of a trip has changed, but I can't tell from the email which time is the new "
          "one. Open it to check.")


def _times(text: str) -> set:
    """The clock times a text names, as (hour, minute); a bare 8:40 may be either half of the day."""
    out = set()
    for h12, m12, half, h, m, h4, m4 in _CLOCK.findall(text):
        if half:
            out.add((int(h12) % 12 + (12 if half.lower() == "p" else 0), int(m12 or 0)))
        else:
            hour, minute = int(h or h4), int(m or m4)
            out.add((hour % 24, minute))
            if h and 1 <= hour <= 12:
                out.add(((hour + 12) % 24, minute))
    return out


def misread(trip: dict, text: str) -> bool:
    """A new departure the email doesn't give, or gives crossed out. The wrong one makes the
    user miss the flight, so a time stands only if it is there in the email."""
    departs = trip["departs"]
    return (trip["what"] == "time" and departs is not None
            and (departs.hour, departs.minute) not in _times(_CROSSED.sub(" ", text or "")))


def wakes(trip: dict, now: datetime, quiet=None) -> bool:
    """Whether to text through quiet hours: only the user's own journey, and only if hearing
    of it when quiet hours end would be too late to do anything about it."""
    if trip["whose"].lower() != "user" or trip["what"] == "booking":
        return False
    now, departs = now.astimezone(), trip["departs"]
    if departs is None:                 # a change she can't place in time: better told
        return trip["what"] != "gate"
    if departs <= now:
        return False
    if trip["what"] == "gate":
        return departs - now <= GATE_SOON
    end = (quiet or clock.quiet_hours())[1]
    morning = now.replace(hour=end, minute=0, second=0, microsecond=0)
    if morning <= now:
        morning += timedelta(days=1)
    return departs < morning + HEAD_START


def is_news(state: dict, sender: str, trip: dict, now: datetime) -> bool:
    """False when this very change was told already: an airline writes once per passenger, and
    again as a reminder. Remembers it otherwise."""
    cutoff = (now - timedelta(days=REMEMBER_DAYS)).strftime('%Y-%m-%d')
    told = {k: d for k, d in state.get("trips_told", {}).items() if d >= cutoff}
    when = trip["departs"].isoformat() if trip["departs"] else ""
    fact = re.sub(r"[^a-z0-9]+", "", trip["now"].lower())
    if when and trip["what"] in ("time", "cancelled"):
        fact = ""                       # the new time says it all, however it was worded
    key = "|".join((senders.org(senders.address(sender).rpartition("@")[2]), trip["what"], when, fact))
    new = key not in told or not (when or fact)
    told[key] = now.strftime('%Y-%m-%d')
    state["trips_told"] = told
    return new


def text(entry: dict, doubt: str = None) -> str:
    """The message. The reason is a model's reading of someone else's words: no links from it."""
    reason = " ".join(re.sub(r'\S*(?:://|www\.)\S*', '', entry["reason"]).split())
    out = f"🧳 {reason} ({senders.name(entry['sender'])[:60]}: “{entry['subject']}”)"
    if entry.get("tag"):
        out += f" ({entry['tag']})"
    if doubt:
        out += (f"\n⚠️ Check this in their app or on their site, not through the email: {doubt}.")
    return out
