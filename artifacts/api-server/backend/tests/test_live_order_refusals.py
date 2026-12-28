"""Live limit prices and broker refusals, against fake gateways only.

``AlpacaRules`` answers submissions through the real ``AlpacaLiveClient`` over
an in-memory transport, so the path from an HTTP answer to the ledger is the
real one. No request leaves the process and no credential is read.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest

from app.api.live_broker import dispatch_order
from app.models import LiveBrokerLedgerEvent, LiveBrokerOrder
from app.services import live_broker
from app.services.live_broker import (
    AlpacaLiveClient,
    LiveBrokerError,
    LiveBrokerUnavailable,
    dispatch_live_order,
    reserve_live_order,
)
from tests.test_live_broker import FakeLiveBroker, _allow_live, _seed_order_context
from tests.test_live_flatten_results import (  # noqa: F401 - fixtures
    UNCERTAIN,
    FakeGateway,
    _account,
    _flatten,
    _outcomes,
    _reconcile,
    db,
    stale_symbols,
)

SUB_PENNY = {"code": 42210000, "message": "invalid limit_price 656.335. sub-penny increment does not fulfill minimum pricing criteria"}


@pytest.fixture
def live_client(monkeypatch):
    client_class = httpx.Client

    def configure(handler):
        def respond(request):
            assert request.url.host == "api.alpaca.markets"
            return handler(request)

        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client_class(
            **kwargs, transport=httpx.MockTransport(respond)))
        monkeypatch.setattr(AlpacaLiveClient, "_headers", lambda self: {})
        return AlpacaLiveClient()

    return configure


def _refuse(status, body):
    return lambda request: httpx.Response(status, **({"json": body} if body is not None else {"text": "<html>"}))


def _time_out(request):
    raise httpx.ReadTimeout("no answer", request=request)


class AlpacaRules(FakeGateway):
    """Refuses a limit the way Alpaca does; ``answers`` overrides one symbol's answer."""

    def __init__(self, holdings, live_client):
        super().__init__(holdings)
        self.answers = {}
        self.client = live_client(self._answer)

    def submit_order(self, payload):
        return self.client.submit_order(payload)

    def _answer(self, request):
        payload = json.loads(request.content)
        if payload["symbol"] in self.answers:
            self.payloads.append(payload)
            return self.answers[payload["symbol"]](request)
        limit = payload["limit_price"]
        decimals = len(limit.partition(".")[2])
        if decimals > (2 if Decimal(limit) >= 1 else 4):
            self.payloads.append(payload)
            return httpx.Response(422, json=SUB_PENNY)
        return httpx.Response(200, json=super().submit_order(payload))


# --- limit price ------------------------------------------------------------

@pytest.mark.parametrize(("price", "sent"), [
    ("656.335", "656.33"), ("100", "100"), ("60.15", "60.15"), ("1.00999", "1"), ("0.123456", "0.1234"),
])
def test_a_flatten_sell_goes_out_on_a_price_the_broker_accepts(db, live_client, price, sent):
    gateway = AlpacaRules({"QQQ": ("5", price)}, live_client)
    _reconcile(db, gateway)

    assert _outcomes(_flatten(db, gateway)) == {"QQQ": "sold"}

    assert [row["limit_price"] for row in gateway.payloads] == [sent]
    order = db.query(LiveBrokerOrder).one()
    assert order.limit_price == Decimal(sent) == Decimal(gateway.book[order.broker_order_id]["limit_price"])
    assert order.reference_price == Decimal(price)  # the price seen stays on record
    _reconcile(db, gateway)  # a stored limit other than the broker's halts here


def test_a_price_below_the_smallest_tick_sends_nothing_and_does_not_stop_the_others(db, live_client):
    gateway = AlpacaRules({"DUST": ("5", "0.00004"), "QQQ": ("5", "656.335")}, live_client)
    _reconcile(db, gateway)

    result = _flatten(db, gateway)

    assert _outcomes(result) == {"DUST": "not_sold", "QQQ": "sold"}
    assert "smallest price" in result["failures"][0]["error"]
    assert gateway.sent("DUST") == []


def _reserve(db, signal, limit, *, key="limit-key"):
    return reserve_live_order(
        db, symbol="SPY", side="buy", quantity=Decimal("1"), reference_price=Decimal("100"), order_type="limit",
        time_in_force="day", limit_price=Decimal(limit), idempotency_key=key, model_run_id="model-live-1",
        signal_id=signal.id, risk_decision_id="risk-1", actor="operator")


