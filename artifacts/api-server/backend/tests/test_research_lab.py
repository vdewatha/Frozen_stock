"""The overnight research cycle and the morning briefing it writes."""
import inspect
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import required_role
from app.db.base import Base
from app.models import ResearchLabReport, StockPaperAccount, StockPaperPosition, StrategyExperiment
from app.services import research_lab as lab
from app.services import research_shadow_book
from app.tasks.celery_app import celery_app

UTC = timezone.utc
NOW = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)          # Thursday 18:30 ET, after the close


@pytest.fixture()
def db(monkeypatch):
    # The cycle's limits read this process and this machine.  Late in a full run the test process is over the
    # task limit, which suspended two cycles here: the limit test below sets its own.
    monkeypatch.setattr(research_shadow_book, "read_memory", lambda: None)
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 10 ** 6)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def readings(**changes):
    """One cycle's readings, as the four services and the cycle's own counters return them."""
    detail = {
        "market": {"status": "ok", "numbers_left_out": [],
                   "today": {"numbers": {"trend": 0.042, "breadth": 0.61}, "against_own_history": {"volatility": 0.9},
                             "outlook": {"20": {"nearest": {"separate_episodes": 17, "low": -0.031, "high": 0.052}}}},
                   "validation": [{"verdict": "no better than the plain average"}, {"verdict": "worse than the plain average"}]},
        "strategies": {"status": "ok", "independent": {"effective": 3.2, "groups": 4, "strategies_compared": 8},
                       "contributions": [{"name": "RSI(2)", "first_half_bps_a_day": 1.4, "second_half_bps_a_day": -0.9},
                                         {"name": "IBS", "first_half_bps_a_day": 0.5, "second_half_bps_a_day": 0.7}],
                       "duplicates": [{"a": "RSI(2)", "b": "IBS"}], "complements": [{"a": "Channel Breakout", "b": "IBS"}]},
        "positions": {"status": "ok", "counts": {"closed": 12, "open": 2, "without_bars": 1},
                      "positions": [
                          {"status": "closed", "symbol": "NVDA", "strategy": "RSI(2)", "exit_session": "2026-12-09", "exit_reason": "stop",
                           "path": {"result": -0.031, "best": 0.024}},
                          {"status": "closed", "symbol": "AAPL", "strategy": "IBS", "exit_session": "2026-12-08", "exit_reason": None,
                           "path": {"result": -0.012, "best": 0.002}},
                          {"status": "closed", "symbol": "MSFT", "strategy": "IBS", "exit_session": "2026-12-07", "exit_reason": "target",
                           "path": {"result": 0.04, "best": 0.05}},
                          {"status": "open", "symbol": "KO", "strategy": "IBS", "exit_session": None, "exit_reason": None, "path": None}],
                      "policies": [{"label": "Sell at the close after 5 sessions", "difference": 0.0041, "positions": 12, "t": 2.3},
                                   {"label": "Trail 5% under the highest price", "difference": -0.002, "positions": 12, "t": -0.8}]},
        "accounts": {"status": "ok", "summary": {"unresolved": 1, "explained": 2, "first_unresolved_date": "2026-12-08"},
                     "period": {"activities_unread": 0},
                     "discrepancies": [{"status": "unresolved", "first_date": "2026-12-08", "what": "Broker cash moved by 12.50."},
                                       {"status": "explained", "first_date": "2026-10-01", "what": "SGOV dividends."}]},
        "evidence": {"recorded": 900, "eligible": 800, "fully_scored": 300, "waiting": 500,
                     "last_run": {"session": "2026-12-10", "status": "completed", "stage": "done"}},
        "experiments": {"completed": 2, "decisions": {"rejected": 2}, "adopted": 0, "total": 9,
                        "memory": {"records": 245, "closed_families": 14}},
        "account": {"present": True, "status": "reconciled", "halted": False, "halt_reason": None, "positions": 3,
                    "largest_share": 0.55, "invested_share": 0.4},
        "failures": [],
    }
    detail.update(changes)
    return detail


