"""The arithmetic behind a verdict, worked out by hand (12-31 deliberate-mistake run).

The existing tests check how the judge behaves over many random samples; a
slip in a formula that made it a little too easy or too strict passed them.
"""
from __future__ import annotations

import math
from datetime import UTC

import numpy as np
import pandas as pd
import pytest

from app.services import verdict_stats as vs

L20 = math.log(20)


def _days(values, trades=None):
    return [vs.Observation(float(value), f"2026-01-{k + 1:02d}", f"2026-01-{k + 1:02d}", (trades or [1] * len(values))[k])
            for k, value in enumerate(values)]


def _judge(values, trades=None, **options):
    return vs.e_process_verdict(_days(values, trades), **{"bound_bps": 1200.0, "sigma_bps": 200.0, "improvement_level": 1e-12, "harm_alpha": 1e-12, **options})


# ------------------------------------------------- the version without a loss bound

def test_the_softened_size_of_a_result_follows_the_paper():
    assert vs.catoni_influence([0, 1, 2, -1, -2]).tolist() == pytest.approx([0, math.log(2.5), math.log(5), -math.log(2.5), -math.log(5)])


def test_bets_without_a_bound_follow_the_paper_and_never_grow():
    bets = vs.catoni_bets(20, 200.0)
    for t in (9, 12, 20):
        spare = 2 * 200.0 ** 2 * L20 / (t - 2 * L20)
        assert bets[t - 1] == pytest.approx(math.sqrt(2 * L20 / (t * (200.0 ** 2 + spare))))
    assert bets[0] == bets[6] and (np.diff(bets) <= 0).any()
    strict = vs.catoni_bets(3, 200.0, 0.0001)  # a strict test needs a later first index
    first = math.floor(2 * math.log(1e4)) + 2
    assert strict[0] == pytest.approx(math.sqrt(2 * math.log(1e4) / (first * (200.0 ** 2 * (1 + 2 * math.log(1e4) / (first - 2 * math.log(1e4)))))))


def test_evidence_without_a_bound_adds_up_as_in_the_paper():
    values, lam = [300.0, -100.0], vs.catoni_bets(2, 200.0)
    for null in (0.0, 50.0):
        for side, sign in (("greater", 1), ("less", -1)):
            steps = [sign * float(vs.catoni_influence(bet * (v - null))) - (bet * 200.0) ** 2 / 2 for bet, v in zip(lam, values)]
            assert vs.catoni_e_process(values, sigma_bps=200.0, side=side, null_bps=null).tolist() == pytest.approx(np.exp(np.cumsum(steps)).tolist())
    with pytest.raises(ValueError):
        vs.catoni_e_process(values, sigma_bps=200.0, side="up")


@pytest.mark.parametrize("values", [[25.0] * 120, [200.0, -180.0] * 40, [900.0] + [-20.0] * 60])
def test_the_lower_bound_without_a_loss_bound_is_where_the_evidence_runs_out(values):
    """At the bound the evidence is exactly what the test asks for: one below it would be refuted, one above would not."""
    bound, n = vs.catoni_lower_bound_bps(values, sigma_bps=200.0), len(values)
    lam = vs.catoni_bets(n, 200.0, vs.CAP_ALPHA)

    def evidence(m):
        return float(np.sum(vs.catoni_influence(lam * (np.array(values) - m))) - np.sum(lam ** 2) * 200.0 ** 2 / 2)

    assert evidence(bound) == pytest.approx(math.log(1 / vs.CAP_ALPHA), abs=1e-4)
    assert bound < np.mean(values)
    assert vs.catoni_lower_bound_bps([], sigma_bps=200.0) is None
    assert vs.catoni_lower_bound_bps([5.0], sigma_bps=200.0, alpha=1e-6) == 5.0 - 2000.0  # one trade proves nothing that strict


def test_the_lower_bound_with_a_loss_bound_stays_inside_it():
    assert vs.lower_confidence_bound_bps([0.0], bound_bps=1200.0) == -1200.0
    assert vs.lower_confidence_bound_bps([], bound_bps=1200.0) is None
    assert 1100 < vs.lower_confidence_bound_bps([1200.0] * 2000, bound_bps=1200.0) <= 1200.0


