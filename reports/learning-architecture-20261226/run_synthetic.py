"""Synthetic comparison of the learning policies. Seeded; writes results/synthetic.json.

python run_synthetic.py [--reps 2000] [--processes 3]
"""
import argparse
import json
import time
from multiprocessing import Pool

import numpy as np

from core import EXPANDING, ONLINE, ROLLING, SCENARIOS, SHORT, START, TOTAL, Replicate, coefficients, market, policies, results

CADENCE = {"weekly": 1, "monthly": 4, "quarterly": 12, "every_126_sessions": 25, "every_15_months": 63, "never": 10 ** 6}
LEARNERS = {"expanding": EXPANDING, "rolling_756": ROLLING, "rolling_378": SHORT, "online": ONLINE}
SETTINGS = [(name, 4, 1) for name in SCENARIOS] + [
    (name, 45, 15) for name in ("no_edge", "no_edge_correlated", "edge_10", "edge_30", "edge_100_correlated")]


def one(task):
    name, symbols, basket, seed = task
    rng = np.random.default_rng([20261226, list(SCENARIOS).index(name), symbols, seed])
    x, y, truth = market(rng, symbols, **SCENARIOS[name])
    rep = Replicate(*results(x, y, truth, coefficients(x, y), basket))
    line = rep.live[0, START:TOTAL]
    centred = line - line.mean()
    facts = {"sd_bps": 1e4 * line.std(), "lag1": float((centred[1:] * centred[:-1]).sum() / (centred ** 2).sum()),
             "true_bps": 1e4 * rep.live_truth[0, START:TOTAL].mean()}
    return (policies(rep), {f"{a}/{c}": rep.cadence(r, n) for a, r in LEARNERS.items() for c, n in CADENCE.items()}, facts)


def wilson(k, n):
    p, z = k / n, 1.96
    mid = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [float(max(0, mid - half)), float(min(1, mid + half))]


def mean_se(values):
    v = np.asarray(values, dtype=float)
    return [float(v.mean()), float(v.std(ddof=1) / np.sqrt(len(v)))]


def summarise(rows):
    out = {"reps": len(rows), "facts": {key: mean_se([r[2][key] for r in rows]) for key in rows[0][2]},
           "cadence": {key: mean_se([r[1][key] for r in rows]) for key in rows[0][1]}, "policies": {}}
    n = len(rows)
    for name in rows[0][0]:
        got = [r[0][name] for r in rows]
        firsts = sorted(g["first"] for g in got if g["first"] is not None)
        total = {key: sum(g[key] for g in got) for key in ("promotions", "wrong", "any", "any_wrong", "right", "decisions")}
        out["policies"][name] = {
            "any_promotion": [total["any"] / n, *wilson(total["any"], n)],
            "any_wrong": [total["any_wrong"] / n, *wilson(total["any_wrong"], n)],
            "any_right": [total["right"] / n, *wilson(total["right"], n)],
            "wrong_share_of_promotions": total["wrong"] / total["promotions"] if total["promotions"] else None,
            "pass_rate_per_decision": total["promotions"] / total["decisions"] if total["decisions"] else None,
            "decisions": total["decisions"] / n, "promotions": total["promotions"] / n,
            "fits": sum(g["fits"] for g in got) / n,
            # Median over all histories; None when fewer than half ever promote.
            "median_sessions_to_first": None if len(firsts) <= n / 2 else 5 * firsts[n // 2],
            "served_bps": mean_se([g["served_bps"] for g in got]),
        }
        if "swaps" in got[0]:
            out["policies"][name] |= {"swaps": sum(g["swaps"] for g in got) / n, "bad_swaps": sum(g["bad_swaps"] for g in got) / n}
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reps", type=int, default=1500)
    parser.add_argument("--processes", type=int, default=3)
    parser.add_argument("--symbols", type=int, choices=(4, 45), help="run only the settings with this many stocks")
    args = parser.parse_args()
    target = f"results/synthetic{'-' + str(args.symbols) if args.symbols else ''}.json"
    report = {"seed": 20261226, "start_block": START, "forward_blocks": TOTAL - START, "settings": {}}
    with Pool(args.processes) as pool:
        for name, symbols, basket in SETTINGS:
            if args.symbols not in (None, symbols):
                continue
            began = time.time()
            rows = pool.map(one, [(name, symbols, basket, i) for i in range(args.reps)], chunksize=10)
            report["settings"][f"{name}/{symbols}"] = summarise(rows)
            print(name, symbols, round(time.time() - began), "s", flush=True)
            with open(target, "w") as handle:
                json.dump(report, handle, indent=1)