def items(briefing):
    return {row["key"]: row for row in briefing["items"]}


def test_the_briefing_reports_each_reading_and_names_the_screen_it_comes_from():
    briefing = lab.compose(readings(), None)
    got = items(briefing)
    assert set(got) == {"regime", "breadth", "similar", "concentration", "readiness", "independent", "deterioration", "matured",
                        "experiments", "discoveries", "accounting", "data"}
    assert got["regime"]["value"] == "Rising, elevated volatility" and "+4.2%" in got["regime"]["detail"]
    assert got["breadth"]["value"] == "Steady" and "61%" in got["breadth"]["detail"]
    assert got["similar"]["value"] == "17 separate episodes" and "-3.1% to +5.2%" in got["similar"]["detail"]
    assert got["concentration"]["value"] == "High" and got["concentration"]["state"] == "watch"
    assert got["readiness"]["value"] == "Ready"
    assert got["independent"]["value"] == "about 3.2 of 8 strategies" and got["independent"]["state"] == "watch"
    assert got["deterioration"]["value"] == "1" and got["deterioration"]["detail"] == "RSI(2)"
    assert got["matured"]["value"] == "300" and got["experiments"]["value"] == "2 parameter trials"
    assert got["discoveries"]["value"] == "0"
    assert got["accounting"]["value"] == "1" and got["accounting"]["state"] == "problem" and "2026-12-08" in got["accounting"]["detail"]
    assert got["data"]["value"] == "Check" and "1 position(s) without stored daily bars" in got["data"]["detail"]
    assert all(row["screen"] for row in briefing["items"])
    sections = briefing["sections"]
    assert sections["changed"] == ["This is the first cycle: there is nothing earlier to compare with."]
    assert "Comparable past sessions still do not forecast better than the plain average." in sections["learned"]
    assert any("RSI(2) and IBS" in line for line in sections["learned"])
    # the two losses, newest first, each with what the price did; the winner and the open position are not "wrong"
    assert len(sections["wrong"]) == 2
    assert "NVDA (RSI(2), closed 2026-12-09, stop) lost 3.1%; it was up +2.4% first and gave it back." == sections["wrong"][0]
    assert "AAPL" in sections["wrong"][1] and "exit not recorded" in sections["wrong"][1] and "never rose more than +0.2%" in sections["wrong"][1]
    assert any(line.startswith("RSI(2): added +1.4 bps") and "not a tested break" in line for line in sections["unusual"])
    assert any("Accounting, from 2026-12-08" in line for line in sections["investigate"])
    # only the rule with t >= 2 is raised, and it is called a lead because seven rules were compared
    leads = [line for line in sections["investigate"] if line.startswith("Exit rule")]
    assert len(leads) == 1 and "after 5 sessions" in leads[0] and "treat it as a lead" in leads[0]
    assert len(sections["uncertain"]) == 4 and any("cost probes" in line for line in sections["uncertain"])


def test_what_changed_is_a_subtraction_from_the_previous_cycle():
    first = lab.compose(readings(), None)
    later = readings()
    later["market"]["today"]["numbers"]["breadth"] = 0.48
    later["strategies"]["independent"]["effective"] = 2.6
    later["accounts"]["summary"]["unresolved"] = 0
    later["accounts"]["discrepancies"] = []
    later["evidence"]["fully_scored"] = 420
    later["positions"]["counts"]["closed"] = 14
    briefing = lab.compose(later, first["facts"])
    got = items(briefing)
    assert got["breadth"]["value"] == "Weakening" and got["breadth"]["state"] == "watch"
    assert got["matured"]["value"] == "120"
    assert got["accounting"]["value"] == "0" and got["accounting"]["state"] == "ok"
    changed = briefing["sections"]["changed"]
    assert "Independent strategies: 3.2 → 2.6." in changed
    assert "Unresolved accounting differences: 1 → 0." in changed
    assert "Closed paper positions: 12 → 14." in changed
    assert "120 more hypothetical trades have their full outcome." in changed
    same = lab.compose(readings(), first["facts"])
    assert same["sections"]["changed"] == ["Nothing the cycle measures changed since the last one."]


