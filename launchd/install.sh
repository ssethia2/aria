#!/bin/bash
# Install Aria's macOS services for THIS copy: the Telegram bot (starts at login, restarts on
# crash) and the morning briefing (checks every 15 minutes, sends once a day at BRIEFING_TIME).
#   bash launchd/install.sh              # bot + briefing
#   bash launchd/install.sh --webvoice   # also the browser/phone voice client
# Re-running is safe: each service is reloaded with the current files.
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
mkdir -p "$AGENTS" "$DIR/logs"

NAMES="com.aria.telegram-bot com.aria.morning-briefing"
[ "${1:-}" = "--webvoice" ] && NAMES="$NAMES com.aria.webvoice"

for NAME in $NAMES; do
    sed "s|__ARIA_DIR__|$DIR|g" "$DIR/launchd/$NAME.plist" > "$AGENTS/$NAME.plist"
    launchctl bootout "$DOMAIN/$NAME" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$AGENTS/$NAME.plist"
    echo "✅ $NAME"
done
echo "Logs: $DIR/logs. Stop a service with: launchctl bootout $DOMAIN/<name>"
