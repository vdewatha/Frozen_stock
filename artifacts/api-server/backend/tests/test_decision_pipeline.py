"""The path from a price to an order: the faults the 2026-12-26 audit proved and that are now fixed.

Findings and evidence: reports/decision-pipeline-audit-20261226.md (fixes 1 to
7).  In-memory SQLite and fake brokers; nothing reaches a network.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app as app_package
import app.models  # noqa: F401  register every table
from app.core.config import settings
from app.db.base import Base
from app.models import Asset, IntradayBar, MarketPrice, Notification, RiskRule, Strategy
from app.models.stock_paper import (
    StockPaperAccount, StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition,
)
from app.services import exploration_budget, forward_experiments, gate_cost, gate_replay, intraday_data
from app.services import model_tracking, stock_paper_autotrader, stock_paper_ledger, trusted_data
from app.services.exchange_sessions import is_nyse_session
from app.services.notifications import ACCOUNT_HALT_CATEGORY, create_notification, trading_blocking_critical_filter
from app.services.strategies.base import ExitPolicy
from app.services.strategy_execution_policy import evaluate_policy_exit, exit_policy_for
from app.services.tie_break import shuffle_symbols
from app.services.trusted_data import UntrustedMarketData, trusted_intraday_observation
from app.tasks import jobs
from tests.test_stock_paper_ledger import FakeAlpaca

UTC = timezone.utc
RULE = "rule_7df4090f31"  # production row 19: four down closes in a row, only when VIX >= 20
RULE_PARAMETERS = {"rule": {"entry": [{"f": "down_streak", "op": ">=", "v": 4}],
                            "exit": [{"f": "dist_sma_5", "op": ">", "v": 0}]},
                   "vix_gate": "above", "vix_level": 20, "stop_loss_pct": 0.10, "take_profit_pct": 0,
                   "max_holding_sessions": 10}
SPEC = json.loads((Path(app_package.__file__).parent / "services/data/forward-experiments-20261110.json").read_text())
CANDIDATE = SPEC["candidates"][0]
PARAMETERS = forward_experiments.rule_parameters(CANDIDATE)
SLUG = forward_experiments.candidate_slug(CANDIDATE)
BLOCKED = "2026-10-14"  # the session whose BUY was withheld; the rule fired on the bar of 2026-10-13

@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()

def daily(last: str, closes) -> pd.DataFrame:
    closes = np.asarray(closes, dtype=float)
    dates = pd.bdate_range(end=last, periods=len(closes)).strftime("%Y-%m-%d")
    return pd.DataFrame({"date": dates, "open": closes, "high": closes * 1.01, "low": closes * 0.99,
                         "close": closes, "volume": 1_000_000.0, "source": "yfinance"})

def four_down(last: str = "2026-12-18") -> pd.DataFrame:
    return daily(last, [*np.linspace(90, 110, 256), 109, 108, 107, 106])

# ------------------------------------------------- 1: the account halt

class ActivityBroker(FakeAlpaca):
    """A flat account whose one dividend row can be served with a changed descriptive field."""

    def __init__(self, description: str):
        super().__init__(activities=[{"id": "div-1", "activity_type": "DIV", "date": "2026-12-24",
                                      "net_amount": "2", "description": description}])

def test_a_halt_from_one_odd_broker_reply_clears_when_the_broker_agrees_again(db, monkeypatch):
    from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account

    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(settings, "paper_broker_account_id", "")
    initialize_stock_paper_account(db, ActivityBroker("Cash DIV"), activity_contract="alpaca-activities-v2")
    assert reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))["status"] == "reconciled"
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV (revised)"))  # one odd reply
    assert db.query(StockPaperAccount).one().status == "halted"  # correct: fail closed
    assert _halt_alerts(db) == 1 and db.query(Notification).filter(trading_blocking_critical_filter()).count() == 0
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))  # the original, matching record again
    assert db.query(StockPaperAccount).one().status == "halted"  # one clean pass is not enough
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    account = db.query(StockPaperAccount).one()
    assert account.reconciliation_required is False and account.unexplained_residual is False
    assert account.status == "reconciled", f"still {account.status}: {account.halt_reason}"
    assert _halt_alerts(db) == 0

def _halt_alerts(db):
    return db.query(Notification).filter(Notification.category == ACCOUNT_HALT_CATEGORY,
                                         Notification.status != "resolved").count()


def test_the_halt_stays_while_the_record_still_differs(db, monkeypatch):
    from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account

    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(settings, "paper_broker_account_id", "")
    initialize_stock_paper_account(db, ActivityBroker("Cash DIV"), activity_contract="alpaca-activities-v2")
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    for description in ("changed", "changed", "Cash DIV", "changed", "Cash DIV"):  # never two clean in a row
        reconcile_stock_paper_account(db, ActivityBroker(description))
        assert db.query(StockPaperAccount).one().status == "halted", description
    assert _halt_alerts(db) == 1  # one alert, not one per pass


def test_a_halt_over_a_missing_record_clears_only_once_every_record_is_back(db, monkeypatch):
    """One incomplete reply halted the account for good: the record came back, and nothing cleared the halt."""
    from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account

    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(settings, "paper_broker_account_id", "")
    initialize_stock_paper_account(db, ActivityBroker("Cash DIV"), activity_contract="alpaca-activities-v2")
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    for broker in (FakeAlpaca(), FakeAlpaca(), ActivityBroker("Cash DIV"), FakeAlpaca(), ActivityBroker("Cash DIV")):
        reconcile_stock_paper_account(db, broker)  # never two complete replies in a row
        account = db.query(StockPaperAccount).one()
        assert (account.status, account.halt_reason) == (
            "halted", "Previously observed activity missing from broker history")
    assert _halt_alerts(db) == 1
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    account = db.query(StockPaperAccount).one()
    assert (account.status, account.halt_reason) == ("reconciled", None) and _halt_alerts(db) == 0


def test_a_halt_from_before_record_ids_were_kept_also_clears(db, monkeypatch):
    """The halt of 2026-12-26 in production has no record id on its event."""
    from app.models.stock_paper import StockPaperLedgerEvent
    from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account

    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(settings, "paper_broker_account_id", "")
    initialize_stock_paper_account(db, ActivityBroker("Cash DIV"), activity_contract="alpaca-activities-v2")
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    reconcile_stock_paper_account(db, ActivityBroker("changed"))
    event = db.query(StockPaperLedgerEvent).filter_by(event_type="reconcile", status="unavailable").one()
    assert event.payload["broker_activity_id"] == "div-1"
    event.payload = {}
    db.commit()
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    assert db.query(StockPaperAccount).one().status == "halted"
    reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    assert db.query(StockPaperAccount).one().status == "reconciled"


def test_only_a_changed_evidence_halt_clears_itself(db, monkeypatch):
    from app.services.stock_paper_ledger import initialize_stock_paper_account, reconcile_stock_paper_account

    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(settings, "paper_broker_account_id", "")
    initialize_stock_paper_account(db, ActivityBroker("Cash DIV"), activity_contract="alpaca-activities-v2")
    account = db.query(StockPaperAccount).one()
    account.status, account.halt_reason = "halted", "Broker order immutable fields changed; refusing corrupted evidence"
    db.commit()
    for _ in range(4):
        reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    assert db.query(StockPaperAccount).one().status == "halted"

# ------------------------------------------------- 2 and 4: exits

def _held_position(db, symbol="PEP", price="100", entry="100", strategy_type=RULE):
    now = datetime.now(UTC)
    stock_paper_ledger.initialize_stock_paper_account(db, FakeAlpaca())
    account = db.query(StockPaperAccount).one()
    account.source_timestamp = account.last_reconciled_at = now
    account.status, account.reconciliation_required = "reconciled", False
    strategy = Strategy(name="rule", strategy_type=strategy_type, parameters=RULE_PARAMETERS, is_active=True,
                        current_status="paper_trading_candidate")
    db.add_all([strategy, RiskRule(name="r", value={"max_open_positions": 20, "min_confidence": 0.58})])
    db.flush()
    order = StockPaperOrder(account_id=account.id, client_order_id="c1", broker_order_id="b1", symbol=symbol,
                            side="buy", order_type="limit", quantity=Decimal("5"), status="filled",
                            source="paper_exploration", raw_payload={}, strategy_id=strategy.id)
    db.add(order)
    db.flush()
    db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id="a1", broker_order_id="b1",
                          symbol=symbol, side="buy", quantity=Decimal("5"), price=Decimal(entry), fee=Decimal("0"),
                          cost_known=True, filled_at=now - timedelta(days=30), raw_payload={}))
    db.add(StockPaperPosition(account_id=account.id, symbol=symbol, quantity=Decimal("5"),
                              average_entry_price=Decimal(entry), current_price=Decimal(price), observed_at=now,
                              raw_payload={}))
    db.add(IntradayBar(symbol=symbol, timeframe="1m", opened_at=now - timedelta(minutes=13), open=100, high=100,
                       low=100, close=Decimal(price), volume=1, provider=stock_paper_ledger.MARKET_DATA_PROVIDER,
                       feed_class="iex", exchange_timestamp=now - timedelta(minutes=13)))
    db.commit()
    return account, strategy, now

def _late_feed(now):
    return {"status": "stale", "execution_status": "stale", "exchange_timestamp": now - timedelta(minutes=13),
            "unavailable_reason": "Latest completed bar is late"}

def test_a_due_time_stop_is_sent_when_the_minute_feed_is_late(db, monkeypatch):
    """30 days held against a 10-session limit, a fresh broker mark, and a minute bar 13 minutes old."""
    _account, _strategy, now = _held_position(db)
    monkeypatch.setattr(settings, "paper_execution_symbols", ["PEP"])
    gap = stock_paper_ledger.StockPaperError("Latest completed bar is late; paper decisions are blocked.")
    sent = []
    monkeypatch.setattr(stock_paper_autotrader, "dispatch_reserved_order",
                        lambda _db, order_id: sent.append(order_id) or SimpleNamespace(id=order_id, status="accepted"))
    with patch.object(stock_paper_autotrader, "_is_regular_session", return_value=True), \
         patch.object(stock_paper_autotrader, "generate_cycle_signals",
                      side_effect=lambda _db, symbols, strategies, **_k: ({(s, r.strategy_type): gap for s in symbols
                                                                          for r in strategies}, {})), \
         patch.object(stock_paper_autotrader, "_daily_frame", return_value=four_down()), \
         patch.object(stock_paper_ledger, "session_bounds",
                      return_value=(now - timedelta(hours=1), now + timedelta(hours=1))), \
         patch.object(stock_paper_ledger, "feed_status", return_value=_late_feed(now)), \
         patch("app.services.stock_learning_cycle.evaluate_launch_admission_prerequisites",
               return_value={"all": {"status": "pass"}}):
        result = stock_paper_autotrader.run_stock_paper_signal_cycle(db)
    rows = [row for row in result["results"] if row.get("signal_action") == "SELL"]
    assert rows, "the time stop was not even due; the scenario is wrong"
    assert sent, f"exit not sent: {[(row['status'], row.get('reason')) for row in rows]}"

@pytest.mark.parametrize("read_before_open,sends", [(True, False), (False, True)])
def test_an_exit_at_the_open_waits_for_a_price_of_the_day(db, monkeypatch, read_before_open, sends):
    """A due exit in the first cycle keeps its stop until the broker's price is from after the open."""
    account, strategy, now = _held_position(db)
    opened = now - timedelta(seconds=30)
    db.query(StockPaperPosition).one().observed_at = opened + timedelta(seconds=-20 if read_before_open else 20)
    db.add(StockPaperOrder(account_id=account.id, client_order_id="stop", broker_order_id="stop", symbol="PEP", side="sell",
                           order_type="stop", quantity=Decimal("5"), status="new", source="paper_exploration",
                           raw_payload={}, leg_role="stop_loss", stop_price=Decimal("90"), strategy_id=strategy.id))
    db.commit()
    monkeypatch.setattr(settings, "paper_execution_symbols", ["PEP"])
    gap = stock_paper_ledger.StockPaperError("no completed minute bar today")
    steps = []
    cancelled = {"cancelled_order_ids": [], "leg_filled": False, "clear": True}
    with patch.object(stock_paper_autotrader, "_is_regular_session", return_value=True), \
         patch.object(stock_paper_autotrader, "generate_cycle_signals",
                      side_effect=lambda _db, symbols, strategies, **_k: ({(s, r.strategy_type): gap for s in symbols
                                                                          for r in strategies}, {})), \
         patch.object(stock_paper_autotrader, "_daily_frame", return_value=four_down()), \
         patch.object(stock_paper_autotrader, "cancel_broker_exit_orders",
                      side_effect=lambda *_a: steps.append("stop cancelled") or cancelled), \
         patch.object(stock_paper_autotrader, "dispatch_reserved_order",
                      side_effect=lambda _db, order_id: steps.append("sent") or SimpleNamespace(id=order_id, status="new")), \
         patch.object(stock_paper_ledger, "session_bounds", return_value=(opened, opened + timedelta(hours=6))), \
         patch.object(stock_paper_ledger, "feed_status", return_value=_late_feed(now)):
        result = stock_paper_autotrader.run_stock_paper_signal_cycle(db)
    assert steps == (["stop cancelled", "sent"] if sends else [])
    assert sends or any("from before the open" in str(row.get("reason")) for row in result["results"])


