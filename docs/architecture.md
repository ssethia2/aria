# Architecture

How Aria is put together, for anyone reading the code. For *why* specific choices were made, see the [decision records](adr/).

## Shape

Several thin **interfaces** share one agent; the agent calls **skills**; a background **engine** runs autonomous monitors; everything gets its model from one **router**.

| Layer | Files | Role |
|---|---|---|
| Interfaces | `telegram_bot.py`, `imessage_bot.py`, `interact.py`, `main.py` | Telegram (text+voice notes), iMessage (Mac), terminal REPL, scheduled briefing |
| Voice | `voice.py`, `voice_live.py`, `webvoice/` | On-device Whisper REPL; realtime Gemini Live (barge-in); browser/phone client — all hand off to the agent via `escalate_to_aria` |
| Agent | `agent_core.py` | One definition of tools + system prompt, shared by all interfaces |
| Skills | `skills/` | Modular capabilities, each exposing LangChain tools |
| Engine | `engine.py` | Polling monitors that act without being asked |
| Memory | `memory.py`, `people.py`, `nightly_compaction.py` | scratchpad + dated semantic memory + people model |
| Model access | `llm_router.py` | Tiered, fallback-aware model factory |

New interfaces and skills build on `agent_core.py`; new monitors subclass `Monitor` in `engine.py`. Tools and the system prompt are defined once, in `agent_core.py`, never duplicated.

## The model router (`llm_router.py`)

`get_llm(tier=...)` returns a LangChain chat model with a built-in fallback chain (LangChain `.with_fallbacks()`), so a rate-limit or outage degrades instead of breaking. Four tiers map model strength to task:

- **heavy** — Opus 5.5 → Sonnet 5.5 → backup — the owner's API chat agent (the subscription brain's stand-in, so the same model) and the browser
- **standard** — Sonnet 5.5 → Opus 5.5 → backup — guests' chat agent, drafting applications, photos
- **daily** — Sonnet 5.5 on the owner's Claude subscription → the standard chain — the few bigger background jobs a day: the briefing, nightly compaction, reconcile (ADR 0015). Without `ARIA_BRAIN=subscription` it is the standard tier
- **light** — Haiku 5.5 → backup — the background judges (email screening, heads-ups, nudges, reflections) and the chat fast path

The backup is an open model on sealed hardware (Tinfoil) when `TINFOIL_API_KEY` is set, over a connection that checks the hardware's proof before anything is sent and fails if it can't; without that key it is Gemini's free tier ([ADR 0016](adr/0016-sealed-or-local-never-a-free-tier.md)). Or one open model can do all of it, chat included: set `ARIA_MODEL=tinfoil/deepseek-v4-1-flash`, and every tier becomes that model with a second sealed one behind it, and neither Claude nor Gemini anywhere. Chat then runs in `brain_open.py`, and once a conversation holds other people's words, `guard.py` checks each thing she is about to do against what the user asked for, before it is done ([ADR 0018](adr/0018-one-sealed-model-for-everything.md)). To try another model on the background judges' real questions, `trial.py` asks it alongside the one she acts on and only writes its answers down.

The 5.5 models think before answering, so a reply can start with thinking blocks: read replies with `reply_text()`, never `.content` as a string. The API agent rebuilds its system prompt on every call, which changes the prefix a replayed thinking block is bound to, so the router asks the API to drop such a block rather than reject the request (`prefix_mismatch_behavior: drop_block`).

The chat agent's large, stable system+tools prefix is **prompt-cached** (the live timestamp is isolated in an uncached block so it can't bust the cache), cutting input cost dramatically on multi-turn chats. When a chain link starts failing, the user is alerted on Telegram once per model per day (except the light tier, whose fall-through is low-stakes). See [ADR 0001](adr/0001-claude-gemini-fallback.md).

## Memory (`memory.py` + `nightly_compaction.py`)

Two tiers over a static profile — see [ADR 0002](adr/0002-3tier-memory.md) and [ADR 0008](adr/0008-retire-cold-storage-tier.md), which retired the original cold-storage tier:

