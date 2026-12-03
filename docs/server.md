# Running Aria on a server

Aria runs as a long-lived Telegram bot (with the proactivity engine inside it) plus a
morning-briefing timer. On a server each person gets their own **copy**: a Linux user,
with the code, state and secrets in `/home/<name>/aria` (mode 700), and their own
instances of two systemd templates:

| Unit | What it is |
|---|---|
| `aria@<name>.service` | `telegram_bot.py`: chat + engine. Restarts itself on a crash. |
| `aria-briefing@<name>.timer` | Every 15 min runs `morning_run.py`, which sends the briefing once a day at `BRIEFING_TIME`. |

Nothing listens on the network: Telegram is long-polling, so the server only needs SSH in.

## What differs from the Mac

- **The clock.** The Mac moves its time zone when he travels; a server stays in its data
  centre's. The units set `ARIA_HOSTED=1`, and `clock.py` then keeps the zone of where he
  last said he is (the profile's `location` → `timezone`, saved by `update_memory`). Tell
  Aria where you are when you land somewhere new. The weather never uses the server's IP.
- **Mac-only skills go quiet:** Apple Shortcuts home control (`home_shortcuts.py`),
  voice-note *replies* (macOS `say`; replies come back as text), iMessage. The browser
  voice client (`webvoice/`) isn't moved by these scripts.
- **The subscription brain** needs a token, as the server has no Claude login:
  `CLAUDE_CODE_OAUTH_TOKEN` in `.env`, from `claude setup-token`. Without it, chat bills the
  API key, and Aria alerts you that it is doing so.

## 1. The machine

Any Ubuntu 24.04 box with 2 GB RAM or more (the setup adds 2 GB swap). On AWS: a `t3.small`,
a 30 GB encrypted gp3 root volume, IMDSv2 required, and a security group that allows only
SSH (22) in. Give it an `~/.ssh/config` entry named `aria` on the Mac; the scripts use that
name (`ARIA_HOST` overrides it).

## 2. Set it up (on the server)

```bash
curl -fsSLO https://raw.githubusercontent.com/ssethia2/aria/main/deploy/server/setup.sh
bash setup.sh owner          # one Linux user per person; "owner" is the default copy
```
Installs packages, swap, the user, the code and venv, Chromium, and Claude Code, then the
units. It starts nothing.

## 3. The subscription token (on the Mac, in your own Terminal)

```bash
claude setup-token                        # prints a long-lived token
read -rs T && echo "CLAUDE_CODE_OAUTH_TOKEN=$T" >> .env && unset T   # paste, Enter
```
Do this in your own Terminal, never through an assistant, so the token is not shown on screen.

## 4. Move in (on the Mac)

```bash
deploy/move_in.sh
```
Stops Aria on the Mac (its launchd files are parked in `~/.aria-mac-services`), copies
every git-ignored state file and secret to the server, starts new brain sessions there
(bridged from the recent turns), and starts both units.

## Day to day

```bash
git push && deploy/ship.sh                           # pull, install, restart every copy
ssh aria sudo tail -f /home/owner/aria/logs/telegram_bot.log
ssh aria systemctl status aria@owner
```
The Mac stays the development machine: tests and evals run there, against sandboxes.
Its own state files are a stale snapshot from the day of the move.

A Google sign-in needs a browser, so it happens on the Mac and the token is copied up. For
Sheets and Docs (ADR 0011):
```bash
python3 auth_google.py --files                       # on the Mac: browser sign-in
rsync --chmod=F600 --rsync-path="sudo -u owner rsync" token_files.json aria:/home/owner/aria/
```

## Rollback to the Mac

```bash
ssh aria sudo systemctl disable --now aria@owner aria-briefing@owner.timer
rsync -a --rsync-path="sudo -u owner rsync" aria:/home/owner/aria/ . \
      --include='*.json' --include='*.jsonl' --include='*.db*' --include='*.txt' \
      --include='chroma_db/***' --exclude='*'        # bring her newer state back
mv ~/.aria-mac-services/*.plist ~/Library/LaunchAgents/
for p in ~/Library/LaunchAgents/com.aria.*.plist; do launchctl bootstrap gui/$(id -u) "$p"; done
```
Never run both: two bots on one Telegram token fight, and two engines double every nudge.
