"""Does the model keep adding value, and where do its gains and losses come from?

Read-only reports over the holdout predictions kept for every trained model
(``prediction_store``).  Nothing here is fitted, nothing changes a model, and
no admission or promotion rule reads the result.

One trade list feeds both reports.  Models are taken oldest first and each
calendar day is counted once, from the first model that held it out, so a day
is never scored twice and never by a model that was trained on it.  A trade's
result is split into the part the whole universe earned over the same holding
period (``market``) and the rest (``excess``): what picking that stock added.

``sequential`` answers "does the pick add value?" in a way that stays valid
however often it is read.  A fixed-sample test read after every new model
finds a false edge far more often than its stated 5%.  The mixture
likelihood-ratio test used here (Robbins 1970) keeps the chance of ever
declaring an edge that is not there at 5%, at the price of needing somewhat
more trades.  The variance is estimated from the sample, so no verdict is
given below ``MIN_TRADES``.

``attribution`` splits the same trades by what was known or observed: the
model's confidence, whether the universe rose or fell, the stock, and each
input signal.  Ten signals are compared at once, so a signal is only called
out at |t| >= 3.
"""
from __future__ import annotations

from math import exp, log, sqrt
from statistics import fmean, stdev
from typing import Any

import pandas as pd
from sqlalchemy import func, select

from app.models import StockModelPredictionFile, StockModelRegistry
from app.services.decision_diagnostic import _matches, _sequence, prepared_rows
from app.services.prediction_store import FEATURE_FILE, PREDICTION_FILES, prediction_rows

MIN_TRADES = 30
ALPHA = 0.05
MAX_RUNS = 250
SIGNAL_T = 3.0
SCOPE = ("Diagnostic only. Each day is counted once, from the first model that held it out. "
         "No admission or promotion rule reads these figures.")


def _mean(values):
    return fmean(values) if values else None


def _pct(value):
    return None if value is None else 100 * value


def sequential_verdict(values: list[float]) -> dict[str, Any]:
    """Always-valid test of mean == 0 on a growing list of per-trade excess returns."""
    count = len(values)
    result = {"count": count, "mean_pct": _pct(_mean(values)), "low_pct": None, "high_pct": None,
              "evidence_ratio": None, "evidence_needed": 1 / ALPHA, "minimum_trades": MIN_TRADES,
              "verdict": "none" if not count else "collecting"}
    if count < 2:
        return result
    mean, spread = fmean(values), stdev(values)
    if spread == 0:
        if count >= MIN_TRADES:
            result["verdict"] = "adds_value" if mean > 0 else "loses_value" if mean < 0 else "undecided"
            result["low_pct"] = result["high_pct"] = 100 * mean
        return result
    # Normal mixture over the true mean with prior variance spread^2 / MIN_TRADES.
    weight = MIN_TRADES + count
    score = mean * sqrt(count) / spread
    exponent = min(score * score * count / (2 * weight), 700.0)
    ratio = sqrt(MIN_TRADES / weight) * exp(exponent)
    half = spread * sqrt(2 * weight / count ** 2 * (log(1 / ALPHA) + 0.5 * log(weight / MIN_TRADES)))
    result.update(evidence_ratio=ratio, low_pct=100 * (mean - half), high_pct=100 * (mean + half))
    if count >= MIN_TRADES:
        result["verdict"] = ("adds_value" if mean > 0 else "loses_value") if ratio >= 1 / ALPHA else "undecided"
    return result


def forward_trades(db) -> tuple[list[dict], list[dict]]:
    """Every model's holdout trades on days no earlier model had already held out."""
    models = db.execute(
        select(StockModelRegistry.run_id, StockModelRegistry.artifact_path, StockModelRegistry.training_metadata,
               StockModelRegistry.created_at)
        .join(StockModelPredictionFile, StockModelPredictionFile.run_id == StockModelRegistry.run_id)
        .where(StockModelPredictionFile.name == PREDICTION_FILES[0])
        .order_by(StockModelRegistry.created_at.desc(), StockModelRegistry.run_id.desc()).limit(MAX_RUNS)
    ).all()
    trades, runs, covered = [], [], None
    for run_id, path, manifest, created in reversed(models):
        try:
            horizon = int(manifest["horizon_days"])
            rows, _ = prepared_rows(prediction_rows(
                db, run_id, path, usecols=["date", "symbol", "net_return", "probability", "baseline"]), horizon)
            if rows is None:
                continue
            picks = _sequence(rows, "probability", 0.5)
            if not _matches(picks, manifest["final_holdout_metrics"]["cost_aware_nonoverlapping_returns"]):
                continue
            market = rows.groupby("date").net_return.mean()
            confidence = rows.set_index(["date", "symbol"]).probability
            try:
                features = prediction_rows(db, run_id, path, FEATURE_FILE)
                features["date"] = pd.to_datetime(features.date, utc=True)
                features = features.set_index(["date", "symbol"])
            except Exception:
                features = None
            fresh_days = [day for day in market.index if covered is None or day > covered]
            fresh = []
            for day, symbol, result in picks:
                if covered is not None and day <= covered:
                    continue
                signals = None
                if features is not None and (day, symbol) in features.index:
                    signals = {name: float(value) for name, value in features.loc[(day, symbol)].items()}
                fresh.append({"run_id": run_id, "date": day, "symbol": symbol, "net": result,
                              "market": float(market[day]), "excess": result - float(market[day]),
                              "probability": float(confidence[(day, symbol)]), "signals": signals})
            if fresh_days:
                runs.append({"run_id": run_id, "trained": created.date().isoformat() if created else None,
                             "new_days": len(fresh_days), "new_trades": len(fresh),
                             "day_market": [float(market[day]) for day in fresh_days],
                             "excess_pct": _pct(_mean([t["excess"] for t in fresh]))})
                covered = max(market.index)
            trades.extend(fresh)
        except Exception:
            continue
    return trades, runs


