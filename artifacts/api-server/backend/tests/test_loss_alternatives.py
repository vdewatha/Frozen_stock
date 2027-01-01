"""Loss alternatives: each losing trade next to the BUYs withheld the session it was opened."""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd

from app.core.security import required_role
from app.services import loss_alternatives as la
from app.services.audit import write_audit_log
from tests.test_experiment_engine import _attribution
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)

UTC = timezone.utc
NOW = datetime(2026, 11, 6, 22, 30, tzinfo=UTC)
OPENED = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)  # Monday 10:00 ET
CLOSED = datetime(2026, 11, 4, 20, 0, tzinfo=UTC)
WINDOW = {"sessions": 60, "first_session": "2026-08-14", "last_session": "2026-11-06"}


def _alt(symbol, net, *, session="2026-11-02", gate="entry_cap", status="scored", strategy="channel_breakout"):
    trade = {"symbol": symbol, "strategy": strategy, "session": session, "gate": gate, "status": status}
    if status == "scored":
        trade |= {"net_return": net, "win": net > 0, "entry_date": "2026-11-03", "exit_date": "2026-11-05",
                  "barrier": "take_profit" if net > 0 else "stop_loss"}
    return trade


def _report(trades, **extra):
    return {"as_of": "2026-11-06", "window": WINDOW, "trades": trades, "trades_truncated": 0, **extra}


def _loss(db, symbol="AAPL", net=-0.03, opened=OPENED, closed=CLOSED):
    return _attribution(db, strategy_type="rsi", cause="signal_wrong", net_return=net, closed_at=closed,
                        opened_at=opened, symbol=symbol)


def test_a_loss_is_matched_to_the_buys_withheld_on_its_entry_session(db):  # noqa: F811
    row = _loss(db)
    report = _report([_alt("MSFT", 0.05), _alt("NVDA", -0.03), _alt("XOM", 0.01),
                      _alt("COST", None, status="open"),
                      _alt("AAPL", 0.09),                       # the losing trade's own symbol: not an alternative
                      _alt("JPM", 0.08, session="2026-11-03")])  # another day: not an alternative
    out = la.build_loss_alternatives([row], report, now=NOW)
    loss = out["losses"][0]
    assert loss["entry_session"] == "2026-11-02" and loss["loss_net_bps"] == -300.0 and loss["cause"] == "signal_wrong"
    assert (loss["alternatives"], loss["scored"], loss["open"], loss["profitable"]) == (4, 3, 1, 2)
    assert loss["mean_net_bps"] == 100.0 and loss["mean_vs_loss_bps"] == 400.0
    assert loss["average_alternative_profitable"] is True
    assert loss["best"]["symbol"] == "MSFT" and loss["best"]["hindsight"] is True
    assert [item["symbol"] for item in loss["winners"]] == ["MSFT", "XOM"]
    totals = out["totals"]
    assert totals["losses"] == 1 and totals["losses_with_a_profitable_alternative"] == 1
    assert totals["alternatives"]["scored"] == 3 and totals["mean_loss_bps"] == -300.0
    assert out["paper_only"] and out["mutates_strategy_state"] is False


def test_an_unfinished_alternative_counts_at_its_latest_price(db):  # noqa: F811
    row = _loss(db)
    ahead = _alt("COST", None, status="open") | {"marked_return": 0.04, "entry_date": "2026-11-02"}
    out = la.build_loss_alternatives([row], _report([_alt("MSFT", -0.03), ahead]), now=NOW)
    loss = out["losses"][0]
    assert (loss["scored"], loss["open"], loss["valued"], loss["profitable"]) == (1, 1, 2, 1)
    assert loss["mean_net_bps"] == 50.0 and loss["best"]["symbol"] == "COST"
    assert loss["best"]["net_return"] == 0.04 and loss["best"]["status"] == "open"
    assert out["totals"]["alternatives"]["mean_net_bps"] == 50.0 and "2 alternatives averaged +0.50%" in out["verdict"]


def test_one_winner_among_losers_is_reported_as_hindsight_not_as_a_lesson(db):  # noqa: F811
    row = _loss(db)
    report = _report([_alt("MSFT", 0.06)] + [_alt(f"S{i}", -0.03) for i in range(35)])
    out = la.build_loss_alternatives([row], report, now=NOW)
    loss = out["losses"][0]
    assert loss["profitable"] == 1 and loss["best"]["symbol"] == "MSFT"
    assert loss["average_alternative_profitable"] is False and loss["mean_net_bps"] < 0
    assert out["lessons"] == []
    assert "Too early to judge: no day can be compared yet" in out["verdict"]


