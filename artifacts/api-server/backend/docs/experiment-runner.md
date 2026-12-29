# The six-hourly experiment runner

`strategy_learning_batch_job` (every 6 hours, `app/tasks/celery_app.py`) plans a set of symbol and strategy
scopes; each scope runs `run_strategy_experiments(..., apply_promotions=False, skip_repeats=True)`
(`app/services/experiments.py`), which backtests the strategy's current parameters and a few alternatives on the
last 420 daily bars and stores one `strategy_experiments` row per alternative. It is research only: it never
applies parameters and never places or sizes an order.

An audit on 2026-12-28 asked why the app reported about 1,705 experiments a day, all rejected. Part of the answer
is the acceptance gates (see "Left for a decision"). The rest was defects in what was run, fixed here.

## What a batch runs

**Symbols.** Up to 25 active symbols a batch, in alphabetical order starting after the last symbol the previous
batch planned, wrapping at the end (`app/services/learning_batch.py`). Every active symbol is reached within
`ceil(symbols / 25)` batches. Before, it was the first 25 every time; SPY and QQQ were never tested.

**Strategies.** Rows that are not paused, retired or inactive and that have at least one setting to test. A
strategy is paired only with symbols inside its `symbol_scope()`.

**Settings.** The grid in `app/services/learning.py`: up to three settings for each of nine strategy families.
Each setting is merged into the row's parameters, so its gates (`regime_gate`, `vix_gate`, `market_gate_sma`),
exits and symbol scope stay as they trade. A setting equal to what the row already runs is left out. Strategies
with no grid (the ensemble, the hedge, sector reversal, discovered rules) have nothing to test here.

**Backtest.** Each parameter set is backtested with the exits its strategy declares
(`backtester.strategy_backtest_config`, from `exit_policy()`): 3% stop, 6% target and 20 days for the bracket
strategies; 10% stop, no target and 10 sessions for RSI(2), IBS, sector reversal and discovered rules; a row's
`stop_loss_pct`, `take_profit_pct` and `max_holding_sessions` override each. A row with `market_gate_sma` is
backtested behind the SPY market gate (`strategies/market_gate.py`), with the rule paper trading applies in the
entry protections. Paper trading itself is unchanged: `get_strategy` wraps the gate only when a backtest passes
SPY bars.

**Memory.** A stored row carries `paper_result_summary.run_key`: a hash of the strategy, baseline parameters,
candidate parameters and backtest method, plus the last bar date. A scope whose comparisons are all stored for
the same symbol and last bar date writes nothing and runs no backtest. An explicit run
(`POST /experiments/run`) is never skipped. Rows written before this change have no run key and never count.

## Rows a batch writes

Before: 25 symbols x 34 settings = 850 rows every batch, the same 850 comparisons each time, 11 of the 34 equal
to the baseline.

After, on the strategy lineup `seed_defaults` creates (47 active symbols; six strategies testable, the others
paused, retired or with no setting to test): 306 rows in the first batch on a new daily bar, 228 in the second
(the remaining 22 symbols), and none in later batches until a new bar arrives. That is at most 534 rows for
each trading day's bars, each a comparison that differs from its baseline. Production's count depends on which
rows are paused or retired there and how many symbols are active.

## Also fixed

- `POST /experiments/run` with `apply_promotions` wrote the candidate's keys in place of the row's parameters,
  which removed any gate, exit or scope key the candidate did not carry. It now merges onto the row.
- The research lab briefing counted "adopted" experiments by looking for the word "adopt" in the decision. This
  table's decisions are `rejected`, `needs_more_data` and `promoted`, so the count was always 0. It now counts
  `promoted`.

## Left for a decision

None of the following was changed. Each is an acceptance rule, and changing one is the owner's decision.

- **30-trade minimum** (`backtester.rejection_reasons`). On 359 evaluated bars most families cannot reach 30
  trades on one symbol; the audit found 83% of rows fail on this alone.
- **95% bootstrap interval of the mean daily return must exclude zero** (same function). 98% of rows fail it.
- **Profit factor 1.1, win rate 45%, score 0.15, drawdown 20%** (same function). The 45% win rate works against
  the 3%/6% bracket, which breaks even near 33%.
- **Cash and exposure-matched buy-and-hold comparisons** (same function). The audit found the
  buy-and-hold comparison non-monotonic.
- **Promotion path** (`experiments._decision`): the +0.03 score steps, the 0.95 deflated Sharpe, and the
  validation run on the last 20% of bars (83 bars), which has to pass `rejection_reasons` and so can never hold
  30 trades.
- **A promotion earned on one symbol applies to the strategy on every symbol.**

Fixing the exits and the market gate changes what some backtests measure (RSI(2), IBS and gated rows are now
tested as traded), so their trade counts and scores differ from rows stored before 2026-12-28. The thresholds
they are held to are the same.
