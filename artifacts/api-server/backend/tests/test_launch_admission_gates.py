"""The check in front of every automatic order, with one thing wrong at a time.

Nearly every other test replaces it by a stand-in that says yes. With "pass" and
"fail" swapped for the kill switch, a critical alert or the record chain, the
whole suite stayed green.
"""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import (
    Notification,
    RiskRule,
    StockPaperRecoveryEvent,
    StockPaperRecoveryState,
)
from app.services import stock_learning_cycle as cycle

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
LATE = timedelta(minutes=10, seconds=1)          # just over the heartbeat limit
GATES = {"broker_qualification", "paper_venue_qualification", "risk_state", "recovery_state", "notifications", "audit_chain"}


class World:
    """A day on which the bot may trade."""

    def __init__(self, db):
        self.db = db
        self.rule = RiskRule(name="limits", value={"paper_only": True, "kill_switch_enabled": False})
        self.recovery = StockPaperRecoveryState(
            id=1, status="armed", flatten_policy="none", updated_by="test", accounting_review_required=False,
            last_monitor_heartbeat_at=NOW - timedelta(minutes=9), last_watchdog_heartbeat_at=NOW - timedelta(minutes=9))
        db.add_all([self.rule, self.recovery])
        db.commit()
        self.venue = {"ready_for_paper_admission": True}
        self.broker = {"paper_broker": "alpaca_paper", "live_trading_blocked": True, "paper_execution": {"ready": True},
                       "accounting": {"ready": False, "provider_evidence_complete": None, "venue_qualification": self.venue}}
        self.risk_alerts = []
        self.chain = {"status": "clear"}

    def rules(self, **changed):
        self.rule.value = {**self.rule.value, **changed}

    def alert(self, **changed):
        self.db.add(Notification(**{"category": "stock_monitoring", "severity": "critical", "status": "open", "source": "monitor",
                                    "title": "t", "message": "m", "payload": {}, **changed}))

    def warming_up(self):
        self.db.add(StockPaperRecoveryEvent(
            action="restart_grace", status="opened", actor="stock_restart_grace", reason="restart", event_sha256="0" * 64,
            payload={"boot_id": "b", "anchor": (NOW - timedelta(minutes=1)).isoformat(),
                     "grace_until": (NOW + timedelta(minutes=4)).isoformat()}))

    def gates(self):
        self.db.commit()
        with patch.object(cycle, "stock_paper_broker_status", return_value=self.broker), \
             patch.object(cycle, "portfolio_risk_snapshot", return_value={"alerts": self.risk_alerts}), \
             patch.object(cycle, "_audit_chain_check", return_value=self.chain):
            return cycle.evaluate_launch_admission_prerequisites(self.db, now=NOW)


@pytest.fixture()
def world():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield World(session)
    engine.dispose()


def _raise(*_args, **_kwargs):
    raise RuntimeError("cannot be read")


@pytest.mark.parametrize("still_fine", [
    lambda w: None,
    lambda w: setattr(w.recovery, "status", "resumable"),
    lambda w: w.risk_alerts.append({"severity": "warning"}),
    lambda w: w.alert(severity="warning"),
    lambda w: w.alert(status="resolved"),
    lambda w: w.alert(category="deployment_monitor"),
])
def test_a_healthy_day_may_trade(world, still_fine):
    still_fine(world)
    gates = world.gates()
    assert set(gates) == GATES
    assert {name: gate for name, gate in gates.items() if gate["status"] != "pass" or "reason" in gate} == {}
    assert cycle.classify_launch_prerequisites(gates)[0] == "ready"


