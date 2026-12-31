# Repairing the whole-market price archive, and re-running six studies on it (30 December 2026)

Research only. No strategy, gate, stored result or app code was changed. This completes part two of `Data forensic audit 20261226`,
which could not reach the price cache.

**No verdict changes on repaired prices.** Nothing that failed now passes. An outside audit of the cache on 30 December had
recommended repairing it and repeating the earlier experiments; this checks that audit's claims and does both.

## Method

1. Each study's own code was run on the original cache. All six reproduced their saved results exactly.
2. The repair rules were fixed in `RULES.md` before any strategy result was seen on repaired prices. `RULES.sha256` holds three
   hashes: the first draft, the Yahoo coverage widened, and rule 6b added after a dry build.
3. The same code was run on the repaired prices (B), and on a stricter copy (C) that also cuts at every remaining suspicious jump.
   C removes some real crashes, which flatters a long-only rule: it is a bound, not an estimate.

A jump confirmed by Yahoo is rescaled. A jump nobody can confirm cuts the series in two, so no hold or lookback crosses it. No price is
invented. `changes.csv` lists every change.

## Results

| Study | Published | Repaired (B) | Strict (C) | Passes |
|---|---|---|---|---|
| Experiment grid, 13 settings, 867 stocks (mean per trade, bps) | -20.1 to -7.2 | -20.1 to -6.8 | -20.0 to -6.7 | 0 of 13 |
| Dip rule, candidate 2 (net / against SPY, bps) | -18.8 / -41.1 | -18.4 / -40.9 | -19.0 / -41.5 | no |
| Dip rule, candidate 5 | +25.6 / -36.4 | +25.8 / -36.2 | +25.6 / -36.5 | no |
| 50-day breakout, no gate | +4.3 / -99.5 | +5.7 / -97.1 | +5.6 / -97.2 | no |
| 50-day breakout, ADX gate | +4.3 / -99.6 | +5.7 / -97.2 | +5.5 / -97.3 | no |
| 50-day breakout, SPY 10-day gate | +10.0 / -94.7 | +11.4 / -92.3 | +11.7 / -91.9 | no |
| 50-day breakout, SPY 50-day gate | +3.8 / -95.7 | +5.1 / -93.5 | +5.4 / -93.1 | no |
| Shadow ranking replay, the pre-set test (t) | 0.33 | 0.30 | 0.38 | no |
| 8-K filings, 75 signals (best t with 300 or more trades; needs 3.2) | 0.28 | 0.28 | 0.29 | none |
| House purchases, 60 sessions (against SPY, bps) | -91.0 | -91.6 | -91.5 | no |
| News rules, 12 (best against SPY, bps) | -40.3 | -39.6 | -40.9 | 0 of 12 |

The impossible three-session return that the 26 December audit narrowed to one stock is AQB: its bars before its Nasdaq listing gave
about 3,679 times the entry price. Without it the bottom tenth of the all-eligible universe moves from +1.24% to about 0.00%.

## What is wrong with the prices

| Fault | Extent |
|---|---|
| Spin-offs and share changes misadjusted by Alpaca, corrected from Yahoo | 127 days in 101 series |
| Provider disagreements with no clear answer, cut | 521 days in 302 series |
| Jumps made by the adjustment itself, no second source, cut | 73 days in 62 series |
| Bankrupt shares joined to the relisted company with no gap, cut | 34 series |
| Gaps of 20 or more sessions, cut | 778 gaps in 381 series |
| Frozen zero-volume bars, dropped | 189,660 bars in 624 series |
| Non-positive prices (OXAC), series dropped | 1 series |
| Bars before listing (AQB), dropped | 1 series |
| Bars of 12 November 2026, fetched that morning, dropped | 4,843 bars |

* Alpaca applied no adjustment at all to some spin-offs: XPO reads -39% on 2 August 2021 (Yahoo +4%), Pentair -33% (-1%), Yum -30%
  (-2%). The 26 December scanner looks only at moves beyond 60%, so it missed these.
* For CNX it multiplied the earlier prices by 8: -89.6% on 29 November 2017, against +0.25% on Yahoo.
* Oasis Petroleum "gains" 19,893% and Valaris 7,082% on leaving bankruptcy. The dead months are filled with frozen prices, so a check
  for missing bars does not see them.
* The partial final day reached the experiment grid and the ranking replay. The dip, filings, Congress and news studies already
  stopped on 11 November.

Of the 45 symbols the bot trades, one day changes: MRK on 3 June 2021 (-2.6% on Alpaca, +2.1% on Yahoo). The app reads Yahoo first and
Alpaca as the backup, so a spin-off on a day Yahoo is down could still look like a crash. That has not been seen to happen.

## Limits

* Yahoo confirmed 4,708 of the 8,719 series. Most of the rest are delisted, so a small missed spin-off there would remain.
* The first pass had Yahoo prices for 1,520 series; the table is from the second. The rules were the same in both, and the grid's 867
  stocks did not change.
* Not re-run: earnings drift, insider cluster buys, stocks in play, the SPY intraday rule and the market similarity check.
* The experiment grid is the 29 December whole-market check. Its script and data are on the research computer, not in this repo, so
  `grid_arm.py` and `pool_arm.py` run only there.
* Series that did not change kept their saved grid run, cut at 11 November. That shortcut matched a real re-run on 9 of 9 stocks.

## For the next whole-market test

Use `~/.paper-training/price-archive-repair-20261230/repaired`. It has the same layout as the original, which is untouched. A cut series
continues as `CIK:TICKER~2`. Its snapshot id is in `docs/research-data-snapshots.md`.

## Run it again

    python "../Data forensic audit 20261226/forensic_audit.py" bars ~/.paper-training/dip-rules-full-market-20261112 ~/data-audit
    python load.py  <work>
    python yahoo.py <work>
    python build.py <work> <out> ~/data-audit/flags.csv
    python dip_arm.py <out>/repaired <results>
    python pub_arm.py 8k|congress|news <out>/repaired <results>

The ranking replay's own script takes `<out>/repaired` as its cache.
