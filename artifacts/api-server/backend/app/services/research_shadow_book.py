"""After-close research shadow book: watch a wider list of stocks without trading them.

Once a day after the close, on the research worker, this module

1. imports adjusted daily bars for the research list into its own table,
   only the sessions it does not have yet, a batch of symbols at a time;
2. records every stock of the list for the session: eligible or rejected and
   why, its features, what each shadow strategy says, and a rank from one
   fixed formula.  The session is then frozen: a digest of every pick is
   stored before the next session opens;
3. later, fills in what happened to each eligible stock bought at the next
   open and held 1, 3, 5, 10 and 20 sessions, after costs, with the worst
   drawdown on the way and SPY over the same days;
4. hands over to its weekly learner (research_shadow_learner.py), which ranks
   the same frozen session for observation only.

It is observation only.  It reads and writes its own four tables, places no
order, writes no signal, changes no strategy and reserves no holdout.  A session counts as forward evidence only when it was frozen
before the next open; anything recorded later is kept apart as historical.
Stocks move together and holding periods overlap, so the unit of evidence is
the session, taken far enough apart not to overlap, and one comparison alone
is the test (``PRIMARY``); the rest is description.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import resource
import sys
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import ResearchShadowBar, ResearchShadowCandidate, ResearchShadowRun, ResearchShadowSession
from app.services.exchange_sessions import is_nyse_session, session_bounds
from app.services.research_shadow_universe import BENCHMARK, sector, universe
from app.services.vm_memory import read_memory

logger = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
UTC = timezone.utc

RANK_VERSION = "rank-v1"
HORIZONS = (1, 3, 5, 10, 20)
PRIMARY = {"horizon": 5, "comparison": "top_vs_all"}
STRATEGIES = ("bollinger_mean_reversion", "channel_breakout", "ensemble", "rsi_mean_reversion",
              "trend_pullback", "ibs_mean_reversion", "rsi2_pullback")
HISTORY_DAYS = 560          # first import: about 385 sessions
FRAME_DAYS = 440            # what one session's features read
MIN_BARS = 252
MAX_GAPS = 2
MIN_PRICE = 5.0
MIN_DOLLAR_VOLUME = 20_000_000
MAX_CATCH_UP = 5
MIN_RESULTS = 0.9           # share of a group that must have a result before its average stands for the group
RESTATED = 0.002            # an adjusted close that moved this much means a split or dividend restated history
SCOPE = ("Research only. Hypothetical entries at the next open on stocks the paper system does not trade; no order, "
         "signal, strategy change, holdout or tradable model comes from it. The list is today's, so only sessions frozen "
         "before the next open count as evidence. Stocks move together: evidence is counted in sessions, not rows.")


class Suspended(RuntimeError):
    """Raised between batches when the run must stop to protect the server."""


# ---------------------------------------------------------------- calendar

def _next_session(day: date) -> date:
    day += timedelta(days=1)
    while not is_nyse_session(day):
        day += timedelta(days=1)
    return day


def _sessions(first: date, last: date) -> list[date]:
    out, day = [], first
    while day <= last:
        if is_nyse_session(day):
            out.append(day)
        day += timedelta(days=1)
    return out


def last_settled(now: datetime) -> date:
    """The latest session that can no longer be recorded in time, because the open after it has passed."""
    day = now.astimezone(NY).date() - timedelta(days=1)
    while not is_nyse_session(day) or session_bounds(_next_session(day))[0] > now:
        day -= timedelta(days=1)
    return day


def absent(first: Optional[date], last: date, present: set[date]) -> int:
    """Exchange sessions from ``first`` to ``last`` that are not there. The calendar decides, not the rows we have."""
    return 0 if first is None else sum(1 for day in _sessions(first, last) if day not in present)


def last_completed_session(now: datetime) -> date:
    local = now.astimezone(NY)
    day = local.date()
    bounds = session_bounds(day) if is_nyse_session(day) else None
    if bounds is None or now < bounds[1] + timedelta(minutes=20):
        day -= timedelta(days=1)
        while not is_nyse_session(day):
            day -= timedelta(days=1)
    return day


# ---------------------------------------------------------------- guard

def _rss_mb() -> float:
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            return int(handle.read().split()[1]) * resource.getpagesize() / 1024 ** 2
    except (OSError, ValueError, IndexError):
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak / 1024 ** 2 if sys.platform == "darwin" else peak / 1024


class Guard:
    """Checked between batches: stop instead of pressing on when memory or time runs short."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.start_rss = self.peak_rss = _rss_mb()
        self.vm_peak: Optional[float] = None

    def check(self) -> None:
        rss = _rss_mb()
        self.peak_rss = max(self.peak_rss, rss)
        reading = read_memory()
        if reading is not None:
            self.vm_peak = max(self.vm_peak or 0.0, reading["used_fraction"])
            if reading["used_fraction"] >= settings.research_shadow_max_vm_used_fraction:
                raise Suspended(f"server memory at {reading['used_fraction']:.0%}, limit "
                                f"{settings.research_shadow_max_vm_used_fraction:.0%}")
        if rss >= settings.research_shadow_max_rss_mb:
            raise Suspended(f"run memory at {rss:.0f} MB, limit {settings.research_shadow_max_rss_mb} MB")
        if time.monotonic() - self.started >= settings.research_shadow_max_seconds:
            raise Suspended(f"run time over {settings.research_shadow_max_seconds} s")

    def resources(self) -> dict:
        return {"seconds": round(time.monotonic() - self.started, 1), "peak_rss_mb": round(self.peak_rss, 1),
                "rss_growth_mb": round(self.peak_rss - self.start_rss, 1), "vm_used_fraction_peak": self.vm_peak}


