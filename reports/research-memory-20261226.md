# Research memory: what we have tried, and what our records cannot say

Date: 2026-12-26. Records only: no test was run, no holdout was opened, and no trading or admission rule changed.

## Main finding

**This project has looked at 3,757 to 3,906 different rules and models, and has not proven an edge that beats simply holding the market after costs.** Seven more searches never recorded their size, so the true number is higher.

- **26 of 232 recorded studies passed, but none of them shows a proven edge.** They are risk gates, a passive mix, sizing and cost settings, and checks of our own methods.
- **The 45 stocks and ETFs the bot trades have no clean history left.** Recorded studies read them from 1993 to 2026-11-11, and later days may have been read too. Only new days, frozen in advance, can give fresh evidence on them.
- **Our biggest gap is the reason.** For 102 of 232 studies, no source says why the idea was tried.

You can now ask before testing again:

```bash
python3 scripts/research_memory.py check "momentum on sector ETFs"
```

## What the register could answer before

It had 30 hand-written entries. It now holds 232 studies: those 30, with details added, and 202 built from reports, notes and merged pull requests. Eleven of the 30 also have a correcting record, so there are 243 records in all.

| Question | Before | Now |
|---|---|---|
| What was tried, and why | 30 studies, no reasons | 232 studies, reasons for 130 |
| Data, dates and symbols | One free-text line | Dates and symbols for each use, or "not recorded" |
| Untouched data | No | By symbol and period |
| Failed hypotheses | Yes, for the 30 | 84 failed, and 37 more turned down without a test |
| Abandoned strategies | Partly | 105, with what happened to each |
| Uncertain conclusions | Verdict only | 406 open points in 184 studies |
| Duplicates | No | 28 possible pairs and 59 re-runs |
| Number of configurations | No | Per family and in total |

## The eight answers

### 1. What have we tried, and why?

232 studies in 38 families: 84 failed, 55 were inconclusive, 37 were turned down without a test, 30 are still collecting evidence and 26 passed.

Most effort went into buying dips, breakouts, calendar effects and market filters on daily prices. Smaller efforts covered earnings, news, company filings, insiders, politicians' trades, intraday rules, crypto and learned models.

130 studies state a reason. For the other 102 the record says "not recorded".

### 2. Which data was examined?

Mostly daily US prices. The rest is one-minute bars, news, filings, earnings dates, our own paper trades and Bitcoin.

| Data | Period with recorded use |
|---|---|
| The 45 paper symbols | 1993 to 2026-11-11 |
| S&P 500 members since 2000, where history exists | 2016 to 2026-11-11 |
| 8,719 US stock histories, delisted names included | 2016 to 2026-11-11 |
| Bitcoin | 2024-09-04 to 2026-09-03, and 2026-09-11 to 2026-12-04 |

The S&P 500 row is a minimum. Several replays of that list also read 2000 to 2015, but did not save which stocks they loaded, so the tool says "unknown" there. Dates differ by symbol; `data SYMBOL` gives the answer for one. 43 studies do not name their symbols and 71 do not give all their dates.

### 3. Which data is still untouched?

Very little, and none of it for the stocks the bot trades.

- **Untouched by our records:** US stocks outside the paper and S&P 500 lists before 2006, and cryptocurrencies other than Bitcoin.
- **Unknown, so treat as used:** S&P 500 members before 2016, other US stocks from 2006 to 2015, and everything after 2026-11-11. Live jobs keep reading new prices without leaving a record here.
- **Reserved:** two stock-model holdouts, 2024-09-16 to 2026-09-17 and 2026-10-05 to 2026-12-28. Other tests read the same dates, so they are fresh only for those models. The source does not list their symbols.
- **Not opened:** company event filings from 2022 on. The prices that go with them were read by other tests, so only the filings are fresh.

"Untouched" describes our records. It does not prove that nobody looked.

### 4. Which hypotheses failed?

84 did. 19 families are closed because every study that counts in them failed. The main ones:

- **Dips and breakouts on the whole market:** the gains seen on today's 45 names came largely from choosing today's winners.
- **Earnings drift, news tone, insider buying, House members' purchases and 8-K filings:** no reliable gain over the market after costs.
- **Gap fills, sector reversal and pairs trading:** the average gain is too small, or negative, before or after costs.
- **Intraday SPY momentum and stocks in play:** failed on the period kept back for the verdict.
- **Trend sleeves, factor funds and the ranking model:** did not meet the rules set for them in advance.

