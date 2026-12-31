# Two automatic learning rules, measured on luck

31 December 2026. Real prices, 2017 to October 2024, delisted stocks included. Paper only.
Rerun: `scripts/check_learning_rules.py PANEL filter|pause 1000`.

## 1. The trade filter switching itself on: changed

The filter (`meta_label_modes`) labels each BUY "take" or "skip". Once its counts clear a bar it starts blocking the
"skip" ones. The bar is read again every night, so luck clears it sooner or later.

**New rule, on top of the old bar:** the "take" BUYs must have earned more than the "skip" BUYs *of the same day*,
beyond chance. Each day gives one figure. A day counts only once every trade opened on it must have ended. At least 30
separate days are needed, and the test is safe to read every night (`decision_evidence.sequential_verdict`).

Share of simulated bots whose filter switched on within three years:

| Exits, BUYs a day | Random labels, old | Random labels, new | "Take" is 1% better, old | "Take" is 1% better, new |
|---|---|---|---|---|
| 3% stop, 6% target; 2 | 9.7% | 0.0% | 13% | 1% |
| 3% stop, 6% target; 5 | 5.2% | 0.0% | 7% | 1% |
| RSI(2) rule; 2 | 34% | 0.0% | 100% | 87% |
| RSI(2) rule; 5 | 21% | 0.1% | 100% | 100% |

1,000 bots a row; "1% better, old" is from 300.

**What it costs:** time. For the RSI(2) rule a filter worth 1% a trade switches on within half a year in 6% of bots
(2 BUYs a day) or 52% (5 a day). The old rule needed weeks, but gave the same answer to luck.

**Not changed:** a filter must also win 55% of its trades. With a 3% stop and a 6% target even a useful one rarely does,
under either rule. That bar is a setting (`meta_label_enforce_min_precision`) and was left alone.

Switching back to "observe only" is also unchanged.

## 2. Pausing a losing strategy: measured, not changed

`strategy_edge_decay` pauses a trial strategy when its last 8 to 20 closed trades lose with 95% confidence. It looks
after every close. Share of 20-session trials it pauses, by the strategy's true profit per trade:

| BUYs a day | -2% | -1% | 0% | +0.5% | +1% |
|---|---|---|---|---|---|
| 1 | 74% | 57% | 41% | 32% | 23% |
| 3 | 96% | 89% | 78% | 70% | 60% |
| 6 | 99% | 97% | 92% | 89% | 82% |
| 3, counting days instead of trades | 91% | 78% | 55% | 43% | 33% |

So it pauses good strategies often: trades of one day win or lose together, and the rule treats them as separate.

**Why it was left alone.** The plan was to require 30 separate days here too. A trial lasts 20 sessions, so the pause
could then never fire. That removes a brake instead of improving it. Counting days instead of trades is a middle way,
but it also misses more bad strategies. Either is a choice between two mistakes, so it is the owner's.

It affects nothing today: only trial strategies are covered, and none was found running.
