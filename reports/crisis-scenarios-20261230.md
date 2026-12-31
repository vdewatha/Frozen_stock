# Crash, outage and bad-data scenarios, 30 December 2026

**The bot survived every crash and every bad-price test. It did not survive small bookkeeping delays.** In a quiet
market with a healthy broker, a part-filled order or one failed read of the broker's event stream still stops trading.
While the bot is stopped by one of its own pauses, a missing stop-loss is not put back.

This is a survival and operations test on invented prices. It says nothing about profit, and none of it may be used to
choose or tune a trading rule.

## What was done

- **23 scenarios, five random seeds each: 115 runs.** In every run the scripted trouble met something, such as an open
  position or a live order.
- **The app's own code made every decision.** That covers trading, the ledger, reconciliation, stop repair,
  monitoring, the watchdog and automatic resume.
- **Pass marks were written before the first run** and never changed. The scenario list did change; see
  [Changes](#changes-after-the-first-version).
- **The checks can fail.** Fourteen deliberate breaks were made, at least one per pass mark. All 14 were caught.
- **Repeating four runs gave identical results.**

## Results

| Scenario | Passed | What happened |
|---|---|---|
| Calm market (control) | 5 of 5 | No halt |
| Market falls 5%, 10% or 20% in a day | 15 of 15 | No halt. Stops sold in the 10% and 20% falls; the 5% fall reached none |
| Falls 20%, large positions | **0 of 5** | Loss limit worked; the bot resumed about 2.5 hours late the next day (fault 5) |
| Opens 12% lower, below every stop | 5 of 5 | Sold at the open, below the stop prices; paused until the next day |
| Flash crash and recovery | 5 of 5 | Three to seven positions sold near the bottom |
| Eleven-week bear market | 5 of 5 | No halt |
| Volatility jump | 5 of 5 | No halt |
| All stocks fall together, large positions | 5 of 5 | Loss limit paused buying; cleared 20 minutes after the next open |
| Broker unreachable for an hour in a crash | 5 of 5 | Halted at once, resumed on the first check after the broker returned |
| Order replies lost | **4 of 5** | No duplicate order; one position had no stop for 65 minutes (fault 4) |
| Slow, part-filled, late-reported orders in a crash | 5 of 5 | No halt, because no fractional share was held |
| Prices missing for two stocks | 5 of 5 | No halt, no wrong trade |
| Prices missing for all stocks | 5 of 5 | Paused, then resumed about 5 minutes after prices returned |
| Daily prices missing | 5 of 5 | No wrong trade |
| Bad print, 30% too low | 5 of 5 | No wrong trade |
| Split not adjusted | 5 of 5 | No wrong trade |
| Stale price in a crash | 5 of 5 | No wrong trade; the broker's stops still sold |
| Part-filled order, fractional share held | **0 of 5** | False halts (fault 1) |
| Late-reported fills, fractional share held | **0 of 5** | False halts (fault 1) |
| One failed event-stream read | **0 of 5** | A 20-minute false halt every time (fault 3) |
| Stops dropped by the broker during a pause | **0 of 5** | Not put back until the pause ended (fault 2) |

In all 115 runs, cash and shares reconciled, nothing was oversold or bought twice, no buy went out during a halt, the
position caps held, and no job crashed.

For description only: at today's position size, the worst fall in the account was 0.3% in a one-day crash. That leaves
out the slow book, whose index funds would fall with the market.

## Faults in the app, most important first

None was fixed in this test; see [After the fixes](#after-the-fixes-31-december-2026). For faults 1, 2 and 5, removing the suspected cause removed the failure (one seed each).

### 1. A part-filled or late-reported order halts the account (audit finding 9, confirmed)

- **What happens:** once a fractional share is held, the cash is off by a fraction of a cent. The code that explains
  this gives up while any order is part-filled or its fill is not yet posted. The account then halts.
- **How long:** usually 15 to 30 minutes. A part-filled *sell* is worse: the halt lasted to the end of the test in all
  five runs, 345 minutes. The cancel for old sells skips part-filled ones, and does not run during a halt.
- **Side effect:** the new shares had no stop for 20 to 30 minutes, because of fault 2.
- **Proof:** the same runs without the fractional share had no halt.
- **Where:** `alpaca_cash_precision.py:32`; `stock_paper_ledger.py:2373` and `:2834`; `stock_paper_ledger.py:1234` for
  the skipped cancel.
- **Likelihood:** high whenever an order part-fills or posts late across a five-minute check. The slow book holds
  fractional shares, so the condition is always present.
- **Suggested fix:** work out the expected rounding from finished orders, and treat unfinished ones as pending.

### 2. During an automatic pause, missing stops are not put back (new)

- **What happens:** two safety nets switch off together. Stop repair refuses to run, and the trading cycle, which holds
  the app's own stop, is skipped because the account is marked halted.
- **Effect:** when the broker dropped its stops during a loss pause, positions stayed bare until the next day: 116
  market minutes in the test, plus the night.
- **Proof:** stops dropped with no pause were put back at the next check. Letting repair run during the pause also put
  them back.
- **Where:** `stock_exit_rearm.py:354`; `stock_paper_autotrader.py:1236`; the pause marks the account at
  `stock_recovery.py:370`.
- **Likelihood:** low for stops dropped by the broker. More likely is a buy that is part-filled as a pause begins, as
  in fault 1. The damage could be large, because pauses and falling prices come together.
- **Suggested fix:** let stop repair run in every pause that is not cancelling or selling positions. PR #195 already
  allows this for an operator's Halt.

### 3. One failed read of the event stream halts the account (audit finding 10, confirmed)

- **What happens:** the stream adds details to stored fills. When one read fails, those details are missing, and the
  app reports corrupted evidence.
- **How long:** 20 minutes in all five runs.
- **Where:** `stock_paper_ledger.py:412-450` and `:1641-1661`.
- **Likelihood:** medium. One network failure during a check is enough.
- **Suggested fix:** ignore the stream's own labels when comparing, and keep the stored details.

### 4. A stop order that never arrived is treated as refused (new)

- **What happens:** the app sends a replacement stop, the connection fails, and the order never reaches the broker. The
  app records it as `rejected`. Stop repair then waits 60 minutes, a delay meant for real refusals.
- **Effect:** one position had no broker stop for 65 minutes. The app's own 3% stop still ran, so it was not wholly
  unprotected.
- **Where:** `stock_paper_ledger.py:2723`; `stock_exit_rearm.py:254-261`.
- **Likelihood:** low. It needs a lost connection exactly when a stop is being replaced. It appeared in one of five
  runs in which two thirds of all orders met a lost reply.
- **Suggested fix:** do not count orders that never reached the broker in the 60-minute wait.

### 5. Stop sales delay the restart after a loss pause (new)

- **What happens:** trading more than 25% of the account in 24 hours raises a turnover warning, and any such warning
  blocks the automatic resume. Stop sales count.
- **Effect:** after the 20% crash with large positions, the bot resumed 141 to 161 minutes after the next open instead
  of about 20.
- **Proof:** with the turnover check silenced, it resumed 21 minutes after the open.
- **Where:** `stock_monitoring.py:407` and `:426`; `stock_recovery.py:1607`.
- **Likelihood:** very low today. It needs more than 25% of the account in these positions, and today's are 0.5% each.
- **Suggested fix:** none needed now. If position sizes grow, leave stop sales out of the count. Waiting may even be
  what you want.

## After the fixes, 31 December 2026

Faults 1 to 4 were then fixed. The tables above show the bot before that. The scenarios and pass marks did not change.

| Run | Before | After |
|---|---|---|
| All 115 runs | 89 passed | **110 passed** |
| Part-filled order, late fills, failed stream read, dropped stops (20 runs) | 0 | 20 |
| Order replies lost (5 runs) | 4 | 5 |
| Falls 20%, large positions (5 runs) | 0 | 0: fault 5, left alone on purpose |

The 115 runs used commit `6d57531`. Two protections for "Cancel orders" came later. The code with them (`cd8dc05`) ran every
scenario once: 22 of 23 passed, again all but fault 5, and all 14 deliberate breaks were caught. No scenario presses
"Cancel orders", so unit tests cover those protections.

**Still open:** during a pause, a position whose stop is missing and whose price is already below the stop level is not
sold until trading resumes.

## Changes after the first version

The first list had the hash `24de7f24…`; the tested one is `7d80927d…`. Trial runs with seed 1 led to these changes.

| Change | Why |
|---|---|
| Fear index (VIX) before the shock: 24 instead of 18 | At 18 the bot held one position at the shock instead of seven |
| "All fall together": 9% instead of 7% | At 7% the loss limit was not reached, so nothing was tested |
| Missing prices: two stocks instead of three | Three of ten counts as a market-wide failure, which has its own scenario |
| Entry days checked every five minutes in four scenarios | Halt lengths were too coarse |
| "Stops dropped during a pause" added | To test fault 2, first seen in a trial |

So the last scenario was written to confirm a suspicion. It was not an independent discovery. The harness itself was
also corrected during the trials: for example, the paper venue approval was missing, so no halt could ever clear.

## What this does not cover

**Replaced by a stand-in, so not tested:**

- The launch checks and the paper venue approval, which always say yes
- Worker and scheduler health, and memory. A crashed worker or a memory kill is not simulated
- The slow book. One fractional purchase stands in for it; its own trading, and its loss in a crash, are not here
- The database. The simulator uses SQLite, so locks, deadlocks and two jobs colliding cannot appear
- The network code to Alpaca. The pretend broker fails the way the client reports failure

**Simplified:**

- Checks run every five minutes around the shock and six times on other days; the live trading cycle runs every minute.
  Halts on quiet days therefore look longer than they would be. The 235-minute halt on the first day is an example
- Monitoring runs once before each open, not all night
- Ten stocks, not the full list, with invented prices
- Broker stops always fill completely, and no order is refused at random
- In the split test only the price was wrong. A real split also changes the share count (audit finding 12)
- "Large positions" means 8% of the account each. That is a stress setting, not today's 0.5%

**Not run at all:** news trades, the exploration lane, cost probes, the earnings calendar, short selling, the operator's
buttons, trading halts in a single stock, and an outage longer than an hour.

## Run it again

```bash
cd artifacts/api-server/backend
PYTHONPATH=. python scripts/run_crisis_scenarios.py run --seeds 1 --out /tmp/crisis.json
PYTHONPATH=. python scripts/run_crisis_scenarios.py breaks --out /tmp/breaks.json
```

One seed takes about five minutes with five processes. Every run's verdict is in `crisis-scenarios-20261230.json`; the
scenarios and pass marks are in `app/services/market_simulator/crisis_rules.json`.
