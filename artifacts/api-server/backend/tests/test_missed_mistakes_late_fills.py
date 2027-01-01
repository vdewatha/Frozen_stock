"""Fills Alpaca has not posted yet, and orders it never answered for (12-31 deliberate-mistake run)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.stock_paper import StockPaperLedgerEvent, StockPaperOrder
from app.services import alpaca_cash_precision
from app.services import stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

D = Decimal
NOW = datetime(2026, 1, 9, 15, tzinfo=UTC)
ORDER = {"id": "o", "symbol": "spy", "side": "BUY", "filled_qty": "3", "filled_avg_price": "100", "filled_at": (NOW - timedelta(minutes=10)).isoformat()}


@pytest.fixture()
def explain(monkeypatch):
    """What is added to the books for fills still to come; the sum itself is taken as right unless told otherwise."""
    seen = SimpleNamespace(rows=None, status="matched")

    def replay(baseline, rows, cash, positions, previously_seen_ids):
        seen.rows = rows
        if isinstance(seen.status, Exception):
            raise seen.status
        return {"status": seen.status}

    monkeypatch.setattr(ledger.alpaca_activity_v2, "reconcile_baseline", replay)

    def ask(*orders, posted=(), baseline={}):  # noqa: B006
        return ledger._late_activity_explanation(baseline, list(posted), list(orders), D("0"), {}, set(), NOW, currency="USD", broker="alpaca_paper")

    ask.seen = seen
    return ask


def _fill(qty, price, order_id="o", **values):
    return {"activity_type": "FILL", "order_id": order_id, "qty": qty, "price": price, **values}


def test_the_missing_part_of_a_fill_is_named_with_its_own_price(explain):
    assert explain(ORDER) == {"grace_minutes": 90, "pending_fills": [{"order_id": "o", "symbol": "SPY", "side": "buy", "qty": "3", "price": "100",
                                                                     "transaction_time": ORDER["filled_at"]}]}
    part = explain(ORDER, posted=[_fill("1", "106"), _fill("1", "97"), _fill("9", "1", "another"), _fill("9", "1", None),
                                  {"activity_type": "FEE", "order_id": "o", "qty": "1", "price": "1"}])["pending_fills"][0]
    assert (part["qty"], D(part["price"])) == ("1", 97)  # 300 in all, 203 posted
    assert explain.seen.rows[-1]["id"] == "pending-activity:o" and len(explain.seen.rows) == 6


@pytest.mark.parametrize("change", [
    {"filled_at": None}, {"filled_at": "odd"}, {"filled_at": "2026-01-09T14:50:00"}, {"filled_qty": None}, {"filled_qty": "odd"}, {"filled_qty": "0"}, {"id": ""},
    {"filled_at": (NOW - timedelta(minutes=90, seconds=1)).isoformat()}, {"filled_at": (NOW + timedelta(minutes=5, seconds=1)).isoformat()},
    {"filled_avg_price": None}, {"side": "short"}, {"symbol": ""}])
def test_what_cannot_be_read_or_is_too_old_explains_nothing(explain, change):
    assert explain(ORDER | change) is None


def test_the_edges_of_the_waiting_time_and_of_what_may_be_waiting(explain):
    for at in (NOW - ledger.LATE_ACTIVITY_GRACE, NOW + timedelta(minutes=5)):
        assert explain(ORDER | {"filled_at": at.isoformat()})
    assert explain(ORDER | {"filled_at": None, "updated_at": ORDER["filled_at"]})
    assert explain(ORDER, posted=[_fill("3", "100")]) is None and explain() is None and explain(ORDER, baseline=None) is None
    assert explain(ORDER, posted=[_fill("odd", "100")]) is None
    assert explain(ORDER, posted=[_fill("1", "300")]) is None  # the rest would have cost nothing
    many = [ORDER | {"id": str(i)} for i in range(ledger.LATE_ACTIVITY_MAX_ORDERS + 1)]
    assert explain(*many) is None and len(explain(*many[1:])["pending_fills"]) == ledger.LATE_ACTIVITY_MAX_ORDERS


def test_with_the_missing_fills_the_books_must_match(explain, monkeypatch):
    explain.seen.status = ValueError("odd")
    assert explain(ORDER) is None
    explain.seen.status = "unmatched"
    for rounding, answer, expected in ((True, "consistent", True), (True, "inconsistent", False), (False, "consistent", False)):
        monkeypatch.setattr(ledger.settings, "alpaca_paper_cent_rounding_explained", rounding)
        with patch.object(alpaca_cash_precision, "diagnose", return_value={"status": answer}):
            assert bool(explain(ORDER)) is expected


# ---------------------------------------------------------- orders without an answer

def _sent(**values):
    return StockPaperOrder(**{"client_order_id": "c", "symbol": "SPY", "side": "buy", "status": "unknown", "uncertain_submission": True,
                              "submission_attempted_at": NOW - ledger.UNSUBMITTED_ORDER_GRACE, "order_class": "simple"} | values)


@pytest.mark.parametrize("values,never", [
    ({}, True), ({"status": "submitting", "uncertain_submission": False}, True), ({"status": "unknown", "uncertain_submission": False}, False),
    ({"status": "accepted"}, False), ({"broker_order_id": "b"}, False), ({"submitted_at": NOW}, False),
    ({"submission_attempted_at": NOW - ledger.UNSUBMITTED_ORDER_GRACE + timedelta(seconds=1)}, False),
    ({"submission_attempted_at": None}, False), ({"submission_attempted_at": None, "created_at": NOW - timedelta(days=1)}, True)])
def test_an_order_is_given_up_only_when_it_never_had_an_answer_for_long_enough(values, never):
    with patch.object(ledger, "active_paper_broker_name", return_value=ledger.LEGACY_BROKER):
        assert ledger._never_reached_broker(_sent(**values), NOW) is never
    with patch.object(ledger, "active_paper_broker_name", return_value="another"):
        assert ledger._never_reached_broker(_sent(**values), NOW) is False


KNOWN = {"status": "new", "uncertain_submission": False, "broker_order_id": "b"}


@pytest.mark.parametrize("values,roles,enough", [
    ({}, set(), True), ({"uncertain_submission": True}, set(), False), ({"broker_order_id": None}, set(), False), ({"broker_order_id": "x"}, set(), False),
    ({"client_order_id": "x"}, set(), False), ({"client_order_id": "twice"}, set(), False), ({"leg_role": "stop_loss", "order_class": "oto"}, set(), True),
    ({"order_class": "bracket"}, {"stop_loss"}, False), ({"order_class": "bracket"}, {"take_profit"}, False),
    ({"order_class": "bracket"}, {"stop_loss", "take_profit"}, True), ({"order_class": "oto"}, {"stop_loss"}, False)])
def test_alpaca_is_asked_about_an_order_unless_the_history_already_says_all(values, roles, enough):
    history = ledger._history_by_client_id([{"id": "b", "client_order_id": "c"}, {"id": "b", "client_order_id": "twice"}, {"id": "b", "client_order_id": "twice"},
                                            {"id": "nameless"}])
    row = _sent(**KNOWN | values)
    row.id = 5
    assert ledger._history_already_answers(row, history, {5: roles}) is enough


def test_only_exits_of_this_account_that_alpaca_shows_count_as_known(sqlite_db):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)

    def order(name, **values):
        row = StockPaperOrder(**{"account_id": account.id, "client_order_id": name, "broker_order_id": name, "symbol": "SPY", "side": "sell", "quantity": D("1"),
                                 "status": "new", "source": "scheduled_paper_signal"} | values)
        db.add(row)
        db.flush()
        return row

    entry = order("entry", side="buy", order_class="bracket")
    stop = order("stop", parent_order_id=entry.id, leg_role="stop_loss")
    order("hidden", parent_order_id=entry.id, leg_role="take_profit")
    order("unsent", parent_order_id=entry.id, leg_role="take_profit", broker_order_id=None)
    assert ledger._linked_leg_roles(db, account, [entry, stop], {"entry", "stop"}) == {entry.id: {"stop_loss"}}
    assert ledger._linked_leg_roles(db, account, [entry], {"stop", "hidden"}) == {entry.id: {"stop_loss", "take_profit"}}
    assert ledger._linked_leg_roles(db, account, [stop], {"stop"}) == {}


# ---------------------------------------------------------- a stored report that came back different

@pytest.mark.parametrize("disputed,snapshot,clean,answered", [
    ("a", {"a"}, 1, True), ("a", {"a"}, 0, False), ("a", {"b"}, 1, False), (None, {"a", "b"}, 1, True), (None, {"a"}, 1, False)])
def test_a_changed_record_is_answered_by_two_clean_comparisons_that_contain_it(sqlite_db, disputed, snapshot, clean, answered):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    account.status, account.halt_reason = "halted", ledger.FILL_CHANGED_REASON

    def event(status, **values):
        db.add(StockPaperLedgerEvent(**{"account_id": account.id, "event_type": "reconcile", "status": status} | values))
        db.flush()

    def ask():
        return ledger._changed_evidence_answered(db, account, {"a", "b"}, snapshot)

    assert ask() is False  # nothing on record about the halt
    event("reconciled")  # from before the halt: proves nothing
    event("unavailable", reason="another", payload={"broker_activity_id": "zzz"})
    event("unavailable", reason=ledger.FILL_CHANGED_REASON, payload={"broker_activity_id": disputed} if disputed else None)
    for _ in range(clean):
        event("reconciled")
    assert ask() is answered
    account.halt_reason = "an operator stopped trading"
    assert ask() is False
    account.status, account.halt_reason = "reconciled", ledger.FILL_CHANGED_REASON
    assert ask() is False
