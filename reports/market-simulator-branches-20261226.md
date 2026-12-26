# Three years under four alternatives: a branch example, 26 December 2026

**How ties are broken changed the result far more than trading costs did.** Drawing ties by lot instead of by ticker
swapped 57 of 313 purchases and moved three-year profit by $219. Doubling every cost moved it by $18.

This is an exploratory demonstration, not evidence that a draw is better or that the rules make money. It is one draw,
the period was already searched, and the stocks were chosen with hindsight.

## What was compared

Three separate years from 1 November 2021 to 31 October 2024 were replayed, each starting with an empty $100,000
account. The simulator used 29 stocks and SPY with daily prices and four decision times a day. The code is the version
before vdewatha/Frozen_stock#151 (commit `bb78bea`), when ties still went to the first ticker in the alphabet.

| Alternative | Purchases filled | 2021 to 2022 | 2022 to 2023 | 2023 to 2024 | Total profit |
|---|---|---|---|---|---|
| Code as it was | 313 | -$76 | $149 | $203 | **$276** |
| Ties drawn by lot | 320 | $79 | $218 | $198 | **$495** |
| Costs doubled | 313 | -$85 | $143 | $200 | **$258** |
| No costs, delays, rejections or partial fills | 338 | -$65 | $169 | $221 | **$325** |

All of these amounts are below 0.3% of the account in any year. The rules bought learning lots of about $300, and on
average held two or fewer at a time.

## What it shows

- **Ties matter because the daily limits are tight.** The cap on new learning trades per day, not the learning budget,
  did the refusing. When more stocks signal than the cap allows, the order decides what is bought. With ticker order,
  41% of purchases were in names starting with A, B or C. Drawn by lot, it was 33%.
- **The gain from drawing lots is not established.** It came from the first two years; the third was $5 worse. Another
  draw would give another number. The case for the change is that the test covers more of the list, not that it earns
  more.
- **Costs are small for these stocks under these assumptions.** The assumed spread and slippage are not measured. If
  they are too low, so is this effect.
- **Perfect execution is worth about $49 over three years here.** Costs explain about
  $18 of it. The rest comes from orders that otherwise were rejected, came late or never filled.

Ties by lot became the live behaviour on 26 December 2026, using a different draw from the one tested here.

## Checks

No run halted or skipped a decision. Cash and shares were reconciled exactly after every session in all twelve runs. The
first two alternatives in the table give the same order the same luck, so their difference comes from the choice of stocks.

## Limits

- Daily prices only: the price during a day stays at the open, and a resting order fills with an assumed 91% chance.
- No delisted stocks, dividends in cash or historical spreads. The list of today's large companies flatters all rows.
- The earnings calendar is not replayed, so some of these purchases would have been refused.

## Reproduce it

From `artifacts/api-server/backend`, at commit `bb78bea`. It takes about an hour with three workers.

```bash
PYTHONPATH=. python scripts/run_market_simulator.py experiment --name branches --out /tmp/branches
```

On the current code the same command runs `ties_by_ticker` as the alternative instead. Hashes and counts are in
[runs.json](market-simulator-20261226/runs.json).
