"""The user's job applications and where each one stands.

The scout (jobs.py) finds roles; this keeps the ones the user went for. Each application has a
stage on one ladder:

    applied → screening → interviewing → final → offer
    and how it ended: rejected | withdrawn | declined | accepted

The record is a table she keeps (tables.py): a Google Sheet called "Job applications" that
the user can open, sort and edit, one row per application:

    ID | Company | Role | Stage | Applied | Stage since | Next step | Posting | Notes

She reads it fresh every time, so what the user changes there is what she knows, and a row the user adds
by hand gets an ID and is tracked from then on. The plumbing the user has no use for stays here in
aria_calendar.db: which matter and which scouted role each application came from
(application_links), how its stage moved (application_events), and changes held while
Google wasn't answering (application_held).

Most of it keeps itself. The matters judge (matters.py) reads every email, and when one is a
step in the user's own application (a "we received your application", a recruiter asking for
times, a rejection) it names the company, the role and the stage; `from_mail` files that,
linked to the matter that holds the newest step and whose move it is. Mail only moves an
application forward or ends it, so a late automatic receipt never undoes an interview. What
the user says in chat (`track`) sets it outright, and a role from the scout that the user marks applied
starts one (jobs.mark). Processes already in motion when the record began are picked out of
the user's matters once (`adopt_once`, judge "applications-adopt").

    python3 applications.py          # the user's applications, by stage
"""
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta

import tables

TABLE = "Job applications"
COLUMNS = ['ID', 'Company', 'Role', 'Stage', 'Applied', 'Stage since', 'Next step', 'Posting',
           'Notes']

LADDER = ('applied', 'screening', 'interviewing', 'final', 'offer')
ENDINGS = ('rejected', 'withdrawn', 'declined', 'accepted')
PHASES = LADDER + ENDINGS
_SAY = {'applied': 'Applied', 'screening': 'Screening', 'interviewing': 'Interviewing',
        'final': 'Final round', 'offer': 'Offer', 'rejected': 'Rejected',
        'withdrawn': 'Withdrew', 'declined': 'Declined offer', 'accepted': 'Accepted'}
_ALIASES = {'final round': 'final', 'onsite': 'final', 'on-site': 'final',
            'interview': 'interviewing', 'interviews': 'interviewing', 'screen': 'screening',
            'recruiter screen': 'screening', 'phone screen': 'screening',
            'rejection': 'rejected', 'withdrew': 'withdrawn', 'offered': 'offer',
            'declined offer': 'declined', 'declined the offer': 'declined'}
QUIET_DAYS = 21              # applied with no word this long: say so
RECENT_ENDED_DAYS = 30       # an ended application still matches news this long
MAX_HELD = 200

# Mail names a company in many ways ("Acme", "Acme, Inc.", "Acme Labs").
_NOT_THE_NAME = {'inc', 'llc', 'ltd', 'limited', 'co', 'corp', 'corporation', 'company',
                 'gmbh', 'plc', 'the', 'hq', 'labs', 'technologies', 'careers', 'jobs',
                 'recruiting', 'talent', 'team'}

ADOPT_PROMPT = """Below are the matters in motion in one person's life, each with where it stands.
Pick out the ones that are THE USER'S OWN job applications or interview processes (a role the user
applied for, or is being interviewed or recruited for), and say where each stands.

Matters:
{matters}

For each of the user's job applications give:
- matter: its M number, as a number
- company: the company hiring
- role: the job title, or null when the matter doesn't say
- phase: one of "applied" (the user applied; nothing back but an automatic confirmation),
  "screening" (a recruiter or first call is being arranged or has happened),
  "interviewing" (interviews past the first call), "final" (the final round or onsite),
  "offer", or how it ended: "rejected", "withdrawn" (the user pulled out), "declined" (the user turned
  down an offer), "accepted"
Leave out everything else: trips, purchases, someone else's job hunt, a recruiter's message
the user hasn't answered, job alerts.

Return ONLY a raw JSON array (no markdown):
[{{"matter": <number>, "company": "...", "role": "..." or null, "phase": "..."}}]
Return [] if none are."""


