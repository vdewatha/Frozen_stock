"""Continuous, fail-closed monitoring for the active paper stock path."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import mean, pstdev
from typing import Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    Asset,
    ModelPrediction,
    Notification,
    RiskRule,
    StockModelLifecycleState,
    StockMonitoringBreach,
    StockMonitoringSnapshot,
    StockPaperBindingState,
    StockPaperRecoveryState,
    StockPaperRecoveryEvent,
)
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperEquitySnapshot,
    StockPaperFill,
    StockPaperLedgerEvent,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services.audit import write_audit_log
from app.services.drift_statistics import nearest_rank_percentile, standardized_mean_shift
from app.services.intraday_data import (
    feed_status,
    feed_statuses,
    MARKET_DATA_PROVIDER,
    MARKET_DATA_FEED_CLASS,
)
from app.services.notifications import create_notification
from app.services import model_performance_monitor, vm_memory
from app.services.pause_words import explain_pause
from app.services.risk import DEFAULT_RISK_RULES
from app.services.stock_recovery import enter_stock_recovery, record_stock_monitor_heartbeat
from app.services.stock_restart_grace import (
    RESTART_EXPLAINABLE_KEYS,
    boot_identity,
    monitoring_check_explained_by_restart,
    open_restart_grace,
    record_restart_deferral,
    record_restart_warmup_complete,
)
from app.services.stock_paper_ledger import active_paper_account
from app.services.stock_training_jobs import StockTrainingError, transition_stock_model_lifecycle
from app.services.trusted_data import TRUSTED_SOURCES, UntrustedMarketData, trusted_history

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
MONITOR_KEY = "stock_continuous_monitor"
# Broker/reconciliation health that may lag while the market is closed (the
# 02:45 ET model retrain starves the reconciliation worker on the 2 vCPU host)
# without any order being at risk.  The feed check joins them: orders are
# refused outside the regular session whatever the feed says, and a run of
# late intraday imports after the close or at a weekend paused the account
# for nothing (2026-12-07 16:14 ET, Saturday 2026-12-12 14:52 ET).  A feed
# still down 30 minutes before the open pauses then, as before.
OFFHOURS_DEFERRABLE_KEYS = frozenset({"health.broker", "health.reconciliation", "data.freshness_provenance"})
PERSISTENCE_WINDOW = timedelta(minutes=20)
MIN_PREDICTIONS = 10
# Sessions the distribution checks compare: the newest ones against those before them.
DRIFT_RECENT_SESSIONS = 3
DRIFT_BASELINE_SESSIONS = 10
DRIFT_MIN_BASELINE_SESSIONS = 5


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)) and float(value) == float(value):
        return float(value)
    return None


def _flatten_numeric(value: object, prefix: str = "") -> dict[str, float]:
    if isinstance(value, dict):
        flattened: dict[str, float] = {}
        for key, nested in value.items():
            if key == "macro_context":
                continue
            flattened.update(_flatten_numeric(nested, f"{prefix}.{key}" if prefix else str(key)))
        return flattened
    numeric = _number(value)
    return {prefix: numeric} if numeric is not None and prefix else {}


def _check(
    key: str,
    category: str,
    metric: str,
    status: str,
    message: str,
    *,
    value: dict | None = None,
    threshold: dict | None = None,
    details: dict | None = None,
    action_scope: str = "none",
) -> dict:
    return {
        "key": key,
        "category": category,
        "metric": metric,
        "status": status,
        "message": message,
        "value": value or {},
        "threshold": threshold or {},
        "details": details or {},
        "action_scope": action_scope,
    }


def _drift_windows(rows: Sequence, days: Sequence, value) -> tuple[list, list]:
    """``value`` of the same stocks in the newest sessions (``days`` is newest first) and in those before them.

    A stock counts when both windows hold it on at least half of their
    sessions, so a stock that joined or left cannot look like a shift.
    """
    recent_days, seen = set(days[:DRIFT_RECENT_SESSIONS]), defaultdict(lambda: ([], []))
    for row in rows:
        found = value(row)
        if found is not None:
            seen[(row.symbol, row.horizon_days, row.source)][0 if row.prediction_date in recent_days else 1].append(found)
    needed = (len(recent_days) / 2, (len(days) - len(recent_days)) / 2)
    kept = [pair for pair in seen.values() if len(pair[0]) >= needed[0] and len(pair[1]) >= needed[1]]
    return [item for pair in kept for item in pair[0]], [item for pair in kept for item in pair[1]]


def _distribution_drift(db: Session) -> list[dict]:
    """Do the forecasts, and what they are made from, differ from those of earlier sessions?

    The newest 30 rows used to be compared with the 90 before them. One run
    writes three rows a stock in ticker order, so that compared the last ten
    tickers of a session with the others on the same day.
    """
    days = [day for (day,) in db.query(ModelPrediction.prediction_date).distinct().order_by(
        ModelPrediction.prediction_date.desc()).limit(DRIFT_RECENT_SESSIONS + DRIFT_BASELINE_SESSIONS).all()]
    comparable = len(days) >= DRIFT_RECENT_SESSIONS + DRIFT_MIN_BASELINE_SESSIONS
    identity = (ModelPrediction.symbol, ModelPrediction.horizon_days, ModelPrediction.source, ModelPrediction.prediction_date)
    rows = db.query(*identity, ModelPrediction.probability_up).filter(
        ModelPrediction.prediction_date.in_(days)).all() if comparable else []
    recent, baseline = _drift_windows(rows, days, lambda row: float(row.probability_up))
    results: list[dict] = []
    # The evidence is the newest session of predictions: a breach is counted
    # again only when a later session still shows it (_persist_breach).
    evidence = {"key": days[0].isoformat() if days else None}
    if len(recent) < MIN_PREDICTIONS or len(baseline) < MIN_PREDICTIONS:
        results.append(_check(
            "model.prediction_distribution", "model", "prediction_distribution_drift", "unknown",
            "Prediction-distribution drift is unavailable until recent and baseline prediction windows exist.",
            value={"recent_count": len(recent), "baseline_count": len(baseline)},
            threshold={"minimum_samples_per_window": MIN_PREDICTIONS, "warning_mean_shift": 0.10, "breach_mean_shift": 0.20},
            details={"source": "persisted trusted model predictions", "evidence": evidence},
            action_scope="model",
        ))
    else:
        recent_mean, baseline_mean = mean(recent), mean(baseline)
        shift = abs(recent_mean - baseline_mean)
        status = "breach" if shift >= 0.20 else "warning" if shift >= 0.10 else "clear"
        results.append(_check(
            "model.prediction_distribution", "model", "prediction_distribution_drift", status,
            "Prediction probability distribution is outside the configured drift threshold."
            if status != "clear" else "Prediction probability distribution is within the configured baseline range.",
            value={"recent_mean_probability_up": round(recent_mean, 6), "baseline_mean_probability_up": round(baseline_mean, 6), "absolute_mean_shift": round(shift, 6)},
            threshold={"warning_mean_shift": 0.10, "breach_mean_shift": 0.20},
            details={"recent_count": len(recent), "baseline_count": len(baseline), "evidence": evidence},
            action_scope="model",
        ))
    # The features of a stock are the same for every horizon of a run: read them once.
    horizon = min((row.horizon_days for row in rows), default=None)
    feature_rows = db.query(*identity, ModelPrediction.features).filter(
        ModelPrediction.prediction_date.in_(days), ModelPrediction.horizon_days == horizon).all() if rows else []
    recent_features, baseline_features = _drift_windows(
        feature_rows, days, lambda row: _flatten_numeric(row.features) if row.features else None)
    feature_names = sorted(set().union(*(row.keys() for row in recent_features), *(row.keys() for row in baseline_features)))
    if len(recent_features) < MIN_PREDICTIONS or len(baseline_features) < MIN_PREDICTIONS or not feature_names:
        results.append(_check(
            "model.input_features", "model", "input_feature_drift", "unknown",
            "Input-feature drift is unavailable until persisted feature baselines contain enough numeric observations.",
            value={"recent_count": len(recent_features), "baseline_count": len(baseline_features), "feature_count": len(feature_names)},
            threshold={"minimum_samples_per_window": MIN_PREDICTIONS, "warning_max_standardized_shift": 2.0, "breach_max_standardized_shift": 3.0},
            details={"source": "prediction feature payloads", "excluded": ["macro_context"], "evidence": evidence},
            action_scope="model",
        ))
    else:
        shifts: dict[str, float] = {}
        for name in feature_names:
            recent_values = [row[name] for row in recent_features if name in row]
            baseline_values = [row[name] for row in baseline_features if name in row]
            if len(recent_values) < MIN_PREDICTIONS or len(baseline_values) < MIN_PREDICTIONS:
                continue
            shifts[name] = standardized_mean_shift(baseline_values, recent_values)
        if not shifts:
            status = "unknown"
            max_shift = None
        else:
            max_shift = max(shifts.values())
            status = "breach" if max_shift >= 3 else "warning" if max_shift >= 2 else "clear"
        results.append(_check(
            "model.input_features", "model", "input_feature_drift", status,
            "At least one input feature has materially shifted from its persisted baseline."
            if status != "clear" and status != "unknown" else
            "Input features remain within their persisted baseline range." if status == "clear"
            else "Input-feature drift is unavailable for the current feature payloads.",
            value={"max_standardized_shift": round(max_shift, 6) if max_shift is not None else None, "features": {key: round(value, 6) for key, value in sorted(shifts.items(), key=lambda item: item[1], reverse=True)[:10]}},
            threshold={"warning_max_standardized_shift": 2.0, "breach_max_standardized_shift": 3.0},
            details={"recent_count": len(recent_features), "baseline_count": len(baseline_features), "feature_count": len(shifts), "evidence": evidence},
            action_scope="model",
        ))
    return results


def _performance_drift(db: Session) -> dict:
    """Calibration and hit rate by whole sessions, per horizon (``model_performance_monitor``)."""
    reading = model_performance_monitor.performance_reading(db)
    worst = reading["worst"]
    threshold = dict(model_performance_monitor.THRESHOLDS) | {
        "confidence": model_performance_monitor.CONFIDENCE,
        "rule": "beyond the limit and beyond the variation between periods of one horizon",
    }
    details = {
        "method": "whole sessions, per horizon, same stocks in both windows, a gap of one horizon between them",
        "costs": "not used; this is prediction calibration evidence",
        "horizons": reading["horizons"],
        "evidence": {"key": reading["evidence_key"]},
    }
    if worst is None:
        return _check(
            "model.realized_performance", "model", "calibration_and_realized_performance", "unknown",
            "Calibration and realized-performance degradation is unavailable until two windows of matured sessions exist.",
            value={"horizons_judged": 0}, threshold=threshold, details=details, action_scope="model",
        )
    status = reading["status"]
    value = {
        "horizon_days": worst["horizon_days"], "evidence_through": worst["evidence_through"],
        "recent_brier": worst["recent"]["brier"], "baseline_brier": worst["baseline"]["brier"],
        "brier_degradation": worst["brier_degradation"], "brier_noise": worst["brier_noise"],
        "recent_hit_rate": worst["recent"]["hit_rate"], "baseline_hit_rate": worst["baseline"]["hit_rate"],
        "hit_rate_delta": worst["hit_rate_delta"], "hit_rate_noise": worst["hit_rate_noise"],
        "recent_sessions": worst["recent"]["sessions"], "baseline_sessions": worst["baseline"]["sessions"],
        "tripped": worst["tripped"],
        "horizons_judged": sum(1 for item in reading["horizons"] if item["status"] != "unknown"),
    }
    details |= {"recent_count": worst["recent"]["predictions"], "baseline_count": worst["baseline"]["predictions"]}
    return _check(
        "model.realized_performance", "model", "calibration_and_realized_performance", status,
        f"The {worst['horizon_days']}-session forecasts got worse by more than the limit and by more than their "
        f"own variation explains ({', '.join(worst['tripped'])})."
        if status != "clear" else "Calibration and realized performance remain within baseline bounds.",
        value=value, threshold=threshold, details=details, action_scope="model",
    )


def _session_bounds(now: datetime):
    from app.services.exchange_sessions import session_bounds

    return session_bounds(now.astimezone(NY).date())


def _in_open_feed_grace(now: datetime) -> bool:
    """First ``paper_monitor_open_feed_grace_minutes`` of the regular session."""
    minutes = int(settings.paper_monitor_open_feed_grace_minutes)
    bounds = _session_bounds(now)
    return bool(minutes and bounds and bounds[0] <= now < bounds[0] + timedelta(minutes=minutes))


def _market_closed_for_monitoring(now: datetime) -> bool:
    """True outside ``[open - paper_monitor_offhours_resume_minutes_before_open, close)``."""
    bounds = _session_bounds(now)
    if bounds is None:
        return True
    lead = timedelta(minutes=int(settings.paper_monitor_offhours_resume_minutes_before_open))
    return not (bounds[0] - lead <= now < bounds[1])


def _freshness_and_provenance(db: Session, now: datetime | None = None) -> dict:
    now = now or _now()
    assets = db.query(Asset).filter(Asset.is_active.is_(True), Asset.asset_type == "stock").order_by(Asset.symbol).all()
    if not assets:
        return _check("data.freshness_provenance", "data", "data_freshness_and_provenance", "unknown", "No active stock universe is configured.", action_scope="safety")
    execution_symbols = set(settings.paper_execution_symbols)
    execution_assets = [asset for asset in assets if asset.symbol in execution_symbols]
    research_only_symbols = sorted(asset.symbol for asset in assets if asset.symbol not in execution_symbols)
    results, failures, historical_warnings = {}, {}, {}
    # Every symbol's feed inputs in three queries; a symbol the batch leaves
    # out (or a failed batch) is asked for individually, as before.
    try:
        read_statuses = feed_statuses(db, [asset.symbol for asset in execution_assets])
    except Exception:
        read_statuses = {}
    for asset in execution_assets:
        try:
            status = read_statuses.get(asset.symbol) or feed_status(db, asset.symbol)
            results[asset.symbol] = {
                "status": status.get("status"),
                "provider": status.get("provider"),
                "feed_class": status.get("feed_class"),
                "exchange_timestamp": status.get("exchange_timestamp").isoformat() if status.get("exchange_timestamp") else None,
                "ingestion_timestamp": status.get("ingestion_timestamp").isoformat() if status.get("ingestion_timestamp") else None,
                "missing_intervals": status.get("missing_intervals", []),
                "unavailable_reason": status.get("unavailable_reason"),
                "failure_class": status.get("failure_class"),
            }
            execution_status = status.get("execution_status") or status.get("status")
            execution_feed_usable = (
                execution_status in {"ready", "market_closed"}
                and status.get("entitlement_state") == "verified"
                and status.get("exchange_timestamp") is not None
            )
            if execution_feed_usable and status.get("status") == "incomplete":
                historical_warnings[asset.symbol] = status.get("unavailable_reason") or "Historical repair gaps remain"
            elif not execution_feed_usable:
                failures[asset.symbol] = execution_status or status.get("status", "unavailable")
        except Exception as exc:
            failures[asset.symbol] = exc.__class__.__name__
    # Per-symbol gating: a stale symbol is blocked by its own feed gate in
    # reserve_stock_paper_order. Only a broad outage (more than the configured
    # share of the evaluated execution assets, or SPY/QQQ) is a safety breach
    # that pauses the whole stock path.
    from app.services.trading_universe import classify_feed_outage, never_ingested_symbols

    onboarding = never_ingested_symbols(db, failures, MARKET_DATA_PROVIDER)
    outage = classify_feed_outage(
        failures, [asset.symbol for asset in execution_assets] or sorted(failures), onboarding=onboarding,
    )
    if not execution_assets and not failures:
        outage = {**outage, "scope": "none", "reason": None}
    status = (
        "breach" if outage["scope"] == "broad"
        else "warning" if failures or historical_warnings
        else "clear"
    )
    # Right after the open the current session's minute bars are still
    # arriving, so most symbols look stale for a minute or two.  That paused
    # the bot at 09:31 ET on 2026-11-03/04/05.  Stale symbols stay blocked by
    # their own feed gate in reserve_stock_paper_order either way.
    open_grace = status == "breach" and _in_open_feed_grace(now)
    if open_grace:
        status = "warning"
    return _check(
        "data.freshness_provenance", "data", "data_freshness_and_provenance", status,
         "Fresh trusted execution-feed data is unavailable for a broad share of the execution universe."
        if status == "breach" else
        "Some symbols lack fresh execution-feed data; only those symbols are blocked."
        if failures else "Current execution-feed prices are usable. Some symbols miss earlier minutes; while the market is open, that holds back only research and strategies that need every minute."
        if historical_warnings else "Freshness and provider provenance are valid for the active stock universe.",
         value={"failed_symbols": sorted(failures), "ready_symbols": sorted(set(results) - set(failures))},
         threshold={"provider": MARKET_DATA_PROVIDER, "feed_class": MARKET_DATA_FEED_CLASS, "timeframe": "1m", "session": "regular"},
        details={
            "symbols": results,
            "failures": failures,
            "outage_scope": outage["scope"],
            "blocked_symbols": outage["blocked_symbols"],
            "onboarding_symbols": outage["onboarding_symbols"],
            "outage_reason": outage["reason"],
            "historical_warnings": historical_warnings,
            "execution_symbols": sorted(execution_symbols),
            "research_only_symbols": research_only_symbols,
            "research_only_excluded_from_execution_gate": True,
            "open_feed_grace": open_grace,
        },
        action_scope="safety",
    )


# Below this many fills the 95th percentile is the single worst fill.
FILL_DIVERGENCE_MIN_SAMPLE = 20


def _last_resume_by_a_person(db: Session) -> datetime | None:
    from app.services.auto_revalidation import AUTO_REVALIDATION_ACTOR

    return _aware(db.scalar(select(StockPaperRecoveryEvent.created_at).where(
        StockPaperRecoveryEvent.action == "resume", StockPaperRecoveryEvent.actor != AUTO_REVALIDATION_ACTOR,
    ).order_by(StockPaperRecoveryEvent.id.desc()).limit(1)))


def _execution_divergence(db: Session, now: datetime) -> dict:
    # Fills a person has seen and resumed after do not pause trading a second time.
    since = max(now - timedelta(days=7), _last_resume_by_a_person(db) or now - timedelta(days=7))
    rows = db.query(StockPaperFill, StockPaperOrder).join(
        StockPaperOrder, StockPaperOrder.id == StockPaperFill.order_id
    ).filter(StockPaperFill.filled_at >= since, StockPaperOrder.limit_price.is_not(None)).all()
    if not rows:
        return _check("execution.fill_divergence", "execution", "slippage_and_fill_divergence", "unknown", "Fill divergence is unavailable because no broker fills have a matched paper reference price.", threshold={"warning_p95_slippage": 0.005, "breach_p95_slippage": 0.01}, action_scope="safety")
    slippages, worst = [], None
    for fill, order in rows:
        reference = float(order.limit_price)
        actual = float(fill.price)
        slippages.append(max(0.0, (actual - reference) / reference) if fill.side == "buy" else max(0.0, (reference - actual) / reference))
        if slippages[-1] == max(slippages):
            worst = {"order_id": order.id, "symbol": fill.symbol, "side": fill.side, "quantity": float(fill.quantity),
                     "expected": reference, "filled": actual, "filled_at": _aware(fill.filled_at).isoformat()}
    p95 = nearest_rank_percentile(slippages, 95)
    average = mean(slippages)
    # In a week with few fills one bad fill is not a pattern: judge by the second worst.
    # Limit orders cannot fill beyond their limit, so only a cost probe (one share, at
    # market) can land here, and it used to refuse every resume until it was a week old.
    judged = p95
    if len(slippages) < FILL_DIVERGENCE_MIN_SAMPLE:
        judged = sorted(slippages)[-2] if len(slippages) > 1 else 0.0
    status = "breach" if judged >= 0.01 else "warning" if judged >= 0.005 else "clear"
    message = "Broker fills remain within the reference-price divergence threshold."
    if status != "clear":
        message = ("Broker fills diverge materially from persisted reference prices. Worst: "
                   f"{worst['side']} {worst['quantity']:g} {worst['symbol']} at {worst['filled']:g}, expected {worst['expected']:g}.")
    elif p95 >= 0.005:
        message = (f"One of {len(slippages)} fills was {p95:.2%} worse than its reference price; "
                   "one fill in a week this quiet is not a pattern.")
    return _check(
        "execution.fill_divergence", "execution", "slippage_and_fill_divergence", status, message,
        value={"matched_fills": len(rows), "average_adverse_slippage": round(average, 8), "p95_adverse_slippage": round(p95, 8)},
        threshold={"warning_p95_slippage": 0.005, "breach_p95_slippage": 0.01},
        details={"window_days": 7, "since": since.isoformat(), "reference": "paper order limit_price", "worst_fill": worst},
        action_scope="safety",
    )


def _stock_risk_metrics(db: Session, now: datetime) -> list[dict]:
    account = active_paper_account(db)
    if not account:
        return [_check("risk.exposure", "risk", "exposure_concentration_turnover_volatility_daily_loss", "unknown", "Stock-paper risk metrics are unavailable because the broker account is not initialized.", action_scope="safety")]
    equity = float(account.equity or 0)
    positions = db.query(StockPaperPosition).filter_by(account_id=account.id).all()
    values = {row.symbol: float(row.market_value or 0) for row in positions if float(row.quantity or 0) > 0 and row.market_value is not None}
    gross = sum(abs(value) for value in values.values()) / equity if equity > 0 else None
    # The slow book (target_weight_book.py) holds its passive arm at target
    # weights by design: its symbols are held to their targets by the engine's
    # own post-tranche check and turnover budget, so the concentration and
    # turnover checks watch the slot strategies, and the gross-exposure warning
    # band watches the slot strategies' share while the breach stays at the
    # whole book's gross-exposure cap.
    try:
        from app.services.target_weight_book import SOURCE as BOOK_SOURCE, book_symbols

        target_book = book_symbols(db)
    except Exception:  # monitoring never fails on the book
        BOOK_SOURCE, target_book = "target_weight_book", frozenset()
    slot_values = {symbol: value for symbol, value in values.items() if symbol not in target_book}
    slot_gross = sum(abs(value) for value in slot_values.values()) / equity if equity > 0 else None
    concentration = max((value / equity for value in slot_values.values()), default=0.0 if values else None) \
        if equity > 0 else None
    fills = db.query(StockPaperFill).filter(StockPaperFill.account_id == account.id, StockPaperFill.filled_at >= now - timedelta(days=1)).all()
    book_order_ids = {row[0] for row in db.query(StockPaperOrder.id).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.source == BOOK_SOURCE).all()} if fills else set()
    # By symbol too: "Cancel and flatten" sells the book's holdings under its own
    # source. That alone read as a turnover of most of the account, a breach that
    # refused every Resume for the next 24 hours.
    fills = [fill for fill in fills if fill.order_id not in book_order_ids and fill.symbol not in target_book]
    turnover = sum(float(fill.quantity * fill.price) for fill in fills) / equity if equity > 0 else None
    start_local = now.astimezone(NY).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    snapshots = db.query(StockPaperEquitySnapshot).filter(
        StockPaperEquitySnapshot.account_id == account.id,
        StockPaperEquitySnapshot.observed_at >= start_local,
    ).order_by(StockPaperEquitySnapshot.observed_at.asc()).all()
    start_equity = float(snapshots[0].equity) if snapshots else None
    daily_loss = (start_equity - equity) / start_equity if start_equity and start_equity > 0 else None
    returns = []
    for before, after in zip(snapshots, snapshots[1:]):
        if float(before.equity) > 0:
            returns.append(float(after.equity) / float(before.equity) - 1)
    volatility = pstdev(returns) if len(returns) >= 5 else None
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    rules = DEFAULT_RISK_RULES | ((rule.value if rule else {}) or {})
    limits = {
        "max_total_exposure": float(rules.get("max_total_exposure", 0.10)),
        "max_symbol_exposure": float(rules.get("max_symbol_exposure", 0.10)),
        "max_daily_loss": float(rules.get("max_daily_drawdown", 0.03)),
        "warning_turnover": 0.25,
        "breach_turnover": 0.50,
        "warning_volatility": 0.05,
        "breach_volatility": 0.10,
    }
    metrics = [
        ("risk.exposure", "exposure", gross, limits["max_total_exposure"], "Total paper exposure exceeds the configured allocation cap." if gross is not None else "Total paper exposure is unavailable.", "safety"),
        ("risk.concentration", "concentration", concentration, limits["max_symbol_exposure"], "A single symbol exceeds the configured concentration cap." if concentration is not None else "Symbol concentration is unavailable.", "safety"),
        ("risk.turnover", "turnover", turnover, {"warning": limits["warning_turnover"], "breach": limits["breach_turnover"]}, "Paper turnover is unusually high for the monitoring window." if turnover is not None else "Turnover is unavailable.", "safety"),
        ("risk.volatility", "volatility", volatility, {"warning": limits["warning_volatility"], "breach": limits["breach_volatility"]}, "Observed paper equity volatility is unusually high." if volatility is not None else "Volatility is unavailable until enough equity snapshots exist.", "safety"),
        ("risk.daily_loss", "daily_loss", daily_loss, limits["max_daily_loss"], "Paper equity has breached the configured daily loss limit." if daily_loss is not None else "Daily loss is unavailable until a session baseline exists.", "safety"),
    ]
    results = []
    for key, metric, value, threshold, message, scope in metrics:
        if value is None:
            status = "unknown"
        elif isinstance(threshold, dict):
            status = "breach" if value >= threshold["breach"] else "warning" if value >= threshold["warning"] else "clear"
        elif key == "risk.exposure" and target_book:
            warn_value = slot_gross if slot_gross is not None else value
            status = "breach" if value >= threshold else "warning" if warn_value >= threshold * 0.85 else "clear"
        else:
            status = "breach" if value >= threshold else "warning" if value >= threshold * 0.85 else "clear"
        results.append(_check(key, "risk", metric, status, message if status != "clear" else f"{metric.replace('_', ' ').title()} is within its configured range.", value={metric: round(value, 8) if value is not None else None}, threshold=threshold if isinstance(threshold, dict) else {"breach": threshold, "warning": threshold * 0.85}, details={"equity": equity, "position_count": len(values), "fill_count_24h": len(fills), "equity_snapshot_count_today": len(snapshots)}, action_scope=scope))
    return results


def _broker_reconciliation_health(db: Session, now: datetime) -> list[dict]:
    account = active_paper_account(db)
    if not account:
        return [_check("health.reconciliation", "health", "broker_reconciliation", "unknown", "Broker reconciliation health is unavailable because the paper account is not initialized.", action_scope="safety")]
    last = _aware(account.last_reconciled_at)
    stale = not last or now - last > timedelta(minutes=10)
    status = "breach" if account.status != "reconciled" or account.reconciliation_required or stale else "clear"
    return [
        _check("health.broker", "health", "broker_account_health", "clear" if account.status == "reconciled" else "breach", "Active paper account is reconciled." if account.status == "reconciled" else "Active paper account is halted or unavailable.", value={"account_status": account.status}, threshold={"required_status": "reconciled"}, details={"halt_reason": account.halt_reason}, action_scope="safety"),
        _check("health.reconciliation", "health", "broker_reconciliation", status, "Broker reconciliation is stale, required, or halted." if status != "clear" else "Broker reconciliation is recent and verified.", value={"last_reconciled_at": last.isoformat() if last else None, "reconciliation_required": account.reconciliation_required}, threshold={"max_age_minutes": 10, "required": False}, details={"account_status": account.status, "unexplained_residual": account.unexplained_residual}, action_scope="safety"),
    ]


def _worker_scheduler_health(db: Session) -> list[dict]:
    from app.services.readiness import _scheduler_health
    details = _scheduler_health()
    status = "clear" if details["healthy"] and not details.get("recent_unresolved_failures") else "breach"
    return [_check("health.worker_scheduler", "health", "worker_scheduler_health", status, "Workers and exactly one scheduler are evidenced." if status == "clear" else "Worker, scheduler, or recent scheduled-job health is not confirmed.", value={"worker_count": details["worker_count"], "beat_count": details["beat_count"]}, threshold={"worker_count": 1, "beat_count": 1}, details=details, action_scope="safety")]


def _persistence_floor(db: Session) -> datetime | None:
    """Earliest observation that may count toward a persistent breach.

    Observations made before the latest operator revalidation describe the
    pause/halt that the operator has just reviewed (a halted account is a
    ``health.broker`` breach by definition), and observations made before the
    current supervised worker start describe the previous process generation.
    Neither may combine with a fresh observation to re-pause the path; a new
    breach still needs its own consecutive observations and then pauses.
    """
    # Re-read: an operator resume may commit while this evaluation is running.
    recovery = db.query(StockPaperRecoveryState).populate_existing().filter_by(id=1).one_or_none()
    identity = boot_identity()
    floors = [
        _aware(recovery.last_revalidation_at) if recovery and recovery.last_revalidation_at else None,
        identity["anchor"] if identity else None,
    ]
    floors = [floor for floor in floors if floor is not None]
    return max(floors) if floors else None


def _evidence_key(check: dict) -> str | None:
    """What a model check's reading rests on, when the check says so."""
    if check.get("action_scope") != "model":
        return None
    return ((check.get("details") or {}).get("evidence") or {}).get("key")


