# ADR 0014 — Job applications: she fills them in, the user's tap sends them

**Status:** Accepted

## Context

The job scout stopped at a link: applying was left to the user, by rule. Most of an
application is copying a resume into a form, which she can do. But it goes out in the user's
name and can't be taken back, and it asks things only they can answer (pay, visas, start
dates). The forms also send a file the moment it is attached, some save answers as they are
typed, and all of them check for bots.

## Decision

1. **She prepares; only the user sends.** `apply.py` reads the form, drafts every answer and
   sends the user the draft itself in Telegram, with a Submit button. No tool submits. The
   button's callback is the only caller of `apply.approve`, and the tap must come from an
   allowlisted user, not merely an allowlisted chat. The general browser refuses "Submit
   application" buttons.
2. **A tap approves one exact draft.** The button carries a digest of the questions, the
   answers and the resume. If any changed since, the tap does nothing.
3. **What she may not answer is decided in code** (`SENSITIVE`): pay, work rights, dates,
   demographics, anything certified or agreed to. Those come from the user, now or in an earlier
   answer, which is kept (`application_answers`) so each is asked once. A contact detail must
   appear in the resume, and a choice must be one the form lists.
4. **Nothing of the user's reaches the form before the tap.** Reading a form types nothing.
5. **What goes out is what was approved, or nothing does.** `application_form.send` reads the
   form again and stops if it asks anything different, reads every answer back after typing it,
   and presses submit once. It says "submitted" only on seeing the confirmation. A send that was
   interrupted or never confirmed is reported as unknown and never retried.
6. **No disguise.** She doesn't pose as another browser or answer bot checks, security codes
   included. When a site stops her, the user gets the answers and the link.
7. **Greenhouse, Lever and Ashby only:** the three the scout reads, whose forms need no account.

## Consequences

- Some sites will turn her away, and how often is only learned by use. The draft is still
  worth having then: the answers are written.
- Submitting needs Telegram. On other interfaces she can prepare a draft but not offer the button.
- The resume and past answers are kept on the machine she runs on (`application_files/`,
  `aria_calendar.db`), readable by its account alone and never committed.
- A form that changes its layout can break the reader. It then refuses rather than guesses;
  `tests/test_apply.py` runs the real browser against made-up forms.
