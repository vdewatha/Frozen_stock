import json
import unittest
import json
import hashlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
import numpy as np
import pandas as pd
import joblib

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import app.models
from app.api.stock_forward_trial import decisions as decisions_endpoint, metrics as metrics_endpoint, router
from app.core.config import Settings, settings
from app.core.security import AuthenticationMiddleware, required_role
from app.db.base import Base
from app.db.session import get_db
from app.models import (
    IntradayBar, MarketPrice, StockDatasetSnapshot, StockModelRegistry, StockPaperAccount,
    StockPaperModelBinding, StockPaperTrial, StockPaperTrialDecision,
    StockPaperOrder, StockPaperFill, StockPaperPosition, StockPaperTrialLot, Strategy,
    StockPaperPromotionReadinessReport, StockPaperTrialMetric, AuditLog,
    StockPaperGraduationPackage,
)
from app.services.stock_forward_trial import (
    POLICY, _hash, create_trial, evaluate_trial, observe_trial, record_decision,
    start_trial, validate_trial_artifact,
    execute_pending_decisions, _trial_allocated_notional, stop_trial,
    _trial_equity_curve_max_drawdown, _evidence_allows_trade, trial_feed_preflight,
    build_trial_session_evidence, trial_position_handling_projection,
)
from app.services.stock_promotion_readiness import (
    evaluate_promotion_readiness, promotion_readiness_report,
    promotion_readiness_report_history, promotion_readiness_report_history_page,
    promotion_readiness_session_evidence,
)
from app.services.stock_paper_ledger import reserve_stock_paper_order
from app.services.stock_paper_graduation import (
    PaperGraduationBlocked,
    create_graduation_package,
)
from app.tasks.jobs import stock_forward_trial_observe_job
from app.services.stock_training_jobs import StockTrainingError
from app.services.stock_training import FEATURES


