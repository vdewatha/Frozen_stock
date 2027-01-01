# Live safety contract

This document defines the governance boundary for a future live-trading
executor. It does not enable live credentials, submit live orders, change the
paper campaign, or make a profitability claim. The current application remains
paper-only.

## State machine

The durable `live_safety_state` singleton records one of these modes:

| Mode | Meaning | Allowed next modes |
| --- | --- | --- |
| `research` | Model and feature work; no execution authority | `paper`, `shadow` |
| `paper` | Broker-shaped actions may use the governed paper ledger | `research`, `shadow` |
| `shadow` | Live-shaped decisions are observed without live order authority | `paper`, `canary-live` |
| `canary-live` | A separately approved, bounded live trial; every order remains subject to the live contract | `shadow`, `paper`, `approved-live`, `emergency-stop` |
| `approved-live` | The only state that could authorize a future live executor | `canary-live`, `paper`, `emergency-stop` |
| `emergency-stop` | Live authority is revoked pending explicit revalidation | `research`, `paper`, `shadow` |

Transitions are explicit, role-protected, reasoned, and append-only audited.
The emergency stop is only reachable from a live state. Returning from it
requires a non-empty revalidation evidence digest. A denied transition also
creates a durable safety event and an audit-chain entry.

There is no direct `research -> canary-live`, `paper -> approved-live`, or
`shadow -> approved-live` transition. `approved-live` requires a prior
`canary-live` state and two distinct approval actors.

## Non-negotiable activation gates

The shared `evaluate_live_safety()` decision must report `pass` for every gate
before a live transition or a live order can be authorized:

1. **Environment separation** — the process is in the explicitly named
   approved-live environment, live execution is configured there, and a named
   live broker is present. A boolean setting by itself is never authorization.
2. **Operator approval** — an explicit approval actor and timestamp are
   persisted. Approved-live additionally requires a distinct secondary actor.
3. **Broker/account verification** — account identity, trading mode, and broker
   permissions are verified by the isolated broker integration without
   exposing credentials in API responses or audit logs.
4. **Current data** — the decision feed and its exchange/ingestion timestamps
   are current and complete for the decision universe.
5. **Monitoring health** — the monitor is current, clear, and independent of
   the executor.
6. **Recovery readiness** — watchdog and monitor heartbeats are current, the
   recovery state is armed or explicitly resumable, and no accounting review
   is outstanding.
7. **Immutable model lineage** — the model, dataset, binding, feature policy,
   and decision evidence resolve to immutable hashes and the approved lineage.

Missing, stale, conflicting, or malformed evidence is `unknown` or `fail`,
never `pass`. The decision is blocked unless all gates pass and the durable
mode is `approved-live`. The broker-account gate stays unknown until the
separate live-broker reconciler has recorded a verified `alpaca_live` account.

## Trust boundaries and threats

### Browser to API

The browser is an untrusted presentation and input surface. It may display
state and submit a reasoned transition request, but it cannot supply gate
proof, role credentials, model lineage, broker credentials, or order
authorization. The API must authenticate every non-health request, apply the
role matrix server-side, validate the target state, and ignore client-provided
approval claims that are not represented by the server-side transition.

Threats: forged role headers, replayed transition payloads, CSRF through a
browser session, hidden live action in a UI refresh, and stale cached
readiness. Mitigations: bearer role keys, explicit admin transition route,
append-only events, no implicit transitions, server-side reevaluation, and
read-only status endpoints.

### API to broker

Broker secrets are server-side only. The API must use an isolated live broker
adapter that verifies account mode before any submission and binds the
returned client/order identity to the approved lineage. An uncertain response
must halt and reconcile; it must never be retried blindly.

Threats: paper/live endpoint mix-up, wrong account, partial submission,
credential leakage, and treating a configuration flag as broker proof.
Mitigations: environment-separated endpoints and secrets, broker-sourced
account verification, unique client IDs, timeout uncertainty as a halt, and
the shared live order gate immediately before submission.

Every live reconciliation compares each position with the previous one. Only
reported fills explain a changed quantity. A position that vanished, appeared or
changed size otherwise halts the account for an accounting review, whether or
not cash moved or other activities were reported. This includes:

- **Corporate actions and transfers** (splits, reorganizations, share journals).
  The broker's activity names the cause, but the new quantity is confirmed by a
  person, not booked automatically.
- **The first import.** Holdings that are already in the account have no earlier
  state to compare with. An account without holdings needs no review.

The review makes the current quantities the new baseline. While one is required,
`GET /live-broker/status` returns `accounting_review_evidence_digest`, which the
reviewer submits with a reason. The digest covers the account identity, cash,
position quantities, orders, fills and activities. A change in any of them makes
it stale; equity, buying power and prices do not. Nothing but a review or the
exact late commission clears the halt, and a commission clears only the cash
residual of its own fill, not another difference found since the last clear
state or review.

