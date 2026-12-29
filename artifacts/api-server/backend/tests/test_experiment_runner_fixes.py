"""The six-hourly experiment runner tests the strategy that trades, once per set of bars.

Defects from the audit of 2026-12-28, each with its test here:

* a candidate equal to the baseline was run and stored as an experiment;
* backtests used the default 3% stop / 6% target / 20 days for every
  strategy, whatever exits the strategy declares;
* ``market_gate_sma`` was not simulated, so a gated row was tested ungated;
* the same comparison was run and stored again every batch on the same bars;
* applying a passed candidate replaced the row's parameters with the
  candidate's keys only, and the research lab counted passed experiments by
  a word no decision contains.

No acceptance threshold is involved: the gates in ``backtester.rejection_reasons``
and ``experiments._decision`` are not touched by any of this.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import schema  # noqa: F401  register all tables
from app.db.base import Base
from app.models import Asset, Strategy, StrategyBacktest, StrategyExperiment
from app.schemas.trading import StrategyExperimentRunResponse
from app.services import experiments, research_lab
from app.services.backtester import (
    NO_TAKE_PROFIT_PCT, BacktestConfig, rejection_reasons, run_backtest, strategy_backtest_config,
)
from app.services.strategies.base import BaseStrategy, StrategySignalResult, prepared_signals
from app.services.strategies.market_gate import MarketGatedStrategy
from app.services.strategies.registry import STRATEGY_REGISTRY, get_strategy
from app.services.trusted_data import UntrustedMarketData
from app.tasks import jobs

RULE = {"rule": {"entry": [{"f": "ret_5", "op": "<", "v": -0.05}], "exit": [{"f": "dist_sma_5", "op": ">", "v": 0}]}}


def _prices(rows=420, *, seed=3, drift=0.0003, end="2026-12-24"):
    """Deterministic daily bars ending on ``end`` (float OHLCV, ISO date strings)."""
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(drift, 0.012, rows)))
    open_ = np.concatenate([[100.0], close[:-1]]) * (1 + rng.normal(0, 0.003, rows))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.004, rows)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.004, rows)))
    dates = pd.bdate_range(end=end, periods=rows).strftime("%Y-%m-%d")
    return pd.DataFrame({"date": dates, "open": open_, "high": high, "low": low, "close": close,
                         "volume": np.full(rows, 1_000_000.0)})


def _spy(closes, end="2026-12-24"):
    dates = pd.bdate_range(end=end, periods=len(closes)).strftime("%Y-%m-%d")
    return pd.DataFrame({"date": dates, "close": np.asarray(closes, dtype=float)})


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _row(db, slug, parameters, status="shadow"):
    db.add(Strategy(name=slug, strategy_type=slug, parameters=parameters, is_active=True, current_status=status))
    db.commit()


def _result(score=0.2):
    return {"score": score, "rejected": True, "rejection_reasons": ["Fewer than 30 historical trades."],
            "number_of_trades": 12, "max_drawdown": 0.05, "total_return": 0.01, "annualized_return": 0.01,
            "sharpe_ratio": 0.4, "sortino_ratio": 0.4, "win_rate": 0.5, "profit_factor": 1.2, "excess_return": {},
            "beats_baselines": {}, "equity_curve": [{"date": "2025-06-02"}, {"date": "2026-12-24"}],
            "statistics": {"sharpe_per_period": 0.02, "observations": 300, "skewness": 0.0, "kurtosis": 3.0}}


class _Run:
    """``run_strategy_experiments`` on stored test bars, with the backtest replaced by a recorder."""

    def __init__(self, db, *, prices=None, benchmark=None, proposals=None):
        self.db, self.prices, self.benchmark, self.proposals = db, prices if prices is not None else _prices(), benchmark, proposals
        self.calls: list[SimpleNamespace] = []
        self.history_calls: list[str] = []

    def _history(self, _db, symbol, *_args, **_kwargs):
        self.history_calls.append(symbol)
        if symbol == "SPY" and self.benchmark is not None:
            if isinstance(self.benchmark, Exception):
                raise self.benchmark
            return self.benchmark, "test"
        return self.prices, "test"

    def _backtest(self, symbol, slug, frame, config, parameters, **kwargs):
        self.calls.append(SimpleNamespace(symbol=symbol, slug=slug, frame=frame, config=config,
                                          parameters=dict(parameters), **kwargs))
        return _result()

    def __call__(self, symbol, slug, **kwargs):
        patches = [patch.object(experiments, "trusted_history", side_effect=self._history),
                   patch("app.services.backtester.run_backtest", side_effect=self._backtest)]
        if self.proposals is not None:
            patches.append(patch.object(experiments, "propose_parameter_experiments", return_value=self.proposals))
        for item in patches:
            item.start()
        try:
            return experiments.run_strategy_experiments(self.db, symbol=symbol, strategy_slug=slug, **kwargs)
        finally:
            for item in patches:
                item.stop()


def _counts(db):
    return db.query(StrategyExperiment).count(), db.query(StrategyBacktest).count()


# ------------------------------------------------------------ no-op candidates

def test_a_candidate_equal_to_the_baseline_writes_no_row(db):
    current = {"short_window": 20, "long_window": 50, "regime_gate": "range"}
    _row(db, "moving_average_crossover", current)
    run = _Run(db, proposals=[
        {"experiment_name": "the same again", "new_parameters": dict(current), "hypothesis": "h"},
        {"experiment_name": "the defaults spelled out", "new_parameters": current | {"short_window": 20.0}, "hypothesis": "h"},
        {"experiment_name": "a real change", "new_parameters": current | {"short_window": 10}, "hypothesis": "h"},
    ])
    outcome = run("AAPL", "moving_average_crossover")
    assert [row.experiment_name for row in outcome["experiments"]] == ["a real change"]
    assert _counts(db) == (1, 2)  # one experiment; its backtest and the baseline's
    assert [call.parameters for call in run.calls] == [current, current | {"short_window": 10}]


def test_the_grid_runs_only_settings_that_differ_from_the_row(db):
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
    outcome = _Run(db)("AAPL", "moving_average_crossover")
    assert sorted(row.experiment_name for row in outcome["experiments"]) == ["MA 10/30", "MA 50/200"]


def test_a_batch_scope_with_nothing_to_test_reads_no_prices_and_writes_nothing(db):
    _row(db, "ensemble", {})
    run = _Run(db)
    outcome = run("AAPL", "ensemble", skip_repeats=True)
    assert outcome["experiments"] == [] and outcome["skipped"] == "no proposal differs from the current parameters"
    assert run.history_calls == [] and run.calls == [] and _counts(db) == (0, 0)


def test_an_explicit_run_with_nothing_to_test_still_answers_with_the_baseline(db):
    _row(db, "ensemble", {})
    outcome = _Run(db)("AAPL", "ensemble")
    assert _counts(db) == (0, 1)
    answer = StrategyExperimentRunResponse.model_validate(outcome)
    assert answer.experiments == [] and answer.baseline_backtest_id == db.query(StrategyBacktest).one().id


# --------------------------------------------------------------------- exits

@pytest.mark.parametrize("slug,parameters,expected", [
    ("moving_average_crossover", {}, (0.03, 0.06, 20)),
    ("bollinger_mean_reversion", {"regime_gate": "range"}, (0.03, 0.06, 20)),
    ("rsi2_pullback", {}, (0.10, NO_TAKE_PROFIT_PCT, 10)),
    ("rsi2_pullback", {"market_gate_sma": 50, "vix_gate": "above"}, (0.10, NO_TAKE_PROFIT_PCT, 10)),
    ("ibs_mean_reversion", {"stop_loss_pct": 0.08, "max_holding_sessions": 5}, (0.08, NO_TAKE_PROFIT_PCT, 5)),
    ("ibs_mean_reversion", {"take_profit_pct": 0.04}, (0.10, 0.04, 10)),
    ("sector_reversal", {}, (0.10, NO_TAKE_PROFIT_PCT, 10)),
    ("rule_abc", RULE, (0.10, NO_TAKE_PROFIT_PCT, 10)),
    ("market_hedge", {}, (0.10, NO_TAKE_PROFIT_PCT, 250)),
])
def test_the_backtest_config_carries_the_exits_the_strategy_declares(slug, parameters, expected):
    config = strategy_backtest_config(slug, parameters)
    assert (config.stop_loss_pct, config.take_profit_pct, config.max_holding_days) == expected
    policy = get_strategy(slug, parameters).exit_policy()
    assert policy.stop_loss_pct == expected[0] and policy.max_holding_sessions == expected[2]


def test_the_backtest_config_keeps_the_callers_costs():
    base = BacktestConfig(fees_bps=7, slippage_bps=9, cost_multiplier=1.5)
    config = strategy_backtest_config("ibs_mean_reversion", {}, base)
    assert (config.fees_bps, config.slippage_bps, config.cost_multiplier) == (7, 9, 1.5)
    assert base.stop_loss_pct == 0.03  # the caller's object is not changed


def test_an_ibs_backtest_exits_as_ibs_trades(db):
    prices = _prices(seed=11)
    parameters = {"entry_threshold": 0.2, "exit_threshold": 0.8}
    traded = run_backtest("SPY", "ibs_mean_reversion", prices, strategy_backtest_config("ibs_mean_reversion", parameters),
                          parameters)
    bracket = run_backtest("SPY", "ibs_mean_reversion", prices, BacktestConfig(), parameters)
    position = {day: index for index, day in enumerate(prices["date"])}
    assert traded["number_of_trades"] > 5
    assert not any(trade["exit_reason"].startswith("take_profit") for trade in traded["trades"])
    assert max(position[trade["exit_date"]] - position[trade["entry_date"]] for trade in traded["trades"]) <= 10
    # A 10% stop sizes each position at a tenth of the cash, the 3% bracket at a third: not the same test.
    assert traded["trades"][0]["quantity"] < bracket["trades"][0]["quantity"] / 3


def test_the_runner_backtests_each_parameter_set_with_its_own_exits(db):
    current = {"entry_threshold": 10, "trend_filter_sma": 200, "stop_loss_pct": 0.10, "take_profit_pct": 0,
               "max_holding_sessions": 10}
    _row(db, "rsi2_pullback", current)
    run = _Run(db, proposals=[
        {"experiment_name": "deeper entry", "new_parameters": current | {"entry_threshold": 5}, "hypothesis": "h"},
        {"experiment_name": "shorter hold", "new_parameters": current | {"max_holding_sessions": 5}, "hypothesis": "h"},
    ])
    outcome = run("SPY", "rsi2_pullback")
    exits = [(call.config.stop_loss_pct, call.config.take_profit_pct, call.config.max_holding_days) for call in run.calls]
    assert exits == [(0.10, NO_TAKE_PROFIT_PCT, 10), (0.10, NO_TAKE_PROFIT_PCT, 10), (0.10, NO_TAKE_PROFIT_PCT, 5)]
    stored = {row.experiment_name: row.paper_result_summary["backtest_exits"] for row in outcome["experiments"]}
    assert stored["shorter hold"]["baseline"]["max_holding_days"] == 10
    assert stored["shorter hold"]["candidate"]["max_holding_days"] == 5
    assert stored["deeper entry"]["candidate"] == {"stop_loss_pct": 0.10, "take_profit_pct": None,  # no target
                                                   "max_holding_days": 10}


# --------------------------------------------------------------- market gate

class _AlwaysBuy(BaseStrategy):
    name, slug = "Always buy", "always_buy"

    def generate_signal(self, symbol, data):
        return StrategySignalResult("BUY", 0.7, 0.3, 0.9, "buy", {})


def _rise_then_fall(rows=420):
    half = rows // 2
    return np.concatenate([np.linspace(100, 200, half), np.linspace(200, 100, rows - half)])


def test_the_gate_withholds_a_buy_while_spy_is_at_or_below_its_average():
    spy = _spy(_rise_then_fall(60))
    gated = MarketGatedStrategy(_AlwaysBuy(), 10, spy)
    days = list(spy["date"])

    def signal(day):
        return gated.generate_signal("AAPL", pd.DataFrame({"date": [day], "close": [1.0]}))

    rising, falling = signal(days[25]), signal(days[45])
    assert rising.action == "BUY" and rising.features["market_gate"]["allowed"] is True
    assert falling.action == "HOLD" and falling.features["gated_action"] == "BUY"
    assert falling.features["market_gate"]["bar"] == days[45] and "Market gate" in falling.reason
    assert signal(days[5]).action == "HOLD"  # fewer than 10 SPY bars: fail closed
    # A weekend bar date reads the last SPY bar before it, never a later one.
    saturday = (pd.Timestamp(days[25]) + pd.offsets.Week(weekday=5)).strftime("%Y-%m-%d")
    assert signal(saturday).features["market_gate"]["bar"] < saturday


def test_no_spy_history_fails_closed_and_sells_pass():
    class _Sell(_AlwaysBuy):
        def generate_signal(self, symbol, data):
            return StrategySignalResult("SELL", 0.3, 0.7, 0.9, "sell", {})

    frame = pd.DataFrame({"date": ["2026-12-01"], "close": [1.0]})
    for empty in (pd.DataFrame(), pd.DataFrame({"date": [], "close": []})):
        assert MarketGatedStrategy(_AlwaysBuy(), 10, empty).generate_signal("AAPL", frame).action == "HOLD"
        assert MarketGatedStrategy(_Sell(), 10, empty).generate_signal("AAPL", frame).action == "SELL"


def test_only_a_backtest_wraps_the_strategy_and_only_a_gated_row():
    spy = _spy(_rise_then_fall(120))
    assert isinstance(get_strategy("macd_momentum", {"market_gate_sma": 50}, market_prices=spy), MarketGatedStrategy)
    # Paper trading applies the gate in the entry protections: the strategy it gets is as before.
    assert not isinstance(get_strategy("macd_momentum", {"market_gate_sma": 50}), MarketGatedStrategy)
    for parameters in ({}, {"market_gate_sma": 0}, {"market_gate_sma": "off"}):
        assert not isinstance(get_strategy("macd_momentum", parameters, market_prices=spy), MarketGatedStrategy)
    assert get_strategy("rsi2_pullback", {"market_gate_sma": 50}, market_prices=spy).exit_policy().stop_loss_pct == 0.10


def test_prepared_signals_behind_the_gate_equal_the_signal_on_each_prefix():
    prices = _prices(260, seed=5, drift=0.001)
    spy = _spy(_rise_then_fall(260))
    strategy = get_strategy("macd_momentum", {"market_gate_sma": 20}, market_prices=spy)
    prepared = prepared_signals(strategy, "AAPL", prices)
    assert prepared is not None
    actions = set()
    for rows in range(61, 260, 3):
        expected = strategy.generate_signal("AAPL", prices.iloc[:rows])
        assert prepared(rows) == expected, rows
        actions.add((expected.action, expected.features.get("gated_action")))
    assert ("BUY", None) in actions and ("HOLD", "BUY") in actions  # both sides of the gate were compared


def test_a_gated_backtest_takes_no_entry_while_the_market_is_below_its_average(monkeypatch):
    monkeypatch.setitem(STRATEGY_REGISTRY, "always_buy", _AlwaysBuy)
    prices = _prices(seed=7)
    spy = _spy(_rise_then_fall(len(prices)))
    config = BacktestConfig(max_holding_days=3, stop_loss_pct=0.5, take_profit_pct=5.0)
    turn = prices["date"].iloc[len(prices) // 2 + 20]  # 20 bars past the top: SPY is under its 20-day average
    ungated = run_backtest("AAPL", "always_buy", prices, config, {"market_gate_sma": 20})
    gated = run_backtest("AAPL", "always_buy", prices, config, {"market_gate_sma": 20}, market_prices=spy)
    closed = run_backtest("AAPL", "always_buy", prices, config, {"market_gate_sma": 20}, market_prices=spy.iloc[0:0])
    assert any(trade["entry_date"] > turn for trade in ungated["trades"])
    assert gated["trades"] and all(trade["entry_date"] <= turn for trade in gated["trades"])
    assert closed["number_of_trades"] == 0
    # A row without the key is the same backtest with or without SPY bars.
    plain = run_backtest("AAPL", "always_buy", prices, config, {}, market_prices=spy)
    assert plain["trades"] == ungated["trades"]


def test_the_runner_gives_a_gated_row_the_spy_bars_and_an_ungated_row_none(db):
    benchmark = _spy(_rise_then_fall(420))
    _row(db, "macd_momentum", {"market_gate_sma": 50})
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})

    gated = _Run(db, benchmark=benchmark)
    gated("AAPL", "macd_momentum")
    assert gated.calls and all(call.market_prices is benchmark for call in gated.calls)
    assert all(call.parameters["market_gate_sma"] == 50 for call in gated.calls)

    on_spy = _Run(db)  # SPY is its own market: no second load of the same bars
    on_spy("SPY", "macd_momentum")
    assert on_spy.history_calls == ["SPY"]
    assert on_spy.calls and all(call.market_prices is on_spy.prices for call in on_spy.calls)

    without = _Run(db, benchmark=UntrustedMarketData("SPY history is stale"))
    outcome = without("AAPL", "macd_momentum")
    assert all(call.market_prices is not None and call.market_prices.empty for call in without.calls)
    assert all(row.paper_result_summary["backtest_exits"]["market_gate_applied"] for row in outcome["experiments"])

    ungated = _Run(db, benchmark=benchmark)
    ungated("AAPL", "moving_average_crossover")
    assert all(call.market_prices is None for call in ungated.calls)


# -------------------------------------------------------------------- memory

def test_a_second_run_on_the_same_bars_writes_nothing(db):
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
    run = _Run(db)
    first = run("AAPL", "moving_average_crossover", skip_repeats=True)
    assert len(first["experiments"]) == 2 and _counts(db) == (2, 3)
    stored = first["experiments"][0].paper_result_summary["run_key"]
    assert stored["last_bar"] == "2026-12-24" and len(stored["parameter_hash"]) == 64

    backtests = len(run.calls)
    second = run("AAPL", "moving_average_crossover", skip_repeats=True)
    assert second["experiments"] == [] and second["skipped"] == "already tested on bars ending 2026-12-24"
    assert second["baseline_backtest_id"] is None
    assert _counts(db) == (2, 3) and len(run.calls) == backtests  # no row, and no backtest was computed


def test_new_bars_another_symbol_or_changed_parameters_are_tested_again(db):
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
    run = _Run(db)
    run("AAPL", "moving_average_crossover", skip_repeats=True)
    assert len(run("MSFT", "moving_average_crossover", skip_repeats=True)["experiments"]) == 2
    next_day = _Run(db, prices=_prices(end="2026-12-28"))
    assert len(next_day("AAPL", "moving_average_crossover", skip_repeats=True)["experiments"]) == 2
    assert next_day("AAPL", "moving_average_crossover", skip_repeats=True)["experiments"] == []

    row = db.query(Strategy).one()
    row.parameters = {"short_window": 20, "long_window": 50, "regime_gate": "range"}
    db.commit()
    assert len(next_day("AAPL", "moving_average_crossover", skip_repeats=True)["experiments"]) == 2
    assert _counts(db) == (8, 12)


def test_an_explicit_run_is_never_skipped_and_old_rows_do_not_count(db):
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
    run = _Run(db)
    run("AAPL", "moving_average_crossover", skip_repeats=True)
    assert len(run("AAPL", "moving_average_crossover")["experiments"]) == 2  # a person asked for it

    db.query(StrategyExperiment).delete()
    # A row from before this change: same strategy, symbol and day, but no run key (and other exits).
    db.add(StrategyExperiment(strategy_id=db.query(Strategy).one().id, experiment_name="MA 10/30",
                              new_parameters={"short_window": 10, "long_window": 30}, decision="rejected",
                              paper_result_summary={"symbol": "AAPL"}))
    db.commit()
    assert len(run("AAPL", "moving_average_crossover", skip_repeats=True)["experiments"]) == 2


def test_only_the_missing_comparison_is_stored_and_every_trial_is_still_counted(db):
    current = {"short_window": 20, "long_window": 50}
    _row(db, "moving_average_crossover", current)
    one = [{"experiment_name": "ten", "new_parameters": current | {"short_window": 10}, "hypothesis": "h"}]
    two = one + [{"experiment_name": "five", "new_parameters": current | {"short_window": 5}, "hypothesis": "h"}]
    _Run(db, proposals=one)("AAPL", "moving_average_crossover", skip_repeats=True)
    outcome = _Run(db, proposals=two)("AAPL", "moving_average_crossover", skip_repeats=True)
    assert [row.experiment_name for row in outcome["experiments"]] == ["five"]
    assert outcome["experiments"][0].paper_result_summary["multiple_testing"]["in_sample"]["trials"] == 3
    assert db.query(StrategyExperiment).count() == 2


def test_bars_without_a_readable_date_are_run_not_guessed(db):
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
    run = _Run(db, prices=pd.DataFrame({"date": [f"d{index}" for index in range(420)]}))
    for _ in range(2):
        outcome = run("AAPL", "moving_average_crossover", skip_repeats=True)
        assert len(outcome["experiments"]) == 2
        assert outcome["experiments"][0].paper_result_summary["run_key"]["last_bar"] is None


def test_the_run_key_separates_what_is_compared():
    key = experiments.experiment_run_key
    base, candidate = {"short_window": 20}, {"short_window": 10}
    assert key("moving_average_crossover", base, candidate) == key("moving_average_crossover", dict(base), dict(candidate))
    others = {key("moving_average_crossover", base, {"short_window": 5}),
              key("moving_average_crossover", base | {"regime_gate": "range"}, candidate),
              key("macd_momentum", base, candidate),
              key("moving_average_crossover", base, candidate, promotion_validation=True)}
    assert len(others) == 4 and key("moving_average_crossover", base, candidate) not in others


@pytest.mark.postgres
def test_a_second_run_on_the_same_bars_writes_nothing_on_postgres(postgres_schema):
    with Session(postgres_schema.engine) as db:
        _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
        run = _Run(db)
        assert len(run("AAPL", "moving_average_crossover", skip_repeats=True)["experiments"]) == 2
        assert run("AAPL", "moving_average_crossover", skip_repeats=True)["experiments"] == []
        assert len(run("MSFT", "moving_average_crossover", skip_repeats=True)["experiments"]) == 2
        assert _counts(db) == (4, 6)


def test_the_scope_job_asks_for_no_repeats_and_reports_a_skip(db):
    _row(db, "moving_average_crossover", {"short_window": 20, "long_window": 50})
    db.add(Asset(symbol="AAPL", name="x", asset_type="stock", is_active=True))
    db.commit()
    run = _Run(db)

    def job():
        with patch.object(jobs, "_run_job", lambda _name, work: work(db)), \
                patch.object(experiments, "trusted_history", side_effect=run._history), \
                patch("app.services.backtester.run_backtest", side_effect=run._backtest):
            return jobs.strategy_learning_scope_job.run("AAPL", "moving_average_crossover")

    first, second = job(), job()
    assert len(first["experiments"]) == 2 and first["skipped"] is None
    assert second["status"] == "complete" and second["experiments"] == []
    assert second["skipped"] == "already tested on bars ending 2026-12-24"
    assert _counts(db) == (2, 3)


# ------------------------------------------------- applying a passed candidate

def test_applying_a_passed_candidate_keeps_the_rows_other_keys(db):
    current = {"short_window": 20, "long_window": 50, "regime_gate": "range", "market_gate_sma": 50,
               "symbol_scope": ["SPY", "QQQ"]}
    _row(db, "moving_average_crossover", current)
    # A candidate that names only what it changes, as the grid used to write them.
    run = _Run(db, proposals=[{"experiment_name": "ten", "new_parameters": {"short_window": 10, "long_window": 30},
                               "hypothesis": "h"}])
    with patch.object(experiments, "_decision", return_value=("promoted", "passed")):
        outcome = run("AAPL", "moving_average_crossover", apply_promotions=True)
    expected = current | {"short_window": 10, "long_window": 30}
    assert db.query(Strategy).one().parameters == expected
    assert outcome["applied_parameters"] == expected


def test_a_grid_candidate_is_backtested_and_applied_behind_the_rows_gates(db):
    current = {"buy_threshold": 30, "sell_threshold": 70, "regime_gate": "range", "vix_gate": "below", "vix_level": 20}
    _row(db, "rsi_mean_reversion", current)
    run = _Run(db)
    with patch.object(experiments, "_decision", return_value=("promoted", "passed")):
        run("AAPL", "rsi_mean_reversion", apply_promotions=True)
    assert all(call.parameters["regime_gate"] == "range" and call.parameters["vix_gate"] == "below" for call in run.calls)
    applied = db.query(Strategy).one().parameters
    assert {key: applied[key] for key in ("regime_gate", "vix_gate", "vix_level")} == {
        "regime_gate": "range", "vix_gate": "below", "vix_level": 20}
    assert (applied["buy_threshold"], applied["sell_threshold"]) in {(25, 60), (35, 65)}


def test_research_runs_still_never_apply_or_pass_a_candidate(db):
    current = {"short_window": 20, "long_window": 50}
    _row(db, "moving_average_crossover", current)
    with patch.object(experiments, "_decision", return_value=("promoted", "passed")):
        outcome = _Run(db)("AAPL", "moving_average_crossover", skip_repeats=True)
    assert {row.decision for row in outcome["experiments"]} == {"needs_more_data"}
    assert outcome["applied_parameters"] is None and db.query(Strategy).one().parameters == current


# ------------------------------------------------------------ the gates stand

def test_the_acceptance_gates_are_the_ones_they_were():
    passing = {"max_drawdown": 0.20, "number_of_trades": 30, "profit_factor": 1.1, "win_rate": 0.45, "score": 0.15}
    assert rejection_reasons(passing) == []
    for key, value, reason in (("max_drawdown", 0.2001, "Max drawdown exceeds 20%."),
                               ("number_of_trades", 29, "Fewer than 30 historical trades."),
                               ("profit_factor", 1.09, "Profit factor below 1.1."),
                               ("win_rate", 0.449, "Win rate below 45%."),
                               ("score", 0.149, "Strategy score below minimum threshold.")):
        assert rejection_reasons(passing | {key: value}) == [reason]
    assert experiments.MIN_VALIDATION_DEFLATED_SHARPE == 0.95


# ------------------------------------------------------------- research lab

def test_the_research_lab_counts_passed_experiments(db):
    for decision in ("promoted", "rejected", "rejected", "needs_more_data"):
        db.add(StrategyExperiment(experiment_name=decision, decision=decision))
    db.commit()
    reading = research_lab._experiments(db, datetime.now(timezone.utc) - timedelta(days=1))
    assert reading["completed"] == 4 and reading["decisions"]["rejected"] == 2
    assert reading["adopted"] == 1  # was 0 whatever the rows said: no decision contains "adopt"
