from __future__ import annotations

from datetime import UTC, datetime, timedelta
import os

import redis
from fastapi.encoders import jsonable_encoder
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Notification
from app.services.audit import write_audit_log
from app.services.broker import broker_status
from app.services.intraday_data import NY, session_bounds
from app.services.notifications import create_notification
from app.services.readiness import monitor_readiness, readiness_snapshot  # noqa: F401  (readiness_snapshot: patched by tests)
from app.tasks.celery_app import (
    GENERAL_WORKER_QUEUES,
    INTRADAY_MARKET_DATA_QUEUE,
    MONITORING_QUEUE,
    RESEARCH_MARKET_DATA_QUEUE,
    SCALP_RESEARCH_QUEUE,
    celery_app,
)

REQUIRED_REGISTERED_TASKS = frozenset(
    {
        "app.tasks.jobs.strategy_learning_scope_job",
        "app.tasks.jobs.retry_failed_strategy_learning_scopes_job",
        "app.tasks.jobs.intraday_market_data_import",
        "app.tasks.jobs.model_realization_scoring_job",
        "app.tasks.jobs.paper_trading_signal_job",
        "app.tasks.jobs.scalp_research_job",
        "app.tasks.jobs.scheduled_scalp_research_job",
        "app.tasks.jobs.expire_stale_scalp_research_runs_job",
    }
)


def _status(ok: bool) -> str:
    return "ready" if ok else "blocked"


def _check_database(db: Session) -> dict:
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        return {
            "name": "Database",
            "status": "blocked",
            "message": "Database connection failed.",
            "details": {"error_type": exc.__class__.__name__},
        }
    return {"name": "Database", "status": "ready", "message": "Database connection succeeded.", "details": {}}


def _check_redis() -> dict:
    configured = bool(os.environ.get("REDIS_URL", "").strip())
    if not configured:
        return {
            "name": "Redis",
            "status": "blocked",
            "message": "Redis is not configured. Workers and scheduled jobs cannot be trusted.",
            "details": {"configured": False, "reachable": False},
        }
    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
        pong = bool(client.ping())
    except Exception as exc:
        return {
            "name": "Redis",
            "status": "blocked",
            "message": "Redis connection failed. Workers and scheduled jobs cannot be trusted.",
            "details": {"configured": True, "reachable": False, "error_type": exc.__class__.__name__},
        }
    return {
        "name": "Redis",
        "status": _status(pong),
        "message": "Redis connection succeeded." if pong else "Redis did not respond to ping.",
        "details": {"configured": True, "reachable": pong},
    }


def _check_market_readiness(readiness: dict) -> dict:
    market_check = next((check for check in readiness["checks"] if check["name"] == "Market data"), None)
    if not market_check:
        return {
            "name": "Trusted market data",
            "status": "blocked",
            "message": "Readiness did not include a market data check.",
            "details": {},
        }
    details = market_check.get("details", {})
    untrusted = details.get("untrusted_assets", [])
    missing = details.get("missing_assets", [])
    stale = details.get("stale_assets", [])
    ok = market_check["status"] == "ready" and not untrusted and not missing and not stale
    return {
        "name": "Trusted market data",
        "status": _status(ok),
        "message": "Active assets have recent trusted market data." if ok else "Active assets need a fresh trusted market import before deployment can be trusted.",
        "details": details,
    }


def _check_celery_schedule() -> dict:
    job_names = sorted(celery_app.conf.beat_schedule.keys())
    required_jobs = {
        "daily-market-data-import",
        "model-realization-scoring",
        "deployment-monitor-job",
        "strategy-learning-batch-job",
        "strategy-learning-failure-retry",
        "paper-trading-signal-job",
        "stock-paper-broker-reconciliation-job",
        "intraday-market-data-import",
        "stock-training-recovery-job",
        "scheduled-stock-challenger-retraining",
        "scheduled-stock-paper-trial-handoff",
        "scheduled-stock-paper-promotion",
        "stock-forward-trial-observe",
        "stock-forward-trial-reconcile",
        "scalp-research-batch",
    }
    direct_monitor = os.environ.get("PAPER_DIRECT_MONITOR_LOOP", "false").strip().lower() == "true"
    if not direct_monitor:
        required_jobs.add("stock-monitoring-job")
    # Operators may deliberately shed research jobs on small hosts.
    required_jobs -= {
        name.strip() for name in os.environ.get("PAPER_BEAT_EXCLUDE", "").split(",") if name.strip()
    }
    missing = sorted(required_jobs - set(job_names))
    return {
        "name": "Scheduled job definitions",
        "status": _status(not missing),
        "message": "Required scheduled jobs are defined." if not missing else "Required scheduled job definitions are missing.",
        "details": {
            "configured_jobs": job_names,
            "missing_required_jobs": missing,
            "monitoring_mode": "direct_supervised_loop" if direct_monitor else "celery_beat_task",
            "direct_monitor_loop_enabled": direct_monitor,
        },
    }


