"""A live reconciliation while orders fill.

Cash, positions, orders and activities are separate requests; a fill can land
between any two of them. Nothing here reaches a broker.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from app.models import LiveBrokerAccount, LiveBrokerFill, LiveBrokerLedgerEvent, LiveBrokerOrder
from app.services import live_broker
from app.services.live_broker import LiveBrokerError, LiveBrokerUnavailable, reconcile_live_broker_account
from tests.test_live_flatten_holdings import _crash_before_dispatch, _once_before
from tests.test_live_flatten_order_id import SharedAccount, _ledger
from tests.test_live_flatten_results import (  # noqa: F401 - fixture
    _account, _flatten, _outcomes, _own_order, stale_symbols,
)

REQUESTS = ["account", "positions", "orders", "activities"]


def _last_event(db):
    return db.query(LiveBrokerLedgerEvent).filter_by(event_type="reconcile").order_by(LiveBrokerLedgerEvent.id.desc()).first()


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("request_name", REQUESTS)
def test_a_fill_between_two_requests_does_not_halt_the_account(request_name, side):
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        order = _own_order(db, gateway, "SPY", "2", side)
        with _once_before(gateway, request_name, lambda: gateway.fill(order, "2")):
            reconcile_live_broker_account(db, gateway=gateway)
        account = _account(db)
        assert account.status == "reconciled" and not account.accounting_review_required, account.halt_reason
        assert db.query(LiveBrokerFill).count() == 1
        # Before the first request the fill shows in every answer.
        assert _last_event(db).payload["readings"] == (1 if request_name == "account" else 2)
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled" and _last_event(db).payload["readings"] == 1


def test_a_dropped_reading_leaves_nothing_behind_and_holds_no_lock():
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        order = _own_order(db, gateway, "SPY", "2", "sell")
        before = (db.query(LiveBrokerLedgerEvent).count(), _account(db).cash, _account(db).last_reconciled_at)
        db.commit()
        seen = []

        def paused(_):
            assert not db.in_transaction()
            with Session(db.get_bind(), autoflush=False) as other:
                account = other.query(LiveBrokerAccount).one()
                seen.append((other.query(LiveBrokerLedgerEvent).count(), account.cash, account.last_reconciled_at))
                assert account.status == "reconciled" and other.query(LiveBrokerFill).count() == 0

        with patch.object(live_broker.time, "sleep", side_effect=paused), \
                _once_before(gateway, "activities", lambda: gateway.fill(order, "2")):
            reconcile_live_broker_account(db, gateway=gateway)
        assert seen == [before]


@pytest.mark.parametrize("shift", ["cash", "shares"])
def test_a_difference_that_stays_still_halts_and_needs_a_review(shift):
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        if shift == "cash":
            gateway.cash -= 7
        else:
            gateway.holdings["SPY"][0] -= 1
        with patch.object(live_broker, "RECONCILE_PAUSES", (0.5, 1.0, 2.0)), \
                patch.object(live_broker.time, "sleep") as sleep:
            reconcile_live_broker_account(db, gateway=gateway)
        assert [call.args for call in sleep.call_args_list] == [(0.5,), (1.0,), (2.0,)]
        account, event = _account(db), _last_event(db)
        assert (account.status, account.accounting_review_required) == ("halted", True)
        assert event.payload["readings"] == 4
        if shift == "cash":
            assert Decimal(event.payload["cash_residual"]) == -7
        else:
            assert event.payload["quantity_residual"].keys() == {"SPY"}
        # Reading again never clears it.
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "halted" and _account(db).accounting_review_required


def test_a_real_difference_is_found_beside_a_fill():
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        order = _own_order(db, gateway, "SPY", "2", "sell")

        def fill():
            gateway.fill(order, "2")
            gateway.cash -= 7

        with _once_before(gateway, "activities", fill):
            reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "halted"
        assert Decimal(_last_event(db).payload["cash_residual"]) == -7


def test_the_first_import_is_read_once():
    gateway = SharedAccount({"SPY": ("5", "100")})
    with patch.object(gateway, "account", side_effect=gateway.account) as asked, _ledger(gateway) as db:
        assert asked.call_count == 1 and _last_event(db).payload["readings"] == 1


def test_a_failing_request_still_halts_at_once():
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        with patch.object(gateway, "orders", side_effect=LiveBrokerUnavailable("timed out")) as asked, \
                pytest.raises(LiveBrokerError):
            reconcile_live_broker_account(db, gateway=gateway)
        assert asked.call_count == 1 and _account(db).status == "halted"


def test_the_account_is_read_afresh_after_waiting_for_its_lock():
    """The job's session has seen the account before another reconciliation booked a fill."""
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        order = _own_order(db, gateway, "SPY", "2", "sell")
        held = _account(db)
        assert held.cash == 10000
        gateway.fill(order, "2")
        with Session(db.get_bind(), autoflush=False) as other:
            reconcile_live_broker_account(other, gateway=gateway)
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled" and _last_event(db).payload["readings"] == 1


# --- a sell on its way to the broker ----------------------------------------
@pytest.mark.parametrize("age, status", [(5, "reconciled"), (45, "halted"), (None, "halted")])
def test_an_order_on_its_way_is_not_lost_until_its_request_has_ended(age, status):
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        order = db.get(LiveBrokerOrder, _crash_before_dispatch(db, gateway))
        order.status = "submitting"
        order.submission_attempted_at = age and datetime.now(timezone.utc) - timedelta(seconds=age)
        client_id = order.client_order_id
        db.commit()
        reconcile_live_broker_account(db, gateway=gateway)
        payload = _last_event(db).payload
        assert _account(db).status == status, _account(db).halt_reason
        assert payload["orders_in_flight"] == ([client_id] if status == "reconciled" else [])
        assert payload["orders_not_found"] == ([] if status == "reconciled" else [client_id])


@pytest.mark.parametrize("call", [1, 2])
def test_a_flatten_goes_on_beside_a_reconciliation_while_its_sell_is_sent(call):
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        def reconcile():
            with Session(db.get_bind(), autoflush=False) as other:
                reconcile_live_broker_account(other, gateway=gateway)

        with _once_before(gateway, "submit_order", reconcile, call):
            result = _flatten(db, gateway)
        assert result["status"] == "flattened" and _outcomes(result) == {"AAPL": "sold", "SPY": "sold"}, result
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled", _account(db).halt_reason


# --- one failure does not stop the flatten -----------------------------------
def test_a_leftover_that_cannot_be_released_blocks_only_its_own_symbol():
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        left = _crash_before_dispatch(db, gateway)
        symbol = db.get(LiveBrokerOrder, left).symbol
        with patch.object(live_broker, "_release_unsent_flatten", side_effect=RuntimeError("database")):
            result = _flatten(db, gateway)
        other = ({"AAPL", "SPY"} - {symbol}).pop()
        assert _outcomes(result) == {symbol: "unknown", other: "sold"} and result["status"] == "halted"
        db.rollback()


def test_open_buys_that_cannot_be_read_do_not_stop_the_sells():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        with patch.object(live_broker, "_open_buys", side_effect=[RuntimeError("database"), []]):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "sold"} and result["status"] == "halted"
        assert "open buys could not be read" in result["failures"][0]["error"]


def test_a_confirmed_second_answer_is_used_for_the_sell():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        good, short = gateway.positions(), [{"symbol": "SPY", "qty": "1"}]
        with patch.object(gateway, "positions", side_effect=[short, good]) as asked:
            assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}
        assert asked.call_count == 2
