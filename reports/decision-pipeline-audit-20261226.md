# Decision pipeline audit, 26 December 2026

This audit follows one question from the first price to the last order: **does the code decide what it is meant to
decide?** It covers commit `f4a4848` and the deployed app as it stood on 26 December 2026. The audit itself changed
nothing. The owner then chose the first seven fixes, which are now made on this branch (see "What was changed"). Where the money was made and lost is a separate piece of work.

## Summary in plain language

**The account is stopped right now.** The broker sent one record that did not match its earlier copy, and the app
halted the paper account, as it should. The records match again, but nothing in the code clears this kind of halt.
Unless someone presses Resume, nothing will trade when the market opens on Monday 28 December.

**The most important fault: when the app blocks buying, it also blocks selling.** A failed background job raises a
critical alert, and an open critical alert stops every order the app sends, including exits and its own stop-loss.
This happened for most of 8 to 18 December. Microsoft should have been sold on 8 December and was sold on the 18th.
Apple was due on the 8th and went on the 21st. The stop orders resting at the broker still protected those positions.

**Four more things matter most:**

- **Alerts can stay open for good.** Many background jobs raise a blocking alert when they crash, and a later healthy
  run does not close it. One crash in an unrelated job can therefore stop all trading until someone closes the alert.
- **One missing minute of price data silences a stock for the rest of the day**, even for strategies that only use
  daily prices. The free feed drops minutes often, so late in the day about 4 of 48 symbols are silenced on average.
- **The alphabet picks the winners on busy days.** When more signals arrive than the daily limit allows, ties are
  broken by ticker. On such days since 2016, Apple, AbbVie and Adobe would have been picked every time they
  signalled, and Nvidia, Walmart and Exxon never.
- **The report that judges the safety gates is wrong.** It replays blocked trades a day late, ignores the rules' own
  exits, and counts trades that were bought as blocked.

**The learning system changes almost nothing today.** One part affects orders, by choosing which small learning
trades to fund. Most of the rest is waiting for a kind of strategy that does not exist yet, and the step that would
promote a trained model crashes every time.

**What held up.** The trading rules do not look into the future: 18,717 decisions were identical with and without
later data. Limits on cash, position size and short selling are enforced again at the moment of ordering.

### What to fix first

| Order | Fix | Finding |
|---|---|---|
| 1 | Resume the account (operator), then let a clean reconciliation clear this halt | 1 |
| 2 | Let sells that only reduce a holding pass the launch checks | 2 |
| 3 | Close a job's alert after any healthy run, and let only order-safety alerts block trading | 3 |
| 4 | Let sells use the broker's price when the minute feed is late | 4 |
| 5 | Stop one missing minute from silencing daily-price strategies | 5 |
| 6 | Break ties by something other than the ticker | 6 |
| 7 | Correct the gate-cost report before anyone acts on it | 7 |

Fixes 2, 4 and 5 relax a check. The owner approved all seven on 26 December 2026.

## What was changed

The seven fixes are in the code on this branch. **They are not deployed**, so production still behaves as described
in the findings, and its account stays halted until someone presses Resume or this is published. The findings below
are left as they were written; their line numbers refer to `f4a4848`.

| Fix | What the app does now | What still stops it |
|---|---|---|
| 1 | The "record changed" halt clears after two clean reconciliations in a row, and a critical alert names it | One more odd reply starts the count again. Other kinds of halt are untouched |
| 2 | A sell passes the launch checks and the kill switch. An exit that was held back stays due until it is sent | The account must be reconciled, the market open, the price fresh, and the sell no larger than the holding |
| 3 | Any run that did its work closes its job's alert. Four jobs can still block orders: the trading cycle, broker reconciliation, monitoring and the minute-price import | A skipped or failed run leaves the alert open. Every alert that is not a job failure blocks as before |
| 4 | A strategy's sell may use the broker's own price when the minute feed is late | That price must be at most 15 minutes old and within 2% of the order. Buys and the slow book still need the feed |
| 5 | A daily-price strategy keeps working after a missing minute | The newest minute must be fresh. Strategies that are not daily-price ones are refused as before |
| 6 | Ties are settled by a shuffle that is fixed for the day | Every other ranking and limit is the same |
| 7 | The gate-cost report enters on the right day, uses each rule's own exit, leaves out signals that were bought, and counts outages apart | Two gates that stopped one signal count once in the total |

**Good to know:**

- **The kill switch no longer stops sells.** To stop every order, use the recovery pause, which halts the account.
- **Late exits may go out on the first cycle after publishing**, for any holding whose exit fired earlier and was
  never sent. That is the intent of fix 2.
- **Gate-cost numbers will change** at the next report. Earlier verdicts should not be compared with new ones.
- **Not fixed, found on the way:** "Previously observed activity missing from broker history" is a separate halt with
  the same fault as finding 1. Nothing clears it either.

