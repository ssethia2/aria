# ADR 0013 — Google Sheets, Docs and Drive through Google's Workspace MCP servers

**Status:** Accepted (2026-12). Changes how [ADR 0011](0011-sheets-and-docs-drive-file.md)
and [ADR 0012](0012-read-their-own-docs-and-sheets.md) reach Google. What she may do, and the
token's scopes, are unchanged.

## Context
Google now asks AI agents to reach Workspace data through its MCP servers or its CLI, not the
REST APIs. From 1 February 2027, an external AI agent that calls the REST APIs directly is
held to the free Standard tier's quotas whatever tier it pays for. Aria is an agent by any
reading: Google lists no exemption for a personal app, and the one exemption (apps used only
inside a company's own Workspace account) doesn't fit a personal Gmail. Sheets and Docs were
about to be connected on REST. Building something new on the path Google is retiring, six
weeks before the change, made no sense.

## Decision
1. **`skills/google_files.py` calls Google's Docs, Sheets and Drive MCP servers**
   (`{docs,sheets,drive}mcp.googleapis.com`). Its functions and its callers (`tables.py`, the
   chat tools) are unchanged. Code calls the tools directly, as one JSON-RPC request per call
   with the token. The servers are stateless, so there's no handshake. The model never sees
   Google's tool list; she still has only Aria's own tools.
2. **Same token, same scopes.** The read tools accept the read-only scopes ADR 0012 chose:
   `read_doc` with `documents.readonly`, `get_values` with `spreadsheets.readonly`,
   `search_files` with `drive.metadata.readonly`. Her writes use `drive.file`. No broader
   scope (`drive.readonly`, which the Docs server lists first) is asked for.
3. **The no-confirmation endpoint (`/mcp/v1self`).** It leaves out the tools that need a
   person to approve each use. A background program can't do that, and Aria doesn't need
   them: trashing, sharing, deleting rows. Nothing in the module asks for those, and a test
   keeps it so.
4. **Cells are written as literal text** with the batch update's `updateCells` and
   `appendCells` (`stringValue`). The values tools (`update_values`, `append_values`) parse
   what they're given as if typed: a test wrote `=1+1` and the sheet stored 2. There's no RAW
   option. Text from mail lands in these sheets, and `=IMPORTDATA(...)` in an email must stay
   text, never become a formula that sends the sheet's contents somewhere.
5. **Removing rows moves the rows below up** with `cutPaste`, bottom up. A real row delete
   (`deleteDimension`) needs a person's confirmation. A cut and paste is the same move a
   person would make: formulas, references and formatting go with the rows.
6. **Creating a sheet or doc goes through Drive's `create_file`** with the Google file type.
   The Sheets and Docs servers have no create tool.

## Consequences
- Setup needs, besides the Docs, Sheets and Drive APIs, their three MCP services enabled
  (`docsmcp`, `sheetsmcp`, `drivemcp`.googleapis.com), and the OAuth client marked "Use
  this client for an AI-powered agent". Without that mark Google rejects every MCP call. The
  mark also identifies her to Google as an agent, as Google asks agents to.
- Usage is free on the Standard tier: up to 5,000 requests a day per product. Her tables and
  doc reads come to a handful a day. Google bills Drive MCP calls only on the paid tier, from
  April 2027, and Docs and Sheets not at all for now.
- A Google Doc with several tabs is now read in full, each tab under its title.
- Gmail and Calendar still use REST through their own doors. Moving them is a separate
  decision. Google's Gmail MCP server may not cover sending, which the briefing needs, so it
  isn't a straight swap.
