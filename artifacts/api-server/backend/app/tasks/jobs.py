from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
from decimal import Decimal
import logging
import os
import time
from typing import Callable
from uuid import uuid4

import redis
from sqlalchemy import and_, or_, select, text, update
from sqlalchemy import inspect as sqlalchemy_inspect
from sqlalchemy.exc import DBAPIError, InterfaceError, InternalError, OperationalError
from sqlalchemy.types import JSON

from app.core.config import settings
from app.db.session import SessionLocal, is_deadlock
from app.services.economic_data import import_economic_indicators
from app.services.decision_journal import refresh_decision_journal_outcomes, update_strategy_memory_from_journal
from app.services.deployment_monitor import run_deployment_monitor
from app.services.experiments import run_strategy_experiments
from app.services.governance import evaluate_strategy_governance
from app.services.market_data import import_market_prices
from app.services.intraday_data import ingest_corporate_actions, collect_scheduled_intraday
from app.services.market_regime import detect_and_store_market_regime
from app.services.memory_replay import run_memory_replay_gate_monitor
from app.services.model_tracking import run_and_persist_model_predictions, score_realized_predictions
from app.services.notifications import create_notification, resolve_successful_job_notifications, rewrite_alert
from app.services.paper_trading import reconcile_open_paper_trades, run_paper_signal, update_all_strategy_memory
from app.services.risk_actions import evaluate_portfolio_risk_actions
from app.services.trade_candidates import get_trade_candidate_snapshot
from app.services.trusted_data import TooFewObservations, UntrustedMarketData
from app.services.stock_training_jobs import (
    StockTrainingError,
    create_stock_training_job,
    enqueue_stock_training_job,
    recover_stock_training_jobs,
    run_stock_training_job,
)
from app.services.stock_monitoring import run_stock_monitoring
from app.services.stock_recovery import reconcile_inflight_stock_orders_on_restart
from app.services.live_broker import LiveBrokerError, reconcile_live_broker_account
from app.services.stock_forward_trial import observe_trial, execute_pending_decisions, start_trial, evaluate_trial
from app.models import ScalpResearchRun, StockPaperTrial
from app.tasks.celery_app import SCALP_RESEARCH_QUEUE, celery_app
from app.models import Asset, Notification, PaperTrade, Strategy, StockLearningWorkerDispatch, StockTrainingJob
from app.services.stock_learning_cycle import (
    create_learning_cycle,
    run_automatic_paper_promotion_job,
    run_scheduled_paper_trial_handoff_job,
    scheduled_learning_control_projection,
    sync_cycle_from_training_job,
    sync_cycle_from_trial,
    sync_cycle_observability,
)
from app.services.agent_research import run_agent_research, refresh_agent_research_evaluations
from app.services.scalp_research import create_scalp_research_run, expire_stale_scalp_research_runs, run_scalp_research

logger = logging.getLogger(__name__)

LEARNING_DISPATCH_LEASE = timedelta(minutes=15)
# A batch publishes its plan within seconds; an older "planned" scope was
# left behind by a publisher that died.
LEARNING_PUBLISH_GRACE = timedelta(minutes=2)
# A scope sent to a queue that has since restarted empty is sent again if it is
# at most this old; an older one is left to the batches planned after it.
LEARNING_LOST_MAX_AGE = timedelta(days=1)
LEARNING_FAILURE_RETRY_COOLDOWN = timedelta(minutes=5)


def _json_safe(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _normalize_pending_json(db) -> None:
    """Prevent provider/lineage JSON columns from receiving Decimal values."""
    # Include loaded persistent objects because SQLAlchemy's mutable JSON
    # tracking does not always mark a nested dictionary dirty.
    for instance in (*db.new, *db.dirty, *db.identity_map.values()):
        for attribute in sqlalchemy_inspect(instance).mapper.column_attrs:
            column = attribute.columns[0]
            if isinstance(column.type, JSON):
                value = getattr(instance, attribute.key)
                setattr(instance, attribute.key, _json_safe(value))


REDIS_LOCKED_JOBS = frozenset(
    {
        "intraday_market_data_import",
        "iex_research_collection_job",
        "delayed_sip_collection_job",
        "scheduled_scalp_research_job",
        "expire_stale_scalp_research_runs_job",
        "stock_forward_trial_observe_job",
        "stock_forward_trial_reconcile_job",
        "stock_monitoring_job",
        "strategy_edge_decay_job",
    }
)
REDIS_JOB_LOCK_TTL_SECONDS = 15 * 60
INTRADAY_TASK_SOFT_TIME_LIMIT_SECONDS = 45
INTRADAY_TASK_TIME_LIMIT_SECONDS = 55
INTRADAY_JOB_LOCK_TTL_SECONDS = INTRADAY_TASK_TIME_LIMIT_SECONDS + 65
IEX_TASK_SOFT_TIME_LIMIT_SECONDS = 110
IEX_TASK_TIME_LIMIT_SECONDS = 120
# Research scopes can spend several minutes on broker-history retrieval and
# bounded experiment evaluation. Keep the task finite, but give one-scope
# retries enough time to finish instead of turning a slow data source into a
# repeated scheduler incident.
LEARNING_TASK_SOFT_TIME_LIMIT_SECONDS = 30 * 60
LEARNING_TASK_TIME_LIMIT_SECONDS = 35 * 60
IEX_JOB_LOCK_TTL_SECONDS = IEX_TASK_TIME_LIMIT_SECONDS + 60
REDIS_LOCK_RETRY_DELAYS_SECONDS = (0.25, 0.75, 1.5)
FEATURE_REFRESH_THROTTLE_SECONDS = 10 * 60
FEATURE_REFRESH_THROTTLE_KEY = "trading:scheduled-refresh:daily_feature_generation"


def _queue_feature_refresh() -> str | None:
    """Queue at most one IEX-triggered feature refresh per throttle window."""
    client = redis.Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
        health_check_interval=15,
    )
    try:
        if not client.set(
            FEATURE_REFRESH_THROTTLE_KEY,
            "1",
            nx=True,
            ex=FEATURE_REFRESH_THROTTLE_SECONDS,
        ):
            return None
        try:
            return daily_feature_generation.apply_async(
                queue="market_data", expires=60 * 60
            ).id
        except Exception:
            client.delete(FEATURE_REFRESH_THROTTLE_KEY)
            raise
    finally:
        client.close()


def _close_job_lock_client(client, job_name: str) -> None:
    try:
        client.close()
    except Exception as exc:
        # Cleanup must not hide the work result or the original failure.
        logger.error(
            "Scheduled job Redis client cleanup failed: job=%s error_type=%s",
            job_name, type(exc).__name__,
        )


# Deletes the lease only if it still holds the value that was read.
_DELETE_IF_UNCHANGED = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"


def _release_previous_boot_lease(client, key: str, boot_id: str, job_name: str) -> bool:
    """Drop a lease taken before this boot (``PAPER_BOOT_ID``); True if dropped.

    A deploy kills workers mid-run and their leases outlived them for the full
    TTL: on 2026-11-05 the one-minute restart reconciler skipped itself for
    15 minutes after a publish, the account snapshot aged past the five-minute
    reservation limit and every new order was blocked. Only a new gateway
    process gets a new boot id, so a lease from another boot has no live
    owner here. On PostgreSQL the advisory lock in ``_run_job`` still guards
    against an overlapping old instance.
    """
    holder = client.get(key)
    if holder is None:
        return False
    text_value = holder.decode() if isinstance(holder, bytes) else str(holder)
    if text_value.startswith(f"{boot_id}:"):
        return False  # held by a live worker of this boot
    released = bool(client.eval(_DELETE_IF_UNCHANGED, 1, key, holder))
    if released:
        logger.warning("Released scheduled job lease left by a previous boot: job=%s", job_name)
    return released


def _acquire_job_lock(job_name: str):
    """Acquire a Redis lease for jobs whose cadence must not overlap.

    PostgreSQL advisory locks additionally protect PostgreSQL deployments.
    Redis provides coordination for both PostgreSQL and SQLite. An outage is
    an operational failure, not permission to
    run an uncoordinated market-data or broker-reconciliation task.
    """
    client = redis.Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
        health_check_interval=15,
    )
    acquired = False
    try:
        last_error = None
        for delay in (0.0, *REDIS_LOCK_RETRY_DELAYS_SECONDS):
            if delay:
                time.sleep(delay)
            try:
                client.ping()
                last_error = None
                break
            except redis.RedisError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        lock_ttl = (
            INTRADAY_JOB_LOCK_TTL_SECONDS
            if job_name == "intraday_market_data_import"
            else IEX_JOB_LOCK_TTL_SECONDS
            if job_name == "iex_research_collection_job"
            else REDIS_JOB_LOCK_TTL_SECONDS
        )
        key = f"trading:scheduled-job:{job_name}"
        lock = client.lock(key, timeout=lock_ttl, blocking=False)
        boot_id = (os.environ.get("PAPER_BOOT_ID") or "").strip()
        # The token names the boot that took the lease, so the next boot can
        # tell a lease left by a process the deploy killed mid-run.
        options = {"token": f"{boot_id}:{uuid4().hex}"} if boot_id else {}
        if not lock.acquire(blocking=False, **options):
            if not boot_id or not _release_previous_boot_lease(client, key, boot_id, job_name):
                return None
            if not lock.acquire(blocking=False, **options):
                return None
        acquired = True
        return lock
    except redis.RedisError as exc:
        raise RuntimeError(
            f"Redis coordination is unavailable for scheduled job {job_name}"
        ) from exc
    finally:
        if not acquired:
            _close_job_lock_client(client, job_name)


# Idempotent reconciliation/recovery jobs that Postgres may pick as a
# deadlock victim (seen 2026-11-04 between the broker and forward-trial
# reconciliations). A victim's transaction is rolled back whole, so the
# work is retried instead of failing and pausing paper trading.
DEADLOCK_RETRY_JOBS = frozenset({
    "stock_paper_broker_reconciliation_job",
    "stock_forward_trial_reconcile_job",
    "paper_auto_revalidation_job",
    "explained_halt_auto_resume_job",
})
DEADLOCK_RETRIES = 2


def _work_with_deadlock_retry(job_name: str, work: Callable, db) -> dict:
    attempt = 0
    while True:
        try:
            return work(db)
        except DBAPIError as exc:
            if job_name not in DEADLOCK_RETRY_JOBS or not is_deadlock(exc) or attempt >= DEADLOCK_RETRIES:
                raise
            attempt += 1
            db.rollback()
            logger.warning("Scheduled job deadlock victim; retrying: job=%s attempt=%s", job_name, attempt)
            time.sleep(0.25 * attempt)


