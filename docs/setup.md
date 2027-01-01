# Setup & configuration

Aria runs on your own machine with your own keys. The fastest path is `bash setup.sh` (creates the venv, installs deps, runs a guided setup, and prints a health check). The setup asks for your keys, then a few things about you: what she should call you, your pronouns, your home city (for your time zone and the weather), when the morning briefing comes, your quiet hours, and whether you like brief or detailed replies. Re-run `python3 setup_wizard.py` anytime to change them. This page is the full reference.

## Requirements

- Python 3.10+
- An **Anthropic API key** ([console.anthropic.com](https://console.anthropic.com))
- A **Telegram bot** (free, via [@BotFather](https://t.me/BotFather))
- Optional, per feature: a Gemini key, Google OAuth credentials *or* an email app password, a Home Assistant token, etc.

## What it costs

- **Anthropic.** Her background work (screening mail, the nudges, the briefing, the job scout) runs on the API. At one heavy user's volume it came to about **$11 a month**. Chat comes on top. With a Claude Pro or Max plan, set `ARIA_BRAIN=subscription` (see `.env.example`) and your chat runs on the plan instead of the API, as do the few bigger background jobs (the briefing, nightly memory, checking what is already handled), which are about three quarters of that $11. Otherwise chat is billed too: expect roughly as much again or more for daily use, depending on how much you talk to her. Ask her "what have you spent this month?" to see it.
- **The backup model**, for when Claude is down: set `TINFOIL_API_KEY` for an open model on hardware its operator can't read (cents), or `GEMINI_API_KEY` for Google's free tier, which may use what it is sent. Memory search runs on your own machine and needs neither.
- **Or everything on a private model.** Set `TINFOIL_API_KEY` and `ARIA_MODEL=tinfoil/deepseek-v4-1-flash`, and an open model on hardware its operator can't read does all of her work, chat included, with no Anthropic key needed. It is billed by the token: expect roughly $15 to $25 a month for one heavy user. She is a little less sharp than on Claude. See [ADR 0018](adr/0018-one-sealed-model-for-everything.md).
- **A machine that stays on.** Your own Mac or a Raspberry Pi costs nothing extra. A small cloud server (2 GB of memory is enough) is about $15 a month.

## The three required values

Aria starts with just these; everything else degrades off cleanly until configured.

| Value | Where it comes from |
|---|---|
| `TELEGRAM_BOT_TOKEN` | @BotFather → `/newbot` |
| `ANTHROPIC_API_KEY` | console.anthropic.com (not needed with `ARIA_MODEL`, see above) |
| `TELEGRAM_ALLOWED_CHAT_ID` | Auto-discovered: run the bot, message it once in "setup mode", it replies with your id |

Run `venv/bin/python3 healthcheck.py` anytime to see exactly what's configured and what's missing.

## Telegram

1. Create a bot with [@BotFather](https://t.me/BotFather), copy the token into `.env` as `TELEGRAM_BOT_TOKEN`.
2. `venv/bin/python3 telegram_bot.py`, then message your bot. With no allowlist set it runs in **setup mode** and replies with your chat id.
3. Put that id in `.env` as `TELEGRAM_ALLOWED_CHAT_ID` (comma-separate for multiple) and restart. Only allowlisted chats are served — **required**, since anyone who finds the bot could otherwise message it, and Aria can read your email.

Long-polling means **no public endpoint, port, or tunnel** — it runs anywhere, reachable from your phone.

## Email — pick one path

**Easy (no Google Cloud project):** enable 2-step verification on your email, create an **app password**, and set `EMAIL_APP_PASSWORD` (+ `USER_EMAIL`) in `.env`. Works with Gmail, Fastmail, iCloud — any IMAP/SMTP host (`IMAP_HOST`/`SMTP_HOST` default to Gmail). Covers inbox triage, briefing send, and reply drafts.

**Richer (Gmail API):** a Google sign-in (see [Google sign-in](#google-sign-in-gmail-calendar-sheets) below). Adds Calendar, Sheets and Docs, the picture of what's in motion from your mail, newsletter aggregation, carrier package search, and label-based triage. Leave `EMAIL_APP_PASSWORD` blank to use this path.

> **Security:** Aria can only *send* to addresses on an allowlist (`allow.json`, or `USER_EMAIL` as a fallback), and the OAuth scopes are deliberately `gmail.modify` + `gmail.send` — it can label and archive but **cannot permanently delete** mail. See [ADR 0003](adr/0003-gmail-scope-restriction.md).

## Google sign-in (Gmail, Calendar, Sheets)

Aria signs in to Google as an app you own, in a Google Cloud project of your own. It's free, takes about 15 minutes once, and no one else's app ever holds your mail.

1. **Make a project** at [console.cloud.google.com](https://console.cloud.google.com) (any name, e.g. "Aria").
2. **Turn on the APIs** (APIs & Services → Library): **Gmail API** and **Google Calendar API**; for tables and docs also **Google Sheets API**, **Google Docs API** and **Google Drive API**, and their MCP services: **Google Sheets MCP API**, **Google Docs MCP API** and **Google Drive MCP API** (`sheetsmcp`, `docsmcp`, `drivemcp`.googleapis.com).
3. **Set up the sign-in screen** (Google Auth Platform, or "OAuth consent screen"): audience **External**, app name "Aria", your email as the support and developer contact. Add your own Gmail address as a **test user**.
4. **Publish it.** Under Audience, press **Publish app** so it reads *In production*. This matters: while an app is in *Testing*, Google ends its sign-ins after **7 days**, and Aria would lose your mail every week. A published personal app needs no review from Google; at sign-in Google warns that the app isn't verified (it's yours, so continue: **Advanced → Go to Aria**).
5. **Make the key**: Clients (or Credentials) → Create client → **Desktop app** → download the JSON, save it in the Aria folder as `credentials.json`. For Sheets and Docs, open the client again and tick **Use this client for an AI-powered agent**: Google's MCP servers reject a client without it (ADR 0013).
6. **Sign in**: `python3 auth_google.py` opens a browser; the sign-in is saved as `token.json`. For Sheets and Docs, also `python3 auth_google.py --files` (`token_files.json`).

Running Aria on a server? Sign in on your own computer and copy the token files up (see [server.md](server.md)): a server has no browser.

## Calendar

With the Gmail-API path set up (`auth_google.py` requests the calendar scopes too), tell Aria *"set up my calendars"* in chat — it lists your calendars and you pick which is shared. Calendar create/edit/delete then work. (The Google Cloud project must have the **Calendar API** enabled.)

**Sheets and Docs (optional):** enable the **Google Sheets**, **Google Docs** and **Google Drive** APIs and their three MCP services in the same Google Cloud project, mark the sign-in client as an AI-powered agent (step 5 above), then run `python3 auth_google.py --files`. Aria reaches them through Google's Workspace MCP servers, as Google asks AI agents to (ADR 0013). It asks Aria to create sheets and docs and change only the ones she made (`drive.file`), and to read, never change, your own Google Docs and Sheets, finding them by name (ADR 0011, 0012). She can't edit, share or delete anything of yours, or open other files in your Drive. The tables she keeps (your job applications, anything you ask her to track) then live in Google Sheets you can open and edit; until you connect, she keeps them locally and moves them over the first time she uses them after.

## Optional features

| Feature | Config |
|---|---|
| Semantic memory + LLM fallback | `GEMINI_API_KEY` ([aistudio.google.com/apikey](https://aistudio.google.com/apikey)) |
| Smart home (Matter via Home Assistant) | `HA_URL`, `HA_TOKEN` |
| Smart home on a Mac, no Home Assistant (Apple Shortcuts) | In the Shortcuts app, build Shortcuts named with the `Aria` prefix (e.g. `Aria Lights Off`) using the **Control Home** action; approve the one-time Home-access prompt on first run. Optional `ARIA_SHORTCUT_PREFIX`. Runs scenes only — no device-state reads. |
| External dead-man's-switch | `HEARTBEAT_URL` (a [healthchecks.io](https://healthchecks.io) ping URL; period ~20m, grace ~10m) |
| iMessage interface (macOS) | `IMESSAGE_ALLOWED_HANDLES` + Full Disk Access & Automation→Messages — see [imessage.md](imessage.md). Run only one engine-hosting interface at a time. |
| Local voice REPL (`voice.py`) | `pip install sounddevice`; `ARIA_WHISPER_MODEL` = `base` (default) or `tiny` (slower CPUs / Pi) for STT size |
| Realtime voice (`voice_live.py`, `webvoice/`) | `GEMINI_API_KEY` (powers Gemini Live); optional `ARIA_LIVE_MODEL` to override the model. `webvoice/run.sh` + a tunnel serves it to your phone (PWA); for always-on hosting see [webvoice/deploy/HOSTING.md](../webvoice/deploy/HOSTING.md). |
| Voice barge-in on speakers (optional) | `brew install speexdsp` for echo cancellation in `voice_live.py --aec`; otherwise headphones (`--duplex`) or the default mic-gate |
| Disable the proactivity engine | `ARIA_ENGINE_DISABLED=1` |
| Briefing time | `BRIEFING_TIME=08:00`, `BRIEFING_TZ=America/New_York` (blank = host time; the agenda always reads in host time) |
| Quiet hours | `QUIET_HOURS=23-8`: messages that can wait are held between these hours and arrive together in the morning |
| Netflix Household automation | second Gmail account: `python3 auth_netflix.py` → `token_netflix.json` |

See [`.env.example`](../.env.example) for the annotated list.

## Running it as a service

**macOS (launchd):** `launchd/` has two agents — the bot (starts at login, auto-restarts on crash) and the briefing (`BRIEFING_TIME` in `BRIEFING_TZ`, default 08:00 host time; fires on wake if the machine was asleep). One command installs both for this copy, wherever you cloned it:
```bash
bash launchd/install.sh              # add --webvoice for the voice web client too
```
Logs land in `logs/`. Don't also run `telegram_bot.py` manually — two pollers on one token cause Telegram 409 conflicts.

**A server (systemd):** see [server.md](server.md): per-person copies, setup, moving an existing install off the Mac, and shipping updates.

**Raspberry Pi / Linux (systemd):** see [pi-migration.md](pi-migration.md) — `pi/` has the units and `setup_pi.sh`, plus the state-transfer checklist for moving an existing install onto an always-on host.

## Reliability

Run `python3 healthcheck.py` to validate the whole system (secrets, email auth, memory, databases, engine freshness, whether the briefing ran, disk; non-zero exit on failure). The bot self-checks on boot and Telegrams you if it restarted broken; the engine's `HealthMonitor` alerts when something turns FAIL; and `HEARTBEAT_URL` covers a full host-down. See [architecture.md](architecture.md#reliability-healthcheckpy--heartbeatpy).
