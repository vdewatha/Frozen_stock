---
name: Missing minutes and daily strategies
description: Which strategies a minute missing earlier in the session refuses, and why there are two flags.
---
A minute missing earlier in the session refuses only strategies that need every minute (`strategy_execution_policy.needs_every_minute`). A strategy that decides on completed daily bars declares `reads_daily_bars_only`; a `daily_bar_execution` strategy is covered already. The newest minute must be fresh either way.

**Why:** On 2026-12-28 MRK, PG and UNH missed only the 09:30 minute on the one-exchange feed, and six daily-price strategies refused them all day. The gap cannot change a signal computed from daily bars. The earlier fix (#151) covered only `daily_bar_execution` strategies.

**How to apply:** Do not set `daily_bar_execution` to get past a gap: it also changes entry times and accepts a late newest minute. Leave `reads_daily_bars_only` off for a strategy that reads minute bars. Do not raise `intraday_no_trade_max_run_minutes` to hide gaps. Signals written with a gap carry `features["execution_observation"]["session_gap"]`, so results from before and after 2026-12-28 can be told apart.
