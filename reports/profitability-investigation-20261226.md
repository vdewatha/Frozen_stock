# Where the money comes from and goes: profitability investigation, 2026-12-26

Investigation only. No order, setting, application code or protected holdout was touched. Production was read with
GET requests; prices came from a free public source. Data runs to the close on 2026-12-24.

## Summary in plain language

**The active strategies have lost $439 on 61 trades, and holding cash would have been better.** The same dollars put
into T-bills over the same hours would have made about $29. There is no evidence that any strategy adds value.

**Most of that loss was the market, not bad stock picking.** The same dollars put into SPY at the same minutes and
sold at the same minutes would have lost $481. The stocks chosen did $42 better than that, which is
indistinguishable from zero (range −$243 to +$348). What hurt was *when* the money was in the market: 52 of the 61
trades were opened on four days (30 October, 4, 5 and 6 November), just as SPY began an 11% fall.

**The buy signals look like random picks.** I replayed about 900 passed-over signals next to every other stock on
the bot's list, on the same day, with the same exits. The signals did 0.05% *worse* than a random stock (range −0.30%
to +0.25%). So the filters are not throwing away a hidden edge; there was no measurable edge to throw away.

**The account looks better than its trading.** The dashboard says the bot is $2,673 ahead of holding VOO. That is
true, but it comes from having only about 8% of the account in stocks while the market fell. An account that did
nothing would have been $2,568 ahead. The passive holdings made $567 including dividends and the active trades and
cost probes lost $461. Against T-bills for the whole period, the account is $1,034 behind.

**Two of the app's own measurements lean the wrong way** and should not guide decisions until corrected. The
rejected-trade score leaves out trades that have not finished yet, and trades that lose finish faster. The
"taken against passed over" comparison uses different targets, entry times and costs for the two sides.

**What this cannot tell you.** 61 trades sounds like a sample, but they come from nine entry days and one market
fall. That is enough to say no edge is visible. It is not enough to prove any single strategy good or bad.

## What was used, and how far it can be trusted

| Source | Used for |
|---|---|
| 279 broker fills, 2026-09-29 to 2026-12-24 (cost-calibration and status endpoints) | every profit figure, rebuilt from fills |
| 1,780 withheld BUYs (gate-cost endpoint) | rejected opportunities; 41 have no exit plan and are dropped |
| 32 daily records of the passive book | passive result |
| Yahoo daily bars, and 5-minute bars from 28 October | benchmarks, entry timing, replays |

**The books balance.** Starting cash, plus every rebuilt trade, plus the passive book gives $99,631.38. The broker says
$99,630.31. The $1.07 gap is consistent with regulatory fees. My 61 trades match the app's total to the cent, and all 43 of its recorded losses
individually. My replay agrees with the app's on 82% of finished withheld trades to within 0.2 points, and on the
average (−93 against −94 bps before costs).

Two sources were not used. The forward-experiments page asked for an explicit confirmation, so I left it and took its
counts from the scorecard and hypothesis register. The deployment logs were only spot-checked, because the fills were complete.

Ranges in brackets are 95% intervals that resample whole entry days, not single trades. **With nine entry days, four of
them holding 85% of the trades, these intervals are themselves rough and probably too narrow.** 1 bp is 0.01%.

## 1. Where profits and losses come from

| Part of the account | Result | Note |
|---|---:|---|
| Active trades (61) | **−$439.43** | 18 wins, 43 losses |
| Cost probes (13 one-share test trades) | −$21.54 | measurement, not strategy |
| Passive: VOO | +$223.38 | plus $56.86 dividend not paid by the paper broker |
| Passive: SGOV (T-bills) | −$131.02 | plus $417.76 dividends not paid by the paper broker |
| Fees (implied) | −$1.07 | |
| **Account, as the broker reports it** | **−$369.69** | +$104.93 with the unpaid dividends |

**By strategy.** "Beyond SPY" subtracts SPY over each trade's own minutes.

