"""Readiness: quiet symbols on a live feed are blocked one by one, not as a market-wide outage."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.base import Base
from app.models import Asset, ModelPrediction, Notification, RiskRule, Strategy
from app.services import readiness

UTC = timezone.utc
SYMBOLS = ["AAPL", "COST", "DIA", "HD", "JPM", "MSFT", "NVDA", "PEP", "QQQ", "SPY"]
QUIET = ["COST", "DIA", "HD", "PEP"]  # 4 of 10: twice the 20% broad-outage line
CLOSED = {"status": "market_closed", "execution_status": "market_closed", "entitlement_state": "verified",
          "exchange_timestamp": datetime(2026, 12, 24, 17, 59, tzinfo=UTC), "missing_intervals": [],
          "unavailable_reason": None}
INCOMPLETE = {**CLOSED, "status": "incomplete", "failure_class": "incomplete_data",
              "missing_intervals": ["2026-12-24T15:52:00+00:00"],
              "unavailable_reason": "Missing completed regular-session intervals"}


def _feed_check(statuses, *, outside=()):
    """The check for ``SYMBOLS``; ``outside`` are active minute-feed symbols that are not execution symbols."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        db.add_all([Asset(symbol=symbol, asset_type="stock", is_active=True) for symbol in [*SYMBOLS, *outside]])
        db.commit()
        # The symbols have stored bars (no bars at all would make them onboarding, a different rule).
        with patch.object(readiness, "feed_statuses", return_value=statuses), \
             patch.object(readiness, "never_ingested_symbols", return_value=set()), \
             patch.object(readiness, "intraday_symbols", return_value=frozenset([*SYMBOLS, *outside])), \
             patch.object(settings, "paper_execution_symbols", SYMBOLS):
            snapshot = readiness.readiness_snapshot(db)
        return next(check for check in snapshot["checks"] if check["name"] == "Intraday feed")
    finally:
        db.close()
        engine.dispose()


def test_quiet_symbols_on_a_live_feed_warn_instead_of_blocking_everything():
    check = _feed_check({symbol: dict(INCOMPLETE if symbol in QUIET else CLOSED) for symbol in SYMBOLS})
    details = check["details"]
    assert check["status"] == "warning" and details["outage_scope"] == "partial"
    assert details["quiet_symbols"] == QUIET
    assert details["blocked_symbols"] == QUIET  # the check still lists every symbol with a fault
    assert "are blocked" not in check["message"]  # daily-price strategies still trade them
    assert check["message"].endswith(
        "while the market is open, that holds back only research and strategies that need every minute: "
        "COST, DIA, HD, PEP.")
    assert "4 of 10 symbols had quiet minutes" in details["outage_reason"]
    assert "blocked" not in details["outage_reason"]


def test_a_late_symbol_is_named_as_blocked_and_a_quiet_one_is_not():
    late = {**INCOMPLETE, "status": "stale", "execution_status": "stale", "failure_class": "stale_data"}
    statuses = {symbol: dict(CLOSED) for symbol in SYMBOLS} | {"JPM": late, "PEP": dict(INCOMPLETE)}
    check = _feed_check(statuses)
    assert "only those symbols are blocked: JPM." in check["message"]
    assert check["message"].endswith("every minute: PEP.")
    assert check["details"]["outage_reason"].startswith(
        "1 of 10 symbols unavailable; only those symbols are blocked; 1 of 10 symbols had quiet minutes")


def test_a_gap_in_a_symbol_outside_the_execution_list_is_not_called_blocked():
    """The slow book's SGOV is on the minute feed but is not an execution symbol; its orders ignore an earlier gap."""
    statuses = {symbol: dict(CLOSED) for symbol in SYMBOLS} | {"SGOV": dict(INCOMPLETE)}
    check = _feed_check(statuses, outside=["SGOV"])
    assert check["status"] == "warning" and check["details"]["quiet_symbols"] == []  # the outage rule ignores it
    assert "are blocked" not in check["message"] and check["message"].endswith("every minute: SGOV.")


def test_the_same_share_of_stale_symbols_still_blocks_everything():
    stale = {**INCOMPLETE, "status": "stale", "execution_status": "stale", "failure_class": "stale_data"}
    check = _feed_check({symbol: dict(stale if symbol in QUIET else CLOSED) for symbol in SYMBOLS})
    assert check["status"] == "blocked" and check["details"]["outage_scope"] == "broad"
    assert check["details"]["quiet_symbols"] == []


def test_quiet_symbols_block_everything_when_an_index_feed_is_also_incomplete():
    check = _feed_check({symbol: dict(INCOMPLETE if symbol in QUIET + ["SPY"] else CLOSED) for symbol in SYMBOLS})
    assert check["status"] == "blocked" and check["details"]["outage_scope"] == "broad"


def test_an_incomplete_symbol_without_a_verified_current_bar_is_not_quiet():
    unverified = {**INCOMPLETE, "entitlement_state": "unverified"}
    check = _feed_check({symbol: dict(unverified if symbol in QUIET else CLOSED) for symbol in SYMBOLS})
    assert check["status"] == "blocked" and check["details"]["quiet_symbols"] == []


