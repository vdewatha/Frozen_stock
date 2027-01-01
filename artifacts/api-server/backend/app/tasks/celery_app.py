from __future__ import annotations

import json
import os
import socket

from celery import Celery
from celery.schedules import crontab
from celery.signals import heartbeat_sent, task_postrun, task_prerun, task_success, worker_ready
from kombu import Exchange, Queue
import redis

from app.core.config import settings

INTRADAY_MARKET_DATA_QUEUE = "intraday_market_data"
RESEARCH_MARKET_DATA_QUEUE = "research_market_data"
SCALP_RESEARCH_QUEUE = "scalp_research"
MONITORING_QUEUE = "monitoring"
# Short (under a minute), frequent learning jobs. On the learning queue they
# sat behind multi-hour research tasks and expired before they ever ran.
LEARNING_FAST_QUEUE = "learning_fast"
# The five-minute broker reconciliation is the watchdog's broker heartbeat. It
# gets a lane of its own so the minutely signal pass cannot queue it past the
# watchdog's ten-minute staleness limit (which re-pauses recovery).
BROKER_RECONCILIATION_QUEUE = "broker_reconciliation"
GENERAL_WORKER_QUEUES = frozenset({"default", "market_data", "learning", "paper_trading", "risk"})
OBSERVATION_TASKS = frozenset({
    "app.tasks.jobs.iex_research_collection_job",
    "app.tasks.jobs.delayed_sip_collection_job",
})


def configured_schedule(schedule: dict, *, observation_only: bool) -> dict:
    if not observation_only:
        return schedule
    return {name: entry for name, entry in schedule.items() if entry["task"] in OBSERVATION_TASKS}

celery_app = Celery("trading_app", broker=settings.redis_url, backend=settings.redis_url)
# The worker logs "Task ... succeeded in Xs: <result>" for every task, with the
# result repr up to Celery's default 1,024 characters. Minutely jobs return large
# dicts, so this was most of the deployment's log volume. Trim it to one short
# line; the full result is still stored in the result backend.
TASK_RESULT_LOG_CHARS = 240
celery_app.Task.resultrepr_maxsize = TASK_RESULT_LOG_CHARS
# Only the learning panel reads a stored answer, while its own task runs. Celery
# keeps every answer for a day, about 10 MB an hour of Redis memory here.
celery_app.conf.result_expires = 6 * 60 * 60
celery_app.conf.timezone = "America/New_York"
celery_app.conf.task_track_started = True
celery_app.conf.worker_send_task_events = True
celery_app.conf.task_send_sent_event = True


def _record_worker_heartbeat(*, sender=None, **kwargs) -> None:
    """Publish short-lived evidence from the Celery worker process itself."""
    hostname = getattr(sender, "hostname", None) or kwargs.get("hostname") or socket.gethostname()
    queue_mode = os.environ.get("PAPER_WORKER_QUEUE_MODE", "").strip().lower()
    payload = json.dumps({"hostname": hostname, "queue_mode": queue_mode})
    client = None
    try:
        client = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        client.set(f"celery:worker:heartbeat:{hostname}", payload, ex=90)
    except Exception:
        # Worker health evidence is advisory and must never stop task execution.
        return
    finally:
        if client is not None:
            client.close()


heartbeat_sent.connect(_record_worker_heartbeat, weak=False)
worker_ready.connect(_record_worker_heartbeat, weak=False)


def _record_task_success(*, sender=None, result=None, **kwargs) -> None:
    """Last successful run per task, so beat can catch up missed runs (see catchup.py)."""
    task_name = getattr(sender, "name", None)
    if not task_name:
        return
    client = None
    try:
        from app.tasks.catchup import record_task_success

        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)
        record_task_success(client, task_name, result)
    except Exception:
        # Advisory evidence; never fail a task over it.
        pass
    finally:
        if client is not None:
            client.close()
    _record_durable_task_success(task_name, result)


def _record_durable_task_success(task_name: str, result) -> None:
    """Catch-up entries only: the audit-log copy of the stamp, which survives a restart."""
    db = None
    try:
        from app.tasks.catchup import catchup_task_names, record_durable_success

        if task_name not in catchup_task_names(celery_app.conf.beat_schedule):
            return
        from app.db.session import SessionLocal

        db = SessionLocal()
        record_durable_success(db, task_name, result)
    except Exception:
        # Advisory evidence; never fail a task over it.
        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


task_success.connect(_record_task_success, weak=False)


# Hand a long task's memory back to the kernel when it ends.  The workers are
# thread pools, so there is no child process to recycle: on 2026-11-11 their
# resting memory grew from about 0.35 GiB at boot to 1.6-1.9 GiB, which left
# too little room for the next heavy job and the VM ran out of memory.
TRIM_AFTER_SECONDS = 5.0
_task_started: dict[str, float] = {}


def _note_task_start(*, task_id=None, **kwargs) -> None:
    import time

    if task_id:
        _task_started[str(task_id)] = time.monotonic()


