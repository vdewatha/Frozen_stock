"""What a job caught up after a restart must keep: its expiry and the stamp that it ran.

Each of these could be broken by one changed word without a test noticing.  A
stamp that is not saved makes every restart run a day's jobs again
(2026-11-10); an expiry that runs out before the job's turn drops it.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services import held_back_alarm
from app.tasks import catchup
from app.tasks.celery_app import celery_app
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)
from tests.test_missed_job_catchup import ET, FakeRedis

SCHEDULE = celery_app.conf.beat_schedule
AFTER_CLOSE = datetime(2026, 11, 10, 16, 48, tzinfo=ET).astimezone(UTC)


def _assert_sent_as_scheduled(queued, sent):
    assert queued and len(queued) == len(sent)
    for item, (task, sent_with) in zip(queued, sent):
        options = SCHEDULE[item["entry"]].get("options") or {}
        assert task == SCHEDULE[item["entry"]]["task"]
        assert sent_with["expires"] == item["countdown"] + options.get("expires", 2 * 60 * 60), item["entry"]


def test_a_caught_up_job_keeps_its_own_expiry():
    sent = []
    queued = catchup.queue_missed_jobs(FakeRedis(), SCHEDULE, lambda task, **kw: sent.append((task, kw)), now=AFTER_CLOSE)
    _assert_sent_as_scheduled(queued, sent)


def test_a_one_off_keeps_its_own_expiry(monkeypatch):
    window = (AFTER_CLOSE - timedelta(days=1), AFTER_CLOSE + timedelta(days=1))
    names = list(catchup.CATCHUP_ENTRIES[:3])
    monkeypatch.setattr(catchup, "CATCHUP_ENTRIES", ())
    monkeypatch.setattr(catchup, "ONE_OFF_CATCHUPS", tuple((name, "again", *window) for name in names))
    monkeypatch.setattr(catchup, "NEXT_RUN_GRACE", timedelta(0))
    sent = []
    queued = catchup.queue_missed_jobs(FakeRedis(), SCHEDULE, lambda task, **kw: sent.append((task, kw)), now=AFTER_CLOSE)
    assert [item["entry"] for item in queued] == names
    _assert_sent_as_scheduled(queued, sent)


def test_the_stamp_that_a_job_ran_is_saved_at_once(db):  # noqa: F811
    assert catchup.record_durable_success(db, "some.task", {"status": "complete"}, now=AFTER_CLOSE)
    db.rollback()  # what a worker that dies right after the job leaves behind
    assert catchup.durable_last_success(db, "some.task") == AFTER_CLOSE


@pytest.mark.parametrize("clock, deferred", [((8, 59), False), ((9, 0), True), ((15, 59), True), ((16, 0), False)])
def test_heavy_jobs_wait_from_half_an_hour_before_the_open_to_the_close(clock, deferred):
    assert catchup.in_session_deferral_window(datetime(2026, 11, 10, *clock, tzinfo=ET)) is deferred


def test_a_slow_book_run_that_sent_only_some_orders_still_says_why():
    result = {"status": "complete", "held_back": "SGOV: no fresh price"}
    assert held_back_alarm.target_weight_held_back(result) == "SGOV: no fresh price"
    assert held_back_alarm.target_weight_held_back({"status": "complete"}) is None
