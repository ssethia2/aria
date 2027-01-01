"""Job scout: finds open roles that fit what the user is looking for, and brings the user the good ones.

The user says what the user wants (the kind of role, a few titles, where, what rules a role out, the user's
background) and names companies. The scout also finds companies on its own: a web search
of the hiring systems' sites for the user's titles turns up boards the user never named. Every few hours
it reads each watched board (skills/job_boards.py) and judges what is new in two steps, so
most postings are never read in full:

    role-titles   sees titles and places in batches of 80 and drops what can't fit
    role-fit      reads each survivor in full: fit 1-5, why, and the catch
Both run on the light tier: on real boards about one posting in ten survives the titles,
and a stronger fit judge would have cost dollars a month for the same verdicts (the evals
in evals/scenarios/judges.yaml pass on both).

Once a day the roles at 4 or 5 go to the user (JobScoutMonitor in engine.py), each with an id
like R12. What the user says back ("applied to R12", "R9 is too junior") is kept with the role
(one the user applied to becomes an application, tracked in applications.py), and every reason the user gives for passing is shown to the fit judge from then on: that is how
the scout learns what the user wants.

Stored beside the user's commitments in aria_calendar.db (tables job_search, job_boards, job_leads).
    python3 jobs.py              # what the user is looking for, the boards watched, the best leads
"""
import json
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import datetime, timedelta

SEARCH_FIELDS = ('roles', 'titles', 'where', 'avoid', 'background')
_LABELS = {'roles': 'Looking for', 'titles': 'Titles', 'where': 'Where',
           'avoid': 'Rules out', 'background': 'Background'}
STATUSES = ('saved', 'applied', 'passed')

FIT_TO_SEND = 4              # roles at this fit or better go to the user
SEND_MAX = 6                 # per daily message; the rest wait for the next one
TITLE_BATCH = 80             # postings per title-screen call
TITLE_BATCHES_PER_RUN = 8
FIT_PER_RUN = 10             # full reads per run: what bounds the cost of a big new board
NEW_BOARDS_PER_DISCOVERY = 8
MAX_FOUND_BOARDS = 60        # boards it found itself; the quiet ones are muted past this
FOUND_GRACE_DAYS = 14

TITLES_PROMPT = """You are screening job postings for one person by title and place alone, before
anyone reads them.

What the user is looking for:
{search}

Postings (id | company | title | location):
{postings}

Keep every posting that could plausibly fit what the user wants. Drop only the ones that clearly
can't: a different function (sales for an engineer), a level far from the user's (an intern role
for a senior person), or a place the user rules out. When unsure, keep it: the next step reads the
whole posting.

Return ONLY JSON: {{"keep": ["<id>", ...]}}"""

FIT_PROMPT = """You are judging one job posting for one person, as a sharp recruiter on the user's
side. Most postings are not a fit, and a weak match sent to the user wastes the user's time.

What the user is looking for:
{search}

Roles the user passed on before, and why (learn from these; a role with the same problem is not a fit):
{passed}

The posting:
{posting}

First list every gap between this posting and what the user is looking for: function, level,
domain, place, work arrangement, pay, and any experience it requires that the user doesn't say
they have. A soft gap is one the user would shrug off; a hard one they would have to bend on.
Then score the fit from 1 to 5:
5 = squarely what the user asked for: function, level, domain and place all match
4 = a strong match: nothing but soft gaps
3 = plausible, but with a hard gap
2 = mostly not what the user wants
1 = not a fit, or it hits something the user rules out
Only a 4 or a 5 is sent to the user, and few postings earn one. Judge only from what the posting
says; never invent details about the company or role. Something the user cares about that it
doesn't mention isn't a gap: say so in the concern. A place or work arrangement the user rules
out caps the score at 2.

Return ONLY JSON:
{{"gaps": ["<gap, soft or hard>", ...], "fit": <1-5>,
"why": "<one plain sentence: what about this role matches what the user wants>",
"concern": "<the main gap or catch, in a few words, or empty>"}}"""

_run_lock = threading.Lock()


