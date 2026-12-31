"""The promotion check on a trial that should pass, with one requirement broken at a time.

Nothing ran this check on a complete, passing trial, so its thresholds could
be reversed or off by one without a test failing (57% of deliberate mistakes
in the file went unnoticed on 2026-12-31).
"""
from __future__ import annotations

import copy
import itertools
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import (StockDatasetSnapshot, StockModelRegistry, StockPaperModelBinding,
                        StockPaperPromotionReadinessReport, StockPaperTrial, StockPaperTrialDecision, StockPaperTrialMetric)
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperTrialLot
from app.services import stock_promotion_readiness as readiness
from app.services.stock_forward_trial import _hash

AT = datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc)
SAFE = {"live_orders_allowed": False, "mode": "paper", "status": "blocked"}
POLICY = {"regular_sessions": 2, "minimum_decision_coverage": "0.95", "minimum_closed_trades": 3,
          "max_allocated_notional": "1000", "max_risk_per_trade": "0.0002", "paper_only": True, "live_authorized": False}
EVIDENCE = {
    "as_of": "2026-12-01", "window": {"complete": True, "elapsed_regular_sessions": 2},
    "aggregates": {"expected_decisions": 4, "observed_decisions": 4, "verified_decisions": 4,
                   "unknown_historical_feed_health": 0, "verified_decision_coverage": "0.95"},
    "sessions": [{"session": "2026-11-30", "status": "evidenced"}, {"session": "2026-12-01", "status": "missing"}]}
PAYLOAD = {"observed_sessions": 2, "verified_decision_coverage": "0.95", "closed_trades": 3, "costs_known": True,
           "session_evidence": EVIDENCE}
numbers = itertools.count(1)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with patch.object(readiness, "evaluate_live_safety", side_effect=lambda _db: dict(SAFE)), \
         patch.object(readiness, "_learning_from_losses", return_value={}), Session(engine) as session:
        session.add_all([
            StockDatasetSnapshot(snapshot_id="snap", dataset_sha256="data", cutoff_date=date(2026, 11, 1), universe=["AAA", "BBB"],
                                 provider="x", feature_config_id="f", horizon_days=5, artifact_path="a", artifact_sha256="a",
                                 metadata_json={}),
            StockModelRegistry(run_id="run", snapshot_id="snap", manifest_sha256="model", artifact_path="a", training_metadata={}),
            StockPaperModelBinding(id=1, model_run_id="run", snapshot_id="snap", binding_sha256="bind", purpose="p",
                                   paper_only=True, live_authorized=False, bound_by="t", reason="t"),
            StockPaperAccount(id=1, broker_account_id="paper", cash=Decimal("100000"), buying_power=Decimal("100000"),
                              equity=Decimal("100000"), status="reconciled", raw_payload={})])
        session.commit()
        with patch.object(readiness, "active_paper_account", side_effect=lambda _db: session.get(StockPaperAccount, 1)):
            yield session
    engine.dispose()


