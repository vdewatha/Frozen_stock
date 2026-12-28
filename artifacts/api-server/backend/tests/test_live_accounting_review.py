"""An operator can complete the live accounting review from the status response.

The digest covers what the reviewer confirms. It ignores what moves with the
market, because the account is reconciled every minute while it is halted.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.models import LiveBrokerOrder, LiveSafetyState
from app.services.live_broker import (
    LiveBrokerError,
    _accounting_digest,
    flatten_live_positions,
    live_broker_status,
    review_live_accounting_residual,
)
from tests.test_live_reconcile_unflushed_reads import (  # noqa: F401 - fixture
    FakeGateway, _account, _assert_clear, _assert_halted, _own_order, _reconcile, _start, db,
)


class MovingMarket(FakeGateway):
    """Equity, buying power and prices can move without any trade."""

    price = Decimal("100")

    def account(self):
        moved = self.price * 10
        return {**super().account(), "equity": str(9000 + moved), "buying_power": str(self.cash + moved)}

    def positions(self):
        return [{**row, "current_price": str(self.price), "market_value": str(self.price * Decimal(row["qty"])),
                 "unrealized_pl": str(self.price), "updated_at": f"2026-09-15T15:{int(self.price) % 60:02d}:00Z"}
                for row in super().positions()]


def _pending_digest(db) -> str | None:
    return live_broker_status(db)["account"]["accounting_review_evidence_digest"]


def _submit_review(db, digest: str) -> dict:
    return review_live_accounting_residual(
        db, actor="risk-operator", reason="Checked against the broker statement", evidence_digest=digest)


def _halted_import(db) -> tuple[MovingMarket, str]:
    gateway = MovingMarket(SPY="2")
    _assert_halted(_reconcile(db, gateway), "first import")
    return gateway, _pending_digest(db)


def test_status_digest_completes_the_review_while_the_market_moves(db):
    gateway, digest = _halted_import(db)
    for price in ("101", "99.5"):
        gateway.price = Decimal(price)
        _reconcile(db, gateway)
        assert _pending_digest(db) == digest

    result = _submit_review(db, digest)

    assert result["account"]["accounting_reviewed_by"] == "risk-operator"
    assert result["account"]["accounting_review_digest"] == digest
    _assert_clear(_reconcile(db, gateway))


def test_the_digest_is_only_offered_while_a_review_is_required(db):
    gateway = MovingMarket()
    _assert_clear(_reconcile(db, gateway))
    assert _pending_digest(db) is None
    gateway.holdings["SPY"] = Decimal("2")
    _reconcile(db, gateway)
    digest = _pending_digest(db)
    assert len(digest) == 64
    _submit_review(db, digest)
    assert _pending_digest(db) is None


def test_waiting_does_not_clear_the_review(db):
    gateway, _digest = _halted_import(db)
    for _ in range(3):
        _assert_halted(_reconcile(db, gateway), "Explicit live accounting review is required")


def _dividend(gateway):
    gateway.activity_rows.append({"id": "div-1", "activity_type": "DIV", "symbol": "SPY", "net_amount": "0.00",
                                  "transaction_time": "2026-09-15T15:02:00Z"})


def _external_order(gateway):
    gateway.order_rows.append({"id": "manual-1", "symbol": "SPY", "side": "sell", "qty": "1", "type": "market",
                               "time_in_force": "day", "status": "accepted", "client_order_id": "manual-1"})


def _fill(gateway):
    gateway.fill("SPY", "buy", "1")
    # Keep cash and holdings, so that only the order and the fill are new.
    gateway.cash += 100
    gateway.holdings["SPY"] -= 1


@pytest.mark.parametrize("change", [
    lambda gateway: gateway.holdings.update(SPY=Decimal("3")),
    lambda gateway: gateway.holdings.update(SPY=Decimal("2.000000001")),
    lambda gateway: gateway.holdings.pop("SPY"),
    lambda gateway: gateway.holdings.update(QQQ=Decimal("1")),
    lambda gateway: setattr(gateway, "cash", gateway.cash - Decimal("0.01")),
    _external_order,
    _fill,
    _dividend,
], ids=["quantity", "ninth-decimal", "vanished", "appeared", "cash", "order", "fill", "activity"])
def test_a_real_change_makes_the_digest_stale(db, change):
    gateway, digest = _halted_import(db)
    change(gateway)
    _reconcile(db, gateway)

    with pytest.raises(LiveBrokerError, match="evidence is stale"):
        _submit_review(db, digest)

    assert _account(db).status == "halted"
    assert _pending_digest(db) != digest


def test_a_changed_order_state_makes_the_digest_stale(db):
    # The uncertain outcome is known here only; no broker payload shows it.
    gateway = MovingMarket()
    _reconcile(db, gateway)
    order = _own_order(db, 1, "SPY", "buy", "1", status="reserved")
    gateway.holdings["QQQ"] = Decimal("1")
    _reconcile(db, gateway)
    # Not offered here: the broker does not know the order either.
    digest = _accounting_digest(db, _account(db))
    order.status, order.uncertain_submission = "unknown", True
    db.commit()

    with pytest.raises(LiveBrokerError, match="evidence is stale"):
        _submit_review(db, digest)


def test_flatten_is_possible_after_the_first_import_was_reviewed(db):
    db.add(LiveSafetyState(id=1, mode="canary-live", last_reason="test"))
    db.commit()
    gateway, digest = _halted_import(db)
    sent = []

    def submit(payload):
        sent.append((payload["symbol"], payload["side"], Decimal(str(payload["qty"]))))
        return {"id": "sell-1", "status": "accepted", **payload}

    gateway.submit_order = submit

    def flatten():
        with patch("app.services.live_broker._fresh_market_data", return_value={"status": "pass"}):
            return flatten_live_positions(db, actor="risk-operator", reason="Contain live exposure", gateway=gateway)

    with pytest.raises(LiveBrokerError, match="must be reconciled"):
        flatten()
    db.rollback()
    assert sent == []

    _submit_review(db, digest)
    flatten()

    assert sent == [("SPY", "sell", Decimal("2"))]
    assert db.query(LiveBrokerOrder).one().source == "live_recovery_flatten"


# --- a late fee explains its own cash only ----------------------------------

def _feeless_fill(db, gateway, *, fee: str = "0.50") -> dict:
    number = len(gateway.activity_rows) + 1
    _own_order(db, number, "SPY", "buy", "1", broker_order_id=f"order-{number}")
    gateway.fill("SPY", "buy", "1", commission=None)
    gateway.cash -= Decimal(fee)
    return gateway.activity_rows[-1]


def _assert_needs_review(db, gateway) -> None:
    account = _reconcile(db, gateway)
    assert account.status == "halted"
    assert account.halt_reason
    assert account.accounting_review_required is True
    # Nothing new in the next run does not clear it either.
    assert _reconcile(db, gateway).status == "halted"
    _submit_review(db, _pending_digest(db))
    _assert_clear(_reconcile(db, gateway))


def test_late_fee_does_not_clear_cash_that_vanished_in_between(db):
    gateway = _start(db)
    fill = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    gateway.cash -= 5000
    assert "cash changed without" in _reconcile(db, gateway).halt_reason
    fill["commission"] = "0.50"

    _assert_needs_review(db, gateway)


def test_late_fee_does_not_clear_a_wrong_cash_amount_of_another_fill(db):
    gateway = _start(db)
    fill = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    _own_order(db, 2, "SPY", "buy", "1", broker_order_id="order-2")
    gateway.fill("SPY", "buy", "1")
    gateway.cash -= 5000
    assert "cash does not reconcile" in _reconcile(db, gateway).halt_reason
    fill["commission"] = "0.50"

    _assert_needs_review(db, gateway)


@pytest.mark.parametrize("missing", ["0", "5000"])
def test_late_fees_of_two_runs_clear_only_when_both_are_explained(db, missing):
    gateway = _start(db)
    first = _feeless_fill(db, gateway)
    gateway.cash -= Decimal(missing)
    assert _reconcile(db, gateway).status == "halted"
    second = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    first["commission"] = "0.50"
    account = _reconcile(db, gateway)
    assert account.status == "halted" and account.halt_reason
    second["commission"] = "0.50"

    if missing == "0":
        _assert_clear(_reconcile(db, gateway))
    else:
        _assert_needs_review(db, gateway)


def test_late_fee_does_not_clear_while_another_fee_is_missing(db):
    gateway = _start(db)
    first = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    first["commission"] = "0.50"
    second = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    second["commission"] = "0.50"
    _assert_clear(_reconcile(db, gateway))


def test_late_fee_does_not_clear_while_a_fee_of_a_mixed_run_is_missing(db):
    # Beside a dividend no cash residual is recorded, only the missing fee.
    gateway = _start(db)
    first = _feeless_fill(db, gateway)
    _dividend(gateway)
    assert _reconcile(db, gateway).status == "halted"
    second = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    second["commission"] = "0.50"
    assert _reconcile(db, gateway).status == "halted"
    first["commission"] = "0.50"

    _assert_needs_review(db, gateway)


def test_late_fee_still_clears_after_repeats_and_a_failed_run(db):
    gateway = _start(db)
    fill = _feeless_fill(db, gateway)
    assert _reconcile(db, gateway).status == "halted"
    assert _reconcile(db, gateway).status == "halted"
    with patch.object(gateway, "positions", side_effect=RuntimeError("broker; unavailable")), \
         pytest.raises(LiveBrokerError):
        _reconcile(db, gateway)
    fill["commission"] = "0.50"
    _assert_clear(_reconcile(db, gateway))
