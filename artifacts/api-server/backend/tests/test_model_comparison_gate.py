"""The model comparison gate must prefer smaller losses and must not overstate its evidence."""
from copy import deepcopy
from types import SimpleNamespace

import pandas as pd
import pytest

from app.services.stock_learning_cycle import _model_comparison_gate
from app.services.stock_training import _strategy_metrics

READY = {"gates": {"risk_per_trade": {"status": "pass"}}}


def _scores(brier=0.24, log_loss=0.68, total_return=0.05, drawdown=-0.10):
    return {
        "brier_score": brier, "log_loss": log_loss, "sample_count": 200,
        "cost_aware_nonoverlapping_returns": {"total_return": total_return, "max_drawdown": drawdown, "sample_count": 40},
    }


def _manifest(*, start="2027-01-04", end="2027-12-31", model=None, baseline=None):
    return {
        "universe_sha256": "u", "horizon_days": 5, "fee_rate_per_side": 0.0005, "slippage_rate_per_side": 0.0005,
        "final_holdout_start": start, "final_holdout_end": end,
        "final_holdout_metrics": model or _scores(), "final_holdout_baseline": baseline or _scores(0.25, 0.69, 0.01),
        "calibration_metrics": {
            "selected_calibrated": _scores(), "training_prevalence_baseline": _scores(0.25, 0.69),
        },
    }


def _gate(manifest, incumbent=None):
    champion = SimpleNamespace(run_id="old", training_metadata=incumbent)
    db = SimpleNamespace(scalar=lambda *_: None, get=lambda _model, run_id: champion if run_id == "old" else None)
    return _model_comparison_gate(
        db, SimpleNamespace(evidence={}), SimpleNamespace(run_id="new", training_metadata=manifest),
        before_model_run_id="old" if incumbent else None, readiness_report=READY,
    )


def _parts(gate, side):
    return gate["evidence"]["gates"][side]["evidence"]["gates"]


DRAWDOWNS = [(-0.20, "fail"), (-0.10, "pass"), (-0.05, "pass"), (0.0, "pass"),
             # A positive or missing drawdown is not in the trainer's format, so it cannot be ranked.
             (0.05, "fail"), (None, "fail"), (float("nan"), "fail")]


@pytest.mark.parametrize("drawdown,status", DRAWDOWNS)
def test_a_deeper_drawdown_than_the_baseline_fails(drawdown, status):
    gate = _gate(_manifest(model=_scores(drawdown=drawdown)))
    assert _parts(gate, "baseline")["baseline_max_drawdown"]["status"] == status
    assert gate["status"] == status


@pytest.mark.parametrize("drawdown,status", DRAWDOWNS)
def test_a_deeper_drawdown_than_the_incumbent_fails(drawdown, status):
    # The baseline's deeper loss keeps its own check out of the way.
    manifest = _manifest(model=_scores(drawdown=drawdown), baseline=_scores(0.25, 0.69, 0.01, -0.50))
    gate = _gate(manifest, _manifest(model=_scores(0.245, 0.685, 0.02)))
    assert _parts(gate, "incumbent")["max_drawdown"]["status"] == status
    assert gate["status"] == status


@pytest.mark.parametrize("drawdown", [0.05, None])
def test_an_unusable_comparison_drawdown_never_passes(drawdown):
    gate = _gate(_manifest(baseline=_scores(0.25, 0.69, 0.01, drawdown)))
    assert _parts(gate, "baseline")["baseline_max_drawdown"]["status"] == "unknown"
    assert gate["status"] == "unknown"


def test_the_trainer_records_losses_the_way_the_gate_reads_them():
    dates = pd.date_range("2027-01-04", periods=2, freq="7D", tz="UTC")
    rows = pd.DataFrame({"date": dates, "label_end": dates + pd.Timedelta(days=5), "symbol": "A"})

    def drawdown(*returns):
        return _strategy_metrics(rows.assign(net_return=returns), [0.9, 0.9])["max_drawdown"]

    small, large = drawdown(0.02, -0.05), drawdown(0.02, -0.20)
    assert large < small < 0
    baseline = _scores(0.25, 0.69, 0.01, small)
    assert _gate(_manifest(model=_scores(drawdown=large), baseline=baseline))["status"] == "fail"


def test_calibration_checks_say_they_are_not_evidence_and_can_still_fail():
    manifest = _manifest()
    names = ("baseline_calibration_brier_score", "baseline_calibration_log_loss")
    gate = _gate(manifest)
    parts = _parts(gate, "baseline")
    for name in names:
        assert parts[name]["status"] == "pass"
        assert parts[name]["evidence"]["independent_evidence"] is False
        assert "fitted" in parts[name]["evidence"]["limitation"]
    assert "independent_evidence" not in parts["baseline_brier_score"]["evidence"]

    manifest["calibration_metrics"]["selected_calibrated"] = _scores(0.30, 0.80)
    gate = _gate(manifest)
    assert [_parts(gate, "baseline")[name]["status"] for name in names] == ["fail", "fail"]
    assert gate["status"] == "fail"

    parts = _parts(_gate(_manifest(), _manifest()), "incumbent")
    assert parts["calibration_brier_score"]["evidence"]["independent_evidence"] is False
    assert parts["calibration_log_loss"]["evidence"]["independent_evidence"] is False


def test_an_incumbent_scored_on_the_same_test_can_be_compared():
    gate = _gate(_manifest(), _manifest(model=_scores(0.245, 0.685, 0.02, -0.12)))
    assert _parts(gate, "incumbent")["same_holdout"]["status"] == "pass"
    assert gate["status"] == "pass"


@pytest.mark.parametrize("change", [
    {"final_holdout_start": "2026-01-05"}, {"final_holdout_end": "2026-12-31"}, {"universe_sha256": "other"},
    {"horizon_days": 10}, {"fee_rate_per_side": 0.0}, {"final_holdout_start": None},
])
def test_a_better_score_on_a_different_test_is_not_a_win(change):
    weaker = _manifest(model=_scores(0.245, 0.685, 0.02, -0.12)) | change
    gate = _gate(_manifest(), weaker)
    assert _parts(gate, "incumbent")["same_holdout"]["status"] == "unknown"
    assert gate["status"] == "unknown"
    assert "same" in gate["reason"]


def test_missing_test_details_on_both_sides_do_not_count_as_a_match():
    manifest = _manifest()
    del manifest["final_holdout_start"]
    assert _gate(manifest, deepcopy(manifest))["status"] == "unknown"


def test_a_weaker_score_still_fails_when_the_tests_differ():
    stronger = _manifest(start="2026-01-05", end="2026-12-31", model=_scores(0.20, 0.60, 0.09, -0.02))
    assert _gate(_manifest(), stronger)["status"] == "fail"
