"""An accounting review clears only a halt it settles, and settles it for good.

A review confirms the evidence of one successful reconciliation. It cannot
confirm a run that failed, an order nobody knows the outcome of, or anything
else that the next run would find again. An external fill it does cover is
accepted by two people and does not halt the account again.
"""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.live_broker import router
from app.db.session import get_db
from app.models import AuditLog, LiveBrokerLedgerEvent, LiveBrokerOrder, LiveSafetyState
from app.services.live_broker import (
    LiveBrokerError,
    _accounting_digest,
    cancel_live_order,
    flatten_live_positions,
    live_broker_status,
    review_live_accounting_residual,
)
from tests.test_live_reconcile_unflushed_reads import (  # noqa: F401 - fixture
    PRICE, FakeGateway, _account, _assert_clear, _assert_halted, _own_fill, _own_order, _reconcile, _start, db,
)


EXTERNAL = "External live fills require manual review"


def _state(db) -> dict:
    return live_broker_status(db)["account"]


def _submit(db, *, second: str | None = None, digest: str | None = None) -> dict:
    return review_live_accounting_residual(
        db, actor="risk-operator", secondary_actor=second, reason="Checked against the broker statement",
        evidence_digest=digest or _accounting_digest(db, _account(db)))


def _assert_refused(db, reason: str, **review) -> None:
    before = _account(db).halt_reason
    with pytest.raises(LiveBrokerError, match=reason):
        _submit(db, **review)
    db.rollback()
    account = _account(db)
    assert account.status == "halted"
    assert account.halt_reason == before
    assert account.reconciliation_required is True
    assert db.query(LiveBrokerLedgerEvent).filter_by(event_type="accounting_review").count() == 0


def _assert_blocked(db, reason: str) -> None:
    """Neither offered nor accepted, whoever approves it."""
    state = _state(db)
    assert state["accounting_review_required"] is True
    assert state["accounting_review_evidence_digest"] is None
    assert reason in "; ".join(state["accounting_review_blockers"])
    _assert_refused(db, reason)
    _assert_refused(db, reason, second="second-admin")


def _imported(db, gateway=None) -> tuple[FakeGateway, str]:
    """A first-import halt whose review is open."""
    gateway = gateway or FakeGateway(SPY="2")
    _assert_halted(_reconcile(db, gateway), "first import")
    state = _state(db)
    assert state["accounting_review_blockers"] == []
    return gateway, state["accounting_review_evidence_digest"]


# --- a review cannot clear a halt it does not settle ------------------------

def _other_account(gateway):
    return patch.object(gateway, "account", return_value={**gateway.account(), "id": "live-account-2"})


def _outage(gateway):
    return patch.object(gateway, "positions", side_effect=RuntimeError("broker; unavailable"))


@pytest.mark.parametrize("failure, reason", [
    (_other_account, "account identifier changed"), (_outage, "broker; unavailable"),
], ids=["other-account", "outage"])
def test_a_review_is_refused_after_a_failed_reconciliation(db, failure, reason):
    gateway, digest = _imported(db)
    with failure(gateway), pytest.raises(LiveBrokerError):
        _reconcile(db, gateway)

    _assert_blocked(db, reason)
    _assert_refused(db, reason, digest=digest)

    # The next successful run makes the same evidence reviewable again.
    _reconcile(db, gateway)
    _submit(db, digest=digest)
    _assert_clear(_reconcile(db, gateway))


@pytest.mark.parametrize("status", ["unknown", "submitting"])
def test_a_review_is_refused_while_an_order_outcome_is_unknown(db, status):
    gateway = _start(db)
    order = _own_order(db, 1, "SPY", "buy", "1")
    gateway.holdings["QQQ"] = Decimal("1")
    gateway.order_rows.append({"id": "order-1", "client_order_id": "lb-own-1", "symbol": "SPY", "side": "buy",
                               "qty": "1", "type": "market", "time_in_force": "day", "status": "accepted"})
    _reconcile(db, gateway)
    assert _state(db)["accounting_review_blockers"] == []
    # Lost after the run, so only the order itself shows it.
    order.status, order.uncertain_submission = status, status == "unknown"
    db.commit()

    _assert_blocked(db, "unknown outcome: lb-own-1")

    _reconcile(db, gateway)
    assert order.status == "accepted"
    _submit(db)
    _assert_clear(_reconcile(db, gateway))


