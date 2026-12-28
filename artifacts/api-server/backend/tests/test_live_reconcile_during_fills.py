"""A live reconciliation while orders fill.

Cash, positions, orders and activities are separate requests; a fill can land
between any two of them. Nothing here reaches a broker.
"""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.orm import Session

from app.models import (
    LiveBrokerAccount, LiveBrokerFill, LiveBrokerLedgerEvent, LiveBrokerOrder, StockDatasetSnapshot,
    StockModelRegistry, StrategySignal,
)
from app.services import live_broker
from app.services.live_broker import (
    READING_AGAIN, RECONCILE_LIMIT_SECONDS, RECONCILE_PAUSES, LiveBrokerError, LiveBrokerUnavailable,
    dispatch_live_order, reconcile_live_broker_account,
)
from tests.test_live_flatten_holdings import _crash_before_dispatch, _once_before
from tests.test_live_flatten_order_id import SharedAccount, _ledger
from tests.test_live_flatten_results import (  # noqa: F401 - fixture
    _account, _flatten, _outcomes, _own_order, _reconciled, db, ordinary, stale_symbols,
)
from tests.postgres_support import WAIT_SECONDS, backend_pid, result_or_fail, wait_until_blocked

REQUESTS = ["account", "positions", "orders", "activities"]


def _dropped(db):
    return _last_event(db).payload["dropped_readings"]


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
        assert len(_dropped(db)) == (0 if request_name == "account" else 1)
        reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "reconciled" and _account(db).halt_reason is None and not _dropped(db)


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
                assert (account.status, account.halt_reason) == ("reconciled", READING_AGAIN)
                assert other.query(LiveBrokerFill).count() == 0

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
        with patch.object(live_broker, "RECONCILE_PAUSES", RECONCILE_PAUSES), \
                patch.object(live_broker.time, "sleep") as sleep:
            reconcile_live_broker_account(db, gateway=gateway)
        assert [call.args for call in sleep.call_args_list] == [(0.5,), (1.0,), (2.0,), (3.0,), (4.0,)]
        account, event = _account(db), _last_event(db)
        assert (account.status, account.accounting_review_required) == ("halted", True)
        assert len(event.payload["dropped_readings"]) == 5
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
        assert asked.call_count == 1 and not _dropped(db)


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
        assert _account(db).status == "reconciled" and not _dropped(db)


def test_a_slow_broker_ends_the_readings():
    assert sum(RECONCILE_PAUSES) < RECONCILE_LIMIT_SECONDS <= 30
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        gateway.cash -= 7
        clock = iter([0.0, 9.0, RECONCILE_LIMIT_SECONDS + 1])
        with patch.object(live_broker.time, "monotonic", side_effect=lambda: next(clock)):
            reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "halted" and len(_dropped(db)) == 1


def test_a_failure_after_a_dropped_reading_names_what_did_not_add_up():
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        gateway.cash -= 7
        with patch.object(gateway, "account", side_effect=[gateway.account(), LiveBrokerUnavailable("timed out")]), \
                pytest.raises(LiveBrokerError):
            reconcile_live_broker_account(db, gateway=gateway)
        assert _account(db).status == "halted"
        assert Decimal(_dropped(db)[0]["cash_residual"]) == -7


# --- ordinary orders wait for the booked reading -----------------------------
@pytest.mark.parametrize("step", ["reserve", "dispatch"])
def test_no_ordinary_order_goes_out_between_two_readings(db, ordinary, step):  # noqa: F811
    """Shares sold outside the app, not listed yet: the app must not sell them again."""
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    order = ordinary("early") if step == "dispatch" else None
    gateway.holdings["SPY"][0] -= 2
    gateway.cash += 200
    refused = []

    def between(_):
        with pytest.raises(LiveBrokerError) as error:
            if order is None:
                ordinary("between")
            else:
                dispatch_live_order(db, order.id, gateway=gateway)
        db.rollback()
        refused.append(str(error.value))

    with patch.object(live_broker.time, "sleep", side_effect=between), Session(db.get_bind(), autoflush=False) as other:
        reconcile_live_broker_account(other, gateway=gateway)
    assert refused == [READING_AGAIN] * len(RECONCILE_PAUSES) and not gateway.payloads
    db.expire_all()
    assert _account(db).status == "halted"