def _persist_breach(db: Session, check: dict, now: datetime, floor: datetime | None = None) -> dict:
    row = db.query(StockMonitoringBreach).filter_by(breach_key=check["key"]).one_or_none()
    if row is None:
        row = StockMonitoringBreach(
            breach_key=check["key"], category=check["category"], metric=check["metric"],
            status="unknown", severity="monitor", last_observed_at=now, details={},
        )
        db.add(row)
        db.flush()
    evidence = _evidence_key(check)
    counted = ((row.details or {}).get("evidence") or {}).get("counted")
    if check["status"] == "breach" and evidence is not None:
        # A check that rests on matured evidence is counted once per piece of
        # evidence.  The same predictions read again five minutes later are
        # not a second observation (production, 2026-12-28: one session's
        # reading counted 116 times in ten hours), and neither a restart nor
        # the clock makes them new.  A breach becomes persistent when the
        # next evidence to arrive still shows it.
        active = row.status in {"observed", "persistent"} and counted is not None
        if not (active and counted == evidence):
            row.consecutive_count = row.consecutive_count + 1 if active else 1
            row.first_observed_at = row.first_observed_at if active else now
        row.status = "persistent" if row.consecutive_count >= 2 else "observed"
        row.severity = "critical" if row.status == "persistent" else "warning"
        row.resolved_at = None
        counted = evidence
    elif check["status"] == "breach":
        prior_recent = (
            row.status in {"observed", "persistent"}
            and _aware(row.last_observed_at)
            and now - _aware(row.last_observed_at) <= PERSISTENCE_WINDOW
            and (floor is None or _aware(row.last_observed_at) > floor)
        )
        row.consecutive_count = row.consecutive_count + 1 if prior_recent else 1
        row.status = "persistent" if row.consecutive_count >= 2 else "observed"
        row.severity = "critical" if row.status == "persistent" else "warning"
        row.first_observed_at = row.first_observed_at if prior_recent else now
        row.resolved_at = None
    elif check["status"] == "unknown":
        row.status, row.consecutive_count, row.severity = "unknown", 0, "unknown"
    else:
        row.status, row.consecutive_count, row.severity, row.resolved_at = "cleared", 0, "clear", now
    row.last_observed_at = now
    details = dict(check["details"])
    if evidence is not None:
        details["evidence"] = {"key": evidence, "counted": counted if check["status"] == "breach" else None}
    row.observed_value, row.threshold, row.details, row.updated_at = check["value"], check["threshold"], details, now
    return {"key": check["key"], "status": row.status, "consecutive_count": row.consecutive_count}


