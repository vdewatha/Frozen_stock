"""Proposed regression tests for the learning and operator paths (see test_proposed_core.py for how to run).

Each test states the recommended behaviour and FAILS on the audited code (f4a4848).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.db.base import Base
from app.models import ModelPrediction, PaperTrade, StockLearningCycle, Strategy
from app.services import safety_controls, seed, stock_learning_cycle, stock_monitoring
from app.services.probabilistic_model import HORIZONS
from app.services.strategy_execution_policy import in_symbol_scope
from app.services.trading_universe import execution_symbols

UTC = timezone.utc


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        seed.seed_defaults(session)
        session.commit()
        yield session
    engine.dispose()


def _statuses(db):
    return {row.strategy_type: row.current_status for row in db.scalars(select(Strategy))}


def test_pause_then_resume_puts_every_strategy_back_where_it_was(db):
    before = _statuses(db)
    safety_controls.pause_all_strategies(db)
    safety_controls.resume_candidate_strategies(db)
    after = _statuses(db)
    changed = {k: f"{before[k]} -> {after[k]}" for k in before if before[k] != after[k]}
    assert not changed, changed


def test_automatic_promotion_reaches_a_decision(db):
    db.add(StockLearningCycle(cycle_id="9" * 64, request_sha256="8" * 64, trigger="scheduled",
                              status="operator_review", stage="promotion", requested_by="scheduler", symbols=["SPY"],
                              cutoff_date=date(2026, 9, 12), horizon_days=5, provider="yfinance", seed=42,
                              training_job_id="00000000-0000-0000-0000-000000000099", model_run_id="a" * 64,
                              gates={}, evidence={}, last_reason="x"))
    db.commit()
    result = stock_learning_cycle.automate_paper_promotion(db, "9" * 64)  # NameError today
    assert result["decision"] == "blocked"


def test_a_model_that_never_changes_is_not_reported_as_drifting(db):
    """Every day is identical; only the symbols differ from each other."""
    start = datetime(2026, 12, 1, tzinfo=UTC)
    for day in range(5):
        for i, symbol in enumerate(sorted(execution_symbols())):
            for horizon in HORIZONS:
                db.add(ModelPrediction(symbol=symbol, prediction_date=date(2026, 12, 1) + timedelta(days=day),
                                       horizon_days=horizon, source="x", probabilities_by_model={}, is_realized=False,
                                       probability_up=Decimal("0.75") if symbol > "XLB" else Decimal("0.45"),
                                       probability_down=Decimal("0.5"), expected_return=Decimal(0),
                                       features={"volatility_20": 0.01 if symbol >= "XLB" else 0.03 + 0.0005 * (i % 3)},
                                       created_at=start + timedelta(days=day, seconds=i)))
    db.commit()
    found = {row["key"]: row["status"] for row in stock_monitoring._distribution_drift(db)}
    assert "breach" not in found.values(), found


def test_a_news_admitted_symbol_can_be_traded_by_something(db):
    live = [row for row in db.scalars(select(Strategy))
            if row.current_status in {"paper_trading_active", "paper_trading_candidate", "research"}]
    assert "PLTR" not in execution_symbols()
    assert [row.strategy_type for row in live if in_symbol_scope(row, "PLTR")], \
        f"none of the {len(live)} order-placing strategies may trade a symbol outside the core list"


def test_a_leftover_simulator_trade_does_not_stop_the_broker_account(db):
    def gate():
        return stock_learning_cycle.evaluate_launch_admission_prerequisites(db, now=datetime.now(UTC))["risk_state"]

    assert gate()["status"] == "pass"
    db.add(PaperTrade(symbol="ZZZZ", side="BUY", quantity=Decimal(1), entry_price=Decimal(10),
                      entry_time=datetime(2026, 9, 1), status="open"))
    db.commit()
    assert gate()["status"] == "pass", gate()["reason"]