# ---------------------------------------------------------------- bars

def fetch_daily_bars(symbols: list[str], start: date, end_at: datetime, *, client=None) -> dict[str, list[tuple]]:
    """Adjusted daily bars from Alpaca's delayed consolidated feed: {symbol: [(session, o, h, l, c, v)]}."""
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from app.services.alpaca_research_data import BoundedStockDataClient

    request = StockBarsRequest(
        symbol_or_symbols=list(symbols), timeframe=TimeFrame.Day,
        start=datetime(start.year, start.month, start.day, tzinfo=UTC), end=end_at,
        feed=DataFeed.SIP, adjustment=Adjustment.ALL, limit=10000)
    params = request.to_request_fields()
    owned = client is None
    client = client or BoundedStockDataClient()
    out: dict[str, list[tuple]] = {symbol: [] for symbol in symbols}
    tokens: set[str] = set()
    try:
        for _ in range(12):
            payload = client.get("/stocks/bars", data=params)
            if not isinstance(payload, dict) or not isinstance(payload.get("bars"), dict):
                raise ValueError("Invalid daily bars envelope")
            for symbol, rows in payload["bars"].items():
                if symbol not in out or not isinstance(rows, list):
                    raise ValueError("Unexpected daily bars symbol")
                for row in rows:
                    stamp = datetime.fromisoformat(str(row["t"]).replace("Z", "+00:00")).astimezone(NY).date()
                    values = tuple(float(row[key]) for key in ("o", "h", "l", "c", "v"))
                    if not all(math.isfinite(v) for v in values) or min(values[:4]) <= 0 or values[4] < 0:
                        raise ValueError("Invalid daily bar values")
                    out[symbol].append((stamp, *values))
            token = payload.get("next_page_token")
            if token is None:
                return out
            if not isinstance(token, str) or not token or token in tokens:
                raise ValueError("Invalid or repeated page token")
            tokens.add(token)
            params["page_token"] = token
        raise ValueError("Daily bars pagination budget exhausted")
    finally:
        if owned:
            client.close()


def _chunks(items: list, size: int) -> Iterable[list]:
    for index in range(0, len(items), size):
        yield items[index:index + size]


