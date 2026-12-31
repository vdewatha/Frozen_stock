"""Late broker activity: hold instead of halt, and clear the review flag on an exact replay.

On 2026-11-09 Alpaca moved cash and positions for a QQQ take-profit about 25
minutes before it posted the FILL activity; every reconcile in between halted
the account, and the recovery pause then needed an operator Resume.
"""
from datetime import datetime, timedelta, timezone

from app.models import StockPaperRecoveryEvent, StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent
from app.services.stock_paper_ledger import reconcile_stock_paper_account
from app.services.stock_recovery import classify_recovery_halt
from tests.test_alpaca_activity_ledger import fill_event, initialize, ledger, report, set_position  # noqa: F401

UTC = timezone.utc


def filled_order(minutes_ago, **changes):
    filled_at = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return {"id": "order", "client_order_id": "ext-order", "symbol": "SPY", "side": "buy", "qty": "2",
            "filled_qty": "2", "filled_avg_price": "100", "filled_at": filled_at, "created_at": filled_at,
            "status": "filled", "type": "market", "time_in_force": "day", **changes}


def broker_moved_before_activity(broker, minutes_ago=10, **order_changes):
    """Cash and position reflect a 2 x $100 buy; the FILL activity is not posted yet."""
    broker.cash = "800"
    set_position(broker)
    broker.order_rows = [filled_order(minutes_ago, **order_changes)]


def events(db, kind):
    return db.query(StockPaperLedgerEvent).filter_by(event_type=kind).count()


