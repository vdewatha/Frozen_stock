from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import threading
import time
from typing import Optional
from zoneinfo import ZoneInfo

import redis
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import Asset, ModelPrediction, Notification, RiskRule, Strategy
from app.core.config import settings
from app.core.memory import resident_mb
from app.services.broker import stock_paper_broker_status
from app.services.intraday_data import (
    feed_status,
    feed_statuses,
    MARKET_DATA_PROVIDER,
    MARKET_DATA_FEED_CLASS,
    session_bounds,
)
from app.services.portfolio_risk import portfolio_risk_snapshot
from app.services.trading_universe import (
    classify_feed_outage,
    execution_symbols as configured_execution_symbols,
    intraday_symbols,
    never_ingested_symbols,
)
from app.tasks.celery_app import celery_app
from app.services.trusted_data import daily_history_checks, validate_intraday_readiness, UntrustedMarketData, TRUSTED_SOURCES

NEW_YORK = ZoneInfo("America/New_York")

# The snapshot the API process last built, shared through Redis so the
# deployment monitor does not build a second one.  On 2026-11-11 the snapshot
# was built in two places (the API every five minutes, the worker's
# deployment monitor every fifteen), each build took about 100 seconds and
# grew its process by 0.4 to 1.4 GiB, and the monitor's build was running at
# all three out-of-memory freezes that day.
SHARED_SNAPSHOT_KEY = "readiness:snapshot:v1"
SHARED_SNAPSHOT_TTL_SECONDS = 900
# The API rebuilds every 300 s and a build takes about 100 s, so a healthy
# API always has a snapshot younger than this.
SHARED_SNAPSHOT_MAX_AGE_SECONDS = 480

SCHEDULER_PROBE_ATTEMPTS = 2
SCHEDULER_PROBE_TIMEOUT_SECONDS = 0.75
SCHEDULER_PROBE_RETRY_TIMEOUT_SECONDS = 3.0
SCHEDULER_PROBE_RETRY_DELAY_SECONDS = 0.1
# Celery hands the replies over only when its own timeout has passed. Waiting
# exactly that long gave up just before they arrived, every time: the ping never
# succeeded, each check lost 3.9 s, and only the heartbeat keys named a worker.
SCHEDULER_PROBE_REPLY_MARGIN_SECONDS = 0.5
_worker_probe_lock = threading.Lock()


def _bounded_worker_ping(timeout_seconds: float = SCHEDULER_PROBE_TIMEOUT_SECONDS) -> tuple[dict, str | None]:
    """Probe Celery without allowing an unresponsive broker to pin the API."""
    if not _worker_probe_lock.acquire(blocking=False):
        return {}, "probe_in_progress"

    result: dict = {}
    error: str | None = None

    def probe() -> None:
        nonlocal result, error
        try:
            result = celery_app.control.inspect(timeout=timeout_seconds).ping() or {}
        except Exception as exc:  # broker failures are readiness evidence
            error = exc.__class__.__name__
        finally:
            _worker_probe_lock.release()

    thread = threading.Thread(target=probe, name="readiness-worker-probe", daemon=True)
    thread.start()
    thread.join(timeout_seconds + SCHEDULER_PROBE_REPLY_MARGIN_SECONDS)
    if thread.is_alive():
        return {}, "timeout"
    return result, error


def _check(name: str, status: str, message: str, details: Optional[dict] = None) -> dict:
    return {"name": name, "status": status, "message": message, "details": details or {}}


class _TimedChecks(list):
    """The checks list; each append records how long that check took and how much the process grew.

    The build is one long function, so the time and memory between two
    appended checks is that check's cost.  The snapshot carries it as
    ``timing`` and the refresh log line names the slowest and largest.
    """

    def __init__(self) -> None:
        super().__init__()
        self.timing: dict[str, dict] = {}
        self._at = time.monotonic()
        self._rss = resident_mb()

    def mark(self, name: str) -> None:
        now, rss = time.monotonic(), resident_mb()
        self.timing[name] = {
            "seconds": round(now - self._at, 2),
            "rss_delta_mb": None if rss is None or self._rss is None else round(rss - self._rss, 1),
        }
        self._at, self._rss = now, rss

    def append(self, check: dict) -> None:
        super().append(check)
        self.mark(str(check.get("name")))