def import_bars(db: Session, symbols: list[str], session: date, now: datetime, guard: Guard) -> dict:
    """Bring every symbol up to ``session``. Each batch commits, so a stopped run resumes where it ended."""
    last = dict(db.execute(select(ResearchShadowBar.symbol, func.max(ResearchShadowBar.session))
                           .where(ResearchShadowBar.symbol.in_(symbols)).group_by(ResearchShadowBar.symbol)).all())
    fresh = [s for s in symbols if s not in last]
    stale = sorted((s for s in symbols if s in last and last[s] < session), key=lambda s: last[s])
    report = {"symbols": len(symbols), "already_current": len(symbols) - len(fresh) - len(stale), "first_import": len(fresh),
              "updated": 0, "restated": 0, "bars_added": 0, "requests": 0, "errors": []}
    size, end_at = settings.research_shadow_batch_symbols, now - timedelta(minutes=16)
    work = [(chunk, None) for chunk in _chunks(fresh, size)] + [(chunk, "update") for chunk in _chunks(stale, size)]
    while work:
        guard.check()
        chunk, mode = work.pop(0)
        start = session - timedelta(days=HISTORY_DAYS) if mode != "update" else min(last[s] for s in chunk) - timedelta(days=10)
        report["requests"] += 1
        try:
            fetched = fetch_daily_bars(chunk, start, end_at)
        except Exception as error:
            from app.services.alpaca_research_data import ResearchCredentialsMissing
            if isinstance(error, ResearchCredentialsMissing):
                raise
            logger.warning("research shadow book: bar batch failed (%s)", error.__class__.__name__)
            report["errors"].append({"symbols": len(chunk), "error": error.__class__.__name__})
            continue
        restated = []
        overlap: dict[str, dict] = {}
        if mode == "update":  # one read a batch, not one a symbol: the hosted database charges per round trip
            for symbol, day, close in db.execute(select(ResearchShadowBar.symbol, ResearchShadowBar.session,
                                                        ResearchShadowBar.close).where(
                    ResearchShadowBar.symbol.in_(chunk), ResearchShadowBar.session >= start)):
                overlap.setdefault(symbol, {})[day] = close
        for symbol in chunk:
            rows = {row[0]: row for row in fetched.get(symbol, []) if row[0] <= session and is_nyse_session(row[0])}
            if mode == "update":
                stored = overlap.get(symbol, {})
                if any(day in rows and abs(rows[day][4] / close - 1) > RESTATED for day, close in stored.items()):
                    restated.append(symbol)
                    continue
                rows = {day: row for day, row in rows.items() if day > last[symbol]}
            elif rows:
                db.execute(delete(ResearchShadowBar).where(ResearchShadowBar.symbol == symbol))
            if rows:
                db.bulk_insert_mappings(ResearchShadowBar, [
                    {"symbol": symbol, "session": day, "open": o, "high": h, "low": low, "close": c, "volume": v}
                    for day, o, h, low, c, v in rows.values()])
                report["bars_added"] += len(rows)
                report["updated"] += mode == "update"
        db.commit()
        if restated:  # a split or dividend changed the adjusted past: take the whole history again
            report["restated"] += len(restated)
            work[:0] = [(part, "restate") for part in _chunks(restated, size)]
    return report


# ---------------------------------------------------------------- candidates

def _digest(rows: Iterable) -> str:
    payload = sorted([row.symbol, bool(row.eligible), row.reject_reason, None if row.score is None else round(row.score, 6),
                      row.rank, row.bucket, row.signals] for row in rows)
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _features(frame: pd.DataFrame) -> dict:
    close, n = frame.close, len(frame)
    last = frame.iloc[-1]
    returns = close.pct_change()
    out = {"ret_5": float(close.iloc[-1] / close.iloc[-6] - 1), "ret_20": float(close.iloc[-1] / close.iloc[-21] - 1),
           "momentum_126": float(close.iloc[-6] / close.iloc[-132] - 1) if n >= 132 else None,
           "volatility_20": float(returns.iloc[-20:].std() * math.sqrt(252)),
           "dollar_volume_20": float((frame.close * frame.volume).iloc[-20:].median()),
           "above_sma_50": bool(close.iloc[-1] > close.iloc[-50:].mean()),
           "distance_sma_200": float(close.iloc[-1] / close.iloc[-200:].mean() - 1) if n >= 200 else None,
           "ibs": float((last.close - last.low) / (last.high - last.low)) if last.high > last.low else 0.5}
    return {key: (round(value, 6) if isinstance(value, float) else value) for key, value in out.items()}


def _signals(symbol: str, frame: pd.DataFrame) -> dict:
    from app.services.strategies.registry import get_strategy

    out = {}
    for slug in STRATEGIES:
        try:
            result = get_strategy(slug).generate_signal(symbol, frame)
            out[slug] = [str(result.action).upper(), round(float(result.confidence), 4)]
        except Exception as error:  # one strategy failing must not lose the session
            out[slug] = ["ERROR", error.__class__.__name__]
    return out


