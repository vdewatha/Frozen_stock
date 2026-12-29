# Model-performance monitoring: what was wrong, what replaced it, how the two compare

2026-12-28. Covers the `model.realized_performance` check in `stock_monitoring.py` and the way the monitor counts a
model breach as persistent.

## What the old check did

It took the newest 180 scored predictions, ordered by prediction date only, and compared rows 1-30 with rows 31-120.

| Problem | What it meant in production |
|---|---|
| Rows, not sessions | About 48 stocks are predicted a session, so the "recent" 30 rows were part of one session, and the "baseline" was the other 18 rows of that same session plus the two sessions before it. On every one of the 44 days replayed, the two windows shared a session. |
| Row order is arbitrary | Rows of one date have no defined order. On the rows stored on 12-28 the hit-rate difference runs from -36.7 to +6.7 points depending on the order, and 51% of 500 random orders breach. Production's order gave -24.4 (33.3% against 57.8%). |
| Horizons pooled | Predictions for 1, 5 and 20 sessions ahead went into one list. In practice the newest scored rows are all 1-session predictions, so the other horizons were never monitored at all. |
| Counted again every five minutes | The monitor marks a breach persistent on the second look inside twenty minutes. On 12-28 the one reading had been counted 116 times in ten hours. |
| Wrong model | The predictions come from the per-stock model that is refitted at every run (`probabilistic_model.py`). A persistent `model.*` breach demotes the *bound* champion or paper-canary model, which is a different model. No model is bound today, so nothing was demoted. **Not changed here: needs a decision.** |

A persistent breach also starts a drift-triggered retraining cycle and pauses entries of `model_predictive_long`.

## What replaces it (`model_performance_monitor.py`)

- **Whole sessions.** A session is the unit. The newest evidence is the newest session whose predictions have matured.
- **Per horizon,** and never across a change in the set of models that produced the predictions (the only model
  identity a prediction records).
- **The same stocks on both sides:** those predicted in at least 80% of each window's sessions.
- **Windows that share nothing:** a gap of one horizon lies between them, so no outcome is counted twice.
- **Periods of one horizon.** Forecasts made on neighbouring sessions share most of their outcome, and stocks move
  together, so the comparison is between period means: 10 periods of 1 session, or 3 periods of 5, or 3 of 20, against
  two to four times as many before.
- **Beyond the limit and beyond the noise.** The limits are unchanged (hit rate down 15 points or Brier up 0.10 for a
  breach; 10 points or 0.05 for a warning). A change counts only if it is also larger than the variation between
  periods explains (one-sided 97.5%).
- **Counted once per piece of evidence.** A model breach is counted again only when a newly matured session still
  shows it; two in a row make it persistent. Reading the same predictions again changes nothing, and neither does a
  restart. Broker, data, risk and infrastructure checks are counted exactly as before.

Sessions of predictions needed before a first reading: 32 for the 1-session horizon, 55 for 5 sessions, 220 for 20.

The two distribution checks (`model.prediction_distribution`, `model.input_features`) get the same counting rule.
Their windows are still the newest 30 rows against the 90 before: on a normal day that compares the last stocks in
alphabetical order with the others. Both are clear in production. **Not changed here.**

## Replay on production's stored predictions

6,421 predictions, 98 stocks, 52 prediction sessions from 2026-09-09 to 2026-12-28 (the full list of about 48 stocks
only from 10-27), read from the deployed app on 12-28. The rows could not be copied off the server, so the replay ran
in the browser on a copy of the new method that gives the same numbers as the Python on a shared generated data set
(both horizons, to four decimals).

| | Old check | New check |
|---|---|---|
| Today (stored rows of 12-28) | breach: 33.3% against 57.8% | 1-session: clear. Recent 10 sessions (12-11 to 12-24) 52.0% hit rate, Brier 0.252; baseline 30 sessions (10-27 to 12-09) 48.6%, Brier 0.264; change +3.4 points where 7.4 are needed; 45 stocks |
| Days it could judge | 44 | 11 for the 1-session horizon (12-11 to 12-28); none yet for 5 sessions (37 of 55 sessions) or 20 (23 of 220) |
| Breach days | 3 by insertion order (11-10, 11-12, 11-27); 10.8% of days under random order | 0; the change stayed between -1.6 and +4.6 points |

The as-of replay of the old check is approximate: it does not know the order the database returned rows in, and it
treats a prediction as scored a fixed number of prediction sessions after it was made.

Two things the replay shows that are not about the monitor:

- The 1-session forecasts hit 48.6% to 52.0% with a Brier score of 0.25 to 0.26. A coin scores 0.25. They are not
  getting worse; they show no skill to lose.
- Predictions were made on 52 of about 77 sessions since 09-09, and 197 older predictions were never scored.

## Old and new on simulated forecasts with a known change

`scripts/model_monitor_comparison.py`, 60 runs a scenario, 40 stocks that move together, three horizons, a forecaster
with a 58% hit rate and a Brier score of 0.24 (production's baseline figures) whose quality changes on a known session.
Each check is read once a session for 60 sessions before the change and 80 after.

| Scenario | Old: sessions in alert before / after | New: sessions in alert before / after | New: found within 20 sessions | New: median delay |
|---|---|---|---|---|
| No change | 13.1% / 13.6% | 0% / 0% | - | - |
| Skill lost (58% to 50%, under the limit) | 13.1% / 14.2% | 0% / 0.6% | 12% | 13.5 sessions |
| Forecasts turn wrong (58% to 40%) | 13.1% / 13.6% | 0% / 49% | 100% | 11 sessions |
| Forecasts turn badly wrong (58% to 33%) | 13.1% / 11.6% | 0% / 80% | 100% | 8 sessions |
| Overconfident with no skill (Brier up 0.1 or more) | 13.1% / 20.7% | 0% / 62% | 100% | 9 sessions |

- **False alerts.** The old check alerted on 13% of sessions with nothing wrong, in every one of the 60 runs. The new
  one never did in 8,400 quiet sessions; it read one unconfirmed breach, which the wait for a second matured session
  filtered out.
- **Missed deterioration.** The old check's alert rate hardly moves when the forecasts really get worse (13.1% to
  13.6%), because once the change has lasted three sessions both of its windows are after it. It "finds" every change
  within five sessions only because it alerts every few sessions anyway.
- **Detection delay.** The new check needs 8 to 11 sessions, because its recent window is ten sessions and it waits
  for a second matured session. That is the price of the zero false-alert rate.
- **A loss of skill smaller than the limit** (8 points against a limit of 15) is, by the limits, not a breach. The new
  check reports it in 17% of runs within 80 sessions.
- The new check compares the model with its own recent past. A lasting fall stops being flagged once it fills the
  baseline too (about 40 sessions for the 1-session horizon), as the "after" columns show.

## Not done

- The bound model is still demoted on the per-stock model's predictions (decision needed: stop that, or monitor the
  bound model's own predictions).
- The two distribution checks still compare rows, not sessions.
- Nothing was checked on the deployed app: it needs a publish. The first run there will read "clear" for the
  1-session horizon and "not enough evidence" for the other two, and the stored count of 116 starts again.
