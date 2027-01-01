"""A 20-session paper trial that an admin approved starts, buys, and sells its last lots.

It used to be impossible: the approval carries no clock times, the order check
accepted one-session approvals only, and Friday's permission was gone by Monday.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.db.base import Base
from app.models import IntradayBar, Strategy, StockPaperTrialDecision, StockPaperTrialLot
from app.models.stock_paper import (
    StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperPosition,
)
from app.services import paper_mandate, stock_forward_trial as trials, stock_paper_ledger as ledger
from app.services.intraday_data import session_bounds
from app.services.paper_overview import paper_overview
from app.services.stock_forward_trial import execute_pending_decisions, start_trial, stop_trial
from tests.test_unattended_paper import _cycle_with_trial, _mandate

UTC = timezone.utc
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)  # a Monday, half an hour after the open
FRIDAY = session_bounds(date(2026, 11, 20))
READY = {"ready": True, "status": "ready", "regular_session": True, "reason": None}


class MondayClock(MagicMock):
    """Stands in for the ``datetime`` name of a module that reads the clock itself."""

    def __instancecheck__(self, value):
        return isinstance(value, datetime)


class Broker:
    sent: list = []

    def submit_order(self, payload):
        self.sent.append(payload)
        return {"id": f"b{len(self.sent)}", "status": "accepted"}


@pytest.fixture
def world(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    for module in (trials, paper_mandate):
        monkeypatch.setattr(module, "_now", lambda: NOW)
    clock = MondayClock(wraps=datetime)
    clock.now.side_effect = lambda tz=None: NOW
    monkeypatch.setattr(ledger, "datetime", clock)
    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(trials, "validate_trial_artifact", lambda *a: {})
    monkeypatch.setattr(trials, "trial_feed_preflight", lambda *a, **k: READY)
    monkeypatch.setattr(trials, "feed_status", lambda *a, **k: {"status": "ready"})
    monkeypatch.setattr(ledger, "_require_order_market_data", lambda *a, **k: None)
    monkeypatch.setattr(ledger, "active_paper_gateway", Broker)
    monkeypatch.setattr(Broker, "sent", [])
    with Session(engine) as db:
        db.add(StockPaperAccount(
            broker="alpaca_paper", broker_account_id="acct", currency="USD", cash=Decimal("10000"),
            buying_power=Decimal("10000"), equity=Decimal("10000"), last_equity=Decimal("10000"), status="reconciled",
            costs_known=True, accounting_verified=True, reconciliation_required=False, unexplained_residual=False,
            raw_payload={}, source_timestamp=NOW, last_reconciled_at=NOW))
        cycle, trial = _cycle_with_trial(db)
        _mandate(db, expires_at=NOW + timedelta(days=60))
        approval, reason = paper_mandate.mint_paper_run_approval(db, cycle, trial)
        assert reason is None and approval.duration_sessions == 20 and "start_at" not in approval.schedule
        db.commit()
        yield db, trial
    engine.dispose()


def _started(db, trial, price="100"):
    """Started before Friday, with a buy decided at Friday's close and a price this morning."""
    assert start_trial(db, trial.id).status == "running", trial.blocked_reason
    trial.started_at = FRIDAY[0] - timedelta(hours=1)
    with patch.object(trials, "_now", return_value=FRIDAY[1]):
        assert trials._evidence_allows_trade(db, trial, {}, FRIDAY[1]) == (True, None)
    decision = StockPaperTrialDecision(
        trial_id=trial.id, symbol="SPY", bar_timestamp=FRIDAY[1] - timedelta(minutes=1), decision_timestamp=FRIDAY[1],
        action="buy", qualifying=True, lineage={"probability": 0.9})
    bar = IntradayBar(symbol="SPY", timeframe="1m", opened_at=NOW - timedelta(minutes=2), volume=1,
                      provider=trials.MARKET_DATA_PROVIDER, feed_class="sip", exchange_timestamp=NOW,
                      **dict.fromkeys(("open", "high", "low", "close"), Decimal(price)))
    db.add_all([decision, bar])
    db.commit()
    return decision


@pytest.mark.parametrize("price", ["100", "100.005"])
def test_fridays_decision_is_bought_on_monday_within_every_cap(world, price):
    db, trial = world
    decision = _started(db, trial, price)
    result = execute_pending_decisions(db, trial.id)
    assert (result["executed"], decision.rejection_reason) == (1, None)
    (sent,) = Broker.sent
    spent = Decimal(sent["qty"]) * Decimal(sent["limit_price"])
    assert Decimal("99") < spent <= Decimal("100")  # 1% of equity