def _trial(db, *, policy=None, payload=None, status="running", classification="passing", lineage=None, price="100",
           stop="0.02", with_lot=True, with_metric=True):
    """A trial that passes everything, exactly on every threshold, unless told otherwise."""
    number = next(numbers)
    policy = {**POLICY, **(policy or {})}
    lines = {"model_run_id": "run", "model_hash": "model", "snapshot_id": "snap", "dataset_sha256": "data",
             "cutoff_date": "2026-11-01", "universe": ["AAA", "BBB"], "cost_assumptions": {}, "binding_hash": "bind",
             "policy_sha256": _hash(policy)}
    lines["lineage_sha256"] = _hash(dict(lines))
    lines.update(lineage or {})
    trial = StockPaperTrial(id=f"trial-{number}", binding_id=1, status=status, actor="t", policy=policy,
                            lineage={k: v for k, v in lines.items() if v is not None}, baseline_equity=Decimal("100000"))
    db.add(trial)
    db.flush()
    if with_lot:
        decision = StockPaperTrialDecision(trial_id=trial.id, symbol="AAA", bar_timestamp=AT, decision_timestamp=AT,
                                           action="BUY", lineage={})
        order = StockPaperOrder(account_id=1, client_order_id=f"o{number}", symbol="AAA", side="buy", quantity=Decimal("10"),
                                status="filled", source="trial")
        db.add_all([decision, order])
        db.flush()
        db.add_all([
            StockPaperFill(account_id=1, order_id=order.id, broker_activity_id=f"f{number}", symbol="AAA", side="buy",
                           quantity=Decimal("10"), price=Decimal(price), filled_at=AT, raw_payload={}),
            StockPaperTrialLot(trial_id=trial.id, symbol="AAA", entry_decision_id=decision.id, entry_order_id=order.id,
                               quantity=Decimal("10"), entry_session="2026-11-30", stop_fraction=Decimal(stop))])
    if with_metric:
        db.add(StockPaperTrialMetric(trial_id=trial.id, as_of=AT, classification=classification,
                                     payload=copy.deepcopy(PAYLOAD) if payload is None else payload))
    db.commit()
    return trial.id


def _check(db, **changes):
    return readiness.evaluate_promotion_readiness(db, _trial(db, **changes))


def _payload(**changes):
    """The passing metric with some values changed; ``window``/``aggregates``/``sessions`` reach into its evidence."""
    out = copy.deepcopy(PAYLOAD)
    for key in ("window", "aggregates"):
        out["session_evidence"][key].update(changes.pop(key, {}))
    if "sessions" in changes:
        out["session_evidence"]["sessions"] = changes.pop("sessions")
    if "session_evidence" in changes:
        out["session_evidence"] = changes.pop("session_evidence")
    return out | changes


def test_a_trial_exactly_on_every_threshold_passes_and_still_authorizes_nothing(db):
    report = _check(db)
    assert {name: gate["status"] for name, gate in report["gates"].items() if gate["status"] != "pass"} == {}
    assert report["decision"] == "pass" and not any("reason" in gate for gate in report["gates"].values())
    assert report["promotion_authorized"] is False and report["live_authorized"] is False and report["paper_only"] is True
    gates = report["gates"]
    assert (gates["regular_sessions"]["value"], gates["decision_coverage"]["value"], gates["closed_trades"]["value"]) == ("2", "0.95", "3")
    assert Decimal(gates["allocated_notional"]["value"]) == 1000 and gates["historical_feed_health"]["value"] == "0"
    evidence = report["evidence"]
    assert evidence["paper_only"] is True and evidence["live_authorized"] is False and evidence["promotion_authorized"] is False
    assert report["lineage"]["binding_id"] == 1 and report["lineage"]["dataset_sha256"] == "data"


