"""Alerts a person can trust: the worst first, no false "held back", and nothing left open for good."""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from app.models import Notification
from app.services import held_back_alarm as alarm
from app.services.deployment_monitor import run_deployment_monitor
from app.services.live_operations import _alerts
from app.services.notifications import close_earlier_notices, create_notification
from tests.test_entry_protections import sqlite_db  # noqa: F401  (fixture)

NOW = datetime(2026, 10, 27, 16, 0, tzinfo=UTC)  # a Tuesday, noon in New York


class Store:
    """The few Redis calls the alarm makes."""

    def __init__(self):
        self.rows = {}

    def pipeline(self):
        return self

    def hincrby(self, key, field, by):
        row = self.rows.setdefault(key, {})
        row[field] = str(int(row.get(field, 0)) + by)

    def hsetnx(self, key, field, value):
        self.rows.setdefault(key, {}).setdefault(field, value)

    def hset(self, key, field, value):
        self.rows.setdefault(key, {})[field] = value

    def hgetall(self, key):
        return self.rows.get(key, {})

    def expire(self, *_a):
        pass

    def execute(self):
        pass

    def close(self):
        pass


def _note(db, severity, title, minutes_ago=0, **values):
    row = create_notification(db, category="test", severity=severity, source=values.pop("source", "test"), title=title, message="m", **values)
    row.created_at = NOW.replace(tzinfo=None) - timedelta(minutes=minutes_ago)
    db.commit()
    return row


def test_newer_warnings_do_not_push_a_critical_alert_off_the_page(sqlite_db):  # noqa: F811
    db = sqlite_db
    _note(db, "critical", "NVDA is far below its stop", minutes_ago=600)
    for k in range(60):
        _note(db, "warning", f"warning {k}", minutes_ago=k)
    _note(db, "info", "Paper trading auto-resumed")
    resolved = _note(db, "critical", "over")
    resolved.status = "resolved"
    db.commit()
    parts = {"recovery": {"status": "blocked", "reason": "r"}, "model": {"status": "degraded", "reason": "r"}, "broker": {"status": "healthy", "reason": "r"}}
    shown = _alerts(db, parts, NOW)
    assert [row["title"] for row in shown[:4]] == ["NVDA is far below its stop", "Recovery is blocked", "warning 0", "warning 1"]
    assert len(shown) == 50 and not any(row["severity"] == "info" or row["title"] == "over" for row in shown)


def _cycles(store, *results, at=NOW, db=None):
    """Run the signal job with these answers of the trading cycle."""
    from app.tasks import jobs

    real = alarm._redis
    alarm._redis = lambda: store
    try:
        for result in results:
            with patch("app.services.stock_paper_autotrader.run_stock_paper_signal_cycle", return_value=result), \
                    patch.object(jobs, "_run_job", side_effect=lambda _name, work: work(db)), \
                    patch.object(alarm, "datetime", wraps=datetime, **{"now.return_value": at}):
                jobs.paper_trading_signal_job()
    finally:
        alarm._redis = real


PAUSED = {"status": "skipped", "reason": "stock paper account is not reconciled"}
REFUSED = {"status": "complete", "results": [{"status": "blocked", "reason": "Scheduled paper execution blocked by launch admission: x"}]}


@pytest.mark.parametrize("after,open_alarm", [
    ({"status": "complete", "results": []}, False), ({"status": "complete", "results": [{"status": "skipped", "reason": "one position per symbol"}]}, False),
    ({"status": "partially_complete", "results": []}, True), (REFUSED, True), (PAUSED, True), ({"status": "skipped", "reason": "regular market session is closed"}, True)])
def test_a_pause_that_kept_nobody_from_trading_is_no_warning(sqlite_db, after, open_alarm):  # noqa: F811
    db, store = sqlite_db, Store()
    _cycles(store, PAUSED, PAUSED)
    assert alarm.check_held_back_session(db, now=NOW, client=store)["alarm"] == "opened"
    _cycles(store, after)
    alarm.check_held_back_session(db, now=NOW, client=store)
    db.commit()
    assert (db.query(Notification).one().status == "open") is open_alarm
    _cycles(store, PAUSED, at=NOW + timedelta(minutes=5))  # stopped again after that: a warning again
    assert alarm.check_held_back_session(db, now=NOW + timedelta(minutes=5), client=store).get("alarm") in {"opened", "updated"}


@pytest.mark.parametrize("held,missed,settled", [((), True, False), (("SPY",), True, True), ((), False, True)])
def test_a_buy_refused_until_its_time_was_over_keeps_the_warning(sqlite_db, held, missed, settled):  # noqa: F811
    """Refused from 9:45 to 10:15, a daily-bar BUY is a HOLD from then on, and the alarm first looks at 10:30."""
    from app.models.stock_paper import StockPaperPosition

    db, store = sqlite_db, Store()
    for symbol in held:
        db.add(StockPaperPosition(account_id=1, symbol=symbol, quantity=1, average_entry_price=100, observed_at=NOW, raw_payload={}))
    db.commit()
    _cycles(store, REFUSED, PAUSED)
    row = {"symbol": "SPY", "status": "observed", "signal_action": "HOLD", "reason": "signal is not actionable"}
    _cycles(store, {"status": "complete", "results": [row | ({"entry_window_missed": True} if missed else {})]}, db=db)
    assert bool(alarm.check_held_back_session(db, now=NOW, client=store)["held_back"]) is not settled


