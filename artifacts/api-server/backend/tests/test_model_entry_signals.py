"""A backtest of the model strategy fits only what could lead to a buy, and its result does not change."""
import numpy as np
import pandas as pd
import pytest

from app.services import backtester, probabilistic_model
from app.services.backtester import run_backtest
from app.services.strategies import model_prediction_cache as cache, vix_gate
from app.services.strategies.base import prepared_buys
from app.services.strategies.registry import get_strategy

SLUG = "model_predictive_long"


@pytest.fixture(autouse=True)
def no_cache(monkeypatch):
    def gone():
        raise ConnectionError

    monkeypatch.setattr(cache, "_client", gone)
    monkeypatch.setattr(cache, "_local", type(cache._local)())


@pytest.fixture()
def fits(monkeypatch):
    counted, real = [], probabilistic_model._fit_predict_probability

    def fit(train_x, *args, **kwargs):
        counted.append(len(train_x))
        return real(train_x, *args, **kwargs)

    monkeypatch.setattr(probabilistic_model, "_fit_predict_probability", fit)
    return counted


def _prices(seed, rows=168, drift=0.0005):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(drift, 0.02, rows)))
    return pd.DataFrame({"date": [str(d.date()) for d in pd.bdate_range("2025-01-01", periods=rows)],
                         "open": close * np.exp(rng.normal(0, 0.004, rows)), "high": close * 1.01, "low": close * 0.99,
                         "close": close, "volume": rng.integers(1000, 9000, rows).astype(float)})


def _gap(prices):  # a missing volume blanks that bar's feature, and the one 20 bars later
    prices.loc[150, "volume"] = np.nan
    return prices


@pytest.mark.parametrize("parameters", [{}, {"min_probability_up": 0.5, "min_expected_return": -1.0}])
@pytest.mark.parametrize("prices", [_prices(3), _prices(4, drift=0.004), _prices(5, drift=-0.004), _gap(_prices(6))],
                         ids=["flat", "rising", "falling", "gap"])
def test_the_backtest_is_the_same_with_fewer_fits(monkeypatch, fits, prices, parameters):
    with monkeypatch.context() as patch:
        patch.setattr(backtester, "prepared_buys", lambda *_: None)  # every bar through generate_signal
        slow = run_backtest("TEST", SLUG, prices, parameters=parameters)
    every_fit = len(fits)
    fits.clear()
    assert run_backtest("TEST", SLUG, prices, parameters=parameters) == slow
    assert len(fits) <= every_fit if parameters else len(fits) < every_fit


def test_every_buy_and_only_those(fits):
    prices, strategy = _prices(4, drift=0.004), get_strategy(SLUG)
    entry = prepared_buys(strategy, "TEST", prices)
    buys = 0
    for rows in range(141, len(prices) + 1, 2):
        direct = strategy.generate_signal("TEST", prices.iloc[:rows])
        found = entry(rows)
        assert (found.action == "BUY") == (direct.action == "BUY")
        if direct.action == "BUY":
            buys += 1
            assert (found.confidence, found.reason, found.probability_up) == (direct.confidence, direct.reason, direct.probability_up)
    assert buys


def test_a_hedge_only_symbol_is_still_never_bought():
    prices = _prices(4, drift=0.004)
    assert run_backtest("SH", SLUG, prices, parameters={"min_probability_up": 0.0, "min_expected_return": -1.0})["trades"] == []


@pytest.mark.parametrize("change", ["unsorted", "text volume"])
def test_prices_a_prefix_could_read_differently_take_the_old_way(change, fits):
    prices = _prices(3)
    if change == "unsorted":
        prices = prices.iloc[::-1].reset_index(drop=True)
    else:
        prices = prices.astype({"volume": str})
    assert probabilistic_model.HistoryModel.of(prices, 40) is None


@pytest.mark.parametrize("slug,parameters", [
    ("rsi_mean_reversion", {"regime_gate": "range"}), ("bollinger_mean_reversion", {"regime_gate": "range"}),
    ("moving_average_crossover", {"regime_gate": "trend_up"}), ("channel_breakout", {"vix_gate": "below", "vix_level": 20}),
    ("moving_average_crossover", {"vix_gate": "not_rising", "regime_gate": "trend_up", "scope": {"f": "rsi_14", "op": ">", "v": 50}}),
])
def test_a_filtered_strategy_is_backtested_the_same_and_its_filter_only_asked_where_it_would_buy(monkeypatch, slug, parameters):
    vix = pd.DataFrame({"date": [str(d.date()) for d in pd.bdate_range("2024-12-01", periods=500)]})
    vix["close"] = 20 + 6 * np.sin(np.arange(500) / 9)
    vix_gate.set_vix_history(vix)
    try:
        traded = 0
        for seed in (0, 3):
            prices = _prices(seed, rows=420)
            with monkeypatch.context() as patch:
                patch.setattr(backtester, "prepared_buys", lambda *_: None)
                slow = run_backtest("TEST", slug, prices, parameters=parameters)
            assert run_backtest("TEST", slug, prices, parameters=parameters) == slow
            traded += slow["number_of_trades"]
        assert traded
        strategy = get_strategy(slug, parameters)
        asked, real = [], type(strategy).generate_signal
        entry = prepared_buys(strategy, "TEST", prices)
        monkeypatch.setattr(type(strategy), "generate_signal", lambda *a: asked.append(1) or real(*a))
        for rows in range(61, 421):
            entry(rows)
        assert 0 < len(asked) < 300  # of 360 bars
    finally:
        vix_gate.set_vix_history(None)
