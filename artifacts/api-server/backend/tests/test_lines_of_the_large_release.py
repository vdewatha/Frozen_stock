"""Lines of the January release in which a deliberate mistake went unnoticed by every other test."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from app.models import IntradayBar, Notification
from app.models.paper_short_pilot import PaperShortOrder
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder
from app.services import (earnings_calendar, forward_experiments as fe, gate_cost as gc, loss_diagnosis as ld, market_events,
                          paper_short_watch, shares_without_stop, stock_exit_rearm, stock_forward_trial, stock_learning_cycle,
                          stock_paper_ledger, stock_paper_performance as performance,
                          stock_paper_signal_batch as batch, strategy_diversification, verdict_stats as vs)
from app.tasks import jobs
from tests.test_operator_stops_hold import db as paused_db  # noqa: F401  (fixture)
from tests.test_shares_without_stop import _hold
from tests.test_entry_protections import sqlite_db as db  # noqa: F401  (fixture)

UTC = timezone.utc
DAY = date(2026, 11, 5)
OPEN, CLOSE = datetime(2026, 11, 5, 14, 30, tzinfo=UTC), datetime(2026, 11, 5, 21, 0, tzinfo=UTC)


def _minute(db, at, close, *, high=None, low=None, open_=None, feed=None, symbol="NEWS"):  # noqa: F811
    db.add(IntradayBar(symbol=symbol, timeframe="1m", opened_at=at, open=open_ or close, high=high or close, low=low or close,
                       close=close, volume=100, provider=stock_forward_trial.MARKET_DATA_PROVIDER, feed_class=feed,
                       exchange_timestamp=at))
    db.flush()


# ------------------------------------------------------------ shares and stops

def test_only_the_uncovered_shares_are_named_and_part_of_a_share_is_not(paused_db):  # noqa: F811
    account = paused_db.query(StockPaperAccount).one()
    for symbol, held, stop in (("AAPL", "3.4", "3"), ("AMD", "5", "2"), ("KO", "4", "4"), ("MSFT", "2", None), ("PEP", "3", "2")):
        _hold(paused_db, symbol, held)
        order = paused_db.query(StockPaperOrder).filter_by(symbol=symbol).one()
        if stop is None:
            paused_db.delete(order)
        else:
            order.quantity = Decimal(stop)
    paused_db.commit()
    assert shares_without_stop.holdings_without_stop(paused_db, account.id) == ["AMD 3", "MSFT 2", "PEP 1"]


def test_shares_from_before_the_first_fill_do_not_make_a_strategys_lot_disappear(db):  # noqa: F811
    """Nine were held, the strategy bought four, ten were sold: three are left and the strategy still owns them."""
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="paper-1", status="ACTIVE", currency="USD", cash=Decimal("1000"), buying_power=Decimal("1000"),
                                 equity=Decimal("1000"), raw_payload={})
    db.add(account)
    db.flush()
    for number, (side, quantity, owner) in enumerate((("buy", "4", 7), ("sell", "10", None))):
        order = StockPaperOrder(account_id=account.id, client_order_id=f"o{number}", symbol="AMD", side=side, quantity=Decimal(quantity),
                                order_type="market", time_in_force="day", order_class="simple", status="filled", source="test",
                                strategy_id=owner, reserved_cash=Decimal("0"), uncertain_submission=False, raw_payload={})
        db.add(order)
        db.flush()
        db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id=f"f{number}", cost_known=True, symbol="AMD", side=side,
                              quantity=Decimal(quantity), price=Decimal("100"), filled_at=OPEN + timedelta(minutes=number), raw_payload={}))
    db.flush()
    assert stock_exit_rearm._owner_buckets(db, account.id, "AMD", Decimal("3")) == ({7: Decimal("3")}, False)


def test_an_order_can_be_sent_from_the_first_second_of_the_session_to_the_last():
    assert stock_paper_ledger.time_to_the_close(OPEN) == CLOSE - OPEN
    assert stock_paper_ledger.time_to_the_close(OPEN - timedelta(seconds=1)) == timedelta(0)
    assert stock_paper_ledger.time_to_the_close(CLOSE - timedelta(seconds=1)) == timedelta(seconds=1)
    assert stock_paper_ledger.time_to_the_close(CLOSE) == timedelta(0)


def test_one_unreadable_time_does_not_hide_the_fill_after_it():
    rows = [{"transaction_time": "not a time"}, {"transaction_time": OPEN.isoformat()}]
    assert stock_paper_ledger._filled_since(({}, [], [], rows, OPEN), OPEN)
    assert not stock_paper_ledger._filled_since(({}, [], [], rows, OPEN), OPEN + timedelta(seconds=1))


# ------------------------------------------------------------------------ cash

def test_a_cash_difference_counts_as_explained_only_when_every_part_agrees():
    replay = {"inventory_equation_matches": True, "journal_sha256": "a", "cash_residual": "0.004"}
    matched = {"status": "matched", "journal_sha256": "a", "unrounded_cash_residual": "0.004"}
    assert performance._explained_by_reconciliation(replay, matched) is True
    for changed in ({"status": "halted"}, {"journal_sha256": "b"}, {"unrounded_cash_residual": "0.005"}, {"unrounded_cash_residual": None}):
        assert performance._explained_by_reconciliation(replay, matched | changed) is False
    assert performance._explained_by_reconciliation(replay | {"inventory_equation_matches": False}, matched) is False
    assert performance._explained_by_reconciliation(replay, None) is False


# ------------------------------------------------------------------ short pilot

def _short(db, symbol, intent, quantity, filled, at, slot=None):  # noqa: F811
    fields = {column.name: None for column in PaperShortOrder.__table__.columns if column.name != "id"}
    fields |= dict(client_order_id=f"{symbol}-{intent}-{at:%H%M}", symbol=symbol, intent=intent, quantity=Decimal(quantity),
                   filled_quantity=Decimal(filled), active_slot=slot, status="filled", created_at=at)
    return SimpleNamespace(**fields)


def test_shorts_count_what_was_filled_and_from_the_moment_they_are_old_enough():
    rows = [_short(None, "AAPL", "open_short", "2", "1", OPEN),                 # ended half filled: one share is short
            _short(None, "MSFT", "open_short", "2", "0", OPEN, slot=1),         # not known yet: counts in full
            _short(None, "KO", "open_short", "2", "2", OPEN), _short(None, "KO", "cover_short", "2", "2", OPEN)]
    db = SimpleNamespace(query=lambda *_: SimpleNamespace(filter=lambda *_: SimpleNamespace(all=lambda: rows)))  # noqa: F811
    assert paper_short_watch.shorts_at_risk(db, opened_before=OPEN) == {"AAPL": Decimal("1"), "MSFT": Decimal("2")}
    assert paper_short_watch.shorts_at_risk(db, opened_before=OPEN - timedelta(seconds=1)) == {}


def test_only_a_cover_or_a_judged_exit_counts_as_watching_a_short():
    assert paper_short_watch._watched({"action": "cover_short", "order": {"symbol": "AAPL"}}) == {"AAPL"}
    assert paper_short_watch._watched({"action": "open_short", "order": {"symbol": "AAPL"}}) == set()
    assert paper_short_watch._watched({"decisions": [{"symbol": "KO", "action": "hold_short"}, {"symbol": "PEP", "action": "skip"}]}) == {"KO"}


def test_the_short_watch_runs_every_five_minutes():
    from app.tasks.celery_app import celery_app

    assert celery_app.conf.beat_schedule["short-pilot-watch-job"]["schedule"] == 300


# ----------------------------------------------------------------- model trials

def test_the_newest_session_minute_is_from_the_session_only(db):  # noqa: F811
    newest = lambda now: stock_forward_trial._newest_session_bar(db, "NEWS", now)  # noqa: E731
    _minute(db, CLOSE, 9.0)
    _minute(db, OPEN - timedelta(minutes=1), 8.0)
    assert newest(CLOSE + timedelta(hours=1)) is None
    _minute(db, OPEN, 10.0)
    assert newest(CLOSE + timedelta(hours=1)).close == 10.0
    assert newest(OPEN) is None                                      # a minute that starts now is not complete


# --------------------------------------------------------------- after-loss report

def test_the_rest_of_the_day_is_read_in_the_daily_bars_prices(db):  # noqa: F811
    seen = OPEN + timedelta(hours=3)
    _minute(db, seen - timedelta(minutes=1), 500.0)                  # before the signal: not part of it
    _minute(db, seen + timedelta(minutes=15), 102.0, open_=100.0, high=110.0, low=90.0)
    _minute(db, CLOSE - timedelta(minutes=30), 104.0, high=120.0, low=80.0)
    bar = gc.seen_bar(db, "NEWS", DAY, seen, 52.0)                   # the daily bar was halved by a later split
    assert bar == {"open": 50.0, "high": 60.0, "low": 40.0}
    assert gc.seen_bar(db, "NEWS", DAY, seen - timedelta(minutes=16), 52.0)["high"] == 250.0
    assert gc.seen_bar(db, "NEWS", DAY, seen + timedelta(seconds=-1), 52.0) is None     # the next price is over 15 minutes away
    assert gc.seen_bar(db, "NEWS", DAY, CLOSE - timedelta(minutes=29), 52.0) is None    # no price at all after it


def test_without_a_price_near_the_close_the_basis_is_not_guessed(db):  # noqa: F811
    _minute(db, CLOSE - timedelta(minutes=31), 100.0)
    minutes = gc._minutes(db, "NEWS", OPEN, CLOSE)
    assert gc._basis(minutes, CLOSE, 50.0) is None and gc._basis([], CLOSE, 50.0) is None
    _minute(db, CLOSE - timedelta(minutes=30), 100.0)
    minutes = gc._minutes(db, "NEWS", OPEN, CLOSE)
    assert gc._basis(minutes, CLOSE, 50.0) == 0.5
    assert gc._basis(minutes, CLOSE, 100.1) == 1.0 and gc._basis(minutes, CLOSE, 101.0) == 1.01


def test_whole_market_minutes_are_preferred_and_empty_prices_are_left_out(db):  # noqa: F811
    _minute(db, OPEN, 100.0, feed="iex")
    _minute(db, OPEN + timedelta(minutes=1), 0.0, feed="iex")
    assert [row.close for row in gc._minutes(db, "NEWS", OPEN, CLOSE)] == [100.0]
    _minute(db, OPEN + timedelta(minutes=2), 101.0, feed="sip")
    assert [row.close for row in gc._minutes(db, "NEWS", OPEN, CLOSE)] == [101.0]
    assert gc._minutes(db, "NEWS", OPEN, OPEN + timedelta(minutes=2))[0].close == 100.0    # the end is not part of it


def test_a_signal_counts_as_late_only_after_twenty_minutes_of_its_own_session():
    at = lambda minutes, session=DAY: gc._seen_late(  # noqa: E731
        {"session": DAY.isoformat(), "seen_at": (OPEN + timedelta(minutes=minutes)).isoformat()}, session)
    assert at(20) is None and at(21) == OPEN + timedelta(minutes=21)
    assert at(60, DAY + timedelta(days=1)) is None and at(60, None) is None
    assert gc._seen_late({"session": DAY.isoformat()}, DAY) is None


def test_the_report_fetches_the_missing_prices_of_both_refused_and_taken_buys(monkeypatch, db):  # noqa: F811
    fetched = []
    monkeypatch.setattr(gc, "blocked_trades", lambda _rows: [{"symbol": "GONE", "gate": "entry_cap"}])
    monkeypatch.setattr(gc, "taken_trades", lambda _rows: [{"symbol": "SOLD"}])

    def refresh(_db, trades, **_how):
        fetched.extend(trade["symbol"] for trade in trades)
        raise InterruptedError                                       # the rest of the report has its own tests

    monkeypatch.setattr(gc, "refresh_lapsed_prices", refresh)
    with pytest.raises(InterruptedError):
        gc.build_gate_costs(db, now=CLOSE + timedelta(hours=2), importer=lambda *_: None)
    assert fetched == ["GONE", "SOLD"]


# --------------------------------------------------------------- forward experiments

def test_every_usual_split_is_recognised_and_nothing_else():
    for factor in [1 / n for n in (2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 40, 50, 100)] + [2 / 3, 3 / 4, 4 / 5, 2 / 5, 2, 3, 10, 100]:
        assert fe.split_factor(100.0, 100.0 * factor, 100.0 * factor) == pytest.approx(factor)
    assert fe.split_factor(100.0, 100.0, 100.0) == 1.0
    assert fe.split_factor(100.0, 88.0, 88.0) is None


def test_a_days_low_and_high_decide_whether_a_price_was_split():
    """Bought at 60 on a day that closed at 100 but traded from 55: no split, a gain of two thirds."""
    frame = pd.DataFrame({"date": ["2026-11-05", "2026-11-06"], "low": [55.0, 99.0], "high": [101.0, 101.0], "close": [100.0, 100.0]})
    trade = {"symbol": "AAPL", "entry_date": "2026-11-05", "exit_date": "2026-11-06", "entry_price": 60.0, "exit_price": 100.0}
    out = fe.equal_weight_series([trade], {"AAPL": frame}.get, ["AAPL"], cost_bps=0.0)
    assert out["return_pct"] == pytest.approx(66.67, abs=0.01)


def test_overlapping_days_weigh_as_much_as_they_share():
    """Three entry days, each held to the third: by hand 1 + 2 * (2/3 + 1/3 + 1/2) / 3."""
    days = ["2026-11-02", "2026-11-03", "2026-11-04"]
    held = vs.overlap_inflation(dict.fromkeys(days, 1.0), dict.fromkeys(days, days[2]))
    assert held == pytest.approx(1 + 2 * (2 / 3 + 1 / 3 + 1 / 2) / 3)
    assert vs.overlap_inflation(dict.fromkeys(days, 1.0), {day: day for day in days}) == 1.0


# ------------------------------------------------------------------ loss reasons

def test_a_report_counts_from_just_after_the_buy_to_the_sale_itself():
    start, end = OPEN + timedelta(hours=1), OPEN + timedelta(days=1, hours=1)
    bars = [{"price_date": DAY, "close": 90.0}]
    move = lambda at: ld.earnings_reaction(  # noqa: E731
        "AAPL", start, end, lambda _symbol: pd.DataFrame({"reported_at": [at]}), bars, entry_price=100.0, exit_price=80.0)
    assert move(start) is None and move(end + timedelta(seconds=1)) is None
    assert move(start + timedelta(seconds=1)) == pytest.approx(-0.10)
    assert move(end) == pytest.approx(80 / 90 - 1)


def test_a_move_the_size_of_a_split_is_not_called_a_market_move(monkeypatch):
    prices = {1: 100.0, 2: 70.0, 3: 70.1, 4: None}
    lookup = ld.PriceLookup(None)
    monkeypatch.setattr(lookup, "at", lambda _symbol, moment: prices[moment])
    assert lookup.window_return("XLK", 1, 2) is None and lookup.window_return("XLK", 1, 4) is None
    assert lookup.window_return("XLK", 1, 3) == pytest.approx(-0.299)


# ------------------------------------------------------------- lookups and alerts

def test_signal_days_kept_from_earlier_count_for_the_asked_rules_and_days_only():
    kept = {"first": "2026-11-02", "last": "2026-11-04", "days": {
        day: {"symbols": ["AAPL", "KO"], "strategies": {"1": {"missing": ["KO"], "buys": ["AAPL"]}, "2": {"missing": [], "buys": []}}}
        for day in ("2026-11-02", "2026-11-04")}}
    rows, start = strategy_diversification._kept_days(SimpleNamespace(execute=lambda _query: [([kept],), (None,)]), [1], date(2026, 11, 3))
    assert [row[:3] for row in rows] == [(1, "AAPL", "2026-11-04")] and start == date(2026, 11, 5)


@pytest.mark.parametrize("ahead, warned", [(0, False), (market_events.DATES_KNOWN_AHEAD_DAYS, False), (-1, True)])
def test_a_report_due_today_is_a_known_date(monkeypatch, ahead, warned):
    told = []
    monkeypatch.setattr("app.services.notifications.keep_one_warning", lambda _db, _source, _title, message, **_k: told.append(message))
    monkeypatch.setattr(market_events.settings, "market_event_blackout_enabled", True)
    events = [{"kind": kind, "date": (DAY + timedelta(days=ahead)).isoformat()} for kind in market_events.FRED_RELEASES]
    market_events._tell_about_unknown_dates(None, {"events": events, "errors": {}}, DAY)
    assert len(told) == 1 and bool(told[0]) is warned


@pytest.mark.parametrize("needed", ["uses_sector", "uses_news", "uses_feature", None])
def test_a_rule_that_needs_outside_data_is_recognised(monkeypatch, needed):
    for name in ("uses_sector", "uses_news", "uses_feature"):
        monkeypatch.setattr(batch, name, lambda *_a, answer=name == needed: answer)
    assert batch._read_outside_data("discovered", {"rule": {"any": "rule"}}, None) is (needed is not None)


def test_an_unknown_earnings_answer_is_asked_again_sooner_than_a_known_one(monkeypatch):
    monkeypatch.setattr(earnings_calendar, "_cache", {})
    asked = []
    answers = {"AAPL": None, "MSFT": [DAY + timedelta(days=20)], "SPY": []}
    fetch = lambda symbol: asked.append(symbol) or answers[symbol]  # noqa: E731
    for at in (OPEN, OPEN + earnings_calendar.RETRY_AFTER):
        for symbol in answers:
            earnings_calendar.upcoming_earnings(symbol, now=at, fetch=fetch)
    assert asked == ["AAPL", "MSFT", "SPY", "AAPL"]                   # a fund has no reports: an empty list is an answer


def test_another_cycles_alert_is_left_alone(db):  # noqa: F811
    for cycle in ("mine", "other"):
        db.add(Notification(category="stock_learning_cycle", severity="warning", source="scheduled_paper_handoff", title="t", message="m",
                            status="open", payload={"cycle_id": cycle, "dedupe_key": "k"}))
    db.flush()
    assert stock_learning_cycle._handoff_alert_is_open(db, SimpleNamespace(cycle_id="mine"), "k") is True
    assert stock_learning_cycle._handoff_alert_is_open(db, SimpleNamespace(cycle_id="mine"), None) is False
    assert {row.payload["cycle_id"]: row.status for row in db.query(Notification)} == {"mine": "resolved", "other": "open"}


# ----------------------------------------------------------- jobs that save and act

@pytest.mark.parametrize("job, module, name", [
    ("database_size_warning_job", "app.services.database_size", "record_size_warning"),
    ("gate_cost_job", "app.services.gate_cost", "record_gate_costs"),
    ("short_pilot_watch_job", "app.services.paper_short_watch", "check_short_watch"),
    ("explained_halt_auto_resume_job", "app.services.stock_recovery", "attempt_explained_halt_auto_resume"),
    ("paper_auto_revalidation_job", "app.services.auto_revalidation", "run_auto_revalidation"),
])
def test_the_job_does_its_work_and_saves_it(monkeypatch, job, module, name):
    import importlib

    done = []
    fake = SimpleNamespace(commit=lambda: done.append("saved"), rollback=lambda: None)
    monkeypatch.setattr(jobs, "_run_job", lambda _name, work: work(fake))
    monkeypatch.setattr(importlib.import_module(module), name, lambda *a, **k: done.append("worked") or {"status": "complete"})
    monkeypatch.setattr("app.services.database_size.read_size", lambda _db: {"bytes": 1})
    monkeypatch.setattr("app.services.risk_actions.reset_drawdown_kill_switch_after_window", lambda _db: {})
    result = getattr(jobs, job)()
    assert result["status"] == "complete" and done[0] == "worked"
    if "resume" not in job and "revalidation" not in job:            # those two save for themselves
        assert done == ["worked", "saved"]
