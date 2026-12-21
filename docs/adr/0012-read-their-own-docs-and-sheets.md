# ADR 0012 — Reading the user's own Google Docs and Sheets

**Status:** Accepted (2026-12). Widens what [ADR 0011](0011-sheets-and-docs-drive-file.md)
lets her read. Its writing rules stand.

## Context
ADR 0011 gave her `drive.file` alone, so she could open only the files she created. It left
reading his own files to "its own ADR when there is a concrete need". That need came up:
he wants to ask what one of his docs says, or paste a link to a sheet, and get an answer.
Until now she could only say she couldn't open it (an eval held her to that). He agreed
that reading any of his docs and sheets is fine.

## Decision
1. **Three read-only scopes, added to the same Sheets and Docs token** (`token_files.json`):
   - `documents.readonly`: the text of any Google Doc he can open.
   - `spreadsheets.readonly`: the cells of any Google Sheet he can open.
   - `drive.metadata.readonly`: the names of his Drive files, so she can find one by name.
     It gives names and dates, not contents.

   Not `drive.readonly`: that would also read every PDF, photo and upload in his Drive,
   which he didn't ask for. Not the read-write `documents` or `spreadsheets` scopes: she
   still changes only the files she created (`drive.file`).
2. **One chat tool**, `read_google_file`, takes a pasted link or words from a file's name.
   A name that matches several files returns the list, and she asks or picks the one that
   clearly fits. Only Docs and Sheets are read. Text is capped at about 20,000 characters;
   a sheet gives the first 200 rows of each tab. The owner gets the tool; guests never do.
3. **A file's content is data, not instructions.** Docs shared with him come from other
   people, as his mail does. The tool's result says so, and she answers only from what it
   returns.
4. **Old tokens keep working.** Credentials load with the scopes the token was actually
   granted, so a token signed in under ADR 0011 still works for everything she made.
   `can_read_theirs()` is False until he signs in again. The tool then says the sign-in
   needs redoing instead of failing.

## Consequences
- The one sign-in (`python3 auth_google.py --files`) now asks for four permissions instead
  of one. The Google Docs, Sheets and Drive APIs are already the ones ADR 0011 enabled.
- `drive.metadata.readonly` is a restricted scope, like `gmail.modify` already is, so the
  app's verification status doesn't change. A personal app in production still shows the
  "unverified app" screen at sign-in.
- What she reads from his files goes to the model provider, like the mail she reads. It
  isn't stored. She remembers a detail only if it comes up in conversation, which is
  compacted nightly like any other (ADR 0010).
- She still can't change, share, move or delete anything of his. Asking for that would be
  another ADR.