def _pause_stock_path(db: Session, reasons: list[str], now: datetime) -> dict:
    reason = "Automatic stock-paper pause after persistent monitoring breach: " + ", ".join(reasons)
    current_recovery = db.get(StockPaperRecoveryState, 1)
    if current_recovery and current_recovery.status in {"cooldown", "paused", "revalidation_required"}:
        existing = db.query(StockPaperRecoveryEvent).filter(
            StockPaperRecoveryEvent.action == "pause",
            StockPaperRecoveryEvent.actor == "stock_monitor",
        ).order_by(StockPaperRecoveryEvent.id.desc()).first()
        return {
            "action": "pause_stock_path",
            "reasons": reasons,
            "recovery_event_id": existing.id if existing else None,
            "deduplicated": True,
        }
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    account = active_paper_account(db)
    told = explain_pause(reason, account.halt_reason if account else None)
    enter_stock_recovery(
        db, reason=reason, actor="stock_monitor", flatten_policy="none",
        # Classification evidence for explained-halt auto-resume: what was
        # tradable before, and exactly which persistent checks breached.
        context={
            "prior_status": current_recovery.status if current_recovery else "armed",
            "prior_kill_switch": bool((rule.value or {}).get("kill_switch_enabled")) if rule else None,
            "monitor_breach_keys": list(reasons),
        },
    )
    # The recovery event is created by enter_stock_recovery before the
    # monitoring snapshot is written.  Expose its durable id so the cycle
    # coordinator can link both sides of the decision.
    db.flush()
    recovery_event = db.query(StockPaperRecoveryEvent).filter(
        StockPaperRecoveryEvent.action == "pause",
        StockPaperRecoveryEvent.actor == "stock_monitor",
        StockPaperRecoveryEvent.reason == reason,
    ).order_by(StockPaperRecoveryEvent.id.desc()).first()
    write_audit_log(db, event_type="stock_monitoring_action", action="pause_stock_path", status="complete", message=reason, entity_type="stock_paper", payload={"reasons": reasons, "at": now.isoformat()})
    notification = db.query(Notification).filter(
        Notification.category == "stock_monitoring",
        Notification.source == "stock_monitoring",
        Notification.entity_type == "stock_paper",
        Notification.status != "resolved",
    ).order_by(Notification.created_at.desc()).first()
    payload = {"reasons": reasons}
    if notification:
        notification.severity = "critical"
        notification.title = "Stock paper trading paused"
        notification.message = told
        notification.payload = payload
        notification.updated_at = now
    else:
        create_notification(
            db, category="stock_monitoring", severity="critical",
            source="stock_monitoring", title="Stock paper trading paused",
            message=told, entity_type="stock_paper", payload=payload,
        )
    return {
        "action": "pause_stock_path",
        "reasons": reasons,
        "recovery_event_id": recovery_event.id if recovery_event else None,
    }


