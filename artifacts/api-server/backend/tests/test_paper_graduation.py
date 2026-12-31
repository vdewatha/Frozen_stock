"""A graduation package passes only when every check is clean: one clean case, then one fault at a time.

Each test starts from complete evidence, which has no blockers, so a check that
is dropped or turned round shows up as a missing or an extra blocker.
"""
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import (
    AuditLog, Notification, StockMonitoringSnapshot, StockPaperAccuracyReport, StockPaperGraduationPackage,
    StockPaperPromotionReadinessReport, StockPaperRecoveryState, StockPaperTrial,
)
from app.models.stock_paper import StockPaperAccount, StockPaperOrder
from app.services import stock_paper_graduation as graduation
from app.services.stock_forward_trial import POLICY

NOW = datetime(2026, 12, 1, 21, tzinfo=UTC)
TRIAL = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def readiness_report(db, trial_id=TRIAL, digest="a", **changes):
    window = {"complete": True, "elapsed_regular_sessions": 20}
    row = StockPaperPromotionReadinessReport(**{
        "trial_id": trial_id, "report_hash": digest * 64, "decision": "pass", "report_version": 1,
        "gates": {"costs": {"status": "pass"}, "sessions": {"status": "pass"}}, "lineage": {}, "policy": dict(POLICY),
        "evidence": {"session_evidence": {"window": window, "sessions": [{"n": n} for n in range(20)]}},
    } | changes)
    db.add(row)
    db.flush()
    return row


def accuracy_report(trial_id=TRIAL, digest="c", as_of=NOW, **changes):
    evidence = {"data_health": {"status": "verified"}, "drift": {"status": "stable"},
                "cost_aware": {"costs_known": True}}
    return StockPaperAccuracyReport(**{
        "trial_id": trial_id, "as_of": as_of, "classification": "sufficient", "report_hash": digest * 64,
        "lineage": {}, "evidence": evidence} | changes)


def monitoring(status="clear", at=NOW):
    return StockMonitoringSnapshot(monitor_key="m", status=status, generated_at=at, checks=[], actions=[], source="t")


def soak_report(readiness):
    return {
        "report_type": "bounded_autonomous_paper_soak", "schema_version": 1,
        "interruptions": [{"name": name, "status": "recovered", "evidence": {"recovery_event_ids": [1],
                                                                            "audit_log_ids": [2]}}
                          for name in ("feed", "ledger", "worker", "beat_lease", "redis")],
        "checks": {"interruption_matrix": {"complete": True}, "duplicate_lineage": {"cycles": True},
                   "all_cycle_stages_observed": {"train": True}},
        "forward_evidence": {"complete": True},
        "readiness": {"ready_for_continued_paper_operation": True, "live_trading_ready": False,
                      "profitability_claim": False},
        "lineage": {"readiness_reports": [{"id": readiness.id, "trial_id": readiness.trial_id,
                                           "report_hash": readiness.report_hash, "paper_only": True,
                                           "live_authorized": False}]},
    }


@pytest.fixture
def clean(db):
    """Everything a graduation needs, with nothing wrong."""
    trial = StockPaperTrial(id=TRIAL, binding_id=1, actor="t", status="completed", policy=dict(POLICY), lineage={})
    db.add(trial)
    db.flush()
    readiness = readiness_report(db)
    db.add_all([
        accuracy_report(), monitoring(), StockPaperRecoveryState(id=1, status="armed"),
        StockPaperAccount(broker="alpaca_paper", broker_account_id="a", cash=Decimal(1), buying_power=Decimal(1),
                          equity=Decimal(1), status="reconciled", costs_known=True, accounting_verified=True,
                          reconciliation_required=False, unexplained_residual=False, raw_payload={}),
        # Neither of these is a reason to hold a package.
        Notification(category="x", severity="warning", status="open", source="t", title="minor"),
        Notification(category="x", severity="critical", status="resolved", source="t", title="dealt with"),
        StockPaperOrder(account_id=1, client_order_id="settled", symbol="SPY", side="buy", quantity=Decimal(1),
                        status="filled", source="test"),
    ])
    db.commit()
    return trial, readiness, soak_report(readiness)


def build(db, clean):
    trial, readiness, soak = clean
    evidence, blockers, accuracy = graduation.build_graduation_evidence(
        db, trial=trial, readiness=readiness, soak_report=soak, soak_report_name="s.json", soak_report_hash="h")
    return evidence, {f"{row['category']}:{row['key']}" for row in blockers}, accuracy


def test_complete_evidence_has_no_blockers_and_claims_nothing_about_live_trading(db, clean):
    evidence, blockers, accuracy = build(db, clean)
    assert blockers == set() and accuracy.trial_id == TRIAL
    assert evidence["paper_only"] is True
    assert (evidence["live_authorized"], evidence["live_orders_allowed"], evidence["profitability_claim"]) == (
        False, False, False)


def _set(table, **values):
    def change(db, clean):
        row = db.query(table).order_by(table.id).first()
        for name, value in values.items():
            setattr(row, name, value)
    return change