# Results of a run that did not do its work: the job's failure alert stays open.
# Every other result closes it. The rule used to be a list of ten good results,
# so an alert of a job that reports "clear", "ran", "not_paused" or "partial"
# when all is well never closed. A cycle that ran to its end with refused
# orders ("partially_complete"), a monitoring pass that found a breach and a
# readiness snapshot that is "blocked" all did their work.
UNFINISHED_JOB_STATUSES = frozenset({
    "skipped", "failed", "error", "deferred", "halted", "unavailable", "unknown",
    "busy", "lease_busy", "in_progress", "running",
})


def _run_job(job_name: str, work: Callable) -> dict:
    db = SessionLocal()
    lock_key = int.from_bytes(sha256(f"job:{job_name}".encode()).digest()[:8], "big") % 2_147_483_647
    lock_acquired = False
    lock_acquisition_confirmed = False
    lock_connection = None
    redis_lock = None
    try:
        if job_name in REDIS_LOCKED_JOBS:
            redis_lock = _acquire_job_lock(job_name)
            if redis_lock is None:
                return {
                    "status": "skipped",
                    "job": job_name,
                    "reason": "duplicate scheduled job lease is active",
                }
        if db.get_bind().dialect.name == "postgresql":
            # Session.commit() returns its connection to the pool. Keep the
            # session-level advisory lock on a separately owned connection.
            # Autocommit keeps it out of a transaction: session locks do not
            # need one, and an open transaction would sit "idle in
            # transaction" for the whole job and trip the server's idle
            # transaction timeout on long jobs.
            lock_connection = db.get_bind().connect().execution_options(isolation_level="AUTOCOMMIT")
            lock_acquired = bool(lock_connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key}))
            lock_acquisition_confirmed = True
            if not lock_acquired:
                return {"status": "skipped", "job": job_name, "reason": "duplicate worker lease is active"}
        result = _work_with_deadlock_retry(job_name, work, db)
        # A later run that did its work is evidence that the prior incident is
        # over, whatever name it gives its result. Keep unrelated operator
        # alerts open.
        if not isinstance(result, dict) or result.get("status") not in UNFINISHED_JOB_STATUSES:
            # The work has returned, so anything it meant to keep is committed.
            # A long job can leave the session's connection unusable (the
            # server ends a transaction left idle for minutes; an earlier
            # statement error leaves it aborted). daily_news_import spent ten
            # minutes on network calls inside a read transaction, and its
            # cleanup then failed with InternalError on 14 of 16 days in
            # December 2026, so a failure alert of that job could not close.
            # The rollback hands that connection back and the second attempt
            # runs on a fresh one.
            for cleanup_attempt in (1, 2):
                try:
                    if resolve_successful_job_notifications(db, job_name):
                        db.commit()
                    break
                except Exception as notification_error:
                    db.rollback()
                    if cleanup_attempt == 1:
                        continue
                    # Notification cleanup is auxiliary. A successful market-data
                    # or reconciliation job must not be converted into a failure
                    # merely because an older/minimal database lacks notification
                    # tables or the notification store is temporarily unavailable.
                    logger.error(
                        "Successful scheduled job notification cleanup unavailable: job=%s error_type=%s",
                        job_name, type(notification_error).__name__,
                    )
        return result
    except Exception as exc:
        # Failure reporting must never commit pending effects of failed work.
        try:
            db.rollback()
            create_notification(
                db,
                category="scheduled_job",
                severity="critical",
                source=job_name,
                title=f"Scheduled job failed: {job_name}",
                message=str(exc),
                entity_type="job",
                payload={"job": job_name, "error": str(exc), "error_type": exc.__class__.__name__},
            )
            db.commit()
        except Exception as notification_error:
            # Row values and provider errors may contain secrets; log types only.
            logger.error(
                "Scheduled job failure notification unavailable: job=%s error_type=%s notification_error_type=%s",
                job_name, type(exc).__name__, type(notification_error).__name__,
            )
            db.rollback()
        raise
    finally:
        if lock_connection is not None:
            try:
                if not lock_acquisition_confirmed:
                    raise RuntimeError("Scheduled job advisory lock acquisition is uncertain")
                if lock_acquired and not lock_connection.scalar(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key}
                ):
                    raise RuntimeError("Scheduled job advisory lock ownership was lost")
            except Exception:
                logger.error("Scheduled job lock cleanup failed: job=%s", job_name)
                # A rollback does not release session-level locks. Never return
                # a connection with uncertain lock ownership to the pool.
                lock_connection.invalidate()
            finally:
                lock_connection.close()
        if redis_lock is not None:
            try:
                redis_lock.release()
            except Exception as exc:
                # Expiry/lost ownership can indicate that work outlived its
                # lease. Surface it without retrying already-completed work or
                # deleting a successor's token. Redis release checks ownership.
                logger.error(
                    "Scheduled job Redis lease cleanup failed: job=%s error_type=%s",
                    job_name, type(exc).__name__,
                )
            finally:
                _close_job_lock_client(redis_lock.redis, job_name)
        db.close()


@celery_app.task
def daily_market_data_import() -> dict:
    def work(db):
        # A newly configured execution symbol needs an Asset row before its
        # trusted daily history can be imported and evaluated.
        from app.services.seed import ensure_paper_execution_assets

        created_assets = ensure_paper_execution_assets(db)
        if created_assets:
            db.commit()
        assets = db.query(Asset).filter(Asset.is_active.is_(True)).order_by(Asset.symbol).all()
        results = [import_market_prices(db, asset.symbol, "5y") for asset in assets]
        corporate_actions = ingest_corporate_actions(db, [asset.symbol for asset in assets])
        journal = refresh_decision_journal_outcomes(db, source="daily_market_data_import", notify=True)
        replay_monitor = run_memory_replay_gate_monitor(db, source="daily_market_data_import", limit=60, top_k=3)
        agent_evaluation_updates = refresh_agent_research_evaluations(db)
        trusted_imported = sum(1 for result in results if result.get("trusted") is True)
        from app.services.notifications import tell_about_missing_prices

        tell_about_missing_prices(db, [asset.symbol for asset in assets])
        learning_refresh = None
        if trusted_imported:
            # Queue learning only after the new price history is committed by
            # this job. The batch remains paper-only and promotion-gated.
            learning_refresh = strategy_learning_batch_job.apply_async(
                queue="learning", expires=60 * 60
            ).id
        # Every provider down: the run must not count as done, nor close the
        # alert of an earlier failure.
        nothing_arrived = bool(assets) and not trusted_imported
        return {
            "status": "failed" if nothing_arrived else "complete",
            **({"reason": "no price provider returned any history"} if nothing_arrived else {}),
            "job": "daily_market_data_import",
            "created_assets": created_assets,
            "results": results,
            "trusted_assets": trusted_imported,
            "learning_refresh_task_id": learning_refresh,
            "corporate_actions": corporate_actions,
            "decision_journal": journal,
            "memory_replay_gate_monitor": replay_monitor,
            "agent_research_evaluation_updates": agent_evaluation_updates,
        }

    return _run_job("daily_market_data_import", work)

@celery_app.task(
    soft_time_limit=INTRADAY_TASK_SOFT_TIME_LIMIT_SECONDS,
    time_limit=INTRADAY_TASK_TIME_LIMIT_SECONDS,
    acks_late=True,
    reject_on_worker_lost=True,
)
def intraday_market_data_import() -> dict:
    # Deep in closed hours the previous session cannot change; run every eight
    # minutes there instead of back to back (intraday_data.deep_closed_hours).
    from app.services.intraday_data import closed_hours_import_wait, deep_closed_hours
    from app.services.operations_health import latest_intraday_import_run

    now = datetime.now(timezone.utc)
    if deep_closed_hours(now):
        wait = closed_hours_import_wait(now, latest_intraday_import_run())
        if wait is not None:
            return {
                "status": "skipped", "job": "intraday_market_data_import",
                "reason": "market closed: the last session was re-read under eight minutes ago",
                "next_run_in_seconds": round(wait),
            }

    def work(db):
        from app.services.operations_health import record_intraday_import_run

        started_at = datetime.now(timezone.utc)
        status = "failed"
        try:
            result = collect_scheduled_intraday(db)
            db.commit()
            status = str(result.get("status") or "unknown")
        finally:
            # Duration evidence for the operations health alert. Advisory
            # only: a Redis failure is logged and never fails the import.
            record_intraday_import_run(
                started_at=started_at, finished_at=datetime.now(timezone.utc), status=status,
            )
        return {"job": "intraday_market_data_import", **result}

    return _run_job("intraday_market_data_import", work)


# Network calls per symbol now; bound the whole run so a stuck provider
# cannot hold a worker indefinitely.
@celery_app.task(time_limit=30 * 60)
def daily_news_import() -> dict:
    def work(db):
        # Real headlines from the free providers (yfinance, then Nasdaq RSS).
        # This job used to store templated mock headlines for every active
        # symbol every morning, which the scanner then read as news.
        from app.services.news_sentiment import import_company_news

        symbols = [
            asset.symbol for asset in
            db.query(Asset).filter(Asset.is_active.is_(True)).order_by(Asset.symbol).all()
        ]
        # End the read transaction before the provider calls: they take about
        # ten minutes in all, and a transaction left open that long is ended
        # by the server, which broke this job's alert cleanup every day.
        db.rollback()
        results = []
        for symbol in symbols:
            try:
                results.append(import_company_news(db, symbol, "auto", mock_fallback=False))
            except Exception as exc:  # one symbol's provider error must not stop the rest
                db.rollback()
                results.append({"symbol": symbol, "status": "unavailable", "error": exc.__class__.__name__})
        imported = sum(int(item.get("rows_imported") or 0) for item in results)
        return {"status": "complete", "job": "daily_news_import", "rows_imported": imported,
                "unavailable": [item["symbol"] for item in results if item.get("status") == "unavailable"]}

    return _run_job("daily_news_import", work)


@celery_app.task(soft_time_limit=IEX_TASK_SOFT_TIME_LIMIT_SECONDS, time_limit=IEX_TASK_TIME_LIMIT_SECONDS)
def iex_research_collection_job() -> dict:
    if not settings.iex_research_enabled:
        return {"status": "disabled", "research_only": True}

    def work(db):
        from app.services.alpaca_research_data import collect_iex_research
        result = collect_iex_research(db)
        db.commit()
        from app.services.online_research import advance_online_research
        result["learning"] = advance_online_research(db)
        db.commit()
        if (
            result.get("status") == "observed"
            and not result.get("synthetic")
            and settings.iex_feature_refresh_enabled
        ):
            # IEX is research-only, but a successful real collection is a
            # trustworthy trigger for fresh multi-symbol predictions. The
            # feature task remains paper-only and never dispatches orders. A
            # bounded throttle prevents one full feature run from being
            # enqueued for every one-minute observation.
            refresh_id = _queue_feature_refresh()
            if refresh_id:
                result["feature_refresh_task_id"] = refresh_id
            else:
                result["feature_refresh_throttled"] = True
        return result

    return _run_job("iex_research_collection_job", work)


