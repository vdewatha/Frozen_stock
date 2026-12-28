---
name: Live broker isolation
description: Durable safety rules for introducing live execution beside the paper broker.
---

Live execution must use a separately configured provider boundary and its own
durable account, order, activity, fill, and snapshot records. Configuration
never authorizes execution: a live order must pass the shared safety contract,
actor authorization, current-data gate, account reconciliation gate, and
order-specific risk checks at both reservation and dispatch.

**Why:** Paper evidence and live provider truth have different operational and
financial consequences. Reusing paper records or retrying an ambiguous POST
could turn a research or recovery failure into an untracked live position.

**How to apply:** Keep live credentials, endpoints, routes, and migrations
separate. Commit order intent before one submission attempt; on timeout,
unknown status, incomplete import, changed immutable broker fields, or missing
external activity, halt and reconcile rather than retrying blindly.

One reconciliation reads cash, positions, orders and activities in separate
requests, and a fill can land between them. A reading that does not add up is
dropped whole and taken again, up to six times; a reading that starts after 20
seconds is the last. No lock is held in between, but the account carries
`READING_AGAIN`, which refuses ordinary orders and lets an emergency flatten go
on. Only the last reading is booked, and what it still shows halts the account.
This settles what a difference is. It never clears one that was booked. A
submission younger than 30 seconds is on its way, not lost.

**Why:** Such a false halt needed a review by an admin and stopped an emergency
flatten with positions unsold.

Every live writer locks the account first: before an order, a position, a ledger
event and the audit log. After an audit entry (a safety transition writes one),
commit before taking the account.

**Why:** An emergency flatten held the audit log and waited for the account while
the answer to an order held them the other way round. PostgreSQL then ends one
of the two, and it can be the flatten.

Live accounting residuals require persistence across repeated reconciliations.
Only an exact late-commission enrichment for the recorded fill ids or an
attributable operator review against a current evidence digest may clear them;
stable repeated balances are not recovery evidence.

A live fill without a commission is normal: Alpaca documents none on FILL
activities and posts fees later as FEE activities. It does not halt, stays
stored as "not reported" and is never booked as zero. In return the cash change
of every run must equal what the new activities report.

Accepting something for good (an external fill, a stock split, an order the
broker never received) takes two distinct admins and is recorded by id in the
live ledger. An order counts as never received only on the broker's own
evidence, never because a request failed.

**Why:** A broker can report a stable balance while a fee, fill, external
activity, or unknown order outcome is still absent from the local ledger.

**How to apply:** Keep the account halted and review-required until the narrow
automatic enrichment path or explicit review endpoint completes, and record the
actor, reason, and evidence digest in the live ledger.

Only a readable refusal of the submission itself makes a live order
`rejected`. HTTP 422 alone does not: a client order id Alpaca already holds
probably gets 422 too (undocumented), so of the 400 and 422 answers only listed
codes count. A message that hints at an existing order, and any answer but 401 without
the broker's own code and message, stay `unknown`.

**Why:** A rejected order frees its shares and cash for a new order. If the
first one exists after all, that sells or buys twice.

The paper ledger and the paper short pilot keep the wider rule (400, 401, 403,
404 and 422 are refusals, also with an unreadable body), except that an answer
naming the client order id stays unknown (`uncertain` in the pilot) and is
looked up.

**Why:** An uncertain paper order halts all paper trading; an ordinary refusal
did that for 16 minutes on 2026-11-04.
