"""Proposed regression tests for the core decision path (reports/decision-pipeline-audit-20261226.md).

Each test states the behaviour the audit recommends, so on the audited code
(f4a4848) it FAILS and its failure message is the evidence.  They live here,
not in tests/, until the matching fix is chosen.  Everything runs on in-memory
SQLite with fake brokers; nothing reaches a network.

Run from artifacts/api-server/backend:
    PYTHONPATH=. python3.11 -m pytest -p tests.conftest -q ../../../reports/decision-pipeline-audit-20261226/test_proposed_core.py
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  register every table
from app.core.config import settings
from app.db.base import Base
from app.models import IntradayBar, RiskRule, Strategy
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperPosition
from app.services import exploration_budget, gate_cost, intraday_data, stock_paper_autotrader, stock_paper_ledger
from app.services import stock_paper_signal_batch as batch
from app.services.strategies import vix_gate
from app.services.strategies.base import ExitPolicy
from app.services.trusted_data import UntrustedMarketData, validate_history
from tests.test_stock_paper_ledger import FakeAlpaca

UTC = timezone.utc
RULE = "rule_7df4090f31"  # production row 19: four down closes in a row, only when VIX >= 20
RULE_PARAMETERS = {"rule": {"entry": [{"f": "down_streak", "op": ">=", "v": 4}],
                            "exit": [{"f": "dist_sma_5", "op": ">", "v": 0}]},
                   "vix_gate": "above", "vix_level": 20, "stop_loss_pct": 0.10, "take_profit_pct": 0,
                   "max_holding_sessions": 10}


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


# ---------------------------------------------------------------- D1: the account halt that never clears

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
    for _ in range(5):  # the broker serves the original, matching record again
        reconcile_stock_paper_account(db, ActivityBroker("Cash DIV"))
    account = db.query(StockPaperAccount).one()
    assert account.reconciliation_required is False and account.unexplained_residual is False
    assert account.status == "reconciled", f"still {account.status}: {account.halt_reason}"


# ---------------------------------------------------------------- D2: exits need the minute feed that entries do not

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


# ---------------------------------------------------------------- D2b: an unrelated alert holds every exit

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


# ---------------------------------------------------------------- D3: one missing minute silences a daily-bar strategy

def test_one_missing_minute_does_not_silence_a_strategy_that_reads_daily_bars(db, monkeypatch):
    now = datetime(2026, 12, 21, 15, 31, 40, tzinfo=UTC)  # 10:31 ET
    opened = datetime(2026, 12, 21, 14, 30, tzinfo=UTC)
    monkeypatch.setattr(settings, "active_market_data_provider", "alpaca_iex")  # production's free feed
    monkeypatch.setattr(intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex")
    monkeypatch.setattr(intraday_data, "MARKET_DATA_FEED_CLASS", "iex")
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
        from app.services.trusted_data import validate_intraday_readiness
        try:
            validate_intraday_readiness(db, "PEP", now=now)
            reason = None
        except UntrustedMarketData as exc:
            reason = str(exc)
    assert reason is None, f"execution_status is ready but every strategy is refused: {reason}"


# ---------------------------------------------------------------- D4: a cached BUY outlives the outage that caused it

def test_a_buy_made_while_the_vix_was_unreadable_is_recomputed_when_it_returns():
    batch.clear_signal_cache()
    prices, stats = four_down(), {"strategy_cache_hits": 0, "strategy_computes": 0}
    key = batch._frame_fingerprint(prices)
    vix_gate.set_vix_history({})  # the download failed
    during = batch._generate(RULE, RULE_PARAMETERS, "PEP", prices, key, stats)
    vix_gate.set_vix_history({"2026-12-18": 15.0})  # it recovered: 15 is below the rule's 20
    after = batch._generate(RULE, RULE_PARAMETERS, "PEP", prices, key, stats)
    batch.clear_signal_cache()
    fresh = batch._generate(RULE, RULE_PARAMETERS, "PEP", prices, key, stats)
    batch.clear_signal_cache()
    assert during.action == "BUY" and during.features["vix_gate"]["reason"] == "vix_unavailable"
    assert fresh.action == "HOLD"
    assert after.action == fresh.action, "the cached BUY is still served although VIX 15 blocks it"


def test_a_missing_vix_does_not_open_a_gate_the_backtest_depends_on():
    vix_gate.set_vix_history({})
    from app.services.strategies.registry import get_strategy
    signal = get_strategy(RULE, RULE_PARAMETERS).generate_signal("PEP", four_down())
    assert signal.action != "BUY", f"bought with VIX unknown: {signal.features['vix_gate']}"


# ---------------------------------------------------------------- D5: the alphabet decides who gets the money

def _entries(symbols):
    return [{"symbol": s, "strategy_type": RULE, "price": 300.0, "exploring": True, "news": False, "lane": False,
             "expectancy_bps": 35.9} for s in symbols]


def test_which_company_is_bought_does_not_depend_on_its_ticker():
    companies = ["apple", "coca-cola", "mastercard", "unitedhealth", "visa", "walmart"]
    real = dict(zip(companies, ["AAPL", "KO", "MA", "UNH", "V", "WMT"]))
    renamed = dict(zip(companies, ["ZAPL", "YO", "MA", "BNH", "AV", "AMT"]))
    item = {"kind": "strategy", "key": f"strategy:{RULE}", "strategy_type": RULE, "needed": 25, "trades": 5,
            "minimum": 30, "expectancy_bps": 35.9}

    def funded(tickers):
        plan = exploration_budget.rank_entries(_entries(tickers.values()), [dict(item)], equity=Decimal("99630"),
                                               budget=Decimal("1500"), spent=Decimal("0"))
        back = {ticker: name for name, ticker in tickers.items()}
        return {back[symbol] for (symbol, _), row in plan.items() if row["status"] == "taken"}

    assert funded(real) == funded(renamed), f"{sorted(funded(real))} became {sorted(funded(renamed))}"


# ---------------------------------------------------------------- D6: the gate-cost report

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


# ---------------------------------------------------------------- D7: two different stops on one position

def test_the_app_side_stop_uses_the_strategys_own_stop(db):
    """-4% on a rule tested with a 10% stop, at a moment when no broker stop leg is live."""
    _account, _strategy, now = _held_position(db, price="96", entry="100")
    account = db.query(StockPaperAccount).one()
    with patch.object(stock_paper_autotrader, "reserve_stock_paper_order",
                      return_value=SimpleNamespace(id=7)) as reserve, \
         patch.object(stock_paper_autotrader, "dispatch_reserved_order",
                      return_value=SimpleNamespace(id=7, status="accepted")):
        result = stock_paper_autotrader._protective_stop(db, account, "PEP", Decimal("96"), {}, "2026-12-21",
                                                         {row.id: row.strategy_type for row in db.query(Strategy)})
    assert not reserve.called, f"sold at -4%: {result['reason']}"


# ---------------------------------------------------------------- D8: a hole in the daily history

def test_a_missing_session_inside_the_daily_history_is_refused():
    whole = daily(pd.Timestamp.now("UTC").strftime("%Y-%m-%d"), np.linspace(90, 110, 260)).iloc[:-1]
    validate_history(whole)
    holed = whole.drop(index=whole.index[-4]).reset_index(drop=True)
    with pytest.raises(UntrustedMarketData):
        validate_history(holed)


def test_demonstration_one_lost_day_flips_the_decision_both_ways():
    """Not a proposal (it passes): why a lost day matters to a rule that counts days in a row."""
    from app.services.strategies.registry import get_strategy
    vix_gate.set_vix_history({"2026-12-18": 25.0})
    strategy = get_strategy(RULE, RULE_PARAMETERS)

    def decide(closes, lost):
        frame = daily("2026-12-18", closes)
        holed = frame.drop(index=frame.index[lost]).reset_index(drop=True)
        return strategy.generate_signal("PEP", frame).action, strategy.generate_signal("PEP", holed).action

    base = list(np.linspace(90, 110, 255))
    assert decide([*base, 109, 108, 107, 106], -2) == ("BUY", "HOLD")  # four down days read as three
    assert decide([*base, 109, 109.5, 108, 107, 106], -4) == ("HOLD", "BUY")  # the up day vanished


# ---------------------------------------------------------------- D9: a failed plan opens the tap

def test_an_unavailable_budget_plan_takes_nothing(db):
    account = SimpleNamespace(id=1, equity=Decimal("99630"))
    with patch.object(exploration_budget, "_plan_exploration", side_effect=RuntimeError("database away")):
        plan = exploration_budget.plan_exploration(db, account, {}, [], now=datetime(2026, 12, 21, 15, tzinfo=UTC))
    decisions = [plan.decide(symbol, RULE)["status"] for symbol in ("AAPL", "KO", "MA", "V", "WMT")]
    assert set(decisions) == {"skipped"}, f"every BUY is taken without a budget: {decisions}"
