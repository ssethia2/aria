"""Tables and docs she keeps for them.

A table is rows with named columns: their job applications (applications.py), or anything the user
asks her to keep track of ("apartments I've seen", "gifts to get"). Each is a Google Sheet
she created (skills/google_files.py), so the user can open it, sort it, add columns and edit it.
She reads it fresh every time, so their edits win. Until Google Sheets is connected a table
is kept here, and it moves to a new sheet the first time it is used after that.

A table is a tab. Related tables share one spreadsheet (a table made `beside` another
becomes a tab in its sheet, and `move_beside` brings one there later); an unrelated table
gets a spreadsheet of its own. A tab is found by its sheetId, so the user can rename and
reorder tabs freely; deleting one is deleting that table alone.

Rows are found by their values, never by position, so their sorting and inserting can't send
a change to the wrong row. A doc is a Google Doc she wrote (a prep brief, a plan); docs need
Google, so there is no local copy.

When Google doesn't answer, a call raises Unavailable and nothing is half-written: the
caller says so, or (applications.py) holds the change and tries again.

Stored in aria_calendar.db: kept_files (what she keeps, and where), kept_rows (a table's
rows while it is kept here).
"""
import json
import re
import sqlite3
import threading
from contextlib import closing
from datetime import datetime

from skills import google_files as gf
from skills.google_files import Gone, NotConnected, Unavailable  # noqa: F401  (re-exported)

_lock = threading.Lock()        # one writer at a time: the engine's thread and a chat turn