def _demote_active_model(db: Session, reasons: list[str], now: datetime) -> dict | None:
    pointer = db.get(StockPaperBindingState, 1)
    binding = None
    if pointer:
        from app.models import StockPaperModelBinding
        binding = db.get(StockPaperModelBinding, pointer.active_binding_id)
    if not binding:
        return None
    state = db.get(StockModelLifecycleState, binding.model_run_id)
    if not state or state.lifecycle_state not in {"champion", "paper_canary"}:
        return None
    try:
        transition_stock_model_lifecycle(
            db, model_run_id=binding.model_run_id, action="demote", actor="stock_monitor",
            reason="Automatic demotion after persistent monitoring breach: " + ", ".join(reasons),
        )
    except StockTrainingError:
        return None
    write_audit_log(db, event_type="stock_monitoring_action", action="demote_model", status="complete", message="Active paper model demoted automatically.", entity_type="stock_model", payload={"model_run_id": binding.model_run_id, "reasons": reasons, "at": now.isoformat()})
    return {"action": "demote_model", "model_run_id": binding.model_run_id, "reasons": reasons}


def _restart_warmup_action(db: Session, checks: list[dict], persistent_safety: list[str], now: datetime) -> dict | None:
    """Defer only restart-explained staleness during a bounded post-restart window.

    Persistence counting is untouched, so a condition that is still present
    when the window closes pauses on the next evaluation exactly as before.
    Any other persistent safety breach still pauses in the same evaluation.
    """
    recovery = db.get(StockPaperRecoveryState, 1)
    grace = open_restart_grace(
        db,
        now=now,
        recovery_status=recovery.status if recovery else "armed",
        prior_watchdog_heartbeat_at=recovery.last_watchdog_heartbeat_at if recovery else None,
        source="stock_monitor",
    )
    if not grace.get("active"):
        return None
    account = active_paper_account(db)
    by_key = {check["key"]: check for check in checks}
    deferred = [
        key for key in persistent_safety
        if monitoring_check_explained_by_restart(by_key[key], grace, account)
    ]
    still_stale = [
        check["key"] for check in checks
        if check["key"] in RESTART_EXPLAINABLE_KEYS and check["status"] == "breach"
    ]
    if deferred:
        record_restart_deferral(db, grace, source="stock_monitor", deferred=deferred, now=now)
    elif not still_stale:
        record_restart_warmup_complete(db, grace, source="stock_monitor", now=now)
        return None
    return {
        "action": "restart_warmup",
        "deferred": deferred,
        "warming": still_stale,
        "boot_id": grace.get("boot_id"),
        "build_id": grace.get("build_id"),
        "grace_until": grace["grace_until"].isoformat() if grace.get("grace_until") else None,
        "entries_blocked": True,
    }