def test_a_review_is_refused_while_an_own_order_is_missing_at_the_broker(db):
    gateway = _start(db)
    order = _own_order(db, 1, "SPY", "buy", "1", status="reserved")
    _assert_halted(_reconcile(db, gateway), "were not found")

    _assert_blocked(db, "were not found")

    cancel_live_order(db, order.id, actor="risk-operator", reason="Never sent", gateway=gateway)
    _reconcile(db, gateway)
    _submit(db)
    _assert_clear(_reconcile(db, gateway))


def test_a_review_is_refused_while_a_cancellation_is_uncertain(db):
    gateway = _start(db)
    order = _own_order(db, 1, "SPY", "buy", "1", broker_order_id="order-1")
    gateway.order_rows.append({"id": "order-1", "client_order_id": "lb-own-1", "symbol": "SPY", "side": "buy",
                               "qty": "1", "type": "market", "time_in_force": "day", "status": "accepted"})
    gateway.holdings["QQQ"] = Decimal("1")
    _reconcile(db, gateway)
    gateway.cancel_order = lambda _order_id: (_ for _ in ()).throw(RuntimeError("timeout"))
    with pytest.raises(LiveBrokerError):
        cancel_live_order(db, order.id, actor="risk-operator", reason="Stop it", gateway=gateway)

    _assert_blocked(db, "cancellation outcome is uncertain")


def test_a_review_is_refused_while_an_external_order_is_open(db):
    gateway = _start(db)
    manual = {"id": "manual-1", "symbol": "SPY", "side": "buy", "qty": "1", "type": "market",
              "time_in_force": "day", "status": "accepted", "client_order_id": "manual-1"}
    gateway.order_rows.append(manual)
    _assert_halted(_reconcile(db, gateway), "External nonterminal")

    _assert_blocked(db, "External nonterminal")

    gateway.order_rows[0] = {**manual, "status": "canceled"}
    _reconcile(db, gateway)
    _submit(db)
    _assert_clear(_reconcile(db, gateway))


def test_a_review_is_refused_while_a_commission_is_missing(db):
    gateway = _start(db)
    _own_order(db, 1, "SPY", "buy", "1", broker_order_id="order-1")
    gateway.fill("SPY", "buy", "1", commission=None)
    gateway.cash -= 5
    _reconcile(db, gateway)

    _assert_blocked(db, "fees are incomplete")

    gateway.activity_rows[0]["commission"] = "0.50"
    assert _reconcile(db, gateway).status == "halted"
    _submit(db)
    _assert_clear(_reconcile(db, gateway))


def test_a_commission_of_another_fill_does_not_open_the_review(db):
    gateway = _start(db)
    for number in (1, 2):
        _own_order(db, number, "SPY", "buy", "1", broker_order_id=f"order-{number}")
        gateway.fill("SPY", "buy", "1", commission=None)
    _reconcile(db, gateway)
    gateway.activity_rows[0]["commission"] = "0"
    # This run reports one late fee; the other is still missing.
    _reconcile(db, gateway)

    _assert_blocked(db, "fees are incomplete")


def test_a_review_is_refused_for_an_unsupported_activity(db):
    gateway = _start(db)
    gateway.activity_rows.append({"id": "split-1", "activity_type": "SPLIT", "symbol": "SPY",
                                  "transaction_time": "2026-09-15T15:02:00Z"})
    _assert_halted(_reconcile(db, gateway), "Unsupported live broker activities")

    _assert_blocked(db, "Unsupported live broker activities")


def test_a_run_recorded_before_this_check_must_be_repeated(db):
    gateway, digest = _imported(db)
    event = db.query(LiveBrokerLedgerEvent).one()
    event.payload = {key: value for key, value in event.payload.items() if key != "review_blockers"}
    db.commit()

    _assert_blocked(db, "Reconcile the live account")

    _reconcile(db, gateway)
    _submit(db, digest=digest)


# --- a reviewed external fill stays accepted --------------------------------

