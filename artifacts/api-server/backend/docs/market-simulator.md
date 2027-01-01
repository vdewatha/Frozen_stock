# Market simulator

The simulator replays past market days through the app's real paper-trading code. It moves a simulated clock from one
decision time to the next, shows the code only what was known at that moment, and lets it place orders with a pretend
broker. It answers "what would this code have decided, and why?"

**Every result is exploratory.** The price history has already been searched with 3,104 rule trials, so a profitable
replay is a demonstration of the tool, not evidence of an edge. It never counts as holdout, forward or promotion
evidence.

## Run it

From `artifacts/api-server/backend`:

```bash
PYTHONPATH=. python scripts/run_market_simulator.py run --start 2024-08-01 --end 2024-08-16 --out /tmp/simulation
```

That takes under a minute. A full year takes about 15 minutes per branch.

| Command | What it does |
|---|---|
| `run` | One replay. `--branch` picks a named alternative; `--dataset recent` uses 2026 prices |
| `fork --at <time> --decline KO` | Saves the state just before one decision, then replays from there without that entry |
| `fork --at <time> --branch <name>` | The same, switching to a named alternative from that moment |
| `experiment --name branches` | Three separate years, 2021 to 2024, under each alternative |
| `experiment --name paper-comparison --recorded <folder>` | Replays 11 November to 24 December 2026 and compares it with what paper recorded |

All of them take `--seed`, `--workers` and `--out`. The price files are read from `~/.paper-training` and never changed.
Nothing is downloaded.

Each output folder holds `manifest.json` (configuration, seed, dataset id, code commit, output hash, limits and summary)
and the decisions, orders and fills as CSV. Two runs with the same configuration, dataset id and code give the same
`output_sha256`.

## What it can and cannot tell you

It **can** tell you:

- which gate stops which signal, and what a change to a rule would have altered;
- whether cash, positions and orders stay correct when orders are late, rejected or partly filled;
- how two versions of a decision differ when everything else, including luck, is the same;
- how closely the code as it is now reproduces what the paper account recorded.

It **cannot** tell you:

- that a rule makes money. The history is used up, and the stock list was chosen with hindsight;
- what an order would really have paid. Spreads, slippage and fill chances are assumptions;
- how the app behaves when a server, database or job fails. Outages can only be scripted in;
- what an older version of the code did, unless you check out that version. It runs the code it sits beside.

## What runs for real

The simulator calls these live functions and changes none of them:

| Live function | Role |
|---|---|
| `seed.seed_defaults` | Creates the strategy line-up |
| `stock_paper_ledger.initialize_stock_paper_account` | Opens the account |
| `stock_paper_ledger.reconcile_stock_paper_account` | Before every decision and after every close |
| `stock_paper_autotrader.run_stock_paper_signal_cycle` | The whole decision cycle |

Everything below the cycle is therefore also live: `stock_paper_signal_batch` and the classes in `strategies/`, the
trusted-data checks, `_entry_refusal` with `entry_protections`, `market_gate` and `market_events`, the learning budget,
sizing, stops and rule exits, `reserve_stock_paper_order` and `dispatch_reserved_order`.

## What is replaced

| Edge | Replacement |
|---|---|
| Clock | `clock.py`. Every loaded app module reads simulated time. Sessions and half days come from the live `exchange_sessions` |
| Price data | `asof.py` and `feed.py`. Only prices already published are written to a throwaway database |
| Broker | `broker.py`. An in-memory broker with the interface the ledger expects |
| Launch checks | `evidence.py`. They pass, except in outage windows given to the run |

The live cycle needs no new seam. The simulator replaces module attributes for the length of a run and puts them back.

**Looking ahead.** Every price read names a time. A read later than the clock, or of a value not yet published, raises
`LookAheadError`. A daily bar is published 15 minutes after the close. Inside a five-minute bar only its opening price
is known. The tests also corrupt all later data and check that earlier decisions stay the same.

**Isolation.** During a run, network connections, real broker clients and the app's own database all raise an error.
Every secret setting is blank and `.env` is never read. The run refuses to start if live trading is allowed.

**Protected data.** Returns can only be computed for windows ending by 31 October 2024. Later windows need
`--decisions-only`, which leaves prices, profit and how a trade ended out of the output.

## Gates that are approximate or missing

| Gate | In the simulator |
|---|---|
| Launch checks (alerts, backups, audit chain, broker qualification) | **Not replayed.** Pass, or fail in a scripted window |
| Earnings blackout | **Not replayed.** There is no record of which dates were known on a past day, so the gate passes |
| Exploration lane, news names and target-weight book | **Not replayed.** Their inputs were not kept |
| Meta-label model | **Not replayed.** No trained model is loaded |
| Minute-feed checks | Live code, but the simulated feed has no gaps and is never late |
| Fed, inflation and jobs dates | Live code with dates kept in the repository. Inflation and jobs dates end in November 2026 |
| VIX and SPY gates | Live code with published closes only |
| Price inside a day | Five-minute bars from 28 October 2026. Before that the price stays at the day's open until the close |
| Decision times | Nine a day (four in long runs). Paper decides every minute |

## Execution assumptions

All are fields of `ExecutionAssumptions` and are written to the manifest.

| Assumption | Value | Basis |
|---|---|---|
| Half spread | 1.5 basis points | Assumed |
| Slippage when crossing the spread | 1 basis point | Assumed |
| Fee per fill | 1 basis point | The replay cost model's fee |
| Normal delay | 2 seconds | Assumed |
| Long delay | 2% of orders, 180 seconds | Assumed |
| Rejected | 2% of orders | Assumed, and lower than paper: 6 of its latest 62 limit buys were rejected |
| Partial first fill | 3% of orders | Assumed |
| Largest share of volume | 1% | Assumed |
| Resting limit order fills | 91% when only daily bars exist | 51 of the latest 56 accepted limit buys on paper |