def _evidence(key, value):
    def change(db, clean):
        row = db.query(StockPaperAccuracyReport).one()
        row.evidence = row.evidence | {key: value}
    return change


def _window(**values):
    def change(db, clean):
        report = deepcopy(clean[1].evidence)
        report["session_evidence"]["window"] |= values
        clean[1].evidence = report
    return change


def _drop_a_session(db, clean):
    report = deepcopy(clean[1].evidence)
    report["session_evidence"]["sessions"].pop()
    clean[1].evidence = report


def _soak(path, value):
    def change(db, clean):
        node = clean[2]
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return change


def _delete(table):
    return lambda db, clean: db.query(table).delete()


def _add(make):
    return lambda db, clean: db.add(make())


FAULTS = [
    ("campaign:frozen_policy", lambda db, clean: setattr(clean[0], "policy", dict(POLICY) | {"regular_sessions": 19})),
    ("campaign:readiness_decision", lambda db, clean: setattr(clean[1], "decision", "unknown")),
    ("campaign:readiness.costs", lambda db, clean: setattr(
        clean[1], "gates", {"costs": {"status": "fail"}, "sessions": {"status": "pass"}})),
    ("campaign:readiness.costs", lambda db, clean: setattr(
        clean[1], "gates", {"costs": None, "sessions": {"status": "pass"}})),
    ("campaign:frozen_window", _window(complete=False)),
    ("campaign:frozen_window", _window(complete=None)),
    ("campaign:frozen_window", _window(elapsed_regular_sessions=21)),
    ("campaign:frozen_window", _drop_a_session),
    ("model:point_in_time_accuracy", lambda db, clean: setattr(
        db.query(StockPaperAccuracyReport).one(), "trial_id", "another-trial")),
    ("model:accuracy_classification", _set(StockPaperAccuracyReport, classification="insufficient")),
    ("model:data_health", _evidence("data_health", {"status": "unknown"})),
    ("model:drift", _evidence("drift", None)),
    ("accounting:accuracy_costs", _evidence("cost_aware", {"costs_known": "yes"})),
    ("accounting:paper_account", _delete(StockPaperAccount)),
    ("accounting:ledger_reconciliation", _set(StockPaperAccount, status="halted")),
    ("accounting:ledger_reconciliation", _set(StockPaperAccount, accounting_verified=False)),
    ("accounting:ledger_reconciliation", _set(StockPaperAccount, reconciliation_required=True)),
    ("accounting:ledger_reconciliation", _set(StockPaperAccount, unexplained_residual=True)),
    ("accounting:broker_costs", _set(StockPaperAccount, costs_known=False)),
    ("accounting:uncertain_orders", _set(StockPaperOrder, uncertain_submission=True)),
    ("safety:recovery_state", _delete(StockPaperRecoveryState)),
    ("safety:recovery_state", _set(StockPaperRecoveryState, status="cooldown")),
    ("safety:recovery_state", _set(StockPaperRecoveryState, accounting_review_required=True)),
    ("safety:monitoring", _delete(StockMonitoringSnapshot)),
    ("safety:monitoring", _add(lambda: monitoring("critical", NOW + timedelta(minutes=5)))),
    ("safety:critical_notifications", _add(
        lambda: Notification(category="x", severity="critical", status="open", source="t", title="open"))),
    ("interruption:soak_contract", _soak(["schema_version"], 2)),
    ("interruption:soak_contract", _soak(["report_type"], "other")),
    ("interruption:controlled_matrix", _soak(["checks", "interruption_matrix", "complete"], False)),
    ("interruption:controlled_matrix", lambda db, clean: clean[2]["interruptions"].pop()),
    ("interruption:feed_evidence", _soak(["interruptions", 0, "evidence", "recovery_event_ids"], [])),
    ("interruption:feed_evidence", _soak(["interruptions", 0, "evidence", "audit_log_ids"], [])),
    ("campaign:duplicate_lineage", _soak(["checks", "duplicate_lineage"], {"cycles": True, "models": False})),
    ("campaign:duplicate_lineage", _soak(["checks", "duplicate_lineage"], {})),
    ("campaign:cycle_stages", _soak(["checks", "all_cycle_stages_observed"], {"train": True, "trade": False})),
    ("campaign:cycle_stages", _soak(["checks", "all_cycle_stages_observed"], {})),
    ("campaign:soak_forward_evidence", _soak(["forward_evidence", "complete"], False)),
    ("safety:continued_paper_readiness", _soak(["readiness", "ready_for_continued_paper_operation"], False)),
    ("safety:soak_safety_contract", _soak(["readiness", "live_trading_ready"], True)),
    ("safety:soak_safety_contract", _soak(["readiness", "profitability_claim"], None)),
    *[("campaign:soak_report_link", _soak(["lineage", "readiness_reports", 0, key], value)) for key, value in (
        ("id", 999), ("trial_id", "x"), ("report_hash", "x"), ("paper_only", False), ("live_authorized", True))],
]


@pytest.mark.parametrize("blocker,fault", FAULTS, ids=[f"{n}-{key}" for n, (key, _) in enumerate(FAULTS)])
def test_each_fault_alone_blocks_the_package(db, clean, blocker, fault):
    fault(db, clean)
    db.flush()
    assert build(db, clean)[1] == {blocker}


