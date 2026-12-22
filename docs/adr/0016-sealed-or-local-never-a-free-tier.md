# ADR 0016 — Memory search on this machine; the backup model on sealed hardware

**Status:** Accepted. Extends [ADR 0001](0001-claude-gemini-fallback.md) and [ADR 0002](0002-3tier-memory.md).

## Context

Two things sent the user's text to Google's Gemini API on a free tier, whose
[terms](https://ai.google.dev/gemini-api/terms) let Google improve its products with it, let
human reviewers read it, and say not to submit personal information. Memory search embedded every stored fact and every message searched on.
And when Claude was unavailable, the background judges' questions, with email and calendar
text in them, went to the fallback model.

## Decision

1. **Embeddings run on this machine** (`embedder.py`): nomic-embed-text v1.5, a pinned file,
   on the CPU. On 72 questions over 168 look-alike invented facts it put the right one in the
   top five 71 times, the API 60. Each embedding model has its own collection, and memories an
   earlier model embedded are embedded again once (`memory._open_collection`).
2. **The backup model is an open one on sealed hardware** (Tinfoil) when `TINFOIL_API_KEY` is
   set. Without that key it is still Gemini, so other installs keep a backup.
3. **The proof is checked before anything is sent** (`llm_router._sealed_connection`), by
   Tinfoil's client: signed by the chip, for the code they publish. If it can't be checked the
   call fails. The second, unchecked connection the OpenAI client would open for async calls is
   shut.
4. **A voice note local Whisper can't read** goes to Whisper on the same hardware.
5. **A trial of another model** (`trial.py`) asks it the background judges' real questions
   beside the one Aria acts on. Its answers are only written down. Sealed models only, with an
   end date and a daily limit.

## Consequences

- What we check is Tinfoil's router; its published code [checks each model's
  machine](https://docs.tinfoil.sh/verification/verification-in-tinfoil) before passing
  anything on. The proof says what code runs, not that the code has no bugs.
- Tinfoil still sees when a request was made, its size, the model and the IP address, though
  not what it says.
- Claude still sees what it is asked. This removes the free tier, not the main model.
- Realtime voice (Gemini Live) and `clean_inbox.py` still use Gemini. Both only run when the
  user starts them.
- When every Claude model is down, a photo can't be read: the backup model has no eyes.
- Memory search needs about 350 MB of RAM while running, and a 130 MB download once.
