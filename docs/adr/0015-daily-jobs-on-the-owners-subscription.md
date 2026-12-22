# ADR 0015 — The few bigger background jobs run on the owner's Claude subscription

**Status:** Accepted. Extends the tiers of [ADR 0001](0001-claude-gemini-fallback.md).

## Context

With `ARIA_BRAIN=subscription`, the owner's chat ran on their Claude plan and everything in the
background on the API. That was meant to be pennies. Measured over three weeks, a few Sonnet
jobs a day (the briefing, nightly compaction, reconcile) were about three quarters of the
bill; the hundred-odd small Haiku checks a day were the rest. And when the API account
reached its spending limit, all of it fell to Gemini at once.

## Decision

1. **A `daily` tier in `llm_router`:** Sonnet on the owner's subscription, then the standard
   chain. The briefing's mail and news, nightly compaction and reconcile use it.
2. **One question, nothing else** (`brain_sdk.answer`): no tools, no settings, no session kept.
3. **The small, constant checks stay on the API.** Anthropic's docs support scheduled scripts
   on a personal login, but plan limits assume ordinary individual use, and these would
   compete with the owner's own.
4. **The owner's work only.** A guest's never runs on it, and without `ARIA_BRAIN=subscription`
   the tier is the standard one, so other installs are unchanged.
5. **The API key stays out of the process environment for as long as any subscription call
   runs,** counted, since a background job can now overlap a chat turn.

## Consequences

- When the plan's limit is used up, these jobs fall to the API and the user is told once a day.
- They draw on the same limits as the owner's chat and Claude Code.
- A new job belongs here only if it runs a few times a day. Anything more frequent is `light`.