def test_the_closing_minutes_do_not_settle_a_refused_buy(sqlite_db):  # noqa: F811
    store = Store()
    late = {"status": "skipped", "reason": "no new entries in the last 10 minutes before the 16:00 ET close"}
    _cycles(store, REFUSED, {"status": "complete", "results": [late]})
    assert alarm.check_held_back_session(sqlite_db, now=NOW, client=store)["held_back"]


def test_a_buy_past_its_window_is_marked_in_the_answer_of_the_cycle():
    from types import SimpleNamespace

    from app.services.stock_paper_ledger import _stock_paper_signal_result

    def answer(**timing):
        signal = SimpleNamespace(id=1, symbol="SPY", action="HOLD", confidence=0.5, reason="x", features={"entry_timing": timing})
        return _stock_paper_signal_result(signal, "rsi2", {"close": 1}, False).get("entry_window_missed")

    assert answer(withheld_action="BUY", in_window=False) is True
    assert answer(withheld_action="BUY", in_window=True) is None  # withheld for an old bar: nothing was kept from being sent
    assert answer(in_window=False) is None


def test_the_warning_says_how_often_and_why(sqlite_db):  # noqa: F811
    db, store = sqlite_db, Store()
    alarm.record_held_back("signals", "the account is not reconciled", count=10, now=NOW, client=store)
    alarm.record_held_back("target_weight", "no fresh price", now=NOW, client=store)
    alarm.check_held_back_session(db, now=NOW, client=store)
    db.commit()
    assert db.query(Notification).one().message == (
        "Trading was stopped this session and these have not traded since: strategy signals: 10x, last: the account is not reconciled; "
        "slow book (VOO/SGOV): 1x, last: no fresh price.")


@pytest.mark.parametrize("again", [True, False])
def test_yesterdays_warning_closes_once_today_has_been_judged(sqlite_db, again):  # noqa: F811
    db, store = sqlite_db, Store()
    yesterday = NOW - timedelta(days=1)
    alarm.record_held_back("signals", "r", now=yesterday, client=store)
    alarm.check_held_back_session(db, now=yesterday, client=store)
    if again:
        alarm.record_held_back("signals", "r", now=NOW, client=store)
    alarm.check_held_back_session(db, now=NOW.replace(hour=14), client=store)  # too early to judge: it stays
    assert db.query(Notification).filter_by(status="open").count() == 1
    alarm.check_held_back_session(db, now=NOW, client=store)
    db.commit()
    assert [row.entity_id for row in db.query(Notification).filter_by(status="open")] == ([20261027] if again else [])
    assert db.query(Notification).filter_by(entity_id=20261026).one().resolved_at == NOW.replace(tzinfo=None)


def test_a_new_notice_takes_the_place_of_the_last_one(sqlite_db):  # noqa: F811
    db = sqlite_db
    old, other, warning = (_note(db, severity, "t", source=source) for severity, source in (("info", "weekly_report"), ("info", "x"), ("warning", "weekly_report")))
    close_earlier_notices(db, "weekly_report")
    db.commit()
    assert [row.status for row in (old, other, warning)] == ["resolved", "open", "open"] and old.resolved_at is not None


@pytest.mark.parametrize("blockers,readiness,held,message", [
    ([], ["Scheduler health"], ["Model freshness"], "Blocked by: Scheduler health. Readiness warnings holding paper runs: Model freshness."),
    (["Redis"], ["Redis", "Scheduler health"], [], "Blocked by: Redis, Scheduler health."),
    ([], [], ["Model freshness"], "No check is blocked. Readiness warnings holding paper runs: Model freshness.")])
def test_the_deployment_alert_names_what_blocks(sqlite_db, blockers, readiness, held, message):  # noqa: F811
    snapshot = {"deployable": False, "blockers": blockers, "readiness_status": "blocked", "readiness_blockers": readiness,
                "readiness": {"paper_trading_unexpected_warnings": held}, "checks": []}
    with patch("app.services.deployment_monitor.deployment_monitor_snapshot", return_value=snapshot):
        run_deployment_monitor(sqlite_db, source="test")
    assert sqlite_db.query(Notification).one().message == message


# ------------------------------------------------- daily prices that never came

