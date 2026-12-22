"""Google Sheets and Docs: the ones Aria creates, and reading the user's own (ADR 0011-0013).

The one place Aria reaches Google Sheets, Docs or Drive, as get_gmail_service() is for
Gmail. It goes through Google's Workspace MCP servers (ADR 0013), as Google asks AI agents
to from February 2027; code calls the tools directly, so the model never sees Google's own
tool list. Its token is its own (token_files.json), and nothing here can touch Gmail or
Calendar. Writing reaches only the files this app created (drive.file). Reading also
reaches the user's own Google Docs and Sheets, read-only, and the names of their Drive
files so she can find one (documents.readonly, spreadsheets.readonly,
drive.metadata.readonly): she can't change, share or delete anything of theirs. Connect it
once with `python3 auth_google.py --files`; until then `connected()` is False and callers
keep their tables locally (tables.py). A token made before ADR 0012 has drive.file alone:
everything she made still works, and `can_read_theirs()` is False until the sign-in is redone.

Every call goes to the servers' no-confirmation endpoint (/mcp/v1self), which leaves out
the tools that need a person to approve each use. Nothing here trashes, shares or deletes;
removing rows moves the rows below them up.

Cells are written as literal text, never parsed: text from their mail lands in these
sheets, and a cell that begins with "=" must stay text, not become a formula.
"""
import base64
import json
import os
import random
import re

FILE_SCOPE = 'https://www.googleapis.com/auth/drive.file'
READ_SCOPES = ['https://www.googleapis.com/auth/documents.readonly',
               'https://www.googleapis.com/auth/spreadsheets.readonly',
               'https://www.googleapis.com/auth/drive.metadata.readonly']
SCOPES = [FILE_SCOPE] + READ_SCOPES
DOC = 'application/vnd.google-apps.document'
SHEET = 'application/vnd.google-apps.spreadsheet'
_KINDS = {DOC: 'doc', SHEET: 'sheet'}
TOKEN_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          'token_files.json')


class NotConnected(Exception):
    """Sheets and Docs aren't connected (no token, or it was revoked)."""


class Gone(Exception):
    """The file no longer exists: the user deleted it."""


class Unavailable(Exception):
    """Google didn't answer this time; worth trying again later."""


def connected() -> bool:
    return os.path.exists(TOKEN_PATH)


def can_read_theirs() -> bool:
    """Whether the sign-in lets her read the user's own docs and sheets (ADR 0012)."""
    try:
        with open(TOKEN_PATH) as f:
            granted = json.load(f).get('scopes') or []
    except (OSError, ValueError):
        return False
    if isinstance(granted, str):
        granted = granted.split()
    return set(READ_SCOPES) <= set(granted)


def _creds():
    from google.oauth2.credentials import Credentials
    if not connected():
        raise NotConnected("Google Sheets and Docs aren't connected yet.")
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_PATH)   # its own scopes
    except ValueError as e:
        raise NotConnected(f"token_files.json is unreadable: {e}") from e
    if not creds.valid:
        if not creds.refresh_token:
            raise NotConnected("The Sheets and Docs token has expired.")
        import google.auth.transport.requests
        from google.auth.exceptions import RefreshError
        try:
            creds.refresh(google.auth.transport.requests.Request())
        except RefreshError as e:
            raise NotConnected(f"Sheets and Docs access was revoked or expired: {e}") from e
        import token_store
        token_store.atomic_write_text(TOKEN_PATH, creds.to_json())
    return creds


MCP_URL = 'https://{}mcp.googleapis.com/mcp/v1self'
_NOT_FOUND = re.compile(r'not found|does not exist|no longer exists', re.I)
_DENIED = re.compile(r'permission|insufficient|unauthori[sz]ed|forbidden|scope', re.I)


class _Transient(Unavailable):
    """Unavailable, and worth one immediate retry: a timeout, a 429 or a 5xx."""