- An entry is a limit order at the last price, as on paper. With five-minute bars it fills only after the price trades
  through the limit.
- A stop fills at the stop or the bar's open, whichever is worse, less costs. If one bar touches both the stop and the
  target, the stop is taken. In the bar of the entry itself only the stop counts.
- Luck is tied to the seed and the order's own id. Two branches give the same order the same luck.

## Alternative branches

| Branch | One difference from the live code |
|---|---|
| `as_live` | None |
| `exits_wait_for_launch_checks` | A failed launch check refuses sells too, as before 26 December 2026 (audit finding 2). A refused sell still stays due, which is newer |
| `ties_by_ticker` | Ties go to the first ticker in the alphabet, as before 26 December 2026 (audit finding 6) |
| `double_costs` | Spread, slippage and fee doubled |
| `no_friction` | No costs, delays, rejections or partial fills. Not achievable; a reference point |
| `decline_entry(...)` | One chosen entry is refused |

`as_live` always replays the code as it is, faults included. Anything else is a named branch. The first version of the
simulator had the two fixes above as branches named `exits_skip_launch_checks` and `shuffled_ties`. Then
vdewatha/Frozen_stock#151 made them live, so the old behaviour became the branch.

## Limits from missing data

- Prices are a later download. Dividends are removed as of each day, but splits are applied to the whole history and
  vendor corrections cannot be undone.
- There are no delisting returns, so the simulator holds only names that kept trading.
- There are no historical quotes or spreads, and only two months of five-minute bars. JPM, NVDA, ORCL, TSLA and WMT have
  none.
- The stock list and strategy line-up are today's. Production also has the rule `rule_131a87e5c1`, which the seeded
  line-up lacks.

## Crash, outage and bad-data scenarios

`scripts/run_crisis_scenarios.py` asks a different question: does the bot stay safe when the market or its suppliers
fail? The prices are invented from a seed. It says nothing about profit and must not be used to choose or tune a rule.

```bash
PYTHONPATH=. python scripts/run_crisis_scenarios.py run --seeds 1 --out /tmp/crisis.json
PYTHONPATH=. python scripts/run_crisis_scenarios.py run --only outage_in_crash --out /tmp/one.json
PYTHONPATH=. python scripts/run_crisis_scenarios.py breaks --out /tmp/breaks.json
```

- **Scenarios and pass marks** are in `app/services/market_simulator/crisis_rules.json`. Its hash is pinned in
  `crisis.py`, so a changed list refuses to run until the pin is changed too.
- **More of the app runs than in a replay.** Every step also runs missing-stop repair, monitoring, the watchdog,
  automatic resume and automatic revalidation, in that order, every five minutes around the shock.
- **The broker misbehaves as scripted** (`crisis_broker.py`): unreachable, lost replies, part fills, late activity, a
  failed event stream, dropped stops, a wrong price for a holding. It never rejects an order at random.
- **Where the app could lean on a kind answer, the broker is as strict as Alpaca.** Its order list does not say which
  stop belongs to which order (the app asks with `nested=false`), and it refuses an order while an opposite one for the
  same symbol is open. In `slow_cancellations` a cancelled order can still fill for six minutes.
- **`breaks`** switches off one protection at a time. Every pass mark must catch its break, or the command fails.
- **"Met trouble"** in the table counts the runs in which the scripted fault touched something. A run that met nothing
  is not a pass.

Also replaced here: the worker heartbeat check, the memory check and the paper venue approval.

## What was reused, wrapped or left alone

| Module | Decision | Why |
|---|---|---|
| `stock_paper_autotrader`, `stock_paper_ledger`, `strategies/`, `entry_protections`, `market_gate` | **Reused** | They are the path under test |
| `exchange_sessions` | **Reused** | One NYSE calendar for the app and the simulator |
| `exploration_budget`, `stock_learning_cycle` | **Wrapped** | Only for named branches and scripted outages |
| `market_events`, `vix_gate`, `market_hedge` | **Wrapped** | Live logic, fed with past dates and closes |
| `gate_replay`, `book_replay` | Left alone | Fast replays with rewritten strategies. Better for testing one gate over many years; they skip the ledger, orders and most gates |
| `meta_label_primary`, `triple_barrier` | Left alone | They label trades for model training. The rule "stop first, gaps at the open" is the same here |
| `backtester`, `research_simulator`, `execution_stress` | Left alone | One strategy or one crypto balance, filled at the next open, with no paper ledger |
| `memory_replay` | Left alone | Scores stored decision notes; it does not replay a market |
| `paper_cost_calibration` | Left alone | Needs fills from the app's database, which the simulator may not open. Its result can be passed in as assumptions |
| `point_in_time_universe` | Left alone | The live path trades a fixed list. A replay of past index members would need prices for names that left |
| `research_data` | Left alone | The dataset id follows the same idea (a hash of the content), and the snapshot id is recorded in the manifest |

## Example reports

- `reports/market-simulator-paper-comparison-20261226.md`: how well it reproduces recorded paper decisions
- `reports/market-simulator-branches-20261226.md`: three years under four alternatives
- `reports/market-simulator-fork-20261226.md`: one entry declined, and what followed
- `reports/crisis-scenarios-20261230.md`: crashes, outages and bad data

Tests: `PYTHONPATH=. python -m pytest tests/test_market_simulator.py tests/test_crisis_scenarios.py`.