def timing_summary(snapshot: dict) -> str:
    """The slowest check and the one that grew the process most, for the refresh log line."""
    timing = snapshot.get("timing") or {}
    if not timing:
        return ""
    slowest = max(timing, key=lambda name: timing[name].get("seconds") or 0.0)
    parts = [f"slowest {slowest} {timing[slowest].get('seconds')}s"]
    grown = {name: row["rss_delta_mb"] for name, row in timing.items() if row.get("rss_delta_mb") is not None}
    if grown:
        largest = max(grown, key=grown.get)
        parts.append(f"largest growth {largest} {grown[largest]:+.0f}MiB")
    return "; " + ", ".join(parts)


def publish_shared_snapshot(snapshot: dict) -> bool:
    """Store the snapshot for the other processes; never raises (False when Redis is unavailable)."""
    from fastapi.encoders import jsonable_encoder

    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=5)
        try:
            client.set(SHARED_SNAPSHOT_KEY, json.dumps(jsonable_encoder(snapshot)), ex=SHARED_SNAPSHOT_TTL_SECONDS)
        finally:
            client.close()
        return True
    except Exception:
        return False


def shared_snapshot(*, max_age_seconds: float = SHARED_SNAPSHOT_MAX_AGE_SECONDS,
                    now: Optional[datetime] = None) -> Optional[dict]:
    """The API's last snapshot when it is young enough, else None; never raises."""
    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=5)
        try:
            raw = client.get(SHARED_SNAPSHOT_KEY)
        finally:
            client.close()
        if not raw:
            return None
        snapshot = json.loads(raw)
        generated_at = datetime.fromisoformat(str(snapshot["generated_at"]))
        age = ((now or datetime.utcnow()) - generated_at).total_seconds()
        if not isinstance(snapshot.get("checks"), list) or not 0 <= age <= max_age_seconds:
            return None
        snapshot["generated_at"] = generated_at
        snapshot["shared_age_seconds"] = round(age, 1)
        return snapshot
    except Exception:
        return None


def monitor_readiness(db: Session, *, now: Optional[datetime] = None) -> tuple[dict, str]:
    """The snapshot the deployment monitor judges, and where it came from (``shared`` or ``computed``).

    The API's shared snapshot is used whenever it is young enough, blocked or
    not; the worker builds its own only when there is none (API or Redis down).

    Until 2026-11-12 a snapshot blocked during the session was rebuilt here,
    on the theory that a monitor block holds orders.  It does not: monitor
    alerts are excluded from the trading block
    (notifications.trading_blocking_critical_filter), and paper orders are
    gated by the API's own readiness.  That rebuild ran at 09:31 and 09:46 ET
    on 2026-11-12, grew paper-fast from 0.26 to 1.5 GiB, and the memory was
    never handed back (trimming after the task did not release it).  With
    1.2 GiB gone for the day, ordinary spikes in paper-core crossed the
    guard's emergency floor nine times.
    """
    shared = shared_snapshot(now=now)
    if shared is not None:
        return shared, "shared"
    return readiness_snapshot(db), "computed"


def _status_from_count(failing: int, warning: int = 0) -> str:
    if failing:
        return "blocked"
    if warning:
        return "warning"
    return "ready"


