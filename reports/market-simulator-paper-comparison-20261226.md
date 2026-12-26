# Market simulator against recorded paper decisions, 26 December 2026

**The simulator reproduces the paper account's decisions closely, once it knows about paper's outages and settings.** It
found 850 of the 851 buy signals paper recorded for the 45 stocks it covers. It made 8 of the 9 purchases paper's
trading rules made, and 5 that paper did not. With today's settings and no outages it bought 32 times.

This is an exploratory check of the tool. It covers forward evidence, so no return, price or profit was read or
computed.

## What was compared

- **Period:** 11 November to 24 December 2026, 31 sessions, 45 stocks and funds, nine decision times a day.
- **Paper side:** the rebuilt records in [profitability-investigation-20261226](profitability-investigation-20261226/data)
  (`withheld.csv.gz` and `trades.csv`). Only decision columns were read.
- **Simulated side:** the decision code as paper ran it, before the fixes merged on 26 December
  (vdewatha/Frozen_stock#151). The account starts empty with $100,000.
- **One signal** is one strategy wanting to buy one stock on one day. It was bought (the order filled), refused, or
  absent.

## Match rates

The five trading rules can place orders. The seven shadow strategies are only observed, so they match more easily. The
rules are the harder and more useful test.

| Simulated run | Paper's rule signals found | Same result (bought or not) | Same result and same gate | Bought: simulated / paper / both |
|---|---|---|---|---|
| 1. Today's settings, no outages | 120 of 120 | 79.2% | 43.7% | 32 / 9 / 6 |
| 2. With paper's outages | 120 of 120 | 90.0% | 65.9% | 23 / 9 / 9 |
| 3. With outages and the settings of each day | 120 of 120 | **95.0%** | **71.9%** | 13 / 9 / 8 |
| 4. As 3, but sells ignore the launch checks | 120 of 120 | 95.0% | 70.4% | 13 / 9 / 8 |

"Same result" is measured on the 120 signals both sides had. "Same gate" is measured on all 135 signals either side had.
Over all 12 strategies, run 3 gives 99.3% for the same result and 91.1% for the same gate, on 908 signals.

## Every mismatch in run 3

| Class | Rules | All strategies | What it means |
|---|---|---|---|
| Match | 97 | 827 | Same result, and a shared gate if refused |
| Refused by a different gate | 15 | 15 | Refused on both sides. The gates run in order, so a different holding changes which one answers first |
| Paper did not record it yet | 6 | 24 | Shadow refusals were first recorded on 12 November, and a rule's own VIX refusals later |
| Only simulated, stock seen on paper | 6 | 16 | **Cause not proved** |
| Only simulated, stock silent on paper | 3 | 17 | **Cause not proved** |
| Different holdings | 3 | 3 | XLE twice and META: paper held them or was waiting after a stop |
| Paper's code was older | 2 | 2 | NVDA and AMD: the learning budget was shared out before the other gates until 7 December |
| Launch-check outage | 2 | 2 | Paper named the outage, the simulator an earlier gate |
| Assumed execution | 1 | 1 | AAPL: the simulator placed the order on 7 December, but its limit was never reached |
| Only on paper | 0 | 1 | HD on 16 December, a shadow signal. Cause not proved |
| Not simulated | 0 | 44 | Stocks from the news list, which the simulator does not have |

The 33 simulated-only signals have a likely cause that I could not confirm. The live feed silences a stock for the day
after one missing minute, and the simulated feed has no gaps. The silent stocks fit that: MRK on five days, PG on three,
and ABBV, LLY and PEP on one each. Paper also leaves no row for an order that never filled. Production logs of feed
gaps would settle it.

## What the comparison showed about the app

- **Sells blocked by the launch checks are reproduced.** The simulator tried to sell MSFT on 8 December, was refused, and
  sold on the 18th, as the pipeline audit reported for paper. In run 4, where sells are exempt, it sold on the 8th. The
  outage times were taken from paper's own records, so this confirms the mechanism, not the timing.
- **The merged fix does what it should.** With the code after vdewatha/Frozen_stock#151 and the same outages, MSFT is
  sold on 8 December and PEP on the 15th, each on the first day its rule asked for it.
- **Settings can change during a session.** AAPL was refused for lack of budget at 15:04 UTC on 7 December and bought at
  19:26, 15 minutes after the budget change was committed.

## The same test on the code as it is now

Ties are now settled by a daily shuffle instead of the alphabet, so today's code should no longer buy the same stocks as
paper did. It does not: with paper's outages and settings it finds all 120 rule signals, gives the same result for 92.5%
of them, and buys 12 stocks, 6 of them the same. Lower agreement here is the effect of the fixes, not a fault in the
simulator.

## Limits

- The outage windows and dated settings were added to explain paper's record. Run 1 is the untouched result.
- Paper checks every minute and the simulator nine times a day. One of the nine, at 301 minutes, was added after seeing
  that paper bought AAPL late in the session.
- Launch checks, the earnings calendar and news names are not replayed. Inflation and jobs dates end in November 2026.
- JPM, NVDA, ORCL, TSLA and WMT have no five-minute bars, so their price stays at the day's open.

## Reproduce it

From `artifacts/api-server/backend`. Check out commit `5e8b0f3` for the main table; the current code gives the last
section.

```bash
PYTHONPATH=. python scripts/run_market_simulator.py experiment --name paper-comparison --recorded ../../../reports/profitability-investigation-20261226/data --out /tmp/comparison
```

The four runs were made twice, from two commits, with identical output hashes. Every signal of run 3 is in
[paper-comparison.csv](market-simulator-20261226/paper-comparison.csv). Hashes and counts are in
[runs.json](market-simulator-20261226/runs.json).