def test_a_missing_soak_report_blocks(db, clean):
    assert build(db, (clean[0], clean[1], None))[1] == {"interruption:soak_report"}


def test_only_this_trials_newest_accuracy_report_counts(db, clean):
    db.add_all([
        StockPaperTrial(id="other", binding_id=2, actor="t", status="completed", policy={}, lineage={}),
        accuracy_report("other", "d", NOW + timedelta(days=9), classification="insufficient"),
        accuracy_report(digest="e", as_of=NOW - timedelta(days=9), classification="insufficient"),
    ])
    db.flush()
    assert build(db, clean)[1] == set()


def review(db, clean, decision="approved", reason="all clear", **changes):
    trial, readiness, soak = clean
    return graduation.create_graduation_package(db, **{
        "trial_id": trial.id, "readiness_report_id": readiness.id, "decision": decision, "reason": reason,
        "actor": "operator:t", "authorization": {"role": "operator"}, "soak_report": soak,
        "soak_report_name": "s.json", "soak_report_hash": "h"} | changes)


def test_an_approved_package_says_it_is_paper_only_everywhere(db, clean):
    package = review(db, clean, reason=" ok. ")
    row = db.query(StockPaperGraduationPackage).one()
    audit = db.query(AuditLog).filter_by(action="paper_graduation_approved").one()
    for where in (package, package["evidence"], audit.payload):
        assert (where["paper_only"], where["live_authorized"]) == (True, False)
    assert package["live_orders_allowed"] is False and package["blockers"] == []
    assert (row.paper_only, row.live_authorized, row.reviewer_reason) == (True, False, "ok.")
    # The same review again returns the stored package; the list leaves the evidence out.
    assert review(db, clean, reason=" ok. ")["id"] == package["id"]
    assert db.query(StockPaperGraduationPackage).count() == 1
    listed, = graduation.graduation_package_history(db, TRIAL)
    assert listed["evidence"] is None and listed["id"] == package["id"]


def test_a_refused_approval_is_recorded_as_paper_only_and_stores_nothing(db, clean):
    _set(StockPaperAccount, status="halted")(db, clean)
    with pytest.raises(graduation.PaperGraduationBlocked):
        review(db, clean)
    audit = db.query(AuditLog).filter_by(action="graduation_approval_denied").one()
    assert (audit.payload["paper_only"], audit.payload["live_authorized"]) == (True, False)
    assert db.query(StockPaperGraduationPackage).count() == 0


def test_a_review_needs_a_reason_and_this_trials_report(db, clean):
    with pytest.raises(graduation.PaperGraduationError, match="reason"):
        review(db, clean, reason=" ok ")
    with pytest.raises(graduation.PaperGraduationError, match="report not found"):
        review(db, clean, readiness_report_id=999)
    db.add(StockPaperTrial(id="other", binding_id=2, actor="t", status="completed", policy={}, lineage={}))
    db.flush()
    with pytest.raises(graduation.PaperGraduationError, match="report not found"):
        review(db, clean, trial_id="other")


def test_the_automatic_review_reads_the_newest_soak_report_and_newest_trials_first(db, clean, monkeypatch, tmp_path):
    trial, readiness, soak = clean
    monkeypatch.setattr(graduation, "REPORTS_ROOT", tmp_path)
    (tmp_path / "autonomous-paper-soak-1.json").write_text("{}")
    (tmp_path / "autonomous-paper-soak-2.json").write_text(json.dumps(soak))
    for number, decision in ((2, "pass"), (3, "unknown")):
        db.add(StockPaperTrial(id=f"trial-{number}", binding_id=number, actor="t", status="completed",
                               policy=dict(POLICY), lineage={}))
        db.flush()
        readiness_report(db, f"trial-{number}", str(number), decision=decision)
    loads = []
    load = graduation._load_soak_report
    monkeypatch.setattr(graduation, "_load_soak_report", lambda name: loads.append(name) or load(name))

    # The newest report is not passing and the next has no evidence of its own; neither is approved.
    first = graduation.auto_review_graduation_packages(db, limit=2)
    assert first["approved"] == [] and [row["trial_id"] for row in first["held_for_human"]] == ["trial-2"]

    result = graduation.auto_review_graduation_packages(db)
    assert [row["trial_id"] for row in result["approved"]] == [TRIAL]
    assert result["live_authorized"] is False and loads == [None, None]  # read once a run, not once a trial
    row = db.query(StockPaperGraduationPackage).one()
    assert (row.paper_only, row.live_authorized, row.authorization["live_authorized"]) == (True, False, False)
    assert row.evidence["soak_report"]["name"] == "autonomous-paper-soak-2.json"


def test_the_package_hash_ignores_key_order_and_refuses_values_json_cannot_hold():
    assert graduation._hash({"a": 1, "b": 2}) == graduation._hash({"b": 2, "a": 1})
    with pytest.raises(ValueError):
        graduation._hash({"a": float("nan")})