**Cash** must change by exactly what the new activities report: quantity times
price for a fill, less its commission if one is reported, and `net_amount` for
every other activity. Anything else halts, also beside other activities. Alpaca
reports no commission on a fill; fees arrive later as FEE activities. A fill
without a commission therefore does not halt by itself. It is stored as "not
reported", never as zero, and each ledger event counts such fills in
`fills_without_commission`. A commission that is reported late must match either
the cash residual recorded with its fill or the cash change of that run.

The activity history is always read in full. The next page is asked for with the
id of the last activity of the page before, until a page is not full. A cursor
that does not advance, a repeated activity with other contents, or more than
10,000 activities fail the reconciliation.

A review clears only a halt it settles. It is refused, and no digest is offered,
while `accounting_review_blockers` in the same response is not empty:

- the latest reconciliation failed, or something halted the account after it;
- an order has an unknown outcome, or an own order is not found at the broker;
- an external order is still open;
- the broker reports an unsupported activity type.

These end at the broker, not by a signature, and the next successful
reconciliation removes them from the list. An unsupported activity type stays
in the account history, so it needs a change of this app.

**External fills** (orders this app did not send) halt until a review accepts
them. `accounting_review_external_fills` lists what the review would accept. The
acceptance is permanent, so it needs a second, distinct admin, verified like the
second approver of a live pilot. The review's ledger event and audit entry name
both people and each fill. Any other external fill halts again, and an accepted
one explains no other difference in cash, positions or orders.

**Stock splits** (`SPLIT`, formerly `SSP`) work the same way, listed in
`accounting_review_activities`: the review accepts those splits only, and the
quantity it covers becomes the baseline. If the shares change after the review,
the account halts again. Other reviews need one admin.

**An order the broker never received** stays "unknown" and halts every run,
because its submission got no answer. An error or a timeout is not an answer
either. `POST /live-broker/orders/{id}/not-received` closes it, with a reason and
two distinct admins, only if:

- a successful reconciliation at least 15 minutes after the attempt missed it;
- now neither the complete order list nor the lookup by client order id has it.

The order becomes `rejected`; the ledger event `order_not_received` and the audit
entry hold both people and the evidence. The halt stays until its own review. If
the broker reports the order later, the account halts again. Alpaca's reference
does not describe the answer for an unknown order; HTTP 404 is taken as "not
found" only together with the order list.

**Activity types** are supported only if their effect can be checked: a cash
entry through its net amount, shares through the position comparison. Interest,
dividend adjustments, withholdings and cash in lieu are cash entries. Any other
type halts and cannot be reviewed.

### API to database

The database stores state and evidence, not authorization by itself. The
singleton mode row is mutable only through the transition service. Safety event
rows and audit rows are append-only and digest-linked. Model, dataset, binding,
and readiness rows remain immutable according to their existing constraints.

Threats: direct row edits, stale reads during concurrent transitions, lineage
swaps, and deletion of denial evidence. Mitigations: singleton/check
constraints, transaction locks in transition implementations, immutable event
fences, hash comparisons, and fail-closed unknown results.

### Worker to API/database/broker

Workers are untrusted execution principals and may crash, duplicate, or lose
coordination. Every worker that could ever place a live order must call the
same live-order decision immediately before submission. A worker must not infer
authority from a cached mode, model row, paper binding, or task arguments.

Threats: stale task execution after demotion, duplicate retries, missing
heartbeats, and a worker bypassing the API. Mitigations: current transaction
checks, unique client IDs, watchdog independence, emergency stop, and
fail-closed coordination loss.

### Operator/admin

Operator and admin credentials identify service principals, not a complete
human approval workflow. Live activation requires recorded, distinct approval
actors and reviewable evidence. Emergency stop remains available to the
operator path and must not depend on model performance.

Threats: single-person error, credential sharing, social engineering, and
approval of stale evidence. Mitigations: least privilege, dual approval for
approved-live, bounded evidence timestamps, explicit reasons, audit review,
and automatic demotion/blocking on any gate regression.

## Standing two-person live mandate

Live authority can be held in one of two ways: a manual two-person pilot
(`/system/live-pilot/activate`, unchanged) or a **standing live mandate** that
two distinct admin identities approve once. The mandate moves the human gate up
one level; it does not remove any gate.

The mandate is an immutable row (`live_mandates`) containing the symbol
allowlist, total and per-order budgets, limit-only orders, the maximum pilot
window per renewal (≤ 30 days), a hard outer expiry (≤ 180 days), the maximum
cumulative live loss, a drawdown cap, the renewal lead time, the canary
observation window, the rollback target (`paper` or `shadow`), the bound model
run and the human-determined launch checklist including the compliance record.
Creation requires every operational drill and a passing compliance record.
Creation, amendment (a new superseding row), revocation and reinstatement each
require two distinct admin identities and are recorded as append-only
`live_mandate_events` plus audit-chain entries. In production and the
approved-live runtime the second admin is verified from their own signed
identity assertion (`X-Secondary-Authorization`); a name typed into the request
is only accepted for local paper compatibility.

