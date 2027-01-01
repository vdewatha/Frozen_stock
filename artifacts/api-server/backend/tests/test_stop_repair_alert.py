"""The reconciliation job said "complete" and told nobody when putting missing stops back crashed."""
from __future__ import annotations

import pytest

from app.models import Notification
from app.services import stock_exit_rearm, stock_paper_ledger
from app.services.notifications import trading_blocking_critical_filter
from app.tasks import jobs
from tests.test_decision_pipeline import sessions  # noqa: F401  (fixture)


@pytest.fixture
def run(sessions, monkeypatch):  # noqa: F811
    monkeypatch.setattr(stock_paper_ledger, "active_paper_account", lambda *_a, **_k: object())
    monkeypatch.setattr(stock_paper_ledger, "active_paper_broker_name", lambda: "alpaca_paper")
    monkeypatch.setattr(stock_paper_ledger, "reconcile_stock_paper_account",
                        lambda _db: {"account_status": "reconciled", "reconciliation_required": False})

    def once(rearm):
        monkeypatch.setattr(stock_exit_rearm, "rearm_broker_exits", rearm)
        result = jobs.stock_paper_broker_reconciliation_job()
        with sessions() as db:
            return result, [(n.status, n.severity, n.title, n.message) for n in db.query(Notification).order_by(Notification.id)]

    return once


def crash(_db):
    raise TypeError("unsupported operand")


def test_a_failed_stop_repair_is_told_once_and_closes_when_it_works_again(run, sessions):  # noqa: F811
    result, told = run(crash)
    assert result["status"] == "complete" and result["exit_rearm"]["status"] == "failed"
    ((status, severity, title, message),) = told
    assert (status, severity, title) == ("open", "critical", "Missing stops are not being put back")
    assert "TypeError: unsupported operand" in message
    with sessions() as db:  # it informs; what may stop buying does not change
        assert db.query(Notification).filter(trading_blocking_critical_filter()).count() == 0
    assert len(run(crash)[1]) == 1
    assert [row[0] for row in run(lambda _db: {"status": "skipped", "reason": "broker positions unavailable"})[1]] == ["open"]
    assert [row[0] for row in run(lambda _db: {"status": "complete", "submitted_count": 1})[1]] == ["resolved"]
    assert [row[0] for row in run(crash)[1]] == ["resolved", "open"]


@pytest.mark.parametrize("status", ["complete", "skipped"])
def test_a_repair_that_ran_or_had_nothing_to_do_tells_nothing(run, status):
    assert run(lambda _db: {"status": status})[1] == []


def test_another_alert_of_the_same_source_does_not_keep_it_quiet(run, sessions):  # noqa: F811
    with sessions() as db:
        db.add(Notification(category="stock_exit_left_unsold", severity="critical", status="open",
                            source=jobs.STOP_REPAIR_SOURCE, title="SPY is far below its stop", payload={"symbol": "SPY"}))
        db.commit()
    titles = lambda told: [row[2] for row in told if row[0] == "open"]  # noqa: E731
    assert titles(run(crash)[1]) == ["SPY is far below its stop", "Missing stops are not being put back"]
    assert titles(run(lambda _db: {"status": "complete"})[1]) == ["SPY is far below its stop"]


def test_the_open_alert_names_the_stocks_of_the_latest_run(run):
    def refused(names):
        return lambda _db: {"status": "failed", "reason": f"Alpaca refused the stop-loss for {names}"}

    run(refused("KO"))
    ((status, _severity, _title, message),) = run(refused("KO, MSFT"))[1]
    assert status == "open" and "KO, MSFT" in message


def test_the_phone_hears_which_other_stock_lost_its_stop_but_not_every_new_number(run, sessions, monkeypatch):  # noqa: F811
    from app.models import NotificationDelivery
    from app.services import alert_delivery

    monkeypatch.setattr(alert_delivery, "configured_channels", lambda: ["telegram"])

    def refused(names):
        return lambda _db: {"status": "failed", "reason": f"Alpaca refused the stop-loss for {names}"}

    for names in ("KO at 61.20", "KO, MSFT at 410.10", "KO, MSFT at 409.95", "KO, MSFT at 409.95"):
        run(refused(names))
    with sessions() as db:
        sent = [row.message for row in db.query(NotificationDelivery).order_by(NotificationDelivery.id)]
    assert len(sent) == 2 and "KO at 61.20" in sent[0] and "KO, MSFT" in sent[1]
