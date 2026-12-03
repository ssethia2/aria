# ADR 0011 — Google Sheets and Docs, with drive.file only

**Status:** Accepted (2026-12)

## Context
Each new thing he wanted kept had become its own store: commitments, groceries, notes, and
then job applications in a table only reachable through chat. He asked whether Aria should
work with Google Sheets and Docs instead, so a new kind of tracking needs no new code and he
can see, sort and edit what she keeps. Adding a Google permission touches the minimal-scope
posture of ADR 0003 and ADR 0006, so it is recorded here.

## Decision
1. **One scope, `drive.file`, on a token of its own** (`token_files.json`, connected with
   `python3 auth_google.py --files`). drive.file reaches only the files this app created:
   she cannot list, open or change anything else in his Drive. Not `drive`, not
   `spreadsheets` or `documents` (each of which reaches every file of its kind).
2. **Separate from the Gmail and Calendar token.** Adding a scope to `token.json` would
   make every refresh ask for a scope it was never granted, and Gmail would stop until he
   re-authorized. A token of its own changes nothing for Gmail, and he can revoke it alone.
3. **One door.** `skills/google_files.py` is the only place a Sheets, Docs or Drive client
   is built, as `get_gmail_service()` is for Gmail.
4. **Tables are generic** (`tables.py`): rows with named columns, kept as a Google Sheet,
   read fresh every time so his edits win, matched by value rather than position so his
   sorting can't misdirect a write. Until Sheets is connected a table is kept locally and
   moves to a sheet on first use after. His job applications are the first table
   (`applications.py`); the chat tools in `skills/sheets_and_docs.py` let her keep others
   without code.
5. **Cells are written RAW.** Text from his mail lands in these sheets; a cell starting
   with `=` must stay text, never become a formula that could fetch a URL.
6. **What updates itself still needs code, but not storage.** Reading his mail and deciding
   "that's a rejection" is the matters judge's job (`matters.py`); the job-specific code is
   only the stage ladder and the rule that mail moves an application forward, never back.

## Consequences
- She cannot read his own existing docs or sheets. Doing that needs a broader read scope,
  to be decided by its own ADR when there is a concrete need.
- One more sign-in, once, and the Sheets, Docs and Drive APIs enabled in his Google Cloud
  project. Until then everything works, kept locally.
- A sheet he deletes is let go; the next use starts a fresh one.
- When Google doesn't answer, chat writes say "nothing saved" and the applications record
  holds news from his mail and files it on the next use.
