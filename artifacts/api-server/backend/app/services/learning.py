from __future__ import annotations

# What each strategy uses when its row leaves a grid key out (the defaults in
# ``strategies/technical.py`` and ``strategies/short_term_reversion.py``;
# ``tests/test_experiment_proposals.py`` checks them against the classes).  A
# proposal is compared with the baseline on these effective values, so "MACD
# 12/26/9" on a row with no parameters is seen as the baseline it is.
PARAMETER_DEFAULTS: dict[str, dict] = {
    "moving_average_crossover": {"short_window": 20, "long_window": 50},
    "rsi_mean_reversion": {"buy_threshold": 30, "sell_threshold": 70},
    "macd_momentum": {"fast_span": 12, "slow_span": 26, "signal_span": 9},
    "model_predictive_long": {"min_probability_up": 0.56, "min_expected_return": 0.003},
    "bollinger_mean_reversion": {"window": 20, "std_dev": 2.0, "rsi_buy": 35},
    "channel_breakout": {"lookback": 55, "volume_window": 20},
    "trend_pullback": {"fast_ema": 20, "slow_ema": 100, "rsi_pullback": 58},
    "rsi2_pullback": {"entry_threshold": 10, "trend_filter_sma": 200},
    "ibs_mean_reversion": {"entry_threshold": 0.2, "exit_threshold": 0.8},
}

# (experiment name, hypothesis, the keys each setting changes).  Every setting
# is merged into the current parameters: the row's gates (``regime_gate``,
# ``vix_gate``, ``market_gate_sma``), exits and symbol scope stay as they
# trade, so the experiment tests the named change and nothing else.
_GRID: dict[str, tuple[str, str, tuple[dict, ...]]] = {
    "moving_average_crossover": (
        "MA {short_window}/{long_window}",
        "Different trend windows may reduce whipsaw losses while preserving upside capture.",
        tuple({"short_window": short, "long_window": long} for short, long in [(10, 30), (20, 50), (50, 200)]),
    ),
    "rsi_mean_reversion": (
        "RSI buy {buy_threshold} sell {sell_threshold}",
        "Adjusted RSI thresholds may improve entries in sideways regimes.",
        tuple({"buy_threshold": buy, "sell_threshold": sell} for buy, sell in [(25, 60), (30, 70), (35, 65)]),
    ),
    "macd_momentum": (
        "MACD {fast_span}/{slow_span}/{signal_span}",
        "Alternative MACD spans may reduce lag or avoid noisy momentum flips.",
        tuple({"fast_span": fast, "slow_span": slow, "signal_span": signal}
              for fast, slow, signal in [(8, 21, 5), (12, 26, 9), (16, 35, 9)]),
    ),
    "model_predictive_long": (
        "Predictive gate {min_probability_up:.2f}/{min_expected_return:.3f}",
        "Changing model probability and expected-return gates may improve paper entries without overriding "
        "negative evidence.",
        tuple({"min_probability_up": prob, "min_expected_return": ret}
              for prob, ret in [(0.54, 0.002), (0.56, 0.003), (0.60, 0.004)]),
    ),
    "bollinger_mean_reversion": (
        "Bollinger {window}/{std_dev} RSI {rsi_buy}",
        "Band width and RSI confirmation changes may reduce false mean-reversion entries.",
        tuple({"window": window, "std_dev": std_dev, "rsi_buy": rsi_buy}
              for window, std_dev, rsi_buy in [(20, 2.0, 35), (30, 2.0, 32), (20, 2.5, 30)]),
    ),
    "channel_breakout": (
        "Channel {lookback} volume {volume_window}",
        "Different breakout lookbacks and volume filters may improve trend-confirmation quality.",
        tuple({"lookback": lookback, "volume_window": volume_window}
              for lookback, volume_window in [(40, 20), (55, 20), (80, 30)]),
    ),
    "trend_pullback": (
        "Pullback EMA {fast_ema}/{slow_ema} RSI {rsi_pullback}",
        "Trend and pullback thresholds may improve entries after temporary weakness in an uptrend.",
        tuple({"fast_ema": fast, "slow_ema": slow, "rsi_pullback": rsi_pullback}
              for fast, slow, rsi_pullback in [(15, 80, 45), (20, 100, 50), (30, 120, 48)]),
    ),
    "rsi2_pullback": (
        "RSI(2) entry {entry_threshold} trend SMA {trend_filter_sma}",
        "A deeper oversold entry or a different trend filter may avoid pullbacks that keep falling.",
        tuple({"entry_threshold": threshold, "trend_filter_sma": trend}
              for threshold, trend in [(5, 200), (10, 100), (15, 200)]),
    ),
    "ibs_mean_reversion": (
        "IBS entry {entry_threshold} exit {exit_threshold}",
        "Stricter IBS entries or earlier IBS exits may cut losses from weak closes that do not revert.",
        tuple({"entry_threshold": entry, "exit_threshold": exit_}
              for entry, exit_ in [(0.05, 0.8), (0.1, 0.6), (0.2, 0.8)]),
    ),
}