The tests are in `artifacts/api-server/backend/tests/test_decision_pipeline.py`.

## How to read the evidence

- **Proved** means a script here runs the real code on constructed inputs and shows the fault.
- **Seen live** means the deployed app or its logs show it happening.
- **Reading** means it rests on reading the code alone.

The folder [decision-pipeline-audit-20261226](decision-pipeline-audit-20261226/) holds the proposed regression tests
for the findings that are still open. Each states the correct behaviour, so each fails today. The tests for fixes 1 to
7 have moved to the test suite. File paths below are relative
to `artifacts/api-server/backend/app/`; `S/` stands for `services/`.

## The pipeline map

```mermaid
flowchart TD
    A[Free minute prices and daily prices] --> B{Account reconciled and market open?}
    B -- no --> X[Whole cycle skipped: no entries, no exits]
    B -- yes --> C[Symbol list: 45 core, news names, anything held]
    C --> D{Daily history valid and no missing minute today?}
    D -- no --> Y[No signal; exits try the broker's price]
    D -- yes --> E[Strategy rule on yesterday's bar]
    E --> F[Strategy's own gates: regime, VIX, scope]
    F --> G[Entry window and stale-bar check]
    G --> H[Exits first: stop, rule exit, 10-session limit]
    G --> I[Entry gates, one after another]
    I --> J[Learning budget, ranked, ties by ticker]
    J --> K[Size, whole shares, stop order attached]
    H --> L{Launch checks: alerts, recovery, risk, audit}
    K --> L
    Y --> L
    L -- any fails --> Z[Order refused, buys and sells alike]
    L -- pass --> M[Reservation: feed, price, cash, exposure]
    M --> N[Dispatch: re-check, then limit order at the broker]
```

A cycle runs every 60 seconds (`tasks/celery_app.py:338`). Each step stops at the first check that refuses. "Prod" is
the deployed value from `.replit` where it differs from the default.

### 1. Before any signal

| Check | Setting (default) | On failure | Code |
|---|---|---|---|
| Account exists, market open, account reconciled | none | Whole cycle skipped, exits included | `S/stock_paper_autotrader.py:1219` |
| Cancel unfilled entries | `paper_stale_entry_cancel_minutes` (30) | Entry cancelled, may be retried | `core/config.py:411` |
| Cancel unfilled exits | `paper_stale_exit_cancel_minutes` (10) | Exit cancelled, retried at a new price | `core/config.py:415` |
| Core symbols | `paper_execution_symbols` (45 names) | Not considered | `core/config.py:180` |
| News names | `news_discovery_*`: 8 names, 3 days, 2 articles, tone 0.25, price $5, $20M a day | Not admitted | `core/config.py:337` |
| Slow-book symbols (VOO, SGOV) | the book's weights | Removed from the cycle | `S/stock_paper_autotrader.py:1265` |
| Strategy status | candidate, active, research or shadow | Not considered | `S/stock_paper_autotrader.py:1283` |

### 2. Making a signal

| Check | Setting (default) | If data is missing | Code |
|---|---|---|---|
| Daily history: 60 bars, newest at most 7 days old | fixed | Refused; a gap inside is not noticed (finding 17) | `S/trusted_data.py:74` |
| Minute feed complete since the open | fixed | Refused, all strategies (finding 5) | `S/trusted_data.py:21` |
| Strategy's symbol list | strategy row | Skipped | `S/strategy_execution_policy.py:179` |
| Regime gate (ADX) | strategy row; no live rule uses it | Counts as neutral | `S/strategies/regime.py` |
| VIX gate | `vix_gate`, `vix_level` (20 on two rules) | **Passes** (finding 13) | `S/strategies/vix_gate.py:166` |
| Learned scope | strategy row; none seen in force | Refused | `S/strategies/scope.py:78` |
| Entry window | `paper_daily_bar_entry_window_*`: 5 to 45 min after open; prod 375 | Refused | `S/strategy_execution_policy.py:135` |
| Newest daily bar is the previous session | fixed | Refused; an unknown date passes | `S/strategy_execution_policy.py:115` |

### 3. Entry gates, in order

All are in `_entry_refusal` (`S/stock_paper_autotrader.py:874`) unless another file is named.

