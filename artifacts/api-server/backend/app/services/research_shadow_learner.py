"""A model that refits every week on what the research shadow book recorded, and is judged only on later days.

It runs inside the after-close shadow book run (research_shadow_book.py):

1. every fifth session it refits one small ridge regression that ranks the
   list by the next five sessions' return, using only sessions the book
   itself recorded and whose results are already in;
2. it ranks the session just frozen and stores those picks, with a digest,
   before the next open.  A session it could not rank in time is skipped,
   never filled in later;
3. five sessions later it compares its top tenth with a random pick, the
   book's fixed formula, stocks with a strategy BUY signal, and SPY.  A
   session missing more than a tenth of its results is counted as
   incomplete, never as evidence.

``RECIPE`` was fixed before the first fit.  Changing it changes its hash, and
picks made under another hash are never mixed into the record.  One comparison
is the test: the top tenth minus all eligible stocks, which is what a random
pick earns on average.  It is read on sessions that do not overlap, for at
most ``judged_sessions`` sessions.  The rest is description.

Observation only.  It writes its own two tables.  It places no order, changes
no strategy, qualifies no model and reserves no holdout.  A stock on a date
inside a reserved holdout for that stock is left out of every fit.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (ResearchShadowCandidate, ResearchShadowFit, ResearchShadowPick, ResearchShadowSession,
                        StockHoldoutReservation)
from app.services.exchange_sessions import is_nyse_session, session_bounds
from app.services.research_shadow_book import NY, Guard, _mean, _next_session, _sessions, _spaced

UTC = timezone.utc

RECIPE: dict[str, Any] = {
    "version": "learner-v1",
    "features": ["momentum_126", "ret_5", "ret_20", "volatility_20", "dollar_volume_20", "distance_sma_200", "ibs",
                 "buy_signals"],
    "target": "percentile of the return after costs, bought at the next open and held 5 sessions, within the session",
    "horizon": 5,
    "minimum_sessions": 60,        # completed sessions before the first fit
    "window_sessions": 504,        # a fit reads at most the latest two years
    "refit_every_sessions": 5,
    "shrinkage_sessions": 60,      # the ridge penalty counts as this many sessions of no relationship
    "minimum_stocks": 30,          # a session with fewer usable stocks is not learned from
    "picks": "top tenth",
    "minimum_results": 0.9,        # share of the picks, and of the whole list, that must have a result
    "judged_sessions": 504,
}
RECIPE_SHA256 = hashlib.sha256(json.dumps(RECIPE, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
FEATURES: list[str] = RECIPE["features"]
HORIZON: int = RECIPE["horizon"]
KEY = str(HORIZON)
RANDOM_DRAWS = 2000
COMPARISONS = (("random", "all"), ("fixed_formula", "formula"), ("buy_signals", "signalled"), ("spy", "spy"))


def _centred_ranks(values: np.ndarray) -> np.ndarray:
    """Percentile ranks around zero. Ties share their mean rank; a missing value sits in the middle."""
    out = np.zeros(len(values))
    known = np.isfinite(values)
    found = values[known]
    if len(found):
        ordered = np.sort(found)
        middle = (np.searchsorted(ordered, found, "left") + np.searchsorted(ordered, found, "right")) / 2
        out[known] = middle / len(found) - 0.5
    return out


def _table(rows: list) -> np.ndarray:
    return np.column_stack([_centred_ranks(np.array([math.nan if row[i] is None else float(row[i]) for row in rows]))
                            for i in range(len(FEATURES))])


def _columns() -> list:
    return [ResearchShadowCandidate.buy_signals if name == "buy_signals"
            else ResearchShadowCandidate.features[name].as_float() for name in FEATURES]


def _completed(records: list[ResearchShadowSession]) -> list[date]:
    """Sessions whose picks are intact and whose five-session results are in, oldest first."""
    return sorted(r.session for r in records
                  if r.summary.get("integrity") == "ok" and KEY in r.summary.get("horizons", {}))


# ---------------------------------------------------------------- learning

def _protected(db: Session) -> dict[str, list[tuple[date, date]]]:
    """Reserved holdout dates of each stock. Read only: a fit never learns from them."""
    out: dict[str, list[tuple[date, date]]] = {}
    for symbols, start, end in db.execute(select(StockHoldoutReservation.universe, StockHoldoutReservation.period_start,
                                                 StockHoldoutReservation.period_end)):
        # Reservations are kept in UTC; PostgreSQL hands them back in its own time zone, which can move the day.
        period = tuple((stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).astimezone(UTC).date() for stamp in (start, end))
        for symbol in symbols:
            out.setdefault(symbol, []).append(period)
    return out


def fit(db: Session, session: date, now: datetime, guard: Guard) -> dict:
    """Refit when due. Reads only results that were in by ``session``."""
    last = db.scalar(select(ResearchShadowFit).where(ResearchShadowFit.recipe_sha256 == RECIPE_SHA256)
                     .order_by(ResearchShadowFit.id.desc()).limit(1))
    if last is not None and len(_sessions(last.through_session, session)) <= RECIPE["refit_every_sessions"]:
        return {"status": "current", "through": last.through_session.isoformat()}
    records = db.scalars(select(ResearchShadowSession).where(ResearchShadowSession.session < session)
                         .order_by(ResearchShadowSession.session.desc()).limit(RECIPE["window_sessions"] + 30)).all()
    days = _completed(records)[-RECIPE["window_sessions"]:]
    needed = RECIPE["minimum_sessions"]
    if len(days) < needed:
        return {"status": "waiting", "sessions": len(days), "needed": needed}
    protected = _protected(db)
    size = len(FEATURES)
    moments, slopes = np.zeros((size, size)), np.zeros(size)
    used, stocks, left_out, digest = 0, 0, 0, hashlib.sha256()
    for index in range(0, len(days), 60):
        guard.check()
        part = days[index:index + 60]
        by_day: dict[date, list] = {}
        # Single values, not whole JSON documents: two years of 100 stocks stay a few megabytes.
        for *values, net, exit_day, symbol, day in db.execute(
                select(*_columns(), ResearchShadowCandidate.outcomes[(KEY, "net")].as_float(),
                       ResearchShadowCandidate.outcomes[(KEY, "exit")].as_string(),
                       ResearchShadowCandidate.symbol, ResearchShadowCandidate.session)
                .where(ResearchShadowCandidate.session.in_(part), ResearchShadowCandidate.eligible.is_(True))
                .order_by(ResearchShadowCandidate.session, ResearchShadowCandidate.symbol)):
            if net is None or exit_day is None:
                continue
            leave = date.fromisoformat(exit_day)
            if leave > session:  # never expected: a result cannot be stored before it happened
                raise ValueError("a result dated after the fit was offered for training")
            if any(day <= end and leave >= start for start, end in protected.get(symbol, ())):
                left_out += 1
                continue
            by_day.setdefault(day, []).append((*values, net))
            digest.update(json.dumps([day.isoformat(), symbol, *values, net]).encode())
        for day in part:
            rows = by_day.get(day, [])
            if len(rows) < RECIPE["minimum_stocks"]:
                continue
            table, result = _table(rows), _centred_ranks(np.array([row[-1] for row in rows], dtype=float))
            moments += table.T @ table / len(rows)   # every session weighs the same
            slopes += table.T @ result / len(rows)
            used, stocks = used + 1, stocks + len(rows)
    if used < needed:
        return {"status": "waiting", "sessions": used, "needed": needed, "protected_rows_left_out": left_out}
    # A percentile spread evenly over the stocks has variance 1/12.
    penalty = RECIPE["shrinkage_sessions"] / 12 * np.eye(size)
    weights = np.linalg.solve(moments + penalty, slopes)
    if not np.isfinite(weights).all():
        raise ValueError("the fit produced a weight that is not a number")
    row = ResearchShadowFit(
        recipe_version=RECIPE["version"], recipe_sha256=RECIPE_SHA256, fitted_at=now, through_session=session,
        first_session=days[0], last_session=days[-1], sessions=used, stock_sessions=stocks, protected_left_out=left_out,
        weights={name: round(float(value), 8) for name, value in zip(FEATURES, weights)}, data_sha256=digest.hexdigest())
    db.add(row)
    db.commit()
    return {"status": "fitted", "through": session.isoformat(), "sessions": used, "stock_sessions": stocks,
            "protected_rows_left_out": left_out}


# ---------------------------------------------------------------- picks

def _digest(recipe: str, fit_id: int, session: date, picks: list) -> str:
    return hashlib.sha256(json.dumps([recipe, fit_id, session.isoformat(), picks], separators=(",", ":")).encode()).hexdigest()


def pick(db: Session, session: date, now: datetime) -> dict:
    """Rank the session and store the picks, only while the next open is still ahead."""
    if db.scalar(select(ResearchShadowPick.id).where(ResearchShadowPick.recipe_sha256 == RECIPE_SHA256,
                                                     ResearchShadowPick.session == session)) is not None:
        return {"status": "already recorded"}
    record = db.get(ResearchShadowSession, session)
    following = session_bounds(_next_session(session))
    if record is None or record.phase != "forward" or following is None or now >= following[0]:
        return {"status": "skipped", "reason": "not recorded before the next open"}
    model = db.scalar(select(ResearchShadowFit).where(ResearchShadowFit.recipe_sha256 == RECIPE_SHA256)
                      .order_by(ResearchShadowFit.id.desc()).limit(1))
    if model is None:
        return {"status": "waiting"}
    rows = db.execute(select(*_columns(), ResearchShadowCandidate.symbol)
                      .where(ResearchShadowCandidate.session == session, ResearchShadowCandidate.eligible.is_(True))
                      .order_by(ResearchShadowCandidate.symbol)).all()
    if len(rows) < RECIPE["minimum_stocks"]:
        return {"status": "skipped", "reason": "too few eligible stocks"}
    scores = _table(rows) @ np.array([model.weights[name] for name in FEATURES])
    ranked = sorted(((round(float(score), 6), row[-1]) for score, row in zip(scores, rows)), key=lambda x: (-x[0], x[1]))
    tenth = max(1, math.ceil(len(ranked) / 10))
    picks = [[symbol, score, "top" if index < tenth else "bottom" if index >= len(ranked) - tenth else None]
             for index, (score, symbol) in enumerate(ranked)]
    db.add(ResearchShadowPick(recipe_sha256=RECIPE_SHA256, session=session, fit_id=model.id, frozen_at=now, picks=picks,
                              prediction_sha256=_digest(RECIPE_SHA256, model.id, session, picks), summary={}))
    db.commit()
    return {"status": "recorded", "stocks": len(picks), "top": tenth}


# ---------------------------------------------------------------- results

def _random_share(session: date, nets: list[float], count: int, result: float) -> float:
    """Share of equally large random picks from the same stocks that this pick beat. Seeded by the date."""
    draws = np.random.default_rng(session.toordinal()).random((RANDOM_DRAWS, len(nets))).argpartition(count - 1, axis=1)[:, :count]
    means = np.asarray(nets)[draws].mean(axis=1)
    return round(float((means < result - 1e-12).mean() + (np.abs(means - result) <= 1e-12).mean() / 2), 4)


def score(db: Session, guard: Guard) -> dict:
    """Compare finished picks once, when every stock of that session has its result."""
    waiting = [p for p in db.scalars(select(ResearchShadowPick).where(ResearchShadowPick.scored_at.is_(None))
                                     .order_by(ResearchShadowPick.session))]
    report = {"waiting": len(waiting), "scored": 0, "integrity_failed": 0, "incomplete": 0}
    if not waiting:
        return report
    guard.check()
    days = [p.session for p in waiting]
    book = {r.session: r for r in db.scalars(select(ResearchShadowSession).where(ResearchShadowSession.session.in_(days)))}
    rows: dict[date, list] = {}
    for row in db.execute(select(ResearchShadowCandidate.session, ResearchShadowCandidate.symbol, ResearchShadowCandidate.bucket,
                                 ResearchShadowCandidate.buy_signals, ResearchShadowCandidate.outcomes)
                          .where(ResearchShadowCandidate.session.in_(days), ResearchShadowCandidate.eligible.is_(True))):
        rows.setdefault(row.session, []).append(row)
    cost = settings.research_shadow_round_trip_cost_bps / 10000
    for entry in waiting:
        found = rows.get(entry.session, [])
        if not found or any(KEY not in row.outcomes for row in found):
            continue
        intact = (entry.prediction_sha256 == _digest(entry.recipe_sha256, entry.fit_id, entry.session, entry.picks)
                  and entry.session in book and book[entry.session].summary.get("integrity") == "ok")
        entry.scored_at = datetime.now(UTC)
        if not intact:
            entry.summary = {"integrity": "failed"}
            report["integrity_failed"] += 1
            continue
        result = {row.symbol: row.outcomes[KEY] for row in found if row.outcomes[KEY] is not None}
        nets = lambda symbols: [result[s]["net"] for s in symbols if s in result]
        enough = lambda symbols: len(nets(symbols)) >= RECIPE["minimum_results"] * len(symbols) - 1e-9
        average = lambda symbols: _mean(nets(symbols)) if enough(symbols) else None
        picked = [symbol for symbol, _, bucket in entry.picks if bucket == "top"]
        listed = sorted(row.symbol for row in found)
        top, everyone = nets(picked), nets(listed)
        spy = [o["spy"] for o in result.values() if o.get("spy") is not None]
        counted = {"top_count": len(top), "top_picked": len(picked), "scored": len(everyone), "listed": len(listed)}
        if not (top and enough(picked) and enough(listed)):
            # A missing result is one that will never come: the average of the few left would stand for all.
            entry.summary = {"integrity": "ok", "complete": False, "top": None, "beat_random": None, **counted}
            report["incomplete"] += 1
            continue
        entry.summary = {
            "integrity": "ok", "complete": True, "top": _mean(top), "all": _mean(everyone),
            "bottom": average([symbol for symbol, _, bucket in entry.picks if bucket == "bottom"]),
            "formula": average([row.symbol for row in found if row.bucket == "top"]),
            "signalled": average([row.symbol for row in found if row.buy_signals > 0]),
            "spy": round(spy[0] - cost, 6) if spy else None, **counted,
            "beat_random": _random_share(entry.session, everyone, len(top), sum(top) / len(top))}
        report["scored"] += 1
    db.commit()
    return report


def run_learner(db: Session, session: date, now: datetime, guard: Guard) -> dict:
    """The learner's part of one after-close run, after the book froze the session and scored what ended."""
    if not settings.research_shadow_learner_enabled:
        return {"status": "disabled"}
    return {"status": "completed", "fit": fit(db, session, now, guard), "picks": pick(db, session, now),
            "results": score(db, guard)}


