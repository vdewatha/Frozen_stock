# Learning architecture: learn weekly without weakening the evidence

Date: 2026-12-26. Research and design only. No application code, holdout rule or promotion rule was changed, no holdout was reserved or used, and production was not read (it asked for a sign-in, so the work stopped there). Code read at `f4a4848`, before the promotion gate fix in [vdewatha/Frozen_stock#150](https://github.com/vdewatha/Frozen_stock/pull/150); sections 7 and 10 were then checked against `c373a89`. Simulation code and results: [reports/learning-architecture-20261226](../reports/learning-architecture-20261226/README.md).

## 1. Recommendation

**Stop judging one trained model on locked-away past dates. Judge the recipe that produces the models, on predictions saved before the outcome is known.** The recipe can then be refitted every week. Every new session adds evidence instead of being locked away, and the wait no longer grows with the history.

Three findings should set expectations:

1. **The delay is real and is about to get worse.** Under today's rule the next qualified model can train on 4 April 2028 and the one after on 12 November 2029. A scheduled research run would fit on **19 March 2027**, and it reserves dates in the same table. If research runs take each slot as it opens, the qualified lane does not get a turn in the next ten years.
2. **Training more often helps little by itself.** With a stable edge, weekly refits beat refits every 15 months by about 0.5 basis points a trade (0.005%). After an abrupt market change the gain is 4 to 9 basis points. The larger problem is how slowly evidence arrives.
3. **No design makes a small edge provable quickly with four stocks.** With an edge of about 0.2 to 0.3% a trade, every method that controls false alarms finds it in fewer than 15% of simulated six-year histories. Testing on more stocks helps far more than any change to the training schedule.

With four stocks, the recommended design keeps false promotions within 5% (0.5% with no edge, 4.7% when results run in streaks) and finds a strong edge 98% of the time. With 45 stocks and streaks it reaches 7% to 8%, so the streak allowance must be strengthened before the record may count for anything (phase 2). It **does not find it sooner** than today's 20% holdout judged by a proper test: the median is about 555 sessions against 315. What it buys is weekly learning, no blocked dates, several recipes at once, and a record that can be read at any time.

### Decisions only you can make

| # | Decision | Recommendation | Why |
|---|---|---|---|
| 1 | Should scheduled research-only runs stop scoring fresh dates? **Needed before 19 March 2027** | Yes | Otherwise each one pushes the April 2028 date back. They must stop *scoring* those dates, not just stop reserving them: scoring without a reservation would quietly spoil the qualified holdout. They can still validate on dates already scored |
| 2 | Build the recipe record (phases 1 to 3), with no power over trades or promotions? | Yes | The evidence can only be collected going forward, so each month of waiting is lost |
| 3 | Later, may a passed recipe record replace the one-use holdout as promotion evidence? | Decide after phase 3 | This changes a promotion rule. All other gates would stay |
| 4 | If the one-use holdout stays, should it be shortened to 126 or 60 sessions? | No | Shorter means earlier (9 July or 5 April 2027) but weaker: with a shared error budget it finds a strong edge 75% or 70% of the time against 90%, and streaks push false promotions to 10% or 19% against 6% |
| 5 | Should the model comparison need statistical proof, not just "better than the baseline"? | Yes | A model with no skill passes the comparison in 11% to 22% of runs, and still in 9% to 15% with the fix described in section 10 |
| 6 | Should prospective evidence cover all 45 active stocks instead of four? | Yes, future sessions only | The biggest gain in detection. It scores no past date again, so it is not a way round the holdout rule |

## 2. What the code does today

Checked in code, not taken from the earlier session's notes:

* **Holdout size.** `stock_training.holdout_boundary` keeps the last 20% of usable dates for a model that may be bound to a paper trial, and the last 50 for a research-only one.
* **Overlap.** `stock_training_jobs._reserve_holdout` refuses any date overlap with any earlier reservation that shares a symbol. Lane, provider and horizon are not considered.
* **The wait compounds.** The new holdout must fit entirely after the last one, so the wait is about a quarter of the history and grows after each run.
* **Research and qualified runs share the table.** A scheduled run is research-only when the paper ledger is not eligible at that moment (`create_learning_cycle`), so one bad reconciliation on an eligible day is enough to use up the slot.
* **The recipe hash exists.** The trainer records a hash of its code, but nothing compares it with what had already been scored when the recipe changed.
* **The comparison gate uses point values.** `_model_comparison_gate` asks whether the model's scores are at least as good as the baseline's. It does not ask whether the difference could be luck.

The forecast walk was rerun with the reservations recorded in the forecast's own test (2024-09-16 to 2026-09-17, and 2026-10-05 to 2026-12-28):

| Rule | First four qualified runs | If research runs take each slot first |
|---|---|---|
| Last 20% (today) | Apr 2028, Nov 2029, Nov 2031, May 2034 | None in ten years |
| Fixed 126 sessions | Jul 2027, Jan 2028, Aug 2028, Feb 2029 | None in ten years |
| Fixed 60 sessions | Apr 2027, Jul 2027, Oct 2027, Jan 2028 | None in ten years |

## 3. Comparison

**How to read it.** Each row is 1,500 simulated markets with four stocks, five years of history and six years of operation. "False promotion" is the share of histories in which the method promotes *anything* although nothing can be predicted. A "strong" edge is 100 basis points a trade for a perfect model and a "weak" one 30; a trade's result varies by about 270. Every holdout, shadow and challenger row uses one shared 5% error budget, so the methods are compared at the same strictness; the prequential and online rows test a single recipe at 5%. Brackets are 95% intervals.

| Approach | New models in 6 years | False promotion, no edge | ...with streaks | ...on real returns | Strong edge found | ...weak edge found | Sessions to find a strong edge (median) |
|---|---|---|---|---|---|---|---|
| Expanding window, last 20% held out (today's rule) | 3 | 3.4% (2.6–4.4) | 6.0% (4.9–7.3) | 2.5% (1.5–4.1) | 89.8% (88.2–91.2) | 8.4% (7.1–9.9) | 315 |
| Rolling three-year window, last 20% held out | 9 | 4.8% (3.8–6.0) | 9.3% (8.0–10.9) | 5.0% (3.5–7.0) | 76.4% (74.2–78.5) | 8.9% (7.6–10.5) | 470 |
| Fixed holdout, 126 sessions | 11 | 4.3% (3.4–5.5) | 9.9% (8.5–11.5) | 3.8% (2.6–5.7) | 74.7% (72.5–76.9) | 8.7% (7.3–10.2) | 525 |
| Fixed holdout, 60 sessions | 23 | 7.4% (6.2–8.8) | 19.3% (17.4–21.4) | 8.7% (6.7–11.2) | 69.5% (67.1–71.7) | 13.4% (11.8–15.2) | 460 |
| Purged walk-forward only | 76 | 54.7% (52.1–57.2) | 90.6% (89.0–92.0) | 60.8% (56.9–64.7) | 100.0% (99.7–100.0) | 87.8% (86.0–89.4) | 0 |
| Prospective shadow of frozen models | 26 | 0.1% (0.0–0.5) | 1.5% (1.0–2.2) | 0.0% (0.0–0.6) | 69.4% (67.0–71.7) | 1.2% (0.8–1.9) | 625 |
| Prequential: one recipe, refitted weekly | 302 | 0.3% (0.1–0.8) | 4.9% (3.9–6.1) | 0.5% (0.2–1.5) | 95.4% (94.2–96.3) | 6.0% (4.9–7.3) | 505 |
| Champion/challenger on recipe records | 302 per recipe | 0.5% (0.2–1.0) | 4.7% (3.8–5.9) | 0.3% (0.1–1.2) | 97.9% (97.0–98.5) | 4.5% (3.5–5.6) | 555 |
| Online learning from finished outcomes | 302 | 0.6% (0.3–1.1) | 9.9% (8.5–11.6) | 0.7% (0.3–1.7) | 94.9% (93.7–95.9) | 4.3% (3.4–5.5) | 515 |

| Approach | How often it learns | Leakage risk | Computing | Complexity |
|---|---|---|---|---|
| Expanding window, 20% holdout | Every 15 to 30 months, slowing | Low if used once | Lowest | Low (built) |
| Rolling window, 20% holdout | About every 8 months | Low if used once | Low | Low |
| Fixed holdout | Every 3 or 6 months | Low if used once; more looks | Low | Low |
| Purged walk-forward only | Any time | **High**: the same history picks and judges | Medium | Low |
| Prospective shadow of frozen models | Monthly or quarterly | Very low | Medium | Medium |
| Prequential recipe | Weekly | Very low | Medium | Medium |
| Champion/challenger | Weekly, per recipe | Very low with firewall and budget | Up to 4 times prequential | Highest |
| Online learning | Weekly or daily | Very low, but errors feed forward | Lowest per update | Medium |

One full production-style fit took 2 seconds and 255 MB for four stocks, and 41 seconds and 331 MB for 45, on this Mac (of which 215 MB is imports). The Replit host will be slower and has to be measured there.

### What the results say

**Training window and evidence are separate choices.** Expanding and rolling windows, and online learning, decide what a model knows. The other approaches decide whether to believe it. The best window depends on the market, so it belongs in the recipe and has to earn its own record:

| Learner | Refit | Stable, strong | Stable, weak | Decaying | Regime change |
|---|---|---|---|---|---|
| Expanding | weekly | 86.6 ± 0.3 | 18.8 ± 0.2 | 28.7 ± 0.1 | 45.8 ± 1.0 |
| Expanding | every 126 sessions | 86.4 ± 0.3 | 18.6 ± 0.2 | 28.7 ± 0.1 | 44.0 ± 1.0 |
| Expanding | every 15 months | 86.1 ± 0.3 | 18.3 ± 0.2 | 28.7 ± 0.1 | 41.9 ± 1.0 |
| Rolling, 3 years | weekly | 80.8 ± 0.3 | 13.6 ± 0.2 | 24.4 ± 0.2 | 63.6 ± 0.5 |
| Rolling, 3 years | every 126 sessions | 80.6 ± 0.3 | 13.5 ± 0.2 | 24.8 ± 0.2 | 59.7 ± 0.5 |
| Rolling, 3 years | every 15 months | 80.6 ± 0.3 | 13.5 ± 0.2 | 25.3 ± 0.2 | 55.2 ± 0.6 |
| Online | weekly | 78.5 ± 0.3 | 12.5 ± 0.2 | 22.4 ± 0.2 | 67.9 ± 0.4 |
| Online | every 126 sessions | 78.1 ± 0.3 | 12.4 ± 0.2 | 23.0 ± 0.2 | 63.7 ± 0.5 |
| Online | every 15 months | 78.1 ± 0.3 | 12.3 ± 0.2 | 23.7 ± 0.2 | 59.0 ± 0.5 |

True edge of the model in use, in basis points a trade, ± 95%.

**Looking more often without a budget manufactures winners.** Same no-edge markets, three ways of judging the holdout:

| Test used on the holdout | 20% (3 looks) | 126 sessions (11 looks) | 60 sessions (23 looks) |
|---|---|---|---|
| Any positive result passes | 87.9% (86.1–89.4) | 100.0% (99.7–100.0) | 100.0% (99.7–100.0) |
| 5% test each time | 14.7% (13.0–16.5) | 46.5% (44.0–49.0) | 75.8% (73.6–77.9) |
| One 5% budget for all looks | 3.4% (2.6–4.4) | 4.3% (3.4–5.5) | 7.4% (6.2–8.8) |

"Any positive result" is a simplified rule, not the app's exact gate. The app's own gate was measured separately by running the production features, trainer and comparison code on 300 unpredictable price histories: **22% passed in a flat market (16% to 29%) and 11% in a rising one (7% to 17%), per run**. The paper trial and the other gates still follow, so this is not the final false-promotion rate.

**Separate lanes.** Giving research its own lane is only safe with a firewall. If the recipe is chosen using research scores from dates that fall inside the qualified holdout, a 5% test passes about 28% of the time:

| Lanes | Pass rate per run, no edge | with streaks | real returns |
|---|---|---|---|
| Recipe chosen on dates inside the qualified holdout | 28.1% | 39.7% | 24.2% |
| Recipe chosen only on earlier dates | 5.6% | 9.9% | 5.4% |

**Firewall and budget on recipe records.** The shared budget does most of the work. The firewall adds a smaller, consistent reduction, and costs nothing:

| Recipe records | no edge | with streaks |
|---|---|---|
| Firewall and shared budget | 0.5% (0.2–1.0) | 4.7% (3.8–5.9) |
| Shared budget only | 0.7% (0.4–1.2) | 6.3% (5.1–7.6) |
| Firewall only | 3.1% (2.3–4.1) | 13.7% (12.1–15.6) |
| Neither | 4.8% (3.8–6.0) | 20.3% (18.4–22.4) |
| Firewall and budget, one-sided test | 0.8% (0.5–1.4) | 7.7% (6.4–9.1) |

**Changing markets.** "Later worthless" means at least one promoted model had no true edge over its next 125 sessions:

| Method | Decaying: promoted / later worthless | Edge in use (bps) | Regime change: promoted / later worthless | Edge in use (bps) |
|---|---|---|---|---|
| Expanding window, last 20% held out (today's rule) | 44% / 0% | 6.0 ± 0.4 | 71% / 11% | 10.8 ± 0.9 |
| Rolling three-year window, last 20% held out | 38% / 0% | 6.6 ± 0.5 | 66% / 5% | 13.5 ± 1.0 |
| Fixed holdout, 126 sessions | 36% / 0% | 6.7 ± 0.5 | 64% / 3% | 13.6 ± 1.0 |
| Fixed holdout, 60 sessions | 37% / 0% | 7.3 ± 0.5 | 62% / 3% | 14.2 ± 1.0 |
| Purged walk-forward only | 100% / 51% | 25.3 ± 0.2 | 100% / 80% | 60.5 ± 0.6 |
| Prospective shadow of frozen models | 17% / 0% | 2.4 ± 0.3 | 49% / 6% | 8.7 ± 0.8 |
| Prequential: one recipe, refitted weekly | 36% / 0% | 3.7 ± 0.3 | 75% / 3% | 23.2 ± 1.1 |
| Champion/challenger on recipe records | 29% / 0% | 2.8 ± 0.3 | 80% / 3% | 23.0 ± 1.0 |
| Online learning from finished outcomes | 33% / 0% | 2.9 ± 0.3 | 87% / 2% | 34.0 ± 1.0 |

Unevaluated models score well here only because these markets contain an edge. Walk-forward alone also promotes something in 55% of markets that contain none.

**More stocks help most.** Chance of finding the edge within six years, and false promotions in the last two rows:

| Setting | Today's holdout, budgeted | Fixed 126, budgeted | Recipe record |
|---|---|---|---|
| 4 stocks, 30 bps per-stock skill, synthetic | 8.4% (7.1–9.9) | 8.7% (7.3–10.2) | 6.0% (4.9–7.3) |
| 45 stocks, same skill, synthetic | 99.2% (98.0–99.7) | 95.6% (93.4–97.1) | 99.8% (98.9–100.0) |
| 4 stocks, same skill, real returns | 6.5% (4.8–8.8) | 7.5% (5.7–9.9) | 3.2% (2.0–4.9) |
| 45 stocks, same skill, real returns | 68.3% (62.9–73.3) | 53.3% (47.7–58.9) | 76.7% (71.6–81.1) |
| 45 stocks, a third of the skill, synthetic | 20.8% (17.5–24.6) | 17.0% (14.0–20.5) | 17.6% (14.5–21.2) |
| 45 stocks, a third of the skill, real returns | 11.0% (7.9–15.0) | 11.3% (8.2–15.4) | 5.7% (3.6–8.9) |
| 45 stocks, no edge, streaks, synthetic | 7.2% (5.2–9.8) | 13.6% (10.9–16.9) | 8.0% (5.9–10.7) |
| 45 stocks, no edge, real returns | 9.7% (6.8–13.5) | 9.0% (6.3–12.8) | 2.3% (1.1–4.7) |

Real stocks move together more than simulated ones, so the gain on real returns is smaller. The app's best measured ranking signal so far (`pooled-ranker-20261107`, information coefficient 0.015) is weaker than even the "third of the skill" row, which corresponds to about 0.04. Expect "undecided" to be the usual answer.

### Limits of this evidence

* The simulated learner is a fast linear ranker, not the app's classifier. It compares evaluation methods, not models. Only the gate figure uses the production trainer.
* **The app's allowance for streaks is incomplete.** When results drift slowly, false promotions reach 8% with 45 stocks (6% to 11%) and 9.9% for online learning, against a 5% target. Phase 2 must fix or tighten this before the record may count for anything.
* A one-sided version of the test finds more, but its false promotions with streaks rise to 7.7% (four stocks, challengers). It is not recommended.
* **Champion/challenger replacements almost never happen**: 0.01 a history or fewer. Two similar recipes differ too little to prove. Its value here is running several recipes safely, not frequent swaps.
* The real-return runs use 200 heavily traded stocks from March 2016 to 13 September 2024, before the first reserved date, without AAPL, MSFT, QQQ or SPY. Features were shifted in time against returns to remove any real link. The stocks survived the whole period and the histories overlap, so the intervals are somewhat too narrow. **None of this is evidence of a trading edge.**
* The prospective simulation assumes no missed sessions or restated prices.

## 4. Why this design

* **Not walk-forward alone**: it promotes something in more than half of the markets with no edge. It stays as the development tool.
* **Not a shorter holdout**: more looks, each weaker, and still a queue for dates.
* **Not frozen shadow models**: each model restarts from zero and takes its own share of the error budget, so the method finds a strong edge 69% of the time against 95% for a recipe that keeps its record.
* **Not online learning as the default**: it adapts best after a market change (68 basis points against 46) but is worse in stable markets. It should be registered as one recipe and compete.
* **Prequential records with challengers**: the fewest false promotions among the methods that also find a strong edge reliably.

## 5. Target architecture

### The idea in one paragraph

Today independence comes from *locking away the past*: a run hides the last part of history, scores it once, and nobody may touch those dates again. That is why the wait grows. The replacement gets independence from *time order*: a recipe is registered, each week it is refitted on everything that has finished, and each evening it writes down its predictions before the outcome exists. A prediction saved before the event cannot have been fitted to the event. Many recipes can predict the same day, as many students can sit the same exam, provided the papers are handed in before the answers exist and the pass mark rises with the number of students.

**The unit of evidence is the recipe, not the fitted model.** A recipe is the complete, frozen set of instructions: features, label, universe, training window, learner, settings, refit schedule, code hash and how it will be judged. Refitting on new data is part of the recipe, so it does not reset the evidence. Changing anything else makes a new recipe with an empty record.

### Two lanes

| | Development lane | Qualified lane |
|---|---|---|
| Purpose | Try ideas quickly | Produce evidence that may count for promotion |
| Data | Any finished, already-scored history, with purged walk-forward validation | Only sessions after the recipe was registered |
| How often | Any night, within a compute budget | Refit weekly, predict every session, read the verdict weekly |
| Reserves dates? | No | No. Dates are used by being predicted, not by being locked |
| Limit | Compute minutes | Four active recipes; at most one new registration every six months; one shared error budget |
| Authority | None | None until the owner adopts phase 4 |

### The firewall

A recipe's evidence starts at the first session **after its registration is committed**. Whatever a person or program learned from scored days before that moment is allowed to shape the recipe, because none of those days counts for it. Three rules make this hold:

1. `evidence_starts_on` is set by the database at registration to the next session. No caller can pass it.
2. A forecast is accepted only if its server timestamp is before the next session's open, and the row cannot be changed or deleted. A late forecast is recorded as missed, never filled in afterwards.
3. The recipe hash covers the trainer, dataset and feature code (the hash the trainer already records). If the code changes, the recipe stops collecting and a new one has to be registered.

While the older one-use holdouts still exist, the same rule applies to them: a qualified holdout must start after the latest scored date, *in either lane*, that existed when its recipe was fixed. Separate lanes without that rule are not safe (section 3, "Separate lanes").

### The verdict

* **Measure:** for each five-session block, the return of the recipe's picks minus the mean of the whole universe over the same block. Blocks do not overlap and sit on one fixed calendar, so nobody can choose a favourable start.
* **Test:** the app's own `sequential_verdict`, with its allowance for streaks. It is built to be read as often as you like. Its allowance for streaks needs strengthening first (section 3, "Limits").
* **Error budget:** the *j*-th registered recipe must reach an evidence ratio of `1 / (0.05 / (j (j + 1)))`: 40 for the first, 120 for the second, 240 for the third. The levels add up to 5% however many recipes are ever registered. `verdict_stats.elond_gamma` already implements the sequence. Closing a recipe does not refund its share.
* **Coverage:** at least 90% of expected forecasts must be present. Missed sessions are shown and never dropped quietly.
* **Champion and challenger:** once a recipe is serving, a challenger must beat *it*, on the same days, by the same test. Comparing two models' scores from different periods, as today's incumbent gate does, is not a valid comparison.
* **Early stop:** a recipe that reaches `loses_value`, or that `experiment_admission` estimates cannot reach a verdict within its two-year limit, closes and frees its slot.

### What happens at a pass (phase 4 only, needs the owner's decision)

The recipe's newest fit is frozen and sent through the **existing** binding, paper trial, readiness and promotion gates. The recipe's prospective record would stand in for the retrospective one-use holdout. Every other gate stays. Later weekly refits of the same recipe do not replace the bound model by themselves; each needs its own binding.

The earliest possible verdict is about 150 sessions after the first forecast, because the test needs 30 effective blocks.

### Weekly flow

```
nightly   finished bars ──► development lane: walk-forward on scored history ──► ranked ideas (no authority)
                                                                                   │ owner, or a six-monthly slot
                                                                                   ▼
six-monthly                                                            register recipe (hash, level, start date)
weekly    finished labels ──► refit each active recipe ──► stored fit
nightly   today's bar ──► forecast every symbol ──► append-only forecast, before the next open
nightly   labels finished ──► append outcome ──► weekly look: verdict against this recipe's level
                                                                                   │ pass (phase 4)
                                                                                   ▼
                                                    existing binding ► paper trial ► readiness ► promotion gates
```

## 6. What happens to existing reservations

* **Nothing is deleted, shortened or released.** `stock_holdout_reservations` is protected by an immutability trigger, and both rows stay valid evidence of what was looked at.
* **Both keep blocking** any one-use holdout that shares a symbol, exactly as today, for as long as that route exists.
* **Their dates can still be used for training** once the holdout has ended, as they are today. They never count as evidence for a recipe, because every recipe's evidence starts later.
* **The new lane neither reads nor adds reservations**, so neither lane can block the other.
* **The old lane stays valid only while its own recipe stays unchanged.** The new lane scores days that the April 2028 holdout (starting 28 December 2026) will also cover. That is harmless for a recipe fixed before then. If the old trainer is changed after that, its holdout has to start after the latest day the new lane has scored. In practice, a change to the old trainer means moving it to the new lane.
* **A cancelled or failed run keeps its reservation today** even if the holdout was never scored: the reservation is written at admission and nothing removes it. That is safe but wasteful. The new lane has no equivalent.

## 7. Database changes and migration

Five new tables and one new nullable column. Nothing existing is altered, renamed or backfilled. The names are proposals.

**Why not reuse the research shadow book's tables?** It landed in `0071_research_shadow_book` while this was being written, and already freezes daily picks for 100 stocks before the next open. Its tables do not fit this record: they hold one row per stock and session, not one per recipe; outcomes are written back onto the prediction row; and no trigger blocks later edits. The new lane should reuse its other parts: the after-close run, the memory guard, and the daily prices, if the recipe's stocks are on its list.

One caution: the shadow book also shows results for AAPL and MSFT on new dates. If those results shape a recipe, its evidence must start later, which the registration rule in section 5 already ensures.

| Table | Key columns | Rules |
|---|---|---|
| `stock_model_recipes` | `recipe_sha256` PK, `ordinal` unique, `spec` JSON, `code_sha256`, `lane`, `alpha_level`, `registered_at` (server default), `evidence_starts_on`, `informed_through`, `registered_by` | Insert-only. `informed_through` = latest scored date visible at registration. CHECK `evidence_starts_on > informed_through` |
| `stock_recipe_fits` | `id` PK, `recipe_sha256` FK, `trained_through`, `last_label_end`, `artifact_sha256`, `snapshot_id` FK, `created_at`; unique (`recipe_sha256`, `trained_through`) | Insert-only. Files go through `artifact_store`, so a publish cannot lose them |
| `stock_recipe_forecasts` | `id` PK, `recipe_sha256` FK, `fit_id` FK, `decision_date`, `symbol`, `probability`, `entry_session_open`, `input_sha256`, `issued_at` (server default); unique (`recipe_sha256`, `decision_date`, `symbol`) | Insert-only. CHECK `issued_at < entry_session_open` |
| `stock_recipe_outcomes` | `forecast_id` PK/FK, `net_return`, `label_end`, `price_sha256`, `observed_at` | Insert-only, separate from the forecast so scoring never touches it |
| `stock_recipe_looks` | `id` PK, `recipe_sha256` FK, `through`, `block_count`, `effective_count`, `evidence_ratio`, `required_ratio`, `coverage`, `verdict`, `against_recipe` | Insert-only; one row per weekly reading |
| `stock_holdout_reservations.lane` (new column) | nullable text | `NULL` means "written before lanes existed" and blocks **both** lanes. Rows cannot be updated, so there is no backfill |

Size: 45 stocks × 252 sessions × 4 recipes is about 45,000 forecast rows a year, a few tens of megabytes with indexes.

**Migrations** (current head is `0071_research_shadow_book`; renumber if another branch lands first):

1. `0072_recipe_evidence`: the five tables, their unique *indexes* (declared as `Index(unique=True)` so the startup schema check matches) and insert-only triggers for PostgreSQL and SQLite, following `0010`. Foreign keys to shared tables only where those tables exist.
2. `0073_holdout_lane`: the nullable column. Ship it only if the owner keeps the one-use holdout route and separates its lanes.

**Rollback.** The first step is always a settings flag, `recipe_evidence_enabled` (default off): turning it off stops writes and leaves the data readable. The old code ignores the new tables, so the previous release runs unchanged on the new schema. `downgrade()` drops the tables only when they are empty and otherwise refuses, because dropping them would destroy evidence that cannot be recreated. Apply through the usual development migration and publish flow, never at start-up.

## 8. Phases

Each phase is a separate pull request and is useful on its own. Nothing before phase 4 can affect a trade or a promotion.

| Phase | What ships | Done when | Rule change? |
|---|---|---|---|
| 0. Protect the lane | Scheduled research-only runs neither reserve nor score fresh dates: they validate on already-scored history, or do not run. **Before 19 March 2027**, when the next research run would fit | A test shows a research run leaves the qualified forecast date unchanged and scores no date after the latest reservation | Yes, tightening only: decision 1 |
| 1. Record | Migration 0072, recipe registration, nightly forecasts, outcomes. One recipe: today's trainer, unchanged | 20 sessions in a row with at least 90% coverage and no late forecast accepted | No |
| 2. Read | Weekly looks, error budget, read-only panel beside the training forecast | Looks match an offline recalculation exactly, and the slow-drift simulation stays within 5% | No |
| 3. Develop | Up to four recipes, six-monthly registration, paired champion/challenger looks, compute budget | Two quarters without a memory or coverage breach | No |
| 4. Qualify | A passed recipe may stand in for the one-use holdout; the comparison gate uses the paired test | Owner's written decision, plus phases 1 to 3 finished | **Yes: decisions 3 and 5** |

**Running cost.** Refits run on the learning queue outside market hours, one recipe at a time, so peak memory is one fit, not four. The host peaked at 7.3 GB of about 8 GB, so phase 1 must measure its own peak on the host before phase 3 adds recipes.

## 9. Test plan

* **Firewall:** the caller cannot set `evidence_starts_on`; a forecast stamped after the open is refused; updates and deletes fail on PostgreSQL and SQLite; a changed code hash stops collection.
* **No peeking:** changing every price after a refit date leaves that fit byte-identical (the simulator already has this check); every training label ends before the forecast it informs.
* **Error rate:** a seeded no-edge run through the *real* service code must stay within the 5% budget, **including the slow-drift case that reaches 8% today**. Keep a short version in CI and the full version in `reports/learning-architecture-20261226/`.
* **Verdict parity:** weekly looks equal `sequential_verdict` on the same list; levels sum to at most 5% for any number of recipes.
* **Missing data:** a missed session lowers coverage and is never backfilled; a late price leaves the outcome open; a split or restated price is flagged.
* **Lane isolation:** no code path in the new lane writes `stock_holdout_reservations`; the existing holdout tests pass unchanged.
* **No authority:** through phase 3, nothing that binds, promotes or places orders imports the recipe tables (an import test, like the existing boundary tests).
* **Migration:** upgrade from `0071` with real-shaped data, `alembic check` clean, previous release starts on the new schema, downgrade refuses when rows exist.
* **Concurrency (PostgreSQL):** two workers forecasting the same session leave one row; two registrations get different ordinals.

## 10. Problems found on the way

This document changes no code. Problems 1 to 3 are addressed in a separate pull request, [vdewatha/Frozen_stock#150](https://github.com/vdewatha/Frozen_stock/pull/150). They are described here as they were when the simulations ran. Problem 4 is open.

1. **The drawdown comparison is reversed.** `_strategy_metrics` stores drawdown as a negative number, and `_model_comparison_gate` passes the model when its value is *lower*, which means a deeper loss. In 57% to 60% of the production-code runs the model had a deeper drawdown than the baseline and passed; in 13% to 39% it had a shallower one and was rejected.
2. **The calibration comparison cannot fail in practice.** It scores the calibrator on the same rows it was fitted to. It passed in all 300 no-skill runs.
3. **The incumbent comparison uses different periods.** It compares two models' holdout scores from different dates, so a calmer market can decide the winner.
4. **An unscored reservation is kept for good** when a run is cancelled or fails before scoring (section 6).

Items 1 to 3 change promotion rules, so they need your approval.

**With that fix**, the same 300 no-skill runs pass in 15% of flat markets (10% to 22%) and 9% of rising ones (6% to 15%), instead of 22% and 11%. Three things stay open:

* A better score than the current model's now counts only on the same dates, so replacing an existing model waits for a same-dates comparison. The paired test in phase 4 would supply it.
* The simple baseline often never trades (81% of flat markets, 37% of rising ones). Its drawdown is then zero, so any model with a losing trade fails.
* In flat markets most of the remaining passes were models that never traded. A minimum number of trades would close that gap.