def freeze_session(db: Session, symbols: list[str], session: date, now: datetime) -> Optional[dict]:
    """Record every stock of the list for ``session`` and store the digest of the picks. Idempotent."""
    if db.get(ResearchShadowSession, session) is not None:
        return None
    rows = db.execute(select(ResearchShadowBar.symbol, ResearchShadowBar.session, ResearchShadowBar.open,
                             ResearchShadowBar.high, ResearchShadowBar.low, ResearchShadowBar.close,
                             ResearchShadowBar.volume)
                      .where(ResearchShadowBar.symbol.in_([*symbols, BENCHMARK]),
                             ResearchShadowBar.session.between(session - timedelta(days=FRAME_DAYS), session))
                      .order_by(ResearchShadowBar.symbol, ResearchShadowBar.session)).all()
    frames = {symbol: frame.reset_index(drop=True) for symbol, frame in
              pd.DataFrame(rows, columns=["symbol", "date", "open", "high", "low", "close", "volume"]).groupby("symbol")}
    market = frames.get(BENCHMARK)
    if market is None or market.date.iloc[-1] != session or len(market) < MIN_BARS:
        return {"session": session.isoformat(), "skipped": "no complete benchmark history"}
    recent = set(market.date.iloc[-MIN_BARS:])
    records, rejections = [], {}
    for symbol in symbols:
        frame = frames.get(symbol)
        record = {"session": session, "symbol": symbol, "eligible": False, "reject_reason": None, "features": {},
                  "signals": {}, "buy_signals": 0, "outcomes": {}, "pending": False, "close": None,
                  "score": None, "rank": None, "bucket": None}
        if frame is None or frame.date.iloc[-1] != session:
            record["reject_reason"] = "no bar for the session"
        elif len(frame) < MIN_BARS:
            record["reject_reason"] = "under a year of history"
        elif len(recent - set(frame.date)) > MAX_GAPS:
            record["reject_reason"] = "gaps in the last year"
        if record["reject_reason"] is None:
            record["close"] = float(frame.close.iloc[-1])
            record["features"] = _features(frame)
            if record["close"] < MIN_PRICE:
                record["reject_reason"] = "price under $5"
            elif record["features"]["dollar_volume_20"] < MIN_DOLLAR_VOLUME:
                record["reject_reason"] = "thin trading"
            elif record["features"]["momentum_126"] is None:
                record["reject_reason"] = "under a year of history"
        if record["reject_reason"] is None:
            record.update(eligible=True, pending=True, signals=_signals(symbol, frame))
            record["buy_signals"] = sum(1 for action, _ in record["signals"].values() if action == "BUY")
        else:
            rejections[record["reject_reason"]] = rejections.get(record["reject_reason"], 0) + 1
        records.append(record)
    eligible = [r for r in records if r["eligible"]]
    if eligible:
        # rank-v1, fixed before any outcome existed: equal parts six-month momentum (skipping the last
        # week), one-week reversal and low volatility, each as a percentile across the session's stocks.
        table = pd.DataFrame({"momentum": [r["features"]["momentum_126"] for r in eligible],
                              "reversal": [-r["features"]["ret_5"] for r in eligible],
                              "calm": [-r["features"]["volatility_20"] for r in eligible]})
        scores = table.rank(pct=True).mean(axis=1)
        for record, score in zip(eligible, scores):
            record["score"] = round(float(score), 6)
        eligible.sort(key=lambda r: (-r["score"], r["symbol"]))
        tenth = max(1, math.ceil(len(eligible) / 10))
        for index, record in enumerate(eligible):
            record["rank"] = index + 1
            if len(eligible) >= 3 * tenth:
                record["bucket"] = "top" if index < tenth else "bottom" if index >= len(eligible) - tenth else None
    sectors: dict[str, int] = {}
    for record in eligible:
        sectors[sector(record["symbol"])] = sectors.get(sector(record["symbol"]), 0) + 1
    closes = market.close
    conditions = {
        "market": {"spy_above_sma_200": bool(closes.iloc[-1] > closes.iloc[-200:].mean()),
                   "spy_ret_5": round(float(closes.iloc[-1] / closes.iloc[-6] - 1), 6),
                   "spy_ret_20": round(float(closes.iloc[-1] / closes.iloc[-21] - 1), 6),
                   "spy_volatility_20": round(float(closes.pct_change().iloc[-20:].std() * math.sqrt(252)), 6),
                   "breadth_above_sma_50": round(sum(r["features"]["above_sma_50"] for r in eligible) / len(eligible), 4)
                   if eligible else None},
        "rejections": rejections, "with_buy_signal": sum(1 for r in eligible if r["buy_signals"]),
        "eligible_by_sector": sectors,
    }
    following = session_bounds(_next_session(session))
    forward = following is not None and now < following[0]
    db.bulk_insert_mappings(ResearchShadowCandidate, records)
    db.flush()
    stored = db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == session)).all()
    db.add(ResearchShadowSession(
        session=session, phase="forward" if forward else "historical", rank_version=RANK_VERSION, frozen_at=now,
        prediction_sha256=_digest(stored), candidates=len(records), eligible=len(eligible),
        conditions=conditions, summary={}))
    db.commit()
    return {"session": session.isoformat(), "phase": "forward" if forward else "historical",
            "candidates": len(records), "eligible": len(eligible)}