While the newest mandate is `active`, the `live_mandate_job` (every 5 minutes)
does the following, in this order, attributing authority to the two mandate
approvers and recording `live_mandate_automation` only as the executor:

1. **Revocation triggers.** Cumulative live loss at or above the cap (measured
   from the first reconciled equity snapshot after the original mandate in the
   amendment chain, so amendments never reset it), drawdown at or above the
   cap (drawdown is derived from durable reconciled equity snapshots — peak
   since the mandate chain began and since the New York day start — and is
   `unknown` until a snapshot exists), an uncertain or unknown live order, a halted / reconciliation-required /
   residual live account, an engaged emergency stop, or a compliance record
   that no longer passes (or a recorded compliance block) **suspend** the
   mandate and send a critical external alert. Market-risk and broker-truth
   triggers engage the emergency stop; a compliance block lapses the pilot to
   the rollback target. A manual emergency stop or manual rollback of a
   mandate pilot also suspends that mandate and every amendment of it, so the
   scheduler cannot undo a human stop.
2. **Canary promotion.** After the configured number of completed NYSE
   sessions since canary approval, with no rejected or uncertain live orders,
   exposure inside the budget and every launch gate green, the canary is
   promoted through the same `promote_live_pilot` path as a human promotion
   (the mandate's second approver is the recorded reviewer). Rejections,
   uncertainty or over-budget exposure roll the canary back; red gates hold it
   in canary.
3. **Renewal.** Within the renewal lead time before the window expires, the
   full launch evaluation (environment, paper evidence, model binding, broker,
   monitoring, recovery, drills, compliance) is re-run together with the
   mandate window, loss and drawdown gates. All green mints a new bounded
   window `now → min(now + max_pilot_days, mandate expiry)`. Anything not green
   records `renewal_blocked` and a warning alert; at window expiry live
   authority **lapses** to the rollback target with a critical alert. Missing
   evidence is `unknown`, which blocks renewal.
4. **Activation.** From `shadow`, with no pilot, all gates green mints a
   bounded canary inside the mandate.

A suspended mandate never re-mints authority. Reinstatement requires two
distinct admins, a cleared emergency stop (which itself still requires the
existing two-person reset) and no active trigger. A revoked, expired or
superseded mandate ends any pilot it minted. Order-time checks also deny live
orders from a mandate pilot whose mandate is not `active`.

Paper graduation packages may now be auto-approved by
`paper_graduation_auto_review_job` only when the frozen twenty-session
package has zero blockers; any unresolved finding leaves it for a human.
Graduation still persists `paper_only=true` and `live_authorized=false`; only
the manual pilot or the mandate renewal path above grants live authority.
`ALLOW_LIVE_TRADING` and the approved-live environment remain explicit
deployment decisions, and compliance readiness remains a human determination.

## Launch checklist

No live launch may proceed until every item has a durable, reviewable answer:

- [ ] A separately deployed approved-live environment exists; paper
      credentials and endpoints cannot resolve there.
- [ ] The broker adapter proves live account identity, account mode, buying
      power, and order permissions without returning secrets.
- [ ] Operator and distinct secondary approvals are recorded with timestamps,
      reasons, and evidence digests.
- [ ] Current feed, session completeness, and ingestion latency are passing for
      every decision symbol.
- [ ] Independent monitoring and watchdog heartbeats are current and clear.
- [ ] Recovery is armed, accounting is reconciled, and rollback evidence is
      tested.
- [ ] The model, dataset, features, policy, binding, and canary decision
      evidence form one immutable lineage.
- [ ] The canary budget, symbols, session window, order limits, and stop
      conditions are written down and independently reviewed.
- [ ] Browser/API, worker, broker, and database access logs are available;
      denied transitions are visible to audit reviewers.
- [ ] An uncertain broker response has a tested halt-and-reconcile procedure.
- [ ] A dry run proves that stale data, missing monitoring, lost Redis/worker,
      lost watchdog, account mismatch, lineage mismatch, and revoked approval
      all block the live order gate.

## Rollback and evidence requirements

The emergency-stop transition is the first response to an account, data,
monitoring, lineage, or execution anomaly. It must record the actor, reason,
time, prior mode, current gates, and event/audit digests. No order retry occurs
while submission status is uncertain.

To resume, keep the state in `emergency-stop`, reconcile broker activity and
the ledger, resolve the root cause, and produce a new revalidation digest.
Return first to `paper` or `shadow`; do not jump directly to a live state.
Re-run every gate and obtain fresh approvals before a new canary. Any missing
or conflicting evidence leaves the state blocked.

The minimum retained evidence bundle contains:

- state transition and denied-transition event IDs and hashes;
- audit-chain IDs and hashes;
- gate snapshot, timestamp, and evidence digests;
- broker account verification and reconciliation identifiers;
- model/dataset/binding lineage hashes;
- monitor/watchdog heartbeat and recovery identifiers;
- order client IDs, broker IDs, and uncertainty/reconciliation outcomes.