def test_missing_readings_are_said_to_be_missing_and_a_halt_is_a_problem():
    briefing = lab.compose(readings(market=None, strategies=None, accounts=None, positions=None,
                                    account={"present": True, "status": "halted", "halted": True, "halt_reason": "cash residual",
                                             "positions": 0, "largest_share": None},
                                    failures=[{"step": "market", "error": "ValueError"}]), None)
    got = items(briefing)
    assert len(got) == 12
    for key in ("regime", "breadth", "similar", "independent", "deterioration", "accounting"):
        assert got[key]["value"] == "Not available" and got[key]["state"] == "unknown"
    assert got["readiness"]["value"] == "Halted" and got["readiness"]["state"] == "problem"
    assert got["concentration"]["value"] == "No positions"
    operations = briefing["sections"]["operations"]
    assert "The paper account is halted: cash residual." in operations
    assert "The cycle's market step failed (ValueError) and was skipped." in operations
    assert briefing["sections"]["wrong"] == ["The positions could not be read, so losses are not listed."]


def test_a_cycle_writes_one_row_a_session_and_only_that_row(db):
    db.add(StockPaperAccount(broker="alpaca_paper", broker_account_id="acct", currency="USD", cash=Decimal("50000"),
                             buying_power=Decimal("50000"), equity=Decimal("100000"), last_equity=Decimal("100000"), status="reconciled",
                             costs_known=True, accounting_verified=True, reconciliation_required=False, unexplained_residual=False,
                             raw_payload={}))
    db.flush()
    db.add(StockPaperPosition(account_id=1, symbol="AAPL", quantity=Decimal("10"), market_value=Decimal("30000"), observed_at=NOW,
                              raw_payload={}))
    db.add(StockPaperPosition(account_id=1, symbol="KO", quantity=Decimal("10"), market_value=Decimal("20000"), observed_at=NOW,
                              raw_payload={}))
    db.add(StrategyExperiment(experiment_name="gate test", decision="rejected", created_at=(NOW - timedelta(hours=2)).replace(tzinfo=None)))
    db.commit()
    writes = []
    event.listen(db.get_bind(), "before_cursor_execute",
                 lambda conn, cursor, statement, *rest: writes.append(statement) if statement.lstrip().upper().startswith(
                     ("INSERT", "UPDATE", "DELETE")) else None)
    result = lab.run_cycle(db, now=NOW)
    assert result["status"] == "completed" and result["session"] == "2026-12-10" and result["failures"] == 0
    assert writes and all("research_lab_reports" in statement for statement in writes)
    row = db.execute(select(ResearchLabReport)).scalar_one()
    assert row.status == "completed" and set(row.detail["steps"].values()) == {"ok"}
    got = items(row.briefing)
    assert got["concentration"]["value"] == "High" and "60%" in got["concentration"]["detail"]
    assert "AAPL" in got["concentration"]["detail"]             # the largest holding is named
    assert got["experiments"]["value"] == "1 parameter trial" and "1 rejected" in got["experiments"]["detail"]
    # every window the strategy screen offers is kept for it: the comparison is too slow for a page
    assert set(row.detail["views"]["strategy_diversification"]) == {"60", "120", "250"}
    assert got["regime"]["value"] == "Not available"            # no price history in this database
    # the same session again writes nothing more
    again = lab.run_cycle(db, now=NOW + timedelta(minutes=30))
    assert again["status"] == "skipped"
    assert len(db.execute(select(ResearchLabReport)).scalars().all()) == 1
    view = lab.briefing_view(db)
    assert view["status"] == "ok" and view["session"] == "2026-12-10" and view["research_only"] is True and not view["stale"]
    assert len(view["items"]) == 12 and view["last_cycle"]["status"] == "completed"