def _import_prices(db, *arriving):
    """The real import job with a provider that answers for ``arriving`` only."""
    from app.models import Asset, MarketPrice
    from app.services.strategy_execution_policy import ET, previous_session
    from app.tasks import jobs

    if not db.query(Asset).count():
        db.add_all(Asset(symbol=symbol, name=symbol, asset_type="stock", is_active=True) for symbol in ("AAPL", "KO", "XLE"))
        db.commit()

    def fetch(_db, symbol, _period):
        if symbol in arriving:
            day = previous_session(datetime.now(UTC).astimezone(ET).date())
            if not db.query(MarketPrice).filter_by(symbol=symbol, price_date=day).count():
                db.add(MarketPrice(symbol=symbol, price_date=day, close=10, source="yfinance"))
                db.commit()
        return {"symbol": symbol, "trusted": symbol in arriving}

    with patch.object(jobs, "_run_job", side_effect=lambda _name, work: work(db)), \
            patch("app.services.seed.ensure_paper_execution_assets", return_value=[]), \
            patch.object(jobs, "import_market_prices", side_effect=fetch), \
            patch.object(jobs, "ingest_corporate_actions"), patch.object(jobs, "refresh_decision_journal_outcomes"), \
            patch.object(jobs, "run_memory_replay_gate_monitor"), patch.object(jobs, "refresh_agent_research_evaluations"), \
            patch.object(jobs.strategy_learning_batch_job, "apply_async"):
        jobs.daily_market_data_import()
    return [(row.severity, row.status, row.message[:31]) for row in db.query(Notification).filter_by(source="daily_prices_missing")]


@pytest.mark.parametrize("judged, other, alerts", [
    ("2026-10-27T13:30:05", [], 0),  # 09:30:05: no minute of the new session can be stored yet
    ("2026-10-27T13:33:05", [], 1),
    ("2026-10-27T13:29:55", [], 1),
    ("2026-10-27T13:30:05", ["Risk state"], 1),
    ("2026-10-24T13:30:05", [], 1),  # a Saturday has no first minute
])
def test_the_first_minute_of_a_session_is_no_blocked_deployment(sqlite_db, judged, other, alerts):  # noqa: F811
    snapshot = {"deployable": False, "blockers": [], "readiness_status": "blocked", "checks": [],
                "readiness_blockers": ["Intraday feed", *other],
                "readiness": {"generated_at": datetime.fromisoformat(judged)}}
    with patch("app.services.deployment_monitor.deployment_monitor_snapshot", return_value=snapshot):
        run_deployment_monitor(sqlite_db, source="test")
    assert sqlite_db.query(Notification).count() == alerts


def test_missing_daily_prices_give_one_warning_until_they_arrive(sqlite_db):  # noqa: F811
    assert _import_prices(sqlite_db) == [("warning", "open", "Only 0 of 3 stocks have a daily")]
    assert _import_prices(sqlite_db, "KO") == [("warning", "open", "Only 1 of 3 stocks have a daily")]
    assert _import_prices(sqlite_db, "AAPL")[0][1] == "resolved"  # two of three: one quiet stock is no outage


def test_a_failed_import_with_the_price_already_there_is_no_alarm(sqlite_db):  # noqa: F811
    assert _import_prices(sqlite_db, "AAPL", "KO", "XLE") == []
    assert _import_prices(sqlite_db) == []


# ------------------------------------------------- report days nobody knows

def test_unknown_report_dates_give_one_warning_until_they_are_known(sqlite_db, monkeypatch):  # noqa: F811
    from datetime import date

    from app.services import market_events as events

    monkeypatch.setattr(events.settings, "market_event_blackout_enabled", True)

    def refresh(*dates, day=4):
        fred = {"release_dates": [{"date": value} for value in dates]}
        events.refresh_market_events(sqlite_db, datetime(2027, 1, day, 13, tzinfo=UTC),
                                     fomc=lambda: [date(2027, 1, 27)], fred=lambda *_a, **_k: fred)
        return [(row.severity, row.status) for row in sqlite_db.query(Notification).filter_by(source="market_event_dates_missing")]

    assert refresh("2026-12-04") == [("warning", "open")]  # an answer without an error, and no coming date in it
    assert refresh("2026-12-04", day=5) == [("warning", "open")]
    assert "CPI inflation report and the jobs report is not known." in sqlite_db.query(Notification).one().message
    assert refresh("2026-12-04", "2027-01-08", day=6) == [("warning", "resolved")]


def test_a_lookup_that_fails_says_why_the_dates_are_unknown(sqlite_db, monkeypatch):  # noqa: F811
    from datetime import date

    from app.services import market_events as events

    monkeypatch.setattr(events.settings, "market_event_blackout_enabled", True)

    def down(*_a, **_k):
        raise ConnectionError

    events.refresh_market_events(sqlite_db, datetime(2027, 1, 4, 13, tzinfo=UTC), fomc=lambda: [date(2027, 1, 27)], fred=down)
    assert "is not known (ConnectionError). Until it is, new BUYs are not held back" in sqlite_db.query(Notification).one().message
