"""Option 5 of the 2026-12-07 review: reads that wrote, and jobs that did nothing."""
from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api import routes
from app.db.base import Base
from app.models import Asset, MarketPrice, Strategy, StrategySignal
from app.services import market_data, paper_overview
from app.services.deployment_monitor import _check_celery_schedule
from app.tasks.celery_app import celery_app


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def test_looking_up_an_unknown_symbol_imports_nothing(db):
    with patch.object(market_data, "import_market_prices") as importer:
        body = routes.price_history("ZZZZ", limit=260, db=db)
    importer.assert_not_called()
    assert body == {"symbol": "ZZZZ", "source": "database", "rows": []}
    assert db.query(Asset).count() == 0
    assert db.query(MarketPrice).count() == 0


def test_the_lookup_caps_how_many_rows_one_request_reads(db):
    with patch.object(routes, "get_price_points", return_value=([], "database")) as read:
        routes.price_history("SPY", limit=10_000_000, db=db)
    assert read.call_args.kwargs == {"limit": 2000, "auto_seed": False}


def test_jobs_that_only_report_quarantined_are_not_scheduled():
    scheduled = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    for job in ("nightly_strategy_learning_job", "paper_trade_reconciliation_job",
                "memory_replay_gate_monitor_job", "strategy_promotion_job", "risk_monitor_job"):
        assert f"app.tasks.jobs.{job}" not in scheduled
    # The stock-paper book's own reconciliation and the live-account safety
    # jobs stay on the schedule.
    for job in ("stock_paper_broker_reconciliation_job", "live_broker_reconciliation_job", "live_mandate_job"):
        assert f"app.tasks.jobs.{job}" in scheduled
    assert _check_celery_schedule()["details"]["missing_required_jobs"] == []


def test_the_overview_reads_only_recent_signal_rows(db, monkeypatch):
    strategy = Strategy(name="Dip rule", strategy_type="rsi2_pullback", parameters={})
    db.add(strategy)
    db.flush()
    for index in range(6):
        db.add(StrategySignal(
            strategy_id=strategy.id, symbol="SPY", action="HOLD", signal_time=datetime(2026, 12, 1, 10, index),
            features={"entry_timing": {"withheld_action": "BUY"}},
        ))
    db.commit()

    monkeypatch.setattr(paper_overview, "RECENT_SIGNAL_ROWS", 2)
    # One activity row per symbol and strategy; ``repeats`` counts the rows read.
    recent = [a for a in paper_overview.paper_overview(db)["activity"] if a["kind"] == "withheld"]
    assert [a["repeats"] for a in recent] == [2]

    monkeypatch.setattr(paper_overview, "RECENT_SIGNAL_ROWS", 200_000)
    everything = [a for a in paper_overview.paper_overview(db)["activity"] if a["kind"] == "withheld"]
    assert [a["repeats"] for a in everything] == [6]