def test_a_reason_becomes_a_lesson_only_when_its_trades_beat_their_comparison_over_many_days(db):  # noqa: F811
    days = [day.date() for day in pd.bdate_range("2026-08-17", periods=40)]
    rows = [_loss(db, opened=datetime(day.year, day.month, day.day, 15, tzinfo=UTC)) for day in days]

    def alternatives(gate, own, peers, count=40):
        return [_alt("MSFT", own + 0.001 * (-1) ** i, session=day.isoformat(), gate=gate)
                | {"settled_return": own + 0.001 * (-1) ** i, "same_day_return": peers} for i, day in enumerate(days[:count])]

    few = la.build_loss_alternatives(rows, _report(alternatives("entry_cap", 0.02, 0.0, count=10)), now=NOW)
    assert few["lessons"] == [] and few["by_gate"][0]["verdict"] == "too early"
    assert "Too early to judge: 10 days compared with other stocks the same day" in few["verdict"]
    out = la.build_loss_alternatives(rows, _report(
        alternatives("entry_cap", 0.02, 0.0) + alternatives("sector_cap", 0.02, 0.03)      # both made money ...
        + alternatives("vix_gate", 0.02, 0.02)), now=NOW)
    assert {item["gate"]: item["verdict"] for item in out["by_gate"]} == {
        "entry_cap": "costly", "sector_cap": "earning its keep", "vix_gate": "costly"}     # ... one of them more than cash only
    assert out["lessons"][0]["auto_apply"] is False and out["lessons"][0]["days_compared"] == 40
    lessons = {item["gate"]: item["lesson"] for item in out["lessons"]}
    assert lessons["entry_cap"] == ("On 40 days a trade was opened that lost, the BUYs withheld for 'entry_cap' did 2.00% a day "
                                    "better than other stocks the same day: test this gate.")
    assert "better than holding cash" in lessons["vix_gate"]


def test_two_losses_the_same_day_count_each_alternative_once(db):  # noqa: F811
    first, second = _loss(db, "AAPL"), _loss(db, "MSFT")
    report = _report([_alt("MSFT", 0.05), _alt("NVDA", 0.01)])
    out = la.build_loss_alternatives([first, second], report, now=NOW)
    by_symbol = {loss["symbol"]: loss for loss in out["losses"]}
    assert by_symbol["AAPL"]["alternatives"] == 2 and by_symbol["MSFT"]["alternatives"] == 1
    assert out["totals"]["alternatives"]["blocked"] == 2


def test_wins_and_losses_opened_before_the_window_are_left_out(db):  # noqa: F811
    win = _loss(db, "AAPL", net=0.04)
    old = _loss(db, "MSFT", opened=datetime(2026, 7, 1, 15, 0, tzinfo=UTC), closed=datetime(2026, 11, 3, 20, 0, tzinfo=UTC))
    out = la.build_loss_alternatives([win, old], _report([_alt("NVDA", 0.01)]), now=NOW)
    assert out["losses"] == [] and out["verdict"] == "No losing trades in the window."


def test_view_waits_for_the_first_gate_cost_report_then_reads_it(db):  # noqa: F811
    _loss(db)
    waiting = la.loss_alternatives_view(db, now=NOW)
    assert waiting["status"] == "waiting" and waiting["losses"] == []
    write_audit_log(db, event_type="stock_paper", action="gate_cost", status="recorded", message="test",
                    payload={"report": _report([_alt("MSFT", 0.05)])})
    db.flush()
    view = la.loss_alternatives_view(db, now=NOW)
    assert view["status"] == "ok" and view["gate_costs_as_of"] == "2026-11-06"
    assert view["losses"][0]["best"]["symbol"] == "MSFT"
    board = la.scoreboard_loss_alternatives(db, now=NOW)
    assert board["status"] == "ok" and len(board["recent"]) == 1 and "losses" not in board


def test_endpoint_is_read_only_for_viewers():
    assert required_role("GET", "/stock-paper/loss-alternatives") == "viewer"


def test_a_signal_two_gates_stopped_is_one_alternative(db):  # noqa: F811
    row = _loss(db)
    report = _report([_alt("MSFT", 0.05), _alt("MSFT", 0.05, gate="market_gate"), _alt("MSFT", 0.04, strategy="rsi"),
                      _alt("NVDA", -0.03)])
    out = la.build_loss_alternatives([row], report, now=NOW)
    loss = out["losses"][0]
    assert (loss["alternatives"], loss["stocks"], loss["valued"], loss["profitable"]) == (3, 2, 3, 2)
    assert loss["mean_net_bps"] == 200.0 and loss["best"]["gates"] == ["entry_cap", "market_gate"]
    assert out["totals"]["alternatives"]["valued"] == 3
    assert {item["gate"]: item["valued"] for item in out["by_gate"]} == {"entry_cap": 3, "market_gate": 1}


def test_the_report_says_how_often_blind_picks_include_a_winner(db):  # noqa: F811
    out = la.build_loss_alternatives([_loss(db)], _report([_alt("MSFT", 0.05), _alt("NVDA", None, status="unscorable")]), now=NOW)
    assert "65% of the time with 3" in out["method"] and "80% with 5" in out["method"]
    assert "mostly luck" in out["verdict"] and out["losses"][0]["no_price"] == 1
