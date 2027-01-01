"""The research process publishes and stores its work in a few statements, with the same rows as before.

On 2026-12-26, at production's round-trip time, publishing one batch took
0.7 s a scope (300 s for 450) and two minutely housekeeping jobs took 2.7
hours a day, all of it on the only research process.
"""
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import (
    Notification,
    Asset, AuditLog, ModelPrediction, ModelValidationFold, StockLearningWorkerDispatch as Dispatch, Strategy,
    StrategyBacktest, StrategyExperiment,
)
from app.services import experiments, model_tracking
from app.services.audit import write_audit_log, write_audit_logs
from app.tasks import jobs
from app.tasks.celery_app import LEARNING_FAST_QUEUE, celery_app


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _statements(db, work):
    seen = []
    # SQLite inserts row by row where PostgreSQL sends one statement: leave inserts out.
    listener = lambda conn, cursor, sql, *rest: sql.startswith("INSERT") or seen.append(sql)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        result = work()
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return result, len(seen)


def _seed(db, symbols):
    for index in range(symbols):
        db.add(Asset(symbol=f"S{index:02d}", name="x", asset_type="stock", is_active=True))
    # Two strategies with settings to test: one with none (the ensemble) is left out of a batch.
    for slug in ("macd_momentum", "moving_average_crossover"):
        db.add(Strategy(name=slug, strategy_type=slug, parameters={}, is_active=True, current_status="research"))
    db.commit()


def _batch(db, publish):
    with patch.object(jobs, "_run_job", lambda _name, work: work(db)), \
            patch.object(jobs.strategy_learning_scope_job, "apply_async", side_effect=publish) as send, \
            patch("app.services.parameter_application.agenda_strategy_order", side_effect=lambda _db, rows: rows):
        return jobs.strategy_learning_batch_job.run(), send


def test_a_batch_publishes_every_scope_once_and_records_its_task(db):
    _seed(db, 3)
    result, send = _batch(db, lambda **kwargs: SimpleNamespace(id=kwargs["task_id"]))
    rows = db.query(Dispatch).order_by(Dispatch.id).all()
    assert (result["status"], result["queued_scopes"], result["unavailable_scopes"]) == ("queued", 6, 0)
    assert {row.status for row in rows} == {"published"} and len({row.task_id for row in rows}) == 6
    assert [(call.kwargs["task_id"], call.kwargs["args"], call.kwargs["queue"]) for call in send.call_args_list] == [
        (row.task_id, [row.symbol, row.strategy_slug, row.max_candidates, row.id], "learning") for row in rows]


def test_the_batch_statement_count_does_not_grow_with_its_scopes(db):
    counts = []
    for symbols in (2, 12):
        db.query(Asset).delete(), db.query(Strategy).delete(), db.commit()
        _seed(db, symbols)
        _result, count = _statements(db, lambda: _batch(db, lambda **kwargs: SimpleNamespace(id=kwargs["task_id"])))
        counts.append(count)
    assert counts[0] == counts[1] <= 8


def test_a_scope_a_worker_already_took_keeps_the_workers_state(db):
    _seed(db, 2)

    def publish(**kwargs):
        row = db.get(Dispatch, kwargs["args"][3])
        if row.symbol == "S00":
            row.status, row.attempt_count = ("running", 1) if row.strategy_slug == "macd_momentum" else ("succeeded", 1)
            db.commit()
        return SimpleNamespace(id=kwargs["task_id"])

    _batch(db, publish)
    states = {(row.symbol, row.strategy_slug): row.status for row in db.query(Dispatch)}
    assert states == {("S00", "macd_momentum"): "running", ("S00", "moving_average_crossover"): "succeeded",
                      ("S01", "macd_momentum"): "published", ("S01", "moving_average_crossover"): "published"}


def test_scopes_the_queue_refused_are_failed_and_recovered(db):
    _seed(db, 2)

    def publish(**kwargs):
        if kwargs["args"][0] == "S01":
            raise ConnectionError("queue is down")
        return SimpleNamespace(id=kwargs["task_id"])

    result, _send = _batch(db, publish)
    assert (result["status"], result["unavailable_scopes"]) == ("partially_queued", 2)
    failed = db.query(Dispatch).filter(Dispatch.status == "failed").all()
    assert {(row.symbol, row.error_type, row.error_message) for row in failed} == {
        ("S01", "ConnectionError", "queue is down")}
    assert _recover(db) == {row.id for row in failed}