def test_a_crash_between_two_readings_keeps_ordinary_orders_out_until_the_next(db, ordinary):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("5", "100")})
    gateway.cash -= 7
    with patch.object(live_broker.time, "sleep", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        reconcile_live_broker_account(db, gateway=gateway)
    with pytest.raises(LiveBrokerError, match=READING_AGAIN):
        ordinary("after")
    db.rollback()
    gateway.cash += 7
    reconcile_live_broker_account(db, gateway=gateway)
    assert ordinary("next").status == "reserved"


def test_the_mark_does_not_replace_the_reason_of_a_halt():
    gateway = SharedAccount({"SPY": ("5", "100")})
    with _ledger(gateway) as db:
        gateway.cash -= 7
        reconcile_live_broker_account(db, gateway=gateway)
        reason = _account(db).halt_reason
        gateway.cash -= 5
        with patch.object(live_broker.time, "sleep", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
            reconcile_live_broker_account(db, gateway=gateway)
        assert (_account(db).status, _account(db).halt_reason) == ("halted", reason)


def test_a_review_waits_for_the_booked_reading(db, ordinary):  # noqa: F811
    """A review of the old difference must not open the account while a new one is being read."""
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.cash -= 7
    reconcile_live_broker_account(db, gateway=gateway)
    gateway.holdings["SPY"][0] -= 2
    gateway.cash += 200
    review = {"actor": "risk-operator", "reason": "Checked against the broker statement"}
    refused = []

    def between(_):
        assert live_broker.live_broker_status(db)["account"]["accounting_review_evidence_digest"] is None
        with pytest.raises(LiveBrokerError, match=READING_AGAIN):
            live_broker.review_live_accounting_residual(
                db, evidence_digest=live_broker._accounting_digest(db, _account(db)), **review)
        db.rollback()
        refused.append(1)

    with patch.object(live_broker.time, "sleep", side_effect=between), Session(db.get_bind(), autoflush=False) as other:
        reconcile_live_broker_account(other, gateway=gateway)
    assert len(refused) == len(RECONCILE_PAUSES)
    db.expire_all()
    # Booked now: the review covers both differences.
    live_broker.review_live_accounting_residual(
        db, evidence_digest=live_broker._accounting_digest(db, _account(db)), **review)
    assert _account(db).status == "reconciled"


def test_an_account_being_read_again_is_not_shown_as_ready(db):  # noqa: F811
    from app.services import live_operations, live_pilot, live_safety

    gateway = _reconciled(db, {"SPY": ("5", "100")})

    def seen():
        with patch.object(live_broker, "live_order_decision", return_value=APPROVED), \
                patch.object(live_pilot.settings, "live_environment_name", _account(db).environment):
            return (live_broker.live_broker_status(db)["orders_allowed"],
                    live_operations._broker(db, datetime.now(timezone.utc))[0]["status"],
                    live_pilot._broker_gate(db)["status"], live_safety._broker_account_gate(db)["status"])

    assert seen() == (True, "healthy", "pass", "pass")
    gateway.cash -= 7
    with patch.object(live_broker.time, "sleep", side_effect=KeyboardInterrupt), pytest.raises(KeyboardInterrupt):
        reconcile_live_broker_account(db, gateway=gateway)
    assert seen() == (False, "degraded", "fail", "fail")


def test_a_reservation_sees_a_mark_set_after_its_session_read_the_account(db, ordinary):  # noqa: F811
    _reconciled(db, {"SPY": ("5", "100")})
    held = _account(db)
    assert held.halt_reason is None
    with Session(db.get_bind()) as other:
        _account(other).halt_reason = READING_AGAIN
        other.commit()
    with pytest.raises(LiveBrokerError, match=READING_AGAIN):
        ordinary("late")


def test_a_flatten_goes_on_between_two_readings():
    gateway = SharedAccount({"AAPL": ("1", "100"), "SPY": ("2", "100")})
    with _ledger(gateway) as db:
        gateway.cash -= 7
        results = []

        def between(_):
            if not results:
                with Session(db.get_bind(), autoflush=False) as other:
                    results.append(_outcomes(_flatten(other, gateway)))

        with patch.object(live_broker.time, "sleep", side_effect=between):
            reconcile_live_broker_account(db, gateway=gateway)
        assert results == [{"AAPL": "sold", "SPY": "sold"}]
        assert _account(db).status == "halted"  # the seven dollars are still missing


# --- a sell on its way to the broker ----------------------------------------
@pytest.mark.parametrize("age, status", [(5, "reconciled"), (-5, "reconciled"), (45, "halted"), (-600, "halted"), (None, "halted")])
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


@pytest.mark.parametrize("answer", ["timed out", "accepted late"])
def test_an_answer_does_not_overwrite_what_a_reconciliation_booked(answer):
    """The sell filled, and a reconciliation found it before its request ended."""
    gateway = SharedAccount({"SPY": ("2", "100")})
    real = gateway.submit_order

    def submit(payload):
        raw = dict(real(payload), status="accepted")
        with Session(db.get_bind(), autoflush=False) as other:
            reconcile_live_broker_account(other, gateway=gateway)
        if answer == "timed out":
            raise LiveBrokerUnavailable("timed out")
        return raw

    with _ledger(gateway) as db:
        with patch.object(gateway, "submit_order", side_effect=submit):
            assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}
        db.expire_all()
        order = db.query(LiveBrokerOrder).one()
        assert (order.status, order.uncertain_submission, _account(db).status) == ("filled", False, "reconciled")


@pytest.mark.parametrize("answer", [
    "sent", "refused", "lost", "cancel sent", "cancel lost", "reading failed"])
def test_every_writer_locks_the_account_before_the_audit_log(db, ordinary, answer):  # noqa: F811
    """In two orders, two answers at the same time could wait for each other."""
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    cancel = answer.startswith("cancel")
    order_id = _own_order(db, gateway, "SPY", "2", "sell") and db.query(LiveBrokerOrder).one().id if cancel \
        else ordinary("one").id
    locks, lock, audit = [], live_broker._locked_account, live_broker.write_audit_log
    failure = {"refused": live_broker.LiveOrderRefused("refused", status_code=422, broker_code=1),
               "lost": LiveBrokerUnavailable("timed out"), "cancel lost": LiveBrokerUnavailable("timed out"),
               "reading failed": LiveBrokerUnavailable("timed out")}.get(answer)
    request = {"lost": "submit_order", "refused": "submit_order", "cancel lost": "cancel_order",
               "reading failed": "orders"}.get(answer)
    with patch.object(live_broker, "_locked_account", side_effect=lambda *a: (locks.append("account"), lock(*a))[1]), \
            patch.object(live_broker, "write_audit_log", side_effect=lambda *a, **k: (locks.append("audit"), audit(*a, **k))[1]):
        if request:
            setattr(gateway, request, Mock(side_effect=failure))
        try:
            if answer == "reading failed":
                reconcile_live_broker_account(db, gateway=gateway)
            elif cancel:
                live_broker.cancel_live_order(db, order_id, actor="operator", reason="stop", gateway=gateway)
            else:
                dispatch_live_order(db, order_id, gateway=gateway)
        except LiveBrokerError:
            assert answer in {"cancel lost", "reading failed"}
    assert locks == (["account"] if answer == "reading failed" else ["account", "audit"])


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


def test_what_is_left_cannot_be_read_but_the_sells_are_still_told():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        with patch.object(live_broker, "_open_buys", side_effect=[[], RuntimeError("database")]):
            result = _flatten(db, gateway)
        assert _outcomes(result) == {"SPY": "sold"} and result["status"] == "halted"
        assert "could not be checked" in result["failures"][0]["error"]


def test_a_confirmed_second_answer_is_used_for_the_sell():
    gateway = SharedAccount({"SPY": ("2", "100")})
    with _ledger(gateway) as db:
        good, short = gateway.positions(), [{"symbol": "SPY", "qty": "1"}]
        with patch.object(gateway, "positions", side_effect=[short, good]) as asked:
            assert _outcomes(_flatten(db, gateway)) == {"SPY": "sold"}
        assert asked.call_count == 2


# --- real row locks -----------------------------------------------------------
APPROVED = {"live_orders_allowed": True, "mode": "approved-live"}


def _reserved_sell(db) -> int:
    db.add(StockDatasetSnapshot(
        snapshot_id="snapshot", dataset_sha256="d" * 64, cutoff_date=date(2026, 9, 15), universe=["SPY"], provider="test",
        feature_config_id="test", horizon_days=1, artifact_path="data", artifact_sha256="a" * 64, metadata_json={}))
    db.flush()  # PostgreSQL enforces the foreign keys
    db.add(StockModelRegistry(run_id="model", snapshot_id="snapshot", manifest_sha256="m" * 64,
                              artifact_path="model", training_metadata={}))
    signal = StrategySignal(
        symbol="SPY", signal_time=datetime(2026, 9, 15), action="sell", probability_up=Decimal("0.5"),
        probability_down=Decimal("0.5"), confidence=Decimal("0.5"), reason="test", features={})
    db.add(signal)
    db.flush()
    order = LiveBrokerOrder(
        account_id=_account(db).id, client_order_id="waiting", idempotency_key="waiting", symbol="SPY", side="sell",
        quantity=Decimal("2"), order_type="limit", time_in_force="day", limit_price=Decimal("100"),
        status="reserved", request_id="waiting", source="strategy", reserved_cash=Decimal("0"),
        risk_decision_id="risk", risk_decision={}, actor="operator",
        model_run_id="model", signal_id=signal.id, reference_price=Decimal("100"),
        reference_observed_at=datetime.now(timezone.utc),
    )
    db.add(order)
    db.commit()
    return order.id


@pytest.mark.postgres
@pytest.mark.parametrize("reading", ["does not add up", "fails"])
def test_a_waiting_order_is_refused_after_a_bad_reading(postgres_schema, reading):
    """A bad reading keeps the account locked until the account is marked or halted.

    An ordinary dispatch that queued on the lock during the reading must find
    that, not a gap after the rollback.
    """
    engine = postgres_schema.engine
    pids, waiting = {}, []

    def dispatch():
        with Session(engine, autoflush=False) as db:
            pids["dispatch"] = backend_pid(db)
            with patch.object(live_broker, "live_order_decision", return_value=APPROVED):
                return dispatch_live_order(db, order_id, gateway=gateway).status

    with Session(engine, autoflush=False) as db, ThreadPoolExecutor(max_workers=1) as pool:
        gateway = _reconciled(db, {"SPY": ("5", "100")})
        order_id = _reserved_sell(db)
        gateway.cash -= 7
        real = gateway.activities

        def activities(*args):
            first = not waiting
            if first:
                waiting.append(pool.submit(dispatch))
                deadline = time.monotonic() + WAIT_SECONDS
                while "dispatch" not in pids:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                wait_until_blocked(postgres_schema.owner, pids["dispatch"])
            if first and reading == "fails":
                raise LiveBrokerUnavailable("timed out")
            return real(*args)

        def refused(why):
            with pytest.raises(LiveBrokerError, match=why):
                result_or_fail(waiting[0], "the waiting dispatch")

        with patch.object(gateway, "activities", side_effect=activities), \
                patch.object(live_broker, "RECONCILE_PAUSES", (0,)), \
                patch.object(live_broker, "time", SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: refused(READING_AGAIN))):
            if reading == "fails":
                with pytest.raises(LiveBrokerError, match="timed out"):
                    reconcile_live_broker_account(db, gateway=gateway)
                refused("no longer authorized")
            else:
                reconcile_live_broker_account(db, gateway=gateway)
        db.expire_all()
        assert _account(db).status == "halted" and not gateway.payloads


