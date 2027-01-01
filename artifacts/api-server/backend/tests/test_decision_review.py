"""Decision review: taken trades against withheld ones, exit timing and each gate's blocked trades."""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from app.core.security import required_role
from app.services import decision_review as review
from app.services.audit import write_audit_log
from app.services.gate_cost import aggregate
from tests.test_experiment_engine import _attribution
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)

UTC = timezone.utc
NOW = datetime(2026, 11, 6, 22, 30, tzinfo=UTC)
START = datetime(2026, 3, 2, 15, 0, tzinfo=UTC)  # a Monday, 10:00 ET
WINDOW = {"sessions": 200, "first_session": "2026-03-02", "last_session": "2026-11-06"}


def _day(index):
    """The index-th weekday after START, 10:00 ET."""
    day = START
    for _ in range(index):
        day += timedelta(days=3 if day.weekday() == 4 else 1)
    return day


def _alt(symbol, net, session, *, gate="entry_cap", status="scored"):
    trade = {"symbol": symbol, "strategy": "rsi", "session": session, "gate": gate, "status": status}
    return trade | ({"net_return": net, "win": net > 0} if status == "scored" else {})


def _report(trades, taken=()):
    """The gate-cost report; a trade that names the day's other stocks counts toward its gate's daily figures."""
    judged = [trade | {"settled_return": trade["net_return"]} for trade in trades if "same_day_return" in trade]
    return {**aggregate(judged), "as_of": "2026-11-06", "window": WINDOW, "trades": trades, "taken": list(taken), "trades_truncated": 0}


def _trade(db, index, net, *, symbol="AAPL", post=None, path=None):
    opened = _day(index)
    row = _attribution(db, strategy_type="rsi", cause="signal_wrong", net_return=net, opened_at=opened,
                       closed_at=opened + timedelta(days=1, hours=5), symbol=symbol)
    row.detail = dict(row.detail, post_exit=post, excursion=path)
    return row


def test_taken_trades_are_set_against_the_same_sessions_withheld_buys(db):  # noqa: F811
    rows = [_trade(db, 0, 0.90), _trade(db, 0, 0.90, symbol="MSFT"), _trade(db, 1, 0.90), _trade(db, 2, 0.90)]  # real fills: not compared
    first, second, third = (_day(index).date().isoformat() for index in range(3))
    taken = [_alt("AAPL", 0.02, first), _alt("MSFT", None, first, status="open") | {"marked_return": 0.0},
             _alt("AAPL", -0.03, second), _alt("AAPL", 0.01, third)]
    out = review.build_decision_review(rows, _report([
        _alt("NVDA", 0.05, first), _alt("NVDA", 0.05, first, gate="vix"),      # stopped by two gates: one signal
        _alt("XOM", None, first, status="open") | {"marked_return": -0.03},  # unfinished: its latest value
        _alt("AAPL", 0.50, first),                    # a symbol we did buy that day: not an alternative
        _alt("COST", None, first, status="open"),     # no price for it yet: not counted
        _alt("JPM", 0.01, second),
    ], taken), now=NOW)
    selection = out["selection"]
    assert out["status"] == "ok" and out["trades"] == 4
    assert selection["sessions_with_a_taken_trade"] == 3 and selection["sessions_compared"] == 2
    day_one = selection["recent"][1]
    assert (day_one["taken"], day_one["withheld"]) == (2, 2)
    assert day_one["taken_net_bps"] == 100.0 and day_one["withheld_mean_bps"] == 100.0 and day_one["difference_bps"] == 0.0
    assert selection["recent"][0]["difference_bps"] == -400.0
    assert selection["sessions_withheld_did_better"] == 1 and selection["sessions_taken_did_better"] == 0
    # The single best withheld trade beat ours on both days: hindsight, counted apart.
    assert selection["sessions_best_withheld_beat_taken"] == 2
    assert selection["test"]["verdict"] == "collecting" and selection["answer"].startswith("too few sessions")
    assert out["paper_only"] and out["mutates_strategy_state"] is False


