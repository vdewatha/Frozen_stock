"""Which past sessions looked like today, and what followed them?  Research only.

For each session the market is described with numbers that were known at that close: SPY's trend and
momentum, realized volatility, breadth, how far the sectors have spread apart, how tightly they move
together, the drawdown from the one-year high and volume against its own year.  Each number is put
on a common scale using only earlier sessions.

Three ways of finding comparable sessions are checked against the plain average of all earlier
sessions, walking forward through the stored history:

* nearest: the 60 closest earlier sessions by distance (listed as separate episodes at least 20 sessions apart);
* groups: k-means groups, refitted every 21 sessions on earlier data only;
* simple grid: SPY above or below its 200-day average, crossed with low, middle or high volatility.

A comparable session is only used once its own outcome was known on the day of the forecast.

Contract: read-only.  It feeds no signal, gate, size, strategy, holdout or model.  Macroeconomic
series are left out on purpose: they are stored by the month they describe, not the day they were
published, so using them here would let later information in.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import numpy as np
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import MarketPrice, Strategy, StrategySignal

UTC = timezone.utc
BENCHMARK = "SPY"
HORIZONS = (5, 20)
APART = 20                # sessions two comparable sessions must be apart to count as separate episodes
NEAREST, MAX_EPISODES = 60, 15
GROUPS, REFIT = 4, 21
MIN_SCALE = 252           # sessions before a number can be put on the common scale
MIN_PAST = 250            # earlier sessions with a known outcome before a forecast is made
CACHE_SECONDS = 3600
FEATURES = {
    "trend": "SPY against its 200-day average", "momentum_20": "SPY over 20 sessions", "momentum_60": "SPY over 60 sessions",
    "volatility": "20-session volatility", "breadth": "share of the list above its 50-day average",
    "sector_spread": "how far apart the sectors' 20-session returns are", "sector_together": "how closely the sectors move together",
    "drawdown": "distance below the one-year high", "volume": "SPY volume against its own year"}
METHODS = {"nearest": "Nearest sessions", "groups": "Groups of similar sessions", "grid": "Simple grid: trend and volatility"}
SCOPE = ("Research only, from stored daily prices. Each session is described with numbers known at its close and "
         "compared with earlier sessions whose outcome was already known. Outcomes are SPY close to close. It feeds no "
         "signal, gate, size or strategy.")
LIMITS = ("The stored history is a few years, almost all of it one rising market, so there are few truly separate "
          "episodes of any kind. Three methods and two horizons are checked at once. A method that does not beat the "
          "plain average of all earlier sessions should be read as a description of the past, not a forecast.")


def _r(value: Any, digits: int = 4) -> Optional[float]:
    return None if value is None or not math.isfinite(float(value)) else round(float(value), digits)


def _frames(db: Session) -> tuple[pd.DataFrame, pd.Series]:
    from app.services.trading_universe import SECTOR_GROUPS

    symbols = sorted(set(SECTOR_GROUPS) | {BENCHMARK})
    rows = db.execute(
        select(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.close, MarketPrice.adjusted_close, MarketPrice.volume)
        .where(MarketPrice.symbol.in_(symbols))
        .order_by(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.imported_at, MarketPrice.id)).all()
    closes: dict[tuple, float] = {}
    volume: dict = {}
    for symbol, day, close, adjusted, traded in rows:
        value = adjusted if adjusted is not None and float(adjusted) > 0 else close
        if value is None or float(value) <= 0:
            continue
        closes[(day, symbol)] = float(value)
        if symbol == BENCHMARK and traded:
            volume[day] = float(traded)
    if not closes:
        return pd.DataFrame(), pd.Series(dtype=float)
    table = pd.Series(closes).unstack()
    table.index = pd.Index([d for d in table.index])
    return table.sort_index(), pd.Series(volume).sort_index()


def describe(closes: pd.DataFrame, volume: pd.Series) -> pd.DataFrame:
    """One row a session: the nine numbers, each from that session's close and earlier ones only."""
    from app.services.sector_relative import SECTOR_ETFS

    spy = closes[BENCHMARK]
    returns = closes.pct_change(fill_method=None)
    sectors = [s for s in SECTOR_ETFS if s in closes and closes[s].notna().sum() > MIN_SCALE]
    others = [s for s in closes.columns if s != BENCHMARK]
    above = (closes[others] > closes[others].rolling(50, min_periods=50).mean()).where(closes[others].rolling(50, min_periods=50).mean().notna())
    out = pd.DataFrame(index=closes.index)
    out["trend"] = spy / spy.rolling(200, min_periods=200).mean() - 1
    out["momentum_20"] = spy / spy.shift(20) - 1
    out["momentum_60"] = spy / spy.shift(60) - 1
    out["volatility"] = returns[BENCHMARK].rolling(20, min_periods=20).std() * math.sqrt(252)
    out["breadth"] = above.mean(axis=1).where(above.notna().sum(axis=1) >= 10)
    if len(sectors) >= 4:
        out["sector_spread"] = (closes[sectors] / closes[sectors].shift(20) - 1).std(axis=1)
        together = []
        values = returns[sectors].to_numpy()
        for i in range(len(closes)):
            window = values[i - 19:i + 1] if i >= 19 else None
            if window is None or np.isnan(window).any() or (window.std(axis=0) == 0).any():
                together.append(np.nan)
                continue
            matrix = np.corrcoef(window, rowvar=False)
            together.append(float(matrix[np.triu_indices(len(sectors), 1)].mean()))
        out["sector_together"] = together
    else:
        out["sector_spread"] = np.nan
        out["sector_together"] = np.nan
    out["drawdown"] = spy / spy.rolling(252, min_periods=126).max() - 1
    traded = volume.reindex(closes.index)
    out["volume"] = traded.rolling(20, min_periods=20).mean() / traded.rolling(252, min_periods=126).mean() - 1
    return out


