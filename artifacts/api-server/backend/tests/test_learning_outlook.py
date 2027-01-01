"""When each learning question can be answered: dates from the pace so far, and no date where there is no pace."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import learning_outlook as outlook
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)

TODAY = date(2027, 2, 10)
NOW = datetime(2027, 2, 10, 21, 0, tzinfo=timezone.utc)


def _row(**change):
    return outlook.row("Part", "Question?", **({"have": 20, "needed": 30, "unit": "days", "since": "2026-12-12", "today": TODAY} | change))


def test_the_date_follows_the_pace_so_far():
    made = _row()                                     # 20 in 60 days: the other 10 take 30
    assert (made["state"], made["earliest"]) == ("date", "2027-03-12")
    assert _row(have=5)["earliest"] == (TODAY + timedelta(days=300)).isoformat()


@pytest.mark.parametrize("change, state", [
    ({"have": 30}, "enough"), ({"have": 0}, "nothing_yet"), ({"have": 2}, "no_pace"), ({"since": "2027-02-01"}, "no_pace"),
    ({"since": None}, "no_pace"), ({"have": 3, "needed": 800}, "out_of_reach"), ({"answer": "yes"}, "answered"),
])
def test_no_date_is_given_where_there_is_none_to_give(change, state):
    made = _row(**change)
    assert made["state"] == state and made["earliest"] is None


def test_a_deadline_in_the_terms_beats_a_slow_pace_but_not_a_faster_one():
    deadline = date(2028, 11, 20)
    assert _row(have=3, needed=800, latest=deadline)["earliest"] == "2028-11-20"
    assert _row(latest=deadline)["earliest"] == "2027-03-12"


def test_sessions_ahead_skips_weekends_and_holidays():
    assert outlook.sessions_ahead(date(2027, 2, 11), 2) == date(2027, 2, 16)   # Monday the 15th is Presidents' Day
    assert outlook.sessions_ahead(TODAY, 0) == TODAY


def test_an_empty_app_gives_rows_without_invented_dates(db):  # noqa: F811
    report = outlook.learning_outlook(db, now=NOW)
    assert report["unread"] == [] and report["paper_only"]
    rows = {row["part"]: row for row in report["rows"]}
    # These two follow the exchange calendar: one separate result every five sessions, after 60 sessions to learn from.
    assert rows["Research shadow book"]["earliest"][:7] == "2027-09"
    assert rows["Weekly learner"]["earliest"][:7] == "2027-12" and "about May 2027" in rows["Weekly learner"]["note"]
    assert rows["Trade review"]["state"] == "nothing_yet"


def test_a_part_that_cannot_be_read_is_named_and_the_others_still_show(db, monkeypatch):  # noqa: F811
    def broken(*_):
        raise KeyError("x")

    monkeypatch.setattr(outlook, "PARTS", (("Broken part", broken), *outlook.PARTS))
    report = outlook.learning_outlook(db, now=NOW)
    assert report["unread"] == [{"part": "Broken part", "error": "KeyError"}] and report["rows"]


def test_the_sample_sizes_are_the_parts_own(db, monkeypatch):  # noqa: F811
    """The table only reads: a changed rule must show up here without a change here."""
    from app.services import decision_evidence

    monkeypatch.setattr(decision_evidence, "MIN_TRADES", 45)
    monkeypatch.setitem(__import__("app.services.research_shadow_learner", fromlist=["RECIPE"]).RECIPE, "minimum_sessions", 80)
    rows = {row["part"]: row for row in outlook.learning_outlook(db, now=NOW)["rows"]}
    assert rows["Research shadow book"]["needed"] == 45 and "needs 80 finished sessions" in rows["Weekly learner"]["note"]


@pytest.mark.parametrize("verdict, effective, state, says", [
    ("costly", 41.0, "answered", "costly: 50 days compared"), ("too early", 41.0, "enough", None), ("too early", 12.0, "date", None)])
def test_a_restriction_is_answered_only_by_its_own_verdict(db, monkeypatch, verdict, effective, state, says):  # noqa: F811
    from app.services import gate_cost

    monkeypatch.setattr(gate_cost, "latest_gate_costs", lambda _db: {
        "min_days": 30, "gates": [{"gate": "sector_cap", "verdict": verdict, "days_worth": effective, "evidence": "50 days compared"}],
        "evidence_days": [{"gate": "sector_cap", "strategy_type": "a", "days": [["2026-12-14", 1, 0.1]]},
                          {"gate": "sector_cap", "strategy_type": "b", "days": [["2026-12-11", 1, 0.1]]}]})
    (made,) = outlook._restrictions(db, NOW, TODAY)
    assert (made["state"], made["answer"], made["since"]) == (state, says, "2026-12-11")
    assert (made["note"] == outlook.UNDECIDED) == (state == "enough")


@pytest.mark.parametrize("verdict, says", [("adds_value", "yes, beyond chance"), ("loses_value", "no: they did worse, beyond chance")])
def test_the_answer_of_the_shadow_book_is_not_turned_round(verdict, says):
    reading = {"test": {"verdict": verdict, "effective_count": 31.0, "minimum_trades": 30}}
    made = outlook._calendar_row("Part", "Question?", reading, "2026-12-28", TODAY, 5, 0)
    assert (made["state"], made["answer"]) == ("answered", says)


@pytest.mark.parametrize("lane, state, earliest", [
    ({"eligible_now": True, "runs": [{"run_session": "2028-04-04"}]}, "date", TODAY.isoformat()),
    ({"eligible_now": False, "runs": [{"run_session": "2028-04-04"}]}, "date", "2028-04-04"),
    ({"eligible_now": False, "runs": []}, "out_of_reach", None)])
def test_the_next_model_is_due_on_the_first_day_that_is_allowed(monkeypatch, lane, state, earliest):
    monkeypatch.setattr("app.services.training_forecast.training_forecast", lambda _db, now: {"qualified": lane})
    (made,) = outlook._model(None, NOW, TODAY)
    assert (made["state"], made["earliest"]) == (state, earliest)