def test_many_trades_on_one_day_count_as_one_session_not_as_many(db):  # noqa: F811
    """Forty withheld winners on a single day are one day's market move, not forty confirmations."""
    rows = [_trade(db, 0, -0.03)]
    session = _day(0).date().isoformat()
    out = review.build_decision_review(rows, _report([_alt(f"S{i}", 0.04, session) | {"same_day_return": 0.0} for i in range(40)],
                                                     [_alt("AAPL", -0.03, session)]), now=NOW)
    assert out["selection"]["test"]["sessions"] == 1 and out["selection"]["test"]["verdict"] == "collecting"
    gate = out["filters"][0]
    assert (gate["replays"], gate["blocked_winners"], gate["test"]["sessions"]) == (40, 40, 1)
    assert gate["test"]["verdict"] == "collecting"


def test_a_consistent_gap_over_many_sessions_is_called_and_noise_is_not(db):  # noqa: F811
    rng = random.Random(4)
    rows, trades, noise_rows, noise_trades = [], [], [], []
    for index in range(120):
        session = _day(index).date().isoformat()
        rows.append(_alt("AAPL", rng.gauss(-0.01, 0.02), session))
        trades.append(_alt("MSFT", rng.gauss(0.01, 0.02), session, gate="market_trend") | {"same_day_return": 0.0})
        noise_rows.append(_alt("QQQ", rng.gauss(0, 0.02), session))
        noise_trades.append(_alt("MSFT", rng.gauss(0, 0.02), session, gate="vix") | {"same_day_return": 0.0})
    worse = review.build_decision_review([], _report(trades, rows), now=NOW)
    assert worse["selection"]["test"]["verdict"] == "loses_value"
    assert worse["selection"]["answer"] == "the trades passed over did better than the ones taken, beyond chance"
    assert worse["filters"][0]["answer"] == "it blocked trades that did better than other stocks the same day, beyond chance"
    noise = review.build_decision_review([], _report(noise_trades, noise_rows), now=NOW)
    assert noise["selection"]["test"]["verdict"] == "undecided"
    assert noise["filters"][0]["test"]["verdict"] == "undecided"


def test_a_filter_that_blocks_at_random_is_not_praised_for_the_costs_every_trade_pays():
    rng = random.Random(7)
    days = [_day(index).date().isoformat() for index in range(150)]
    # Every stock loses 0.4% a trade after costs, blocked or not.
    blocked = [_alt("MSFT", rng.gauss(-0.004, 0.01), day) | {"same_day_return": -0.004} for day in days]
    gate = review.build_decision_review([], _report(blocked), now=NOW)["filters"][0]
    assert gate["mean_net_bps"] < -20 and gate["test"]["verdict"] == "undecided"
    assert gate["compared_with"] == "other stocks the same day" and abs(gate["test"]["mean_bps"]) < 25
    # A gate that closes the whole day is set against holding cash: there, avoiding a loss is the point.
    whole_day = review.build_decision_review([], _report([trade | {"gate": "market_gate"} for trade in blocked]), now=NOW)["filters"][0]
    assert whole_day["answer"] == "it blocked trades that did worse than holding cash, beyond chance"


def test_the_days_before_the_window_count_as_they_do_in_the_gate_cost_report():
    session = _day(100).date().isoformat()
    report = _report([_alt("MSFT", -0.03, session) | {"same_day_return": 0.0}])
    earlier = [[_day(index).date().isoformat(), 1, -0.03] for index in range(40)]
    report["evidence_days"][0]["days"][:0] = earlier
    gate = review.build_decision_review([], report, now=NOW)["filters"][0]
    assert (gate["replays"], gate["test"]["sessions"], gate["test"]["verdict"]) == (1, 41, "loses_value")


