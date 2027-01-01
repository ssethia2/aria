"""Self-diagnosis — turn silent failures loud.

The #1 reliability gap (the briefing failed silently for days). This runs a fast
battery of checks over config, credentials, state freshness, and disk, returning
OK / WARN / FAIL per check. Used three ways:
  1. get_system_status tool   — the user can ask "are you healthy?"
  2. HealthMonitor (engine.py) — alerts proactively when something turns FAIL
  3. CLI (`python3 healthcheck.py`) — the "doctor" a self-hoster runs to debug
     their install; exits non-zero on FAIL (scriptable in a systemd/launchd timer)

Honest limit: this runs *inside* Aria, so it can't detect "the whole host is
dead" — that needs an external dead-man's-switch (see README → Reliability).
"""
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta

from dotenv import load_dotenv

load_dotenv()

OK, WARN, FAIL = "OK", "WARN", "FAIL"
_EMOJI = {OK: "✅", WARN: "⚠️", FAIL: "❌"}
BASE = os.path.dirname(__file__)


def _p(*parts):
    return os.path.join(BASE, *parts)


def _check(name, fn):
    """Run one check, never let it raise — a broken check is itself a FAIL."""
    try:
        status, detail = fn()
        return (name, status, detail)
    except Exception as e:
        return (name, FAIL, f"check errored: {e}")


def _configured(name) -> bool:
    if os.getenv(name):
        return True
    # A subscription turn holds the API key out of the process env while it runs; a
    # check made from inside that turn (her own doctor tool) must not call it missing.
    sdk = sys.modules.get('brain_sdk')
    return name == 'ANTHROPIC_API_KEY' and bool(sdk and sdk.holding_api_key())


def check_secrets():
    from llm_router import one_model
    alone = one_model()
    model_key = ('ANTHROPIC_API_KEY' if not alone else
                 'TINFOIL_API_KEY' if alone.startswith('tinfoil/') else 'OPENROUTER_API_KEY')
    missing = [k for k in ('TELEGRAM_BOT_TOKEN', model_key) if not _configured(k)]
    if missing:
        return FAIL, f"missing: {', '.join(missing)}"
    if not alone and not (os.getenv('TINFOIL_API_KEY') or os.getenv('GEMINI_API_KEY')):
        return WARN, "no backup model — set TINFOIL_API_KEY (private) or GEMINI_API_KEY"
    if not os.getenv('TELEGRAM_ALLOWED_CHAT_ID'):
        return WARN, "no allowlist — bot is in setup mode, won't answer"
    return OK, "core secrets present"


def check_model():
    """When one sealed model does everything there is no Claude behind it, so ask its host,
    over the checked connection, whether it is up and still has the model. Free."""
    from llm_router import one_model, sealed_models
    name = one_model()
    if not (name or '').startswith('tinfoil/'):
        return OK, name or "Claude"
    try:
        offered = sealed_models()
    except Exception as e:
        return FAIL, f"can't reach Tinfoil, which runs {name}: {type(e).__name__}: {str(e)[:120]}"
    if name.split('/', 1)[1] not in offered:
        return FAIL, f"Tinfoil no longer offers {name}: set ARIA_MODEL to another"
    return OK, f"{name}, on hardware that proved what it runs"


def check_email():
    import email_backend
    if email_backend.using_app_password():
        ok, detail = email_backend.check_login()
        return (OK if ok else FAIL), detail
    if not os.path.exists(_p('token.json')):
        return WARN, "no email configured (set EMAIL_APP_PASSWORD, or token.json via auth_google.py)"
    from skills.email_manager import get_gmail_service
    service = get_gmail_service()
    if not service:
        return FAIL, "Gmail service wouldn't build (token expired? re-auth)"
    service.users().getProfile(userId='me').execute()  # cheap live call
    return OK, "Gmail reachable (API)"


def check_memory():
    import memory
    if memory.collection is None:
        return WARN, "ChromaDB uninitialized — semantic memory disabled"
    return OK, f"semantic memory OK ({memory.collection.count()} vectors)"


