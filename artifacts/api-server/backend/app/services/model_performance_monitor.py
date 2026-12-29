"""Has the model's forecasting got worse?  Read from whole prediction sessions.

The check this replaces took the newest 180 scored predictions and compared
rows 1-30 with rows 31-120.  About forty stocks are predicted a session, so
its "recent" window was part of one session and its "baseline" the rest of
that session and the two before it: one market move, read as decay.  It also
pooled the 1, 5 and 20 session horizons, and the monitor that calls it counted
the same reading again every five minutes until it was "persistent".

Here the unit of evidence is a session, and the comparison is made:

* per horizon, and never across a change in the set of models that produced
  the predictions (the only model identity a prediction records);
* on the same stocks in both windows;
* between windows that share no session and are separated by one horizon, so
  no outcome is counted on both sides;
* on periods of one horizon each, because predictions made on neighbouring
  sessions share most of their outcome and stocks move together: forty stocks
  over five sessions of a five-session horizon are one observation, not 200;
* against the spread of those periods: a difference counts only when it is
  beyond the threshold and beyond what the periods' own variation explains.

The thresholds are the ones the old check used.  Nothing here trades, trains,
or reads a holdout: it reads scored predictions that are already stored.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from math import ceil, sqrt
from statistics import mean
from typing import Iterable, Sequence

THRESHOLDS = {
    "warning_brier_degradation": 0.05, "breach_brier_degradation": 0.10,
    "warning_hit_rate_drop": -0.10, "breach_hit_rate_drop": -0.15,
}
# A period is one horizon of sessions.  The recent window is at least three
# periods and at least ten sessions; the baseline is two to four times as long.
MIN_RECENT_PERIODS = 3
MIN_RECENT_SESSIONS = 10
BASELINE_MULTIPLE = (2, 4)
COMPLETE_SHARE = 0.9    # of a session's predictions that must have matured for it to be the newest evidence
PERIOD_SHARE = 0.5      # of a period's sessions that must be usable
UNIVERSE_SHARE = 0.8    # of each window's sessions a stock must appear in
MIN_SYMBOLS = 10
CONFIDENCE = "97.5% one-sided"
# Student's t, 97.5% one-sided, by degrees of freedom.
T_CRITICAL = ((1, 12.706), (2, 4.303), (3, 3.182), (4, 2.776), (5, 2.571), (6, 2.447), (7, 2.365), (8, 2.306),
              (9, 2.262), (10, 2.228), (12, 2.179), (15, 2.131), (20, 2.086), (30, 2.042), (60, 2.000))
LOOKBACK_DAYS = 540     # calendar days of predictions read: the 20-session horizon needs 200 sessions
ORDER = {"breach": 3, "warning": 2, "clear": 1, "unknown": 0}


@dataclass(frozen=True)
class Prediction:
    id: int
    symbol: str
    day: date
    horizon: int
    source: str
    models: str
    probability: float
    realized: bool
    up: bool | None
    brier: float | None


def t_critical(df: int) -> float:
    """Largest tabulated value at or below ``df``: the stricter side between table rows."""
    best = T_CRITICAL[0][1]
    for known, value in T_CRITICAL:
        if known <= df:
            best = value
    return best


def window_sizes(horizon: int) -> dict:
    periods = max(MIN_RECENT_PERIODS, ceil(MIN_RECENT_SESSIONS / horizon))
    return {
        "period_sessions": horizon, "recent_periods": periods, "gap_sessions": horizon,
        "min_baseline_periods": periods * BASELINE_MULTIPLE[0], "max_baseline_periods": periods * BASELINE_MULTIPLE[1],
        # sessions of predictions needed before the first reading, counting the wait for the newest to mature
        "sessions_needed": horizon * (periods * (1 + BASELINE_MULTIPLE[0]) + 1) + horizon,
    }


def _one_per_stock(rows: Sequence[Prediction]) -> list[Prediction]:
    """A stock predicted from two price sources on one session counts once: the usual source wins."""
    usual = Counter(row.source for row in rows)
    kept: dict[tuple[str, date], Prediction] = {}
    for row in sorted(rows, key=lambda r: (-usual[r.source], r.id)):
        kept.setdefault((row.symbol, row.day), row)
    return list(kept.values())


def _periods(days: Sequence[date], length: int, count: int) -> list[list[date]]:
    """``count`` runs of ``length`` sessions, newest first, ending at the end of ``days``."""
    out = []
    for index in range(count):
        stop = len(days) - index * length
        start = stop - length
        if start < 0:
            break
        out.append(list(days[start:stop]))
    return out


def _side(periods: list[list[date]], usable: dict[date, list[Prediction]], universe: set[str]) -> dict:
    """Period means of the hit rate and the Brier score over the comparable stocks."""
    hits, briers, sessions, predictions = [], [], [], 0
    for period in periods:
        day_hits, day_briers = [], []
        for day in period:
            rows = [row for row in usable.get(day, ()) if row.symbol in universe]
            if len(rows) < MIN_SYMBOLS:
                continue
            day_hits.append(mean(float(bool(row.up) == (row.probability >= 0.5)) for row in rows))
            day_briers.append(mean(float(row.brier) for row in rows))
            sessions.append(day)
            predictions += len(rows)
        if len(day_hits) >= max(1, ceil(len(period) * PERIOD_SHARE)):
            hits.append(mean(day_hits))
            briers.append(mean(day_briers))
    return {"hits": hits, "briers": briers, "sessions": sorted(sessions), "predictions": predictions}


def _noise(recent: Sequence[float], baseline: Sequence[float]) -> tuple[float, int]:
    """Standard error of the difference of the two means, from the periods' pooled spread."""
    df = len(recent) + len(baseline) - 2
    spread = sum((x - mean(recent)) ** 2 for x in recent) + sum((x - mean(baseline)) ** 2 for x in baseline)
    return sqrt(spread / df * (1 / len(recent) + 1 / len(baseline))), df


