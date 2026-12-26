"""Average number of symbols silenced by a minute gap in each cycle, by UTC hour (deployment logs, read-only)."""
import collections
import glob
import gzip
import os
import re

CYCLE = re.compile(r"^\[(\d{4}-\d\d-\d\d)T(\d\d):.*stock paper cycle: symbols=(\d+) strategies=(\d+)")
GAP = re.compile(r"(\d+)x Missing completed regular")
HOURS = ("14", "15", "16", "17", "18", "19", "20")
cells, seen = collections.defaultdict(lambda: [0, 0.0]), set()
for pattern in ("deployed-app-logs-2026-11-09.txt", "deployment-logs-2026-*.txt", "deployment-runtime-logs-*.txt*",
                "production-logs-2026-*.txt"):
    for name in sorted(glob.glob(os.path.expanduser("~/Downloads/") + pattern)):
        with (gzip.open if name.endswith(".gz") else open)(name, "rt", errors="replace") as handle:
            for line in handle:
                cycle = CYCLE.match(line)
                if not cycle or line[:120] in seen:
                    continue
                seen.add(line[:120])
                cell, gap = cells[(cycle[1], cycle[2])], GAP.search(line)
                cell[0] += 1
                cell[1] += int(gap[1]) / int(cycle[4]) if gap else 0
for day in sorted({key[0] for key in cells}):
    print(day, " ".join(f"{h}h:{cells[(day, h)][1] / cells[(day, h)][0]:.1f}" for h in HOURS if (day, h) in cells))
full = [key for key in cells if key[0] >= "2026-11-12"]
print("average of days from 2026-11-12:", " ".join(
    f"{h}h:{sum(cells[k][1] / cells[k][0] for k in full if k[1] == h) / sum(k[1] == h for k in full):.1f}" for h in HOURS))
