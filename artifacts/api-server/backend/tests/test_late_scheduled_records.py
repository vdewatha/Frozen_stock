"""A record made late is about the day or week that ended, and leaves the new one its own.

After an outage the missed jobs run the next morning (``app/tasks/catchup.py``).
Each of these keeps one record per day or week; a late one used to take the
new day's or week's name, and the record due then was skipped as a duplicate.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from app.models import AuditLog, StockPaperLedgerEvent
from app.services import alert_delivery, learning_scoreboard, paper_trade_scorecard, weekly_report
from tests.test_operations_health import db as desk  # noqa: F401  (fixture)
from tests.test_unattended_paper import _db
from tests.test_weekly_report import db as report_db  # noqa: F401  (fixture)

ET = ZoneInfo("America/New_York")


def et(*parts) -> datetime:
    return datetime(*parts, tzinfo=ET).astimezone(timezone.utc)


def test_a_weekly_report_caught_up_on_monday_leaves_the_new_week_its_own(report_db):  # noqa: F811
    late = weekly_report.record_weekly_report(report_db, now=et(2026, 11, 16, 16, 20))       # Saturday the 14th was missed
    on_time = weekly_report.record_weekly_report(report_db, now=et(2026, 11, 21, 14, 7))
    assert (late["recorded"], late["week"]) == (True, "2026-W46")
    assert (on_time["recorded"], on_time["week"]) == (True, "2026-W47")


def test_a_late_weekly_report_covers_the_week_that_ended_and_says_when_it_was_made(report_db):  # noqa: F811
    seen = []
    real = weekly_report.build_scorecard
    made = et(2027, 1, 4, 16, 20)       # Monday; Saturday 2 January was missed
    with patch.object(weekly_report, "build_scorecard", side_effect=lambda _db, **kw: seen.append(kw["now"]) or real(_db, **kw)):
        assert weekly_report.record_weekly_report(report_db, now=made)["week"] == "2026-W53"
    assert set(seen) == {et(2027, 1, 3, 23, 59, 59)}
    row = report_db.query(AuditLog).filter_by(action=weekly_report.REPORT_ACTION).one()
    assert row.payload["report"]["generated_at"] == made.isoformat()


@pytest.mark.parametrize("late", [et(2026, 11, 13, 8, 0), et(2026, 11, 13, 11, 0)])      # before the open, in session
def test_a_scorecard_snapshot_caught_up_the_next_morning_leaves_that_day_its_own(desk, late):  # noqa: F811
    first = paper_trade_scorecard.record_scorecard_snapshot(desk, now=late)              # Thursday's was missed
    second = paper_trade_scorecard.record_scorecard_snapshot(desk, now=et(2026, 11, 13, 16, 20))
    assert (first["recorded"], first["as_of_date"]) == (True, "2026-11-12")
    assert (second["recorded"], second["as_of_date"]) == (True, "2026-11-13")
    rows = desk.query(StockPaperLedgerEvent).filter_by(event_type=paper_trade_scorecard.SNAPSHOT_EVENT_TYPE)
    payload = rows.order_by(StockPaperLedgerEvent.id).first().payload
    assert payload["operations"]["date"] == "2026-11-12" and payload["generated_at"] == late.isoformat()


def test_a_closed_day_adds_no_second_snapshot_of_the_last_session(desk):  # noqa: F811
    assert paper_trade_scorecard.record_scorecard_snapshot(desk, now=et(2026, 12, 31, 16, 20))["recorded"]
    holiday = paper_trade_scorecard.record_scorecard_snapshot(desk, now=et(2027, 1, 1, 16, 20))
    assert (holiday["recorded"], holiday["as_of_date"]) == (False, "2026-12-31")


def test_a_digest_caught_up_the_next_morning_leaves_that_day_its_own():
    db = _db()
    late = alert_delivery.queue_daily_digest(db, now=et(2026, 11, 13, 8, 0))
    on_time = alert_delivery.queue_daily_digest(db, now=et(2026, 11, 13, 17, 0))
    assert (late["status"], late["date"]) == ("queued", "2026-11-12")
    assert (on_time["status"], on_time["date"]) == ("queued", "2026-11-13")


@pytest.mark.parametrize("now", [et(2027, 3, 15, 0, 30), et(2027, 11, 7, 23, 30), et(2027, 1, 1, 12, 0)])
def test_the_weekly_progress_list_never_skips_a_week(now):
    weeks = [item["week"] for item in learning_scoreboard._progress([], now)["weeks"]]
    day = now.astimezone(ET).date()
    expected = [(day - timedelta(weeks=back)).isocalendar() for back in range(learning_scoreboard.WEEKS - 1, -1, -1)]
    assert weeks == [f"{item.year}-W{item.week:02d}" for item in expected]
