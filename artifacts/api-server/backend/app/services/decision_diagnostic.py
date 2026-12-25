"""Did the model choose better trades than a fair alternative?

Read-only diagnostic over the holdout predictions a training run already
stored (``final_holdout_predictions.csv``).  Nothing is fitted or scored
again, no manifest changes, and nothing here is a gate: admission and
promotion keep using the stored model and baseline figures.

The stored baseline gives every stock the same probability, so its one
position at a time lands on whichever symbol sorts first.  That is one stock,
not a market.  Two fairer questions are answered here, both on the model's
own trade days, same entry, same holding period, same modeled costs:

* ``vs_market``: the model's pick minus the equal-weight average of every
  stock it could have bought that day.
* ``differing``: on the days the model picked a different stock from the
  baseline rule, the model's pick minus the baseline's pick.  Days where both
  pick the same stock carry no information and are only counted.

``timing`` shows whether the days the model chose to trade were better days
for the whole universe than an average holdout day.
"""
from __future__ import annotations

from math import sqrt
from pathlib import Path
from statistics import fmean, stdev
from typing import Any

import pandas as pd

MIN_PAIRS = 30
SCOPE = ("Diagnostic only. Computed from the stored holdout predictions; "
         "it does not change the model, the baseline, or any admission or promotion rule.")


def _summary(values: list[float]) -> dict[str, Any]:
    """Mean with a plain 95% range. A verdict needs MIN_PAIRS pairs and |t| >= 2."""
    count = len(values)
    if not count:
        return {"count": 0, "mean_pct": None, "low_pct": None, "high_pct": None, "verdict": "none"}
    mean = fmean(values)
    error = stdev(values) / sqrt(count) if count > 1 else None
    if error is None or count < MIN_PAIRS:
        verdict = "too_few"
    elif error == 0:
        verdict = "better" if mean > 0 else "worse" if mean < 0 else "no_difference"
    else:
        score = mean / error
        verdict = "better" if score >= 2 else "worse" if score <= -2 else "no_difference"
    return {
        "count": count, "mean_pct": 100 * mean,
        "low_pct": 100 * (mean - 1.96 * error) if error is not None else None,
        "high_pct": 100 * (mean + 1.96 * error) if error is not None else None,
        "verdict": verdict,
    }


def _sequence(rows: pd.DataFrame, column: str, threshold: float) -> list[tuple[pd.Timestamp, str, float]]:
    """The same one-position-at-a-time walk the trainer uses (``_strategy_metrics``)."""
    work = rows.loc[rows[column] >= threshold].sort_values(
        ["date", column, "symbol"], ascending=[True, False, True], kind="mergesort")
    trades, free_after = [], None
    for row in work.itertuples(index=False):
        if free_after is not None and row.date <= free_after:
            continue
        trades.append((row.date, row.symbol, float(row.net_return)))
        free_after = row.label_end
    return trades


def _matches(trades, expected) -> bool:
    if not expected:
        return True
    count = int(expected.get("sample_count", -1))
    mean = fmean(t[2] for t in trades) if trades else 0.0
    return count == len(trades) and abs(mean - float(expected.get("mean_return", 0.0))) < 1e-9


def prepared_rows(rows: pd.DataFrame, horizon_days: int):
    """Stored predictions as one row per stock and day with each row's exit date, or (None, why not)."""
    need = {"date", "symbol", "net_return", "probability", "baseline"}
    if not need.issubset(rows.columns) or rows.empty or horizon_days < 1:
        return None, "Stored holdout predictions are incomplete"
    rows = rows[sorted(need)].copy()
    rows["date"] = pd.to_datetime(rows.date, utc=True, errors="coerce")
    if rows.date.isna().any() or rows.duplicated(["date", "symbol"]).any():
        return None, "Stored holdout predictions are not one row per stock and day"
    rows = rows.sort_values(["symbol", "date"], kind="mergesort").reset_index(drop=True)
    # A position opened on a row is held until that stock's row horizon+1 later.
    # Rows too near the end of the holdout exit after it, so nothing follows them.
    rows["label_end"] = rows.groupby("symbol").date.shift(-(horizon_days + 1)).fillna(pd.Timestamp.max.tz_localize("UTC"))
    return rows, None


def decision_diagnostic(rows: pd.DataFrame, *, horizon_days: int, threshold: float = 0.5,
                        expected_model: dict | None = None,
                        expected_baseline: dict | None = None) -> dict[str, Any]:
    """Compare the model's holdout trades with fair same-day alternatives.

    ``rows`` needs date, symbol, net_return, probability and baseline.  When the
    manifest's own trade counts and means are passed they must be reproduced
    exactly, otherwise nothing is reported: a diagnostic that walks a different
    trade sequence from the trainer would mislead.
    """
    rows, reason = prepared_rows(rows, horizon_days)
    if rows is None:
        return {"status": "unavailable", "reason": reason, "scope": SCOPE}

    model = _sequence(rows, "probability", threshold)
    baseline = _sequence(rows, "baseline", threshold)
    if not _matches(model, expected_model) or not _matches(baseline, expected_baseline):
        return {"status": "unavailable", "scope": SCOPE,
                "reason": "The stored trade figures could not be reproduced from the stored predictions"}

    market = rows.groupby("date").net_return.mean()
    by_day = {day: frame for day, frame in rows.groupby("date")}
    versus_market, paired, same = [], [], 0
    for day, symbol, result in model:
        versus_market.append(result - float(market[day]))
        candidates = by_day[day]
        candidates = candidates.loc[candidates.baseline >= threshold].sort_values(
            ["baseline", "symbol"], ascending=[False, True], kind="mergesort")
        if candidates.empty:
            continue
        other = candidates.iloc[0]
        if other.symbol == symbol:
            same += 1
        else:
            paired.append(result - float(other.net_return))

    # Always invested, equal weight across the universe, one holding period at a time.
    days = list(market.index)
    always, index = [], 0
    while index < len(days):
        always.append(float(market.iloc[index]))
        index += horizon_days + 1
    trade_days = [float(market[day]) for day, _, _ in model]
    return {
        "status": "ok", "scope": SCOPE,
        "model_trades": len(model), "baseline_trades": len(baseline),
        "universe_size": int(rows.symbol.nunique()), "holdout_days": len(days),
        "vs_market": _summary(versus_market),
        "differing": {"same_pick": same, **_summary(paired)},
        "market": {"trades": len(always), "mean_pct": 100 * fmean(always) if always else None},
        "timing": {"trade_day_market_pct": 100 * fmean(trade_days) if trade_days else None,
                   "any_day_market_pct": 100 * float(market.mean())},
        "minimum_pairs_for_verdict": MIN_PAIRS,
    }


def diagnostic_for_artifact(artifact_path: str | Path, manifest: dict, db=None) -> dict[str, Any]:
    """Run the diagnostic for one stored model. Never raises: a missing file is reported."""
    try:
        from app.services.prediction_store import prediction_rows

        rows = prediction_rows(db, manifest.get("run_id"), artifact_path,
                               usecols=["date", "symbol", "net_return", "probability", "baseline"])
        return decision_diagnostic(
            rows, horizon_days=int(manifest["horizon_days"]),
            expected_model=manifest["final_holdout_metrics"]["cost_aware_nonoverlapping_returns"],
            expected_baseline=manifest["final_holdout_baseline"]["cost_aware_nonoverlapping_returns"],
        )
    except Exception as error:  # diagnostic only: never break the caller
        return {"status": "unavailable", "scope": SCOPE,
                "reason": f"Stored holdout predictions could not be read ({error.__class__.__name__})"}