def _check_celery_workers() -> dict:
    """Require ping and queue-subscription evidence, never configuration alone."""
    try:
        # The hosted compact worker shares a small VM with the API and can be
        # briefly occupied by a market-data task. Keep the probe bounded, but
        # allow enough time for a real ping instead of recording a false
        # zero-worker result during normal queue activity.
        # Inspect's timeout only bounds replies, not Redis connection retries.
        # A health-page request must fail promptly when the broker is offline.
        with celery_app.connection_for_read(
            connect_timeout=2,
            transport_options={"socket_connect_timeout": 2, "socket_timeout": 2},
        ) as connection:
            connection.ensure_connection(max_retries=0)
            inspector = celery_app.control.inspect(timeout=5, connection=connection)
            responses = inspector.ping() or {}
            workers = sorted(
                name for name, response in responses.items()
                if isinstance(response, dict) and response.get("ok") == "pong"
            )
            # A broadcast waits out its whole timeout unless it knows how many
            # replies to expect; the ping has just told who is there. Two more
            # full waits made this check, and the Health page, take 15 s.
            if workers:
                inspector = celery_app.control.inspect(
                    destination=workers, timeout=5, connection=connection, limit=len(workers))
            active_queues = (inspector.active_queues() or {}) if workers else {}
            registered_responses = (inspector.registered() or {}) if workers else {}
    except Exception as exc:
        return {
            "name": "Celery workers",
            "status": "blocked",
            "message": "Celery worker or queue inspection failed; worker availability is unconfirmed.",
            "details": {
                "workers": [],
                "worker_count": 0,
                "intraday_workers": [],
                "intraday_worker_count": 0,
                "dedicated_intraday_workers": [],
                "dedicated_intraday_worker_count": 0,
                "general_workers": [],
                "general_worker_count": 0,
                "research_workers": [],
                "research_worker_count": 0,
                "dedicated_research_workers": [],
                "dedicated_research_worker_count": 0,
                "scalp_research_workers": [],
                "scalp_research_worker_count": 0,
                "dedicated_scalp_research_workers": [],
                "dedicated_scalp_research_worker_count": 0,
                "worker_queues": {},
                "missing_general_queues": sorted(GENERAL_WORKER_QUEUES),
                "required_research_queue": RESEARCH_MARKET_DATA_QUEUE,
                "missing_research_queue": True,
                "required_scalp_research_queue": SCALP_RESEARCH_QUEUE,
                "missing_scalp_research_queue": True,
                "registered_tasks": {},
                "missing_registered_tasks": sorted(REQUIRED_REGISTERED_TASKS),
                "error_type": exc.__class__.__name__,
            },
        }

    worker_queues = {}
    for worker in workers:
        queue_names = {
            entry.get("name")
            for entry in (active_queues.get(worker) or [])
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        }
        worker_queues[worker] = sorted(queue_names)

    # The hosted layout gives the learning queue a worker of its own
    # (paper-research), so the compact core is recognised without it. Learning
    # must still have a consumer: missing_general_queues below covers that.
    compact_required_queues = (
        (set(GENERAL_WORKER_QUEUES) - {"learning"})
        | {INTRADAY_MARKET_DATA_QUEUE, RESEARCH_MARKET_DATA_QUEUE,
           SCALP_RESEARCH_QUEUE, MONITORING_QUEUE}
    )
    compact_workers = sorted(
        worker for worker, queues in worker_queues.items()
        if compact_required_queues.issubset(set(queues))
    )

    intraday_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if INTRADAY_MARKET_DATA_QUEUE in queues
    )
    dedicated_intraday_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if queues == [INTRADAY_MARKET_DATA_QUEUE]
    )
    research_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if RESEARCH_MARKET_DATA_QUEUE in queues
    )
    dedicated_research_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if queues == [RESEARCH_MARKET_DATA_QUEUE]
    )
    scalp_research_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if SCALP_RESEARCH_QUEUE in queues
    )
    dedicated_scalp_research_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if queues == [SCALP_RESEARCH_QUEUE]
    )
    general_workers = sorted(
        worker
        for worker, queues in worker_queues.items()
        if GENERAL_WORKER_QUEUES.intersection(queues)
    )
    served_queues = {queue for queues in worker_queues.values() for queue in queues}
    missing_general_queues = sorted(GENERAL_WORKER_QUEUES - served_queues)
    missing_research_queue = not dedicated_research_workers and not compact_workers
    missing_scalp_research_queue = not dedicated_scalp_research_workers and not compact_workers
    compact_queue_coverage = bool(compact_workers)
    registered_tasks = {
        worker: sorted(set(tasks or []))
        for worker, tasks in registered_responses.items()
        if isinstance(tasks, (list, tuple, set))
    } if isinstance(registered_responses, dict) else {}
    registered_union = {
        task
        for tasks in registered_tasks.values()
        for task in tasks
    }
    registration_evidence_available = isinstance(registered_responses, dict) and bool(registered_responses)
    missing_registered_tasks = sorted(
        REQUIRED_REGISTERED_TASKS - registered_union
    ) if registration_evidence_available else []
    if not dedicated_intraday_workers and not compact_queue_coverage:
        message = (
            "No dedicated Celery worker is listening exclusively to the intraday "
            "market-data queue; "
            "one-minute market polling is blocked."
        )
    elif missing_research_queue:
        message = (
            "No dedicated Celery worker is listening exclusively to the research "
            "market-data queue; delayed observations are blocked."
        )
    elif missing_scalp_research_queue:
        message = (
            "No dedicated Celery worker is listening exclusively to the scalp "
            "research queue; scalp research is blocked."
        )
    elif missing_general_queues:
        message = (
            "Required Celery queues have no responding consumer: "
            + ", ".join(missing_general_queues)
        )
    elif missing_registered_tasks:
        message = (
            "Required Celery task registrations are missing: "
            + ", ".join(missing_registered_tasks)
        )
    else:
        message = (
            "One bounded compact Celery worker is listening to all required paper queues."
            if compact_queue_coverage else
            "Dedicated intraday and general Celery workers are listening to their queues."
        )

    return {
        "name": "Celery workers",
        "status": _status(
            bool(workers)
            and bool(dedicated_intraday_workers or compact_queue_coverage)
            and not missing_research_queue
            and not missing_scalp_research_queue
            and not missing_general_queues
            and not missing_registered_tasks
        ),
        "message": message if workers else "No Celery workers responded to ping.",
        "details": {
            "workers": workers,
            "worker_count": len(workers),
            "intraday_workers": intraday_workers,
            "intraday_worker_count": len(intraday_workers),
            "dedicated_intraday_workers": dedicated_intraday_workers,
            "dedicated_intraday_worker_count": len(dedicated_intraday_workers),
            "general_workers": general_workers,
            "general_worker_count": len(general_workers),
            "research_workers": research_workers,
            "research_worker_count": len(research_workers),
            "dedicated_research_workers": dedicated_research_workers,
            "dedicated_research_worker_count": len(dedicated_research_workers),
            "scalp_research_workers": scalp_research_workers,
            "scalp_research_worker_count": len(scalp_research_workers),
            "dedicated_scalp_research_workers": dedicated_scalp_research_workers,
            "dedicated_scalp_research_worker_count": len(dedicated_scalp_research_workers),
            "compact_workers": compact_workers,
            "compact_worker_count": len(compact_workers),
            "compact_queue_coverage": compact_queue_coverage,
            "worker_queues": worker_queues,
            "required_intraday_queue": INTRADAY_MARKET_DATA_QUEUE,
            "required_general_queues": sorted(GENERAL_WORKER_QUEUES),
            "missing_general_queues": missing_general_queues,
            "required_research_queue": RESEARCH_MARKET_DATA_QUEUE,
            "missing_research_queue": missing_research_queue,
            "required_scalp_research_queue": SCALP_RESEARCH_QUEUE,
            "missing_scalp_research_queue": missing_scalp_research_queue,
            "registered_tasks": registered_tasks,
            "missing_registered_tasks": missing_registered_tasks,
        },
    }