def _verdict(worse_by: float, warning: float, breach: float, error: float, needed: float) -> str:
    """``worse_by`` is positive when the recent window is worse."""
    beyond_noise = worse_by > 0 and (error == 0 or worse_by / error >= needed)
    if worse_by >= breach and beyond_noise:
        return "breach"
    if worse_by >= warning and beyond_noise:
        return "warning"
    return "clear"


def evaluate_horizon(rows: Sequence[Prediction], horizon: int) -> dict:
    """One horizon's reading.  ``status`` is unknown until both windows hold enough periods."""
    sizes = window_sizes(horizon)
    reading: dict = {"horizon_days": horizon, "status": "unknown", "windows": sizes, "thresholds": THRESHOLDS,
                     "confidence": CONFIDENCE}
    rows = _one_per_stock([row for row in rows if row.horizon == horizon])
    by_day: dict[date, list[Prediction]] = defaultdict(list)
    for row in rows:
        by_day[row.day].append(row)
    days = sorted(by_day)
    # The newest evidence is the newest session whose predictions have matured.  Predictions of one horizon
    # mature in date order, so anything still unscored in an earlier session never will be (its prices are
    # missing): that session is read from what it has.
    whole = [day for day in days if sum(r.realized for r in by_day[day]) >= COMPLETE_SHARE * len(by_day[day])]
    reading["sessions_with_predictions"] = len(days)
    if not whole:
        reading["sessions_matured"] = 0
        reading["reason"] = "No session of predictions has matured yet."
        return reading
    last = days.index(whole[-1])
    complete = days[: last + 1]
    reading["evidence_through"] = whole[-1].isoformat()
    # Never compare across a change in the models that made the predictions.
    models = {day: Counter(r.models for r in by_day[day]).most_common(1)[0][0] for day in days[: last + 1]}
    first = last
    while first > 0 and models[days[first - 1]] == models[days[last]]:
        first -= 1
    span = days[first: last + 1]
    reading["models"] = models[days[last]]
    reading["sessions_since_model_change"] = len(span)
    length, wanted = sizes["period_sessions"], sizes["recent_periods"]
    recent_days = span[max(0, len(span) - length * wanted):]
    before_gap = span[: max(0, len(span) - length * wanted - sizes["gap_sessions"])]
    recent_periods = _periods(recent_days, length, wanted)
    baseline_periods = _periods(before_gap, length, sizes["max_baseline_periods"])
    # A session with fewer scored stocks than a reading needs is not evidence: it keeps its place in the
    # calendar (so the gap stays a full horizon) and is left out of every count.
    usable = {day: rows_ for day in complete
              if len(rows_ := [r for r in by_day[day] if r.realized and r.up is not None and r.brier is not None]) >= MIN_SYMBOLS}
    reading["sessions_matured"] = sum(1 for day in span if day in usable)
    short = (f"Needs {sizes['sessions_needed']} sessions of predictions under one set of models "
             f"({wanted} recent periods of {length}, a gap of {sizes['gap_sessions']}, "
             f"{sizes['min_baseline_periods']} baseline periods); {reading['sessions_matured']} matured so far "
             f"with at least {MIN_SYMBOLS} stocks.")
    if len(recent_periods) < wanted or len(baseline_periods) < sizes["min_baseline_periods"]:
        reading["reason"] = short
        return reading

    def seen(periods: list[list[date]]) -> Counter:
        counts: Counter = Counter()
        for period in periods:
            for day in period:
                counts.update({row.symbol for row in usable.get(day, ())})
        return counts

    def enough(periods: list[list[date]]) -> set[str]:
        sessions = sum(1 for period in periods for day in period if day in usable)
        return {symbol for symbol, count in seen(periods).items() if sessions and count >= UNIVERSE_SHARE * sessions}

    universe = enough(recent_periods) & enough(baseline_periods)
    reading["comparable_stocks"] = len(universe)
    if len(universe) < MIN_SYMBOLS:
        reading["reason"] = f"Only {len(universe)} stocks were predicted through both windows; {MIN_SYMBOLS} are needed."
        return reading
    recent, baseline = _side(recent_periods, usable, universe), _side(baseline_periods, usable, universe)
    if len(recent["hits"]) < wanted or len(baseline["hits"]) < sizes["min_baseline_periods"]:
        reading["reason"] = short + " Some periods have too few matured sessions."
        return reading
    hit_error, df = _noise(recent["hits"], baseline["hits"])
    brier_error, _ = _noise(recent["briers"], baseline["briers"])
    needed = t_critical(df)
    hit_delta = mean(recent["hits"]) - mean(baseline["hits"])
    brier_delta = mean(recent["briers"]) - mean(baseline["briers"])
    by_hit = _verdict(-hit_delta, -THRESHOLDS["warning_hit_rate_drop"], -THRESHOLDS["breach_hit_rate_drop"], hit_error, needed)
    by_brier = _verdict(brier_delta, THRESHOLDS["warning_brier_degradation"], THRESHOLDS["breach_brier_degradation"],
                        brier_error, needed)
    status = max((by_hit, by_brier), key=ORDER.__getitem__)

    def window(side: dict) -> dict:
        return {"hit_rate": round(mean(side["hits"]), 6), "brier": round(mean(side["briers"]), 6),
                "periods": len(side["hits"]), "sessions": len(side["sessions"]), "predictions": side["predictions"],
                "first_session": side["sessions"][0].isoformat(), "last_session": side["sessions"][-1].isoformat()}

    reading.update({
        "status": status, "tripped": [name for name, verdict in (("hit_rate", by_hit), ("brier", by_brier)) if verdict == status and status != "clear"],
        "recent": window(recent), "baseline": window(baseline),
        "hit_rate_delta": round(hit_delta, 6), "brier_degradation": round(brier_delta, 6),
        # the smallest change the periods' own variation would let through
        "hit_rate_noise": round(hit_error * needed, 6), "brier_noise": round(brier_error * needed, 6),
        "degrees_of_freedom": df, "t_required": needed,
        "hit_rate_t": round(-hit_delta / hit_error, 3) if hit_error else None,
        "brier_t": round(brier_delta / brier_error, 3) if brier_error else None,
    })
    return reading


