"""Training forecast: the holdout rule applied to the calendar ahead."""
from datetime import date, datetime, timedelta, timezone

from app.core.security import required_role
from app.services import training_forecast as forecast
from app.services.exchange_sessions import is_nyse_session

UTC = timezone.utc


def _sessions_ending(last: date, count: int) -> list[date]:
    out, day = [], last
    while len(out) < count:
        if is_nyse_session(day):
            out.append(day)
        day -= timedelta(days=1)
    return out[::-1]


def _reservation(number, start, end):
    return {"id": number, "_start": datetime(*start, tzinfo=UTC), "_end": datetime(*end, tzinfo=UTC)}


# Production on 2026-12-26: 1,307 daily bars a symbol through 12-23, 56 warm-up dates, 6 label dates,
# one qualified holdout (2024-09-16 to 2026-09-17) and one research holdout (2026-10-05 to 2026-12-28).
RAW = _sessions_ending(date(2026, 12, 23), 1307)
DECISIONS = RAW[56:-6]
HELD = [_reservation(1, (2024, 9, 16), (2026, 9, 17)), _reservation(2, (2026, 10, 5), (2026, 12, 28))]


def test_a_bindable_model_waits_a_quarter_of_its_history_and_longer_each_time():
    lane = forecast._lane(RAW, DECISIONS, 6, HELD, research_only=False)
    assert lane["eligible_now"] is False and lane["blocked_by"] == [1, 2]
    assert lane["holdout_if_run_now"]["sessions"] == 249
    first, second = lane["runs"]
    assert (first["data_through"], first["run_session"]) == ("2028-04-03", "2028-04-04")
    assert (first["sessions_to_wait"], first["holdout_sessions"]) == (320, 313)
    # The holdout starts exactly where the latest reservation ends, never inside it.
    assert first["holdout_start"] == "2026-12-28"
    assert second["run_session"] == "2029-11-12" and second["sessions_since_previous_run"] == 404
    assert second["holdout_start"] >= first["holdout_end"]


def test_the_research_reservation_alone_costs_the_bindable_model_months():
    lane = forecast._lane(RAW, DECISIONS, 6, HELD[:1], research_only=False)
    assert lane["blocked_by"] == [1] and lane["runs"][0]["run_session"] == "2027-11-30"


def test_a_research_model_waits_only_for_fifty_fresh_dates():
    lane = forecast._lane(RAW, DECISIONS, 6, HELD, research_only=True)
    assert lane["eligible_now"] is False and lane["blocked_by"] == [2]
    first, second = lane["runs"]
    assert (first["sessions_to_wait"], first["holdout_sessions"], first["holdout_start"]) == (57, 50, "2026-12-28")
    assert 50 <= second["sessions_since_previous_run"] <= 60


def test_with_nothing_reserved_a_run_is_eligible_today():
    lane = forecast._lane(RAW, DECISIONS, 6, [], research_only=False)
    assert lane["eligible_now"] is True and lane["blocked_by"] == []
    assert lane["runs"][0]["sessions_to_wait"] == 0 and lane["runs"][0]["run_session"] == "2026-12-24"
    assert lane["runs"][0]["development_dates"] + lane["runs"][0]["holdout_sessions"] == len(DECISIONS)


def test_endpoint_is_read_only_for_viewers():
    assert required_role("GET", "/stock/training/forecast") == "viewer"
