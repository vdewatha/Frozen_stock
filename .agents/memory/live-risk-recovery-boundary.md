---
name: Live risk and recovery boundary
description: Separation between ordinary live-entry risk gates and emergency containment behavior.
---

Normal live entries require explicit current evidence for liquidity participation, turnover, daily loss, strategy drawdown, leverage, concentration, buying power, and long-only inventory. Missing or malformed metrics block the order.

**Why:** A live order must not infer safety from an account snapshot that lacks decision-time risk evidence, but emergency containment still has to work when normal entry risk is unavailable.

**How to apply:** Keep recovery flatten/cancel actions bounded by reconciliation, broker-state, and idempotency checks; do not let ordinary entry kill-switch or participation limits prevent containment. Never label a nonterminal flatten as successful.

A repeated flatten sends a new order with its own key, but only once the earlier
sell is closed and positions were read again after it. A sell with an unknown
outcome is never repeated; it also never blocks the other positions. Ordinary
live sells follow the same rule, at reservation and again at dispatch: the next
sell of a symbol needs a reconciliation after the earlier one, even for a
different part of the position.

**Why:** A key built from symbol and quantity found the earlier rejected order
and reported success; a new key without these checks could sell the same shares
twice. The position is only as new as the last reconciliation, so comparing a
sell with it does not notice an earlier sell that filled since.

The key and client order id of a flatten sell are random and saved before the
sell is sent, and the sell needs the broker to hold that many free shares at
that moment. The flatten asks for them before it reserves the sell and holds no
lock while it waits: a reconciliation queued behind the account lock would run
while the sell is on its way, and a second click would release a reservation
that waits for a slow broker. Only when that answer has grown old or shows too
few shares is the broker asked once more under the lock: slow checks must not
keep an emergency sell from going out. A flatten reservation that was never sent is not a lost
order, so reconciliation leaves it alone and the next flatten releases it.
"Flattened" also means that the broker held nothing the ledger lacks and that no
buy was open.

**Why:** An id counted from the ledger is used again by a ledger that misses an
earlier sell. The broker refuses it, and the lookup by id then returns the
earlier order, whose fill was booked as the new sell's. But that refusal was
also the only thing that stopped a second ledger from selling the same shares
again, so a random id without the holdings check can open a short position.
Two deployments can still sell in the instant between that answer and the
order; only a broker account that may not go short rules it out.
