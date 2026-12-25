from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import (
    Asset, MarketPrice, StockDatasetSnapshot, StockHoldoutReservation, StockPaperAccount,
    StockPaperFill, StockPaperOrder, StockTrainingJob,
)
from app.models.loss_feedback import StockTradeAttribution
from app.services import stock_learning_cycle as cycles
from app.services.learning_evidence import (
    calendar_history, learning_status, ledger_evidence, prior_session, trade_comparison,
)
from app.services.stock_training_jobs import run_stock_training_job, StockTrainingError
from app.tasks.celery_app import celery_app

NOW = datetime(2026, 9, 8, 15, 15, tzinfo=timezone.utc)
LAST = prior_session(NOW.date())


@pytest.fixture
def book(tmp_path, monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "stock_training_artifact_root", str(tmp_path))
    monkeypatch.setattr(cycles, "_now", lambda: NOW)
    with Session(engine) as db:
        account = StockPaperAccount(
            broker_account_id="learning-test", cash=100, buying_power=100, equity=100,
            status="reconciled", reconciliation_required=False, last_reconciled_at=NOW, raw_payload={},
        )
        db.add_all([account, Asset(symbol="SPY", name="S&P", asset_type="stock", is_active=True)])
        db.commit()
        monkeypatch.setattr(cycles, "active_paper_account", lambda db: account)
        yield db, account
    engine.dispose()


def seed(db):
    for i, stamp in enumerate(pd.bdate_range(end=LAST, periods=800)):
        close = 100 + i * .03 + (i % 11 - 5) * .4
        db.add(MarketPrice(symbol="SPY", price_date=stamp.date(), open=close * .998,
            high=close * 1.01, low=close * .99, close=close, adjusted_close=close,
            volume=1000000+i, source="yahoo_chart", imported_at=NOW))
    db.commit()


def request(db):
    return cycles.create_learning_cycle(db, symbols=["SPY"], cutoff_at=NOW.date(), horizon_days=5,
        provider="yfinance", actor="scheduler", trigger="scheduled", calendar_run=True)


def test_schedule_and_session_guards(book):
    db, _ = book
    assert LAST.isoformat() == "2026-09-04"  # Labor Day
    schedule = celery_app.conf.beat_schedule["scheduled-stock-challenger-retraining"]["schedule"]
    assert schedule.hour == {11, 13} and schedule.minute == {15}
    assert schedule.day_of_week == {1, 2, 3, 4, 5}
    with patch.object(cycles, "_now", return_value=NOW + timedelta(hours=6)):
        with pytest.raises(StockTrainingError, match="Outside"):
            request(db)


def test_research_retry_through_real_training_and_holdout(book):
    db, account = book
    seed(db)
    assert calendar_history(db, ["SPY", "QQQ"], LAST, "yahoo_chart")[0] is None
    assert calendar_history(db, ["SPY"], NOW.date(), "yahoo_chart")[0] is None
    with (patch.object(cycles, "feed_status", return_value={"status": "ready", "entitlement_state": "verified"}),
          patch.object(cycles, "_scheduler_health", return_value={"healthy": True}),
          patch.object(cycles, "_readiness_history_gate", return_value={"status": "pass"})):
        account.reconciliation_required = True
        cycle, _ = request(db)
        assert cycle.status == "blocked" and not cycle.training_job_id
        db.commit()
        account.reconciliation_required = False
        cycle2, duplicate = request(db)
        assert cycle2 == cycle and not duplicate
        assert cycle.status == "queued", cycle.last_reason
        assert cycle.gates["paper_ledger"]["status"] == "fail"
        assert cycle.provider == "yahoo_chart" and cycle.cutoff_date == LAST
        assert db.get(StockDatasetSnapshot, cycle.snapshot_id).metadata_json["binding_eligible"] is False
        db.commit()
        assert request(db)[1]
        assert db.query(StockTrainingJob).count() == 1
        result = run_stock_training_job(db, cycle.training_job_id)
        assert result["status"] == "succeeded", db.get(StockTrainingJob, cycle.training_job_id).failure_detail
        cycles.sync_cycle_from_training_job(db, cycle.training_job_id)
        db.commit()
        assert cycle.status == "complete" and cycle.binding_id is None
        assert cycles.start_scheduled_learning_trial(db, cycle.cycle_id).binding_id is None
        comparison = learning_status(db, account, NOW)["comparison"]
        assert comparison["market"]["through"] == LAST.isoformat()
        assert comparison["paper"]["mean_net_pct"] is None
        dates = db.query(StockHoldoutReservation).one()
        assert dates.period_start.date().isoformat() == comparison["from"]
        assert 50 <= (LAST - dates.period_start.date()).days < 100
        assert account.accounting_verified is False and account.costs_known is False
        # A second daily run is not a second chance to score the same outcomes.
        from app.services.stock_training_jobs import create_stock_training_job
        blocked, _ = create_stock_training_job(db, symbols=["SPY"], cutoff_at=NOW.date(),
            provider="yahoo_chart", horizon_bars=5, actor="scheduler", trigger="scheduled")
        assert blocked.status == "deferred" and "holdout" in blocked.queue_error
        assert db.query(StockHoldoutReservation).count() == 1


