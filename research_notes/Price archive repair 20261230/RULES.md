# Repairing the November whole-market price archive: rules fixed before any backtest was re-run (2026-12-30)

Source (never written to): `~/.paper-training/dip-rules-full-market-20261112`. This is a replication of finished studies on
corrected prices, not a new study. No setting, threshold, universe or cost changes. Written after inspecting the price faults and
before computing any strategy result on repaired prices.

## Repairs, in this order
1. **Cutoff.** Drop every bar after 2026-11-11, SPY included (11-12 was fetched mid-morning).
2. **Impossible prices.** Drop a series with any non-positive adjusted open, high, low or close (OXAC).
3. **Before listing.** AQB starts 2017-01-19 (first regular Nasdaq day per its 10-K).
4. **Carried-forward bars.** Drop runs of 20 or more consecutive zero-volume bars.
5. **Corporate actions with a second source.** Yahoo is asked for every kept ticker (widened from the grid and flagged series before any backtest was run).
   Same company = median absolute daily return difference below 0.1%. A lasting level step (median of 5 sessions before vs after) of
   more than 2% on a day whose returns differ by more than 2% is a disagreement. Take Yahoo's return, by rescaling every earlier
   adjusted price, when Yahoo records a split ratio that day and no cash dividend above 5% of price the same day, provided Yahoo's
   absolute return is under 35%. Otherwise the disagreement is unresolved.
   A series with more than 6 such steps is treated as a different company's prices, not repaired.
6. **Adjustment-made jumps without a second source.** Where the adjusted return exceeds the raw return in size by more than 10% and
   the adjustment factor itself moved more than 10%, the day is unresolved.
6b. **Relisted equity without a gap** (added after the dry build, before any strategy result). A one-day gain above 500% on volume
   below 20 times the prior 20-session median is unresolved: old shares joined to new ones (WLL, 2020-09-02). A real spike trades on
   extraordinary volume (TPST, 2023-10-11) and stays.
7. **Breaks.** At every unresolved day, and at every gap of 20 or more sessions, the series is cut in two: no holding period, indicator
   or lookback crosses it. An open position closes at the last close before the cut. No price is invented.

## Arms
- **A published**: the source as each study read it (must reproduce the saved result first).
- **B repaired**: rules 1-7.
- **C strict**: B, and also cut at every remaining `unadjusted_split` / `adjustment_error` flag of the 12-30 scan. This removes real
  crashes and flatters a long-only rule, so it is a bound, not an estimate.

A verdict "changes" only if a study's own frozen pass rule flips. Nothing is promoted from this; a flip would be a reason to look, not a result.
