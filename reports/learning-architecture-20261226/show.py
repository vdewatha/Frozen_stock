"""Print the result tables.  python show.py results/<file>.json [...]"""
import json
import sys

for path in sys.argv[1:]:
    report = json.load(open(path))["settings"]
    names = list(report)
    print(path, {n: report[n].get("reps") for n in names})
    for n in names:
        print(" ", n, {k: round(v[0], 3) for k, v in report[n]["facts"].items()})
    print("any promotion / any wrong / served bps")
    print("%-24s" % "", *["%-19s" % n for n in names])
    for p in report[names[0]]["policies"]:
        rows = [report[n]["policies"][p] for n in names]
        print("%-24s" % p, *["%.3f %.3f %6.1f " % (q["any_promotion"][0], q["any_wrong"][0], q["served_bps"][0]) for q in rows])
    print("cadence (true bps a trade)")
    for c in report[names[0]]["cadence"]:
        print("%-32s" % c, *["%8.1f" % report[n]["cadence"][c][0] for n in names])