def test_an_unrelated_critical_alert_does_not_hold_back_an_exit(db, monkeypatch):
    """-12% from entry, no live broker stop, and one failed background job: the sell must still go out."""
    from app.services import stock_learning_cycle
    from app.services.notifications import create_notification

    _account, _strategy, now = _held_position(db, price="88", entry="100")
    create_notification(db, category="scheduled_job", severity="critical", source="paper_trading_signal_job",
                        title="Scheduled job failed", message="ObjectDeletedError", commit=True)
    real = stock_learning_cycle.evaluate_launch_admission_prerequisites

    def only_the_alert(session, now=None):
        return {key: (gate if key == "notifications" else {"status": "pass"}) for key, gate in real(session, now=now).items()}

    sent = []
    monkeypatch.setattr(stock_paper_autotrader, "dispatch_reserved_order",
                        lambda _db, order_id: sent.append(order_id) or SimpleNamespace(id=order_id, status="accepted"))
    ready = {"status": "ready", "execution_status": "ready", "exchange_timestamp": now - timedelta(minutes=1)}
    with patch.object(stock_paper_ledger, "session_bounds",
                      return_value=(now - timedelta(hours=1), now + timedelta(hours=1))), \
         patch.object(stock_paper_ledger, "feed_status", return_value=ready), \
         patch.object(stock_paper_ledger, "_validate_reference_price"), \
         patch.object(stock_learning_cycle, "evaluate_launch_admission_prerequisites", only_the_alert):
        result = stock_paper_autotrader._protective_stop(db, db.query(StockPaperAccount).one(), "PEP", Decimal("88"),
                                                         {"position_stop_loss_pct": "0.10"}, "2026-12-21")
    assert sent, f"{result['status']}: {result['reason']}"

