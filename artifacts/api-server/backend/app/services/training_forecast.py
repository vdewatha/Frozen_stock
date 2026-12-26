"""When can the next model be trained, and what is in the way?

A model keeps the last part of its history untouched for one final score: the
last 20% of usable dates for a model that may be bound to a paper trial, the
last 50 dates for a research-only one (``stock_training.holdout_boundary``).
A new holdout may not overlap any earlier reservation that shares a symbol
(``stock_training_jobs._reserve_holdout``).  So the scheduled run is deferred
until enough new sessions exist for a holdout that starts after every earlier
one ends, and the wait for a bindable model grows with the history.  Automated
runs never train a research-only model, because its score would use up dates
the next bindable one needs; the research lane shows what a person could start.

This report applies those same two rules to today's stored prices and
reservations, then to the calendar ahead, one session at a time, and says on
which session the scheduled run first passes.  It reads only; it reserves
nothing, trains nothing and changes no rule.  It forecasts the holdout rule
alone: the feed, reconciliation and ledger checks of the day still apply.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import MarketPrice, StockDatasetSnapshot, StockHoldoutReservation, StockTrainingJob
from app.services.exchange_sessions import is_nyse_session
from app.services.stock_training import holdout_boundary, labelled_frame

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
# The scheduled challenger's fixed request (tasks.jobs.scheduled_stock_challenger_retraining_job).
SCHEDULED_HORIZON = 5
MAX_SESSIONS_AHEAD = 2520  # ten years
SCOPE = ("Forecast of the holdout rule only, from stored prices and reservations. It assumes every coming "
         "session adds a bar for each symbol and that no other run reserves a holdout first. Research-only runs "
         "are never scheduled; one started by hand would push the other date back. The day's feed, "
         "reconciliation and ledger checks still apply. Nothing here reserves, trains or changes a rule.")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _stamp(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _next_session(day: date) -> date:
    day += timedelta(days=1)
    while not is_nyse_session(day):
        day += timedelta(days=1)
    return day


def _holdout(raw: list[date], decisions: list[date], research_only: bool) -> Optional[tuple[datetime, datetime, int]]:
    """(start, end, sessions) of the holdout a run on this history would reserve."""
    if len(raw) < 200 or not decisions:
        return None
    boundary = holdout_boundary(len(decisions), research_only=research_only)
    if boundary <= 0 or boundary >= len(decisions):
        return None
    return (_stamp(decisions[boundary]), _stamp(raw[-1]) + timedelta(days=SCHEDULED_HORIZON + 1),
            len(decisions) - boundary)


def _blocking(window: tuple[datetime, datetime, int], reservations: list[dict]) -> list[dict]:
    start, end, _ = window
    return [row for row in reservations if row["_start"] < end and start < row["_end"]]


def _lane(raw: list[date], decisions: list[date], label_rows: int, reservations: list[dict],
          research_only: bool, runs: int = 2) -> dict[str, Any]:
    """Walk the calendar forward until a run's holdout clears every reservation; then once more."""
    raw, decisions, reservations = list(raw), list(decisions), list(reservations)
    now = _holdout(raw, decisions, research_only)
    result: dict[str, Any] = {
        "holdout_rule": "the last 50 usable dates" if research_only else "the last 20% of usable dates",
        "eligible_now": bool(now) and not _blocking(now, reservations),
        "holdout_if_run_now": None if not now else {"start": now[0].date().isoformat(),
                                                    "end": now[1].date().isoformat(), "sessions": now[2]},
        "blocked_by": [row["id"] for row in _blocking(now, reservations)] if now else [],
        "runs": [],
    }
    base, ahead, previous = len(raw), 0, 0
    while len(result["runs"]) < runs and ahead <= MAX_SESSIONS_AHEAD:
        window = _holdout(raw, decisions, research_only)
        if window and not _blocking(window, reservations):
            run_on = _next_session(raw[-1])
            result["runs"].append({
                "data_through": raw[-1].isoformat(), "run_session": run_on.isoformat(),
                "sessions_to_wait": len(raw) - base, "sessions_since_previous_run": len(raw) - base - previous,
                "holdout_start": window[0].date().isoformat(), "holdout_end": window[1].date().isoformat(),
                "holdout_sessions": window[2], "development_dates": len(decisions) - window[2],
            })
            previous = len(raw) - base
            reservations.append({"id": None, "_start": window[0], "_end": window[1]})
        raw.append(_next_session(raw[-1]))
        ahead += 1
        # A date gains its label once ``label_rows`` later bars exist.
        if len(raw) > label_rows and raw[-1 - label_rows] > decisions[-1]:
            decisions.append(raw[-1 - label_rows])
    return result


