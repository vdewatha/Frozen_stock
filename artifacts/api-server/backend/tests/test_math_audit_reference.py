"""Calculation audit: the app's numbers against independent ones, on random and boundary inputs.

``math_reference`` was written from the definitions, not from the app, and is
never imported by it.  The generators are seeded, so a failure repeats.  Bugs
found by the audit live in ``test_math_audit_findings.py``; everything here is
a calculation that was checked and holds (reports/math-verification-20261226.md).
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401
import math_reference as ref
from app.db.base import Base
from app.models import StockPaperAccount

UTC = timezone.utc
SEEDS = range(25)


def returns_for(seed: int, count: int | None = None) -> list[float]:
    """Return series that stress a statistic: normal, fat-tailed, one-sided, nearly flat."""
    rng = np.random.default_rng(seed)
    count = count or int(rng.integers(5, 300))
    kind = seed % 5
    if kind == 0:
        values = rng.normal(0.0004, 0.01, count)
    elif kind == 1:
        values = rng.standard_t(3, count) * 0.01
    elif kind == 2:
        values = np.where(rng.random(count) < 0.35, 0.06, -0.03)
    elif kind == 3:
        values = -np.abs(rng.normal(0, 0.02, count))
    else:
        values = rng.normal(0, 1e-9, count)
    return [float(np.clip(value, -0.95, 5.0)) for value in values]


# ------------------------------------------------------------- P&L accounting

@pytest.mark.parametrize("seed", range(6))
def test_round_trips_match_exact_first_in_first_out(seed):
    """Partial fills, partial exits, fees and re-entries, against exact fractions."""
    from app.services.paper_trade_scorecard import reconstruct_round_trips
    from tests.test_paper_trade_scorecard import Ledger

    rng = np.random.default_rng(seed)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        account = StockPaperAccount(broker="alpaca_paper", broker_account_id="p", cash=Decimal("1"),
                                    buying_power=Decimal("1"), equity=Decimal("1"), status="reconciled",
                                    raw_payload={})
        db.add(account)
        db.flush()
        ledger, fills, held = Ledger(db, account), [], 0
        when = datetime(2026, 10, 1, 14, tzinfo=UTC)
        for step in range(60):
            buy = held == 0 or rng.random() < 0.5
            quantity = int(rng.integers(1, 40)) if buy else int(rng.integers(1, held + 1))
            price, fee = f"{rng.uniform(3, 700):.4f}", f"{rng.uniform(0, 0.09):.4f}"
            side = "buy" if buy else "sell"
            order = ledger.order(symbol="SPY", side=side, quantity=quantity)
            ledger.fill(order, quantity, price, when + timedelta(minutes=step), fee=fee)
            fills.append((side, quantity, price, fee))
            held += quantity if buy else -quantity
        db.commit()
        rebuilt = reconstruct_round_trips(db, account.id)
        lots = rebuilt["lots"]
        gross = sum((Fraction(str(e["quantity"])) * (Fraction(str(e["price"])) - Fraction(str(lot.entry_price)))
                     for lot in lots for e in lot.exits), Fraction(0))
        fees = sum((Fraction(str(lot.entry_fees)) + sum((Fraction(str(e["fee"])) for e in lot.exits), Fraction(0))
                    for lot in lots), Fraction(0))
        exact = ref.fifo_ledger(fills)
        assert rebuilt["unmatched_exits"] == []
        assert float(gross) == pytest.approx(float(exact["gross_realized"]), abs=1e-9)
        assert float(fees) == pytest.approx(float(exact["fees"]), abs=1e-9)
        assert sum((lot.remaining for lot in lots), Decimal(0)) == held
    engine.dispose()


def test_trade_summary_matches_the_definitions():
    from app.services.paper_trade_scorecard import summarize

    for seed in SEEDS:
        pnls = [round(value * 1000, 4) for value in returns_for(seed)]
        rows = [{"net_pnl": p, "net_return": p / 1000, "costs_known": True, "fees": 0.0, "holding_minutes": 5}
                for p in pnls]
        out, exact = summarize(rows), ref.trade_stats(pnls)
        assert out["win_rate"] == pytest.approx(exact["win_rate"], abs=1e-6)
        assert out["expectancy"] == pytest.approx(exact["expectancy"], abs=1e-6)
        if exact["profit_factor"] is None:
            assert out["profit_factor"] is None
        else:
            assert out["profit_factor"] == pytest.approx(exact["profit_factor"], abs=1e-6)


# --------------------------------------------------- returns, risk, drawdown

def test_drawdown_counts_a_loss_from_the_starting_capital():
    from app.services.backtest_statistics import realized_drawdown

    for seed in SEEDS:
        pnls = [value * 100 for value in returns_for(seed)]
        assert realized_drawdown(pnls) == pytest.approx(ref.max_dollar_drawdown(pnls), rel=1e-12, abs=1e-12)
    assert realized_drawdown([-5]) == 5 and realized_drawdown([]) == 0


def test_backtest_metrics_match_the_reference_on_its_own_equity_curve():
    from app.services.backtester import BacktestConfig, run_backtest
    from test_math_audit_findings import walk

    compared = 0
    for seed in range(4):
        for slug in ("rsi_mean_reversion", "macd_momentum"):
            out = run_backtest("X", slug, walk(420, seed, drift=0.0006, vol=0.016), BacktestConfig())
            values = [100_000.0] + [point["value"] for point in out["equity_curve"]]
            steps = ref.simple_returns(values)
            assert out["total_return"] == pytest.approx(ref.compound(steps), abs=1e-4)
            assert abs(out["max_drawdown"]) == pytest.approx(ref.max_drawdown(values), abs=1e-4)
            if out["trades"]:
                compared += 1
                assert out["sharpe_ratio"] == pytest.approx(ref.sharpe(steps, 252), abs=1e-3)
                assert out["sortino_ratio"] == pytest.approx(ref.sortino(steps, 252), abs=1e-3)
    assert compared >= 4


def test_sharpe_probabilities_match_bailey_and_lopez_de_prado():
    from app.services import backtest_statistics as stats

    rng = np.random.default_rng(4)
    for seed in SEEDS:
        values = returns_for(seed)
        moments = stats.return_moments(values)
        assert moments["sharpe_per_period"] == pytest.approx(ref.sharpe(values) or 0.0, rel=1e-6, abs=1e-9)
        skew, kurtosis = ref.moments(values)
        assert (moments["skewness"], moments["kurtosis"]) == (pytest.approx(skew, rel=1e-6, abs=1e-6),
                                                              pytest.approx(kurtosis, rel=1e-6))
        sharpe, n = float(rng.normal(0, 0.2)), int(rng.integers(10, 500))
        assert stats.probabilistic_sharpe_ratio(sharpe, 0.05, n, 0.3, 4.0) == pytest.approx(
            ref.probabilistic_sharpe(sharpe, 0.05, n, 0.3, 4.0), abs=1e-12)
    # The expected best of N zero-skill trials, against drawing them.
    for trials in (10, 100, 1000):
        drawn = rng.normal(0, 0.05, (3000, trials)).max(axis=1).mean()
        assert stats.expected_maximum_sharpe(trials, 0.0025) == pytest.approx(drawn, rel=0.06)


# ------------------------------------------------- costs, fills and labels

def test_a_triple_barrier_return_pays_cost_on_both_legs():
    from app.services import triple_barrier as tb
    from test_math_audit_findings import walk

    config = tb.BarrierConfig(take_profit_pct=0.04, stop_loss_pct=0.03, max_holding_days=6)
    checked = 0
    for seed in range(6):
        bars = walk(300, seed, vol=0.02)
        for row in tb.label_events(bars, range(60, 280, 7), config).itertuples():
            raw = (1 + row.gross_return) * bars.open[row.entry_idx]
            fee = config.fees_bps / 1e4
            assert row.net_return == pytest.approx(ref.net_long_return(row.entry_price, row.exit_price, fee), abs=1e-12)
            assert row.net_return < row.gross_return
            assert bars.low[row.exit_idx] - 1e-9 <= raw <= bars.high[row.exit_idx] + 1e-9
            assert row.event_idx < row.entry_idx <= row.exit_idx
            checked += 1
    assert checked > 100


def test_labels_do_not_change_with_the_price_scale_or_with_later_bars():
    from app.services import triple_barrier as tb
    from test_math_audit_findings import walk

    config = tb.BarrierConfig(take_profit_pct=0.04, stop_loss_pct=0.03, max_holding_days=6)
    bars = walk(300, 3, vol=0.02)
    split = bars.assign(**{c: bars[c] / 10 for c in ("open", "high", "low", "close")}, volume=bars.volume * 10)
    events = list(range(60, 200, 5))
    base = tb.label_events(bars, events, config)
    np.testing.assert_allclose(tb.label_events(split, events, config).net_return, base.net_return, atol=1e-9)
    np.testing.assert_allclose(tb.label_events(bars.iloc[:220], events, config).net_return, base.net_return)


# ----------------------------------------------- intervals and sample sizes

def test_all_four_wilson_intervals_match_the_definition():
    from app.services import exploration_budget, paper_trade_scorecard, stock_accuracy, strategy_scorecard

    for trials in (1, 2, 7, 30, 400):
        for successes in {0, 1, trials // 2, trials - 1, trials}:
            exact = ref.wilson(successes, trials)
            found = [paper_trade_scorecard.wilson_interval(successes, trials),
                     strategy_scorecard.wilson_interval(successes, trials),
                     [exploration_budget.wilson(successes, trials)[end] for end in ("low", "high")]]
            if trials >= stock_accuracy.MIN_ACCURACY_SAMPLES:
                found.append([stock_accuracy._wilson(successes, trials)[end] for end in ("lower", "upper")])
            for low, high in found:
                assert (low, high) == (pytest.approx(exact[0], abs=1e-4), pytest.approx(exact[1], abs=1e-4))


def test_the_same_date_discount_is_one_formula_in_three_places():
    from app.services import event_logs, exploration_budget, verdict_stats

    rng = np.random.default_rng(12)
    for _ in range(30):
        dates = [date(2026, 1, 1) + timedelta(days=int(d)) for d in rng.integers(0, 12, int(rng.integers(1, 60)))]
        rho, sizes = float(rng.random()), pd.Series(dates).value_counts().tolist()
        exact = sum(m / (1 + (m - 1) * rho) for m in sizes)
        assert exploration_budget.effective_trades(dates, rho) == pytest.approx(exact)
        assert event_logs.effective_count(dates, rho) == pytest.approx(exact)
        clusters = [SimpleNamespace(trades=m) for m in sizes]
        assert verdict_stats.effective_trades(clusters, rho) == pytest.approx(exact)
        assert 1 <= exact + 1e-9 and exact <= len(dates) + 1e-9


def test_both_slippage_functions_charge_the_worse_side():
    from app.services import feed_hygiene, trade_attribution

    for fill, reference in ((101.0, 100.0), (99.5, 100.0), (3.07, 3.11), (640.02, 640.0)):
        for side in ("buy", "sell"):
            exact = ref.slippage_bps(fill, reference, side)
            assert trade_attribution.slippage_bps(fill, reference, side) == pytest.approx(exact, abs=1e-3)
            assert feed_hygiene.slippage_bps(fill, reference, side) == pytest.approx(exact, abs=1e-3)


def test_rsi_matches_the_simple_average_definition():
    from app.services.strategies.base import rsi
    from test_math_audit_findings import walk

    for seed in range(5):
        closes = walk(300, seed).close
        exact = [float(value) for value in ref.rsi_simple(list(closes), 14)[20:]]
        assert rsi(closes, 14).to_numpy(float)[20:] == pytest.approx(exact, abs=1e-6)


def test_benjamini_hochberg_matches_the_step_up_rule():
    from app.services.signal_autopsy import benjamini_hochberg

    rng = np.random.default_rng(8)
    for _ in range(60):
        p = [round(float(v), 6) for v in rng.random(int(rng.integers(1, 14))) ** 2]
        assert benjamini_hochberg(p) == pytest.approx(ref.benjamini_hochberg(p), abs=2e-6)
    assert benjamini_hochberg([None, 0.01, None]) == [None, 0.01, None]


def test_the_bootstrap_interval_covers_the_true_mean_about_as_often_as_it_says():
    from app.services.backtest_statistics import block_bootstrap_ci

    rng, hits = np.random.default_rng(5), 0
    for _ in range(150):
        low, high = block_bootstrap_ci(rng.normal(0, 0.01, 150), samples=300)["mean_return_ci"]
        hits += low <= 0 <= high
    assert 0.86 <= hits / 150 <= 0.99


# ------------------------------------------------------- sequential evidence

def test_the_sequential_verdict_matches_the_normal_mixture_ratio():
    from app.services.decision_evidence import MIN_TRADES, dependence_factor, sequential_verdict

    for seed in SEEDS:
        values = returns_for(seed, 80)
        out = sequential_verdict(values)
        spread = math.sqrt(ref.variance(values))
        n = len(values) / dependence_factor(values)[0]
        # Mean ~ N(0, spread^2 / MIN_TRADES) against mean = 0, both seen through N(mean, spread^2 / n).
        wide, narrow = spread ** 2 / n + spread ** 2 / MIN_TRADES, spread ** 2 / n
        centre = ref.mean(values)
        log_ratio = 0.5 * math.log(narrow / wide) + centre ** 2 / 2 * (1 / narrow - 1 / wide)
        assert math.log(out["evidence_ratio"]) == pytest.approx(min(log_ratio, 690), rel=1e-6, abs=1e-6) or log_ratio > 690
        excludes_zero = out["low_pct"] > 0 or out["high_pct"] < 0
        assert excludes_zero == (out["evidence_ratio"] >= out["evidence_needed"])


def test_looking_after_every_few_trades_keeps_the_false_alarm_rate_under_five_percent():
    from app.services.decision_evidence import sequential_verdict

    rng, alarms = np.random.default_rng(6), 0
    for _ in range(150):
        values = rng.normal(0, 1, 200).tolist()
        alarms += any(sequential_verdict(values[:n])["verdict"] in ("adds_value", "loses_value")
                      for n in range(30, 201, 10))
    assert alarms / 150 <= 0.05


def test_betting_capital_matches_a_plain_product():
    from app.services import verdict_stats as vs

    rng = np.random.default_rng(7)
    for _ in range(40):
        values, bound = rng.uniform(-900, 900, int(rng.integers(1, 60))), 1000.0
        unit = (values + bound) / (2 * bound)
        for side, sign in (("greater", 1), ("less", -1)):
            capital, total, spread, sigma2, path = 1.0, 0.5, 0.25, 0.25, []
            for t, x in enumerate(unit, 1):
                bet = math.sqrt(2 * math.log(1 / vs.BET_ALPHA) / (sigma2 * t * math.log(t + 1)))
                capital *= 1 + sign * min(bet, vs.BET_TRUNCATION / 0.5) * (x - 0.5)
                path.append(capital)
                total += x
                spread += (x - total / (t + 1)) ** 2
                sigma2 = spread / (t + 1)
            np.testing.assert_allclose(vs.betting_e_process(values, bound_bps=bound, side=side), path, rtol=1e-9)


def test_e_lond_levels_spend_no_more_than_the_error_budget():
    from app.services import verdict_stats as vs

    assert sum(vs.elond_level(j, 0, 0.1) for j in range(1, 5000)) <= 0.1
    assert vs.elond_level(3, 2, 0.1) == pytest.approx(0.1 / 12 * 3)


def test_the_multiplicity_threshold_rises_with_the_number_of_trials():
    from app.services.backtest_statistics import deflated_sharpe_ratio

    sharpes = [0.1, 0.02, -0.05, 0.04]
    levels = [deflated_sharpe_ratio(0.1, 250, trials=n, trial_sharpes=sharpes)["deflated_sharpe_ratio"]
              for n in (1, 5, 50, 500, 5000)]
    assert levels == sorted(levels, reverse=True) and levels[-1] < levels[0]


# --------------------------------------------------------------------- sizing

def test_position_sizes_match_the_definitions_and_never_pass_the_cap():
    from app.services import position_sizing as sizing

    rng = np.random.default_rng(9)
    for _ in range(200):
        equity, stop = round(float(rng.uniform(0, 2e5)), 2), round(float(rng.uniform(0.001, 0.5)), 4)
        risk, cap = round(float(rng.uniform(0.001, 0.05)), 4), round(float(rng.uniform(0, 5e4)), 2)
        out = sizing.volatility_target(equity, stop, risk, cap)
        assert float(out["notional"]) == pytest.approx(ref.risk_sized_notional(equity, stop, risk, cap), abs=1e-6)
        p, payoff = float(rng.random()), float(rng.uniform(0.05, 6))
        kelly = sizing.kelly_fraction(p, payoff)
        assert kelly["kelly"] == pytest.approx(max(0.0, ref.fractional_kelly(p, payoff, 0.25)), abs=1e-12)
    # Full Kelly is where the growth of log wealth peaks.
    full = sizing.kelly_fraction(0.55, 1.4)["full_kelly"]
    grid = np.linspace(0.001, 0.9, 900)
    growth = 0.55 * np.log1p(1.4 * grid) + 0.45 * np.log1p(-grid)
    assert full == pytest.approx(float(grid[growth.argmax()]), abs=2e-3)