def _trim_after_long_task(*, task_id=None, **kwargs) -> None:
    import time

    started = _task_started.pop(str(task_id), None) if task_id else None
    if started is None or time.monotonic() - started < TRIM_AFTER_SECONDS:
        return
    try:
        from app.core.memory import trim_memory

        trim_memory()
    except Exception:  # memory hygiene must never fail a task
        pass


task_prerun.connect(_note_task_start, weak=False)
task_postrun.connect(_trim_after_long_task, weak=False)
celery_app.conf.task_queues = (
    Queue("default", Exchange("default"), routing_key="default"),
    Queue("market_data", Exchange("market_data"), routing_key="market_data"),
    Queue(INTRADAY_MARKET_DATA_QUEUE, Exchange(INTRADAY_MARKET_DATA_QUEUE), routing_key=INTRADAY_MARKET_DATA_QUEUE),
    Queue(RESEARCH_MARKET_DATA_QUEUE, Exchange(RESEARCH_MARKET_DATA_QUEUE), routing_key=RESEARCH_MARKET_DATA_QUEUE),
    Queue(SCALP_RESEARCH_QUEUE, Exchange(SCALP_RESEARCH_QUEUE), routing_key=SCALP_RESEARCH_QUEUE),
    Queue("learning", Exchange("learning"), routing_key="learning"),
    Queue(LEARNING_FAST_QUEUE, Exchange(LEARNING_FAST_QUEUE), routing_key=LEARNING_FAST_QUEUE),
    Queue("paper_trading", Exchange("paper_trading"), routing_key="paper_trading"),
    Queue("risk", Exchange("risk"), routing_key="risk"),
    Queue(MONITORING_QUEUE, Exchange(MONITORING_QUEUE), routing_key=MONITORING_QUEUE),
    Queue(BROKER_RECONCILIATION_QUEUE, Exchange(BROKER_RECONCILIATION_QUEUE), routing_key=BROKER_RECONCILIATION_QUEUE),
)
celery_app.conf.task_default_queue = "default"
celery_app.conf.worker_prefetch_multiplier = 1
# A message a worker holds longer than this is handed out a second time.  At
# Redis's default of one hour, a job waiting behind a long one, or sent at boot
# to start most of an hour later, could run twice.  It is also how long a
# message of a killed worker waits, so hours and not a day.
celery_app.conf.broker_transport_options = {"visibility_timeout": 4 * 60 * 60}
celery_app.conf.task_routes = {
    "app.tasks.jobs.delayed_sip_collection_job": {"queue": RESEARCH_MARKET_DATA_QUEUE},
    "app.tasks.jobs.iex_research_collection_job": {"queue": RESEARCH_MARKET_DATA_QUEUE},
    "app.tasks.jobs.agent_research_job": {"queue": RESEARCH_MARKET_DATA_QUEUE},
    "app.tasks.jobs.scalp_research_job": {"queue": SCALP_RESEARCH_QUEUE},
    "app.tasks.jobs.scheduled_scalp_research_job": {"queue": SCALP_RESEARCH_QUEUE},
    "app.tasks.jobs.expire_stale_scalp_research_runs_job": {"queue": SCALP_RESEARCH_QUEUE},
    "app.tasks.jobs.daily_market_data_import": {"queue": "market_data"},
    "app.tasks.jobs.intraday_market_data_import": {"queue": INTRADAY_MARKET_DATA_QUEUE},
    # Short HTTP jobs: on the fast lane so a long sweep on paper-core cannot
    # hold them past the open (PR #7).
    "app.tasks.jobs.daily_economic_data_import": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.market_events_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.market_gauges_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.daily_news_import": {"queue": "market_data"},
    "app.tasks.jobs.daily_feature_generation": {"queue": "market_data"},
    "app.tasks.jobs.model_realization_scoring_job": {"queue": "learning"},
    "app.tasks.jobs.daily_market_regime_detection": {"queue": "market_data"},
    "app.tasks.jobs.trade_candidate_scan_job": {"queue": "market_data"},
    "app.tasks.jobs.scanner_refresh_job": {"queue": "learning"},
    "app.tasks.jobs.nightly_backtest_job": {"queue": "learning"},
    "app.tasks.jobs.nightly_strategy_learning_job": {"queue": "learning"},
    "app.tasks.jobs.strategy_learning_scope_job": {"queue": "learning"},
    "app.tasks.jobs.strategy_learning_batch_job": {"queue": "learning"},
    # Each asks the database one short question a minute.  On "learning" they
    # took 2.7 hours a day of the only research process, a new process each
    # time, and waited behind the long jobs whose lost scopes they recover.
    "app.tasks.jobs.recover_unpublished_strategy_learning_scopes_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.retry_failed_strategy_learning_scopes_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.paper_trading_signal_job": {"queue": "paper_trading"},
    "app.tasks.jobs.paper_trade_reconciliation_job": {"queue": "paper_trading"},
    "app.tasks.jobs.stock_paper_broker_reconciliation_job": {"queue": BROKER_RECONCILIATION_QUEUE},
    "app.tasks.jobs.memory_replay_gate_monitor_job": {"queue": "learning"},
    "app.tasks.jobs.deployment_monitor_job": {"queue": "risk"},
    "app.tasks.jobs.strategy_promotion_job": {"queue": "risk"},
    "app.tasks.jobs.risk_monitor_job": {"queue": "risk"},
    "app.tasks.jobs.stock_monitoring_job": {"queue": MONITORING_QUEUE},
    "app.tasks.jobs.live_broker_reconciliation_job": {"queue": "risk"},
    "app.tasks.jobs.short_pilot_watch_job": {"queue": "risk"},
    "app.tasks.jobs.stock_training_job": {"queue": "learning"},
    "app.tasks.jobs.recover_stock_training_jobs_job": {"queue": "learning"},
    "app.tasks.jobs.scheduled_stock_challenger_retraining_job": {"queue": "learning"},
    "app.tasks.jobs.scheduled_stock_paper_trial_handoff_job": {"queue": "learning"},
    "app.tasks.jobs.scheduled_stock_paper_promotion_job": {"queue": "learning"},
    "app.tasks.jobs.stock_forward_trial_observe_job": {"queue": "paper_trading"},
    "app.tasks.jobs.stock_forward_trial_reconcile_job": {"queue": "paper_trading"},
    "app.tasks.jobs.stock_forward_trial_evaluate_job": {"queue": "paper_trading"},
    "app.tasks.jobs.paper_trade_scorecard_snapshot_job": {"queue": "learning"},
    "app.tasks.jobs.operations_health_alert_job": {"queue": "risk"},
    "app.tasks.jobs.paper_auto_revalidation_job": {"queue": "risk"},
    "app.tasks.jobs.explained_halt_auto_resume_job": {"queue": "risk"},
    "app.tasks.jobs.strategy_readmission_job": {"queue": "learning"},
    "app.tasks.jobs.drift_retrain_job": {"queue": "learning"},
    "app.tasks.jobs.loss_feedback_job": {"queue": "learning"},
    "app.tasks.jobs.trade_attribution_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.news_discovery_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.exploration_universe_job": {"queue": "learning"},
    "app.tasks.jobs.meta_label_retrain_job": {"queue": "learning"},
    "app.tasks.jobs.strategy_discovery_job": {"queue": "learning"},
    "app.tasks.jobs.experiment_engine_job": {"queue": "learning"},
    "app.tasks.jobs.experiment_verdict_job": {"queue": "learning"},
    "app.tasks.jobs.missed_job_catchup_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.gate_cost_job": {"queue": "learning"},
    "app.tasks.jobs.setup_shadow_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.research_shadow_book_job": {"queue": "learning"},
    "app.tasks.jobs.research_lab_job": {"queue": "learning"},
    "app.tasks.jobs.signal_autopsy_job": {"queue": "learning"},
    "app.tasks.jobs.paper_cost_calibration_job": {"queue": "learning"},
    "app.tasks.jobs.feed_hygiene_job": {"queue": "market_data"},
    "app.tasks.jobs.weekly_performance_report_job": {"queue": "learning"},
    "app.tasks.jobs.engine_audit_job": {"queue": "learning"},
    "app.tasks.jobs.yardstick_job": {"queue": "learning"},
    "app.tasks.jobs.forward_experiments_review_job": {"queue": "learning"},
    "app.tasks.jobs.cost_probe_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.held_back_session_alarm_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.dividend_check_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.event_log_daily_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.event_log_weekly_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.sleeve_guardrail_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.self_healing_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.reap_stale_jobs_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.signal_retention_job": {"queue": "learning"},
    "app.tasks.jobs.parameter_application_job": {"queue": "learning"},
    # Slow book (target_weight_book.py): the rebalance places paper orders, so
    # it takes the risk lane that every worker layout serves; the after-close
    # ledger job is short HTTP work for the fast lane.
    "app.tasks.jobs.target_weight_rebalance_job": {"queue": "risk"},
    "app.tasks.jobs.target_weight_daily_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.defensive_sleeve_daily_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.alert_delivery_job": {"queue": "risk"},
    "app.tasks.jobs.alert_daily_digest_job": {"queue": "risk"},
    "app.tasks.jobs.paper_mandate_expiry_warning_job": {"queue": "learning"},
    "app.tasks.jobs.database_size_warning_job": {"queue": LEARNING_FAST_QUEUE},
    "app.tasks.jobs.live_mandate_job": {"queue": "risk"},
    "app.tasks.jobs.paper_graduation_auto_review_job": {"queue": "learning"},
}
celery_app.conf.beat_schedule = {
    "delayed-sip-collection": {
        "task": "app.tasks.jobs.delayed_sip_collection_job",
        "schedule": 300,
        "options": {"expires": 240},
    },
    "iex-research-collection": {
        "task": "app.tasks.jobs.iex_research_collection_job",
        "schedule": crontab(),
        "options": {"expires": 55},
    },
    # Slow jobs use wall-clock crontabs, not intervals. Beat's interval clock
    # restarts with every deploy or crash, so a 24-hour interval on a host that
    # restarts more than daily never fires (daily prices went stale for a week).
    # Times are America/New_York: imports land before the open and after the
    # close, and dependent jobs follow them.
    "daily-market-data-import": {"task": "app.tasks.jobs.daily_market_data_import", "schedule": crontab(minute=15, hour="8,17")},
    # Expire a tick before the next cadence window. The task itself also holds
    # a Redis lease, so a slow request is skipped rather than overlapped.
    "intraday-market-data-import": {
        "task": "app.tasks.jobs.intraday_market_data_import",
        # Readiness advances at minute boundaries, independent of beat startup.
        "schedule": crontab(),
        "options": {"expires": 55},
    },
    "daily-economic-data-import": {"task": "app.tasks.jobs.daily_economic_data_import", "schedule": crontab(minute=0, hour=7)},
    # Fed, CPI and jobs-report dates for the announcement blackout.
    "market-events": {
        "task": "app.tasks.jobs.market_events_job",
        "schedule": crontab(minute=45, hour=6),
        "options": {"expires": 6 * 60 * 60},
    },
    # VIX and S&P 500 breadth: after the first 20 minutes and after the close.
    "market-gauges": {
        "task": "app.tasks.jobs.market_gauges_job",
        "schedule": crontab(minute=50, hour="9,16", day_of_week="mon-fri"),
        "options": {"expires": 2 * 60 * 60},
    },
    "daily-news-import": {"task": "app.tasks.jobs.daily_news_import", "schedule": crontab(minute=30, hour=7)},
    # Re-run the trusted prediction pipeline outside market hours only. A run
    # retrains every active symbol and took ~98 minutes on the 2 vCPU VM; the
    # 08:45 and 13:45 runs held the CPU through the open and starved the
    # minutely intraday import. Two runs keep predictions well inside the
    # 48-hour freshness gate. It is serialized by the job lease and never
    # authorizes orders.
    "daily-feature-generation": {"task": "app.tasks.jobs.daily_feature_generation", "schedule": crontab(minute=45, hour="2,17")},
    # Prediction labels mature on trading-day horizons. Re-score often enough
    # to feed the learning and monitoring views without overlapping imports.
    "model-realization-scoring": {
        "task": "app.tasks.jobs.model_realization_scoring_job",
        # Matured one-day forecasts should enter the feedback loop within an
        # hour of their next trusted daily bar, without creating any orders.
        "schedule": crontab(minute=50),
    },
    # The scanner fits models and runs backtests for every symbol and strategy;
    # its 09:00 and 14:00 runs competed for the CPU with the session's
    # minutely import and signal pass. It is research-only, so it runs off hours.
    "trade-candidate-scan-job": {"task": "app.tasks.jobs.trade_candidate_scan_job", "schedule": crontab(minute=0, hour="3,18")},
    "daily-market-regime-detection": {"task": "app.tasks.jobs.daily_market_regime_detection", "schedule": crontab(minute=0, hour=18)},
    "nightly-backtest-job": {"task": "app.tasks.jobs.nightly_backtest_job", "schedule": crontab(minute=0, hour=19)},
    # Not scheduled: nightly_strategy_learning_job, paper_trade_reconciliation_job,
    # memory_replay_gate_monitor_job, strategy_promotion_job and risk_monitor_job.
    # Each belongs to the retired simulator and only returns "quarantined"; the
    # stock-paper book has its own learning, reconciliation and risk jobs below.
    "strategy-learning-batch-job": {"task": "app.tasks.jobs.strategy_learning_batch_job", "schedule": crontab(minute=0, hour="*/6")},
    "strategy-learning-dispatch-recovery": {
        "task": "app.tasks.jobs.recover_unpublished_strategy_learning_scopes_job",
        "schedule": 60,
        "options": {"expires": 55},
    },
    "strategy-learning-failure-retry": {
        "task": "app.tasks.jobs.retry_failed_strategy_learning_scopes_job",
        # The task applies a per-alert 15-minute cooldown, so a minutely
        # check reduces recovery latency without duplicating scope work.
        "schedule": 60,
        "options": {"expires": 55},
    },
    # Keep the governed paper signal lane aligned with the one-minute scalp
    # research cadence. Reservation idempotency and risk gates prevent repeat
    # submissions; outside readiness it records a safe skip instead.
    # Drop a tick that waited past the next one instead of queueing a backlog.
    "paper-trading-signal-job": {
        "task": "app.tasks.jobs.paper_trading_signal_job",
        "schedule": 60,
        "options": {"expires": 55},
    },
    "stock-paper-broker-reconciliation-job": {
        "task": "app.tasks.jobs.stock_paper_broker_reconciliation_job",
        "schedule": 60 * 5,
        # A tick that waited past the next one is dropped, not run late.
        "options": {"expires": 4 * 60},
    },
    "deployment-monitor-job": {"task": "app.tasks.jobs.deployment_monitor_job", "schedule": 60 * 15},
    "short-pilot-watch-job": {"task": "app.tasks.jobs.short_pilot_watch_job", "schedule": 60 * 5},
    "stock-monitoring-job": {
        "task": "app.tasks.jobs.stock_monitoring_job",
        "schedule": 60 * 5,
        # Keep monitoring isolated from risk traffic and discard an overdue
        # snapshot rather than allowing stale evidence to queue indefinitely.
        "options": {"queue": MONITORING_QUEUE, "expires": 240},
    },
    "live-broker-reconciliation-job": {
        "task": "app.tasks.jobs.live_broker_reconciliation_job",
        "schedule": 60,
        "options": {"expires": 55},
    },
    "stock-training-recovery-job": {"task": "app.tasks.jobs.recover_stock_training_jobs_job", "schedule": 60 * 5},
    "scalp-research-queue-recovery": {
        "task": "app.tasks.jobs.expire_stale_scalp_research_runs_job",
        "schedule": 60 * 5,
        "options": {"expires": 240},
    },
    "scalp-research-batch": {
        "task": "app.tasks.jobs.scheduled_scalp_research_job",
        "schedule": 60 * 15,
        "options": {"expires": 10 * 60},
    },
    "scheduled-stock-challenger-retraining": {"task": "app.tasks.jobs.scheduled_stock_challenger_retraining_job", "schedule": crontab(minute=15, hour="11,13", day_of_week="mon-fri")},
    "scheduled-stock-paper-trial-handoff": {"task": "app.tasks.jobs.scheduled_stock_paper_trial_handoff_job", "schedule": 60 * 5},
    "scheduled-stock-paper-promotion": {"task": "app.tasks.jobs.scheduled_stock_paper_promotion_job", "schedule": 60 * 15},
    # Paper-only demotion of trial strategies with statistically confident
    # rolling edge decay. It can only pause; reactivation needs a new cycle.
    "strategy-edge-decay": {"task": "app.tasks.jobs.strategy_edge_decay_job", "schedule": 60 * 15},
    # Unattended paper operation: explained technical halts auto-resume once
    # every human-resume gate passes; suspended strategies get a governed
    # re-admission cycle after quarantine; alerts leave the app.
    "explained-halt-auto-resume": {
        "task": "app.tasks.jobs.explained_halt_auto_resume_job",
        "schedule": 60 * 5,
        "options": {"expires": 4 * 60},
    },
    "strategy-readmission": {"task": "app.tasks.jobs.strategy_readmission_job", "schedule": 60 * 15},
    # Drift-triggered retraining: a persistent model.* monitoring breach starts
    # one governed challenger cycle (trigger "drift") instead of waiting for the
    # calendar retrain (weekdays 11:15 and 13:15); one at a time, cooldown, back-off, daily cap.
    "drift-retrain": {
        "task": "app.tasks.jobs.drift_retrain_job",
        "schedule": 60 * 15,
        "options": {"expires": 10 * 60},
    },
    # Paper loss feedback loop: attribute closed trades and review per-strategy
    # meta-label modes after the close (before the 19:00 loss-driven
    # experiments); governed parameter sets advance with their cycles.
    "loss-feedback": {
        "task": "app.tasks.jobs.loss_feedback_job",
        "schedule": crontab(minute=45, hour=16, day_of_week="mon-fri"),
        "options": {"expires": 2 * 60 * 60},
    },
    # Attribute and diagnose closed trades during the session too, so a
    # skipped nightly run does not leave a day of losses unexplained.
    "trade-attribution": {
        "task": "app.tasks.jobs.trade_attribution_job",
        "schedule": crontab(minute="5,35", hour="9-16", day_of_week="mon-fri"),
        "options": {"expires": 25 * 60},
    },
    # Stocks in the news outside the fixed universe: screened, admitted for a
    # few days, traded learning-sized. From 8:10 so the pre-open news lands
    # before the first cycle and the intraday feed starts on the new names.
    "news-discovery": {
        "task": "app.tasks.jobs.news_discovery_job",
        "schedule": crontab(minute="10,40", hour="8-15", day_of_week="mon-fri"),
        "options": {"expires": 25 * 60},
    },
    # Exploration lane (exploration_universe.py): screen the liquid S&P 500
    # members and admit the day's BUY candidates before the open, so the
    # intraday feed starts on them; a skip when the setting is "core".
    "exploration-universe": {
        "task": "app.tasks.jobs.exploration_universe_job",
        "schedule": crontab(minute=20, hour=7, day_of_week="mon-fri"),
        "options": {"expires": 2 * 60 * 60},
    },
    # The meta-label filter retrains itself when due (missing, a week old, or
    # enough new closed paper trades); the job itself skips the session.
    "meta-label-retrain": {
        "task": "app.tasks.jobs.meta_label_retrain_job",
        "schedule": crontab(minute=15, hour=20),
        "options": {"expires": 6 * 60 * 60},
    },
    # Strategy discovery: test the rule library on fresh history every Sunday
    # and admit/retire exploration-only paper candidates.
    "strategy-discovery": {
        "task": "app.tasks.jobs.strategy_discovery_job",
        "schedule": crontab(minute=0, hour=10, day_of_week="sun"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Experiment engine: Sunday after discovery, replay the gate experiments the
    # repeating loss lessons call for and adopt what passes the fixed rule.
    "experiment-engine": {
        "task": "app.tasks.jobs.experiment_engine_job",
        "schedule": crontab(minute=0, hour=12, day_of_week="sun"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Weekdays after the close: queue weekly research runs (discovery, the
    # experiment engine) that deferred themselves or were missed in-session.
    "missed-job-catchup": {
        "task": "app.tasks.jobs.missed_job_catchup_job",
        "schedule": crontab(minute=20, hour=16, day_of_week="mon-fri"),
        "options": {"expires": 60 * 60},
    },
    # Each weekday after the close: verdicts on adopted experiments from their
    # forward paper trades (revert what is not helping).
    "experiment-verdict": {
        "task": "app.tasks.jobs.experiment_verdict_job",
        "schedule": crontab(minute=10, hour=17, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    # Each weekday after the close, once the session's trades are attributed
    # (trade-attribution's last run is 16:35): score the BUYs every gate
    # withheld, so a gate is judged on the trades it stopped, not only on the
    # ones it let through.
    "gate-cost": {
        "task": "app.tasks.jobs.gate_cost_job",
        "schedule": crontab(minute=20, hour=17, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    # Each weekday after the daily bar import (17:15): score the hypothetical
    # trades every candidate gate value would have taken from the session's
    # BUY decisions, so each value earns a forward record (setup_shadow.py).
    # The next day's experiment verdict (17:10) reads these scores.
    "setup-shadow": {
        "task": "app.tasks.jobs.setup_shadow_job",
        "schedule": crontab(minute=25, hour=17, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    # Each weekday well after the close, on the research worker: import the
    # day's bars for the wider research list, freeze the session's picks and
    # score the holding periods that ended (research_shadow_book.py).  It
    # places no order and feeds no strategy.
    "research-shadow-book": {
        "task": "app.tasks.jobs.research_shadow_book_job",
        "schedule": crontab(minute=20, hour=18, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    # Weekdays 19:10 ET, after the shadow book: the overnight research cycle
    # reads what the day added and writes the morning briefing
    # (research_lab.py).  One row a session; no order, no strategy change.
    "research-lab": {
        "task": "app.tasks.jobs.research_lab_job",
        "schedule": crontab(minute=10, hour=19, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    # The same job later that evening and before the next open.  It does
    # nothing when the session's cycle read every step; a cycle with a failed
    # step or stopped by a limit is tried again, three tries a session at most.
    "research-lab-evening-retry": {
        "task": "app.tasks.jobs.research_lab_job",
        "schedule": crontab(minute=10, hour=21, day_of_week="mon-fri"),
        "options": {"expires": 2 * 60 * 60},
    },
    "research-lab-morning-retry": {
        "task": "app.tasks.jobs.research_lab_job",
        "schedule": crontab(minute=10, hour=5, day_of_week="tue-sat"),
        "options": {"expires": 2 * 60 * 60},
    },
    # Sunday before the experiment engine (noon): contrast the entry features
    # of each strategy's losses with its wins and record the scope candidates
    # the engine's scope template replays (signal_autopsy.py).
    "signal-autopsy": {
        "task": "app.tasks.jobs.signal_autopsy_job",
        "schedule": crontab(minute=30, hour=11, day_of_week="sun"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Saturday, before the weekly report and the Sunday experiment run: fit the
    # replay cost model to the week's paper fills so experiments and gate-cost
    # replays price execution at what the bot actually pays.
    "paper-cost-calibration": {
        "task": "app.tasks.jobs.paper_cost_calibration_job",
        "schedule": crontab(minute=30, hour=13, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Weekdays after the close, once the free plan's 15-minute SIP delay has
    # passed: benchmark the session's fills against delayed consolidated bars
    # (the calibration prices entries against them) and log where IEX and SIP
    # disagreed on a stop or target touch.
    "feed-hygiene": {
        "task": "app.tasks.jobs.feed_hygiene_job",
        "schedule": crontab(minute=40, hour=16, day_of_week="mon-fri"),
        "options": {"expires": 3 * 60 * 60},
    },
    # Slow book: the tranche whose week it is rebalances mid-morning, clear of
    # the opening and closing auctions (10:30 ET); the later runs that day send
    # what is still missing once sale proceeds have reconciled.  Every weekday
    # runs so a holiday on the tranche weekday moves to the next session.  The
    # runs repeat hourly to 14:30 because a thin IEX tape can leave a book
    # symbol without a fresh bar for an hour or more: on 2026-11-10 SGOV had
    # none at 10:30 and the tranche only went out at the 13:00 top-up.  A
    # tranche is planned once per day and later runs only send what is missing.
    "target-weight-rebalance": {
        "task": "app.tasks.jobs.target_weight_rebalance_job",
        "schedule": crontab(minute="30", hour="10-14", day_of_week="mon-fri"),
        "options": {"expires": 25 * 60},
    },
    "target-weight-rebalance-topup": {
        "task": "app.tasks.jobs.target_weight_rebalance_job",
        "schedule": crontab(minute="0", hour="13", day_of_week="mon-fri"),
        "options": {"expires": 25 * 60},
    },
    # After the close and each daily bar import (08:15 / 17:15; the importer
    # withholds a bar until the next UTC day, so a session's P&L is booked by
    # the next morning's run): fill benchmarks against delayed SIP, modeled
    # distributions, sleeve daily P&L (the harm guardrail's input), post-tranche
    # checks and the monthly pass-rule verdicts.  Every step is idempotent.
    "target-weight-daily": {
        "task": "app.tasks.jobs.target_weight_daily_job",
        "schedule": crontab(minute=45, hour="8,17", day_of_week="mon-fri"),
        "options": {"expires": 3 * 60 * 60},
    },
    # Defensive shadow (no orders): after the 08:45 book run, so the session's
    # passive-arm return is read from the book's sleeve_daily_pnl row.
    "defensive-sleeve-daily": {
        "task": "app.tasks.jobs.defensive_sleeve_daily_job",
        "schedule": crontab(minute=5, hour=9, day_of_week="mon-fri"),
        "options": {"expires": 3 * 60 * 60},
    },
    # Weekly paper performance report, Saturday morning after the week closes.
    "weekly-performance-report": {
        "task": "app.tasks.jobs.weekly_performance_report_job",
        "schedule": crontab(minute=7, hour=14, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Saturday after the weekly report, before the Sunday experiment run: expected
    # vs realised per adopted change, the engine's hit rate, and the calibration
    # factor the engine multiplies into each candidate's expected gain
    # (engine_audit.py). Audit rows only.
    "engine-audit": {
        "task": "app.tasks.jobs.engine_audit_job",
        "schedule": crontab(minute=30, hour=14, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # The yardstick (yardstick.py): Saturday after the cost calibration (13:30)
    # and before the engine audit and the Sunday runs, store the realised-cost
    # table read straight from the fills, the measured round trips the
    # short-hold veto uses, and the trials per family.
    "yardstick": {
        "task": "app.tasks.jobs.yardstick_job",
        "schedule": crontab(minute=50, hour=13, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # The frozen forward experiments (forward_experiments.py): Saturday after
    # the yardstick, append a review record when the schedule calls for one
    # (quarterly from the first paper trade, never before 2027-02-10, and at
    # each candidate's checkpoint and verdict sample).
    "forward-experiments-review": {
        "task": "app.tasks.jobs.forward_experiments_review_job",
        "schedule": crontab(minute=10, hour=14, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Cost probes (cost_probes.py): every 5 minutes in session; each tick
    # records a finished round trip, closes a due probe or opens the week's
    # next one (default 3 a week, one share, 10:30-14:00 ET entries).
    "cost-probes": {
        "task": "app.tasks.jobs.cost_probe_job",
        "schedule": crontab(minute="*/5", hour="10-15", day_of_week="mon-fri"),
        "options": {"expires": 4 * 60},
    },
    # Dividends: weekly, are DIV entries booked in the paper activities feed?
    "dividend-check": {
        "task": "app.tasks.jobs.dividend_check_job",
        "schedule": crontab(minute=40, hour=13, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Event logs (event_logs.py): weekdays before the open, refresh up to 120
    # S&P 500 earnings calendars (the shadow's fallback for symbols the cycle
    # did not fetch) and log the reports whose t-2..t+1 window closed; Saturday,
    # log the week's pre-ex-dividend windows from one batched download.
    "event-log-daily": {
        "task": "app.tasks.jobs.event_log_daily_job",
        "schedule": crontab(minute=10, hour=6, day_of_week="mon-fri"),
        "options": {"expires": 3 * 60 * 60},
    },
    "event-log-weekly": {
        "task": "app.tasks.jobs.event_log_weekly_job",
        "schedule": crontab(minute=10, hour=12, day_of_week="sat"),
        "options": {"expires": 12 * 60 * 60},
    },
    # Monthly sleeves: their harm guardrail on daily active P&L against the
    # passive arm, each weekday after the close (no sleeve or no P&L = no-op).
    "sleeve-guardrail": {
        "task": "app.tasks.jobs.sleeve_guardrail_job",
        "schedule": crontab(minute=15, hour=17, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    "parameter-application": {"task": "app.tasks.jobs.parameter_application_job", "schedule": 60 * 15},
    # Self-healing: every 15 minutes from before the open through the evening
    # learning jobs, on the fast lane so a long learning job cannot hold back
    # the fixes for the stalls it causes (missing meta-label model, stale
    # intraday symbols, expired learning leases). Paper only; never touches
    # orders, exits, the kill switch or the resume logic.
    # Closes scanner refresh jobs and scalp runs orphaned by a restart. Kept
    # separate from scalp-research-queue-recovery, which hosts exclude.
    # A session in which something wanted to trade, was held back by a system
    # gate, and sent no order (2026-11-09 went unnoticed all day).
    "held-back-session-alarm": {
        "task": "app.tasks.jobs.held_back_session_alarm_job",
        "schedule": crontab(minute="0,30", hour="10-15", day_of_week="mon-fri"),
        "options": {"expires": 20 * 60},
    },
    "stale-job-reaper": {
        "task": "app.tasks.jobs.reap_stale_jobs_job",
        "schedule": crontab(minute="*/15"),
        "options": {"expires": 10 * 60},
    },
    # Deletes old repeated HOLD signals, at most ten minutes a night.
    "signal-retention": {
        "task": "app.tasks.jobs.signal_retention_job",
        "schedule": crontab(minute=40, hour=3),
        "options": {"expires": 3 * 60 * 60},
    },
    "self-healing": {
        "task": "app.tasks.jobs.self_healing_job",
        "schedule": crontab(minute="*/15", hour="7-20", day_of_week="mon-fri"),
        "options": {"expires": 10 * 60},
    },
    "alert-delivery": {
        "task": "app.tasks.jobs.alert_delivery_job",
        "schedule": 60,
        "options": {"expires": 55},
    },
    "alert-daily-digest": {
        "task": "app.tasks.jobs.alert_daily_digest_job",
        "schedule": crontab(minute=0, hour=17),
        "options": {"expires": 6 * 60 * 60},
    },
    "live-mandate": {
        "task": "app.tasks.jobs.live_mandate_job",
        "schedule": 300,
        "options": {"expires": 240},
    },
    "paper-graduation-auto-review": {
        "task": "app.tasks.jobs.paper_graduation_auto_review_job",
        "schedule": 1800,
        "options": {"expires": 1500},
    },
    "paper-mandate-expiry-warning": {
        "task": "app.tasks.jobs.paper_mandate_expiry_warning_job",
        "schedule": crontab(minute=5, hour="*/6"),
    },
    "database-size-warning": {
        "task": "app.tasks.jobs.database_size_warning_job",
        "schedule": crontab(minute=35, hour="*/6"),
    },
    "stock-forward-trial-reconcile": {
        "task": "app.tasks.jobs.stock_forward_trial_reconcile_job",
        "schedule": 60,
        "options": {"expires": 55},
    },
    # Read-only daily scorecard snapshot after the close (weekdays, New York
    # wall clock) so the owner and the learning loop see each day's trades.
    "paper-trade-scorecard-snapshot": {
        "task": "app.tasks.jobs.paper_trade_scorecard_snapshot_job",
        "schedule": crontab(minute=20, hour=16, day_of_week="mon-fri"),
        "options": {"expires": 6 * 60 * 60},
    },
    # Warning-only operations health alerts every five minutes through the
    # regular session (the job checks the exact NYSE session itself and the
    # post-close runs resolve session-only alerts).
    # Self-sufficient re-arm: retries every two minutes until a system pause
    # passes every recovery gate (paper only, bounded per day).
    "paper-auto-revalidation": {
        "task": "app.tasks.jobs.paper_auto_revalidation_job",
        "schedule": 120,
        "options": {"queue": "risk", "expires": 110},
    },
    "operations-health-alerts": {
        "task": "app.tasks.jobs.operations_health_alert_job",
        "schedule": crontab(minute="*/5", hour="9-16", day_of_week="mon-fri"),
        "options": {"queue": "risk", "expires": 4 * 60},
    },
    "stock-forward-trial-observe": {
        "task": "app.tasks.jobs.stock_forward_trial_observe_job",
        "schedule": 60,
        "options": {"expires": 55},
    },
}

celery_app.conf.beat_schedule = configured_schedule(
    celery_app.conf.beat_schedule, observation_only=settings.research_observation_only,
)
# Production uses a separately supervised monitor loop so a beat restart cannot
# leave the recovery heartbeat stale. Keep the Celery schedule for local stacks
# and deployments that do not opt into the direct loop.
if os.environ.get("PAPER_DIRECT_MONITOR_LOOP", "false").strip().lower() == "true":
    celery_app.conf.beat_schedule.pop("stock-monitoring-job", None)


def excluded_schedule(schedule: dict, excluded: str) -> dict:
    """Drop comma-separated beat entry names so small hosts can shed research load."""
    names = {name.strip() for name in excluded.split(",") if name.strip()}
    return {name: entry for name, entry in schedule.items() if name not in names}


celery_app.conf.beat_schedule = excluded_schedule(
    celery_app.conf.beat_schedule, os.environ.get("PAPER_BEAT_EXCLUDE", ""),
)
# The task definitions live in `app.tasks.jobs`, rather than the conventional
# `app.tasks.tasks` module. Explicitly name that related module so standalone
# Celery workers register the same tasks as the API process.
celery_app.autodiscover_tasks(["app.tasks"], related_name="jobs")

# The research worker's memory cap and its record of lost jobs (signal hooks).
from app.tasks import research_worker  # noqa: E402,F401