| Strategy | Trades | Profit | Average trade | Average beyond SPY |
|---|---:|---:|---:|---:|
| channel_breakout | 9 | −$236 | −3.00% | −0.31% |
| model_predictive_long | 20 | −$203 | −1.36% | +0.10% |
| moving_average_crossover | 2 | −$53 | −4.19% | −3.55% |
| rsi2_pullback | 3 | −$34 | −3.04% | −1.03% |
| ensemble | 5 | −$22 | −1.08% | +0.35% |
| trend_pullback | 3 | −$17 | −1.02% | −1.38% |
| forward experiment 2 | 2 | −$15 | −1.56% | −0.84% |
| macd_momentum | 2 | +$5 | +0.02% | +1.20% |
| forward experiment 5 | 7 | +$10 | −0.02% | −1.48% |
| rsi_mean_reversion | 6 | +$60 | +1.09% | +1.47% |
| bollinger_mean_reversion | 2 | +$66 | +3.64% | +3.26% |

All nine channel_breakout trades lost, but all nine were bought within 20 minutes on the morning SPY fell 4%. That is
one bad morning, not nine failures.

* **Sector:** worst was technology (−$157, 14 trades); energy, health and financials each lost about $87. Beyond the
  entry day, sector does not explain results (p = 0.37 after subtracting SPY).
* **Holding period:** trades closed the same day lost $214 (10 of 10 lost). Trades held 11 or more sessions made $76
  (3 trades). This is not a lesson about patience: a 3% stop removes losers early, so survivors look good by design.
* **Exit type:** 35 stop-outs cost $826 and 13 targets earned $415. Gaps through the stop cost $50 more than a clean 3%.
* **Cost:** not a cause so far. Paper fills were 2.7 bps *better* than the consolidated tape per side, range −6.3 to
  +0.8, which real trading should not expect. At 10 to 25 bps a round trip the active loss would be $47 to $117 larger.

## 2. Selection, entry, exit or size?

Each row changes one thing and holds the rest fixed.

| Factor | Effect | Verdict |
|---|---:|---|
| Being in the market at all, held steadily at the average $4,700 in use | −$82 | market |
| Being in on those particular days instead of steadily | **−$399** | largest piece; in effect one event |
| Stock choice, beyond SPY | +$42 [−$243, +$348] | cannot be told from zero |
| *Active total* | *−$439* | |
| Position size, against equal sizes | +$92 | helped slightly; p = 0.05, one of many checks |

Size is a separate cut of the same total, so it does not add to the rows above.

* **Stock selection.** From the entry-day close, the chosen stocks beat the average stock on the bot's list by −0.13%
  after 1 session, +0.02% after 5, +1.33% after 10 and +0.91% after 20. The 10-session range is [+0.21%, +2.72%],
  which excludes zero, but it rests almost entirely on four overlapping entry days. I would not act on it. The larger
  sample of signals in section 3 shows nothing.
* **Entry timing.** Waiting for the next open would have improved the average trade by 0.98% [+0.31%, +1.59%], and it
  was better on all four main days. About two thirds of the gain is one day: on 5 November, waiting skipped the crash.
  From fill to that day's close the trades moved 0.03% more than SPY, so there was no stock-specific timing error.
* **Exit timing.** No alternative was reliably better. Against the rules actually used, no-target with a 3% stop was
  worse by 1.31% a trade [−1.57%, −0.90%]. A 5% stop with a 10% target was worse by 2.08%. Holding five
  sessions was better by 1.41%, but its range runs from −0.65% to +3.56% and it is the best of ten tried.
* **After selling,** prices fell a further 0.43% on average by the planned horizon [−2.45%, +1.25%] while SPY fell 1.17%.
  This does not show that exits were early or late.

## 3. Are good opportunities being rejected?

**No, not systematically. The rejected trades were no better than random stocks.**

| Passed-over signals, one per stock, strategy and day | Result |
|---|---:|
| After modelled costs, all 1,149, unfinished trades marked to 24 December | −0.44% [−1.22%, +0.33%] |
| SPY over the same days | −0.44% |
| Signal against a random listed stock, same day and exits, before costs (913) | **−0.05% [−0.30%, +0.25%]** |
| The same, one figure per week (8 weeks) | −0.10% [−0.43%, +0.24%] |

This rules out a signal edge larger than roughly 0.25% to 0.30% a trade in this period. A round trip is modelled at 0.31%.

**By filter.** After comparing each blocked trade with a random stock that day, the spread between filters is what
shuffled labels produce (p = 0.27). No filter is shown to help or hurt by *which* trades it blocks. A filter that simply
kept the bot out during the fall did save money, but by reducing exposure, not by judging signals.

