# How restrictions are judged, 31 December 2026

**Question:** the app calls each rule that withholds a BUY "costly" or "earning its keep". Can that be trusted?

**Before this change: no.** A verdict needed 30 finished trades and took the sign of their average. Trades withheld
on one day share that day's market, so the sign mostly repeated what the market did. A rule that blocked stocks at
random was called something nearly every time, half the time "costly". All 11 real verdicts matched the market's
direction, and all 11 rested on fewer than 30 trading days.

## What changed

One figure a day, and that figure is a comparison:

| Restriction | The blocked trade is compared with |
|---|---|
| Decides which stock (sector cap, earnings, cooldowns, shadow, ...) | The other listed stocks bought at the same open under the same exits. Stocks against stocks, ETFs against ETFs, at least 10 of them |
| Stops the whole day (market, VIX and breadth gates, announcements, pauses, stop-loss guard) | Holding cash. The other stocks were stopped too, so a same-day comparison would always read about zero |

- A trade is judged once its longest possible holding time is over, even if it ended early. Stops are reached sooner
  than targets, so judging trades as they finish lets the losers in first.
- Days are kept after they leave the 60-session window. The window alone is too short for most restrictions.
- The daily figures go to the test the app already uses elsewhere (`decision_evidence.sequential_verdict`). It can be
  read every day. Days that share a holding period count as fewer.
- A symbol off the fixed list has no fair comparison and is left out of the verdict (2% of withheld trades).
- The after-loss report uses the same rule.

## Check on random and real effects

Real prices from 2017 to October 2024, delisted stocks included, 1,000 simulated bots per row with 45 stocks each,
read every ten sessions for three years by the app's own code. "False" is any verdict on a restriction that has no
effect. "Found" is the right verdict for one worth 1% a trade.

| Restriction that blocks | Old rule, any verdict | False in 1 year | False in 3 years | Found in 1 year | Found in 3 years |
|---|---|---|---|---|---|
| Random stocks, every day | 100% | 0.8% | 2.1% | 100% | 100% |
| Random stocks, half the days | 100% | 0.6% | 1.7% | 100% | 100% |
| Random stocks, two or three a day | 98% | 0.8% | 2.5% | 69% | 100% |
| The same four stocks for weeks | 100% | 4.5% | 7.0% | 68% | 100% |
| One stock for weeks | 96% | 5.3% | 7.5% | 23% | 66% |
| Similar stocks for weeks | 100% | 7.0% | 10.7% | 96% | 100% |
| Random whole days | 72% | 3.3% | 6.9% | 18% | 75% |

The opposite verdict on a real effect came up in under 1% of runs. For whole days, "false" includes runs in which the
market really did rise or fall enough on the blocked days to matter, so that row overstates the error.

## Limits

- **Most restrictions will read "too early" for months.** Effects smaller than 1% a trade take longer still: about 10
  months to several years for 0.5%.
- **False verdicts are above 5% when a restriction keeps blocking the same or similar stocks.** Treat a first verdict
  on such a restriction with care.
- "Costly" against other stocks means the blocked picks were better than ordinary ones, not that they made money.
- Trades are scored one by one, so the result is not portfolio profit.
- Setup shadow, the forward experiments, edge decay and meta-label promotion have similar weaknesses and are unchanged.
- A verdict still changes nothing by itself. For six restrictions "costly" can start an experiment, and a change is
  adopted only under the experiment engine's unchanged rule.

Reproduce: `PYTHONPATH=. python scripts/check_restriction_verdicts.py PANEL "similar stocks" 1000` from the backend folder. PANEL is
the price panel of the reliability study of 31 December 2026 (not in the repository).