@pytest.fixture
def signal(db):
    _, row = _seed_order_context(db)
    db.commit()
    now = datetime.now(timezone.utc)
    with patch.object(live_broker, "live_order_decision", return_value=_allow_live()), \
         patch.object(live_broker, "session_bounds", return_value=(now - timedelta(hours=1), now + timedelta(hours=1))):
        yield row


@pytest.mark.parametrize("limit", ["100.005", "0.12345"])
def test_an_operators_limit_off_the_tick_is_refused_before_it_is_reserved(db, signal, limit):
    # Not rounded: a buy would then go out above the limit the operator set.
    with pytest.raises(LiveBrokerError, match="two decimals"):
        _reserve(db, signal, limit)
    assert db.query(LiveBrokerOrder).count() == 0


@pytest.mark.parametrize(("limit", "sent"), [("100.05", "100.05"), ("100.5000", "100.5"), ("0.1234", "0.1234")])
def test_an_operators_valid_limit_is_sent_exactly_as_stored(db, signal, limit, sent):
    order = _reserve(db, signal, limit)
    gateway = FakeLiveBroker()
    with patch.object(gateway, "submit_order", wraps=gateway.submit_order) as submit:
        dispatch_live_order(db, order.id, gateway=gateway)
    assert submit.call_args.args[0]["limit_price"] == sent
    assert db.get(LiveBrokerOrder, order.id).limit_price == Decimal(sent)


# --- refusal or unknown outcome ----------------------------------------------

REFUSED = [
    _refuse(422, SUB_PENNY),
    _refuse(400, SUB_PENNY),
    _refuse(401, {"message": "unauthorized."}),
    _refuse(403, {"code": 40310000, "message": "insufficient qty available for order"}),
    _refuse(404, {"code": 40410000, "message": "asset not found"}),
]
UNKNOWN = [
    _time_out,
    _refuse(408, {"message": "timeout"}),
    _refuse(409, {"message": "conflict"}),
    _refuse(429, {"code": 42910000, "message": "rate limit exceeded"}),
    _refuse(500, {"code": 50010000, "message": "internal server error"}),
    _refuse(503, None),
    _refuse(504, None),
    # An order with this id already exists at the broker.
    _refuse(422, {"code": 40010001, "message": "client_order_id must be unique"}),
    _refuse(422, {"code": 40010001, "message": "request is not valid"}),
    _refuse(422, {"code": 42210000, "message": "Client order ID already exists"}),
    _refuse(403, {"code": 40310000, "message": "duplicate client-order-id"}),
    _refuse(422, {"code": 42210000, "message": "id has already been used"}),
    # A code this app does not know proves nothing.
    _refuse(400, {"code": 40010000, "message": "bad request"}),
    _refuse(422, {"code": 42299999, "message": "something new"}),
    # Without a code and a message it may not be the broker's answer.
    _refuse(403, None),
    _refuse(404, None),
    _refuse(403, {"message": "forbidden"}),
    _refuse(403, {"code": 40310000}),
    _refuse(422, {"code": 42210000}),
    # Not readable, so a duplicate id cannot be ruled out.
    _refuse(422, None),
    _refuse(422, {"message": "something else"}),
    _refuse(400, ["unexpected"]),
    # An answer without an order in it.
    _refuse(200, None),
    _refuse(200, []),
]


@pytest.mark.parametrize("answer", REFUSED)
def test_a_clear_refusal_is_rejected_and_does_not_halt_the_account(db, live_client, answer):
    gateway = AlpacaRules({"AAPL": ("5", "100"), "MSFT": ("3", "100")}, live_client)
    _reconcile(db, gateway)
    gateway.answers["AAPL"] = answer

    result = _flatten(db, gateway)

    assert _outcomes(result) == {"AAPL": "not_sold", "MSFT": "sold"}
    order = db.query(LiveBrokerOrder).filter_by(symbol="AAPL").one()
    assert (order.status, order.uncertain_submission, order.broker_order_id) == ("rejected", False, None)
    assert _account(db).status == "reconciled"
    event = db.query(LiveBrokerLedgerEvent).filter_by(event_type="order_submission", status="rejected").one()
    assert event.payload["http_status"] in {400, 401, 403, 404, 422}

    # The shares are free again: a repeat sends a new order with its own id.
    del gateway.answers["AAPL"]
    _reconcile(db, gateway)
    assert _outcomes(_flatten(db, gateway)) == {"AAPL": "sold"}
    ids = [row["client_order_id"] for row in gateway.payloads if row["symbol"] == "AAPL"]
    assert len(ids) == len(set(ids)) == 2