| Filter | App's figure | Unfinished trades included | SPY, same days |
|---|---:|---:|---:|
| shadow | −1.25% | −0.47% | −0.21% |
| time of day | −1.11% | −0.60% | −1.02% |
| launch admission | −1.51% | −1.14% | −1.88% |

**The one to watch: blocks on re-entry after an exit** (`stop_cooldown`, `stoploss_guard`, `exit_cooldown`). The 71 trades they
blocked beat SPY by 1.93%. However, 58 fall on 5 and 6 November, when nearly every signal beat SPY because a 3% stop loses less
than an index falling further. Against random stocks the gap shrinks to 0.70%, from four sessions, and by session the
range is −0.60% to +2.47%. Not proven.

## 4. Do losses cluster?

**Yes: by date and market, strongly. By nothing else that can be shown.**

* **Date.** The first four entry days hold 52 trades and −$435. The other nine trades total −$4.
  Fourteen of the 35 stop-outs happened on 5 November alone, and nine more on 18 to 20 November.
* **Market.** Trades moved with SPY over the same hold (correlation 0.49).
* **Time of day.** The 9:30 to 10:00 and 11:30 to 14:00 groups lost about $222 each, but within the same entry day the hour
  explains nothing (p = 0.89).
* **Strategy.** Weak, unproven differences (p = 0.08 raw, 0.20 after subtracting SPY).
* **Symbol.** Nine stocks traded twice or more and lost every time. Chance alone predicts 6.5.

## 5. Active against passive

| | Active | Passive |
|---|---:|---:|
| Result, dividends included | −$435 | **+$567** |
| Average money in use | $4,700 | $69,700 |
| Period | 30 Oct to 23 Dec | 10 Nov to 24 Dec |

The passive book **does mask** the active result in the account total. T-bill interest is the larger part of it: about $287
from SGOV and $280 from VOO. VOO's gain came from buying in stages during the fall; VOO itself lost 1.0% from 10 November.

## 6. Does each strategy add value after costs?

**None is shown to.** Withheld signals give larger samples than the trades, so this table uses them. With eight strategies
tested, p must be below about 0.006 to count.

| Strategy | Signals | Against a random stock, by week | Reading |
|---|---:|---:|---|
| trend_pullback | 237 | **−0.54% [−0.81%, −0.27%]**, p = 0.002 | worse in 8 of 8 weeks |
| channel_breakout | 40 | −1.39% [−3.49%, +0.70%] | cannot be determined |
| rsi_mean_reversion | 155 | +0.02% [−0.45%, +0.48%] | no edge visible |
| ensemble | 241 | +0.09% [−0.67%, +0.85%] | no edge visible |
| bollinger_mean_reversion | 63 | +1.29% [−0.30%, +2.88%], p = 0.09 | best; not proven |
| model_predictive_long | 125 | −0.32% [−0.76%, −0.04%], 5 sessions | too few sessions |
| macd, moving average | 52 | one session each | cannot be determined |

* **trend_pullback** is the only result that survives the correction. It comes from one falling and rebounding market, and
  overlapping holds make even eight weeks fewer than they look. It is already in shadow, so it costs nothing today.
* **Forward experiment 5** still trades. Its 67 passed-over signals lagged SPY by 1.28% a trade [−2.17%, −0.47%]
  (by week: −2.53% to +0.01%). In the earlier whole-market study (75,015 trades) it lagged SPY by 0.36% at a 0.50%
  round-trip cost, and led it by only 0.14% before any cost.
* **Forward experiment 2** failed the same study: 0.41% behind SPY at that cost, 0.09% ahead before costs.

## 7. Would something simpler have done better?

| Same money, same dates as each active trade | Result | Active trade minus this |
|---|---:|---:|
| Active strategies | −$439 | |
| Cash in T-bills | **+$29** | −1.19% a trade [−1.94%, −0.18%] |
| Equal-weight mix of the bot's own list | −$285 | −0.51% [−1.50%, +0.60%] |
| SPY | −$481 | −0.11% [−0.84%, +0.40%] |