def _recover(db, queue_started=None):
    with patch.object(jobs, "_run_job", lambda _name, work: work(db)), \
            patch.object(jobs, "_queue_started_at", return_value=queue_started), \
            patch.object(jobs.strategy_learning_scope_job, "apply_async",
                         side_effect=lambda **kwargs: SimpleNamespace(id=f"again-{kwargs['args'][3]}")):
        return {item["dispatch_id"] for item in jobs.recover_unpublished_strategy_learning_scopes_job.run()["queued"]}


def test_recovery_leaves_a_plan_that_is_still_being_published(db):
    now = datetime.utcnow()
    for name, status, age in (("NEW", "planned", 5), ("LOST", "planned", 180), ("FAILED", "failed", 5),
                              ("SENT", "published", 900)):
        db.add(Dispatch(batch_id="b", symbol=name, strategy_slug="ensemble", status=status,
                        created_at=now - timedelta(seconds=age)))
    db.add(Dispatch(batch_id="b", symbol="EXPIRED", strategy_slug="ensemble", status="running", created_at=now,
                    lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    db.commit()
    names = {row.id: row.symbol for row in db.query(Dispatch)}
    assert {names[item] for item in _recover(db)} == {"LOST", "FAILED", "EXPIRED"}


def test_scopes_lost_with_the_queue_are_sent_again_once(db):
    """The queue keeps nothing over a restart: a scope it held stayed "published" for good."""
    now = datetime.utcnow()
    for name, created, sent in (("LOST", 3, 3), ("RESENT", 3, 0.5), ("AFTER", 0.5, 0.5), ("OLD", 30, 30)):
        db.add(Dispatch(batch_id="b", symbol=name, strategy_slug="ensemble", status="published",
                        created_at=now - timedelta(hours=created), updated_at=now - timedelta(hours=sent)))
    db.commit()
    names = {row.id: row.symbol for row in db.query(Dispatch)}
    assert _recover(db, None) == set()  # the queue does not say when it started
    assert {names[item] for item in _recover(db, now - timedelta(hours=1))} == {"LOST"}
    assert db.query(Dispatch).filter_by(symbol="LOST").one().task_id.startswith("again-")
    assert _recover(db, now - timedelta(hours=1)) == set()


@pytest.mark.parametrize("info,expected", [({"uptime_in_seconds": "3600"}, 3600), ({}, None), (ConnectionError, None)])
def test_the_queue_start_time_comes_from_the_queue_server(info, expected):
    client = SimpleNamespace(close=lambda: None, info=lambda _section: info)
    if info is ConnectionError:
        def refuse(_section):
            raise jobs.redis.ConnectionError("down")
        client.info = refuse
    with patch.object(jobs.redis.Redis, "from_url", return_value=client):
        started = jobs._queue_started_at()
    if expected is None:
        assert started is None
    else:
        assert abs((datetime.utcnow() - started).total_seconds() - expected) < 5


def test_a_recent_listing_is_skipped_instead_of_retried_every_minute(db):
    from app.models import Notification
    from app.services.trusted_data import TooFewObservations, UntrustedMarketData, validate_history

    source = "strategy_learning_scope_job:NEWCO:macd_momentum"
    db.add(Asset(symbol="NEWCO", name="x", asset_type="stock", is_active=True))
    row = Dispatch(batch_id="b", symbol="NEWCO", strategy_slug="macd_momentum", status="published")
    db.add_all([row, Notification(category="scheduled_job", severity="critical", source=source, title="t",
                                  message="m", status="open")])
    db.commit()

    def run(error):
        with patch.object(jobs, "_run_job", lambda _name, work: work(db)), \
                patch.object(jobs, "run_strategy_experiments", side_effect=error):
            return jobs.strategy_learning_scope_job.run("NEWCO", "macd_momentum", 3, row.id)

    # Any other fault in the data still fails, is reported and is tried again.
    with pytest.raises(UntrustedMarketData):
        run(UntrustedMarketData("Market prices are stale or future dated."))
    assert row.status == "failed" and _recover(db) == {row.id}

    import pandas as pd
    with pytest.raises(TooFewObservations) as short:
        validate_history(pd.DataFrame({"date": []}), minimum=100)
    result = run(short.value)
    assert (result["status"], result["resolved_alerts"]) == ("skipped", 1)
    assert (row.status, row.error_type) == ("succeeded", "skipped")
    assert db.query(Notification).filter_by(source=source).one().status == "resolved"
    assert _recover(db) == set()


def test_a_waiting_job_is_not_handed_out_twice_within_the_hour():
    timeout = celery_app.conf.broker_transport_options["visibility_timeout"]
    assert timedelta(hours=2) <= timedelta(seconds=timeout) <= timedelta(hours=6)

def test_tests_that_keep_failing_do_not_shut_out_newer_ones(db):
    then = datetime.utcnow() - timedelta(hours=1)
    for n in range(40):
        db.add(Notification(category="scheduled_job", severity="critical", status="open", title="t",
                            source=f"strategy_learning_scope_job:S{n:02}:ensemble", payload={},
                            created_at=then + timedelta(seconds=n), updated_at=then + timedelta(seconds=n)))
    db.commit()
    sent = []
    with patch.object(jobs, "_run_job", lambda _name, work: work(db)), \
            patch.object(jobs.strategy_learning_scope_job, "apply_async",
                         side_effect=lambda **kwargs: sent.append(kwargs["args"][0]) or SimpleNamespace(id="again")):
        jobs.retry_failed_strategy_learning_scopes_job.run()
        assert sent == [f"S{n:02}" for n in range(32)]
        jobs.retry_failed_strategy_learning_scopes_job.run()
        assert sent[32:] == [f"S{n}" for n in range(32, 40)]


def test_minutely_housekeeping_stays_off_the_research_process_and_does_not_pile_up():
    beat = {entry["task"]: entry for entry in celery_app.conf.beat_schedule.values()}
    for name in ("recover_unpublished_strategy_learning_scopes_job", "retry_failed_strategy_learning_scopes_job"):
        task = f"app.tasks.jobs.{name}"
        assert celery_app.conf.task_routes[task] == {"queue": LEARNING_FAST_QUEUE}
        assert beat[task]["schedule"] == 60 and beat[task]["options"]["expires"] < 60


def _chain_is_intact(db):
    previous = None
    for row in db.query(AuditLog).order_by(AuditLog.id):
        fields = {key: getattr(row, key) for key in (
            "event_type", "entity_type", "entity_id", "action", "status", "message", "payload", "previous_event_sha256")}
        assert row.previous_event_sha256 == previous
        assert row.event_sha256 == hashlib.sha256(
            json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()
        previous = row.event_sha256
    return True


def test_audit_events_written_together_form_the_same_chain(db):
    events = [{"event_type": "t", "action": "a", "status": "ok", "message": f"m{index}",
               "entity_id": index or None, "payload": {"n": index} if index else None} for index in range(4)]
    for item in events:
        write_audit_log(db, **item)
    db.commit()
    alone = [row.event_sha256 for row in db.query(AuditLog).order_by(AuditLog.id)]
    db.query(AuditLog).delete()
    db.commit()
    write_audit_logs(db, events)
    db.commit()
    assert [row.event_sha256 for row in db.query(AuditLog).order_by(AuditLog.id)] == alone
    write_audit_log(db, event_type="t", action="after", status="ok", message="next")
    db.commit()
    assert write_audit_logs(db, []) == [] and _chain_is_intact(db)


def _result(score):
    return {"score": score, "rejected": False, "rejection_reasons": [], "number_of_trades": 40, "max_drawdown": 0.05,
            "total_return": score, "annualized_return": 0.05, "sharpe_ratio": 1.0, "sortino_ratio": 1.0,
            "win_rate": 0.5, "profit_factor": 1.3, "excess_return": {}, "beats_baselines": {},
            "equity_curve": [{"date": "2025-01-02"}, {"date": "2025-06-02"}],
            "statistics": {"sharpe_per_period": 0.2, "observations": 300, "skewness": 0.0, "kurtosis": 3.0}}


def _experiments(db, scores, **kwargs):
    import pandas as pd

    prices = pd.DataFrame({"date": [f"d{index}" for index in range(420)]})
    proposals = [{"experiment_name": f"c{index}", "new_parameters": {"w": index}, "hypothesis": f"h{index}"}
                 for index in range(len(scores))]
    by_window = {None: 0.2} | dict(enumerate(scores))
    transactions = []

    def run_backtest(_symbol, _slug, _prices, _config, parameters, **_kwargs):
        transactions.append(db.in_transaction())
        return _result(by_window[parameters.get("w")])

    with patch.object(experiments, "trusted_history", return_value=(prices, "test")), \
            patch.object(experiments, "propose_parameter_experiments", return_value=proposals), \
            patch("app.services.backtester.run_backtest", side_effect=run_backtest):
        outcome = experiments.run_strategy_experiments(db, symbol="S00", strategy_slug="macd_momentum", **kwargs)
    assert not any(transactions)  # no transaction is left open while a backtest computes
    return outcome


def test_experiments_store_each_candidate_with_its_own_backtest_and_audit_event(db):
    _seed(db, 1)
    outcome = _experiments(db, [0.3, 0.1, 0.25])
    backtests = db.query(StrategyBacktest).order_by(StrategyBacktest.id).all()
    rows = db.query(StrategyExperiment).order_by(StrategyExperiment.id).all()
    audits = db.query(AuditLog).order_by(AuditLog.id).all()
    assert [float(row.score) for row in backtests] == [0.2, 0.3, 0.1, 0.25]
    assert outcome["baseline_backtest_id"] == backtests[0].id
    assert [row.experiment_name for row in rows] == ["c0", "c1", "c2"]
    for row, backtest, audit, score in zip(rows, backtests[1:], audits, [0.3, 0.1, 0.25]):
        assert row.backtest_result_id == backtest.id and row.new_parameters == backtest.parameters
        assert row.paper_result_summary["old_backtest_id"] == backtests[0].id
        assert row.paper_result_summary["candidate_backtest_id"] == backtest.id
        assert row.paper_result_summary["new_score"] == score
        assert audit.entity_id == row.id and audit.payload == row.paper_result_summary
    assert len(audits) == 3 and _chain_is_intact(db)


def test_the_promoted_candidate_carries_its_own_experiment_id(db):
    _seed(db, 1)
    with patch.object(experiments, "_decision", return_value=("promoted", "passed")):
        outcome = _experiments(db, [0.3, 0.5, 0.4], apply_promotions=True, governed=True)
    best = db.query(StrategyExperiment).filter(StrategyExperiment.experiment_name == "c1").one()
    assert outcome["promoted_candidate"]["experiment_id"] == best.id
    assert outcome["promoted_candidate"]["parameters"] == {"w": 1}
    assert db.query(Strategy).filter(Strategy.strategy_type == "macd_momentum").one().parameters == {}


def test_a_failed_store_leaves_no_half_of_an_experiment(db):
    _seed(db, 1)
    with patch.object(experiments, "write_audit_logs", side_effect=RuntimeError("connection lost")), \
            pytest.raises(RuntimeError):
        _experiments(db, [0.3])
    db.rollback()
    assert db.query(StrategyBacktest).count() == db.query(StrategyExperiment).count() == 0


def test_a_model_run_stores_folds_in_order_and_never_rewrites_a_scored_prediction(db):
    def run(up):
        folds = [{"horizon_days": 5, "fold": index, "sample_size": 21, "accuracy": 0.5, "brier_score": 0.2}
                 | {key: "2025-01-02" for key in ("train_start", "train_end", "test_start", "test_end")}
                 for index in range(1, 13)]
        result = {"symbol": "S00", "prediction_date": "2026-10-02", "latest_features": {}, "walk_forward": folds,
                  "predictions": [{"horizon_days": horizon, "probability_up": up, "probability_down": 1 - up,
                                   "expected_return": 0.01, "probabilities_by_model": {}} for horizon in (1, 5, 20)]}
        with patch.object(model_tracking, "trusted_history", return_value=(object(), "database:yfinance")), \
                patch.object(model_tracking, "predict_probabilities", return_value=result):
            return _statements(db, lambda: model_tracking.run_and_persist_model_predictions(db, "S00"))

    # One horizon is already stored, and the same horizon from another source is not it.
    for source in ("database:yfinance", "database:other"):
        db.add(ModelPrediction(symbol="S00", prediction_date=date(2026, 10, 2), horizon_days=5, probability_up=0.1,
                               probability_down=0.9, expected_return=0, source=source, features={},
                               probabilities_by_model={}, is_realized=False))
        db.commit()
    first, _count = run(0.6)
    assert first["saved_prediction_ids"][1] == 1
    folds = db.query(ModelValidationFold).order_by(ModelValidationFold.id).all()
    assert [row.id for row in folds] == first["saved_validation_fold_ids"] and [row.fold for row in folds] == [*range(1, 13)]
    db.get(ModelPrediction, 1).is_realized = True
    db.commit()
    second, _count = run(0.7)
    assert second["saved_prediction_ids"] == first["saved_prediction_ids"]
    stored = {row.id: float(row.probability_up) for row in db.query(ModelPrediction)}
    assert [stored[item] for item in second["saved_prediction_ids"]] == [0.7, 0.6, 0.7] and stored[2] == 0.1
    assert _chain_is_intact(db)