def test_a_failed_step_is_skipped_and_a_limit_suspends_the_cycle(db, monkeypatch):
    from app.services import market_similarity

    def broken(*args, **kwargs):
        raise ValueError("no")

    monkeypatch.setattr(market_similarity, "build", broken)
    result = lab.run_cycle(db, now=NOW)
    assert result["status"] == "partial" and result["failures"] == 1 and result["attempt"] == 1
    row = db.execute(select(ResearchLabReport)).scalar_one()
    assert row.detail["failures"] == [{"step": "market", "error": "ValueError"}] and row.detail["steps"]["market"] == "missing"
    assert any("market step failed" in line for line in row.briefing["sections"]["operations"])

    monkeypatch.setattr(settings, "research_shadow_max_seconds", 0)
    later = NOW + timedelta(days=1)
    result = lab.run_cycle(db, now=later)
    assert result["status"] == "suspended"
    stopped = db.execute(select(ResearchLabReport).where(ResearchLabReport.session == date(2026, 12, 11))).scalar_one()
    assert stopped.briefing is None and "run time over" in stopped.detail["suspended"]
    view = lab.briefing_view(db)
    # the briefing shown is still the last one written, and the suspended cycle is named
    assert view["session"] == "2026-12-10" and view["last_cycle"]["status"] == "suspended" and "run time" in view["last_cycle"]["reason"]


def test_off_switch_empty_view_schedule_and_what_the_cycle_may_not_touch(db, monkeypatch):
    assert lab.briefing_view(db)["status"] == "none yet"
    monkeypatch.setattr(settings, "research_lab_enabled", False)
    assert lab.run_cycle(db, now=NOW) == {"status": "disabled"}
    assert db.execute(select(ResearchLabReport)).first() is None
    assert celery_app.conf.task_routes["app.tasks.jobs.research_lab_job"] == {"queue": "learning"}
    entry = celery_app.conf.beat_schedule["research-lab"]
    shadow = celery_app.conf.beat_schedule["research-shadow-book"]
    assert entry["task"] == "app.tasks.jobs.research_lab_job"
    assert (min(entry["schedule"].hour), min(entry["schedule"].minute)) > (min(shadow["schedule"].hour), min(shadow["schedule"].minute))
    assert required_role("GET", "/stock-paper/morning-briefing") == "viewer"
    source = inspect.getsource(lab)
    for word in ("alpaca", "submit_order", "place_order", "StockPaperOrder", "holdout", "promot", "Strategy(", ".current_status =",
                 "run_experiment", "subprocess", "open("):
        assert word not in source.replace("promotes nothing", "").replace("holdout, model or setting", ""), word
    assert research_shadow_book.Guard is not None


def test_an_account_halted_once_and_trading_again_is_not_called_halted(db):
    """Seen on the first production cycle: halted_at keeps the date of the last halt, so "Halted" showed for a trading account."""
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="acct", currency="USD", cash=Decimal("50000"),
                                buying_power=Decimal("50000"), equity=Decimal("100000"), last_equity=Decimal("100000"),
                                status="reconciled", costs_known=False, accounting_verified=False, reconciliation_required=False,
                                unexplained_residual=False, halted_at=NOW - timedelta(days=14), halt_reason=None, raw_payload={})
    db.add(account)
    db.commit()
    reading = lab._account(db)
    assert reading["halted"] is False
    briefing = lab.compose(readings(account=reading), None)
    assert items(briefing)["readiness"]["value"] == "Ready"
    assert not [line for line in briefing["sections"]["operations"] if "halted" in line]
    account.status, account.halt_reason = "halted", "cash residual"
    db.commit()
    assert items(lab.compose(readings(account=lab._account(db)), None))["readiness"]["value"] == "Halted"


