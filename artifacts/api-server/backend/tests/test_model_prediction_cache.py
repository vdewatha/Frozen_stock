"""Research backtests reuse a model prediction only when a fresh fit would return the same one."""
import json

import numpy as np
import pandas as pd
import pytest

from app.services.backtester import BacktestConfig, run_backtest
from app.services.probabilistic_model import HistoryModel
from app.services.strategies import model_prediction_cache as cache, technical
from app.services.strategies.base import prepared_signals


class FakeRedis:
    def __init__(self):
        self.data, self.ttl, self.down = {}, {}, False

    def _up(self):
        if self.down:
            raise ConnectionError("redis is gone")

    def hgetall(self, key):
        self._up()
        return {k.encode(): v.encode() for k, v in self.data.get(key, {}).items()}

    def pipeline(self, transaction=False):
        return self

    __enter__ = lambda self: self  # noqa: E731
    __exit__ = lambda self, *exc: None  # noqa: E731

    def hset(self, key, field, value):
        self._up()
        self.data.setdefault(key, {})[field] = value

    def expire(self, key, seconds):
        self.ttl[key] = seconds

    def execute(self):
        self._up()


@pytest.fixture()
def store(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(cache, "_client", lambda: fake)
    monkeypatch.setattr(cache, "_local", type(cache._local)())
    return fake


def _prices(rows=175, seed=3):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.02, rows)))
    return pd.DataFrame({"date": [str(d.date()) for d in pd.bdate_range("2025-01-01", periods=rows)], "open": close,
                         "high": close * 1.01, "low": close * 0.99, "close": close,
                         "volume": rng.integers(1000, 9000, rows).astype(float)})


def _count_fits(monkeypatch):
    fits = []
    real = technical.predict_probabilities

    def counted(symbol, prices, *args, **kwargs):
        fits.append(len(prices))
        return real(symbol, prices, *args, **kwargs)

    monkeypatch.setattr(technical, "predict_probabilities", counted)
    monkeypatch.setattr(technical, "_PREDICT_PROBABILITIES", counted)
    one = HistoryModel.probability_up  # what a backtest fits: one horizon of one bar
    monkeypatch.setattr(HistoryModel, "probability_up", lambda self, rows, horizon: fits.append(rows) or one(self, rows, horizon))
    return fits


def _backtest(prices, parameters=None):
    return run_backtest("AAPL", "model_predictive_long", prices, BacktestConfig(), parameters or {})


def test_a_repeated_backtest_fits_nothing_and_returns_the_same_result(store, monkeypatch):
    prices = _prices()
    with monkeypatch.context() as patch:
        patch.setattr(technical, "cached_predictions", lambda *args: None)
        uncached = _backtest(prices)
    fits = _count_fits(monkeypatch)
    first = _backtest(prices)
    assert fits and first == uncached
    fits.clear()
    assert _backtest(prices) == uncached
    cache._local.clear()  # another process: only Redis knows it
    assert _backtest(prices) == uncached
    assert fits == []
    assert set(store.ttl.values()) == {cache.TTL_SECONDS}


def test_other_thresholds_share_the_fits_but_not_the_decision(store, monkeypatch):
    prices = _prices()
    fits = _count_fits(monkeypatch)
    strategy = lambda **p: technical.ModelPredictiveLongStrategy(p)  # noqa: E731
    eager = prepared_signals(strategy(min_probability_up=0.0, min_expected_return=-1.0), "AAPL", prices)(170)
    strict = prepared_signals(strategy(min_probability_up=0.999), "AAPL", prices)(170)
    assert (eager.action, strict.action) == ("BUY", "HOLD") and fits == [170]


@pytest.mark.parametrize("rows", [80, 150, 175])
def test_a_prepared_signal_equals_generate_signal(store, rows):
    prices, strategy = _prices(), technical.ModelPredictiveLongStrategy({})
    direct = strategy.generate_signal("AAPL", prices.iloc[:rows])
    for _ in range(2):  # computed, then read back
        assert prepared_signals(strategy, "AAPL", prices)(rows) == direct
        cache._local.clear()


def test_any_difference_in_the_inputs_is_another_key(monkeypatch):
    prices = _prices()
    keys = {cache.fingerprint(prices, 40), cache.fingerprint(prices, 120), cache.fingerprint(prices.iloc[:-1], 40)}
    for column in ("date", "close", "volume"):
        changed = prices.copy()
        changed.loc[5, column] = "2020-01-01" if column == "date" else np.nextafter(changed.loc[5, column], np.inf)
        keys.add(cache.fingerprint(changed, 40))
    swapped = prices.iloc[[1, 0, *range(2, len(prices))]].reset_index(drop=True)
    keys |= {cache.fingerprint(swapped, 40), cache.fingerprint(prices.astype({"volume": "int64"}), 40)}
    monkeypatch.setattr(cache, "_code_version", lambda: "another model or library")
    keys.add(cache.fingerprint(prices, 40))
    assert None not in keys and len(keys) == 9
    monkeypatch.undo()
    assert cache.fingerprint(prices.copy(), 40) == cache.fingerprint(prices, 40)


def test_redis_down_from_the_start_or_midway_only_costs_time(store, monkeypatch):
    prices, computed = _prices(), []

    def compute(rows):
        computed.append(rows)
        store.down = rows == 101
        return {"predictions": [{"horizon_days": 1, "probability_up": rows / 1000}], "warnings": []}

    predict = cache.cached_predictions(prices, 40, compute)
    assert [predict(rows)["predictions"][0]["probability_up"] for rows in (100, 101, 102)] == [0.1, 0.101, 0.102]
    cache._local.clear()
    store.down = True
    assert cache.cached_predictions(prices, 40, compute)(100)["predictions"][0]["probability_up"] == 0.1
    assert computed == [100, 101, 102, 100]


@pytest.mark.parametrize("damaged", ["", "{", "[]", "null", '{"predictions": 5, "warnings": []}', '{"predictions": []}'])
def test_a_damaged_entry_is_computed_again(store, damaged):
    prices = _prices()
    key = cache.KEY_PREFIX + cache.fingerprint(prices, 40)
    store.data[key] = {"100": damaged}
    good = {"predictions": [], "warnings": ["fresh"]}
    assert cache.cached_predictions(prices, 40, lambda rows: good)(100) == good
    assert json.loads(store.data[key]["100"]) == good


def test_a_caller_cannot_change_what_the_next_one_reads(store):
    predict = cache.cached_predictions(_prices(), 40, lambda rows: {"predictions": [{"a": 1}], "warnings": []})
    predict(100)["predictions"][0]["a"] = 2
    assert predict(100)["predictions"] == [{"a": 1}]


def test_this_process_keeps_only_a_few_histories(store):
    for seed in range(cache.LOCAL_FRAMES + 3):
        cache.cached_predictions(_prices(seed=seed), 40, lambda rows: {})
    assert len(cache._local) == cache.LOCAL_FRAMES


def test_the_paper_decision_path_never_reads_the_cache(store, monkeypatch):
    monkeypatch.setattr(technical, "cached_predictions", lambda *args: pytest.fail("cache used"))
    fits = _count_fits(monkeypatch)
    technical.ModelPredictiveLongStrategy({}).generate_signal("AAPL", _prices())
    assert fits == [175]


def test_a_replaced_model_is_never_answered_from_the_cache(store, monkeypatch):
    monkeypatch.setattr(technical, "predict_probabilities", lambda *a, **k: {"predictions": [], "warnings": []})
    assert prepared_signals(technical.ModelPredictiveLongStrategy({}), "AAPL", _prices()) is None
