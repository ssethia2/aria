"""First-run wizard — guided setup so a newcomer never hand-edits config.

Interactive: prompts for the keys needed to start, then a few questions about the person
she works for (name, pronouns, home city, briefing time, quiet hours, reply style).
Preserves existing values and .env.example's comments, writes .env and profile.json, then
runs the doctor to show what's left. Run: `python3 setup_wizard.py`.
"""
import json
import os
import re

from clock import parse_hours

BASE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE, '.env')
EXAMPLE_PATH = os.path.join(BASE, '.env.example')
PROFILE_PATH = os.path.join(BASE, 'profile.json')
REPLY_STYLES = ('brief', 'detailed')

# (key, human description, required)
PROMPTS = [
    ('TELEGRAM_BOT_TOKEN', 'Telegram bot token (from @BotFather → /newbot)', True),
    ('ANTHROPIC_API_KEY', 'Anthropic API key (console.anthropic.com)', True),
    ('USER_EMAIL', 'Your email (briefing recipient + send allowlist)', False),
    ('GEMINI_API_KEY', 'Gemini key (realtime voice, and a backup model; optional)', False),
]


def _existing_values(path) -> dict:
    vals = {}
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                s = line.strip()
                if '=' in s and not s.startswith('#'):
                    k, v = s.split('=', 1)
                    vals[k.strip()] = v.strip()
    return vals


def render_env(template_lines, values) -> str:
    """Fill KEY= lines in the template from `values`; preserve comments and any keys
    not in `values`. Pure function — the testable core of the wizard."""
    out = []
    for line in template_lines:
        s = line.strip()
        if '=' in s and not s.startswith('#'):
            key = s.split('=', 1)[0].strip()
            if values.get(key):
                out.append(f"{key}={values[key]}")
                continue
        out.append(line.rstrip('\n'))
    return "\n".join(out) + "\n"


def _clock_time(text: str):
    m = re.fullmatch(r'\s*(\d{1,2}):(\d{2})\s*', text or '')
    if m and int(m.group(1)) <= 23 and int(m.group(2)) <= 59:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    return None


def about_you(ask, profile: dict, env: dict, place_of=None):
    """The questions about the person she works for. `ask(question, current)` returns the
    answer, or `current` when they just press Enter. Returns (profile, env), updated.
    place_of(city) looks the city up: {'timezone', 'country_code'} or None (a network
    call, so passed in). Its country sets °F or °C without asking."""
    profile, env = dict(profile), dict(env)
    name = ask("What should Aria call you?",
               '' if profile.get('name') == 'Your Name' else profile.get('name', ''))
    if name:
        profile['name'] = name
    pronouns = ask("Your pronouns, for when she mentions you to someone else "
                   "(e.g. she/her, he/him, they/them)", profile.get('pronouns', ''))
    if pronouns:
        profile['pronouns'] = pronouns
    city = ask("Your home city (sets your time zone and the weather)", profile.get('location', ''))
    if city and city != profile.get('location'):
        place = (place_of(city) if place_of else None) or {}
        profile['location'] = city
        if place.get('timezone'):
            from skills.weather_manager import unit_for
            profile['timezone'] = place['timezone']
            profile['temperature_unit'] = unit_for(place.get('country_code'))
            print(f"  → time zone {place['timezone']}, temperatures in {profile['temperature_unit']}")
        else:
            print("  (couldn't look up its time zone; she'll use this computer's clock)")
    while True:
        at = _clock_time(ask("Morning briefing time (HH:MM)", env.get('BRIEFING_TIME') or '08:00'))
        if at:
            env['BRIEFING_TIME'] = at
            break
        print("  Use HH:MM, e.g. 07:30.")
    while True:
        quiet = parse_hours(ask("Quiet hours, when she holds messages that can wait (e.g. 23-8)",
                                env.get('QUIET_HOURS') or '23-8'))
        if quiet:
            env['QUIET_HOURS'] = f"{quiet[0]}-{quiet[1]}"
            break
        print("  Use two hours, e.g. 23-8 or 22-7.")
    while True:
        style = ask("Replies: brief or detailed?", profile.get('reply_style') or 'brief').lower()
        if style in REPLY_STYLES:
            profile['reply_style'] = style
            break
        print("  Type brief or detailed.")
    return profile, env


def _ask(question: str, current: str) -> str:
    hint = f" [{current}]" if current else ""
    return input(f"{question}{hint}\n  > ").strip() or current


def _place_of(city: str):
    try:
        from skills.weather_manager import _geocode
        return _geocode(city)
    except Exception:
        return None


def main():
    print("🌱 Aria first-run setup\n")
    if not os.path.exists(EXAMPLE_PATH):
        print("Missing .env.example — run from the repo root.")
        return
    with open(EXAMPLE_PATH) as f:
        template = f.readlines()

    existing = _existing_values(ENV_PATH)
    values = dict(existing)

    for key, desc, required in PROMPTS:
        cur = existing.get(key, '')
        hint = " [Enter to keep current]" if cur else (" (required)" if required else " (optional, Enter to skip)")
        while True:
            ans = input(f"{desc}{hint}\n  {key}= ").strip()
            if not ans and cur:
                ans = cur
            if ans or not required:
                break
            print("  This one's required.")
        if ans:
            values[key] = ans
        print()

    print("About you\n")
    profile = {}
    if os.path.exists(PROFILE_PATH):
        with open(PROFILE_PATH) as f:
            profile = json.load(f)
    profile, values = about_you(_ask, profile, values, place_of=_place_of)
    print()

    with open(ENV_PATH, 'w') as f:
        f.write(render_env(template, values))
    with open(PROFILE_PATH, 'w') as f:
        json.dump(profile, f, indent=4)
    print(f"✅ Wrote {ENV_PATH} and {PROFILE_PATH}\n")

    print("Running the health check to show what's left:\n" + "-" * 50)
    try:
        from healthcheck import run_all, summary
        print(summary(run_all()))
    except Exception as e:
        print(f"(health check skipped: {e})")
    print("-" * 50)
    print("\nNext: start her with  venv/bin/python3 telegram_bot.py")
    print("On first run, message your bot — it replies with your chat id; paste that")
    print("into .env as TELEGRAM_ALLOWED_CHAT_ID and restart. (Gmail/Calendar: add")
    print("credentials.json and run auth_google.py.)")


if __name__ == '__main__':
    main()