# Each case breaks one requirement: what changes, the gate that must stop it, and
# the gate's answer while the trial runs and after it has ended.
CASES = {
    "one session short": ({"payload": _payload(observed_sessions=1)}, "regular_sessions", "unknown", "fail"),
    "sessions unknown": ({"payload": _payload(observed_sessions=None)}, "regular_sessions", "unknown", "fail"),
    "window not complete": ({"payload": _payload(window={"complete": False})}, "regular_sessions", "unknown", "fail"),
    "coverage just short": ({"payload": _payload(verified_decision_coverage="0.949", aggregates={"verified_decision_coverage": "0.949"})},
                            "decision_coverage", "fail", "fail"),
    "coverage unknown": ({"payload": _payload(verified_decision_coverage=None)}, "decision_coverage", "unknown", "unknown"),
    "coverage before the sessions are complete": ({"payload": _payload(observed_sessions=1)}, "decision_coverage", "unknown", "unknown"),
    "feed health unknown": ({"payload": _payload(aggregates={"unknown_historical_feed_health": 1})}, "historical_feed_health", "unknown", "unknown"),
    "one trade short": ({"payload": _payload(closed_trades=2)}, "closed_trades", "unknown", "fail"),
    "trades unknown": ({"payload": _payload(closed_trades=None)}, "closed_trades", "unknown", "unknown"),
    "too much money in use": ({"policy": {"max_allocated_notional": "999.99"}}, "allocated_notional", "fail", "fail"),
    "too much risk in a trade": ({"stop": "0.0201"}, "risk_per_trade", "fail", "fail"),
    "no trade to judge risk by": ({"with_lot": False}, "risk_per_trade", "unknown", "unknown"),
    "costs unknown": ({"payload": _payload(costs_known=False)}, "broker_costs", "unknown", "unknown"),
    "still accumulating": ({"classification": "accumulating"}, "metric_classification", "unknown", "unknown"),
    "losing": ({"classification": "failing"}, "metric_classification", "fail", "fail"),
    "not marked paper only": ({"policy": {"paper_only": False}}, "paper_only", "fail", "fail"),
    "live authorized": ({"policy": {"live_authorized": True}}, "live_trading_disabled", "fail", "fail"),
    "live authorized shows in both": ({"policy": {"live_authorized": True}}, "paper_only", "fail", "fail"),
    "a lineage key missing": ({"lineage": {"cost_assumptions": None}}, "immutable_lineage", "unknown", "unknown"),
    "another model": ({"lineage": {"model_hash": "other"}}, "immutable_lineage", "fail", "fail"),
    "evidence missing": ({"payload": _payload(session_evidence=None)}, "frozen_forward_evidence", "unknown", "unknown"),
    "evidence without a window": ({"payload": _payload(session_evidence={**EVIDENCE, "window": None})}, "frozen_forward_evidence", "unknown", "unknown"),
    "evidence without totals": ({"payload": _payload(session_evidence={**EVIDENCE, "aggregates": []})}, "frozen_forward_evidence", "unknown", "unknown"),
    "evidence without sessions": ({"payload": _payload(sessions=None)}, "frozen_forward_evidence", "unknown", "unknown"),
    "a session missing from the list": ({"payload": _payload(sessions=EVIDENCE["sessions"][:1])}, "frozen_forward_evidence", "unknown", "fail"),
    "a decision missing": ({"payload": _payload(aggregates={"expected_decisions": 3})}, "frozen_forward_evidence", "unknown", "fail"),
    "more verified than seen": ({"payload": _payload(aggregates={"observed_decisions": 3})}, "frozen_forward_evidence", "unknown", "fail"),
    "two different coverages": ({"payload": _payload(aggregates={"verified_decision_coverage": "0.96"})}, "frozen_forward_evidence", "unknown", "fail"),
}


@pytest.mark.parametrize("name", CASES)
def test_breaking_one_requirement_stops_the_promotion(db, name):
    changes, gate, running, ended = CASES[name]
    for status, expected in (("running", running), ("completed", ended), ("stopped", ended)):
        report = _check(db, status=status, **copy.deepcopy(changes))
        assert report["gates"][gate]["status"] == expected, (status, report["gates"][gate])
        assert report["decision"] != "pass", status
        if gate not in {"paper_only", "live_trading_disabled", "allocated_notional"}:
            assert report["gates"][gate]["reason"]
    if "unknown" in name:  # a missing number is reported as missing, not as the word "None"
        assert "value" not in report["gates"][gate] or report["gates"][gate]["value"] == "1"


def test_a_trial_with_no_metric_or_no_account_is_unknown_not_passed(db):
    report = _check(db, with_metric=False)
    assert report["decision"] == "unknown"
    assert {report["gates"][name]["status"] for name in (
        "regular_sessions", "decision_coverage", "closed_trades", "broker_costs", "metric_classification")} == {"unknown"}
    with patch.object(readiness, "active_paper_account", return_value=None):
        report = _check(db)
    assert report["gates"]["allocated_notional"] == {
        "status": "unknown", "required": "1000", "reason": "paper account evidence is unavailable"}
    assert report["gates"]["risk_per_trade"]["status"] == "unknown" and report["decision"] == "unknown"