def test_recent_fill_without_activity_is_held_not_halted(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker_moved_before_activity(broker)
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "reconciled"
    assert not result["account"]["unexplained_residual"]
    assert not result["account"]["accounting_verified"]
    assert report(db)["late_activity"]["pending_fills"][0]["order_id"] == "order"
    assert events(db, "activity_pending") == 1
    # The activity posts: the replay now matches on its own.
    broker.rows.append(fill_event())
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "reconciled"
    assert report(db)["status"] == "matched"
    assert "late_activity" not in report(db)


def test_fill_older_than_the_grace_still_halts(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker_moved_before_activity(broker, minutes_ago=180)
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted"
    assert result["account"]["unexplained_residual"]
    assert events(db, "activity_pending") == 0


def test_gap_not_exactly_explained_still_halts(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker_moved_before_activity(broker)
    broker.cash = "799.99"  # one cent the pending fill does not explain
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    assert events(db, "activity_pending") == 0


def test_exact_replay_clears_the_review_flag_and_lets_auto_resume_classify_it(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.cash = "999"  # unexplained, no order to explain it
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    state = db.get(StockPaperRecoveryState, 1)
    assert state.accounting_review_required
    # The monitor paused on its broker/reconciliation health checks (an explained class).
    state.status = "cooldown"
    db.add(StockPaperRecoveryEvent(
        action="pause", status="paused", actor="stock_monitor", reason="monitor breach", event_sha256="a" * 64,
        payload={"monitor_breach_keys": ["health.broker", "health.reconciliation"],
                 "prior_status": "armed", "prior_kill_switch": False},
    ))
    db.commit()
    assert not classify_recovery_halt(db)["explained"]
    broker.cash = "1000"  # the late evidence arrives and the replay is exact
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "reconciled"
    db.refresh(state)
    assert not state.accounting_review_required
    assert state.accounting_reviewed_by == "stock_reconciler"
    payload = db.query(StockPaperLedgerEvent).filter_by(event_type="accounting_residual_reclassified").one().payload
    assert payload["accounting_review_cleared"] is True
    classified = classify_recovery_halt(db)
    assert classified["explained"] and classified["class"] == "transient_broker"


def test_review_flag_untouched_when_no_exact_replay(ledger):
    db, broker = ledger
    initialize(db, broker)
    broker.cash = "999"
    reconcile_stock_paper_account(db, broker)
    reconcile_stock_paper_account(db, broker)
    assert db.get(StockPaperRecoveryState, 1).accounting_review_required
    assert db.query(StockPaperAccount).one().unexplained_residual


# --- a fractional share is held: the broker's cent rounding is part of every gap (crisis fault 1) ---

def fractional(db, broker):
    """0.013 SPY bought at 764.908: 9.943804 replayed, 9.94 settled."""
    initialize(db, broker)
    broker.rows.append(fill_event(id="slow", order_id="slow", qty="0.013", price="764.908",
                                  transaction_time=datetime.now(UTC).isoformat()))
    broker.cash = "990.06"
    set_position(broker, "0.013")
    broker.order_rows = [filled_order(1, id="slow", client_order_id="ext-slow", qty="0.013", filled_qty="0.013",
                                      filled_avg_price="764.908")]
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


def position_rows(broker, spy, qqq):
    set_position(broker, spy)
    broker.position_rows.append({**broker.position_rows[0], "symbol": "QQQ", "qty": qqq, "market_value": "0"})


def test_a_late_fill_beside_a_fractional_share_is_held_not_halted(ledger):
    db, broker = ledger
    fractional(db, broker)
    broker.cash = "790.06"
    set_position(broker, "2.013")
    broker.order_rows.append(filled_order(10))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["late_activity"]["pending_fills"][0]["order_id"] == "order"
    broker.rows.append(fill_event(transaction_time=datetime.now(UTC).isoformat()))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert "late_activity" not in report(db)


def test_a_cent_too_much_beside_a_fractional_share_still_halts(ledger):
    db, broker = ledger
    fractional(db, broker)
    broker.cash = "790.05"
    set_position(broker, "2.013")
    broker.order_rows.append(filled_order(10))
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    assert events(db, "activity_pending") == 0


def test_a_late_fill_is_not_explained_with_rounding_turned_off(ledger, monkeypatch):
    from app.core.config import settings

    db, broker = ledger
    fractional(db, broker)
    monkeypatch.setattr(settings, "alpaca_paper_cent_rounding_explained", False)
    broker.cash = "790.06"
    set_position(broker, "2.013")
    broker.order_rows.append(filled_order(10))
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def part_filled(qty="3", filled="1", average="100", minutes_ago=5, **changes):
    """Alpaca dates only a finished fill, so ``filled_at`` is empty."""
    updated = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return filled_order(minutes_ago, symbol="QQQ", qty=qty, filled_qty=filled, filled_avg_price=average,
                        filled_at=None, updated_at=updated, status="partially_filled", **changes)


def own_order(db, broker):
    """The app's own QQQ order, so that the open part is not somebody else's."""
    from decimal import Decimal

    from app.models.stock_paper import StockPaperOrder

    db.add(StockPaperOrder(account_id=db.query(StockPaperAccount).one().id, client_order_id="ext-order", symbol="QQQ",
                           side="buy", quantity=Decimal("3"), order_type="market", time_in_force="day",
                           status="accepted", broker_order_id="order", reserved_cash=Decimal("0"),
                           source="scheduled_paper_signal"))
    db.commit()


def test_a_part_filled_order_beside_a_fractional_share_does_not_halt(ledger):
    db, broker = ledger
    fractional(db, broker)
    own_order(db, broker)
    broker.cash = "890.06"
    position_rows(broker, "0.013", "1")
    broker.order_rows.append(part_filled())
    # First the part is at the broker only, then its activity is posted.
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["late_activity"]["pending_fills"][0]["qty"] == "1"
    broker.rows.append(fill_event(symbol="QQQ", qty="1", transaction_time=datetime.now(UTC).isoformat()))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert report(db)["cash_rounding_explained"] is True and "late_activity" not in report(db)
    # A third part of a three-way average: the unposted part's price is a quotient.
    broker.order_rows[-1] = part_filled(filled="3", average="100.0033333333")
    broker.cash = "690.05"
    position_rows(broker, "0.013", "3")
    broker.order_rows[-1]["status"] = "filled"
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    broker.cash = "690.04"
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


def test_an_old_part_fill_that_was_never_posted_still_halts(ledger):
    db, broker = ledger
    fractional(db, broker)
    own_order(db, broker)
    broker.cash = "890.06"
    position_rows(broker, "0.013", "1")
    broker.order_rows.append(part_filled(minutes_ago=120))
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