WRONG = {
    "kill switch": ("risk_state", lambda w: w.rules(kill_switch_enabled=True)),
    "no risk rule": ("risk_state", lambda w: w.db.delete(w.rule)),
    "risk rule switched off": ("risk_state", lambda w: setattr(w.rule, "is_active", False)),
    "not paper only": ("risk_state", lambda w: w.rules(paper_only=False)),
    "a risk limit is broken": ("risk_state", lambda w: w.risk_alerts.append({"severity": "breach"})),
    "paused": ("recovery_state", lambda w: setattr(w.recovery, "status", "paused")),
    "cooling down": ("recovery_state", lambda w: setattr(w.recovery, "status", "cooldown")),
    "waiting for a resume": ("recovery_state", lambda w: setattr(w.recovery, "status", "revalidation_required")),
    "books need a review": ("recovery_state", lambda w: setattr(w.recovery, "accounting_review_required", True)),
    "monitor silent": ("recovery_state", lambda w: setattr(w.recovery, "last_monitor_heartbeat_at", NOW - LATE)),
    "monitor never ran": ("recovery_state", lambda w: setattr(w.recovery, "last_monitor_heartbeat_at", None)),
    "monitor in the future": ("recovery_state", lambda w: setattr(w.recovery, "last_monitor_heartbeat_at", NOW + LATE)),
    "watchdog silent": ("recovery_state", lambda w: setattr(w.recovery, "last_watchdog_heartbeat_at", NOW - LATE)),
    "watchdog never ran": ("recovery_state", lambda w: setattr(w.recovery, "last_watchdog_heartbeat_at", None)),
    "watchdog in the future": ("recovery_state", lambda w: setattr(w.recovery, "last_watchdog_heartbeat_at", NOW + LATE)),
    "just restarted": ("recovery_state", World.warming_up),
    "recovery never set up": ("recovery_state", lambda w: w.db.delete(w.recovery)),
    "critical alert": ("notifications", World.alert),
    "critical alert, only seen": ("notifications", lambda w: w.alert(status="acknowledged")),
    "records were changed": ("audit_chain", lambda w: w.chain.update(status="breach")),
    "records cannot be checked": ("audit_chain", lambda w: w.chain.update(status="unknown")),
}


@pytest.mark.parametrize("name", WRONG)
def test_one_thing_wrong_stops_automatic_orders(world, name):
    gate, spoil = WRONG[name]
    spoil(world)
    gates = world.gates()
    assert [key for key, value in gates.items() if value["status"] != "pass"] == [gate]
    assert gates[gate]["reason"]                    # the owner is told why
    assert cycle.classify_launch_prerequisites(gates)[0] in {"blocked", "unknown"}


@pytest.mark.parametrize("spoil, stopped", [
    (lambda w: w.venue.update(ready_for_paper_admission=False), {"broker_qualification", "paper_venue_qualification"}),
    (lambda w: w.venue.update(ready_for_paper_admission=None), {"broker_qualification", "paper_venue_qualification"}),
    (lambda w: w.broker["paper_execution"].update(ready=False), {"broker_qualification"}),
    (lambda w: w.broker.pop("paper_execution"), {"broker_qualification"}),
    (lambda w: w.broker["accounting"].update(provider_evidence_complete=False), {"broker_qualification"}),
])
def test_an_account_that_was_not_approved_sends_nothing(world, spoil, stopped):
    spoil(world)
    gates = world.gates()
    assert {key for key, value in gates.items() if value["status"] != "pass"} == stopped
    assert all(gates[key]["reason"] for key in stopped)


@pytest.mark.parametrize("unreadable, gate", [
    ("stock_paper_broker_status", "broker_qualification"), ("portfolio_risk_snapshot", "risk_state"),
    ("_utc", "recovery_state"), ("_audit_chain_check", "audit_chain"),
])
def test_what_cannot_be_read_stops_automatic_orders(world, unreadable, gate):
    world.db.commit()
    with patch.object(cycle, "stock_paper_broker_status", return_value=world.broker), \
         patch.object(cycle, "portfolio_risk_snapshot", return_value={"alerts": []}), \
         patch.object(cycle, "_audit_chain_check", return_value=world.chain), \
         patch.object(cycle, unreadable, _raise):
        found = cycle.evaluate_launch_admission_prerequisites(world.db, now=NOW)
    assert {key for key, value in found.items() if value["status"] != "pass"} == {gate}
    assert found[gate]["status"] == "unknown" and "RuntimeError" in found[gate]["reason"]
