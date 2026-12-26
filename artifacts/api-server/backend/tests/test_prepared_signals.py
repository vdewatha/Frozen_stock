"""``prepare_signals`` must reproduce ``generate_signal`` on every prefix, bit for bit.

The backtester uses prepared signals to decide which rules get adopted, so
equality here is exact (``repr`` of every field: float repr round-trips and also
tells NaN, -0.0 and numpy scalars apart), never approximate.
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from app.services import backtester
from app.services.backtester import run_backtest
from app.services.strategies import base
from app.services.strategies.base import BaseStrategy, neutral_signal, prepared_signals
from app.services.strategies.market_hedge import fenced_class
from app.services.strategies.registry import STRATEGY_REGISTRY, get_strategy
from app.services.strategies.technical import MovingAverageCrossoverStrategy
from tests.test_strategy_lookahead import _frame, _perturb_future

PARAMETERS = {
    "moving_average_crossover": [{}, {"short_window": 5, "long_window": 120}, {"short_window": 50, "long_window": 20},
                                 {"short_window": 1, "long_window": 2}, {"short_window": 10, "long_window": 10},
                                 {"short_window": "8", "long_window": 21.9}],
    "rsi_mean_reversion": [{}, {"buy_threshold": 45, "sell_threshold": 55}],
    "macd_momentum": [{}, {"fast_span": 5, "slow_span": 35, "signal_span": 5},
                      {"fast_span": 30, "slow_span": 10, "signal_span": 1}],
    "ensemble": [{}],
}
CASES = [(slug, parameters) for slug, sets in PARAMETERS.items() for parameters in sets]


def _with_closes(*changes: tuple, seed: int = 11, rows: int = 320) -> pd.DataFrame:
    frame = _frame(seed=seed, rows=rows)
    for where, value in changes:
        frame.iloc[where, frame.columns.get_loc("close")] = value
    return frame


def _reindexed(index) -> pd.DataFrame:
    frame = _frame(seed=5)
    frame.index = index(frame)
    return frame


FRAMES = {
    "seed_1": lambda: _frame(seed=1),
    "seed_2_long": lambda: _frame(seed=2, rows=600),
    "seed_3_penny": lambda: _frame(seed=3).assign(close=lambda f: f["close"] / 1000),
    "seed_4_rounded": lambda: _frame(seed=4).assign(close=lambda f: f["close"].round(0)),
    "nan_bars": lambda: _with_closes((100, np.nan), (slice(180, 184), np.nan)),
    "leading_nan": lambda: _with_closes((slice(0, 40), np.nan)),
    "zero_and_negative": lambda: _with_closes((90, 0.0), (91, -0.0), (200, -12.5)),
    "infinite": lambda: _with_closes((120, np.inf), (230, -np.inf)),
    "last_bar_bad": lambda: _with_closes((-1, np.nan)),
    # A huge value leaves round-off residue in a running sum: the case where
    # recomputing from a shorter window would differ.
    "huge_spike": lambda: _with_closes((130, 1e17), (210, 1e300)),
    "tiny": lambda: _with_closes((150, 5e-324), (151, 1e-12)),
    "flat": lambda: _with_closes((slice(100, 220), 101.1)),
    "all_nan": lambda: _with_closes((slice(None), np.nan)),
    "short": lambda: _frame(rows=12),
    "empty": lambda: _frame(rows=12).iloc[:0],
    "offset_index": lambda: _frame(seed=6, rows=400).iloc[80:],
    "duplicate_index": lambda: _reindexed(lambda f: [0] * len(f)),
    "date_index": lambda: _reindexed(lambda f: pd.to_datetime(f["date"])),
}


# Default parameters run on every frame; the other sets run on the frames that
# exercise round-off, ties and validity, which keeps this file fast in CI.
HARD_FRAMES = ("seed_1", "nan_bars", "infinite", "huge_spike", "flat")


def _cases(frames, hard=HARD_FRAMES) -> list[tuple]:
    return [(slug, parameters, name) for slug, parameters in CASES for name in frames if not parameters or name in hard]


def _assert_same_on_prefixes(strategy: BaseStrategy, symbol: str, frame: pd.DataFrame, step: int = 1) -> None:
    signal_after = prepared_signals(strategy, symbol, frame)
    assert signal_after is not None
    for rows in range(len(frame), -1, -step):
        expected = strategy.generate_signal(symbol, frame.iloc[:rows].copy())
        assert repr(signal_after(rows)) == repr(expected), rows


def _without_prepared(monkeypatch, *args, **kwargs) -> dict:
    with monkeypatch.context() as patch:
        patch.setattr(backtester, "prepared_signals", lambda *_args: None)
        return run_backtest(*args, **kwargs)


def _count_generate_calls(monkeypatch, cls) -> list:
    calls = []
    original = cls.generate_signal

    def counted(self, symbol, data):
        calls.append(len(data))
        return original(self, symbol, data)

    monkeypatch.setattr(cls, "generate_signal", counted)
    return calls


@pytest.mark.parametrize("slug,parameters,frame_name", _cases(sorted(FRAMES)))
def test_prepared_signal_equals_generate_signal_on_prefixes(slug, parameters, frame_name):
    # Every prefix for the default parameters on the hard frames, every 7th elsewhere.
    step = 1 if not parameters and frame_name in HARD_FRAMES else 7
    _assert_same_on_prefixes(get_strategy(slug, parameters), "TEST", FRAMES[frame_name](), step)


def test_supported_strategies_are_exactly_the_tested_ones():
    frame = _frame()
    supported = {slug for slug in STRATEGY_REGISTRY if prepared_signals(get_strategy(slug), "TEST", frame)}
    # The model strategy reuses whole predictions instead: tests/test_model_prediction_cache.py.
    assert supported == set(PARAMETERS) | {"model_predictive_long"}


@pytest.mark.parametrize("required", [1, 2, 15, 50])
@pytest.mark.parametrize("frame_name", sorted(FRAMES))
def test_valid_history_by_rows_matches_has_valid_history(frame_name, required):
    frame = FRAMES[frame_name]()
    valid = base.valid_history_by_rows(frame["close"], required)
    expected = [base.has_valid_history(frame.iloc[:rows], required) for rows in range(len(frame) + 1)]
    assert valid.tolist() == expected


@pytest.mark.parametrize("cut", [61, 150, 260])
@pytest.mark.parametrize("slug,parameters", CASES)
def test_prepared_signals_ignore_bars_after_the_decision(slug, parameters, cut):
    """Prepared from a frame whose later bars are wild, bad or missing: earlier signals are identical."""
    frame = _frame()
    wild = _perturb_future(frame, cut)
    bad = frame.copy()
    bad.iloc[cut + 1:, bad.columns.get_loc("close")] = np.nan
    infinite = frame.copy()
    infinite.iloc[cut + 1:, infinite.columns.get_loc("close")] = np.inf
    strategy = get_strategy(slug, parameters)
    expected = prepared_signals(strategy, "TEST", frame)
    for future in (wild, bad, infinite, frame.iloc[: cut + 1]):
        observed = prepared_signals(strategy, "TEST", future)
        for rows in range(cut + 2):
            assert repr(observed(rows)) == repr(expected(rows)), rows


@pytest.mark.parametrize("slug,parameters,frame_name", _cases(
    ["seed_1", "seed_2_long", "nan_bars", "infinite", "huge_spike", "flat", "offset_index"], hard=("seed_1", "nan_bars")))
def test_backtest_output_equals_the_per_bar_path(monkeypatch, slug, parameters, frame_name):
    frame = FRAMES[frame_name]()
    benchmark = _frame(seed=8, rows=900)
    fast = run_backtest("TEST", slug, frame, parameters=parameters, benchmark_prices=benchmark)
    slow = _without_prepared(monkeypatch, "TEST", slug, frame, parameters=parameters, benchmark_prices=benchmark)
    assert json.dumps(fast) == json.dumps(slow)


def test_backtest_does_not_call_generate_signal_when_prepared():
    # A guard for the tests above: the two paths compared really are different.
    frame = _frame(rows=900)
    decisions = []
    strategy = get_strategy("moving_average_crossover")
    prepared = prepared_signals(strategy, "TEST", frame)

    def spy(*_args):
        return lambda rows: decisions.append(rows) or prepared(rows)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(backtester, "prepared_signals", spy)
        assert run_backtest("TEST", "moving_average_crossover", frame)["trades"]
    assert decisions and min(decisions) == 61 and max(decisions) < len(frame)


# ------------------------------------------------ never bypass an override

@pytest.mark.parametrize("gate", [
    {"regime_gate": "range"}, {"vix_gate": "below", "vix_level": 20}, {"scope": {"f": "rsi_14", "op": ">", "v": 50}},
])
def test_gated_strategies_fall_back_to_their_wrapper(monkeypatch, gate):
    from app.services.strategies import vix_gate

    monkeypatch.setattr(vix_gate, "_load", lambda: None)
    frame = _frame()
    strategy = get_strategy("moving_average_crossover", gate)
    assert type(strategy).__name__ != "MovingAverageCrossoverStrategy", "the gate parameter was not applied"
    assert prepared_signals(strategy, "TEST", frame) is None

    calls = _count_generate_calls(monkeypatch, type(strategy))
    fast = run_backtest("TEST", "moving_average_crossover", frame, parameters=gate)
    assert calls
    assert json.dumps(fast) == json.dumps(
        _without_prepared(monkeypatch, "TEST", "moving_average_crossover", frame, parameters=gate))


@pytest.mark.parametrize("slug", sorted(PARAMETERS))
def test_hedge_fence_applies_to_prepared_signals(slug):
    frame = _frame()
    strategy = get_strategy(slug)
    _assert_same_on_prefixes(strategy, "sh", frame)
    signal_after = prepared_signals(strategy, "SH", frame)
    signals = [signal_after(rows) for rows in range(len(frame) + 1)]
    assert not any(signal.action == "BUY" for signal in signals)
    assert any(signal.features.get("gated_action") == "BUY" for signal in signals)
    assert run_backtest("SH", slug, frame)["trades"] == []


class _Override(MovingAverageCrossoverStrategy):
    def generate_signal(self, symbol, data):
        return neutral_signal("overridden")


def test_overriding_subclass_falls_back():
    frame = _frame()
    for cls in (_Override, fenced_class(_Override)):
        assert prepared_signals(cls(), "TEST", frame) is None

    fenced = fenced_class(MovingAverageCrossoverStrategy)
    over_fence = type("OverFence", (fenced,), {"generate_signal": _Override.generate_signal})
    assert prepared_signals(over_fence(), "TEST", frame) is None


def test_subclass_that_keeps_generate_signal_stays_supported():
    plain = type("Plain", (MovingAverageCrossoverStrategy,), {})
    _assert_same_on_prefixes(plain(), "TEST", _frame(rows=120))


def test_patched_generate_signal_is_not_bypassed(monkeypatch):
    frame = _frame()
    instance = get_strategy("moving_average_crossover")
    instance.generate_signal = lambda symbol, data: neutral_signal("patched")
    assert prepared_signals(instance, "TEST", frame) is None

    calls = _count_generate_calls(monkeypatch, MovingAverageCrossoverStrategy)
    assert prepared_signals(get_strategy("moving_average_crossover"), "TEST", frame) is None
    assert prepared_signals(get_strategy("ensemble"), "TEST", frame) is None
    run_backtest("TEST", "moving_average_crossover", frame)
    assert calls


# ------------------------------------- inputs left to the per-bar path

@pytest.mark.parametrize("convert", [
    lambda close: close.round(0).astype(int), lambda close: close.astype("float32"),
    lambda close: close.astype(object), lambda close: close.astype("Float64"),
])
@pytest.mark.parametrize("slug", sorted(PARAMETERS))
def test_other_close_types_fall_back(monkeypatch, slug, convert):
    frame = _frame().assign(close=lambda f: convert(f["close"]))
    assert prepared_signals(get_strategy(slug), "TEST", frame) is None
    assert json.dumps(run_backtest("TEST", slug, frame)) == json.dumps(
        _without_prepared(monkeypatch, "TEST", slug, frame))


@pytest.mark.parametrize("parameters", [
    {"short_window": 0}, {"short_window": -3}, {"long_window": "abc"}, {"short_window": None},
])
def test_invalid_parameters_behave_as_before(monkeypatch, parameters):
    frame = _frame()
    slug = "moving_average_crossover"
    assert prepared_signals(get_strategy(slug, parameters), "TEST", frame) is None

    def outcome(run):
        try:
            return json.dumps(run())
        except Exception as exc:
            return repr(exc)

    assert outcome(lambda: run_backtest("TEST", slug, frame, parameters=parameters)) == outcome(
        lambda: _without_prepared(monkeypatch, "TEST", slug, frame, parameters=parameters))