def test_parameter_trials_are_called_what_they_are():
    briefing = lab.compose(readings(experiments={"completed": 1705, "decisions": {"rejected": 1705}, "adopted": 0, "total": 9000,
                                                 "memory": {"records": 246, "closed_families": 19}}), None)
    assert items(briefing)["experiments"]["value"] == "1,705 parameter trials"
    assert "The nightly parameter search recorded 1,705 trial(s) since the last cycle: 1,705 rejected." in briefing["sections"]["learned"]


def test_a_cycle_with_a_failed_step_is_partial_and_is_tried_again_three_times_at_most(db, monkeypatch):
    """The first production cycle lost its market step, was marked completed, and so was never run again."""
    from app.services import market_similarity

    real = market_similarity.build

    def broken(*args, **kwargs):
        raise ValueError("no")

    monkeypatch.setattr(market_similarity, "build", broken)
    first = lab.run_cycle(db, now=NOW)
    assert first["status"] == "partial" and first["attempt"] == 1
    view = lab.briefing_view(db)
    # the briefing is shown, and says plainly that it is incomplete and will be tried again
    assert view["status"] == "ok" and view["session"] == "2026-12-10"
    assert view["last_cycle"]["status"] == "partial" and view["last_cycle"]["failed_steps"] == ["market"]
    assert (view["last_cycle"]["attempts"], view["last_cycle"]["max_attempts"]) == (1, 3)

    # the cause is fixed: the next try the same night reads every step and replaces the report
    monkeypatch.setattr(market_similarity, "build", real)
    second = lab.run_cycle(db, now=NOW + timedelta(hours=2))
    assert second["status"] == "completed" and second["attempt"] == 2
    row = db.execute(select(ResearchLabReport)).scalar_one()
    assert row.status == "completed" and set(row.detail["steps"].values()) == {"ok"}
    assert [(a["status"], a["failed"]) for a in row.detail["attempts"]] == [("partial", ["market"]), ("completed", [])]
    assert not any("step failed" in line for line in row.briefing["sections"]["operations"])
    assert lab.run_cycle(db, now=NOW + timedelta(hours=10))["reason"] == "already written for this session"

    # a cause that stays: three tries, then the session is left alone
    monkeypatch.setattr(market_similarity, "build", broken)
    day = NOW + timedelta(days=1)
    assert [lab.run_cycle(db, now=day + timedelta(hours=h))["status"] for h in (0, 2, 10)] == ["partial"] * 3
    fourth = lab.run_cycle(db, now=day + timedelta(hours=11))
    assert fourth["status"] == "skipped" and "partial after 3 attempts" in fourth["reason"]
    kept = db.execute(select(ResearchLabReport).where(ResearchLabReport.session == date(2026, 12, 11))).scalar_one()
    assert len(kept.detail["attempts"]) == 3 and kept.briefing is not None


def test_a_report_written_before_partial_existed_is_tried_again_and_a_stopped_retry_keeps_the_briefing(db, monkeypatch):
    db.add(ResearchLabReport(session=date(2026, 12, 10), started_at=NOW, finished_at=NOW, status="completed", stage="experiments",
                             briefing={"items": [{"key": "regime", "value": "Not available"}], "sections": {}, "facts": {}},
                             detail={"failures": [{"step": "market", "error": "ProgrammingError"}], "steps": {"market": "missing"}}))
    db.commit()
    view = lab.briefing_view(db)
    assert view["last_cycle"]["status"] == "partial" and view["last_cycle"]["attempts"] == 1
    # a retry stopped by a limit adds its attempt and leaves the earlier briefing in place
    monkeypatch.setattr(settings, "research_shadow_max_seconds", 0)
    assert lab.run_cycle(db, now=NOW + timedelta(hours=2))["status"] == "suspended"
    row = db.execute(select(ResearchLabReport)).scalar_one()
    assert row.status == "completed" and row.briefing["items"][0]["value"] == "Not available"
    assert [a["status"] for a in row.detail["attempts"]] == ["partial", "suspended"]
    monkeypatch.setattr(settings, "research_shadow_max_seconds", 900)
    third = lab.run_cycle(db, now=NOW + timedelta(hours=10))
    assert third["status"] == "completed" and third["attempt"] == 3
    assert db.execute(select(ResearchLabReport)).scalar_one().detail["failures"] == []


