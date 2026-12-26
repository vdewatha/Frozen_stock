# Calculation audit, 26 December 2026

Paper only. Nothing was traded, no stored result was changed, no holdout data was read. Code reviewed at `f4a4848`.

## Update, later on 26 December

* **M3 and M4 are fixed on `main`** by [vdewatha/Frozen_stock#151](https://github.com/vdewatha/Frozen_stock/pull/151), so their two tests now pass. I checked
  that fix against my own replay of the 1,739 withheld trades: every trade enters on the right day, and all 1,596 finished trades
  have the same exit day and return. With both fixed, all seven gates with enough trades read "earning its keep", including the
  stop-loss guard (−155 bps). Trades withheld by an outage are now counted apart. The next daily report recomputes its whole window.
* **M1 is approved and fixed** in [vdewatha/Frozen_stock#156](https://github.com/vdewatha/Frozen_stock/pull/156).
* **M17 is approved and fixed** in the pull request that adds this line. On 2026 prices, 15.8% of 19,790 technical labels were wrong,
  close to the simulated 14.8%. The filter picks up the corrected labels at its next weekly retrain.
* **The last 14 are fixed** in the pull request that adds this line: M8 to M14, M16, M18 to M20 and M23 to M25. See the next section.
  The rest of this report describes the code as reviewed.

## The last 14 fixes: past evidence and how to correct it

No stored row was changed and no pass mark was loosened. All 29 audit tests pass without a marker, and
`tests/test_math_audit_fixes.py` adds the edge cases.

**M24 has probably already happened to the real book.** In the saved book record (10 November to 24 December), all 64 rows show a
dividend of 0. SGOV went ex-dividend on 1 and 18 December: its price fell $0.31 and $0.29 with 528 and 740 shares held. The
profitability investigation puts the dividends missing from this book at $474.62 ($417.76 SGOV, $56.86 VOO), so the passive arm
looks about 0.5% worse than it was. I could not see why they are missing. If the database has `distribution_accrual` rows for those dates, they came
late: this fix then books later ones, and the 18 December one too if it is deployed in time for the 5 January session (10 sessions). If it has none, the
dividend download itself needs a look.

| # | What changes from now on | Past evidence affected | Reversible correction |
|---|---|---|---|
| M8 | Backtest size no longer depends on the share price. | Strategy experiments and candidate backtests on shares under about $33 at a 3% stop, $50 at 2%, $20 at 5%. In the 66-symbol file: BCS, NIQ, ONON. | Rerun those symbols and store new results beside the old ones. |
| M9 | A rule's discovery check no longer sees the holdout. | Every saved discovery grade. The two explore rules have thin margins (lower bounds +4.5 and +2.4 bps), so either could change. Nothing was ever "proven", and M9 does not touch the check that all 264 failed. | The next Sunday run grades them again. Compare it with the last run before acting on a change of tier. |
| M10, M14 | A prediction whose horizon has not ended is looked at again. A label uses one provider. | Outcomes stored as "unknown", and labels ending on a day two providers share. | Old "unknown" rows stay; reports work out the label beside them. Old "resolved" rows with rule version v1 can be compared with a fresh calculation. |
| M11 | Importing the same prices again keeps their first import time. | Predictions already marked as using later data. **Lost for good:** the original import times were overwritten. | None. They stay "unknown". |
| M12 | New trials record the model's costs. | Every trial so far has unknown costs. Their records are sealed with a hash, so they are left alone. | Start a new trial. |
| M13 | The drift alarm can go off, and feature values are recorded. | Every "stable" verdict so far compared nothing. Such decisions now read "unknown". | None possible: only a hash was kept. |
| M16 | A stray row no longer distorts breadth. | Stored daily breadth values and the breadth history file. | The file rebuilds itself within 7 days. Stored values can be recalculated into a separate series. |
| M18, M19 | A constant feature no longer raises a false alarm. The worst fill counts. | Old monitoring checks, and any demotion they caused. | Look for input-drift breaches above 1,000 deviations: those are false. |
| M20 | An older bar is never scored as the latest. | `model_predictive_long` signals after 14 straight gains. Rare. | None needed. |
| M23 | Several open trades in one stock add up. | Advice from the old simulator, which can no longer trade. | None needed. |
| M24 | A late dividend is booked in the next session, if it is at most 10 sessions old. | The book's daily rows, as above. | See below. |
| M25 | A dividend already in Alpaca's price is not added again. | None found: the saved closes are Yahoo's, unadjusted. | None needed. |

**Correcting the book's old dividends (M24), not done here.** Skip any dividend already listed under `late_distributions`. For each other
affected session, add a second `sleeve_daily_pnl` row with the
dividend included and a note naming the row it replaces. The scorecard, the sleeve guardrail and the defensive sleeve already use the
last row of a session. `evaluate_cycle` does not: it would count that day twice, so change it first. To undo, add the
original row again.

**What to expect after deployment**

* Fewer than 20 fills in a week: one bad fill now decides the execution check, which can pause the bot at 1% slippage. That is what
  the check says it does. It compares with the limit price, which a limit order cannot normally exceed.
* The drift alarm compares two halves in time order. On simulated data without drift it was wrong 0.8% of the time with 30
  decisions over 2 symbols and never with 3 or more symbols, but 19% of the time with 1 symbol. A one-symbol trial needs more decisions.
* While a trial is running, its newest predictions are always unfinished, so data health reads "unknown". Judge a trial
  after its last horizon has ended.
* A dividend during the horizon changes Yahoo's adjusted history, so the prediction reads "restated" and gets no credit. This is
  the existing rule, not a bug I fixed.
* A stop tighter than about 1% now gives no trades at any price in a backtest, because the position would cost more than the account. No
  current strategy uses one.

**Found on the way, not changed**

* Version 1 of the model features limits every value to between −5 and 5, and RSI runs from 0 to 100. So the RSI feature is
  exactly 5 on 99.9% of simulated days and tells the model nothing. Version 2 fixes this but is not what the forward trial uses.
* `scripts/run_sector_reversal_backtest.py` (`with_excess`) has the same mistake as M9. Its study is closed, so I left it reproducible.
* `paper_trading.py:101` has the same $1 floor as M8. That simulator is switched off.

## Summary

**The core arithmetic is right. The mistakes are in how some reports line up dates, exits and samples.** Profit and loss,
fees, drawdown, Sharpe, profit factor, confidence intervals, the sequential tests, position sizes and backtest exits all matched
versions I wrote independently. I found 27 calculation bugs. I found none that makes the bot size or price an order wrongly
with today's settings, but several feed automatic decisions.

The five that matter most:

1. **The report that judges the safety gates enters every trade one session too late (M3) and drops some exits (M4).** On the
   1,739 withheld trades with an exit plan, all were late. Results move by 2.0 percentage points per trade on average, and 21%
   switch between win and loss. One gate changes verdict: the stop-loss guard reads "costly" (+26 bps a trade) but is "earning
   its keep" (−155 bps) when timed correctly.
2. **A forward experiment can be closed by rounding noise (M1).** If its first 60 trades fall in one calendar month, the stop
   rule closes a strategy with no edge or loss about half the time (48.7% in simulation).
3. **A forward experiment can hardly pass its "beats holding the index" check (M2).** The check averages in about three years from
   before the experiment began. In simulation a strong, real edge passed 0% to 12% of the time instead of 64% to 100%.
4. **The model accuracy record cannot reach "sufficient" (M10 to M13).** Most predictions are filed as "unknown" for good, trading costs
   are never found, and the feature-drift alarm cannot go off. This blocks graduation, so it fails on the safe side.
5. **The filter that learns from past trades is taught the wrong exits (M17).** It learns 3% target and 10 sessions; the
   strategies now trade 6% and 20. About 15% of its labels are wrong.

**Fixed in the separate fixes pull request (9):** M2, M5, M6, M7, M15, M21, M22, M26, M27. None touches orders.

**Needs your approval (18):** the rest, because each fix would change an entry, an exit, a gate, a pause or a promotion check.
I would start with M1, then M3 and M4 together, then M17.

**Past verdicts.** Recompute the gate-cost and setup-shadow records after M3 and M4. No gate that the experiment engine is allowed to change had
reached a verdict in that record, so M3 has not led it to loosen one. No forward experiment has reached its
verdict sample as far as the repository shows; I could not read the live record. Details are in "What to recompute".

## How to read this

* **Bug**: the result contradicts what the code, its label or its documentation says. Each has a test in
  `tests/test_math_audit_findings.py` that fails today for the stated reason. The build turns red if one is fixed without removing its marker.
* **Judgement call**: a defensible choice I would make differently. Listed separately, not changed.
* 1 bp is 0.01%. Paths are under `artifacts/api-server/backend/app/services/` unless shown otherwise.
* "Real data" means the withheld trades, fills and prices saved by the profitability investigation
  ([vdewatha/Frozen_stock#148](https://github.com/vdewatha/Frozen_stock/pull/148)). Other sizes are simulated and say so.

## Bugs that feed automatic decisions

| # | Where | What goes wrong | Size | What it affects |
|---|---|---|---|---|
| M1 | `yardstick.py` `clustered_t`, used by `verdict_stats.py` and `forward_experiments.py` `stop_rule` | With one cluster (one month, or one entry date) the spread is rounding noise, so t is about ±10¹⁵ instead of "not available". | Simulated: 48.7% false closures at 60 trades in one month. | Stop rule blocks a candidate's entries; also the t ≥ 2 promotion checks. |
| M3 | `gate_cost.py:244` `score_trade`, `:147` `blocked_trades` | The bot decides on yesterday's bar and buys today. The replay treats today as the decision bar and buys tomorrow. `setup_shadow.py` does it correctly with the same scorer, so the two disagree. | Real: 1,739 of 1,739 late; mean difference 205 bps; 21% flip; all-trade mean −111 vs −125 bps. | Gate-cost panel, `loss_alternatives`, `decision_review`, and lessons that make the experiment engine test turning gates off. |
| M4 | `gate_cost.py:317` `_exit_signals` | Exits are looked up by strategy name. Discovered rules (`rule_…`) are not in that table, so their own exit is ignored. | Real, 105 rule trades: −96 bps without the exit, −49 with it; held 8.1 vs 1.9 sessions. | As M3, plus the setup shadow. |
| M8 | `backtester.py` `run_backtest` | The assumed loss per share is never below $1, so shares under about $33 are bought too small at a 3% stop. A split changes the result. | Simulated: a 10-for-1 split cut a 5.3% return to 2.1%. In the 66-symbol price file only BCS, NIQ and ONON were under $33. | Strategy experiments and candidate evidence. Not live sizes. |
| M9 | `strategy_discovery.py:332` | The average drift subtracted in the discovery check includes the two holdout years. | Error = holdout share × the drift difference × days held. If the holdout rose 5 bps a day faster and is a fifth of the data, a 5-session trade is off by about 5 bps. | Which discovered rules are admitted; the holdout is not fully untouched. |
| M16 | `market_gauges.py:109`, `:287` | One missing or extra row voids a stock's 200-row average, and an average from before the gap is used. | Simulated: an extra Saturday row in 1 of 500 stocks gave 43.0% breadth, truth 87.8%. How often real downloads contain one is unknown. | Breadth gauge and any breadth gate. Breadth sizing is off by default. |
| M17 | `meta_label.py` `STRATEGY_BARRIERS` | Says labels follow each strategy's real exit, but uses 3%/3%/10 sessions where the technical strategies declare 3% stop, 6% target, 20 sessions. | Simulated: 14.8% of 18,537 labels differ; win rate 43.8% vs 31.1%. | The entry filter, which can switch itself to enforcing. |
| M18 | `stock_monitoring.py:174` | A feature that never varied in the baseline has no spread, so any change is divided by almost zero. | One RSI of 4.8 among 5.0s reads as 6.7 million deviations, "breach". | Input-drift alarm, which can demote a model if it persists. |
| M19 | `stock_monitoring.py:349` | With few fills the "95th percentile" is a lower one. With 10 it is the 9th worst, so the worst fill is ignored. | One 5% slip in 10 fills reads as 0. | Execution safety check; it under-reports. |
| M20 | `probabilistic_model.py:124` | After 14 straight gains RSI is undefined, so an older bar is scored and called the latest. | Example: three sessions old. 0 of 200 random series, so rare. | `model_predictive_long` signals. |
| M24 | `target_weight_book.py` `record_daily_pnl` | Each session is recorded once, so a dividend published a day late never reaches the return. | About 35 bps on SGOV for each late payment. | Passive arm's return, and so the pause check on sleeves. |
| M25 | `target_weight_book.py:504` `daily_close` | Alpaca's prices already include the dividend, and it is added again. Needs Yahoo prices to be missing around the date. | About 35 bps per payment. | As M24, opposite sign. |

## Bugs in the model accuracy record

These feed the accuracy report and the graduation blockers (`stock_paper_graduation.py`), not orders. Fixing M10 to M12 would
remove blockers from that gate, so I left them for approval. Fix them together: any one alone changes little.

| # | Where (`stock_accuracy.py`) | What goes wrong |
|---|---|---|
| M10 | `:162` `resolve_trial_outcomes` | A prediction checked before its horizon ends is stored as "unknown" and never checked again. The check runs on every observation. |
| M11 | `:103` `_feature_contract` | Importing identical prices again updates their import time, so the prediction looks as if it used data from the future. Imports run daily. |
| M12 | `:132` `_cost_rate`, `stock_forward_trial.py:1061` | A trial copies `cost_assumptions` from the model manifest. The trainer writes the costs under other names, so they are always missing. |
| M13 | `:270` `_drift` | The score cannot exceed about 2.0 however large the change, and the alarm needs more than 2.0. A million-deviation shift reads "stable". The observations also store only a hash of the features, so in production it compares nothing. |
| M14 | `:121` `_future_label_rows` | With two price providers, one day counts as two sessions, so a label can end too early. |
| M15 | `:476` | `total_return` adds returns while the drawdown beside it compounds them: 10.0% against a true 8.3% in a 20-trade example. **Fixed.** |

## Bugs in reports and older code

| # | Where | What goes wrong | Size |
|---|---|---|---|
| M2 | `forward_experiments.py:1029`, `:1078` | The daily series covers all 800 loaded bars, so about three years of holding nothing are compared with an index arm. Used by the `yardstick_excess` promotion check, which only makes a candidate eligible for review. **Fixed.** | Simulated, real edge, 120 forward sessions: −0.4 bps a day, t −0.35, instead of +8.9, t 3.62. Without an edge, neither version passed. |
| M5 | `trade_attribution.py:614` | When a position is sold in several orders the reference price ignores order size, but the exit price does not. **Fixed.** | Constructed: −421 bps shown where the truth is 0. Real: 2 such exits, both 0. |
| M6 | `headline_return.py` `_close`, `paper_trade_scorecard.py:545` | The start and end price of the index can come from different providers, adjusted for dividends at different times. **Fixed.** | About 0.26 points per missed quarterly dividend, or the whole ratio after a split. |
| M7 | `paper_trade_scorecard.py:558` | If the window starts before the account did, SPY is measured from the earlier date. **Fixed.** | Saved 120-day scorecard: SPY starts 28 August, account funded 11 September: −3.22% vs −3.15%. Larger for longer windows. |
| M21 | `live_operations.py:469` | A misplaced bracket crashes the live-operations page as soon as a live account exists. None does. **Fixed.** | Page fails. |
| M22 | `portfolio_allocation.py:292` | Crashes when there are no candidates, and otherwise reports the last candidate's gate as the overall one. **Fixed.** | Page fails. |
| M23 | `portfolio_allocation.py:179` | Several open trades in one stock and strategy count as one. Left, because the figure drives add/trim advice in the old simulator. | 1% shown for 3%. |
| M26 | `defensive_sleeve_rule.py:295` `stats` | Drawdown misses a loss that starts on the first day. Research script only. **Fixed.** | 0% shown for 10% in an extreme example. |
| M27 | `strategy_scorecard.py:664` | The printed report still says an 80% win rate is required. That was dropped on 6 November. **Fixed.** | Wording only. |

M3's timing and the backtest/paper mismatches were first reported in `decision-pipeline-audit-20261226.md` (finding 7, branch
`claude/decision-pipeline-audit-3c26c7`). I confirm that finding independently; the sizes here are new.

## Smaller problems, no test

* `defensive_sleeve.py:332`: after more than 30 sessions of downtime, the shadow record silently skips the older ones. Reproduced: 55 elapsed, 30 kept. No capital is involved.
* `paper_trading.py:622`: "average drawdown" is the worst single trade, and a gain counts as a drawdown. Old code that nothing reaches.
* `trade_candidates.py:214`: the volatility cap always uses a 1% risk limit, not yours. No effect while yours is 1%.
* `triple_barrier.py`: a missing opening price on a time-limit exit gives an empty return labelled as a loss. The trusted price loader rejects such rows first.
* `experiment_admission.py`: years to a verdict are rounded before the 2-year limit, so 2.04 passes.
* `engine_audit.py` `multiple_testing`: an experiment without setups or rows would subtract one trial. None of the 27 saved experiments is like that.
* `meta_label_primary.py`: the replayed RSI(2) exit differs from the live one only on exact ties, 9 of 60,000 simulated bars.
* `backtest_statistics.py` `newey_west_t`: with no lags it is described as the ordinary t but is 1% higher at 50 observations.

## Judgement calls

**One needs your decision: the headline index comparison.** The Overview starts VOO from the 11 September close. A code comment says it starts from
the close *before* the account opened, but an existing test and the text on screen say 11 September. From the 10 September
close, VOO's price change is 0.82 points better, about $820 on $100,000. So the bot's lead over the index looks about $820 better than it would under the comment's rule.

Statistics:

* **Few clusters.** The clustered t is compared with 2 however few months there are. With no edge it passes one-sided 19.8% of the time at 2 months, 9.1% at 4, 6.4% at 6
  and 4.4% at 12, against 2.3% nominal. I would use the t distribution with (months − 1) degrees of freedom. This belongs with the M1 fix.
* **Power.** Sizing a sample so that the expected t is 2 gives about a 50% chance of detecting a real effect of that size.
* **Multiple tests.** The Sharpe hurdle takes its spread from the current run only. With one or no recorded Sharpe ratio it applies no penalty at all, even after 500 trials.
* **Sample discounts.** Three places use one same-date formula; two others use a different one, and there are two correlation estimates.
* **Unequal comparison.** Idle cash earns T-bill interest in the passive arm but nothing in the candidate.

Trading measures:

* **Unfinished trades** are left out of gate-cost averages, which over-counts quick stop-outs. The profitability report found this too.
* **Unknown fees** count as zero in the cost calibration. A flag says so, but the total does not.
* **Accuracy** scores close-to-close moves before costs; the model predicts open-to-open moves after costs. Labels differ on 6.1% of simulated rows.
* **`max_risk_per_trade`** means position size in one place and loss at the stop in another.
* **Daily return of the passive book** adds half of the day's deposits to its base: 111.8 bps against 103.6 on invested money in a simulated funding month.
* **A deposit on the account's first day** counts as profit in the headline, because only its date is stored. A later deposit is handled correctly.
* **Splits during a holding period** are not handled in round trips or in the book's daily return.

## What to recompute

| Record | Why | Could a conclusion change? |
|---|---|---|
| Gate-cost rows, and `decision_review` and `loss_alternatives` built on them | M3, M4 | **Yes.** The stop-loss guard flips from costly to earning. No other gate did, and none of the 11 gate-and-strategy pairs with a verdict did. |
| Setup-shadow rows for `rule_…` strategies | M4 | Possibly; they decide which settings get tested. |
| Withheld-trade tables in the profitability investigation | Same next-day entry as M3 | Numbers yes. I did not re-run its tables. |
| Discovery admissions near the pass line | M9 | Possibly. |
| Meta-label models trained since the exits changed | M17 | **Yes**, retrain before relying on them. |
| Forward experiments closed by the stop rule with all trades in one month | M1 | **Yes**, if any exist. |
| Forward-experiment reviews | M2 | Corrected at the next review. |
| Defensive-sleeve decision of November | M26 | Unlikely; its windows start in 2008 and 2015 and the deep losses came later. Not re-run. |

Stored rows should be kept and new ones added beside them.

## Checked and found correct

"Measured" means compared with an independent version in code. "Read" means checked by reading only.

| Quantity | Where it is computed | Result |
|---|---|---|
| Realized P&L, fees, open quantity | `paper_trade_scorecard`, `forward_evaluation`, `paper_short_performance` | Measured: exact on random partial fills. `trade_mistakes`: read. |
| Unrealized P&L | Broker figures, `paper_trade_scorecard`, `trade_scorecard` | Read |
| Returns and compounding | `backtester`, `triple_barrier`, `memory_replay`, `defensive_sleeve` | Measured, except M15 |
| Drawdown | `backtest_statistics`, `backtester`, `memory_replay`, `sleeve_guardrail`, `live_mandate` | Measured, except M26 |
| Sharpe and Sortino | `backtester`, `backtest_statistics` | Measured |
| Win rate, expectancy, profit factor | `paper_trade_scorecard`, `forward_evaluation` | Measured; the second read only |
| Transaction costs | `triple_barrier`, `defensive_sleeve_rule`, short simulation | Measured |
| Slippage | `trade_attribution`, `feed_hygiene` | Measured: both agree. Weighting: M5. |
| Position sizing | `position_sizing`, `stock_paper_autotrader`, `target_weight_book` | Measured: fixed, volatility and Kelly sizes; caps held on random cases |
| Exposure | `portfolio_risk`, `strategy_allocation` | Concentration cap measured on 200,000 cases; M23 aside |
| Indicators (RSI, ADX, ATR, Bollinger, moving averages) | `strategies`, `feature_pipeline`, `scalp_research` | Measured |
| Look-ahead | Features, 19 rule features, labels, train/test gaps | Measured: changing future prices changed no past value. M9 is the exception. |
| Calibration (Brier, log loss, calibration error) | `model_diagnostics`, `stock_accuracy` | Measured |
| Wilson intervals | Four copies | Measured: agree |
| Bootstrap intervals | `backtest_statistics`, `meta_label` | Measured: a 95% interval covers 94% on independent data, about 90% when returns are strongly linked |
| Deflated Sharpe, expected best of N | `backtest_statistics` | Measured, and against simulation |
| Sequential verdict | `decision_evidence` | Measured: at most 3.5% false alarms at a 5% limit, looking repeatedly at six kinds of data |
| Evidence tests for adopted changes | `verdict_stats` | Betting test measured; Catoni version and overall error budget read |
| Benjamini-Hochberg | `signal_autopsy` | Measured |

**Not computed by the app:** a time-weighted account return (the headline is a dollar comparison and says so), and an account-level Sharpe or
Sortino ratio (only backtests have them).

## Limits

* I had no production database, so sizes come from saved exports or simulation, as marked.
* The dashboard's arithmetic was read, not run. No error was found in the main panels; the rest were only searched.
* Not reviewed line by line: `stock_paper_ledger.py`, `strategy_improvement.py`, `stock_promotion_readiness.py`, `paper_cash_policy.py`,
  `loss_diagnosis.py`, `news_tone.py`, online research models. Treat these as unchecked.
* The `hypothesis` package was not added. The shared Python environment lacks it and other sessions run the same suite, so the property
  tests use seeded random generators.

## Files

* `tests/math_reference.py`: independent formulas, never imported by the app.
* `tests/test_math_audit_reference.py`: 24 passing tests, app against reference.
* `tests/test_math_audit_findings.py`: 29 tests for the 27 bugs. The two for M3 and M4 pass now; the other 27 are expected failures. The
  fixes pull request turns 10 of those into passing tests, and the M1 pull request 2.