@celery_app.task(soft_time_limit=110, time_limit=120)
def delayed_sip_collection_job() -> dict:
    if not settings.delayed_sip_research_enabled:
        return {"status": "disabled", "research_only": True}

    def work(db):
        from app.services.delayed_sip_research import collect_delayed_sip
        result = collect_delayed_sip(db)
        db.commit()
        return result

    return _run_job("delayed_sip_collection_job", work)


@celery_app.task
def daily_feature_generation() -> dict:
    # A run retrains every symbol (~98 minutes on the 2 vCPU host). Each deploy
    # boots with empty Redis and queues a startup run; during the session that
    # run would hold the CPU through the daily-bar entry window and slow the
    # minutely import. Scheduled runs are off hours, so skip in-session runs.
    from app.services.intraday_data import session_bounds

    now = datetime.now(timezone.utc)
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is not None and bounds[0] - timedelta(minutes=30) <= now < bounds[1]:
        return {"status": "deferred", "job": "daily_feature_generation",
                "reason": "model retraining is deferred outside the regular session"}

    def work(db):
        # Materialize scalar symbols before releasing the read transaction.
        # Keeping expired ORM objects here makes the first later ``asset.symbol``
        # access issue a database reload after model work has already started.
        symbols = [
            symbol
            for (symbol,) in db.query(Asset.symbol)
            .filter(Asset.is_active.is_(True))
            .order_by(Asset.symbol)
            .all()
        ]
        # Do not keep the asset-query transaction open while each symbol trains
        # models and refreshes its candidate snapshot.
        db.commit()
        # One stock must not stop the others: a name that news discovery admits
        # has 60 bars and the models need 140, and that error used to end the
        # run at the first such ticker and leave a critical alert.
        results, untrusted, failed = [], [], []
        for symbol in symbols:
            try:
                results.append(run_and_persist_model_predictions(db, symbol))
            except DBAPIError:
                raise  # the session is unusable; the job's own retry handles it
            except UntrustedMarketData as exc:
                db.rollback()
                untrusted.append({"symbol": symbol, "reason": str(exc)})
            except Exception as exc:
                db.rollback()
                logger.exception("daily_feature_generation failed for one symbol: symbol=%s", symbol)
                failed.append({"symbol": symbol, "error_type": exc.__class__.__name__})
        if symbols and not results:
            raise RuntimeError(f"no symbol produced model features: {len(untrusted)} without a trusted history, "
                               f"{len(failed)} failed")
        candidate_snapshot = get_trade_candidate_snapshot(db, limit=12, refresh=True)
        return {
            "status": "complete",
            "job": "daily_feature_generation",
            "model_runs": [{"symbol": result["symbol"], "saved_prediction_ids": result["saved_prediction_ids"]} for result in results],
            "untrusted_history": untrusted,
            "failed_symbols": failed,
            "candidate_scan": {
                "candidate_count": candidate_snapshot["candidate_count"],
                "positive_count": candidate_snapshot["positive_count"],
                "cache_status": candidate_snapshot["cache_status"],
            },
        }

    return _run_job("daily_feature_generation", work)


@celery_app.task
def model_realization_scoring_job() -> dict:
    """Score matured trusted predictions for the research feedback loop.

    This records out-of-sample prediction outcomes only. It does not create
    trades, alter paper bindings, or promote a model.
    """
    def work(db):
        result = score_realized_predictions(db)
        return {
            "status": "complete",
            "job": "model_realization_scoring_job",
            "paper_only": True,
            "live_authorized": False,
            **result,
        }

    return _run_job("model_realization_scoring_job", work)


@celery_app.task
def daily_economic_data_import() -> dict:
    def work(db):
        result = import_economic_indicators(db)
        return {"status": "complete", "job": "daily_economic_data_import", **result}

    return _run_job("daily_economic_data_import", work)


@celery_app.task
def daily_market_regime_detection() -> dict:
    def work(db):
        result = detect_and_store_market_regime(db, "SPY")
        return {"status": "complete", "job": "daily_market_regime_detection", "regime": result}

    return _run_job("daily_market_regime_detection", work)


# The nightly fallback sweep stops starting new symbols this long before the
# next regular session opens.
NIGHTLY_SWEEP_OPEN_MARGIN = timedelta(minutes=60)


@celery_app.task
def nightly_backtest_job() -> dict:
    def work(db):
        # Loss-driven agenda first: strategies/symbols implicated by recent
        # attributed paper losses are researched with the proposals that
        # address their dominant loss causes; passing candidates become
        # governed parameter sets (never in-place edits).
        from app.services.parameter_application import run_loss_driven_experiments

        loss_driven = run_loss_driven_experiments(db)
        if loss_driven["agenda"]["items"]:
            return {
                "status": "complete",
                "job": "nightly_backtest_job",
                "mode": "loss_driven_agenda",
                "agenda": [{key: item[key] for key in ("rank", "strategy_type", "losses", "loss_return", "symbols", "focus")}
                           for item in loss_driven["agenda"]["items"]],
                "experiments": loss_driven["runs"],
            }
        # No attributed losses yet: keep the original research-only sweep.
        from app.services.intraday_data import next_regular_session_open
        from app.services.trading_universe import execution_symbols

        strategy = db.query(Strategy).filter(Strategy.strategy_type == "moving_average_crossover").one_or_none()
        if not strategy:
            return {"status": "skipped", "job": "nightly_backtest_job", "reason": "No moving average strategy configured."}
        # Only the configured universe, and never into the next session. Over
        # every active asset (news-discovered and old watchlist names too) at
        # ~2 minutes each it ran from 19:00 until mid-morning and held a
        # compact worker thread, so the 30-minute learning jobs expired.
        symbols = execution_symbols()
        deadline = next_regular_session_open(datetime.now(timezone.utc)) - NIGHTLY_SWEEP_OPEN_MARGIN
        results, stopped_at = [], None
        for symbol in symbols:
            if datetime.now(timezone.utc) >= deadline:
                stopped_at = symbol
                break
            results.append(run_strategy_experiments(db, symbol=symbol, strategy_slug=strategy.strategy_type,
                                                    max_candidates=3, apply_promotions=False, skip_repeats=True))
        return {
            "status": "complete",
            "job": "nightly_backtest_job",
            "mode": "fixed_fallback",
            "experiments": [{"symbol": result["symbol"], "created": len(result["experiments"])} for result in results],
            "stopped_before_open_at": stopped_at,
        }

    return _run_job("nightly_backtest_job", work)


def _claim_learning_dispatch(
    db,
    dispatch_id: int | None,
    current_task_id: str | None,
    *,
    expected_symbol: str | None = None,
    expected_strategy: str | None = None,
):
    """Atomically claim one scope and fence duplicate Celery deliveries."""
    dispatch = db.scalar(
        select(StockLearningWorkerDispatch)
        .where(StockLearningWorkerDispatch.id == dispatch_id)
        .with_for_update()
    ) if dispatch_id else None
    if dispatch_id and dispatch is None:
        raise RuntimeError("Durable research worker dispatch is missing")
    if dispatch is None:
        return None, "claimed"
    if (
        expected_symbol is not None
        and dispatch.symbol.strip().upper() != expected_symbol.strip().upper()
    ) or (
        expected_strategy is not None
        and dispatch.strategy_slug != expected_strategy
    ):
        raise RuntimeError("Durable research worker dispatch scope does not match task payload")
    if dispatch.status == "succeeded":
        return dispatch, "complete"
    now = datetime.now(timezone.utc)
    # A different delivery must not run the same scope concurrently. The
    # original Celery task id may reclaim after a worker loss because
    # acks_late/reject_on_worker_lost can redeliver that task.
    if dispatch.status == "running" and dispatch.task_id != current_task_id:
        if not dispatch.lease_expires_at or dispatch.lease_expires_at > now:
            return dispatch, "in_progress"
        dispatch.error_type = "lease_expired"
        dispatch.error_message = "Learning worker lease expired before completion"
    dispatch.status = "running"
    dispatch.attempt_count = int(dispatch.attempt_count or 0) + 1
    dispatch.task_id = current_task_id
    dispatch.claimed_at = now
    dispatch.lease_expires_at = now + LEARNING_DISPATCH_LEASE
    db.commit()
    return dispatch, "claimed"


@celery_app.task(
    autoretry_for=(DBAPIError, InterfaceError, InternalError, OperationalError),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=2,
    soft_time_limit=LEARNING_TASK_SOFT_TIME_LIMIT_SECONDS,
    time_limit=LEARNING_TASK_TIME_LIMIT_SECONDS,
    acks_late=True,
    reject_on_worker_lost=True,
)
def strategy_learning_scope_job(
    symbol: str,
    strategy_slug: str,
    max_candidates: int = 3,
    dispatch_id: int | None = None,
) -> dict:
    def work(db):
        dispatch, claim_status = _claim_learning_dispatch(
            db,
            dispatch_id,
            getattr(strategy_learning_scope_job.request, "id", None),
            expected_symbol=symbol,
            expected_strategy=strategy_slug,
        )
        if dispatch and claim_status == "complete":
            return {
                "status": "complete",
                "job": "strategy_learning_scope_job",
                "symbol": dispatch.symbol,
                "strategy": dispatch.strategy_slug,
                "paper_only": True,
                "deduplicated": True,
            }
        if dispatch and claim_status == "in_progress":
            return {
                "status": "in_progress",
                "job": "strategy_learning_scope_job",
                "symbol": dispatch.symbol,
                "strategy": dispatch.strategy_slug,
                "paper_only": True,
                "deduplicated": True,
            }
        def skip(reason: str, detail: str) -> dict:
            # Nothing to test here, now or on a retry. Close the dispatch as
            # done so the batch recovery does not republish it, and raise no
            # alert. Close the alerts its earlier failures left open, or the
            # retry job keeps requeuing them every few minutes.
            if dispatch:
                dispatch.status = "succeeded"
                dispatch.lease_expires_at = None
                dispatch.completed_at = datetime.utcnow()
                dispatch.error_type = "skipped"
                dispatch.error_message = detail
            from app.services.notifications import resolve_successful_job_notifications

            closed = resolve_successful_job_notifications(db, f"strategy_learning_scope_job:{symbol}:{strategy_slug}")
            db.commit()
            return {
                "status": "skipped",
                "job": "strategy_learning_scope_job",
                "symbol": symbol,
                "strategy": strategy_slug,
                "reason": reason,
                "resolved_alerts": closed,
                "paper_only": True,
            }

        from app.services.strategies.registry import is_known_strategy

        if not is_known_strategy(strategy_slug):
            # A target-weight row (passive arm, defensive sleeve shadow) has no
            # indicator class to backtest.
            return skip("not a backtestable indicator strategy",
                        f"{strategy_slug} is not a backtestable indicator strategy")
        asset = db.query(Asset).filter(Asset.symbol == symbol.strip().upper()).one_or_none()
        if asset is None or not asset.is_active:
            # The symbol was deactivated after its scope was planned.
            return skip("instrument is not active", f"{symbol} is not an active instrument")
        # Keep each scheduled scope bounded, while honoring the caller's
        # candidate budget so recurring fan-out explores more than the first
        # proposal when worker capacity allows it.
        # Model-predictive scopes are materially more expensive than the
        # indicator strategies. Keep their recurring fan-out bounded to one
        # candidate so one slow research lane cannot starve the whole learning
        # queue; explicit single-scope launches can still request more.
        candidate_cap = 1 if strategy_slug == "model_predictive_long" else 3
        scoped_candidates = max(1, min(int(max_candidates), candidate_cap))
        try:
            result = run_strategy_experiments(
                db,
                symbol=symbol,
                strategy_slug=strategy_slug,
                max_candidates=scoped_candidates,
                apply_promotions=False,
                # The same comparison on the same bars is the same rows again.
                skip_repeats=True,
            )
        except TooFewObservations as exc:
            # A recent listing. Its scopes failed and were queued again every
            # minute, each time with one more critical alert (6 scopes led to
            # 68), until it had enough days. Later batches plan it again.
            db.rollback()
            return skip("not enough price history yet", str(exc))
        except Exception as exc:
            db.rollback()  # drop the half-done work; after a database error nothing else can be saved
            if dispatch:
                dispatch.status = "failed"
                dispatch.lease_expires_at = None
                dispatch.error_type = exc.__class__.__name__
                dispatch.error_message = str(exc)
                db.commit()
            raise
        if dispatch:
            dispatch.status = "succeeded"
            dispatch.lease_expires_at = None
            dispatch.completed_at = datetime.utcnow()
            dispatch.error_type = None
            dispatch.error_message = None
            db.commit()
        return {
            "status": "complete",
            "job": "strategy_learning_scope_job",
            "symbol": result["symbol"],
            "strategy": result["strategy"],
            "source": result["source"],
            "baseline_score": result["baseline_score"],
            "skipped": result.get("skipped"),
            "experiments": [
                {
                    "id": experiment.id,
                    "name": experiment.experiment_name,
                    "decision": experiment.decision,
                }
                for experiment in result["experiments"]
            ],
            "applied_parameters": result["applied_parameters"],
            "paper_only": True,
        }

    return _run_job(f"strategy_learning_scope_job:{symbol}:{strategy_slug}", work)


