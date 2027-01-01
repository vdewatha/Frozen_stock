"""Gate cost: the trades each entry gate stopped, scored under the strategy's tested exits."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from app.core.config import settings
from app.core.security import required_role
from app.models import AuditLog, IntradayBar
from app.services import experiment_engine as engine
from app.services import gate_cost as gc
from app.services.audit import write_audit_log
from app.services.strategies.base import ExitPolicy
from app.services.strategy_execution_policy import exit_policy_for
from app.tasks.celery_app import celery_app
from tests.test_experiment_engine import _fake_replay, small_universe  # noqa: F401  (fixture)
from tests.test_loss_feedback_loop import _strategy, db  # noqa: F401  (fixture)

UTC = timezone.utc
NOW = datetime(2026, 11, 6, 22, 30, tzinfo=UTC)  # Friday after the close
BRACKET = ExitPolicy(stop_loss_pct=0.03, take_profit_pct=0.06, max_holding_sessions=20)
REVERSION = ExitPolicy(stop_loss_pct=0.10, take_profit_pct=0.0, max_holding_sessions=10, indicator_exit=True)


def _frame(closes, start="2026-08-03"):
    closes = np.asarray(closes, dtype=float)
    dates = pd.bdate_range(start, periods=len(closes)).strftime("%Y-%m-%d")
    return pd.DataFrame({"date": dates, "open": closes, "high": closes * 1.005, "low": closes * 0.995,
                         "close": closes, "volume": np.full(len(closes), 2_000_000.0)})


def _trade(session, **extra):
    return {"symbol": "AAPL", "strategy": "channel_breakout", "session": session, "gate": "market_gate", **extra}


# ------------------------------------------------------------------ scoring

def test_blocked_trade_is_scored_from_its_own_sessions_open_under_the_tested_exits():
    rising = _frame(100 + np.arange(40) * 0.5)
    scored = gc.score_trade(_trade(rising["date"][5]), rising, BRACKET)
    assert scored["status"] == "scored"
    assert scored["entry_date"] == rising["date"][5] and scored["decision_date"] == rising["date"][4]
    assert scored["barrier"] == "take_profit" and scored["win"]
    assert 0.055 < scored["net_return"] < scored["gross_return"] <= 0.061  # costs on both sides
    assert scored["exit_plan"] == {"stop_loss_pct": 0.03, "take_profit_pct": 0.06, "max_holding_sessions": 20,
                                   "indicator_exit": False}
    falling = _frame(100 - np.arange(40) * 0.5)
    lost = gc.score_trade(_trade(falling["date"][5]), falling, BRACKET)
    assert lost["status"] == "scored" and lost["barrier"] == "stop_loss" and not lost["win"]
    assert lost["net_return"] < -0.03
    flat = _frame(np.full(40, 100.0))
    timed = gc.score_trade(_trade(flat["date"][5]), flat, BRACKET)
    assert timed["barrier"] == "vertical" and timed["holding_sessions"] == 20 and timed["net_return"] < 0


def test_an_open_trade_is_worth_what_selling_at_the_latest_close_would_bring():
    from app.services.triple_barrier import BarrierConfig

    frame = _frame(100 + np.arange(12) * 0.2)
    trade = gc.score_trade(_trade(frame["date"][6]), frame, BRACKET)
    assert trade["status"] == "open" and "net_return" not in trade
    gross = frame["close"].iloc[-1] / frame["open"].iloc[6] - 1
    assert trade["marked_date"] == frame["date"].iloc[-1] and gc.trade_value(trade) == trade["marked_return"]
    assert gross - 0.004 < trade["marked_return"] < gross - 2 * BarrierConfig().slippage_bps / 10_000  # costs on both sides
    # The same number a finished trade gets when it is sold at that price: one more bar opening there, horizon reached.
    longer = pd.concat([frame, frame.iloc[[-1]].assign(date="2026-12-31", open=frame["close"].iloc[-1])], ignore_index=True)
    held = ExitPolicy(stop_loss_pct=0.03, take_profit_pct=0.06, max_holding_sessions=6)
    sold = gc.score_trade(_trade(frame["date"][6]), longer, held)
    assert sold["barrier"] == "vertical" and trade["marked_return"] == pytest.approx(sold["net_return"], abs=1e-6)
    # Entered today: its first session is all there is, and it still has a value. Not entered yet: it has none.
    today = gc.score_trade(_trade(frame["date"].iloc[-1]), frame, BRACKET)
    assert today["status"] == "open" and today["marked_return"] < 0
    ahead = gc.score_trade(_trade("2026-08-19"), frame, BRACKET)
    assert ahead["status"] == "open" and gc.trade_value(ahead) is None
    assert gc.trade_value({"status": "unscorable"}) is None and gc.trade_value({"status": "open"}) is None  # an older report


def test_unfinished_winners_no_longer_disappear_from_the_average():
    """Prices with no drift: a 3% stop is reached before a 6% target, so the finished trades alone look like losers."""
    rng = np.random.default_rng(11)
    trades = []
    for _ in range(1500):
        steps = np.concatenate([[0.0], rng.normal(0, 0.012, 12)])
        frame = _frame(100 * np.exp(np.cumsum(steps)))
        trades.append(gc.score_trade(_trade(frame["date"][2]), frame, BRACKET))
    summary = gc.summarise(trades)
    assert summary["open"] > 300 and summary["valued"] == 1500 == summary["scored"] + summary["open"]
    cost = 15
    assert summary["finished_mean_net_bps"] < -60          # what the report used to show
    assert abs(summary["mean_net_bps"] + cost) < 25        # nothing but costs, which is the truth here


def test_the_totals_count_open_trades_and_decide_nothing():
    finished = [{"status": "scored", "net_return": -0.03} for _ in range(30)]
    still_open = [{"status": "open", "marked_return": 0.04} for _ in range(30)]
    both = gc.summarise([*finished, *still_open])
    assert both["mean_net_bps"] == 50.0 and both["finished_mean_net_bps"] == -300.0 and both["verdict"] == gc.TOO_EARLY
    assert (both["scored"], both["open"], both["valued"], both["win_rate"]) == (30, 30, 60, 0.5)


def test_sent_buys_are_replayed_like_the_blocked_ones(db):  # noqa: F811
    frame = _frame(100 + np.arange(70) * 0.5, start="2026-08-03")
    at = datetime.fromisoformat(f"{frame['date'][40]}T15:00:00+00:00")
    row = {"strategy": "channel_breakout", "mode": "explore"}
    _strategy(db, "channel_breakout")
    for minutes in (0, 5):  # the same picture recorded twice is one trade
        _outcome_row(db, at + timedelta(minutes=minutes), [
            {**row, "symbol": "aapl", "status": "submitted"}, {**row, "symbol": "NVDA", "status": "failed"},
            {**row, "symbol": "MSFT", "status": "blocked", "reason": "entry protection market_gate: SPY is below"}])
    loads = []

    def loader(symbol):
        loads.append(symbol)
        return frame

    report = gc.build_gate_costs(db, now=NOW, loader=loader, policies={"channel_breakout": BRACKET}, opens=lambda *_: None,
                                 listed=["AAPL", "MSFT"])
    assert [(t["symbol"], t["session"]) for t in report["taken"]] == [("AAPL", frame["date"][40])]
    assert [t["symbol"] for t in report["trades"]] == ["MSFT"]
    assert report["taken"][0]["net_return"] == report["trades"][0]["net_return"]  # same prices, same replay
    assert sorted(loads) == ["AAPL", "MSFT"]


def test_reversion_strategies_use_their_own_exit_plan_and_indicator_exit():
    from app.services import meta_label_primary as primary

    frame = _frame(100 + np.sin(np.arange(60) / 2.0) * 3)
    signals = primary.replay_exit_signals(frame, "rsi2_pullback")
    scored = gc.score_trade(_trade(frame["date"][20], strategy="rsi2_pullback"), frame, REVERSION, exit_signals=signals)
    assert scored["status"] == "scored"
    assert scored["exit_plan"] == {"stop_loss_pct": 0.10, "take_profit_pct": 0.0, "max_holding_sessions": 10,
                                   "indicator_exit": True}
    assert scored["barrier"] in {"indicator", "vertical", "stop_loss"} and scored["holding_sessions"] <= 10
    # The barriers come from the strategy rows' own exit policies.
    assert gc.barrier_for(exit_policy_for(_Row("channel_breakout"))).max_holding_days == 20
    reversion = gc.barrier_for(exit_policy_for(_Row("rsi2_pullback")))
    assert (reversion.stop_loss_pct, reversion.take_profit_pct, reversion.max_holding_days) == (0.10, 0.0, 10)
    # A policy leg of None falls back to the risk-rule bracket; no plan at all is unscorable.
    default = gc.barrier_for(ExitPolicy())
    assert (default.stop_loss_pct, default.take_profit_pct, default.max_holding_days) == (0.03, 0.03, 20)
    assert gc.score_trade(_trade(frame["date"][20]), frame, None)["status"] == "unscorable"


class _Row:
    def __init__(self, strategy_type, parameters=None):
        self.strategy_type, self.parameters = strategy_type, parameters or {}


def test_intraday_opening_print_replaces_the_daily_open_when_known():
    frame = _frame(100 + np.arange(40) * 0.5)
    daily = gc.score_trade(_trade(frame["date"][5]), frame, BRACKET)
    intraday = gc.score_trade(_trade(frame["date"][5]), frame, BRACKET, entry_open=101.0)
    assert daily["entry_source"] == "daily_open" and intraday["entry_source"] == "intraday_open"
    assert intraday["entry_price"] < daily["entry_price"] and intraday["net_return"] > daily["net_return"]


def test_open_trades_are_split_from_scored_ones():
    frame = _frame(np.full(40, 100.0))
    still_open = gc.score_trade(_trade(frame["date"][30]), frame, BRACKET)
    assert still_open["status"] == "open" and still_open["sessions_elapsed"] == 9
    assert still_open["entry_date"] == frame["date"][30]
    last = gc.score_trade(_trade(frame["date"][39]), frame, BRACKET)
    assert last["status"] == "open" and last["entry_date"] == frame["date"][39] and last["sessions_elapsed"] == 0
    missing_bar = gc.score_trade(_trade("2026-11-30"), frame, BRACKET)
    assert missing_bar["status"] == "open" and "not stored" in missing_bar["why"]
    assert gc.score_trade(_trade("2026-01-05"), frame, BRACKET)["status"] == "unscorable"
    assert gc.score_trade(_trade(frame["date"][5]), None, BRACKET)["status"] == "unscorable"
    trades = [gc.score_trade(_trade(frame["date"][d]), frame, BRACKET) for d in (5, 10, 30, 39)]
    totals = gc.summarise(trades)
    assert (totals["blocked"], totals["scored"], totals["open"], totals["unscorable"]) == (4, 2, 2, 0)


# ------------------------------------------------------------------- dedup

def _outcome_row(db, at, outcomes):
    row = write_audit_log(db, event_type="stock_paper", action=gc.BUY_OUTCOME_ACTION, status="recorded",
                          message="BUY signal outcomes changed",
                          payload={"observed_at": at.isoformat(), "outcomes": outcomes, "paper_only": True})
    row.created_at = at.astimezone(UTC).replace(tzinfo=None)
    db.flush()
    return row


def test_gate_names_come_from_the_recorded_reason():
    assert gc.gate_for_reason("entry protection market_gate: SPY 650.0 is at or below its 20-day average; x") == "market_gate"
    assert gc.gate_for_reason("entry protection stop_cooldown: AAPL stopped out; no re-entry for 10 sessions") == "stop_cooldown"
    assert gc.gate_for_reason("VIX gate below: VIX 27.0 >= 25 blocks entry. Breakout above the channel") == "vix_gate"
    assert gc.gate_for_reason("Regime gate range: trend_up market (ADX 31.2) blocks entry. RSI oversold") == "regime_gate"
    assert gc.gate_for_reason("earnings on 2026-11-12 fall within the 10-session hold window") == "earnings_blackout"
    assert gc.gate_for_reason("CPI on 2026-11-10 at 08:30 ET; an overnight position would be held through it") == "announcement_blackout"
    assert gc.gate_for_reason("Fed decision at 14:00 ET today; no new BUYs until 15:00 ET") == "announcement_blackout"
    assert gc.gate_for_reason("one position per symbol: rsi2_pullback already holds or is buying AAPL") == "one_position_per_symbol"
    assert gc.gate_for_reason("sector group tech already has 3 open or pending positions (cap 3)") == "sector_cap"
    assert gc.gate_for_reason("something new", "blocked") == "other"
    assert gc.gate_for_reason("filled", "submitted") is None
    assert gc.gate_for_reason("ValueError: boom", "failed") is None
    assert gc.gate_for_reason(None) is None


def test_blocked_buys_dedup_to_one_per_symbol_strategy_session_and_gate(db):  # noqa: F811
    monday = datetime(2026, 11, 2, 15, 0, tzinfo=UTC)
    gate = {"symbol": "AAPL", "strategy": "channel_breakout", "status": "skipped",
            "reason": "entry protection market_gate: SPY is at or below its 20-day average"}
    _outcome_row(db, monday, [gate, {"symbol": "SPY", "strategy": "ibs_mean_reversion", "status": "submitted",
                                     "reason": None}])
    _outcome_row(db, monday + timedelta(minutes=30), [gate, {"symbol": "MSFT", "strategy": "channel_breakout",
                                                             "status": "failed", "reason": "RuntimeError: x"}])
    # Same symbol and strategy, a different gate the same session: a second trade.
    _outcome_row(db, monday + timedelta(hours=1), [gate | {"reason": "earnings on 2026-11-05 fall within the 10-session hold window"}])
    # A session later: counted again.
    _outcome_row(db, monday + timedelta(days=1), [gate])
    # An audit row created after the session (no observed_at) dates from its created_at.
    row = write_audit_log(db, event_type="stock_paper", action=gc.BUY_OUTCOME_ACTION, status="recorded",
                          message="x", payload={"outcomes": [gate | {"symbol": "nvda"}]})
    row.created_at = datetime(2026, 11, 4, 16, 0)
    db.flush()
    trades = gc.blocked_trades(gc._outcome_rows(db, monday - timedelta(days=1), NOW))
    assert [(t["symbol"], t["session"], t["gate"]) for t in trades] == [
        ("AAPL", "2026-11-02", "market_gate"), ("AAPL", "2026-11-02", "earnings_blackout"),
        ("AAPL", "2026-11-03", "market_gate"), ("NVDA", "2026-11-04", "market_gate")]
    assert trades[0]["reason"].startswith("entry protection market_gate")


def test_session_window_counts_nyse_sessions():
    assert gc.sessions_back(date(2026, 11, 6), 0) == date(2026, 11, 6)
    assert gc.sessions_back(date(2026, 11, 6), 5) == date(2026, 10, 30)
    assert gc.sessions_back(date(2026, 9, 8), 1) == date(2026, 9, 4)   # Labor Day skipped
    assert gc.last_completed_session(datetime(2026, 11, 6, 18, 0, tzinfo=UTC)) == date(2026, 11, 5)  # 13:00 ET
    assert gc.last_completed_session(NOW) == date(2026, 11, 6)
    assert gc.last_completed_session(datetime(2026, 11, 8, 12, 0, tzinfo=UTC)) == date(2026, 11, 6)  # Sunday


# ----------------------------------------------------------------- verdicts

def _days(count, start="2026-01-05"):
    return pd.bdate_range(start, periods=count).strftime("%Y-%m-%d")


def _settled(own, peers=0.0, gate="sector_gate", strategy="channel_breakout", per_day=1, count=40, **extra):
    """``per_day`` settled blocked trades on each of ``count`` days; ``own`` and ``peers`` are values or functions of the day."""
    value = lambda source, i: float(source(i) if callable(source) else source)  # noqa: E731
    return [{"symbol": f"S{k}", "strategy": strategy, "session": day, "gate": gate, "status": "scored",
             "net_return": value(own, i), "settled_return": value(own, i), "same_day_return": value(peers, i), **extra}
            for i, day in enumerate(_days(count)) for k in range(per_day)]


def _wobble(i):
    return 0.004 * (-1) ** i


def test_a_stock_picking_gate_is_judged_against_other_stocks_the_same_day_not_by_what_the_market_did():
    market = lambda i: 0.03 + _wobble(i)  # noqa: E731  (every stock rises 3%)
    random = gc.summarise(_settled(market, lambda i: 0.03 - _wobble(i // 2)))
    assert random["mean_net_bps"] == 300.0 and random["verdict"] == gc.TOO_EARLY   # the old rule: costly
    assert random["evidence"] == "40 days compared with other stocks the same day: no difference beyond chance yet"
    worse = gc.summarise(_settled(market, 0.05))
    assert worse["mean_net_bps"] == 300.0 and worse["versus_bps"] == -200.0 and worse["verdict"] == gc.EARNING
    better = gc.summarise(_settled(lambda i: -0.03 + _wobble(i), -0.05))
    assert better["mean_net_bps"] == -300.0 and better["verdict"] == gc.COSTLY
    assert better["evidence"] == "40 days compared: 200 bps a day better than other stocks the same day"
    assert better["versus_low_bps"] < 200.0 < better["versus_high_bps"]


def test_a_gate_that_stops_the_whole_day_is_judged_against_holding_cash():
    """Its blocked trades match the other stocks exactly: the same-day comparison would call a costly gate harmless."""
    trades = _settled(lambda i: 0.02 + _wobble(i), lambda i: 0.02 + _wobble(i), gate="market_gate")
    gates = {item["gate"]: item for item in gc.aggregate(trades)["gates"]}
    assert gates["market_gate"]["compared_with"] == gc.CASH and gates["market_gate"]["verdict"] == gc.COSTLY
    assert gates["market_gate"]["versus_bps"] == 200.0
    assert gc.compared_with("sector_gate") == gc.compared_with("shadow") == gc.SAME_DAY
    from app.services.entry_protections import EntryProtections  # the names must stay the ones the cycle writes
    import inspect

    source = inspect.getsource(inspect.getmodule(EntryProtections))
    for gate in gc.WHOLE_DAY_GATES - {"vix_gate", "announcement_blackout", "kill_switch"}:
        assert f'_block("{gate}"' in source
    assert gc.gate_for_reason("VIX gate below: VIX 27.0") in gc.WHOLE_DAY_GATES


def test_many_trades_on_few_days_are_few_days():
    crowded = gc.summarise(_settled(lambda i: 0.05 + _wobble(i), per_day=20, count=5))
    assert crowded["scored"] == 100 and crowded["days_compared"] == 5 and crowded["verdict"] == gc.TOO_EARLY
    assert crowded["evidence"] == "5 days compared with other stocks the same day, worth 5 separate ones; 30 needed"
    assert gc.summarise([])["evidence"] == "no day can be compared yet"
    # A streak is worth fewer days than its length.
    streak = gc.summarise(_settled(lambda i: 0.05 if i < 20 else -0.01))
    assert streak["days_compared"] == 40 and streak["days_worth"] < 10 and streak["verdict"] == gc.TOO_EARLY


def test_trades_without_a_comparison_count_in_the_totals_only():
    trades = _settled(0.02, count=31)
    for trade in trades[:5]:
        trade.pop("same_day_return")
    summary = gc.summarise(trades)
    assert summary["valued"] == 31 and summary["days_compared"] == 26
    assert gc.daily_figures(trades, gc.CASH)[0] == ["2026-01-05", 1, 0.02]


def test_aggregate_reports_per_gate_and_per_strategy():
    trades = (_settled(lambda i: 0.02 + _wobble(i)) + _settled(lambda i: -0.05 + _wobble(i), strategy="rsi2_pullback")
              + _settled(0.01, gate="earnings_blackout", count=3))
    totals = gc.aggregate(trades)
    gates = {item["gate"]: item for item in totals["gates"]}
    # Across strategies the gate avoids more than it forfeits; per strategy the picture differs.
    assert gates["sector_gate"]["blocked"] == 80 and gates["sector_gate"]["verdict"] == gc.EARNING
    assert gates["sector_gate"]["days_compared"] == 40 and gates["sector_gate"]["versus_bps"] == -150.0
    assert gates["earnings_blackout"]["verdict"] == gc.TOO_EARLY
    pairs = {(item["gate"], item["strategy_type"]): item["verdict"] for item in totals["by_strategy"]}
    assert pairs == {("sector_gate", "channel_breakout"): gc.COSTLY, ("sector_gate", "rsi2_pullback"): gc.EARNING,
                     ("earnings_blackout", "channel_breakout"): gc.TOO_EARLY}


def test_a_gates_day_is_the_average_of_its_trades_not_of_its_strategies():
    trades = _settled(0.04, count=2, per_day=3) + _settled(-0.04, count=2, per_day=1, strategy="rsi2_pullback")
    gate, = gc.aggregate(trades)["gates"]
    assert gate["days_compared"] == 2 and gate["versus_bps"] == 200.0      # (3 x 400 - 400) / 4


# ----------------------------------------------------- the same-day comparison

LISTED = [f"P{i}" for i in range(12)]


def _market(db, bars=70, own=0.5, peers=0.2):
    _strategy(db, "channel_breakout")
    frames = {symbol: _frame(100 + np.arange(bars) * peers) for symbol in LISTED}
    frames["AAPL"] = _frame(100 + np.arange(bars) * own)
    return frames


def _compare(db, frames, trades, listed=None):
    return gc.same_day_returns(db, trades, loader=frames.get, policies={"channel_breakout": BRACKET},
                               listed=listed or [*LISTED, "AAPL"])


def test_a_blocked_trade_is_set_against_the_other_listed_stocks_of_its_day(db):  # noqa: F811
    frames = _market(db)
    session = frames["AAPL"]["date"][10]
    trade, = _compare(db, frames, [_trade(session)])
    alone = gc.score_trade(_trade(session), frames["AAPL"], BRACKET)
    peer = gc.score_trade(_trade(session), frames["P0"], BRACKET)
    assert trade["settled_return"] == alone["net_return"] and trade["same_day_return"] == peer["net_return"]
    assert trade["settled_return"] > trade["same_day_return"]        # the stock itself is not in its own average
    # Too few comparable stocks: no comparison. An ETF is never set against stocks, nor a stock off the list against it.
    few, = _compare(db, frames, [_trade(session)], listed=["AAPL", *LISTED[:9]])
    assert "settled_return" in few and "same_day_return" not in few
    etf, = _compare(db, frames | {"SPY": frames["P0"]}, [_trade(session, symbol="SPY")], listed=[*LISTED, "SPY"])
    assert "same_day_return" not in etf
    off, = _compare(db, frames, [_trade(session)], listed=LISTED)
    assert "settled_return" not in off


def test_a_trade_is_judged_only_when_its_whole_holding_time_is_over(db):  # noqa: F811
    """The rise hits its target within days; counting it then would let quick finishers in before slow ones."""
    frames = _market(db, bars=40, own=2.0)
    dates = frames["AAPL"]["date"]
    covered, short = _compare(db, frames, [_trade(dates[19]), _trade(dates[20])])   # 20 sessions after bar 19 is bar 39
    assert gc.score_trade(_trade(dates[20]), frames["AAPL"], BRACKET)["status"] == "scored"
    assert "settled_return" in covered and "settled_return" not in short and "same_day_return" not in short
    # A comparison stock whose bars stop early is left out, not counted at whatever finished.
    frames["P0"] = _frame(100 - np.arange(25) * 3.0)
    again, = _compare(db, frames, [_trade(dates[19])])
    assert again["same_day_return"] == covered["same_day_return"]


def test_indicator_exits_are_each_stocks_own(db):  # noqa: F811
    _strategy(db, "rsi2_pullback")
    frames = {symbol: _frame(100 + np.sin(np.arange(60) / 2.0 + i) * 3) for i, symbol in enumerate(["AAPL", *LISTED])}
    session = frames["AAPL"]["date"][20]
    trade, = gc.same_day_returns(db, [_trade(session, strategy="rsi2_pullback")], loader=frames.get,
                                 policies={"rsi2_pullback": REVERSION}, listed=list(frames))
    expected = [gc.score_trades(db, [_trade(session, strategy="rsi2_pullback", symbol=symbol)], loader=frames.get,
                                policies={"rsi2_pullback": REVERSION}, opens=lambda *_: None)[0]["net_return"] for symbol in frames]
    assert trade["settled_return"] == expected[0]
    assert trade["same_day_return"] == pytest.approx(np.mean(expected[1:]), abs=1e-6)


def test_judged_days_are_kept_after_they_leave_the_window(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "gate_cost_lookback_sessions", 30)
    monkeypatch.setattr(settings, "paper_execution_symbols", [*LISTED, "AAPL"])
    frames = _market(db, bars=70)                                        # 2026-08-03 to 2026-11-06
    _seed_blocks(db, frames["AAPL"], 20, gate_reason="sector group XLK is full", first_bar=20)
    kwargs = {"loader": frames.get, "policies": {"channel_breakout": BRACKET}, "opens": lambda *_: None}

    def run(day):
        cut = {symbol: frame[frame["date"] <= day] for symbol, frame in frames.items()}
        at = datetime.fromisoformat(f"{day}T22:30:00+00:00")
        gc.record_gate_costs(db, now=at, **(kwargs | {"loader": cut.get}))
        return gc.latest_gate_costs(db)

    dates = frames["AAPL"]["date"]
    first = run(dates[48])                                               # bars 20-28 are settled
    pair = first["evidence_days"][0]
    assert [day for day, _count, _mean in pair["days"]] == list(dates[20:29]) and pair["gate"] == "sector_cap"
    run(dates[54])
    later = run(dates[60])                                               # the window now starts after bar 20
    assert later["window"]["first_session"] > dates[20]
    kept = later["evidence_days"][0]["days"]
    assert [day for day, _count, _mean in kept] == list(dates[20:40]) and kept[:9] == pair["days"]
    assert later["by_strategy"][0]["days_compared"] == 20 > later["by_strategy"][0]["blocked"] - 1
    # The same session run again measures its window again and counts nothing twice.
    assert gc.record_gate_costs(db, now=datetime.fromisoformat(f"{dates[60]}T23:30:00+00:00"), force=True, **kwargs)["recorded"]
    assert gc.latest_gate_costs(db)["evidence_days"] == later["evidence_days"]


def test_sessions_with_a_taken_trade_keep_counting_for_the_decision_review(db, monkeypatch):  # noqa: F811
    """One session in three or four has a taken trade, so a 60-session window could never hold the 30 a verdict needs."""
    from app.services import decision_review

    monkeypatch.setattr(settings, "gate_cost_lookback_sessions", 30)
    monkeypatch.setattr(settings, "paper_execution_symbols", [*LISTED, "AAPL", "MSFT"])
    frames = _market(db, bars=70)
    frames["MSFT"] = frames["AAPL"]
    dates = list(frames["AAPL"]["date"])
    for bar in (20, 25, 50):
        session = date.fromisoformat(dates[bar])
        _outcome_row(db, datetime(session.year, session.month, session.day, 15, 0, tzinfo=UTC), [
            {"symbol": "AAPL", "strategy": "channel_breakout", "status": "submitted"},
            {"symbol": "MSFT", "strategy": "channel_breakout", "status": "skipped", "reason": "sector group XLK is full"}])

    def run(day, **options):
        cut = {symbol: frame[frame["date"] <= day] for symbol, frame in frames.items()}
        gc.record_gate_costs(db, now=datetime.fromisoformat(f"{day}T22:30:00+00:00"), loader=cut.get,
                             policies={"channel_breakout": BRACKET}, opens=lambda *_: None, **options)
        return gc.latest_gate_costs(db)

    assert [item["session"] for item in run(dates[48])["choices"]] == [dates[20], dates[25]]
    later = run(dates[66])
    assert later["window"]["first_session"] > dates[25] and {trade["session"] for trade in later["taken"]} == {dates[50]}
    assert [item["session"] for item in later["choices"]] == [dates[20], dates[25], dates[50]]
    chosen = decision_review.build_decision_review([], later)["selection"]
    assert chosen["sessions_compared"] == chosen["test"]["sessions"] == 3 and chosen["first_session"] == dates[20]
    # Measured again on the same evening, nothing counts twice.
    assert run(dates[66], force=True)["choices"] == later["choices"]


def test_a_report_judged_under_the_old_rule_is_replaced_and_teaches_nothing(db):  # noqa: F811
    frames = _market(db)
    old = _report([("market_gate", "channel_breakout", gc.COSTLY, 40, 25.0)]) | {
        "evidence_days": [{"gate": "market_gate", "strategy_type": "channel_breakout", "days": [["2026-01-05", 1, 0.5]]}]}
    old.pop("rule")
    write_audit_log(db, event_type="stock_paper", action=gc.ACTION, status="recorded", message="x", payload={"report": old})
    db.flush()
    assert gc.costly_gate_lessons(db) == []
    board = gc.scoreboard_gate_costs(db)
    assert board["status"] == "waiting" and board["costly"] == [] and "old verdict rule" in board["detail"]
    result = gc.record_gate_costs(db, now=NOW, loader=frames.get, policies={"channel_breakout": BRACKET}, opens=lambda *_: None)
    assert result["recorded"] and gc.latest_gate_costs(db)["evidence_days"] == []


# ---------------------------------------------------------- stored report

def _seed_blocks(db, frame, count, *, gate_reason, strategy="channel_breakout", symbol="AAPL", first_bar=5):
    for i in range(count):
        session = date.fromisoformat(frame["date"][first_bar + i])
        at = datetime(session.year, session.month, session.day, 15, 0, tzinfo=UTC)
        _outcome_row(db, at, [{"symbol": symbol, "strategy": strategy, "status": "skipped", "reason": gate_reason}])


def _quick_verdict(values, **options):
    from app.services.decision_evidence import sequential_verdict

    return sequential_verdict(values, **options) | ({"verdict": "adds_value"} if len(values) == 8 else {})


def test_report_is_recorded_once_per_session_and_feeds_the_views(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "gate_cost_lookback_sessions", 60)
    monkeypatch.setattr(gc, "sequential_verdict", _quick_verdict)   # eight days are all this window holds
    _strategy(db, "channel_breakout")
    _strategy(db, "rsi2_pullback")
    rising = _frame(100 + np.arange(70) * 0.6, start="2026-08-03")   # ends 2026-11-06
    assert rising["date"].iloc[-1] == "2026-11-06"
    _seed_blocks(db, rising, 8, gate_reason="entry protection market_gate: SPY is below its 20-day average",
                 first_bar=28)
    _seed_blocks(db, rising, 3, gate_reason="earnings on 2026-11-20 fall within the 10-session hold window",
                 symbol="MSFT", first_bar=62)   # 62-64: still inside the 20-session horizon
    _seed_blocks(db, rising, 1, gate_reason="earnings on 2026-09-20 fall within the 10-session hold window",
                 strategy="rsi2_pullback", symbol="MSFT", first_bar=28)
    frames = {"AAPL": rising, "MSFT": rising}
    kwargs = {"loader": frames.get, "opens": lambda symbol, session: None}

    result = gc.record_gate_costs(db, now=NOW, **kwargs)
    assert result["recorded"] and result["as_of"] == "2026-11-06"
    assert result["blocked"] == 12 and result["scored"] == 9 and result["open"] == 3
    assert result["costly"] == ["market_gate/channel_breakout"]
    again = gc.record_gate_costs(db, now=NOW + timedelta(hours=1), **kwargs)
    assert not again["recorded"] and "already recorded" in again["reason"]
    assert db.query(AuditLog).filter(AuditLog.action == gc.ACTION).count() == 1

    latest = gc.latest_gate_costs(db)
    assert latest["window"] == {"sessions": 60, "first_session": "2026-08-14", "last_session": "2026-11-06"}
    assert latest["totals"]["scored"] == 9 and latest["totals"]["open"] == 3
    pairs = {(item["gate"], item["strategy_type"]): item for item in latest["by_strategy"]}
    market = pairs[("market_gate", "channel_breakout")]
    assert market["compared_with"] == gc.CASH and market["days_compared"] == 8
    assert market["verdict"] == gc.COSTLY and market["win_rate"] == 1.0 and market["net_profit_forfeited"] > 0
    assert pairs[("earnings_blackout", "channel_breakout")]["open"] == 3
    assert pairs[("earnings_blackout", "rsi2_pullback")]["verdict"] == gc.TOO_EARLY
    assert len(latest["trades"]) == 12 and latest["trades"][0]["status"] == "scored"
    assert latest["trades"][-1]["exit_plan"]["indicator_exit"] is True   # RSI(2) row's own plan

    view = gc.gate_costs_view(db)
    assert view["latest"]["as_of"] == "2026-11-06" and view["min_days"] == 30 and view["paper_only"]
    board = gc.scoreboard_gate_costs(db)
    assert board["status"] == "ok" and board["costly"][0]["gate"] == "market_gate"
    assert "9 scored, 3 still open at their latest value; 1 gate/strategy pairs are costly" in board["detail"]
    assert "trades" not in board

    from app.services.learning_scoreboard import build_learning_scoreboard

    monkeypatch.setattr("app.services.stock_paper_ledger.active_paper_broker_name", lambda: "alpaca_paper")
    section = build_learning_scoreboard(db, now=NOW)["gate_costs"]
    assert section["as_of"] == "2026-11-06" and section["by_strategy"][0]["verdict"] == gc.COSTLY


def test_scoreboard_waits_before_the_first_report(db):  # noqa: F811
    section = gc.scoreboard_gate_costs(db)
    assert section["status"] == "waiting" and section["costly"] == [] and gc.gate_costs_view(db)["latest"] is None


def test_intraday_bars_supply_the_opening_print(db):  # noqa: F811
    opened = datetime(2026, 11, 5, 14, 30, tzinfo=UTC)   # 09:30 ET
    db.add(IntradayBar(symbol="AAPL", timeframe="1m", opened_at=opened + timedelta(minutes=1), open=101.25,
                       high=101.5, low=101.0, close=101.4, volume=1000, exchange_timestamp=opened))
    db.flush()
    assert gc.intraday_open(db, "AAPL", date(2026, 11, 5)) == 101.25
    assert gc.intraday_open(db, "AAPL", date(2026, 11, 4)) is None
    assert gc.intraday_open(db, "AAPL", date(2026, 11, 8)) is None   # Sunday


# -------------------------------------------------------------- engine hook

def _report(pairs):
    return {"as_of": "2026-11-06", "rule": gc.RULE, "by_strategy": [
        {"gate": gate, "strategy_type": strategy, "verdict": verdict, "scored": scored, "blocked": scored + 2,
         "days_compared": scored, "versus_bps": mean, "compared_with": gc.compared_with(gate),
         "mean_net_bps": mean, "net_bps": mean * scored} for gate, strategy, verdict, scored, mean in pairs]}


def test_costly_gates_become_lessons_that_plan_the_matching_template():
    lessons = gc.costly_gate_lessons(None, report=_report([
        ("market_gate", "channel_breakout", gc.COSTLY, 40, 25.0),
        ("vix_gate", "channel_breakout", gc.COSTLY, 31, 12.0),
        ("earnings_blackout", "rsi2_pullback", gc.COSTLY, 35, 8.0),
        ("stop_cooldown", "rsi2_pullback", gc.COSTLY, 50, 30.0),       # no template: not a lesson
        ("market_gate", "rsi2_pullback", gc.EARNING, 60, -20.0),
        ("market_gate", "ensemble", gc.TOO_EARLY, 10, 40.0),
    ]))
    assert [(l["strategy_type"], l["cause"], l["count"]) for l in lessons] == [
        ("channel_breakout", "costly_market_gate", 40), ("rsi2_pullback", "costly_earnings_blackout", 35),
        ("channel_breakout", "costly_vix_gate", 31)]
    assert lessons[0]["lesson"] == ("Over 40 days the trades the market_gate gate stopped, taken with the strategy's tested "
                                    "exits, did 25.0 bps a day better than holding cash: the gate forfeits more than it saves.")
    assert "better than other stocks the same day" in lessons[1]["lesson"] and lessons[0]["auto_apply"] is False
    assert [t.name for t in engine.templates_for({"costly_market_gate"})] == ["market_gate"]
    assert [t.name for t in engine.templates_for({"costly_vix_gate"})] == ["vix_gate"]
    assert [t.name for t in engine.templates_for({"costly_earnings_blackout"})] == ["earnings_blackout"]
    strategies = {"channel_breakout": object(), "rsi2_pullback": object()}
    plan = engine.plan_experiments(lessons, strategies, now=NOW, history=[], cooldown_days=28, max_experiments=4)
    assert [(p["strategy_type"], p["template"], p["trigger"]) for p in plan["planned"]] == [
        ("channel_breakout", "market_gate", "costly_market_gate"),
        ("rsi2_pullback", "earnings_blackout", "costly_earnings_blackout"),
        ("channel_breakout", "vix_gate", "costly_vix_gate")]
    assert plan["untemplated"] == []
    # "off" is a candidate of every template the costly gates plan.
    for name in ("market_gate", "vix_gate", "earnings_blackout"):
        template = engine.TEMPLATE_BY_NAME[name]
        assert template.label(template.candidates[0]) == "off"
    assert engine.RULE.startswith("Adopt a candidate only if")


def test_engine_run_turns_a_costly_gate_off_under_the_unchanged_rule(db, monkeypatch, small_universe):  # noqa: F811
    row = _strategy(db, "channel_breakout", {"market_gate_sma": 20})
    write_audit_log(db, event_type="stock_paper", action=gc.ACTION, status="recorded", message="x",
                    payload={"report": _report([("market_gate", "channel_breakout", gc.COSTLY, 40, 25.0)])})
    db.flush()
    # No repeating loss lesson at all: the costly gate is the only lesson, and "off" beats the current sma20.
    simulate = _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "off": (12.0, 0.20, 260),
                                          "sma10": (4.0, 0.20, 220), "sma50": (6.0, 0.30, 100)},
                            baseline_label="sma20")
    result = engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    assert result["status"] == "complete" and result["lessons"] == 1 and result["planned"] == 1
    assert result["gate_cost_lessons"] == [{"strategy_type": "channel_breakout", "cause": "costly_market_gate",
                                            "gate": "market_gate", "count": 40, "mean_net_bps": 25.0}]
    experiment = result["experiments"][0]
    assert experiment["template"] == "market_gate" and experiment["trigger"] == "costly_market_gate"
    assert experiment["adopted"] == "off" and experiment["applied"]
    db.refresh(row)
    assert row.parameters["market_gate_sma"] == 0   # the gate is off; its value is the engine's, not the seed's
    ledger = engine.experiment_ledger(db)
    assert ledger["experiments"][0]["decision"]["rule"] == engine.RULE
    assert ledger["changes"][0]["trigger"] == "costly_market_gate"


def test_engine_run_survives_an_unreadable_gate_cost_ledger(db, monkeypatch, small_universe):  # noqa: F811
    _strategy(db, "channel_breakout")
    monkeypatch.setattr(gc, "costly_gate_lessons", lambda _db: (_ for _ in ()).throw(RuntimeError("boom")))
    result = engine.run_experiment_engine(db, now=NOW, **small_universe)
    assert result["status"] == "complete" and result["lessons"] == 0 and result["gate_cost_lessons"] == []


# ------------------------------------------------------- recording and wiring

def test_strategy_gated_holds_are_recorded_as_withheld_buys(db):  # noqa: F811
    from app.models import StrategySignal
    from app.services.stock_paper_autotrader import BUY_OUTCOME_ACTION, _record_buy_outcomes
    from app.services.stock_paper_ledger import _stock_paper_signal_result

    strategy = _strategy(db, "channel_breakout")
    hold = StrategySignal(strategy_id=strategy.id, symbol="AAPL", signal_time=NOW, action="HOLD", probability_up=0.6,
                          probability_down=0.4, confidence=0.6, reason="VIX gate below: VIX 27.0 >= 25 blocks entry. x",
                          features={"gated_action": "BUY"})
    plain = StrategySignal(strategy_id=strategy.id, symbol="MSFT", signal_time=NOW, action="HOLD", probability_up=0.5,
                           probability_down=0.5, confidence=0.5, reason="nothing", features={})
    db.add_all([hold, plain])
    db.flush()
    gated = _stock_paper_signal_result(hold, "channel_breakout", {"close": 100}, False)
    assert gated["signal_action"] == "HOLD" and gated["gated_action"] == "BUY"
    assert gated["gate_reason"].startswith("VIX gate below")
    assert "gated_action" not in _stock_paper_signal_result(plain, "channel_breakout", {"close": 100}, False)
    _record_buy_outcomes(db, [
        {"symbol": "AAPL", "strategy": "channel_breakout", "signal_action": "HOLD", "gated_action": "BUY",
         "status": "skipped", "reason": gated["gate_reason"]},
        {"symbol": "MSFT", "strategy": "channel_breakout", "signal_action": "HOLD", "status": "observed",
         "reason": "signal is not actionable"},
    ], NOW)
    row = db.query(AuditLog).filter(AuditLog.action == BUY_OUTCOME_ACTION).one()
    assert [item["symbol"] for item in row.payload["outcomes"]] == ["AAPL"]
    assert gc.gate_for_reason(row.payload["outcomes"][0]["reason"]) == "vix_gate"


def test_signal_cycle_records_a_gated_buy_without_an_order_path(db, monkeypatch):  # noqa: F811
    """The cycle's phase 1: a gated HOLD is skipped with the gate's reason, never actionable."""
    import inspect

    from app.services import stock_paper_autotrader as autotrader

    source = inspect.getsource(autotrader._run_signal_cycle)
    assert 'signal.get("gated_action") == "BUY"' in source
    assert '"gated_action": "BUY"' in source and "signal is not actionable" in source


def test_job_route_and_beat_are_wired():
    from app.tasks import jobs

    beat = celery_app.conf.beat_schedule
    assert beat["gate-cost"]["task"] == "app.tasks.jobs.gate_cost_job"
    schedule = beat["gate-cost"]["schedule"]
    assert schedule.hour == {17} and schedule.minute == {20} and len(schedule.day_of_week) == 5
    assert beat["trade-attribution"]["schedule"].hour == set(range(9, 17))   # the last attribution run is 16:35
    assert beat["experiment-verdict"]["schedule"].minute == {10}
    assert celery_app.conf.task_routes["app.tasks.jobs.gate_cost_job"] == {"queue": "learning"}
    assert required_role("GET", "/stock-paper/gate-costs") == "viewer"
    assert callable(jobs.gate_cost_job)
    assert settings.gate_cost_lookback_sessions == 60 and gc.MIN_TRADES == 30


def test_a_gated_buy_on_a_research_row_is_recorded_as_the_gate_not_as_research_only(db):  # noqa: F811
    import inspect

    from app.services import stock_paper_autotrader as autotrader
    from app.services.reason_codes import stamp

    source = inspect.getsource(autotrader._run_signal_cycle)
    gated, plain = (source.index('if research_only and signal.get("gated_action") == "BUY":'),
                    source.index("elif research_only:"))
    assert gated < plain and "stamp_reason_codes(results)" in source
    # What that branch writes: still no order path, but a withheld BUY with the gate's own code.
    results = [{"symbol": "AAPL", "strategy": "rule_candidate_2", "signal_action": "HOLD", "gated_action": "BUY",
                "research_only": True, "status": "observed", "reason": "VIX gate below: VIX 27.0 >= 25 blocks entry. x"}]
    stamp(results)
    autotrader._record_buy_outcomes(db, results, NOW)
    outcome = db.query(AuditLog).filter(AuditLog.action == autotrader.BUY_OUTCOME_ACTION).one().payload["outcomes"][0]
    assert outcome["reason_code"] == "vix_gate" and gc.outcome_gate(outcome) == "vix_gate"
    assert [trade["gate"] for trade in gc.blocked_trades(
        db.query(AuditLog).filter(AuditLog.action == autotrader.BUY_OUTCOME_ACTION).all())] == ["vix_gate"]


# ---------------------------------------- a price one could have had, and stocks that left the lists

DAY = date(2026, 11, 5)
OPENED = datetime(2026, 11, 5, 14, 30, tzinfo=UTC)   # 9:30 in New York


def _minute(db, symbol, at, price, *, low=None, high=None, feed="iex"):
    db.add(IntradayBar(symbol=symbol, timeframe="1m", opened_at=at, open=price, high=high or price, low=low or price,
                       close=price, volume=100, feed_class=feed, exchange_timestamp=at))
    db.flush()


def _news_day():
    """A stock outside the fixed list: flat at 100, opens at 100 on the news, 110 by noon, closes at 110, then flat."""
    frame = _frame(np.full(70, 100.0))
    row = frame.index[frame["date"] == DAY.isoformat()][0]
    frame.loc[row, ["open", "high", "low", "close"]] = [100.0, 111.0, 99.0, 110.0]
    frame.loc[row + 1:, ["open", "high", "low", "close"]] = [110.0, 110.5, 109.5, 110.0]
    return frame


def test_a_stock_first_seen_at_noon_is_bought_at_noon_not_at_the_open(db):  # noqa: F811
    frame, noon = _news_day(), OPENED + timedelta(hours=2, minutes=30)
    blocked = {"strategy": "channel_breakout", "status": "blocked", "reason": "entry cap", "reason_code": "entry_cap"}
    _outcome_row(db, OPENED + timedelta(minutes=1), [{**blocked, "symbol": "AAPL"}])
    _outcome_row(db, noon, [{**blocked, "symbol": "AAPL"}, {**blocked, "symbol": "NEWS"}])
    _minute(db, "NEWS", noon + timedelta(minutes=1), 110.0, low=109.8, high=110.4)
    _minute(db, "NEWS", OPENED + timedelta(hours=6, minutes=25), 110.0)
    trades = gc.blocked_trades(db.query(AuditLog).all())
    assert {t["symbol"]: t["seen_at"] for t in trades} == {"AAPL": None, "NEWS": noon.isoformat()}
    scored = {t["symbol"]: t for t in gc.score_trades(db, trades, loader=lambda _: frame,
                                                      policies={"channel_breakout": BRACKET})}
    # From the open the news jump of the morning would have been a 6% profit target.
    assert scored["AAPL"]["barrier"] == "take_profit" and scored["AAPL"]["net_return"] > 0.05
    assert scored["NEWS"]["entry_source"] == "first_seen" and scored["NEWS"]["entry_price"] == 110.0
    assert scored["NEWS"]["status"] == "open" and -0.01 < scored["NEWS"]["marked_return"] < 0


def test_a_late_stock_without_a_price_of_that_minute_is_not_replayed(db):  # noqa: F811
    noon = OPENED + timedelta(hours=2, minutes=30)
    trade = _trade(DAY.isoformat(), symbol="NEWS", seen_at=noon.isoformat())
    score = lambda: gc.score_trades(db, [trade], loader=lambda _: _news_day(), policies={"channel_breakout": BRACKET})[0]  # noqa: E731
    assert score()["status"] == "unscorable"
    _minute(db, "NEWS", noon + timedelta(minutes=40), 110.0)   # forty minutes later is another price
    _minute(db, "NEWS", OPENED + timedelta(hours=6, minutes=25), 110.0)
    assert score()["status"] == "unscorable"


def test_a_late_first_row_says_nothing_about_a_stock_on_the_list(db):  # noqa: F811
    noon = OPENED + timedelta(hours=2, minutes=30)
    blocked = {"strategy": "channel_breakout", "status": "blocked", "reason": "entry cap", "reason_code": "entry_cap"}
    _outcome_row(db, noon, [{**blocked, "symbol": "AAPL"}, {**blocked, "symbol": "NEWS"}])
    assert {t["symbol"]: t["seen_at"] for t in gc.blocked_trades(db.query(AuditLog).all())} == {
        "AAPL": None, "NEWS": noon.isoformat()}


def test_an_opening_print_from_before_a_split_is_put_in_the_daily_basis(db):  # noqa: F811
    frame = _frame(np.full(70, 50.0))   # the daily bars carry a later two-for-one split, the minute bars do not
    _minute(db, "AAPL", OPENED, 101.0, feed="sip")
    score = lambda: gc.score_trades(db, [_trade(DAY.isoformat())], loader=lambda _: frame,  # noqa: E731
                                    policies={"channel_breakout": BRACKET})[0]
    assert score()["entry_source"] == "daily_open" and score()["entry_price"] == 50.0   # no close to measure against
    _minute(db, "AAPL", OPENED + timedelta(hours=6, minutes=29), 100.0, feed="sip")
    assert score()["entry_source"] == "intraday_open" and score()["entry_price"] == 50.5


def test_the_opening_prices_of_a_day_take_one_question_however_many_trades(db):  # noqa: F811
    from sqlalchemy import event

    _minute(db, "AAPL", OPENED, 51.0, feed="sip")
    _minute(db, "AAPL", OPENED + timedelta(hours=6, minutes=29), 50.0, feed="sip")
    _minute(db, "MSFT", OPENED, 77.0, feed="iex")   # one exchange's first trade is not the opening price
    trades = [_trade(DAY.isoformat(), symbol=symbol) for symbol in ("AAPL", "MSFT", "JPM", "XOM") for _ in range(5)]
    asked = []
    listen = lambda _c, _u, statement, *_: "intraday_bars" in statement and asked.append(statement)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listen)
    try:
        scored = gc.score_trades(db, trades, loader=lambda _: _frame(np.full(70, 50.0)), policies={"channel_breakout": BRACKET})
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listen)
    assert [(s["entry_source"], s["entry_price"]) for s in scored] == [("intraday_open", 51.0)] * 5 + [("daily_open", 50.0)] * 15
    assert len(asked) == 1 + 5   # the day's openings once, and AAPL's closing minutes for each of its trades


def test_the_rest_of_a_half_day_ends_at_one_o_clock(db):  # noqa: F811
    friday = date(2026, 11, 27)   # the day after Thanksgiving
    opened = datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
    for minutes, price in ((60, 20.0), (205, 21.0), (300, 99.0)):   # the last one is after the close
        _minute(db, "NEWS", opened + timedelta(minutes=minutes), price)
    assert gc.seen_bar(db, "NEWS", friday, opened + timedelta(minutes=55), 21.0) == {"open": 20.0, "high": 21.0, "low": 20.0}


def test_the_same_signal_held_back_two_days_running_is_recorded_for_both(db):  # noqa: F811
    from app.services.stock_paper_autotrader import _record_buy_outcomes

    results = [{"symbol": "AAPL", "strategy": "channel_breakout", "signal_action": "BUY", "status": "blocked",
                "reason": "entry cap", "reason_code": "entry_cap"}]
    for at in (OPENED - timedelta(days=1), OPENED, OPENED + timedelta(hours=1)):
        _record_buy_outcomes(db, results, at)
    rows = db.query(AuditLog).filter(AuditLog.action == gc.BUY_OUTCOME_ACTION).all()
    assert [t["session"] for t in gc.blocked_trades(rows)] == ["2026-11-04", "2026-11-05"] and len(rows) == 2


def test_prices_are_fetched_for_stocks_that_left_the_daily_import(db):  # noqa: F811
    from app.models import Asset

    db.add_all([Asset(symbol="AAPL", name="Apple", asset_type="stock", is_active=True),
                Asset(symbol="NEWS", name="News", asset_type="stock", is_active=False)])
    db.flush()
    asked = []

    def importer(_db, symbol):
        asked.append(symbol)
        if symbol == "GONE":
            raise RuntimeError("delisted")

    trades = [_trade("2026-11-05", symbol=symbol) for symbol in ("AAPL", "GONE", "NEWS")] + [_trade("2026-08-20", symbol="OLD")]
    assert gc.refresh_lapsed_prices(db, trades, as_of=DAY, importer=importer) == ["GONE", "NEWS"] == asked


def test_a_price_provider_that_hangs_does_not_hold_the_evening_job(db, monkeypatch):  # noqa: F811
    clock = [0.0]
    monkeypatch.setattr(gc.time, "monotonic", lambda: clock[0])

    def importer(_db, _symbol):
        clock[0] += 60.0

    trades = [_trade("2026-11-05", symbol=f"NEWS{letter}") for letter in "ABCDEFGH"]
    assert len(gc.refresh_lapsed_prices(db, trades, as_of=DAY, importer=importer)) == 4


def test_a_stock_whose_prices_ended_stays_in_the_report_at_its_last_price(db, monkeypatch):  # noqa: F811
    from app.models import Asset, MarketPrice

    db.query(Asset).filter(Asset.symbol == "GONE").delete()
    days = pd.bdate_range(end=pd.Timestamp.now().normalize() - pd.Timedelta(days=20), periods=80)
    for day in days:
        db.add(MarketPrice(symbol="GONE", price_date=day.date(), open=40, high=41, low=39.5, close=40, adjusted_close=40,
                           volume=1_000_000, source="yfinance"))
    db.flush()
    assert gc.daily_frame(db, "GONE") is None                     # every other reader keeps the seven-day limit
    frame = gc.report_frame(db, "GONE")
    trade = gc.score_trade(_trade(str(days[-3].date()), symbol="GONE"), frame, BRACKET)
    assert trade["status"] == "open" and gc.trade_value(trade) is not None
    db.add(Asset(symbol="GONE", name="Gone", asset_type="stock", is_active=True))
    db.flush()
    assert gc.report_frame(db, "GONE") is None                    # an active stock with old prices is a broken feed


def test_the_stock_whose_replays_end_soonest_gets_its_prices_first(db, monkeypatch):  # noqa: F811
    """Newest first left the oldest without prices every evening once there were too many, so they stayed open for good."""
    monkeypatch.setattr(gc, "MAX_LAPSED_IMPORTS", 2)
    trades = [_trade(day, symbol=symbol) for day, symbol in (
        ("2026-10-28", "FIRST"), ("2026-10-29", "SECOND"), ("2026-11-04", "THIRD"), ("2026-10-27", "THIRD"))]
    assert gc.refresh_lapsed_prices(db, trades, as_of=DAY, importer=lambda *_: None) == ["FIRST", "SECOND"]