def test_the_ordinary_stop_does_not_sell_on_one_price_that_another_contradicts(db):
    """No broker stop, paid 100, stop at 90. ``bar`` and ``mark`` are the app's minute price and the broker's price."""
    account, _strategy, now = _held_position(db)
    position, bar = db.query(StockPaperPosition).one(), db.query(IntradayBar).one()

    before = IntradayBar(symbol="PEP", timeframe="1m", open=100, high=100, low=100, volume=1, feed_class="iex",
                         provider=bar.provider, close=100, opened_at=now, exchange_timestamp=now)
    db.add(before)

    def stop(price, *, mark="88", mark_age=1, minute=None, earlier="100", lone=False):
        """``minute`` opened four minutes ago and ``earlier`` five; without ``minute`` both are too old to use."""
        db.query(StockPaperLedgerEvent).filter_by(status="below_stop_unconfirmed").delete()
        position.current_price, position.observed_at = Decimal(mark), now - timedelta(minutes=mark_age)
        bar.close, bar.opened_at = Decimal(minute or "100"), now - timedelta(minutes=4 if minute else 13)
        before.close, before.opened_at = Decimal(earlier), bar.opened_at - timedelta(minutes=1)
        db.commit()
        return cycle_result(price, lone)

    def cycle_result(price, lone):
        with patch.object(stock_paper_autotrader, "reserve_stock_paper_order", return_value=SimpleNamespace(id=9)) as sent, \
             patch.object(stock_paper_autotrader, "dispatch_reserved_order",
                          return_value=SimpleNamespace(id=9, status="accepted")), \
             patch("app.services.stock_exit_rearm.session_bounds",
                   return_value=(now - timedelta(hours=1), now + timedelta(hours=1))):
            result = stock_paper_autotrader._protective_stop(
                db, account, "PEP", Decimal(price), {"position_stop_loss_pct": "0.10"}, "2026-12-21", broker_price_only=lone)
        assert (result["status"] == "submitted") == sent.called
        return result["status"]

    # Priced from a minute bar.
    assert stop("88", minute="88") == "submitted"
    assert stop("88", minute="88", mark="100") == "deferred"                 # one wrong minute
    assert stop("88", minute="88", mark="90") == "submitted"                 # the broker agrees, exactly at the stop
    assert stop("88", minute="88", mark="100", mark_age=11) == "submitted"   # an old broker price says nothing
    # A real fall since the broker's price was read: that price is the older one, and two minutes are below the stop.
    assert stop("88", minute="88", earlier="89", mark="100", mark_age=4) == "submitted"
    assert stop("88", minute="88", earlier="91", mark="100", mark_age=4) == "deferred"
    assert stop("88", minute="88", earlier="89", mark="100", mark_age=2) == "deferred"  # the broker's price is the newer
    # Priced from the broker alone.
    assert stop("88", minute="100", lone=True) == "deferred"
    assert stop("88", minute="89", lone=True) == "submitted"
    assert stop("88", lone=True, mark_age=6) == "deferred"
    assert cycle_result("88", True) == "deferred"               # the same stored price is still one reading
    position.observed_at = now - timedelta(minutes=4)
    assert cycle_result("88", True) == "deferred"               # two minutes later is too soon
    position.observed_at = now - timedelta(minutes=1)
    assert cycle_result("88", True) == "submitted"
    # A holding far below its stop is still sold when both prices say so, whatever the size of the fall.
    assert stop("40", minute="40", mark="40") == "submitted"

