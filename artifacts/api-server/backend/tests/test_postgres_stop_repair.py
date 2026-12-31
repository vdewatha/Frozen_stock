"""Stop repair during an automatic pause, on a real PostgreSQL server (crisis faults 2, 3 and 4).

The repair reads the pauses in force, the resolution events of lost orders
(JSON payloads and time zones) and the stored broker records; SQLite is lenient
about all three.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.models.stock_paper import StockPaperBrokerActivity, StockPaperOrder
from app.services import stock_recovery
from app.services.stock_exit_rearm import rearm_broker_exits
from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account
from tests.test_activity_stream_unread import FEE, labelled
from tests.test_alpaca_activity_ledger import ReadOnlyBroker, cash_event
from tests.test_postgres_account_locks import ledger  # noqa: F401  fixture
from tests.test_stock_exit_rearm import RearmGateway, _account_row, _position
from tests.test_stock_paper_ledger import FakeAlpaca

pytestmark = pytest.mark.postgres


def _repair(engine, **gateway):
    with Session(engine) as db:
        return rearm_broker_exits(db, RearmGateway(positions=[_position("10")], **gateway))


def test_a_lost_stop_is_sent_again_while_the_monitor_has_paused_trading(ledger):  # noqa: F811
    engine = ledger.engine
    broker = FakeAlpaca(account=_account_row(), positions=[_position("10")])
    with Session(engine) as db:
        initialize_stock_paper_account(db, broker)
        stock_recovery.enter_stock_recovery(db, reason="test pause", actor="stock_monitor")
        db.commit()
    assert _repair(engine, timeout=True)["status"] == "halted"  # the reply is lost
    with Session(engine) as db:
        db.query(StockPaperOrder).one().submission_attempted_at = datetime.now(timezone.utc) - timedelta(minutes=6)
        db.commit()
        reconcile_stock_paper_account(db, broker)
        assert db.query(StockPaperOrder).one().status == "rejected"
    assert _repair(engine)["submitted_count"] == 1

    with Session(engine) as db:  # an operator's Cancel orders on top wants no resting order
        stock_recovery.enter_operator_pause(db, reason="cancel", actor="user_op")
        db.commit()
    assert "fight cancel/flatten" in _repair(engine)["reason"]


def test_a_cash_record_keeps_its_stream_labels_through_an_unread_stream(ledger):  # noqa: F811
    engine, broker = ledger.engine, ReadOnlyBroker()
    with Session(engine) as db:
        initialize_stock_paper_account(db, broker, activity_contract="alpaca-activities-v2")
        broker.cash = "999.98"
        for served in (FEE, labelled(FEE), FEE):
            broker.rows = [cash_event(), served]
            assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        stored = db.query(StockPaperBrokerActivity).filter_by(broker_activity_id="fee").one()
        assert stored.raw_payload == labelled(FEE)
