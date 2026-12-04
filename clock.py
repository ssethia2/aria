"""Whose clock Aria keeps.

Every time Aria reads or says (quiet hours, "today", "at 5", the weather's check of where
he is) is the host's local time. On the Mac that travels with him, that is his own clock:
the Mac moves its time zone when he moves. A server stays in its data centre's zone, so a
hosted Aria (ARIA_HOSTED=1, set by the server's service units) keeps the zone of where he
said he is instead: his profile's 'timezone', saved whenever his location is.
"""
import os
import re
import time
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


def hosted() -> bool:
    """True on a server: the machine is not with him, so neither its time zone nor its IP
    address says anything about where he is."""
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
    """He is in `place` now: save its zone, and on a server start keeping it.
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
    """At start-up on a server, run on the zone he is in. Returns the zone kept, or None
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
    print("[clock] no saved location; keeping the host's zone until he says where he is")
    return None
