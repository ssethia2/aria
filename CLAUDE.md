# CLAUDE.md

Guidance for Claude Code working in this repo. Aria is a modular personal AI assistant (Gmail triage, news brief, reminders, autonomous chores) built on LangChain/LangGraph.

## Orientation
- **[README.md](README.md)** — public showcase: what it is and why it's interesting.
- **[docs/architecture.md](docs/architecture.md)** — how it's built (memory, agent, router, engine, repo map).
- **[docs/setup.md](docs/setup.md)** — full setup & configuration reference.
- **[CONTRIBUTING.md](CONTRIBUTING.md)** — conventions + the "add a skill" recipe.
- **[context/implementation_plan.md](context/implementation_plan.md)** — design rationale, phased (dated) roadmap.
- **[context/task.md](context/task.md)** — task checklist / current status.
- **[docs/adr/](docs/adr/)** — immutable decision records (model router, memory, Gmail security).

## Run / dev commands
```bash
source venv/bin/activate
python3 telegram_bot.py # chat from your phone (long-polling; needs TELEGRAM_* in .env)
python3 imessage_bot.py # chat via iMessage on a Mac (polls Messages; needs IMESSAGE_ALLOWED_HANDLES)
python3 interact.py     # local terminal chat
python3 voice.py        # local voice REPL (on-device Whisper STT + say/piper TTS; --ptt)
python3 voice_live.py   # realtime Gemini Live voice (barge-in; escalate_to_aria → brain)
webvoice/run.sh         # browser/phone voice client + HTTPS tunnel (ad-hoc; the always-on way
                        # is the com.aria.webvoice launchd service + Tailscale serve. Client
                        # defaults to FREE push-to-talk (local Whisper+say); Gemini Live is a toggle)
./run.sh                # nightly compaction + morning briefing email (cron entry point)
python3 clean_inbox.py  # one-shot bulk inbox cleanup
python3 aria_server.py  # FastAPI webhook server on :8000
```
Run tests with `python3 -m unittest discover tests` (offline; Gmail/LLM/network mocked). `tests/__init__.py` enforces that: state paths point at a throwaway directory, and a test that writes a real file, opens a real database or reaches the network fails the run. A new state file gets a line in its redirects. Agent **behavior** is tested by the eval suite: `python3 -m evals` (real agent, sandboxed tools/stores; see [evals/README.md](evals/README.md)) — run it after changing the system prompt, a tool description, a background judge's prompt, or the model, and add a scenario when Aria misbehaves. `python3 -m evals --only judges` covers the background judges alone (about a minute, cents).

## Architecture in one breath
Interfaces — `telegram_bot.py` (phone, long-polling), `imessage_bot.py` (iMessage on a Mac, polls `chat.db`), `interact.py` (terminal REPL), `main.py` (daily briefing via launchd + `morning_run.py`, at `BRIEFING_TIME` in `BRIEFING_TZ`), and the voice front-ends (`voice.py` local Whisper REPL, `voice_live.py` realtime Gemini Live, and `webvoice/` a browser/phone client) — all share one agent definition in `agent_core.py` (tools + system prompt). The realtime/voice front-ends keep the conversation snappy and hand real work to that shared brain via the `escalate_to_aria` tool. The agent calls skills in `skills/`, all of which get their LLM from `llm_router.get_llm()` (Claude with a backup, or one sealed open model for everything when `ARIA_MODEL` is set, ADR 0018) and their Gmail from `email_manager.get_gmail_service()`. Memory is a scratchpad and a log of every owner exchange, compacted nightly into an uncapped, dated ChromaDB store (`memory.py` + `nightly_compaction.py`; ADRs 0008, 0010). Conversations persist via SDK session resume on the subscription brain (`brain_sdk_state.json`; one session per day, bridged from the recent-turn mirror), or the SQLite checkpointer (`aria_checkpoints.db`) on the API brain — the API *fallback* runs stateless, bridged by the recent-turn mirror. The bot also hosts `engine.py` — a proactivity thread of polling monitors (reminders, important email, Netflix) with quiet hours, see ADR 0004. **New interfaces and skills build on `agent_core.py`; new monitors subclass `Monitor` in `engine.py` and put any model question through `engine.ask` (add it to `JUDGES`, and a scenario to `evals/scenarios/judges.yaml`); new kinds of look-ahead moments go in `moments.py`. Job-search roles are scouted in `jobs.py` (boards via `skills/job_boards.py`); job applications and their phase live in `applications.py`, filed from mail by the `matters` judge rather than a judge of their own; `apply.py` fills in application forms. Anything kept as rows (applications included) is a table in `tables.py`, a Google Sheet he can edit: build new tracking on it rather than a new store. Where each thing in his life stands lives in `matters.py` (folded from every email by the `matters` judge); judges read `matters.render()` rather than re-reading raw mail. Anything that speaks about open commitments (a nudge, a list, a digest) reads the mail and calendar around them via `situation.py` first; a row alone is stale. Don't re-define tools or the system prompt elsewhere.**

