#!/bin/bash
# Prepare a fresh Ubuntu 24.04 server to run one person's Aria. Run ON THE SERVER as the
# default sudo user:   bash setup.sh <name>
#
# <name> is the Linux user that copy runs as. Each person gets their own: their state and
# secrets live in /home/<name>/aria, which no other copy can read. Installs everything but
# starts nothing; state comes first (deploy/move_in.sh, or a fresh .env). See docs/server.md.
set -euo pipefail
NAME=${1:?usage: setup.sh <name>}
REPO=${ARIA_REPO:-https://github.com/ssethia2/aria.git}
APP=/home/$NAME/aria

echo "[1/5] System packages (security updates install themselves: unattended-upgrades)"
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -yq \
    python3-venv python3-pip git sqlite3 rsync unattended-upgrades

echo "[2/5] Swap (Chromium or a Whisper model on top of the bot can outgrow 2 GB)"
if ! swapon --show | grep -q .; then
    sudo fallocate -l 2G /swapfile
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile >/dev/null
    sudo swapon /swapfile
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "[3/5] User $NAME, home readable by no one else"
id "$NAME" &>/dev/null || sudo adduser --disabled-password --gecos "" "$NAME" >/dev/null
sudo chmod 700 "/home/$NAME"

echo "[4/5] Code, Python env, Chromium, Claude Code (the subscription brain's CLI)"
sudo -u "$NAME" -H bash -euo pipefail -c "
    [ -d '$APP/.git' ] || git clone -q '$REPO' '$APP'
    cd '$APP' && mkdir -p logs
    [ -d venv ] || python3 -m venv venv
    venv/bin/pip install -q --upgrade pip
    venv/bin/pip install -q -r requirements.txt
    venv/bin/python -m playwright install chromium
    [ -x ~/.local/bin/claude ] || curl -fsSL https://claude.ai/install.sh | bash
"
sudo "$APP/venv/bin/python" -m playwright install-deps chromium >/dev/null

echo "[5/5] systemd units (templates: one instance per person)"
sudo cp "$APP"/deploy/server/aria@.service \
        "$APP"/deploy/server/aria-briefing@.service \
        "$APP"/deploy/server/aria-briefing@.timer /etc/systemd/system/
sudo systemctl daemon-reload

cat <<EOF

Ready, nothing started. Next (docs/server.md):
  - from the Mac: deploy/move_in.sh   (stops Aria there, copies her state here, starts her)
  - or for a new person: write $APP/.env, then
        sudo systemctl enable --now aria@$NAME aria-briefing@$NAME.timer
EOF
