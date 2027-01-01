"""Loss diagnosis: why each paper trade lost, and which failures repeat."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from app.models import IntradayBar, MarketPrice
from app.services import loss_diagnosis as ld
from app.services import trade_attribution
from app.services.strategies.base import ExitPolicy
from app.services.strategies.registry import get_strategy
from app.services.strategies.technical import BACKTESTED_BRACKET_EXIT_POLICY
from tests.test_loss_feedback_loop import _book, db  # noqa: F401  (fixture)
from tests.test_paper_trade_scorecard import at

UTC = timezone.utc


def _loss(r=-0.03, **context):
    return ld.diagnose(gross_return=r, is_loss=True, **context)


@pytest.mark.parametrize("context, cause, family", [
    ({"benchmark_return": -0.03}, "missed_market_move", "missed"),
    ({"benchmark_return": -0.002, "sector_symbol": "XLK", "sector_return": -0.025}, "missed_sector_move", "missed"),
    ({"benchmark_return": 0.004, "sector_symbol": "XLK", "sector_return": 0.001}, "signal_wrong", "strategy"),
    ({"benchmark_return": -0.03, "earnings_in_hold": True}, "missed_earnings", "missed"),
    ({"benchmark_return": 0.0, "news_used": True, "news_sentiment": 0.6}, "news_wrong", "news"),
    ({"benchmark_return": 0.0, "news_used": True, "news_sentiment": -0.2}, "signal_wrong", "strategy"),
    ({}, "unknown_context", "unknown"),
])
def test_each_loss_gets_one_cause(context, cause, family):
    result = _loss(**context)
    assert result["cause"] == cause and result["family"] == family and result["lesson"]


def test_stock_falling_well_beyond_a_falling_market_is_the_signal():
    result = _loss(-0.06, benchmark_return=-0.02)
    assert result["cause"] == "signal_wrong" and result["excess_vs_market"] == pytest.approx(-0.04)
    assert "market_down" in result["contributing"]


def test_small_losses_are_noise_and_an_etf_is_not_explained_by_itself():
    assert _loss(-0.003, benchmark_return=-0.03)["cause"] == "noise"
    own = _loss(-0.03, benchmark_return=0.0, sector_symbol="SPY", sector_return=-0.03)
    assert own["cause"] == "signal_wrong" and own["sector_symbol"] is None


def test_wins_separate_edge_from_market_drift():
    drift = ld.diagnose(gross_return=0.02, is_loss=False, benchmark_return=0.03)
    edge = ld.diagnose(gross_return=0.03, is_loss=False, benchmark_return=0.005)
    assert drift["cause"] == "market_tailwind" and drift["family"] == "win"
    assert edge["cause"] == "edge"


def test_contributing_flags():
    result = _loss(benchmark_return=-0.03, concurrent_same_symbol=2, same_session_stops=7, exit_tested=False)
    assert result["contributing"] == ["crowded_symbol", "clustered_stops", "exit_untested", "market_down"]
    assert _loss(benchmark_return=0.0, same_session_stops=2, exit_tested=True)["contributing"] == []


def test_exit_tested_compares_the_entry_legs_with_the_declared_policy():
    policy = BACKTESTED_BRACKET_EXIT_POLICY
    assert ld.exit_tested(policy, entry_price=100, stop_price=97, take_profit_price=106) is True
    assert ld.exit_tested(policy, entry_price=100, stop_price=97, take_profit_price=103) is False
    assert ld.exit_tested(None, entry_price=100, stop_price=97, take_profit_price=103) is False
    assert ld.exit_tested(policy, entry_price=100, stop_price=None, take_profit_price=None) is None
    stop_only = ExitPolicy(stop_loss_pct=0.10, take_profit_pct=0.0)
    assert ld.exit_tested(stop_only, entry_price=100, stop_price=90, take_profit_price=None) is True


def test_news_is_read_from_signal_features():
    assert ld.news_from_features({"rsi": 4}) == (False, None)
    assert ld.news_from_features({"news_context": {"sentiment_score": 0.4}}) == (True, 0.4)
    assert ld.news_from_features({"sentiment": "n/a"}) == (True, None)


def test_earnings_between():
    start, end = datetime(2026, 10, 28, 15, tzinfo=UTC), datetime(2026, 11, 3, 15, tzinfo=UTC)
    events = pd.DataFrame({"reported_at": [pd.Timestamp("2026-10-30 16:05", tz="America/New_York")],
                           "surprise_pct": [3.0]})
    assert ld.earnings_between("AAPL", start, end, lambda s: events) is True
    assert ld.earnings_between("AAPL", end, end + timedelta(days=3), lambda s: events) is False
    assert ld.earnings_between("AAPL", start, end, lambda s: None) is None
    assert ld.earnings_between("AAPL", start, end, None) is None
    assert ld.earnings_between("SPY", start, end, None) is False  # funds have no earnings


def _detail(strategy, cause, day, symbol="AAPL"):
    family = ld.FAMILIES[cause]
    return {"strategy_type": strategy, "symbol": symbol, "closed_at": f"2026-11-{day:02d}T15:00:00+00:00",
            "diagnosis": {"cause": cause, "family": family, "contributing": ["clustered_stops"]}}


def test_repeating_failures_flag_a_cause_that_keeps_coming_back():
    rows = [_detail("mpl", "missed_market_move", d, s) for d, s in [(2, "AAPL"), (3, "ADBE"), (5, "META")]]
    rows += [_detail("mpl", "signal_wrong", 4), _detail("mpl", "edge", 6), _detail("mpl", "noise", 6)]
    rows += [_detail("bb", "missed_market_move", 5, "XLV"), _detail("bb", "edge", 5)]
    found = ld.repeating_failures(rows)
    keys = [(item["strategy_type"], item["cause"]) for item in found]
    assert keys == [("all", "missed_market_move"), ("mpl", "missed_market_move")]
    mpl = found[1]
    assert mpl["count"] == 3 and mpl["losses_in_window"] == 5 and mpl["share_of_losses"] == 0.6
    assert mpl["symbols"] == ["AAPL", "ADBE", "META"] and mpl["proposal"] and mpl["auto_apply"] is False
    assert mpl["contributing"] == {"clustered_stops": 5}
    # Two of a cause, or a cause that is a small share of the losses, is not yet a pattern.
    assert ld.repeating_failures(rows[:2]) == []


def test_cause_breakdown():
    rows = [_detail("mpl", "missed_market_move", 2), _detail("mpl", "edge", 3), {"diagnosis": None}]
    summary = ld.cause_breakdown(rows)
    assert summary["diagnosed"] == 2 and summary["by_family"] == {"missed": 1, "win": 1}


def _bar(db, symbol, moment, close):
    db.add(IntradayBar(symbol=symbol, timeframe="1m", opened_at=moment, open=close, high=close, low=close,
                       close=close, volume=1000, exchange_timestamp=moment))


def test_round_trip_attribution_records_the_diagnosis(db):  # noqa: F811
    account, _trend, _entry, _fill = _book(db)  # AAPL bought 14:01, stopped 18:00 at -3.7%
    for symbol, start, end in [("SPY", 700, 679), ("XLK", 300, 297)]:
        _bar(db, symbol, at(14, 1), start)
        _bar(db, symbol, at(18), end)
    db.flush()
    row = trade_attribution.attribute_round_trips(db, account_id=account.id, earnings_lookup=None)[0]
    diagnosis = row.detail["diagnosis"]
    assert diagnosis["cause"] == "missed_market_move"
    assert diagnosis["benchmark_return"] == pytest.approx(-0.03)
    assert diagnosis["sector_symbol"] == "XLK" and diagnosis["sector_return"] == pytest.approx(-0.01)
    assert diagnosis["earnings_in_hold"] is None and diagnosis["exit_tested"] is False  # trend_a declares no exits
    assert set(diagnosis["contributing"]) == {"exit_untested", "market_down"}

    summary = trade_attribution.attribution_summary(trade_attribution.current_attributions(db))
    assert summary["diagnosis"]["by_cause"] == {"missed_market_move": 1}

    coverage = trade_attribution.attribution_coverage(db, account_id=account.id)
    assert coverage == {"closed_round_trips": 1, "attributed": 1, "missing_entry_order_ids": []}


def test_an_earnings_report_inside_the_hold_is_the_cause(db):  # noqa: F811
    account, *_ = _book(db)
    events = pd.DataFrame({"reported_at": [pd.Timestamp(at(16))], "surprise_pct": [-4.0]})
    row = trade_attribution.attribute_round_trips(db, account_id=account.id, earnings_lookup=lambda s: events)[0]
    assert row.detail["diagnosis"]["cause"] == "missed_earnings"


def test_technical_strategies_trade_their_backtested_exits():
    for slug in ["moving_average_crossover", "rsi_mean_reversion", "macd_momentum", "ensemble",
                 "model_predictive_long", "bollinger_mean_reversion", "channel_breakout", "trend_pullback"]:
        policy = get_strategy(slug).exit_policy()
        assert (policy.stop_loss_pct, policy.take_profit_pct, policy.max_holding_sessions) == (0.03, 0.06, 20), slug
        assert policy.sell_signal_exit is False
    # Short-term reversion keeps its own tested exits and never emitted SELLs anyway.
    assert get_strategy("rsi2_pullback").exit_policy().sell_signal_exit is True
    # A row override still applies and keeps the flag.
    custom = get_strategy("macd_momentum", {"take_profit_pct": 0.08}).exit_policy()
    assert custom.take_profit_pct == 0.08 and custom.sell_signal_exit is False


def test_intraday_attribution_job_is_scheduled_on_the_fast_learning_queue():
    from app.tasks.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["trade-attribution"]
    assert entry["task"] == "app.tasks.jobs.trade_attribution_job"
    assert celery_app.conf.task_routes["app.tasks.jobs.trade_attribution_job"] == {"queue": "learning_fast"}


def test_a_flag_on_one_loss_is_not_a_repeating_flag():
    # Three market-move losses make the cause repeat; a flag seen on only one
    # of them used to ride along and trigger its own experiment template.
    rows = [_detail("mpl", "missed_market_move", d) for d in (2, 3, 5)]
    for row in rows:
        row["diagnosis"]["contributing"] = []
    rows[0]["diagnosis"]["contributing"] = ["gave_back_gains"]
    found = {item["strategy_type"]: item for item in ld.repeating_failures(rows)}
    assert found["mpl"]["contributing"] == {}
    for row in rows:
        row["diagnosis"]["contributing"] = ["gave_back_gains"]
    found = {item["strategy_type"]: item for item in ld.repeating_failures(rows)}
    assert found["mpl"]["contributing"] == {"gave_back_gains": 3}


def test_the_market_move_bar_grows_with_the_sessions_held():
    assert ld.move_threshold(None) == ld.MOVE_RETURN and ld.move_threshold(1) == ld.MOVE_RETURN
    assert abs(ld.move_threshold(9) - 0.03) < 1e-12
    kwargs = dict(gross_return=-0.02, is_loss=True, benchmark_return=-0.015, earnings_in_hold=False)
    # SPY down 1.5% in one session is a market move; over nine sessions it is an ordinary fortnight.
    one = ld.diagnose(**kwargs, held_sessions=1)
    nine = ld.diagnose(**kwargs, held_sessions=9)
    assert one["cause"] == "missed_market_move" and "market_down" in one["contributing"]
    assert nine["cause"] == "signal_wrong" and "market_down" not in nine["contributing"]
    assert nine["move_threshold"] == 0.03 and nine["held_sessions"] == 9
    # A real slide over the same nine sessions still counts.
    slide = ld.diagnose(gross_return=-0.05, is_loss=True, benchmark_return=-0.04, earnings_in_hold=False,
                        held_sessions=9)
    assert slide["cause"] == "missed_market_move"


@pytest.mark.parametrize("reaction, cause", [
    (-0.025, "missed_earnings"),  # the report made most of the 3% loss
    (-0.015, "missed_earnings"),  # exactly half of it
    (-0.01, "missed_market_move"), (0.04, "missed_market_move"),  # the market did it, the report did not
    (None, "missed_earnings"),  # what the report did is not known
])
def test_a_report_is_blamed_only_when_its_session_made_the_loss(reaction, cause):
    result = _loss(benchmark_return=-0.03, earnings_in_hold=True, earnings_reaction=reaction)
    assert result["cause"] == cause
    assert result["earnings_in_hold"] is True and result["earnings_reaction"] == reaction


def _report(*moments):
    events = pd.DataFrame({"reported_at": [pd.Timestamp(moment, tz="America/New_York") for moment in moments],
                           "surprise_pct": [1.0] * len(moments)})
    return lambda symbol: events


def test_the_reaction_runs_from_the_last_close_before_the_report_to_the_next_close():
    start, end = datetime(2026, 10, 26, 15, tzinfo=UTC), datetime(2026, 10, 30, 15, tzinfo=UTC)  # Monday to Friday
    bars = [{"price_date": date(2026, 10, 26 + i), "close": close} for i, close in enumerate([100, 102, 96, 97, 50])]

    def reaction(*moments):
        return ld.earnings_reaction("AAPL", start, end, _report(*moments), bars, entry_price=99, exit_price=95)

    assert reaction("2026-10-27 16:05") == pytest.approx(96 / 102 - 1)  # after Tuesday's close
    assert reaction("2026-10-28 08:00") == pytest.approx(96 / 102 - 1)  # before Wednesday's open
    assert reaction("2026-10-29 16:05") == pytest.approx(95 / 97 - 1)  # sold on Friday, before its close (50)
    assert reaction("2026-10-26 12:00") == pytest.approx(100 / 99 - 1)  # entry day: no close before it
    assert reaction("2026-10-27 16:05", "2026-10-28 16:05") == pytest.approx(96 / 102 - 1)  # the worse of two
    assert reaction("2026-11-02 16:05") is None
    assert ld.earnings_reaction("AAPL", start, end, None, bars, entry_price=99, exit_price=95) is None
    assert ld.earnings_reaction("AAPL", start, end, _report("2026-10-27 16:05"), [], entry_price=99, exit_price=95) is None


def test_the_reaction_is_measured_from_the_stored_prices(db):  # noqa: F811
    account, *_ = _book(db)  # AAPL bought 10:01 New York, stopped 14:00 at -3.7%
    for symbol, start, end in [("SPY", 700, 679), ("XLK", 300, 297)]:
        _bar(db, symbol, at(14, 1), start)
        _bar(db, symbol, at(18), end)
    db.add(MarketPrice(symbol="AAPL", price_date=at(14).date(), open=100, high=101, low=96, close=97,
                       adjusted_close=97, volume=1, source="test"))
    db.flush()
    # A report at noon, and the price fell after it.
    found = trade_attribution.attribute_round_trips(
        db, account_id=account.id, earnings_lookup=_report("2026-10-29 12:00"))[0].detail["diagnosis"]
    assert found["cause"] == "missed_earnings" and found["earnings_reaction"] == pytest.approx(96.8 / 100.5 - 1, abs=1e-5)


def test_a_split_of_the_fund_is_not_a_fall_of_the_sector(db):  # noqa: F811
    account, *_ = _book(db)
    for symbol, start, end in [("SPY", 700, 701), ("XLK", 300, 150)]:  # XLK split 2-for-1
        _bar(db, symbol, at(14, 1), start)
        _bar(db, symbol, at(18), end)
    db.flush()
    diagnosis = trade_attribution.attribute_round_trips(db, account_id=account.id, earnings_lookup=None)[0].detail["diagnosis"]
    assert diagnosis["cause"] == "signal_wrong" and diagnosis["sector_return"] is None
    prices = ld.PriceLookup(db)
    assert prices.window_return("XLK", at(14, 1), at(18)) is None
    assert prices.window_return("SPY", at(14, 1), at(18)) == pytest.approx(1 / 700)


def test_the_text_does_not_claim_more_than_one_trade_can_show():
    assert "chance" in ld.LESSONS["signal_wrong"]


# ------------------------------------------------- a split is not a loss

@pytest.mark.parametrize("name, entry_day, exit_day, sold, ratio", [
    # Bought at 100.5. Daily rows are (low, high, close), as the vendor has them today.
    ("2:1 split while held", (50, 51, 50.5), (47, 51, 49), "48.5", 1.9901),
    ("3:2 split while held", (66.5, 67.5, 67), (64, 68, 65), "64.5", 1.5),
    ("a real loss of half", (99, 102, 101), (47, 51, 49), "48.5", None),
    ("a real fall on the day it was bought", (78, 102, 80), (47, 51, 49), "48.5", None),
    ("a split after it was sold", (50, 51, 50.5), (47, 51, 49), "97", None),
    ("the vendor has not restated yet", (99, 102, 101), None, "48.5", None),
])
def test_a_trade_that_a_split_distorted_is_kept_out_of_learning(db, name, entry_day, exit_day, sold, ratio):  # noqa: F811
    from app.models import MarketPrice

    account, _trend, _entry, fill = _book(db)
    fill.price, fill.filled_at = Decimal(sold), at(18) + timedelta(days=1)
    for day, row in ((at(14), entry_day), (fill.filled_at, exit_day)):
        if row:
            db.add(MarketPrice(symbol="AAPL", price_date=day.date(), open=row[2], low=row[0], high=row[1], close=row[2],
                               volume=1, source="yfinance", imported_at=datetime(2026, 12, 1)))
    # A source that stopped updating before the split says nothing about it.
    db.add(MarketPrice(symbol="AAPL", price_date=at(14).date(), open=101, low=99, high=102, close=101, volume=1,
                       source="yahoo_chart", imported_at=datetime(2026, 11, 1)))
    db.flush()
    (row,) = trade_attribution.attribute_round_trips(db, account_id=account.id, earnings_lookup=None)
    learned = trade_attribution.current_attributions(db)
    shown = trade_attribution.attribution_projection(db, now=fill.filled_at + timedelta(days=1))
    if ratio is None:
        assert "share_change" not in row.detail and learned == [row] and shown["set_aside_share_changes"] == []
        return
    assert row.detail["share_change"]["ratio"] == pytest.approx(ratio, abs=1e-3)
    assert learned == [] and trade_attribution.current_attributions(db, share_changes=True) == [row]
    assert shown["summary"]["trades"] == 0
    assert [item["net_return"] for item in shown["set_aside_share_changes"]] == [float(row.net_return)]  # still on show


@pytest.mark.parametrize("r, sessions, volatility, cause, moves", [
    (-0.03, 1, 0.02, "signal_wrong", -1.5),
    (-0.03, 9, 0.02, "normal_swing", -0.5),  # the same fall over nine sessions is half a usual move
    (-0.02, 1, 0.02, "signal_wrong", -1.0),  # exactly one usual move still counts
    (-0.03, 9, None, "signal_wrong", None),  # the usual move is not known
])
def test_a_fall_within_the_stocks_usual_movement_says_nothing_about_the_signal(r, sessions, volatility, cause, moves):
    result = _loss(r, benchmark_return=0.0, held_sessions=sessions, daily_volatility=volatility)
    assert result["cause"] == cause and result["own_move_in_usual_moves"] == moves
    assert result["family"] == ("noise" if cause == "normal_swing" else "strategy")


def test_the_own_fall_is_what_market_and_sector_leave_over():
    context = {"benchmark_return": 0.005, "sector_symbol": "XLK", "sector_return": -0.012, "held_sessions": 4}
    assert _loss(-0.04, daily_volatility=0.02, **context)["own_move_in_usual_moves"] == -0.7  # -2.8% of 4%


def test_a_usual_move_does_not_hide_a_cause_that_is_known():
    usual = {"held_sessions": 9, "daily_volatility": 0.02}
    assert _loss(benchmark_return=-0.035, **usual)["cause"] == "missed_market_move"
    assert _loss(benchmark_return=0.0, earnings_in_hold=True, **usual)["cause"] == "missed_earnings"
    assert _loss(benchmark_return=0.0, news_used=True, news_sentiment=0.5, **usual)["cause"] == "news_wrong"


def test_five_losses_on_one_day_are_one_event():
    one_day = [_detail("s", "missed_market_move", 2, symbol) for symbol in ("AAPL", "ADBE", "META", "KO", "XOM")]
    assert ld.repeating_failures(one_day) == []
    two_days = one_day + [_detail("s", "missed_market_move", 3)]
    assert ld.repeating_failures(two_days) == []
    found = ld.repeating_failures(two_days + [_detail("s", "missed_market_move", 4)])
    assert [(item["strategy_type"], item["count"], item["days"]) for item in found] == [("all", 7, 3), ("s", 7, 3)]


def test_a_flag_needs_three_days_as_well():
    rows = [_detail("s", "missed_market_move", day) for day in (2, 3, 4)]
    for row in rows[:2]:
        row["diagnosis"]["contributing"] = []
    rows += [_detail("s", "signal_wrong", 4, symbol) for symbol in ("AAPL", "ADBE")]
    found = [item for item in ld.repeating_failures(rows) if item["strategy_type"] == "s"]
    assert [item["cause"] for item in found] == ["missed_market_move"] and found[0]["contributing"] == {}


def test_normal_swings_never_become_a_lesson():
    assert ld.repeating_failures([_detail("s", "normal_swing", day) for day in range(2, 20)]) == []


def test_the_usual_move_comes_from_the_closes_before_the_entry(db):  # noqa: F811
    account, *_ = _book(db)  # AAPL -3.7% within one day
    day = at(14).date()
    for back in range(1, 61):  # swings of 5% a day
        close = 105 if back % 2 else 100
        db.add(MarketPrice(symbol="AAPL", price_date=day - timedelta(days=back), open=close, high=close, low=close,
                           close=close, adjusted_close=close, volume=1, source="test"))
    for symbol in ("SPY", "XLK"):
        _bar(db, symbol, at(14, 1), 100)
        _bar(db, symbol, at(18), 100)
    db.flush()
    diagnosis = trade_attribution.attribute_round_trips(db, account_id=account.id, earnings_lookup=None)[0].detail["diagnosis"]
    assert diagnosis["cause"] == "normal_swing" and -0.8 < diagnosis["own_move_in_usual_moves"] < -0.7
