"""Google Sheets and Docs that Aria creates, and nothing else in their Drive (ADR 0011).

The one place a Sheets, Docs or Drive client is built, as get_gmail_service() is for
Gmail. Its token is its own (token_files.json, scope drive.file): drive.file reaches only
the files this app created, so she can't open, list or change anything else the user keeps in
Drive, and nothing here can touch Gmail or Calendar. Connect it once with
`python3 auth_google.py --files`; until then `connected()` is False and callers keep their
tables locally (tables.py).

Cells are written RAW, never parsed: text from their mail lands in these sheets, and a cell
that begins with "=" must stay text, not become a formula.
"""
import os
import re

SCOPES = ['https://www.googleapis.com/auth/drive.file']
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


def _creds():
    from google.oauth2.credentials import Credentials
    if not connected():
        raise NotConnected("Google Sheets and Docs aren't connected yet.")
    try:
        creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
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


def _service(api: str, version: str):
    """A fresh client per call: these clients aren't thread-safe, and the engine's thread
    and a chat turn may both write at once. The discovery documents ship with the library,
    so building one costs no request."""
    from googleapiclient.discovery import build
    return build(api, version, credentials=_creds(), cache_discovery=False)


def _call(request):
    """Run one API request, turning Google's failures into the three that callers handle."""
    from googleapiclient.errors import HttpError
    try:
        return request.execute(num_retries=2)
    except HttpError as e:
        status = getattr(e.resp, 'status', 0)
        if status == 404:
            raise Gone("That file no longer exists.") from e
        if status in (401, 403):
            raise NotConnected(f"Google refused access ({status}): {e}") from e
        raise Unavailable(f"Google returned {status}.") from e
    except (OSError, TimeoutError) as e:
        raise Unavailable(f"Google didn't answer: {e}") from e


def column_letter(n: int) -> str:
    """1 → A, 27 → AA."""
    out = ''
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


# ---- sheets ------------------------------------------------------------------------------

def create_sheet(title: str, header: list, choices: dict = None) -> dict:
    """A new spreadsheet with a bold, frozen header row. choices: {column: [values]} shows a
    dropdown in that column (a suggestion; any text is still allowed)."""
    sheets = _service('sheets', 'v4')
    made = _call(sheets.spreadsheets().create(
        body={'properties': {'title': title},
              'sheets': [{'properties': {'gridProperties': {'frozenRowCount': 1}}}]},
        fields='spreadsheetId,spreadsheetUrl,sheets.properties.sheetId'))
    sid, tab = made['spreadsheetId'], made['sheets'][0]['properties']['sheetId']
    _call(sheets.spreadsheets().values().update(
        spreadsheetId=sid, range='A1', valueInputOption='RAW', body={'values': [header]}))
    requests = [{'repeatCell': {
        'range': {'sheetId': tab, 'startRowIndex': 0, 'endRowIndex': 1},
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
    _call(sheets.spreadsheets().batchUpdate(spreadsheetId=sid, body={'requests': requests}))
    return {'id': sid, 'url': made['spreadsheetUrl']}


def read_sheet(sid: str) -> list:
    """Every row of the first tab, as lists of text (the header first)."""
    got = _call(_service('sheets', 'v4').spreadsheets().values().get(
        spreadsheetId=sid, range='A1:ZZ', valueRenderOption='FORMATTED_VALUE'))
    return got.get('values', [])


def append_rows(sid: str, rows: list):
    _call(_service('sheets', 'v4').spreadsheets().values().append(
        spreadsheetId=sid, range='A1', valueInputOption='RAW',
        insertDataOption='INSERT_ROWS', body={'values': rows}))


def set_cells(sid: str, cells: list):
    """cells: [(row, column, value)], both counted from 1 as the sheet shows them."""
    if not cells:
        return
    data = [{'range': f"{column_letter(c)}{r}", 'values': [[v]]} for r, c, v in cells]
    _call(_service('sheets', 'v4').spreadsheets().values().batchUpdate(
        spreadsheetId=sid, body={'valueInputOption': 'RAW', 'data': data}))


def delete_rows(sid: str, rows: list):
    """Delete these rows (counted from 1) from the first tab."""
    sheets = _service('sheets', 'v4')
    meta = _call(sheets.spreadsheets().get(spreadsheetId=sid,
                                           fields='sheets.properties.sheetId'))
    tab = meta['sheets'][0]['properties']['sheetId']
    requests = [{'deleteDimension': {'range': {'sheetId': tab, 'dimension': 'ROWS',
                                               'startIndex': r - 1, 'endIndex': r}}}
                for r in sorted(set(rows), reverse=True)]       # bottom up: no shifting
    if requests:
        _call(sheets.spreadsheets().batchUpdate(spreadsheetId=sid, body={'requests': requests}))


# ---- docs --------------------------------------------------------------------------------

def doc_url(did: str) -> str:
    return f"https://docs.google.com/document/d/{did}/edit"


def create_doc(title: str, text: str = '') -> dict:
    made = _call(_service('docs', 'v1').documents().create(body={'title': title}))
    if text:
        append_doc(made['documentId'], text)
    return {'id': made['documentId'], 'url': doc_url(made['documentId'])}


def append_doc(did: str, text: str):
    _call(_service('docs', 'v1').documents().batchUpdate(documentId=did, body={'requests': [
        {'insertText': {'endOfSegmentLocation': {}, 'text': text.rstrip('\n') + '\n'}}]}))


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


def read_doc(did: str) -> str:
    doc = _call(_service('docs', 'v1').documents().get(documentId=did))
    return re.sub(r'\n{3,}', '\n\n', _text_of(doc.get('body', {}).get('content'))).strip()