@celery_app.task
def strategy_learning_batch_job(limit_symbols: int = 25, limit_strategies: int = 25, max_candidates: int = 3) -> dict:
    def work(db):
        # The next symbols in rotation, each with the strategies that trade it;
        # paused, retired and nothing-to-test rows are left out, and strategies
        # implicated by recent attributed paper losses go first
        # (app/services/learning_batch.py).
        from app.services.learning_batch import plan_learning_scopes

        plan = plan_learning_scopes(db, limit_symbols=limit_symbols, limit_strategies=limit_strategies)
        batch_id = str(uuid4())
        dispatches = []
        for planned_symbol, planned_strategy in plan["scopes"]:
            dispatch = StockLearningWorkerDispatch(
                batch_id=batch_id,
                symbol=planned_symbol,
                strategy_slug=planned_strategy,
                max_candidates=max_candidates,
                # Chosen here so that publishing needs no write per scope;
                # a worker's claim stores the same id.
                task_id=str(uuid4()),
            )
            db.add(dispatch)
            dispatches.append(dispatch)
        # Persist the complete plan before publishing any Celery message. A
        # worker or broker failure can therefore be recovered without losing
        # scopes that were never reached by the publisher.
        db.flush()
        # Plain values: the commit expires the rows, and reading them back one
        # by one (then refreshing, updating and committing each) took 300 s of
        # the only research process for 450 scopes.
        scopes = [(row.id, row.symbol, row.strategy_slug, row.max_candidates, row.task_id) for row in dispatches]
        symbols = plan["symbols"]
        strategy_types = plan["strategies"]
        db.commit()
        queued = []
        published = []
        refused: dict[tuple[str, str], list[int]] = {}
        for dispatch_id, symbol, strategy_slug, candidates, task_id in scopes:
            try:
                strategy_learning_scope_job.apply_async(
                    args=[symbol, strategy_slug, candidates, dispatch_id], queue="learning", task_id=task_id,
                )
            except Exception as exc:
                refused.setdefault((exc.__class__.__name__, str(exc)), []).append(dispatch_id)
                queued.append(
                    {
                        "symbol": symbol,
                        "strategy": strategy_slug,
                        "task_id": "",
                        "status": "unavailable",
                        "dispatch_id": dispatch_id,
                        "error_type": exc.__class__.__name__,
                        "error": str(exc),
                    }
                )
            else:
                published.append(dispatch_id)
                queued.append({"symbol": symbol, "strategy": strategy_slug, "task_id": task_id, "status": "queued", "dispatch_id": dispatch_id})
        # A worker may already have claimed or finished a scope: only rows
        # still "planned" take the publisher's state.
        outcomes = [(published, {"status": "published"})] + [
            (ids, {"status": "failed", "error_type": error_type, "error_message": message})
            for (error_type, message), ids in refused.items()
        ]
        for ids, values in outcomes:
            if ids:
                db.execute(
                    update(StockLearningWorkerDispatch)
                    .where(StockLearningWorkerDispatch.id.in_(ids), StockLearningWorkerDispatch.status == "planned")
                    .values(**values)
                    .execution_options(synchronize_session=False)
                )
        db.commit()
        unavailable = sum(1 for item in queued if item["status"] == "unavailable")
        return {
            "status": "queued" if unavailable == 0 else "partially_queued" if unavailable < len(queued) else "unavailable",
            "job": "strategy_learning_batch_job",
            "batch_id": batch_id,
            "queued_scopes": len(queued) - unavailable,
            "unavailable_scopes": unavailable,
            "symbols": symbols,
            "strategies": strategy_types,
            "active_symbols": plan["active_symbols"],
            "rotation_after": plan["rotation_after"],
            "tasks": queued[:50],
            "paper_only": True,
            "note": "Scoped learning jobs run parameter experiments only; they do not apply promotions or execute trades.",
        }

    return _run_job("strategy_learning_batch_job", work)


def _queue_started_at() -> datetime | None:
    """When the queue server started, naive UTC like the dispatch rows; None when it does not say.

    It keeps nothing on disk in production, so what it held before is gone.
    """
    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
    try:
        return datetime.utcnow() - timedelta(seconds=int(client.info("server")["uptime_in_seconds"]))
    except (redis.RedisError, KeyError, TypeError, ValueError):
        return None
    finally:
        _close_job_lock_client(client, "learning queue start time")


@celery_app.task
def recover_unpublished_strategy_learning_scopes_job() -> dict:
    """Publish planned/failed research scopes left by a partial fan-out, and those a restart lost."""
    def work(db):
        now = datetime.now(timezone.utc)
        queue_started = _queue_started_at()
        lost = [and_(
            StockLearningWorkerDispatch.status == "published",
            StockLearningWorkerDispatch.updated_at < queue_started,
            StockLearningWorkerDispatch.created_at >= datetime.utcnow() - LEARNING_LOST_MAX_AGE,
        )] if queue_started else []
        stale_cutoff = now - LEARNING_DISPATCH_LEASE
        rows = db.query(StockLearningWorkerDispatch).filter(
            or_(
                *lost,
                StockLearningWorkerDispatch.status == "failed",
                # A fresh plan is still being published by its batch.
                and_(
                    StockLearningWorkerDispatch.status == "planned",
                    StockLearningWorkerDispatch.created_at <= datetime.utcnow() - LEARNING_PUBLISH_GRACE,
                ),
                and_(
                    StockLearningWorkerDispatch.status == "running",
                    or_(
                        StockLearningWorkerDispatch.lease_expires_at <= now,
                        and_(
                            StockLearningWorkerDispatch.lease_expires_at.is_(None),
                            StockLearningWorkerDispatch.updated_at <= stale_cutoff,
                        ),
                    ),
                ),
            ),
        ).order_by(StockLearningWorkerDispatch.created_at, StockLearningWorkerDispatch.id).limit(128).all()
        queued = []
        for row in rows:
            try:
                if row.status == "running":
                    row.status = "failed"
                    row.error_type = "lease_expired"
                    row.error_message = "Learning worker lease expired before recovery requeue"
                    row.lease_expires_at = None
                    db.commit()
                task = strategy_learning_scope_job.apply_async(
                    args=[row.symbol, row.strategy_slug, row.max_candidates, row.id],
                    queue="learning",
                )
                db.refresh(row)
                if row.status in {"planned", "failed", "published"}:
                    row.task_id = task.id
                    row.status = "published"
                    row.claimed_at = None
                    row.lease_expires_at = None
                    row.error_type = None
                    row.error_message = None
                elif not row.task_id:
                    row.task_id = task.id
                db.commit()
                queued.append({"dispatch_id": row.id, "task_id": task.id, "status": "queued"})
            except Exception as exc:
                db.rollback()  # one scope's database error must not stop the others
                row.status = "failed"
                row.error_type = exc.__class__.__name__
                row.error_message = str(exc)
                db.commit()
        return {
            "status": "complete",
            "job": "recover_unpublished_strategy_learning_scopes_job",
            "queued": queued,
            "examined": len(rows),
            "paper_only": True,
            "live_authorized": False,
        }

    return _run_job("recover_unpublished_strategy_learning_scopes_job", work)


@celery_app.task
def retry_failed_strategy_learning_scopes_job() -> dict:
    """Requeue aged transient scope failures without waiting for the next batch."""
    def work(db):
        now = datetime.utcnow()
        cooldown = now - LEARNING_FAILURE_RETRY_COOLDOWN
        alerts = db.query(Notification).filter(
            Notification.category == "scheduled_job",
            Notification.severity == "critical",
            Notification.status == "open",
            Notification.source.like("strategy_learning_scope_job:%"),
            Notification.created_at <= cooldown,
        ).order_by(
            # Least recently tried first: by age, 32 that keep failing would shut out every newer one.
            Notification.updated_at, Notification.id,
        ).limit(32).all()
        queued = []
        for alert in alerts:
            source = alert.source.removeprefix("strategy_learning_scope_job:")
            if ":" not in source:
                continue
            symbol, strategy_slug = source.split(":", 1)
            payload = dict(alert.payload or {})
            retry_queued_at = payload.get("retry_queued_at")
            if retry_queued_at:
                try:
                    if datetime.fromisoformat(str(retry_queued_at)) > cooldown:
                        continue
                except ValueError:
                    pass
            task = strategy_learning_scope_job.apply_async(
                # Recovery should prove the database/worker path first. The
                # regular batch job remains responsible for broader candidate
                # exploration once the scope is healthy again.
                args=[symbol, strategy_slug, 1], queue="learning", expires=15 * 60
            )
            payload.update({
                "retry_queued_at": now.isoformat(),
                "retry_task_id": task.id,
            })
            alert.payload = payload
            alert.updated_at = now
            queued.append({"source": alert.source, "task_id": task.id})
        db.commit()
        return {
            "status": "complete",
            "job": "retry_failed_strategy_learning_scopes_job",
            "queued": queued,
            "paper_only": True,
        }

    return _run_job("retry_failed_strategy_learning_scopes_job", work)