| # | Gate | Setting (default) | Missing data |
|---|---|---|---|
| 1 | Exit already pending for the symbol | none | n/a |
| 2 | Strategy already holds it (no pyramiding) | none | n/a |
| 3 | News admission expired, or held outside the list | none | exits only |
| 4 | One position per symbol | `paper_one_position_per_symbol` (on) | n/a |
| 5 | Protection state could not be loaded | none | Refused |
| 6 | Model monitoring, model strategies only | none | Refused |
| 7 | Market gate: SPY above its average | `market_gate_sma` per strategy (50 on `rule_2132`) | Refused |
| 8 | Sector and breadth gates | strategy row; none in force | Sector refused, breadth passes |
| 9 | Entries per session cap | `max_new_entries_per_session` (off) | n/a |
| 10 | Time of day | first 15 and last 10 minutes | n/a |
| 11 | Session loss lock | `paper_session_drawdown_lock_pct` (2%) | Passes |
| 12 | Stop-loss guard | 3 stops in 360 min, pause 120 min | n/a |
| 13 | Exit cooldown | `paper_exit_cooldown_minutes` (30) | n/a |
| 14 | Stop cooldown | 10 sessions, code only (`S/entry_protections.py:212`) | n/a |
| 15 | Low-profit lock | 4 trades in 1,440 min | n/a |
| 16 | Strategy loss lock | 10 trades, 5%, for 3 sessions | n/a |
| 17 | Earnings blackout | `paper_earnings_blackout_sessions` (10) | **Passes** (finding 14) |
| 18 | Announcement blackout | Fed, inflation and jobs dates | **Passes** (finding 15) |
| 19 | Sector cap | `paper_max_positions_per_sector` (3) | n/a |
| 20 | New entries per strategy and per sector each day | 3 and 3 (`core/config.py:254`) | Refused |
| 21 | Open positions, confidence, learning lots | 20; 0.58; 12, prod 20 | n/a |
| 22 | Another lot's exit order is live | none | n/a |
| 23 | Trained-model veto (meta-label) | shadow only | Passes |

Row 7 reads the same daily history as the strategies, so it accepts data up to 7 days old.

### 4. Budget and size

| Step | Setting (default) | Code |
|---|---|---|
| Session learning budget | `exploration_budget_fraction` (1%, prod 2.5%) | `S/exploration_budget.py:716` |
| Weekly learning budget | `exploration_weekly_budget_fraction` (off, prod 7.5%) | `S/exploration_budget.py:751` |
| Ranking: score, trades still needed, **ticker**, strategy | none | `S/exploration_budget.py:644` |
| Learning lot | `paper_exploration_risk_fraction` (0.25%, prod 0.5% of equity) | `S/stock_paper_autotrader.py:116` |
| Lift for scarce evidence | `exploration_lift_max` (2x) | `S/exploration_budget.py:435` |
| Shrink for volatile names | `paper_vol_target_annual` 15%, floor 0.25 | `S/stock_paper_autotrader.py:246` |
| Whole shares, with a one-share minimum | `paper_min_share_round_up`, `paper_min_one_share_equity_fraction` | `S/stock_paper_autotrader.py:1631` |
| Broker stop attached to the entry | strategy's `stop_loss_pct` (10%), else 3% | `S/stock_paper_autotrader.py:95` |

### 5. Reservation and dispatch (buys and sells)

In `reserve_stock_paper_order` (`S/stock_paper_ledger.py:3518`), in this order:

1. Same key already used for a different order.
2. **Launch checks**, reused for 30 seconds: broker and venue qualification, risk state, recovery state, open critical
   notifications, audit chain (`S/stock_learning_cycle.py:772`). They apply to sells too (finding 2).
3. Account reconciled, and recovery in a tradable state.
4. Valid side and quantity; valid sleeve, trial or strategy link.
5. Account snapshot at most 8 minutes old.
6. Regular session open.
7. Minute feed "ready". Later bars are allowed only for a daily-price order that carries a signal, and for the slow
   book (finding 4).
8. Price within 2% of the reference.
9. Kill switch off, for sells too.
10. Order source approved; exit plan whole-share and around the price.
11. For learning buys: enabled, signal under 5 minutes old, status, confidence, lot size, open lots (`:3317`).
12. For sells: not more than is held.
13. For buys: cash, 10% per symbol, 20 open positions.

`dispatch_reserved_order` (`:3818`) repeats the account, kill switch, session, feed, cash and exposure checks, then
sends a limit order at the last one-minute close. A clear rejection is recorded. An unclear reply halts the account
until reconciliation settles it.

### 6. Other ways an order can be sent

| Route | What it does | Code |
|---|---|---|
| Slow book | Holds VOO and SGOV near target weights | `S/target_weight_book.py:734` |
| Cost probes | One-share market round trips, 3 a week, held 30 minutes | `S/cost_probes.py:403` |
| Exit re-arm | Puts a missing broker stop back | `S/stock_exit_rearm.py` |
| Short pilot | Separate paper account; shorts AAPL, MSFT, SPY, QQQ | `S/paper_short_automation.py` |

### What can trade today

Six rules can place orders, all at learning size. No strategy has "active" status, so normal-size buying, model-based
sizing and performance weighting have nothing to act on.

