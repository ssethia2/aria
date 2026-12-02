"""His job applications and where each one stands.

The scout (jobs.py) finds roles; this keeps the ones he went for. An application is a
company, a role, and its phase on one ladder:

    applied → screening → interviewing → final → offer
    and how it ended: rejected | withdrawn | declined | accepted

Most of it keeps itself. The matters judge (matters.py) reads every email, and when one is a
step in his own application (a "we received your application", a recruiter asking for
times, a rejection) it names the company, the role and the phase; `from_mail` files that
here, linked to the matter that holds the rest of the story (the newest step, whose move,
the next date). Mail only moves an application forward or ends it, so a late automatic
receipt never undoes an interview. What he says in chat (`track`) sets it outright, and a
role from the scout that he marks applied starts one (jobs.mark). Processes already in
motion before this existed are picked out of his matters once (`adopt_once`, judge
"applications-adopt").

Stored beside his commitments in aria_calendar.db (tables job_applications,
job_application_events).
    python3 applications.py          # his applications, by phase
"""
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta

LADDER = ('applied', 'screening', 'interviewing', 'final', 'offer')
ENDINGS = ('rejected', 'withdrawn', 'declined', 'accepted')
PHASES = LADDER + ENDINGS
_SAY = {'applied': 'Applied', 'screening': 'Screening', 'interviewing': 'Interviewing',
        'final': 'Final round', 'offer': 'Offer', 'rejected': 'Rejected',
        'withdrawn': 'Withdrew', 'declined': 'Declined the offer', 'accepted': 'Accepted'}
_ALIASES = {'final round': 'final', 'onsite': 'final', 'on-site': 'final',
            'interview': 'interviewing', 'interviews': 'interviewing', 'screen': 'screening',
            'recruiter screen': 'screening', 'phone screen': 'screening',
            'rejection': 'rejected', 'withdrew': 'withdrawn', 'offered': 'offer'}
QUIET_DAYS = 21              # applied with no word this long: say so
RECENT_ENDED_DAYS = 30       # an ended application still matches news this long

# Mail names a company in many ways ("Acme", "Acme, Inc.", "Acme Labs").
_NOT_THE_NAME = {'inc', 'llc', 'ltd', 'limited', 'co', 'corp', 'corporation', 'company',
                 'gmbh', 'plc', 'the', 'hq', 'labs', 'technologies', 'careers', 'jobs',
                 'recruiting', 'talent', 'team'}

ADOPT_PROMPT = """Below are the matters in motion in one person's life, each with where it stands.
Pick out the ones that are HIS OWN job applications or interview processes (a role he
applied for, or is being interviewed or recruited for), and say where each stands.

Matters:
{matters}

For each of his job applications give:
- matter: its M number, as a number
- company: the company hiring
- role: the job title, or null when the matter doesn't say
- phase: one of "applied" (he applied; nothing back but an automatic confirmation),
  "screening" (a recruiter or first call is being arranged or has happened),
  "interviewing" (interviews past the first call), "final" (the final round or onsite),
  "offer", or how it ended: "rejected", "withdrawn" (he pulled out), "declined" (he turned
  down an offer), "accepted"
Leave out everything else: trips, purchases, someone else's job hunt, a recruiter's message
he hasn't answered, job alerts.

Return ONLY a raw JSON array (no markdown):
[{{"matter": <number>, "company": "...", "role": "..." or null, "phase": "..."}}]
Return [] if none are."""


