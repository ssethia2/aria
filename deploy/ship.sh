#!/bin/bash
# Ship GitHub main to the server and restart Aria. Run on the Mac after pushing.
#   deploy/ship.sh                       # every copy on the server
#   deploy/ship.sh owner                 # just one
# The Mac's launchctl kickstart is this, now that she lives on the server (docs/server.md).
set -euo pipefail
HOST=${ARIA_HOST:-aria}
NAMES=${*:-$(ssh "$HOST" "systemctl list-units --all --plain --no-legend 'aria@*.service' \
                        | sed -E 's/^aria@([^.]+)\.service.*/\1/'")}
for NAME in $NAMES; do
    echo "== $NAME"
    ssh "$HOST" "set -e
        sudo -u $NAME -H git -C /home/$NAME/aria pull -q --ff-only
        sudo -u $NAME -H /home/$NAME/aria/venv/bin/pip install -q -r /home/$NAME/aria/requirements.txt
        sudo systemctl restart aria@$NAME
        systemctl is-active aria@$NAME"
done