def test_only_a_result_beyond_the_bound_raises_the_alarm():
    assert vs.first_breach([1200.0, -1200.0], 1200.0) is None
    assert vs.first_breach([0.0, 1200.01, 5000.0], 1200.0) == 1 and vs.first_breach([-1200.01], 1200.0) == 0


# ------------------------------------------------------------------- the judge

def test_at_the_trade_limit_the_judge_without_a_bound_uses_its_own_lower_bound():
    for mean, verdict in ((21.0, "inconclusive"), (19.0, "not_helping")):
        out = _judge([2000.0 + mean] + [mean] * 129, bound_bps=1200.0)
        seen = [2000.0 + mean] + [mean] * 119
        assert out["bound_breach"] is True and out["breach_at_observation"] == 1 and out["process"] == "catoni"
        assert out["lcb_bps"] == pytest.approx(vs.catoni_lower_bound_bps(seen, sigma_bps=200.0), abs=0.01)
        assert (out["verdict"], out["kept_at_cap"]) == (verdict, out["lcb_bps"] > vs.KEEP_LCB_BPS) == (verdict, verdict == "inconclusive")
    chosen = vs.e_process_verdict(_days([10.0] * 5), bound_bps=1.0, sigma_bps=200.0, improvement_level=0.05, process="catoni")
    assert (chosen["bound_breach"], chosen["bound_bps"], chosen["process"]) == (False, None, "catoni")


def test_the_limit_counts_trades_not_days():
    out = _judge([40.0] * 20, trades=[30] * 20)
    assert (out["decided_at_observation"], out["decided_at_trades"], out["trades"]) == (4, 120, 600)


def test_each_result_is_judged_at_the_strictness_of_its_own_day():
    values = [300.0] * 30
    evidence = vs.betting_e_process(values, bound_bps=1200.0, side="greater", known=range(30))
    crossed = next(k for k in range(30) if evidence[k] >= 20)
    out = _judge(values, improvement_level=0.05)
    assert (out["verdict"], out["decided_at_observation"], out["improvement_threshold"]) == ("working", crossed + 1, 20.0)
    late = _judge(values, improvement_level=0.05, levels=[1e-12] * (crossed + 3))  # strict for a while, then the usual level
    assert (late["verdict"], late["decided_at_observation"], late["improvement_level"]) == ("working", crossed + 4, 0.05)
    early = _judge(values, improvement_level=1e-12, levels=[0.05] * 30)
    assert early["decided_at_observation"] == crossed + 1
    assert _judge([0.0], improvement_level=0.05)["improvement_threshold"] == 20.0


def test_trades_of_one_day_are_averaged_by_their_number():
    day, = vs.cluster_by_entry_date([vs.Observation(100.0, "2026-01-02", "2026-01-05", 3), vs.Observation(-100.0, "2026-01-02", "2026-01-09", 1)])
    assert (day.value_bps, day.trades, day.available) == (50.0, 4, "2026-01-09")


def test_dip_strategies_get_the_wider_loss_bound():
    assert vs.strategy_class("rsi2_pullback") == vs.REVERSION_CLASS and vs.strategy_class("macd_momentum") == vs.TECHNICAL_CLASS


# ------------------------------------------------------- the market's own move

SPY = pd.DataFrame({"date": ["2026-01-05", "2026-01-06", "2026-01-07"], "open": [100.0, 110.0, 120.0], "close": [105.0, 115.0, 132.0]})


@pytest.mark.parametrize("entry,exit_,barrier,expected", [
    ("2026-01-05", "2026-01-06", "take_profit", 0.15), ("2026-01-05", "2026-01-06", "vertical", 0.10),
    ("2026-01-05", "2026-01-05", "stop_loss", 0.05), ("2026-01-07", "2026-01-10", "stop_loss", 0.10),  # a Saturday exit: the last session
    ("2026-01-03", "2026-01-05", "stop_loss", 0.05), ("2026-01-08", "2026-01-09", "stop_loss", None), ("2026-01-02", "2026-01-04", "stop_loss", None),
    ("2026-01-07", "2026-01-06", "stop_loss", None)])
