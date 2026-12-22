# Scheduled stock research

The calendar worker checks at 11:15 and 13:15 New York time on weekdays.
The exchange calendar rules out holidays and checks early closes. The second
check can retry a blocked preflight. Identical requests that already have a
job reuse it. A scheduled check does not guarantee a new fit.

## Reading the Overview

The last successful fit and the active paper model are independent. The
latest scheduled attempt can be deferred even when an older model is bound.
Check the reason before investigating the worker.

* A history failure means no single supported provider had 756 daily rows
  per symbol in the last 1,200 calendar days through the previous session.
  Check imports for the entire configured universe. The configured provider
  has priority. The trainer uses all available history for the chosen source.
* Reconciliation must be clean and at most 15 minutes old. A missing fee
  is unknown, even if the broker's cash and position totals reconcile.
  Review broker activities, cost evidence and the existing accounting review
  workflow. Never set account verification flags to make a run pass.
* A reconciled account without verified costs can support offline research
  using a historical cutoff. Its artifact cannot bind. A qualified calendar
  run requires verified costs again at admission and automatic promotion.
* A holdout deferral means prior research reserved overlapping observations
  for at least one symbol. Wait for unseen data. Do not delete reservations.
  Nonbinding historical runs cap the final test at 50 labeled dates.
  Bindable models retain the 20% test set. Neither path can reuse test dates.

## Evaluating a candidate

The comparison uses the latest revision of each attributed round trip for
the same account and symbols, opened and closed within the evaluation period.
Net averages require verified costs on every included trade. Trades with
missing costs still contribute to the gross average. No paper outcomes enter
the training features. The baseline uses the training prevalence. The stress
test doubles per-side modeled fees and slippage on the same selected trades.
No threshold is retuned on the test set.

SPY context compares recent 63-session volatility with the preceding part of
roughly three years. This describes conditions at the end of the evaluation.
It is unavailable when SPY is outside the universe or history is insufficient.
The model, baseline and paper strategies may hold different positions at
different times. Treat the averages as diagnostics. Forward trials, incumbent
comparison, risk checks and approvals still govern promotion.

After deployment, verify the next session's scheduler heartbeat, cycle,
training job, validation event and comparison. Confirm the active binding
remains unchanged for research-only runs. A green heartbeat alone does not
establish that training finished.