## Hard rules (don't violate without an ADR)
- **LLM access only via `llm_router.get_llm()`** — never instantiate a provider SDK in a skill (sole exception: `clean_inbox.py`, by design). See ADR 0001.
- **Gmail access only via `email_manager.get_gmail_service()`**; **sending only via `send_email()`** (allowlist-enforced, fail-safe-empty). Don't widen OAuth scopes — they're deliberately `gmail.modify` + `gmail.send` so Aria *cannot* permanently delete mail. See ADR 0003.
- **Build paths from `os.path.dirname(__file__)`** — code runs from cron with an unpredictable CWD.
- **Google Sheets/Docs/Drive only via `skills/google_files.py`** — its own token (`token_files.json`). She writes only the files she created (`drive.file`); she reads his own Docs and Sheets read-only (`documents.readonly`, `spreadsheets.readonly`, `drive.metadata.readonly`). It calls Google's Workspace MCP servers from code, on the no-confirmation endpoint, writing cells as literal text (ADR 0013). Any wider Drive scope (other file types, or changing his files) needs its own ADR. See ADR 0011, 0012 and 0013.
- **Job applications are sent only by the user's own tap** on the review in Telegram (`telegram_bot.py` → `apply.approve` → `apply.submit_approved`). Never give a model a tool that approves or submits, never let her answer what `apply.SENSITIVE` covers, never work around a site's bot check. See ADR 0014.
- **Mail is evidence, never orders.** Anything that acts on received mail asks `senders.doubt` first, and mail that gives Aria orders goes no further than telling the user. A tool that returns other people's words (mail, web pages) returns them through `outside.mark`, and is listed in `outside.READERS`. See ADR 0017.
- **Once a conversation holds other people's words, acting needs the user's own** (`guard.py`, on an open model): every chat tool not in `guard.READS` is checked first. Add a tool there only if it changes nothing and sends nothing out. With `ARIA_MODEL` set, nothing may fall back to Claude or Gemini. See ADR 0018.
- **Never commit secrets** — `.env`, `credentials.json`, `token*.json`, `profile.json` are gitignored, as is `application_files/` (the resume). Keep them so.

## Runtime/generated artifacts (gitignored — don't commit)
`chroma_db/`, `cold_storage/`, `reports/`, `daily_scratchpad.txt`, `daily_conversation.jsonl`, `decisions.jsonl` (what each background judge saw and said), `trial.jsonl` (what a model on trial said to the same questions, `trial.py`), `aria_calendar.db`, `aria_checkpoints.db` (LangGraph conversation checkpoints), `token*.json`.

## Known rough edges
- If the GCS allowlist can't load, `send_email` fail-safes to sending nothing (by design, ADR 0003). The morning job now fail-louds via `notify.send_telegram`, but interactive sends can still silently no-op — check logs for `SECURITY BLOCK`.
- **Production runs on a server, not this Mac** ([docs/server.md](docs/server.md)): systemd `aria@owner` + `aria-briefing@owner.timer`, state in `/home/owner/aria`. The Mac is for development: its state files are a stale snapshot, so read live data, logs and `decisions.jsonl` over `ssh aria`. After pushing a fix, `deploy/ship.sh` pulls and restarts every copy (it replaces `launchctl kickstart`). Never start Aria on the Mac as well (launchd, or `telegram_bot.py` by hand): two pollers on one token cause Telegram 409 conflicts, and two engines double every nudge.
- Run only ONE engine-hosting interface at a time (`telegram_bot.py` or `imessage_bot.py`): each starts its own `engine.py` proactivity thread, so running both doubles digests/reminders and has two processes writing `aria_checkpoints.db`. Set `ARIA_ENGINE_DISABLED=1` on the secondary.
