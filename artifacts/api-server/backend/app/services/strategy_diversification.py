"""How many independent strategies are there?  A read-only audit of the recorded signals.

Having several strategies is not the same as having several ways of making money.  Every strategy's
signals are already recorded each cycle (``strategy_signals``), shadow ones included, so this compares
what the strategies actually did: which stock-days each one said BUY on, how the same simple
hypothetical trade from those BUYs would have paid, which sectors and indicators they share and how
much each leans on the market's direction.

One hypothetical trade is used for every strategy so that they can be compared: in at the next
session's open, out at the close five sessions on, 25 basis points for the round trip.  It is not
any strategy's own exit and not a paper result.

Contract: read-only.  Nothing here disables, promotes, resizes or changes a strategy, an order, a
holdout or a model.  The window is short and the stocks move together: every figure is description.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import MarketPrice, ResearchLabReport, Strategy, StrategySignal

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
HOLD = 5
COST = 0.0025
BENCHMARK = "SPY"
DEFAULT_DAYS, MAX_DAYS = 120, 250
MIN_BUYS = 5              # fewer BUY stock-days than this: listed, not compared
MIN_DAYS = 20             # days two strategies must both be recorded on before a correlation is given
CLUSTER_AT = 0.5          # similarity at which two strategies are put in one group
DUPLICATE_OVERLAP, DUPLICATE_CORRELATION = 0.5, 0.8
COMPLEMENT_OVERLAP, COMPLEMENT_CORRELATION = 0.1, 0.2
BOOTSTRAPS = 200
CACHE_SECONDS = 1800
WINDOWS = (60, 120, 250)  # the windows the screen offers; the overnight cycle calculates all three
LIVE_SIGNALS = 300_000    # above this many stored signals the comparison is left to the overnight cycle
WAITING = ("This comparison reads every recorded signal, which takes minutes on the full record, so the overnight "
           "research cycle calculates it after each close. The first reading appears after the next cycle.")
BOOKKEEPING = {"source", "execution_observation", "feed", "stock_paper", "research_only", "gate_readings",
               "meta_label", "exploration", "protections", "decision_price", "reason_code"}
SCOPE = ("Research only, from the signals each strategy recorded. One hypothetical trade is applied to every "
         "strategy so they can be compared: in at the next open, out at the close five sessions on, 25 basis "
         "points for the round trip. It is not any strategy's own exit and not a paper result. Nothing here "
         "disables, promotes or resizes a strategy.")
LIMITS = ("The window is a few months and the stocks move together, so a correlation here rests on few "
          "independent periods. Two strategies that rarely fire on the same days cannot be compared at all. "
          "The contribution figures split the window in two halves in date order; a sign that holds in both "
          "halves is weak evidence, a sign in one is none.")


def _day(value: Any) -> str:
    return str(value)[:10]


def _corr(a: np.ndarray, b: np.ndarray) -> Optional[float]:
    if len(a) < 3 or np.std(a) == 0 or np.std(b) == 0:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def _round(value: Optional[float], digits: int = 3) -> Optional[float]:
    return None if value is None or not math.isfinite(value) else round(float(value), digits)


def _prices(db: Session, symbols: list[str], first: date) -> dict[str, dict[str, tuple[float, float]]]:
    """(open, close) by symbol and day, one row a day: the most recently imported source wins."""
    rows = db.execute(
        select(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.open, MarketPrice.close,
               MarketPrice.adjusted_close, MarketPrice.imported_at, MarketPrice.id)
        .where(MarketPrice.symbol.in_(symbols), MarketPrice.price_date >= first)
        .order_by(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.imported_at, MarketPrice.id)).all()
    out: dict[str, dict[str, tuple[float, float]]] = {}
    for symbol, day, open_, close, adjusted, _imported, _id in rows:
        if open_ is None or close is None or float(open_) <= 0 or float(close) <= 0:
            continue
        scale = float(adjusted) / float(close) if adjusted is not None and float(adjusted) > 0 else 1.0
        out.setdefault(symbol, {})[_day(day)] = (float(open_) * scale, float(close) * scale)
    return out


def _effective(matrix: np.ndarray) -> Optional[float]:
    """Participation ratio of the correlation matrix's eigenvalues: 1 = one bet, n = n unrelated bets."""
    if matrix.shape[1] < 2:
        return None
    keep = np.std(matrix, axis=0) > 0
    if keep.sum() < 2:
        return None
    values = np.clip(np.linalg.eigvalsh(np.corrcoef(matrix[:, keep], rowvar=False)), 0, None)
    return float(values.sum() ** 2 / (values ** 2).sum()) if (values ** 2).sum() > 0 else None


