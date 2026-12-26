import gzip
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
from app.services.stock_training_jobs import create_stock_training_job, run_stock_training_job, StockTrainingError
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


def test_research_run_is_not_scheduled_and_its_training_path_still_works(book):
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
        # The forecast names the holdout the coming run will reserve, before it runs.
        from app.services.training_forecast import build_forecast
        with patch.object(settings, "stock_learning_default_symbols", ["SPY"]):
            expected = build_forecast(db, now=NOW)
        assert expected["status"] == "ok" and expected["provider"] == "yahoo_chart"
        assert expected["research"]["eligible_now"] and expected["qualified"]["eligible_now"]
        # The scheduled run stops here: its score would use up dates the next bindable model needs.
        cycle2, duplicate = request(db)
        assert cycle2 == cycle and not duplicate
        assert (cycle.status, cycle.stage) == ("deferred", "preflight") and "fresh dates" in cycle.last_reason
        db.commit()
        assert not request(db)[1]  # asked again at the day's second slot, not remembered as done
        for untouched in (StockTrainingJob, StockHoldoutReservation, StockDatasetSnapshot):
            assert db.query(untouched).count() == 0
        # Research runs made before that rule, or by hand, keep working: train one and attach it to the cycle.
        job, _ = create_stock_training_job(db, symbols=["SPY"], cutoff_at=LAST, provider="yahoo_chart",
                                           horizon_bars=5, actor="researcher")
        cycle.training_job_id, cycle.snapshot_id = job.id, job.snapshot_id
        cycle.status, cycle.stage = "queued", "training"
        assert cycle.gates["paper_ledger"]["status"] == "fail"
        assert cycle.provider == "yahoo_chart" and cycle.cutoff_date == LAST
        assert db.get(StockDatasetSnapshot, cycle.snapshot_id).metadata_json["binding_eligible"] is False
        db.commit()
        result = run_stock_training_job(db, cycle.training_job_id)
        assert result["status"] == "succeeded", db.get(StockTrainingJob, cycle.training_job_id).failure_detail
        cycles.sync_cycle_from_training_job(db, cycle.training_job_id)
        db.commit()
        assert cycle.status == "complete" and cycle.binding_id is None
        assert cycles.start_scheduled_learning_trial(db, cycle.cycle_id).binding_id is None
        comparison = learning_status(db, account, NOW)["comparison"]
        assert comparison["market"]["through"] == LAST.isoformat()
        assert comparison["paper"]["mean_net_pct"] is None
        # The benchmark diagnostic reproduces the trainer's trades from the stored predictions.
        decisions = comparison["decisions"]
        assert decisions["status"] == "ok", decisions
        assert decisions["model_trades"] == comparison["model_trades"]
        assert decisions["universe_size"] == 1 and decisions["differing"]["count"] == 0
        assert cycle.evidence["comparison"]["decisions"] == decisions
        # A publish replaces the deployment's disk: the stored copy still answers.
        from pathlib import Path
        from app.models import StockModelPredictionFile, StockModelRegistry
        from app.services import learning_evidence
        model = db.query(StockModelRegistry).one()
        kept = {row.name: row for row in db.query(StockModelPredictionFile).filter_by(run_id=model.run_id)}
        assert set(kept) == {"final_holdout_predictions.csv", "walkforward_predictions.csv", "final_holdout_features.csv"}
        # The evidence report counts this model's holdout trades and knows the signals behind them.
        evidence = learning_status(db, account, NOW)["evidence"]
        assert evidence["status"] == "ok" and evidence["models"] == 1
        assert evidence["sequential"]["count"] == comparison["model_trades"]
        assert evidence["attribution"]["signals_known_for"] == comparison["model_trades"]
        assert kept["final_holdout_predictions.csv"].sha256 == model.training_metadata["files"]["final_holdout_predictions.csv"]
        (Path(model.artifact_path) / "final_holdout_predictions.csv").unlink()
        learning_evidence._DECISIONS.clear()
        assert learning_evidence.decisions_for_run(db, model.run_id) == decisions
        # A research-only model can never be bound, so its model files are not kept ...
        import shutil
        from app.models import StockArtifactBlob
        from app.services import artifact_store
        from app.services import stock_training_jobs as jobs
        snapshot = db.get(StockDatasetSnapshot, model.snapshot_id)
        assert db.query(StockArtifactBlob).count() == 0 and not artifact_store.files_kept(db, model, snapshot)
        # ... but once kept, the whole artifact survives a publish that replaces the disk.
        (Path(model.artifact_path) / "final_holdout_predictions.csv").write_bytes(
            gzip.decompress(kept["final_holdout_predictions.csv"].content_gzip))
        assert jobs._keep_trial_files(db, model, snapshot.metadata_json)
        assert artifact_store.files_kept(db, model, snapshot)
        stored = db.query(StockArtifactBlob).count()
        assert stored == len(set(model.training_metadata["files"].values()) | {
            model.manifest_sha256, snapshot.artifact_sha256, snapshot.metadata_json["snapshot_manifest_sha256"]})
        assert jobs._keep_trial_files(db, model, snapshot.metadata_json) and db.query(StockArtifactBlob).count() == stored
        shutil.rmtree(Path(model.artifact_path).parent)
        shutil.rmtree(Path(snapshot.artifact_path).parent)
        verified = jobs.validate_registered_stock_model(model, jobs._dataset_from_record(snapshot))
        assert verified == model.training_metadata
        import joblib
        assert hasattr(joblib.load(Path(model.artifact_path) / "selected_model.joblib"), "predict_proba")
        # A stored file that no longer matches its digest is refused, not written.
        shutil.rmtree(model.artifact_path)
        blob = db.get(StockArtifactBlob, model.training_metadata["files"]["selected_model.joblib"])
        blob.content_gzip = gzip.compress(b"not the model")
        db.flush()
        with pytest.raises(StockTrainingError, match="Registered model artifact is missing"):
            jobs.validate_registered_stock_model(model, jobs._dataset_from_record(snapshot))
        assert not Path(model.artifact_path).exists()
        assert not [p for p in Path(model.artifact_path).parent.iterdir() if p.name.startswith(".restore-")]
        db.rollback()
        dates = db.query(StockHoldoutReservation).one()
        window = expected["research"]["holdout_if_run_now"]
        assert (dates.period_start.date().isoformat(), dates.period_end.date().isoformat()) == (window["start"], window["end"])
        # Once reserved, the same history is blocked for both kinds of model until new sessions arrive.
        with patch.object(settings, "stock_learning_default_symbols", ["SPY"]):
            after = build_forecast(db, now=NOW)
        assert after["reservations"][0]["kind"] == "research" and after["reservations"][0]["trigger"] == "manual"
        assert after["research"]["blocked_by"] == [dates.id] and after["qualified"]["blocked_by"] == [dates.id]
        assert after["research"]["runs"][0]["sessions_to_wait"] > 50
        assert after["qualified"]["runs"][0]["sessions_to_wait"] > after["research"]["runs"][0]["sessions_to_wait"]
        assert dates.period_start.date().isoformat() == comparison["from"]
        assert 50 <= (LAST - dates.period_start.date()).days < 100
        assert account.accounting_verified is False and account.costs_known is False
        # A second daily run is not a second chance to score the same outcomes.
        with patch("app.services.stock_training_jobs._now", return_value=NOW):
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