def _external_fill(gateway, symbol="SPY", side="buy", quantity="1", **options) -> str:
    gateway.fill(symbol, side, quantity, client_order_id="manual", **options)
    return gateway.activity_rows[-1]["id"]


def _reviewed_trade(db, **options) -> tuple[FakeGateway, str]:
    gateway = _start(db)
    fill_id = _external_fill(gateway, **options)
    _assert_halted(_reconcile(db, gateway), EXTERNAL)
    _submit(db, second="second-admin")
    return gateway, fill_id


@pytest.mark.parametrize("list_order", [True, False], ids=["imported-order", "no-order"])
def test_a_reviewed_external_fill_does_not_halt_again(db, list_order):
    gateway, _fill_id = _reviewed_trade(db, list_order=list_order)
    for _ in range(3):
        _assert_clear(_reconcile(db, gateway))


def test_fills_of_several_reviews_all_stay_accepted(db):
    gateway, _first = _reviewed_trade(db)
    second = _external_fill(gateway, "QQQ")
    _assert_halted(_reconcile(db, gateway), EXTERNAL)
    assert [row["activity_id"] for row in _state(db)["accounting_review_external_fills"]] == [second]
    _submit(db, second="second-admin")
    _assert_clear(_reconcile(db, gateway))


def test_the_review_records_who_accepted_which_fills(db):
    gateway = _start(db)
    fill_id = _external_fill(gateway)
    _own_fill(db, gateway, "QQQ", "buy", "1")
    _reconcile(db, gateway)
    offered = _state(db)["accounting_review_external_fills"]
    assert [(row["activity_id"], row["symbol"], row["side"], Decimal(row["quantity"]), Decimal(row["price"]))
            for row in offered] == [(fill_id, "SPY", "buy", Decimal("1"), PRICE)]
    _submit(db, second="second-admin")

    event = db.query(LiveBrokerLedgerEvent).filter_by(event_type="accounting_review").one()
    audit = db.query(AuditLog).filter_by(action="accounting_review").one()
    for payload in (event.payload, audit.payload):
        assert payload["actor"] == "risk-operator"
        assert payload["secondary_actor"] == "second-admin"
        assert payload["accepted_external_fills"] == offered
    assert _state(db)["accounting_review_external_fills"] == []


@pytest.mark.parametrize("second", [None, " ", "risk-operator", " Risk-Operator "])
def test_one_person_cannot_accept_an_external_fill(db, second):
    gateway = _start(db)
    _external_fill(gateway)
    _reconcile(db, gateway)

    _assert_refused(db, "second, distinct approver", second=second)


def test_a_new_external_fill_halts_after_the_review(db):
    gateway, _fill_id = _reviewed_trade(db)
    _external_fill(gateway, "SPY", "sell")
    _assert_halted(_reconcile(db, gateway), EXTERNAL)


def test_an_external_fill_between_reading_and_completing_is_not_accepted(db):
    gateway = _start(db)
    _external_fill(gateway)
    _reconcile(db, gateway)
    digest = _state(db)["accounting_review_evidence_digest"]
    _external_fill(gateway, "QQQ")

    # Reconciled before the review is completed: the evidence is stale.
    _reconcile(db, gateway)
    _assert_refused(db, "evidence is stale", second="second-admin", digest=digest)


def test_an_external_fill_the_review_could_not_know_still_halts(db):
    gateway = _start(db)
    first = _external_fill(gateway)
    _reconcile(db, gateway)
    # Done at the broker, but not reported by any run yet.
    second = _external_fill(gateway, "QQQ")
    _submit(db, second="second-admin")

    _assert_halted(_reconcile(db, gateway), EXTERNAL)
    offered = [row["activity_id"] for row in _state(db)["accounting_review_external_fills"]]
    assert offered == [second] and first not in offered