def _clusters(names: list[str], similarity: dict[tuple[str, str], Optional[float]]) -> list[list[str]]:
    """Average-linkage grouping: two groups join while their mean similarity is at least CLUSTER_AT."""
    groups = [[name] for name in names]

    def between(left: list[str], right: list[str]) -> float:
        values = [similarity.get((a, b)) for a in left for b in right]
        return float(np.mean([v if v is not None else 0.0 for v in values]))

    while len(groups) > 1:
        best, pair = CLUSTER_AT, None
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                value = between(groups[i], groups[j])
                if value >= best:
                    best, pair = value, (i, j)
        if pair is None:
            break
        i, j = pair
        groups[i] = sorted(groups[i] + groups[j])
        del groups[j]
    return sorted(groups, key=lambda g: (-len(g), g[0]))


def _first(now: datetime, days: int) -> datetime:
    return (now - timedelta(days=int(days * 1.5) + 10)).replace(tzinfo=None)


def signal_rows(db: Session, strategy_ids: list[int], first: datetime) -> list[tuple]:
    """One row per strategy, stock and day since ``first``, with whether a BUY was recorded.  The slow read:
    on the full record it groups millions of signals, so it runs once a cycle and never per window."""
    day_column = func.date(StrategySignal.signal_time)
    return db.execute(
        select(StrategySignal.strategy_id, StrategySignal.symbol, day_column,
               func.max(case((StrategySignal.action == "BUY", 1), else_=0)))
        .where(StrategySignal.strategy_id.in_(strategy_ids), StrategySignal.signal_time >= first)
        .group_by(StrategySignal.strategy_id, StrategySignal.symbol, day_column)).all()


def _pack(rows: list[tuple], first: date, last: date) -> dict:
    """The answers for the finished days ``first`` to ``last``: who was recorded on what, and where it said BUY."""
    days: dict[str, dict] = {}
    for strategy_id, symbol, d, bought in rows:
        if first.isoformat() <= _day(d) <= last.isoformat():
            days.setdefault(_day(d), {}).setdefault(str(strategy_id), []).append((symbol, bool(bought)))
    packed = {}
    for d, by_strategy in days.items():
        symbols = sorted({symbol for cells in by_strategy.values() for symbol, _ in cells})
        packed[d] = {"symbols": symbols, "strategies": {
            i: {"missing": sorted(set(symbols) - {symbol for symbol, _ in cells}),
                "buys": sorted(symbol for symbol, bought in cells if bought)} for i, cells in by_strategy.items()}}
    return {"first": first.isoformat(), "last": last.isoformat(), "days": packed}


