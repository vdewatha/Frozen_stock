"""After "Cancel orders" or an unfinished "Cancel and flatten" an open alert names the shares without a stop-loss."""
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

from app.models import Notification, StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperOrder, StockPaperPosition
from app.services import shares_without_stop as told
from app.services import stock_recovery as recovery
from app.services.notifications import trading_blocking_critical_filter
from app.services.stock_paper_ledger import halt_stock_paper_account
from tests.test_operator_stops_hold import _age, _system_pause, db  # noqa: F401  the fixture
from tests.test_stock_paper_ledger import FakeAlpaca


def _hold(db, symbol, quantity, stop=True):  # noqa: F811
    account = db.query(StockPaperAccount).one()
    db.add(StockPaperPosition(account_id=account.id, symbol=symbol, quantity=Decimal(quantity), average_entry_price=Decimal("100"),
                              observed_at=datetime.now(timezone.utc), raw_payload={}))
    if stop:
        db.add(StockPaperOrder(account_id=account.id, client_order_id=f"stop-{symbol}", broker_order_id=f"b-{symbol}", symbol=symbol,
                               side="sell", quantity=Decimal(quantity), order_type="stop", stop_price=Decimal("90"),
                               time_in_force="gtc", order_class="simple", leg_role="stop_loss", status="new", source="test",
                               reserved_cash=Decimal("0"), uncertain_submission=False, raw_payload={}))
    db.commit()


def _alerts(db, status="open"):  # noqa: F811
    db.expire_all()
    return [row.message for row in db.query(Notification).filter_by(source=told.SOURCE, status=status)]


def _tell(db):  # noqa: F811
    told.tell_shares_without_stop(db)
    db.commit()
    return _alerts(db)


def _cancel_orders(db):  # noqa: F811
    """The button, at a broker that goes on holding what it held."""
    rows = [{"symbol": row.symbol, "qty": str(row.quantity), "qty_available": str(row.quantity), "avg_entry_price": "100",
             "current_price": "100", "market_value": str(row.quantity * 100), "side": "long"} for row in db.query(StockPaperPosition)]
    recovery.cancel_open_stock_orders(db, actor="user_op", gateway=FakeAlpaca(positions=rows))


def _broker_cancelled(db):  # noqa: F811
    for row in db.query(StockPaperOrder).filter_by(status="pending_cancel"):
        row.status = "canceled"
    db.commit()


def test_cancel_orders_is_followed_by_one_open_alert_until_trading_resumes(db):  # noqa: F811
    _hold(db, "AMD", "3")
    _hold(db, "MSFT", "1")
    assert _tell(db) == []                                   # both have their stop
    _cancel_orders(db)
    assert _tell(db) == []                                   # the answer on the screen has just said it
    _age(db, 6)
    assert "AMD 3, MSFT 1" in _tell(db)[0]                   # a stop that is being cancelled protects nothing
    _broker_cancelled(db)
    assert len(_tell(db)) == 1
    db.query(StockPaperPosition).filter_by(symbol="AMD").delete()
    (message,) = _tell(db)                                   # the same alert, with what is true now
    assert "MSFT 1" in message and "AMD" not in message and "Resume paper recovery" in message
    assert db.query(Notification).filter(trading_blocking_critical_filter(), Notification.source == told.SOURCE).count() == 0
    db.query(StockPaperPosition).delete()
    assert _tell(db) == [] and len(_alerts(db, "resolved")) == 1


def test_the_alert_ends_when_paper_trading_resumes(db):  # noqa: F811
    _hold(db, "MSFT", "1")
    _cancel_orders(db)
    _broker_cancelled(db)
    _age(db, 30)
    assert _tell(db)
    db.get(StockPaperRecoveryState, 1).status = "resumable"  # now the repair puts a stop back, and has its own alert
    db.commit()
    assert _tell(db) == [] and len(_alerts(db, "resolved")) == 1


def test_a_halt_and_the_apps_own_pause_say_nothing_because_stops_are_put_back(db):  # noqa: F811
    _hold(db, "MSFT", "1", stop=False)
    _system_pause(db)
    _age(db, 30)
    assert _tell(db) == []
    halt_stock_paper_account(db, "Something looks wrong")
    _age(db, 30)
    assert _tell(db) == []


def test_slow_book_holdings_are_left_out_and_a_waiting_sale_is_named(db):  # noqa: F811
    _hold(db, "SGOV", "190", stop=False)
    _hold(db, "MSFT", "2")
    _cancel_orders(db)
    _broker_cancelled(db)
    order = db.query(StockPaperOrder).one()
    order.status, order.leg_role, order.order_type, order.limit_price = "new", None, "limit", Decimal("95")   # the sale of a flatten
    db.commit()
    _age(db, 30)
    with patch("app.services.target_weight_book.book_symbols", return_value=frozenset({"SGOV", "VOO"})):
        (message,) = _tell(db)
    assert "MSFT 2 (a sale is waiting at the broker)" in message and "SGOV" not in message


def test_after_an_unfinished_press_the_advice_is_one_that_works(db):  # noqa: F811
    _hold(db, "MSFT", "1")
    _cancel_orders(db)
    db.get(StockPaperRecoveryState, 1).status = "paused"  # as after a sale the broker rejected: Resume is refused
    db.commit()
    _age(db, 30)
    assert "press Cancel orders until it reports nothing left, then Resume" in _tell(db)[0]
    _broker_cancelled(db)
    db.get(StockPaperRecoveryState, 1).status = "revalidation_required"
    db.commit()
    assert "Press Resume paper recovery to have the stops put back" in _tell(db)[0]


def test_a_stop_placed_by_hand_counts(db):  # noqa: F811
    _hold(db, "MSFT", "3")
    _cancel_orders(db)
    _broker_cancelled(db)
    account = db.query(StockPaperAccount).one()
    by_hand = StockPaperOrder(account_id=account.id, client_order_id="mine", broker_order_id="b-mine", symbol="MSFT", side="sell",
                              quantity=Decimal("3"), order_type="stop", stop_price=Decimal("90"), time_in_force="gtc", status="new",
                              source="broker_import", reserved_cash=Decimal("0"), uncertain_submission=False, raw_payload={})
    db.add(by_hand)
    db.commit()
    _age(db, 30)
    assert _tell(db) == []
    by_hand.quantity = Decimal("1")
    db.commit()
    assert "No stop-loss protects MSFT 2, and" in _tell(db)[0]


def test_the_five_minute_check_tells_and_a_failure_there_does_not_break_it(db, monkeypatch):  # noqa: F811
    from app.tasks import jobs

    _hold(db, "MSFT", "1")
    _cancel_orders(db)
    _broker_cancelled(db)
    _age(db, 30)
    monkeypatch.setattr(jobs, "_run_job", lambda name, work: work(db))
    monkeypatch.setattr("app.services.stock_paper_ledger.reconcile_stock_paper_account", lambda db: {"account_status": "halted"})
    monkeypatch.setattr("app.services.stock_exit_rearm.rearm_broker_exits", lambda db: {"status": "skipped"})
    assert jobs.stock_paper_broker_reconciliation_job()["status"] == "complete"
    assert "MSFT 1" in _alerts(db)[0]
    monkeypatch.setattr(told, "tell_shares_without_stop", lambda db: 1 / 0)
    assert jobs.stock_paper_broker_reconciliation_job()["status"] == "complete"
