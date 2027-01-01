"""Whose clock Aria keeps.

Every time Aria reads or says (quiet hours, "today", "at 5", the weather's check of where
the user is) is the host's local time. On the Mac that travels with the user, that is the user's own clock:
the Mac moves its time zone when the user moves. A server stays in its data centre's zone, so a
hosted Aria (ARIA_HOSTED=1, set by the server's service units) keeps the zone of where the user
said the user is instead: the user's profile's 'timezone', saved whenever the user's location is.
"""
import os
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


QUIET_HOURS = (23, 8)


def parse_hours(text: str):
    """'23-8' or '23:00-08:00' as (23, 8); None if it isn't a window of whole hours."""
    m = re.fullmatch(r'\s*(\d{1,2})(?::00)?\s*-\s*(\d{1,2})(?::00)?\s*', text or '')
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    return (start, end) if start <= 23 and end <= 23 and start != end else None


def quiet_hours():
    """When messages that can wait are held: QUIET_HOURS in .env ("23-8"), else 23:00-08:00."""
    raw = os.getenv('QUIET_HOURS', '').strip()
    hours = parse_hours(raw)
    if raw and not hours:
        print(f"[clock] QUIET_HOURS={raw!r} isn't like 23-8; using 23-8")
    return hours or QUIET_HOURS


def days_around(now: datetime = None, back: int = 7, ahead: int = 21) -> str:
    """Every day from last week to three weeks out with its weekday and how far off it is, for
    a model that gets both wrong when it works them out itself."""
    now = now or datetime.now()
    near = {-1: "yesterday", 0: "TODAY", 1: "tomorrow"}

    def line(n):
        far = near.get(n) or (f"in {n} days" if n > 0 else f"{-n} days ago")
        return f"{now + timedelta(days=n):%a %Y-%m-%d} {far}"
    return ("The days around today. Read weekdays, dates and \"in N days\" off this list, never "
            "work them out: " + "; ".join(line(n) for n in range(-back, ahead + 1)) + ".")


def hosted() -> bool:
    """True on a server: the machine is not with the user, so neither its time zone nor its IP
    address says anything about where the user is."""
    return os.getenv('ARIA_HOSTED', '').strip().lower() in ('1', 'true', 'yes')


def _use(zone: str) -> bool:
    """Make `zone` this process's local time. False if it is not a real zone."""
    try:
        ZoneInfo(zone)
    except Exception:
        return False
    os.environ['TZ'] = zone
    time.tzset()
    return True


def zone_of(place: str):
    """The IANA zone a place keeps ('Asia/Tokyo' for 'Osaka'), or None if it can't be found."""
    from skills.weather_manager import _geocode
    try:
        return (_geocode(place) or {}).get('timezone') or None
    except Exception as e:
        print(f"[clock] couldn't place {place!r}: {e}")
        return None


def follow(place: str):
    """The user is in `place` now: save its zone, and on a server start keeping it.
    Returns the zone, or None if the place couldn't be found."""
    from memory import update_profile
    zone = zone_of(place)
    if not zone:
        return None
    update_profile('timezone', zone)
    if hosted():
        _use(zone)
    return zone


def keep_his_clock():
    """At start-up on a server, run on the zone the user is in. Returns the zone kept, or None
    (not hosted, or nowhere saved: the host's own zone stands)."""
    if not hosted():
        return None
    from memory import load_profile
    profile = load_profile() or {}
    zone = profile.get('timezone')
    if zone and _use(zone):
        print(f"[clock] keeping {zone}")
        return zone
    if profile.get('location'):
        zone = follow(profile['location'])
        if zone:
            print(f"[clock] keeping {zone} (from {profile['location']})")
            return zone
    print("[clock] no saved location; keeping the host's zone until the user says where the user is")
    return None
