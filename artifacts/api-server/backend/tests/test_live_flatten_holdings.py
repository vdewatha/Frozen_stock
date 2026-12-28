"""An emergency flatten beside a reconciliation, a second ledger or a crash.

Nothing here reaches a broker; see test_live_flatten_order_id.py for the fakes.
"""
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Query, Session

from app.models import LiveBrokerOrder
from app.services import live_broker
from app.services.live_broker import LiveBrokerError, LiveBrokerUnavailable, reconcile_live_broker_account
from tests.test_live_flatten_order_id import SharedAccount, _ledger
from tests.test_live_flatten_results import (  # noqa: F401 - fixture
    _account, _flatten, _outcomes, _own_order, stale_symbols,
)


def _once_before(target, name, action, call=1):
    """Run ``action()`` once, right before the ``call``-th call of ``target.name``."""
    real, calls = getattr(target, name), []

    def wrapped(*args, **kwargs):
        calls.append(name)
        if len(calls) == call:
            action()
        return real(*args, **kwargs)

    return patch.object(target, name, side_effect=wrapped)


def _reconcile_elsewhere(db, gateway):
    with Session(db.get_bind(), autoflush=False) as other:
        reconcile_live_broker_account(other, gateway=gateway)


def _crash_before_dispatch(db, gateway):
    with patch.object(live_broker, "dispatch_live_order", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        _flatten(db, gateway)
    db.rollback()
    return db.query(LiveBrokerOrder).filter_by(status="reserved").one().id


# --- a reservation is not a lost order --------------------------------------
def test_a_reconciliation_during_the_flatten_does_not_stop_it():
    gateway = SharedAccount({"AAPL": ("1", "100"), "MSFT": ("3", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        with _once_before(live_broker, "dispatch_live_order", lambda: _reconcile_elsewhere(db, gateway)):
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


@pytest.mark.parametrize("change", [
    {"source": "live_control_room"}, {"status": "submitting"},
    {"submission_attempted_at": datetime.now(timezone.utc)},
])
def test_any_other_order_the_broker_does_not_know_still_halts(change):
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        db.query(LiveBrokerOrder).filter_by(id=_crash_before_dispatch(db, gateway)).update(change)
        db.commit()
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "halted" and "were not found" in _account(db).halt_reason


def test_a_left_reservation_is_released_even_when_its_symbol_is_gone():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        left = _crash_before_dispatch(db, gateway)
        _own_order(db, gateway, "SPY", "2", "sell")
        gateway.fill("sell-SPY", "2")
        reconcile_live_broker_account(db, gateway=gateway)
        assert _flatten(db, gateway)["status"] == "flattened"
        assert db.get(LiveBrokerOrder, left).status == "canceled"


@pytest.mark.parametrize("call", [1, 2])
def test_a_second_click_while_the_broker_is_asked_does_not_stop_the_sell(call):
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        clicks = []

        def click():
            with Session(db.get_bind(), autoflush=False) as other:
                clicks.append(_flatten(other, gateway))

        with _once_before(gateway, "positions", click, call):
            clicks.append(_flatten(db, gateway))
        assert "canceled" not in {row.status for row in db.query(LiveBrokerOrder)}
        assert _outcomes(clicks[0]) == {"AAPL": "sold", "SPY": "sold"}
    assert sorted(row["symbol"] for row in gateway.payloads) == ["AAPL", "SPY"]


def test_a_sell_another_flatten_released_is_not_called_a_broker_answer():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        def release():
            order = db.query(LiveBrokerOrder).filter_by(status="reserved").one()
            live_broker._release_unsent_flatten(db, order.id, "test")

        with _once_before(live_broker, "dispatch_live_order", release):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "not_sold"}
        assert "another flatten released this sell" in result["positions"][0]["reason"]


# --- the holdings are read right before the sell -----------------------------
def test_shares_sold_elsewhere_during_the_flatten_are_not_sold_again():
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as first, _ledger(gateway) as second:
        def sell_spy():
            first.query(live_broker.LiveBrokerPosition).filter_by(symbol="AAPL").delete()
            _flatten(first, gateway)

        with _once_before(live_broker, "dispatch_live_order", sell_spy):
            result = _flatten(second, gateway)
        assert _outcomes(result) == {"AAPL": "sold", "SPY": "not_sold"} and result["status"] == "halted"
    assert len(gateway.payloads) == 2 and gateway.holdings["SPY"][0] == 0


def test_a_left_reservation_sent_through_the_order_route_is_checked_too():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as first, _ledger(gateway) as second:
        left = _crash_before_dispatch(second, gateway)
        assert _outcomes(_flatten(first, gateway)) == {"SPY": "sold"}
        with pytest.raises(LiveBrokerError, match="0 shares free to sell"):
            live_broker.dispatch_live_order(second, left, gateway=gateway)
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


def test_no_lock_is_held_while_the_broker_is_asked():
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        positions, open_transactions = gateway.positions, []

        def asked():
            open_transactions.append(db.in_transaction())
            return positions()

        with patch.object(gateway, "positions", side_effect=asked):
            assert _outcomes(_flatten(db, gateway)) == {"AAPL": "sold", "SPY": "sold"}
        # Once at the start, which also serves the first sell, and once for the second.
        assert open_transactions == [False, False]


@pytest.mark.parametrize("sold_elsewhere", [False, True])
def test_an_answer_that_grew_old_during_the_checks_is_asked_for_again(sold_elsewhere):
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as first, _ledger(gateway) as second:
        clock = [0.0]

        def slow_checks():
            clock[0] += live_broker.MAX_HOLDINGS_AGE_SECONDS + 1
            if sold_elsewhere:
                _flatten(first, gateway)

        with patch.object(live_broker.time, "monotonic", side_effect=lambda: clock[0]), \
                _once_before(live_broker, "live_order_decision", slow_checks):
            result = _flatten(second, gateway)
        assert _outcomes(result) == {"SPY": "not_sold" if sold_elsewhere else "sold"}, result
    assert len(gateway.payloads) == 1 and gateway.holdings["SPY"][0] == 0


@pytest.mark.parametrize("readable", [True, False])
def test_checks_that_are_always_slow_do_not_stop_the_sells(readable):
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        clock, real, positions = [0.0], live_broker.live_order_decision, gateway.positions

        def slow(session):
            clock[0] += live_broker.MAX_HOLDINGS_AGE_SECONDS + 1
            if not readable:
                gateway.positions = lambda: None
            return real(session)

        with patch.object(live_broker.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(live_broker.time, "sleep"), \
                patch.object(live_broker, "live_order_decision", side_effect=slow):
            result = _flatten(db, gateway)
        gateway.positions = positions
        assert _outcomes(result) == dict.fromkeys(["AAPL", "SPY"], "sold" if readable else "not_sold"), result
        assert len(gateway.payloads) == (2 if readable else 0)
        assert _account(db).status == "reconciled"
        assert db.query(LiveBrokerOrder).filter_by(status="reserved").count() == 0


def test_a_buy_booked_after_the_answer_does_not_stop_the_sell():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        buy = _own_order(db, gateway, "SPY", "3", "buy")

        def booked():
            gateway.fill(buy, "3")
            _reconcile_elsewhere(db, gateway)

        with _once_before(live_broker, "_flatten_position", booked):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "sold"}, result
        assert gateway.sent("SPY") == [Decimal("5")]
    assert gateway.holdings["SPY"][0] == 0


def test_one_failed_reading_is_repeated():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        refused = LiveBrokerUnavailable("HTTP 429", status_code=429)
        with patch.object(live_broker.time, "sleep"), \
                patch.object(gateway, "positions", side_effect=[refused, gateway.positions()]):
            assert _flatten(db, gateway)["status"] == "flattened"


def test_a_reading_that_timed_out_is_not_repeated():
    gateway, clock = SharedAccount({}), [0.0]

    def timeout():
        clock[0] += 20
        raise LiveBrokerUnavailable("timed out")

    with patch.object(live_broker.time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(gateway, "positions", side_effect=timeout) as asked, pytest.raises(LiveBrokerError):
        live_broker._broker_holdings(gateway)
    assert asked.call_count == 1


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


@pytest.mark.parametrize("filled, status", [("4", "halted"), (None, "flattened")])
def test_a_buy_that_closes_during_the_flatten_counts_only_if_it_filled(filled, status):
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        gateway.holdings["AMD"] = [Decimal("0"), "100"]
        buy = _own_order(db, gateway, "AMD", "4", "buy")
        reconcile_live_broker_account(db, gateway=gateway)

        def close():
            gateway.fill(buy, filled) if filled else gateway.cancel_order(buy)
            _reconcile_elsewhere(db, gateway)

        with _once_before(live_broker, "dispatch_live_order", close, 2):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"AAPL": "sold", "SPY": "sold"}
        assert result["status"] == status, result
        assert ["filled during the flatten" in row["error"] for row in result["failures"]] == [True] * bool(filled)


def test_a_buy_that_was_never_sent_does_not_count():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        order = db.get(LiveBrokerOrder, _crash_before_dispatch(db, gateway))
        order.source, order.side = "live_control_room", "buy"
        db.commit()
        assert _flatten(db, gateway)["status"] == "flattened"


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


# --- a request that waited for the order's lock --------------------------------
@pytest.mark.parametrize("source", ["live_control_room", live_broker.FLATTEN_SOURCE])
@pytest.mark.parametrize("meanwhile", ["canceled", "filled"])
def test_an_order_another_request_closed_meanwhile_is_not_sent(source, meanwhile):
    gateway = SharedAccount({"SPY": ("2", "100")})
    allowed = {"live_orders_allowed": True, "mode": "approved-live", "gates": {}}
    with _ledger(gateway) as db:
        order_id = _crash_before_dispatch(db, gateway)
        db.query(LiveBrokerOrder).filter_by(id=order_id).update({"source": source})
        db.commit()
        # The route's session already holds the order as reserved.
        held = db.get(LiveBrokerOrder, order_id)
        assert held.status == "reserved"
        real, done = Query.with_for_update, []

        def locked(query, *args, **kwargs):
            if not done and query.session is db:
                done.append(1)
                with Session(db.get_bind(), autoflush=False) as other:
                    other.query(LiveBrokerOrder).filter_by(id=order_id).update({"status": meanwhile})
                    other.commit()
            return real(query, *args, **kwargs)

        with patch.object(live_broker, "live_order_decision", return_value=allowed), \
                patch.object(live_broker, "_live_risk_gate", return_value={"status": "pass"}), \
                patch.object(live_broker, "_model_is_eligible", return_value=True), \
                patch.object(Query, "with_for_update", locked):
            order = live_broker.dispatch_live_order(db, order_id, gateway=gateway)
        assert done and order.status == meanwhile
        assert gateway.payloads == [] and _account(db).status == "reconciled"
