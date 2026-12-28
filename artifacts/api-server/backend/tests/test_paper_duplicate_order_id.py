"""A client order id the paper broker already holds, against fake gateways only.

``AlpacaPaperClient`` answers through an in-memory transport, so the path from
an HTTP answer to the ledger is the real one. No request leaves the process and
no credential is read.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition
from app.services import stock_paper_ledger as ledger
from tests.test_stock_paper_ledger import FakeAlpaca, session_window_around

DUPLICATE = {"code": 40010001, "message": "client_order_id must be unique"}


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


@pytest.fixture
def dispatch(db, monkeypatch):
    """Send one paper sell twice; the broker gives ``status`` and ``body``."""
    client_class, requests = httpx.Client, []
    monkeypatch.setattr(ledger.settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(ledger.settings, "paper_broker_account_id", "")

    def run(status, body):
        def respond(request):
            assert request.url.host == "paper-api.alpaca.markets"
            requests.append(json.loads(request.content))
            return httpx.Response(status, **({"json": body} if body is not None else {"text": "<html>"}))

        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(
            **kwargs, transport=httpx.MockTransport(respond)))
        monkeypatch.setattr(ledger.AlpacaPaperClient, "_headers", lambda self: {})
        ledger.initialize_stock_paper_account(db, FakeAlpaca())
        now = datetime.now(timezone.utc)
        db.add(StockPaperPosition(account_id=db.query(StockPaperAccount).one().id, symbol="SPY",
                                  quantity=Decimal("1"), observed_at=now, raw_payload={}))
        db.commit()
        with patch.object(ledger, "session_bounds", return_value=session_window_around(now)), \
             patch.object(ledger, "feed_status", return_value={"status": "ready"}), \
             patch.object(ledger, "_validate_reference_price"):
            order = ledger.reserve_stock_paper_order(
                db, symbol="SPY", side="sell", quantity=Decimal("1"), reference_price=Decimal("100"),
                idempotency_key="exit-1", source="manual_close")
            for _ in range(2):
                order = ledger.dispatch_reserved_order(db, order.id, ledger.AlpacaPaperClient())
        return order

    run.requests = requests
    return run


@pytest.mark.parametrize(("status", "body"), [
    (422, DUPLICATE),
    (422, {"code": 42210000, "message": "Client order ID already exists"}),
    (400, {"message": "duplicate client-order-id"}),
])
def test_an_order_id_already_in_use_is_not_a_refusal(db, dispatch, status, body):
    order = dispatch(status, body)

    # The broker holds an order under this id: "rejected" would free its shares for a second sell.
    assert (order.status, order.uncertain_submission) == ("unknown", True)
    account = db.query(StockPaperAccount).one()
    assert account.status == "halted" and "outcome is uncertain" in account.halt_reason
    assert len(dispatch.requests) == 1


def test_reconciliation_then_finds_the_order_the_broker_already_holds(db, dispatch):
    order = dispatch(422, DUPLICATE)
    sent = dispatch.requests[0]
    held = {"id": "held-1", "status": "accepted", **sent}

    result = ledger.reconcile_stock_paper_account(db, FakeAlpaca(
        positions=[{"symbol": "SPY", "qty": "1", "market_value": "100"}],
        lookup_rows={order.client_order_id: held}))

    assert result["status"] == "reconciled"
    order = db.query(StockPaperOrder).one()
    assert (order.broker_order_id, order.status, order.uncertain_submission) == ("held-1", "accepted", False)


@pytest.mark.parametrize(("status", "body"), [
    (422, {"code": 40310000, "message": "potential wash trade detected. use complex orders"}),
    (422, {"code": 42210000, "message": "invalid limit_price 656.335. sub-penny increment"}),
    (422, {"code": 40010001, "message": "qty must be > 0"}),
    (403, {"code": 40310000, "message": "opposite side market/stop order exists"}),
    (422, {"message": "something else"}),
    (422, None),
    (400, ["unexpected"]),
    (401, {}), (403, {}), (404, {}),
])
def test_an_ordinary_refusal_is_still_rejected_without_a_halt(db, dispatch, status, body):
    order = dispatch(status, body)
    assert (order.status, order.uncertain_submission) == ("rejected", False)
    assert db.query(StockPaperAccount).one().status != "halted"
    assert len(dispatch.requests) == 1


def test_the_brokers_text_stays_out_of_the_ledger(db, dispatch):
    dispatch(422, {"code": 40010001, "message": "client_order_id private-broker-body must be unique"})
    for row in db.query(StockPaperLedgerEvent):
        assert "private-broker-body" not in json.dumps([row.reason, row.payload], default=str)