def _mcp(product: str, tool: str, args: dict) -> dict:
    """One tool call on Google's Workspace MCP server for 'docs', 'sheets' or 'drive' (ADR
    0013), with one retry when Google didn't answer. Returns the tool's result."""
    try:
        return _mcp_once(product, tool, args)
    except _Transient:
        return _mcp_once(product, tool, args)


def _mcp_once(product: str, tool: str, args: dict) -> dict:
    """The servers are stateless: each call is one JSON-RPC request with the token, no
    handshake. Google's failures become the three that callers handle."""
    import requests
    headers = {'Authorization': f'Bearer {_creds().token}', 'Content-Type': 'application/json',
               'Accept': 'application/json, text/event-stream'}
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': tool, 'arguments': args}}
    try:
        r = requests.post(MCP_URL.format(product), headers=headers, json=body, timeout=60)
    except requests.RequestException as e:
        raise _Transient(f"Google didn't answer: {e}") from e
    if r.status_code in (401, 403):
        raise NotConnected(f"Google refused access ({r.status_code}). The sign-in client must be "
                           f"marked as an AI agent, and the {product} MCP service enabled.")
    if r.status_code == 429 or r.status_code >= 500:
        raise _Transient(f"Google returned {r.status_code}.")
    reply = _reply(r)
    if reply.get('error'):
        raise Unavailable(f"Google's {product} server refused {tool}: "
                          f"{str(reply['error'].get('message', ''))[:200]}")
    result = reply.get('result') or {}
    if result.get('isError'):
        text = ' '.join(c.get('text', '') for c in result.get('content', []))[:300]
        if _NOT_FOUND.search(text):
            raise Gone(text)
        if _DENIED.search(text):
            raise NotConnected(text)
        raise Unavailable(text or f"{tool} failed.")
    if isinstance(result.get('structuredContent'), dict):
        return result['structuredContent']
    texts = [c.get('text', '') for c in result.get('content', []) if c.get('type') == 'text']
    try:
        return json.loads(texts[0]) if texts else {}
    except ValueError:
        return {'text': texts[0]}


def _reply(r) -> dict:
    """The JSON-RPC reply, sent as plain JSON or as one server-sent event."""
    kind = r.headers.get('content-type', '')
    try:
        if 'text/event-stream' in kind:
            data = [line[5:].strip() for line in r.text.splitlines() if line.startswith('data:')]
            return json.loads(data[-1]) if data else {}
        return r.json()
    except ValueError as e:
        raise Unavailable(f"Google sent an unreadable reply ({r.status_code}).") from e


def _inner(got: dict) -> dict:
    """Docs and Sheets wrap the document or spreadsheet in 'content'; Drive doesn't."""
    return got['content'] if isinstance(got.get('content'), dict) else got


def column_letter(n: int) -> str:
    """1 → A, 27 → AA."""
    out = ''
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


# ---- sheets ------------------------------------------------------------------------------
# Cells are written with updateCells/appendCells as literal strings (stringValue): the values
# tools parse what they're given, as if typed, and have no RAW.

def sheet_url(sid: str, tab: int = None) -> str:
    """The spreadsheet's link; with a tab, the link opens that tab."""
    return f"https://docs.google.com/spreadsheets/d/{sid}/edit" + \
        (f"#gid={tab}" if tab is not None else "")


def _cell(value) -> dict:
    """A cell holding exactly this text, never a formula, number or date; empty clears it."""
    text = '' if value is None else str(value)
    return {'userEnteredValue': {'stringValue': text}} if text else {}


def _rows(rows: list) -> list:
    return [{'values': [_cell(v) for v in row]} for row in rows]


def _update(sid: str, requests: list) -> dict:
    if not requests:
        return {}
    return _inner(_mcp('sheets', 'update_spreadsheet', {'spreadsheetId': sid,
                                                        'requests': requests}))


