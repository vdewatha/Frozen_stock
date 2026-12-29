"""The proposal grid tests one named change at a time, and only a change.

The audit of 2026-12-28 found 11 of the 34 settings run per symbol were the
baseline again ("Tighten risk filter" set a key nothing reads; MA 20/50 and
MACD 12/26/9 are the current values), and that most of the others replaced
the whole parameter dict, so the row's gates were dropped and the experiment
tested "remove the gate" under another name.
"""
import ast
import inspect
import re

import pytest

from app.services.learning import (
    PARAMETER_DEFAULTS, effective_parameters, propose_parameter_experiments, same_effective_parameters,
)
from app.services.strategies.registry import STRATEGY_REGISTRY
from app.services.strategies.short_term_reversion import RSI2_DEFAULT_TREND_FILTER_SMA

GRID_SLUGS = sorted(PARAMETER_DEFAULTS)
# What a strategy row carries besides the keys the grid moves.
ROW_KEYS = {"regime_gate": "range", "vix_gate": "below", "vix_level": 20, "market_gate_sma": 50,
            "symbol_scope": ["SPY", "QQQ"], "stop_loss_pct": 0.10, "max_holding_sessions": 10}


def _names(slug, parameters):
    return [item["experiment_name"] for item in propose_parameter_experiments(slug, parameters)]


@pytest.mark.parametrize("slug", GRID_SLUGS)
def test_every_proposal_keeps_the_rows_gates_exits_and_scope(slug):
    proposals = propose_parameter_experiments(slug, dict(ROW_KEYS))
    assert proposals
    for item in proposals:
        assert {key: item["new_parameters"][key] for key in ROW_KEYS} == ROW_KEYS, item["experiment_name"]
        assert item["old_parameters"] == ROW_KEYS


@pytest.mark.parametrize("slug", GRID_SLUGS)
def test_a_proposal_changes_only_keys_the_strategy_reads(slug):
    for item in propose_parameter_experiments(slug, {}):
        assert set(item["new_parameters"]) <= set(PARAMETER_DEFAULTS[slug]), item["experiment_name"]


@pytest.mark.parametrize("slug", GRID_SLUGS)
def test_no_proposal_equals_what_the_strategy_runs_now(slug):
    # On an empty row, on the defaults spelled out, and behind gates: never the baseline again.
    for current in ({}, dict(PARAMETER_DEFAULTS[slug]), PARAMETER_DEFAULTS[slug] | ROW_KEYS):
        for item in propose_parameter_experiments(slug, current):
            assert not same_effective_parameters(slug, item["new_parameters"], current), item["experiment_name"]


def test_the_settings_the_audit_found_equal_to_the_baseline_are_gone():
    assert _names("moving_average_crossover", {"short_window": 20, "long_window": 50}) == ["MA 10/30", "MA 50/200"]
    # The seeded MACD row has no parameters: 12/26/9 are the class defaults.
    assert _names("macd_momentum", {}) == ["MACD 8/21/5", "MACD 16/35/9"]
    assert _names("macd_momentum", {"market_gate_sma": 50}) == ["MACD 8/21/5", "MACD 16/35/9"]
    # Once proposals keep the gate, the "current values" setting of a gated row is the baseline too.
    gated = {"buy_threshold": 30, "sell_threshold": 70, "regime_gate": "range"}
    assert _names("rsi_mean_reversion", gated) == ["RSI buy 25 sell 60", "RSI buy 35 sell 65"]
    # A row moved off the defaults gets the default back as a real experiment.
    assert "MA 20/50" in _names("moving_average_crossover", {"short_window": 10, "long_window": 30})


@pytest.mark.parametrize("slug", ["ensemble", "market_hedge", "sector_reversal", "news_tone", "rule_abc123"])
def test_a_strategy_with_no_grid_has_no_proposal(slug):
    # It used to get "Tighten risk filter": ``min_confidence``, which no strategy and no backtest reads.
    assert propose_parameter_experiments(slug, {"anything": 1}) == []
    assert all("min_confidence" not in item["new_parameters"]
               for grid_slug in GRID_SLUGS for item in propose_parameter_experiments(grid_slug, {}))


def test_the_older_trend_window_name_counts_as_the_trend_filter():
    row = {"entry_threshold": 10, "trend_window": 100}
    assert effective_parameters("rsi2_pullback", row)["trend_filter_sma"] == 100
    assert "RSI(2) entry 10 trend SMA 100" not in _names("rsi2_pullback", row)
    assert "RSI(2) entry 10 trend SMA 100" in _names("rsi2_pullback", {"entry_threshold": 10})


@pytest.mark.parametrize("slug", GRID_SLUGS)
def test_the_defaults_table_matches_the_strategy_classes(slug):
    """``PARAMETER_DEFAULTS`` repeats what each class falls back to; a drift would hide or invent a no-op."""
    source = inspect.getsource(STRATEGY_REGISTRY[slug])
    for key, default in PARAMETER_DEFAULTS[slug].items():
        if (slug, key) == ("rsi2_pullback", "trend_filter_sma"):
            assert default == RSI2_DEFAULT_TREND_FILTER_SMA
            continue
        literals = re.findall(rf'parameters\.get\("{key}",\s*([-\d.]+)\)', source)
        assert literals, f"{slug} no longer reads {key}"
        assert {ast.literal_eval(value) for value in literals} == {default}, (slug, key)
