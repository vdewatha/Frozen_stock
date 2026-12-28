"""An emergency sell never takes an earlier order for its own.

Two ledgers share one fake broker account: a rebuilt ledger, or a second
deployment. The broker refuses a client order id it already holds. Nothing
here reaches a broker.
"""
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models import LiveBrokerOrder, LiveSafetyState
from app.services import live_broker
from app.services.live_broker import LiveBrokerError, LiveBrokerUnavailable, reconcile_live_broker_account
from tests.test_live_flatten_results import (  # noqa: F401 - fixture
    FakeGateway, _account, _flatten, _outcomes, stale_symbols,
)


class SharedAccount(FakeGateway):
    """Refuses a known client order id, as the broker does."""

    def __init__(self, holdings):
        super().__init__(holdings)
        self.unlisted: set[str] = set()  # found by id only, not in the order list
        self.held_for_orders = Decimal("0")

    def orders(self):
        return [row for row in super().orders() if row["id"] not in self.unlisted]

    def positions(self):
        return [row | {"qty_available": str(Decimal(row["qty"]) - self.held_for_orders)} for row in super().positions()]

    def submit_order(self, payload):
        if self.order_by_client_id(payload["client_order_id"]):
            self.payloads.append(payload)
            raise LiveBrokerUnavailable("Live Alpaca request failed with HTTP 422", status_code=422,
                                        broker_code=40010001, broker_message="client_order_id must be unique")
        return super().submit_order(payload)


@contextmanager
def _ledger(gateway):
    """A new, reconciled ledger of the broker account."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = Session(engine, autoflush=False)
    try:
        db.add(LiveSafetyState(id=1, mode="canary-live", last_reason="test"))
        db.commit()
        reconcile_live_broker_account(db, gateway=gateway)
        # The first import needs a review; accepting earlier fills takes two people.
        if gateway.positions() or gateway.activities():
            live_broker.review_live_accounting_residual(
                db, actor="risk-operator", secondary_actor="second-admin", reason="Checked against the broker statement",
                evidence_digest=live_broker._accounting_digest(db, _account(db)))
        assert _account(db).status == "reconciled", _account(db).halt_reason
        yield db
    finally:
        db.close()
        engine.dispose()


def _sold_and_bought_again(price: str = "100") -> SharedAccount:
    """The app sold 2 SPY from an earlier ledger, and 2 SPY are held again."""
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as earlier:
        assert _outcomes(_flatten(earlier, gateway)) == {"SPY": "sold"}
    gateway.add_order("bought", "lb-bought", "SPY", "2", side="buy")
    gateway.fill("bought", "2")
    gateway.holdings["SPY"][1] = price
    return gateway


@pytest.mark.parametrize("price", ["100", "90"])
@pytest.mark.parametrize("listed", [True, False])
def test_a_ledger_that_misses_an_earlier_sell_sells_under_a_new_id(listed, price):
    gateway = _sold_and_bought_again(price)
    if not listed:
        gateway.unlisted.add("broker-1")
    with _ledger(gateway) as db:
        result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "sold"}, result
        assert gateway.holdings["SPY"][0] == 0
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled", _account(db).halt_reason
        order = db.query(LiveBrokerOrder).filter_by(source=live_broker.FLATTEN_SOURCE).one()
        assert (order.broker_order_id, order.status) == ("broker-2", "filled")
    assert len({row["client_order_id"] for row in gateway.payloads}) == 2


def test_the_fill_of_an_earlier_order_is_never_reported_as_this_sell():
    gateway = _sold_and_bought_again()
    gateway.unlisted.add("broker-1")
    gateway.on_submit["SPY"] = "lost"  # this sell never arrives
    with _ledger(gateway) as db:
        assert _outcomes(_flatten(db, gateway)) == {"SPY": "unknown"}
        for _ in range(2):
            reconcile_live_broker_account(db, gateway=gateway)
            order = db.query(LiveBrokerOrder).filter_by(source=live_broker.FLATTEN_SOURCE).one()
            assert (order.status, order.broker_order_id) == ("unknown", None)
            assert _account(db).status == "halted" and "were not found" in _account(db).halt_reason
            with pytest.raises(LiveBrokerError, match="must be reconciled"):
                _flatten(db, gateway)
    assert len(gateway.payloads) == 2 and gateway.holdings["SPY"][0] == 2


def test_the_id_is_saved_before_the_sell_is_sent_and_survives_a_restart():
    """The reply is lost and the process ends: the stored id still finds the order."""
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        submit, saved = gateway.submit_order, []

        def crash(payload):
            db.rollback()  # only what was committed is left
            saved.append(db.query(LiveBrokerOrder).filter_by(client_order_id=payload["client_order_id"]).one().status)
            submit(payload)
            raise KeyboardInterrupt

        with patch.object(gateway, "submit_order", side_effect=crash), pytest.raises(KeyboardInterrupt):
            _flatten(db, gateway)
        db.rollback()
        assert saved == ["submitting"]
        assert _outcomes(_flatten(db, gateway)) == {"SPY": "unknown"}  # a repeat click before any reading
        reconcile_live_broker_account(db, gateway=gateway)
        order = db.query(LiveBrokerOrder).filter_by(source=live_broker.FLATTEN_SOURCE).one()
        assert (order.status, order.broker_order_id) == ("filled", "broker-1")
        _flatten(db, gateway)
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


def test_the_id_keeps_the_prefix_of_the_apps_own_orders():
    gateway = SharedAccount({"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = "rest"
    with _ledger(gateway) as db:
        _flatten(db, gateway)
        order = db.query(LiveBrokerOrder).filter_by(source=live_broker.FLATTEN_SOURCE).one()
        assert order.client_order_id.startswith("lb-") and len(order.client_order_id) <= 48
        assert order.idempotency_key.startswith("live-recovery-flatten:")


# --- shares sold outside this ledger since its last reconciliation ---------
def test_shares_another_ledger_sold_since_are_not_sold_again():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as first, _ledger(gateway) as second:
        assert _outcomes(_flatten(first, gateway)) == {"SPY": "sold"}
        result = _flatten(second, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"}
        assert "0 shares free to sell" in result["positions"][0]["reason"]
        assert result["status"] == "halted"
        order = second.query(LiveBrokerOrder).one()
        assert (order.status, order.submission_attempted_at) == ("canceled", None)
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


def test_shares_an_open_sell_of_another_ledger_holds_are_not_offered_again():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        gateway.held_for_orders = Decimal("0.5")
        result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"}
        assert "1.5 shares free to sell" in result["positions"][0]["reason"]
        gateway.held_for_orders = Decimal("0")
        assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}


@pytest.mark.parametrize("answer", [LiveBrokerUnavailable("timed out"), [{"symbol": "SPY", "qty": "NaN"}], [None]])
def test_nothing_is_sent_while_the_holdings_cannot_be_read(answer):
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        fails = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
        with patch.object(live_broker.time, "sleep"), patch.object(gateway, "positions", **fails):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"}
        assert "could not be read" in result["positions"][0]["reason"]
        assert gateway.payloads == []
        assert result["status"] == "halted"
        # Nothing stays reserved and the account is not halted: the next click sells.
        assert _account(db).status == "reconciled"
        assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}