| $100,000 from 11 September to 24 December, dividends included | Result |
|---|---:|
| T-bills (SGOV) | +$1,139 |
| Equal-weight S&P 500 (RSP) | +$2,151 |
| **This account** | **+$105** |
| VOO | −$2,568 |
| SPY | −$2,591 |

Cash is the only alternative that beats the active trades with a range that excludes zero. Giving each entry day equal
weight, the active average is −0.71% [−1.79%, +0.36%], so even that conclusion is moderate. The equal-weight list is chosen with hindsight and flatters itself.

## 8. Earlier figures and conclusions checked

| Claim | What I found |
|---|---|
| "61 closed trades from 2026-10-01 to 2026-12-24" | 61 is right. The first strategy entry was **2026-10-30**; 1 October is the review window's start. |
| Taken −0.81%, passed over −0.98% | Reproduced (−0.81%, −0.99%), but not like for like. The per-trade average is −1.14%. Under one rule from the next open, the three comparable days differ by +9, −162 and +10 bps: no conclusion. |
| −0.20% after 53 exits | I get −0.43% after 51 and a horizon defined slightly differently. SPY fell more. Both ranges include zero. |
| 35 of 61 trades were losses that had been 1% ahead | Overstated. The app uses the whole entry day's high, including prices from before the purchase. Using 5-minute bars after the fill it is **26 of 43 losers (60%)**. A coin-flip price with these stops gives 47% to 59%, so this is not evidence of bad exits. |
| Blocked trades averaged −1.25%, −1.11%, −1.51% | Reproduced, but biased downward (section 3). |
| "Earning its keep" verdict on filters | Not supported. The verdict tests for a negative average, which any filter earns in a falling market. |
| "Ahead of holding VOO by $2,673" | Arithmetic is right; it measures low exposure, not skill. |
| Dip rules fail on the whole market (2026-11-12) | Consistent with the forward signals. |
| 10-session stop cooldown adopted (2026-11-06) | Chosen as the best of eight settings on history already searched thousands of times. Forward evidence so far leans against it, weakly. Keep it, since it limits risk, but call it unproven. |

## 9. Limits on every conclusion

* **Effective sample.** 61 trades are nine entry days. The 1,780 withheld rows are 788 distinct stock-days over 36 sessions and
  eight weeks, with overlapping holds of up to 20 sessions.
* **One market.** An 11% fall and a partial rebound. Nothing here describes a calm or rising market.
* **Selection and survivorship.** The bot's list is today's large companies. That flatters every absolute return, though
  comparisons within the list are less affected.
* **Many looks.** I made well over 100 comparisons, on top of more than 3,000 earlier trials on the 45-stock history. A few
  "significant" results are expected by luck. That history was not searched again here.
* **Hindsight.** The exit and entry alternatives in section 2 were chosen knowing the market fell.
* **Unfinished trades.** 47% of December's withheld trades had not finished. I marked them to 24 December, which removes the
  main bias but not all noise.
* **Paper fills** show no market impact and cannot establish real costs.
* **Needed for a verdict:** to detect 0.50% a trade beyond SPY takes about 211 independent trades or 75 entry days. For 0.25%
  it takes about 843 trades or 298 entry days.

## 10. Improvements, ranked

Ranked by how much each protects or improves decisions for its cost. None promises a trading profit, because no edge was found to scale up.

**1. Judge active trading against T-bills and SPY on the same money and dates, not the whole account against VOO.**
* Evidence: sections 5 and 7. Size: no direct profit; it corrects a $2,673 "lead" to a $439 active loss.
* Confidence: high. Changes trading: **no**.
* Cheapest disproof: recompute from the committed fills. If active trades beat T-bills on the same money, this is wrong.

**2. Fix the rejected-trade and decision-review measurements before they steer anything.** Count unfinished trades at market
value, use one exit plan, entry time and cost for both sides, and compare with a random stock on the same day.
* Evidence: finished trades average −1.09%, unfinished ones +2.96%, together −0.51%. Size: moves the headline by about 0.58
  points; can flip a filter's verdict, and "costly" verdicts already feed the experiment engine.
* Confidence: high on the bias, moderate on its exact size. Changes trading: **no** directly.
* Cheapest disproof: once December's trades have all finished (late January 2027), read December again. If its average has not
  risen from the finished-only figure, the bias does not matter.

