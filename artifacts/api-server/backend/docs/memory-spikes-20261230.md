# Memory spikes that no program holds (2026-12-30)

## What was seen

The memory record showed peaks of 4.7, 5.9 and 6.8 GiB on the 8 GiB VM between
16:43 and 18:27 New York time on 2026-12-30, and a 6.8 GiB peak at about the
same time the day before. Read against the deployment log:

- Every per-minute `[resources]` line from 16:15 to 19:15 was between 2.6 and
  3.0 GiB. The gateway samples every 5 seconds and logs once a minute, and the
  hourly record keeps the worst sample, so each peak lasted under a minute.
- At each peak the programs held their usual 2.1 to 2.4 GiB and the supervised
  workers 2.6 to 2.8 GiB. The other 2.5 to 4.3 GiB was `unaccounted`: used
  memory that is not a program's, a tmpfs file's, kernel slab or page tables.
- Memory pressure on the 18:27 line was zero.
- No job explains it. The experiment batch ended at 18:14, the gate-cost job
  ran 18:14 to 18:17, the research shadow book took 26 seconds from 18:20:54
  with 210 MiB, and feed hygiene took 4.5 seconds at 16:40. Only routine
  one-second tasks were running at 18:27.
- The same kind of line (high use, normal program sizes) appears in the log
  back to 2026-12-23 at 01:00, 09:43, 11:24, 12:57, 16:20 and 19:28: no time
  of day.

What holds the memory is not established. Four figures a sample cannot say.

## What is recorded now

`/api/startup` → `resources.spikes` keeps the last 24 spikes. A spike starts
at the first sample with at least 1 GiB unaccounted (`RESOURCE_SPIKE_MIN_MB`)
and ends at the next sample below it. Each record has:

- `started_at`, `ended_at`, `seconds`, `samples`: how long it lasted;
- `at`, `used`, `available`, `unaccounted`, `pressure_full10`: the worst sample;
- `changed`: every `/proc/meminfo` field that moved by 64 MiB or more against
  the last calm sample (`calm_at`), largest move first;
- `counters`: `/proc/vmstat` counters for balloon, page isolation, compaction
  and huge pages that moved over the same interval;
- `table`: the meminfo fields of 16 MiB or more at the worst sample.

The record is lost at a boot, so each spike also writes two log lines,
`[resources] spike started: ...` and `[resources] spike ended after Ns ...`.

## How to read it

| `changed` shows | Then the memory is |
|---|---|
| `MemFree` and `MemAvailable` down, nothing up | taken from outside the VM (its host), or by a kernel driver; `counters` says whether a balloon moved |
| `MemFree` down, `Cached` or `Buffers` up | file cache the kernel does not count as available |
| `Unevictable` or `Mlocked` up | locked or memory-backed files |
| `AnonPages` up | a program after all, missed by the process list |
| `Hugetlb`, `Percpu`, `VmallocUsed` or `KernelStack` up | the kernel's own allocations |

Nothing else changes: the guard, its thresholds and the 70% warning are as
they were.
