from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.stock_learning_cycle import (
    ONE_SESSION_SYMBOLS,
    paper_run_runtime_bounds,
    session_bounds,
)
from app.services.stock_paper_ledger import _approved_entry_window
from app.services.stock_training_jobs import StockTrainingError


def test_one_session_bounds_are_explicit_and_exact():
    session = date(2026, 9, 17)
    cycle = SimpleNamespace(
        symbols=ONE_SESSION_SYMBOLS,
        cutoff_date=session,
        trigger="manual",
        evidence={},
    )
    trial = SimpleNamespace(policy={
        "regular_sessions": 1,
        "paper_session_date": session.isoformat(),
        "max_order_notional": "1250",
        "max_symbol_notional": "2500",
        "max_aggregate_notional": "7500",
        "max_loss": "0.015",
        "loss_unit": "fraction_of_baseline_equity",
        "stop_authority": "operator_and_system",
        "pending_order_treatment": "cancel",
        "remaining_position_policy": "hold",
    })

    bounds = paper_run_runtime_bounds(cycle, trial)

    assert bounds["symbols"] == ONE_SESSION_SYMBOLS
    assert bounds["duration_sessions"] == 1
    assert bounds["schedule"]["timezone"] == "America/New_York"
    assert bounds["schedule"]["session_date"] == session.isoformat()
    assert bounds["schedule"]["start_at"] == session_bounds(session)[0].isoformat()
    assert bounds["schedule"]["end_at"] == session_bounds(session)[1].isoformat()
    assert bounds["exposure_limits"]["max_order_notional"] == "1250"
    assert bounds["loss_limits"]["max_loss"] == "0.015"
    assert bounds["pending_order_treatment"] == "cancel"


def test_weekend_session_has_no_regular_exchange_window():
    assert session_bounds(date(2026, 9, 19)) is None


def test_expired_approved_window_is_closed_even_without_deadline_job():
    approval = SimpleNamespace(schedule={
        "start_at": "2026-09-17T13:30:00+00:00",
        "end_at": "2026-09-17T20:00:00+00:00",
    })

    allowed, reason = _approved_entry_window(
        approval, datetime(2026, 9, 17, 20, 0, tzinfo=timezone.utc)
    )

    assert allowed is False
    assert reason == "Paper run session has expired"


def test_pre_session_window_does_not_allow_entries():
    approval = SimpleNamespace(schedule={
        "start_at": "2026-09-17T13:30:00+00:00",
        "end_at": "2026-09-17T20:00:00+00:00",
    })

    allowed, reason = _approved_entry_window(
        approval, datetime(2026, 9, 17, 13, 29, tzinfo=timezone.utc)
    )

    assert allowed is False
    assert reason == "Paper run session has not started"

@pytest.mark.parametrize("approved,equity,stopped", [
    ("0.01", "98900", "approved_loss_limit_exceeded"),  # past the approved 1%, short of the fixed 2%
    ("0.01", "99000", "approved_loss_limit_exceeded"),  # exactly the limit counts as reached
    ("0.01", "99100", None),
    ("0.05", "97900", "drawdown_limit_2_percent"),      # a wider approval never loosens the fixed 2%
])
def test_the_approved_loss_limit_holds_during_the_session_not_only_after_the_close(approved, equity, stopped):
    from app.models.stock_paper import StockPaperAccount
    from app.services import paper_mandate, stock_forward_trial as trials
    from app.services.stock_paper_ledger import active_paper_broker_name
    from tests.test_unattended_paper import _db, _one_session_cycle, _one_session_mandate

    db = _db()
    cycle, trial = _one_session_cycle(db)
    _one_session_mandate(db)
    approval, reason = paper_mandate.mint_paper_run_approval(db, cycle, trial)
    assert reason is None
    approval.loss_limits = approval.loss_limits | {"max_loss": approved}
    opens, closes = trials._trial_approved_bounds(db, trial)
    trial.status, trial.baseline_equity, trial.peak_equity = "running", Decimal("100000"), Decimal("100000")
    db.add(StockPaperAccount(broker=active_paper_broker_name(), broker_account_id="a", cash=Decimal(equity),
                             buying_power=Decimal(equity), equity=Decimal(equity), status="reconciled",
                             accounting_verified=True, costs_known=True, reconciliation_required=False,
                             unexplained_residual=False, raw_payload={}))
    db.flush()
    with patch.object(trials, "_now", return_value=opens + timedelta(hours=1)):
        result = trials.execute_pending_decisions(db, trial.id)
    assert (trial.status, trial.pause_reason) == (("paused", stopped) if stopped else ("running", None)), result