def test_the_market_is_measured_over_the_same_hold(entry, exit_, barrier, expected):
    trades = pd.DataFrame({"entry_date": [entry], "exit_date": [exit_], "barrier": [barrier]})
    many, one = vs.hold_returns(trades, SPY)[0], vs.spy_hold_return(SPY, entry, exit_, barrier)
    assert (None if math.isnan(many) else many) == (one if one is None else pytest.approx(one)) == (expected if expected is None else pytest.approx(expected))
    if barrier != "vertical" and expected is not None:
        assert vs.hold_returns(trades.drop(columns="barrier"), SPY)[0] == pytest.approx(expected)


def test_without_market_prices_nothing_is_measured():
    trades = pd.DataFrame({"entry_date": ["2026-01-05"], "exit_date": ["2026-01-06"]})
    assert np.isnan(vs.hold_returns(trades, None)).all() and np.isnan(vs.hold_returns(trades, SPY.drop(columns="open"))).all()
    assert vs.hold_returns(trades.iloc[:0], SPY).size == 0


def test_a_backtest_gain_is_what_is_left_after_the_market():
    columns = ["symbol", "decision_date", "entry_date", "exit_date", "net_return"]
    base = pd.DataFrame([("A", "2026-01-02", "2026-01-05", "2026-01-06", 0.20)], columns=columns)
    both = pd.DataFrame([("B", "2026-01-05", "2026-01-06", "2026-01-07", 0.25), ("A", "2026-01-02", "2026-01-05", "2026-01-05", 0.07),
                         ("C", "2026-02-01", "2026-02-02", "2026-02-03", 0.50)], columns=columns)  # C: no market price, so not counted
    frame = vs.paired_backtest(base, both, spy=SPY)
    assert list(frame.columns) == ["value_bps", "entry_date", "exit_date", "decision_date"] and list(frame.index) == [0, 1]
    assert frame["value_bps"].tolist() == pytest.approx([-300.0, 500.0])  # A: 2% instead of 5%; B: 25% in a market up 20%
    known = vs.paired_backtest(base.assign(resid_spy=0.01), both.iloc[1:2].assign(resid_spy=0.03), spy=None)
    assert known["value_bps"].tolist() == pytest.approx([200.0])


def test_the_strength_of_a_gain_is_worked_out_by_hand():
    frame = pd.DataFrame({"value_bps": [1.0, 2.0, 3.0, 10.0], "entry_date": ["a", "a", "b", "c"]})
    stats, away = vs.paired_stats(frame), np.array([-3.0, -2.0, -1.0, 6.0])
    spread = math.sqrt(float((away ** 2).mean()))
    assert stats["skewness"] == pytest.approx((away ** 3).mean() / spread ** 3, abs=1e-4)
    assert stats["kurtosis"] == pytest.approx((away ** 4).mean() / spread ** 4, abs=1e-4)
    assert stats["t_stat"] == pytest.approx(4.0 / (math.sqrt(25 + 1 + 36) / 4), abs=1e-3)  # a's two trades move together
    assert stats["std_bps"] == pytest.approx(math.sqrt(50 / 3), abs=1e-3) and stats["sharpe"] == pytest.approx(4 / math.sqrt(50 / 3), abs=1e-6)
    same = vs.paired_stats(pd.DataFrame({"value_bps": [5.0, 5.0], "entry_date": ["a", "b"]}))
    assert (same["skewness"], same["kurtosis"], same["t_stat"], same["sharpe"]) == (0.0, 3.0, None, None)
    assert vs.paired_stats(None)["decisions"] == vs.paired_stats(frame.iloc[:0])["decisions"] == 0


# ------------------------------------------------- trades from the account

class _Row:
    def __init__(self, opened, closed, net, gross=None):
        self.opened_at, self.closed_at, self.net_return, self.gross_return = opened, closed, net, gross


def test_live_trades_are_compared_with_the_last_twenty_before_the_change():
    before = [_Row(f"2026-01-{k:02d}", f"2026-01-{k:02d}", 0.01) for k in range(1, 21)] + [_Row("2025-12-01", "2025-12-02", 9.0)]
    after, baseline = vs.unpaired_observations([_Row("2026-02-02", "2026-02-03", 0.03), _Row("2026-02-04", "2026-02-05", None, 0.02),
                                                _Row("2026-02-04", "2026-02-05", None)], before, adjust=False)
    assert baseline == pytest.approx(100.0) and [o.value_bps for o in after] == pytest.approx([200.0, 100.0])
    assert (after[0].entry_date, after[0].available) == ("2026-02-02", "2026-02-03")
    assert vs.unpaired_observations(after=[], before=[], adjust=False) == ([], None)