| Rule | Buys when | Signals a year | Days a year | Limits it most |
|---|---|---|---|---|
| `rule_131a` (index funds) | Uptrend, calm, 2-day RSI under 5 | 20.5 | 13.8 | RSI under 5 |
| `rule_c8e1` (sector funds) | Uptrend, down 5% in 5 days | 35.3 | 22.3 | The 5% drop |
| `rule_1cd4` (29 stocks) | Uptrend, down 8% in 5 days | 76.0 | 47.3 | The 8% drop |
| `rule_2132` (sector funds) | Down 5% in 5 days, SPY above 50-day average | 21.5 | 15.0 | SPY gate removes 81% |
| `rule_4ec6` (index funds) | Uptrend, calm, RSI under 10, VIX 20 or more | 12.4 | 6.5 | VIX removes 69% |
| `rule_7df4` (29 stocks) | Four down days in a row, VIX 20 or more | 138.3 | 41.9 | VIX removes 58% |

Counted with the app's own rule code on free daily prices from 2016 to 24 December 2026 (`rule_fire_rates.py`). Only
signals were counted, not returns.

## Findings, by severity

**Critical**: stops trading or risk reduction. **High**: changes which trades happen, or misleads decisions about the
rules. **Medium**: does so in narrower cases. **Low**: small, or cannot happen with today's settings.

### Critical

**1. One odd broker reply halts the account, and nothing clears it.** *Proved. Happening now.*
- **What happens:** if a stored broker record comes back changed, the account is halted. That is right. When the
  original record returns, reconciliation reports a match but leaves the halt, because only two other kinds of halt
  are on its clear list. The recovery page says "Recovery is not halted", so it offers no way out by itself.
- **Code:** `S/stock_paper_ledger.py:1645` (halt), `:2924-2953` (clear list), `S/stock_recovery.py:504`.
- **Evidence:** production is halted with "Broker activity immutable fields changed", last reconciled 16:32 UTC on
  26 December, no residual. The test halts an account once, then reconciles cleanly five times; it stays halted.
- **Tried to disprove:** looked for an automatic resume, a later job or an alert that names the halt. Found none.
- **Fix:** clear this halt after two clean, fully matched reconciliations, and send an alert that names it. Keep the
  halt while any record still differs.
- **Test:** `test_a_halt_from_one_odd_broker_reply_clears_when_the_broker_agrees_again`.

**2. The checks that block buying also block selling.** *Proved. Strong evidence it happened.*
- **What happens:** every order from a strategy, stop-losses included, must pass the launch checks. One open critical
  alert refuses them all. The kill switch refuses sells as well. While the account is halted the cycle never starts,
  so no exit is even considered.
- **Code:** `S/stock_paper_ledger.py:3551-3587`, `:3658`; `S/stock_paper_autotrader.py:1219`.
- **Evidence:** a blocking alert was open from 7 to 14 December and again from 14 to 18 December. On 8 December no BUY
  was refused by the launch checks, yet the app logged 718 strategy orders refused by them. Two exits were due that
  day.

| Stock | Exit due | Sold | Sessions late |
|---|---|---|---|
| MSFT | 8 Dec | 18 Dec | 8 |
| AAPL | 8 Dec | 21 Dec | 9 |
| PEP | 15 Dec | 21 Dec | 4 |

- A missed exit is also **forgotten**. AAPL's exit condition was true on 8, 9 and 10 December, then false. The app
  only acts on the latest bar, so it did not sell when the block lifted.
- **Tried to disprove:** the exit rule was true on those days by the app's own code. Other exits in the same period
  (MRK, COST, GOOGL, KO, LLY) went out on time when no alert was open. The logs I have end on 2 December, so I could
  not read the refused sells line by line.
- **Is it deliberate?** Nothing says so. Another message in the same check says "new entries are blocked", and the
  short pilot has a test that exits survive entry blocks.
- **Limits the damage:** the stop orders at the broker keep working, 10% below entry.
- **Fix:** let a sell that does not exceed the holding skip the launch checks and the kill switch. Keep the session,
  price, account and quantity checks. Remember a withheld exit until it is sent.
- **Test:** `test_an_unrelated_critical_alert_does_not_hold_back_an_exit`.

### High

**3. Many jobs' alerts never close by themselves.** *Proved.*
- **What happens:** a crashed job raises a critical alert. It closes only if the same job later returns one of ten
  listed results. Healthy results such as "clear", "ran", "not_paused", "no_mandate" and "partial" are not listed.
  Drift retraining, event logs, trade attribution and the macro calendar are among the jobs affected.
- **Code:** `app/tasks/jobs.py:309-334`, `S/notifications.py:24` and `:117`.
- **Evidence:** the test runs eight healthy results and the alert survives each. The December stoppages were this kind
  of latch. Pull request 128 fixed it for the trading job only. No such alert is open today.
- **A ready trigger:** news discovery accepts a stock with 60 days of history, but the nightly feature job needs 140
  and has no per-stock handling. One young stock crashes the job, skips every later ticker and blocks trading
  (`app/tasks/jobs.py:604`).
