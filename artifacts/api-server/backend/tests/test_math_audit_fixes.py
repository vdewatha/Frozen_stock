"""Edge cases of the last math-audit fixes (M8 to M25; reports/math-verification-20261226.md).

``test_math_audit_findings.py`` holds the case that proved each bug.  These
tests hold what a fix must not break, and the cases next to the reported one.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.db.base import Base
from app.models import AuditLog, MarketPrice, StockPaperTrialOutcome
from app.services import market_data, market_gauges, stock_accuracy
from app.services import target_weight_book as twb
from app.services.drift_statistics import nearest_rank_percentile, standardized_mean_shift
from tests import test_target_weight_book as book
from tests.test_math_audit_findings import LATER, accuracy, bar, walk  # noqa: F401 (accuracy is a fixture)

UTC = timezone.utc


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


# --------------------------------------------------------------------- M8

@pytest.mark.parametrize("ratio", [0.01, 0.1, 4, 50])
def test_backtest_trades_are_the_same_at_any_price_level(ratio):
    from app.services.backtester import BacktestConfig, run_backtest

    bars = walk(500, 12, drift=0.0008, vol=0.015)
    prices = ["open", "high", "low", "close"]
    other = bars.assign(**{c: bars[c] * ratio for c in prices}, volume=bars.volume / ratio)
    base, scaled = (run_backtest("X", "rsi2_pullback", frame, BacktestConfig()) for frame in (bars, other))
    assert [t["entry_date"] for t in base["trades"]] == [t["entry_date"] for t in scaled["trades"]] != []
    assert [t["profit_loss"] for t in scaled["trades"]] == pytest.approx([t["profit_loss"] for t in base["trades"]],
                                                                         rel=1e-6, abs=0.02)


# --------------------------------------------------------------------- M9

def test_the_holdout_cannot_reach_the_discovery_section_of_a_run():
    from app.services import strategy_discovery as sd

    library = [c for c in sd.candidate_library(["SPY", "QQQ"]) if c["family"] == "down_streak"][:2]
    frames = {name: walk(2600, seed, start="2014-01-02") for name, seed in (("SPY", 21), ("QQQ", 22))}
    start = sd.last_bar(frames) - pd.DateOffset(years=sd.HOLDOUT_YEARS)
    changed = {}
    for name, frame in frames.items():
        # From 30 days in: a discovery trade may still be open when the holdout starts.
        lift = np.cumprod(np.where(pd.to_datetime(frame.date) >= start + pd.Timedelta(days=30), 1.003, 1.0))
        changed[name] = frame.assign(**{c: frame[c] * lift for c in ("open", "high", "low", "close")})
    before, after = ({row["id"]: row for row in sd.run_discovery(f, list(f), library=library)["candidates"]}
                     for f in (frames, changed))
    for key, row in before.items():
        assert row["discovery"] == after[key]["discovery"]
        assert row["discovery"]["net"]["trades"] > 20
        assert row["holdout"] != after[key]["holdout"]


def test_a_symbol_listed_inside_the_holdout_has_no_drift_to_compare_with():
    from app.services import strategy_discovery as sd

    close, dates = pd.Series([100.0, 101.0]), np.array(["2026-01-05", "2026-01-06"], dtype="datetime64[ns]")
    assert np.isnan(sd.discovery_drift(close, dates, pd.Timestamp("2025-01-01")))


# --------------------------------------------------------------------- M16

def test_breadth_history_ignores_rows_a_member_did_not_trade():
    days = pd.bdate_range("2024-01-01", periods=320)
    rng = np.random.default_rng(3)
    names = [f"S{i}" for i in range(110)]
    frames = {name: pd.DataFrame({"date": days, "close": 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 320)))})
              for name in names}
    membership = SimpleNamespace(tickers=lambda since=None: names, mask=lambda ticker, index: np.ones(len(index), bool))
    clean = market_gauges.breadth_history(membership, loader=frames.get, start="2024-01-01").set_index("date")["pct"]
    saturday = days[250] + pd.Timedelta(days=5 - days[250].dayofweek)
    frames["S0"] = pd.concat([frames["S0"], pd.DataFrame({"date": [saturday], "close": [100.0]})]).sort_values("date")
    dirty = market_gauges.breadth_history(membership, loader=frames.get, start="2024-01-01").set_index("date")["pct"]
    assert clean.notna().sum() == 121                      # sessions 200 to 320
    after = [day.strftime("%Y-%m-%d") for day in days[251:]]
    assert (dirty[after] - clean[after]).abs().max() <= 1.0  # only S0 can differ, one name in 110


def test_a_name_with_too_little_history_has_no_average():
    closes = pd.DataFrame({"OLD": np.arange(1.0, 251), "NEW": [np.nan] * 60 + list(np.arange(1.0, 191))},
                          index=pd.bdate_range("2025-01-01", periods=250))
    assert market_gauges.breadth_from_closes(closes) | {"as_of": None} == {
        "priced": 1, "above": 1, "pct": 100.0, "as_of": None}


# --------------------------------------------------------------------- M19

def test_the_percentile_matches_the_textbook_nearest_rank_at_every_size():
    rng = np.random.default_rng(4)
    for count in range(1, 200):
        values = rng.normal(size=count).tolist()
        ranked = sorted(values)
        expected = next(v for i, v in enumerate(ranked, 1) if 100 * i >= 95 * count)
        assert nearest_rank_percentile(values, 95) == expected
    with pytest.raises(ValueError):
        nearest_rank_percentile([], 95)


# --------------------------------------------------------------------- M20

def test_no_prediction_is_made_when_the_latest_bar_cannot_be_scored():
    from app.services.probabilistic_model import predict_probabilities

    bars = walk(300, 3)
    bars.loc[279, "volume"] = 0          # 20 sessions back: the latest volume change divides by zero
    out = predict_probabilities("X", bars, "test", include_walk_forward=False, forest_estimators=5)
    assert out["predictions"] == [] and "prediction_date" not in out
    assert "latest bar" in out["warnings"][0]


def test_filling_rsi_changes_no_defined_feature():
    from app.services.feature_pipeline import DEFAULT_FEATURES, generate_features
    from app.services.probabilistic_model import FEATURE_COLUMNS, build_feature_frame

    bars = walk(300, 5)
    expected = generate_features(bars, DEFAULT_FEATURES)[FEATURE_COLUMNS]
    actual = build_feature_frame(bars)[FEATURE_COLUMNS]
    pd.testing.assert_frame_equal(actual.where(expected.notna()), expected)
    assert actual["rsi_14"].iloc[:13].isna().all()       # too little history stays undefined


# --------------------------------------------------------------------- M23

def test_a_trim_takes_the_same_share_of_every_open_trade(monkeypatch):
    from app.services import portfolio_allocation as pa

    calls = []
    monkeypatch.setattr(pa, "reduce_paper_trade", lambda db, trade, share, reason: calls.append((trade, share)) or {})
    row = {"recommendation": "trim", "symbol": "A", "strategy": "s", "reason": "r", "current_exposure_pct": 0.03,
           "target_exposure_pct": 0.015, "paper_trade_id": 9, "paper_trade_ids": [7, 8, 9]}
    action, skipped = pa._allocation_executor_action(None, row, dry_run=False, add_allowed=True, blocked_checks=[])
    assert skipped is None and calls == [(7, 0.5), (8, 0.5), (9, 0.5)] and len(action["results"]) == 3