def check_databases():
    cal = _p('aria_calendar.db')
    if os.path.exists(cal):
        sqlite3.connect(cal).execute("SELECT 1 FROM commitments LIMIT 1").fetchone()
    ckpt = "checkpoints present" if os.path.exists(_p('aria_checkpoints.db')) else "no checkpoints yet"
    return OK, f"databases readable ({ckpt})"


def check_engine_freshness():
    """engine_state.json's dedicated heartbeat proves the engine LOOP is ticking — written
    every tick independent of any monitor, so a broken monitor (e.g. a revoked Gmail token)
    no longer makes a healthy engine read as dead."""
    import json
    path = _p('engine_state.json')
    if not os.path.exists(path):
        return WARN, "engine hasn't run yet (no state file)"
    with open(path) as f:
        state = json.load(f)
    # Prefer the dedicated heartbeat; fall back to the legacy email-digest ts for state files
    # written before the heartbeat existed.
    ts = state.get('engine_tick_ts') or state.get('email-digest', {}).get('last_check_ts')
    if not ts:
        return WARN, "engine state has no recent tick"
    age_min = (time.time() - ts) / 60
    if age_min > 60:
        return FAIL, f"engine last ticked {age_min:.0f} min ago — is the bot running?"
    return OK, f"engine ticking ({age_min:.0f} min ago)"


def check_briefing_today():
    """An hour after its slot, the latest briefing should have finished — catches the
    silent-fail bug. The slot is morning_run's (BRIEFING_TIME in BRIEFING_TZ)."""
    import morning_run
    now = datetime.now().astimezone()
    at = morning_run.scheduled_for(now)
    if now - at < timedelta(hours=1):
        return OK, "briefing not due yet"
    state = morning_run.load_state()
    ok_ts = state.get('last_ok_ts')
    reports = _p('reports')
    if not state and not (os.path.isdir(reports) and os.listdir(reports)):
        return OK, f"no briefing yet (a new install): the first goes out at {at + timedelta(days=1):%H:%M}"
    if ok_ts is None:        # installs from before the state file: the report is the signal
        report = _p('reports', f"daily_summary_{now.strftime('%Y-%m-%d')}.md")
        if os.path.exists(report):
            return OK, "today's briefing ran"
    elif ok_ts >= at.timestamp():
        return OK, "today's briefing ran"
    return WARN, f"no briefing since the {at:%H:%M %Z} slot — did the job fire?"


def check_heartbeat():
    import heartbeat
    if heartbeat.configured():
        return OK, "external dead-man's-switch active"
    return WARN, "no HEARTBEAT_URL — a host crash won't alert you (see README → Reliability)"


def check_disk():
    free_mb = shutil.disk_usage(BASE).free / 1e6
    if free_mb < 200:
        return FAIL, f"only {free_mb:.0f}MB free"
    if free_mb < 1000:
        return WARN, f"{free_mb:.0f}MB free — getting low"
    return OK, f"{free_mb/1000:.1f}GB free"


_CHECKS = [
    ("secrets", check_secrets),
    ("model", check_model),
    ("email", check_email),
    ("memory", check_memory),
    ("databases", check_databases),
    ("engine", check_engine_freshness),
    ("briefing", check_briefing_today),
    ("heartbeat", check_heartbeat),
    ("disk", check_disk),
]


def run_all():
    return [_check(name, fn) for name, fn in _CHECKS]


def worst(results) -> str:
    statuses = {r[1] for r in results}
    return FAIL if FAIL in statuses else WARN if WARN in statuses else OK


def summary(results) -> str:
    head = {OK: "All systems healthy.", WARN: "Healthy, with warnings.",
            FAIL: "Something needs attention."}[worst(results)]
    lines = [f"{_EMOJI[s]} {name}: {detail}" for name, s, detail in results]
    return head + "\n" + "\n".join(lines)


if __name__ == '__main__':
    results = run_all()
    print(summary(results))
    sys.exit(1 if worst(results) == FAIL else 0)
