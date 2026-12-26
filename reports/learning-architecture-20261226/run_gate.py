"""How often would today's model comparison pass a model with no skill?  Uses the production trainer's own parts.

Prices are random walks with market-wide moves, so nothing can be predicted.  Each history goes through the
production features, labels, split, model selection, calibration and metrics, in the order ``train_stock_model``
uses them, and then the baseline half of ``_model_comparison_gate``.  Writes results/gate-<market>.json.
"""
import argparse
import json
from multiprocessing import Pool
from types import SimpleNamespace

import warnings

import numpy as np
import pandas as pd

import core  # noqa: F401  (puts the backend on the path)
from app.services import stock_learning_cycle as cycle
from app.services import stock_training as st

warnings.filterwarnings("ignore", message=".*encountered in matmul")     # spurious flags from Accelerate
SYMBOLS = ("A", "B", "C", "D")


def history(rng, sessions, drift):
    dates = pd.bdate_range("2021-11-01", periods=sessions, tz="UTC")
    market = drift + 0.010 * rng.standard_t(5, sessions) / np.sqrt(5 / 3)
    frames = []
    for symbol in SYMBOLS:
        day = market + 0.013 * rng.standard_t(5, sessions) / np.sqrt(5 / 3)
        close = 100 * np.exp(np.cumsum(day))
        opened = np.r_[100, close[:-1]] * np.exp(0.003 * rng.standard_normal(sessions))
        frames.append(pd.DataFrame({"symbol": symbol, "date": dates, "open": opened, "close": close,
                                    "volume": np.exp(15 + 0.4 * rng.standard_normal(sessions))}))
    return pd.concat(frames, ignore_index=True)


class NoIncumbent:
    def scalar(self, *_):
        return None


def one(task):
    seed, drift = task
    rng = np.random.default_rng([20261226, int(drift * 1e6), seed])
    frame = st.labelled_frame(history(rng, 1330, drift), 5, fee_rate=0.0005, slippage_rate=0.0005)
    development, final, splits = st.purged_expanding_walkforward(frame, horizon_days=5, folds=3, embargo_days=1)
    scores = {}
    for name in ("logistic_regression", "random_forest"):
        targets, probabilities = [], []
        for split in splits:
            probabilities.extend(st._fit_probability(st._model(name, 42), split.train, split.validation))
            targets.extend(split.validation.target)
        scores[name] = st._metrics(targets, probabilities)
    chosen = min(scores, key=lambda name: (scores[name]["brier_score"], scores[name]["log_loss"], name))
    train, calibration = st._calibration_split(development, embargo_days=1)
    raw = st._fit_probability(st._model(chosen, 42), train, calibration)
    calibrator = st._fit_calibrator(raw, calibration.target, seed=42)
    base = train.target.mean()

    def scored(rows, probability):
        return st._metrics(rows.target, probability) | {
            "cost_aware_nonoverlapping_returns": st._strategy_metrics(rows, probability)}

    probability = st._calibrated_probability(calibrator, st._fit_probability(st._model(chosen, 42), development, final))
    manifest = {
        "calibration_metrics": {"selected_calibrated": scored(calibration, st._calibrated_probability(calibrator, raw)),
                                "training_prevalence_baseline": scored(calibration, np.full(len(calibration), base))},
        "final_holdout_metrics": scored(final, probability),
        "final_holdout_baseline": scored(final, np.full(len(final), base))}
    gate = cycle._model_comparison_gate(
        NoIncumbent(), SimpleNamespace(evidence={}), SimpleNamespace(run_id="x", training_metadata=manifest),
        before_model_run_id=None, readiness_report=None)
    baseline = gate["evidence"]["gates"]["baseline"]
    parts = {key: item["status"] == "pass" for key, item in baseline["evidence"]["gates"].items()}
    model, simple = (manifest[key]["cost_aware_nonoverlapping_returns"] for key in ("final_holdout_metrics", "final_holdout_baseline"))
    corrected = all(ok for key, ok in parts.items() if key != "baseline_max_drawdown") and model["max_drawdown"] >= simple["max_drawdown"]
    return {"pass": baseline["status"] == "pass", "pass_if_drawdown_corrected": bool(corrected),
            "worse_drawdown_passed": bool(parts["baseline_max_drawdown"] and model["max_drawdown"] < simple["max_drawdown"]),
            "better_drawdown_failed": bool(not parts["baseline_max_drawdown"] and model["max_drawdown"] > simple["max_drawdown"]),
            "holdout_sessions": int(final.date.nunique()), "trades": model["sample_count"], "forest": chosen == "random_forest", **parts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reps", type=int, default=150)
    parser.add_argument("--processes", type=int, default=2)
    parser.add_argument("--market", choices=("flat_market", "rising_market"), required=True)
    args = parser.parse_args()
    from run_synthetic import wilson
    out = {}
    with Pool(args.processes) as pool:
        for label, drift in {"flat_market": 0.0, "rising_market": 0.0006}.items():
            if label != args.market:
                continue
            rows = pool.map(one, [(i, drift) for i in range(args.reps)], chunksize=5)
            out[label] = {"reps": len(rows)} | {
                key: [sum(r[key] for r in rows) / len(rows), *wilson(sum(r[key] for r in rows), len(rows))]
                if isinstance(rows[0][key], bool) else float(np.mean([r[key] for r in rows])) for key in rows[0]}
            print(label, json.dumps(out[label], indent=1), flush=True)
    json.dump({"seed": 20261226, "settings": out}, open(f"results/gate-{args.market}.json", "w"), indent=1)
