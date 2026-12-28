"""Two people settle an order the broker never received, on the broker's evidence.

An order whose submission got no answer stays unknown. Only the broker can show
that it does not exist: its complete order list and a lookup by client order id,
both some time after the attempt.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.live_broker import router
from app.db.session import get_db
from app.models import AuditLog, LiveBrokerLedgerEvent, LiveBrokerOrder, LiveSafetyState
from app.services import live_broker
from app.services.live_broker import (
    AlpacaLiveClient, LiveBrokerError, LiveBrokerUnavailable, flatten_live_positions, live_broker_status,
    settle_unreceived_live_order,
)
from tests.test_live_reconcile_unflushed_reads import (  # noqa: F401 - fixture
    _account, _assert_clear, _assert_halted, _own_order, _reconcile, _review, _start, db,
)


def _lost_order(db, *, minutes: int = 60, status: str = "unknown", side: str = "buy") -> LiveBrokerOrder:
    """An order whose submission got no answer ``minutes`` ago."""
    order = _own_order(db, 1, "SPY", side, "1", status=status)
    order.submission_attempted_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    order.reserved_cash = Decimal("100")
    db.commit()
    return order


def _settle(db, gateway, order, *, second="second-admin"):
    return settle_unreceived_live_order(
        db, order.id, actor="risk-operator", secondary_actor=second,
        reason="Broker support confirmed there is no such order", gateway=gateway)


def _assert_refused(db, gateway, order, reason, **options):
    status = order.status
    with pytest.raises(LiveBrokerError, match=reason):
        _settle(db, gateway, order, **options)
    db.rollback()
    assert (order.status, order.uncertain_submission) == (status, status == "unknown")
    assert db.query(LiveBrokerLedgerEvent).filter_by(event_type="order_not_received").count() == 0


def _arrives(gateway, status="accepted"):
    row = {"id": "order-1", "client_order_id": "lb-own-1", "symbol": "SPY", "side": "buy", "qty": "1",
           "type": "market", "time_in_force": "day", "status": status}
    gateway.order_rows.append(row)
    return row


@pytest.mark.parametrize("status", ["unknown", "submitting"])
def test_a_lost_order_is_settled_and_the_account_becomes_usable(db, status):
    gateway = _start(db)
    order = _lost_order(db, status=status)
    for _ in range(2):
        _assert_halted(_reconcile(db, gateway), "were not found")

    _settle(db, gateway, order)

    assert (order.status, order.uncertain_submission, order.reserved_cash) == ("rejected", False, Decimal("0"))
    # Settling the order does not clear the halt; the review still does that.
    assert _account(db).status == "halted"
    _assert_halted(_reconcile(db, gateway), "Explicit live accounting review is required")
    _review(db)
    for _ in range(2):
        _assert_clear(_reconcile(db, gateway))


def test_the_record_names_both_people_and_the_evidence(db):
    gateway = _start(db)
    order = _lost_order(db)
    _reconcile(db, gateway)
    _settle(db, gateway, order)
    event = db.query(LiveBrokerLedgerEvent).filter_by(event_type="order_not_received").one()
    audit = db.query(AuditLog).filter_by(action="not_received").one()
    for payload in (event.payload, audit.payload):
        assert (payload["actor"], payload["secondary_actor"]) == ("risk-operator", "second-admin")
        assert payload["client_order_id"] == "lb-own-1"
        assert payload["submission_attempted_at"] and payload["last_reconciled_at"]
    assert event.reason == "Broker support confirmed there is no such order"


@pytest.mark.parametrize("second", [None, " ", "Risk-Operator"])
def test_one_person_cannot_settle_it(db, second):
    gateway = _start(db)
    order = _lost_order(db)
    _reconcile(db, gateway)
    _assert_refused(db, gateway, order, "second, distinct approver", second=second)


@pytest.mark.parametrize("minutes", [0, 14])
def test_a_recent_submission_may_still_arrive(db, minutes):
    gateway = _start(db)
    order = _lost_order(db, minutes=minutes)
    _reconcile(db, gateway)
    _assert_refused(db, gateway, order, "may still arrive")


def test_the_reconciliation_must_be_late_enough_as_well(db):
    gateway = _start(db)
    order = _lost_order(db, minutes=0)
    _reconcile(db, gateway)
    # Old enough now, but the last reconciliation ran right after the attempt.
    order.submission_attempted_at -= timedelta(minutes=60)
    _account(db).last_reconciled_at = datetime.now(timezone.utc) - timedelta(minutes=50)
    db.commit()
    _assert_refused(db, gateway, order, "may still arrive")


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"), LiveBrokerUnavailable("Live Alpaca request failed with HTTP 500"),
])
@pytest.mark.parametrize("call", ["order_by_client_id", "orders"])
def test_an_error_is_not_an_answer(db, call, error):
    gateway = _start(db)
    order = _lost_order(db)
    _reconcile(db, gateway)
    with patch.object(gateway, call, side_effect=error):
        _assert_refused(db, gateway, order, "did not confirm")
        # Neither does a reconciliation take it for "not found".
        with pytest.raises(LiveBrokerError):
            _reconcile(db, gateway)
    assert _account(db).halt_reason.startswith("Live broker reconciliation failed")
    _assert_refused(db, gateway, order, "latest reconciliation")


def test_an_order_the_broker_knows_is_not_settled(db):
    gateway = _start(db)
    order = _lost_order(db)
    _reconcile(db, gateway)
    row = _arrives(gateway)
    _assert_refused(db, gateway, order, "The broker has this order")
    gateway.order_rows.clear()
    with patch.object(gateway, "order_by_client_id", return_value=row):
        _assert_refused(db, gateway, order, "The broker has this order")


@pytest.mark.parametrize("status, broker_id", [("accepted", "order-1"), ("reserved", None), ("canceled", None),
                                               ("unknown", "order-1")])
def test_only_an_order_without_any_answer_can_be_settled(db, status, broker_id):
    gateway = _start(db)
    order = _lost_order(db, status=status)
    order.broker_order_id = broker_id
    db.commit()
    _reconcile(db, gateway)
    _assert_refused(db, gateway, order, "without an answer")


def test_an_order_without_a_known_attempt_cannot_be_settled(db):
    gateway = _start(db)
    order = _own_order(db, 1, "SPY", "buy", "1", status="unknown")
    _reconcile(db, gateway)
    _assert_refused(db, gateway, order, "without an answer")


def test_an_order_no_reconciliation_has_missed_cannot_be_settled(db):
    gateway = _start(db)
    order = _lost_order(db)
    _assert_refused(db, gateway, order, "latest reconciliation")


@pytest.mark.parametrize("status", ["accepted", "canceled", "filled"])
def test_an_order_that_turns_up_later_halts(db, status):
    gateway = _start(db)
    order = _lost_order(db)
    _reconcile(db, gateway)
    _settle(db, gateway, order)
    _reconcile(db, gateway)
    _review(db)
    _assert_clear(_reconcile(db, gateway))

    if status == "filled":
        gateway.fill("SPY", "buy", "1")  # as order-1 with client order id lb-own-1
    else:
        _arrives(gateway, status)

    _assert_halted(_reconcile(db, gateway), "declared never received exist at the broker: lb-own-1")
    assert (order.broker_order_id, order.status) == ("order-1", status)
    assert _reconcile(db, gateway).status == "halted"
    # Now it is an ordinary known order, so a review settles the halt.
    _review(db)
    _assert_clear(_reconcile(db, gateway))


def test_flatten_works_after_the_order_was_settled(db):
    db.add(LiveSafetyState(id=1, mode="canary-live", last_reason="test"))
    db.commit()
    gateway = _start(db, SPY="2")
    order = _lost_order(db, side="sell")
    _reconcile(db, gateway)
    _settle(db, gateway, order)
    _reconcile(db, gateway)
    _review(db)
    gateway.submit_order = lambda payload: {"id": "sell-1", "status": "accepted", **payload}
    with patch("app.services.live_broker._fresh_market_data", return_value={"status": "pass"}):
        flatten_live_positions(db, actor="risk-operator", reason="Contain live exposure", gateway=gateway)
    sell = db.query(LiveBrokerOrder).filter_by(source="live_recovery_flatten").one()
    assert (sell.symbol, sell.quantity) == ("SPY", Decimal("2"))


# --- the client: only the broker's own "not found" is an answer --------------

def _lookup(answer):
    """``order_by_client_id`` against one HTTP answer, without a network."""
    client, transport, real = AlpacaLiveClient(), httpx.MockTransport(answer), httpx.Client
    with patch.object(client, "_headers", return_value={}), \
         patch.object(live_broker.httpx, "Client", lambda **options: real(transport=transport, **options)):
        return client.order_by_client_id("lb-own-1")


def _times_out(request):
    raise httpx.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize("answer", [
    lambda _request: httpx.Response(500, json={"message": "internal error"}),
    lambda _request: httpx.Response(429, json={"message": "too many requests"}),
    lambda _request: httpx.Response(401, json={"message": "unauthorized"}),
    lambda _request: httpx.Response(200, text="<html>"),
    lambda _request: httpx.Response(200, json={}),
    lambda _request: httpx.Response(200, json=[]),
    _times_out,
], ids=["500", "429", "401", "no-json", "empty", "list", "timeout"])
def test_the_lookup_raises_without_a_usable_answer(answer):
    with pytest.raises(LiveBrokerUnavailable):
        _lookup(answer)


def test_the_lookup_returns_the_order_or_none_for_404():
    assert _lookup(lambda _request: httpx.Response(200, json={"id": "order-1"})) == {"id": "order-1"}
    assert _lookup(lambda _request: httpx.Response(404, json={"code": 40410000, "message": "order not found"})) is None


# --- the endpoint -----------------------------------------------------------

def test_the_endpoint_needs_two_people(db, monkeypatch):
    gateway = _start(db)
    order = _lost_order(db)
    _reconcile(db, gateway)
    monkeypatch.setattr(live_broker, "AlpacaLiveClient", lambda: gateway)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db

    @app.middleware("http")
    async def first_admin(request, call_next):
        request.state.actor, request.state.auth_role = "risk-operator", "admin"
        return await call_next(request)

    client, url = TestClient(app), f"/live-broker/orders/{order.id}/not-received"
    assert client.post(url, json={"reason": "No such order"}).status_code == 409
    db.rollback()
    response = client.post(url, json={"reason": "No such order", "secondary_approval_actor": "second-admin"})
    assert response.status_code == 200
    assert response.json()["order"]["status"] == "rejected"
    assert live_broker_status(db)["orders"][0]["uncertain_submission"] is False
    assert client.post("/live-broker/orders/999/not-received", json={
        "reason": "No such order", "secondary_approval_actor": "second-admin"}).status_code == 409
