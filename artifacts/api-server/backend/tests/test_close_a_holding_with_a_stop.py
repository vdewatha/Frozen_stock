"""Close and Reduce on a holding whose stop rests at the broker.

Both buttons were refused with "Sell would create a short position": the stop
already holds the shares. Nearly every holding has one, so the only way out of
a single stock was to cancel and sell everything.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.services.stock_paper_ledger as ledger
import tests.test_stock_recovery_flatten as flatten
from app.api import stock_paper
from app.db.session import get_db
from app.models.stock_paper import StockPaperAccount, StockPaperOrder
from app.services.stock_paper_ledger import (
    StockPaperError,
    StockPaperUnavailable,
    broker_stop_coverage,
    cancel_aged_open_exits,
    dispatch_reserved_order,
    reconcile_stock_paper_account,
    reserve_full_close,
    reserve_position_reduction,
)


class Broker:
    """What Alpaca adds to the fake: it refuses shares that another sell holds."""

    def __init__(self, broker):
        self.__dict__.update(inner=broker, sell=broker.submit_order)
        broker.submit_order = self.submit_order

    def submit_order(self, payload):
        on_sale = sum(Decimal(row["qty"]) - Decimal(row["filled_qty"]) for row in self.inner.book.values()
                      if row["symbol"] == payload["symbol"] and row["side"] == "sell"
                      and row["status"] in {"accepted", "pending_cancel", "partially_filled"})
        if Decimal(payload["qty"]) + on_sale > self.inner.holdings[payload["symbol"]][0]:
            raise StockPaperUnavailable("insufficient qty available for order", status_code=403)
        return self.sell(payload)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(ledger, "STOP_CANCEL_PAUSE_SECONDS", 0)
    case = flatten.RecoveryFlattenTests("test_cancel_orders_names_the_positions_it_left_without_a_stop")
    case.setUp()
    broker = case.account_v2({"SPY": ("4", "100"), "QQQ": ("2", "100")})
    Broker(broker)
    case.protect(broker, "SPY", "4")
    case.protect(broker, "QQQ", "2")
    reconcile_stock_paper_account(case.db, gateway=broker)
    monkeypatch.setattr(ledger, "active_paper_gateway", lambda: broker)
    yield case, broker
    case.tearDown()


def _stop(case, symbol="SPY"):
    return broker_stop_coverage(case.db, case.db.query(StockPaperAccount).one().id, symbol)


def test_close_sells_the_holding_and_leaves_the_others_protected(world):
    case, broker = world
    order = reserve_full_close(case.db, "SPY", "close-1")
    assert broker.cancelled == []  # only asked for: the stop stays until the sale is sent
    sent = dispatch_reserved_order(case.db, order.id)
    assert (sent.status, broker.sold("SPY"), broker.cancelled) == ("accepted", Decimal("4"), ["stop-SPY"])
    assert _stop(case, "QQQ") == 2
    assert reconcile_stock_paper_account(case.db, gateway=broker)["status"] == "reconciled"


def test_reduce_sells_a_part_and_the_rest_can_get_a_stop_again(world):
    case, broker = world
    order = reserve_position_reduction(case.db, "SPY", Decimal("0.25"), "reduce-1")
    dispatch_reserved_order(case.db, order.id)
    assert broker.sold("SPY") == 1 and _stop(case) == 0
    reconcile_stock_paper_account(case.db, gateway=broker)
    assert ledger._committed_sell_quantity(case.db, order.account_id, "SPY") == 0  # nothing keeps a new stop away


def test_a_second_press_sells_nothing_more(world):
    case, broker = world
    first = reserve_full_close(case.db, "SPY", "close-1")
    with pytest.raises(StockPaperError):
        reserve_full_close(case.db, "SPY", "close-2")
    dispatch_reserved_order(case.db, first.id)
    dispatch_reserved_order(case.db, first.id)
    assert broker.sent("SPY") == [Decimal("4")]


def test_a_check_that_refuses_the_sale_leaves_the_stop_alone(world):
    case, broker = world
    order = reserve_full_close(case.db, "SPY", "close-1")
    now = datetime.now(timezone.utc)
    case.session.return_value = (now - timedelta(hours=9), now - timedelta(hours=2))
    with pytest.raises(StockPaperError, match="regular market session"):
        dispatch_reserved_order(case.db, order.id)
    assert broker.cancelled == [] and _stop(case) == 4


def test_a_refused_close_can_be_pressed_again(world):
    case, _broker = world
    app = FastAPI()

    @app.middleware("http")
    async def signed_in(request, call_next):
        request.state.actor, request.state.role = "tester", "admin"
        return await call_next(request)

    app.include_router(stock_paper.router)
    app.dependency_overrides[get_db] = lambda: case.db
    client = TestClient(app)
    press = lambda key: client.post("/stock-paper/positions/SPY/close", json={"idempotency_key": key})
    order = press("close-key-1").json()["order"]["id"]
    with patch.object(ledger, "_require_order_market_data", side_effect=StockPaperError("No fresh price")):
        refused = client.post(f"/stock-paper/orders/{order}/dispatch")
    assert (refused.status_code, refused.json()["detail"]) == (409, "No fresh price")
    again = press("close-key-2")
    assert again.status_code == 200, again.text
    assert client.post(f"/stock-paper/orders/{again.json()['order']['id']}/dispatch").json()["action"] == "submitted"


@pytest.mark.parametrize("trouble, says", [("slow", "not confirmed yet"), ("sold", "already selling"), ("refused", "422")])
def test_a_sale_the_stop_does_not_make_way_for_is_let_go(world, trouble, says):
    case, broker = world
    order = reserve_full_close(case.db, "SPY", "close-1")
    if trouble == "slow":
        broker.cancel_is_slow = True
    elif trouble == "refused":
        broker.cancel_refused.add("stop-SPY")
    else:
        broker.fill("stop-SPY", "4")
    with pytest.raises(StockPaperError, match=says):
        dispatch_reserved_order(case.db, order.id)
    case.db.expire_all()
    # Left reserved, it would keep the stop from coming back.
    assert case.db.get(StockPaperOrder, order.id).status == "cancelled" and broker.sent("SPY") == []


def test_an_unfilled_close_is_cancelled_after_a_while_so_the_stop_can_return(world):
    case, broker = world
    broker.on_submit["SPY"] = "rest"
    order = dispatch_reserved_order(case.db, reserve_full_close(case.db, "SPY", "close-1").id)
    account, later = case.db.query(StockPaperAccount).one(), datetime.now(timezone.utc) + timedelta(minutes=11)
    assert cancel_aged_open_exits(case.db, account, later, broker) == [order.id]