def _conn():
    from skills import commitment_manager
    conn = commitment_manager._conn()
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE IF NOT EXISTS kept_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        kind TEXT NOT NULL,              -- table | doc
        file_id TEXT,                    -- the Google file; NULL while a table is kept here
        tab INTEGER,                     -- a table's tab (sheetId); NULL: the first tab
        beside INTEGER,                  -- the table whose sheet it goes in, once it moves
        url TEXT,
        columns TEXT NOT NULL DEFAULT '[]',
        choices TEXT NOT NULL DEFAULT '{}',
        purpose TEXT,
        status TEXT NOT NULL DEFAULT 'live',   -- live | gone (the user deleted it)
        created_at TEXT NOT NULL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS kept_rows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        file INTEGER NOT NULL,
        data TEXT NOT NULL)''')
    have = {r[1] for r in conn.execute("PRAGMA table_info(kept_files)")}
    for column in ('tab INTEGER', 'beside INTEGER'):
        if column.split()[0] not in have:
            conn.execute(f"ALTER TABLE kept_files ADD COLUMN {column}")
    return conn


def _now() -> str:
    return datetime.now().isoformat(timespec='seconds')


def _same(a, b) -> bool:
    return str(a if a is not None else '').strip().lower() == \
        str(b if b is not None else '').strip().lower()


def _matches(row: dict, where: dict) -> bool:
    return all(_same(row.get(_col(row, k)), v) for k, v in where.items())


def _col(row_or_columns, name: str) -> str:
    """The column as the table spells it ('stage' finds 'Stage'); the name itself if none."""
    for c in row_or_columns:
        if _same(c, name):
            return c
    return name


def _rec(file: int):
    with closing(_conn()) as conn:
        return conn.execute("SELECT * FROM kept_files WHERE id = ? AND status = 'live'",
                            (file,)).fetchone()


def _find(name: str, kind: str):
    with closing(_conn()) as conn:
        rows = conn.execute("SELECT * FROM kept_files WHERE kind = ? AND status = 'live' "
                            "ORDER BY id", (kind,)).fetchall()
    exact = [r for r in rows if _same(r['name'], name)]
    if exact:
        return exact[0]
    partial = [r for r in rows if (name or '').strip().lower() in r['name'].lower()]
    return partial[0] if len(partial) == 1 else None


def kept(kind: str = None) -> list:
    with closing(_conn()) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM kept_files WHERE status = 'live'"
            + (" AND kind = ?" if kind else "") + " ORDER BY kind, name",
            (kind,) if kind else ()).fetchall()]


# ---- tables ------------------------------------------------------------------------------

class Table:
    def __init__(self, rec):
        self.id = rec['id']
        self.name = rec['name']
        self.file_id = rec['file_id']
        self.tab = rec['tab']
        self.beside = rec['beside']
        self.url = rec['url']
        self.columns = json.loads(rec['columns'])
        self.choices = json.loads(rec['choices'] or '{}')

    @property
    def where(self) -> str:
        if self.file_id:
            with closing(_conn()) as conn:
                others = [r['name'] for r in conn.execute(
                    "SELECT name FROM kept_files WHERE file_id = ? AND id != ? AND "
                    "status = 'live' ORDER BY id", (self.file_id, self.id))]
            return (f"a tab in the Google Sheet with {', '.join(others)}: {self.url}" if others
                    else f"a Google Sheet: {self.url}")
        partner = _rec(self.beside) if self.beside else None
        return ("kept here; it moves to a Google Sheet once Sheets is connected"
                + (f", as a tab beside {partner['name']}" if partner else ""))

    def _place(self, file_id, tab, url):
        self.file_id, self.tab, self.url = file_id, tab, url
        with closing(_conn()) as conn:
            conn.execute("UPDATE kept_files SET file_id = ?, tab = ?, url = ? WHERE id = ?",
                         (file_id, tab, url, self.id))
            conn.commit()

    def _pin(self) -> dict:
        """Its tab, found and remembered by sheetId (an old table may only know it is the
        first), and named after it if it still has Google's default name: once a sheet has
        more than one tab, "Sheet1" says nothing."""
        found = self._remote(gf.find_tab)
        if self.tab is None:
            self._place(self.file_id, found['id'], gf.sheet_url(self.file_id, found['id']))
        if re.fullmatch(r'Sheet\d+', found['title']):
            gf.name_tab(self.file_id, found['id'], self.name)
        return found

    def _partner(self, seen: tuple):
        """The table it goes beside, once that one is a Google Sheet; None if there is none
        or the user deleted it."""
        rec = _rec(self.beside) if self.beside and self.beside not in seen else None
        if not rec:
            return None
        partner = Table(rec)
        partner._settle(seen)
        if not partner.file_id:
            return None
        try:
            partner._pin()
        except Gone:
            return None
        return partner

    # -- where it lives

    def _settle(self, seen: tuple = ()):
        """Move it to Google once Sheets is connected: make the sheet, then send the rows
        kept here. A failure leaves everything here, to try again next time."""
        if not gf.connected():
            return
        with closing(_conn()) as conn:
            local = conn.execute("SELECT id, data FROM kept_rows WHERE file = ? ORDER BY id",
                                 (self.id,)).fetchall()
        if not self.file_id:
            try:
                partner = self._partner(seen + (self.id,))
                made = (gf.add_tab(partner.file_id, self.name, self.columns, self.choices)
                        if partner else gf.create_sheet(self.name, self.columns, self.choices))
            except (NotConnected, Unavailable) as e:
                print(f"[tables] {self.name} stays here for now: {e}")
                return
            self._place(made['id'], made['tab'], made['url'])
            print(f"[tables] {self.name} moved to a Google Sheet"
                  + (f", beside {partner.name}" if partner else ""))
        if local:
            gf.append_rows(self.file_id, [self._cells(json.loads(r['data'])) for r in local],
                           tab=self.tab)
            with closing(_conn()) as conn:
                conn.execute(f"DELETE FROM kept_rows WHERE id IN "
                             f"({','.join('?' * len(local))})", [r['id'] for r in local])
                conn.commit()

    def _gone(self):
        with closing(_conn()) as conn:
            conn.execute("UPDATE kept_files SET status = 'gone' WHERE id = ?", (self.id,))
            conn.commit()

    def _remote(self, fn, *args):
        try:
            return fn(self.file_id, *args, tab=self.tab)
        except Gone:
            self._gone()
            raise

    # -- rows

    def _cells(self, row: dict) -> list:
        return [str(row.get(c, '') if row.get(c) is not None else '') for c in self.columns]

    def _read(self) -> list:
        """[(position, row)]: the sheet row number in Google, the local id here."""
        if self.file_id:
            values = self._remote(gf.read_sheet)
            if values:
                header = [h.strip() for h in values[0]]
                if header and header != self.columns:         # the user renamed or added columns
                    self.columns = header
                    with closing(_conn()) as conn:
                        conn.execute("UPDATE kept_files SET columns = ? WHERE id = ?",
                                     (json.dumps(header), self.id))
                        conn.commit()
            out = []
            for n, cells in enumerate(values[1:], start=2):
                if any(str(c).strip() for c in cells):
                    out.append((n, {c: (cells[i] if i < len(cells) else '')
                                    for i, c in enumerate(self.columns)}))
            return out
        with closing(_conn()) as conn:
            rows = conn.execute("SELECT id, data FROM kept_rows WHERE file = ? ORDER BY id",
                                (self.id,)).fetchall()
        return [(r['id'], {c: json.loads(r['data']).get(c, '') for c in self.columns})
                for r in rows]

    def rows(self, where: dict = None) -> list:
        with _lock:
            self._settle()
            return [row for _, row in self._read() if not where or _matches(row, where)]

    def _widen(self, names):
        """Columns a write names that the table lacks are added at the end."""
        new = [n for n in names if not any(_same(n, c) for c in self.columns)]
        if not new:
            return
        start = len(self.columns)
        self.columns = self.columns + new
        if self.file_id:
            self._remote(gf.set_cells, [(1, start + i + 1, n) for i, n in enumerate(new)])
        with closing(_conn()) as conn:
            conn.execute("UPDATE kept_files SET columns = ? WHERE id = ?",
                         (json.dumps(self.columns), self.id))
            conn.commit()

    def _spell(self, row: dict) -> dict:
        return {_col(self.columns, k): v for k, v in row.items()}

    def add(self, rows: list):
        rows = [self._spell(r) for r in rows if isinstance(r, dict) and r]
        if not rows:
            return 0
        with _lock:
            self._settle()
            self._widen([k for r in rows for k in r])
            if self.file_id:
                self._remote(gf.append_rows, [self._cells(r) for r in rows])
            else:
                with closing(_conn()) as conn:
                    conn.executemany("INSERT INTO kept_rows (file, data) VALUES (?, ?)",
                                     [(self.id, json.dumps(r)) for r in rows])
                    conn.commit()
        return len(rows)

    def update(self, where: dict, changes: dict) -> int:
        """Set these cells in every row matching where; returns how many rows matched."""
        if not where or not changes:
            return 0
        changes = self._spell(changes)
        with _lock:
            self._settle()
            self._widen(list(changes))
            hits = [(pos, row) for pos, row in self._read() if _matches(row, where)]
            if self.file_id:
                self._remote(gf.set_cells, [(pos, self.columns.index(c) + 1, str(v))
                                            for pos, _ in hits for c, v in changes.items()])
            else:
                with closing(_conn()) as conn:
                    for pos, row in hits:
                        conn.execute("UPDATE kept_rows SET data = ? WHERE id = ?",
                                     (json.dumps(row | changes), pos))
                    conn.commit()
        return len(hits)

    def remove(self, where: dict) -> int:
        if not where:
            return 0
        with _lock:
            self._settle()
            hits = [pos for pos, row in self._read() if _matches(row, where)]
            if self.file_id:
                self._remote(gf.delete_rows, hits)
            elif hits:
                with closing(_conn()) as conn:
                    conn.execute(f"DELETE FROM kept_rows WHERE id IN "
                                 f"({','.join('?' * len(hits))})", hits)
                    conn.commit()
        return len(hits)


def table(name: str):
    rec = _find(name, 'table')
    return Table(rec) if rec else None


def _exact(name: str):
    found = table(name)
    return found if found and _same(found.name, name) else None


def make_table(name: str, columns: list, purpose: str = '', choices: dict = None,
               beside: str = None) -> Table:
    """The table by this name, made if there is none (kept here until Sheets is connected).
    beside: a related table it goes with, as another tab in that table's sheet; without
    one it gets a sheet of its own."""
    found = _exact(name)
    if found:
        return found
    columns = [c.strip() for c in columns if c and c.strip()]
    if not columns:
        raise ValueError("a table needs at least one column")
    partner = table(beside) if beside else None
    if beside and not partner:
        raise ValueError(f"there is no table called {beside!r} to put it beside")
    with closing(_conn()) as conn:
        conn.execute("INSERT INTO kept_files (name, kind, columns, choices, purpose, beside, "
                     "created_at) VALUES (?, 'table', ?, ?, ?, ?, ?)",
                     (name.strip(), json.dumps(columns), json.dumps(choices or {}),
                      purpose or None, partner.id if partner else None, _now()))
        conn.commit()
    made = table(name)
    with _lock:
        made._settle()
    return made


def move_beside(name: str, beside: str) -> dict:
    """Put a table in a related table's sheet, as another tab there: its rows, formatting
    and dropdowns are copied over. Only a table that has a sheet to itself moves, and its
    old sheet stays for the user to delete (she never deletes a file or a tab); the result
    carries its link as 'left'. Raises ValueError when it can't be moved."""
    with _lock:
        t, partner = table(name), table(beside)
        if not t or not partner:
            raise ValueError(f"there is no table called {(beside if t else name)!r}")
        if t.id == partner.id:
            raise ValueError("a table can't go beside itself")
        t._settle()
        partner._settle()
        if not t.file_id or not partner.file_id:          # Sheets isn't connected: go there later
            with closing(_conn()) as conn:
                conn.execute("UPDATE kept_files SET beside = ? WHERE id = ?", (partner.id, t.id))
                conn.commit()
            return {'url': None, 'left': None}
        if t.file_id == partner.file_id:
            return {'url': t.url, 'left': None}
        with closing(_conn()) as conn:
            shared = conn.execute("SELECT name FROM kept_files WHERE file_id = ? AND id != ? "
                                  "AND status = 'live'", (t.file_id, t.id)).fetchone()
        if shared:
            raise ValueError(f"{t.name} shares its sheet with {shared['name']}; moving it would "
                             f"leave a copy behind in that sheet")
        mine = t._pin()
        partner._pin()
        left = gf.sheet_url(t.file_id)
        made = gf.copy_tab(t.file_id, mine['id'], partner.file_id, t.name)
        t._place(made['id'], made['tab'], made['url'])
        with closing(_conn()) as conn:
            conn.execute("UPDATE kept_files SET beside = ? WHERE id = ?", (partner.id, t.id))
            conn.commit()
        return {'url': made['url'], 'left': left}


# ---- docs --------------------------------------------------------------------------------

def write_doc(title: str, text: str) -> dict:
    """Add to the end of her doc with this title, or make it. Needs Google."""
    rec = _find(title, 'doc')
    if rec and _same(rec['name'], title):
        try:
            gf.append_doc(rec['file_id'], text)
        except Gone:
            with closing(_conn()) as conn:
                conn.execute("UPDATE kept_files SET status = 'gone' WHERE id = ?", (rec['id'],))
                conn.commit()
            raise
        return {'url': rec['url'], 'made': False}
    made = gf.create_doc(title.strip(), text)
    with closing(_conn()) as conn:
        conn.execute("INSERT INTO kept_files (name, kind, file_id, url, created_at) "
                     "VALUES (?, 'doc', ?, ?, ?)", (title.strip(), made['id'], made['url'], _now()))
        conn.commit()
    return {'url': made['url'], 'made': True}


def read_doc(title: str):
    """(name, url, text) of her doc with this title, or None."""
    rec = _find(title, 'doc')
    if not rec:
        return None
    return rec['name'], rec['url'], gf.read_doc(rec['file_id'])
