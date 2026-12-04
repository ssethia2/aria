"""Weather connector — Open-Meteo (free, keyless).

Location resolution: profile.json 'location' (a city name, geocoded once per
call), then IP geolocation, then the city the machine's time zone is named for,
taking the first whose time zone keeps the machine's clock (a VPN moves the IP,
never the clock). On a server (clock.hosted()) the IP is skipped: it is the data
centre's, and the clock is their saved one. Powers the get_weather tool and the morning
briefing's lead line.
"""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from langchain_core.tools import tool

import clock
from memory import load_profile

# WMO weather interpretation codes -> plain words
_WMO = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "foggy", 48: "foggy", 51: "drizzly", 53: "drizzly", 55: "drizzly",
    61: "rainy", 63: "rainy", 65: "heavy rain", 66: "freezing rain",
    67: "freezing rain", 71: "snowy", 73: "snowy", 75: "heavy snow",
    77: "snowy", 80: "showers", 81: "showers", 82: "heavy showers",
    95: "thunderstorms", 96: "thunderstorms", 99: "thunderstorms",
}


def _describe(code) -> str:
    return _WMO.get(code, "mixed conditions")


def _local_zone() -> str:
    """This machine's IANA time zone ('Asia/Tokyo'), or '' if it can't tell."""
    tz = os.environ.get('TZ', '').lstrip(':')
    if '/' in tz:
        return tz
    path = os.path.realpath('/etc/localtime')
    return path.split('zoneinfo/', 1)[1] if 'zoneinfo/' in path else ''


def _keeps_local_time(zone: str) -> bool:
    """Whether a place keeps this machine's clock right now. The machine's zone follows them
    (it is set from where the user is) and a VPN never moves it; an IP lookup through a VPN does:
    abroad, a VPN's exit put the weather on another continent. A place an ocean away from
    their clock is not where the user is. Unknown zones are trusted."""
    try:
        return (datetime.now(ZoneInfo(zone)).utcoffset()
                == datetime.now().astimezone().utcoffset()) if zone else True
    except Exception:
        return True


def _geocode(name: str):
    r = requests.get('https://geocoding-api.open-meteo.com/v1/search',
                     params={'name': name, 'count': 1}, timeout=10).json()
    return (r.get('results') or [None])[0]


# The countries that read the temperature in Fahrenheit; everywhere else, Celsius.
FAHRENHEIT_COUNTRIES = {'US', 'PR', 'GU', 'VI', 'AS', 'MP', 'UM', 'LR', 'FM', 'MH', 'PW', 'BS', 'BZ', 'KY'}


def unit_for(country_code: str) -> str:
    """The unit people at home in this country read: set once at setup, from the home city,
    so a trip abroad doesn't change it."""
    return 'fahrenheit' if (country_code or '').upper() in FAHRENHEIT_COUNTRIES else 'celsius'


def _resolve_location():
    """(lat, lon, place), the first that keeps their clock: the city the user said the user is in
    (profile 'location'), then where their connection appears to be, then the city their time
    zone is named for. A saved city the user has since left is passed over by the same check."""
    city = (load_profile() or {}).get('location')
    if city:
        g = _geocode(city)
        if g and _keeps_local_time(g.get('timezone', '')):
            return g['latitude'], g['longitude'], g['name']
    if not clock.hosted():           # a server's address is its data centre, not them
        try:
            r = requests.get('http://ip-api.com/json', timeout=10).json()
            if r.get('lat') is not None and _keeps_local_time(r.get('timezone', '')):
                return r['lat'], r['lon'], r.get('city', 'your area')
        except Exception as e:
            print(f"[weather] IP location failed: {e}")
    zone = _local_zone()
    g = _geocode(zone.rsplit('/', 1)[-1].replace('_', ' ')) if zone else None
    if g:
        return (g['latitude'], g['longitude'],
                f"{g['name']} (going by your time zone; tell me your city for a closer forecast)")
    raise RuntimeError("no location fits their time zone")


def fetch_weather_lines(days: int = 1):
    """Forecast lines for tools/briefing. Returns None on any failure (best-effort)."""
    try:
        lat, lon, place = _resolve_location()
        unit = (load_profile() or {}).get('temperature_unit') or 'fahrenheit'
        sign = '°C' if unit == 'celsius' else '°F'
        r = requests.get('https://api.open-meteo.com/v1/forecast', params={
            'latitude': lat, 'longitude': lon,
            'daily': 'temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code',
            'temperature_unit': unit, 'timezone': 'auto',
            'forecast_days': max(1, min(days, 7))}, timeout=10).json()
        d = r['daily']
        lines = []
        for i, date in enumerate(d['time']):
            hi, lo = d['temperature_2m_max'][i], d['temperature_2m_min'][i]
            rain = d['precipitation_probability_max'][i]
            desc = _describe(d['weather_code'][i])
            day_label = "Today" if i == 0 else date
            line = f"{day_label}: {desc}, high {hi:.0f}{sign} / low {lo:.0f}{sign}"
            if rain and rain >= 20:
                line += f", {rain}% chance of rain"
            lines.append(line)
        lines[0] += f" — {place}"
        return lines
    except Exception as e:
        print(f"[weather] fetch failed: {e}")
        return None


@tool
def get_weather(days: int = 1) -> str:
    """Current weather forecast for the user's location. days=1 for today,
    up to 7 for the week. Use when asked about weather or when planning
    outdoor events/travel."""
    lines = fetch_weather_lines(days)
    if not lines:
        return "Couldn't reach the weather service just now."
    return "\n".join(lines)