**3. Require a strategy to beat a random stock on the same day, after costs, before it gets paper orders again.**
* Evidence: 913 signals, −0.05% [−0.30%, +0.25%]. Size: avoids funding zero-edge trades. At 0.10% to 0.25% in costs, each
  $10,000 traded loses about $10 to $25 on average, plus market swings.
* Confidence: moderate to high for this period. Changes trading: **yes**, tighter only.
* Cheapest disproof: free, from signals already recorded. Another 40 sessions with the lower bound above the 0.31% cost would do it.

**4. Limit how much new money can enter across the whole bot in a day or week.**
* Evidence: 85% of trades in four days, and exposure timing was the largest loss (−$399). Size: expected profit about zero; it narrows
  swings. The earlier slot study found a two-a-day limit cut the worst fall from 80% to 55% on in-sample history.
* Confidence: high on risk, low on return. Changes trading: **yes**, tighter only. Recent entries (one to three a day) would not have hit such a limit.
* Cheapest disproof: replay the recorded signals with and without the limit in date order. If the worst fall does not shrink, drop it.

**5. Close forward experiments 2 and 5 to new entries.**
* Evidence: both failed on the whole market. Before costs they beat SPY by only 0.09% and 0.14% a trade, about what a cheap round trip
  costs. Experiment 5 also lags SPY in the forward signals. Their verdicts need about 18 and 10 more years.
* Size: small, and it depends on real costs, which are unmeasured. Against holding SPY with the same money, at today's lot sizes: about
  $300 a year saved at a 0.50% round trip, about nothing at 0.10%. The main gain is attention.
* Confidence: high that they cannot reach a verdict in useful time, low on the dollars. Changes trading: **yes**, fewer trades. They are
  pre-registered, so this is your decision.
* Cheapest disproof: record their signals without orders for 40 more sessions. If they beat SPY after costs, reopen the question.

**6. Leave exits, position sizes and the entry clock alone.**
* Evidence: section 2; no alternative wins reliably. Size: unknown, from −2.1% to +1.4% a trade depending on the rule.
* Confidence: moderate that a change now would fit noise. Changes trading: **no**.
* Cheapest disproof: record next-open entry in shadow. It is the one timing idea worth following: 30 new entry days with a gain
  whose range excludes zero would reopen it.

**7. Measure "was ahead, then lost" from prices after the purchase.**
* Evidence: 35 becomes 26. Size: no direct profit; stops a false "exits are too late" lesson. Confidence: high. Changes trading: **no**.
* Cheapest disproof: compare the two counts on the next 20 losses.

**8. Watch, do not act: `trend_pullback` (keep in shadow), `bollinger_mean_reversion` and the re-entry blocks.** Each stands out in one
direction. Eight more weeks of recorded signals, using the same calculation, would confirm or remove each. Changes trading: **no**.

## 11. Code observations for the pipeline audit

Noted, not changed. Paths are under `artifacts/api-server/backend/app/services/`.

| Where | Observation |
|---|---|
| `gate_cost.py:377` | Averages only `scored` trades, so quick stop-outs are over-represented in recent sessions. |
| `gate_cost.py:311` | Uses each strategy's *current* exit plan. Trades taken through 5 November ran with a 3% target, but every replay uses 6%. |
| `decision_review.py:72`, `:108` | Taken trades fall back to gross returns because paper costs are unknown; withheld trades are net of about 31 bps. |
| `trade_attribution.py:362` | Best and worst prices include the whole entry day, so they can predate the fill. Read by `decision_review.py:146`. |
| Entry order 10 (AAPL, 30 October) | Its stop leg is recorded near $335.04 but filled at $343.79, with the market near $343. It exited early; the cause is not established. |
| `stock_paper_ledger.py:1645` | On 26 December the account was halted with "Broker activity immutable fields changed", so no new entries are possible until that is resolved. Not a profitability finding, but no evidence accrues meanwhile. |

## Reproducing this

The scripts, compact data and full printed output (`results.txt`) are in `reports/profitability-investigation-20261226/`:

```
sh reports/profitability-investigation-20261226/run_all.sh ~/.paper-training/profitability-investigation-20261226
```

It takes about ten seconds. The cache folder holds the saved production responses and price bars. It is outside the repository
because the responses include the paper account's identifier. The committed CSV files do not.