def _conn():
    from skills import commitment_manager
    conn = commitment_manager._conn()
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE IF NOT EXISTS application_links (
        app TEXT PRIMARY KEY,     -- A3
        matter_id INTEGER,        -- the matter the mail about it is folded into
        lead_id INTEGER)''')      # the scout's role (job_leads), when it found it
    conn.execute('''CREATE TABLE IF NOT EXISTS application_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        app TEXT NOT NULL,
        at TEXT NOT NULL,
        phase TEXT,
        source TEXT NOT NULL,     -- chat | scout | mail | seed
        ref TEXT)''')             # the email ids, for mail
    conn.execute('''CREATE TABLE IF NOT EXISTS application_meta (
        key TEXT PRIMARY KEY, value TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS application_held (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        args TEXT NOT NULL,
        at TEXT NOT NULL)''')
    return conn


def _stamp(now: datetime = None) -> str:
    return (now or datetime.now()).isoformat(timespec='seconds')


def _date(now: datetime = None) -> str:
    return (now or datetime.now()).date().isoformat()


def _day(stamp: str, now: datetime = None) -> str:
    """'today', 'yesterday', 'tomorrow', or 'Mon Nov 30': said plainly, so no reader has
    to work it out."""
    try:
        d = datetime.fromisoformat(str(stamp)[:19]).date()
    except (TypeError, ValueError):
        return str(stamp or '?')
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


def _label(company, role) -> str:
    return f"{company} — {role}" if role else company


# ---- the record ----------------------------------------------------------------------------

def _meta(key, value=None):
    with closing(_conn()) as conn:
        if value is None:
            row = conn.execute("SELECT value FROM application_meta WHERE key = ?",
                               (key,)).fetchone()
            return row['value'] if row else None
        conn.execute("INSERT OR REPLACE INTO application_meta (key, value) VALUES (?, ?)",
                     (key, str(value)))
        conn.commit()


def _table():
    tbl = tables.make_table(TABLE, COLUMNS, purpose="the user's job applications (kept by "
                            "applications.py)", choices={'Stage': [_SAY[p] for p in PHASES]})
    if not _meta('moved_v1'):
        _move_v1(tbl)
    return tbl


def _move_v1(tbl):
    """The first record was a table here (job_applications); carry it into the sheet with
    the same ids, links and history."""
    with closing(_conn()) as conn:
        old = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND "
                           "name = 'job_applications'").fetchone()
        rows = conn.execute("SELECT * FROM job_applications ORDER BY id").fetchall() if old else []
        events = conn.execute("SELECT * FROM job_application_events ORDER BY id").fetchall() \
            if rows else []
    if rows:
        tbl.add([{'ID': f"A{r['id']}", 'Company': r['company'], 'Role': r['role'] or '',
                  'Stage': _SAY.get(r['phase'], r['phase']), 'Applied': r['applied_on'][:10],
                  'Stage since': (r['closed_at'] or r['updated_at'])[:10],
                  'Posting': r['url'] or '', 'Notes': r['note'] or ''} for r in rows])
        with closing(_conn()) as conn:
            conn.executemany("INSERT OR REPLACE INTO application_links VALUES (?, ?, ?)",
                             [(f"A{r['id']}", r['matter_id'], r['lead_id']) for r in rows])
            conn.executemany("INSERT INTO application_events (app, at, phase, source, ref) "
                             "VALUES (?, ?, ?, ?, ?)",
                             [(f"A{e['app_id']}", e['at'], e['phase'], e['source'], e['ref'])
                              for e in events])
            conn.commit()
        _meta('last_id', max(r['id'] for r in rows))
    _meta('moved_v1', _stamp())


def _next_id(apps) -> str:
    seen = [int(a['id'][1:]) for a in apps if re.fullmatch(r'A\d+', a['id'])]
    n = max(seen + [int(_meta('last_id') or 0)]) + 1
    _meta('last_id', n)
    return f"A{n}"


def _app(row: dict) -> dict:
    return {'id': row.get('ID', '').strip(), 'company': row.get('Company', '').strip(),
            'role': row.get('Role', '').strip(), 'stage': row.get('Stage', '').strip(),
            'phase': phase_of(row.get('Stage')), 'applied': row.get('Applied', '').strip(),
            'since': row.get('Stage since', '').strip(), 'next': row.get('Next step', '').strip(),
            'url': row.get('Posting', '').strip(), 'note': row.get('Notes', '').strip()}


def _apps(tbl) -> list:
    """Every application in the record. A row the user added by hand gets an ID here."""
    apps = [_app(r) for r in tbl.rows()]
    for a in apps:
        if not a['id'] and a['company']:
            a['id'] = _next_id(apps)
            tbl.update({'ID': '', 'Company': a['company'], 'Role': a['role']}, {'ID': a['id']})
            if not a['since']:
                tbl.update({'ID': a['id']}, {'Stage since': _date()})
    return [a for a in apps if a['id']]


def _links() -> dict:
    with closing(_conn()) as conn:
        return {r['app']: dict(r) for r in conn.execute("SELECT * FROM application_links")}


def _link(app_id, matter_id=None, lead_id=None):
    with closing(_conn()) as conn:
        conn.execute("INSERT INTO application_links (app, matter_id, lead_id) VALUES (?, ?, ?) "
                     "ON CONFLICT(app) DO UPDATE SET "
                     "matter_id = COALESCE(excluded.matter_id, matter_id), "
                     "lead_id = COALESCE(excluded.lead_id, lead_id)",
                     (app_id, matter_id, lead_id))
        conn.commit()


def _log(app_id, phase, source, ref=None, now=None):
    with closing(_conn()) as conn:
        conn.execute("INSERT INTO application_events (app, at, phase, source, ref) "
                     "VALUES (?, ?, ?, ?, ?)", (app_id, _stamp(now), phase, source, ref))
        conn.commit()


def _ended(a: dict) -> bool:
    return a['phase'] in ENDINGS


def _match(apps: list, company: str, role: str = '', now: datetime = None):
    """The application this news is about: same company and a compatible role, open or
    ended in the last month; an open one first."""
    key = _key(company)
    if not key:
        return None
    cutoff = _date((now or datetime.now()) - timedelta(days=RECENT_ENDED_DAYS))
    fits = [a for a in apps if _key(a['company']) == key and _same_role(a['role'], role)
            and (not _ended(a) or a['since'] >= cutoff)]
    open_ones = [a for a in fits if not _ended(a)]
    if open_ones:
        return max(open_ones, key=lambda a: a['since'])
    return max(fits, key=lambda a: a['since']) if fits else None


def _new_row(app_id, company, role, phase, now, url='', note='', next_step='') -> dict:
    return {'ID': app_id, 'Company': company.strip()[:80], 'Role': (role or '').strip()[:120],
            'Stage': _SAY[phase], 'Applied': _date(now), 'Stage since': _date(now),
            'Next step': next_step, 'Posting': url or '', 'Notes': (note or '').strip()[:300]}


# ---- held changes ----------------------------------------------------------------------------

def _hold(args: dict):
    with closing(_conn()) as conn:
        if conn.execute("SELECT count(*) FROM application_held").fetchone()[0] < MAX_HELD:
            conn.execute("INSERT INTO application_held (args, at) VALUES (?, ?)",
                         (json.dumps(args), _stamp()))
            conn.commit()


def _replay_held():
    """Changes from the user's mail that came while Google wasn't answering, in order."""
    with closing(_conn()) as conn:
        held = conn.execute("SELECT id, args FROM application_held ORDER BY id").fetchall()
    for h in held:
        args = json.loads(h['args'])
        if args.get('now'):
            args['now'] = datetime.fromisoformat(args['now'])
        _from_mail(**args)                  # raises if Google is still away: try next time
        with closing(_conn()) as conn:
            conn.execute("DELETE FROM application_held WHERE id = ?", (h['id'],))
            conn.commit()


# ---- how it changes ----------------------------------------------------------------------

def track(company: str, role: str = '', phase: str = 'applied', note: str = '',
          url: str = '', lead_id: int = None, source: str = 'chat', now: datetime = None) -> str:
    """What the user says about an application: start one, or set where it stands (the user's word is
    final, so this may also move it back). Raises tables.Unavailable when Google doesn't
    answer; nothing is written then."""
    company = (company or '').strip()
    if not company:
        return "Which company?"
    got = phase_of(phase)
    if not got:
        return f"phase must be one of: {', '.join(PHASES)}."
    tbl = _table()
    apps = _apps(tbl)
    row = _match(apps, company, role, now)
    if row is not None and _ended(row) and got in LADDER and source != 'chat':
        row = None          # a role the user applied to again after it ended: a new try. In
                            # chat it is the user correcting the ending, so it reopens.
    if row is None:
        app_id = _next_id(apps)
        tbl.add([_new_row(app_id, company, role, got, now, url, note)])
        _link(app_id, lead_id=lead_id)
        _log(app_id, got, source, now=now)
        return f"Tracking {app_id} {_label(company, role)}: {_SAY[got].lower()}."
    changes = {}
    if role and not row['role']:
        changes['Role'] = role.strip()[:120]
    if url and not row['url']:
        changes['Posting'] = url
    if note:
        changes['Notes'] = "; ".join(x for x in (row['note'], note.strip()) if x)[-300:]
    was = row['phase']
    if got != was:
        changes.update({'Stage': _SAY[got], 'Stage since': _date(now)})
        if got in ENDINGS:
            changes['Next step'] = ''
    if changes:
        tbl.update({'ID': row['id']}, changes)
    if lead_id:
        _link(row['id'], lead_id=lead_id)
    if got != was:
        _log(row['id'], got, source, now=now)
    name = _label(row['company'], row['role'] or role)
    if got == was:
        return f"{row['id']} {name}: still {_SAY[got].lower()}" + (", noted." if note else ".")
    return f"{row['id']} {name}: {_SAY[got].lower()} (was {(_SAY.get(was) or row['stage']).lower()})."


def from_mail(matter_id, company: str, role: str, phase: str, ref: str = None,
              source: str = 'mail', now: datetime = None):
    """File what the matters judge read in the user's mail. Returns a line for the decision record,
    or None when the stage didn't change. When Google doesn't answer, the change is held
    and filed on the next use."""
    if not phase_of(phase) or not (company or '').strip():
        return None
    args = {'matter_id': matter_id, 'company': company, 'role': role, 'phase': phase,
            'ref': ref, 'source': source, 'now': now.isoformat() if now else None}
    try:
        _replay_held()
        return _from_mail(matter_id, company, role, phase, ref, source, now)
    except (tables.Unavailable, tables.NotConnected) as e:
        _hold(args)
        return f"application news held, Google didn't answer: {e}"


def _from_mail(matter_id, company, role, phase, ref=None, source='mail', now=None):
    got, company = phase_of(phase), company.strip()
    tbl = _table()
    apps = _apps(tbl)
    links = _links()
    row = None
    if matter_id:
        mine = {app for app, link in links.items() if link['matter_id'] == matter_id}
        row = next((a for a in apps if a['id'] in mine), None)
    if row is None:
        row = _match(apps, company, role, now)
    if row is not None and _ended(row):
        if got in ENDINGS:
            return None                         # already over; a second "no" is no news
        row = None                              # under way again: a new try
    nxt = '' if got in ENDINGS else _matter_next(matter_id, now, for_sheet=True)
    if row is None:
        app_id = _next_id(apps)
        tbl.add([_new_row(app_id, company, role, got, now, next_step=nxt)])
        _link(app_id, matter_id=matter_id)
        _log(app_id, got, source, ref, now)
        return f"application {app_id} {_label(company, role)}: {got} (new)"
    if matter_id and links.get(row['id'], {}).get('matter_id') != matter_id:
        _link(row['id'], matter_id=matter_id)
    changes = {}
    if role and not row['role']:
        changes['Role'] = role.strip()[:120]
    if nxt and nxt != row['next']:
        changes['Next step'] = nxt
    forward = got in ENDINGS or not row['phase'] or \
        LADDER.index(got) > LADDER.index(row['phase'])
    moved = forward and got != row['phase']
    if moved:
        changes.update({'Stage': _SAY[got], 'Stage since': _date(now)})
        if got in ENDINGS:
            changes['Next step'] = ''
    if changes:
        tbl.update({'ID': row['id']}, changes)
    if not moved:
        return None
    _log(row['id'], got, source, ref, now)
    return f"application {row['id']} {_label(row['company'], row['role'] or role)}: " \
           f"{row['phase'] or row['stage']} → {got}"


def adopt_once(now: datetime = None) -> int:
    """Once: file the application processes already in the user's matters, so the record starts
    with what is under way, not only what comes after. Returns how many it filed."""
    import matters
    if _meta('adopted'):
        return 0
    tbl = _table()
    linked = {link['matter_id'] for link in _links().values() if link['matter_id']}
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
            if mid in by_id and _from_mail(mid, item.get('company') or '', item.get('role') or '',
                                           item.get('phase'), source='seed', now=now):
                filed += 1
                app = next(a for a, link in _links().items() if link['matter_id'] == mid)
                m = by_id[mid]           # it dates from its mail, not from today
                tbl.update({'ID': app}, {'Applied': m['created_at'][:10],
                                         'Stage since': m['updated_at'][:10]})
    _meta('adopted', _stamp(now))
    return filed


# ---- what the user sees -------------------------------------------------------------------------

def _matter_next(matter_id, now: datetime = None, for_sheet: bool = False) -> str:
    """The linked matter's next step and whose move it is. For the brain, whose move says
    "the user's" outright (a bare "his" was read as the recruiter's). For the sheet, which
    the user reads, it says "your", and the date stays a date: "tomorrow" would go stale there."""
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
        nxt += f" ({m['next_date'][:10] if for_sheet else _day(m['next_date'], now)})"
    whose = ({'his': "your move", 'theirs': "their move"} if for_sheet else
             {'his': "the user's move", 'theirs': "their move, not the user's"}).get(m.get('move'))
    return f"{nxt} — {whose}" if nxt and whose else nxt


def _line(a: dict, links: dict, now: datetime) -> str:
    if a['phase'] == 'applied':
        text = f"{a['id']} {_label(a['company'], a['role'])}, applied {_day(a['applied'], now)}"
        try:
            quiet = (now.date() - datetime.fromisoformat(a['since'] or a['applied']).date()).days
        except ValueError:
            quiet = 0
        if quiet >= QUIET_DAYS:
            text += f": no word in {quiet} days"
    else:
        text = f"{a['id']} {_label(a['company'], a['role'])}, since {_day(a['since'], now)}"
    nxt = _matter_next(links.get(a['id'], {}).get('matter_id'), now) or a['next']
    if nxt:
        text += f"\n   next: {nxt}"
    if a['note']:
        text += f"\n   note: {a['note']}"
    return text


def render(which: str = 'open', now: datetime = None) -> str:
    """'open' (by stage, furthest along first), 'ended', 'all', or one id like A3. Raises
    tables.Unavailable when Google doesn't answer."""
    now = now or datetime.now()
    which = (which or 'open').strip().lower()
    try:
        _replay_held()
    except (tables.Unavailable, tables.NotConnected):
        pass
    tbl = _table()
    if re.fullmatch(r'a?#?\d+', which):
        return history(f"A{which.lstrip('a#')}", tbl)
    if which not in ('open', 'ended', 'all'):
        return "which must be open, ended, all, or an id like A3."
    apps = _apps(tbl)
    where = f"\n\n(The record is {tbl.where})"
    if not apps:
        return ("No applications on record yet. They're added when the user tells you the user applied, "
                "when the user marks a scouted role applied, and from the user's email." + where)
    links = _links()
    live = [a for a in apps if not _ended(a)]
    ended = [a for a in apps if _ended(a)]
    counts = ", ".join(f"{sum(a['phase'] == p for a in live)} {_SAY[p].lower()}"
                       for p in LADDER if any(a['phase'] == p for a in live))
    out = [f"{len(live)} in progress" + (f" ({counts})" if counts else "")
           + f", {len(ended)} ended."]
    if which in ('open', 'all'):
        for phase in reversed(LADDER):
            group = sorted((a for a in live if a['phase'] == phase),
                           key=lambda a: a['since'], reverse=True)
            if group:
                out.append(f"\n{_SAY[phase]}:\n" + "\n".join(_line(a, links, now)
                                                              for a in group))
        other = [a for a in live if not a['phase']]
        if other:
            out.append("\nOther:\n" + "\n".join(f"{a['id']} {_label(a['company'], a['role'])}: "
                                                f"{a['stage'] or 'no stage'}" for a in other))
    if which in ('ended', 'all'):
        out.append("\nEnded:\n" + ("\n".join(
            f"{a['id']} {_label(a['company'], a['role'])}: {_SAY[a['phase']].lower()} "
            f"{_day(a['since'], now)}" for a in ended) or "(none)"))
    return "\n".join(out) + where


def history(app_id: str, tbl=None) -> str:
    a = next((x for x in _apps(tbl or _table()) if x['id'].lower() == app_id.lower()), None)
    if not a:
        return f"No application {app_id}."
    with closing(_conn()) as conn:
        steps = conn.execute("SELECT at, phase, source FROM application_events "
                             "WHERE app = ? ORDER BY id", (a['id'],)).fetchall()
    link = _links().get(a['id'], {})
    lines = [f"{a['id']} {_label(a['company'], a['role'])}: {a['stage'].lower()}"]
    lines += [f"   {_day(s['at'])}: {_SAY.get(s['phase'], s['phase']).lower()} "
              f"(from {'their email' if s['source'] in ('mail', 'seed') else 'the user'})"
              for s in steps]
    for label, value in (('next', _matter_next(link.get('matter_id')) or a['next']),
                         ('posting', a['url']), ('note', a['note'])):
        if value:
            lines.append(f"   {label}: {value}")
    return "\n".join(lines)


def main(argv) -> int:
    print(render(argv[0] if argv else 'all'))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
