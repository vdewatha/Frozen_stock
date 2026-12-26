# Performance and reliability audit, 26 December 2026

Paper trading only. No trading rule, risk limit, holdout or promotion rule was changed.

## In short

**The app was slow because it asked the database too many small questions.** Each question takes about
0.09 s to travel to the hosted database and back, whatever its size. Jobs that ask once per symbol, or once
per row, spend nearly all their time waiting. Most fixes here ask once for everything.

| What | Before | After |
|---|---|---|
| Minute import during the session, 50 symbols | 23.2–24.2 s | 9.1–10.1 s |
| Minute decision cycle, 48 symbols | 62.9–68.6 s | 22.1–26.6 s |
| Minute decision cycle, 300 symbols | 80.0 s | 29.2–30.0 s |
| Publishing the learning batch | 72.5 s for 102 jobs | 1.9 s for 425 jobs |
| Paper scorecard, 60 days | 30.7–32.3 s | 3.8–5.5 s |
| Weekly forward-experiment review, memory for one strategy over 22 days | 2,859 MB | 45 MB |
| First dashboard download (compressed) | 350 KB | 261 KB |

The decision cycle matters most: it is scheduled every minute and took longer than a minute. It made the
same decisions before and after.

**What limits the app next is storage, not speed.** At today's 48 symbols the database grows by about
60 GB a year, two thirds of it one table that records every signal, including "hold". Replit
caps a production database at 100 GiB. Starting from empty, that is reached in about 21 months at 48 symbols,
11 months at 100, 4 months at 300 and 2 months at 500. **Decided on 26 December 2026: every signal is
kept, "hold" included.** Nothing is deleted.

**One thing is unexplained.** Twice on 26 December (06:10 and 14:02 UTC) production used about 3 GB more
than its listed processes held. I could not find the cause. This change records more at each peak so the next one
can be explained.

## How this was measured

- **Where:** a local PostgreSQL 16 and Redis on a Mac, never production. A small proxy adds 90 ms to every
  round trip, which matches production: the old import took 23.5 s here and 24.7 s there.
- **What was compared:** the same workload on the old and new code, with a fingerprint of the results.
  "Same result" below means the fingerprints matched or a field-by-field comparison found no difference.
- **Spread:** ranges are the lowest and highest of repeated runs. Other work was running on the Mac, so
  treat differences under about 20% as noise.
- **Production was only read:** its public status pages, and logs already downloaded.
- **The Mac is faster than the server.** Its processor is roughly 3.5–4 times faster, an estimate. Waiting
  time carries over to production; processor time has to be multiplied.

## What was fixed

### Importing market data

- **Refreshing known bars** compared every bar with every other. The cost grew with the square of the number
  of bars. It now uses their row numbers.
- **The readiness check after the import** read the feed state once per symbol. It now reads it once.
- **From about 300 symbols, every catch-up import failed and was done again symbol by symbol.** Quiet
  minutes were stored in one statement, and PostgreSQL accepts at most 65,535 values in one. They are now
  stored in chunks. Without network delay a 300-symbol catch-up went from 30.9 s to 18.0 s (one run each). The
  fallback meant no data was lost, only time.

| Workload | Before | After | Same result |
|---|---|---|---|
| Session import, 50 symbols | 23.2–24.2 s | 9.1–10.1 s | yes |
| IEX collection, 4 symbols | 3.2–3.3 s | 1.2 s | yes |
| Online learner step | 4.0–4.2 s, 9 MB read | 1.1 s, 0.24 MB read | yes |

### Deciding every minute

Signal inputs were loaded per symbol. They are now read together: 988 round trips became 203. The new
session-gap rule in `main` is carried over and tested both ways.

### Learning and research

| Workload | Before | After | Same result |
|---|---|---|---|
| Publish a batch | 72.5 s for 102 | 1.9 s for 425 | each published once |
| One learning job, RSI | 5.7–6.5 s | 4.1–4.4 s | yes |
| One learning job, ensemble | 3.2 s | 2.7–2.8 s | yes |
| Store features, per symbol | 5.4–6.5 s | 1.9–3.4 s | yes |
| Repeat of the same model backtest | 14.1 s | 0.03–0.04 s (first run 14.4 s) | yes |

- Model fits are reused from Redis for 36 hours. If Redis is unavailable they are computed as before. Paper
  decisions never use this store.
- Two housekeeping jobs took 2.7 hours a day of the single research process without finding anything to do.
  They now run on the fast lane, so research jobs wait less.

### Reports and status pages