def find_tab(sid: str, tab: int = None) -> dict:
    """A tab's sheetId, title and row count: this tab, or with none the first. A tab is
    found by its sheetId, which stays put when the user renames or reorders tabs; Gone if
    they deleted it."""
    got = _inner(_mcp('sheets', 'get_spreadsheet', {
        'spreadsheetId': sid,
        'fields': ['sheets.properties.sheetId', 'sheets.properties.title',
                   'sheets.properties.gridProperties.rowCount']}))
    tabs = [t.get('properties', {}) for t in got.get('sheets') or []]
    if not tabs:
        raise Unavailable("The spreadsheet has no tabs.")
    props = tabs[0] if tab is None else \
        next((p for p in tabs if p.get('sheetId', 0) == tab), None)    # 0 can be left out
    if props is None:
        raise Gone(f"The spreadsheet has no tab {tab}: the user deleted it.")
    return {'id': props.get('sheetId', 0), 'title': props.get('title', ''),
            'rows': props.get('gridProperties', {}).get('rowCount', 1000)}


def _range(title: str, cells: str) -> str:
    return "'" + title.replace("'", "''") + "'!" + cells


def _set_up(tab: int, header: list, choices: dict) -> list:
    """A bold, frozen header row; choices: {column: [values]} shows a dropdown in that
    column (a suggestion; any text is still allowed)."""
    requests = [
        {'updateCells': {'range': {'sheetId': tab, 'startRowIndex': 0, 'endRowIndex': 1,
                                   'startColumnIndex': 0, 'endColumnIndex': len(header)},
                         'rows': _rows([header]), 'fields': 'userEnteredValue'}},
        {'updateSheetProperties': {'properties': {'sheetId': tab,
                                                  'gridProperties': {'frozenRowCount': 1}},
                                   'fields': 'gridProperties.frozenRowCount'}},
        {'repeatCell': {'range': {'sheetId': tab, 'startRowIndex': 0, 'endRowIndex': 1},
                        'cell': {'userEnteredFormat': {'textFormat': {'bold': True}}},
                        'fields': 'userEnteredFormat.textFormat.bold'}}]
    for column, values in (choices or {}).items():
        if column in header:
            i = header.index(column)
            requests.append({'setDataValidation': {
                'range': {'sheetId': tab, 'startRowIndex': 1, 'startColumnIndex': i,
                          'endColumnIndex': i + 1},
                'rule': {'condition': {'type': 'ONE_OF_LIST', 'values': [
                    {'userEnteredValue': v} for v in values]},
                    'showCustomUi': True, 'strict': False}}})
    return requests


def _named(tab: int, title: str) -> dict:
    return {'updateSheetProperties': {'properties': {'sheetId': tab, 'title': title},
                                      'fields': 'title'}}


def create_sheet(title: str, header: list, choices: dict = None) -> dict:
    """A new spreadsheet whose one tab, named title too, has this header. The Sheets
    server has no create tool: Drive's makes it."""
    sid = _mcp('drive', 'create_file', {'title': title, 'mimeType': SHEET})['id']
    tab = find_tab(sid)['id']
    _update(sid, [_named(tab, title)] + _set_up(tab, header, choices))
    return {'id': sid, 'tab': tab, 'url': sheet_url(sid, tab)}


def add_tab(sid: str, title: str, header: list, choices: dict = None) -> dict:
    """A new tab in this spreadsheet, set up in the same one batch, so a failure leaves no
    half-made tab. Its sheetId is chosen here for that; a clash is refused by Google and
    is tried again with another next time."""
    tab = random.randint(1, 2 ** 31 - 1)
    _update(sid, [{'addSheet': {'properties': {'sheetId': tab, 'title': title}}}]
            + _set_up(tab, header, choices))
    return {'id': sid, 'tab': tab, 'url': sheet_url(sid, tab)}


def copy_tab(sid: str, tab: int, to_sid: str, title: str) -> dict:
    """Copy a tab, with its rows, formatting and dropdowns, into another spreadsheet as a
    tab named title. The original stays where it was."""
    made = _inner(_mcp('sheets', 'copy_sheet_to_another_spreadsheet', {
        'spreadsheetId': sid, 'sheetId': tab, 'destinationSpreadsheetId': to_sid}))
    new = made.get('sheetId', 0)
    _update(to_sid, [_named(new, title)])
    return {'id': to_sid, 'tab': new, 'url': sheet_url(to_sid, new)}