def test_a_live_trade_is_dated_in_new_york_and_measured_against_the_market():
    from datetime import date, datetime

    row = _Row(datetime(2026, 1, 6, 2, 0, tzinfo=UTC), date(2026, 1, 6), 0.20)  # 21:00 on the 5th in New York
    assert vs.residual_trades([row], spy=SPY) == [("2026-01-05", "2026-01-06", pytest.approx(500.0))]
    naive = _Row(datetime(2026, 1, 6, 2, 0), "2026-01-06T20:00:00", 0.20)
    assert vs.residual_trades([naive], spy=SPY)[0][:2] == ("2026-01-05", "2026-01-06")
    assert vs.residual_trades([_Row("2026-03-02", "2026-03-03", 0.2), _Row(None, None, 0.2)], spy=SPY) == []


@pytest.mark.parametrize("change", [{"status": "waiting"}, {"net_return": None}, {"net_return": float("nan")}, {"templates": {}}, {"entry_date": "2026-03-02"}])
def test_an_unfinished_or_unmeasurable_decision_is_left_out(change):
    gate = {"live": "20", "live_allowed": True, "candidates": {"off": False, "20": True}}
    decision = {"status": "scored", "net_return": 0.2, "entry_date": "2026-01-05", "exit_date": "2026-01-06", "barrier": "take_profit", "templates": {"gate": gate}}
    assert [o.value_bps for o in vs.paired_observations([decision], "gate", "off", spy=SPY)] == pytest.approx([500.0])
    assert vs.paired_observations([decision | change], "gate", "off", spy=SPY) == []
    for broken in ({**gate, "live_allowed": None}, {**gate, "candidates": {}}, {**gate, "live": "off"}):
        assert vs.paired_observations([decision | {"templates": {"gate": broken}}], "gate", "off", spy=SPY) == []


# ------------------------------------------- strictness and the hurdle

def test_a_change_not_yet_listed_takes_the_next_place_in_the_line():
    book = {"a": {"index": 1, "discovered": True}, "b": {"index": 2, "discovered": False}}
    assert vs.level_for({"alpha": 0.2, "changes": book}, "new") == (3, 1, pytest.approx(0.2 / 12 * 2))
    assert vs.level_for({"changes": book}, "a") == (1, 0, pytest.approx(vs.IMPROVEMENT_FDR_ALPHA / 2))  # its own success does not ease it


def test_the_hurdle_reads_the_shape_of_the_gains_and_passes_at_exactly_three():
    base = {"decisions": 400, "sharpe": 0.11, "skewness": 0.0, "kurtosis": 3.0, "t_stat": 2.99, "mean_bps": 5.0}

    def judged(**change):
        return vs.multiplicity_hurdle({**base, **change}, trials=10, trial_sharpes=[0.05, -0.02, None, float("nan")])

    plain = judged()
    assert judged(skewness=-2.0)["deflated_sharpe"] < plain["deflated_sharpe"] and judged(kurtosis=30.0)["deflated_sharpe"] < plain["deflated_sharpe"]
    assert judged(sharpe=0.0)["passed"] is False and judged(sharpe=0.0, t_stat=3.0)["passed"] is True
    assert vs.multiplicity_hurdle({**base, "decisions": 1}, trials=1)["passed"] is None and vs.multiplicity_hurdle({**base, "sharpe": None}, trials=1)["passed"] is None


def test_half_a_measurement_keeps_the_built_in_loss_bound(monkeypatch):
    monkeypatch.setattr(vs, "inputs_row", lambda db: {"rho": 0.3, "loss_bound_bps": {"technical": 900.0}, "sigma_bps": "broken"})
    inputs = vs.current_inputs(object())
    assert inputs["rho"] == 0.3 and inputs["recorded"] is True
    assert (inputs["loss_bound_bps"], inputs["sigma_bps"]) == (vs.MEASURED_INPUTS["loss_bound_bps"], vs.MEASURED_INPUTS["sigma_bps"])
