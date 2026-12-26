"""Proposed regression tests for the core decision path (reports/decision-pipeline-audit-20261226.md).

Each test states the behaviour the audit recommends, so on the audited code
(f4a4848) it FAILS and its failure message is the evidence.  They live here,
not in tests/, until the matching fix is chosen.  The ones for fixes 1 to 7
are now in tests/test_decision_pipeline.py.  Everything runs on in-memory
SQLite with fake brokers; nothing reaches a network.

Run from artifacts/api-server/backend:
    PYTHONPATH=. python3.11 -m pytest -p tests.conftest -q ../../../reports/decision-pipeline-audit-20261226/test_proposed_core.py
"""
from __future__ import annotations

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
from app.db.base import Base
from app.models import IntradayBar, RiskRule, Strategy
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperPosition
from app.services import exploration_budget, stock_paper_autotrader, stock_paper_ledger
from app.services import stock_paper_signal_batch as batch
from app.services.strategies import vix_gate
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


def _entries(symbols):
    return [{"symbol": s, "strategy_type": RULE, "price": 300.0, "exploring": True, "news": False, "lane": False,
             "expectancy_bps": 35.9} for s in symbols]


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