def _conn():
    from skills import commitment_manager
    conn = commitment_manager._conn()
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE IF NOT EXISTS job_search (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        search TEXT NOT NULL,
        updated_at TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS job_boards (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        company TEXT NOT NULL,
        ats TEXT NOT NULL,
        token TEXT NOT NULL,
        origin TEXT NOT NULL,                   -- 'his' (the user named it) | found
        status TEXT NOT NULL DEFAULT 'watching',  -- watching | muted
        added_at TEXT NOT NULL,
        checked_at TEXT,
        error TEXT,
        UNIQUE (ats, token))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS job_leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        board_id INTEGER NOT NULL,
        job_key TEXT NOT NULL UNIQUE,           -- ats:token:posting id
        company TEXT, title TEXT, location TEXT, url TEXT, posted TEXT,
        first_seen TEXT NOT NULL,
        stage TEXT,           -- NULL unscreened | titles (kept) | dropped | judged
        fit INTEGER, why TEXT, concern TEXT,
        status TEXT NOT NULL DEFAULT 'new',     -- new | shown | saved | applied | passed | closed
        note TEXT,            -- the user's words when the user marked it
        updated_at TEXT)''')
    return conn


def _now():
    return datetime.now().isoformat(timespec='seconds')


def _ask(judge: str, **fields) -> dict:
    import engine
    return engine._parse_llm_json(engine.ask(judge, **fields))


def _company_name(token: str) -> str:
    return ' '.join(w.capitalize() for w in token.replace('-', ' ').replace('_', ' ').split())


# ---- what the user is looking for ------------------------------------------------------------

def get_search() -> dict:
    with closing(_conn()) as conn:
        row = conn.execute("SELECT search FROM job_search WHERE id = 1").fetchone()
    return json.loads(row['search']) if row else {}


def ready(search: dict = None) -> bool:
    """Enough to look: some idea of the role."""
    s = get_search() if search is None else search
    return bool(s.get('titles') or s.get('roles'))


def set_search(**fields) -> dict:
    """Merge in what the user said; only the fields given change. A change to what counts as a
    fit re-judges the roles not yet sent to the user."""
    s = get_search()
    changed = False
    for key, value in fields.items():
        if key not in SEARCH_FIELDS or value in (None, '', []):
            continue
        if key == 'titles':
            value = [t.strip() for t in ([value] if isinstance(value, str) else value)
                     if t and t.strip()][:5]
        else:
            value = str(value).strip()
        if value and s.get(key) != value:
            s[key], changed = value, True
    if changed:
        with closing(_conn()) as conn:
            conn.execute("INSERT INTO job_search (id, search, updated_at) VALUES (1, ?, ?) "
                         "ON CONFLICT(id) DO UPDATE SET search = excluded.search, "
                         "updated_at = excluded.updated_at", (json.dumps(s), _now()))
            conn.execute("UPDATE job_leads SET stage = NULL, fit = NULL, why = NULL, "
                         "concern = NULL WHERE status = 'new'")
            conn.commit()
    return s


def render_search(search: dict = None) -> str:
    s = get_search() if search is None else search
    lines = [f"{_LABELS[k]}: {', '.join(s[k]) if isinstance(s[k], list) else s[k]}"
             for k in SEARCH_FIELDS if s.get(k)]
    return "\n".join(lines) or "(nothing saved yet)"


# ---- where it looks --------------------------------------------------------------------

def watch(company: str) -> str:
    from skills import job_boards
    company = company.strip()
    with closing(_conn()) as conn:
        row = conn.execute("SELECT * FROM job_boards WHERE lower(company) = lower(?)",
                           (company,)).fetchone()
        if row and row['status'] == 'watching':
            return f"{company}: already watching."
    hit = job_boards.find_board(company)
    if not hit:
        return (f"{company}: no public Greenhouse, Lever or Ashby board found; it may use "
                f"another hiring system. Check its careers page with the user.")
    ats, token, count = hit
    with closing(_conn()) as conn:
        conn.execute("INSERT INTO job_boards (company, ats, token, origin, added_at) "
                     "VALUES (?, ?, ?, 'his', ?) ON CONFLICT(ats, token) DO UPDATE SET "
                     "company = excluded.company, origin = 'his', status = 'watching'",
                     (company, ats, token, _now()))
        conn.commit()
    return f"{company}: watching ({count} open roles listed)."


def unwatch(company: str) -> str:
    with closing(_conn()) as conn:
        n = conn.execute("UPDATE job_boards SET status = 'muted' WHERE lower(company) = lower(?) "
                         "OR lower(token) = lower(?)", (company.strip(), company.strip())).rowcount
        conn.commit()
    return f"{company}: stopped watching." if n else f"{company}: wasn't being watched."


def discover(search: dict) -> list:
    """Boards with roles like the user's that it isn't watching yet, from a web search of the
    hiring systems' sites for the user's titles. Returns the (ats, token) pairs it added."""
    from skills import job_boards
    titles = search.get('titles') or []
    with closing(_conn()) as conn:
        known = {(r['ats'], r['token']) for r in conn.execute("SELECT ats, token FROM job_boards")}
        added = []
        for title in titles[:3]:
            for site in job_boards.SEARCH_SITES.values():
                try:
                    found = job_boards.boards_in(f'site:{site} "{title}"')
                except Exception as e:      # rate limited or offline: try again next time
                    print(f"[jobs] search failed: {e}")
                    return added
                for ats, token in sorted(found - known):
                    if len(added) >= NEW_BOARDS_PER_DISCOVERY:
                        break
                    conn.execute("INSERT OR IGNORE INTO job_boards (company, ats, token, origin, "
                                 "added_at) VALUES (?, ?, ?, 'found', ?)",
                                 (_company_name(token), ats, token, _now()))
                    known.add((ats, token))
                    added.append((ats, token))
        _prune_found(conn)
        conn.commit()
    return added


def _prune_found(conn):
    """Past MAX_FOUND_BOARDS, mute the oldest boards it found itself that never had a
    role worth a second look."""
    rows = conn.execute(
        "SELECT b.id FROM job_boards b WHERE b.origin = 'found' AND b.status = 'watching' "
        "AND b.added_at < ? AND NOT EXISTS (SELECT 1 FROM job_leads l WHERE l.board_id = b.id "
        "AND l.fit >= 3) ORDER BY b.added_at",
        ((datetime.now() - timedelta(days=FOUND_GRACE_DAYS)).isoformat(),)).fetchall()
    total = conn.execute("SELECT count(*) FROM job_boards WHERE origin = 'found' "
                         "AND status = 'watching'").fetchone()[0]
    for r in rows[:max(0, total - MAX_FOUND_BOARDS)]:
        conn.execute("UPDATE job_boards SET status = 'muted' WHERE id = ?", (r['id'],))


# ---- reading and judging ---------------------------------------------------------------

def collect() -> int:
    """Read every watched board; keep each role not seen before. A role that is no
    longer listed is closed unless the user has acted on it. Returns how many were new."""
    from skills import job_boards
    added = 0
    with closing(_conn()) as conn:
        for b in conn.execute("SELECT * FROM job_boards WHERE status = 'watching'").fetchall():
            try:
                found = job_boards.postings(b['ats'], b['token'])
            except Exception as e:
                conn.execute("UPDATE job_boards SET checked_at = ?, error = ? WHERE id = ?",
                             (_now(), str(e)[:200], b['id']))
                continue
            if found is None:
                conn.execute("UPDATE job_boards SET checked_at = ?, error = 'no such board' "
                             "WHERE id = ?", (_now(), b['id']))
                continue
            keys = set()
            for p in found:
                key = f"{b['ats']}:{b['token']}:{p['id']}"
                keys.add(key)
                added += conn.execute(
                    "INSERT OR IGNORE INTO job_leads (board_id, job_key, company, title, location, "
                    "url, posted, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (b['id'], key, b['company'], p['title'][:200], p['location'][:120],
                     p['url'], p['posted'], _now())).rowcount
            for r in conn.execute("SELECT id, job_key FROM job_leads WHERE board_id = ? "
                                  "AND status IN ('new', 'shown')", (b['id'],)).fetchall():
                if r['job_key'] not in keys:
                    conn.execute("UPDATE job_leads SET status = 'closed', updated_at = ? "
                                 "WHERE id = ?", (_now(), r['id']))
            conn.execute("UPDATE job_boards SET checked_at = ?, error = NULL WHERE id = ?",
                         (_now(), b['id']))
        conn.commit()
    return added


def screen_titles(search_text: str) -> int:
    """The light judge drops, by title and place, what can't fit. Returns how many it kept."""
    with closing(_conn()) as conn:
        rows = conn.execute("SELECT id, company, title, location FROM job_leads WHERE "
                            "stage IS NULL AND status = 'new' ORDER BY id LIMIT ?",
                            (TITLE_BATCH * TITLE_BATCHES_PER_RUN,)).fetchall()
    kept = 0
    for i in range(0, len(rows), TITLE_BATCH):
        batch = rows[i:i + TITLE_BATCH]
        listing = "\n".join(f"{r['id']} | {r['company']} | {r['title']} | {r['location'] or '?'}"
                            for r in batch)
        try:
            verdict = _ask('role-titles', search=search_text, postings=listing)
            keep = {str(x).strip().lstrip('Rr') for x in verdict.get('keep') or []}
        except Exception as e:              # unreadable: these wait for the next run
            print(f"[jobs] title screen failed: {e}")
            continue
        with closing(_conn()) as conn:
            for r in batch:
                stage = 'titles' if str(r['id']) in keep else 'dropped'
                kept += stage == 'titles'
                conn.execute("UPDATE job_leads SET stage = ? WHERE id = ?", (stage, r['id']))
            conn.commit()
    return kept


def passed_reasons(limit: int = 15) -> str:
    with closing(_conn()) as conn:
        rows = conn.execute("SELECT company, title, note FROM job_leads WHERE status = 'passed' "
                            "AND note IS NOT NULL AND note != '' ORDER BY updated_at DESC LIMIT ?",
                            (limit,)).fetchall()
    return "\n".join(f"- {r['company']}: {r['title']} — {r['note']}" for r in rows) or "(none yet)"


def judge_fit(search_text: str, limit: int = FIT_PER_RUN) -> int:
    """The stronger judge reads each kept role in full. Returns how many it judged."""
    from skills import job_boards
    with closing(_conn()) as conn:
        rows = conn.execute(
            "SELECT l.*, b.ats, b.token FROM job_leads l JOIN job_boards b ON b.id = l.board_id "
            "WHERE l.stage = 'titles' AND l.status = 'new' ORDER BY l.posted DESC LIMIT ?",
            (limit,)).fetchall()
    if not rows:
        return 0
    passed, boards, judged = passed_reasons(), {}, 0
    for r in rows:
        posting_id = r['job_key'].rsplit(':', 1)[-1]
        try:
            if r['ats'] == 'greenhouse':
                text = job_boards.details('greenhouse', r['token'], {'id': posting_id, 'text': ''})
            else:   # their lists carry the text: read each board once per run
                if (r['ats'], r['token']) not in boards:
                    boards[(r['ats'], r['token'])] = {
                        p['id']: p for p in job_boards.postings(r['ats'], r['token']) or []}
                text = (boards[(r['ats'], r['token'])].get(posting_id) or {}).get('text', '')
            posting = (f"{r['company']}: {r['title']}\nLocation: {r['location'] or 'not stated'}\n"
                       f"Posted: {(r['posted'] or '')[:10] or 'unknown'}\n\n{text[:6000]}")
            verdict = _ask('role-fit', search=search_text, passed=passed, posting=posting)
            fit = max(1, min(5, int(verdict.get('fit'))))
        except Exception as e:
            print(f"[jobs] couldn't judge R{r['id']}: {e}")
            continue
        with closing(_conn()) as conn:
            conn.execute("UPDATE job_leads SET stage = 'judged', fit = ?, why = ?, concern = ?, "
                         "updated_at = ? WHERE id = ?",
                         (fit, str(verdict.get('why') or '')[:300],
                          str(verdict.get('concern') or '')[:160], _now(), r['id']))
            conn.commit()
        judged += 1
    return judged


def run(discover_boards: bool = False, fit_limit: int = FIT_PER_RUN) -> dict:
    """One full pass: find boards (if asked), read them, judge what's new. One at a time:
    returns {'busy': True} if a pass is already running."""
    if not _run_lock.acquire(blocking=False):
        return {'busy': True}
    try:
        search = get_search()
        if not ready(search):
            return {'ready': False}
        found = discover(search) if discover_boards else []
        added = collect()
        text = render_search(search)
        kept = screen_titles(text)
        judged = judge_fit(text, limit=fit_limit)
        return {'ready': True, 'found_boards': len(found), 'new_roles': added,
                'kept': kept, 'judged': judged}
    finally:
        _run_lock.release()


# ---- what the user sees, and what the user says back -----------------------------------------------

def _line(r) -> str:
    where = f" ({r['location']})" if r['location'] else ""
    out = f"R{r['id']} · {r['company']}: {r['title']}{where}"
    if r['why']:
        out += f"\n   {r['why']}"
    if r['concern']:
        out += f" Catch: {r['concern']}."
    return out + f"\n   {r['url']}"


def report() -> str:
    """The daily message: new roles at FIT_TO_SEND or better, best first. Marks them sent.
    None when there is nothing new worth the user's time."""
    with closing(_conn()) as conn:
        rows = conn.execute("SELECT * FROM job_leads WHERE status = 'new' AND stage = 'judged' "
                            "AND fit >= ? ORDER BY fit DESC, posted DESC", (FIT_TO_SEND,)).fetchall()
        if not rows:
            return None
        show = rows[:SEND_MAX]
        for r in show:
            conn.execute("UPDATE job_leads SET status = 'shown', updated_at = ? WHERE id = ?",
                         (_now(), r['id']))
        conn.commit()
    head = (f"💼 {len(show)} new role{'s' if len(show) > 1 else ''} that fit what you're "
            f"looking for:")
    more = (f"\n\n{len(rows) - SEND_MAX} more as good; ask me for them."
            if len(rows) > SEND_MAX else "")
    return (head + "\n\n" + "\n\n".join(_line(r) for r in show) + more +
            "\n\nTell me what you think (\"applied to R12\", \"R9 is too junior\") and I'll "
            "learn what you want.")


def leads(which: str = 'best', limit: int = 10) -> str:
    where = {'best': "status IN ('new', 'shown') AND fit >= 4",
             'maybe': "status IN ('new', 'shown') AND fit = 3",
             'saved': "status = 'saved'", 'applied': "status = 'applied'",
             'passed': "status = 'passed'"}.get(which)
    if where is None:
        return "which must be one of: best, maybe, saved, applied, passed."
    with closing(_conn()) as conn:
        rows = conn.execute(f"SELECT * FROM job_leads WHERE {where} "
                            "ORDER BY fit DESC, posted DESC LIMIT ?", (limit,)).fetchall()
        waiting = conn.execute("SELECT count(*) FROM job_leads WHERE status = 'new' AND "
                               "(stage IS NULL OR stage = 'titles')").fetchone()[0]
        watching = conn.execute("SELECT count(*) FROM job_boards WHERE status = 'watching'"
                                ).fetchone()[0]
    if not rows:
        out = f"No {which} roles yet."
    else:
        out = "\n\n".join(_line(r) + (f"\n   The user said: {r['note']}" if r['note'] else "")
                          for r in rows)
    return out + f"\n\n(Watching {watching} companies; {waiting} new postings still to read.)"


def mark(role_id, status: str, reason: str = '') -> str:
    status = (status or '').strip().lower()
    if status not in STATUSES:
        return f"status must be one of: {', '.join(STATUSES)}."
    try:
        lead_id = int(str(role_id).strip().lstrip('Rr#'))
    except ValueError:
        return f"{role_id!r} isn't a role id (they look like R12)."
    with closing(_conn()) as conn:
        row = conn.execute("SELECT company, title, url FROM job_leads WHERE id = ?",
                           (lead_id,)).fetchone()
        if not row:
            return f"No role R{lead_id}."
        conn.execute("UPDATE job_leads SET status = ?, note = ?, updated_at = ? WHERE id = ?",
                     (status, (reason or '').strip()[:300] or None, _now(), lead_id))
        conn.commit()
    out = f"R{lead_id} ({row['company']}: {row['title']}) marked {status}."
    if status == 'applied':           # from here on it is an application the user is in
        import applications
        try:
            out += " " + applications.track(row['company'], row['title'], 'applied',
                                            url=row['url'], lead_id=lead_id, source='scout')
        except Exception as e:
            out += (f" It isn't on the user's applications sheet yet ({e}); add it with "
                    f"track_application.")
    return out


def main(argv) -> int:
    print("What the user is looking for:\n" + render_search())
    with closing(_conn()) as conn:
        boards = conn.execute("SELECT company, ats, origin, status, error FROM job_boards "
                              "ORDER BY origin, company").fetchall()
    print(f"\nBoards ({len(boards)}):")
    for b in boards:
        print(f"  {b['company']} [{b['ats']}, {b['origin']}, {b['status']}]"
              + (f" error: {b['error']}" if b['error'] else ""))
    print("\nBest leads:\n" + leads('best', 20))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