def scale(raw: pd.DataFrame) -> pd.DataFrame:
    """Each number against its own earlier sessions only (mean and spread up to the day before)."""
    mean = raw.expanding(min_periods=MIN_SCALE).mean().shift(1)
    spread = raw.expanding(min_periods=MIN_SCALE).std().shift(1)
    return ((raw - mean) / spread.where(spread > 0)).clip(-4, 4)


def episodes(order: np.ndarray, limit: int = MAX_EPISODES) -> list[int]:
    """From positions sorted nearest first, keep those at least APART sessions from every one kept."""
    kept: list[int] = []
    for position in order:
        if all(abs(int(position) - other) >= APART for other in kept):
            kept.append(int(position))
            if len(kept) == limit:
                break
    return kept


def _fit_groups(z: np.ndarray) -> np.ndarray:
    """k-means with a fixed start (sessions spread evenly along the first number, sorted): repeatable."""
    order = np.argsort(z[:, 0], kind="stable")
    centres = z[order[np.linspace(0, len(order) - 1, GROUPS).astype(int)]].copy()
    for _ in range(25):
        nearest = np.argmin(((z[:, None, :] - centres[None]) ** 2).sum(axis=2), axis=1)
        fresh = np.array([z[nearest == g].mean(axis=0) if (nearest == g).any() else centres[g] for g in range(GROUPS)])
        if np.allclose(fresh, centres):
            break
        centres = fresh
    return centres


def _t(values: np.ndarray) -> Optional[float]:
    if len(values) < 3 or values.std(ddof=1) == 0:
        return None
    return float(values.mean() / values.std(ddof=1) * math.sqrt(len(values)))


