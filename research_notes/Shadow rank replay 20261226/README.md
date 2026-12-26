# Shadow book ranking: historical replay (2026-12-26)

Historical exploration only. This price history has been searched many times, so nothing here is forward
evidence, and nothing here changes the shadow book, a strategy, a holdout or a model.

## Question

Does the research shadow book's ranking (rank-v1: equal parts six-month momentum skipping the last week,
one-week reversal and low 20-day volatility) pick stocks that beat the average stock?

## Data

The whole-market daily bar cache from the dip-rules study (`~/.paper-training/dip-rules-full-market-20261112`):
8,719 series including delisted stocks, Alpaca SIP daily bars by as-of date, 2016-01-04 to 2026-11-12.
Ranked sessions: 2,479, from 2017-01-03 to 2026-11-11.

## Fixed before the run

* Eligibility from the day's own data: a bar that day, at least 250 bars in the last 252 sessions,
  unadjusted close of $5 or more, 20-day median dollar volume of $20m or more.
* Entry at the next open, exit at the close of the h-th held session, h in 1, 3, 5, 10, 20.
* **The test:** top tenth minus all eligible, 5 sessions, on sessions 5 apart, among the 100 eligible stocks
  with the highest dollar volume that day (the point-in-time stand-in for the live book's hand-picked 100).
* Everything else (3 universes x 5 horizons x 7 comparisons) is description only.
* A stock with no bar on the exit day leaves at its last close in the hold; a stock with no bar on the
  entry day is not counted.

## Result of the test

| Measure | Result |
|---|---|
| Non-overlapping periods | 495 |
| Top tenth minus all | +0.03% per period (t 0.33) |
| Periods where top beat all | 52.1% |
| Years positive | 5 of 10 |
| First half / second half | -0.00% / +0.07% |
| Sequential test (the app's own) | undecided; range -0.27% to +0.33% |

The ranking shows no edge.

## Description only

Top tenth minus all, mean per period and t:

| Hold | 100 most traded | 500 most traded | All eligible (median 1,396) |
|---|---|---|---|
| 1 | -0.010% (-0.60) | -0.004% (-0.35) | +0.004% (0.37) |
| 3 | -0.020% (-0.35) | -0.006% (-0.13) | -0.379% (-1.01) |
| 5 | +0.032% (0.33) | +0.032% (0.43) | +0.028% (0.42) |
| 10 | +0.054% (0.29) | +0.083% (0.59) | +0.034% (0.25) |
| 20 | -0.452% (-1.30) | -0.089% (-0.34) | -0.127% (-0.50) |

* None of the three ingredients alone (momentum, reversal, low volatility) reaches |t| 2 in any universe or hold.
* Against SPY the top tenth is about level before costs and behind after the 25 basis point round trip.
* The top tenth falls less inside the hold: worst dip over 5 sessions -3.0% against -3.6% for all (100 most
  traded). That is lower risk from the low-volatility ingredient, not a higher return.

## Known flaws

* The all-eligible 3-session figures (bottom tenth +1.2%) are driven by what looks like a bad price bar; not
  traced, since it does not touch the test.
* Features are computed on the session calendar rather than on each stock's own bars; with at most two gaps
  allowed in a year the difference is small.
* The live book uses a list picked today; this replay uses the most traded stocks on each day instead.

## What follows

rank-v1 stays frozen as the forward baseline. It is not to be tuned on this history.

## Reproduce

    python shadow_rank_replay.py ~/.paper-training/dip-rules-full-market-20261112 results.json