# ---------------------------------------------------------------- outcomes

def _mean(values: list[float]) -> Optional[float]:
    return round(sum(values) / len(values), 6) if values else None


def _summarise(rows: list[ResearchShadowCandidate]) -> dict:
    """Averages of each group, only where ``MIN_RESULTS`` of the group has a result.

    A horizon is ``complete`` when the top tenth and the whole list both do. An incomplete one keeps its
    counts and no top average, so one lucky stock cannot stand for ten.
    """
    horizons: dict[str, dict] = {}
    for horizon in map(str, HORIZONS):
        scored = [(row, row.outcomes[horizon]) for row in rows if isinstance(row.outcomes.get(horizon), dict)]
        if not scored:
            continue
        def side(pick) -> list[dict]:
            return [outcome for row, outcome in scored if pick(row)]
        def enough(pick) -> bool:
            return len(side(pick)) >= MIN_RESULTS * sum(1 for row in rows if pick(row)) - 1e-9
        def average(pick, field: str = "net") -> Optional[float]:
            return _mean([o[field] for o in side(pick)]) if enough(pick) else None
        listed, in_top, in_bottom = (lambda r: True), (lambda r: r.bucket == "top"), (lambda r: r.bucket == "bottom")
        everyone, top, signalled = side(listed), side(in_top), side(lambda r: r.buy_signals > 0)
        complete = bool(top) and enough(in_top) and enough(listed)
        spy = [o["spy"] for o in everyone if o.get("spy") is not None]
        horizons[horizon] = {
            "complete": complete, "scored": len(everyone), "listed": len(rows), "all": average(listed),
            "top": average(in_top) if complete else None, "bottom": average(in_bottom), "top_count": len(top),
            "spy": None if not spy else round(spy[0] - settings.research_shadow_round_trip_cost_bps / 10000, 6),
            "all_worst": average(listed, "worst"), "top_worst": average(in_top, "worst") if complete else None,
            "signalled": average(lambda r: r.buy_signals > 0), "signalled_count": len(signalled),
            "strategies": {slug: {"count": len(found), "net": _mean([o["net"] for o in found])}
                           for slug in STRATEGIES
                           if (found := side(lambda r, slug=slug: (r.signals.get(slug) or [None])[0] == "BUY"))},
        }
    return {"integrity": "ok", "horizons": horizons}