- **Fix:** close the alert on any normal return except named failure results. Let only order-safety alerts block
  trading. Handle each stock separately in the feature job.
- **Tests:** `test_a_job_that_runs_normally_again_closes_its_own_alert`,
  `test_one_young_stock_does_not_stop_feature_generation_and_all_trading`.

**4. An exit is refused when the minute feed is late, even with a good price.** *Proved.*
- **What happens:** when a held stock has no fresh minute price, the cycle uses the broker's own price. The
  reservation then refuses the sell because the feed is late. Buys on daily prices get up to 20 minutes' grace. This
  sell carries no signal, so it does not.
- **Code:** `S/stock_paper_autotrader.py:1091`, `S/stock_paper_ledger.py:1952-1965` and `:3646`.
- **Evidence:** the test holds a position 30 days against a 10-session limit, with a bar 13 minutes old. The exit is
  refused. The existing test of the fallback checks only the price. In the logs from 9 November to 1 December, 391
  exit attempts were refused for lack of a trusted price; the fallback of 7 December only half solves that.
- **Fix:** accept a broker price up to 15 minutes old for a sell that reduces a holding.
- **Test:** `test_a_due_time_stop_is_sent_when_the_minute_feed_is_late`.

**5. One missing minute silences a stock for the day.** *Proved. Seen live.*
- **What happens:** a strategy signal needs every minute since the open, even when the rule uses only daily bars. The
  order step is more lenient, but a silenced signal never reaches it.
- **Code:** `S/trusted_data.py:21-42`, `S/intraday_data.py:1469`, `S/stock_paper_signal_batch.py:302`.
- **Evidence:** this was the most common hard block in the logs: 161,428 strategy and symbol pairs. The average number
  of silenced symbols rises from 1.3 in the first hour to 3.8 in the seventh UTC trading hour. On 24 December, 11 of
  45 symbols still had gaps two days later.
- **Why it is a bias:** gaps depend on where a stock happens to trade, not on its merits, and they build up all day.
- **Fix:** for daily-bar strategies ask only for a fresh, valid latest price. Keep the full check for strategies that
  use minute bars.
- **Test:** `test_one_missing_minute_does_not_silence_a_strategy_that_reads_daily_bars`.

**6. The alphabet decides who gets the money.** *Proved. Size measured on history.*
- **What happens:** two signals from one rule have the same score, so the ticker breaks the tie. The production symbol
  list is also sorted, so the daily limits fill in the same order.
- **Code:** `S/exploration_budget.py:644`, `:580`; `S/stock_paper_autotrader.py:1402`.
- **Evidence:** renaming the companies changes which are bought. Since 2016, `rule_7df4` gave more than three signals
  on 150 of 460 signal days, and those days hold 65% of its signals. Among the first three by ticker:

| Always or nearly always | Rarely | Never |
|---|---|---|
| AAPL, ABBV, ADBE 100%; AMD 95% | V 8%, ORCL 7%, UNH 4%, TSLA 3% | NVDA, WMT, XOM |

- This is an upper bound. Holdings, blackouts and sector limits change some days. In December the busiest days (15 and
  16) were blocked by finding 2, so few real trades have been decided this way yet.
- **Why it matters:** the learning trades are meant to test the rule. They test it on the front of the alphabet.
- **Fix:** break ties with a fixed shuffle seeded by date, strategy and symbol, or by signal strength.
- **Test:** `test_which_company_is_bought_does_not_depend_on_its_ticker`.

**7. The gate-cost report measures the wrong trades.** *Proved. Seen live.*
- **Late:** a signal blocked today came from yesterday's bar and would have been bought today. The report buys it
  tomorrow (`S/gate_cost.py:244`).
- **Wrong exit:** it drops the exit rule of all six live rules (`:317`). In one constructed case the report shows
  +3.7% over 10 sessions; the real replay shows +5.8% over 2.
- **Double counting:** one bought signal can be counted as several blocked trades (`:147`). The live report has 1,780
  rows for 1,201 signals. Twenty-six rows from the live rules are for stocks bought that same day.
- **Outages scored as a gate:** 239 rows are launch-check outages, not choices.
- **Effect:** it feeds the decision review and the lessons for the experiment engine. The engine runs its own replay
  before it changes anything, so no gate has been changed by this alone.
- **Fix:** replay from the bar the signal used, with the rule's own exit. Drop signals that were later bought. Report
  outages separately.
- **Tests:** `test_gate_cost_replays_the_same_trade_as_the_experiment_engine`,
  `test_a_signal_bought_the_same_day_is_not_scored_as_a_blocked_trade`,
  `test_a_blocked_daily_signal_is_replayed_from_the_day_it_would_have_been_bought`.