def run_stock_monitoring(db: Session, *, source: str = "stock_monitoring_job") -> dict:
    now = _now()
    checks = _distribution_drift(db) + [_performance_drift(db), _freshness_and_provenance(db, now), _execution_divergence(db, now)]
    checks += _stock_risk_metrics(db, now)
    checks += _broker_reconciliation_health(db, now) + _worker_scheduler_health(db)
    # Early memory warning for the operator; it can never pause trading.
    memory = vm_memory.read_memory()
    memory_check = vm_memory.memory_check(memory)
    if memory_check:
        checks.append(memory_check)
        vm_memory.record_memory_warning(db, memory, now)
    floor = _persistence_floor(db)
    persisted = [_persist_breach(db, check, now, floor) for check in checks]
    persistent_safety = [check["key"] for check, state in zip(checks, persisted) if state["status"] == "persistent" and check["action_scope"] == "safety"]
    persistent_model = [check["key"] for check, state in zip(checks, persisted) if state["status"] == "persistent" and check["action_scope"] == "model"]
    actions: list[dict] = []
    warmup = _restart_warmup_action(db, checks, persistent_safety, now)
    if warmup:
        persistent_safety = [key for key in persistent_safety if key not in warmup["deferred"]]
        actions.append(warmup)
    # Everything below locks in the order every pause and resume uses: recovery
    # row, account, then the audit writers' lock, which the warm-up record above
    # took first. Kept through a pause that waits for the account (over a minute
    # during a reconciliation), it stopped every other audit writer, the kill
    # switch included.
    db.commit()
    record_stock_monitor_heartbeat(db, observed_at=now)
    if settings.paper_monitor_offhours_deferral_enabled and _market_closed_for_monitoring(now):
        # Persistence keeps counting, so a breach still present shortly before
        # the open pauses then; overnight lag alone no longer flips the kill
        # switch at ~03:00 ET every night (2026-11-03..06).
        offhours = [key for key in persistent_safety if key in OFFHOURS_DEFERRABLE_KEYS]
        if offhours:
            persistent_safety = [key for key in persistent_safety if key not in offhours]
            actions.append({"action": "offhours_deferral", "deferred": offhours,
                            "resume_minutes_before_open": int(settings.paper_monitor_offhours_resume_minutes_before_open)})
    if persistent_safety:
        actions.append(_pause_stock_path(db, persistent_safety, now))
    if persistent_model:
        action = _demote_active_model(db, persistent_model, now)
        if action:
            actions.append(action)
    statuses = [check["status"] for check in checks]
    overall = "breach" if any(status == "breach" for status in statuses) else "warning" if any(status in {"warning", "unknown"} for status in statuses) else "clear"
    snapshot = StockMonitoringSnapshot(
        monitor_key=MONITOR_KEY, status=overall, generated_at=now,
        checks=checks, actions=actions, source=source,
    )
    db.add(snapshot)
    write_audit_log(db, event_type="stock_monitoring", action="evaluate", status=overall, message=f"Stock monitoring completed with status {overall}.", entity_type="stock_monitoring", payload={"checks": checks, "actions": actions, "source": source})
    db.commit()
    recovery_event_id = next(
        (
            action.get("recovery_event_id")
            for action in actions
            if action.get("recovery_event_id")
        ),
        None,
    )
    return {
        "status": overall,
        "generated_at": now,
        "checks": checks,
        "breaches": persisted,
        "actions": actions,
        "snapshot_id": snapshot.id,
        "recovery_event_id": recovery_event_id,
    }


def latest_stock_monitoring(db: Session) -> dict:
    row = db.query(StockMonitoringSnapshot).filter_by(monitor_key=MONITOR_KEY).order_by(StockMonitoringSnapshot.generated_at.desc()).first()
    if not row:
        return {
            "status": "unknown",
            "generated_at": None,
            "checks": [],
            "actions": [],
            "snapshot_id": None,
            "breaches": [],
            "message": "No monitoring snapshot has been recorded yet; the scheduled monitor must run before this read is conclusive.",
        }
    return {"status": row.status, "generated_at": row.generated_at, "checks": row.checks, "actions": row.actions, "snapshot_id": row.id, "breaches": [
        {"key": breach.breach_key, "status": breach.status, "consecutive_count": breach.consecutive_count, "severity": breach.severity, "last_observed_at": breach.last_observed_at}
        for breach in db.query(StockMonitoringBreach).order_by(StockMonitoringBreach.updated_at.desc()).all()
    ]}
