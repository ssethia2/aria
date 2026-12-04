"""Chat tools for the tables and docs she keeps for them (tables.py): Google Sheets and Docs
she creates, which the user can open and edit. She can't open their own files (ADR 0011)."""
from typing import Dict, List, Optional

from langchain_core.tools import tool

import tables

ROWS_SHOWN = 60
MAX_REMOVE = 5
_DOWN = (tables.Unavailable, tables.NotConnected)


def _missing(name: str, kind: str = 'table') -> str:
    have = ", ".join(f['name'] for f in tables.kept(kind)) or "none yet"
    return f"No {kind} called {name!r}. The {kind}s you keep: {have}."


def _show(t, rows: list) -> str:
    if not rows:
        return "(no rows)"
    cols = [c for c in t.columns if any(str(r.get(c, '')).strip() for r in rows)]
    lines = [" | ".join(cols)]
    lines += [" | ".join(str(r.get(c, '')) for c in cols) for r in rows[:ROWS_SHOWN]]
    if len(rows) > ROWS_SHOWN:
        lines.append(f"(and {len(rows) - ROWS_SHOWN} more rows; narrow it with where)")
    return "\n".join(lines)


@tool
def keep_table(name: str, columns: List[str], purpose: str = "") -> str:
    """Start a table to keep track of something the user asks you to keep (apartments the user has
    seen, gifts to buy, books to read, expenses for a trip): a Google Sheet the user can open,
    sort and edit. For lists the user will come back to; a one-off answer doesn't need one.
    Check list_kept first in case one already fits. Their job applications already have one:
    use track_application for those.

    Args:
        name: a plain title, e.g. "Apartments".
        columns: 2-8 column names, the first one the thing itself, e.g. ["Address", "Rent", "Viewed", "Notes"].
        purpose: what it's for, in a few words."""
    try:
        t = tables.make_table(name, columns, purpose)
    except ValueError as e:
        return str(e)
    except _DOWN as e:
        return f"Couldn't create it ({e}). Try again shortly."
    return (f"Keeping {t.name!r} with columns {', '.join(t.columns)}: {t.where}. "
            f"Add rows with add_rows.")


@tool
def list_kept() -> str:
    """The tables and docs you keep for them, with their links."""
    files = tables.kept()
    if not files:
        return "You don't keep any tables or docs for them yet."
    return "\n".join(f"{f['kind']}: {f['name']}"
                     + (f" — {f['url']}" if f['url'] else " (kept here until Google Sheets is connected)")
                     + (f" ({f['purpose']})" if f['purpose'] else "") for f in files)


@tool
def read_table(name: str, where: Optional[Dict[str, str]] = None) -> str:
    """The rows of a table you keep, read fresh: the user edits these too, so read before you
    answer from one or change one. where: only rows whose columns equal these values,
    e.g. {"Viewed": "yes"}."""
    t = tables.table(name)
    if not t:
        return _missing(name)
    try:
        return f"{t.name} ({t.where}):\n" + _show(t, t.rows(where))
    except tables.Gone:
        return f"{name!r} is gone: the user deleted the sheet."
    except _DOWN as e:
        return f"Couldn't read it ({e}). Try again shortly."


@tool
def add_rows(name: str, rows: List[Dict[str, str]]) -> str:
    """Add rows to a table you keep, one dict per row, keyed by column name. A column it
    doesn't have yet is added."""
    t = tables.table(name)
    if not t:
        return _missing(name)
    try:
        n = t.add(rows)
    except tables.Gone:
        return f"{name!r} is gone: the user deleted the sheet."
    except _DOWN as e:
        return f"Nothing added: the sheet couldn't be reached ({e}). Try again shortly."
    return f"Added {n} row{'s' if n != 1 else ''} to {t.name}."


@tool
def update_rows(name: str, where: Dict[str, str], changes: Dict[str, str]) -> str:
    """Change cells in a table you keep: in every row whose columns equal `where`, set
    `changes`, e.g. where={"Address": "12 Rua Nova"}, changes={"Viewed": "yes"}. Read the
    table first so `where` matches what is there."""
    t = tables.table(name)
    if not t:
        return _missing(name)
    try:
        n = t.update(where, changes)
    except tables.Gone:
        return f"{name!r} is gone: the user deleted the sheet."
    except _DOWN as e:
        return f"Nothing changed: the sheet couldn't be reached ({e}). Try again shortly."
    if not n:
        return f"No row in {t.name} matches {where}; read_table to see what's there."
    return f"Updated {n} row{'s' if n != 1 else ''} in {t.name}."


@tool
def remove_rows(name: str, where: Dict[str, str]) -> str:
    """Remove rows from a table you keep: every row whose columns equal `where`. Only when
    the user says a row should go (sold, done, wrong); marking it is often better."""
    t = tables.table(name)
    if not t:
        return _missing(name)
    try:
        hits = t.rows(where)
        if len(hits) > MAX_REMOVE:
            return (f"{len(hits)} rows match {where}; that's more than {MAX_REMOVE} at once. "
                    f"Narrow it, or the user can delete them in the sheet.")
        n = t.remove(where) if hits else 0
    except tables.Gone:
        return f"{name!r} is gone: the user deleted the sheet."
    except _DOWN as e:
        return f"Nothing removed: the sheet couldn't be reached ({e}). Try again shortly."
    if not n:
        return f"No row in {t.name} matches {where}."
    return f"Removed {n} row{'s' if n != 1 else ''} from {t.name}."


@tool
def write_doc(title: str, text: str) -> str:
    """Write a Google Doc the user can open and edit: a prep brief, a plan, notes to keep. If you
    already keep a doc with this title, the text is added to its end. Plain text; start
    sections with a line of their own."""
    try:
        done = tables.write_doc(title, text)
    except tables.NotConnected:
        return ("Google Docs isn't connected yet, so the doc wasn't made. The user connects it once "
                "with `python3 auth_google.py --files`.")
    except tables.Gone:
        return f"The doc {title!r} is gone: the user deleted it. Writing again makes a new one."
    except tables.Unavailable as e:
        return f"Nothing written: Google Docs couldn't be reached ({e}). Try again shortly."
    return f"{'Created' if done['made'] else 'Added to'} the doc {title!r}: {done['url']}"


@tool
def read_doc(title: str) -> str:
    """Read a Google Doc you wrote for them (the user may have edited it since)."""
    try:
        got = tables.read_doc(title)
    except tables.Gone:
        return f"The doc {title!r} is gone: the user deleted it."
    except _DOWN as e:
        return f"Couldn't read it ({e}). Try again shortly."
    if not got:
        return _missing(title, 'doc')
    name, url, text = got
    return f"{name} ({url}):\n{text[:20000]}"
