"""Every live writer locks the account first: before an order and before the audit log.

Otherwise two writers can wait for each other. PostgreSQL then ends one
of them: an emergency flatten that sells nothing, or an accepted order that is
stored as unknown. Nothing here reaches a broker.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import LiveBrokerAccount, LiveBrokerLedgerEvent, LiveBrokerOrder, LiveSafetyState
from app.services import audit, live_broker, live_safety
from app.services.live_broker import (
    UNCERTAIN_SUBMISSION_REASON, LiveBrokerError, LiveBrokerUnavailable, LiveOrderRefused, cancel_live_order,
    dispatch_live_order, reconcile_live_broker_account,
)
from tests.postgres_support import WAIT_SECONDS, backend_pid, result_or_fail, wait_until_blocking
from tests.test_live_flatten_holdings import _crash_before_dispatch
from tests.test_live_flatten_results import (  # noqa: F401 - fixtures
    _account, _flatten, _outcomes, _own_order, _reconciled, db, ordinary, stale_symbols,
)
from tests.test_live_reconcile_during_fills import APPROVED, _reserved_sell

REFUSED = LiveOrderRefused("refused", status_code=422, broker_code=1)
LOST = LiveBrokerUnavailable("timed out")


@pytest.fixture
def locks(db, monkeypatch):  # noqa: F811
    """The locks in the order taken. Fails if one was held before the account, or an order without it."""
    held, seen, wrong = [], [], []

    def take(name):
        if name in held:
            return
        # Collected, because the code under test catches errors.
        if (name == "account" and held) or (name == "order" and "account" not in held):
            wrong.append(f"{name} was taken after {held or 'nothing'}")
        held.append(name)
        seen.append(name)

    @event.listens_for(db, "do_orm_execute")
    def _query(state):
        if getattr(state.statement, "_for_update_arg", None) is not None and state.bind_mapper is not None:
            name = {LiveBrokerAccount: "account", LiveBrokerOrder: "order"}.get(state.bind_mapper.class_)
            if name:
                take(name)

    @event.listens_for(db, "before_flush")
    def _write(session, *_):
        changed = [row for row in session.dirty if session.is_modified(row)]
        # Read without its lock, the account could have changed since.
        if any(isinstance(row, LiveBrokerAccount) for row in changed) and "account" not in held:
            wrong.append("the account was changed without its lock")
        # The foreign key of a new row locks its account too.
        if any(getattr(row, "account_id", None) for row in session.new):
            take("account")
        if any(isinstance(row, LiveBrokerOrder) for row in changed):
            take("order")

    @event.listens_for(db, "after_transaction_end")
    def _end(_, transaction):
        if transaction.parent is None:
            held.clear()

    monkeypatch.setattr(audit, "lock_audit_chain", lambda _: take("audit"))
    yield seen
    assert not wrong


def _cancel(db, gateway, order_id):  # noqa: F811
    return cancel_live_order(db, order_id, actor="operator", reason="stop", gateway=gateway)


@pytest.mark.parametrize("answer", [None, REFUSED, LOST], ids=["sent", "refused", "lost"])
def test_an_order_and_its_answer(db, ordinary, locks, answer):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    del locks[:]
    order_id = ordinary("one").id
    with patch.object(gateway, "submit_order", **({"side_effect": answer} if answer else {"wraps": gateway.submit_order})):
        dispatch_live_order(db, order_id, gateway=gateway)
    assert locks == ["account", "audit", "account", "order", "account", "audit", "order"]  # reserve, send, answer


@pytest.mark.parametrize("answer", [None, LOST], ids=["sent", "lost"])
def test_a_cancellation(db, locks, answer):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    _own_order(db, gateway, "SPY", "2", "sell")
    order_id = db.query(LiveBrokerOrder.id).scalar()
    db.commit()
    del locks[:]
    with patch.object(gateway, "cancel_order", side_effect=answer):
        if answer:
            with pytest.raises(LiveBrokerError, match="uncertain"):
                _cancel(db, gateway, order_id)
        else:
            _cancel(db, gateway, order_id)
    assert locks == ["account", "order", "account", "audit"]


def test_a_cancellation_before_the_order_is_sent(db, ordinary, locks):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    order_id = ordinary("one").id
    assert _cancel(db, gateway, order_id).status == "canceled"
    # Seen again, both leave no lock behind.
    assert dispatch_live_order(db, order_id, gateway=gateway).status == "canceled" and not gateway.payloads


@pytest.mark.parametrize("reading", ["booked", "does not add up", "fails"])
def test_a_reconciliation_and_its_review(db, locks, reading):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("5", "100")})
    gateway.fill(_own_order(db, gateway, "SPY", "2", "sell"), "1")  # the order row changes
    if reading == "does not add up":
        gateway.cash -= 7
    if reading == "fails":
        with patch.object(gateway, "activities", side_effect=LOST), pytest.raises(LiveBrokerError):
            reconcile_live_broker_account(db, gateway=gateway)
    reconcile_live_broker_account(db, gateway=gateway)
    if reading == "does not add up":
        live_broker.review_live_accounting_residual(
            db, actor="risk-operator", reason="Checked against the broker statement",
            evidence_digest=live_broker._accounting_digest(db, _account(db)))
    assert _account(db).status == "reconciled", _account(db).halt_reason


def test_an_order_declared_never_received(db, ordinary, locks):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    order_id = ordinary("one").id
    with patch.object(gateway, "submit_order", side_effect=LOST):
        dispatch_live_order(db, order_id, gateway=gateway)
    db.query(LiveBrokerAccount).with_for_update().one()
    db.get(LiveBrokerOrder, order_id).submission_attempted_at = datetime.now(timezone.utc) - timedelta(hours=1)
    db.commit()
    reconcile_live_broker_account(db, gateway=gateway)
    order = live_broker.settle_unreceived_live_order(
        db, order_id, actor="risk-operator", secondary_actor="second-admin", reason="Broker support confirmed it", gateway=gateway)
    assert order.status == "rejected"


def test_a_missing_order_is_an_answer(db):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    with pytest.raises(LiveBrokerError, match="does not exist"):
        _cancel(db, gateway, 999)


@pytest.mark.parametrize("mode", ["canary-live", "approved-live", "emergency-stop"])
def test_a_flatten(db, locks, mode):  # noqa: F811
    """It writes the emergency stop to the audit log before it asks for the account."""
    gateway = _reconciled(db, {"AAPL": ("1", "100"), "SPY": ("2", "100")})
    _crash_before_dispatch(db, gateway)  # leaves an unsent sell to release
    db.get(LiveSafetyState, 1).mode = mode
    db.commit()
    del locks[:]
    assert _outcomes(_flatten(db, gateway)) == {"AAPL": "sold", "SPY": "sold"}
    assert locks[:2] == (["account", "account"] if mode == "emergency-stop" else ["audit", "account"])


def test_a_flatten_that_cannot_sell_still_stops_live_trading(db):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    gateway.cash -= 7
    reconcile_live_broker_account(db, gateway=gateway)
    with pytest.raises(LiveBrokerError, match="must be reconciled"):
        _flatten(db, gateway)
    db.rollback()  # as when the request ends
    assert db.get(LiveSafetyState, 1).mode == "emergency-stop" and not gateway.payloads


# --- a refusal is an answer like the others ----------------------------------
def test_a_refusal_does_not_overwrite_what_a_reconciliation_booked(db, ordinary):  # noqa: F811
    """The broker refuses an order it also reports as filled: keep the fill, and halt."""
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    order_id, real = ordinary("one").id, gateway.submit_order

    def submit(payload):
        real(payload)
        with Session(db.get_bind(), autoflush=False) as other:
            reconcile_live_broker_account(other, gateway=gateway)
            assert _account(other).status == "reconciled"
        raise REFUSED

    with patch.object(gateway, "submit_order", side_effect=submit):
        assert dispatch_live_order(db, order_id, gateway=gateway).status == "filled"
    assert (_account(db).status, _account(db).halt_reason) == ("halted", UNCERTAIN_SUBMISSION_REASON)
    told = db.query(LiveBrokerLedgerEvent).filter_by(event_type="order_submission").one()
    assert (told.status, told.payload["broker_code"]) == ("filled", 1) and "also reports as filled" in told.reason
    reconcile_live_broker_account(db, gateway=gateway)
    assert _account(db).status == "reconciled", _account(db).halt_reason


def test_a_sell_after_a_refused_one_waits_for_a_newer_reading(db, ordinary):  # noqa: F811
    """A reading taken while the refused sell was on its way does not count."""
    gateway = _reconciled(db, {"SPY": ("2", "100")})
    order_id = ordinary("one").id

    def submit(_):
        with Session(db.get_bind(), autoflush=False) as other:
            reconcile_live_broker_account(other, gateway=gateway)
            assert _account(other).status == "reconciled"
        raise REFUSED

    with patch.object(gateway, "submit_order", side_effect=submit):
        assert dispatch_live_order(db, order_id, gateway=gateway).status == "rejected"
    with pytest.raises(LiveBrokerError, match="were not read again"):
        ordinary("two")
    reconcile_live_broker_account(db, gateway=gateway)
    assert ordinary("three").status == "reserved"


# --- an error of the database during a reading -------------------------------
@pytest.mark.parametrize("error", [None, RuntimeError("in the flush")], ids=["constraint", "other"])
def test_a_reading_that_breaks_off_in_a_write_halts_the_account(db, locks, error):  # noqa: F811
    gateway = _reconciled(db, {"SPY": ("5", "100")})
    before = (_account(db).cash, _account(db).last_reconciled_at)
    gateway.cash -= 7
    upsert = live_broker._upsert_positions

    def broken(session, account, *args):
        upsert(session, account, *args)
        if error:
            event.listen(session, "after_flush", _raise, once=True)
        else:
            session.add(LiveBrokerOrder(account_id=account.id))  # required columns are missing
        session.flush()

    def _raise(*_):
        raise error

    with patch.object(live_broker, "_upsert_positions", side_effect=broken), pytest.raises(LiveBrokerError):
        reconcile_live_broker_account(db, gateway=gateway)
    assert _account(db).status == "halted" and _account(db).halt_reason.startswith(live_broker.RECONCILIATION_FAILED)
    assert (_account(db).cash, _account(db).last_reconciled_at) == before
    gateway.cash += 7
    reconcile_live_broker_account(db, gateway=gateway)
    assert _account(db).status == "reconciled", _account(db).halt_reason


def test_a_reading_that_loses_the_database_starts_a_new_transaction(db, locks):  # noqa: F811
    """A savepoint cannot be returned to on a connection that is gone."""
    gateway = _reconciled(db, {"SPY": ("5", "100")})
    lost = OperationalError("SELECT", {}, Exception("the connection was closed"))
    with patch.object(live_broker, "_split_evidence", side_effect=lost), \
            patch.object(db, "rollback", wraps=db.rollback) as rollback, pytest.raises(LiveBrokerError):
        reconcile_live_broker_account(db, gateway=gateway)
    assert rollback.called and _account(db).status == "halted"


# --- real locks ---------------------------------------------------------------
@pytest.mark.postgres
@pytest.mark.parametrize("request_name", ["submit_order", "cancel_order"])
def test_a_flatten_beside_an_answer(postgres_schema, request_name):
    """The answer arrives while the flatten holds the audit log, before it has the account."""
    engine, asked, arrives = postgres_schema.engine, Event(), Event()
    with Session(engine, autoflush=False) as db, ThreadPoolExecutor(max_workers=1) as pool:  # noqa: F811
        db.add(LiveSafetyState(id=1, mode="approved-live", last_reason="test"))
        db.commit()
        gateway = _reconciled(db, {"AAPL": ("1", "100"), "SPY": ("5", "100")})
        if request_name == "submit_order":
            order_id = _reserved_sell(db)
            gateway.on_submit["SPY"] = "rest"
        else:
            _own_order(db, gateway, "SPY", "2", "sell")
            order_id = db.query(LiveBrokerOrder.id).scalar()
            db.commit()
        real, evaluate, calls = getattr(gateway, request_name), live_safety.evaluate_live_safety, []

        def request(*args):
            asked.set()
            assert arrives.wait(WAIT_SECONDS)
            return real(*args)

        def answer():
            with Session(engine, autoflush=False) as other:
                if request_name == "submit_order":
                    return dispatch_live_order(other, order_id, gateway=gateway).status
                return _cancel(other, gateway, order_id).status

        def evaluating(session, *args, **kwargs):
            gates = evaluate(session, *args, **kwargs)
            if session is db:
                calls.append(1)
                if len(calls) == 2:  # the stop is in the audit log
                    arrives.set()
                    wait_until_blocking(postgres_schema.owner, backend_pid(db))
            return gates

        with patch.object(gateway, request_name, side_effect=request), \
                patch.object(live_broker, "live_order_decision", return_value=APPROVED), \
                patch.object(live_safety, "evaluate_live_safety", side_effect=evaluating):
            waiting = pool.submit(answer)
            assert asked.wait(WAIT_SECONDS)
            result = _flatten(db, gateway)
            assert result_or_fail(waiting, "the answer") in {"accepted", "new", "pending_cancel", "canceled"}
        assert len(calls) == 2 and _outcomes(result)["AAPL"] == "sold", result
        db.expire_all()
        assert db.get(LiveSafetyState, 1).mode == "emergency-stop" and _account(db).status == "reconciled"


@pytest.mark.postgres
def test_a_cancellation_beside_a_reconciliation_of_its_order(postgres_schema):
    engine, waiting = postgres_schema.engine, []
    with Session(engine, autoflush=False) as db, ThreadPoolExecutor(max_workers=1) as pool:  # noqa: F811
        gateway = _reconciled(db, {"SPY": ("5", "100")})
        name = _own_order(db, gateway, "SPY", "2", "sell")
        order_id = db.query(LiveBrokerOrder.id).scalar()
        db.commit()
        gateway.fill(name, "1")  # this reading changes the order
        real = gateway.activities

        def cancel():
            with Session(engine, autoflush=False) as other:
                return _cancel(other, gateway, order_id).status

        def activities(*args):
            if not waiting:
                waiting.append(pool.submit(cancel))
                wait_until_blocking(postgres_schema.owner, backend_pid(db))
            return real(*args)

        with patch.object(gateway, "activities", side_effect=activities):
            reconcile_live_broker_account(db, gateway=gateway)
        result_or_fail(waiting[0], "the cancellation")
        db.expire_all()
        assert _account(db).status == "reconciled", _account(db).halt_reason