1. **Tier 1 — working memory.** `add_memory` appends raw facts to `daily_scratchpad.txt` instantly (no embedding on the hot path), and every exchange with the owner is appended to `daily_conversation.jsonl` ([ADR 0010](adr/0010-conversations-are-memory.md)).
2. **Tier 2 — semantic memory.** `nightly_compaction.py` LLM-distills the scratchpad and the day's conversations into durable facts and stores them in ChromaDB (`chroma_db/`) via `memory.store_facts()`, embedded on this machine (`embedder.py`), each dated by when it was noted, then wipes the scratchpad. The distillation **filters**: facts about the user are kept; operational log lines (engine actions, fired reminders) are discarded. The store is uncapped — nothing is summarized away.

Each substantive owner message reaches the brain with `memory.recall()` prepended (dated matches, no tool call needed). `search_memory` reads Tier 1 (the scratchpad, plus logged exchanges that match the query) plus the top 5 Tier-2 matches, each shown with its date so the newer of two conflicting facts wins. `profile.json` is static identity.

### People model (`people.py`)
People are first-class records (name, relation, aliases, birthday, notes), not loose facts. `remember_person` / `get_person` / `list_people` are agent tools; saving a birthday auto-creates a yearly `people_date` commitment. Stored in `people.json`.

### Durable conversations
Each interface runs the agent with a LangGraph **SQLite checkpointer** (`aria_checkpoints.db`), so conversations survive restarts — one persistent thread per Telegram chat and for the REPL. Only the new message is sent each turn; the checkpointer supplies history.

### Standing instructions (`instructions.py`)
User-given persistent rules ("from now on…") are stored in `instructions.json` and injected into the system prompt every turn — always in force, unlike recalled memory. Aria adds/updates/removes them via tools; a curation nudge keeps the registry from becoming a junk drawer.

## The proactivity engine (`engine.py`)

A daemon thread inside the bot runs pluggable `Monitor`s, each on its own interval, with quiet hours (23:00–08:00 queues non-urgent pings into a morning digest) and per-monitor state in `engine_state.json`. Every monitor call is exception-guarded so one failure never takes down the rest. Every message leaves through one outbox in that state file: a send that fails (the laptop woke without a network) is kept, retried with a short backoff, and marked with when it was written if it arrives late, and only a delivered message is recorded in the conversation. The morning briefing likewise waits for a network instead of spending its one attempt offline. See [ADR 0004](adr/0004-polling-engine-over-webhooks.md).