def test_unknown_fees_and_trade_revisions(book):
    db, account = book
    account.costs_known = account.accounting_verified = True
    assert ledger_evidence(db, account, NOW)["verified"]
    assert not ledger_evidence(db, account, NOW + timedelta(minutes=16))["research_ready"]
    db.add(StockPaperFill(account_id=account.id, broker_activity_id="missing", symbol="SPY",
        side="buy", quantity=1, price=20, cost_known=False, filled_at=NOW, raw_payload={}))
    db.add(StockPaperOrder(id=7, account_id=account.id, client_order_id="order", symbol="SPY",
        side="buy", quantity=1, status="filled", source="strategy"))
    for i, value in enumerate([.03, -.01, .09]):
        db.add(StockTradeAttribution(source="test", source_key="round_trip:7" if i < 2 else "round_trip:8",
            revision=i+1, attribution_sha256=str(i)*64, strategy_type="test", symbol="SPY",
            opened_at=NOW-timedelta(days=2), closed_at=NOW-timedelta(days=1),
            exit_cause="exit", costs_known=False, gross_return=value, is_loss=value < 0, detail={}))
    db.commit()
    ledger = ledger_evidence(db, account, NOW)
    assert ledger["missing_fees"] == 1 and not ledger["verified"]
    # Alpaca paper never reports a per-fill fee: the count is labelled, and still blocks verification.
    assert account.broker == "alpaca_paper" and ledger["broker_reports_fill_fees"] is False
    account.broker = "other_broker"
    other = ledger_evidence(db, account, NOW)
    assert other["broker_reports_fill_fees"] is True and not other["verified"]
    account.broker = "alpaca_paper"
    assert ledger_evidence(db, None, NOW)["broker_reports_fill_fees"] is None
    result = trade_comparison(db, NOW-timedelta(days=3), NOW, ["SPY"], False, account.id)
    assert result == {"closed": 1, "known_costs": 0, "mean_net_pct": None, "mean_gross_pct": -1}


def test_cost_stress_reprices_the_same_trades():
    from app.services.learning_evidence import stressed_mean_pct
    rate = .0005
    base = ((1 - rate) / (1 + rate)) ** 2
    stressed = ((1 - 2 * rate) / (1 + 2 * rate)) ** 2
    stats = {"mean_return": 1.003 * base - 1, "sample_count": 3}
    assert stats["mean_return"] > 0
    assert stressed_mean_pct(stats, rate, rate) == pytest.approx(100 * (1.003 * stressed - 1))
    assert stressed_mean_pct(stats, rate, rate) < 0
    assert stressed_mean_pct({"sample_count": 0}, rate, rate) is None


def test_partial_today_bar_cannot_enter_qualified_training(book):
    db, account = book
    account.accounting_verified = account.costs_known = True
    seed(db)
    db.add(MarketPrice(symbol="SPY", price_date=NOW.date(), open=120, high=121, low=119,
                       close=120, adjusted_close=120, volume=100, source="yahoo_chart", imported_at=NOW))
    db.commit()
    with patch.object(cycles, "evaluate_cycle_prerequisites", return_value={"paper_ledger": {"status": "pass"}}):
        cycle, _ = request(db)
        assert cycle.status == "deferred"
        assert "last completed session" in cycle.last_reason
        assert not cycle.training_job_id
