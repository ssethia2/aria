"""One-time (re-)auth for the PRIMARY Google account.

Runs the OAuth browser flow with the CURRENT scope set (Gmail + Calendar, see
ADR 0006) and overwrites token.json on success. Safe to run while the bot is
up: the old token keeps working until the new one atomically replaces it — no
deletion, no race with the engine's Gmail polling.

Run once after pulling a scope change: `python3 auth_google.py`
Connect Google Sheets and Docs (a separate token, ADR 0011): `python3 auth_google.py --files`
"""
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

from skills.email_manager import SCOPES

BASE = os.path.dirname(__file__)


def files():
    """Connect Google Sheets and Docs (ADR 0011): a token of its own, scope drive.file, so
    she reaches only the files she creates. Gmail's token is not touched."""
    from skills import google_files
    creds_path = os.path.join(BASE, 'credentials.json')
    if not os.path.exists(creds_path):
        print("Error: credentials.json not found!")
        return
    print("Opening browser to connect Google Sheets and Docs, with one permission:")
    print("  - drive.file: only the files Aria creates, nothing else in your Drive")
    flow = InstalledAppFlow.from_client_secrets_file(creds_path, google_files.SCOPES)
    creds = flow.run_local_server(port=0)
    import token_store
    token_store.atomic_write_text(google_files.TOKEN_PATH, creds.to_json())
    print("✅ token_files.json saved — Sheets and Docs are connected.")


def main():
    if '--files' in sys.argv[1:]:
        return files()
    creds_path = os.path.join(BASE, 'credentials.json')
    token_path = os.path.join(BASE, 'token.json')
    if not os.path.exists(creds_path):
        print("Error: credentials.json not found!")
        return

    print("Opening browser to (re-)authorize the PRIMARY Google account with scopes:")
    for s in SCOPES:
        print(f"  - {s}")
    flow = InstalledAppFlow.from_client_secrets_file(creds_path, SCOPES)
    creds = flow.run_local_server(port=0)

    import token_store
    token_store.atomic_write_text(token_path, creds.to_json())   # never leaves it empty
    print(f"✅ token.json updated — Gmail keeps working, Calendar is now connected.")


if __name__ == '__main__':
    main()