def _check_celery_beat() -> dict:
    """A configured beat schedule is not proof that exactly one beat is running."""
    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
        keys = sorted(
            key.decode() if isinstance(key, bytes) else key
            for pattern in ("celery:beat:heartbeat*", "celery:beat:lease*", "celerybeat-heartbeat*")
            for key in client.scan_iter(match=pattern)
        )
        keys = sorted(set(keys))
    except Exception as exc:
        return {
            "name": "Celery beat scheduler",
            "status": "blocked",
            "message": "Celery beat heartbeat/lease is unavailable.",
            "details": {"evidence": [], "error_type": exc.__class__.__name__},
        }
    status = "ready" if len(keys) == 1 else "blocked"
    message = (
        "Exactly one Celery beat scheduler is evidenced by a Redis lease/heartbeat."
        if len(keys) == 1
        else "Exactly one Celery beat scheduler could not be evidenced by a Redis lease/heartbeat."
    )
    return {"name": "Celery beat scheduler", "status": status, "message": message, "details": {"evidence": keys, "count": len(keys)}}


def _check_live_trading_safety() -> dict:
    broker = broker_status()
    ok = bool(broker.get("paper_trading_enabled")) and bool(broker.get("live_trading_blocked")) and not settings.allow_live_trading
    return {
        "name": "Live trading safety",
        "status": _status(ok),
        "message": "Live trading is disabled and paper trading is the only allowed broker mode."
        if ok
        else "Live trading safety is not locked down.",
        "details": {"allow_live_trading": settings.allow_live_trading, "broker": broker},
    }