def test_finished_days_of_signals_are_kept_with_the_report_and_survive_a_second_try(db, monkeypatch):
    """Reading them again every night took 40 GB a night after a year."""
    from app.models import Strategy, StrategySignal
    from app.services import market_similarity

    strategy = Strategy(name="Breakout", strategy_type="breakout", parameters={}, current_status="shadow")
    db.add(strategy)
    db.flush()
    for day in (8, 9, 10):
        db.add(StrategySignal(strategy_id=strategy.id, symbol="AAPL", action="BUY", signal_time=datetime(2026, 12, day, 15), features={}))
    db.commit()
    real = market_similarity.build
    monkeypatch.setattr(market_similarity, "build", lambda *args, **kwargs: 1 / 0)
    assert lab.run_cycle(db, now=NOW)["status"] == "partial"
    first = db.execute(select(ResearchLabReport)).scalar_one().detail["signal_days"]
    assert [sorted(part["days"]) for part in first] == [["2026-12-08", "2026-12-09"]]       # today is not finished
    monkeypatch.setattr(market_similarity, "build", real)
    assert lab.run_cycle(db, now=NOW + timedelta(hours=2))["status"] == "completed"
    again = db.execute(select(ResearchLabReport)).scalar_one().detail["signal_days"]
    assert again[0] == first[0] and sorted({day for part in again for day in part["days"]})[:2] == ["2026-12-08", "2026-12-09"]
    lab.run_cycle(db, now=NOW + timedelta(days=1))
    latest = db.execute(select(ResearchLabReport).order_by(ResearchLabReport.session.desc()).limit(1)).scalar_one()
    assert latest.session.isoformat() == "2026-12-11"
    assert latest.detail["signal_days"] == []   # every finished day is kept with the report before; none is read twice


def test_readiness_follows_the_trading_cycles_own_rule(db):
    """Reconciled is not enough: a required reconciliation or an open cash difference holds trading too."""
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="acct", currency="USD", cash=Decimal("50000"),
                                buying_power=Decimal("50000"), equity=Decimal("100000"), last_equity=Decimal("100000"),
                                status="reconciled", reconciliation_required=True, unexplained_residual=True, raw_payload={})
    db.add(account)
    db.commit()
    reading = lab._account(db)
    assert reading["halt_sources"] == ["account_reconciliation", "account_residual"]
    briefing = lab.compose(readings(account=reading), None)
    assert items(briefing)["readiness"]["value"] == "Not ready" and items(briefing)["readiness"]["state"] == "problem"
    assert "Trading is held: a reconciliation is required; an unexplained cash difference is open." in briefing["sections"]["operations"]
    account.reconciliation_required = account.unexplained_residual = False
    db.commit()
    assert items(lab.compose(readings(account=lab._account(db)), None))["readiness"]["value"] == "Ready"


def test_the_cycle_is_offered_again_that_evening_and_before_the_next_open():
    schedule = celery_app.conf.beat_schedule
    for name, hour, days in (("research-lab-evening-retry", 21, {1, 2, 3, 4, 5}), ("research-lab-morning-retry", 5, {2, 3, 4, 5, 6})):
        entry = schedule[name]
        assert entry["task"] == "app.tasks.jobs.research_lab_job"
        assert entry["schedule"].hour == {hour} and entry["schedule"].day_of_week == days      # never inside market hours