**8. Automatic model promotion crashes every time.** *Proved.*
- **What happens:** the function uses a name, `broker`, that is never defined, since commit `7cb5f80` of 7 October.
  The job catches the error and marks the cycle "deferred". No model can be promoted or rejected.
- **Code:** `S/stock_learning_cycle.py:2428-2438`, caught at `:2826`.
- **Fix:** read the broker status before the check, as line 787 does. This does not loosen a promotion rule.
- **Test:** `test_automatic_promotion_reaches_a_decision`.

**9. "Pause all" then "Resume" revives shelved strategies.** *Proved. Needs an operator to press both.*
- **What happens:** resume turns every paused strategy into a trading candidate, including the retired and shadow ones.
  The slow book does not come back at all.
- **Code:** `S/safety_controls.py:65` and `:97`. The old statuses are recorded but never read.
- **Until fixed:** avoid the "pause all strategies" button. This is not the account Resume from finding 1.
- **Fix:** restore the recorded statuses.
- **Test:** `test_pause_then_resume_puts_every_strategy_back_where_it_was`.

**10. The model drift alarm compares companies, not time.** *Proved. Affects model trading only.*
- **What happens:** the "recent" group is the last 30 rows of one run, which are the last ten tickers. The "baseline"
  is the other tickers on the same day. It also watches a research model, not the one in use.
- **Code:** `S/stock_monitoring.py:126`, `S/model_tracking.py:62`.
- **Evidence:** identical predictions every day can report a breach. On more realistic data the shift stayed under the
  warning level, so I have not shown a false alarm in production.
- **Effect:** a lasting breach can demote a model and start retraining, which can use up a protected holdout.
- **Fix:** compare the model in use with itself, per stock, across dates.
- **Test:** `test_a_model_that_never_changes_is_not_reported_as_drifting`.

### Medium

**11. The learning system has no path to normal trading.** *Partly proved.* A rule that passes its forward test is
called "eligible for the normal forward-trial promotion gates" (`S/forward_experiments.py:183`). Those gates accept only
trained models, so the ledger refuses the rule even if it is made active. Model-based sizing, performance weights and
the parameter overlay act only on active strategies, and there are none. *Fix:* build the governed step, or say plainly
that passing changes nothing. *Test:* a passing review must yield evidence or a clear "no path" status.

**12. A cached signal ignores changes in its other inputs.** *Proved.* The signal cache is keyed on daily prices only
(`S/stock_paper_signal_batch.py:85`). A BUY made while the VIX was unreadable is still served after the VIX returns and
would block it. Late sector or earnings data has the same problem. *Fix:* add the gate readings to the key, or cache
only the ungated rule. *Test:* `test_a_buy_made_while_the_vix_was_unreadable_is_recomputed_when_it_returns`.

**13. An unreadable VIX lets the trade through.** *Proved; documented choice.* Two live rules were chosen for days with
VIX at 20 or more. Without a reading they buy anyway (`S/strategies/vix_gate.py:168`), and a reading may be five days
old. *Fix:* refuse when VIX is part of the tested rule. *Test:*
`test_a_missing_vix_does_not_open_a_gate_the_backtest_depends_on`.

**14. A failed earnings lookup is remembered as "no earnings" for 12 hours.** *Proved.* The data library hides the
error and returns an empty calendar (`S/earnings_calendar.py:32`). The blackout then passes with no warning. *Fix:*
treat an empty answer for a company as unknown and retry. *Test:*
`test_a_failed_earnings_lookup_is_not_remembered_as_no_earnings`.

**15. One failed refresh erases known inflation and jobs dates.** *Proved.* The new, incomplete calendar replaces the
good one (`S/market_events.py:161`). Without a `FRED_API_KEY` in production these dates are never known; I could not see
whether it is set. *Fix:* carry forward known dates. *Test:*
`test_a_failed_calendar_refresh_keeps_the_dates_already_known`.

**16. Two different stops on one position.** *Proved.* The live rules were tested with a 10% stop, and the broker order
uses it. If part of a holding has no broker stop, the app sells it at 3% (`S/stock_paper_autotrader.py:609`, default at
`:84`). *Fix:* use the strategy's own stop. This widens the fallback stop, so it is a decision for the owner. *Test:*
`test_the_app_side_stop_uses_the_strategys_own_stop`.

**17. A missing day inside the price history goes unnoticed.** *Proved.* Only the newest bar is checked
(`S/trusted_data.py:74`). Losing one day turns a four-day losing streak into three, or hides an up day and creates a
false signal. *Fix:* compare recent bars with the exchange calendar and hold back BUYs. *Test:*
`test_a_missing_session_inside_the_daily_history_is_refused`.

**18. The portfolio risk check reads an old, unused ledger.** *Proved.* The launch check looks at simulated trades, not
the broker account (`S/portfolio_risk.py:32`). It cannot see real positions, and one leftover row without a price stops
all orders. *Fix:* read the broker positions. *Test:* `test_a_leftover_simulator_trade_does_not_stop_the_broker_account`.