@celery_app.task
def nightly_strategy_learning_job() -> dict:
    def work(db):
        return {"status": "quarantined", "job": "nightly_strategy_learning_job",
                "reason": "Legacy PaperTrade/StrategyMemory evidence is nonqualifying for stock-paper execution."}

    return _run_job("nightly_strategy_learning_job", work)


# daily_feature_generation ends every run by rebuilding the candidate snapshot
# (02:45 and 17:45 ET), and this job is due fifteen minutes after it starts.
# Rebuilding here as well repeated the whole scan (a model fit and a backtest
# of every strategy on every symbol, about 2.6 hours) on the same daily data,
# alongside the first one: 5.6 worker-hours a day on 2026-11-13. A snapshot
# from either of the last two feature runs is at most ~13 hours old when this
# job fires, so reuse one that recent and scan only when there is none (the
# feature run was deferred or failed).
TRADE_CANDIDATE_SCAN_REUSE_MINUTES = 16 * 60


@celery_app.task
def trade_candidate_scan_job() -> dict:
    def work(db):
        snapshot = get_trade_candidate_snapshot(
            db, limit=12, refresh=False, max_age_minutes=TRADE_CANDIDATE_SCAN_REUSE_MINUTES,
        )
        return {
            "status": "complete",
            "job": "trade_candidate_scan_job",
            "candidate_count": snapshot["candidate_count"],
            "positive_count": snapshot["positive_count"],
            "cache_status": snapshot["cache_status"],
        }

    return _run_job("trade_candidate_scan_job", work)


@celery_app.task
def scanner_refresh_job(job_id: int) -> dict:
    """The scan behind the Rescan button; its progress and any failure are kept on the job's own row."""
    from app.services.scanner_refresh_jobs import run_scanner_refresh_job

    run_scanner_refresh_job(job_id)
    return {"job": "scanner_refresh_job", "refresh_job_id": job_id, "paper_only": True}


@celery_app.task
def paper_trading_signal_job() -> dict:
    def work(db):
        from app.services.held_back_alarm import (
            record_held_back,
            record_settled,
            signal_cycle_held_back,
            signal_cycle_nothing_left,
        )
        from app.services.stock_paper_autotrader import run_stock_paper_signal_cycle

        result = run_stock_paper_signal_cycle(db)
        count, reason = signal_cycle_held_back(result)
        record_held_back("signals", reason, count=count)
        if signal_cycle_nothing_left(db, result):
            record_settled("signals")
        return result

    return _run_job("paper_trading_signal_job", work)


@celery_app.task
def paper_trade_reconciliation_job() -> dict:
    def work(db):
        return {"status": "quarantined", "job": "paper_trade_reconciliation_job",
                "reason": "Legacy simulator outcomes cannot update qualifying stock-paper evidence."}

    return _run_job("paper_trade_reconciliation_job", work)


STOP_REPAIR_SOURCE = "stock_exit_rearm"


def _tell_stop_repair(db, rearm: dict) -> None:
    """One open alert while putting missing stops back fails; the next run that gets through closes it. Blocks nothing."""
    try:
        if rearm.get("status") in ("complete", "halted"):  # a skipped run put nothing back
            resolve_successful_job_notifications(db, STOP_REPAIR_SOURCE)
        elif rearm.get("status") == "failed":
            message = ("The check that puts a missing stop-loss back at Alpaca failed, so a holding may be without one. "
                       f"The check runs every five minutes. Reason: {rearm.get('reason')}")
            alert = db.query(Notification).filter(
                # By category too: an alert about one holding far below its stop has the same source.
                Notification.category == "scheduled_job", Notification.source == STOP_REPAIR_SOURCE,
                Notification.status.in_(("open", "acknowledged")),
            ).first()
            if alert is None:
                create_notification(
                    db, category="scheduled_job", severity="critical", source=STOP_REPAIR_SOURCE,
                    title="Missing stops are not being put back", message=message,
                    entity_type="job", payload={"job": "stock_paper_broker_reconciliation_job", "error": rearm.get("reason")})
            else:  # other holdings may be without a stop now
                rewrite_alert(db, alert, message=message)
        db.commit()
    except Exception as exc:  # telling must never break reconciliation either
        db.rollback()
        logger.error("stop repair alert unavailable: %s", type(exc).__name__)


@celery_app.task
def stock_paper_broker_reconciliation_job() -> dict:
    """Refresh the broker-observed stock-paper ledger, then re-arm broker exits.

    Reconciliation itself places no orders. Afterwards the exit re-arm
    (``stock_exit_rearm``) may place protective SELL exits (an OCO or a GTC
    stop) for whole shares that no live broker stop covers. It never places an
    entry, and recovery cancel/flatten blocks it.
    """
    def work(db):
        from app.services.stock_paper_ledger import (
            active_paper_account,
            active_paper_broker_name,
            reconcile_stock_paper_account,
        )

        account = active_paper_account(db)
        if account is None:
            return {
                "status": "skipped",
                "job": "stock_paper_broker_reconciliation_job",
                "reason": "stock paper account has not been explicitly initialized",
                "paper_only": True,
            }
        if active_paper_broker_name() != "alpaca_paper":
            return {
                "status": "skipped",
                "job": "stock_paper_broker_reconciliation_job",
                "reason": "automatic stock-paper reconciliation is limited to Alpaca paper evidence",
                "paper_only": True,
            }
        result = reconcile_stock_paper_account(db)
        try:
            from app.services.shares_without_stop import tell_shares_without_stop

            tell_shares_without_stop(db)
            db.commit()
        except Exception:  # telling must never break reconciliation either
            db.rollback()
            logger.exception("shares without a stop could not be named")
        try:
            from app.services.stock_exit_rearm import rearm_broker_exits

            rearm = rearm_broker_exits(db)
        except Exception as exc:  # re-arm must never break reconciliation
            db.rollback()
            rearm = {"status": "failed", "reason": f"{exc.__class__.__name__}: {exc}"}
            logger.exception("missing stops could not be checked or put back")
        _tell_stop_repair(db, rearm)
        return {
            "status": "complete",
            "job": "stock_paper_broker_reconciliation_job",
            "paper_only": True,
            "account_status": result.get("account_status"),
            "reconciliation_required": result.get("reconciliation_required"),
            "exit_rearm": {
                key: rearm.get(key)
                for key in ("status", "reason", "submitted_count", "cancelled_partial_entries")
                if key in rearm
            },
        }

    return _run_job("stock_paper_broker_reconciliation_job", work)


@celery_app.task
def memory_replay_gate_monitor_job() -> dict:
    def work(db):
        return {"status": "quarantined", "job": "memory_replay_gate_monitor_job",
                "reason": "Legacy memory replay cannot mutate stock-paper eligibility."}

    return _run_job("memory_replay_gate_monitor_job", work)


@celery_app.task
def deployment_monitor_job() -> dict:
    def work(db):
        return {"job": "deployment_monitor_job", **run_deployment_monitor(db, source="deployment_monitor_job")}

    return _run_job("deployment_monitor_job", work)


@celery_app.task
def strategy_promotion_job() -> dict:
    def work(db):
        return {"status": "quarantined", "job": "strategy_promotion_job",
                "reason": "Legacy governance must not mutate stock-paper strategy eligibility."}

    return _run_job("strategy_promotion_job", work)


@celery_app.task
def risk_monitor_job() -> dict:
    def work(db):
        return {"status": "quarantined", "job": "risk_monitor_job",
                "reason": "Legacy paper-trade risk monitoring cannot mutate stock-paper kill or strategy state."}

    return _run_job("risk_monitor_job", work)


@celery_app.task
def stock_monitoring_job() -> dict:
    def work(db):
        result = run_stock_monitoring(db)
        sync_cycle_observability(
            db,
            monitor_snapshot_id=result.get("snapshot_id"),
            recovery_event_id=result.get("recovery_event_id"),
        )
        db.commit()
        return result
    return _run_job("stock_monitoring_job", work)


@celery_app.task
def short_pilot_watch_job() -> dict:
    """Alert when an open short of the short pilot has had no working exit check for ten minutes."""
    def work(db):
        from app.services.paper_short_watch import check_short_watch

        result = check_short_watch(db)
        db.commit()
        return {"job": "short_pilot_watch_job", **result}
    return _run_job("short_pilot_watch_job", work)


@celery_app.task
def live_broker_reconciliation_job() -> dict:
    """Continuously reconcile live broker truth; absence of a live account is safe."""
    def work(db):
        from app.models import LiveBrokerAccount

        if db.query(LiveBrokerAccount).filter_by(broker="alpaca_live").one_or_none() is None:
            return {
                "status": "skipped",
                "job": "live_broker_reconciliation_job",
                "reason": "no live broker account has been initialized",
            }
        try:
            return reconcile_live_broker_account(db)
        except LiveBrokerError as exc:
            return {
                "status": "halted",
                "job": "live_broker_reconciliation_job",
                "reason": str(exc),
            }

    return _run_job("live_broker_reconciliation_job", work)

@celery_app.task
def stock_training_job(job_id: str) -> dict:
    """Execute a persisted stock-training intent; Redis state is never queried."""
    db = SessionLocal()
    try:
        result = run_stock_training_job(db, job_id)
        cycle = sync_cycle_from_training_job(db, job_id)
        db.commit()
        if cycle:
            result["cycle_id"] = cycle.cycle_id
        return result
    finally:
        db.close()


@celery_app.task(
    soft_time_limit=45,
    time_limit=55,
)
def agent_research_job(run_id: str) -> dict:
    """Run one bounded research-only agent request with no broker tools."""
    # Research runs are independent by symbol. Scope the advisory lease to the
    # immutable run ID so one slow model call cannot serialize the whole
    # multi-symbol learning queue or cause other queued runs to be discarded.
    return _run_job(
        f"agent_research_job:{run_id}",
        lambda db: run_agent_research(db, run_id),
    )


@celery_app.task(
    soft_time_limit=45,
    time_limit=55,
    acks_late=True,
    reject_on_worker_lost=True,
)
def scalp_research_job(run_id: str) -> dict:
    """Run isolated 1-minute paper research without broker access."""
    return _run_job(f"scalp_research_job:{run_id}", lambda db: run_scalp_research(db, run_id))


