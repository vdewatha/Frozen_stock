"""Badly filled orders pause trading once, and a person's Resume lifts it."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

import app.services.stock_monitoring as monitoring
import app.services.stock_recovery as recovery
from app.models import Notification, StockMonitoringSnapshot, StockPaperRecoveryState
from app.models.stock_paper import StockPaperFill, StockPaperOrder
from app.services.stock_paper_ledger import StockPaperError

from tests.test_unattended_paper import _account, _db, _paused

NOW = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)


def _filled(db, account, worse: str, *, at=NOW - timedelta(hours=1), name="test"):
    """Two one-share cost tests (one alone is no pattern), each filled ``worse`` than the price it was decided at."""
    for number in (1, 2):
        _one_filled(db, account, worse, at=at, name=f"{name}-{number}")


def _one_filled(db, account, worse, *, at, name):
    order = StockPaperOrder(
        account_id=account.id, client_order_id=name, broker_order_id=name, symbol="AAPL", side="buy",
        quantity=Decimal(1), order_type="market", time_in_force="day", limit_price=Decimal(100),
        reserved_cash=Decimal(0), status="filled", source="cost_probe")
    db.add(order)
    db.flush()
    db.add(StockPaperFill(
        account_id=account.id, order_id=order.id, broker_activity_id=name, broker_order_id=name, symbol="AAPL",
        side="buy", quantity=Decimal(1), price=100 * (1 + Decimal(worse)), cost_known=True, fee=Decimal(0),
        filled_at=at, raw_payload={}))
    db.flush()


def _monitored(db, now, *others):
    check = monitoring._execution_divergence(db, now)
    db.add(StockMonitoringSnapshot(monitor_key="stock_continuous_monitor", status=check["status"], generated_at=now,
                                   checks=[check, *others], actions=[], source="test"))
    db.flush()
    return check


def _press(db, now, **kwargs):
    with patch.object(recovery, "_now", return_value=now), \
            patch.object(recovery, "_paper_research_policy_ready", return_value=False):
        return recovery.resume_stock_paper_after_revalidation(db, actor="operator", reason="looked at the order", **kwargs)


def _auto(db, now):
    with patch.object(recovery, "_paper_research_policy_ready", return_value=False):
        return recovery.attempt_explained_halt_auto_resume(db, now=now)


@pytest.fixture
def paused():
    """The connection was lost for a moment; the broker answers again."""
    db = _db()
    account = _account(db, NOW, status="reconciled")
    _paused(db, NOW, actor="stock_monitor", payload={"monitor_breach_keys": ["health.broker"]})
    return db, account


@pytest.mark.parametrize("worse,status", [("0.006", "warning"), ("0.015", "breach")])
def test_a_person_can_resume_after_looking_at_the_bad_fills(paused, worse, status):
    db, account = paused
    _filled(db, account, worse)
    check = _monitored(db, NOW)
    assert check["status"] == status and "buy 1 AAPL at" in check["message"]
    _press(db, NOW)
    assert db.get(StockPaperRecoveryState, 1).status == "resumable" and account.status == "reconciled"
    # The same fills do not pause trading again; new ones are still caught.
    later = NOW + timedelta(minutes=5)
    with patch.object(monitoring, "_last_resume_by_a_person", return_value=NOW):
        assert monitoring._execution_divergence(db, later)["status"] == "unknown"
        _filled(db, account, "0.02", at=later, name="later")
        assert monitoring._execution_divergence(db, later)["status"] == "breach"


@pytest.mark.parametrize("worse", ["0.006", "0.015"])
def test_an_automatic_resume_waits_and_tells_a_person_what_to_do(paused, worse):
    db, account = paused
    _filled(db, account, worse)
    _monitored(db, NOW)
    result = _auto(db, NOW)
    assert result["status"] == "needs_operator" and "press Resume" in result["reason"]
    note = db.query(Notification).filter_by(title="Paper trading paused until its checks are clear").one()
    assert "press Resume" in note.message
    with pytest.raises(StockPaperError, match="execution.fill_divergence"):
        _press(db, NOW, automatic=True)
    assert db.get(StockPaperRecoveryState, 1).status == "cooldown"


def test_another_unfinished_trouble_still_refuses_everyone(paused):
    db, account = paused
    _filled(db, account, "0.015")
    _monitored(db, NOW, {"key": "risk.daily_loss", "status": "breach", "action_scope": "safety"})
    assert _auto(db, NOW)["status"] == "waiting"
    with pytest.raises(StockPaperError, match="risk.daily_loss"):
        _press(db, NOW)


def test_only_a_persons_resume_counts_as_having_looked():
    db = _db()
    for actor, at in (("operator", NOW - timedelta(days=2)), ("stock_auto_revalidation", NOW)):
        recovery._event(db, action="resume", status="revalidated", actor=actor, reason="back", payload={})
        db.flush()
        db.query(recovery.StockPaperRecoveryEvent).filter_by(actor=actor).update({"created_at": at})
    assert monitoring._last_resume_by_a_person(db) == NOW - timedelta(days=2)