def effective_parameters(strategy_slug: str, parameters: dict | None) -> dict:
    """``parameters`` with the strategy's defaults filled in for the grid keys it leaves out."""
    effective = dict(PARAMETER_DEFAULTS.get(strategy_slug, {})) | dict(parameters or {})
    if "trend_filter_sma" not in (parameters or {}) and "trend_window" in effective:
        # The short-term reversion strategies read ``trend_window`` as an older name for the same key.
        effective["trend_filter_sma"] = effective["trend_window"]
    return effective


def same_effective_parameters(strategy_slug: str, first: dict | None, second: dict | None) -> bool:
    """True when two parameter sets make the strategy behave identically (so one is not a test of the other)."""
    return effective_parameters(strategy_slug, first) == effective_parameters(strategy_slug, second)


def propose_parameter_experiments(strategy_slug: str, current_parameters: dict) -> list[dict]:
    """The grid settings for a strategy that differ from what it runs now.

    A setting equal to the current effective parameters is left out: its
    backtest is the baseline's, so the comparison says nothing and the row
    only inflates the count of experiments.  A strategy with no grid (the
    ensemble, the hedge, sector reversal, discovered rules) has no proposal;
    it used to get "Tighten risk filter", which set ``min_confidence``, a key
    neither a strategy nor the backtester reads.
    """
    grid = _GRID.get(strategy_slug)
    if grid is None:
        return []
    name, hypothesis, settings = grid
    current_parameters = dict(current_parameters or {})
    return [
        {
            "experiment_name": name.format(**changes),
            "old_parameters": current_parameters,
            "new_parameters": current_parameters | changes,
            "hypothesis": hypothesis,
            "decision": "queued",
        }
        for changes in settings
        if not same_effective_parameters(strategy_slug, current_parameters | changes, current_parameters)
    ]


# --------------------------------------------------------------- loss focus
# Loss-driven research agenda (app.services.parameter_application): each
# proposal is tagged with the kind of change it makes so the experiments most
# relevant to the dominant cause of recent attributed losses run first.  The
# tags only order proposals; every experiment gate stays unchanged.
LOSS_CAUSE_TAGS = {
    "catastrophe_stop": ("stricter_entry", "slower_trend"),
    "indicator": ("stricter_entry",),
    "protection_lock": ("stricter_entry",),
    "marginal_signal": ("stricter_entry",),
    "time_stop": ("faster_exit", "faster_trend"),
}

_STRICTER_LOWER = {"entry_threshold", "buy_threshold", "rsi_buy", "rsi_pullback"}
_STRICTER_HIGHER = {"min_probability_up", "min_expected_return", "min_confidence", "std_dev", "lookback",
                    "trend_filter_sma"}
_TREND_WINDOWS = {"short_window", "long_window", "fast_span", "slow_span", "fast_ema", "slow_ema", "window"}
_FASTER_EXIT_LOWER = {"exit_threshold", "sell_threshold", "max_holding_sessions", "exit_sma_window"}


def proposal_change_tags(new_parameters: dict, current_parameters: dict) -> list[str]:
    """Classify a proposal's direction relative to the current parameters."""
    tags: set[str] = set()
    for key, value in (new_parameters or {}).items():
        old = (current_parameters or {}).get(key)
        if not isinstance(value, (int, float)) or not isinstance(old, (int, float)) or value == old:
            continue
        if key in _STRICTER_LOWER and value < old:
            tags.add("stricter_entry")
        if key in _STRICTER_HIGHER and value > old:
            tags.add("stricter_entry")
        if key in _TREND_WINDOWS:
            tags.add("slower_trend" if value > old else "faster_trend")
        if key in _FASTER_EXIT_LOWER and value < old:
            tags.add("faster_exit")
    return sorted(tags)


def rank_proposals_for_losses(proposals: list[dict], current_parameters: dict, focus: list[str] | None) -> list[dict]:
    """Stable re-ordering of proposals by relevance to the loss focus.

    ``focus`` lists loss causes in priority order (e.g. ``["catastrophe_stop",
    "marginal_signal"]``).  Proposals identical to the current parameters are
    dropped; with no focus the original order is kept.
    """
    useful = [item for item in proposals if (item.get("new_parameters") or {}) != (current_parameters or {})]
    if not useful:
        useful = list(proposals)
    for item in useful:
        item["change_tags"] = proposal_change_tags(item.get("new_parameters") or {}, current_parameters)
    if not focus:
        return useful
    weights: dict[str, float] = {}
    for rank, cause in enumerate(focus):
        for tag in LOSS_CAUSE_TAGS.get(cause, ()):
            weights[tag] = max(weights.get(tag, 0.0), 1.0 / (rank + 1))

    def score(item: dict) -> float:
        return sum(weights.get(tag, 0.0) for tag in item["change_tags"])

    ranked = sorted(enumerate(useful), key=lambda pair: (-score(pair[1]), pair[0]))
    out = []
    for _index, item in ranked:
        item["loss_focus_score"] = round(score(item), 6)
        out.append(item)
    return out