def _publish_scalp_research_rows(rows: list[ScalpResearchRun]) -> tuple[list[dict], list[ScalpResearchRun]]:
    """Publish queued research rows and persist a durable dispatch marker."""
    queued, failed = [], []
    for row in rows:
        try:
            task = scalp_research_job.apply_async(
                args=[row.run_id],
                queue=SCALP_RESEARCH_QUEUE,
                expires=10 * 60,
            )
            row.assumptions = {
                **(row.assumptions or {}),
                "dispatch_state": "published",
                "task_id": task.id,
            }
            row.error = None
            queued.append({"run_id": row.run_id, "task_id": task.id, "symbol": row.symbols[0]})
        except Exception as exc:
            row.assumptions = {**(row.assumptions or {}), "dispatch_state": "unpublished"}
            row.error = f"{exc.__class__.__name__}: scalp research task was not published"
            failed.append(row)
    return queued, failed


@celery_app.task
def scheduled_scalp_research_job() -> dict:
    """Queue independent paper-only scalp runs, one per symbol, when idle."""
    # The hosted Reserved VM uses one Redis-leased direct loop per symbol.
    # Keeping the beat entry registered is useful for local deployments, but
    # dispatching both paths would create duplicate research rows.
    import os

    if os.environ.get("PAPER_DIRECT_SCALP_RESEARCH_LOOP", "false").lower() == "true":
        return {
            "status": "disabled_direct_runner",
            "reason": "direct scalp research loops are authoritative",
            "paper_only": True,
            "eligible_for_trading": False,
        }

    def work(db):
        unpublished = db.scalars(
            select(ScalpResearchRun)
            .where(ScalpResearchRun.status == "queued")
            .order_by(ScalpResearchRun.created_at)
            .limit(16)
        ).all()
        unpublished = [
            row for row in unpublished
            if (row.assumptions or {}).get("dispatch_state", "unpublished") != "published"
        ]
        if unpublished:
            queued, failed_rows = _publish_scalp_research_rows(unpublished)
            db.commit()
            return {
                "status": "recovered" if queued else "unavailable",
                "run_ids": [item["run_id"] for item in queued],
                "tasks": queued,
                "failed_symbols": [row.symbols[0] for row in failed_rows],
                "paper_only": True,
                "eligible_for_trading": False,
            }
        active = db.scalar(
            select(ScalpResearchRun.run_id)
            .where(ScalpResearchRun.status.in_(("queued", "running")))
            .limit(1)
        )
        if active:
            return {
                "status": "skipped",
                "reason": "an existing scalp research run is still active",
                "run_id": active,
                "paper_only": True,
                "eligible_for_trading": False,
            }
        symbols = ["AAPL", "MSFT", "SPY", "QQQ"]
        rows = [create_scalp_research_run(db, symbols=[symbol], actor="scheduler") for symbol in symbols]
        db.commit()
        queued, failed_rows = _publish_scalp_research_rows(rows)
        db.commit()
        failed = len(rows) - len(queued)
        return {
            "status": "queued" if not failed else "partially_queued" if queued else "unavailable",
            "run_ids": [item["run_id"] for item in queued],
            "tasks": queued,
            "symbols": [item["symbol"] for item in queued],
            "failed_symbols": [row.symbols[0] for row in failed_rows],
            "paper_only": True,
            "eligible_for_trading": False,
        }

    return _run_job("scheduled_scalp_research_job", work)


@celery_app.task
def expire_stale_scalp_research_runs_job() -> dict:
    """Recover unpublished rows, then bound genuinely orphaned deliveries."""
    def work(db):
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=2)
        rows = db.scalars(
            select(ScalpResearchRun)
            .where(
                ScalpResearchRun.status == "queued",
                ScalpResearchRun.created_at < cutoff,
            )
            .order_by(ScalpResearchRun.created_at)
            .limit(16)
        ).all()
        rows = [
            row for row in rows
            if (row.assumptions or {}).get("dispatch_state", "unpublished") != "published"
        ]
        queued, failed_rows = _publish_scalp_research_rows(rows)
        db.commit()
        expired = expire_stale_scalp_research_runs(db)
        return {
            **expired,
            "recovered_run_ids": [item["run_id"] for item in queued],
            "failed_symbols": [row.symbols[0] for row in failed_rows],
            "paper_only": True,
        }

    return _run_job("expire_stale_scalp_research_runs_job", work)


@celery_app.task
def reap_stale_jobs_job() -> dict:
    """Close job rows orphaned in queued/running by a restart; never re-runs them.

    The scalp expiry above is excluded on the hosted beat together with the
    scalp batch (PAPER_BEAT_EXCLUDE), so scalp runs stuck "running" since
    2026-10-27 were never closed, and scanner refresh jobs had no reaper.
    This runs only the expiry halves, not the scalp re-publish.
    """
    def work(db):
        from app.services.scanner_refresh_jobs import expire_stale_scanner_refresh_jobs

        from app.services.notifications import resolve_obsolete_learning_scope_alerts

        scalp = expire_stale_scalp_research_runs(db)
        scanner = expire_stale_scanner_refresh_jobs(db)
        # Learning-scope alerts that no rerun can clear (unknown strategy,
        # deactivated symbol); they held "Scheduler health" blocked.
        alerts = resolve_obsolete_learning_scope_alerts(db)
        db.commit()
        return {
            "status": "complete",
            "job": "reap_stale_jobs_job",
            "expired_scalp_run_ids": scalp["expired_run_ids"],
            "expired_scanner_job_ids": scanner["expired_job_ids"],
            "resolved_learning_alerts": alerts,
            "paper_only": True,
        }

    return _run_job("reap_stale_jobs_job", work)

@celery_app.task
def recover_stock_training_jobs_job() -> dict:
    def work(db):
        recovered = recover_stock_training_jobs(db)
        db.commit()
        return {
            "status": "complete",
            "job": "recover_stock_training_jobs_job",
            "recovered_job_ids": [item.id for item in recovered],
            "paper_only": True,
            "live_authorized": False,
        }

    return _run_job("recover_stock_training_jobs_job", work)

@celery_app.task
def scheduled_stock_challenger_retraining_job() -> dict:
    """Schedule challengers only; this task never creates a paper binding."""
    def work(db):
        control = scheduled_learning_control_projection(db)
        if control["paused"]:
            return {
                "status": "paused",
                "job": "scheduled_stock_challenger_retraining_job",
                "reason": control["pause_reason"],
                "challengers": [],
                "deferred": [],
                "blocked": [],
                "paper_only": True,
                "live_authorized": False,
                "binding_changed": False,
            }
        symbols = list(settings.stock_learning_default_symbols)
        active_symbols = {
            row.symbol for row in db.query(Asset).filter(
                Asset.is_active.is_(True), Asset.asset_type == "stock",
                Asset.symbol.in_(symbols),
            ).all()
        }
        missing = sorted(set(symbols) - active_symbols)
        if missing:
            return {
                "status": "blocked", "job": "scheduled_stock_challenger_retraining_job",
                "reason": "Configured learning universe contains missing or inactive assets",
                "missing_symbols": missing, "challengers": [], "deferred": [], "blocked": [],
                "paper_only": True, "live_authorized": False, "binding_changed": False,
            }
        queued, deferred, blocked = [], [], []
        # One immutable portfolio cycle shares the launch universe. Independent
        # symbol/strategy experiments remain on the research-only batch path.
        try:
            cycle, duplicate = create_learning_cycle(
                db, symbols=symbols, cutoff_at=datetime.now(ZoneInfo("America/New_York")).date(),
                horizon_days=5, calendar_run=True,
                provider=settings.stock_learning_default_provider,
                seed=42, actor="scheduler", trigger="scheduled"
            )
            db.commit()
            if cycle.training_job_id and not duplicate and cycle.status == "queued":
                job = db.get(StockTrainingJob, cycle.training_job_id)
                if job:
                    enqueue_stock_training_job(db, job)
                db.commit()
            item = {"symbols": symbols, "cycle_id": cycle.cycle_id, "job_id": cycle.training_job_id,
                    "status": cycle.status, "stage": cycle.stage, "deduplicated": duplicate,
                    "reason": cycle.last_reason}
            (deferred if cycle.status == "deferred" else blocked if cycle.status == "blocked" else queued).append(item)
        except StockTrainingError as exc:
            db.rollback()
            blocked.append({"symbols": symbols, "reason": str(exc)})
        return {
            "status": "complete",
            "job": "scheduled_stock_challenger_retraining_job",
            "challengers": queued,
            "deferred": deferred,
            "blocked": blocked,
            "paper_only": True,
            "live_authorized": False,
            "binding_changed": False,
        }

    return _run_job("scheduled_stock_challenger_retraining_job", work)


@celery_app.task
def scheduled_stock_paper_trial_handoff_job() -> dict:
    """Admit and safely start completed scheduled challengers."""
    return _run_job(
        "scheduled_stock_paper_trial_handoff_job",
        lambda db: run_scheduled_paper_trial_handoff_job(db),
    )


@celery_app.task
def scheduled_stock_paper_promotion_job() -> dict:
    """Evaluate completed scheduled challengers; promote paper canaries only."""
    return _run_job(
        "scheduled_stock_paper_promotion_job",
        lambda db: run_automatic_paper_promotion_job(db),
    )

@celery_app.task
def stock_forward_trial_observe_job(trial_id: str | None = None) -> dict:
    """Process explicitly running trials; approval alone never starts execution."""
    def work(db):
        rows = (
            [db.get(StockPaperTrial, trial_id)]
            if trial_id
            else db.query(StockPaperTrial).filter(StockPaperTrial.status != "completed").all()
        )
        if trial_id and not rows[0]:
            return {"status": "missing", "trial_id": trial_id}
        results = []
        for row in rows:
            if row:
                observation = observe_trial(db, row.id)
                execution = execute_pending_decisions(db, row.id)
                # Commit the observation and any broker-intent changes before
                # calculating numeric evidence. A malformed metric payload must
                # not erase the durable observation that produced it.
                _normalize_pending_json(db)
                db.commit()
                try:
                    metric = evaluate_trial(db, row.id)
                    _normalize_pending_json(db)
                    db.flush()
                    db.commit()
                    classification = metric.classification
                    metric_error = None
                except Exception as exc:
                    db.rollback()
                    classification = "unavailable"
                    metric_error = f"{exc.__class__.__name__}: {exc}"
                db.refresh(row)
                sync_cycle_from_trial(db, row.id, actor="forward_trial_worker")
                db.commit()
                result = {
                    "trial_id": row.id,
                    "status": row.status,
                    "classification": classification,
                    "observation": {
                        "status": (observation or {}).get("status"),
                        "reason": (observation or {}).get("reason"),
                        "decisions": (observation or {}).get("decisions", 0),
                    },
                    "execution": {
                        "status": (execution or {}).get("status"),
                        "reason": (execution or {}).get("reason"),
                        "executed": (execution or {}).get("executed", 0),
                    },
                }
                if metric_error:
                    result["metric_error"] = metric_error
                results.append(result)
        return {"status": "complete", "trials": results, "paper_only": True}
    return _run_job("stock_forward_trial_observe_job", work)