def test_exit_timing_reads_the_price_after_each_exit_and_the_path_while_held(db):  # noqa: F811
    reached = {"return": 0.02, "horizon_reached": True, "sessions": 3}
    rows = [
        _trade(db, 0, -0.03, post=reached, path={"mfe": 0.015, "mae": -0.03}),              # had been ahead, lost
        _trade(db, 1, 0.04, post=dict(reached, **{"return": -0.01}), path={"mfe": 0.05, "mae": -0.02}),
        _trade(db, 2, 0.01, post={"return": 0.09, "horizon_reached": False, "sessions": 3}),  # horizon not reached
        _trade(db, 3, 0.01, post={"return": 0.0, "horizon_reached": True, "sessions": 0}),    # closed at its horizon
    ]
    timing = review.build_decision_review(rows, None, now=NOW)["timing"]
    assert timing["exits_followed_to_horizon"] == 2 and timing["mean_move_after_exit_bps"] == 50.0
    assert timing["by_exit_cause"] == [{"exit_cause": "catastrophe_stop", "exits": 2,
                                        "mean_move_after_exit_bps": 50.0, "price_rose_after": 1}]
    assert (timing["paths_measured"], timing["losses_that_had_been_1pct_ahead"],
            timing["wins_that_had_been_1pct_behind"]) == (2, 1, 1)
    assert timing["test"]["sessions"] == 2 and timing["test"]["verdict"] == "collecting"


def test_the_counts_and_averages_beside_each_verdict(db):  # noqa: F811
    first, second = (_day(index).date().isoformat() for index in range(2))
    out = review.build_decision_review([], _report(
        [_alt("NVDA", 0.01, first), _alt("XOM", 0.0, first), _alt("JPM", -0.02, second), _alt("COST", 0.03, second)],
        [_alt("AAPL", 0.03, first), _alt("AAPL", 0.02, second)]), now=NOW)
    selection, gate = out["selection"], out["filters"][0]
    assert (selection["taken_mean_bps"], selection["withheld_mean_bps"]) == (250.0, 50.0)
    assert (selection["sessions_taken_did_better"], selection["sessions_withheld_did_better"]) == (2, 0)
    assert selection["sessions_best_withheld_beat_taken"] == 1
    assert (gate["replays"], gate["blocked_winners"], gate["blocked_losers"], gate["mean_net_bps"]) == (4, 2, 2, 50.0)
    assert out["replays_truncated"] == 0


def test_a_range_is_in_the_same_units_as_its_average():
    values = [0.01, 0.02] * 20
    test = review._test(values)
    assert test["mean_bps"] == 150.0 and 0 < test["low_bps"] < 150.0 < test["high_bps"] < 300.0
    assert review._say(test, "above", "below") == "above"


def test_a_path_exactly_one_percent_away_counts(db):  # noqa: F811
    after = {"horizon_reached": True, "sessions": 5}
    rows = [_trade(db, 0, -0.03, path={"mfe": 0.01, "mae": -0.05}, post=after | {"return": 0.02}),
            _trade(db, 1, 0.03, path={"mfe": 0.05, "mae": -0.01}, post=after | {"return": 0.0}),
            _trade(db, 2, 0.03, path={"mfe": 0.05, "mae": -0.009}, post=after | {"return": -0.01}),
            _trade(db, 3, -0.03, path={"mfe": 0.05, "mae": None})]  # half a path is not a measured one
    timing = review.build_decision_review(rows, None, now=NOW)["timing"]
    assert (timing["paths_measured"], timing["losses_that_had_been_1pct_ahead"],
            timing["wins_that_had_been_1pct_behind"]) == (3, 1, 1)
    assert timing["by_exit_cause"][0]["price_rose_after"] == 1


def test_view_waits_for_the_first_replay_report_then_reads_it(db):  # noqa: F811
    _trade(db, 0, -0.03)
    waiting = review.decision_review_view(db, now=_day(5))
    assert waiting["status"] == "waiting" and waiting["selection"] is None and waiting["filters"] == []
    write_audit_log(db, event_type="stock_paper", action="gate_cost", status="recorded", message="test",
                    payload={"report": _report([_alt("MSFT", 0.05, _day(0).date().isoformat())],
                                               [_alt("AAPL", -0.03, _day(0).date().isoformat())])})
    db.flush()
    view = review.decision_review_view(db, now=_day(5))
    assert view["status"] == "ok" and view["selection"]["sessions_compared"] == 1
    assert view["filters"][0]["gate"] == "entry_cap" and view["signals"] == []


def test_endpoint_is_read_only_for_viewers():
    assert required_role("GET", "/stock-paper/decision-review") == "viewer"