**19. News discovery cannot lead to a trade.** *Proved.* Every live rule has a fixed list inside the 45 core symbols, so
an admitted stock matches none. It still uses data requests and can trigger finding 3. *Fix:* switch it off, or give one
rule a scope that includes news names. *Test:* `test_a_news_admitted_symbol_can_be_traded_by_something`.

**20. Paper trades under limits its evidence did not have.** *Partly proved.* The backtests behind the rules have no
earnings or announcement blackout, daily limits, budget or unfilled orders. The earnings window also starts one or two
sessions later in the replay, and ignores reports with no stated time. For quarterly reporters the blackout covers about
11 of every 63 sessions. *Fix:* report forward results with and without blackout days, and align the window. Leave the
frozen specification alone. *Test:* `test_replay_and_paper_black_out_the_same_days_around_earnings`.

**21. The book experiment replays the wrong book.** *Partly proved.* It lets a new trade use a slot that is freed later
the same day (`S/book_replay.py:117`), crashes on discovered rules (`:47`), and leaves out the live rules. Its result
can set a real limit on entries. *Fix:* free slots the next day and replay the rows that trade. *Tests:*
`test_the_book_replay_does_not_spend_a_slot_before_it_is_free`,
`test_the_book_replay_can_replay_a_discovered_rule`.

**22. Gaps that cannot be filled use up the repair time.** *Simulated.* After a one-hour outage, repair takes a median
of 4 minutes when no symbol is thinly traded and 19 when eight are (`S/intraday_data.py:1269`). This prolongs finding 5.
*Fix:* one repair window per symbol per pass, held symbols first. *Test:* `feed_repair_simulation.py` with a time limit.

**23. A failed budget plan takes every trade.** *Proved.* If the plan cannot be built, every learning BUY is taken, and
if today's spending cannot be read it is assumed to be zero (`S/exploration_budget.py:697` and `:742`). The weekly
budget does the opposite. Other limits still apply. *Fix:* take nothing. *Test:*
`test_an_unavailable_budget_plan_takes_nothing`.

**24. Learning trades skip some account limits.** *Reading.* Normal buys check the daily loss limit (3%), total
exposure, positions per strategy and losing streaks. Learning buys do not (`S/stock_paper_ledger.py:3317`), and they are
the only strategy buys today. The 2% session lock measures from the session's own peak, so an overnight loss does not
count. *Fix:* apply the account-level limits to both. *Test:* a learning BUY at a 3% daily loss is refused.

**25. The short pilot has no stop at the broker.** *Reading.* Its stop needs a minute bar no more than five minutes old,
so a feed gap leaves a short position uncovered (`S/paper_short_automation.py:100`). Its permission renews
itself, so waiting for it to expire is not a fix. *Fix:* rest a buy-stop at the broker. *Test:* with a 10-minute gap,
a live stop order exists.

### Low

| # | Finding | Evidence | Fix and test |
|---|---|---|---|
| 26 | `rule_c8e1` and `rule_2132` overlap: 63% of the second's signals are also the first's, so they do not give independent evidence | Measured | Count them as one group; test the evidence count |
| 27 | `rule_4ec6` has about 6.5 signal days a year and `rule_131a` about 14, so 30 trades take years | Measured | State the expected date of a verdict; test the forecast |
| 28 | Entries rest at the last one-minute close, so they fill when the price falls and miss when it rises. KO, LLY and PEP each needed a second or third order, mostly at a higher price | Seen live | Measure fill rate and drift; test the retry rule |
| 29 | Shrinking size for volatile names is undone for expensive stocks by the one-share minimum | Reading | Record the undone scale; test a one-share case |
| 30 | Rule confidence is always 0.60 against a 0.58 minimum, so the confidence gate never decides | Reading | Drop it for rules or give rules a real score |
| 31 | The entry window opens at 5 minutes, but no entry is allowed before 15 | Reading | Use one setting; test the first allowed minute |
| 32 | `max_open_positions` falls back to 1, 20 or no limit in different places | Reading | One default; test all readers agree |
| 33 | After an exit is rejected, a cost probe can wait forever and stop new probes | Run by a helper | Retry with a new key |
| 34 | Several common refusals are recorded only as "other" | Run by a helper | Add codes; test every reason maps |
| 35 | A shadow test can say "beats live" from one day's 20 trades | Run by a helper | Require several days |
| 36 | The slow book buys SGOV before VOO when cash is short, by ticker order | Run by a helper | Order by distance from target |

## Learning components: what reaches a decision

The parts that place orders for the slow book and the short pilot use no learning component at all.

