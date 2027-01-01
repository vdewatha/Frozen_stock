"""The gate in front of real money: one thing wrong at a time, and it stays shut (1 January deliberate-mistake run)."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pytest

from app.core.config import settings
from app.models import (
    AuditLog, LiveSafetyEvent, LiveSafetyState, StockDatasetSnapshot, StockModelRegistry, StockPaperBindingState, StockPaperModelBinding,
)
from app.services import live_safety as gate
from app.services.live_safety import LiveSafetyError, evaluate_live_safety, live_order_decision, transition_live_safety
from tests.test_live_safety_contract import _db

NOW = datetime(2027, 1, 4, 16, 0, tzinfo=timezone.utc)
GATES = ("_environment_gate", "_approval_gate", "_broker_account_gate", "_current_data_gate", "_monitoring_gate", "_recovery_gate", "_lineage_gate",
         "_recovery_control_gate")


@pytest.fixture()
def db():
    session = _db()
    yield session
    session.close()


class AllPass(ExitStack):
    """Every gate open, but for the one named."""

    def __init__(self, closed=None, pilot="active", launch="pass"):
        super().__init__()
        for name in GATES:
            self.enter_context(patch.object(gate, name, return_value={"status": "fail" if name == closed else "pass"}))
        row = SimpleNamespace(status=pilot, model_run_id="run", launch_checklist={})
        self.enter_context(patch("app.services.live_pilot.ensure_live_pilot", return_value=row))
        self.enter_context(patch("app.services.live_pilot.evaluate_live_pilot_launch", return_value={"status": launch}))


def _mode(db, mode):
    state = gate.ensure_live_safety_state(db)
    state.mode = mode
    db.flush()
    return state


# ------------------------------------------------------------------ the decision itself

@pytest.mark.parametrize("mode,status,orders", [
    ("research", "blocked", False), ("paper", "blocked", False), ("shadow", "blocked", False), ("emergency-stop", "blocked", False),
    ("canary-live", "ready", False), ("approved-live", "ready", True)])
def test_real_orders_need_the_last_mode_and_every_gate(db, mode, status, orders):
    _mode(db, mode)
    with AllPass():
        said = live_order_decision(db)
    assert (said["status"], said["live_orders_allowed"], said["live_authorized"], said["paper_only"]) == (status, orders, orders, not orders)
    assert ("reason" in said) is not orders


@pytest.mark.parametrize("case", [*({"closed": name} for name in GATES), {"pilot": "paused"}, {"launch": "fail"}])
def test_any_single_closed_gate_keeps_real_orders_out(db, case):
    _mode(db, "approved-live")
    with AllPass(**case):
        said = evaluate_live_safety(db)
    assert said["status"] == "blocked" and not said["live_orders_allowed"] and not said["live_authorized"] and said["paper_only"] is True


# ------------------------------------------------------------------------- each gate

def _environment(**wrong):
    values = {"allow": True, "environment": "approved-live", "broker": "alpaca_live", "keys": True} | wrong
    with patch.object(settings, "allow_live_trading", values["allow"]), patch.object(settings, "environment", values["environment"]), \
         patch.object(settings, "live_environment_name", "approved-live"), patch.object(settings, "live_broker_name", values["broker"]), \
         patch.object(type(settings), "live_credentials_configured", new_callable=PropertyMock, return_value=values["keys"]):
        return gate._environment_gate()["status"]


def test_the_environment_needs_all_four_settings():
    assert _environment() == "pass"
    for wrong in ({"allow": False}, {"environment": "production"}, {"broker": " "}, {"keys": False}):
        assert _environment(**wrong) == "fail"


def test_an_approval_needs_a_name_and_a_time():
    def state(actor, at):
        return SimpleNamespace(approval_actor=actor, approval_at=at, secondary_approval_actor=None, secondary_approval_at=None)

    assert gate._approval_gate(state("owner", NOW))["status"] == "pass"
    for actor, at in ((None, NOW), ("owner", None), (None, None)):
        assert gate._approval_gate(state(actor, at))["status"] == "unknown"


def _account(**wrong):
    row = SimpleNamespace(**{"broker": "alpaca_live", "broker_account_id": "1", "environment": settings.live_environment_name, "status": "reconciled",
                             "reconciliation_required": False, "unexplained_residual": False, "halt_reason": None, "last_reconciled_at": NOW} | wrong)
    db = SimpleNamespace(query=lambda _model: SimpleNamespace(filter_by=lambda **_: SimpleNamespace(one_or_none=lambda: row)))
    return gate._broker_account_gate(db)["status"]


def test_the_account_must_be_settled_in_every_respect():
    assert _account() == "pass"
    for wrong in ({"environment": "production"}, {"status": "halted"}, {"reconciliation_required": True}, {"unexplained_residual": True},
                  {"halt_reason": "being read again"}):
        assert _account(**wrong) == "fail"


FEED = {"key": "data.freshness_provenance", "category": "data", "metric": "feed", "status": "clear"}


@pytest.mark.parametrize("checks,status,data,monitoring", [
    ([FEED], "clear", "pass", "pass"), ([], "clear", "fail", "fail"), ([FEED], "warning", "fail", "fail"),
    ([{"key": "risk.drawdown", "category": "risk", "status": "clear"}], "clear", "fail", "pass"),          # nothing was said about prices
    ([FEED, {"metric": "market_data_health", "status": "breach"}], "clear", "fail", "pass"),
    ([FEED, {"key": "x", "category": "Market_Data", "status": "warning"}], "clear", "fail", "pass"),
    ([FEED, {"key": "Intraday FEED", "status": "warning"}], "clear", "fail", "pass"),
])
def test_prices_and_monitoring_must_both_be_seen_to_be_fine(checks, status, data, monitoring):
    for moment in (NOW, NOW.replace(tzinfo=None)):
        row = SimpleNamespace(id=1, generated_at=moment, status=status, checks=checks)
        with patch.object(gate, "_latest_monitoring_snapshot", return_value=row):
            assert gate._current_data_gate(None, NOW)["status"] == data and gate._monitoring_gate(None, NOW)["status"] == monitoring
    with patch.object(gate, "_latest_monitoring_snapshot", return_value=None):
        assert gate._current_data_gate(None, NOW)["status"] == gate._monitoring_gate(None, NOW)["status"] == "unknown"


@pytest.mark.parametrize("wrong,status", [
    ({}, "pass"), ({"status": "resumable"}, "pass"), ({"status": "paused"}, "fail"), ({"accounting_review_required": True}, "fail")])
def test_recovery_must_be_armed_without_an_open_review(wrong, status):
    row = SimpleNamespace(**{"status": "armed", "accounting_review_required": False, "last_monitor_heartbeat_at": NOW.replace(tzinfo=None),
                             "last_watchdog_heartbeat_at": NOW} | wrong)
    assert gate._recovery_gate(SimpleNamespace(get=lambda *_: row), NOW)["status"] == status


def _lineage(*, lifecycle="champion", metadata=None, broken=None, **wrong):
    hashes = {"binding_sha256": "b", "manifest_sha256": "m", "dataset_sha256": "d"} | wrong
    binding = SimpleNamespace(id=1, model_run_id="run", snapshot_id="snap", binding_sha256=hashes["binding_sha256"])
    model = SimpleNamespace(run_id=wrong.get("run_id", "run"), snapshot_id=wrong.get("model_snapshot", "snap"), manifest_sha256=hashes["manifest_sha256"],
                            training_metadata={"live_eligible": True, "eligible_for_trading": True} if metadata is None else metadata)
    data = SimpleNamespace(snapshot_id=wrong.get("snapshot_id", "snap"), dataset_sha256=hashes["dataset_sha256"])
    rows = {StockPaperBindingState: SimpleNamespace(active_binding_id=1), StockPaperModelBinding: binding, StockModelRegistry: model, StockDatasetSnapshot: data}
    if wrong.get("absent"):
        rows[wrong["absent"]] = None
    jobs = "app.services.stock_training_jobs."
    with patch(jobs + "get_stock_model_lifecycle_state", return_value=lifecycle), patch(jobs + "_dataset_from_record", return_value=None), \
         patch(jobs + "validate_registered_stock_model", side_effect=broken):
        return gate._lineage_gate(SimpleNamespace(get=lambda kind, _key: rows[kind]))["status"]


def test_a_model_trades_real_money_only_when_every_paper_is_in_order():
    assert _lineage() == "pass" and _lineage(lifecycle="paper_canary") == "pass"
    for wrong in ({"lifecycle": "candidate"}, {"metadata": {"live_eligible": True}}, {"metadata": {"eligible_for_trading": True}},
                  {"metadata": {"live_eligible": "yes", "eligible_for_trading": True}}, {"metadata": []}, {"binding_sha256": ""}, {"manifest_sha256": ""},
                  {"dataset_sha256": ""}, {"run_id": "other"}, {"model_snapshot": "other"}, {"snapshot_id": "other"}, {"broken": ValueError("changed")}):
        assert _lineage(**wrong) == "fail", wrong
    for absent in (StockPaperBindingState, StockPaperModelBinding, StockModelRegistry, StockDatasetSnapshot):
        assert _lineage(absent=absent) == "unknown"


@pytest.mark.parametrize("mode,recovery,status", [
    ("shadow", {}, "pass"), ("emergency-stop", {}, "fail"), ("shadow", {"kill_switch": True}, "fail"),
    ("shadow", {"cooldown_until": (NOW + timedelta(seconds=1)).isoformat()}, "fail"), ("shadow", {"cooldown_until": NOW.isoformat()}, "pass"),
    ("shadow", {"cooldown_until": (NOW + timedelta(seconds=1)).replace(tzinfo=None).isoformat()}, "fail"), ("shadow", {"cooldown_until": "soon"}, "fail")])
def test_after_a_stop_the_gate_waits(mode, recovery, status):
    assert gate._recovery_control_gate(SimpleNamespace(mode=mode, gates={"_recovery": recovery}), NOW)["status"] == status


# --------------------------------------------------------------------- changing the mode

def _move(db, start, target, *, closed=None, **more):
    _mode(db, start)
    with AllPass(closed=closed):
        return transition_live_safety(db, **{"target_mode": target, "actor": "admin", "reason": "a good reason", **more})


PERSONS = {"approval_actor": "one", "secondary_approval_actor": "two"}


@pytest.mark.parametrize("start,target,more", [
    ("research", "canary-live", PERSONS), ("paper", "canary-live", PERSONS), ("emergency-stop", "canary-live", PERSONS),
    ("shadow", "canary-live", {}), ("shadow", "canary-live", PERSONS | {"closed": "_monitoring_gate"}),
    ("research", "approved-live", PERSONS), ("shadow", "approved-live", PERSONS), ("emergency-stop", "approved-live", PERSONS),
    ("canary-live", "approved-live", {"approval_actor": "one"}), ("canary-live", "approved-live", {"secondary_approval_actor": "two"}),
    ("canary-live", "approved-live", {"approval_actor": "one", "secondary_approval_actor": "one"}),
    ("canary-live", "approved-live", PERSONS | {"closed": "_lineage_gate"}),
    ("paper", "emergency-stop", {}), ("emergency-stop", "shadow", {}), ("emergency-stop", "research", {"evidence": {"note": "x"}}),
    ("paper", "paper", {})])
def test_a_step_that_is_not_allowed_changes_nothing_and_is_written_down(db, start, target, more):
    with pytest.raises(LiveSafetyError, match="denied"):
        _move(db, start, target, **more)
    assert db.get(LiveSafetyState, 1).mode == start
    event, log = db.query(LiveSafetyEvent).one(), db.query(AuditLog).one()
    assert (event.action, event.from_mode, event.to_mode) == ("transition_denied", start, target) and log.status == "blocked"


@pytest.mark.parametrize("start,target", [("shadow", "canary-live"), ("canary-live", "approved-live")])
def test_going_live_keeps_who_approved_and_leaving_it_forgets_them(db, start, target):
    _move(db, start, target, **PERSONS)
    state = db.get(LiveSafetyState, 1)
    both = target == "approved-live"
    assert state.mode == target and state.approval_actor == "one" and state.approval_at is not None
    assert (state.secondary_approval_actor, state.secondary_approval_at is not None) == (("two", True) if both else (None, False))
    assert state.gates["_recovery"]["kill_switch"] is False
    _move(db, target, "paper")
    assert (state.approval_actor, state.approval_at, state.secondary_approval_actor, state.secondary_approval_at) == (None, None, None, None)


def test_an_emergency_stop_locks_and_a_new_check_unlocks_but_keeps_the_wait(db):
    with patch.object(gate, "_now", return_value=NOW):
        _move(db, "approved-live", "emergency-stop")
        kept = dict(db.get(LiveSafetyState, 1).gates["_recovery"])
        assert kept["kill_switch"] is True and kept["cooldown_until"] == (NOW + gate.LIVE_RECOVERY_COOLDOWN).isoformat()
        _move(db, "emergency-stop", "shadow", evidence={"revalidation_digest": "a" * 64})
    now = db.get(LiveSafetyState, 1).gates["_recovery"]
    assert now["kill_switch"] is False and now["cooldown_until"] == kept["cooldown_until"] and now["revalidation_digest"] == "a" * 64


@pytest.mark.parametrize("target,reason", [("live", "a good reason"), ("paper", "ok"), ("paper", "  ok  ")])
def test_an_unknown_mode_or_no_reason_is_refused(db, target, reason):
    with pytest.raises(LiveSafetyError):
        transition_live_safety(db, target_mode=target, actor="admin", reason=reason)
    assert db.query(LiveSafetyEvent).count() == 0