def name_tab(sid: str, tab: int, title: str):
    _update(sid, [_named(tab, title)])


def read_sheet(sid: str, tab: int = None) -> list:
    """Every row of the tab (with none, the first), as lists of text (the header first)."""
    cells = 'A1:ZZ' if tab is None else _range(find_tab(sid, tab)['title'], 'A1:ZZ')
    return _mcp('sheets', 'get_values', {'spreadsheetId': sid, 'range': cells}).get('values', [])


def append_rows(sid: str, rows: list, tab: int = None):
    if rows:
        _update(sid, [{'appendCells': {'sheetId': find_tab(sid, tab)['id'], 'rows': _rows(rows),
                                       'fields': 'userEnteredValue'}}])


def set_cells(sid: str, cells: list, tab: int = None):
    """cells: [(row, column, value)], both counted from 1 as the sheet shows them."""
    if not cells:
        return
    tab = find_tab(sid, tab)['id']
    _update(sid, [{'updateCells': {
        'range': {'sheetId': tab, 'startRowIndex': r - 1, 'endRowIndex': r,
                  'startColumnIndex': c - 1, 'endColumnIndex': c},
        'rows': _rows([[v]]), 'fields': 'userEnteredValue'}} for r, c, v in cells])


def delete_rows(sid: str, rows: list, tab: int = None):
    """Remove these rows (counted from 1) from the tab. Google's server wants a person
    to confirm a real row delete, so everything below each one is cut and pasted a row up
    (bottom up, so the numbers hold). That is a move like a person's: formulas, references
    and formatting go with it."""
    rows = sorted(set(rows), reverse=True)
    if not rows:
        return
    tab = find_tab(sid, tab)
    _update(sid, [{'cutPaste': {
        'source': {'sheetId': tab['id'], 'startRowIndex': r, 'endRowIndex': tab['rows']},
        'destination': {'sheetId': tab['id'], 'rowIndex': r - 1, 'columnIndex': 0},
        'pasteType': 'PASTE_NORMAL'}} if r < tab['rows'] else
        {'updateCells': {'range': {'sheetId': tab['id'], 'startRowIndex': r - 1, 'endRowIndex': r},
                         'fields': 'userEnteredValue'}}             # the grid's last row: clear it
        for r in rows])


# ---- docs --------------------------------------------------------------------------------

def doc_url(did: str) -> str:
    return f"https://docs.google.com/document/d/{did}/edit"


def create_doc(title: str, text: str = '') -> dict:
    did = _mcp('drive', 'create_file', {'title': title, 'mimeType': DOC})['id']
    if text:
        append_doc(did, text)
    return {'id': did, 'url': doc_url(did)}


def append_doc(did: str, text: str):
    _mcp('docs', 'update_doc', {'documentId': did, 'requests': [
        {'insertText': {'endOfSegmentLocation': {}, 'text': text.rstrip('\n') + '\n'}}]})


def _text_of(content: list) -> str:
    out = []
    for block in content or []:
        if 'paragraph' in block:
            out.append(''.join(e.get('textRun', {}).get('content', '')
                               for e in block['paragraph'].get('elements', [])))
        elif 'table' in block:
            for row in block['table'].get('tableRows', []):
                out.append(' | '.join(_text_of(cell.get('content')).strip()
                                      for cell in row.get('tableCells', [])) + '\n')
    return ''.join(out)


def _tabs_text(tabs: list) -> list:
    """[(tab title, text)] for every tab of a doc, nested tabs included."""
    out = []
    for t in tabs or []:
        body = t.get('documentTab', {}).get('body', {}).get('content')
        out.append((t.get('tabProperties', {}).get('title', ''), _text_of(body)))
        out += _tabs_text(t.get('childTabs'))
    return out


