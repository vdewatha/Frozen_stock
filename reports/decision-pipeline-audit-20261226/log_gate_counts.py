"""Count what stopped the paper cycle's symbol/strategy pairs, from the deployment logs.

Read-only over ~/Downloads (named deployment logs only).  Usage:
    python3 log_gate_counts.py [folder]
The cycle logs only its three commonest *blocked/failed* reasons; *skipped*
and *observed* outcomes are not logged, so these counts cover hard blocks only.
"""
from __future__ import annotations

import collections
import gzip
import re
import sys
from pathlib import Path

FOLDER = Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else Path("~/Downloads").expanduser()
PATTERNS = ("deployed-app-logs-2026-11-09.txt", "deployment-logs-2026-*.txt", "deployment-runtime-logs-*.txt*",
            "production-logs-2026-*.txt")
LINE = re.compile(r"stock paper cycle: symbols=(\d+) strategies=(\d+) signals_ms=([\d.]+) orders_ms=([\d.]+) "
                  r"total_ms=([\d.]+) reserve_ms=([\d.]+) dispatch_ms=([\d.]+) submitted=(\d+) blocked=(\d+)"
                  r"(?: top_reasons=(.*))?")
STAMP = re.compile(r"^\[(\d{4}-\d\d-\d\d)T(\d\d):(\d\d)")

days: dict = collections.defaultdict(lambda: collections.Counter())
reasons: dict = collections.defaultdict(collections.Counter)
cycles_with: dict = collections.defaultdict(collections.Counter)
seen = set()
for pattern in PATTERNS:
    for path in sorted(FOLDER.glob(pattern)):
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", errors="replace") as handle:
            for line in handle:
                hit = LINE.search(line)
                stamp = STAMP.match(line)
                if not hit or not stamp or line[:120] in seen:
                    continue
                seen.add(line[:120])
                day = stamp[1]
                row = days[day]
                row["cycles"] += 1
                row["submitted"] += int(hit[8])
                row["blocked"] += int(hit[9])
                row["strategies"] = max(row["strategies"], int(hit[2]))
                row["symbols"] = max(row["symbols"], int(hit[1]))
                row["slow_cycles"] += float(hit[5]) > 60_000
                for part in (hit[10] or "").split(" | "):
                    found = re.match(r"\s*(\d+)x (.*)", part)
                    if found:
                        reasons[day][found[2].strip()[:110]] += int(found[1])
                        cycles_with[day][found[2].strip()[:110]] += 1

print("day         cycles subm  blocked/cycle  >60s  symbols strategies")
for day, row in sorted(days.items()):
    print(f"{day}  {row['cycles']:5d} {row['submitted']:4d}  {row['blocked'] / row['cycles']:10.1f}  {row['slow_cycles']:5d}"
          f"  {row['symbols']:5d} {row['strategies']:6d}")
total: collections.Counter = collections.Counter()
hits: collections.Counter = collections.Counter()
for day in reasons:
    total.update(reasons[day])
    hits.update(cycles_with[day])
print("\nblocked pairs by reason, all days (pairs, cycles in which it was a top-3 reason)")
for reason, count in total.most_common(25):
    print(f"{count:8d} {hits[reason]:6d}  {reason}")