def evaluate(rows: Iterable[Prediction]) -> dict:
    """Every horizon's reading, the worst status, and the evidence the reading rests on."""
    rows = list(rows)
    horizons = [evaluate_horizon(rows, horizon) for horizon in sorted({row.horizon for row in rows})]
    judged = [reading for reading in horizons if reading["status"] != "unknown"]
    status = max((reading["status"] for reading in judged), key=ORDER.__getitem__) if judged else "unknown"
    # New evidence is a newly matured session in a judged horizon: nothing else changes this key.
    key = "|".join(f"{reading['horizon_days']}d:{reading['evidence_through']}" for reading in judged)
    return {"status": status, "horizons": horizons, "evidence_key": key or None,
            "worst": max(judged, key=lambda reading: ORDER[reading["status"]]) if judged else None}


# ------------------------------------------------------------------ database

_cache: dict = {}


def read_predictions(db, today: date | None = None) -> list[Prediction]:
    from sqlalchemy import select

    from app.models import ModelPrediction

    since = (today or date.today()) - timedelta(days=LOOKBACK_DAYS)
    found = db.execute(
        select(ModelPrediction.id, ModelPrediction.symbol, ModelPrediction.prediction_date, ModelPrediction.horizon_days,
               ModelPrediction.source, ModelPrediction.probabilities_by_model, ModelPrediction.probability_up,
               ModelPrediction.is_realized, ModelPrediction.realized_up, ModelPrediction.brier_score)
        .where(ModelPrediction.prediction_date >= since)
    ).all()
    return [Prediction(row[0], row[1], row[2], int(row[3]), row[4], ",".join(sorted(row[5] or {})), float(row[6]),
                       bool(row[7]), row[8], float(row[9]) if row[9] is not None else None) for row in found]


def performance_reading(db, today: date | None = None) -> dict:
    """The reading for the monitor.  Re-read only when the stored predictions changed."""
    from sqlalchemy import func, select

    from app.models import ModelPrediction

    stamp = tuple(db.execute(select(
        func.count(ModelPrediction.id), func.max(ModelPrediction.id),
        func.sum(func.coalesce(ModelPrediction.brier_score, 0)),
    )).one())
    bind = id(db.get_bind())
    if _cache.get("stamp") != (bind, stamp, today):
        _cache.update(stamp=(bind, stamp, today), reading=evaluate(read_predictions(db, today)))
    return _cache["reading"]