def _group(trades: list[dict]) -> dict[str, Any]:
    return {"trades": len(trades), "net_pct": _pct(_mean([t["net"] for t in trades])),
            "excess_pct": _pct(_mean([t["excess"] for t in trades]))}


def _signal_rows(trades: list[dict]) -> list[dict]:
    known = [t for t in trades if t["signals"]]
    if len(known) < 4:
        return []
    out = []
    for name in sorted(known[0]["signals"]):
        if any(name not in t["signals"] for t in known):
            continue
        cut = float(pd.Series([t["signals"][name] for t in known]).median())
        high = [t["excess"] for t in known if t["signals"][name] > cut]
        low = [t["excess"] for t in known if t["signals"][name] <= cut]
        if len(high) < 2 or len(low) < 2:
            continue
        gap = fmean(high) - fmean(low)
        error = sqrt(stdev(high) ** 2 / len(high) + stdev(low) ** 2 / len(low))
        score = gap / error if error else 0.0
        enough = min(len(high), len(low)) >= MIN_TRADES
        out.append({"signal": name, "high_trades": len(high), "low_trades": len(low),
                    "high_excess_pct": 100 * fmean(high), "low_excess_pct": 100 * fmean(low),
                    "gap_pct": 100 * gap, "t": score,
                    "verdict": "too_few" if not enough else "high_better" if score >= SIGNAL_T
                    else "low_better" if score <= -SIGNAL_T else "no_difference"})
    return sorted(out, key=lambda row: -abs(row["t"]))


def attribution(trades: list[dict], runs: list[dict]) -> dict[str, Any]:
    """Where the trades' results came from. Every group reports its own trade count."""
    if not trades:
        return {"trades": 0}
    ordered = sorted(trades, key=lambda t: t["probability"])
    third = len(ordered) // 3
    confidence = ([] if third == 0 else [
        {"group": "lowest third", **_group(ordered[:third])},
        {"group": "middle third", **_group(ordered[third:len(ordered) - third])},
        {"group": "highest third", **_group(ordered[len(ordered) - third:])},
    ])
    by_symbol: dict[str, list[dict]] = {}
    for trade in trades:
        by_symbol.setdefault(trade["symbol"], []).append(trade)
    symbols = sorted(({"symbol": symbol, "trades": len(rows), "total_net_pct": 100 * sum(t["net"] for t in rows),
                       "excess_pct": _pct(_mean([t["excess"] for t in rows]))} for symbol, rows in by_symbol.items()),
                     key=lambda row: (-row["total_net_pct"], row["symbol"]))
    losses = [t for t in trades if t["net"] < 0]
    all_days = [value for run in runs for value in run["day_market"]]
    return {
        "trades": len(trades),
        "split": {"net_pct": _pct(_mean([t["net"] for t in trades])),
                  "market_pct": _pct(_mean([t["market"] for t in trades])),
                  "selection_pct": _pct(_mean([t["excess"] for t in trades])),
                  "any_day_market_pct": _pct(_mean(all_days))},
        "confidence": confidence,
        "market_days": [{"group": "universe rose", **_group([t for t in trades if t["market"] > 0])},
                        {"group": "universe fell", **_group([t for t in trades if t["market"] <= 0])}],
        "losses": {"trades": len(losses),
                   "universe_also_fell": sum(1 for t in losses if t["market"] < 0),
                   "pick_trailed_universe": sum(1 for t in losses if t["excess"] < 0)},
        "best_symbols": symbols[:3], "worst_symbols": symbols[-3:][::-1] if len(symbols) > 3 else [],
        "signals": _signal_rows(trades), "signal_threshold_t": SIGNAL_T,
        "signals_known_for": sum(1 for t in trades if t["signals"]),
    }


def build_evidence(db) -> dict[str, Any]:
    trades, runs = forward_trades(db)
    excess = [t["excess"] for t in trades]
    half = len(excess) // 2
    scored = [run for run in runs if run["new_trades"]]
    return {
        "status": "ok" if runs else "unavailable",
        "reason": None if runs else "No trained model has stored predictions yet; they are kept from the next training run on.",
        "scope": SCOPE,
        "models": len(runs),
        "from": min((t["date"] for t in trades), default=None) and min(t["date"] for t in trades).date().isoformat(),
        "through": max((t["date"] for t in trades), default=None) and max(t["date"] for t in trades).date().isoformat(),
        "sequential": {
            **sequential_verdict(excess),
            "models_with_trades": len(scored),
            "models_ahead": sum(1 for run in scored if (run["excess_pct"] or 0) > 0),
            "first_half_pct": _pct(_mean(excess[:half])), "second_half_pct": _pct(_mean(excess[half:])) if half else None,
        },
        "attribution": attribution(trades, runs),
    }


_CACHE: dict[tuple, dict] = {}


def decision_evidence(db) -> dict[str, Any]:
    """Cached per process until another model's predictions are stored. Never raises."""
    try:
        # A savepoint: if the table is missing, the caller's transaction must stay usable.
        with db.begin_nested():
            key = db.execute(select(func.count(), func.max(StockModelPredictionFile.created_at)).where(
                StockModelPredictionFile.name == PREDICTION_FILES[0])).one()
            key = (key[0], str(key[1]))
            if key not in _CACHE:
                _CACHE.clear()
                _CACHE[key] = build_evidence(db)
        return _CACHE[key]
    except Exception as error:  # diagnostic only: never break the caller
        return {"status": "unavailable", "scope": SCOPE,
                "reason": f"Stored predictions could not be read ({error.__class__.__name__})"}