def score_outcomes(db: Session, session: date, guard: Guard) -> dict:
    """Fill in what happened to every eligible stock whose holding periods have ended."""
    pending = db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.pending.is_(True))
                         .order_by(ResearchShadowCandidate.session)).all()
    report = {"pending": len(pending), "outcomes_scored": 0, "unscorable": 0, "sessions_updated": 0, "integrity_failed": 0}
    if not pending:
        return report
    first = _next_session(pending[0].session)
    calendar = _sessions(first, session)
    if not calendar:
        return report
    position = {day: index for index, day in enumerate(calendar)}
    symbols = sorted({row.symbol for row in pending} | {BENCHMARK})
    bars: dict[tuple[str, date], tuple] = {}
    for part in _chunks(symbols, 100):
        guard.check()
        for symbol, day, opened, low, close in db.execute(
                select(ResearchShadowBar.symbol, ResearchShadowBar.session, ResearchShadowBar.open,
                       ResearchShadowBar.low, ResearchShadowBar.close)
                .where(ResearchShadowBar.symbol.in_(part), ResearchShadowBar.session.between(first, session))):
            bars[(symbol, day)] = (opened, low, close)
    cost = settings.research_shadow_round_trip_cost_bps / 10000
    touched: set[date] = set()
    for row in pending:
        entry_day = _next_session(row.session)
        start = position.get(entry_day)
        if start is None:
            continue
        entry = bars.get((row.symbol, entry_day))
        outcomes, changed = dict(row.outcomes), False
        if entry is None:
            if len(calendar) - start > 3:  # no opening bar three sessions on: it will not come
                outcomes, changed = {str(h): None for h in HORIZONS}, True
        else:
            if row.entry_price is None:
                row.entry_session, row.entry_price = entry_day, entry[0]
            market_entry = bars.get((BENCHMARK, entry_day))
            for horizon in HORIZONS:
                key, end = str(horizon), start + horizon - 1
                if key in outcomes or end >= len(calendar):
                    continue
                exit_day = calendar[end]
                leave = bars.get((row.symbol, exit_day))
                if leave is None:
                    if len(calendar) - end > 3:
                        outcomes[key], changed = None, True
                    continue
                lows = [bars[(row.symbol, day)][1] for day in calendar[start:end + 1] if (row.symbol, day) in bars]
                market_exit = bars.get((BENCHMARK, exit_day))
                gross = leave[2] / entry[0] - 1
                outcomes[key] = {
                    "exit": exit_day.isoformat(), "gross": round(gross, 6), "net": round(gross - cost, 6),
                    "worst": round(min(lows) / entry[0] - 1, 6),
                    "spy": round(market_exit[2] / market_entry[0] - 1, 6) if market_entry and market_exit else None}
                changed = True
        if changed:
            row.pending = not all(str(h) in outcomes for h in HORIZONS)
            fresh = [value for key, value in outcomes.items() if key not in row.outcomes]
            report["outcomes_scored"] += sum(1 for value in fresh if value is not None)
            report["unscorable"] += sum(1 for value in fresh if value is None)
            row.outcomes = outcomes
            touched.add(row.session)
    db.flush()
    for day in sorted(touched):
        guard.check()
        record = db.get(ResearchShadowSession, day)
        rows = db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == day)).all()
        if record is None:
            continue
        if _digest(rows) != record.prediction_sha256:
            # The picks no longer match what was frozen: the session can never count as evidence.
            record.summary = {"integrity": "failed", "horizons": {}}
            report["integrity_failed"] += 1
        else:
            record.summary = _summarise([row for row in rows if row.eligible])
        report["sessions_updated"] += 1
    db.commit()
    return report


# ---------------------------------------------------------------- the run

def _finish(db: Session, run_id: int, status: str, stage: str, detail: dict, now: datetime) -> dict:
    run = db.get(ResearchShadowRun, run_id)
    run.status, run.stage, run.detail = status, stage, detail
    run.finished_at = now + timedelta(seconds=detail.get("resources", {}).get("seconds", 0))
    db.commit()
    return {"status": status, "stage": stage, "session": run.session.isoformat(), **detail}


def _learn(db: Session, session: date, now: datetime, guard: Guard) -> dict:
    """The learner comes last and on its own: if it fails, the book's record of the day still stands."""
    from app.services.research_shadow_learner import run_learner

    try:
        return run_learner(db, session, now, guard)
    except Suspended:
        raise
    except Exception as error:
        db.rollback()
        logger.exception("research shadow learner failed")
        return {"status": "failed", "reason": error.__class__.__name__}