def _policy(ready, account):
    """Stand in for the paper commission policy and the active account lookup."""
    return (patch("app.services.broker.stock_paper_broker_status",
                  return_value={"paper_execution": {"ready": ready}}),
            patch("app.services.stock_paper_ledger.active_paper_account", return_value=account))


def test_paper_commission_policy_makes_the_ledger_paper_eligible(book):
    db, account = book
    db.add(StockPaperFill(account_id=account.id, broker_activity_id="no-fee", symbol="SPY",
        side="buy", quantity=1, price=20, cost_known=False, filled_at=NOW, raw_payload={}))
    db.commit()
    status, active = _policy(True, account)
    with status, active:
        ledger = ledger_evidence(db, account, NOW)
        # Costs are still not claimed as known: realized net P/L stays unavailable.
        assert ledger["missing_fees"] == 1 and not ledger["verified"]
        assert ledger["paper_cost_policy_ready"] and ledger["paper_eligible"]
        # Every other requirement still applies.
        assert not ledger_evidence(db, account, NOW + timedelta(minutes=16))["paper_eligible"]
        for field, value in (("reconciliation_required", True), ("unexplained_residual", True),
                             ("halt_reason", "halted"), ("status", "halted"), ("broker", "other_broker")):
            before = getattr(account, field)
            setattr(account, field, value)
            assert not ledger_evidence(db, account, NOW)["paper_eligible"], field
            setattr(account, field, before)
    status, active = _policy(False, account)
    with status, active:
        assert not ledger_evidence(db, account, NOW)["paper_eligible"]
    status, active = _policy(True, None)
    with status, active:
        assert not ledger_evidence(db, account, NOW)["paper_eligible"]
    with patch("app.services.broker.stock_paper_broker_status", side_effect=RuntimeError("down")), \
         patch("app.services.stock_paper_ledger.active_paper_account", return_value=account):
        assert not ledger_evidence(db, account, NOW)["paper_eligible"]
    assert ledger_evidence(db, None, NOW)["paper_eligible"] is False