def deployment_monitor_snapshot(db: Session) -> dict:
    # The API's shared snapshot when it is fresh, so the worker does not build
    # a second one (readiness.monitor_readiness).
    readiness, readiness_source = monitor_readiness(db)
    checks = [
        _check_database(db),
        _check_redis(),
        _check_market_readiness(readiness),
        _check_celery_schedule(),
        _check_celery_workers(),
        _check_celery_beat(),
        _check_live_trading_safety(),
    ]
    blockers = [check["name"] for check in checks if check["status"] == "blocked"]
    warnings = [check["name"] for check in checks if check["status"] == "warning"]
    readiness_blockers = [check["name"] for check in readiness["checks"] if check["status"] == "blocked"]
    readiness_warnings = [check["name"] for check in readiness["checks"] if check["status"] == "warning"]

    # Readiness warnings can be explicitly acceptable for paper operation
    # (for example, incomplete broker cost metadata).  They must not turn a
    # paper-safe deployment into a critical incident when no blocking check
    # exists.  `paper_trading_allowed` already excludes unexpected warnings
    # and every blocked check, while live safety remains independently locked.
    deployable = not blockers and readiness["paper_trading_allowed"]
    return {
        "generated_at": datetime.utcnow(),
        "environment": settings.environment,
        "deployable": deployable,
        "status": "ready" if deployable else "blocked",
        "paper_trading_allowed": readiness["paper_trading_allowed"],
        "live_trading_allowed": False,
        "message": "Deployment checks are ready for paper-only operation."
        if deployable
        else "Deployment is not ready for trusted paper operation.",
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "readiness_status": readiness["overall_status"],
        "readiness_blockers": readiness_blockers,
        "readiness_warnings": readiness_warnings,
        "readiness_source": readiness_source,
        "readiness": readiness,
    }


# The first minute of a session is stored one to three minutes after the open.
FIRST_MINUTE_WAIT = timedelta(minutes=3)


def _only_waits_for_the_first_minute(snapshot: dict) -> bool:
    """Blocked by nothing but the minute feed, judged when the new session cannot have a minute yet."""
    if snapshot["blockers"] or snapshot["readiness_blockers"] != ["Intraday feed"]:
        return False
    judged = (snapshot.get("readiness") or {}).get("generated_at")
    if not isinstance(judged, datetime):
        return False
    judged = judged.replace(tzinfo=UTC) if judged.tzinfo is None else judged
    bounds = session_bounds(judged.astimezone(NY).date())
    return bounds is not None and bounds[0] <= judged < bounds[0] + FIRST_MINUTE_WAIT