@celery_app.task
def stock_forward_trial_reconcile_job() -> dict:
    return _run_job("stock_forward_trial_reconcile_job", reconcile_inflight_stock_orders_on_restart)

@celery_app.task
def stock_forward_trial_evaluate_job(trial_id: str) -> dict:
    def work(db):
        row = db.get(StockPaperTrial, trial_id)
        if not row:
            return {"status": "missing", "trial_id": trial_id}
        metric = evaluate_trial(db, trial_id)
        db.commit()
        sync_cycle_from_trial(db, trial_id, report_id=None, actor="forward_trial_worker")
        db.commit()
        return {"status": metric.classification, "trial_id": trial_id, **metric.payload}
    return _run_job("stock_forward_trial_evaluate_job", work)


@celery_app.task
def explained_halt_auto_resume_job() -> dict:
    """Auto-resume explained technical halts; unexplained halts stay operator-only."""
    def work(db):
        from app.services.risk_actions import reset_drawdown_kill_switch_after_window
        from app.services.stock_recovery import attempt_explained_halt_auto_resume, retry_while_account_busy

        risk_reset = reset_drawdown_kill_switch_after_window(db)
        recovery = retry_while_account_busy(db, lambda: attempt_explained_halt_auto_resume(db))
        return {"status": recovery.get("status"), "job": "explained_halt_auto_resume_job",
                "recovery": recovery, "risk_kill_switch": risk_reset, "paper_only": True,
                "live_authorized": False}

    return _run_job("explained_halt_auto_resume_job", work)


@celery_app.task(soft_time_limit=120, time_limit=150)
def drift_retrain_job() -> dict:
    """Every 15 minutes: a persistent model.* monitoring breach starts one governed
    challenger cycle (trigger "drift", every gate intact); the 18:30 calendar
    retrain stays as the fallback. Paper only; never touches the active binding."""
    def work(db):
        from app.services.drift_retraining import run_drift_retraining

        return {"job": "drift_retrain_job", **run_drift_retraining(db)}

    return _run_job("drift_retrain_job", work)


@celery_app.task
def strategy_readmission_job() -> dict:
    """Schedule governed re-admission cycles for edge-decay-suspended strategies."""
    def work(db):
        from app.services.strategy_readmission import run_strategy_readmission

        return run_strategy_readmission(db)

    return _run_job("strategy_readmission_job", work)


@celery_app.task
def alert_delivery_job() -> dict:
    """Send pending external alerts with bounded retry."""
    def work(db):
        from app.services.alert_delivery import deliver_pending_alerts

        return deliver_pending_alerts(db)

    return _run_job("alert_delivery_job", work)


@celery_app.task
def alert_daily_digest_job() -> dict:
    def work(db):
        from app.services.alert_delivery import queue_daily_digest

        return queue_daily_digest(db)

    return _run_job("alert_daily_digest_job", work)


@celery_app.task
def signal_retention_job() -> dict:
    def work(db):
        from app.services.signal_retention import thin_old_signals

        return thin_old_signals(db, now=datetime.now(timezone.utc))

    return _run_job("signal_retention_job", work)


@celery_app.task
def paper_mandate_expiry_warning_job() -> dict:
    def work(db):
        from app.services.paper_mandate import warn_expiring_mandate

        result = warn_expiring_mandate(db)
        db.commit()
        return result

    return _run_job("paper_mandate_expiry_warning_job", work)


@celery_app.task
def database_size_warning_job() -> dict:
    def work(db):
        from app.services.database_size import read_size, record_size_warning

        reading = read_size(db)
        alert = record_size_warning(db, reading, datetime.now(timezone.utc))
        db.commit()
        return {"status": "complete", "warned": alert is not None, **(reading or {})}

    return _run_job("database_size_warning_job", work)


@celery_app.task
def live_mandate_job() -> dict:
    """Operate the live pilot inside the standing two-person live mandate.

    Revocation triggers are evaluated first; renewal, promotion and activation
    happen only while every launch gate is green.  Without a mandate this is a
    no-op, so manual two-person pilots are unaffected.
    """
    def work(db):
        from app.services.live_mandate import run_live_mandate_cycle

        result = run_live_mandate_cycle(db)
        db.commit()
        return result

    return _run_job("live_mandate_job", work)


@celery_app.task
def paper_graduation_auto_review_job() -> dict:
    """Auto-approve fully resolved paper graduation packages; never grants live authority."""
    def work(db):
        from app.services.stock_paper_graduation import auto_review_graduation_packages

        result = auto_review_graduation_packages(db)
        db.commit()
        return result

    return _run_job("paper_graduation_auto_review_job", work)


@celery_app.task
def strategy_edge_decay_job() -> dict:
    """Pause (paper only) trial strategies whose rolling forward edge has decayed.

    Monotonic: it can only pause/suspend, never re-enable, so overlapping runs
    with the forward-trial pre-trade check cannot race into a looser state.
    """
    def work(db):
        from app.services.strategy_edge_decay import run_edge_decay_review

        return run_edge_decay_review(db)

    return _run_job("strategy_edge_decay_job", work)


@celery_app.task
def paper_trade_scorecard_snapshot_job(days: int = 30) -> dict:
    """Store one read-only paper trade scorecard snapshot per New York date."""
    def work(db):
        from app.services.paper_trade_scorecard import record_scorecard_snapshot

        return record_scorecard_snapshot(db, days=days)

    return _run_job("paper_trade_scorecard_snapshot_job", work)


@celery_app.task(soft_time_limit=60, time_limit=90)
def paper_auto_revalidation_job() -> dict:
    """Re-arm paper trading once a system pause has cleared every gate."""
    def work(db):
        from app.services.auto_revalidation import run_auto_revalidation
        from app.services.stock_recovery import retry_while_account_busy

        return retry_while_account_busy(db, lambda: run_auto_revalidation(db))

    return _run_job("paper_auto_revalidation_job", work)


@celery_app.task(soft_time_limit=60, time_limit=90)
def operations_health_alert_job() -> dict:
    """Paper-only operations health warnings (feed, reconciliation, recovery)."""
    def work(db):
        from app.services.operations_health import run_operations_health_alerts

        return run_operations_health_alerts(db)

    return _run_job("operations_health_alert_job", work)


@celery_app.task(soft_time_limit=120, time_limit=150)
def self_healing_job() -> dict:
    """Fix the known routine stalls that have a safe fix; report the rest (paper only).

    On the fast learning lane: the stalls it fixes are mostly caused by long
    jobs holding the learning queue, so it must not wait behind them.
    """
    def work(db):
        from app.services.self_healing import run_self_healing

        return {"job": "self_healing_job", **run_self_healing(db)}

    return _run_job("self_healing_job", work)


@celery_app.task
def loss_feedback_job() -> dict:
    """Nightly paper loss feedback: attribute closed trades, review meta-label modes."""
    def work(db):
        from app.services.loss_feedback import run_loss_feedback

        return {"job": "loss_feedback_job", **run_loss_feedback(db)}

    return _run_job("loss_feedback_job", work)


@celery_app.task
def trade_attribution_job() -> dict:
    """Intraday: attribute and diagnose trades as they close (idempotent).

    The nightly loss feedback run used to be the only pass, so one skipped
    run left a day of closed trades unexplained.
    """
    def work(db):
        from app.services.trade_attribution import run_trade_attribution

        result = run_trade_attribution(db, lookback_days=10)
        db.commit()
        return {"job": "trade_attribution_job", **result}

    return _run_job("trade_attribution_job", work)


@celery_app.task
def news_discovery_job() -> dict:
    """Admit stocks in the news outside the fixed universe for learning trades."""
    def work(db):
        from app.services.news_discovery import run_news_discovery

        return {"job": "news_discovery_job", **run_news_discovery(db)}

    return _run_job("news_discovery_job", work)


@celery_app.task
def exploration_universe_job() -> dict:
    """Refresh the exploration lane: screen the liquid S&P 500 members, admit today's BUY candidates."""
    def work(db):
        from app.services.exploration_universe import run_exploration_universe

        return {"job": "exploration_universe_job", **run_exploration_universe(db)}

    return _run_job("exploration_universe_job", work)


@celery_app.task
def market_events_job() -> dict:
    """Refresh the Fed, CPI and jobs-report calendar for the BUY blackout."""
    def work(db):
        from app.services.earnings_calendar import tell_about_unknown_earnings
        from app.services.market_events import refresh_market_events
        from app.services.trading_universe import execution_symbols

        result = refresh_market_events(db)
        return {"job": "market_events_job", "status": result["status"], "events": len(result["events"]),
                "missing": result["missing"], "errors": result["errors"],
                "earnings": tell_about_unknown_earnings(db, execution_symbols(), datetime.now(timezone.utc))}

    return _run_job("market_events_job", work)


@celery_app.task
def market_gauges_job() -> dict:
    """Store the VIX and the share of S&P 500 members above their 200-day average."""
    def work(db):
        from app.services.market_gauges import refresh_market_gauges

        return {"job": "market_gauges_job", **refresh_market_gauges(db)}

    return _run_job("market_gauges_job", work)


@celery_app.task
def meta_label_retrain_job() -> dict:
    """Retrain the meta-label BUY filter off hours when due (paper only)."""
    from app.services.intraday_data import session_bounds

    now = datetime.now(timezone.utc)
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is not None and bounds[0] - timedelta(minutes=30) <= now < bounds[1]:
        return {"status": "deferred", "job": "meta_label_retrain_job",
                "reason": "model retraining is deferred outside the regular session"}

    def work(db):
        from app.services.meta_label_learning import retrain_meta_label

        result = retrain_meta_label(db, now=now)
        db.commit()
        return {"job": "meta_label_retrain_job", **result}

    return _run_job("meta_label_retrain_job", work)


@celery_app.task
def strategy_discovery_job() -> dict:
    """Weekly: test the rule-candidate library and admit/retire paper candidates (paper only)."""
    from app.services.intraday_data import session_bounds

    now = datetime.now(timezone.utc)
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is not None and bounds[0] - timedelta(minutes=30) <= now < bounds[1]:
        return {"status": "deferred", "job": "strategy_discovery_job",
                "reason": "strategy discovery is deferred outside the regular session"}

    def work(db):
        from app.services.strategy_discovery import run_strategy_discovery

        result = run_strategy_discovery(db, now=now)
        db.commit()
        return {"job": "strategy_discovery_job", **result}

    return _run_job("strategy_discovery_job", work)