| Read | Before | After | Same result |
|---|---|---|---|
| Paper scorecard, 60 days | 30.7–32.3 s, 309 statements | 3.8–5.5 s, 24 statements | yes, except its own timestamps |
| IEX research status | 5.1–5.5 s, 17.9 MB | 2.3–2.4 s, 9.0 MB | yes |
| Weekly review, one strategy, 7 days | 8.7 s, 942 MB | 3.9 s, 35 MB | yes |
| Weekly review, one strategy, 22 days | 19.5 s, 2,859 MB | 3.6 s, 45 MB | yes |

The weekly review loaded every signal of a strategy to find a few buy decisions. Its memory grew every
week, so on the 8.3 GB server it would eventually have been stopped for using too much. Those four review runs had no
network delay.

### Missing indexes (migration `0072_growth_read_indexes`)

Measured with a year of audit rows (1.5 million) and experiments (625,000), and a month of signals (2.1
million).

| Read | Without | With |
|---|---|---|
| Newest audit event of a kind | 0.8–1.2 s | under 5 ms |
| Latest experiment of a strategy | 0.3–0.4 s | under 1 ms |
| Buy decisions of one strategy, 7 days | 1.2–1.4 s | 0.4 s |

Saving a cycle's 3,400 signals took 40–62 ms before and 43–78 ms after, which is within the spread. The migration
took 34 s on that copy. It runs before the workers start, so **the first publish may take up to a minute longer.**

### Dashboard

- The dashboard was one file of 1,312 KB. It is now 897 KB, and 40 panels load when their section is opened.
- The overview, kill switch, risk limits and recovery stay in the main file, so they never need a second download.
- If a publish replaced a file that an open page still needs, the page offers a reload.
- Ten panels kept polling in hidden tabs. They now pause and refresh when the tab is shown.

### Lost connections

If the network path to the database went silent, a worker waited until the operating system gave up, about
two hours by default. It now gets an error in about a minute and the job can be retried. In the test the new
setting failed after 61 s; the old one was still waiting when the network was restored at 123 s. A 100 s
query on a healthy connection still finished.

## Recovery tests

All of these ran on this Mac with fake brokers and feeds.

| Test | Result |
|---|---|
| Research process killed mid-job (`SIGKILL`) | Replaced in 0.4 s; next job started after 2.7 s; the lost job was recorded |
| Database stopped for about 16 s | Jobs failed quickly; the first success came within about 1 s of its return; same worker process |
| Redis killed for 5 s and returned empty | Same worker process reconnected within about 2 s; all jobs sent afterwards ran |
| Network to the database silent | Error after 61 s instead of more than 123 s |
| Six research jobs over the app's own memory cap (Linux) | Each was stopped at about 1.4 GB; no other worker restarted; all their jobs finished |
| Container short of memory, so Linux killed the jobs | All six research jobs were lost; no other worker restarted; all their jobs finished, though 4 of 15 imports were skipped |

Jobs queued in Redis when it dies are lost, because Redis is deliberately not saved to disk. The scheduler sends the regular ones
again at their next time.

## Capacity: 100, 300 and 500 symbols

New code, 90 ms per round trip, synthetic symbols. "Session import" and "decision cycle" are each scheduled
every minute.

| Symbols | Session import | Catch-up import after a gap | Decision cycle, old code | Decision cycle, new code | Cycle estimated on the server | Import memory, peak |
|---|---|---|---|---|---|---|
| 100 | 9.4–10.0 s | 25.6 s | 53.1–54.6 s | 23.3–24.1 s | about 30 s | 211 MB |
| 300 | 10.8–11.0 s | 26.5 s | 80.0 s | 29.2–30.0 s | about 42 s | 244 MB |
| 500 | 11.5–11.7 s | 27.2 s | not run | 33.4–33.8 s | about 52 s | 305 MB |

The decisions were the same on the old and new code at 100 and at 300 symbols. Each cycle is the first after a restart
and includes one order, so later cycles should be quicker. The old code was slower at 48 symbols (62.9–68.6 s) than at 100 in repeated runs. I did not find
out why. The server column adds the slower processor and is an estimate.

**What this means:**

- **100 symbols:** fits, with about half of each minute to spare.
- **300 symbols:** fits. The old code did not, at 80 s.
- **500 symbols:** close to the limit. A slow minute at the database would make a cycle overrun and the next one be skipped.
- **Storage runs out first** at every size. See the next section.
- **Not measured at these sizes:** the learning jobs, the candidate scan, feature generation and the data provider's own
  request limits. Learning is one process working through jobs of 3–14 s each, so its time grows in step
  with the number of symbols. It was already hours behind at 48 symbols: the median wait for the long jobs was 1.4–2.0 hours.

## Growth over 12 and 24 months

Row counts come from production logs, row sizes from the local copy, both including indexes. "Estimate"
marks a count I did not see directly.