def test_policy_ready_run_is_qualified_not_research_only(book):
    db, account = book
    seed(db)
    status, active = _policy(True, account)
    with (status, active,
          patch.object(cycles, "feed_status", return_value={"status": "ready", "entitlement_state": "verified"}),
          patch.object(cycles, "_scheduler_health", return_value={"healthy": True}),
          patch.object(cycles, "_readiness_history_gate", return_value={"status": "pass"}),
          patch("app.services.stock_training_jobs._now", return_value=NOW)):
        # The morning attempt comes before the ledger qualifies. It must not cost the qualified run its dates.
        with patch("app.services.broker.stock_paper_broker_status",
                   return_value={"paper_execution": {"ready": False}}):
            early, _ = request(db)
        assert early.status == "deferred" and early.evidence["research_only"] is True
        assert db.query(StockHoldoutReservation).count() == 0
        db.commit()
        from app.services.training_forecast import build_forecast
        with patch.object(settings, "stock_learning_default_symbols", ["SPY"]):
            window = build_forecast(db, now=NOW)["qualified"]["holdout_if_run_now"]
        cycle, _ = request(db)
        assert cycle.status == "queued" and cycle.cycle_id != early.cycle_id, cycle.last_reason
        held = db.query(StockHoldoutReservation).one()
        assert (held.period_start.date().isoformat(), held.period_end.date().isoformat()) == (window["start"], window["end"])
        assert cycle.evidence["research_only"] is False
        assert account.accounting_verified is False and account.costs_known is False
        gate = cycle.gates["paper_ledger"]
        assert gate["status"] == "pass"
        assert gate["evidence"]["basis"] == "alpaca_paper_commission_policy"
        assert gate["evidence"]["all_in_costs_verified"] is False
        # Today's cutoff ending at the last completed session: a bindable snapshot.
        assert cycle.cutoff_date == NOW.date()
        assert db.get(StockDatasetSnapshot, cycle.snapshot_id).metadata_json["binding_eligible"] is True
        db.commit()
        # Admission re-checks the ledger now, not at request time.
        with patch("app.services.broker.stock_paper_broker_status",
                   return_value={"paper_execution": {"ready": False}}):
            refused = cycles.start_scheduled_learning_trial(db, cycle.cycle_id)
            assert refused.binding_id is None and "paper commission policy" in refused.last_reason