In the 3,104-trial sweep, 48 trials with 100 or more trades beat simply holding at the usual statistical threshold, at a cost of 11 basis points a side. The sweep's report expected 57 by chance. At 25 points a side, 6 did. Under the strictest correction for many trials, 5 were left at the lower cost and 2 at the higher. The report calls these too rare to rely on: index-fund rules with 13 to 32 trades, most of them from March 2020.

### 5. Which strategies were abandoned, and why?

105 ideas were not kept: 35 dropped, 51 never adopted, 14 moved to record-only mode and 5 paused. The ones that had been running:

| Strategy | Now | Why |
|---|---|---|
| Seven broad technical strategies, moving-average crossover included | Record only | Six of the seven lost money since 2015 once past index members were included |
| RSI(2) and IBS as funded strategies | Record only | They failed the funding rule at every cost level tested |
| Model Predictive Long | Paused | 2 wins in 11 paper trades, and 184 basis points lost a trade |
| SH market hedge | Paused | No size passed in every period |
| Automatic rule mutation | Paused | To stop testing more rules on history that was already used |

### 6. Which conclusions remain uncertain?

85 studies have no verdict yet: 55 inconclusive and 30 collecting. The ones that matter most:

- **Six frozen forward experiments** are still collecting evidence. Two of them, numbers 2 and 5, stay open although the same idea failed on the whole market.
- **The market filters** (VIX, ADX, SPY average) passed only on the history used to choose them.
- **Real trading costs** are not established. Paper fills show no market impact.
- **The cost of the safety gates** may be misjudged. A calculation audit that is not merged yet (branch `claude/math-verification-395f6a`) says that report enters each trade one session late. If it is confirmed, `gate-cost-audit` needs a correcting record.
- **Tests on past S&P 500 members since 2026-11-06** include some tickers that now belong to other companies. Three reports say so and were never re-run; others on the same list are probably affected too.

### 7. Which experiments are effectively duplicates?

- **59 searches re-ran only rules that an earlier search had already counted.** Many were deliberate checks on new data or with a new judge.
- **28 pairs are possible duplicates.** Nine are Bitcoin model runs whose settings were not recorded. None met all four conditions for a certain duplicate.
- **Inside the big sweep, 74 groups of trials gave identical results,** so 80 trials added nothing.

Nothing was merged. The command shows why each pair matches.

### 8. How many configurations were searched?

**3,757 to 3,906 different ones, plus 7 searches of unrecorded size.** Adding up every study without removing re-runs gives 10,615.

The rule: one configuration is one rule with its settings and its filter. Another cost level or data set does not make a new one. The total is a range because some reports do not say how much they overlap with earlier ones. The 3,104 sweep trials are kept as individually searchable rows. Everything else is a counted group.

| Family | Configurations | Records | Closed |
|---|---:|---:|---|
| dip_buying | 692 to 720 | 9 | yes |
| breakout | 332 to 360 | 3 | yes |
| n_day_low | 332 to 360 | sweep only |  |
| turn_of_month | 332 to 360 | sweep only |  |
| post_earnings_drift | 244 to 245 | 5 | yes |
| bollinger_low | 216 to 240 | sweep only |  |
| gap_down_recovery | 216 to 240 | sweep only |  |
| pullback_in_uptrend | 216 to 240 | sweep only |  |
| market_timing_gates | 99 to 201, plus 1 of unknown size | 13 |  |
| calm_market_dip | 108 to 120 | sweep only |  |
| hand_written_strategies | 96, plus 1 of unknown size | 8 |  |
| sector_reversal | 89 | 3 | yes |
| public_information | 88 | 9 | yes |
| trend_following_sleeve | 76 to 84 | 10 | yes |
| rule_library | 80 | 7 |  |
| entry_filters | 54 to 72 | 7 |  |
| position_sizing | 60 | 5 | yes |
| gap_fill | 54 | 2 | yes |
| exits_and_stops | 10 to 46 | 8 |  |
| short_horizon_reversion | 25 to 32 | 9 |  |
| meta_label | 24 | 1 |  |
| intraday | 18 | 16 | yes |
| book_allocation | 13 | 9 |  |
| news | 12 | 7 | yes |
| crypto_models | 8 to 11, plus 1 of unknown size | 9 |  |
| cross_sectional_ranker | 10 | 5 | yes |
| factor_tilt | 8 | 2 | yes |
| passive_core | 8 | 4 |  |
| inverse_etf_hedge | 3 | 2 | yes |
| liquid_universe | 3 | 1 | yes |
| calendar_flow | 2 | 11 | yes |
| evaluation_method | 2 | 23 |  |
| insider_trades | 2 | 2 | yes |
| ex_dividend | 1 | 1 |  |
| learning_loop | 1 | 7 |  |
| market_neutral | 1 | 3 | yes |
| earnings_announcement_premium | 0 | 1 |  |
| execution_costs | 0 | 8 |  |
| model_training | 0, plus 2 of unknown size | 6 |  |
| paper_account_audit | 0 | 2 |  |
| rule_library_sweep | 0 | 5 | yes |
| short_selling | 0, plus 2 of unknown size | 2 |  |
| universe_selection | 0 | 4 |  |
| win_rate_target | 0 | 3 | yes |