def _kept_days(db: Session, strategy_ids: list[int], first: date) -> tuple[list[tuple], date]:
    """The rows earlier cycles kept since ``first``, and the first day none of them covers."""
    wanted, rows, covered = set(strategy_ids), {}, set()
    for (part,) in db.execute(select(ResearchLabReport.detail["signal_days"]).order_by(ResearchLabReport.session)):
        for kept in (part or []):
            d = max(date.fromisoformat(kept["first"]), first)
            while d <= date.fromisoformat(kept["last"]):
                covered.add(d)
                d += timedelta(days=1)
            for day, cell in kept["days"].items():
                if day < first.isoformat():
                    continue
                for i, seen in cell["strategies"].items():
                    if int(i) not in wanted:
                        continue
                    missing, buys = set(seen["missing"]), set(seen["buys"])
                    for symbol in cell["symbols"]:
                        if symbol not in missing:
                            rows[(int(i), symbol, day)] = int(symbol in buys)
    start = first
    while start in covered:
        start += timedelta(days=1)
    return [(*key, bought) for key, bought in rows.items() if key[2] < start.isoformat()], start


def build_windows(db: Session, *, now: Optional[datetime] = None, keep: Optional[list] = None) -> dict[str, dict[str, Any]]:
    """Every window the screen offers, from one read of the signals.  Run by the overnight research cycle.

    A finished day never changes, so its answers are read from the earlier cycles' reports and only the days
    after them from the signals.  Reading all 385 days again took 40 GB a night after a year.  ``keep``
    receives the finished days read now, for this cycle's report; nothing is written here.
    """
    now = now or datetime.now(UTC)
    ids = [row.id for row in db.execute(select(Strategy)).scalars()]
    rows: list[tuple] = []
    if ids:
        begin = _first(now, max(WINDOWS))
        # The oldest day starts at the clock time of the run, so it is a part day; it is never kept.
        rows, start = _kept_days(db, ids, begin.date() + timedelta(days=1))
        live = signal_rows(db, ids, datetime(start.year, start.month, start.day))
        rows += live
        last = now.date() - timedelta(days=1)         # today may still get signals
        if keep is not None and start <= last:
            keep.append(_pack(live, start, last))
    return {str(days): build(db, now=now, days=days, rows=rows) for days in WINDOWS}