def test_a_loss_since_fridays_close_withholds_the_buy(world):
    db, trial = world
    decision = _started(db, trial)
    trial.peak_equity = Decimal("10150")  # 1.5% below the peak: inside the fixed 2%
    with patch.object(trials, "_trial_approved_loss_limit", return_value=Decimal("0.01")):
        assert execute_pending_decisions(db, trial.id)["executed"] == 0
    # A change under review stops the whole trial here, before it looks at each decision.
    assert "forward_drawdown_limit_exceeded" == decision.rejection_reason or (
        (trial.status, trial.pause_reason) == ("paused", "approved_loss_limit_exceeded"))
    assert not Broker.sent


def test_a_stopped_trial_buys_nothing_but_still_sells_what_it_holds(world):
    db, trial = world
    _started(db, trial)
    execute_pending_decisions(db, trial.id)
    buy = db.query(StockPaperOrder).one()
    buy.status, buy.reserved_cash = "filled", Decimal("0")
    account = db.query(StockPaperAccount).one()
    db.add_all([
        StockPaperFill(account_id=account.id, order_id=buy.id, broker_activity_id="f1", broker_order_id="b1",
                       symbol="SPY", side="buy", quantity=buy.quantity, price=Decimal("100"), fee=Decimal("0"),
                       cost_known=True, filled_at=NOW, raw_payload={}),
        StockPaperPosition(account_id=account.id, symbol="SPY", quantity=buy.quantity, market_value=Decimal("100"),
                           average_entry_price=Decimal("100"), observed_at=NOW, raw_payload={})])
    lot = db.query(StockPaperTrialLot).one()
    stop_trial(db, trial.id)
    lot.exit_reason = "trial_window_complete"
    db.commit()
    with pytest.raises(ledger.StockPaperError, match="not running"):
        ledger.reserve_stock_paper_order(
            db, symbol="SPY", side="buy", quantity=Decimal("1"), reference_price=Decimal("100"),
            idempotency_key="late", source="manual_control_room", trial_id=trial.id)
    db.rollback()
    execute_pending_decisions(db, trial.id)
    assert [(row["side"], Decimal(row["qty"])) for row in Broker.sent[1:]] == [("sell", buy.quantity)]


def test_an_approval_for_another_length_is_refused(world):
    db, trial = world
    trial.policy = {**trial.policy, "regular_sessions": 40}
    db.commit()
    with pytest.raises(ledger.StockPaperError, match="no longer matches"):
        ledger._approved_trial_context(db, SimpleNamespace(trial_id=None, trial_lot_id=None), trial_id=trial.id)


def _slow_book_holds(db, value):
    account = db.query(StockPaperAccount).one()
    account.equity = account.last_equity = account.cash = account.buying_power = Decimal("100000")
    db.add(StockPaperPosition(account_id=account.id, symbol="VOO", quantity=Decimal("100"), market_value=Decimal(value),
                              average_entry_price=Decimal("200"), observed_at=NOW, raw_payload={}))
    sleeve = Strategy(name="Slow book", strategy_type="target_weight", parameters={})
    db.add(sleeve)
    db.flush()
    order = StockPaperOrder(account_id=account.id, client_order_id="voo", symbol="VOO", side="buy", quantity=Decimal("100"), status="filled",
                            limit_price=Decimal("200"), strategy_id=sleeve.id, source="target_weight_book", order_type="limit",
                            time_in_force="day", reserved_cash=Decimal("0"), raw_payload={})
    db.add(order)
    db.flush()
    db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id="voo", broker_order_id="voo", symbol="VOO", side="buy",
                          quantity=Decimal("100"), price=Decimal("200"), fee=Decimal("0"), cost_known=True, filled_at=NOW, raw_payload={}))
    db.commit()


def test_the_slow_books_money_is_not_part_of_what_a_trial_may_hold(world):
    """It was left out when the buy was sized and counted again when it was sent, so every buy was refused."""
    db, trial = world
    _slow_book_holds(db, "20000")
    decision = _started(db, trial)
    with patch.object(trials, "_book_symbols_or_empty", return_value={"VOO"}), \
            patch.object(ledger, "_book_symbols_or_empty", return_value={"VOO"}):
        execute_pending_decisions(db, trial.id)
    assert len(Broker.sent) == 1, decision.rejection_reason


def test_a_trial_buy_refused_at_the_last_moment_gives_its_cash_back(world):
    db, trial = world
    decision = _started(db, trial)
    with patch.object(trials, "dispatch_reserved_order", side_effect=ledger.StockPaperError("over the cap")):
        execute_pending_decisions(db, trial.id)
    order = db.query(StockPaperOrder).one()
    assert (order.status, order.reserved_cash, decision.rejection_reason) == ("cancelled", 0, "over the cap")


def test_the_overview_shows_the_limits_of_a_running_long_trial(world):
    db, trial = world
    start_trial(db, trial.id)
    db.commit()
    bounds = paper_overview(db, now=NOW)["bounds"]
    assert bounds["starts_at"] and bounds["ends_at"] is None
    assert None not in (bounds["max_gross"], bounds["per_symbol"])