def _conn():
    from skills import commitment_manager
    conn = commitment_manager._conn()
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE IF NOT EXISTS job_applications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company TEXT NOT NULL,
        role TEXT,
        url TEXT,
        phase TEXT NOT NULL,
        lead_id INTEGER,          -- the scout's role (job_leads), when it found it
        matter_id INTEGER,        -- the matter the mail about it is folded into
        applied_on TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        closed_at TEXT,
        note TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS job_application_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        app_id INTEGER NOT NULL,
        at TEXT NOT NULL,
        phase TEXT,
        source TEXT NOT NULL,     -- chat | scout | mail | seed
        ref TEXT,                 -- the email ids, for mail
        detail TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS job_application_meta (
        key TEXT PRIMARY KEY, value TEXT)''')
    return conn


def _stamp(now: datetime = None) -> str:
    return (now or datetime.now()).isoformat(timespec='seconds')


def _day(stamp: str, now: datetime = None) -> str:
    """'today', 'yesterday', 'tomorrow', or 'Mon Nov 30': said plainly, so no reader has
    to work it out."""
    try:
        d = datetime.fromisoformat(stamp[:19]).date()
    except (TypeError, ValueError):
        return '?'
    ago = ((now or datetime.now()).date() - d).days
    if ago in (-1, 0, 1):
        return {-1: 'tomorrow', 0: 'today', 1: 'yesterday'}[ago]
    return f"{d.strftime('%a %b')} {d.day}"


def phase_of(value) -> str:
    """One of PHASES, or '' for anything else."""
    text = ' '.join(str(value or '').lower().replace('_', ' ').split())
    text = _ALIASES.get(text, text)
    return text if text in PHASES else ''


def _key(company: str) -> str:
    words = re.findall(r'[a-z0-9]+', (company or '').lower())
    return ' '.join([w for w in words if w not in _NOT_THE_NAME] or words)


def _words(role: str) -> set:
    return set(re.findall(r'[a-z0-9]+', (role or '').lower()))


def _same_role(a: str, b: str) -> bool:
    """Unknown on either side counts as the same; else one title's words hold the other's."""
    wa, wb = _words(a), _words(b)
    return not wa or not wb or wa <= wb or wb <= wa


def _match(conn, company: str, role: str = '', now: datetime = None):
    """The application this news is about: same company and a compatible role, open or
    ended in the last month; the most recently moved one when several fit."""
    key = _key(company)
    if not key:
        return None
    since = _stamp((now or datetime.now()) - timedelta(days=RECENT_ENDED_DAYS))
    rows = conn.execute("SELECT * FROM job_applications WHERE closed_at IS NULL "
                        "OR closed_at >= ? ORDER BY closed_at IS NOT NULL, updated_at DESC",
                        (since,)).fetchall()
    for r in rows:
        if _key(r['company']) == key and _same_role(r['role'], role):
            return r
    return None


def _log(conn, app_id, phase, source, ref=None, detail=None, now=None):
    conn.execute("INSERT INTO job_application_events (app_id, at, phase, source, ref, detail) "
                 "VALUES (?, ?, ?, ?, ?, ?)",
                 (app_id, _stamp(now), phase, source, ref,
                  json.dumps(detail, ensure_ascii=False) if detail else None))


def _create(conn, company, role, phase, source, *, url=None, lead_id=None, matter_id=None,
            note=None, ref=None, now=None) -> int:
    cur = conn.execute(
        "INSERT INTO job_applications (company, role, url, phase, lead_id, matter_id, "
        "applied_on, updated_at, closed_at, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (company.strip()[:80], (role or '').strip()[:120] or None, url or None, phase,
         lead_id, matter_id, _stamp(now), _stamp(now),
         _stamp(now) if phase in ENDINGS else None, (note or '').strip()[:300] or None))
    _log(conn, cur.lastrowid, phase, source, ref, {'started': True}, now)
    return cur.lastrowid


def _set_phase(conn, row, phase, source, ref=None, now=None):
    conn.execute("UPDATE job_applications SET phase = ?, updated_at = ?, closed_at = ? "
                 "WHERE id = ?", (phase, _stamp(now),
                                  _stamp(now) if phase in ENDINGS else None, row['id']))
    _log(conn, row['id'], phase, source, ref, {'was': row['phase']}, now)


def _label(company, role) -> str:
    return f"{company} — {role}" if role else company


# ---- how it changes ----------------------------------------------------------------------

def track(company: str, role: str = '', phase: str = 'applied', note: str = '',
          url: str = '', lead_id: int = None, source: str = 'chat', now: datetime = None) -> str:
    """What he says about an application: start one, or set where it stands (his word is
    final, so this may also move it back)."""
    company = (company or '').strip()
    if not company:
        return "Which company?"
    got = phase_of(phase)
    if not got:
        return f"phase must be one of: {', '.join(PHASES)}."
    with closing(_conn()) as conn:
        row = _match(conn, company, role, now)
        if row is not None and row['closed_at'] and got in LADDER and source != 'chat':
            row = None      # a role he applied to again after it ended: a new try. In
                            # chat it is him correcting the ending, so it reopens.
        if row is None:
            app_id = _create(conn, company, role, got, source, url=url, lead_id=lead_id,
                             note=note, now=now)
            conn.commit()
            return f"Tracking A{app_id} {_label(company, role)}: {_SAY[got].lower()}."
        sets, values = [], []
        if role and not row['role']:
            sets.append("role = ?"), values.append(role.strip()[:120])
        if url and not row['url']:
            sets.append("url = ?"), values.append(url)
        if lead_id and not row['lead_id']:
            sets.append("lead_id = ?"), values.append(lead_id)
        if note:
            joined = "; ".join(x for x in (row['note'], note.strip()) if x)[-300:]
            sets.append("note = ?"), values.append(joined)
        if sets:
            conn.execute(f"UPDATE job_applications SET {', '.join(sets)}, updated_at = ? "
                         "WHERE id = ?", values + [_stamp(now), row['id']])
        was = row['phase']
        if got != was:
            _set_phase(conn, row, got, source, now=now)
        conn.commit()
    name = _label(row['company'], row['role'] or role)
    if got == was:
        return f"A{row['id']} {name}: still {_SAY[got].lower()}" + (", noted." if note else ".")
    return f"A{row['id']} {name}: {_SAY[got].lower()} (was {_SAY[was].lower()})."


def from_mail(matter_id, company: str, role: str, phase: str, ref: str = None,
              source: str = 'mail', now: datetime = None):
    """File what the matters judge read in his mail. Mail only moves an application forward
    or ends it. Returns a line for the decision record, or None when nothing changed."""
    got = phase_of(phase)
    company = (company or '').strip()
    if not got or not company:
        return None
    with closing(_conn()) as conn:
        row = None
        if matter_id:
            row = conn.execute("SELECT * FROM job_applications WHERE matter_id = ? "
                               "ORDER BY id DESC", (matter_id,)).fetchone()
        if row is None:
            row = _match(conn, company, role, now)
        if row is not None and row['closed_at']:
            if got in ENDINGS:
                return None                     # already over; a second "no" is no news
            row = None                          # under way again: a new try
        if row is None:
            app_id = _create(conn, company, role, got, source, matter_id=matter_id, ref=ref,
                             now=now)
            conn.commit()
            return f"application A{app_id} {_label(company, role)}: {got} (new)"
        if matter_id and row['matter_id'] != matter_id:
            conn.execute("UPDATE job_applications SET matter_id = ? WHERE id = ?",
                         (matter_id, row['id']))
        if role and not row['role']:
            conn.execute("UPDATE job_applications SET role = ? WHERE id = ?",
                         (role.strip()[:120], row['id']))
        forward = got in ENDINGS or LADDER.index(got) > LADDER.index(row['phase'])
        if got == row['phase'] or not forward:
            conn.commit()
            return None
        _set_phase(conn, row, got, source, ref, now)
        conn.commit()
    return f"application A{row['id']} {_label(row['company'], row['role'] or role)}: " \
           f"{row['phase']} → {got}"


def adopt_once(now: datetime = None) -> int:
    """Once: file the application processes already in his matters, so the record starts
    with what is under way, not only what comes after. Returns how many it filed."""
    import matters
    with closing(_conn()) as conn:
        if conn.execute("SELECT 1 FROM job_application_meta WHERE key = 'adopted'").fetchone():
            return 0
        linked = {r[0] for r in conn.execute(
            "SELECT matter_id FROM job_applications WHERE matter_id IS NOT NULL")}
    live = [m for m in matters.open_matters() if m['id'] not in linked and not m.get('owner')]
    filed = 0
    if live:
        import engine
        verdict = engine._parse_llm_json(engine.ask(
            "applications-adopt", matters=matters.render(live, closed=[])))
        by_id = {m['id']: m for m in live}
        for item in verdict if isinstance(verdict, list) else []:
            try:
                mid = int(str(item.get('matter')).lstrip('Mm#'))
            except (AttributeError, TypeError, ValueError):
                continue
            if mid in by_id and from_mail(mid, item.get('company'), item.get('role') or '',
                                          item.get('phase'), source='seed', now=now):
                filed += 1
                _date_from_matter(by_id[mid])
    with closing(_conn()) as conn:
        conn.execute("INSERT OR REPLACE INTO job_application_meta (key, value) "
                     "VALUES ('adopted', ?)", (_stamp(now),))
        conn.commit()
    return filed


def _date_from_matter(m: dict):
    """An adopted application dates from its matter (its first email), not from today."""
    with closing(_conn()) as conn:
        conn.execute("UPDATE job_applications SET applied_on = ?, updated_at = ? "
                     "WHERE matter_id = ?",
                     (m['created_at'].replace(' ', 'T'), m['updated_at'].replace(' ', 'T'),
                      m['id']))
        conn.commit()


# ---- what he sees -------------------------------------------------------------------------

def _matter_next(matter_id, now: datetime = None) -> str:
    if not matter_id:
        return ''
    try:
        import matters
        m = matters.get(matter_id)
    except Exception:
        return ''
    if not m or m['status'] != 'open':
        return ''
    nxt = m.get('next_step') or ''
    if m.get('next_date'):
        nxt += f" ({_day(m['next_date'], now)})"
    whose = {'his': "his move", 'theirs': "their move"}.get(m.get('move'))
    return f"{nxt} — {whose}" if nxt and whose else nxt


def _line(r, now: datetime) -> str:
    if r['phase'] == 'applied':
        text = f"A{r['id']} {_label(r['company'], r['role'])}, applied {_day(r['applied_on'], now)}"
        quiet = (now - datetime.fromisoformat(r['applied_on'][:19])).days
        if quiet >= QUIET_DAYS:
            text += f": no word in {quiet} days"
    else:
        text = f"A{r['id']} {_label(r['company'], r['role'])}, since {_day(r['updated_at'], now)}"
    nxt = _matter_next(r['matter_id'], now)
    if nxt:
        text += f"\n   next: {nxt}"
    if r['note']:
        text += f"\n   note: {r['note']}"
    return text


def render(which: str = 'open', now: datetime = None) -> str:
    """'open' (by phase, furthest along first), 'ended', 'all', or one id like A3."""
    now = now or datetime.now()
    which = (which or 'open').strip().lower()
    if re.fullmatch(r'a?#?\d+', which):
        return history(int(which.lstrip('a#')))
    if which not in ('open', 'ended', 'all'):
        return "which must be open, ended, all, or an id like A3."
    with closing(_conn()) as conn:
        rows = conn.execute("SELECT * FROM job_applications ORDER BY updated_at DESC").fetchall()
    live = [r for r in rows if not r['closed_at']]
    ended = [r for r in rows if r['closed_at']]
    if not rows:
        return ("No applications on record yet. They're added when he tells you he applied, "
                "when he marks a scouted role applied, and from his email.")
    counts = ", ".join(f"{sum(r['phase'] == p for r in live)} {_SAY[p].lower()}"
                       for p in LADDER if any(r['phase'] == p for r in live))
    out = [f"{len(live)} in progress" + (f" ({counts})" if counts else "")
           + f", {len(ended)} ended."]
    if which in ('open', 'all'):
        for phase in reversed(LADDER):
            group = [r for r in live if r['phase'] == phase]
            if group:
                out.append(f"\n{_SAY[phase]}:\n" + "\n".join(_line(r, now) for r in group))
    if which in ('ended', 'all'):
        out.append("\nEnded:\n" + ("\n".join(
            f"A{r['id']} {_label(r['company'], r['role'])}: {_SAY[r['phase']].lower()} "
            f"{_day(r['closed_at'], now)}" for r in ended) or "(none)"))
    return "\n".join(out)


def history(app_id: int) -> str:
    with closing(_conn()) as conn:
        r = conn.execute("SELECT * FROM job_applications WHERE id = ?", (app_id,)).fetchone()
        steps = conn.execute("SELECT at, phase, source FROM job_application_events "
                             "WHERE app_id = ? ORDER BY id", (app_id,)).fetchall()
    if not r:
        return f"No application A{app_id}."
    lines = [f"A{r['id']} {_label(r['company'], r['role'])}: {_SAY[r['phase']].lower()}"]
    lines += [f"   {_day(s['at'])}: {_SAY.get(s['phase'], s['phase']).lower()} "
              f"(from {'his email' if s['source'] in ('mail', 'seed') else 'him'})"
              for s in steps]
    for label, value in (('next', _matter_next(r['matter_id'])), ('posting', r['url']),
                         ('note', r['note'])):
        if value:
            lines.append(f"   {label}: {value}")
    return "\n".join(lines)


def main(argv) -> int:
    print(render(argv[0] if argv else 'all'))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
