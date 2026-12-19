#!/bin/bash
# Move Aria from this Mac to the server, once. Run on the Mac, from anywhere in the repo,
# after deploy/server/setup.sh has run on the server. See docs/server.md (and its rollback).
#
# Stops her here first: two copies polling one Telegram bot fight (409s), two engines
# double every nudge, and a database copied mid-write can corrupt.
set -euo pipefail
HOST=${ARIA_HOST:-aria}            # an ~/.ssh/config entry for the server
NAME=${ARIA_INSTANCE:-owner}       # the server user this copy runs as
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
AGENTS=~/Library/LaunchAgents
PARKED=~/.aria-mac-services        # where the Mac's service files wait, for a rollback

# A server has no Claude login of its own: without this the brain bills the API key.
grep -q '^CLAUDE_CODE_OAUTH_TOKEN=.' .env || {
    echo "No CLAUDE_CODE_OAUTH_TOKEN in .env. In your own Terminal: claude setup-token,"
    echo "then add it to .env (see docs/server.md). Nothing has been stopped."
    exit 1
}
ssh "$HOST" "test -x /home/$NAME/aria/venv/bin/python3 || sudo test -x /home/$NAME/aria/venv/bin/python3" || {
    echo "The server isn't set up for '$NAME' yet: run deploy/server/setup.sh $NAME there first."
    exit 1
}

echo "[1/4] Stopping Aria on this Mac"
mkdir -p "$PARKED"
for plist in "$AGENTS"/com.aria.*.plist; do
    [ -e "$plist" ] || continue
    launchctl bootout "gui/$(id -u)" "$plist" 2>/dev/null || true
    mv "$plist" "$PARKED/"
done
for _ in $(seq 30); do
    pgrep -f 'telegram_bot.py|webvoice/' >/dev/null || break
    sleep 1
done
if pgrep -f 'telegram_bot.py|webvoice/' >/dev/null; then
    echo "Aria is still running on this Mac; stop it, then run this again."
    exit 1
fi

echo "[2/4] Copying her state and secrets (all git ignores, minus caches and dev-only files)"
LIST=$(mktemp)
git ls-files -o -i --exclude-standard --directory \
    | grep -vE '(^|/)__pycache__/|\.pyc$|\.DS_Store$|^venv/|^logs/|^evals/|^reports/|^\.claude/|^(core|integrations|ops)/$' \
    > "$LIST"
rsync -a -r --files-from="$LIST" --rsync-path="sudo -u $NAME rsync" . "$HOST:/home/$NAME/aria/"
rm -f "$LIST"
# The Mac's copies are usually 644; on a shared server the secrets are for this user alone.
ssh "$HOST" "sudo -u $NAME bash -c 'cd /home/$NAME/aria && chmod 600 .env credentials.json token*.json allow.json profile.json 2>/dev/null || true'"

echo "[3/4] Brain sessions start fresh there (bridged from the recent turns)"
# A session lives in the Claude Code install that ran it; the server's can't resume the Mac's.
ssh "$HOST" "sudo -u $NAME -H /home/$NAME/aria/venv/bin/python3 -" <<'PY'
import json, os
p = os.path.expanduser('~/aria/brain_sdk_state.json')
if os.path.exists(p):
    with open(p) as f:
        state = json.load(f)
    for th in state.get('threads', {}).values():
        th.pop('session_id', None)
        th.pop('session_day', None)
    with open(p, 'w') as f:
        json.dump(state, f)
PY

echo "[4/4] Starting her on the server"
ssh "$HOST" "sudo systemctl enable --now aria@$NAME aria-briefing@$NAME.timer && systemctl is-active aria@$NAME"
echo "Done. Text her. Logs: ssh $HOST sudo tail -f /home/$NAME/aria/logs/telegram_bot.log"
