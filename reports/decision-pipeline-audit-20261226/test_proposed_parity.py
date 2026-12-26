"""Proposed regression tests: the replays must judge the trade paper would have made (see test_proposed_core.py).

Each test states the recommended behaviour and FAILS on the audited code (f4a4848).  Prices are constructed.
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app
import app.models  # noqa: F401
from app.db.base import Base
from app.services import book_replay, earnings_calendar, earnings_history, experiment_engine, forward_experiments
from app.services import gate_cost, gate_replay
from app.services.intraday_data import is_nyse_session
from app.services.strategy_execution_policy import exit_policy_for

SPEC = json.loads((Path(app.__file__).parent / "services/data/forward-experiments-20261110.json").read_text())
CANDIDATE = SPEC["candidates"][0]
PARAMETERS = forward_experiments.rule_parameters(CANDIDATE)
SLUG = forward_experiments.candidate_slug(CANDIDATE)
BLOCKED = "2026-10-14"  # the session whose BUY was withheld; the rule fired on the bar of 2026-10-13


def dip_and_bounce() -> pd.DataFrame:
    """A long rise, one -8% day on 2026-10-13, then a two-day bounce that triggers the rule's own exit."""
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-09-01", "2026-10-30") if is_nyse_session(d.date())]
    close, at = 100 * 1.0015 ** np.arange(len(days)), days.index(BLOCKED)
    close[at - 1] = close[at - 2] * 0.92
    for k in range(at, len(days)):
        close[k] = close[at - 1] * 1.03 ** min(k - at + 1, 2) * 1.001 ** (k - at)
    opened = np.r_[close[0], close[:-1]] * 1.0005
    return pd.DataFrame({"date": days, "open": opened, "high": np.maximum(opened, close) * 1.002,
                         "low": np.minimum(opened, close) * 0.998, "close": close, "volume": 5e6})


def test_gate_cost_replays_the_same_trade_as_the_experiment_engine():
    frame = dip_and_bounce()
    policy = exit_policy_for(SimpleNamespace(strategy_type=SLUG, parameters=PARAMETERS))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        cost = gate_cost.score_trades(db, [{"symbol": "XLK", "strategy": SLUG, "session": BLOCKED, "gate": "sector_cap"}],
                                      loader=lambda _s: gate_cost.normalise_frame(frame), policies={SLUG: policy},
                                      opens=lambda _s, _d: None)[0]
    assert not gate_replay.register_rule_rows({SLUG: PARAMETERS})
    replay = gate_replay.simulate(SLUG, {"XLK": frame}, None, PARAMETERS, calibration=None).iloc[0]
    fields = ("entry_date", "exit_date", "barrier")
    assert [cost[k] for k in fields] == [replay[k] for k in fields]


def _flat(dates):
    return pd.DataFrame({"date": dates, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6})


def test_the_book_replay_does_not_spend_a_slot_before_it_is_free():
    """One slot; AAPL is stopped out during day 5, so MSFT cannot have bought at day 5's open."""
    dates = pd.bdate_range("2026-01-01", periods=30).strftime("%Y-%m-%d")

    def trade(symbol, entry, leave, barrier):
        return {"symbol": symbol, "strategy": "a", "entry_idx": entry, "exit_idx": leave, "entry_date": dates[entry],
                "exit_date": dates[leave], "decision_date": dates[entry - 1], "barrier": barrier, "net_return": 0.0,
                "confidence": 0.6, "live_rank": 0}

    rows = pd.DataFrame([trade("AAPL", 1, 5, "stop_loss"), trade("MSFT", 5, 9, "vertical")])
    kept = book_replay.allocate(rows, {"AAPL": _flat(dates), "MSFT": _flat(dates)},
                                {"caps": {"total": 1, "strategy": 5, "sector": 3}})
    assert list(kept["symbol"]) == ["AAPL"]


def test_the_book_replay_can_replay_a_discovered_rule():
    rng = np.random.default_rng(1)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0006, 0.02, 900)))
    opened = close * np.exp(rng.normal(0, 0.004, 900))
    frame = pd.DataFrame({"date": pd.bdate_range("2022-01-03", periods=900).strftime("%Y-%m-%d"), "open": opened,
                          "high": np.maximum(opened, close) * 1.004, "low": np.minimum(opened, close) * 0.996,
                          "close": close, "volume": 5e6})
    assert not gate_replay.register_rule_rows({"rule_test": PARAMETERS})
    frames = {CANDIDATE["symbols"][0]: frame}
    rows = book_replay.candidates(frames, None, experiment_engine.LazyReplays(frames), {"rule_test": {}}, vix=None,
                                  calibration=None)  # KeyError today
    assert len(rows)


@pytest.mark.parametrize("label,hour,minute", [("before the open", 7, 0), ("after the close", 16, 30), ("no time given", 0, 0)])
def test_replay_and_paper_black_out_the_same_days_around_earnings(label, hour, minute):
    et, report = ZoneInfo("America/New_York"), date(2026, 10, 14)
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-09-08", "2026-11-20")]
    events = earnings_history.clean_surprises(pd.DataFrame(
        {"reported_at": [datetime(2026, 10, 14, hour, minute, tzinfo=et)], "surprise_pct": [5.0]}))
    allowed = gate_replay.earnings_gate_on(earnings_history.attach_surprises(_flat(days), events), 10)
    replay = {days[i + 1] for i in range(len(days) - 1) if not allowed[i]}
    live = {d for d in days if earnings_calendar.dates_in_window(
        [report], datetime.fromisoformat(d + "T10:00:00").replace(tzinfo=et), 10)}
    assert replay == live, f"{label}: paper only {sorted(live - replay)}, replay only {sorted(replay - live)}"