def read_doc(did: str) -> str:
    """A doc's text. A doc with several tabs gives each under its title."""
    doc = _inner(_mcp('docs', 'read_doc', {'documentId': did}))
    tabs = _tabs_text(doc.get('tabs'))
    if not tabs and 'body' in doc:                               # a doc without tabs
        tabs = [('', _text_of(doc['body'].get('content')))]
    text = tabs[0][1] if len(tabs) == 1 else '\n'.join(f"## {t}\n{x}" for t, x in tabs)
    return re.sub(r'\n{3,}', '\n\n', text).strip()


# ---- the user's own docs and sheets, read-only (ADR 0012) --------------------------------

_ID_IN_LINK = re.compile(r'/(?:document|spreadsheets|file)/(?:u/\d+/)?d/([A-Za-z0-9_-]{20,})'
                         r'|[?&]id=([A-Za-z0-9_-]{20,})')


def file_id(text: str):
    """The file id in a Google Docs, Sheets or Drive link, or a bare id; None for a name."""
    text = (text or '').strip()
    m = _ID_IN_LINK.search(text)
    if m:
        return m.group(1) or m.group(2)
    if (re.fullmatch(r'[A-Za-z0-9_-]{40,}', text)       # a random id, not a long file name
            and len(re.findall(r'[A-Z]', text)) >= 4 and len(re.findall(r'\d', text)) >= 3):
        return text
    return None


def _file(meta: dict) -> dict:
    mime = meta.get('mimeType', '')
    return {'id': meta['id'], 'name': meta.get('title', ''), 'kind': _KINDS.get(mime, mime),
            'url': meta.get('viewUrl', ''), 'modified': (meta.get('modifiedTime') or '')[:10],
            'edited': meta.get('modifiedTime') or ''}


def find(words: str, limit: int = 8) -> list:
    """The user's Google Docs and Sheets whose name contains `words`, most recently edited
    first: [{id, name, kind, url, modified}]."""
    q = words.strip().replace('\\', '\\\\').replace("'", "\\'")
    got = _mcp('drive', 'search_files', {
        'query': f"title contains '{q}' and trashed = false "
                 f"and (mimeType = '{DOC}' or mimeType = '{SHEET}')",
        'orderBy': 'modifiedTime desc', 'pageSize': limit, 'excludeContentSnippets': True})
    return [_file(m) for m in got.get('files', [])[:limit]]


def describe(fid: str) -> dict:
    """What a file is: {id, name, kind ('doc', 'sheet' or its type), url, modified}. Gone if
    it doesn't exist or isn't shared with the user (Drive says "not found" to both)."""
    return _file(_mcp('drive', 'get_file_metadata', {'fileId': fid, 'excludeContentSnippets': True}))


def match(name_or_link: str) -> tuple:
    """(the one file a link or a name means, or None; every file that matched)."""
    fid = file_id(name_or_link)
    if fid:
        f = describe(fid)
        return f, [f]
    hits = find(name_or_link)
    exact = [h for h in hits if h['name'].strip().lower() == name_or_link.strip().lower()]
    one = hits if len(hits) == 1 else exact
    return (one[0] if len(one) == 1 else None), hits


def doc_as_pdf(did: str) -> bytes:
    """One of the user's Google Docs as Google prints it (the read-only access covers this)."""
    got = _mcp('drive', 'download_file_content',
               {'fileId': did, 'exportMimeType': 'application/pdf'})
    data = base64.b64decode(got.get('content') or '')
    if not data.startswith(b'%PDF'):
        raise Unavailable("Google didn't return a PDF")
    return data


def read_workbook(sid: str, max_rows: int = 200) -> list:
    """Every tab of a spreadsheet as [(tab title, rows)], each tab's first max_rows rows as text."""
    meta = _inner(_mcp('sheets', 'get_spreadsheet', {'spreadsheetId': sid,
                                                    'fields': ['sheets.properties.title']}))
    tabs = [t['properties']['title'] for t in meta.get('sheets', [])]
    return [(t, _mcp('sheets', 'get_values', {
        'spreadsheetId': sid, 'range': "'" + t.replace("'", "''") + f"'!A1:ZZ{max_rows}"}
    ).get('values', [])) for t in tabs]