def test_live_order_authority_stops_the_promotion(db):
    with patch.object(readiness, "evaluate_live_safety", return_value={**SAFE, "live_orders_allowed": True}):
        report = _check(db)
    assert report["gates"]["live_safety_contract"]["status"] == "fail" and report["decision"] == "fail"
    assert "live order authority" in report["gates"]["live_safety_contract"]["reason"]


def test_reports_are_listed_and_paged_without_changing_them(db):
    trial_id = _trial(db)
    first = readiness.evaluate_promotion_readiness(db, trial_id)
    assert readiness.evaluate_promotion_readiness(db, trial_id)["id"] == first["id"]  # same evidence, same report
    for day in (1, 2):
        db.add(StockPaperTrialMetric(trial_id=trial_id, as_of=AT + timedelta(days=day), classification="passing",
                                     payload=_payload(closed_trades=3 + day)))
        db.commit()
        readiness.evaluate_promotion_readiness(db, trial_id)
    assert db.query(StockPaperPromotionReadinessReport).count() == 3

    page = readiness.promotion_readiness_report_history_page(db, trial_id, limit=2)
    assert [row["version"] for row in page["items"]] == [1, 2] and page["total"] == 3 and page["has_more"] is True
    assert page["items"][0]["evidence"] is None and page["items"][0]["session_evidence_available"] is True
    last = readiness.promotion_readiness_report_history_page(db, trial_id, limit=2, offset=1)
    assert [row["version"] for row in last["items"]] == [2, 3] and last["has_more"] is False
    assert len(readiness.promotion_readiness_report_history(db, trial_id, limit=readiness.MAX_HISTORY_LIMIT)) == 3
    assert readiness.promotion_readiness_report_history_page(db, trial_id, limit=readiness.MAX_HISTORY_LIMIT)["total"] == 3
    for limit in (0, readiness.MAX_HISTORY_LIMIT + 1):
        with pytest.raises(ValueError):
            readiness.promotion_readiness_report_history(db, trial_id, limit=limit)
        with pytest.raises(ValueError):
            readiness.promotion_readiness_report_history_page(db, trial_id, limit=limit)

    summary = page["items"][0]["summary"]
    assert (summary["elapsed_sessions"], summary["evidenced_sessions"], summary["session_count"]) == (2, 1, 2)
    assert summary["classification"] == "passing" and summary["costs_known"] is True
    assert summary["historical_evidence_status"] == "verified" and summary["historical_evidence_reason"] is None

    slice_ = readiness.promotion_readiness_session_evidence(db, trial_id, first["id"], limit=1)
    assert [row["session"] for row in slice_["items"]] == ["2026-11-30"] and slice_["has_more"] is True
    assert slice_["session_evidence"]["window"] == EVIDENCE["window"] and len(slice_["session_evidence"]["sessions"]) == 1
    rest = readiness.promotion_readiness_session_evidence(db, trial_id, first["id"], limit=1, offset=1)
    assert [row["session"] for row in rest["items"]] == ["2026-12-01"] and rest["has_more"] is False
    assert readiness.promotion_readiness_session_evidence(db, trial_id, first["id"], limit=readiness.MAX_SESSION_EVIDENCE_LIMIT)["total"] == 2
    with pytest.raises(ValueError, match="not found"):
        readiness.promotion_readiness_session_evidence(db, "another-trial", first["id"])


@pytest.mark.parametrize("change", [{"aggregates": {"unknown_historical_feed_health": 1}}, {"sessions": []}])
def test_the_summary_says_when_past_feed_health_is_unknown(db, change):
    trial_id = _trial(db, payload=_payload(**change))
    readiness.evaluate_promotion_readiness(db, trial_id)
    summary = readiness.promotion_readiness_report_history_page(db, trial_id)["items"][0]["summary"]
    assert summary["historical_evidence_status"] == "unknown" and "not reconstructed" in summary["historical_evidence_reason"]