A zero means the records ran only rules counted in another family, or tested no trading rule. Overlaps make the first numbers add up to less than the total. Not in the total: 1,367 readings of the same rules one symbol at a time, and 33 arms of statistics checks.

## Main gaps in our records

| Not recorded | Studies, of 232 |
|---|---:|
| What would justify another look | 141 |
| Why it was tried | 102 |
| All dates | 71 |
| Symbols | 43 |
| Settings | 41 |
| Number of configurations | 10 |
| What became of it | 2 |

Pull request text is quoted, but it is not stored in the repo, so the check cannot confirm those quotes offline.

The calculation audit (`claude/math-verification-395f6a`) is not included because it is not merged into `main`. The decision audit and the learning-architecture simulations were merged while this was in review. They are listed as pages that test no trading idea, and have no study record. The profitability report was merged today and is included.

## Problems found

**Eleven register entries did not match their own report.** Each now has a correcting record (`<entry>-corrected-20261226`) that replaces it in lookups and counts. The original text is kept and marked as replaced. No verdict changed, and every family is open or closed as before.

| Entry | What the original says, and what is wrong |
|---|---|
| trend-filter-200 | Says 45 symbols; the report used 4 index ETFs |
| insider-cluster-buys | Says 12,262 events were priced; the deciding check used the 5,799 since 2016 |
| earnings-drift | Blames missing delisted stocks; the report says that effect is only about 0.14 points a hold |
| pooled-ranker | Says it could not pay for its turnover; after costs it beat an equal-weight mix by 2.98% a year, and failed other rules |
| opening-gap-fill | Says the fill is not there; 62% to 66% of trades won before costs, but the losers cancelled them |
| filings-8k | Says nothing beat SPY in selection; three signals did, by no more than noise |
| adx-regime-gate | Says it was adopted by a fixed rule; the report calls one case borderline and switched nothing on |
| pairs-market-neutral, liquid-universe, short-horizon-reversion, stocks-in-play-breakout | The condition for another look is not in the report, or contradicts it |

**Admission was left alone, but better records could change it.** Backfilled records do not count toward closing a family. If they did:

- `ex_dividend` would close.
- Ten closed families would open again, leaving aside ideas turned down without a test, which never count. A family closes only when every counted study in it failed, and the older studies include passes and unfinished ones. They are calendar_flow, cross_sectional_ranker, dip_buying, intraday, news, position_sizing, post_earnings_drift, public_information, rule_library_sweep, trend_following_sleeve.

So the closing rule itself needs a decision before old records are allowed to count.

**Also seen, not changed:** the comment in `experiment_engine.py` says the 20-trade rule decides by default, but the setting is now the sequential test.

## How far to trust this

- Every quoted sentence was found by machine in the file it cites, except quotes from pull requests.
- The summaries were written by reading the sources, and they contain small errors. A second reader checked 25 records at random against their sources and found small errors in 7, mostly incomplete data lists. No verdict was wrong. Those are corrected, but **expect a similar share in the records that were not sampled**, so open the source before you rely on a detail.
- After that check, every ticker named in the research scripts was compared with the records. Seven funds were missing and have been added.
- Which studies re-ran which rules was judged from the reports. Where a report was not clear, the total is a range.

Details and rules: `artifacts/api-server/backend/docs/research-memory.md`.