# ------------------------------------------------- what a sell may and may not skip

READY = {"status": "ready", "execution_status": "ready"}


def _reserve(db, now, *, side="sell", quantity="5", price="100", feed=None, admission=None, source="scheduled_paper_signal"):
    """Reserve one order in an open session; ``admission`` is the launch checks' answer (failing by default)."""
    with patch.object(stock_paper_ledger, "session_bounds",
                      return_value=(now - timedelta(hours=1), now + timedelta(hours=1))), \
         patch.object(stock_paper_ledger, "feed_status", return_value=feed or READY | {"exchange_timestamp": now}), \
         patch("app.services.stock_learning_cycle.evaluate_launch_admission_prerequisites",
               return_value=admission or {"notifications": {"status": "fail", "reason": "an alert is open"}}):
        return stock_paper_ledger.reserve_stock_paper_order(
            db, symbol="PEP", side=side, quantity=Decimal(quantity), reference_price=Decimal(price),
            idempotency_key=f"{side}-{quantity}-{price}", source=source)


def _rules(db, **values):
    rule = db.query(RiskRule).one()
    rule.value = {**rule.value, **values}
    db.commit()


def test_a_sell_within_the_holding_passes_the_launch_checks_and_the_kill_switch(db):
    _account, _strategy, now = _held_position(db)
    _rules(db, kill_switch_enabled=True)
    order = _reserve(db, now)
    assert (order.side, order.status) == ("sell", "reserved")
    sent = []
    gateway = SimpleNamespace(submit_order=lambda *a, **k: sent.append(a) or (_ for _ in ()).throw(RuntimeError("stop here")))
    with patch.object(stock_paper_ledger, "session_bounds",
                      return_value=(now - timedelta(hours=1), now + timedelta(hours=1))), \
         patch.object(stock_paper_ledger, "feed_status", return_value=READY | {"exchange_timestamp": now}):
        try:
            stock_paper_ledger.dispatch_reserved_order(db, order.id, gateway=gateway)
        except RuntimeError as exc:
            assert str(exc) == "stop here"
    assert [(payload["symbol"], payload["side"]) for (payload, *_rest) in sent] == [("PEP", "sell")]
    db.refresh(order)
    assert order.status != "reserved"  # the kill switch did not stop it before the broker call