@pytest.mark.parametrize("change, reason", [
    (lambda gateway: gateway.holdings.update(SPY=Decimal("7")), "position quantity does not reconcile for SPY"),
    (lambda gateway: setattr(gateway, "cash", gateway.cash - 5), "cash changed without"),
    (lambda gateway: gateway.order_rows.append({
        "id": "manual-9", "symbol": "SPY", "side": "sell", "qty": "1", "type": "market", "time_in_force": "day",
        "status": "accepted", "client_order_id": "manual-9"}), "External nonterminal"),
], ids=["position", "cash", "external-order"])
def test_an_accepted_fill_hides_no_other_difference(db, change, reason):
    gateway, _fill_id = _reviewed_trade(db)
    _assert_clear(_reconcile(db, gateway))
    change(gateway)
    _assert_halted(_reconcile(db, gateway), reason)


def test_an_accepted_fill_hides_no_lost_own_order(db):
    gateway, _fill_id = _reviewed_trade(db)
    _own_order(db, 9, "SPY", "sell", "1", status="unknown")
    _assert_halted(_reconcile(db, gateway), "were not found")


def test_an_accepted_fill_with_changed_contents_fails_the_run(db):
    gateway, _fill_id = _reviewed_trade(db)
    gateway.activity_rows[0]["qty"] = "3"
    with pytest.raises(LiveBrokerError, match="immutable fields changed"):
        _reconcile(db, gateway)
    assert _account(db).status == "halted"


def test_a_review_without_external_fills_accepts_none(db):
    gateway, digest = _imported(db)
    _submit(db, digest=digest)
    _external_fill(gateway)
    _assert_halted(_reconcile(db, gateway), EXTERNAL)


def test_flatten_works_after_a_reviewed_manual_trade(db):
    db.add(LiveSafetyState(id=1, mode="canary-live", last_reason="test"))
    db.commit()
    gateway, _fill_id = _reviewed_trade(db)
    _reconcile(db, gateway)
    gateway.submit_order = lambda payload: {"id": "sell-1", "status": "accepted", **payload}
    with patch("app.services.live_broker._fresh_market_data", return_value={"status": "pass"}):
        flatten_live_positions(db, actor="risk-operator", reason="Contain live exposure", gateway=gateway)
    sell = db.query(LiveBrokerOrder).filter_by(source="live_recovery_flatten").one()
    assert (sell.symbol, sell.side, sell.quantity) == ("SPY", "sell", Decimal("1"))


# --- the endpoint -----------------------------------------------------------

@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db

    @app.middleware("http")
    async def first_admin(request, call_next):
        request.state.actor, request.state.auth_role = "risk-operator", "admin"
        return await call_next(request)

    return TestClient(app)


def _post(client, db, **extra):
    digest = client.get("/live-broker/status").json()["account"]["accounting_review_evidence_digest"]
    return client.post("/live-broker/recovery/accounting-review",
                       json={"reason": "Checked", "evidence_digest": digest, **extra})


def test_the_endpoint_accepts_external_fills_with_a_second_approver_only(db, client):
    gateway = _start(db)
    _external_fill(gateway)
    _reconcile(db, gateway)

    refused = _post(client, db)
    assert refused.status_code == 409 and "second, distinct approver" in refused.json()["detail"]
    db.rollback()
    assert _post(client, db, secondary_approval_actor="second-admin").status_code == 200
    _assert_clear(_reconcile(db, gateway))


def test_a_typed_name_is_not_a_second_approver_in_production(db, client):
    gateway = _start(db)
    _external_fill(gateway)
    _reconcile(db, gateway)
    production = SimpleNamespace(production_identity_required=True)

    with patch("app.api.live_pilot.settings", production), patch("app.core.security.settings", production), \
         patch("app.core.security._decode_identity_token", return_value=None):
        assert _post(client, db, secondary_approval_actor="second-admin").status_code == 403
    assert _account(db).status == "halted"

    verified = ("second-admin", "admin", {"method": "test"})
    with patch("app.api.live_pilot.settings", production), patch("app.core.security.settings", production), \
         patch("app.core.security._decode_identity_token", return_value=verified):
        digest = _state(db)["accounting_review_evidence_digest"]
        response = client.post("/live-broker/recovery/accounting-review",
                               headers={"X-Secondary-Authorization": "Bearer signed"},
                               json={"reason": "Checked", "evidence_digest": digest})
    assert response.status_code == 200
    event = db.query(LiveBrokerLedgerEvent).filter_by(event_type="accounting_review").one()
    assert event.payload["secondary_actor"] == "second-admin"