| Component | Effect on orders today | Why |
|---|---|---|
| Learning budget | **Yes**: picks and sizes learning trades | Working, apart from findings 6 and 23 |
| Forward experiments | Only by closing a failing rule | By design, stop rule at 60 trades |
| Strategy discovery | Adds or retires rules, weekly | By design, behind its own gate |
| Experiment engine | Can change shadow rows; frozen rules are exempt | By design |
| Loss diagnosis, gate cost, setup shadow, signal autopsy | Suggest experiments only | By design, though finding 7 corrupts one input |
| Decision review, scoreboard, training forecast, mistakes | None | Diagnostic by design |
| Defensive sleeve, shadow strategies | None | Shadow by design |
| Model training and trials | Only during an approved trial | Gated by design; promotion is broken (finding 8) |
| Drift monitoring | Can demote a model | Looks right but watches the wrong thing (finding 10) |
| Trained-model veto (meta-label) | **None, though it looks wired in** | Reviews active strategies only, and cannot score rules |
| Performance weights, Kelly sizing | **None, though they look wired in** | No active strategy |
| Parameter overlay | **None, though it looks wired in** | Needs a promoted model; its only proposal for rules is not read by them |
| News discovery | **None, though it looks wired in** | Finding 19 |

I ran the code for findings 8, 9, 10, 18 and 19 and for the empty veto, weight and overlay results. The other rows rest
on reading.

## Were the earlier audits' findings fixed?

| Report | Status |
|---|---|
| `strategy-evaluation-audit-20261007` | **Fixed:** opening capital in drawdown, untouched validation before promotion, passive baselines, the Sortino formula, exits inside the day, trading costs |
| `backtest-realism-20261027` | **Present** as described. **Open as documented:** order of events inside a day, uncapped exits. Paper cost calibration reaches only one replay |
| `engine-audit-20261106` | **Present:** the calibration factor and the audit job. The live rules are frozen, so its tightening has nothing to act on |
| `signal-autopsy-20261106` | **Present:** scopes, wrapper and schedule. No live rule showed a learned scope |
| `gate-cost-20261106` | **Partly wrong:** it says entry timing matches the backtest. It does not (finding 7). Same-day fills are still open |
| `feed-hygiene-20261107` | **Fixed:** consolidated fallback for daily bars, no partial-feed opening price in gate cost. **Open as documented:** entry price and the app's own stop still use the partial feed |

Fixes confirmed from later work: "Unknown strategy" for shadow rows (11 November), budget given to trades that another
gate refused and the exit that was never sent (pull request 122), and the crash behind the December stoppages (pull
request 128).

## Suspicions ruled out

- **Rules looking into the future.** 367 rules, 18,717 decisions and 1,581 indicator values were the same with later
  data removed, and on the 260-day paper history.
- **An unfinished daily bar leaking in.** Today's bar is withheld until 16:30 New York time.
- **A stale daily bar causing a BUY.** It is refused.
- **Clock changes and half days.** The schedule runs on New York time, and 24 December closes at 13:00.
- **Critical alerts that keep themselves open through the deployment monitor.** That category is excluded.
- **`rule_4ec6` contradicting itself** by asking for a calm market and a high VIX. The two do occur together, about
  6.5 days a year.
- **Drift alarms stopping all trading.** They lock only model strategies.
- **Slow cycles skipping minutes.** In 5,111 logged cycles, none took longer than 60 seconds.
- **Discovery retiring the frozen rules.** They are protected.
- **Technical strategies ignoring their own SELL signals.** Their backtests did not use them either.

## What this audit could not see

- Production secrets, the production database, and logs after 2 December.
- The model training path from end to end.
- How often findings 12 to 15 and 17 have happened in production.

Two production pages asked for an explicit confirmation before answering. I left them alone.

## Reproduce it

From `artifacts/api-server/backend`:

```bash
PYTHONPATH=. python3.11 -m pytest -p tests.conftest -q --rootdir=. ../../../reports/decision-pipeline-audit-20261226
```

Expected now: 17 failed, 1 passed. The one that passes is a demonstration for finding 17. On the audited commit, with
the tests for fixes 1 to 7 still in the folder, it was 34 failed and 1 passed (`test_results.txt`).

| File | What it shows |
|---|---|
| `test_proposed_core.py` | Findings 12, 13, 16, 17, 23 |
| `test_proposed_learning.py` | Findings 8, 9, 10, 18, 19 |
| `test_proposed_parity.py` | Findings 20, 21 |
| `test_proposed_inputs.py` | Findings 14, 15 |
| `late_exits.py` | When each December exit was due and sent |
| `rule_fire_rates.py` | How often each rule signals, and the ticker effect |
| `log_gate_counts.py`, `log_gaps_by_hour.py` | What blocked the cycle in the deployment logs |
| `check_no_lookahead.py` | Decisions with and without later data |
| `feed_repair_simulation.py` | Repair time after an outage |
