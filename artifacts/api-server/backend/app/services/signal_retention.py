"""Keep the stored signals from filling the database.

The cycle stores a signal for every stock and strategy each minute, about
135,000 rows and 240 MB on a trading day, and nearly all of them say "nothing
to do". After ``SIGNAL_DETAIL_DAYS`` only these stay:

* every BUY and SELL, and every HOLD that was a BUY held back by an entry
  window or a gate (the forward experiments and the missed-trade report);
* every signal an order points at;
* the last signal of each stock, strategy and UTC day (the strategy comparison
  asks whether a strategy looked at a stock that day).

The ledger also stores one "signal generated" event per signal. It only repeats
the signal's number, stock and strategy, and nothing reads it, so after the
same time those events go too.

PostgreSQL reuses the freed space for new rows. The file does not get smaller.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import time as clock

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, aliased

from app.core.config import settings
from app.models import AuditLog, LiveBrokerOrder, StockPaperLedgerEvent, StockPaperOrder, Strategy, StrategySignal
from app.services.audit import write_audit_log

EVENT = "signal_retention"
BATCH = 20_000
MAX_SECONDS = 600.0  # the first nights have weeks to catch up with; the rest waits for the next night


def _through(db: Session) -> date | None:
    """The last day that is already done."""
    row = db.scalars(select(AuditLog).where(AuditLog.event_type == EVENT).order_by(AuditLog.id.desc()).limit(1)).first()
    return date.fromisoformat(row.payload["through"]) if row is not None and (row.payload or {}).get("through") else None


def _thin_day(db: Session, strategy_id: int, day: date) -> int:
    """Delete one strategy's repeated HOLDs of one UTC day."""
    start = datetime.combine(day, time.min)
    that_day = (StrategySignal.strategy_id == strategy_id, StrategySignal.signal_time >= start,
                StrategySignal.signal_time < start + timedelta(days=1))
    last = select(func.max(StrategySignal.id)).where(*that_day).group_by(StrategySignal.symbol)
    keep = list(db.scalars(last))
    removed = db.execute(delete(StrategySignal).where(
        *that_day, StrategySignal.action == "HOLD", StrategySignal.id.not_in(keep),
        StrategySignal.features["entry_timing"]["withheld_action"].as_string().is_(None),
        StrategySignal.features["gated_action"].as_string().is_(None),
        ~select(StockPaperOrder.id).where(StockPaperOrder.signal_id == StrategySignal.id).exists(),
        ~select(LiveBrokerOrder.id).where(LiveBrokerOrder.signal_id == StrategySignal.id).exists(),
    ).execution_options(synchronize_session=False)).rowcount
    db.commit()
    return removed


def _drop_events(db: Session, before: datetime, deadline: float) -> tuple[int, bool]:
    removed = 0
    while clock.monotonic() < deadline:
        event = aliased(StockPaperLedgerEvent)
        ids = select(event.id).where(event.event_type == "signal", event.status == "generated",
                                     event.created_at < before).limit(BATCH)
        gone = db.execute(delete(StockPaperLedgerEvent).where(StockPaperLedgerEvent.id.in_(ids))
                          .execution_options(synchronize_session=False)).rowcount
        db.commit()
        removed += gone
        if gone < BATCH:
            return removed, True
    return removed, False


def thin_old_signals(db: Session, *, now: datetime) -> dict:
    """Thin whole days, oldest first, in short transactions. A stopped run goes on the next night."""
    deadline = clock.monotonic() + MAX_SECONDS
    last_day = (now - timedelta(days=settings.signal_detail_days + 1)).date()
    done = _through(db)
    if done is None:
        oldest = db.scalar(select(StrategySignal.signal_time).order_by(StrategySignal.id).limit(1))
        if oldest is None:
            return {"status": "complete", "signals": 0, "events": 0, "through": None}
        done = oldest.date() - timedelta(days=1)
    strategies = list(db.scalars(select(Strategy.id)))
    signals = 0
    started = done
    while done < last_day and clock.monotonic() < deadline:
        signals += sum(_thin_day(db, strategy_id, done + timedelta(days=1)) for strategy_id in strategies)
        done += timedelta(days=1)
    events, caught_up = _drop_events(db, datetime.combine(last_day + timedelta(days=1), time.min, tzinfo=now.tzinfo), deadline)
    if done > started or events:
        write_audit_log(db, event_type=EVENT, entity_type="strategy_signal", action="thin", status="complete",
                        message=f"Removed {signals} repeated HOLD signals and {events} signal events up to {done}",
                        payload={"through": done.isoformat(), "signals": signals, "events": events,
                                 "detail_days": settings.signal_detail_days})
        db.commit()
    return {"status": "complete" if done >= last_day and caught_up else "partial", "signals": signals, "events": events,
            "through": done.isoformat()}