def test_a_person_can_have_the_report_regenerated_and_the_run_is_kept_under_their_name(db, monkeypatch):
    assert lab.run_cycle(db, now=NOW)["status"] == "completed"
    assert lab.run_cycle(db, now=NOW + timedelta(hours=1))["reason"] == "already written for this session"
    again = lab.run_cycle(db, now=NOW + timedelta(hours=2), requested_by="admin@example.test")
    assert again["status"] == "completed" and again["attempt"] == 2
    row = db.execute(select(ResearchLabReport)).scalar_one()
    assert [(a["by"], a["status"]) for a in row.detail["attempts"]] == [("schedule", "completed"), ("admin@example.test", "completed")]
    view = lab.briefing_view(db)["last_cycle"]
    assert view["attempts"] == 1 and [a["by"] for a in view["attempt_log"]] == ["schedule", "admin@example.test"]

    # runs a person asked for do not use up the three scheduled tries
    from app.services import market_similarity

    def broken(*args, **kwargs):
        raise ValueError("no")

    monkeypatch.setattr(market_similarity, "build", broken)
    day = NOW + timedelta(days=1)
    for hour in (0, 1, 2, 3):
        assert lab.run_cycle(db, now=day + timedelta(hours=hour), requested_by="admin@example.test")["status"] == "partial"
    assert [lab.run_cycle(db, now=day + timedelta(hours=h))["status"] for h in (4, 5, 6, 7)] == ["partial"] * 3 + ["skipped"]


def test_a_regeneration_is_refused_in_the_regular_session_and_right_after_a_run(db, monkeypatch):
    assert lab.regeneration_refusal(db, now=NOW) is None                                # after the close, nothing run yet
    in_session = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)                              # Thursday 10:00 ET
    assert lab.regeneration_refusal(db, now=in_session) == "The cycle runs outside the regular session. It can be started after 16:00 ET."
    lab.run_cycle(db, now=NOW)
    assert lab.regeneration_refusal(db, now=NOW + timedelta(minutes=4)) == "A cycle ran 4 minutes ago. Wait 10 minutes between runs."
    assert lab.regeneration_refusal(db, now=NOW + timedelta(minutes=11)) is None
    assert lab.regeneration_refusal(db, now=datetime(2026, 12, 12, 15, 0, tzinfo=UTC)) is None    # a Saturday
    monkeypatch.setattr(settings, "research_lab_enabled", False)
    assert lab.regeneration_refusal(db, now=NOW) == "The overnight research cycle is switched off."


def test_the_regenerate_route_queues_the_job_for_an_admin_and_writes_the_request_down(db, monkeypatch):
    from types import SimpleNamespace

    from app.api import stock_paper
    from app.models import AuditLog
    from app.tasks import jobs

    assert required_role("POST", "/stock-paper/morning-briefing/regenerate") == "admin"
    queued = []
    monkeypatch.setattr(jobs.research_lab_job, "delay", lambda **kwargs: queued.append(kwargs) or SimpleNamespace(id="task-1"))
    request = SimpleNamespace(state=SimpleNamespace(actor="admin@example.test", auth_role="admin", request_id="r1", auth_evidence={}))
    monkeypatch.setattr(lab, "regeneration_refusal", lambda db, now=None: None)
    assert stock_paper.regenerate_morning_briefing(request, db) == {"status": "queued", "requested_by": "admin@example.test", "research_only": True}
    assert queued == [{"requested_by": "admin@example.test"}]
    monkeypatch.setattr(lab, "regeneration_refusal", lambda db, now=None: "The cycle runs outside the regular session.")
    assert stock_paper.regenerate_morning_briefing(request, db) == {"status": "refused", "reason": "The cycle runs outside the regular session."}
    assert len(queued) == 1
    logged = db.execute(select(AuditLog).where(AuditLog.event_type == "research_lab").order_by(AuditLog.id)).scalars().all()
    assert [(row.action, row.status, row.payload["requested_by"]) for row in logged] == [
        ("regenerate", "queued", "admin@example.test"), ("regenerate", "refused", "admin@example.test")]
    assert logged[0].payload["task_id"] == "task-1"
