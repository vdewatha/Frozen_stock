"""Live reconciliation must read the rows it changed in the same run.

Production sessions do not autoflush, so a query sees neither added nor deleted
rows until they are flushed. The other live broker tests use an autoflushing
session and cannot notice that.
"""
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.models
from app.db.base import Base
from app.db.session import SessionLocal
from app.models import LiveBrokerAccount, LiveBrokerFill, LiveBrokerOrder, LiveBrokerPosition
from app.services.live_broker import _accounting_digest, reconcile_live_broker_account, review_live_accounting_residual


NOW = datetime(2026, 9, 15, 15, 0, tzinfo=timezone.utc)
PRICE = Decimal("100")


class FakeGateway:
    """A broker whose cash, positions, orders and fills agree unless a test changes one."""

    def __init__(self, **holdings: str):
        self.cash = Decimal("10000")
        self.holdings = {symbol: Decimal(quantity) for symbol, quantity in holdings.items()}
        self.order_rows: list[dict] = []
        self.activity_rows: list[dict] = []

    def fill(self, symbol: str, side: str, quantity: str, *, client_order_id: str | None = "lb-own",
             commission: str | None = "0", list_order: bool = True) -> None:
        number = len(self.activity_rows) + 1
        amount = Decimal(quantity)
        sign = 1 if side == "buy" else -1
        self.cash -= sign * amount * PRICE + Decimal(commission or "0")
        self.holdings[symbol] = self.holdings.get(symbol, Decimal("0")) + sign * amount
        if not self.holdings[symbol]:
            del self.holdings[symbol]
        if list_order:
            self.order_rows.append({
                "id": f"order-{number}", "symbol": symbol, "side": side, "qty": quantity,
                "type": "market", "time_in_force": "day", "status": "filled",
                **({"client_order_id": f"{client_order_id}-{number}"} if client_order_id else {}),
            })
        self.activity_rows.append({
            "id": f"fill-{number}", "activity_type": "FILL", "transaction_time": "2026-09-15T15:01:00Z",
            "order_id": f"order-{number}", "symbol": symbol, "side": side, "qty": quantity, "price": str(PRICE),
            **({"commission": commission} if commission is not None else {}),
        })

    def account(self):
        return {
            "id": "live-account-1", "currency": "USD", "status": "ACTIVE",
            "cash": str(self.cash), "buying_power": str(self.cash), "equity": "10000",
            "trading_blocked": False, "account_blocked": False, "trade_suspended_by_user": False,
        }

    def positions(self):
        return [{"symbol": symbol, "qty": str(quantity), "current_price": str(PRICE),
                 "market_value": str(quantity * PRICE), "updated_at": "2026-09-15T15:01:00Z"}
                for symbol, quantity in self.holdings.items()]

    def orders(self):
        return list(self.order_rows)

    def activities(self):
        return list(self.activity_rows)

    def market_data_entitlement(self):
        return {"status": "authorized", "feed": "sip", "symbols": ["SPY"]}

    def order_by_client_id(self, client_order_id):
        return None


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    # The options of the production session, on a test database.
    session = sessionmaker(**{**SessionLocal.kw, "bind": engine})()
    assert session.autoflush is False
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _account(db: Session) -> LiveBrokerAccount:
    return db.query(LiveBrokerAccount).one()


def _reconcile(db: Session, gateway: FakeGateway) -> LiveBrokerAccount:
    reconcile_live_broker_account(db, gateway=gateway)
    return _account(db)


def _review(db: Session) -> None:
    review_live_accounting_residual(
        db, actor="risk-operator", reason="Checked against the broker statement",
        evidence_digest=_accounting_digest(db, _account(db)),
    )


def _start(db: Session, **holdings: str) -> FakeGateway:
    """An imported account; holdings found by the first import need a review."""
    gateway = FakeGateway(**holdings)
    account = _reconcile(db, gateway)
    if holdings:
        assert account.status == "halted"
        _review(db)
    assert account.status == "reconciled", account.halt_reason
    return gateway


def _own_order(db: Session, number: int, symbol: str, side: str, quantity: str, *, status: str = "accepted",
               broker_order_id: str | None = None) -> LiveBrokerOrder:
    """An order this app sent; its fill is the ``number``-th of the gateway."""
    order = LiveBrokerOrder(
        account_id=_account(db).id, risk_decision_id="owned", risk_decision={}, actor="operator",
        idempotency_key=f"own-{number}", client_order_id=f"lb-own-{number}", broker_order_id=broker_order_id,
        symbol=symbol, side=side, quantity=Decimal(quantity), order_type="market", time_in_force="day",
        reference_price=PRICE, reference_observed_at=NOW, reserved_cash=Decimal("0"),
        status=status, uncertain_submission=status == "unknown", source="live_control_room",
    )
    db.add(order)
    db.commit()
    return order