@celery_app.task
def experiment_engine_job() -> dict:
    """Weekly: run the pre-registered gate experiments the repeating losses call for (paper only)."""
    from app.services.intraday_data import session_bounds

    now = datetime.now(timezone.utc)
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is not None and bounds[0] - timedelta(minutes=30) <= now < bounds[1]:
        return {"status": "deferred", "job": "experiment_engine_job",
                "reason": "the experiment engine is deferred outside the regular session"}

    def work(db):
        from app.services.experiment_engine import run_experiment_engine

        result = run_experiment_engine(db, now=now)
        db.commit()
        if result.get("planned") and not result.get("experiments") and result.get("errors"):
            # Every planned experiment failed before it could run (2026-11-10/11:
            # three runs ended in "no price history to replay" and each was
            # recorded as a completed weekly run). "deferred" is not a run, so
            # the weekday after-close catch-up tries it once more.
            return {"job": "experiment_engine_job", **result, "status": "deferred",
                    "reason": "no planned experiment could run: " + str(result["errors"][0].get("error"))}
        return {"job": "experiment_engine_job", **result}

    return _run_job("experiment_engine_job", work)


@celery_app.task
def missed_job_catchup_job() -> dict:
    """Weekdays after the close: queue weekly research runs deferred or missed during the day."""
    import redis

    from app.tasks.catchup import queue_missed_jobs_from_store

    client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=5)
    try:
        queued = queue_missed_jobs_from_store(client, celery_app.conf.beat_schedule, celery_app.send_task)
    finally:
        client.close()
    return {"status": "complete", "job": "missed_job_catchup_job", "queued": [item["entry"] for item in queued]}


@celery_app.task
def experiment_verdict_job() -> dict:
    """Daily: judge each adopted experiment on its forward paper trades; revert what is not helping."""
    def work(db):
        from app.services.experiment_engine import review_changes

        result = review_changes(db)
        db.commit()
        return {"job": "experiment_verdict_job", **result, "live_authorized": False}

    return _run_job("experiment_verdict_job", work)


@celery_app.task
def gate_cost_job() -> dict:
    """Daily after the close: score the BUYs each entry gate withheld under the tested exits (paper only)."""
    def work(db):
        from app.services.gate_cost import record_gate_costs
        from app.services.news_discovery import _import_daily

        result = record_gate_costs(db, importer=_import_daily)
        db.commit()
        return {"job": "gate_cost_job", **result, "live_authorized": False}

    return _run_job("gate_cost_job", work)


@celery_app.task
def research_shadow_book_job() -> dict:
    """After the close, on the research worker: observe the wider research list. Places no order (research only)."""
    def work(db):
        from app.services.research_shadow_book import run_shadow_book

        result = run_shadow_book(db)
        return {"job": "research_shadow_book_job", **result, "live_authorized": False}

    return _run_job("research_shadow_book_job", work)


@celery_app.task
def research_lab_job(requested_by: str | None = None) -> dict:
    """After the shadow book, on the research worker: read what the day added and write the morning briefing (research only).

    ``requested_by`` is set when a person asked for the report to be regenerated.
    """
    def work(db):
        from app.services.research_lab import run_cycle

        result = run_cycle(db, requested_by=requested_by)
        return {"job": "research_lab_job", **result, "live_authorized": False}

    return _run_job("research_lab_job", work)


@celery_app.task
def setup_shadow_job() -> dict:
    """Daily after the close: score every candidate gate value's hypothetical trades from the recorded BUY decisions (paper only)."""
    def work(db):
        from app.services.setup_shadow import record_scores

        result = record_scores(db)
        db.commit()
        return {"job": "setup_shadow_job", **result, "live_authorized": False}

    return _run_job("setup_shadow_job", work)


@celery_app.task
def signal_autopsy_job() -> dict:
    """Weekly (Sunday, before the experiment engine): per strategy, the entry features of losses vs wins and the scope candidates (paper only)."""
    def work(db):
        from app.services.signal_autopsy import record_autopsies

        result = record_autopsies(db)
        db.commit()
        return {"job": "signal_autopsy_job", **result, "live_authorized": False}

    return _run_job("signal_autopsy_job", work)


@celery_app.task
def paper_cost_calibration_job() -> dict:
    """Weekly (Saturday): fit the replay cost model to the last sessions of paper fills (paper only)."""
    def work(db):
        from app.services.paper_cost_calibration import record_calibration

        result = record_calibration(db)
        db.commit()
        return {"job": "paper_cost_calibration_job", **result, "live_authorized": False}

    return _run_job("paper_cost_calibration_job", work)


@celery_app.task
def feed_hygiene_job() -> dict:
    """Weekdays after the close (past the 15-minute SIP delay): benchmark the session's paper fills
    against delayed consolidated (SIP) bars and log IEX-vs-SIP stop/target touch disagreements (paper only)."""
    def work(db):
        from app.services.feed_hygiene import record_feed_divergence, record_sip_references

        references = record_sip_references(db)
        divergence = record_feed_divergence(db)
        db.commit()
        return {"job": "feed_hygiene_job", "sip_references": references, "feed_divergence": divergence,
                "live_authorized": False}

    return _run_job("feed_hygiene_job", work)


@celery_app.task
def weekly_performance_report_job() -> dict:
    """Store the weekend paper performance report (read-only on strategies)."""
    def work(db):
        from app.services.weekly_report import record_weekly_report

        return {"job": "weekly_performance_report_job", **record_weekly_report(db), "paper_only": True}

    return _run_job("weekly_performance_report_job", work)


@celery_app.task
def engine_audit_job() -> dict:
    """Weekly (Saturday, after the report): expected vs realised per adopted change; set the engine's calibration factor (paper only)."""
    def work(db):
        from app.services.engine_audit import record_engine_audit

        result = record_engine_audit(db)
        db.commit()
        return {"job": "engine_audit_job", **result, "live_authorized": False}

    return _run_job("engine_audit_job", work)


@celery_app.task
def yardstick_job() -> dict:
    """Weekly (Saturday, after the cost calibration): realised-cost table, measured round trips, trials per family (paper only)."""
    def work(db):
        from app.services.yardstick import record_yardstick

        result = record_yardstick(db)
        db.commit()
        return {"job": "yardstick_job", **result, "live_authorized": False}

    return _run_job("yardstick_job", work)


@celery_app.task
def forward_experiments_review_job() -> dict:
    """Weekly (Saturday, after the yardstick): append a review of the frozen forward experiments when the schedule calls for one (paper only)."""
    def work(db):
        from app.services.forward_experiments import record_review, settle_closures

        # A closed candidate's row is retired once it holds no lot; a review
        # that records a triggered stop rule closes the candidate.
        settled = settle_closures(db)
        db.commit()
        result = record_review(db)
        db.commit()
        return {"job": "forward_experiments_review_job", **result, "settled": settled, "live_authorized": False}

    return _run_job("forward_experiments_review_job", work)


@celery_app.task
def cost_probe_job() -> dict:
    """In session: one tick of the cost probes (record a finished round trip, close a due probe or open the week's next)."""
    def work(db):
        from app.services.cost_probes import held_back, record_tick, run_probe_cycle
        from app.services.held_back_alarm import record_held_back

        result = run_probe_cycle(db)
        db.commit()
        record_tick(result)
        if held_back(result):
            record_held_back("cost_probe", result.get("reason"))
        return {"job": "cost_probe_job", **result}

    return _run_job("cost_probe_job", work)


@celery_app.task
def event_log_daily_job() -> dict:
    """Weekdays before the open: refresh the S&P 500 earnings calendar snapshot and log matured reports (paper only)."""
    def work(db):
        from app.services.event_logs import run_daily

        result = run_daily(db)
        db.commit()
        return {"job": "event_log_daily_job", **result, "live_authorized": False}

    return _run_job("event_log_daily_job", work)


@celery_app.task
def event_log_weekly_job() -> dict:
    """Weekly (Saturday): log the new pre-ex-dividend windows of S&P 500 members (paper only)."""
    def work(db):
        from app.services.event_logs import run_weekly

        result = run_weekly(db)
        db.commit()
        return {"job": "event_log_weekly_job", **result, "live_authorized": False}

    return _run_job("event_log_weekly_job", work)


@celery_app.task
def dividend_check_job() -> dict:
    """Weekly: are DIV entries booked in the Alpaca paper activities feed? (read-only; fails safe without data)."""
    def work(db):
        from app.services.dividend_check import record_dividend_check

        result = record_dividend_check(db)
        db.commit()
        return {"job": "dividend_check_job", **result, "live_authorized": False}

    return _run_job("dividend_check_job", work)


@celery_app.task
def sleeve_guardrail_job() -> dict:
    """Weekdays after the close: the monthly sleeves' harm guardrail on daily active P&L (paper only)."""
    def work(db):
        from app.services.sleeve_guardrail import review_monthly_sleeves

        result = review_monthly_sleeves(db)
        db.commit()
        return {"job": "sleeve_guardrail_job", **result, "live_authorized": False}

    return _run_job("sleeve_guardrail_job", work)


@celery_app.task
def parameter_application_job() -> dict:
    """Advance governed paper parameter sets through their learning cycles."""
    def work(db):
        from app.services.parameter_application import advance_parameter_applications

        result = advance_parameter_applications(db)
        db.commit()
        return {"job": "parameter_application_job", **result, "paper_only": True, "live_authorized": False}

    return _run_job("parameter_application_job", work)


@celery_app.task
def target_weight_rebalance_job() -> dict:
    """Slow book (target_weight_book.py): weekdays mid-session, clear of the auctions. Plans the tranche
    whose week it is (once a month each) and sends the netted orders still missing (paper only)."""
    def work(db):
        from app.services.held_back_alarm import record_held_back, record_settled, target_weight_held_back
        from app.services.target_weight_book import run_rebalance

        result = run_rebalance(db)
        reason = target_weight_held_back(result)
        if reason:
            record_held_back("target_weight", reason)
        elif result.get("nothing_to_send"):
            record_settled("target_weight")
        return result

    return _run_job("target_weight_rebalance_job", work)


@celery_app.task
def held_back_session_alarm_job() -> dict:
    """In session: warn once a day when something wanted to trade, was held back, and no order was sent."""
    def work(db):
        from app.services.held_back_alarm import check_held_back_session

        result = check_held_back_session(db)
        db.commit()
        return result

    return _run_job("held_back_session_alarm_job", work)


@celery_app.task
def target_weight_daily_job() -> dict:
    """Slow book after the close: fill benchmarks against delayed SIP, modeled distributions, sleeve
    daily P&L, post-tranche checks and the monthly pass-rule verdicts (paper only)."""
    def work(db):
        from app.services.target_weight_book import run_daily

        return run_daily(db)

    return _run_job("target_weight_daily_job", work)


@celery_app.task
def defensive_sleeve_daily_job() -> dict:
    """Defensive sleeve (defensive_sleeve.py): the zero-capital Design A shadow's hypothetical tranche fills and
    daily shadow P&L against the passive arm, and the one re-decision trigger. Places no orders (paper only)."""
    def work(db):
        from app.services.defensive_sleeve import run_shadow

        return run_shadow(db)

    return _run_job("defensive_sleeve_daily_job", work)
