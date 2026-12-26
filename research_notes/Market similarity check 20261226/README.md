# Market similarity: does it forecast? (2026-12-26)

Historical exploration only. This history has been searched many times; nothing here is forward evidence and
nothing here changes a strategy, a gate, a holdout or a model.

## Question

Do past sessions that looked like the current one predict SPY's next 5 or 20 sessions better than the plain
average of all earlier sessions?

## Data

SPY and the 30 single stocks of the app's list found in the whole-market daily bar cache, Alpaca SIP daily bars,
2016-01-04 to 2026-11-12. Described sessions: 2,281, from 2017-10-17 to 2026-11-12. The cache holds no sector
ETFs, so the two sector numbers were left out; seven numbers were used.

## Fixed before the run

* Each session is described with numbers known at its close, each scaled with earlier sessions only.
* A comparable session is used only once its own outcome was known on the day of the forecast.
* Three methods (nearest 60 sessions, k-means groups refitted every 21 sessions, a trend-by-volatility grid) and
  two horizons (5 and 20 sessions), each against the plain average of all earlier sessions.
* Forecasts are made on sessions one horizon apart. A method passes only with a t of 2.6 or more on the gain in
  squared error, since six comparisons are made at once.

## Result

| Method | Horizon | Forecasts | Gain over the plain average | t | Reading |
|---|---|---|---|---|---|
| Nearest sessions | 5 | 403 | -6.0% | -2.81 | worse than the plain average |
| Groups | 5 | 403 | -1.1% | -1.03 | no better than the plain average |
| Simple grid | 5 | 403 | -3.5% | -2.19 | no better than the plain average |
| Nearest sessions | 20 | 100 | -17.8% | -3.84 | worse than the plain average |
| Groups | 20 | 100 | -2.0% | -0.90 | no better than the plain average |
| Simple grid | 20 | 100 | -6.1% | -0.97 | no better than the plain average |

No method beats the plain average. The nearest-sessions method is measurably worse than it at both horizons.

## What follows

The screen presents comparable sessions as a description of the past, not a forecast, and says so first.
Market similarity is not to be used as a gate, a size or a signal on this evidence.

## Known flaws

* Sector spread and sector co-movement were not tested here; production stores the sector ETFs, so the live
  screen's own walk-forward table covers them on the stored five years.
* One decade, mostly rising.

## Reproduce

See `similarity_check.py`.
