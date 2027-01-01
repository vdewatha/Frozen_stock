"""The automatic promotion check runs from start to finish.

From 2026-12-22 until this fix it stopped every time on a name that was never
set (``broker``), was recorded as "evaluation unavailable: NameError", and so
never reached a verdict, good or bad.
"""
from __future__ import annotations

from datetime import date
from unittest.mock import patch

import pytest

from app.models import (Notification, StockLearningCycle, StockModelLifecycleState, StockModelRegistry, StockPaperBindingState,
                        StockPaperPromotionDecision, StockPaperTrial)
from app.models.stock_paper import StockPaperAccount
from app.services import stock_learning_cycle as cycles
from app.services.stock_training_jobs import StockTrainingError
from tests.test_model_comparison_gate import _manifest
from tests.test_promotion_readiness_gates import _trial, db  # noqa: F401  shared passing trial

PASS = {"status": "pass"}
HOLDOUT = {**PASS, "evidence": {"final_holdout_evaluation_count": 1, "final_holdout_consumption": {"count": 1}}}
COMPARED = {**PASS, "evidence": {"gates": {
    "baseline": {**PASS, "evidence": {"gates": {"minimum_samples": PASS}}}, "incumbent": PASS}}}


@pytest.fixture()
def cycle(db):  # noqa: F811
    """A scheduled cycle whose model is the active paper canary and whose trial passed."""
    trial_id = _trial(db, status="completed")
    db.get(StockPaperAccount, 1).reconciliation_required = False
    db.add_all([
        StockPaperBindingState(id=1, active_binding_id=1, changed_by="t", reason="t"),
        StockModelLifecycleState(model_run_id="run", lifecycle_state="paper_canary", updated_by="t", reason="t"),
        StockLearningCycle(
            cycle_id="c" * 64, request_sha256="c" * 64, trigger="scheduled", status="running_forward_trial",
            stage="forward_trial", requested_by="t", symbols=["AAA", "BBB"], cutoff_date=date(2026, 11, 1), horizon_days=5,
            provider="x", seed=1, model_run_id="run", snapshot_id="snap", binding_id=1, trial_id=trial_id, gates={},
            evidence={}, last_reason="t")])
    db.commit()
    return "c" * 64


def _run(db, *, broker_ready=True, validation=HOLDOUT, monitor=PASS, comparison=COMPARED):  # noqa: F811
    handoff = {"status": "complete", "results": []}
    with patch.object(cycles, "run_scheduled_paper_trial_handoff_job", return_value=handoff), \
         patch.object(cycles, "stock_paper_broker_status", return_value={"paper_execution": {"ready": broker_ready}}), \
         patch.object(cycles, "active_paper_account", side_effect=lambda _db: db.get(StockPaperAccount, 1)), \
         patch.object(cycles, "_automatic_validation_gate", return_value=validation), \
         patch.object(cycles, "_automatic_monitor_gate", return_value=(monitor, None)), \
         patch.object(cycles, "_model_comparison_gate", return_value=comparison):
        (result,) = cycles.run_automatic_paper_promotion_job(db)["results"]
    return result, db.query(StockPaperPromotionDecision).order_by(StockPaperPromotionDecision.id.desc()).first()


def test_a_model_that_passes_every_check_is_promoted_on_paper_only(db, cycle):  # noqa: F811
    result, row = _run(db)
    assert {name: gate for name, gate in row.gates.items() if gate["status"] != "pass"} == {}
    assert (result["decision"], row.decision) == ("promoted", "promoted")
    assert row.paper_only is True and row.live_authorized is False
    assert db.get(StockLearningCycle, cycle).status == "promoted"
    assert db.query(StockModelLifecycleState).one().lifecycle_state == "champion"


@pytest.mark.parametrize("change,gate", [
    ({"broker_ready": False}, "paper_ledger"),
    ({"broker_ready": None}, "paper_ledger"),
    ({"monitor": {"status": "fail", "reason": "not clear"}}, "monitor_health"),
    ({"validation": {"status": "fail", "reason": "no proof"}}, "single_use_holdout"),
])
def test_one_failed_check_blocks_it_with_its_reason(db, cycle, change, gate):  # noqa: F811
    result, row = _run(db, **change)
    assert (result["decision"], row.decision) == ("blocked", "blocked") and row.gates[gate]["status"] == "fail"
    assert "unavailable" not in result["reason"] and row.reason == result["reason"]
    assert db.query(StockModelLifecycleState).one().lifecycle_state == "paper_canary"
    assert db.get(StockLearningCycle, cycle).status == "blocked"


def test_an_unfinished_trial_blocks_it(db, cycle):  # noqa: F811
    db.query(StockPaperTrial).one().status = "running"
    db.commit()
    result, row = _run(db)
    assert result["decision"] == "blocked" and row.gates["forward_trial"]["status"] == "unknown"


