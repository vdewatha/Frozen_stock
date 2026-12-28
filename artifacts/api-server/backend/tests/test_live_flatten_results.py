"""Emergency live flatten, end to end against a fake gateway.

Nothing here reaches a broker. ``FakeGateway`` keeps its own cash, positions,
orders and fills, so every reconciliation in these tests runs for real.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models import (
    LiveBrokerAccount,
    LiveBrokerLedgerEvent,
    LiveBrokerOrder,
    LiveSafetyState,
    StockModelRegistry,
    StrategySignal,
)
from app.services import live_broker
from app.services.live_broker import (
    LiveBrokerError,
    LiveBrokerUnavailable,
    cancel_live_order,
    dispatch_live_order,
    flatten_live_positions,
    reconcile_live_broker_account,
    reserve_live_order,
)

UNCERTAIN = "Live order submission outcome is uncertain; broker lookup and reconciliation are required"


class FakeGateway:
    """A small stateful live account."""

    def __init__(self, holdings: dict[str, tuple[str, str | None]]):
        self.cash = Decimal("10000")
        self.holdings = {symbol: [Decimal(qty), price] for symbol, (qty, price) in holdings.items()}
        self.book: dict[str, dict] = {}
        self.fill_rows: list[dict] = []
        self.payloads: list[dict] = []
        # symbol -> "fill" (default), "rest", "reject", "cancel", "lost" (never
        # arrived) or "landed" (accepted, but the reply was lost).
        self.on_submit: dict[str, str] = {}

    def account(self) -> dict:
        return {"id": "live-account", "currency": "USD", "status": "ACTIVE", "cash": str(self.cash),
                "buying_power": "10000", "equity": "10000", "trading_blocked": False,
                "account_blocked": False, "trade_suspended_by_user": False,
                "risk_metrics": {"daily_drawdown": "0", "strategy_drawdown": "0", "daily_turnover": "0",
                                 "average_daily_volume": "1000"}}

    def positions(self) -> list[dict]:
        return [{"symbol": symbol, "qty": str(qty), "current_price": price, "market_value": str(qty * 100)}
                for symbol, (qty, price) in self.holdings.items() if qty]

    def orders(self) -> list[dict]:
        return [dict(row) for row in self.book.values()]

    def activities(self) -> list[dict]:
        return list(self.fill_rows)

    def market_data_entitlement(self) -> dict:
        return {"status": "authorized", "feed": "sip"}

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        return next((dict(row) for row in self.book.values() if row["client_order_id"] == client_order_id), None)

    def cancel_order(self, broker_order_id: str) -> None:
        self.book[broker_order_id]["status"] = "canceled"

    def submit_order(self, payload: dict) -> dict:
        self.payloads.append(payload)
        behaviour = self.on_submit.get(payload["symbol"], "fill")
        if behaviour == "lost":
            raise LiveBrokerUnavailable("timed out")
        row = self.add_order(f"broker-{len(self.payloads)}", payload["client_order_id"], payload["symbol"],
                             payload["qty"], limit_price=payload.get("limit_price"))
        if behaviour == "fill":
            self.fill(row["id"], payload["qty"])
        elif behaviour == "reject":
            row["status"] = "rejected"
        elif behaviour == "cancel":
            row["status"] = "canceled"
        elif behaviour == "landed":
            raise LiveBrokerUnavailable("timed out")
        return dict(row)

    def add_order(self, broker_id, client_id, symbol, qty, *, side="sell", limit_price="100") -> dict:
        self.book[broker_id] = {
            "id": broker_id, "client_order_id": client_id, "symbol": symbol, "side": side, "qty": str(qty),
            "filled_qty": "0", "type": "limit", "time_in_force": "day", "limit_price": limit_price,
            "status": "accepted",
        }
        return self.book[broker_id]

    def fill(self, broker_id: str, qty: str, *, listed: bool = True) -> None:
        row, amount = self.book[broker_id], Decimal(qty)
        filled = Decimal(row["filled_qty"]) + amount
        row["filled_qty"] = str(filled)
        row["status"] = "filled" if filled == Decimal(row["qty"]) else "partially_filled"
        if not listed:  # the order shows the fill before positions and activities do
            return
        sign = 1 if row["side"] == "sell" else -1
        self.holdings[row["symbol"]][0] -= sign * amount
        self.cash += sign * amount * Decimal(row["limit_price"])
        self.fill_rows.append({
            "id": f"fill-{len(self.fill_rows)}", "activity_type": "FILL", "order_id": broker_id,
            "symbol": row["symbol"], "side": row["side"], "qty": qty, "price": row["limit_price"],
            "commission": "0", "transaction_time": datetime.now(timezone.utc).isoformat()})

    def sent(self, symbol: str) -> list[Decimal]:
        return [Decimal(row["qty"]) for row in self.payloads if row["symbol"] == symbol]


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    # Production sessions do not autoflush either.
    session = Session(engine, autoflush=False)
    session.add(LiveSafetyState(id=1, mode="canary-live", last_reason="test"))
    session.commit()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def stale_symbols():
    """Market data passes, except for the symbols a test adds to this set."""
    stale: set[str] = set()

    def market_data(_db, symbol, _price):
        if symbol in stale:
            raise LiveBrokerError("Live order is blocked because the latest approved quote is stale")
        return {"status": "pass"}

    with patch.object(live_broker, "_fresh_market_data", side_effect=market_data):
        yield stale


def _account(db: Session) -> LiveBrokerAccount:
    return db.query(LiveBrokerAccount).one()


def _reconciled(db: Session, holdings: dict) -> FakeGateway:
    gateway = FakeGateway(holdings)
    _reconcile(db, gateway)
    return gateway


def _reconcile(db: Session, gateway: FakeGateway) -> None:
    first_import = db.query(LiveBrokerAccount).first() is None
    reconcile_live_broker_account(db, gateway=gateway)
    if first_import and _account(db).accounting_review_required:
        # Holdings found by the first import need an accounting review.
        live_broker.review_live_accounting_residual(
            db, actor="risk-operator", reason="Checked against the broker statement",
            evidence_digest=live_broker._accounting_digest(db, _account(db)))
    assert _account(db).status == "reconciled", _account(db).halt_reason


def _flatten(db: Session, gateway: FakeGateway) -> dict:
    return flatten_live_positions(db, actor="risk-operator", reason="Contain live exposure", gateway=gateway)


def _outcomes(result: dict) -> dict[str, str]:
    return {row["symbol"]: row["outcome"] for row in result["positions"]}


def _own_order(db: Session, gateway: FakeGateway, symbol: str, qty: str, side: str) -> str:
    """An ordinary order of this app, open at the broker and in the ledger."""
    name = f"{side}-{symbol}"
    gateway.add_order(name, f"lb-{name}", symbol, qty, side=side)
    db.add(LiveBrokerOrder(
        account_id=_account(db).id, broker_order_id=name, risk_decision_id="own", risk_decision={}, actor="operator",
        idempotency_key=name, client_order_id=f"lb-{name}", symbol=symbol, side=side, quantity=Decimal(qty),
        order_type="limit", time_in_force="day", reference_price=Decimal("100"),
        reference_observed_at=datetime.now(timezone.utc), limit_price=Decimal("100"), reserved_cash=Decimal("0"),
        status="accepted", submission_attempted_at=datetime.now(timezone.utc)))
    db.commit()
    return name


def test_every_position_is_sold_and_reported(db):
    gateway = _reconciled(db, {"AAPL": ("1", "100"), "SPY": ("2", "100")})
    result = _flatten(db, gateway)
    assert result["status"] == "flattened"
    assert _outcomes(result) == {"AAPL": "sold", "SPY": "sold"}
    assert result["dispatched_order_ids"] == [row["order_id"] for row in result["positions"]]
    assert result["failures"] == [] and result["unresolved_order_ids"] == []
    event = db.query(LiveBrokerLedgerEvent).filter_by(event_type="flatten").order_by(LiveBrokerLedgerEvent.id.desc()).first()
    assert event.status == "complete"
    assert event.payload["positions"] == result["positions"]


# --- the reused order id --------------------------------------------------
@pytest.mark.parametrize("ending", ["reject", "cancel"])
def test_a_rejected_or_cancelled_sell_is_not_reported_as_dispatched(db, ending):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = ending
    result = _flatten(db, gateway)
    assert result["status"] == "halted"
    assert result["dispatched_order_ids"] == []
    assert [row["symbol"] for row in result["failures"]] == ["SPY"]


@pytest.mark.parametrize("ending", ["reject", "cancel"])
def test_a_repeat_after_a_closed_sell_sends_a_new_order(db, ending):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = ending
    _flatten(db, gateway)
    _reconcile(db, gateway)
    gateway.on_submit.clear()
    result = _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2"), Decimal("2")]
    assert result["status"] == "flattened"
    assert len({row["client_order_id"] for row in gateway.payloads}) == 2


def test_the_same_quantity_held_again_later_is_sold_again(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    _flatten(db, gateway)
    _reconcile(db, gateway)
    gateway.fill(_own_order(db, gateway, "SPY", "2", "buy"), "2")
    _reconcile(db, gateway)
    result = _flatten(db, gateway)
    assert gateway.holdings["SPY"][0] == 0
    assert gateway.sent("SPY") == [Decimal("2"), Decimal("2")]
    assert result["status"] == "flattened"


def test_only_the_rest_is_sold_after_a_part_fill(db):
    gateway = _reconciled(db, {"SPY": ("5", "100")})
    gateway.on_submit["SPY"] = "rest"
    _flatten(db, gateway)
    gateway.fill("broker-1", "2")
    gateway.cancel_order("broker-1")
    _reconcile(db, gateway)
    gateway.on_submit.clear()
    assert _flatten(db, gateway)["status"] == "flattened"
    assert gateway.sent("SPY") == [Decimal("5"), Decimal("3")]


# --- one bad position must not stop the others ----------------------------
@pytest.mark.parametrize("price", [None, "0"])
def test_a_position_without_a_price_does_not_stop_the_others(db, price):
    gateway = _reconciled(db, {"AAPL": ("1", price), "SPY": ("2", "100")})
    result = _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2")]
    assert gateway.sent("AAPL") == []
    assert _outcomes(result) == {"AAPL": "not_sold", "SPY": "sold"}
    assert result["status"] == "halted"
    assert result["failures"] == [{"order_id": None, "symbol": "AAPL", "error": "no current broker price"}]


@pytest.mark.parametrize("behaviour", ["lost", "landed"])
def test_an_unknown_order_does_not_block_the_positions_after_it(db, behaviour):
    gateway = _reconciled(db, {"AAPL": ("1", "100"), "MSFT": ("3", "100"), "SPY": ("2", "100")})
    gateway.on_submit["AAPL"] = behaviour
    result = _flatten(db, gateway)
    assert gateway.sent("MSFT") == [Decimal("3")]
    assert gateway.sent("SPY") == [Decimal("2")]
    assert _outcomes(result) == {"AAPL": "unknown", "MSFT": "sold", "SPY": "sold"}
    assert result["status"] == "halted"
    unknown = result["positions"][0]["order_id"]
    assert result["unresolved_order_ids"] == [unknown]
    assert unknown not in result["dispatched_order_ids"]
    # The uncertainty still halts the account.
    assert _account(db).status == "halted" and _account(db).reconciliation_required


def test_an_unexpected_error_stops_only_its_own_position(db):
    gateway = _reconciled(db, {"AAPL": ("1", "100"), "SPY": ("2", "100")})
    gate = live_broker._live_risk_gate

    def broken(db, account, symbol, *args, **kwargs):
        if symbol == "AAPL":
            raise ValueError("bad row")
        return gate(db, account, symbol, *args, **kwargs)

    with patch.object(live_broker, "_live_risk_gate", side_effect=broken):
        result = _flatten(db, gateway)
    assert _outcomes(result) == {"AAPL": "not_sold", "SPY": "sold"}
    assert "bad row" not in result["positions"][0]["reason"]


def test_a_sell_refused_before_the_broker_is_released_and_can_be_retried(db, stale_symbols):
    gateway = _reconciled(db, {"AAPL": ("1", "100"), "SPY": ("2", "100")})
    stale_symbols.add("AAPL")
    result = _flatten(db, gateway)
    assert _outcomes(result) == {"AAPL": "not_sold", "SPY": "sold"}
    assert "quote is stale" in result["positions"][0]["reason"]
    assert db.get(LiveBrokerOrder, result["positions"][0]["order_id"]).status == "canceled"
    # Left reserved, this reconciliation would look for it at the broker and halt.
    _reconcile(db, gateway)
    stale_symbols.clear()
    assert _flatten(db, gateway)["status"] == "flattened"
    assert gateway.sent("AAPL") == [Decimal("1")]


def test_a_reservation_left_by_a_crash_is_replaced_at_the_current_price(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    with patch.object(live_broker, "dispatch_live_order", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            _flatten(db, gateway)
    db.rollback()
    assert db.query(LiveBrokerOrder).one().status == "reserved"
    gateway.holdings["SPY"][1] = "90"
    db.query(live_broker.LiveBrokerPosition).one().current_price = Decimal("90")
    db.commit()
    assert _flatten(db, gateway)["status"] == "flattened"
    assert [Decimal(row["limit_price"]) for row in gateway.payloads] == [Decimal("90")]


# --- never sell the same shares twice -------------------------------------
def test_an_open_sell_is_not_repeated(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = "rest"
    first = _flatten(db, gateway)
    second = _flatten(db, gateway)
    _reconcile(db, gateway)
    third = _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2")]
    for result in (first, second, third):
        assert result["status"] == "halted"
        assert _outcomes(result) == {"SPY": "submitted"}
        assert result["unresolved_order_ids"] == [first["positions"][0]["order_id"]]


def test_a_filled_sell_is_not_repeated_before_positions_are_read_again(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    _flatten(db, gateway)
    result = _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2")]
    assert _outcomes(result) == {"SPY": "sold"}


@pytest.mark.parametrize("ending", ["reject", "cancel"])
def test_a_closed_sell_waits_for_positions_to_be_read_again(db, ending):
    # A cancelled order may have filled in part, and a rejection may be wrong,
    # so the held quantity is not known.
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = ending
    _flatten(db, gateway)
    result = _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2")]
    assert _outcomes(result) == {"SPY": "not_sold"}
    assert "reconcile" in result["positions"][0]["reason"]


def test_a_fill_the_positions_do_not_show_yet_is_not_sold_again(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = "rest"
    _flatten(db, gateway)
    gateway.fill("broker-1", "2", listed=False)
    _reconcile(db, gateway)
    result = _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2")]
    assert _outcomes(result) == {"SPY": "sold"}
    assert "does not hold every fill" in result["positions"][0]["reason"]


def test_an_unknown_sell_is_never_sent_again_until_the_broker_shows_its_end(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = "landed"
    _flatten(db, gateway)
    with pytest.raises(LiveBrokerError, match="must be reconciled"):
        _flatten(db, gateway)
    _reconcile(db, gateway)
    assert _outcomes(_flatten(db, gateway)) == {"SPY": "submitted"}
    assert gateway.sent("SPY") == [Decimal("2")]
    gateway.cancel_order("broker-1")
    _reconcile(db, gateway)
    gateway.on_submit.clear()
    assert _flatten(db, gateway)["status"] == "flattened"
    assert gateway.sent("SPY") == [Decimal("2"), Decimal("2")]


def test_an_unknown_sell_the_broker_does_not_list_keeps_blocking(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = "lost"
    _flatten(db, gateway)
    reconcile_live_broker_account(db, gateway=gateway)
    with pytest.raises(LiveBrokerError, match="must be reconciled"):
        _flatten(db, gateway)
    assert gateway.sent("SPY") == [Decimal("2")]


@pytest.mark.parametrize("qty, outcome", [("2", "submitted"), ("1", "not_sold")])
def test_shares_already_offered_by_an_ordinary_sell_are_not_sold_again(db, qty, outcome):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    order = _own_order(db, gateway, "SPY", qty, "sell")
    _reconcile(db, gateway)
    result = _flatten(db, gateway)
    assert gateway.sent("SPY") == []
    assert _outcomes(result) == {"SPY": outcome}
    assert result["status"] == "halted"
    assert db.query(LiveBrokerOrder).filter_by(broker_order_id=order).one().status == "accepted"


def test_an_open_buy_does_not_stop_the_sell(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    _own_order(db, gateway, "SPY", "1", "buy")
    _reconcile(db, gateway)
    result = _flatten(db, gateway)
    assert _outcomes(result) == {"SPY": "sold"} and gateway.sent("SPY") == [Decimal("2")]
    # The buy can still fill, so the account is not reported as flat.
    assert result["status"] == "halted"
    assert ["can still add shares" in row["error"] for row in result["failures"]] == [True]


# --- what stays blocked ---------------------------------------------------
def _reserved(db: Session, source: str) -> int:
    order = LiveBrokerOrder(
        account_id=_account(db).id, risk_decision_id="r", risk_decision={}, actor="operator", idempotency_key=source,
        client_order_id=f"lb-{source}", symbol="SPY", side="sell", quantity=Decimal("2"), order_type="limit",
        time_in_force="day", reference_price=Decimal("100"), reference_observed_at=datetime.now(timezone.utc),
        limit_price=Decimal("100"), reserved_cash=Decimal("0"), status="reserved", source=source)
    db.add(order)
    db.commit()
    return order.id


@pytest.mark.parametrize("source, reason, residual, age", [
    ("live_control_room", UNCERTAIN, False, 0),
    ("live_recovery_flatten", "Live broker reconciliation failed: identifier changed", False, 0),
    ("live_recovery_flatten", UNCERTAIN, True, 0),
    ("live_recovery_flatten", UNCERTAIN, False, 6),
])
def test_a_halted_account_still_blocks_everything_else(db, source, reason, residual, age):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    db.query(LiveSafetyState).one().mode = "emergency-stop"
    account = _account(db)
    account.status, account.reconciliation_required, account.halt_reason = "halted", True, reason
    account.unexplained_residual = residual
    account.source_timestamp -= timedelta(minutes=age)
    order_id = _reserved(db, source)
    with pytest.raises(LiveBrokerError, match="stale" if age else "no longer authorized"):
        dispatch_live_order(db, order_id, gateway=gateway)
    assert gateway.payloads == []


def test_an_uncertain_order_still_blocks_ordinary_orders_that_live_safety_allows(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    account = _account(db)
    account.status, account.reconciliation_required, account.halt_reason = "halted", True, UNCERTAIN
    order_id = _reserved(db, "live_control_room")
    for mode in ("approved-live", "emergency-stop"):
        with patch.object(live_broker, "live_order_decision", return_value={"live_orders_allowed": True, "mode": mode}):
            with pytest.raises(LiveBrokerError, match="no longer authorized"):
                dispatch_live_order(db, order_id, gateway=gateway)
    assert gateway.payloads == []


def test_flatten_still_refuses_an_unreconciled_account(db):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    _account(db).reconciliation_required = True
    db.commit()
    with pytest.raises(LiveBrokerError, match="must be reconciled"):
        _flatten(db, gateway)
    assert gateway.payloads == []


# --- ordinary sells -------------------------------------------------------
@pytest.fixture
def ordinary(db):
    """Reserve and send ordinary orders, each under its own key, while live safety allows them."""
    db.add(StockModelRegistry(run_id="model", snapshot_id="snapshot", manifest_sha256="m" * 64,
                              artifact_path="model", training_metadata={}))
    signals = {}
    for symbol, side in (("SPY", "sell"), ("SPY", "buy"), ("QQQ", "sell")):
        signals[symbol, side] = StrategySignal(
            symbol=symbol, signal_time=datetime(2026, 9, 15), action=side, probability_up=Decimal("0.5"),
            probability_down=Decimal("0.5"), confidence=Decimal("0.5"), reason="test", features={})
    db.add_all(signals.values())
    db.commit()

    def reserve(key: str, *, symbol: str = "SPY", side: str = "sell", qty: str = "2") -> LiveBrokerOrder:
        return reserve_live_order(
            db, symbol=symbol, side=side, quantity=Decimal(qty), reference_price=Decimal("100"), order_type="limit",
            time_in_force="day", limit_price=Decimal("100"), idempotency_key=key, model_run_id="model",
            signal_id=signals[symbol, side].id, risk_decision_id="risk", actor="operator")

    with patch.object(live_broker, "live_order_decision",
                      return_value={"live_orders_allowed": True, "mode": "approved-live"}):
        yield reserve


SELLS_TWICE = "could sell the same shares twice"


@pytest.mark.parametrize("earlier", ["fill", "rest", "reject", "cancel"])
def test_an_ordinary_sell_waits_until_an_earlier_sell_is_reconciled(db, ordinary, earlier):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = earlier
    dispatch_live_order(db, ordinary("first").id, gateway=gateway)
    with pytest.raises(LiveBrokerError, match=SELLS_TWICE):
        ordinary("second")
    assert gateway.sent("SPY") == [Decimal("2")]


def test_a_sell_that_fills_while_it_is_cancelled_is_not_repeated(db, ordinary):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = "rest"
    first = dispatch_live_order(db, ordinary("first").id, gateway=gateway)
    # The broker accepts the cancellation, but the sell fills before it takes effect.
    gateway.cancel_order = lambda broker_id: gateway.fill(broker_id, "2")
    cancel_live_order(db, first.id, actor="operator", reason="changed plan", gateway=gateway)
    assert _account(db).status == "reconciled"
    with pytest.raises(LiveBrokerError, match=SELLS_TWICE):
        ordinary("second")
    _reconcile(db, gateway)
    with pytest.raises(LiveBrokerError, match="exceeds reconciled long inventory"):
        ordinary("third")
    assert gateway.sent("SPY") == [Decimal("2")]


@pytest.mark.parametrize("ending, first, second", [("fill", "1", "1"), ("reject", "2", "2"), ("cancel", "2", "2")])
def test_an_ordinary_sell_goes_out_again_after_reconciliation(db, ordinary, ending, first, second):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.on_submit["SPY"] = ending
    dispatch_live_order(db, ordinary("first", qty=first).id, gateway=gateway)
    _reconcile(db, gateway)
    gateway.on_submit["SPY"] = "fill"
    assert dispatch_live_order(db, ordinary("second", qty=second).id, gateway=gateway).status == "filled"
    assert gateway.sent("SPY") == [Decimal(first), Decimal(second)]


def test_two_sells_reserved_before_either_was_sent_do_not_both_go_out(db, ordinary):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    first, second = ordinary("first").id, ordinary("second").id
    dispatch_live_order(db, first, gateway=gateway)
    with pytest.raises(LiveBrokerError, match=SELLS_TWICE):
        dispatch_live_order(db, second, gateway=gateway)
    assert gateway.sent("SPY") == [Decimal("2")]


def test_an_ordinary_sell_does_not_repeat_a_flatten_sell(db, ordinary):
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    _flatten(db, gateway)
    with pytest.raises(LiveBrokerError, match=SELLS_TWICE):
        ordinary("after-flatten")
    assert gateway.sent("SPY") == [Decimal("2")]


def test_an_earlier_sell_blocks_neither_its_own_key_nor_buys_nor_other_symbols(db, ordinary):
    gateway = _reconciled(db, {"SPY": ("2", "100"), "QQQ": ("1", "100")})
    gateway.on_submit["SPY"] = "rest"
    first = dispatch_live_order(db, ordinary("first").id, gateway=gateway)
    assert ordinary("first").id == first.id
    dispatch_live_order(db, ordinary("buy", side="buy", qty="1").id, gateway=gateway)
    dispatch_live_order(db, ordinary("other", symbol="QQQ", qty="1").id, gateway=gateway)
    assert [(row["symbol"], row["side"]) for row in gateway.payloads] == [("SPY", "sell"), ("SPY", "buy"), ("QQQ", "sell")]
