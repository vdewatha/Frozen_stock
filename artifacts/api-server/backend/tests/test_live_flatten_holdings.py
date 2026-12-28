"""An emergency flatten beside a reconciliation, a second ledger or a crash.

Nothing here reaches a broker; see test_live_flatten_order_id.py for the fakes.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app.models import LiveBrokerOrder
from app.services import live_broker
from app.services.live_broker import LiveBrokerError, LiveBrokerUnavailable, reconcile_live_broker_account
from tests.test_live_flatten_order_id import SharedAccount, _ledger
from tests.test_live_flatten_results import (  # noqa: F401 - fixture
    _account, _flatten, _outcomes, stale_symbols,
)


def _before_dispatch(action):
    """Run ``action(db)`` once, between a saved reservation and its dispatch."""
    real, calls = live_broker.dispatch_live_order, []

    def dispatch(db, order_id, gateway=None):
        if not calls:
            calls.append(order_id)
            action(db)
        return real(db, order_id, gateway=gateway)

    return patch.object(live_broker, "dispatch_live_order", side_effect=dispatch)


def _crash_before_dispatch(db, gateway):
    with patch.object(live_broker, "dispatch_live_order", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        _flatten(db, gateway)
    db.rollback()
    return db.query(LiveBrokerOrder).filter_by(status="reserved").one().id


# --- a reservation is not a lost order --------------------------------------
def test_a_reconciliation_during_the_flatten_does_not_stop_it():
    gateway = SharedAccount({"AAPL": ("1", "100"), "MSFT": ("3", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        def reconcile(_):
            with Session(db.get_bind(), autoflush=False) as other:
                reconcile_live_broker_account(other, gateway=gateway)

        with _before_dispatch(reconcile):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"AAPL": "sold", "MSFT": "sold", "SPY": "sold"}, result
        assert result["status"] == "flattened"
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled", _account(db).halt_reason


def test_a_crash_before_sending_does_not_block_the_next_flatten():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        left = _crash_before_dispatch(db, gateway)
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled", _account(db).halt_reason
        assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}
        assert db.get(LiveBrokerOrder, left).status == "canceled"
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


@pytest.mark.parametrize("change", [{"source": "live_control_room"}, {"status": "submitting"}])
def test_any_other_order_the_broker_does_not_know_still_halts(change):
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        db.query(LiveBrokerOrder).filter_by(id=_crash_before_dispatch(db, gateway)).update(change)
        db.commit()
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "halted" and "were not found" in _account(db).halt_reason


# --- the holdings are read right before the sell -----------------------------
def test_shares_sold_after_the_reservation_are_not_sold_again():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as first, _ledger(gateway) as second:
        with _before_dispatch(lambda _: _flatten(first, gateway)):
            result = _flatten(second, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"} and result["status"] == "halted"
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


def test_a_left_reservation_sent_through_the_order_route_is_checked_too():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as first, _ledger(gateway) as second:
        left = _crash_before_dispatch(second, gateway)
        assert _outcomes(_flatten(first, gateway)) == {"SPY": "sold"}
        with pytest.raises(LiveBrokerError, match="0 shares free to sell"):
            live_broker.dispatch_live_order(second, left, gateway=gateway)
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


def test_no_lock_is_held_while_the_broker_is_asked():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        positions, open_transactions = gateway.positions, []

        def asked():
            open_transactions.append(db.in_transaction())
            return positions()

        with patch.object(gateway, "positions", side_effect=asked):
            assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}
        assert open_transactions == [False, False]


def test_an_answer_that_grew_old_waiting_for_the_account_is_asked_for_again():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        left = _crash_before_dispatch(db, gateway)
        with patch.object(gateway, "positions", side_effect=gateway.positions) as asked:
            with patch.object(live_broker.time, "monotonic", side_effect=[0, 0, 9, 10, 10, 11]):
                assert live_broker.dispatch_live_order(db, left, gateway=gateway).status == "filled"
        assert asked.call_count == 2


def test_nothing_is_sent_on_an_answer_that_is_never_current():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db, patch.object(live_broker, "MAX_HOLDINGS_AGE_SECONDS", -1):
        result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"}
        assert "stayed busy" in result["positions"][0]["reason"]
        assert _account(db).status == "reconciled" and gateway.payloads == []


def test_one_failed_reading_is_repeated():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        good = gateway.positions()
        refused = LiveBrokerUnavailable("HTTP 429", status_code=429)
        with patch.object(live_broker.time, "sleep"), \
                patch.object(gateway, "positions", side_effect=[refused, good, refused, good]):
            assert _flatten(db, gateway)["status"] == "flattened"


@pytest.mark.parametrize("row", [
    {"qty": "Infinity"}, {"qty": "2", "qty_available": "NaN"}, {"qty": "-2"}, {"qty": "2", "side": "short"}, {"qty": None},
])
def test_an_odd_holding_sells_nothing(row):
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        with patch.object(live_broker.time, "sleep"), \
                patch.object(gateway, "positions", return_value=[{"symbol": "SPY"} | row]):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"} and result["status"] == "halted"
    assert gateway.payloads == []


# --- "flattened" means nothing is left ----------------------------------------
@pytest.mark.parametrize("ledger", [{"SPY": ("2", "100")}, {}])
def test_shares_the_ledger_does_not_hold_are_named(ledger):
    gateway = SharedAccount(ledger)
    with _ledger(gateway) as db:
        for symbol, quantity in (("SPY", "3"), ("QQQ", "4")):
            gateway.holdings.setdefault(symbol, [Decimal("0"), "100"])[0] += Decimal(quantity)
        result = _flatten(db, gateway)
        assert result["status"] == "halted"
        assert {row["symbol"]: row["error"].split(" more")[0] for row in result["failures"]} == {
            "SPY": "the broker held 3", "QQQ": "the broker held 4"}
        assert _outcomes(result) == ({"SPY": "sold"} if ledger else {})


def test_a_short_position_is_not_called_flat():
    gateway = SharedAccount({})
    with _ledger(gateway) as db:
        gateway.holdings["SPY"] = [Decimal("-2"), "100"]
        result = _flatten(db, gateway)
        assert result["status"] == "halted" and "short position" in result["failures"][0]["error"]
    assert gateway.payloads == []


def test_an_account_whose_holdings_cannot_be_read_is_not_called_flat():
    gateway = SharedAccount({})
    with _ledger(gateway) as db:
        with patch.object(live_broker.time, "sleep"), \
                patch.object(gateway, "positions", side_effect=LiveBrokerUnavailable("timed out")):
            result = _flatten(db, gateway)
        assert result["status"] == "halted" and "could not be read" in result["failures"][0]["error"]
        assert _flatten(db, gateway)["status"] == "flattened"


@pytest.mark.parametrize("held, sold", [
    ("2.000000006", "2.00000000"), ("0.123456789", "0.12345678"), ("0.123456781", "0.12345678"),
])
def test_a_ninth_decimal_does_not_block_the_sell(held, sold):
    gateway = SharedAccount({"SPY": (held, "100")})
    with _ledger(gateway) as db:
        assert _flatten(db, gateway)["status"] == "flattened"
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled", _account(db).halt_reason
        # Less than an order can hold is left; it is no reason to fail for ever.
        result = _flatten(db, gateway)
        assert (result["status"], result["positions"]) == ("flattened", [])
    assert [row["qty"] for row in gateway.payloads] == [sold]