def _own_fill(db: Session, gateway: FakeGateway, symbol: str, side: str, quantity: str) -> None:
    number = len(gateway.activity_rows) + 1
    _own_order(db, number, symbol, side, quantity, broker_order_id=f"order-{number}")
    gateway.fill(symbol, side, quantity)


def _assert_clear(account: LiveBrokerAccount) -> None:
    assert account.status == "reconciled", account.halt_reason
    assert account.halt_reason is None
    assert account.reconciliation_required is False
    assert account.unexplained_residual is False
    assert account.accounting_review_required is False


def _assert_halted(account: LiveBrokerAccount, reason: str) -> None:
    assert account.status == "halted"
    assert reason in account.halt_reason
    assert account.reconciliation_required is True
    assert account.unexplained_residual is True
    assert account.accounting_review_required is True


@pytest.mark.parametrize("holdings, trades, expected", [
    ({"SPY": "2"}, [("SPY", "sell", "2")], {}),
    ({}, [("SPY", "buy", "2")], {"SPY": Decimal("2")}),
    ({"SPY": "2"}, [("SPY", "sell", "2"), ("QQQ", "buy", "1")], {"QQQ": Decimal("1")}),
    ({"SPY": "2"}, [("SPY", "sell", "1")], {"SPY": Decimal("1")}),
], ids=["full-sale", "new-position", "sale-and-new-position", "partial-sale"])
def test_own_fills_that_agree_with_the_broker_do_not_halt(db, holdings, trades, expected):
    gateway = _start(db, **holdings)
    for symbol, side, quantity in trades:
        _own_fill(db, gateway, symbol, side, quantity)

    _assert_clear(_reconcile(db, gateway))
    assert {row.symbol: row.quantity for row in db.query(LiveBrokerPosition).all()} == expected
    # The same broker state read again stays clear.
    _assert_clear(_reconcile(db, gateway))


def test_fill_links_to_an_own_order_whose_broker_id_arrives_in_the_same_run(db):
    # The submission timed out, so only the client order id is known here.
    gateway = _start(db)
    order = _own_order(db, 1, "SPY", "buy", "2", status="unknown")
    gateway.fill("SPY", "buy", "2")

    account = _reconcile(db, gateway)

    fill = db.query(LiveBrokerFill).one()
    assert fill.order_id == order.id
    assert order.broker_order_id == "order-1"
    assert order.uncertain_submission is False
    _assert_clear(account)


@pytest.mark.parametrize("client_order_id, list_order", [("manual", True), (None, True), (None, False)],
                         ids=["other-client-id", "no-client-id", "order-not-listed"])
def test_external_fill_halts_in_the_run_that_imports_it(db, client_order_id, list_order):
    gateway = _start(db, SPY="2")
    gateway.fill("SPY", "sell", "1", client_order_id=client_order_id, list_order=list_order)

    _assert_halted(_reconcile(db, gateway), "External live fills require manual review")


def test_fill_without_a_fee_halts_in_the_first_import_only_as_external(db):
    gateway = FakeGateway()
    gateway.fill("SPY", "buy", "1", commission=None)

    account = _reconcile(db, gateway)

    _assert_halted(account, "External live fills require manual review")
    assert "commission" not in account.halt_reason


def test_reported_sale_halts_when_the_broker_still_holds_the_position(db):
    gateway = _start(db, SPY="2")
    _own_fill(db, gateway, "SPY", "sell", "2")
    gateway.holdings["SPY"] = Decimal("2")

    _assert_halted(_reconcile(db, gateway), "position quantity does not reconcile for SPY")


def test_reported_purchase_halts_when_the_position_is_missing(db):
    gateway = _start(db)
    _own_fill(db, gateway, "SPY", "buy", "2")
    del gateway.holdings["SPY"]

    _assert_halted(_reconcile(db, gateway), "position quantity does not reconcile for SPY")


@pytest.mark.parametrize("before, after", [({"QQQ": "3"}, {}), ({}, {"QQQ": "3"})], ids=["vanished", "appeared"])
def test_position_change_without_a_fill_halts_beside_a_correct_fill(db, before, after):
    gateway = _start(db, SPY="2", **before)
    _own_fill(db, gateway, "SPY", "sell", "1")
    gateway.holdings = {"SPY": Decimal("1"), **{symbol: Decimal(quantity) for symbol, quantity in after.items()}}

    account = _reconcile(db, gateway)

    _assert_halted(account, "position quantity does not reconcile for QQQ")
    assert "SPY" not in account.halt_reason


def test_full_sale_with_wrong_cash_halts(db):
    gateway = _start(db, SPY="2")
    _own_fill(db, gateway, "SPY", "sell", "2")
    gateway.cash -= Decimal("5")

    account = _reconcile(db, gateway)

    _assert_halted(account, "cash does not reconcile to reported fills")
    assert "position quantity" not in account.halt_reason