@pytest.mark.postgres
def test_a_halt_for_a_lost_answer_is_written_under_the_account_lock(postgres_schema):
    """Without the lock a reconciliation could clear the account between the reading and the write.

    A halt equal to the values read before is not written, so it would be lost.
    """
    engine = postgres_schema.engine
    halt, pids, started = live_broker._halt, {}, []

    def reconcile():
        with Session(engine, autoflush=False) as db:
            pids["reconcile"] = backend_pid(db)
            reconcile_live_broker_account(db, gateway=gateway)

    with Session(engine, autoflush=False) as db, ThreadPoolExecutor(max_workers=1) as pool:
        gateway = _reconciled(db, {"SPY": ("5", "100")})
        order_id = _reserved_sell(db)

        def halting(account, reason):
            if not started:
                started.append(pool.submit(reconcile))
                deadline = time.monotonic() + WAIT_SECONDS
                while "reconcile" not in pids:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                wait_until_blocked(postgres_schema.owner, pids["reconcile"])
            halt(account, reason)

        with patch.object(gateway, "submit_order", side_effect=LiveBrokerUnavailable("timed out")), \
                patch.object(live_broker, "live_order_decision", return_value=APPROVED), \
                patch.object(live_broker, "_halt", side_effect=halting):
            assert dispatch_live_order(db, order_id, gateway=gateway).status == "unknown"
            result_or_fail(started[0], "the reconciliation beside the halt")
        db.expire_all()
        assert _account(db).status == "halted"
