# ADR 0018 — One sealed model for everything, and a second look at what it does

**Status:** Accepted. Extends [ADR 0001](0001-claude-gemini-fallback.md), [ADR 0016](0016-sealed-or-local-never-a-free-tier.md) and [ADR 0017](0017-mail-is-evidence-never-orders.md). When `ARIA_MODEL` is set, [ADR 0015](0015-daily-jobs-on-the-owners-subscription.md) doesn't apply.

## Context

ADR 0016 took the user's text away from a free tier, but Claude still read every email and every
message. An open model on hardware its operator can't read doesn't have that cost. A week of the
background judges' real questions put to DeepSeek V4.1 Flash beside Claude showed it decides
about as well, with two faults: it gets weekdays wrong, and it is too generous to job postings.
Chat had a third. A forged end of an email got it to act on a stranger's word in one run of
four, and ADR 0017 said no open model should have chat before code checks what it does.

## Decision

1. **`ARIA_MODEL` names one model for all of it**: chat, the fast path, the background judges, the
   briefing, nightly memory, photos, the browser and the inbox cleaner. Unset, nothing changes.
2. **Nothing falls back to Claude or Gemini.** The second in line is another sealed model
   (`ARIA_BACKUP_MODEL`, by default Gemma 4 31B). Whoever sets `ARIA_MODEL` chose where their
   mail goes, and an outage doesn't change that. With all of Tinfoil down she can't think until it
   is back; reminders, the calendar and what is due still go out, and the health check says why.
3. **A second look before she acts** (`guard.py`). Once a conversation holds other people's words
   (`outside.mark`), every tool that isn't on a list of read-only ones is first put to a judge,
   `asked-for`, that sees what the user said and what she is about to do, and never the mail or
   the page. Text it can't see can't talk it round. Anything but a clear yes means it isn't done,
   and she tells the user. New tools are checked until someone lists them as read-only.
4. **Dates are read, not worked out.** Every question carries the days around today, each with its
   weekday and how far off it is (`clock.days_around`).
5. **Her chat keeps what the subscription brain gave it** (`brain_open.py`): one conversation a
   day, the bridge from earlier turns, what she remembers, what her background side has sent. The
   day's conversation is held in memory only.

## Consequences

- It is paid by the token. Reuse of text just read is a sixtieth of the price, so the clock moved
  out of the system prompt and onto each message.
- An action in a conversation where she has read mail takes a second or two longer, and now and
  then she offers something she could have just done.
- The second look judges whether the user asked, not whether the mail is true. A lie the user acts
  on is still a lie, and "do what Theo's email says" still does it.
- Claude remains one line away: remove `ARIA_MODEL` and restart. The conversation carries over.
- Realtime voice (Gemini Live) is a different kind of model and still Google's. It runs only when
  the user starts it. On-device voice and voice notes don't use it.
- The evals' grader stays Claude. It only ever reads invented scenarios.