def build(db: Session, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    base = {"scope": SCOPE, "limits": LIMITS, "research_only": True, "generated_at": now.isoformat(),
            "features": FEATURES, "methods": METHODS, "horizons": list(HORIZONS)}
    closes, volume = _frames(db)
    if closes.empty or BENCHMARK not in closes or closes[BENCHMARK].notna().sum() < MIN_SCALE + MIN_PAST + 260:
        return {**base, "status": "not enough history", "today": None, "validation": [], "episodes": []}
    closes = closes[closes[BENCHMARK].notna()]
    raw = describe(closes, volume)
    raw = raw.astype(float)
    everything = scale(raw[list(FEATURES)])
    # a number with no stored data behind it, or one that never moves, is left out and named as left out
    used = [name for name in FEATURES if everything[name].notna().sum() > MIN_PAST + 2 * APART]
    ready = everything[used].dropna()
    if len(ready) < MIN_PAST + 2 * APART:
        return {**base, "status": "not enough history", "today": None, "validation": [], "episodes": []}
    days = list(ready.index)
    points = ready.to_numpy()
    spy = closes[BENCHMARK].reindex(closes.index)
    place = {day: i for i, day in enumerate(closes.index)}
    prices = spy.to_numpy()
    at = np.array([place[day] for day in days])          # position of each described session in the price series
    trend_up = raw.loc[days, "trend"].to_numpy() > 0
    volatility = raw.loc[days, "volatility"].to_numpy()

    def outcome(i: int, horizon: int) -> Optional[float]:
        end = at[i] + horizon
        return None if end >= len(prices) else float(prices[end] / prices[at[i]] - 1)

    def known(i: int, horizon: int) -> np.ndarray:
        """Earlier described sessions whose outcome over ``horizon`` was known at session i's close."""
        return np.flatnonzero(at[:i] + horizon <= at[i])

    centres_at: dict[int, np.ndarray] = {}

    def comparable(i: int, horizon: int) -> dict[str, np.ndarray]:
        past = known(i, horizon)
        if len(past) < MIN_PAST:
            return {}
        distance = np.sqrt(((points[past] - points[i]) ** 2).sum(axis=1))
        nearest = past[np.argsort(distance, kind="stable")[:NEAREST]]
        fit = (i // REFIT) * REFIT
        if fit not in centres_at:
            centres_at[fit] = _fit_groups(points[:fit]) if fit >= MIN_PAST else None
        centres = centres_at[fit]
        if centres is not None:
            label = lambda rows: np.argmin(((rows[:, None, :] - centres[None]) ** 2).sum(axis=2), axis=1)  # noqa: E731
            same_group = past[label(points[past]) == label(points[i:i + 1])[0]]
        else:
            same_group = np.array([], dtype=int)
        low, high = np.quantile(volatility[:i], [1 / 3, 2 / 3])
        band = lambda v: np.where(v <= low, 0, np.where(v <= high, 1, 2))  # noqa: E731
        same_cell = past[(trend_up[past] == trend_up[i]) & (band(volatility[past]) == band(volatility[i:i + 1])[0])]
        return {"nearest": nearest, "groups": same_group, "grid": same_cell, "all": past}

    validation = []
    for horizon in HORIZONS:
        errors: dict[str, list[float]] = {name: [] for name in (*METHODS, "all")}
        below = {"nearest": 0, "all": 0}
        tested = 0
        for i in range(0, len(days), horizon):
            real = outcome(i, horizon)
            sets = comparable(i, horizon) if real is not None else {}
            if not sets or any(len(sets[name]) < 5 for name in METHODS):
                continue
            tested += 1
            for name, members in sets.items():
                values = np.array([outcome(j, horizon) for j in members])
                errors[name].append((real - values.mean()) ** 2)
                if name in below:
                    below[name] += real < np.quantile(values, 0.1)
        plain = np.array(errors["all"])
        for name, label in METHODS.items():
            own = np.array(errors[name])
            gain = plain - own if tested else np.array([])
            t = _t(gain)
            validation.append({
                "method": name, "label": label, "horizon": horizon, "forecasts": tested,
                "skill": _r(1 - own.mean() / plain.mean(), 3) if tested and plain.mean() > 0 else None, "t": _r(t, 2),
                "verdict": ("too few forecasts" if tested < 20 else "better than the plain average" if t is not None and t >= 2.6
                            else "worse than the plain average" if t is not None and t <= -2.6 else "no better than the plain average"),
                **({"below_low_estimate_share": _r(below["nearest"] / tested, 3) if tested else None,
                    "plain_below_low_estimate_share": _r(below["all"] / tested, 3) if tested else None} if name == "nearest" else {})})

    today = len(days) - 1
    reading = {name: _r(raw.loc[days[today], name]) for name in used}
    scaled = {name: _r(value, 2) for name, value in zip(used, points[today])}
    standout = sorted(used, key=lambda name: -abs(scaled[name] or 0))[:3]
    summary: dict[str, Any] = {"session": str(days[today]), "numbers": reading, "against_own_history": scaled,
                               "stands_out": [{"name": name, "what": FEATURES[name], "scaled": scaled[name]} for name in standout],
                               "outlook": {}}
    listed: list[dict] = []
    sector_after: dict[str, float] = {}
    for horizon in HORIZONS:
        sets = comparable(today, horizon)
        if not sets:
            continue
        block = {}
        for name in (*METHODS, "all"):
            members = sets[name]
            values = np.array([outcome(j, horizon) for j in members]) if len(members) else np.array([])
            separate = len(episodes(members if name == "nearest" else np.array(sorted(members, reverse=True)), limit=10_000)) if len(members) else 0
            block[name] = {"sessions": int(len(members)), "separate_episodes": separate,
                           "mean": _r(values.mean()) if len(values) else None, "median": _r(np.median(values)) if len(values) else None,
                           "low": _r(np.quantile(values, 0.1)) if len(values) else None,
                           "high": _r(np.quantile(values, 0.9)) if len(values) else None,
                           "worst": _r(values.min()) if len(values) else None,
                           "up_share": _r(float((values > 0).mean()), 3) if len(values) else None}
        summary["outlook"][str(horizon)] = block
        if horizon == HORIZONS[-1]:
            apart = np.array(episodes(sets["nearest"]), dtype=int)
            distance = np.sqrt(((points[apart] - points[today]) ** 2).sum(axis=1)) if len(apart) else []
            for j, gap in zip(apart, distance):
                path = prices[at[j]:at[j] + horizon + 1]
                listed.append({"session": str(days[j]), "distance": _r(gap, 2),
                               "after": {str(h): _r(outcome(j, h)) for h in HORIZONS},
                               "worst_on_the_way": _r(path.min() / path[0] - 1),
                               "numbers": {name: _r(raw.loc[days[j], name]) for name in standout}})
            from app.services.sector_relative import SECTOR_ETFS
            from app.services.trading_universe import SECTOR_NAMES
            for etf in SECTOR_ETFS:
                if etf not in closes:
                    continue
                series = closes[etf].to_numpy()
                moves = [series[at[j] + horizon] / series[at[j]] - 1 - outcome(j, horizon) for j in apart
                         if at[j] + horizon < len(series) and np.isfinite(series[at[j]]) and np.isfinite(series[at[j] + horizon])]
                if len(moves) >= 3:
                    sector_after[SECTOR_NAMES.get(etf, etf)] = _r(float(np.mean(moves)))
    strategies = _strategies(db, closes, [row["session"] for row in listed])
    return {**base, "status": "ok", "today": summary, "validation": validation, "episodes": listed,
            "sectors_after": dict(sorted(sector_after.items(), key=lambda kv: -(kv[1] or 0))),
            "strategies": strategies, "numbers_used": used, "numbers_left_out": [name for name in FEATURES if name not in used],
            "history": {"first": str(days[0]), "last": str(days[-1]), "described_sessions": len(days),
                        "stored_first": str(closes.index[0])}}


def _strategies(db: Session, closes: pd.DataFrame, sessions: list[str]) -> dict[str, Any]:
    """What the strategies' recorded BUYs did after the comparable sessions, where any were recorded then."""
    if not sessions:
        return {"episodes_with_signals": 0, "rows": []}
    names = {s.id: s.name for s in db.execute(select(Strategy)).scalars()}
    rows: list[tuple] = []
    for session in sorted(set(sessions)):
        # One range per session on (strategy, time), which is indexed.  Comparing date(signal_time) with
        # text works on SQLite only: Postgres refuses it, and it would read every stored signal.
        start = datetime.fromisoformat(session[:10])
        found = db.execute(select(StrategySignal.strategy_id, StrategySignal.symbol)
                           .where(StrategySignal.strategy_id.in_(list(names)), StrategySignal.action == "BUY",
                                  StrategySignal.signal_time >= start, StrategySignal.signal_time < start + timedelta(days=1))
                           .group_by(StrategySignal.strategy_id, StrategySignal.symbol)).all() if names else []
        rows.extend((strategy_id, symbol, session[:10]) for strategy_id, symbol in found)
    if not rows:
        return {"episodes_with_signals": 0, "rows": []}
    index = {str(d): i for i, d in enumerate(closes.index)}
    results: dict[str, list[float]] = {}
    for strategy_id, symbol, d in rows:
        i = index.get(str(d)[:10])
        if i is None or symbol not in closes or i + HORIZONS[0] >= len(closes):
            continue
        start, end = closes[symbol].iloc[i], closes[symbol].iloc[i + HORIZONS[0]]
        if np.isfinite(start) and np.isfinite(end):
            results.setdefault(names.get(strategy_id, "Unattributed"), []).append(float(end / start - 1))
    return {"episodes_with_signals": len({str(d)[:10] for _, _, d in rows}),
            "rows": sorted(({"name": name, "buys": len(values), "mean": _r(float(np.mean(values)))} for name, values in results.items()),
                           key=lambda r: -r["buys"])}


_CACHE: dict[str, tuple[float, dict]] = {}


def similarity_view(db: Session) -> dict[str, Any]:
    """``GET /stock-paper/market-similarity``. Cached for an hour: daily prices move once a day."""
    held = _CACHE.get("view")
    if held and time.monotonic() - held[0] < CACHE_SECONDS:
        return held[1]
    try:
        result = build(db)
    except Exception as error:  # a report: never break the page that shows it
        return {"status": "unavailable", "scope": SCOPE, "limits": LIMITS, "research_only": True, "today": None,
                "validation": [], "episodes": [], "reason": f"The comparison could not be calculated ({error.__class__.__name__})"}
    _CACHE["view"] = (time.monotonic(), result)
    return result
