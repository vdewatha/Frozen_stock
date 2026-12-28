"""Cancelling a live order, against an in-memory transport only.

``cancel_live_order`` runs with the real ``AlpacaLiveClient``, so the path from
an HTTP answer to the ledger is the real one. No request leaves the process and
no credential is read.
"""
from __future__ import annotations

import httpx
import pytest

from app.models import LiveBrokerLedgerEvent, LiveBrokerOrder
from app.services.live_broker import LiveBrokerError, LiveBrokerUnavailable, cancel_live_order
from tests.test_live_flatten_results import (  # noqa: F401 - fixtures
    _account,
    _own_order,
    _reconcile,
    _reconciled,
    db,
    stale_symbols,
)
from tests.test_live_order_refusals import _refuse, _time_out, live_client  # noqa: F401 - fixture

UNCERTAIN_CANCEL = "Live cancellation outcome is uncertain; reconciliation is required"


def _empty(status):
    return lambda request: httpx.Response(status)


@pytest.fixture
def cancel(db, live_client):
    """Cancel one open order; the broker gives ``answer``. Returns the requests sent."""
    gateway = _reconciled(db, {"AAPL": ("5", "100")})
    name = _own_order(db, gateway, "AAPL", "5", "sell")
    order_id = db.query(LiveBrokerOrder).one().id
    requests = []

    def run(answer):
        def respond(request):
            requests.append((request.method, request.url.path))
            return answer(request)

        client = live_client(respond)
        return cancel_live_order(db, order_id, actor="operator", reason="Contain order", gateway=client)

    run.gateway, run.name, run.order_id, run.requests = gateway, name, order_id, requests
    return run


def _cancel_events(db):
    return [row.status for row in db.query(LiveBrokerLedgerEvent).filter_by(event_type="order_cancel")
            .order_by(LiveBrokerLedgerEvent.id)]


def test_an_empty_204_is_an_accepted_cancellation(db, cancel):
    order = cancel(_empty(204))

    # Accepted is not yet cancelled: only the broker's order says that.
    assert order.status == "pending_cancel"
    assert (_account(db).status, _account(db).halt_reason) == ("reconciled", None)
    assert _cancel_events(db) == ["pending", "requested"]
    assert cancel(_empty(204)).status == "pending_cancel"
    assert cancel.requests == [("DELETE", f"/v2/orders/{cancel.name}")]

    cancel.gateway.cancel_order(cancel.name)
    _reconcile(db, cancel.gateway)
    assert db.get(LiveBrokerOrder, cancel.order_id).status == "canceled"


@pytest.mark.parametrize("answer", [
    _time_out, _empty(200), _empty(202), _refuse(200, None), _empty(302),
    _refuse(401, {}), _refuse(403, {}), _refuse(422, {"message": "order is not cancelable"}),
    _refuse(429, {}), _empty(500), _refuse(503, None),
])
def test_any_other_unclear_cancel_answer_still_halts_the_account(db, cancel, answer):
    with pytest.raises(LiveBrokerError, match="cancellation outcome is uncertain"):
        cancel(answer)

    assert (_account(db).status, _account(db).halt_reason) == ("halted", UNCERTAIN_CANCEL)
    assert _cancel_events(db) == ["pending", "unknown"]
    assert len(cancel.requests) == 1


@pytest.mark.parametrize("call", [
    lambda client: client.submit_order({"symbol": "SPY"}),
    lambda client: client.account(),
    lambda client: client.positions(),
    lambda client: client.orders(),
    lambda client: client.activities(),
    lambda client: client.order_by_client_id("lb-1"),
])
def test_an_empty_204_to_any_other_request_is_an_error(live_client, call):
    with pytest.raises(LiveBrokerUnavailable):
        call(live_client(_empty(204)))