def test_a_new_app_lists_every_check_and_may_not_trade():
    """A check that drops out of the list can no longer stop a trading cycle started by hand."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    try:
        snapshot = readiness.readiness_snapshot(db)
    finally:
        db.close()
        engine.dispose()
    checks = {check["name"]: check["status"] for check in snapshot["checks"]}
    assert set(checks) == {
        "Market data", "Intraday feed", "Model freshness", "Broker safety", "Complete accounting", "Paper execution policy",
        "Recovery state", "Risk state", "Strategy availability", "Critical notifications", "Scheduler health"}
    assert checks["Paper execution policy"] == checks["Recovery state"] == "blocked"
    assert snapshot["paper_trading_allowed"] is False


def _verdict(*, daily=None, broker=None, recovery="not_required", kill_switch=False, risk_alerts=(), model_age=1,
             strategy="paper_trading_active", notices=(), scheduler=True):
    """The whole report for an app where everything is in order, except what the caller changes."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    good = {"error": None, "latest_date": date.today(), "latest_source": "yfinance"}
    trading = {"paper_trading_enabled": True, "live_trading_blocked": True, "message": "ok",
               "accounting": {"ready": True, "reason": "ok"}, "paper_execution": {"ready": True}} | (broker or {})
    now = datetime.now(UTC).replace(tzinfo=None)
    try:
        db.add_all([Asset(symbol=symbol, asset_type="stock", is_active=True) for symbol in SYMBOLS])
        db.add(RiskRule(name="rule", is_active=True, value={"kill_switch_enabled": kill_switch}))
        db.add(Strategy(name="One", strategy_type="rsi", parameters={}, is_active=True,
                        current_status=strategy))
        db.add(ModelPrediction(symbol="SPY", prediction_date=date.today(), horizon_days=5, probability_up=0.5,
                               probability_down=0.5, expected_return=0, source="yfinance", features={},
                               probabilities_by_model={}, created_at=now - timedelta(hours=model_age)))
        db.add_all([Notification(title="t", message="m", created_at=now - timedelta(hours=hours), status=status,
                                 category=category, severity=severity, source=source)
                    for category, severity, source, status, hours in notices])
        db.commit()
        with patch.object(readiness, "daily_history_checks", return_value={
                 symbol: good | (daily or {}).get(symbol, {}) for symbol in SYMBOLS}), \
             patch.object(readiness, "feed_statuses", return_value={symbol: dict(CLOSED) for symbol in SYMBOLS}), \
             patch.object(readiness, "never_ingested_symbols", return_value=set()), \
             patch.object(readiness, "intraday_symbols", return_value=frozenset(SYMBOLS)), \
             patch.object(settings, "paper_execution_symbols", SYMBOLS), \
             patch.object(readiness, "stock_paper_broker_status", return_value=trading), \
             patch.object(readiness, "portfolio_risk_snapshot", return_value={"alerts": list(risk_alerts)}), \
             patch.object(readiness, "_scheduler_health", return_value={"healthy": scheduler}), \
             patch("app.services.stock_recovery.recovery_status", return_value={"status": recovery}), \
             patch("app.services.live_safety.evaluate_live_safety", return_value={}):
            snapshot = readiness.readiness_snapshot(db)
    finally:
        db.close()
        engine.dispose()
    return snapshot, {check["name"]: check["status"] for check in snapshot["checks"] if check["status"] != "ready"}


OLD, JOB = date.today() - timedelta(days=8), "scheduled_job"


@pytest.mark.parametrize("changed,not_ready,allowed", [
    ({}, {}, True),
    ({"daily": {"PEP": {"latest_date": OLD}}}, {"Market data": "warning"}, True),
    ({"daily": {"PEP": {"latest_date": OLD + timedelta(days=1)}}}, {}, True),
    ({"daily": {"PEP": {"latest_source": "unknown"}}}, {"Market data": "warning"}, True),
    ({"daily": {"SPY": {"latest_date": OLD}}}, {"Market data": "blocked"}, False),
    ({"model_age": 47}, {}, True),
    ({"model_age": 24 * 7}, {"Model freshness": "warning"}, False),
    ({"broker": {"paper_trading_enabled": False}}, {"Broker safety": "blocked"}, False),
    ({"broker": {"live_trading_blocked": False}}, {"Broker safety": "blocked"}, False),
    ({"broker": {"accounting": {"ready": False, "reason": "no"}}}, {"Complete accounting": "warning"}, True),
    ({"broker": {"paper_execution": {"ready": False}}}, {"Paper execution policy": "blocked"}, False),
    ({"recovery": "resumable"}, {}, True),
    ({"recovery": "revalidation_required"}, {"Recovery state": "blocked"}, False),
    ({"kill_switch": True}, {"Risk state": "blocked"}, False),
    ({"risk_alerts": [{"severity": "breach"}]}, {"Risk state": "blocked"}, False),
    ({"risk_alerts": [{"severity": "warning"}]}, {}, True),
    ({"strategy": "retired"}, {"Strategy availability": "warning"}, False),
    ({"scheduler": False}, {"Scheduler health": "blocked"}, False),
    ({"notices": [("monitoring", "critical", "x", "open", 50)]}, {"Critical notifications": "blocked"}, False),
    ({"notices": [("monitoring", "critical", "x", "resolved", 1)]}, {}, True),
    ({"notices": [(JOB, "warning", "x", "open", 23)]}, {"Scheduler health": "blocked"}, False),
    ({"notices": [(JOB, "warning", "x", "open", 25), (JOB, "warning", "x", "resolved", 1)]}, {}, True),
])
def test_one_thing_out_of_order_gives_the_right_answer(changed, not_ready, allowed):
    """One fault at a time: the report names it, and only a harmless one still lets a cycle start by hand."""
    snapshot, found = _verdict(**changed)
    assert found == not_ready
    assert snapshot["paper_trading_allowed"] is allowed
    worst = set(not_ready.values())
    assert snapshot["overall_status"] == ("blocked" if "blocked" in worst else "warning" if worst else "ready")
    assert snapshot["summary"] == {status: list(not_ready.values()).count(status) for status in ("warning", "blocked")} | {
        "ready": 11 - len(not_ready)}
