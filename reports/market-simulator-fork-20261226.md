# One decision, two outcomes: a fork example, 26 December 2026

**Refusing one purchase of Bank of America did not avoid the trade. It delayed it by a day and cost $5.94.** The rule
still wanted the stock the next morning, at a price $0.99 higher, and bought the same 6 shares.

This is an exploratory demonstration of the fork command, not evidence about the rule. It is one trade in a period that
was already searched.

## What was done

The simulator replayed 1 August to 30 September 2024 with $100,000. It saved the full state just before the decisions at
09:46 New York time on 5 August 2024. It then continued twice from that point: once as the code decided, and once with
that day's Bank of America (BAC) entry refused. Both versions had the same prices and the same luck with orders.

| | As decided | Entry refused |
|---|---|---|
| BAC bought | 5 August, 6 shares at $35.66 | 6 August, 6 shares at $36.65 |
| BAC sold | 7 August at $38.09 | 7 August at $38.09 |
| Purchases filled | 13 | 13 |
| Profit over the two months | $54.84 | $48.89 |

Every other fill was identical. The difference is 6 shares times $0.99, plus a fraction of a cent in fees.

## What it shows

- **A refused signal is not the same as an avoided trade.** Scoring a refusal as if the trade never happened would be
  wrong here. The whole path has to be replayed.
- **The saved state is complete.** Every decision before the fork was identical, and a test checks that a fork which
  changes nothing ends exactly where the original run does.
- **A rule can sell and buy the same stock on one day.** On 7 August the rule sold BAC at 09:36, bought it back at
  15:31, and sold it again the next morning. The live code only waits 30 minutes after an exit. This was rare: 4 of 152
  purchases in the 2021 to 2022 replay.

## Limits

Only daily prices exist for 2024, so the price during a day stays at the opening price. The other limits are in the
[simulator guide](../artifacts/api-server/backend/docs/market-simulator.md).

## Reproduce it

From `artifacts/api-server/backend`:

```bash
PYTHONPATH=. python scripts/run_market_simulator.py fork --start 2024-08-01 --end 2024-09-30 --at 2024-08-05T13:46:00+00:00 --decline BAC --out /tmp/fork
```

Hashes are in [runs.json](market-simulator-20261226/runs.json).