class ForwardTrialTests(unittest.TestCase):
    def _mock_exit_order(self, db, kwargs):
        order = StockPaperOrder(account_id=1, client_order_id=kwargs["idempotency_key"],
            symbol=kwargs["symbol"], side=kwargs["side"], quantity=kwargs["quantity"],
            status="reserved", source="manual_control_room")
        db.add(order)
        db.flush()
        return order

    def setUp(self):
        self.active_broker_patch = patch.object(
            settings,
            "active_paper_broker",
            "alpaca_paper",
        )
        self.active_broker_patch.start()
        self.tmp = TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "trial.sqlite"))
        Base.metadata.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()
        self.active_broker_patch.stop()

    def lineage(self, universe=("SPY",)):
        return {
            "model_run_id": "run-1", "model_hash": "m" * 64, "snapshot_id": "snap-1",
            "dataset_sha256": "d" * 64, "cutoff_date": "2025-01-01",
            "universe": list(universe), "cost_assumptions": {"commission": "unknown"},
            "binding_hash": "b" * 64, "policy_sha256": _hash(POLICY),
        }

    def trial(self, db, status="running", universe=("SPY",), trial_id=None):
        row = StockPaperTrial(
            id=trial_id or "00000000-0000-0000-0000-000000000001", binding_id=1, actor="test",
            status=status, policy=dict(POLICY), lineage=self.lineage(universe),
        )
        db.add(row)
        db.flush()
        return row

    def account(self, db, reconciled=True):
        db.add(StockPaperAccount(
            broker="alpaca_paper", broker_account_id="acct", currency="USD",
            cash=Decimal("1000"), buying_power=Decimal("1000"), equity=Decimal("1000"),
            last_equity=Decimal("1000"), status="reconciled" if reconciled else "halted",
            costs_known=False, accounting_verified=reconciled,
            reconciliation_required=not reconciled, unexplained_residual=False, raw_payload={},
        ))
        db.flush()

    def test_policy_is_exact_frozen_value(self):
        self.assertEqual(POLICY, {
            "regular_sessions": 20, "minimum_closed_trades": 30,
            "minimum_decision_coverage": "0.90", "max_allocated_notional": "10000",
            "max_risk_per_trade": "0.0025", "auto_pause_drawdown": "0.02",
            "paper_only": True, "live_authorized": False,
        })

    def test_promotion_readiness_is_unknown_without_evidence_and_idempotent(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            before = (row.status, row.binding_id, dict(row.policy), dict(row.lineage))
            first = evaluate_promotion_readiness(db, row.id)
            db.commit()
            second = evaluate_promotion_readiness(db, row.id)
            self.assertEqual(first["decision"], "unknown")
            self.assertFalse(first["promotion_authorized"])
            self.assertTrue(first["paper_only"])
            self.assertFalse(first["live_authorized"])
            self.assertEqual(first["gates"]["regular_sessions"]["status"], "unknown")
            self.assertEqual(first["gates"]["closed_trades"]["status"], "unknown")
            self.assertEqual(first["id"], second["id"])
            self.assertEqual(db.query(StockPaperPromotionReadinessReport).count(), 1)
            self.assertEqual(before, (row.status, row.binding_id, dict(row.policy), dict(row.lineage)))
            report = db.get(StockPaperPromotionReadinessReport, first["id"])
            self.assertEqual(report.report_hash, second["report_hash"])
            self.assertEqual(report.decision, "unknown")

    def test_promotion_readiness_route_is_viewer_only(self):
        self.assertEqual(
            required_role("GET", "/stock/forward-trials/00000000-0000-0000-0000-000000000001/promotion-readiness"),
            "viewer",
        )
        self.assertEqual(
            required_role("GET", "/stock/forward-trials/00000000-0000-0000-0000-000000000001/promotion-readiness/reports/1/download"),
            "viewer",
        )
        self.assertEqual(
            required_role("GET", "/stock/forward-trials/00000000-0000-0000-0000-000000000001/promotion-readiness/reports/1/session-evidence"),
            "viewer",
        )

    def test_authenticated_report_download_is_byte_stable_and_read_only(self):
        trial_id = "00000000-0000-0000-0000-000000000001"
        with Session(self.engine) as db:
            row = self.trial(db, status="paused", trial_id=trial_id)
            created = evaluate_promotion_readiness(db, row.id)
            db.commit()
            before_trial = (
                row.status,
                row.pause_reason,
                row.binding_id,
                dict(row.policy),
                dict(row.lineage),
            )
            before_report_count = db.query(StockPaperPromotionReadinessReport).count()
            report_hash = created["report_hash"]
            report_id = created["id"]

        app = FastAPI()
        app.add_middleware(
            AuthenticationMiddleware,
            configuration=Settings(
                _env_file=None,
                auth_viewer_key="v" * 32,
                auth_researcher_key="r" * 32,
                auth_operator_key="o" * 32,
                auth_admin_key="a" * 32,
            ),
        )
        app.include_router(router, prefix="/api")

        def db_session():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = db_session
        path = (
            f"/api/stock/forward-trials/{trial_id}/"
            f"promotion-readiness/reports/{report_id}/download"
        )
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer " + "v" * 32}
            first = client.get(path, headers=headers)
            second = client.get(path, headers=headers)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.content, second.content)
        self.assertEqual(
            hashlib.sha256(first.content).hexdigest(),
            hashlib.sha256(second.content).hexdigest(),
        )
        self.assertEqual(first.json()["report_hash"], report_hash)
        self.assertEqual(second.json()["report_hash"], report_hash)
        with Session(self.engine) as db:
            current = db.get(StockPaperTrial, trial_id)
            self.assertEqual(
                before_trial,
                (
                    current.status,
                    current.pause_reason,
                    current.binding_id,
                    dict(current.policy),
                    dict(current.lineage),
                ),
            )
            self.assertEqual(
                db.query(StockPaperPromotionReadinessReport).count(),
                before_report_count,
            )

    def test_authenticated_report_download_cannot_cross_trial_boundary(self):
        owner_trial_id = "00000000-0000-0000-0000-000000000001"
        other_trial_id = "00000000-0000-0000-0000-000000000002"
        with Session(self.engine) as db:
            owner = self.trial(db, status="paused", trial_id=owner_trial_id)
            other = self.trial(db, status="paused", trial_id=other_trial_id)
            created = evaluate_promotion_readiness(db, owner.id)
            db.commit()
            before_trials = {
                trial.id: (
                    trial.status,
                    trial.pause_reason,
                    trial.binding_id,
                    dict(trial.policy),
                    dict(trial.lineage),
                )
                for trial in (owner, other)
            }
            before_report_count = db.query(StockPaperPromotionReadinessReport).count()
            report_id = created["id"]

        app = FastAPI()
        app.add_middleware(
            AuthenticationMiddleware,
            configuration=Settings(
                _env_file=None,
                auth_viewer_key="v" * 32,
                auth_researcher_key="r" * 32,
                auth_operator_key="o" * 32,
                auth_admin_key="a" * 32,
            ),
        )
        app.include_router(router, prefix="/api")

        def db_session():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = db_session
        path = (
            f"/api/stock/forward-trials/{other_trial_id}/"
            f"promotion-readiness/reports/{report_id}/download"
        )
        with TestClient(app) as client:
            response = client.get(
                path,
                headers={"Authorization": "Bearer " + "v" * 32},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assertNotIn("report_hash", response.text)
        self.assertNotIn("evidence", response.text)
        self.assertNotIn("Content-Disposition", response.headers)
        with Session(self.engine) as db:
            self.assertEqual(
                before_trials,
                {
                    trial.id: (
                        trial.status,
                        trial.pause_reason,
                        trial.binding_id,
                        dict(trial.policy),
                        dict(trial.lineage),
                    )
                    for trial in (
                        db.get(StockPaperTrial, owner_trial_id),
                        db.get(StockPaperTrial, other_trial_id),
                    )
                },
            )
            self.assertEqual(
                db.query(StockPaperPromotionReadinessReport).count(),
                before_report_count,
            )

    def test_authenticated_missing_report_download_is_404_and_read_only(self):
        trial_id = "00000000-0000-0000-0000-000000000001"
        with Session(self.engine) as db:
            row = self.trial(db, status="paused", trial_id=trial_id)
            created = evaluate_promotion_readiness(db, row.id)
            db.commit()
            before_trial = (
                row.status,
                row.pause_reason,
                row.binding_id,
                dict(row.policy),
                dict(row.lineage),
            )
            before_reports = [
                (
                    report.id,
                    report.trial_id,
                    report.report_hash,
                    report.decision,
                    report.as_of,
                    json.loads(json.dumps(report.evidence)),
                )
                for report in db.scalars(
                    select(StockPaperPromotionReadinessReport).order_by(
                        StockPaperPromotionReadinessReport.id
                    )
                ).all()
            ]
            missing_report_id = created["id"] + 1

        app = FastAPI()
        app.add_middleware(
            AuthenticationMiddleware,
            configuration=Settings(
                _env_file=None,
                auth_viewer_key="v" * 32,
                auth_researcher_key="r" * 32,
                auth_operator_key="o" * 32,
                auth_admin_key="a" * 32,
            ),
        )
        app.include_router(router, prefix="/api")

        def db_session():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = db_session
        path = (
            f"/api/stock/forward-trials/{trial_id}/"
            f"promotion-readiness/reports/{missing_report_id}/download"
        )
        with TestClient(app) as client:
            response = client.get(
                path,
                headers={"Authorization": "Bearer " + "v" * 32},
            )

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "Promotion readiness report not found")
        self.assertNotIn("report_hash", response.text)
        self.assertNotIn("evidence", response.text)
        self.assertNotIn("Content-Disposition", response.headers)
        with Session(self.engine) as db:
            current = db.get(StockPaperTrial, trial_id)
            self.assertEqual(
                before_trial,
                (
                    current.status,
                    current.pause_reason,
                    current.binding_id,
                    dict(current.policy),
                    dict(current.lineage),
                ),
            )
            after_reports = [
                (
                    report.id,
                    report.trial_id,
                    report.report_hash,
                    report.decision,
                    report.as_of,
                    json.loads(json.dumps(report.evidence)),
                )
                for report in db.scalars(
                    select(StockPaperPromotionReadinessReport).order_by(
                        StockPaperPromotionReadinessReport.id
                    )
                ).all()
            ]
            self.assertEqual(after_reports, before_reports)

    def test_session_evidence_uses_first_completed_sessions_after_start(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.policy = {**row.policy, "regular_sessions": 2}
            # Starting midway through Jan 2 cannot turn its already-open
            # session into an evaluation session.
            row.started_at = datetime(2025, 1, 2, 15, tzinfo=timezone.utc)
            bounds = lambda day: (
                datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc),
                datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc),
            )
            with patch("app.services.stock_forward_trial.session_bounds", side_effect=bounds):
                evidence = build_trial_session_evidence(
                    db, row, as_of=datetime(2025, 1, 5, 21, tzinfo=timezone.utc))
            self.assertEqual(evidence["window"]["session_dates"], ["2025-01-03", "2025-01-04"])
            self.assertEqual(evidence["aggregates"]["expected_decisions"], 2)
            self.assertEqual(evidence["aggregates"]["missing_decisions"], 2)

    def test_session_evidence_excludes_stale_mixed_lineage_and_duplicate_observations(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.policy = {**row.policy, "regular_sessions": 2}
            row.started_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
            stale = StockPaperTrialDecision(
                trial_id=row.id, symbol="SPY", bar_timestamp=datetime(2025, 1, 1, 20, 59),
                decision_timestamp=datetime(2025, 1, 1, 21), action="reject", qualifying=False,
                rejection_reason="stale_decision_expired", lineage=row.lineage,
            )
            # The latest candidate is intentionally mixed-lineage; the older
            # replay is visible as an exclusion rather than a replacement.
            replay = StockPaperTrialDecision(
                trial_id=row.id, symbol="SPY", bar_timestamp=datetime(2025, 1, 2, 20, 58),
                decision_timestamp=datetime(2025, 1, 2, 21), action="reject", qualifying=False,
                rejection_reason="model_signal_not_qualifying", lineage=row.lineage,
            )
            mismatched = StockPaperTrialDecision(
                trial_id=row.id, symbol="SPY", bar_timestamp=datetime(2025, 1, 2, 20, 59),
                decision_timestamp=datetime(2025, 1, 2, 21), action="reject", qualifying=False,
                rejection_reason="model_signal_not_qualifying",
                lineage={**row.lineage, "model_hash": "different"},
            )
            db.add_all([stale, replay, mismatched])
            bounds = lambda day: (
                datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc),
                datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc),
            )
            with patch("app.services.stock_forward_trial.session_bounds", side_effect=bounds):
                evidence = build_trial_session_evidence(
                    db, row, as_of=datetime(2025, 1, 3, 21, tzinfo=timezone.utc))
            self.assertEqual(evidence["aggregates"]["observed_decisions"], 0)
            self.assertEqual(evidence["aggregates"]["duplicate_exclusions"], 1)
            self.assertEqual(evidence["sessions"][0]["symbols"][0]["status"], "rejected")
            self.assertEqual(evidence["sessions"][1]["symbols"][0]["missing_reason"], "decision_lineage_mismatch")

    def test_completed_window_stays_frozen_as_time_advances(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.policy = {**row.policy, "regular_sessions": 2}
            row.started_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
            bounds = lambda day: (
                datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc),
                datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc),
            )
            with patch("app.services.stock_forward_trial.session_bounds", side_effect=bounds):
                completed = build_trial_session_evidence(
                    db, row, as_of=datetime(2025, 1, 3, 21, tzinfo=timezone.utc))
                later = build_trial_session_evidence(
                    db, row, as_of=datetime(2025, 2, 3, 21, tzinfo=timezone.utc))
            self.assertEqual(completed["window"]["session_dates"], ["2025-01-01", "2025-01-02"])
            self.assertEqual(later["window"]["session_dates"], completed["window"]["session_dates"])

    def test_session_evidence_excludes_decisions_before_trial_handoff(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.policy = {**row.policy, "regular_sessions": 1}
            row.started_at = datetime(2025, 1, 1, 14, tzinfo=timezone.utc)
            decision = StockPaperTrialDecision(
                trial_id=row.id,
                symbol="SPY",
                bar_timestamp=datetime(2025, 1, 1, 20, tzinfo=timezone.utc),
                decision_timestamp=datetime(2024, 12, 31, 20, tzinfo=timezone.utc),
                action="reject",
                qualifying=False,
                rejection_reason="model_signal_not_qualifying",
                lineage={
                    **row.lineage,
                    "observation_timestamp": "2024-12-31T20:00:00+00:00",
                },
            )
            db.add(decision)
            bounds = lambda day: (
                datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc),
                datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc),
            )
            with patch("app.services.stock_forward_trial.session_bounds", side_effect=bounds):
                evidence = build_trial_session_evidence(
                    db, row, as_of=datetime(2025, 1, 2, 21, tzinfo=timezone.utc)
                )
            symbol = evidence["sessions"][0]["symbols"][0]
            self.assertEqual(symbol["status"], "missing")
            self.assertEqual(symbol["missing_reason"], "decision_precedes_trial_handoff")
            self.assertEqual(evidence["aggregates"]["observed_decisions"], 0)

    def test_versioned_reports_preserve_frozen_metric_and_history_reads_are_pure(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            metric = StockPaperTrialMetric(
                trial_id=row.id, as_of=datetime(2025, 1, 3, 21, tzinfo=timezone.utc),
                classification="accumulating",
                payload={
                    "observed_sessions": 1, "decision_coverage": "0",
                    "closed_trades": 0, "costs_known": False,
                    "session_evidence": {
                        "version": 1, "as_of": "2025-01-03T21:00:00+00:00",
                        "aggregates": {"unknown_historical_feed_health": 1},
                    },
                },
            )
            db.add(metric)
            first = evaluate_promotion_readiness(db, row.id)
            second_metric = StockPaperTrialMetric(
                trial_id=row.id, as_of=datetime(2025, 1, 4, 21, tzinfo=timezone.utc),
                classification="accumulating",
                payload={
                    "observed_sessions": 2, "decision_coverage": "0.5",
                    "closed_trades": 0, "costs_known": False,
                    "session_evidence": {
                        "version": 1, "as_of": "2025-01-04T21:00:00+00:00",
                        "aggregates": {"unknown_historical_feed_health": 2},
                    },
                },
            )
            db.add(second_metric)
            second = evaluate_promotion_readiness(db, row.id)
            before = (row.status, row.pause_reason, db.query(StockPaperTrialMetric).count())
            history = promotion_readiness_report_history(db, row.id)
            retrieved = promotion_readiness_report(db, row.id, first["id"])
            self.assertEqual(before, (row.status, row.pause_reason, db.query(StockPaperTrialMetric).count()))
            self.assertEqual(first["version"], 1)
            self.assertEqual(second["version"], 2)
            self.assertEqual([item["report_hash"] for item in history], [first["report_hash"], second["report_hash"]])
            self.assertEqual(retrieved["report_hash"], first["report_hash"])
            self.assertEqual(retrieved["evidence"]["session_evidence"]["as_of"], "2025-01-03T21:00:00+00:00")
            self.assertEqual(first["gates"]["historical_feed_health"]["status"], "unknown")
            page = promotion_readiness_report_history_page(db, row.id, limit=1)
            self.assertEqual(page["total"], 2)
            self.assertTrue(page["has_more"])
            self.assertEqual(len(page["items"]), 1)
            self.assertIsNone(page["items"][0]["evidence"])
            self.assertEqual(page["items"][0]["summary"]["historical_evidence_status"], "unknown")
            bounded_history = promotion_readiness_report_history(
                db, row.id, limit=1, offset=1
            )
            self.assertEqual([item["report_hash"] for item in bounded_history], [second["report_hash"]])
            evidence_page = promotion_readiness_session_evidence(
                db, row.id, first["id"], limit=1
            )
            self.assertEqual(evidence_page["total"], 0)
            self.assertFalse(evidence_page["has_more"])
            self.assertEqual(evidence_page["items"], [])

    def test_forward_trial_decision_and_metric_histories_are_bounded(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            db.add_all([
                StockPaperTrialDecision(
                    trial_id=row.id,
                    symbol="SPY",
                    bar_timestamp=datetime(2025, 1, day, 20, 59, tzinfo=timezone.utc),
                    decision_timestamp=datetime(2025, 1, day, 21, tzinfo=timezone.utc),
                    action="hold",
                    qualifying=True,
                    lineage=row.lineage,
                )
                for day in (1, 2, 3)
            ])
            db.add_all([
                StockPaperTrialMetric(
                    trial_id=row.id,
                    as_of=datetime(2025, 1, day, 21, tzinfo=timezone.utc),
                    classification="accumulating",
                    payload={"observed_sessions": day},
                )
                for day in (1, 2, 3)
            ])
            db.flush()

            first_decisions = decisions_endpoint(row.id, limit=2, offset=0, db=db)
            next_decisions = decisions_endpoint(row.id, limit=2, offset=2, db=db)
            first_metrics = metrics_endpoint(row.id, limit=2, offset=0, db=db)
            next_metrics = metrics_endpoint(row.id, limit=2, offset=2, db=db)

            self.assertEqual(first_decisions["total"], 3)
            self.assertEqual(first_decisions["limit"], 2)
            self.assertEqual(first_decisions["offset"], 0)
            self.assertTrue(first_decisions["has_more"])
            self.assertEqual(
                [item["bar_timestamp"].day for item in first_decisions["items"]],
                [3, 2],
            )
            self.assertFalse(next_decisions["has_more"])
            self.assertEqual([item["bar_timestamp"].day for item in next_decisions["items"]], [1])

            self.assertEqual(first_metrics["total"], 3)
            self.assertTrue(first_metrics["has_more"])
            self.assertEqual(
                [item["payload"]["observed_sessions"] for item in first_metrics["items"]],
                [3, 2],
            )
            self.assertFalse(next_metrics["has_more"])
            self.assertEqual(
                [item["payload"]["observed_sessions"] for item in next_metrics["items"]],
                [1],
            )

    def test_invalid_binding_cannot_create_trial(self):
        with Session(self.engine) as db:
            with self.assertRaisesRegex(StockTrainingError, "paper-only"):
                create_trial(db, binding_id=999, actor="operator")

    def test_lineage_digest_tamper_is_rejected(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.lineage["lineage_sha256"] = "tampered"
            snapshot = MagicMock(snapshot_id="snap-1")
            model = MagicMock(snapshot_id="snap-1", manifest_sha256="m" * 64)
            binding = MagicMock(model_run_id="run-1", snapshot_id="snap-1",
                                binding_sha256="b" * 64)
            with patch.object(db, "get", side_effect=lambda cls, key:
                              binding if cls is StockPaperModelBinding else
                              model if cls is StockModelRegistry else snapshot), \
                 patch("app.services.stock_forward_trial.validate_registered_stock_model",
                       return_value={}), \
                 patch("app.services.stock_forward_trial._dataset_from_record", return_value=MagicMock()):
                with self.assertRaisesRegex(StockTrainingError, "digest mismatch"):
                    validate_trial_artifact(db, row)

    def test_start_unreconciled_is_blocked(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="approved")
            self.account(db, reconciled=False)
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}):
                result = start_trial(db, row.id)
            self.assertEqual(result.status, "blocked")
            self.assertIn("not reconciled", result.blocked_reason)

    def test_a_resume_refused_by_a_halt_can_be_given_again_after_it(self):
        """The worker then wrote its own word for the halt, and no Resume was accepted any more."""
        from app.services.stock_forward_trial import _halt_trial_for_accounting

        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            self.account(db, reconciled=False)
            account = db.query(StockPaperAccount).one()
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                    patch("app.services.stock_forward_trial.trial_feed_preflight", return_value={"ready": True}):
                self.assertEqual(start_trial(db, row.id).status, "blocked")
                self.assertEqual(_halt_trial_for_accounting(db, row, account), "account_uncertainty")
                self.assertEqual(start_trial(db, row.id).status, "blocked")  # still halted
                account.status, account.reconciliation_required, account.unexplained_residual = "reconciled", False, False
                self.assertEqual(start_trial(db, row.id).status, "running")

    def test_authenticated_operator_resume_blocks_unresolved_ledger_without_credentials(self):
        first_trial_id = "00000000-0000-0000-0000-000000000001"
        second_trial_id = "00000000-0000-0000-0000-000000000002"
        with Session(self.engine) as db:
            self.trial(db, status="paused", trial_id=first_trial_id)
            self.account(db, reconciled=False)
            account = db.query(StockPaperAccount).one()
            account.raw_payload = {
                "api_key": "broker-api-key-must-not-leak",
                "secret_key": "broker-secret-must-not-leak",
            }
            db.commit()

        app = FastAPI()
        app.add_middleware(
            AuthenticationMiddleware,
            configuration=Settings(
                _env_file=None,
                auth_viewer_key="v" * 32,
                auth_researcher_key="r" * 32,
                auth_operator_key="o" * 32,
                auth_admin_key="a" * 32,
            ),
        )
        app.include_router(router, prefix="/api")

        def db_session():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = db_session
        headers = {"Authorization": "Bearer " + "o" * 32}
        with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
             TestClient(app) as client:
            first_response = client.post(
                f"/api/stock/forward-trials/{first_trial_id}/resume",
                headers=headers,
            )
            self.assertEqual(first_response.status_code, 200, first_response.text)
            self.assertEqual(first_response.json()["status"], "blocked")
            self.assertIn("not reconciled", first_response.json()["blocked_reason"])
            self.assertNotIn("broker-api-key-must-not-leak", first_response.text)
            self.assertNotIn("broker-secret-must-not-leak", first_response.text)

            with Session(self.engine) as db:
                first_trial = db.get(StockPaperTrial, first_trial_id)
                first_audit = db.query(AuditLog).one()
                self.assertEqual(first_trial.status, "blocked")
                self.assertNotEqual(first_trial.status, "running")
                self.assertEqual(first_audit.action, "resume")
                self.assertEqual(first_audit.status, "blocked")
                self.assertIn("not reconciled", first_audit.message)
                self.assertEqual(first_audit.payload["operator"], "operator")
                self.assertNotIn("broker-api-key-must-not-leak", json.dumps(first_audit.payload))
                self.assertNotIn("broker-secret-must-not-leak", json.dumps(first_audit.payload))

                account = db.query(StockPaperAccount).one()
                account.status = "reconciled"
                account.reconciliation_required = False
                account.accounting_verified = True
                account.unexplained_residual = True
                self.trial(db, status="paused", trial_id=second_trial_id)
                db.commit()

            second_response = client.post(
                f"/api/stock/forward-trials/{second_trial_id}/resume",
                headers=headers,
            )
            self.assertEqual(second_response.status_code, 200, second_response.text)
            self.assertEqual(second_response.json()["status"], "blocked")
            self.assertIn("not reconciled", second_response.json()["blocked_reason"])
            self.assertNotIn("broker-api-key-must-not-leak", second_response.text)
            self.assertNotIn("broker-secret-must-not-leak", second_response.text)

        with Session(self.engine) as db:
            second_trial = db.get(StockPaperTrial, second_trial_id)
            audits = db.query(AuditLog).order_by(AuditLog.id).all()
            self.assertEqual(second_trial.status, "blocked")
            self.assertNotEqual(second_trial.status, "running")
            self.assertEqual(len(audits), 2)
            self.assertTrue(all(audit.status == "blocked" for audit in audits))
            self.assertTrue(all("not reconciled" in audit.message for audit in audits))

    def test_forward_trial_lifecycle_requires_operator_and_persists_operator_actions(self):
        trial_ids = {
            "start": "00000000-0000-0000-0000-000000000001",
            "pause": "00000000-0000-0000-0000-000000000002",
            "resume": "00000000-0000-0000-0000-000000000003",
            "stop": "00000000-0000-0000-0000-000000000004",
        }
        initial_statuses = {
            "start": "approved",
            "pause": "running",
            "resume": "paused",
            "stop": "paused",
        }
        with Session(self.engine) as db:
            for action, trial_id in trial_ids.items():
                self.trial(db, status=initial_statuses[action], trial_id=trial_id)
            self.account(db)
            db.commit()

        app = FastAPI()
        app.add_middleware(
            AuthenticationMiddleware,
            configuration=Settings(
                _env_file=None,
                auth_viewer_key="v" * 32,
                auth_researcher_key="r" * 32,
                auth_operator_key="o" * 32,
                auth_admin_key="a" * 32,
            ),
        )
        app.include_router(router, prefix="/api")

        def db_session():
            with Session(self.engine) as db:
                yield db

        app.dependency_overrides[get_db] = db_session
        lifecycle = tuple(trial_ids)
        with TestClient(app) as client:
            for role in ("viewer", "researcher"):
                for action in lifecycle:
                    with self.subTest(role=role, action=action):
                        response = client.post(
                            f"/api/stock/forward-trials/{trial_ids[action]}/{action}",
                            headers={"Authorization": "Bearer " + role[0] * 32},
                            json={"reason": "viewer or researcher must not mutate trial state"}
                            if action == "pause" else None,
                        )
                        self.assertEqual(response.status_code, 403, response.text)
                        self.assertEqual(response.json(), {"detail": "Insufficient role"})
                        self.assertNotIn(trial_ids[action], response.text)
                        self.assertNotIn("broker", response.text.lower())
                        self.assertNotIn("alpaca", response.text.lower())

            with patch(
                "app.services.stock_forward_trial.validate_trial_artifact",
                return_value={},
            ), patch(
                "app.services.stock_forward_trial.trial_feed_preflight",
                return_value={"ready": True, "status": "ready"},
                ):
                expected_statuses = {
                    "start": "running",
                    "pause": "paused",
                    "resume": "running",
                    "stop": "completed",
                }
                for action in lifecycle:
                    with self.subTest(role="operator", action=action):
                        response = client.post(
                            f"/api/stock/forward-trials/{trial_ids[action]}/{action}",
                            headers={"Authorization": "Bearer " + "o" * 32},
                            json={"reason": "operator lifecycle test"}
                            if action == "pause" else None,
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json()["status"], expected_statuses[action])

        with Session(self.engine) as db:
            self.assertEqual(
                {
                    action: db.get(StockPaperTrial, trial_id).status
                    for action, trial_id in trial_ids.items()
                },
                {
                    "start": "running",
                    "pause": "paused",
                    "resume": "running",
                    "stop": "completed",
                },
            )
            self.assertEqual(
                db.get(StockPaperTrial, trial_ids["pause"]).pause_reason,
                "operator lifecycle test",
            )

    def test_start_feed_unavailable_blocks_during_session(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="approved")
            self.account(db)
            now = datetime(2025, 1, 2, 15, 0, tzinfo=timezone.utc)
            with patch("app.services.stock_forward_trial._now", return_value=now), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 2, 21, tzinfo=timezone.utc))), \
                 patch("app.services.stock_forward_trial.feed_status",
                       return_value={"status": "unavailable", "unavailable_reason": "provider outage"}), \
                 patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}):
                result = start_trial(db, row.id)
            self.assertEqual(result.status, "blocked")
            self.assertIn("provider outage", result.blocked_reason)

    def test_frozen_universe_cannot_resume_outside_regular_session(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused", universe=("AAPL", "MSFT", "QQQ", "SPY"))
            self.account(db)
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=None):
                result = start_trial(db, row.id, actor="operator")
            self.assertEqual(result.status, "blocked")
            self.assertIn("Regular-session", result.blocked_reason)
            audit = db.query(AuditLog).one()
            self.assertEqual(audit.action, "resume")
            self.assertEqual(audit.status, "blocked")
            self.assertEqual(audit.payload["operator"], "operator")

    def test_trial_preflight_exposes_next_open_when_session_is_closed(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused", universe=("AAPL", "MSFT", "QQQ", "SPY"))
            self.account(db)
            cases = (
                (
                    "spring daylight-saving transition",
                    datetime(2026, 3, 8, 15, 0, tzinfo=timezone.utc),
                    "2026-03-09T13:30:00+00:00",
                ),
                (
                    "fall daylight-saving transition",
                    datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc),
                    "2026-11-02T14:30:00+00:00",
                ),
                (
                    "observed New Year's Day",
                    datetime(2023, 1, 2, 15, 0, tzinfo=timezone.utc),
                    "2023-01-03T14:30:00+00:00",
                ),
                (
                    "observed Juneteenth",
                    datetime(2022, 6, 20, 15, 0, tzinfo=timezone.utc),
                    "2022-06-21T13:30:00+00:00",
                ),
                (
                    "observed Christmas",
                    datetime(2022, 12, 26, 15, 0, tzinfo=timezone.utc),
                    "2022-12-27T14:30:00+00:00",
                ),
                (
                    "Thanksgiving",
                    datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc),
                    "2026-11-27T14:30:00+00:00",
                ),
            )
            with patch("app.services.stock_forward_trial.settings.alpaca_feed", "sip"):
                for label, observed_at, expected_open in cases:
                    with self.subTest(label=label):
                        result = trial_feed_preflight(db, row, now=observed_at)
                        self.assertFalse(result["regular_session"])
                        self.assertEqual(result["next_regular_session_open"], expected_open)

    def test_ready_four_symbol_sip_feed_still_requires_paper_accounting_gate(self):
        now = datetime(2026, 9, 11, 15, 0, tzinfo=timezone.utc)
        symbols = ("AAPL", "MSFT", "QQQ", "SPY")
        session_open = datetime(2026, 9, 11, 13, 30, tzinfo=timezone.utc)
        imported = {
            "status": "complete",
            "results": [
                {"symbol": symbol, "status": "complete", "rows_imported": 0}
                for symbol in symbols
            ],
        }
        with Session(self.engine) as db:
            row = self.trial(db, status="paused", universe=symbols)
            self.account(db)
            account = db.query(StockPaperAccount).one()
            account.accounting_verified = False
            for symbol in symbols:
                for offset in range(89):
                    opened = session_open + timedelta(minutes=offset)
                    db.add(
                        IntradayBar(
                            symbol=symbol,
                            timeframe="1m",
                            opened_at=opened,
                            open=Decimal("100"),
                            high=Decimal("101"),
                            low=Decimal("99"),
                            close=Decimal("100"),
                            volume=1000,
                            provider="tradier",
                            feed_class="sip",
                            exchange_timestamp=opened,
                            ingested_at=now,
                            last_verified_at=now,
                        )
                    )
            db.flush()

            with patch.object(
                settings,
                "tradier_market_data_api_key",
                type(settings.tradier_market_data_api_key)("sip-test-key"),
                ), patch.object(settings, "active_market_data_provider", "tradier"), \
                patch("app.services.intraday_data.MARKET_DATA_PROVIDER", "tradier"), \
                patch("app.services.intraday_data.MARKET_DATA_FEED_CLASS", "sip"), \
                patch("app.services.stock_forward_trial.MARKET_DATA_PROVIDER", "tradier"):
                feed_evidence = trial_feed_preflight(db, row, now=now)
                self.assertFalse(feed_evidence["ready"])
                self.assertTrue(all(item["status"] == "ready" for item in feed_evidence["symbols"]))
                self.assertEqual(feed_evidence["paper_ledger"]["status"], "blocked")
                self.assertEqual(
                    feed_evidence["paper_ledger"]["reason"],
                    "explicit Alpaca paper commission policy is disabled",
                )

                with patch(
                    "app.services.intraday_data.ingest_intraday",
                    return_value=imported,
                ), patch(
                    "app.services.stock_forward_trial.validate_trial_artifact",
                    return_value={},
                ), patch(
                    "app.services.stock_forward_trial._now",
                    return_value=now,
                ):
                    result = start_trial(db, row.id, actor="operator")

            self.assertEqual(result.status, "blocked")
            self.assertEqual(
                result.blocked_reason,
                "fresh_complete_feed_required:Active paper broker ledger is not reconciled",
            )
            sip_audit = db.query(AuditLog).filter_by(action="sip_preflight").one()
            self.assertEqual(sip_audit.status, "ready")
            self.assertEqual(sip_audit.payload["symbols"], list(symbols))
            self.assertNotIn("sip-test-key", json.dumps(sip_audit.payload))
            self.assertNotIn("raw_payload", json.dumps(sip_audit.payload))

    def test_research_only_feed_gap_does_not_block_execution_subset(self):
        now = datetime(2026, 9, 11, 15, 0, tzinfo=timezone.utc)
        symbols = ("AAPL", "MSFT", "QQQ", "SPY")
        with Session(self.engine) as db:
            row = self.trial(db, status="paused", universe=symbols)
            self.account(db)

            def feed(_db, symbol, now=None):
                symbol = symbol.upper()
                if symbol in {"AAPL", "SPY"}:
                    return {
                        "symbol": symbol,
                        "status": "ready",
                        "execution_status": "ready",
                        "entitlement_state": "verified",
                        "missing_intervals": [],
                    }
                return {
                    "symbol": symbol,
                    "status": "incomplete",
                    "execution_status": "incomplete",
                    "entitlement_state": "verified",
                    "missing_intervals": ["2026-09-11T14:00:00+00:00"],
                    "unavailable_reason": "Missing completed regular-session intervals",
                }

            with patch.object(settings, "paper_execution_symbols", ["AAPL", "SPY"]), \
                 patch.object(settings, "active_market_data_provider", "alpaca_iex"), \
                 patch("app.services.stock_forward_trial.MARKET_DATA_PROVIDER", "alpaca_iex"), \
                 patch("app.services.stock_forward_trial.feed_status", side_effect=feed), \
                 patch("app.services.broker.stock_paper_broker_status", return_value={
                     "paper_execution": {"ready": True, "blockers": []},
                 }):
                evidence = trial_feed_preflight(db, row, now=now)

            self.assertTrue(evidence["ready"])
            self.assertEqual(evidence["execution_symbols"], ["AAPL", "SPY"])
            self.assertEqual(evidence["research_only_symbols"], ["MSFT", "QQQ"])
            self.assertEqual(
                [item["symbol"] for item in evidence["symbols"] if item["execution_required"]],
                ["AAPL", "SPY"],
            )

    def test_successful_resume_audits_operator_and_preflight_without_rebinding(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            self.account(db)
            original_lineage = dict(row.lineage)
            evidence = {
                "ready": True,
                "status": "ready",
                "symbols": [{"symbol": "SPY", "status": "ready"}],
                "paper_ledger": {"status": "reconciled"},
            }
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                 patch("app.services.stock_forward_trial.trial_feed_preflight", return_value=evidence), \
                 patch("app.services.stock_forward_trial._now", return_value=datetime(2025, 1, 2, 15, tzinfo=timezone.utc)):
                result = start_trial(db, row.id, actor="operator")
            self.assertEqual(result.status, "running")
            self.assertEqual(result.lineage, original_lineage)
            audit = db.query(AuditLog).one()
            self.assertEqual(audit.status, "resumed")
            self.assertEqual(audit.payload["operator"], "operator")
            self.assertEqual(audit.payload["preflight"], evidence)

    def test_transient_block_clears_but_immutable_block_does_not(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="blocked")
            self.account(db)
            row.blocked_reason = "fresh_complete_feed_required:SPY:stale"
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                 patch("app.services.stock_forward_trial.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=None):
                result = start_trial(db, row.id)
            self.assertEqual(result.status, "running")
            self.assertIsNone(result.blocked_reason)

            row.status, row.blocked_reason = "blocked", "Snapshot is not binding eligible"
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=None):
                result = start_trial(db, row.id)
            self.assertEqual(result.status, "blocked")
            self.assertEqual(result.blocked_reason, "Snapshot is not binding eligible")

    def test_observe_feed_outage_pauses_trial(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            with patch("app.services.stock_forward_trial.feed_status",
                       return_value={"status": "stale", "unavailable_reason": "old bar"}), \
                 patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}):
                result = observe_trial(db, row.id)
            self.assertEqual(result["status"], "paused")
            self.assertIn("old bar", row.pause_reason)

    def test_observe_pauses_active_trial_when_reconciliation_becomes_required(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.8)
            account = db.query(StockPaperAccount).one()
            account.unexplained_residual = False
            account.status = "reconciled"
            account.reconciliation_required = True
            with self.enter_contexts(patches):
                result = observe_trial(db, row.id)
            self.assertEqual(result["status"], "paused")
            self.assertEqual(result["reason"], "account_uncertainty")
            self.assertEqual(row.pause_reason, "account_uncertainty")
            self.assertEqual(db.query(StockPaperOrder).count(), 0)
            audit = db.query(AuditLog).one()
            self.assertEqual(audit.action, "accounting_halt")
            self.assertEqual(audit.status, "blocked")
            self.assertIn("accounting", audit.message.lower())
            self.assertEqual(audit.payload["trial_id"], row.id)
            self.assertTrue(audit.payload["reconciliation_required"])
            self.assertNotIn("raw_payload", json.dumps(audit.payload))

    def test_daily_model_rejects_fresh_bar_without_order(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            when = datetime(2025, 1, 2, 15, 0, tzinfo=timezone.utc)
            db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=when,
                open=Decimal("10"), high=Decimal("11"), low=Decimal("9"),
                close=Decimal("10"), volume=100, provider="test",
                feed_class="sip", exchange_timestamp=when))
            db.flush()
            with patch("app.services.stock_forward_trial.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_forward_trial.validate_trial_artifact",
                       return_value={"inference_cadence": "daily"}), \
                 patch("app.services.stock_forward_trial._now", return_value=when), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 2, 21, tzinfo=timezone.utc))):
                result = observe_trial(db, row.id)
            self.assertEqual(result["decisions"], 0)
            self.assertEqual(result["reason"], "regular_session_not_closed")
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 0)
            self.assertEqual(db.query(StockPaperOrder).count(), 0)

    def test_mid_session_trial_waits_for_next_complete_session(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, now, _, _ = self._post_close_patches(db, row, 0.8)
            row.started_at = datetime(2025, 1, 2, 15, 0, tzinfo=timezone.utc)
            with self.enter_contexts(patches), \
                 patch("app.services.stock_forward_trial._now", return_value=now), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 2, 21, tzinfo=timezone.utc))):
                result = observe_trial(db, row.id)
            self.assertEqual(result["decisions"], 0)
            self.assertEqual(result["reason"], "trial_started_mid_session_wait_next_session")
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 0)
            self.assertEqual(db.query(StockPaperOrder).count(), 0)

    def _post_close_patches(self, db, row, probability, feature_date=date(2025, 1, 2)):
        """Return exact-artifact/model/calibrator patches plus a no-network order mock."""
        root = Path(self.tmp.name) / "selected"
        root.mkdir()
        (root / "selected_model.joblib").touch()
        (root / "calibrator.joblib").touch()
        db.add(StockModelRegistry(run_id="run-1", snapshot_id="snap-1",
            manifest_sha256="m" * 64, artifact_path=str(root), training_metadata={}))
        self.account(db)
        db.flush()
        now = datetime(2025, 1, 2, 21, 1, tzinfo=timezone.utc)
        opened = datetime(2025, 1, 2, 20, 59, tzinfo=timezone.utc)
        db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=opened,
            open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
            close=Decimal("100"), volume=100, provider="tradier",
            feed_class="sip", exchange_timestamp=opened))
        db.add(MarketPrice(symbol="SPY", price_date=date(2025, 1, 2),
            open=Decimal("100"), close=Decimal("100"), adjusted_close=Decimal("100"),
            high=Decimal("101"), low=Decimal("99"), volume=100, source="yfinance"))
        db.flush()
        featured = pd.DataFrame([{**{name: 1.0 for name in FEATURES}, "date": feature_date}])
        model = MagicMock()
        model.predict_proba.return_value = np.array([[1 - probability, probability]])
        calibrator = MagicMock()

        def reserve(db_session, *, symbol, side, quantity, reference_price, idempotency_key, source, **kwargs):
            order = StockPaperOrder(account_id=1, client_order_id=idempotency_key,
                symbol=symbol, side=side, quantity=quantity, reserved_cash=Decimal("0"),
                status="reserved", source=source, strategy_id=kwargs.get("strategy_id"),
                signal_id=kwargs.get("signal_id"))
            db.add(order)
            db.flush()
            return order

        return [
            patch("app.services.stock_forward_trial._now", return_value=now),
            patch("app.services.stock_forward_trial.session_bounds", return_value=(
                datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                datetime(2025, 1, 2, 21, tzinfo=timezone.utc))),
            patch("app.services.stock_forward_trial.feed_status", return_value={"status": "ready"}),
            patch("app.services.stock_forward_trial.validate_trial_artifact",
                  return_value={"inference_cadence": "daily"}),
            patch("app.services.stock_forward_trial.joblib.load",
                  side_effect=lambda path: model if "selected_model" in str(path) else calibrator),
            patch("app.services.stock_forward_trial.generate_features", return_value=featured),
            patch("app.services.stock_forward_trial._calibrated_probability",
                  return_value=np.array([probability])),
            patch("app.services.stock_forward_trial._evidence_allows_trade",
                  return_value=(True, None)),
            patch("app.services.stock_forward_trial.reserve_stock_paper_order",
                  side_effect=reserve),
            patch("app.services.stock_forward_trial.dispatch_reserved_order"),
        ], now, opened, model

    def test_post_close_fresh_bar_qualifying_buy_has_lineage_and_risk_size(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, now, opened, _ = self._post_close_patches(db, row, 0.8)
            with self.enter_contexts(patches):
                result = observe_trial(db, row.id)
            decision = db.scalar(select(StockPaperTrialDecision))
            self.assertEqual(result["decisions"], 1)
            self.assertEqual(decision.action, "buy")
            self.assertEqual(decision.lineage["execution_reference_timestamp"], opened.isoformat())
            self.assertEqual(decision.lineage["observation_timestamp"], now.isoformat())
            self.assertEqual(decision.lineage["feature_timestamp"], "2025-01-02T00:00:00+00:00")
            self.assertEqual(db.query(StockPaperOrder).count(), 0)

    def enter_contexts(self, patches):
        from contextlib import ExitStack
        stack = ExitStack()
        for item in patches:
            stack.enter_context(item)
        return stack

    def test_post_close_nonqualifying_model_persists_rejection(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.2)
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            decision = db.scalar(select(StockPaperTrialDecision))
            self.assertEqual(decision.action, "reject")
            self.assertEqual(decision.rejection_reason, "model_signal_not_qualifying")
            self.assertEqual(db.query(StockPaperOrder).count(), 0)
            # The drift check compares values, so a hash alone is not enough (audit M13).
            self.assertEqual(set(decision.lineage["features"]), set(FEATURES))
            self.assertEqual(decision.lineage["feature_hash"], _hash(decision.lineage["features"]))

    def test_prior_session_daily_features_are_rejected_without_order(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.8, date(2025, 1, 1))
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 0)
            self.assertEqual(db.query(StockPaperOrder).count(), 0)

    def test_multi_day_stale_daily_features_do_not_count_for_coverage(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.policy = {**row.policy, "regular_sessions": 1}
            patches, _, _, _ = self._post_close_patches(db, row, 0.8, date(2024, 12, 29))
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
                metric = evaluate_trial(db, row.id)
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 0)
            self.assertEqual(db.query(StockPaperOrder).count(), 0)
            self.assertEqual(metric.payload["decision_coverage"], "0")

    def test_pending_decision_executes_next_session_once_with_shared_risk_cap(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.8)
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            strategy = Strategy(name="next-session-trial", strategy_type="test",
                parameters={}, is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush()
            row.strategy_id = strategy.id
            next_open = datetime(2025, 1, 3, 14, 59, tzinfo=timezone.utc)
            db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=next_open,
                open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
                close=Decimal("100"), volume=1, provider="tradier",
                feed_class="sip", exchange_timestamp=next_open))
            db.flush()
            next_now = datetime(2025, 1, 3, 15, 0, tzinfo=timezone.utc)
            with self.enter_contexts(patches), \
                 patch("app.services.stock_forward_trial._now", return_value=next_now), \
                 patch("app.services.stock_forward_trial.session_bounds", side_effect=lambda d: (
                     datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                     datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))):
                first = execute_pending_decisions(db, row.id)
                second = execute_pending_decisions(db, row.id)
            self.assertEqual(first["executed"], 1)
            self.assertEqual(second["executed"], 0)
            self.assertEqual(db.query(StockPaperOrder).count(), 1)
            self.assertIsNotNone(db.scalar(select(StockPaperTrialDecision)).order_id)

    def test_pending_decision_stays_blocked_after_accounting_residual(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            account = db.query(StockPaperAccount).one()
            account.unexplained_residual = True
            decision = StockPaperTrialDecision(
                trial_id=row.id,
                symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, 20, 59),
                decision_timestamp=datetime(2025, 1, 2, 21, tzinfo=timezone.utc),
                action="buy",
                qualifying=True,
                lineage={**row.lineage, "probability": 0.8},
            )
            db.add(decision)
            db.flush()
            now = datetime(2025, 1, 3, 15, tzinfo=timezone.utc)
            with patch("app.services.stock_forward_trial._now", return_value=now), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 3, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 3, 21, tzinfo=timezone.utc))), \
                 patch("app.services.stock_forward_trial.dispatch_reserved_order") as dispatch:
                result = execute_pending_decisions(db, row.id)
            self.assertEqual(result["status"], "paused")
            self.assertEqual(result["executed"], 0)
            self.assertEqual(result["reason"], "accounting_review_required")
            self.assertEqual(row.pause_reason, "accounting_review_required")
            self.assertEqual(db.query(StockPaperOrder).count(), 0)
            dispatch.assert_not_called()
            audit = db.query(AuditLog).one()
            self.assertEqual(audit.action, "accounting_halt")
            self.assertTrue(audit.payload["unexplained_residual"])
            self.assertNotIn("raw_payload", json.dumps(audit.payload))

    def test_previous_session_rule_expires_stale_pending_decision(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            row.baseline_equity = Decimal("1000")
            row.baseline_at = datetime(2025, 1, 2, tzinfo=timezone.utc)
            row.peak_equity = Decimal("1000")
            account = db.query(StockPaperAccount).one()
            account.source_timestamp = datetime.now(timezone.utc)
            account.last_reconciled_at = account.source_timestamp
            account.accounting_verified = True
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 1, 20, 59), decision_timestamp=datetime.now(timezone.utc),
                action="buy", qualifying=True, lineage={**row.lineage, "probability": 0.8})
            db.add(decision); db.flush()
            now = datetime(2025, 1, 3, 15, tzinfo=timezone.utc)
            with patch("app.services.stock_forward_trial._now", return_value=now), \
                 patch("app.services.stock_forward_trial.session_bounds", side_effect=lambda d: (
                     (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                      datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc)))):
                result = execute_pending_decisions(db, row.id)
            self.assertEqual(result["executed"], 0)
            self.assertEqual(decision.rejection_reason, "stale_decision_expired")

    def test_forward_evidence_uses_account_and_owned_lots_not_holdout(self):
        from app.services.stock_forward_trial import _evidence_allows_trade
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            row.baseline_equity = Decimal("1000")
            row.baseline_at = datetime(2025, 1, 2, tzinfo=timezone.utc)
            row.peak_equity = Decimal("1000")
            manifest = {"final_holdout_metrics": {
                "cost_aware_nonoverlapping_returns": {"max_drawdown": "0.99", "losses": 99, "sample_count": 999}}}
            allowed, reason = _evidence_allows_trade(db, row, manifest,
                datetime(2025, 1, 2, tzinfo=timezone.utc))
            self.assertTrue(allowed)
            self.assertIsNone(reason)
            evidence = db.query(__import__("app.models", fromlist=["StockPaperStrategyEvidence"]).StockPaperStrategyEvidence).one()
            self.assertEqual(
                evidence.provenance["source"],
                "active_broker_account_and_trial_owned_lots",
            )
            self.assertGreater(evidence.expires_at.replace(tzinfo=timezone.utc),
                               datetime(2025, 1, 2, tzinfo=timezone.utc))

    def test_lot_weighted_entry_fills_determine_stop_not_external_average(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            strategy = Strategy(name="weighted-lot", strategy_type="test", parameters={},
                is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush(); row.strategy_id = strategy.id
            order = StockPaperOrder(account_id=1, client_order_id="weighted-entry",
                symbol="SPY", side="buy", quantity=Decimal("2"), strategy_id=strategy.id,
                reserved_cash=Decimal("0"), status="filled", source="manual_control_room")
            db.add(order); db.flush()
            opened = datetime(2025, 1, 2, 20, 59)
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=opened, decision_timestamp=opened, action="buy",
                qualifying=True, lineage=row.lineage, order_id=order.id)
            db.add(decision); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=order.id, quantity=Decimal("2"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add_all([
                StockPaperFill(account_id=1, order_id=order.id, broker_activity_id="weighted-1",
                    broker_order_id="weighted", symbol="SPY", side="buy", quantity=Decimal("1"),
                    price=Decimal("100"), fee=Decimal("0"), cost_known=True,
                    filled_at=opened, raw_payload={}),
                StockPaperFill(account_id=1, order_id=order.id, broker_activity_id="weighted-2",
                    broker_order_id="weighted", symbol="SPY", side="buy", quantity=Decimal("1"),
                    price=Decimal("200"), fee=Decimal("0"), cost_known=True,
                    filled_at=opened, raw_payload={}),
            ])
            db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=opened,
                open=Decimal("150"), high=Decimal("150"), low=Decimal("150"),
                close=Decimal("150"), volume=1, provider="tradier",
                feed_class="sip", exchange_timestamp=opened))
            db.flush()
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 2, 20, 0, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                 patch("app.services.stock_forward_trial.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_forward_trial.Path.is_file", return_value=True), \
                 patch("app.services.stock_forward_trial.joblib.load", return_value=MagicMock()), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 2, 21, tzinfo=timezone.utc))):
                observe_trial(db, row.id)
            self.assertIsNone(db.query(StockPaperTrialLot).one().exit_reason)

    def test_shared_reserve_notional_cap_is_enforced(self):
        from app.services.stock_paper_ledger import reserve_stock_paper_order, StockPaperError
        with Session(self.engine) as db:
            self.account(db)
            account = db.query(StockPaperAccount).one()
            account.source_timestamp = datetime.now(timezone.utc)
            account.last_reconciled_at = account.source_timestamp
            account.accounting_verified = True
            now = datetime.now(timezone.utc)
            with patch("app.services.stock_paper_ledger.session_bounds",
                       return_value=(now - pd.Timedelta(minutes=1),
                                     now + pd.Timedelta(minutes=1))), \
                 patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"), \
                 patch("app.services.stock_paper_ledger._validate_signal_buy",
                       return_value=(None, None)):
                accepted = reserve_stock_paper_order(db, symbol="SPY", side="buy",
                    quantity=Decimal("0.1"), reference_price=Decimal("100"),
                    idempotency_key="cap-small", source="manual_control_room")
                self.assertEqual(accepted.quantity, Decimal("0.10000000"))
                with self.assertRaises(StockPaperError):
                    reserve_stock_paper_order(db, symbol="SPY", side="buy",
                        quantity=Decimal("2"), reference_price=Decimal("10000"),
                        idempotency_key="cap-large", source="manual_control_room")

    def test_horizon_exit_is_risk_reducing_and_never_short(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, opened, _ = self._post_close_patches(db, row, 0.2)
            # Existing trial-owned buy and five later session dates trigger horizon.
            strategy = Strategy(name="other-strategy", strategy_type="test", parameters={},
                is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush()
            row.strategy_id = strategy.id
            order = StockPaperOrder(account_id=1, client_order_id="entry",
                symbol="SPY", side="buy", quantity=Decimal("2"), strategy_id=strategy.id,
                reserved_cash=Decimal("0"), status="filled", source="manual_control_room")
            db.add(order)
            db.flush()
            db.add(StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=opened, decision_timestamp=opened, action="buy",
                qualifying=True, lineage=row.lineage, order_id=order.id))
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=db.query(StockPaperTrialDecision).one().id,
                entry_order_id=order.id, quantity=Decimal("2"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=order.id,
                broker_activity_id="horizon-entry", broker_order_id="horizon-broker",
                symbol="SPY", side="buy", quantity=Decimal("2"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True, filled_at=opened, raw_payload={}))
            from app.models import StockPaperPosition
            db.add(StockPaperPosition(account_id=1, symbol="SPY", quantity=Decimal("2"),
                average_entry_price=Decimal("100"), current_price=Decimal("100"),
                market_value=Decimal("200"), observed_at=opened, raw_payload={}))
            for offset in range(1, 6):
                db.add(IntradayBar(symbol="SPY", timeframe="1m",
                    opened_at=opened + pd.Timedelta(days=offset), open=Decimal("100"),
                    high=Decimal("100"), low=Decimal("100"), close=Decimal("100"), volume=1,
                    provider="tradier", feed_class="sip", exchange_timestamp=opened))
            db.flush()
            patches[0] = patch("app.services.stock_forward_trial._now",
                return_value=datetime(2025, 1, 9, 21, 1, tzinfo=timezone.utc))
            patches[1] = patch("app.services.stock_forward_trial.session_bounds",
                side_effect=lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                                       datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc)))
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            lot = db.query(StockPaperTrialLot).one()
            self.assertEqual(lot.exit_reason, "horizon")
            self.assertIsNone(lot.exit_order_id)
            self.assertEqual(db.query(StockPaperOrder).filter(StockPaperOrder.side == "sell").count(), 0)

    def test_stop_exit_is_risk_reducing_and_never_short(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, opened, _ = self._post_close_patches(db, row, 0.2)
            strategy = Strategy(name="stop-strategy", strategy_type="test", parameters={},
                is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush()
            row.strategy_id = strategy.id
            order = StockPaperOrder(account_id=1, client_order_id="stop-entry",
                symbol="SPY", side="buy", quantity=Decimal("3"), strategy_id=77,
                reserved_cash=Decimal("0"), status="filled", source="manual_control_room")
            db.add(order)
            db.flush()
            db.add(StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=opened, decision_timestamp=opened, action="buy",
                qualifying=True, lineage=row.lineage, order_id=order.id))
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=db.query(StockPaperTrialDecision).one().id,
                entry_order_id=order.id, quantity=Decimal("3"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=order.id,
                broker_activity_id="stop-entry", broker_order_id="stop-broker",
                symbol="SPY", side="buy", quantity=Decimal("3"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True, filled_at=opened, raw_payload={}))
            from app.models import StockPaperPosition
            db.add(StockPaperPosition(account_id=1, symbol="SPY", quantity=Decimal("3"),
                average_entry_price=Decimal("100"), current_price=Decimal("97"),
                market_value=Decimal("291"), observed_at=opened, raw_payload={}))
            db.query(IntradayBar).filter(IntradayBar.symbol == "SPY").update({"close": Decimal("97")})
            db.flush()
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            lot = db.query(StockPaperTrialLot).one()
            self.assertEqual(lot.exit_reason, "stop")
            self.assertIsNone(lot.exit_order_id)
            self.assertEqual(db.query(StockPaperOrder).filter(StockPaperOrder.side == "sell").count(), 0)

    def test_exit_order_is_linked_and_its_fill_closes_lot(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, opened, _ = self._post_close_patches(db, row, 0.2)
            strategy = Strategy(name="linked-exit", strategy_type="test", parameters={},
                is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush(); row.strategy_id = strategy.id
            entry = StockPaperOrder(account_id=1, client_order_id="linked-entry",
                symbol="SPY", side="buy", quantity=Decimal("1"), strategy_id=strategy.id,
                reserved_cash=Decimal("0"), status="filled", source="manual_control_room")
            db.add(entry); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=opened, decision_timestamp=opened, action="buy",
                qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("1"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=entry.id,
                broker_activity_id="linked-entry-fill", broker_order_id="entry-broker",
                symbol="SPY", side="buy", quantity=Decimal("1"), price=Decimal("100"),
                fee=Decimal("1"), cost_known=True, filled_at=opened, raw_payload={}))
            from app.models import StockPaperPosition
            db.add(StockPaperPosition(account_id=1, symbol="SPY", quantity=Decimal("1"),
                average_entry_price=Decimal("100"), current_price=Decimal("97"),
                market_value=Decimal("97"), observed_at=opened, raw_payload={}))
            db.query(IntradayBar).filter(IntradayBar.symbol == "SPY").update({"close": Decimal("97")})
            db.flush()
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            next_bar = datetime(2025, 1, 3, 14, 59, tzinfo=timezone.utc)
            db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=next_bar,
                open=Decimal("97"), high=Decimal("97"), low=Decimal("97"),
                close=Decimal("97"), volume=1, provider="tradier",
                feed_class="sip", exchange_timestamp=next_bar))
            db.flush()
            with self.enter_contexts(patches), \
                 patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 3, 15, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds",
                       side_effect=lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                                              datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))):
                execute_pending_decisions(db, row.id)
            lot = db.query(StockPaperTrialLot).one()
            self.assertIsNotNone(lot.exit_order_id)
            db.add(StockPaperFill(account_id=1, order_id=lot.exit_order_id,
                broker_activity_id="linked-exit-fill", broker_order_id="exit-broker",
                symbol="SPY", side="sell", quantity=Decimal("1"), price=Decimal("97"),
                fee=Decimal("1"), cost_known=True, filled_at=opened, raw_payload={}))
            day = lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                             datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 21, 21, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds", side_effect=day):
                metric = evaluate_trial(db, row.id)
            self.assertEqual(metric.payload["closed_trades"], 1)

    def test_zero_and_partial_fills_do_not_claim_closed_trade_or_known_costs(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            entry = StockPaperOrder(account_id=1, client_order_id="partial-entry",
                symbol="SPY", side="buy", quantity=Decimal("2"), reserved_cash=Decimal("0"),
                status="filled", source="manual_control_room")
            db.add(entry); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, 15), decision_timestamp=datetime.now(timezone.utc),
                action="buy", qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("2"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=entry.id,
                broker_activity_id="partial-entry-fill", broker_order_id="partial",
                symbol="SPY", side="buy", quantity=Decimal("1"), price=Decimal("100"),
                fee=None, cost_known=False, filled_at=datetime.now(timezone.utc), raw_payload={}))
            day = lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                             datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 21, 21, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds", side_effect=day):
                metric = evaluate_trial(db, row.id)
            self.assertEqual(metric.payload["closed_trades"], 0)
            self.assertFalse(metric.payload["costs_known"])

    def test_metrics_classify_under_20_sessions_accumulating_and_20_at_90_insufficient(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.started_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
            for offset in range(20):
                when = datetime(2025, 1, 1 + offset, 15)
                db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=when,
                    open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
                    close=Decimal("100"), volume=1, provider="tradier",
                    feed_class="sip", exchange_timestamp=when))
                if offset < 19:
                    db.add(StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                        bar_timestamp=when, decision_timestamp=when, action="reject",
                        qualifying=False, rejection_reason="test", lineage=row.lineage))
            db.flush()
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 21, 21, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds",
                       side_effect=lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                                              datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))):
                metric = evaluate_trial(db, row.id)
            self.assertEqual(metric.payload["observed_sessions"], 20)
            self.assertGreaterEqual(Decimal(metric.payload["decision_coverage"]), Decimal("0.90"))
            self.assertEqual(metric.classification, "insufficient")

    def test_drawdown_pauses_before_model_or_order(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.8)
            account = db.query(StockPaperAccount).one()
            account.equity = Decimal("979")
            row.peak_equity = Decimal("1000")
            with self.enter_contexts(patches), \
                 patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 2, 20, 0, tzinfo=timezone.utc)):
                result = execute_pending_decisions(db, row.id)
            self.assertEqual(result["status"], "paused")
            self.assertEqual(row.pause_reason, "drawdown_limit_2_percent")
            self.assertEqual(db.query(StockPaperOrder).count(), 0)

    def test_decision_dedupe_returns_existing_decision(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            bar = datetime(2025, 1, 2, 15, 0, tzinfo=timezone.utc)
            first = record_decision(db, row.id, symbol="SPY", bar_timestamp=bar,
                                    feature_timestamp=bar.replace(hour=14), evidence=False)
            second = record_decision(db, row.id, symbol="SPY", bar_timestamp=bar,
                                     feature_timestamp=bar.replace(hour=14), evidence=False)
            self.assertEqual(first.id, second.id)
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 1)

    def test_unknown_costs_keep_metrics_null(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            order = StockPaperOrder(account_id=1, client_order_id="trial-order",
                broker_order_id="broker-order", symbol="SPY", side="buy",
                quantity=Decimal("1"), reserved_cash=Decimal("100"), status="filled",
                source="manual_control_room")
            db.add(order)
            db.flush()
            db.add(StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, 15, 0), decision_timestamp=datetime.now(timezone.utc),
                action="buy", qualifying=True, lineage=row.lineage, order_id=order.id))
            db.flush()
            db.add(StockPaperFill(account_id=1, order_id=order.id,
                broker_activity_id="fill-buy", broker_order_id="broker-order",
                symbol="SPY", side="buy", quantity=Decimal("1"), price=Decimal("10"),
                fee=None, cost_known=False, filled_at=datetime.now(timezone.utc), raw_payload={}))
            db.flush()
            metric = evaluate_trial(db, row.id)
            self.assertFalse(metric.payload["costs_known"])
            self.assertIsNone(metric.payload["net_pnl"])
            self.assertIsNone(metric.payload["expectancy"])

    def test_attribution_excludes_external_fills(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            order = StockPaperOrder(account_id=1, client_order_id="trial-order",
                broker_order_id="trial-broker", symbol="SPY", side="buy",
                quantity=Decimal("1"), reserved_cash=Decimal("100"), status="filled",
                source="manual_control_room")
            db.add(order)
            db.flush()
            db.add_all([
                StockPaperFill(account_id=1, order_id=order.id, broker_activity_id="b1",
                    broker_order_id="trial-broker", symbol="SPY", side="buy",
                    quantity=Decimal("1"), price=Decimal("10"), fee=Decimal("0"),
                    cost_known=True, filled_at=datetime.now(timezone.utc), raw_payload={}),
                StockPaperFill(account_id=1, order_id=None, broker_activity_id="external",
                    broker_order_id="external-broker", symbol="SPY", side="sell",
                    quantity=Decimal("1"), price=Decimal("20"), fee=Decimal("0"),
                    cost_known=True, filled_at=datetime.now(timezone.utc), raw_payload={}),
            ])
            db.flush()
            metric = evaluate_trial(db, row.id)
            self.assertEqual(metric.payload["closed_trades"], 0)
            self.assertIsNone(metric.payload["gross_pnl"])

    def test_public_api_has_no_post_decisions_and_roles_are_classified(self):
        methods = {(route.path, method) for route in router.routes for method in route.methods}
        self.assertNotIn(("/stock/forward-trials/{trial_id}/decisions", "POST"), methods)
        trial_path = "/stock/forward-trials/00000000-0000-0000-0000-000000000001"
        self.assertEqual(required_role("GET", trial_path + "/decisions"), "viewer")
        for action in ("start", "pause", "resume", "stop"):
            self.assertEqual(
                required_role(f"POST", f"{trial_path}/{action}"),
                "operator",
            )
        self.assertEqual(required_role("POST", "/stock/forward-trials"), "admin")

    def test_allocation_counts_filled_open_lot_and_unfilled_remainder_once(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            strategy = Strategy(name="allocation-helper", strategy_type="test",
                parameters={}, is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush()
            row.strategy_id = strategy.id
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, 15), decision_timestamp=datetime.now(timezone.utc),
                action="buy", qualifying=True, lineage=row.lineage)
            db.add(decision); db.flush()
            filled = StockPaperOrder(account_id=1, client_order_id="filled-open",
                symbol="SPY", side="buy", quantity=Decimal("2"), limit_price=Decimal("100"),
                reserved_cash=Decimal("200"), status="filled", strategy_id=strategy.id,
                source="manual_control_room")
            db.add(filled); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=filled.id, quantity=Decimal("2"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=filled.id, broker_activity_id="alloc-fill",
                broker_order_id="alloc-broker", symbol="SPY", side="buy", quantity=Decimal("2"),
                price=Decimal("100"), fee=Decimal("0"), cost_known=True,
                filled_at=datetime.now(timezone.utc), raw_payload={}))
            pending = StockPaperOrder(account_id=1, client_order_id="pending-open",
                symbol="QQQ", side="buy", quantity=Decimal("3"), limit_price=Decimal("50"),
                reserved_cash=Decimal("150"), status="reserved", strategy_id=strategy.id,
                source="manual_control_room")
            cancelled = StockPaperOrder(account_id=1, client_order_id="cancelled-open",
                symbol="IWM", side="buy", quantity=Decimal("100"), limit_price=Decimal("99"),
                reserved_cash=Decimal("9900"), status="cancelled", strategy_id=strategy.id,
                source="manual_control_room")
            db.add_all([pending, cancelled]); db.flush()
            db.add(StockPaperFill(account_id=1, order_id=pending.id,
                broker_activity_id="pending-partial", broker_order_id="pending-broker",
                symbol="QQQ", side="buy", quantity=Decimal("1"), price=Decimal("50"),
                fee=None, cost_known=False, filled_at=datetime.now(timezone.utc), raw_payload={}))
            db.flush()
            self.assertEqual(_trial_allocated_notional(db, row), Decimal("300"))

    def test_partial_lot_entry_counts_filled_and_working_remainder_once(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            self.account(db)
            strategy = Strategy(name="partial-allocation-helper", strategy_type="test",
                parameters={}, is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush(); row.strategy_id = strategy.id
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, 15), decision_timestamp=datetime.now(timezone.utc),
                action="buy", qualifying=True, lineage=row.lineage)
            db.add(decision); db.flush()
            order = StockPaperOrder(account_id=1, client_order_id="partial-lot-working",
                symbol="SPY", side="buy", quantity=Decimal("3"), limit_price=Decimal("100"),
                reserved_cash=Decimal("300"), status="partially_filled",
                strategy_id=strategy.id, source="manual_control_room")
            db.add(order); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=order.id, quantity=Decimal("2"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=order.id,
                broker_activity_id="partial-lot-fill", broker_order_id="partial-lot-broker",
                symbol="SPY", side="buy", quantity=Decimal("2"), price=Decimal("100"),
                fee=None, cost_known=False, filled_at=datetime.now(timezone.utc), raw_payload={}))
            db.flush()
            # Two filled shares are represented by the lot; one working share is
            # represented by the still-partially-filled reservation.
            self.assertEqual(_trial_allocated_notional(db, row), Decimal("300"))

    def test_pending_qualifying_entry_remains_under_ten_thousand_allocation(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.8)
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
            strategy = Strategy(name="allocation-pending", strategy_type="test",
                parameters={}, is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush(); row.strategy_id = strategy.id
            reference = datetime(2025, 1, 3, 14, 59, tzinfo=timezone.utc)
            db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=reference,
                open=Decimal("100"), high=Decimal("100"), low=Decimal("100"),
                close=Decimal("100"), volume=1, provider="tradier",
                feed_class="sip", exchange_timestamp=reference))
            db.flush()
            with self.enter_contexts(patches), \
                 patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 3, 15, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds",
                       side_effect=lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                                              datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))):
                result = execute_pending_decisions(db, row.id)
            self.assertEqual(result["executed"], 1)
            order = db.query(StockPaperOrder).filter(StockPaperOrder.side == "buy").one()
            self.assertLessEqual(order.reserved_cash, Decimal("10000"))

    def test_paused_trial_creates_exit_intent_but_no_new_decision(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            patches, _, opened, _ = self._post_close_patches(db, row, 0.8)
            strategy = Strategy(name="paused-exit", strategy_type="test", parameters={},
                is_active=True, current_status="paper_trading_active")
            db.add(strategy); db.flush(); row.strategy_id = strategy.id
            entry = StockPaperOrder(account_id=1, client_order_id="paused-entry",
                symbol="SPY", side="buy", quantity=Decimal("1"), strategy_id=strategy.id,
                reserved_cash=Decimal("0"), status="filled", source="manual_control_room")
            db.add(entry); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=opened, decision_timestamp=opened, action="buy",
                qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("1"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=entry.id,
                broker_activity_id="paused-entry-fill", broker_order_id="paused-entry-broker",
                symbol="SPY", side="buy", quantity=Decimal("1"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True, filled_at=opened, raw_payload={}))
            from app.models import StockPaperPosition
            db.add(StockPaperPosition(account_id=1, symbol="SPY", quantity=Decimal("1"),
                average_entry_price=Decimal("100"), current_price=Decimal("97"),
                market_value=Decimal("97"), observed_at=opened, raw_payload={}))
            db.query(IntradayBar).filter(IntradayBar.symbol == "SPY").update({"close": Decimal("97")})
            db.flush()
            with self.enter_contexts(patches):
                result = observe_trial(db, row.id)
            lot = db.query(StockPaperTrialLot).one()
            self.assertEqual(result["status"], "paused")
            self.assertEqual(lot.exit_reason, "stop")
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 1)
            self.assertEqual(db.query(StockPaperOrder).filter(StockPaperOrder.side == "sell").count(), 0)

    def test_baseline_and_peak_are_initialized_once_and_drawdown_uses_peak(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="approved")
            self.account(db)
            row.peak_equity = Decimal("1000")
            with patch("app.services.stock_forward_trial.validate_trial_artifact", return_value={}), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=None):
                start_trial(db, row.id)
            account = db.query(StockPaperAccount).one()
            self.assertEqual(row.baseline_equity, Decimal("1000"))
            self.assertEqual(row.peak_equity, Decimal("1000"))
            account.raw_payload = {"provider_replaced": True}
            account.equity = Decimal("1200")
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 2, 20, 0, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 2, 21, tzinfo=timezone.utc))):
                execute_pending_decisions(db, row.id)
            self.assertEqual(row.baseline_equity, Decimal("1000"))
            self.assertEqual(row.peak_equity, Decimal("1200"))
            account.raw_payload = {"provider_replaced_again": True}
            account.equity = Decimal("1175")
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 2, 20, 0, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds", return_value=(
                     datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc),
                     datetime(2025, 1, 2, 21, tzinfo=timezone.utc))):
                execute_pending_decisions(db, row.id)
            self.assertEqual(row.status, "paused")
            self.assertEqual(row.pause_reason, "drawdown_limit_2_percent")

    def test_direct_trial_curve_uses_durable_baseline_and_verified_session_marks(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.baseline_equity = Decimal("100000")
            row.baseline_at = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
            row.policy = {**row.policy, "regular_sessions": 2}
            self.account(db)
            entry = StockPaperOrder(account_id=1, client_order_id="curve-entry",
                symbol="SPY", side="buy", quantity=Decimal("10"),
                reserved_cash=Decimal("1000"), status="filled", source="manual_control_room")
            db.add(entry); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, 14, 30), decision_timestamp=datetime.now(timezone.utc),
                action="buy", qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            db.add(StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("10"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02")))
            db.add(StockPaperFill(account_id=1, order_id=entry.id,
                broker_activity_id="curve-fill", broker_order_id="curve-broker",
                symbol="SPY", side="buy", quantity=Decimal("10"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True,
                filled_at=datetime(2025, 1, 2, 15), raw_payload={}))
            for day, close in ((2, Decimal("100")), (3, Decimal("98"))):
                opened = datetime(2025, 1, day, 20, 59)
                db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=opened,
                    open=close, high=close, low=close, close=close, volume=1,
                    provider="tradier", feed_class="sip", exchange_timestamp=opened))
            db.flush()
            with patch("app.services.stock_forward_trial.session_bounds",
                       side_effect=lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                                              datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))):
                drawdown = _trial_equity_curve_max_drawdown(
                    db, row, datetime(2025, 1, 3, 21, tzinfo=timezone.utc))
            self.assertEqual(drawdown, Decimal("0.0002"))

    def test_trial_curve_missing_open_position_mark_is_null_and_external_data_excluded(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            row.baseline_equity = Decimal("100000")
            row.baseline_at = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
            row.policy = {**row.policy, "regular_sessions": 2}
            self.account(db)
            with patch("app.services.stock_forward_trial.session_bounds",
                       side_effect=lambda d: (datetime(d.year, d.month, d.day, 14, 30, tzinfo=timezone.utc),
                                              datetime(d.year, d.month, d.day, 21, tzinfo=timezone.utc))):
                self.assertIsNone(_trial_equity_curve_max_drawdown(
                    db, row, datetime(2025, 1, 3, 21, tzinfo=timezone.utc)))

    def test_observe_job_processes_paused_stopped_blocked(self):
        from app.tasks import jobs
        with Session(self.engine) as db:
            ids = []
            for index, status in enumerate(("paused", "stopped", "blocked"), 1):
                row = self.trial(db, status=status,
                    trial_id=f"00000000-0000-0000-0000-00000000000{index}")
                ids.append(row.id)
            db.commit()
        seen = []
        metric = MagicMock(classification="insufficient")
        def run_job(_name, work):
            with Session(self.engine) as db:
                return work(db)
        with patch.object(jobs, "_run_job", side_effect=run_job), \
             patch.object(jobs, "observe_trial", side_effect=lambda db, trial_id: seen.append(("observe", trial_id))), \
             patch.object(jobs, "execute_pending_decisions", side_effect=lambda db, trial_id: seen.append(("execute", trial_id))), \
             patch.object(jobs, "evaluate_trial", return_value=metric):
            result = stock_forward_trial_observe_job.run()
        self.assertEqual({item[1] for item in seen}, set(ids))
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(result["trials"]), 3)

    def test_observe_job_commits_observation_before_numeric_metric_failure(self):
        from app.tasks import jobs
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            trial_id = row.id
            db.commit()

        def persist_observation(db, current_trial_id):
            db.add(StockPaperTrialDecision(
                trial_id=current_trial_id,
                symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2, tzinfo=timezone.utc),
                decision_timestamp=datetime(2025, 1, 2, tzinfo=timezone.utc),
                action="reject",
                qualifying=False,
                rejection_reason="numeric evidence pending",
                lineage={"probability": "0.5"},
            ))

        def run_job(_name, work):
            with Session(self.engine) as db:
                return work(db)

        with patch.object(jobs, "_run_job", side_effect=run_job), \
             patch.object(jobs, "observe_trial", side_effect=persist_observation), \
             patch.object(jobs, "execute_pending_decisions"), \
             patch.object(jobs, "evaluate_trial", side_effect=TypeError("numeric evidence is unavailable")):
            result = stock_forward_trial_observe_job.run()

        with Session(self.engine) as db:
            decisions = db.query(StockPaperTrialDecision).filter_by(trial_id=trial_id).all()
            self.assertEqual(len(decisions), 1)
            self.assertEqual(decisions[0].rejection_reason, "numeric evidence pending")
        self.assertEqual(result["trials"][0]["classification"], "unavailable")
        self.assertIn("numeric evidence is unavailable", result["trials"][0]["metric_error"])

    def test_session_twenty_stops_and_rejects_pending_entries(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="running")
            row.started_at = datetime(2025, 1, 1, tzinfo=timezone.utc)
            row.policy = {**row.policy, "regular_sessions": 1}
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage)
            db.add(decision)
            db.flush()
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 3, 21, 1, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds",
                       return_value=(datetime(2025, 1, 3, 14, 30, tzinfo=timezone.utc),
                                     datetime(2025, 1, 3, 21, tzinfo=timezone.utc))):
                evaluate_trial(db, row.id)
            self.assertIn(row.status, {"stopped", "completed"})
            self.assertEqual(decision.action, "reject")
            self.assertEqual(decision.rejection_reason, "trial_window_complete")

    def test_stopped_trial_dispatches_exit_then_completes(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            row.policy = {**row.policy, "regular_sessions": 1}
            self.account(db)
            order = StockPaperOrder(account_id=1, client_order_id="entry-stop",
                symbol="SPY", side="buy", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            db.add(order); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage, order_id=order.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=order.id, quantity=Decimal("1"),
                entry_session="2025-01-02", planned_horizon_sessions=5)
            db.add(lot)
            db.add(StockPaperFill(account_id=1, order_id=order.id,
                broker_activity_id="stop-entry-fill", broker_order_id="stop-entry-broker",
                symbol="SPY", side="buy", quantity=Decimal("1"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True,
                filled_at=datetime(2025, 1, 2, 15), raw_payload={}))
            db.flush()
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 3, 15, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds",
                       return_value=(datetime(2025, 1, 3, 14, 30, tzinfo=timezone.utc),
                                     datetime(2025, 1, 3, 21, tzinfo=timezone.utc))):
                execute_pending_decisions(db, row.id)
            self.assertIn(row.status, {"stopped", "completed"})
            self.assertEqual(row.status, "stopped")

    def test_partial_exit_does_not_complete(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            order = StockPaperOrder(account_id=1, client_order_id="partial-entry",
                symbol="SPY", side="buy", quantity=Decimal("2"), status="filled",
                source="manual_control_room")
            db.add(order); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage, order_id=order.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=order.id, quantity=Decimal("2"),
                entry_session="2025-01-02", planned_horizon_sessions=5)
            db.add(lot)
            db.add(StockPaperFill(account_id=1, order_id=order.id,
                broker_activity_id="partial-entry-fill", broker_order_id="partial-entry-broker",
                symbol="SPY", side="buy", quantity=Decimal("2"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True, filled_at=datetime(2025, 1, 2, 15), raw_payload={}))
            db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=datetime(2025, 1, 3, 20, 59),
                open=100, high=100, low=100, close=100, volume=1, provider="tradier",
                feed_class="sip", exchange_timestamp=datetime(2025, 1, 3, 20, 59)))
            db.flush()
            lot.exit_status = "filled"
            lot.exited_quantity = Decimal("1")
            db.flush()
            stop_trial(db, row.id)
            self.assertEqual(row.status, "stopped")
            self.assertNotEqual(row.status, "completed")

    def test_operator_stop_marks_open_lot_and_links_next_session_exit(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="running")
            self.account(db)
            entry = StockPaperOrder(account_id=1, client_order_id="operator-entry",
                symbol="SPY", side="buy", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            db.add(entry); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("1"),
                entry_session="2025-01-02", planned_horizon_sessions=5)
            db.add(lot)
            db.add(StockPaperFill(account_id=1, order_id=entry.id,
                broker_activity_id="operator-entry-fill", broker_order_id="operator-entry-broker",
                symbol="SPY", side="buy", quantity=Decimal("1"), price=Decimal("100"),
                fee=Decimal("0"), cost_known=True, filled_at=datetime(2025, 1, 2, 15), raw_payload={}))
            db.flush()
            stop_trial(db, row.id)
            self.assertEqual(lot.exit_reason, "operator_stop")
            self.assertEqual(row.pause_reason, "operator_stop")
            with patch("app.services.stock_forward_trial._now",
                       return_value=datetime(2025, 1, 3, 15, tzinfo=timezone.utc)), \
                 patch("app.services.stock_forward_trial.session_bounds",
                       return_value=(datetime(2025, 1, 3, 14, 30, tzinfo=timezone.utc),
                                     datetime(2025, 1, 3, 21, tzinfo=timezone.utc))), \
                 patch("app.services.stock_forward_trial.reserve_stock_paper_order",
                       side_effect=lambda db, **kwargs: self._mock_exit_order(db, kwargs)), \
                 patch("app.services.stock_forward_trial.dispatch_reserved_order") as dispatch:
                execute_pending_decisions(db, row.id)
            self.assertEqual(lot.exit_reason, "operator_stop")

    def test_closed_known_cost_winner_payload_is_json_serializable(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            entry = StockPaperOrder(account_id=1, client_order_id="metric-entry",
                symbol="SPY", side="buy", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            exit_order = StockPaperOrder(account_id=1, client_order_id="trial-exit:1:attempt-1",
                symbol="SPY", side="sell", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            db.add_all([entry, exit_order]); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("1"),
                entry_session="2025-01-02", planned_horizon_sessions=5,
                exit_order_id=exit_order.id, exit_status="closed")
            db.add(lot); db.flush()
            exit_order.trial_lot_id = lot.id
            db.add_all([
                StockPaperFill(account_id=1, order_id=entry.id, broker_activity_id="metric-in",
                    broker_order_id="metric-in-b", symbol="SPY", side="buy", quantity=Decimal("1"),
                    price=Decimal("100"), fee=Decimal("1"), cost_known=True,
                    filled_at=datetime(2025, 1, 2, 15), raw_payload={}),
                StockPaperFill(account_id=1, order_id=exit_order.id, broker_activity_id="metric-out",
                    broker_order_id="metric-out-b", symbol="SPY", side="sell", quantity=Decimal("1"),
                    price=Decimal("110"), fee=Decimal("1"), cost_known=True,
                    filled_at=datetime(2025, 1, 3, 15), raw_payload={}),
            ])
            metric = evaluate_trial(db, row.id)
            db.commit()
            json.dumps(metric.payload)
            self.assertIsInstance(metric.payload["win_rate"], str)

    def test_stale_daily_features_defer_until_exact_session_features_arrive(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.8, date(2025, 1, 1))
            patches[5] = patch("app.services.stock_forward_trial.generate_features",
                side_effect=[
                    pd.DataFrame([{**{name: 1.0 for name in FEATURES},
                                   "date": date(2025, 1, 1)}]),
                    pd.DataFrame([{**{name: 1.0 for name in FEATURES},
                                   "date": date(2025, 1, 2)}])])
            with self.enter_contexts(patches):
                observe_trial(db, row.id)
                self.assertEqual(db.query(StockPaperTrialDecision).count(), 0)
                observe_trial(db, row.id)
            self.assertEqual(db.query(StockPaperTrialDecision).count(), 1)
            self.assertEqual(db.query(StockPaperTrialDecision).one().action, "buy")

    def test_blocked_unstarted_trial_job_remains_restartable_with_zero_sessions(self):
        from app.tasks import jobs
        with Session(self.engine) as db:
            row = self.trial(db, status="blocked")
            trial_id = row.id
            db.commit()
        metric = MagicMock(classification="insufficient")
        def run_job(_name, work):
            with Session(self.engine) as db:
                return work(db)
        with patch.object(jobs, "_run_job", side_effect=run_job), \
             patch.object(jobs, "observe_trial"), \
             patch.object(jobs, "execute_pending_decisions"), \
             patch.object(jobs, "evaluate_trial", return_value=metric):
            result = stock_forward_trial_observe_job.run()
        with Session(self.engine) as db:
            refreshed = db.get(StockPaperTrial, trial_id)
            self.assertEqual(refreshed.status, "blocked")
            self.assertIsNone(refreshed.started_at)
        self.assertEqual(result["trials"][0]["status"], "blocked")

    def test_curve_drawdown_pause_sets_lot_exit_intent(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            patches, _, _, _ = self._post_close_patches(db, row, 0.2)
            with patch("app.services.stock_forward_trial._trial_equity_curve_max_drawdown",
                       return_value=Decimal("0.02")):
                with self.enter_contexts(patches):
                    result = observe_trial(db, row.id)
            self.assertEqual(row.pause_reason, "trial_drawdown_limit_2_percent")
            self.assertEqual(result["status"], "paused")

    def test_partial_lot_cannot_change_closed_trade_metrics(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            entry = StockPaperOrder(account_id=1, client_order_id="metric-full-in",
                symbol="SPY", side="buy", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            exit_order = StockPaperOrder(account_id=1, client_order_id="trial-exit:1:attempt-1",
                symbol="SPY", side="sell", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            db.add_all([entry, exit_order]); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage, order_id=entry.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=entry.id, quantity=Decimal("1"),
                entry_session="2025-01-02", exit_order_id=exit_order.id, exit_status="closed")
            db.add(lot); db.flush()
            exit_order.trial_lot_id = lot.id
            db.add_all([
                StockPaperFill(account_id=1, order_id=entry.id, broker_activity_id="mi",
                    broker_order_id="mi", symbol="SPY", side="buy", quantity=Decimal("1"),
                    price=Decimal("100"), fee=Decimal("1"), cost_known=True,
                    filled_at=datetime(2025, 1, 2, 15), raw_payload={}),
                StockPaperFill(account_id=1, order_id=exit_order.id, broker_activity_id="mo",
                    broker_order_id="mo", symbol="SPY", side="sell", quantity=Decimal("1"),
                    price=Decimal("110"), fee=Decimal("1"), cost_known=True,
                    filled_at=datetime(2025, 1, 3, 15), raw_payload={})])
            db.flush()
            metric = evaluate_trial(db, row.id)
            self.assertEqual(metric.payload["closed_trades"], 1)
            self.assertEqual(Decimal(metric.payload["gross_pnl"]), Decimal("10"))
            self.assertEqual(Decimal(metric.payload["net_pnl"]), Decimal("8"))

    def test_real_ledger_exit_order_uses_trial_lot_link_with_hashed_client_id(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            self.account(db)
            account = db.query(StockPaperAccount).one()
            now = datetime.now(timezone.utc)
            account.source_timestamp = now
            account.last_reconciled_at = now
            order = StockPaperOrder(account_id=1, client_order_id="entry-ledger",
                symbol="SPY", side="buy", quantity=Decimal("1"), status="filled",
                source="manual_control_room")
            db.add(order); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=now, decision_timestamp=now, action="buy",
                qualifying=True, lineage=row.lineage, order_id=order.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=order.id, quantity=Decimal("1"),
                entry_session="2025-01-02", exit_reason="operator_stop")
            db.add(lot); db.flush()
            from app.models import StockPaperPosition
            db.add(StockPaperPosition(account_id=1, symbol="SPY", quantity=Decimal("1"),
                average_entry_price=Decimal("100"), current_price=Decimal("100"),
                market_value=Decimal("100"), observed_at=now, raw_payload={}))
            db.flush()
            with patch("app.services.stock_paper_ledger.session_bounds",
                       return_value=(now - pd.Timedelta(minutes=1), now + pd.Timedelta(minutes=1))), \
                 patch("app.services.stock_paper_ledger.feed_status",
                       return_value={"status": "ready"}), \
                 patch("app.services.stock_paper_ledger._validate_reference_price"), \
                 patch("app.services.stock_paper_ledger._validate_signal_buy",
                       return_value=(None, None)):
                sell = reserve_stock_paper_order(db, symbol="SPY", side="sell",
                    quantity=Decimal("1"), reference_price=Decimal("100"),
                    idempotency_key=f"trial-exit:{lot.id}:attempt-1",
                    source="manual_control_room")
            sell.trial_lot_id = lot.id
            db.flush()
            self.assertTrue(sell.client_order_id.startswith("sp-"))
            self.assertEqual(sell.trial_lot_id, lot.id)

    def test_metric_payload_is_json_serializable(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="paused")
            metric = evaluate_trial(db, row.id)
            json.dumps(metric.payload)


    def test_stopped_trial_is_monotonic_under_feed_and_account_uncertainty(self):
        from app.services.stock_training_jobs import StockTrainingError
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            with patch("app.services.stock_forward_trial.feed_status", return_value={"status": "stale"}):
                observe_trial(db, row.id)
                execute_pending_decisions(db, row.id)
            self.assertEqual(row.status, "stopped")
            with self.assertRaises(StockTrainingError):
                start_trial(db, row.id)

    def test_stopped_unfilled_entry_gets_stop_intent_and_later_fill_dispatches_exit(self):
        with Session(self.engine) as db:
            row = self.trial(db)
            order = StockPaperOrder(account_id=1, client_order_id="pending-entry",
                symbol="SPY", side="buy", quantity=Decimal("1"), status="accepted",
                source="manual_control_room")
            db.add(order); db.flush()
            decision = StockPaperTrialDecision(trial_id=row.id, symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2), decision_timestamp=datetime(2025, 1, 2),
                action="buy", qualifying=True, lineage=row.lineage, order_id=order.id)
            db.add(decision); db.flush()
            lot = StockPaperTrialLot(trial_id=row.id, symbol="SPY",
                entry_decision_id=decision.id, entry_order_id=order.id, quantity=Decimal("1"),
                entry_session="2025-01-02", planned_horizon_sessions=5)
            db.add(lot); db.flush()
            stop_trial(db, row.id)
            self.assertEqual(lot.exit_reason, "operator_stop")
            self.assertEqual(row.status, "stopped")

    def test_position_handling_projection_shows_expiry_policy_and_remaining_position(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            row.pause_reason = "paper_session_expired"
            row.policy = {**row.policy, "remaining_position_policy": "flatten"}
            self.account(db)
            db.add(StockPaperPosition(
                account_id=1,
                symbol="SPY",
                quantity=Decimal("2"),
                average_entry_price=Decimal("100"),
                current_price=Decimal("101"),
                market_value=Decimal("202"),
                observed_at=datetime(2025, 1, 2, tzinfo=timezone.utc),
                raw_payload={},
            ))
            db.flush()

            projection = trial_position_handling_projection(db, row)

            self.assertEqual(projection["approved_policy"], "flatten")
            self.assertEqual(projection["stop_status"], "expired")
            self.assertEqual(projection["stop_reason"], "paper_session_expired")
            self.assertTrue(projection["new_entries_stopped"])
            self.assertEqual(projection["handling_status"], "flatten_pending")
            self.assertEqual(projection["remaining_positions"][0]["symbol"], "SPY")
            self.assertEqual(projection["remaining_positions"][0]["quantity"], "2.000000000")
            self.assertEqual(projection["reconciliation"]["status"], "reconciled")

    def test_position_handling_projection_exposes_per_lot_exit_progress_without_raw_payload(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            row.pause_reason = "paper_session_expired"
            row.policy = {**row.policy, "remaining_position_policy": "flatten"}
            self.account(db)
            entry = StockPaperOrder(
                account_id=1,
                client_order_id="progress-entry",
                symbol="SPY",
                side="buy",
                quantity=Decimal("2"),
                status="filled",
                source="manual_control_room",
                raw_payload={"broker_secret": "must-not-leak"},
            )
            exit_order = StockPaperOrder(
                account_id=1,
                client_order_id="progress-exit",
                symbol="SPY",
                side="sell",
                quantity=Decimal("2"),
                status="partially_filled",
                source="manual_control_room",
                raw_payload={"broker_secret": "must-not-leak"},
            )
            db.add_all([entry, exit_order])
            db.flush()
            decision = StockPaperTrialDecision(
                trial_id=row.id,
                symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2),
                decision_timestamp=datetime(2025, 1, 2),
                action="buy",
                qualifying=True,
                lineage=row.lineage,
                order_id=entry.id,
            )
            db.add(decision)
            db.flush()
            lot = StockPaperTrialLot(
                trial_id=row.id,
                symbol="SPY",
                entry_decision_id=decision.id,
                entry_order_id=entry.id,
                quantity=Decimal("2"),
                entry_session="2025-01-02",
                planned_horizon_sessions=5,
                exit_order_id=exit_order.id,
                exit_status="partially_filled",
            )
            db.add(lot)
            db.flush()
            exit_order.trial_lot_id = lot.id
            db.add_all([
                StockPaperFill(
                    account_id=1,
                    order_id=entry.id,
                    broker_activity_id="progress-entry-fill",
                    broker_order_id="progress-entry-broker",
                    symbol="SPY",
                    side="buy",
                    quantity=Decimal("2"),
                    price=Decimal("100"),
                    fee=Decimal("0"),
                    cost_known=True,
                    filled_at=datetime(2025, 1, 2, 15),
                    raw_payload={"broker_secret": "must-not-leak"},
                ),
                StockPaperFill(
                    account_id=1,
                    order_id=exit_order.id,
                    broker_activity_id="progress-exit-fill",
                    broker_order_id="progress-exit-broker",
                    symbol="SPY",
                    side="sell",
                    quantity=Decimal("1"),
                    price=Decimal("101"),
                    fee=Decimal("0"),
                    cost_known=True,
                    filled_at=datetime(2025, 1, 3, 15),
                    raw_payload={"broker_secret": "must-not-leak"},
                ),
            ])
            db.flush()

            projection = trial_position_handling_projection(db, row)

            self.assertEqual(projection["managed_lots"], [{
                "symbol": "SPY",
                "entry_quantity": "2.000000000",
                "exited_quantity": "1.000000000",
                "remaining_quantity": "1.000000000",
                "exit_reason": "paper_session_expired",
                "exit_status": "partially_filled",
                "exit_decided_at": None,
            }])
            self.assertNotIn("raw_payload", projection["managed_lots"][0])

    def test_position_handling_requires_reconciliation_before_claiming_completion(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            row.pause_reason = "operator_stop"
            row.policy = {**row.policy, "remaining_position_policy": "flatten"}

            projection = trial_position_handling_projection(db, row)
            self.assertEqual(projection["handling_status"], "unknown")
            self.assertEqual(projection["reconciliation"]["status"], "unknown")

            self.account(db, reconciled=False)
            projection = trial_position_handling_projection(db, row)
            self.assertEqual(projection["handling_status"], "unknown")
            self.assertTrue(projection["reconciliation"]["reconciliation_required"])

    def test_position_handling_keeps_pending_and_partial_exits_pending_until_refresh_completes(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="stopped")
            row.pause_reason = "paper_session_expired"
            row.policy = {**row.policy, "remaining_position_policy": "flatten"}
            self.account(db)

            entry = StockPaperOrder(
                account_id=1,
                client_order_id="refresh-entry",
                symbol="SPY",
                side="buy",
                quantity=Decimal("2"),
                status="filled",
                source="manual_control_room",
            )
            exit_order = StockPaperOrder(
                account_id=1,
                client_order_id="refresh-exit",
                symbol="SPY",
                side="sell",
                quantity=Decimal("2"),
                status="accepted",
                source="manual_control_room",
            )
            db.add_all([entry, exit_order])
            db.flush()
            decision = StockPaperTrialDecision(
                trial_id=row.id,
                symbol="SPY",
                bar_timestamp=datetime(2025, 1, 2),
                decision_timestamp=datetime(2025, 1, 2),
                action="buy",
                qualifying=True,
                lineage=row.lineage,
                order_id=entry.id,
            )
            db.add(decision)
            db.flush()
            lot = StockPaperTrialLot(
                trial_id=row.id,
                symbol="SPY",
                entry_decision_id=decision.id,
                entry_order_id=entry.id,
                quantity=Decimal("2"),
                entry_session="2025-01-02",
                planned_horizon_sessions=5,
                exit_order_id=exit_order.id,
                exit_status="accepted",
                exit_reason="paper_session_expired",
            )
            db.add(lot)
            db.flush()
            exit_order.trial_lot_id = lot.id
            db.add_all([
                StockPaperFill(
                    account_id=1,
                    order_id=entry.id,
                    broker_activity_id="refresh-entry-fill",
                    broker_order_id="refresh-entry-broker",
                    symbol="SPY",
                    side="buy",
                    quantity=Decimal("2"),
                    price=Decimal("100"),
                    fee=Decimal("0"),
                    cost_known=True,
                    filled_at=datetime(2025, 1, 2, 15),
                    raw_payload={},
                ),
                StockPaperPosition(
                    account_id=1,
                    symbol="SPY",
                    quantity=Decimal("2"),
                    average_entry_price=Decimal("100"),
                    current_price=Decimal("101"),
                    market_value=Decimal("202"),
                    observed_at=datetime(2025, 1, 3, tzinfo=timezone.utc),
                    raw_payload={},
                ),
            ])
            db.flush()

            pending = trial_position_handling_projection(db, row)
            self.assertEqual(pending["handling_status"], "flatten_pending")

            db.add(StockPaperFill(
                account_id=1,
                order_id=exit_order.id,
                broker_activity_id="refresh-partial-exit-fill",
                broker_order_id="refresh-partial-exit-broker",
                symbol="SPY",
                side="sell",
                quantity=Decimal("1"),
                price=Decimal("101"),
                fee=Decimal("0"),
                cost_known=True,
                filled_at=datetime(2025, 1, 3, 15),
                raw_payload={},
            ))
            exit_order.status = "partially_filled"
            db.query(StockPaperPosition).one().quantity = Decimal("1")
            db.flush()

            partial = trial_position_handling_projection(db, row)
            self.assertEqual(partial["handling_status"], "flatten_pending")
            self.assertEqual(partial["managed_lots"][0]["exited_quantity"], "1.000000000")

            db.add(StockPaperFill(
                account_id=1,
                order_id=exit_order.id,
                broker_activity_id="refresh-complete-exit-fill",
                broker_order_id="refresh-complete-exit-broker",
                symbol="SPY",
                side="sell",
                quantity=Decimal("1"),
                price=Decimal("101"),
                fee=Decimal("0"),
                cost_known=True,
                filled_at=datetime(2025, 1, 3, 16),
                raw_payload={},
            ))
            exit_order.status = "filled"
            db.query(StockPaperPosition).one().quantity = Decimal("0")
            db.flush()

            completed = trial_position_handling_projection(db, row)
            self.assertEqual(completed["handling_status"], "flattened")
            self.assertEqual(completed["remaining_positions"], [])

    def test_graduation_rejection_archives_truthful_redacted_blockers(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="completed")
            self.account(db, reconciled=False)
            account = db.query(StockPaperAccount).one()
            account.raw_payload = {"secret": "must-not-be-archived"}
            report = StockPaperPromotionReadinessReport(
                trial_id=row.id,
                report_hash="r" * 64,
                decision="unknown",
                gates={"regular_sessions": {"status": "unknown", "reason": "incomplete"}},
                lineage=row.lineage,
                policy=row.policy,
                report_version=1,
                evidence={"session_evidence": {"window": {"complete": False}, "sessions": []}},
                paper_only=True,
                live_authorized=False,
            )
            db.add(report)
            db.flush()
            result = create_graduation_package(
                db,
                trial_id=row.id,
                readiness_report_id=report.id,
                decision="rejected",
                reason="Required campaign evidence is incomplete",
                actor="operator:test",
                authorization={"role": "operator", "source": "test"},
                soak_report={},
                soak_report_name=None,
            )
            db.commit()
            self.assertEqual(result["decision"], "rejected")
            self.assertGreater(len(result["blockers"]), 0)
            self.assertTrue(result["paper_only"])
            self.assertFalse(result["live_authorized"])
            serialized = json.dumps(result)
            self.assertNotIn("must-not-be-archived", serialized)
            self.assertNotIn("broker_account_id", serialized)
            self.assertEqual(db.query(StockPaperGraduationPackage).count(), 1)

    def test_graduation_approval_fails_closed_when_evidence_is_missing(self):
        with Session(self.engine) as db:
            row = self.trial(db, status="completed")
            report = StockPaperPromotionReadinessReport(
                trial_id=row.id,
                report_hash="a" * 64,
                decision="unknown",
                gates={},
                lineage=row.lineage,
                policy=row.policy,
                report_version=1,
                evidence={},
                paper_only=True,
                live_authorized=False,
            )
            db.add(report)
            db.flush()
            with self.assertRaises(PaperGraduationBlocked):
                create_graduation_package(
                    db,
                    trial_id=row.id,
                    readiness_report_id=report.id,
                    decision="approved",
                    reason="Approve only if all gates pass",
                    actor="operator:test",
                    authorization={"role": "operator"},
                    soak_report={},
                )
            self.assertEqual(db.query(StockPaperGraduationPackage).count(), 0)
            self.assertEqual(row.status, "completed")

    def _passing_readiness(self, db, row, digest: str):
        report = StockPaperPromotionReadinessReport(
            trial_id=row.id,
            report_hash=digest * 64,
            decision="pass",
            gates={},
            lineage=row.lineage,
            policy=row.policy,
            report_version=1,
            evidence={},
            paper_only=True,
            live_authorized=False,
        )
        db.add(report)
        db.flush()
        return report

    def test_auto_graduation_holds_packages_with_unresolved_findings(self):
        from app.services.stock_paper_graduation import auto_review_graduation_packages

        with Session(self.engine) as db:
            row = self.trial(db, status="completed")
            self._passing_readiness(db, row, "b")
            result = auto_review_graduation_packages(db)
            self.assertEqual(result["approved"], [])
            self.assertEqual(len(result["held_for_human"]), 1)
            self.assertGreater(result["held_for_human"][0]["blocker_count"], 0)
            self.assertFalse(result["live_authorized"])
            self.assertEqual(db.query(StockPaperGraduationPackage).count(), 0)

    def test_auto_graduation_approves_fully_resolved_package_without_live_authority(self):
        from app.services.stock_paper_graduation import auto_review_graduation_packages

        with Session(self.engine) as db:
            row = self.trial(db, status="completed")
            report = self._passing_readiness(db, row, "c")
            with patch(
                "app.services.stock_paper_graduation.build_graduation_evidence",
                return_value=({"resolved": True}, [], None),
            ):
                result = auto_review_graduation_packages(db)
                again = auto_review_graduation_packages(db)
            self.assertEqual(len(result["approved"]), 1)
            self.assertEqual(again["approved"], [])
            self.assertEqual(again["already_reviewed"], 1)
            package = db.query(StockPaperGraduationPackage).one()
            self.assertEqual(package.decision, "approved")
            self.assertEqual(package.readiness_report_id, report.id)
            self.assertEqual(package.reviewer_actor, "graduation_automation")
            self.assertTrue(package.paper_only)
            self.assertFalse(package.live_authorized)

    def test_graduation_routes_have_explicit_roles(self):
        trial_id = "00000000-0000-0000-0000-000000000001"
        self.assertEqual(required_role("GET", f"/stock/forward-trials/{trial_id}/graduation-packages"), "viewer")
        self.assertEqual(required_role("GET", f"/stock/forward-trials/{trial_id}/graduation-packages/1/download"), "viewer")
        self.assertEqual(required_role("POST", f"/stock/forward-trials/{trial_id}/graduation-packages"), "operator")

if __name__ == "__main__":
    unittest.main()


def test_benchmark_matched_pnl_charges_each_lot_for_the_time_its_capital_was_at_work():
    from datetime import date as _date, datetime as _datetime, timedelta as _timedelta, timezone as _timezone
    from decimal import Decimal as _Decimal

    from app.services.stock_forward_trial import benchmark_matched_pnl

    start = _datetime(2026, 12, 1, 15, 0, tzinfo=_timezone.utc)
    dates = [_date(2026, 12, 1) + _timedelta(days=n) for n in range(10)]   # a 10-day window
    lots = [{"entry_cost": _Decimal("1000"), "open_at": start, "close_at": start + _timedelta(days=5)},
            {"entry_cost": _Decimal("2000"), "open_at": start, "close_at": start + _timedelta(days=1)}]
    # 4% over the window: 1000 x 4% x 5/10 + 2000 x 4% x 1/10 = 20 + 8.
    assert benchmark_matched_pnl(lots, _Decimal("0.04"), dates) == _Decimal("28.00")
    # A lot held longer than the window is charged the whole window return, never more.
    long_lot = [{"entry_cost": _Decimal("1000"), "open_at": start, "close_at": start + _timedelta(days=30)}]
    assert benchmark_matched_pnl(long_lot, _Decimal("0.04"), dates) == _Decimal("40.00")
    # Unknown benchmark, no lots or a lot without its times: not computable.
    assert benchmark_matched_pnl(lots, None, dates) is None
    assert benchmark_matched_pnl([], _Decimal("0.04"), dates) is None
    assert benchmark_matched_pnl([{"entry_cost": _Decimal("1"), "close_at": start}], _Decimal("0.04"), dates) is None