def test_a_sell_larger_than_the_holding_is_still_refused(db):
    _account, _strategy, now = _held_position(db)
    with pytest.raises(stock_paper_ledger.StockPaperError, match="short position"):
        _reserve(db, now, quantity="6")
    _reserve(db, now, quantity="3")
    with pytest.raises(stock_paper_ledger.StockPaperError, match="short position"):
        _reserve(db, now, quantity="4")  # 3 are already on their way out


def test_a_buy_is_still_stopped_by_an_alert_and_by_the_kill_switch(db):
    _account, _strategy, now = _held_position(db)
    with pytest.raises(stock_paper_ledger.StockPaperError, match="launch admission"):
        _reserve(db, now, side="buy")
    _rules(db, kill_switch_enabled=True)
    with pytest.raises(stock_paper_ledger.StockPaperError, match="kill switch"):
        _reserve(db, now, side="buy", admission={"all": {"status": "pass"}})


@pytest.mark.parametrize("change,message", [
    ({"status": "halted"}, "until reconciled"),
    ({"reconciliation_required": True}, "until reconciled"),
    ({"unexplained_residual": True}, "until reconciled"),
    ({"source_timestamp": datetime(2026, 1, 5)}, "stale"),
])
def test_a_sell_still_needs_a_reconciled_account_and_a_fresh_snapshot(db, change, message):
    account, _strategy, now = _held_position(db)
    for name, value in change.items():
        setattr(account, name, value)
    db.commit()
    with pytest.raises(stock_paper_ledger.StockPaperError, match=message):
        _reserve(db, now)


def test_a_sell_still_needs_the_paper_only_rule(db):
    _account, _strategy, now = _held_position(db)
    _rules(db, paper_only=False)
    with pytest.raises(stock_paper_ledger.StockPaperError, match="paper-only"):
        _reserve(db, now)


@pytest.mark.parametrize("age_minutes,price,side,accepted", [
    (14, "100", "sell", True), (16, "100", "sell", False),  # the broker price may be 15 minutes old
    (1, "103", "sell", False),  # an order price away from the broker's
    (1, "100", "buy", False),   # entries need the feed
])
def test_the_broker_price_replaces_a_late_feed_only_for_a_recent_agreeing_exit(db, age_minutes, price, side, accepted):
    _account, _strategy, now = _held_position(db)
    db.query(StockPaperPosition).one().observed_at = now - timedelta(minutes=age_minutes)
    db.commit()
    arguments = dict(side=side, price=price, feed=_late_feed(now), admission={"all": {"status": "pass"}})
    if accepted:
        assert _reserve(db, now, **arguments).status == "reserved"
    else:
        with pytest.raises(stock_paper_ledger.StockPaperError, match="stale/unavailable market data"):
            _reserve(db, now, **arguments)


def test_an_exit_that_was_held_back_is_still_due_after_its_condition_passes():
    """Bought 1 Dec; the rule's exit (close above its 5-day average) fired on 3 Dec only. The sell never went out."""
    strategy = SimpleNamespace(strategy_type=RULE, parameters=RULE_PARAMETERS)
    closes = [*np.linspace(120, 100, 60), 99, 98, 104, 95, 94, 93]
    frame = daily("2026-12-08", closes)
    entry, fired = frame["date"].iloc[60], frame["date"].iloc[62]

    def evaluate(through):
        next_day = datetime.fromisoformat(f"{frame['date'].iloc[through]}T15:00:00+00:00") + timedelta(days=1)
        return evaluate_policy_exit(strategy, "PEP", frame, datetime.fromisoformat(f"{entry}T15:00:00+00:00"), next_day)

    assert evaluate(61) is None
    assert evaluate(62)["reason"] == "indicator_exit:rule_exit" and "overdue_since_bar" not in evaluate(62)
    late = evaluate(65)
    assert late["reason"] == "indicator_exit:rule_exit" and late["overdue_since_bar"] == fired

