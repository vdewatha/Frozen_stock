"""Old and new model-performance checks on simulated forecasts whose quality is known.

Run from the backend folder:

    PYTHONPATH=. python scripts/model_monitor_comparison.py --runs 40

Each run simulates stocks that move together, a forecaster with a known skill,
and a change in that skill on a known session.  Both checks then read the
scored predictions one session at a time, exactly as the monitor would:

* old: the newest 180 scored predictions, rows 1-30 against rows 31-120,
  persistent on the second look five minutes later (so on the same session);
* new: ``app.services.model_performance_monitor.evaluate``, persistent when the
  next matured session still shows the breach.

Nothing here reads the database or the network.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from multiprocessing import Pool
from statistics import mean, median

import numpy as np

from app.services import model_performance_monitor as monitor

STOCKS = 40
HORIZONS = (1, 5, 20)
HISTORY = 300          # sessions before the change
AFTER = 80             # sessions watched after it
WATCH_BEFORE = 60      # sessions watched before it, for false alerts
DAY0 = date(2020, 1, 1)
SCENARIOS = {
    # name: (skill before, skill after, sharpness before, sharpness after)
    "no change": (0.20, 0.20, 0.5, 0.5),
    "skill lost (hit rate about 58% to 50%)": (0.20, 0.0, 0.5, 0.5),
    "forecasts turn wrong (about 58% to 40%)": (0.20, -0.30, 0.5, 0.5),
    "forecasts turn badly wrong (about 58% to 33%)": (0.20, -0.50, 0.5, 0.5),
    "overconfident with no skill (Brier +0.1 or more)": (0.20, 0.0, 0.5, 3.0),
}


def simulate(seed: int, scenario: str) -> list[tuple]:
    """Rows of (session, stock, horizon, probability, up) for one run."""
    before, after, sharp_before, sharp_after = SCENARIOS[scenario]
    rng = np.random.default_rng(seed)
    sessions = HISTORY + AFTER + max(HORIZONS) + 1
    market = rng.normal(0, 0.010, sessions)
    returns = 0.9 * market[:, None] + rng.normal(0, 0.015, (sessions, STOCKS))
    cumulative = np.vstack([np.zeros(STOCKS), np.cumsum(returns, axis=0)])
    rows = []
    for horizon in HORIZONS:
        for session in range(HISTORY + AFTER):
            outcome = cumulative[session + 1 + horizon] - cumulative[session + 1]
            skill = before if session < HISTORY else after
            sharp = sharp_before if session < HISTORY else sharp_after
            # forecast errors are shared between stocks too, as real ones are
            noise = 0.5 * rng.normal() + np.sqrt(0.75) * rng.normal(size=STOCKS)
            signal = skill * outcome / outcome.std() + np.sqrt(1 - skill ** 2) * noise
            probability = 1 / (1 + np.exp(-sharp * signal))
            for stock in range(STOCKS):
                rows.append((session, stock, horizon, float(probability[stock]), bool(outcome[stock] > 0)))
    return rows


def old_check(scored: list[tuple]) -> str:
    """The check as it was: newest 180 scored rows by prediction session, 30 against 90."""
    newest = sorted(scored, key=lambda r: (-r[0], -r[1], r[2]))[:180]
    recent, baseline = newest[:30], newest[30:120]
    if len(recent) < 10 or len(baseline) < 10:
        return "unknown"

    def hit(rows):
        return mean(float(r[4] == (r[3] >= 0.5)) for r in rows)

    def brier(rows):
        return mean((r[3] - float(r[4])) ** 2 for r in rows)

    brier_delta, hit_delta = brier(recent) - brier(baseline), hit(recent) - hit(baseline)
    return "breach" if brier_delta >= 0.10 or hit_delta <= -0.15 else "clear"


def one_run(job: tuple[int, str]) -> dict:
    seed, scenario = job
    rows = simulate(seed, scenario)
    by_horizon = {h: [r for r in rows if r[2] == h] for h in HORIZONS}
    keep = {h: h * (monitor.window_sizes(h)["recent_periods"] * (1 + monitor.BASELINE_MULTIPLE[1]) + 2) for h in HORIZONS}
    out = {"old": [], "new": [], "new_first": [], "horizon": []}
    counted, count = None, 0
    for today in range(HISTORY - WATCH_BEFORE, HISTORY + AFTER):
        scored = [r for r in rows if today - 12 <= r[0] and r[0] + r[2] <= today]
        out["old"].append(old_check(scored) == "breach")
        window = []
        for h in HORIZONS:
            last = today - h
            window += [monitor.Prediction(i, f"S{r[1]}", DAY0 + timedelta(days=r[0]), h, "sim", "sim", r[3], True, r[4],
                                          (r[3] - float(r[4])) ** 2)
                       for i, r in enumerate(by_horizon[h]) if last - keep[h] < r[0] <= last]
        reading = monitor.evaluate(window)
        breach = reading["status"] == "breach"
        if breach:
            if reading["evidence_key"] != counted:
                count, counted = count + 1, reading["evidence_key"]
        else:
            count, counted = 0, None
        out["new_first"].append(breach)
        out["new"].append(breach and count >= 2)
        out["horizon"].append(reading["worst"]["horizon_days"] if breach else None)
    return out


def summarise(scenario: str, runs: list[dict]) -> dict:
    result = {"scenario": scenario, "runs": len(runs)}
    for name in ("old", "new"):
        before = [run[name][:WATCH_BEFORE] for run in runs]
        after = [run[name][WATCH_BEFORE:] for run in runs]
        delays = [flags.index(True) + 1 if True in flags else None for flags in after]
        found = [d for d in delays if d is not None]
        result[name] = {
            # a session on which the check calls the model persistently worse while nothing has changed
            "false_alert_sessions_per_100": round(100 * mean(mean(flags) for flags in before), 2),
            "runs_with_a_false_alert_in_60_sessions": round(mean(any(flags) for flags in before), 3),
            "detected_within_20": round(mean(d is not None and d <= 20 for d in delays), 3),
            "detected_within_40": round(mean(d is not None and d <= 40 for d in delays), 3),
            "detected_within_80": round(mean(d is not None for d in delays), 3),
            "median_delay_sessions": median(found) if found else None,
            "alert_sessions_after_change_per_100": round(100 * mean(mean(flags) for flags in after), 2),
        }
    horizons = [h for run in runs for h in run["horizon"][WATCH_BEFORE:] if h]
    result["new_breach_horizons"] = {str(h): horizons.count(h) for h in HORIZONS}
    return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=40)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    with Pool(args.workers) as pool:
        for scenario in SCENARIOS:
            runs = pool.map(one_run, [(seed, scenario) for seed in range(args.runs)])
            print(json.dumps(summarise(scenario, runs)), flush=True)


if __name__ == "__main__":
    main()
