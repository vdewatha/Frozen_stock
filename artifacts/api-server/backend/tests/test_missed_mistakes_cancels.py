"""Cancelling orders at Alpaca before something else is sent (12-31 deliberate-mistake run).

The one that matters most: the app may sell shares itself only when their stop
is certainly gone and has sold nothing.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models import Notification
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperLedgerEvent,
    StockPaperOrder,
)
from app.services import stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

D = Decimal
NOON = datetime(2026, 10, 27, 16, 0, tzinfo=UTC)
OPEN = NOON.replace(hour=13, minute=30)


class Alpaca:
    """Knows its orders by our name for them; a cancel succeeds unless it is in ``refuses``."""

    def __init__(self):
        self.rows, self.cancelled, self.refuses = {}, [], set()

    def cancel_order(self, broker_id):
        if broker_id in self.refuses:
            raise ledger.StockPaperUnavailable("no", status_code=422)
        self.cancelled.append(broker_id)

    def order_by_client_id(self, client_id):
        return self.rows.get(client_id)


@pytest.fixture()
def desk(sqlite_db):  # noqa: F811
    db = sqlite_db
    account, alpaca = _seed_account(db), Alpaca()
    other = StockPaperAccount(broker_account_id="other", cash=D("1"), buying_power=D("1"), equity=D("1"), last_equity=D("1"), status="reconciled",
                              raw_payload={})
    db.add(other)
    db.commit()

    def order(name, **values):
        row = StockPaperOrder(**{"account_id": account.id, "client_order_id": name, "broker_order_id": f"b-{name}", "symbol": "SPY", "side": "sell",
                                 "quantity": D("5"), "status": "new", "source": "scheduled_paper_signal",
                                 "submitted_at": NOON - timedelta(minutes=30), **values})
        db.add(row)
        db.commit()
        return row

    with patch.object(ledger, "session_bounds", return_value=(OPEN, OPEN + timedelta(hours=6.5))):
        yield SimpleNamespace(db=db, account=account, other=other, alpaca=alpaca, order=order)


# ---------------------------------------------------------- before selling shares that have a stop

def _clear(desk, answer, *, role="stop_loss", **values):
    row = desk.order("stop", leg_role=role, **values)
    if answer is not None:
        desk.alpaca.rows["stop"] = {"id": "b-stop", **answer}
    return row, ledger.cancel_broker_exit_orders(desk.db, [row], desk.alpaca)


@pytest.mark.parametrize("answer,clear,sold", [
    ({"status": "canceled", "filled_qty": "0"}, True, False), ({"status": "canceled"}, True, False),
    ({"status": "canceled", "filled_qty": "2"}, False, True),  # it sold two shares before the cancel arrived
    ({"status": "filled", "filled_qty": "5"}, False, True), ({"status": "filled"}, False, True), ({"status": "partially_filled"}, False, True),
    ({"status": "canceled", "filled_qty": "unreadable"}, False, True),
    ({"status": "pending_cancel", "filled_qty": "0"}, False, False), ({"status": None, "filled_qty": "0"}, False, False),
    ({"id": "someone-elses", "status": "canceled", "filled_qty": "0"}, False, False), (None, False, False)])
def test_shares_are_free_only_when_their_stop_is_gone_and_sold_nothing(desk, answer, clear, sold):
    row, result = _clear(desk, answer)
    assert (result["clear"], result["leg_filled"]) == (clear, sold)
    assert result["cancelled_order_ids"] == [row.id] and desk.alpaca.cancelled == ["b-stop"]
    assert desk.db.query(StockPaperLedgerEvent).filter_by(event_type="exit_leg_cancel").count() == 1


def test_an_order_that_opens_shares_may_have_bought_some(desk):
    _row, result = _clear(desk, {"status": "canceled", "filled_qty": "2"}, role=None, side="buy", order_class="bracket")
    assert (result["clear"], result["leg_filled"]) == (True, False)


def test_only_orders_alpaca_may_still_hold_are_cancelled_and_each_once(desk):
    gone, unsent = desk.order("gone", leg_role="stop_loss", status="canceled"), desk.order("unsent", leg_role="stop_loss", broker_order_id=None)
    assert ledger.cancel_broker_exit_orders(desk.db, [gone, unsent], desk.alpaca)["clear"] is True
    asked = desk.order("asked", leg_role="stop_loss", status="pending_cancel")
    assert ledger.cancel_broker_exit_orders(desk.db, [asked], desk.alpaca) == {
        "cancelled_order_ids": [], "still_live_order_ids": [asked.id], "leg_filled": False, "clear": False}
    assert desk.alpaca.cancelled == []


# ---------------------------------------------------------- orders left open too long

def test_yesterdays_unfilled_buy_is_cancelled_and_todays_is_not(desk):
    buy = {"side": "buy", "order_class": "bracket"}
    old = desk.order("old", submitted_at=OPEN - timedelta(seconds=1), **buy)
    part = desk.order("part", submitted_at=OPEN - timedelta(hours=20), status="partially_filled", **buy)
    for name, values in {"today": {"submitted_at": OPEN}, "never-sent": {"submitted_at": None}, "no-id": {"broker_order_id": None, "submitted_at": OPEN - timedelta(days=1)},
                         "done": {"status": "filled", "submitted_at": OPEN - timedelta(days=1)}, "simple": {"order_class": "simple", "submitted_at": OPEN - timedelta(days=1)},
                         "sale": {"side": "sell", "submitted_at": OPEN - timedelta(days=1)},
                         "theirs": {"account_id": desk.other.id, "submitted_at": OPEN - timedelta(days=1)}}.items():
        desk.order(name, **buy | values)
    with patch.object(settings, "paper_stale_entry_cancel_minutes", 0):
        assert ledger.cancel_stale_exit_entries(desk.db, desk.account, NOON, desk.alpaca) == [old.id, part.id]
        assert desk.alpaca.cancelled == ["b-old", "b-part"] and old.status == part.status == "pending_cancel"
        assert ledger.cancel_stale_exit_entries(desk.db, desk.account, NOON, desk.alpaca) == []
        with patch.object(ledger, "session_bounds", return_value=None):
            assert ledger.cancel_stale_exit_entries(desk.db, desk.account, NOON, desk.alpaca) == []


@pytest.mark.parametrize("sweep,side,setting", [("cancel_aged_open_exits", "sell", "paper_stale_exit_cancel_minutes"),
                                                ("cancel_aged_open_entries", "buy", "paper_stale_entry_cancel_minutes")])
def test_an_order_waiting_too_long_today_is_cancelled(desk, sweep, side, setting):
    ten, go = NOON - timedelta(minutes=10), lambda at=NOON: getattr(ledger, sweep)(desk.db, desk.account, at, desk.alpaca)
    parent = desk.order("parent", side="buy", status="filled")
    late = desk.order("late", side=side, submitted_at=ten)
    stuck = desk.order("stuck", side=side, submitted_at=OPEN)
    desk.alpaca.refuses.add("b-stuck")
    for name, values in {"young": {"submitted_at": ten + timedelta(seconds=1)}, "yesterday": {"submitted_at": OPEN - timedelta(seconds=1)},
                         "never-sent": {"submitted_at": None}, "no-id": {"broker_order_id": None},
                         "manual": {"source": "manual_control_room"}, "leg": {"leg_role": "stop_loss", "parent_order_id": parent.id},
                         "theirs": {"account_id": desk.other.id}, "other-side": {"side": "buy" if side == "sell" else "sell"}}.items():
        desk.order(name, **{"side": side, "submitted_at": ten} | values)
    # The rest of a part-filled sale has no stop, so it is sent again like a sale that did not fill. A part-filled buy stays.
    part = desk.order("part", side=side, submitted_at=ten, status="partially_filled")
    also = [part.id] if side == "sell" else []
    with patch.object(settings, setting, 0):
        assert go() == []
    with patch.object(settings, setting, 10):
        with patch.object(ledger, "session_bounds", return_value=None):
            assert go() == []
        assert go() == [late.id, *also] and desk.alpaca.cancelled == ["b-late", *["b-part" for _ in also]]
        assert (late.status, stuck.status) == ("pending_cancel", "new")  # a refused cancel does not stop the others
        desk.alpaca.refuses.clear()
        assert go() == [stuck.id]  # from exactly the opening on


def test_repeated_refusals_are_told_once(desk):
    def told():
        return ledger.alert_repeated_order_rejects(desk.db, desk.account, NOON)

    with patch.object(settings, "paper_order_reject_alert_count", 2):
        for name, hours, status in (("a", 24, "rejected"), ("old", 24.01, "rejected"), ("fine", 1, "filled")):
            desk.order(name, status=status).updated_at = NOON - timedelta(hours=hours)
            desk.db.commit()
        assert told() is None
        desk.order("b", status="rejected").updated_at = NOON
        desk.db.commit()
        first = told()
        assert (first["rejected_orders_24h"], first["alerted"]) == (2, True)
        assert told()["alerted"] is False and desk.db.query(Notification).count() == 1
        assert desk.db.query(Notification).one().severity == "warning"  # a critical one would hold back trading
        desk.db.query(Notification).one().status = "resolved"
        desk.db.commit()
        assert told()["alerted"] is True
    with patch.object(settings, "paper_order_reject_alert_count", 0):
        assert told() is None