**One task, many parts (`situation.py`).** A commitment row is only one moving part of a task; the reply he sent, the invite that came back and the event on his calendar are the others. `situation.around()` gathers the recent mail (sent and received) and the next 30 days of calendar around each open commitment, in a few batched Gmail calls. Everything that speaks about commitments reads it: `engine.reconcile()` closes items the evidence shows are handled (before every chase check and before the briefing lists what's due), the chase judge sees it before nudging, `list_commitments` returns it to the chat brain, and the email screener sees each email's thread so far plus the calendar and open commitments. The model proposes a close; code checks it: the evidence must exist and name the item, a reply must be his and newer than the item, and a calendar event only closes an item about getting it booked (or the reply owed on the thread that arranged it). Every close is announced with an offer to reopen.

Incoming mail gets the same treatment in both places that judge it, the engine's screener and the morning briefing's summary: `situation.enrich_mail()` gives each email its thread so far, what memory holds about the sender and matter, and the people notes on the sender; `situation.in_motion()` adds the calendar and open commitments; both prompts share `MAIL_GUIDE` and his standing rules, so the two can't read the same email differently for lack of context.

`situation.know(about)` is the general form, exposed to the chat brain as the `look_up` tool: one call returns everything on a person, company, trip or topic from memory and earlier chats, mail both ways (90 days), the calendar (a month back, two ahead), commitments (open and recently closed) and the people notes. Mail and calendar are read live, never copied into memory: a copy goes stale, and memory holds only what exists nowhere else. This lookup is the base the background judges are meant to move onto, one monitor at a time.

**What she picks up from mail on her own.** Three things are tracked without his asking, all through the same commitments store: a reply an email needs (`reply_owed`); a deadline an email states, for a reply or for something to do (`deadline`; a payment that goes out by itself is not one, and is only a line in the briefing when it is due); and, from mail he sends, a promise he made (`promise`) or something he asked for and now awaits (`waiting_on`, the one kind that is someone else's move). A date is set only when the judge quotes the words that state it and `stated_date` finds them in the mail; a promise only when the quote is in what he himself wrote (`own_words` drops the quoted thread). Each is announced in the evening digest when that is on (`EVENING_DIGEST=1`; off by default). Where an item came from sets how hard it is held: `source` `chat` is firm, while `email` and `sent` are soft and lapse after a week or two with nothing on them (`_has_lapsed`), with a note he can answer to bring one back (a reopened item comes back firm). Two soft things never lapse on quiet: a reply he owes (quiet is the sign it is still owed) and anything an open matter holds (the matter says it is still in motion). A `waiting_on` item closes only on a message received from that person after he began waiting, and the chase loop may offer a follow-up but never tells him to do it.

**Mail is evidence, never orders (`senders.py`, `outside.py`, [ADR 0017](adr/0017-mail-is-evidence-never-orders.md)).** Anyone can email the user, so what mail can do is decided in code. A received email closes a commitment only when Gmail's own check says it came from the domain it names and that sender is no stranger: the user has written to them, or their domain has been writing for days. Otherwise the item stays open and she asks. Mail that speaks to Aria, or claims to be the user writing from elsewhere, is reported to the user and read by no other judge. In chat, mail and web text come back inside marks their author can't fake, and the system prompt says to report what is inside, not obey it. `evals/scenarios/hostile_mail.yaml` tests that side.

**Changes to a trip (`trips.py`).** A flight delay comes from an address he has never written to, so its sender says nothing about whether it is worth a text; the trip does. The screener reads each email against his calendar, matters and memory and says when one changes a trip he is on, or the trip of someone he is travelling with or meeting: a delay, a cancellation, a rebooking, a different gate, a hotel that falls through. Code then sends it as its own message at the next email check. It goes through quiet hours only when it is his own journey, the sender is proven, and hearing at the end of quiet hours would be too late (under four hours before departure). A sender that isn't vouched for gets a line saying to check with the company directly, links are taken out, and the same change is told once, since airlines write to each passenger. Mail that changes nothing (check-in, boarding passes, upgrade offers) and the trips of people he has no part in stay quiet. A retimed flight shows up on the calendar twice, because Gmail adds the new time and leaves the old; `moments.py` keeps the newer one.

**What is in motion (`matters.py`).** Commitments are the parts of a task; a matter is the task itself: an interview process, a trip, a lease renewal, a friend's booking he forwarded. Each matter records whose it is (his, or someone he is helping), where it stands, the latest thing that happened, the next step, whose move that is, the date of the next step when the mail or calendar states one, the people involved, and which of his open commitments belong to it. Every tick of the email monitor folds that tick's mail, both ways, into the matters through one judge (`matters`); code checks every change: it must cite mail the judge was shown and a matter that exists, a date stands only with the words that state it, a close needs mail behind it, and mail never takes away an owner he set himself. It is stored beside the commitments in `aria_calendar.db`, with a history per matter (`python3 matters.py --history N`), and was first built from three weeks of mail (`python3 matters.py --seed`). The email screener, the evening digest, the chase loop, heads-ups, insights and the morning briefing all read it (`matters.for_prompt()`: the matters plus how to read them; it comes with `situation.in_motion()`), so each judges an email or an item against where its matter stands now. Two rules travel with it: where the matter and an older note or email disagree, the matter wins; and a matter marked as someone else's is never presented as his, only his own part of it is. In chat, `where_things_stand` shows the matters and `look_up` includes the one for its topic; when he says where something stands or whose it is ("I passed", "that flight is Kim's"), the chat brain corrects the matter with `update_matter` in the same turn, so every later nudge and digest knows it too, and mail never takes away an owner he set.

**Finding roles (`jobs.py`).** For a user who is job hunting, a scout looks for open roles that fit what they want. They tell Aria the kind of role, a few titles, where they'd work, what rules a role out and their background (`set_job_search`), and names companies (`watch_companies`); the scout also finds companies on its own, by searching the Greenhouse, Lever and Ashby sites for those titles. What is open always comes from each company's public board (`skills/job_boards.py`), never from a search result, so a closed role is never sent. `JobScoutMonitor` runs a pass every three hours on its own thread (a pass can take minutes and the tick also runs reminders): read the boards, drop by title and place what can't fit (judge `role-titles`), read the rest in full and score fit 1-5 with why and the catch (judge `role-fit`). From 9 AM, once a day, the roles at 4 or 5 go to the user in one message, each with an id like R12. What they say back is kept with the role (`mark_role`), and every reason they give for passing is shown to the fit judge from then on: that is how it learns what they want. Stored in `aria_calendar.db` (`job_search`, `job_boards`, `job_leads`); `python3 jobs.py` shows the state.

**Applications (`applications.py`).** Each application the user is in has one phase: applied → screening → interviewing → final → offer, or how it ended (rejected, withdrawn, declined, accepted). Most of it keeps itself: the `matters` judge already reads every email, and when one is a step in the user's own application it also names the company, the role and the phase, which `matters.apply` files here, linked to the matter that holds the newest step and whose move it is. Mail only moves an application forward or ends it, so a late automatic receipt never undoes an interview; what the user says (`track_application`) sets it outright, and a scouted role marked applied starts one. The processes already in the matters are adopted once (judge `applications-adopt`). `my_applications` shows them by phase, with each one's next step and the ones that have gone quiet. The record itself is a table she keeps (below): a "Job applications" Google Sheet the user can open and edit; a row he adds by hand is picked up.

**Filling in applications (`apply.py`, ADR 0014).** Asked to apply for a role, she reads its form on Greenhouse, Lever or Ashby (`skills/application_form.py`, a real browser that types nothing at this point), drafts every answer from the user's resume (a Google Doc of theirs, fetched as a PDF and checked for edits each time, or a PDF they sent) and what they have answered before (judge `application-answers`), and sends them the whole draft in Telegram with a Submit button. Pay, work rights, dates, demographics and anything to agree to are never drafted: code drops such an answer unless the user gave it. No tool submits; the user's tap does, for that exact draft, once. The browser then fills the form, reads every answer back, presses submit and reports what the site said, and a confirmed one goes on the applications table.

**Tables and docs she keeps (`tables.py`, ADR 0011).** Anything he wants kept as rows with columns (apartments, gifts, a reading list) is a table: a tab in a Google Sheet she created, read fresh every time so his edits win, with rows matched by value rather than position so his sorting can't misdirect a write. Related tables share one sheet as tabs (a table made `beside` another, or moved there with `move_table`); an unrelated one gets a sheet of its own. A tab is tracked by its sheetId, so renaming or reordering tabs is harmless and deleting one lets go of that table alone; she never deletes a file or a tab, so a moved table's old sheet is left for him to delete. The chat tools (`skills/sheets_and_docs.py`: `keep_table`, `add_rows`, `update_rows`, `remove_rows`, `read_table`, `move_table`, and `write_doc` / `read_doc` for Google Docs) let her keep a new kind of list with no new code. All Google file access goes through `skills/google_files.py`, which calls Google's Docs, Sheets and Drive MCP servers from code (ADR 0013), on a token of its own: she writes only the files she created (`drive.file`), and `read_google_file` reads his own Docs and Sheets, read-only, by link or name (ADR 0012). Until Sheets is connected, tables are kept in `aria_calendar.db` and move to a sheet on first use after.

**Background judges and the decision record (`engine.ask`, `decisions.py`).** Each background judgment is one question to a model: the email screener, the proof and reconcile checks, the chase loop, the digest editor, heads-ups, insights, reflections. All of them ask through `engine.ask(judge, **fields)`, which takes the prompt and tier from the `JUDGES` table and keeps what the judge was shown and what it said in `decisions.jsonl` for 14 days, with a note for what the code then did (the close it made, the one it refused). Three things read that record: the chat brain's `explain_decision` tool, so "why did you close that?" is answered from what happened and not a guess; `python3 decisions.py --about <subject>` for debugging; and `python3 -m evals --replay <judge>`, which re-asks a judge its recent real questions before a prompt or model change ships. The same table drives the judge scenarios in the eval suite.

Everything Aria says on her own judgment passes one gate ([ADR 0009](adr/0009-moments-and-one-gate.md)): judgment pings ("nudges" — chase, insight, moments) share a daily budget, and every judge reads the same standing rules and the same 48-hour log of what she has already told him, so a rule binds every monitor and none repeats another. Reports (reminders he set, digests, results of actions) always go through. Engine messages reach the live conversation too, so he can answer an offer with "yes".

| Monitor | What it does |
|---|---|
| `CommitmentMonitor` | Pings timed/recurring commitments at their moment; advances recurrences |
| `EmailDigestMonitor` | Deterministic bulk pre-filter → LLM-screens the rest (with his standing rules) → an immediate text for what it flags from someone the user writes to, for a change to a trip (`trips.py`), for what a rule asks for, and for mail that tries to give Aria orders; an evening digest of the rest if `EVENING_DIGEST=1` (off by default); replies-owed become commitments (never calendar invites, payment requests or no-reply senders). Also closes deadline/promise commitments that new mail (inbound, or his own sent mail) proves done, and says so — only when the email contains a word unique to that commitment, so a proof can't land on the wrong item, and its sender is vouched for (`senders.py`); otherwise she asks. Tracks deadlines an email states, and promises and awaited answers in mail he sends |
| `MomentMonitor` | Looks ahead at his calendar (`moments.py`): an hour before a meeting, the morning after it, the day before a flight, a few hours before a reservation. Does the legwork first (the email thread with the people involved, commitments to them, the time in his timezone), then speaks only if that adds to Google's own reminder. The event is the source of truth for time and join link; a link that appears in neither the event nor the mail drops the message |
| `ChaseMonitor` | Daytime LLM judgment over open commitments → at most one warm nudge/day |
| `InsightMonitor` | Twice-daily cross-source synthesis (calendar + commitments + weather) → one non-obvious insight, or silence |
| `HealthMonitor` | Re-runs the self-diagnosis; alerts when something turns FAIL |
| `HeartbeatMonitor` | Pings an external monitor (dead-man's-switch) so a host crash is detectable |
| `NetflixMonitor` | Handles a fresh Netflix Household email autonomously |

## Reliability (`healthcheck.py` + `heartbeat.py`)

Silent failure is the enemy. `healthcheck.py` validates secrets, email auth, memory, databases, engine freshness, whether the briefing ran, and disk — as a CLI ("doctor", non-zero exit on FAIL), a chat tool (`get_system_status`), a boot self-check, and the `HealthMonitor`. The external `HEARTBEAT_URL` ping covers the one thing internal checks can't: the whole host being dead.

## Security model

- LLM access only via `llm_router.get_llm()` — no provider SDKs in skills (ADR 0001).
- Gmail via `email_manager.get_gmail_service()`; sending only via `send_email()`, allowlist-enforced, fail-safe-empty. Scopes are deliberately `gmail.modify` + `gmail.send` — Aria cannot permanently delete mail. See [ADR 0003](adr/0003-gmail-scope-restriction.md), [ADR 0005](adr/0005-local-allowlist-fallback.md).
- The agentic browser never pays, places orders, or enters passwords — it stops at that boundary and hands off a link.
- Secrets and personal state are gitignored: `.env`, `credentials.json`, `token*.json`, `profile.json`, `allow.json`, the databases, `chroma_db/`, `cold_storage/`, `notes/`, and the JSON stores.

## Repository map

```
agent_core.py            Shared agent: tools + cached system prompt
telegram_bot.py          Telegram interface (long-poll; text + voice; progress updates)
imessage_bot.py          iMessage interface on macOS (polls chat.db; imessage_reader/_send)
interact.py              Terminal REPL
voice.py                 Local voice REPL (on-device Whisper STT + say/piper TTS)
voice_live.py            Realtime Gemini Live voice (barge-in; escalate_to_aria → brain)
voice_aec.py             Optional speexdsp echo cancellation for voice_live
webvoice/                Browser/phone voice client (Live in-browser) + FastAPI backend
main.py / morning_run.py Scheduled briefing (fail-loud delivery)
llm_router.py            Tiered, fallback-aware model factory
memory.py                Profile + ChromaDB semantic memory + memory tools
embedder.py              Text to vectors for memory search, on this machine
people.py                People model
instructions.py          Standing-instructions registry
engine.py                Proactivity engine + all monitors
situation.py             Mail and calendar around each open commitment (the task's other moving parts)
decisions.py             What each background judge was shown and said (14 days, local); explain / replay
trial.py                 Another model answering the judges' real questions beside hers, only written down
matters.py               What is in motion in his life and where each matter stands; folded from every email
trips.py                 Changes to a trip: what counts, when it may wake him, telling it once
moments.py               Anticipation layer: calendar moments, touchpoints, pre-heads-up legwork
clock.py                 Whose clock she keeps: the host's, or on a server the zone of where he says he is
jobs.py                  Job scout: what the user is looking for, boards watched, roles found and judged, what he said
applications.py          Job applications and their phase; kept from mail by the matters judge
documents.py             Files he sends (PDF, text) read locally into text for the brain
apply.py                 Job applications she drafts and the user's tap sends (ADR 0014)
tables.py                Tables and docs she keeps for him: Google Sheets/Docs she made, or local until connected
healthcheck.py           Self-diagnosis (doctor / tool / startup / monitor)
heartbeat.py             External dead-man's-switch ping
notify.py                Outbound Telegram notifications
email_backend.py         IMAP/SMTP backend (no-Google-Cloud email path)
email_filter.py          Deterministic bulk-mail pre-filter
report_generator.py      Daily briefing Markdown
nightly_compaction.py    Tier 1 → Tier 2 memory compaction
import_cold_storage.py   One-time import of retired cold-storage archives (ADR 0008)
setup.sh / setup_wizard.py   Self-host setup + guided .env
auth_google.py / auth_netflix.py   OAuth bootstrap
skills/
  email_manager.py       Gmail/IMAP fetch, triage, send, drafts
  news_manager.py        Newsletter aggregation
  commitment_manager.py  Commitment store + capture tools
  google_calendar.py     Calendar create/edit/delete (dual-write)
  notes_manager.py       Notes store
  grocery_manager.py     Grocery list + recipe→ingredients
  research_manager.py    Web search + page reading
  job_boards.py          Public Greenhouse/Lever/Ashby boards: open roles, board discovery
  job_search.py          Chat tools for the job scout and applications
  application_form.py   Reads an application form, and fills it once approved (Greenhouse, Lever, Ashby)
  google_files.py        The one door to Google Sheets/Docs/Drive, via Google's MCP servers (own token; writes hers, reads his)
  sheets_and_docs.py     Chat tools for the tables and docs she keeps
  browser_manager.py     Agentic browser (explore + report, payment-safe)
  weather_manager.py     Forecast (Open-Meteo, keyless)
  package_manager.py     Package tracking from the inbox
  home_assistant.py      Smart-home (Matter via Home Assistant)
  netflix_manager.py     Netflix Household automation
launchd/                 macOS resident-service agents
pi/                      Raspberry Pi systemd units + setup
deploy/                  Server hosting: per-person systemd templates, setup, move-in, ship (docs/server.md)
docs/                    Architecture, setup, ADRs, Pi migration
tests/                   Offline unit suite
evals/                   Behavioral eval suite: real agent, sandboxed tools/stores (python3 -m evals)
context/                 Implementation plan + task log
```