| Table | Rows a year | 12 months | 24 months | Row count from |
|---|---|---|---|---|
| Trading signals | 26.0 million | 40.9 GB | 81.8 GB | production logs |
| Ledger events, one per signal | 26.0 million | 5.0 GB | 10.0 GB | production logs |
| Monitoring results, stored twice | 1.1 million | 4.8 GB | 9.7 GB | schedule, healthy feed |
| Other audit records | 1.6 million | 3.0 GB | 5.9 GB | estimate |
| Minute price bars | 4.7 million | 1.6 GB | 3.2 GB | schedule |
| Online forecasts | 0.4 million | 1.6 GB | 3.3 GB | production logs |
| Learning experiments | 0.6 million | 1.3 GB | 2.6 GB | production logs |
| Backtests | 0.6 million | 0.9 GB | 1.8 GB | estimate |
| Model validation folds | 1.3 million | 0.8 GB | 1.6 GB | production logs |
| Recovery events | 0.5 million | 0.5 GB | 1.1 GB | schedule, row size estimated |
| **Total at 48 symbols** | | **60 GB** | **121 GB** | |

| Symbols | Growth a year | Months from empty to 100 GiB | Signals kept, if limited to 90 days | If limited to 30 days |
|---|---|---|---|---|
| 48 | 60 GB | 21 | 10 GB | 3 GB |
| 100 | 117 GB | 11 | 21 GB | 7 GB |
| 300 | 335 GB | 4 | 64 GB | 21 GB |
| 500 | 553 GB | 2 | 107 GB | 36 GB |

This assumes each symbol is watched by as many strategies as today. The other tables would still grow by about
32 GB a year at 100 symbols, 80 GB at 300 and 127 GB at 500, so above 100 symbols they need limits too.

- **Signals:** seven sessions in production stored 722,798 rows, about 103,000 a session. Rows grow with the number of symbols.
- **Monitoring** stores each minute's result twice, once as a snapshot and once in the audit log. It is about 5 GB a
  year when the feed is healthy. It lists every missing minute, so a feed that stayed fully broken would write about 59 GB a year.
- Replit's documentation gives the limit as
  [100 GiB for each production database on paid plans](https://docs.replit.com/billing/about-usage-based-billing).
  It does not say what happens there. I did not read how full production is now, so these dates start from an empty database
  and **the real ones are earlier**.

**Decision (26 December 2026): keep everything.** The audit had recommended deleting old "hold" signals; that was declined,
so no clean-up should be added. The months above therefore stand, and the two right-hand columns only show what a limit
would have kept. Before the cap is reached, the database needs more space or a smaller way to store the same records.

## Memory

- Normal production use was 2.7–2.9 GB of 8.3 GB. Over the 12-day log it stayed level at about 3.3 GB, with a
  4.1 GB peak. I found no steady leak.
- The two spikes reached 5.5 and 5.8 GB, about 3 GB above what the listed processes held. The weekly review is not the
  cause of the 14:02 spike, because it starts at 14:10.
- Processes are listed a moment after the total is read, so one that had just exited would be missing. That is a
  possible explanation, not a proven one. Each hourly peak now also records the kernel's own split, taken at
  the same instant as the total.

## Measured and left alone

| What | Why |
|---|---|
| Reserving and sending an order, about 7 s | Safety-critical. The repeated reads are part of the checks. |
| Order lookups for each sell, about 1.1 s | Same reason. |
| A faster model library | At best 1.46 times faster, and it would change model results. |
| Asking again each minute for today's unfillable gaps | A late bar may still arrive. |
| Learning scoreboard, 9.2 s; forward-experiments page, 12.9 s | Single runs. I found no dashboard use of the second. |
| Database time limits for each lane | No hang seen in the logs. A limit set too low would stop valid long jobs. |
| Redis and queue settings | They recovered in every test. The research backlog is caused by the work itself. |

## Follow-ups

1. **Watch the size of the production database.** Every signal is kept, so check it before adding symbols.
2. **Store the monitoring result once**, with the audit entry pointing to it. This changes what the audit log holds, so it needs approval.
3. The delayed-SIP import still stores symbol by symbol.
4. One unfillable gap today can delay repairs of older gaps for that symbol.
5. The learning-cycle panel asks for its prerequisites once per cycle, and keeps polling after the task is ready.
6. Look at the new `kernel` field in `/api/startup` after the next memory spike.
7. One monitor test (`test_real_viewer_monitor_route_never_creates_risk_settings`) never finishes if a Redis is running at the
   default local address. `main` does the same without this change. CI has no Redis there, and the check itself returns in about 5 s.