def build(db: Session, *, now: Optional[datetime] = None, days: int = DEFAULT_DAYS,
          rows: Optional[list[tuple]] = None) -> dict[str, Any]:
    """``rows``: signal rows already read for a window at least this long (see ``build_windows``)."""
    from app.services.trading_universe import SECTOR_GROUPS, SECTOR_NAMES

    now = now or datetime.now(UTC)
    days = max(20, min(int(days), MAX_DAYS))
    first = _first(now, days)
    strategies = {row.id: row for row in db.execute(select(Strategy)).scalars()}
    base = {"scope": SCOPE, "limits": LIMITS, "research_only": True, "generated_at": now.isoformat(),
            "hold_sessions": HOLD, "round_trip_cost_bps": COST * 10000}
    if not strategies:
        return {**base, "status": "no strategies", "strategies": [], "pairs": [], "clusters": [], "matrix": None}
    if rows is None:
        rows = signal_rows(db, list(strategies), first)
    all_days = sorted({_day(d) for _, _, d, _ in rows})[-days:]
    if not all_days:
        return {**base, "status": "no signals", "strategies": [], "pairs": [], "clusters": [], "matrix": None}
    in_window = set(all_days)
    seen: dict[int, set] = {}
    buys: dict[int, set] = {}
    for strategy_id, symbol, d, bought in rows:
        cell = (_day(d), symbol)
        if cell[0] not in in_window:
            continue
        seen.setdefault(strategy_id, set()).add(cell)
        if bought:
            buys.setdefault(strategy_id, set()).add(cell)
    symbols = sorted({symbol for cells in seen.values() for _, symbol in cells} | {BENCHMARK})
    prices = _prices(db, symbols, date.fromisoformat(all_days[0]))
    calendar = sorted(prices.get(BENCHMARK, {})) or sorted({d for per in prices.values() for d in per})
    at = {d: i for i, d in enumerate(calendar)}

    def trade(symbol: str, d: str) -> Optional[float]:
        i = at.get(d)
        if i is None or i + HOLD >= len(calendar):
            return None
        entry, leave = prices.get(symbol, {}).get(calendar[i + 1]), prices.get(symbol, {}).get(calendar[i + HOLD])
        return None if entry is None or leave is None else leave[1] / entry[0] - 1

    market = {d: trade(BENCHMARK, d) for d in all_days}
    # Each strategy's newest signal, found by the (strategy, time) index instead of by reading every signal.
    newest = (select(StrategySignal.id).where(StrategySignal.strategy_id == Strategy.id, StrategySignal.signal_time >= first)
              .order_by(StrategySignal.signal_time.desc(), StrategySignal.id.desc()).limit(1).scalar_subquery())
    latest = [row for row in db.execute(select(newest).where(Strategy.id.in_(list(seen)))).scalars() if row is not None]
    indicators: dict[int, set] = {}
    for strategy_id, features in db.execute(select(StrategySignal.strategy_id, StrategySignal.features)
                                            .where(StrategySignal.id.in_(latest))).all():
        indicators[strategy_id] = {k for k in (features or {}) if k not in BOOKKEEPING}

    ids = sorted(seen, key=lambda i: strategies[i].name)
    names = {i: strategies[i].name for i in ids}
    daily: dict[int, dict[str, float]] = {}       # the mean hypothetical net return of the day's BUYs, 0 when none
    trades: dict[int, list[float]] = {}
    sector_mix: dict[int, dict[str, float]] = {}
    for i in ids:
        by_day: dict[str, list[float]] = {}
        mix: dict[str, int] = {}
        for d, symbol in sorted(buys.get(i, ())):     # in one order, so that equal shares list the same way every time
            value = trade(symbol, d)
            mix[SECTOR_GROUPS.get(symbol, "other")] = mix.get(SECTOR_GROUPS.get(symbol, "other"), 0) + 1
            if value is not None:
                by_day.setdefault(d, []).append(value - COST)
        recorded_days = {d for d, _ in seen[i]}
        scorable = {d for d in recorded_days if market.get(d) is not None}
        daily[i] = {d: float(np.mean(by_day[d])) if d in by_day else 0.0 for d in scorable}
        trades[i] = [v for values in by_day.values() for v in values]
        total = sum(mix.values())
        sector_mix[i] = {k: v / total for k, v in mix.items()} if total else {}

    listing = []
    for i in ids:
        row = strategies[i]
        entry_days = sorted({d for d, _ in buys.get(i, ())} & set(daily[i]))
        own = np.array([daily[i][d] for d in entry_days])
        spy = np.array([market[d] for d in entry_days])
        correlation = _corr(own, spy) if len(entry_days) >= 10 else None
        beta = float(np.cov(own, spy)[0, 1] / np.var(spy, ddof=1)) if correlation is not None else None
        top = sorted(sector_mix[i].items(), key=lambda kv: -kv[1])[:3]
        listing.append({
            "name": row.name, "type": row.strategy_type, "status": row.current_status,
            "recorded_stock_days": len(seen[i]), "buy_stock_days": len(buys.get(i, ())),
            "buy_days": len({d for d, _ in buys.get(i, ())}), "scored_trades": len(trades[i]),
            "mean_net_bps": _round(10000 * float(np.mean(trades[i])), 1) if trades[i] else None,
            "market_correlation": _round(correlation), "market_beta": _round(beta, 2),
            "sectors": [{"sector": SECTOR_NAMES.get(k, k), "share": _round(v)} for k, v in top],
            "indicators": sorted(indicators.get(i, ())),
            "compared": len(buys.get(i, ())) >= MIN_BUYS})
    compared = [i for i in ids if len(buys.get(i, ())) >= MIN_BUYS]

    pairs, similarity = [], {}
    for x, a in enumerate(compared):
        for b in compared[x + 1:]:
            common = seen[a] & seen[b]
            buys_a, buys_b = buys[a] & common, buys[b] & common
            both, either = len(buys_a & buys_b), len(buys_a | buys_b)
            overlap = both / either if either else None
            days_a, days_b = {d for d, _ in buys_a}, {d for d, _ in buys_b}
            shared_days = sorted(set(daily[a]) & set(daily[b]))
            ra, rb = np.array([daily[a][d] for d in shared_days]), np.array([daily[b][d] for d in shared_days])
            correlation = _corr(ra, rb) if len(shared_days) >= MIN_DAYS else None
            down_a, down_b = np.cumsum(ra) - np.maximum.accumulate(np.cumsum(ra)) if len(ra) else ra, \
                np.cumsum(rb) - np.maximum.accumulate(np.cumsum(rb)) if len(rb) else rb
            together = _corr(down_a, down_b) if len(shared_days) >= MIN_DAYS else None
            sectors = set(sector_mix[a]) | set(sector_mix[b])
            va = np.array([sector_mix[a].get(s, 0.0) for s in sectors])
            vb = np.array([sector_mix[b].get(s, 0.0) for s in sectors])
            sector_similarity = float(va @ vb / (np.linalg.norm(va) * np.linalg.norm(vb))) if va.any() and vb.any() else None
            ia, ib = indicators.get(a, set()), indicators.get(b, set())
            shared_indicators = len(ia & ib) / len(ia | ib) if ia | ib else None
            enough = len(buys_a) >= MIN_BUYS and len(buys_b) >= MIN_BUYS
            if not common or not enough:
                verdict = "not enough shared history"
            elif (overlap or 0) >= DUPLICATE_OVERLAP or (correlation is not None and correlation >= DUPLICATE_CORRELATION):
                verdict = "duplicates"
            elif correlation is not None and correlation <= COMPLEMENT_CORRELATION and (overlap or 0) <= COMPLEMENT_OVERLAP:
                verdict = "complementary"
            else:
                verdict = "related"
            score = None if not common else max(overlap or 0.0, max(correlation or 0.0, 0.0))
            similarity[(names[a], names[b])] = similarity[(names[b], names[a])] = score
            pairs.append({
                "a": names[a], "b": names[b], "verdict": verdict, "similarity": _round(score),
                "shared_stock_days": len(common), "buy_overlap": _round(overlap),
                "a_buys_also_b": _round(both / len(buys_a)) if buys_a else None,
                "b_buys_also_a": _round(both / len(buys_b)) if buys_b else None,
                "same_day_entries": _round(len(days_a & days_b) / len(days_a | days_b)) if days_a | days_b else None,
                "return_correlation": _round(correlation), "days_compared": len(shared_days),
                "drawdown_together": _round(together), "sector_similarity": _round(sector_similarity),
                "shared_indicators": _round(shared_indicators)})
    order = [names[i] for i in compared]
    matrix = {"names": order,
              "similarity": [[1.0 if a == b else _round(similarity.get((a, b))) for b in order] for a in order]}
    clusters = [{"members": group, "size": len(group)} for group in _clusters(order, similarity)]

    grid_days = sorted({d for i in compared for d in daily[i]})
    grid = np.array([[daily[i].get(d, 0.0) for i in compared] for d in grid_days]) if compared and grid_days else np.zeros((0, 0))
    effective = _effective(grid) if len(grid_days) >= MIN_DAYS else None
    low = high = None
    if effective is not None:
        rng = np.random.default_rng(20261226)
        blocks = [grid[i:i + HOLD] for i in range(0, len(grid), HOLD)]
        draws = []
        for _ in range(BOOTSTRAPS):
            sample = np.vstack([blocks[k] for k in rng.integers(0, len(blocks), len(blocks))])
            value = _effective(sample)
            if value is not None:
                draws.append(value)
        if draws:
            low, high = float(np.percentile(draws, 5)), float(np.percentile(draws, 95))

    contributions = []
    if grid.shape[0] >= 2 * MIN_DAYS and grid.shape[1] >= 2:
        whole = grid.mean(axis=1)
        half = grid.shape[0] // 2
        for column, i in enumerate(compared):
            without = np.delete(grid, column, axis=1).mean(axis=1)
            difference = whole - without
            sums = np.array([difference[k:k + HOLD].sum() for k in range(0, len(difference) - HOLD + 1, HOLD)])
            t = float(sums.mean() / sums.std(ddof=1) * math.sqrt(len(sums))) if len(sums) > 2 and sums.std(ddof=1) > 0 else None
            first_half, second_half = float(difference[:half].mean()), float(difference[half:].mean())
            steadier = (whole.mean() / whole.std() if whole.std() > 0 else 0.0) - (without.mean() / without.std() if without.std() > 0 else 0.0)
            verdict = ("adds in both halves" if first_half > 0 and second_half > 0 else
                       "subtracts in both halves" if first_half < 0 and second_half < 0 else "mixed")
            contributions.append({"name": names[i], "verdict": verdict,
                                  "first_half_bps_a_day": _round(10000 * first_half, 2),
                                  "second_half_bps_a_day": _round(10000 * second_half, 2),
                                  "t": _round(t, 2), "return_per_risk_change": _round(float(steadier), 3)})
        contributions.sort(key=lambda r: -(r["second_half_bps_a_day"] or 0))
    return {**base, "status": "ok",
            "window": {"first": all_days[0], "last": all_days[-1], "sessions": len(all_days),
                       "scored_sessions": len(grid_days)},
            "strategies": listing, "pairs": sorted(pairs, key=lambda p: -(p["similarity"] or -1)),
            "matrix": matrix, "clusters": clusters,
            "independent": {"strategies_compared": len(compared), "strategies_recorded": len(ids),
                            "groups": len(clusters), "effective": _round(effective, 2),
                            "effective_low": _round(low, 2), "effective_high": _round(high, 2)},
            "duplicates": [p for p in pairs if p["verdict"] == "duplicates"],
            "complements": [p for p in pairs if p["verdict"] == "complementary"],
            "contributions": contributions}