def run_shadow_book(db: Session, *, now: Optional[datetime] = None) -> dict:
    """One after-close pass. Safe to repeat: each stage picks up what an earlier pass left undone."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if not settings.research_shadow_enabled:
        return {"status": "disabled"}
    session = last_completed_session(now)
    symbols = universe()
    run = ResearchShadowRun(session=session, started_at=now, status="running", stage="bars",
                            detail={"universe": len(symbols)})
    db.add(run)
    db.commit()
    run_id, guard, stage = run.id, Guard(), "bars"
    detail: dict[str, Any] = {"universe": len(symbols), "research_only": True}
    try:
        detail["bars"] = import_bars(db, [*symbols, BENCHMARK], session, now, guard)
        stage = "candidates"
        guard.check()
        latest = db.scalar(select(func.max(ResearchShadowSession.session)))
        due = [session] if latest is None else _sessions(_next_session(latest), session)[-MAX_CATCH_UP:]
        detail["frozen"] = []
        for day in due:
            guard.check()
            frozen = freeze_session(db, symbols, day, now)
            if frozen:
                detail["frozen"].append(frozen)
        stage = "outcomes"
        detail["outcomes"] = score_outcomes(db, session, guard)
        stage = "learner"
        detail["learner"] = _learn(db, session, now, guard)
        status = "completed"
    except Suspended as pause:
        db.rollback()
        status, detail["reason"] = "suspended", str(pause)
    except Exception as error:
        db.rollback()
        from app.services.alpaca_research_data import ResearchCredentialsMissing
        if isinstance(error, ResearchCredentialsMissing):
            status, detail["reason"] = "skipped", "no market-data credentials"
        else:
            logger.exception("research shadow book failed at %s", stage)
            status, detail["reason"] = "failed", f"{error.__class__.__name__} at {stage}"
    detail["resources"] = guard.resources()
    return _finish(db, run_id, status, stage, detail, now)


# ---------------------------------------------------------------- the report

def _spaced(sessions: list[date], horizon: int) -> list[date]:
    """Sessions far enough apart that their holding periods do not overlap."""
    out: list[date] = []
    for day in sessions:
        if not out or len(_sessions(out[-1], day)) > horizon:
            out.append(day)
    return out


def _evaluation(records: list[ResearchShadowSession]) -> dict:
    from app.services.decision_evidence import sequential_verdict

    table = []
    for horizon in HORIZONS:
        key = str(horizon)
        have = [(r.session, r.summary["horizons"][key]) for r in records
                if r.summary.get("integrity") == "ok" and key in r.summary.get("horizons", {})
                and r.summary["horizons"][key].get("top") is not None]
        spaced = set(_spaced([day for day, _ in have], horizon))
        row: dict[str, Any] = {"horizon": horizon, "sessions": len(have), "independent_sessions": len(spaced),
                               "incomplete_sessions": sum(1 for r in records if r.summary.get("horizons", {}).get(key, {})
                                                          .get("complete") is False),
                               "top_pct": None, "all_pct": None, "bottom_pct": None, "spy_pct": None,
                               "top_worst_pct": None, "all_worst_pct": None, "signalled_pct": None, "comparisons": {}}
        if have:
            for name, field in (("top_pct", "top"), ("all_pct", "all"), ("bottom_pct", "bottom"), ("spy_pct", "spy"),
                                ("top_worst_pct", "top_worst"), ("all_worst_pct", "all_worst"), ("signalled_pct", "signalled")):
                values = [h[field] for _, h in have if h.get(field) is not None]
                row[name] = round(100 * sum(values) / len(values), 3) if values else None
            for name, other in (("top_vs_all", "all"), ("top_vs_bottom", "bottom"), ("top_vs_spy", "spy")):
                apart = [h["top"] - h[other] for day, h in have if day in spaced and h.get(other) is not None]
                primary = horizon == PRIMARY["horizon"] and name == PRIMARY["comparison"]
                row["comparisons"][name] = {
                    "mean_pct": round(100 * sum(apart) / len(apart), 3) if apart else None, "sessions": len(apart),
                    "role": "the test" if primary else "description only",
                    **({"test": sequential_verdict(apart)} if primary else {})}
        table.append(row)
    return {"horizons": table}


def shadow_book_view(db: Session, *, now: Optional[datetime] = None) -> dict:
    """``GET /stock-paper/research-shadow``: read-only; a few hundred small rows."""
    from app.services.research_shadow_learner import learner_view

    symbols, now = universe(), now or datetime.now(UTC)
    records = db.scalars(select(ResearchShadowSession).order_by(ResearchShadowSession.session.desc()).limit(520)).all()
    records.reverse()
    forward = [r for r in records if r.phase == "forward"]
    historical = [r for r in records if r.phase != "forward"]
    coverage = db.execute(select(ResearchShadowBar.symbol, func.count(), func.min(ResearchShadowBar.session),
                                 func.max(ResearchShadowBar.session)).group_by(ResearchShadowBar.symbol)).all()
    newest = max((last for *_, last in coverage), default=None)
    by_symbol = {symbol: (count, first, last) for symbol, count, first, last in coverage}
    behind = sorted(s for s in symbols if s not in by_symbol or by_symbol[s][2] != newest)
    latest = records[-1] if records else None
    picks = []
    if latest is not None:
        picks = [{"symbol": row.symbol, "sector": sector(row.symbol), "rank": row.rank, "score": row.score,
                  "bucket": row.bucket, "buy_signals": row.buy_signals, "close": row.close}
                 for row in db.scalars(select(ResearchShadowCandidate).where(
                     ResearchShadowCandidate.session == latest.session, ResearchShadowCandidate.bucket.is_not(None))
                     .order_by(ResearchShadowCandidate.rank))]
    runs = db.scalars(select(ResearchShadowRun).order_by(ResearchShadowRun.id.desc()).limit(10)).all()
    scored_sessions = sum(1 for r in forward if r.summary.get("horizons"))
    return {
        "scope": SCOPE, "research_only": True, "enabled": settings.research_shadow_enabled,
        "rank_version": RANK_VERSION, "horizons": list(HORIZONS), "primary": PRIMARY,
        "round_trip_cost_bps": settings.research_shadow_round_trip_cost_bps,
        "universe": {"symbols": len(symbols), "sectors": len({sector(s) for s in symbols}),
                     "eligible_latest": latest.eligible if latest else None,
                     "eligible_by_sector": (latest.conditions.get("eligible_by_sector") if latest else None) or {}},
        "coverage": {"symbols_with_bars": sum(1 for s in symbols if s in by_symbol),
                     "bars": sum(count for symbol, (count, *_r) in by_symbol.items() if symbol in symbols),
                     "first_session": min((first for _, first, _l in by_symbol.values()), default=None),
                     "last_session": newest, "not_current": behind[:25], "not_current_count": len(behind),
                     "rejections_latest": (latest.conditions.get("rejections") if latest else None) or {}},
        "sessions": {"forward": len(forward), "historical": len(historical), "forward_scored": scored_sessions,
                     "integrity_failed": sum(1 for r in records if r.summary.get("integrity") == "failed"),
                     "first_forward": forward[0].session if forward else None,
                     # Sessions since the first one that were recorded late or not at all.
                     "missed": absent(forward[0].session if forward else None, last_settled(now), {r.session for r in forward})},
        "daily": [{"session": r.session, "phase": r.phase, "frozen_at": r.frozen_at, "candidates": r.candidates,
                   "eligible": r.eligible, "rejected": r.candidates - r.eligible,
                   "with_buy_signal": r.conditions.get("with_buy_signal"), "market": r.conditions.get("market"),
                   "horizons_scored": sorted(int(h) for h in r.summary.get("horizons", {})),
                   "digest": r.prediction_sha256[:12]} for r in reversed(records[-15:])],
        "evaluation": _evaluation(forward),
        "historical_evaluation": _evaluation(historical) if historical else None,
        "latest_picks": {"session": latest.session if latest else None, "rows": picks},
        "learner": learner_view(db, records, now=now),
        "runs": [{"session": run.session, "started_at": run.started_at, "status": run.status, "stage": run.stage,
                  "reason": run.detail.get("reason"), "bars_added": (run.detail.get("bars") or {}).get("bars_added"),
                  "requests": (run.detail.get("bars") or {}).get("requests"),
                  "fetch_errors": len((run.detail.get("bars") or {}).get("errors") or []),
                  **(run.detail.get("resources") or {})} for run in runs],
        "limits": {"vm_used_fraction": settings.research_shadow_max_vm_used_fraction,
                   "run_memory_mb": settings.research_shadow_max_rss_mb, "run_seconds": settings.research_shadow_max_seconds,
                   "batch_symbols": settings.research_shadow_batch_symbols},
    }
