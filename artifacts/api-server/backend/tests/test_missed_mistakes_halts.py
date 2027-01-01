"""When comparing with Alpaca stops trading, and what lets it start again (12-31 deliberate-mistake run)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models import CorporateAction
from app.models.models import StockPaperRecoveryState
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperEquitySnapshot,
    StockPaperLedgerEvent,
    StockPaperOrder,
)
from app.services import stock_paper_ledger as service
from tests.test_alpaca_activity_ledger import initialize, ledger  # noqa: F401
from tests.test_false_halts import _own, fill, holding, order

D = Decimal
MISMATCH = "Broker cash or inventory does not reconcile to the frozen activity baseline"
NO_BROKER = "Alpaca paper broker is unavailable or returned invalid data"


@pytest.fixture()
def book(ledger):  # noqa: F811
    """Two SPY shares bought for 200, compared and in order; 800 in cash."""
    db, broker = ledger
    initialize(db, broker)
    _own(db, broker, order("first", "2", "2", "100"))
    broker.rows.append(fill("first", 1, "2", "100"))
    holding(broker, "2", "800")

    def compare():
        service.reconcile_stock_paper_account(db, broker)
        account = db.query(StockPaperAccount).one()
        return account.status, account.halt_reason

    def events(kind, status=None):
        rows = db.query(StockPaperLedgerEvent).filter_by(event_type=kind).order_by(StockPaperLedgerEvent.id)
        return [row for row in rows if status in (None, row.status)]

    def recovery(**values):
        state = db.get(StockPaperRecoveryState, 1) or StockPaperRecoveryState(id=1, status="armed", flatten_policy="none", updated_by="test")
        for key, value in values.items():
            setattr(state, key, value)
        db.add(state)
        db.commit()
        return state

    assert compare() == ("reconciled", None)
    return SimpleNamespace(db=db, broker=broker, compare=compare, events=events, recovery=recovery, account=lambda: db.query(StockPaperAccount).one())


# ---------------------------------------------------------- what stops trading

def test_an_order_somebody_else_placed_stops_trading(book):
    book.broker.order_rows.append(order("outside", "1", "0", None, status="new"))
    status, reason = book.compare()
    assert status == "halted" and "Externally submitted" in reason
    assert book.events("reconcile", "halted")[-1].payload == {"external_broker_order_ids": ["outside"], "outstanding_order_count": 1}


@pytest.mark.parametrize("days,symbol,stops", [(0, "SPY", True), (3, "SPY", True), (-2, "SPY", False), (0, "XOM", False)])
def test_a_corporate_action_from_today_on_in_a_held_stock_stops_trading(book, days, symbol, stops):
    book.db.add(CorporateAction(symbol=symbol, action_type="forward_split", ex_date=datetime.now(UTC).date() + timedelta(days=days), value=D("2")))
    book.db.commit()
    status, reason = book.compare()
    assert (status == "halted" and "Corporate action" in reason) if stops else status == "reconciled"


def test_holding_more_than_the_account_is_worth_stops_trading(book):
    book.broker.position_rows[0]["market_value"] = "1000.01"
    status, reason = book.compare()
    assert status == "halted" and "drift" in reason and book.events("reconcile", "drift")[-1].payload == {"symbols": ["LEVERAGE"]}


@pytest.mark.parametrize("cash,qty", [("795", "2"), ("800", "3")])
def test_money_or_shares_nobody_can_explain_stop_trading_until_they_are_explained(book, cash, qty):
    holding(book.broker, qty, cash)
    assert book.compare() == ("halted", MISMATCH)
    state = book.db.get(StockPaperRecoveryState, 1)
    assert state.accounting_review_required is True and book.account().unexplained_residual is True
    assert book.compare()[0] == "halted"  # the same again is no explanation
    holding(book.broker, "2", "800")
    assert book.compare() == ("reconciled", None)
    book.db.refresh(state)
    assert (state.accounting_review_required, state.accounting_reviewed_by) == (False, "stock_reconciler")
    assert book.account().unexplained_residual is False and book.account().reconciliation_required is False
    assert book.events("accounting_residual_reclassified", "resolved")[-1].payload["accounting_review_cleared"] is True


def test_the_review_is_left_for_a_person_when_the_recovery_state_is_in_use(book):
    holding(book.broker, "2", "795")
    book.compare()
    holding(book.broker, "2", "800")
    with patch.object(service, "_recovery_row_without_waiting", return_value=service.RECOVERY_ROW_BUSY):
        assert book.compare()[0] == "reconciled"
    assert book.db.get(StockPaperRecoveryState, 1).accounting_review_required is True
    assert len(book.events("reconcile", "review_flag_left")) == 1


def test_a_difference_left_under_another_halt_is_named_before_it_is_cleared(book):
    account = book.account()
    account.unexplained_residual, account.status, account.halt_reason = True, "halted", "something else"
    book.db.commit()
    assert book.compare() == ("halted", service.ACCOUNTING_RESIDUAL_REVIEW_REASON)
    assert book.db.get(StockPaperRecoveryState, 1).accounting_review_required is True
    assert len(book.events("reconcile", "halted")) == 1
    assert book.compare() == ("reconciled", None)


# ---------------------------------------------------------- what starts it again

@pytest.mark.parametrize("reason,clears", [(NO_BROKER, True), *((why, True) for why in sorted(service.UNCERTAIN_ORDER_HALT_REASONS)),
                                           ("Independent watchdog: no heartbeat", True), ("An operator stopped trading", False), (None, False)])
@pytest.mark.parametrize("state,after", [("paused", "revalidation_required"), ("cooldown", "revalidation_required"), ("armed", "armed")])
def test_a_matching_comparison_clears_only_halts_it_answers(book, reason, clears, state, after):
    row, account = book.recovery(status=state), book.account()
    account.status, account.halt_reason, account.reconciliation_required = "halted", reason, True
    book.db.commit()
    with patch("app.services.stock_recovery.restore_after_transient_heartbeat_pause", return_value=False) as restore:
        status, left = book.compare()
    assert (status, left) == (("reconciled", None) if clears else ("halted", reason))
    assert row.status == (after if clears else state) and restore.called is bool(reason and "watchdog" in reason)
    assert book.account().reconciliation_required is False
    assert len(book.events("provider_reconciliation")) == (1 if clears else 0)


def test_a_restored_heartbeat_pause_needs_no_second_approval(book):
    row, account = book.recovery(status="paused"), book.account()
    account.status, account.halt_reason = "halted", "Independent watchdog: no heartbeat"
    book.db.commit()
    with patch("app.services.stock_recovery.restore_after_transient_heartbeat_pause", return_value=True):
        assert book.compare()[0] == "reconciled"
    assert row.status == "paused" and book.events("provider_reconciliation") == []


def test_the_halt_stays_while_the_recovery_state_is_in_use(book):
    account = book.account()
    account.status, account.halt_reason = "halted", NO_BROKER
    book.db.commit()
    with patch.object(service, "_recovery_row_without_waiting", return_value=service.RECOVERY_ROW_BUSY):
        assert book.compare() == ("halted", NO_BROKER)
    assert len(book.events("reconcile", "recovery_deferred")) == 1
    assert book.compare()[0] == "reconciled"


def test_each_comparison_keeps_one_reading_of_the_account(book):
    count = book.db.query(StockPaperEquitySnapshot).count()
    book.compare()
    assert book.db.query(StockPaperEquitySnapshot).count() == count + 1
    last = book.db.query(StockPaperEquitySnapshot).order_by(StockPaperEquitySnapshot.id.desc()).first()
    assert (last.cash, last.equity, last.source) == (800, 1000, book.account().broker)


def test_the_halt_button_needs_a_reason_and_an_account(book):
    with pytest.raises(service.StockPaperError, match="reason"):
        service.halt_stock_paper_account(book.db, "  ")
    service.halt_stock_paper_account(book.db, " looks wrong ")
    assert book.events("manual_halt", "halted")[-1].reason == "looks wrong"
    with patch.object(service, "active_paper_account", return_value=None), pytest.raises(service.StockPaperError, match="not initialized"):
        service.halt_stock_paper_account(book.db, "looks wrong")


# ---------------------------------------------------------- orders sent without an answer

def test_an_order_not_sent_yet_is_not_asked_for(book):
    book.db.add(StockPaperOrder(account_id=book.account().id, client_order_id="waiting", symbol="SPY", side="buy", quantity=D("1"), order_type="market",
                                time_in_force="day", reserved_cash=D("100"), status="reserved", source="scheduled_paper_signal"))
    book.db.commit()
    with patch.object(book.broker, "order_by_client_id", side_effect=AssertionError("must not ask")):
        assert book.compare()[0] == "reconciled"
    row = book.db.query(StockPaperOrder).filter_by(client_order_id="waiting").one()
    row.submission_attempted_at, row.status = datetime.now(UTC), "submitting"
    book.db.commit()
    assert book.compare()[0] == "halted"  # it may have arrived: nobody knows
    row.submission_attempted_at = datetime.now(UTC) - timedelta(days=1)
    book.db.commit()
    assert book.compare()[0] == "reconciled"
    assert (row.status, row.uncertain_submission, row.reserved_cash) == ("rejected", False, 0)