# ---------------------------------------------------------------- the report

def _evaluation(entries: list[ResearchShadowPick]) -> dict:
    from app.services.decision_evidence import sequential_verdict

    have = [e for e in entries if e.summary.get("integrity") == "ok" and e.summary.get("top") is not None]
    apart = set(_spaced([e.session for e in have], HORIZON))
    spaced = [e.summary for e in have if e.session in apart]
    # Averages come from the same separate sessions as the differences, so the table adds up.
    mean = lambda field: None if not (v := [s[field] for s in spaced if s.get(field) is not None]) \
        else round(100 * sum(v) / len(v), 3)
    comparisons = {}
    for name, field in COMPARISONS:
        gaps = [s["top"] - s[field] for s in spaced if s.get(field) is not None]
        comparisons[name] = {"other_pct": mean(field), "gap_pct": round(100 * sum(gaps) / len(gaps), 3) if gaps else None,
                             "sessions": len(gaps), "role": "the test" if name == "random" else "description only",
                             **({"test": sequential_verdict(gaps)} if name == "random" else {})}
    beat = [s["beat_random"] for s in spaced if s.get("beat_random") is not None]
    return {"sessions": len(have), "independent_sessions": len(spaced), "top_pct": mean("top"), "bottom_pct": mean("bottom"),
            "beat_random_share": round(sum(beat) / len(beat), 3) if beat else None, "comparisons": comparisons}