def run_deployment_monitor(db: Session, *, source: str = "manual") -> dict:
    snapshot = deployment_monitor_snapshot(db)
    snapshot_payload = jsonable_encoder(snapshot)
    # Each check by name, once; "blocked: none" in a critical alert told nobody anything.
    blocker_text = ", ".join(dict.fromkeys([*snapshot["blockers"], *snapshot["readiness_blockers"]])) or "no check named"
    status = "ready" if snapshot["deployable"] else "blocked"
    # Readiness can hold paper runs on a warning outside its allowed set (for
    # example "Strategy availability" while only the slow book and probes
    # trade) with no blocked check at all. Name those warnings, and raise a
    # warning rather than a critical incident: on 2026-11-10 the alert read
    # "blocked: none. Readiness blockers: none." at critical severity.
    held_by = list((snapshot.get("readiness") or {}).get("paper_trading_unexpected_warnings") or [])
    hard_block = bool(snapshot["blockers"] or snapshot["readiness_blockers"])
    severity = "critical" if hard_block or not held_by else "warning"
    title = "Deployment monitor blocked" if severity == "critical" else "Deployment monitor: paper runs held by a warning"
    message = (
        "Deployment monitor is ready for paper-only operation."
        if snapshot["deployable"]
        else (f"Blocked by: {blocker_text}." if hard_block or not held_by else "No check is blocked.")
        + (f" Readiness warnings holding paper runs: {', '.join(held_by)}." if held_by else "")
    )
    # The whole report is in this run's audit row. A copy in the alert made each
    # one 125-500 KB, and the alerts page downloads forty at a time.
    alert_payload = {"source": source, "snapshot_in": "audit_logs", **{
        key: snapshot_payload.get(key) for key in (
            "generated_at", "status", "blockers", "readiness_status", "readiness_blockers", "readiness_warnings")}}
    notification = (
        db.query(Notification)
        .filter(
            Notification.category == "deployment_monitor",
            Notification.source == "deployment_monitor",
            Notification.entity_type == "deployment",
            Notification.status != "resolved",
        )
        .order_by(Notification.created_at.desc())
        .first()
    )

    notification_action = "none"
    notification_id = notification.id if notification else None
    if snapshot["deployable"]:
        if notification:
            notification.status = "resolved"
            if not notification.acknowledged_at:
                notification.acknowledged_at = datetime.utcnow()
            notification.resolved_at = datetime.utcnow()
            notification.updated_at = datetime.utcnow()
            notification_action = "resolved"
            notification_id = notification.id
    elif _only_waits_for_the_first_minute(snapshot):
        notification_action = "waiting_for_the_first_minute"  # the next check, 15 minutes later, speaks up if it stays
    elif notification:
        notification.severity = severity
        notification.title = title
        notification.message = message
        notification.payload = alert_payload
        notification.updated_at = datetime.utcnow()
        notification_action = "updated"
        notification_id = notification.id
    else:
        notification = create_notification(
            db,
            category="deployment_monitor",
            severity=severity,
            source="deployment_monitor",
            title=title,
            message=message,
            entity_type="deployment",
            payload=alert_payload,
        )
        notification_action = "created"
        db.flush()
        notification_id = notification.id

    write_audit_log(
        db,
        event_type="deployment_monitor",
        action=source,
        status=status,
        message=message,
        entity_type="deployment",
        entity_id=notification_id,
        payload={
            "snapshot": snapshot_payload,
            "notification_action": notification_action,
            "notification_id": notification_id,
        },
    )
    db.commit()
    if notification and notification_id is None:
        db.refresh(notification)
        notification_id = notification.id
    return {
        "status": status,
        "source": source,
        "deployable": snapshot["deployable"],
        "blockers": snapshot["blockers"],
        "readiness_status": snapshot["readiness_status"],
        "readiness_blockers": snapshot["readiness_blockers"],
        "notification_action": notification_action,
        "notification_id": notification_id,
        "snapshot": snapshot,
    }