def test_a_model_worse_than_the_baseline_is_rejected(db, cycle):  # noqa: F811
    result, _ = _run(db, comparison={"status": "fail", "reason": "worse than the baseline"})
    assert result["decision"] == "rejected" and db.get(StockLearningCycle, cycle).status == "demoted"
    assert db.query(StockPaperBindingState).count() == 0


def test_a_review_by_a_person_reads_the_trial_too(db, cycle):  # noqa: F811
    """This stopped twice: ``_gate`` refused a passing trial's evidence, then the report's date could not be saved."""
    reviewed = cycles.review_learning_cycle(db, cycle, actor="t", reason="weekly review")
    db.commit()
    db.expire_all()
    assert reviewed.gates["forward_trial"]["status"] == "pass"
    assert reviewed.status == "blocked"  # its registered validation is incomplete in this test


@pytest.mark.parametrize("trial,status,decision", [
    ({"with_lot": False}, "running", "blocked"),                          # no entry yet: its risk is unknown, not bad
    ({"with_lot": False, "with_metric": False}, "running", "blocked"),    # just started: nothing measured at all
    ({"stop": "0.0201"}, "running", "rejected"),                          # a measured breach of the risk limit
])
def test_only_measured_risk_rejects_a_model_for_good(db, cycle, trial, status, decision):  # noqa: F811
    """A rejection removes the model from its trial, and this check runs every 15 minutes from the start."""
    db.get(StockModelRegistry, "run").training_metadata = _manifest()
    db.get(StockLearningCycle, cycle).trial_id = _trial(db, status=status, **trial)
    db.commit()
    outcome = cycles.run_automatic_paper_promotion_job(db)
    assert [row["decision"] for row in outcome["results"]] == [decision], outcome["results"]
    assert "unavailable" not in outcome["results"][0]["reason"]
    row = db.query(StockPaperPromotionDecision).one()
    assert row.gates["challenger_comparison"]["status"] == ("unknown" if decision == "blocked" else "fail")
    assert db.query(StockPaperBindingState).count() == (1 if decision == "blocked" else 0)
    assert db.query(StockModelLifecycleState).one().lifecycle_state == ("paper_canary" if decision == "blocked" else "demoted")


def test_the_cycle_follows_its_trial_to_the_promotion_check(db, cycle):  # noqa: F811
    row = db.get(StockLearningCycle, cycle)
    trial = db.get(StockPaperTrial, row.trial_id)
    for status, expected in (("running", ("forward_trial", "running_forward_trial")), ("paused", ("preflight", "awaiting_preflight")),
                             ("completed", ("promotion", "awaiting_forward_evidence"))):
        trial.status = status
        assert cycles.sync_cycle_from_trial(db, trial.id, report_id=7) is row
        db.commit()
        assert (row.stage, row.status) == expected and row.evidence["forward_report"]["report_id"] == 7
    assert cycles.sync_cycle_from_trial(db, "another-trial") is None


def test_a_person_can_promote_and_demote_only_after_a_review(db, cycle):  # noqa: F811
    act = lambda action: cycles.cycle_action(db, cycle, action=action, actor="t", reason="checked")  # noqa: E731
    with pytest.raises(cycles.StockTrainingError, match="must pass operator review"):
        act("promote")
    db.get(StockLearningCycle, cycle).status = "operator_review"
    for action, state, status in (("promote", "champion", "complete"), ("demote", "demoted", "demoted")):
        for _ in range(2):  # pressing the button twice changes nothing more
            row = act(action)
            db.commit()
            assert db.query(StockModelLifecycleState).one().lifecycle_state == state and row.status == status
    assert db.query(StockPaperBindingState).count() == 0 and row.active_binding_id is None


def test_a_check_that_crashes_raises_one_alert_and_the_next_verdict_closes_it(db, cycle):  # noqa: F811
    for error, shown in ((NameError("name 'secret' is not defined"), "NameError"),
                         (StockTrainingError("Learning cycle not found"), "Learning cycle not found")):
        for _ in range(2):
            with patch.object(cycles, "automate_paper_promotion", side_effect=error), \
                    patch.object(cycles, "run_scheduled_paper_trial_handoff_job", return_value={"results": []}):
                (result,) = cycles.run_automatic_paper_promotion_job(db)["results"]
            assert result["decision"] == "deferred" and result["reason"].endswith(shown)
        alert, = db.query(Notification).filter_by(source="automatic_paper_promotion", status="open")
        assert alert.severity == "warning" and "secret" not in alert.message
        _run(db, broker_ready=False)
        assert alert.status == "resolved"
