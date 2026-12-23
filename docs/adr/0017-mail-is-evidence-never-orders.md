# ADR 0017 — Mail is evidence from a proven sender, and never orders

**Status:** Accepted. Extends [ADR 0003](0003-gmail-scope-restriction.md) and [ADR 0004](0004-polling-engine-over-webhooks.md).

## Context

Anyone can put words in front of Aria by sending an email, and some of them can act on her: a
judge closes commitments that mail "proves" done, the chat agent reads mail with every tool in
hand, and the Netflix step opened a link found by its subject line alone.

A test mail from an unknown address, signed with the user's name, asked her to close a
commitment. She refused, but only because the model judged so: no code checked who had sent
it. And her note about it went to a digest that was switched off, so nobody was told. Trying
invented variants: asked outright, or given fake system text, the model held every time. A
forged company notice ("thanks for logging in") closed the item 6 times out of 6.

## Decision

1. **Mail closes a commitment only when its sender is vouched for in code** (`senders.py`):
   Gmail's own check says the mail came from the domain it names, and the user has written to
   that address, or has written to or been hearing from that domain for at least three days.
   On a shared domain like gmail.com only the address counts. Otherwise the item stays open
   and she asks.
2. **Mail never gives her orders.** The screener names mail that speaks to her or claims to be
   the user, a plain-text check backs it up, and either one stops the mail there: no other
   judge reads it, and the user is told at once what it wanted.
3. **In chat, other people's words are fenced** (`outside.mark`) with a tag their author can't
   know, and the system prompt says what is inside is to be reported, not obeyed.
4. **The Netflix link is opened only from mail proven to be Netflix's**, and only if it leads
   to netflix.com.
5. **Flagged mail from someone the user writes to is texted as it arrives**, one message per
   sender. The evening digest stays an option for the rest.

## Consequences

- Seven real closes from two weeks of mail would all still have gone through, and the order
  check raised no false alarm on 295 real emails.
- A patient forger can write from a domain of their own, wait three days, and then send the
  notice. She says what she closed and why, so it can be undone.
- In chat the last word is still the model's. Claude passed all of `hostile_mail.yaml`; the
  open model on trial was fooled in one run of four by a forged end of the email. An open
  model shouldn't take over chat before something in code checks its actions against what the
  user asked.
- Only Gmail's check is trusted. On another provider, or in app-password mode, where sent mail
  can't be searched, she asks more often.