def _scheduler_health() -> dict:
    """Configuration is informational; health requires worker and beat evidence."""
    job_names = sorted(celery_app.conf.beat_schedule.keys())
    worker_names: list[str] = []
    worker_error = None
    # A single inspect ping can time out while a worker is busy or reconnecting.
    # Retry the bounded probe before declaring the paper path unhealthy; a
    # sustained failure still remains fail-closed.
    for attempt in range(SCHEDULER_PROBE_ATTEMPTS):
        try:
            # Readiness is called by deployment monitors and UI polling. Keep
            # a broker outage from pinning the API request for several seconds;
            # an incomplete probe remains fail-closed through `healthy=False`.
            probe_timeout = (
                SCHEDULER_PROBE_TIMEOUT_SECONDS
                if attempt == 0
                else SCHEDULER_PROBE_RETRY_TIMEOUT_SECONDS
            )
            workers, probe_error = _bounded_worker_ping(probe_timeout)
            if probe_error:
                raise RuntimeError(probe_error)
            worker_names = sorted(workers)
            worker_error = None
            if worker_names:
                break
            worker_error = "empty_worker_ping"
        except Exception as exc:
            worker_names = []
            worker_error = exc.__class__.__name__
        if attempt + 1 < SCHEDULER_PROBE_ATTEMPTS:
            time.sleep(SCHEDULER_PROBE_RETRY_DELAY_SECONDS)

    # A compact hosted worker can be busy enough that Celery's remote-control
    # reply is delayed even though the worker is alive. Accept only a live,
    # expiring heartbeat emitted by the worker process, and only for the
    # explicitly bounded compact topology. Static environment configuration is
    # never treated as worker evidence.
    worker_heartbeat_evidence: list[str] = []
    try:
        client = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=SCHEDULER_PROBE_TIMEOUT_SECONDS,
            socket_timeout=SCHEDULER_PROBE_TIMEOUT_SECONDS,
        )
        try:
            for key in client.scan_iter(match="celery:worker:heartbeat:*"):
                key_text = key.decode() if isinstance(key, bytes) else key
                raw = client.get(key)
                if isinstance(raw, bytes):
                    raw = raw.decode()
                try:
                    payload = json.loads(raw or "{}")
                except (TypeError, ValueError):
                    continue
                if payload.get("queue_mode") == "compact":
                    worker_heartbeat_evidence.append(key_text)
        finally:
            client.close()
    except Exception:
        worker_heartbeat_evidence = []
    if not worker_names and worker_heartbeat_evidence:
        worker_names = sorted(f"heartbeat:{key.rsplit(':', 1)[-1]}" for key in worker_heartbeat_evidence)
        worker_error = None

    evidence: list[str] = []
    beat_error = None
    for attempt in range(SCHEDULER_PROBE_ATTEMPTS):
        try:
            client = redis.Redis.from_url(
                settings.redis_url,
                socket_connect_timeout=SCHEDULER_PROBE_TIMEOUT_SECONDS,
                socket_timeout=SCHEDULER_PROBE_TIMEOUT_SECONDS,
            )
            try:
                found: list[str] = []
                for pattern in ("celery:beat:heartbeat*", "celery:beat:lease*", "celerybeat-heartbeat*"):
                    found.extend(
                        key.decode() if isinstance(key, bytes) else key
                        for key in client.scan_iter(match=pattern)
                    )
                evidence = sorted(set(found))
            finally:
                client.close()
            beat_error = None
            if evidence:
                break
            beat_error = "empty_beat_evidence"
        except Exception as exc:
            evidence = []
            beat_error = exc.__class__.__name__
        if attempt + 1 < SCHEDULER_PROBE_ATTEMPTS:
            time.sleep(SCHEDULER_PROBE_RETRY_DELAY_SECONDS)
    recent_job_failures = None
    return {
        "configured_jobs": job_names,
        "workers": worker_names,
        "worker_count": len(worker_names),
        "worker_error": worker_error,
        "worker_heartbeat_evidence": worker_heartbeat_evidence,
        "beat_evidence": evidence,
        "beat_count": len(evidence),
        "beat_error": beat_error,
        "configuration_only": True,
        "healthy": bool(worker_names) and len(evidence) == 1,
        "recent_unresolved_failures": recent_job_failures,
    }


def _intraday_warning(blocked: set[str], quiet: set[str]) -> str:
    """What a partial minute-feed fault stops: every order in ``blocked``; in ``quiet`` symbols, whose
    newest minute is current, only strategies that need every minute (``needs_every_minute``)."""
    parts = []
    if blocked:
        parts.append("Some symbols lack fresh intraday data; only those symbols are blocked: "
                     + ", ".join(sorted(blocked)) + ".")
    if quiet:
        parts.append("Some symbols miss earlier minutes but have a current price; while the market is open, that "
                     "holds back only research and strategies that need every minute: "
                     + ", ".join(sorted(quiet)) + ".")
    return " ".join(parts)


def _open_day_hours(since: datetime, now: datetime) -> float:
    """Hours from ``since`` to ``now`` (both UTC without a zone), leaving out days the market is closed.

    The weekend runs refresh Friday's predictions and keep the time they were first written, so by the plain
    clock the models looked too old every Monday.
    """
    hours = (now - since).total_seconds() / 3600
    if hours <= 48 or hours > 24 * 14:  # fresh anyway, or old by any clock
        return hours
    start, end = (value.replace(tzinfo=timezone.utc).astimezone(NEW_YORK) for value in (since, now))
    hours, day = 0.0, start.date()
    while day <= end.date():
        if session_bounds(day) is not None:
            midnight = datetime.combine(day, datetime.min.time(), NEW_YORK)
            next_midnight = datetime.combine(day + timedelta(days=1), datetime.min.time(), NEW_YORK)
            hours += (min(end, next_midnight).timestamp() - max(start, midnight).timestamp()) / 3600
        day += timedelta(days=1)
    return hours


