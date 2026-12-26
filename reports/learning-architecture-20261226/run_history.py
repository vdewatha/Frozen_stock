"""The same policies on real returns.  Compares evaluation methods only; nothing here claims an edge.

Each replicate takes random stocks and slides their features in time against their returns by a random offset of
at least 300 sessions.  Returns keep their real tails, volatility, streaks and co-movement, but any link from
features to later returns is broken, so "no edge" is true by construction.  A planted edge adds a known signal.
Histories overlap, so the intervals (which treat replicates as independent) are somewhat too narrow.
python run_history.py <cache.npz> --symbols {4,45} [--reps 600]
"""
import argparse
import json
from multiprocessing import Pool

import numpy as np

import core
from run_synthetic import summarise, wilson  # noqa: F401

SETTINGS = [("no_edge", 4, 1, 0), ("edge_30", 4, 1, 30), ("edge_100", 4, 1, 100),
            ("no_edge", 45, 15, 0), ("edge_10", 45, 15, 10), ("edge_30", 45, 15, 30)]
PANEL = {}


def load(path):
    PANEL.update(np.load(path))


def one(task):
    label, symbols, basket, edge, seed = task
    x, y = PANEL["x"], PANEL["y"]
    y = y[:-6]
    x = x[:len(y)]
    blocks = len(y) // core.BLOCK
    rng = np.random.default_rng([20261226, symbols, edge, seed])
    pick = rng.choice(x.shape[1], symbols, replace=False)
    moved = np.roll(x[:, pick], int(rng.integers(300, len(y) - 300)), axis=0)
    weights = np.zeros(core.K)
    weights[rng.choice(core.K, 3, replace=False)] = rng.standard_normal(3)
    weights /= np.linalg.norm(weights)
    signal = moved @ weights
    signal *= edge / 1e4 / (1.03 * signal.std())
    start = 190                                             # 950 sessions of history, then about five years forward
    beta = core.coefficients(moved, y[:, pick] + signal, blocks)
    rep = core.Replicate(*core.results(moved, y[:, pick] + signal, signal, beta, basket), start=start, blocks=blocks)
    line = rep.live[0, start:]
    centred = line - line.mean()
    return core.policies(rep), {"weekly/expanding": rep.cadence(0, 1)}, {
        "sd_bps": 1e4 * line.std(), "lag1": float((centred[1:] * centred[:-1]).sum() / (centred ** 2).sum()),
        "true_bps": 1e4 * rep.live_truth[0, start:].mean()}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("cache")
    parser.add_argument("--reps", type=int, default=600)
    parser.add_argument("--processes", type=int, default=3)
    parser.add_argument("--symbols", type=int, choices=(4, 45), required=True)
    args = parser.parse_args()
    load(args.cache)
    out = {"seed": 20261226, "stocks": int(PANEL["x"].shape[1]), "from": str(PANEL["dates"][0]),
           "through": str(PANEL["dates"][-1]), "settings": {}}
    with Pool(args.processes, load, (args.cache,)) as pool:
        for label, symbols, basket, edge in SETTINGS:
            if symbols != args.symbols:
                continue
            reps = args.reps if symbols == 4 else args.reps // 2
            out["settings"][f"{label}/{symbols}"] = summarise(
                pool.map(one, [(label, symbols, basket, edge, i) for i in range(reps)], chunksize=10))
            print(label, symbols, flush=True)
            json.dump(out, open(f"results/history-{args.symbols}.json", "w"), indent=1)
