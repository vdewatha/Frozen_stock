"""Old "nothing to do" signals go; everything a report or an order reads stays."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import AuditLog, StockPaperAccount, StockPaperLedgerEvent, StockPaperOrder, Strategy, StrategySignal
from app.services import signal_retention, strategy_diversification
from app.services.signal_retention import thin_old_signals

NOW = datetime(2027, 1, 29, 8, 40, tzinfo=timezone.utc)
OLD, RECENT = datetime(2027, 1, 4, 15), datetime(2027, 1, 22, 15)
WITHHELD = {"entry_timing": {"withheld_action": "BUY"}}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Strategy(id=n, name=f"s{n}", strategy_type="rsi_mean_reversion", parameters={}) for n in (1, 2)])
        session.commit()
        yield session
    engine.dispose()


def _signal(db, at, action="HOLD", features=None, strategy=1, symbol="AAPL"):
    row = StrategySignal(strategy_id=strategy, symbol=symbol, signal_time=at, action=action, features=features or {"rule": "x"})
    db.add(row)
    db.flush()
    db.add(StockPaperLedgerEvent(event_type="signal", status="generated", actor="system", created_at=at.replace(tzinfo=timezone.utc),
                                 payload={"signal_id": row.id}))
    return row.id


def _ids(db):
    return {id_ for (id_,) in db.query(StrategySignal.id)}


def test_only_old_repeated_holds_are_removed(db):
    minute = timedelta(minutes=1)
    gone = {_signal(db, OLD + n * minute) for n in range(3)}
    ordered = _signal(db, OLD + 3 * minute)
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="a", currency="USD", status="reconciled", cash=1, buying_power=1, equity=1,
                                raw_payload={})
    db.add(account)
    db.flush()
    db.add(StockPaperOrder(account_id=account.id, signal_id=ordered, client_order_id="c", symbol="AAPL",
                           side="buy", quantity=1, status="filled", order_type="market", source="test"))
    stay = {ordered, _signal(db, OLD + 4 * minute, "BUY"), _signal(db, OLD + 5 * minute, "SELL"),
            _signal(db, OLD + 6 * minute, features=WITHHELD), _signal(db, OLD + 7 * minute, features={"gated_action": "BUY"}),
            _signal(db, OLD, symbol="KO"), _signal(db, OLD, strategy=2)}
    last = _signal(db, OLD + 8 * minute)
    recent = {_signal(db, RECENT + n * minute) for n in range(3)}
    db.add(StockPaperLedgerEvent(event_type="reconcile", status="reconciled", actor="system", created_at=NOW - timedelta(days=20)))
    db.commit()

    before = {(row[0], row[1], row[2]): row[3] for row in strategy_diversification.signal_rows(db, [1, 2], OLD - timedelta(days=1))}
    report = thin_old_signals(db, now=NOW)

    assert (report["status"], report["signals"], report["through"]) == ("complete", 3, "2027-01-18")
    assert _ids(db) == stay | {last} | recent and not gone & _ids(db)
    assert {(r[0], r[1], r[2]): r[3] for r in strategy_diversification.signal_rows(db, [1, 2], OLD - timedelta(days=1))} == before
    # Of the ledger only the signal events of those days went.
    assert db.query(StockPaperLedgerEvent).filter_by(event_type="signal").count() == len(recent)
    assert db.query(StockPaperLedgerEvent).filter_by(event_type="reconcile").count() == 1
    assert db.query(AuditLog).filter_by(event_type="signal_retention").one().payload["signals"] == 3
    # The next run starts where this one ended and finds nothing.
    assert thin_old_signals(db, now=NOW)["signals"] == 0
    assert db.query(AuditLog).filter_by(event_type="signal_retention").count() == 1


def test_a_run_that_is_out_of_time_goes_on_the_next_night(db, monkeypatch):
    for day in range(3):
        for n in range(4):
            _signal(db, OLD + timedelta(days=day, minutes=n))
    db.commit()
    ticks = iter([0.0, 1.0, 2.0] + [9999.0] * 50)  # room for two days: the empty one before, and the first
    monkeypatch.setattr(signal_retention.clock, "monotonic", lambda: next(ticks))
    first = thin_old_signals(db, now=NOW)
    assert (first["status"], first["signals"], first["through"]) == ("partial", 6, "2027-01-05")
    monkeypatch.undo()
    second = thin_old_signals(db, now=NOW)
    assert (second["status"], second["signals"]) == ("complete", 3)
    assert db.query(StrategySignal).count() == 3


def test_an_empty_database_is_fine(db):
    assert thin_old_signals(db, now=NOW) == {"status": "complete", "signals": 0, "events": 0, "through": None}
    assert settings.signal_detail_days >= 2