def readiness_snapshot(db: Session) -> dict:
    checks = _TimedChecks()
    today = date.today()

    active_assets = db.query(Asset).filter(Asset.is_active.is_(True)).order_by(Asset.symbol).all()
    stale_assets: list[str] = []
    missing_assets: list[str] = []
    untrusted_assets: list[str] = []
    latest_prices: dict[str, str] = {}
    latest_sources: dict[str, str] = {}
    trusted_sources = TRUSTED_SOURCES
    invalid_histories: dict[str, str] = {}
    # One pass for the whole universe: asking per symbol cost three database
    # round trips each, 17 s of every build on the hosted database.
    daily = daily_history_checks(db, [asset.symbol for asset in active_assets])
    for asset in active_assets:
        check = daily[asset.symbol.strip().upper()]
        if check["error"]:
            invalid_histories[asset.symbol] = check["error"]
        latest_price_date = check["latest_date"]
        if latest_price_date is None:
            missing_assets.append(asset.symbol)
            continue
        latest_prices[asset.symbol] = str(latest_price_date)
        latest_sources[asset.symbol] = check["latest_source"]
        if (today - latest_price_date).days > 7:
            stale_assets.append(asset.symbol)
        if check["latest_source"] not in trusted_sources:
            untrusted_assets.append(asset.symbol)
    # Per-symbol gating: an invalid/stale/missing daily history blocks only
    # that symbol (trusted_history fails its signals); only a broad outage
    # (>threshold of the execution universe, or SPY/QQQ) blocks globally.
    execution_universe = configured_execution_symbols()
    active_symbol_set = {asset.symbol for asset in active_assets}
    daily_failed = (
        set(invalid_histories) | set(stale_assets) | set(missing_assets)
        | (set(execution_universe) - active_symbol_set)
    )
    # Symbols with no daily rows (or no Asset row) yet are onboarding: blocked
    # individually, excluded from the broad-outage share.
    daily_onboarding = set(missing_assets) | (set(execution_universe) - active_symbol_set)
    daily_outage = classify_feed_outage(
        daily_failed & set(execution_universe), execution_universe, onboarding=daily_onboarding,
    )
    research_daily_failed = sorted(daily_failed - set(execution_universe))
    if not active_assets or daily_outage["scope"] == "broad":
        market_data_status = "blocked"
    elif daily_failed or untrusted_assets:
        market_data_status = "warning"
    else:
        market_data_status = "ready"
    checks.append(
        _check(
            "Market data",
            market_data_status,
            "Active assets have recent trusted market data."
            if not missing_assets and not stale_assets and not untrusted_assets
            else "Market data is missing, stale, or not from a trusted provider for one or more active assets.",
            {
                "active_assets": len(active_assets),
                "invalid_histories": invalid_histories,
                "missing_assets": missing_assets,
                "stale_assets": stale_assets,
                "untrusted_assets": untrusted_assets,
                "latest_prices": latest_prices,
                "latest_sources": latest_sources,
                "trusted_sources": sorted(trusted_sources),
                "outage_scope": daily_outage["scope"],
                "blocked_symbols": daily_outage["blocked_symbols"],
                "outage_reason": daily_outage["reason"],
                "research_only_failures": research_daily_failed,
            },
        )
    )
    intraday_failures = {}
    intraday_historical_warnings = {}
    intraday_status = {}
    active_symbols = {asset.symbol for asset in active_assets}
    execution_symbols = set(execution_universe)
    missing_execution_symbols = sorted(execution_symbols - active_symbols)
    for symbol in missing_execution_symbols:
        intraday_failures[symbol] = "Configured paper execution symbol is not an active asset"
    # Research-only symbols need the same completeness checks as execution
    # symbols. They cannot place orders, but unresolved bars still corrupt
    # forward evaluation and should be visible through the repair workflow.
    intraday_universe = intraday_symbols()
    intraday_assets = [
        asset for asset in active_assets
        if asset.symbol in intraday_universe
    ]
    research_only_symbols = sorted(active_symbols - execution_symbols)
    unsupported_intraday_assets = [
        asset.symbol for asset in active_assets if asset.symbol not in intraday_universe
    ]
    # Read every symbol's feed inputs together (three queries, not three a
    # symbol); a symbol the batch leaves out is asked for individually.
    feed_now = datetime.now(timezone.utc)
    read_statuses = feed_statuses(db, [asset.symbol for asset in intraday_assets], now=feed_now)
    for asset in intraday_assets:
        read = read_statuses.get(asset.symbol)
        try:
            intraday_status[asset.symbol] = validate_intraday_readiness(db, asset.symbol, now=feed_now, status=read)
            status = intraday_status[asset.symbol]
            if status.get("status") == "incomplete":
                intraday_historical_warnings[asset.symbol] = (
                    status.get("unavailable_reason")
                    or "Historical regular-session intervals remain unresolved"
                )
        except UntrustedMarketData as exc:
            intraday_failures[asset.symbol] = str(exc)
            if read is not None:
                intraday_status[asset.symbol] = read
                continue
            try:
                intraday_status[asset.symbol] = feed_status(db, asset.symbol)
            except ValueError as status_exc:
                intraday_status[asset.symbol] = {
                    "status": "unavailable",
                    "unavailable_reason": str(status_exc),
                }
    # A stale/incomplete symbol blocks only orders in that symbol
    # (reserve_stock_paper_order checks feed_status per symbol). Only a broad
    # outage blocks the check; research-only failures are warnings.
    intraday_failed = set(intraday_failures) & execution_symbols
    # Quiet symbols: the only fault is unconfirmed bar-less minutes in the
    # judged session, with a current authenticated newest bar (the test
    # stock_monitoring already uses to call a gap historical).
    intraday_gap_only = {
        symbol for symbol in intraday_failures
        if (status := intraday_status.get(symbol) or {}).get("status") == "incomplete"
        and (status.get("execution_status") or status.get("status")) in {"ready", "market_closed"}
        and status.get("entitlement_state") == "verified"
        and status.get("exchange_timestamp") is not None
    }
    intraday_quiet = intraday_gap_only & execution_symbols
    intraday_outage = classify_feed_outage(
        intraday_failed,
        execution_universe,
        quiet=intraday_quiet,
        onboarding=(
            set(missing_execution_symbols)
            | never_ingested_symbols(db, intraday_failed - set(missing_execution_symbols), MARKET_DATA_PROVIDER)
        ),
    )
    if intraday_outage["scope"] == "broad":
        intraday_check_status = "blocked"
    elif intraday_failures or intraday_historical_warnings:
        intraday_check_status = "warning"
    else:
        intraday_check_status = "ready"
    representative = next(iter(intraday_status.values()), {})
    checks.append(_check(
        "Intraday feed",
        intraday_check_status,
         (
             "Completed authenticated intraday bars are fresh."
             if intraday_check_status == "ready"
             else _intraday_warning(set(intraday_failures) - intraday_gap_only, intraday_gap_only)
             if intraday_check_status == "warning" and intraday_failures
             else "Current authenticated execution bars are usable. Some symbols miss earlier minutes; while the market is open, that holds back only research and strategies that need every minute."
             if intraday_check_status == "warning"
             else "Fresh complete intraday data is required for paper decisions."
         ),
        {
            "data_mode": "real-time",
             "provider": MARKET_DATA_PROVIDER,
             "feed_class": MARKET_DATA_FEED_CLASS,
            "cadence": "1m",
            "exchange_timestamp": representative.get("exchange_timestamp"),
            "ingestion_time": representative.get("ingestion_timestamp"),
            "latency_seconds": representative.get("latency_seconds"),
            "missing_intervals": representative.get("missing_intervals", []),
             "deferred_window": representative.get("deferred_window"),
             "oldest_unresolved_interval": representative.get("oldest_unresolved_interval"),
             "deferred_windows": {
                 symbol: status.get("deferred_window")
                 for symbol, status in intraday_status.items()
                 if status.get("deferred_window")
             },
             "oldest_unresolved_intervals": {
                 symbol: status.get("oldest_unresolved_interval")
                 for symbol, status in intraday_status.items()
                 if status.get("oldest_unresolved_interval")
             },
            "unavailable_reason": representative.get("unavailable_reason"),
            "failures": intraday_failures,
            "outage_scope": intraday_outage["scope"],
            "blocked_symbols": sorted(intraday_failures),
            "onboarding_symbols": intraday_outage["onboarding_symbols"],
            "quiet_symbols": intraday_outage["quiet_symbols"],
            "outage_reason": intraday_outage["reason"],
            "broad_outage_fraction": intraday_outage["broad_outage_fraction"],
            "historical_warnings": intraday_historical_warnings,
            "symbols": intraday_status,
            "execution_symbols": sorted(execution_symbols),
            "research_only_symbols": research_only_symbols,
            "missing_execution_symbols": missing_execution_symbols,
            "unsupported_active_assets": unsupported_intraday_assets,
        },
    ))

    latest_model = db.query(func.max(ModelPrediction.created_at)).filter(
        ModelPrediction.source.in_(list(TRUSTED_SOURCES) + [f"database:{source}" for source in TRUSTED_SOURCES])
    ).scalar()
    model_age_hours = _open_day_hours(latest_model, datetime.utcnow()) if latest_model else None
    checks.append(
        _check(
            "Model freshness",
            "ready" if model_age_hours is not None and model_age_hours <= 48 else "warning",
            "Stored model predictions are fresh." if model_age_hours is not None and model_age_hours <= 48 else "No recent stored model predictions.",
            {"latest_model_run": latest_model.isoformat() if latest_model else None, "age_hours": round(model_age_hours, 2) if model_age_hours is not None else None},
        )
    )

    broker = stock_paper_broker_status(db)
    checks.append(
        _check(
            "Broker safety",
            "ready" if broker["paper_trading_enabled"] and broker["live_trading_blocked"] else "blocked",
            broker["message"],
            {key: value for key, value in broker.items() if key != "accounting"},
        )
    )
    accounting = broker["accounting"]
    paper_execution = broker.get("paper_execution") or {}
    accounting_status = "ready" if accounting["ready"] else (
        "warning" if paper_execution.get("ready") else "blocked"
    )
    checks.append(
        _check(
            "Complete accounting",
            accounting_status,
            accounting["reason"] if accounting["ready"] else (
                "Broker reconciliation is exact; all-in costs remain research-only under the explicit Alpaca paper policy."
                if paper_execution.get("ready") else accounting["reason"]
            ),
            accounting,
        )
    )
    checks.append(
        _check(
            "Paper execution policy",
            "ready" if paper_execution.get("ready") else "blocked",
            (
                "Paper orders may use the explicit Alpaca paper commission policy; "
                "all-in costs remain research-only."
                if paper_execution.get("ready") else
                "Paper execution policy is not yet fully qualified."
            ),
            paper_execution,
        )
    )

    from app.services.stock_recovery import recovery_status

    recovery = recovery_status(db)
    recovery_ready = recovery["status"] in {"resumable", "not_required"}
    checks.append(
        _check(
            "Recovery state",
            "ready" if recovery_ready else "blocked",
            "Recovery revalidation is current and paper execution may proceed."
            if recovery_ready else
            "Recovery revalidation is required before paper execution may proceed.",
            {
                "status": recovery["status"],
                "last_revalidation_at": recovery.get("last_revalidation_at"),
                "last_monitoring_preflight": recovery.get("last_monitoring_preflight"),
            },
        )
    )

    risk_rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    rule_value = (risk_rule.value if risk_rule else {}) or {}
    portfolio_risk = portfolio_risk_snapshot(db)
    breach_alerts = [alert for alert in portfolio_risk["alerts"] if alert.get("severity") == "breach"]
    kill_switch_enabled = bool(rule_value.get("kill_switch_enabled", False))
    checks.append(
        _check(
            "Risk state",
            "blocked" if risk_rule is None or kill_switch_enabled or breach_alerts else "ready",
            "Risk state permits paper signals." if risk_rule is not None and not kill_switch_enabled and not breach_alerts else "Risk state blocks new paper signals.",
            {"risk_rule_present": risk_rule is not None, "kill_switch_enabled": kill_switch_enabled, "breach_alerts": breach_alerts,
             "breach_alerts_cover": "retired simulator trades, not the paper account", "paper_only": bool(rule_value.get("paper_only", True))},
        )
    )

    active_strategies = db.query(Strategy).filter(Strategy.current_status == "paper_trading_active").count()
    candidate_strategies = db.query(Strategy).filter(Strategy.current_status == "paper_trading_candidate").count()
    # Exploration-only operation counts as available: with zero active
    # strategies, enabled exploration still trades registered candidate /
    # research strategies through the same reservation, dispatch, kill-switch,
    # reconciliation, entry-protection and exploration-budget gates.  This
    # check only reports *whether anything can trade*; it never admits an
    # order, so it does not relax any other gate.
    from app.services.stock_paper_ledger import EXPLORATION_STRATEGY_STATUSES
    from app.services.strategies.registry import STRATEGY_REGISTRY
    from app.services.strategies.rules import RULE_SLUG_PREFIX

    exploration_strategies = (
        db.query(Strategy)
        .filter(
            Strategy.is_active.is_(True),
            Strategy.current_status.in_(sorted(EXPLORATION_STRATEGY_STATUSES)),
            or_(Strategy.strategy_type.in_(sorted(STRATEGY_REGISTRY)),
                Strategy.strategy_type.like(f"{RULE_SLUG_PREFIX}%")),
        )
        .count()
        if settings.paper_exploration_enabled else 0
    )
    if active_strategies > 0:
        availability_status = "ready"
        availability_message = "At least one strategy is active for paper trading."
    elif exploration_strategies > 0:
        availability_status = "ready"
        availability_message = (
            "No strategy is active; paper trading runs exploration-only "
            f"({exploration_strategies} candidate/research strategies, tagged orders, no promotion credit)."
        )
    else:
        availability_status = "warning"
        availability_message = "No strategy is currently active for paper trading."
    checks.append(
        _check(
            "Strategy availability",
            availability_status,
            availability_message,
            {
                "active_strategies": active_strategies,
                "candidate_strategies": candidate_strategies,
                "exploration_enabled": bool(settings.paper_exploration_enabled),
                "exploration_strategies": exploration_strategies,
                "mode": "active" if active_strategies > 0 else ("exploration_only" if exploration_strategies else "none"),
            },
        )
    )

    from app.services.notifications import trading_blocking_critical_filter

    open_critical_notifications = db.query(Notification).filter(trading_blocking_critical_filter()).count()
    checks.append(
        _check(
            "Critical notifications",
            "blocked" if open_critical_notifications else "ready",
            "No unresolved critical notifications." if not open_critical_notifications else "Critical notifications need review.",
            {"unresolved_critical": open_critical_notifications},
        )
    )

    recent_job_failures = (
        db.query(Notification)
        .filter(
            Notification.category == "scheduled_job",
            Notification.status != "resolved",
            Notification.created_at >= datetime.utcnow() - timedelta(days=1),
        )
        .count()
    )
    scheduler = _scheduler_health()
    scheduler["recent_unresolved_failures"] = recent_job_failures
    scheduler_ok = scheduler["healthy"] and not recent_job_failures
    checks.append(
        _check(
            "Scheduler health",
            "ready" if scheduler_ok else "blocked",
            "Celery workers and exactly one beat scheduler are evidenced."
            if scheduler_ok
            else "Worker ping and exactly one beat lease/heartbeat are required; configured schedules alone are insufficient.",
            scheduler,
        )
    )

    summary = {
        "ready": sum(1 for check in checks if check["status"] == "ready"),
        "warning": sum(1 for check in checks if check["status"] == "warning"),
        "blocked": sum(1 for check in checks if check["status"] == "blocked"),
    }
    overall_status = "blocked" if summary["blocked"] else ("warning" if summary["warning"] else "ready")
    # "Market data"/"Intraday feed" warnings mean a minority of symbols is
    # blocked individually; a broad outage escalates them to blocked.
    allowed_paper_warnings = {"Intraday feed", "Complete accounting", "Market data"}
    unexpected_warnings = [
        check["name"] for check in checks
        if check["status"] == "warning" and check["name"] not in allowed_paper_warnings
    ]
    paper_trading_allowed = not summary["blocked"] and not unexpected_warnings

    from app.services.live_safety import evaluate_live_safety
    live_safety = evaluate_live_safety(db)
    checks.mark("Live safety")
    return {
        "generated_at": datetime.utcnow(),
        "overall_status": overall_status,
        "summary": summary,
        "checks": list(checks),
        "timing": checks.timing,
        "paper_trading_allowed": paper_trading_allowed,
        "paper_trading_warning_exceptions": sorted(allowed_paper_warnings),
        "paper_trading_unexpected_warnings": unexpected_warnings,
        "live_safety": live_safety,
    }