# ------------------------------------------------- 3: job alerts

@pytest.fixture
def sessions(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(jobs, "SessionLocal", factory)
    monkeypatch.setattr(jobs, "REDIS_LOCKED_JOBS", frozenset())
    yield factory
    engine.dispose()

@pytest.mark.parametrize("healthy", ["clear", "ran", "not_paused", "not_halted", "no_mandate", "queued", "partial", None])
def test_a_job_that_runs_normally_again_closes_its_own_alert(sessions, healthy):
    with sessions() as db:
        create_notification(db, category="scheduled_job", severity="critical", source="paper_trading_signal_job", title="x",
                            message="earlier crash", commit=True)
    jobs._run_job("paper_trading_signal_job", lambda _db: {"status": healthy} if healthy else {})
    with sessions() as db:
        left = db.query(Notification).filter(trading_blocking_critical_filter()).count()
    assert left == 0, f"a healthy run ({healthy}) leaves every order blocked"

def test_a_run_that_did_not_do_its_work_leaves_the_alert_open(sessions):
    with sessions() as db:
        create_notification(db, category="scheduled_job", severity="critical", source="paper_trading_signal_job",
                            title="x", message="earlier crash", commit=True)
    for status in ("skipped", "failed", "error", "halted", "unavailable", "deferred"):
        jobs._run_job("paper_trading_signal_job", lambda _db, status=status: {"status": status})
        with sessions() as db:
            assert db.query(Notification).filter(trading_blocking_critical_filter()).count() == 1, status


@pytest.mark.parametrize("category,source,blocks", [
    ("scheduled_job", "paper_trading_signal_job", True), ("scheduled_job", "stock_paper_broker_reconciliation_job", True),
    ("scheduled_job", "stock_monitoring_job", True), ("scheduled_job", "intraday_market_data_import", True),
    ("scheduled_job", "daily_news_import", False),
    ("scheduled_job", "strategy_learning_scope_job:AAPL", False), ("deployment_monitor", "x", False),
    (ACCOUNT_HALT_CATEGORY, "x", False), ("stock_paper_recovery", "x", True), ("risk", "x", True),
])
def test_only_order_safety_alerts_stop_trading(sessions, category, source, blocks):
    with sessions() as db:
        create_notification(db, category=category, severity="critical", source=source, title="x", message="x", commit=True)
        assert (db.query(Notification).filter(trading_blocking_critical_filter()).count() == 1) is blocks


def test_the_order_safety_jobs_are_real_scheduled_jobs():
    from app.services.notifications import ORDER_SAFETY_JOB_SOURCES

    assert all(callable(getattr(jobs, name)) for name in ORDER_SAFETY_JOB_SOURCES)

def _history(db, symbol, bars):
    db.add(Asset(symbol=symbol, name=symbol, asset_type="stock", is_active=True))
    day, stored = date.today() - timedelta(days=1), 0
    while stored < bars:
        if is_nyse_session(day):
            price = Decimal(100 + stored % 7)
            db.add(MarketPrice(symbol=symbol, price_date=day, open=price, high=price + 1, low=price - 1, close=price,
                               adjusted_close=price, volume=1_000_000 + stored, source="yfinance"))
            stored += 1
        day -= timedelta(days=1)

@pytest.fixture
def outside_the_session(monkeypatch):
    """The job defers itself during a market session, whatever hour the tests run."""
    monkeypatch.setattr(intraday_data, "session_bounds", lambda _day: None)


def test_one_young_stock_does_not_stop_feature_generation_and_all_trading(sessions, monkeypatch, outside_the_session):
    with sessions() as db:
        for symbol, bars in (("AAPL", 300), ("NEWIPO", 90), ("XOM", 300)):  # news admits a stock from 60 bars
            _history(db, symbol, bars)
        db.commit()
    trained = []
    monkeypatch.setattr(model_tracking, "predict_probabilities",
                        lambda symbol, _prices, _source: trained.append(symbol)
                        or {"symbol": symbol, "predictions": [], "latest_features": {}})
    monkeypatch.setattr(jobs, "get_trade_candidate_snapshot",
                        lambda *_a, **_k: {"candidate_count": 0, "positive_count": 0, "cache_status": "x"})
    assert [row["symbol"] for row in jobs.daily_feature_generation()["untrusted_history"]] == ["NEWIPO"]
    with sessions() as db:
        blocking = db.query(Notification).filter(trading_blocking_critical_filter()).count()
    assert (trained, blocking) == (["AAPL", "XOM"], 0)

def test_feature_generation_still_fails_when_no_stock_works(sessions, monkeypatch, outside_the_session):
    with sessions() as db:
        _history(db, "NEWIPO", 90)
        db.commit()
    with pytest.raises(RuntimeError, match="no symbol produced model features"):
        jobs.daily_feature_generation()

# ------------------------------------------------- 5: one missing minute

def test_one_missing_minute_does_not_silence_a_strategy_that_reads_daily_bars(db, monkeypatch):
    now = datetime(2026, 12, 21, 15, 31, 40, tzinfo=UTC)  # 10:31 ET
    opened = datetime(2026, 12, 21, 14, 30, tzinfo=UTC)
    monkeypatch.setattr(settings, "active_market_data_provider", "alpaca_iex")  # production's free feed
    monkeypatch.setattr(intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex")
    monkeypatch.setattr(intraday_data, "MARKET_DATA_FEED_CLASS", "iex")
    monkeypatch.setattr(trusted_data, "MARKET_DATA_PROVIDER", "alpaca_iex")
    monkeypatch.setattr(trusted_data, "MARKET_DATA_FEED_CLASS", "iex")
    monkeypatch.setattr(stock_paper_ledger, "MARKET_DATA_PROVIDER", "alpaca_iex")
    minutes = [m for m in range(60) if m != 7]  # 09:37 ET never arrived
    for m in minutes:
        stamp = opened + timedelta(minutes=m)
        db.add(IntradayBar(symbol="PEP", timeframe="1m", opened_at=stamp, open=100, high=100, low=100, close=100,
                           volume=5, provider=intraday_data.MARKET_DATA_PROVIDER,
                           feed_class=intraday_data.MARKET_DATA_FEED_CLASS, exchange_timestamp=stamp,
                           ingested_at=stamp + timedelta(minutes=1), last_verified_at=now))
    db.commit()
    with patch.object(type(settings), "research_alpaca_credentials", lambda self: ("key", "secret")):
        status = intraday_data.feed_status(db, "PEP", now=now)
        assert status["execution_status"] == "ready", status  # an order in PEP would be accepted now
        observation = trusted_intraday_observation(db, "PEP", now=now, allow_session_gaps=True)
        assert observation["close"] == 100 and observation["session_gap"]
        with pytest.raises(UntrustedMarketData):  # everyone else still needs every minute
            trusted_intraday_observation(db, "PEP", now=now)
        with pytest.raises(stock_paper_ledger.StockPaperError, match="paper decisions are blocked"):
            stock_paper_ledger.refuse_session_gap(observation)
        # The order step agrees: it takes the current price and still refuses one that is far from it.
        order = dict(source="signal", side="buy", symbol="PEP", signal_id=None, now=now, label="Order")
        stock_paper_ledger._require_order_market_data(db, None, price=Decimal("100"), **order)
        with pytest.raises(stock_paper_ledger.StockPaperError, match="exceeds allowed deviation"):
            stock_paper_ledger._require_order_market_data(db, None, price=Decimal("120"), **order)
        with pytest.raises(UntrustedMarketData):  # a late newest bar is refused either way
            trusted_intraday_observation(db, "PEP", now=now + timedelta(minutes=30), allow_session_gaps=True)

# ------------------------------------------------- 6: ties

def _entries(symbols):
    return [{"symbol": s, "strategy_type": RULE, "price": 300.0, "exploring": True, "news": False, "lane": False,
             "expectancy_bps": 35.9} for s in symbols]

def test_every_ticker_gets_the_same_chance_and_a_day_keeps_its_choice():
    tickers = ["AAPL", "KO", "MA", "UNH", "V", "WMT"]
    item = {"kind": "strategy", "key": f"strategy:{RULE}", "strategy_type": RULE, "needed": 25, "trades": 5,
            "minimum": 30, "expectancy_bps": 35.9}

    def first(session, order):
        plan = exploration_budget.rank_entries(_entries(order), [dict(item)], equity=Decimal("99630"),
                                               budget=Decimal("1500"), spent=Decimal("0"), session=session)
        return min(plan.items(), key=lambda pair: pair[1]["rank"])[0][0]

    days = [d.date().isoformat() for d in pd.bdate_range("2024-01-01", periods=600)]
    counts = Counter(first(day, tickers) for day in days)
    assert set(counts) == set(tickers) and 65 <= min(counts.values()) and max(counts.values()) <= 140, counts
    for day in days[:20]:
        assert first(day, tickers) == first(day, tickers[::-1]) == shuffle_symbols(tickers, day)[0]

# ------------------------------------------------- 7: the gate-cost report

def _outcome_row(at, outcomes):
    return SimpleNamespace(payload={"observed_at": at, "outcomes": outcomes}, created_at=datetime.fromisoformat(at))

def _pep(status, code=None):
    return {"symbol": "PEP", "strategy": RULE, "status": status, "reason_code": code, "reason": code}

def test_a_signal_bought_the_same_day_is_not_scored_as_a_blocked_trade():
    rows = [_outcome_row("2026-12-14T14:35:00+00:00", [_pep("skipped", "time_of_day")]),
            _outcome_row("2026-12-14T14:46:00+00:00", [_pep("submitted")]),
            _outcome_row("2026-12-14T14:47:00+00:00", [_pep("skipped", "no_pyramiding")])]
    blocked = gate_cost.blocked_trades(rows)
    assert blocked == [], f"one bought signal became {len(blocked)} blocked trades: {[t['gate'] for t in blocked]}"

def test_a_blocked_daily_signal_is_replayed_from_the_day_it_would_have_been_bought():
    """A BUY withheld on Monday was decided on Friday's bar and would have filled on Monday."""
    frame = daily("2027-01-15", np.linspace(100, 130, 60))
    monday = "2026-12-14"
    scored = gate_cost.score_trade({"symbol": "PEP", "strategy": RULE, "session": monday, "gate": "market_gate"},
                                   frame, ExitPolicy(stop_loss_pct=0.10, take_profit_pct=0.0, max_holding_sessions=10))
    assert scored["entry_date"] == monday, f"replayed from {scored['entry_date']}"

def dip_and_bounce() -> pd.DataFrame:
    """A long rise, one -8% day on 2026-10-13, then a two-day bounce that triggers the rule's own exit."""
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-09-01", "2026-10-30") if is_nyse_session(d.date())]
    close, at = 100 * 1.0015 ** np.arange(len(days)), days.index(BLOCKED)
    close[at - 1] = close[at - 2] * 0.92
    for k in range(at, len(days)):
        close[k] = close[at - 1] * 1.03 ** min(k - at + 1, 2) * 1.001 ** (k - at)
    opened = np.r_[close[0], close[:-1]] * 1.0005
    return pd.DataFrame({"date": days, "open": opened, "high": np.maximum(opened, close) * 1.002,
                         "low": np.minimum(opened, close) * 0.998, "close": close, "volume": 5e6})

def test_gate_cost_replays_the_same_trade_as_the_experiment_engine():
    frame = dip_and_bounce()
    policy = exit_policy_for(SimpleNamespace(strategy_type=SLUG, parameters=PARAMETERS))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Strategy(name="rule", strategy_type=SLUG, parameters=PARAMETERS, is_active=True,
                        current_status="paper_trading_candidate"))
        db.flush()
        cost = gate_cost.score_trades(db, [{"symbol": "XLK", "strategy": SLUG, "session": BLOCKED, "gate": "sector_cap"}],
                                      loader=lambda _s: gate_cost.normalise_frame(frame), policies={SLUG: policy},
                                      opens=lambda _s, _d: None)[0]
    assert not gate_replay.register_rule_rows({SLUG: PARAMETERS})
    replay = gate_replay.simulate(SLUG, {"XLK": frame}, None, PARAMETERS, calibration=None).iloc[0]
    fields = ("entry_date", "exit_date", "barrier")
    assert [cost[k] for k in fields] == [replay[k] for k in fields]

def test_an_outage_is_counted_apart_and_two_gates_make_one_missed_trade(db):
    from app.services.audit import write_audit_log

    def outcome(symbol, code):
        return {"symbol": symbol, "strategy": SLUG, "status": "skipped", "reason": code, "reason_code": code}

    now = datetime(2026, 10, 30, 23, 0, tzinfo=UTC)
    row = write_audit_log(db, event_type="stock_paper", action=gate_cost.BUY_OUTCOME_ACTION, status="recorded", message="x",
                          payload={"observed_at": f"{BLOCKED}T15:00:00+00:00", "outcomes": [
                              outcome("XLK", "sector_cap"), outcome("XLK", "market_gate"),
                              outcome("XLF", "launch_admission"), outcome("XLE", "no_reference_price")]})
    row.created_at = datetime.fromisoformat(f"{BLOCKED}T15:00:00")
    db.add(Strategy(name="rule", strategy_type=SLUG, parameters=PARAMETERS, is_active=True,
                    current_status="paper_trading_candidate"))
    db.flush()
    frame = gate_cost.normalise_frame(dip_and_bounce())
    report = gate_cost.build_gate_costs(db, now=now, loader=lambda _s: frame, opens=lambda _s, _d: None)
    assert {item["gate"] for item in report["gates"]} == {"sector_cap", "market_gate"}
    assert report["totals"]["blocked"] == 1
    assert report["outages"] == {"withheld": 2, "by_reason": {"launch_admission": 1, "no_reference_price": 1}}


def test_a_caller_that_names_the_decision_bar_keeps_its_replay():
    frame = daily("2027-01-15", np.linspace(100, 130, 60))
    policy = ExitPolicy(stop_loss_pct=0.10, take_profit_pct=0.0, max_holding_sessions=10)
    scored = gate_cost.score_trade({"symbol": "PEP", "strategy": RULE, "decision_bar": "2026-12-11"}, frame, policy)
    assert (scored["decision_date"], scored["entry_date"]) == ("2026-12-11", "2026-12-14")