def _last_settled(now: datetime) -> date:
    """The latest session that can no longer be ranked, because the open after it has passed."""
    day = now.astimezone(NY).date() - timedelta(days=1)
    while not is_nyse_session(day) or session_bounds(_next_session(day))[0] > now:
        day -= timedelta(days=1)
    return day


def _absent(first: Optional[date], last: date, present: set[date]) -> int:
    """Exchange sessions from ``first`` to ``last`` that are not there. The calendar decides, not the rows we have."""
    return 0 if first is None else sum(1 for day in _sessions(first, last) if day not in present)


def learner_view(db: Session, records: list[ResearchShadowSession], *, now: Optional[datetime] = None) -> dict:
    """The learner's part of ``GET /stock-paper/research-shadow``. Read-only."""
    settled = _last_settled(now or datetime.now(UTC))
    entries = db.scalars(select(ResearchShadowPick).where(ResearchShadowPick.recipe_sha256 == RECIPE_SHA256)
                         .order_by(ResearchShadowPick.session).limit(RECIPE["judged_sessions"])).all()
    model = db.scalar(select(ResearchShadowFit).where(ResearchShadowFit.recipe_sha256 == RECIPE_SHA256)
                      .order_by(ResearchShadowFit.id.desc()).limit(1))
    fits, first_fit = db.execute(select(func.count(), func.min(ResearchShadowFit.through_session))
                                 .where(ResearchShadowFit.recipe_sha256 == RECIPE_SHA256)).one()
    latest = entries[-1] if entries else None
    # Every evening from the first fit on should have been ranked, until the record is full.
    full = len(entries) >= RECIPE["judged_sessions"]
    return {
        "enabled": settings.research_shadow_learner_enabled, "version": RECIPE["version"], "recipe": RECIPE,
        "recipe_digest": RECIPE_SHA256[:12],
        "learned_from": {"completed_sessions": len(_completed(records)), "needed": RECIPE["minimum_sessions"],
                         "not_recorded": _absent(records[0].session if records else None, settled, {r.session for r in records})},
        "fits": fits,
        "model": None if model is None else {
            "fitted_at": model.fitted_at, "through_session": model.through_session, "sessions": model.sessions,
            "stock_sessions": model.stock_sessions, "protected_left_out": model.protected_left_out, "weights": model.weights},
        "record": {"sessions": len(entries), "judged_sessions": RECIPE["judged_sessions"],
                   "first_session": entries[0].session if entries else None,
                   "missed": _absent(first_fit, latest.session if full else settled, {e.session for e in entries}),
                   "incomplete": sum(1 for e in entries if e.summary.get("complete") is False),
                   "integrity_failed": sum(1 for e in entries if e.summary.get("integrity") == "failed")},
        "evaluation": _evaluation(entries),
        "latest_picks": {"session": latest.session if latest else None, "frozen_at": latest.frozen_at if latest else None,
                         "digest": latest.prediction_sha256[:12] if latest else None,
                         "top": [symbol for symbol, _, bucket in latest.picks if bucket == "top"] if latest else []},
    }