def _reservations(db: Session, symbols: set[str]) -> list[dict]:
    rows = db.execute(
        select(StockHoldoutReservation, StockDatasetSnapshot, StockTrainingJob)
        .join(StockDatasetSnapshot, StockDatasetSnapshot.snapshot_id == StockHoldoutReservation.snapshot_id, isouter=True)
        .join(StockTrainingJob, StockTrainingJob.id == StockHoldoutReservation.reserved_by_job_id, isouter=True)
        .order_by(StockHoldoutReservation.period_start)).all()
    out = []
    for reservation, snapshot, job in rows:
        if not symbols.intersection(reservation.universe or []):
            continue
        bindable = bool(snapshot and (snapshot.metadata_json or {}).get("binding_eligible") is True)
        out.append({
            "id": reservation.id, "kind": "qualified" if bindable else "research",
            "start": _utc(reservation.period_start).date().isoformat(),
            "end": _utc(reservation.period_end).date().isoformat(),
            "symbols": sorted(reservation.universe or []), "horizon_days": reservation.horizon_days,
            "provider": snapshot.provider if snapshot else None,
            "cutoff": snapshot.cutoff_date.isoformat() if snapshot else None,
            "trigger": job.trigger if job else None, "job_status": job.status if job else None,
            "model": (job.result_run_id or "")[:8] or None if job else None,
            "_start": _utc(reservation.period_start), "_end": _utc(reservation.period_end),
        })
    return out


def build_forecast(db: Session, *, now: Optional[datetime] = None) -> dict[str, Any]:
    from app.services.learning_evidence import calendar_history, prior_session

    now = _utc(now or datetime.now(UTC))
    today = now.astimezone(NY).date()
    completed = prior_session(today)
    symbols = sorted(settings.stock_learning_default_symbols)
    base = {"generated_at": now.isoformat(), "scope": SCOPE, "symbols": symbols, "horizon_days": SCHEDULED_HORIZON,
            "last_completed_session": completed.isoformat()}
    reservations = _reservations(db, set(symbols))
    public = [{key: value for key, value in row.items() if not key.startswith("_")} for row in reservations]
    provider, coverage = calendar_history(db, symbols, completed, settings.stock_learning_default_provider)
    if provider is None:
        return base | {"status": "unavailable", "reservations": public, "provider": None,
                       "reason": f"No verified source has 756 daily bars for every symbol through {completed}.",
                       "coverage": coverage}
    rows = db.execute(select(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.open, MarketPrice.close,
                             MarketPrice.volume)
                      .where(MarketPrice.symbol.in_(symbols), MarketPrice.source == provider,
                             MarketPrice.price_date <= completed)).all()
    frame = pd.DataFrame(rows, columns=["symbol", "date", "open", "close", "volume"])
    for column in ("open", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["date"] = pd.to_datetime(frame.date, utc=True)
    raw = sorted({stamp.date() for stamp in frame.date})
    usable = labelled_frame(frame, SCHEDULED_HORIZON, fee_rate=0.0005, slippage_rate=0.0005)
    decisions = sorted({stamp.date() for stamp in usable.date})
    if not decisions:
        return base | {"status": "unavailable", "reservations": public, "provider": provider,
                       "reason": "The stored history has no usable decision date yet."}
    label_rows = sum(1 for day in raw if day > decisions[-1])
    return base | {
        "status": "ok", "reason": None, "provider": provider, "reservations": public,
        "history": {"first": raw[0].isoformat(), "last": raw[-1].isoformat(), "dates": len(raw),
                    "usable_dates": len(decisions), "warm_up_dates": raw.index(decisions[0]),
                    "label_dates": label_rows},
        "qualified": _lane(raw, decisions, label_rows, reservations, research_only=False),
        "research": _lane(raw, decisions, label_rows, reservations, research_only=True),
    }


_CACHE: dict[tuple, dict] = {}


def training_forecast(db: Session, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """``GET /stock/training/forecast``. Cached per process until a session passes or a holdout is reserved."""
    now = _utc(now or datetime.now(UTC))
    try:
        count, latest = db.execute(select(func.count(), func.max(StockHoldoutReservation.id))).one()
        key = (now.astimezone(NY).date(), count, latest, tuple(sorted(settings.stock_learning_default_symbols)),
               settings.stock_learning_default_provider)
        if key not in _CACHE:
            _CACHE.clear()
            _CACHE[key] = build_forecast(db, now=now)
        return _CACHE[key]
    except Exception as error:  # a report: never break the page that shows it
        return {"status": "unavailable", "scope": SCOPE, "reservations": [],
                "reason": f"The forecast could not be calculated ({error.__class__.__name__})"}