_CACHE: dict[int, tuple[float, dict]] = {}


def diversification_view(db: Session, *, days: int = DEFAULT_DAYS) -> dict[str, Any]:
    """``GET /stock-paper/strategy-diversification``. Cached for half an hour: the reading moves once a day."""
    days = max(20, min(int(days), MAX_DAYS))
    held = _CACHE.get(days)
    if held and time.monotonic() - held[0] < CACHE_SECONDS:
        return held[1]
    empty = {"scope": SCOPE, "limits": LIMITS, "research_only": True, "strategies": [], "pairs": [], "clusters": [], "matrix": None}
    try:
        result = _stored(db, days)
        if result is None:
            # Measured on the full record: 160 s for one window.  Too long for a page, so it waits for the cycle.
            if (db.execute(select(func.max(StrategySignal.id))).scalar() or 0) > LIVE_SIGNALS:
                return {**empty, "status": "waiting", "reason": WAITING}
            result = build(db, days=days)
    except Exception as error:  # a report: never break the page that shows it
        return {**empty, "status": "unavailable", "reason": f"The audit could not be calculated ({error.__class__.__name__})"}
    _CACHE[days] = (time.monotonic(), result)
    return result


def _stored(db: Session, days: int) -> Optional[dict]:
    """The reading the overnight cycle kept for this window, from its latest cycle that has one."""
    for (detail,) in db.execute(select(ResearchLabReport.detail).where(ResearchLabReport.status.in_(("completed", "partial")))
                                .order_by(ResearchLabReport.session.desc()).limit(3)).all():
        view = (((detail or {}).get("views") or {}).get("strategy_diversification") or {}).get(str(days))
        if view and view.get("status") == "ok":
            return {**view, "calculated_by": "overnight research cycle"}
    return None