@pytest.mark.parametrize("answer", UNKNOWN)
def test_an_unclear_answer_stays_unknown_and_is_never_sent_twice(db, live_client, answer):
    gateway = AlpacaRules({"AAPL": ("5", "100")}, live_client)
    _reconcile(db, gateway)
    gateway.answers["AAPL"] = answer

    result = _flatten(db, gateway)

    assert _outcomes(result) == {"AAPL": "unknown"}
    order = db.query(LiveBrokerOrder).one()
    assert (order.status, order.uncertain_submission) == ("unknown", True)
    assert (_account(db).status, _account(db).halt_reason) == ("halted", UNCERTAIN)
    dispatch_live_order(db, order.id, gateway=gateway)
    with pytest.raises(LiveBrokerError):
        _flatten(db, gateway)
    assert len(gateway.payloads) == 1


def test_a_wrong_refusal_does_not_sell_the_same_shares_twice(db, live_client):
    gateway = AlpacaRules({"SPY": ("2", "100")}, live_client)
    _reconcile(db, gateway)

    def filled_but_refused(request):
        FakeGateway.submit_order(gateway, json.loads(request.content))
        return httpx.Response(403, json={"code": 40310000, "message": "insufficient qty available for order"})

    gateway.answers["SPY"] = filled_but_refused
    assert _outcomes(_flatten(db, gateway)) == {"SPY": "not_sold"}
    del gateway.answers["SPY"]

    result = _flatten(db, gateway)
    assert _outcomes(result) == {"SPY": "not_sold"}
    assert "reconcile first" in result["positions"][0]["reason"]
    _reconcile(db, gateway)  # finds the order at the broker and corrects it
    assert db.query(LiveBrokerOrder).one().status == "filled"
    assert _flatten(db, gateway)["positions"] == []
    assert gateway.holdings["SPY"][0] == 0


def test_a_refused_buy_releases_its_cash_and_is_not_reported_as_submitted(db, signal, live_client):
    order = _reserve(db, signal, "100.05")
    assert order.reserved_cash == Decimal("100.05")
    live_client(_refuse(403, {"code": 40310000, "message": "insufficient buying power"}))

    class Request:
        class state:
            actor = "operator"

    answer = dispatch_order(order.id, Request, db)

    assert (answer["action"], answer["order"]["status"]) == ("rejected", "rejected")
    order = db.get(LiveBrokerOrder, order.id)
    assert (order.status, order.reserved_cash) == ("rejected", Decimal("0"))


def test_the_brokers_text_is_not_written_into_the_ledger(db, live_client):
    gateway = AlpacaRules({"AAPL": ("5", "100")}, live_client)
    _reconcile(db, gateway)
    gateway.answers["AAPL"] = _refuse(403, {"code": 40310000, "message": "private-broker-body"})
    _flatten(db, gateway)
    event = db.query(LiveBrokerLedgerEvent).filter_by(event_type="order_submission").one()
    assert event.payload["broker_code"] == 40310000
    assert "private-broker-body" not in json.dumps(event.payload) + event.reason


# --- lookup by client order id -------------------------------------------------

def test_only_a_404_means_the_broker_does_not_have_the_order(live_client):
    client = live_client(_refuse(404, {"message": "order not found"}))
    assert client.order_by_client_id("lb-1") is None


@pytest.mark.parametrize("answer", [
    _time_out, _refuse(401, {}), _refuse(429, {}), _refuse(500, {}), _refuse(503, None),
    _refuse(200, []), _refuse(200, {"status": "filled"}),
])
def test_a_failed_lookup_is_an_error_and_not_an_absent_order(live_client, answer):
    with pytest.raises(LiveBrokerUnavailable) as error:
        live_client(answer).order_by_client_id("lb-1")
    assert "no answer" not in str(error.value)


def test_reconciliation_names_a_failed_lookup_and_recovers_after_it(db, live_client):
    gateway = AlpacaRules({"AAPL": ("5", "100")}, live_client)
    _reconcile(db, gateway)
    gateway.on_submit["AAPL"] = "landed"
    with patch.object(gateway, "submit_order", lambda payload: FakeGateway.submit_order(gateway, payload)):
        assert _outcomes(_flatten(db, gateway)) == {"AAPL": "unknown"}

    with patch.object(gateway, "orders", return_value=[]), \
         patch.object(gateway, "order_by_client_id", live_client(_refuse(503, None)).order_by_client_id), \
         pytest.raises(LiveBrokerError):
        live_broker.reconcile_live_broker_account(db, gateway=gateway)
    assert "HTTP 503" in _account(db).halt_reason
    assert db.query(LiveBrokerOrder).one().status == "unknown"

    _reconcile(db, gateway)
    assert db.query(LiveBrokerOrder).one().status == "accepted"
