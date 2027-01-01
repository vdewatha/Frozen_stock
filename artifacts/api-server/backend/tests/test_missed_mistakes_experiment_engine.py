"""Mistakes in the engine that changes strategy settings by itself which no test noticed (1 January run).

Every figure is worked out by hand.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import experiment_engine as engine
from app.services import verdict_stats
from tests.test_experiment_engine import _attribution, _strategy, db  # noqa: F401  (fixture)

NOW = datetime(2026, 11, 8, 17, 0, tzinfo=UTC)


def _window(trades=100, expectancy=10.0, total=1000.0, drawdown=0.10):
    return {"trades": trades, "expectancy_bps": expectancy, "total_profit_bps": total, "portfolio_max_drawdown": drawdown}


def _rows(**labels):
    """Each label: one window spec for all windows, or a list with one per window."""
    return {label: dict(zip(engine.WINDOWS, spec if isinstance(spec, list) else [spec] * 3, strict=True))
            for label, spec in labels.items()}


# ------------------------------------------------- the rule that lets a setting in

def test_a_candidate_exactly_at_every_limit_passes_and_just_past_one_fails():
    at_the_limit = _window(trades=30, drawdown=0.11)
    assert engine.decide(_rows(baseline=_window(), x=at_the_limit))["adopted"] == "x"
    for worse in ({"trades": 29}, {"expectancy": 9.9}, {"total": 999.0}, {"drawdown": 0.1101}):
        candidate = _window(**{"trades": 30, "drawdown": 0.11, **worse})
        assert engine.decide(_rows(baseline=_window(), x=candidate))["adopted"] is None, worse


@pytest.mark.parametrize("window", [0, 1, 2])
def test_one_bad_window_is_enough_to_refuse(window):
    for worse in ({"trades": 29}, {"expectancy": 9.0}, {"total": 900.0}, {"drawdown": 0.2}, {"expectancy": None}):
        spec = [_window(expectancy=15.0, total=1500.0) for _ in range(3)]
        spec[window] = _window(**{"expectancy": 15.0, "total": 1500.0, **worse})
        decision = engine.decide(_rows(baseline=_window(), x=spec))
        assert decision["adopted"] is None and decision["failed"]["x"].startswith(engine.WINDOWS[window]), worse


def test_an_unknown_baseline_is_not_a_reason_to_change():
    spec = [_window(), _window(expectancy=None), _window()]
    assert engine.decide(_rows(baseline=spec, x=_window(expectancy=50.0, total=5000.0)))["adopted"] is None


def test_the_candidate_with_the_best_worst_window_wins():
    steady = [_window(expectancy=value, total=3000.0) for value in (14.0, 15.0, 16.0)]   # worst gain 4
    uneven = [_window(expectancy=value, total=3000.0) for value in (11.0, 40.0, 40.0)]   # worst gain 1
    decision = engine.decide(_rows(baseline=_window(), uneven=uneven, steady=steady))
    assert decision["eligible"] == {"uneven": 1.0, "steady": 4.0} and decision["adopted"] == "steady"


def test_an_engine_that_was_too_optimistic_asks_for_a_larger_gain():
    # Factor 0.5: half the gain must cover half of the 10 bps margin, so the gain must be 10.
    rows = _rows(baseline=_window(), x=_window(expectancy=20.0, total=2000.0))
    assert engine.decide(rows, calibration=0.5)["adopted"] == "x"
    assert engine.decide(rows, calibration=0.5)["calibration"] == {"factor": 0.5, "required_gain_bps": 10.0, "margin_bps": 10.0}
    rows = _rows(baseline=_window(), x=_window(expectancy=19.9, total=1990.0))
    assert engine.decide(rows, calibration=0.5)["adopted"] is None
    assert engine.decide(rows, calibration=1.0)["adopted"] == "x"
    # Never easier than the plain rule, and a worthless record (0) lets nothing in.
    assert engine.decide(_rows(baseline=_window(), x=_window(expectancy=9.0)), calibration=3.0)["adopted"] is None
    assert engine.decide(rows, calibration=0.0)["adopted"] is None
    assert engine.decide(rows, calibration=-1.0)["adopted"] is None


def test_a_veto_stops_only_the_candidate_it_names_and_only_while_it_is_on(monkeypatch):
    rows = _rows(baseline=_window(), best=_window(expectancy=20.0, total=2000.0), second=_window(expectancy=15.0, total=1500.0))
    vetoes = {"best": {"vetoed": True, "reason": "held too short"}, "second": {"vetoed": False}, "baseline": {"vetoed": True}, "gone": None}
    monkeypatch.setattr(settings, "yardstick_short_hold_veto", True)
    decision = engine.decide(rows, vetoes=vetoes)
    assert decision["adopted"] == "second" and decision["eligible"] == {"second": 5.0}
    assert decision["failed"] == {"best": "short-hold veto: held too short"}
    assert decision["short_hold_veto"] == {"enforced": True, "vetoed": {"best": "held too short"}}
    monkeypatch.setattr(settings, "yardstick_short_hold_veto", False)
    decision = engine.decide(rows, vetoes=vetoes)
    assert decision["adopted"] == "best" and decision["short_hold_veto"] == {"enforced": False, "vetoed": {"best": "held too short"}}


# --------------------------------------------- the hurdle that counts every attempt

def _hurdle_call(monkeypatch, passed=True):
    seen = {}

    def hurdle(stats, *, trials, trial_sharpes=None, label=None):
        seen.update(stats=stats, trials=trials, sharpes=list(trial_sharpes), label=label)
        return {"passed": passed}

    monkeypatch.setattr(verdict_stats, "multiplicity_hurdle", hurdle)
    monkeypatch.setattr(settings, "experiment_multiplicity_hurdle", True)
    return seen


def test_the_hurdle_counts_earlier_attempts_and_this_run_s(monkeypatch):
    seen = _hurdle_call(monkeypatch)
    paired = {"a": {"sharpe": 0.1}, "b": {"sharpe": None}, "c": {}, "d": {"sharpe": 0.3}}
    assert engine.apply_multiplicity_hurdle({"adopted": "a"}, paired, prior_trials=10, prior_sharpes=[0.5, None], tried_now=4) == "a"
    assert seen == {"stats": {"sharpe": 0.1}, "trials": 14, "sharpes": [0.1, 0.3, 0.5], "label": "a"}
    engine.apply_multiplicity_hurdle({"adopted": "a"}, paired)       # not told: every pair counts once
    assert seen["trials"] == 4
    engine.apply_multiplicity_hurdle({"adopted": "a"}, {})
    assert seen["trials"] == 1


def test_only_a_failed_hurdle_blocks_and_only_while_it_is_on(monkeypatch):
    for passed, switched_on, result in ((False, True, None), (None, True, "a"), (True, True, "a"), (False, False, "a")):
        _hurdle_call(monkeypatch, passed)
        monkeypatch.setattr(settings, "experiment_multiplicity_hurdle", switched_on)
        decision = {"adopted": "a"}
        assert engine.apply_multiplicity_hurdle(decision, {"a": {}}) == result
        assert decision.get("blocked_by_hurdle") == (None if result else "a")


def test_attempts_outside_the_engine_are_charged_on_top(monkeypatch):
    seen = _hurdle_call(monkeypatch)
    windows = iter([{w: _window() for w in engine.WINDOWS}] + [{w: _window(expectancy=12.0, total=1200.0) for w in engine.WINDOWS}] * 3)
    monkeypatch.setattr("app.services.gate_replay.window_rows", lambda trades, frames: next(windows))
    monkeypatch.setattr(engine, "_yardstick_safe", lambda *args, **kwargs: {})
    monkeypatch.setattr(engine, "_paired_moments", lambda *args: {})
    row = SimpleNamespace(id=1, strategy_type="channel_breakout", parameters={})
    result = engine.run_experiment(row, engine.TEMPLATE_BY_NAME["market_gate"], frames={}, spy=None, vix=None, replays={},
                                   simulate=lambda *args, **kwargs: None, prior_trials=10, family_trials=7)
    assert len(result["setups"]) == 4   # the gate is off today: three candidates and the baseline
    assert seen["trials"] == 10 + 7 + 3 and result["family_trials"] == 7


# ------------------------------------------------- what the last trades earned

def _trade(day, net, gross=None, cause="edge", contributing=(), is_loss=None):
    return SimpleNamespace(closed_at=NOW + timedelta(days=day), net_return=net, gross_return=gross,
                           is_loss=(net if net is not None else gross) <= 0 if is_loss is None else is_loss,
                           detail={"diagnosis": {"cause": cause, "contributing": list(contributing)}})


def test_recent_results_are_net_averages_of_the_last_trades():
    rows = [_trade(3, 0.02, 0.09), _trade(1, -0.50, 0.09), _trade(2, -0.01, 0.09, cause="missed_market_move"),
            _trade(4, None, 0.05), _trade(5, -0.02, 0.09, contributing=["missed_market_move"]), _trade(6, -0.01, 0.09)]
    recent = engine._recent_performance(rows, "missed_market_move", limit=5)   # the oldest trade falls out
    # Net where it is known, gross where it is not: (2 - 1 + 5 - 2 - 1) % / 5 trades = 60 bps.
    assert recent["trades"] == 5 and recent["expectancy_bps"] == pytest.approx(60.0)
    assert (recent["losses"], recent["cause_losses"]) == (3, 2) and recent["cause_share"] == pytest.approx(0.6667)
    assert recent["first_closed_at"].startswith("2026-11-10") and recent["last_closed_at"].startswith("2026-11-14")
    empty = engine._recent_performance([], "missed_market_move")
    assert empty["trades"] == 0 and empty["expectancy_bps"] is None and empty["cause_share"] is None


# --------------------------------------------------------- the forward verdict

def _record(expectancy, share=0.5, trades=20):
    return {"expectancy_bps": expectancy, "cause_share": share, "trades": trades}


@pytest.mark.parametrize(("before", "after", "verdict"), [
    (_record(20.0), _record(20.0), "working"),                            # exactly as good as before
    (_record(20.0), _record(10.0), "watching"),                           # exactly the 10 bps margin: not yet worse
    (_record(20.0), _record(9.9), "not_helping"),
    (_record(20.0), _record(9.9, share=0.49), "watching"),                # worse, but the cause became rarer
    (_record(20.0), _record(9.9, share=None), "watching"),                # no losses after it: the cause is not "as common"
    (_record(20.0, share=None), _record(9.9), "not_helping"),             # no losses before it: nothing became rarer
    (_record(20.0, share=None), _record(9.9, share=None), "not_helping"),
    (_record(20.0), _record(12.0, trades=99), "watching"),
    (_record(20.0), _record(12.0, trades=100), "inconclusive"),
    (_record(None), _record(12.0), "inconclusive"),
    (_record(20.0), _record(None), "inconclusive"),
])
def test_the_verdict_at_its_exact_limits(before, after, verdict):
    assert engine.judge(before, after, max_trades=100) == verdict


def test_the_strongest_alternative_that_really_beat_the_live_value_is_named():
    def candidate(name, delta, beats=True, live=False):
        return {"candidate": name, "delta_expectancy_bps": delta, "beats_live": beats, "is_live": live}

    shadow = {"candidates": [candidate("weak", 11.0), candidate("live", 99.0, live=True), candidate("strong", 30.0),
                             candidate("unproven", 80.0, beats=False)]}
    assert engine.shadow_beats_adopted(shadow)["candidate"] == "strong"
    assert engine.shadow_beats_adopted({"candidates": [candidate("live", 99.0, live=True), candidate("unproven", 80.0, beats=False)]}) is None
    assert engine.shadow_beats_adopted({}) is None and engine.shadow_beats_adopted(None) is None


# ------------------------------------------------------------- taking a change back

def _change(**overrides):
    return {"change_id": "c1", "strategy_id": 1, "strategy_type": "channel_breakout", "template": "vix_gate",
            "before": {"vix_gate": None, "vix_level": None}, "after": {"vix_gate": "below", "vix_level": 20.0}, **overrides}


def test_a_two_part_setting_is_ours_only_while_both_parts_are(db):  # noqa: F811
    row = _strategy(db, "channel_breakout", parameters={"lookback": 55, "vix_gate": "below", "vix_level": 25.0})
    change = _change(strategy_id=row.id)
    assert engine.revert_change(db, change, now=NOW, reason="test") is False        # someone chose another level
    assert row.parameters == {"lookback": 55, "vix_gate": "below", "vix_level": 25.0}
    row.parameters = {"lookback": 55, "vix_gate": "below", "vix_level": 20.0}
    assert engine.revert_change(db, change, now=NOW, reason="test") is True
    assert row.parameters == {"lookback": 55}                                       # nothing else is touched


def test_a_change_of_a_strategy_that_is_gone_is_not_reported_as_taken_back(db):  # noqa: F811
    assert engine.revert_change(db, _change(strategy_id=999), now=NOW, reason="test") is False
    untouched = _change(strategy_id=999, after={"vix_gate": None, "vix_level": None})
    assert engine.revert_change(db, untouched, now=NOW, reason="test") is False


# --------------------------------------------------------- the judge that acts today

def _exit_change(db, row):  # noqa: F811
    experiment = {"template": "stop_width", "trigger": "premature_stop", "adopted": "stop5", "adopted_setup": {"stop_loss_pct": 0.05},
                  "adopted_description": "stop 5%", "rows": {"baseline": {}, "stop5": {}}}
    return engine.adopt_change(db, row, experiment, now=NOW, recent_rows=[])


def test_an_exit_change_is_judged_on_its_own_trades_against_the_twenty_before(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_verdict_method", "e_process")
    monkeypatch.setattr(engine, "_spy_frame", lambda db: None)
    monkeypatch.setattr(verdict_stats, "adjusts_for_spy", lambda name: False)
    monkeypatch.setattr(verdict_stats, "current_inputs", lambda db: {
        "loss_bound_bps": {"stocks": 1200.0, "index": 1200.0}, "sigma_bps": {"stocks": 200.0, "index": 200.0}, "rho": None})
    monkeypatch.setattr(verdict_stats, "strategy_class", lambda name: "stocks")
    seen = {}

    def verdict(clusters, **options):
        seen.update(values=[round(float(c.value_bps), 6) for c in clusters], **options)
        return {"verdict": "not_helping", "trades": len(clusters), "reason": "test"}

    monkeypatch.setattr(verdict_stats, "e_process_verdict", verdict)
    row = _strategy(db, "channel_breakout", parameters={"lookback": 55, "stop_loss_pct": 0.03})
    change = _exit_change(db, row)
    assert row.parameters == {"lookback": 55, "stop_loss_pct": 0.05} and change["before"] == {"stop_loss_pct": 0.03}

    def trade(strategy, net, opened, closed):
        _attribution(db, strategy_type=strategy, cause="edge", net_return=net, opened_at=NOW + timedelta(days=opened),
                     closed_at=NOW + timedelta(days=closed))

    trade("channel_breakout", 0.99, -90, -80)                     # older than the last twenty
    for day in range(20):
        trade("channel_breakout", -0.01, -50 + day, -40 + day)    # the twenty before: -100 bps on average
    trade("channel_breakout", 0.50, -2, 3)                        # opened before the change: neither before nor after
    trade("rsi2_pullback", 0.50, 1, 2)                            # another strategy's
    trade("channel_breakout", 0.03, 1, 2)
    trade("channel_breakout", -0.02, 4, 6)
    review = engine.review_changes(db, now=NOW + timedelta(days=10))
    # Each later trade minus the -100 bps before it; the loss bound widens by the same 100 bps.
    assert seen["values"] == [400.0, -100.0] and seen["bound_bps"] == 1300.0 and seen["sigma_bps"] == 200.0 and seen["rho"] == 0.0
    assert review["reviewed"][0]["reverted"] and review["reviewed"][0]["verdict_method"] == "e_process"
    # The decision is saved for good, not only until something else goes wrong.
    db.rollback()
    db.refresh(row)
    assert row.parameters == {"lookback": 55, "stop_loss_pct": 0.03}
    assert engine.adopted_changes(db)[0]["state"] == "reverted"
    state = verdict_stats.elond_state(db)["changes"][change["change_id"]]
    assert state["index"] == 1 and state["levels"] == [[2, pytest.approx(0.05)]]
    assert state["decision"]["verdict"] == "not_helping" and state["discovered"] is False
    assert engine.review_changes(db, now=NOW + timedelta(days=11))["reviewed"] == []


def test_a_confirmed_change_counts_as_a_discovery_and_a_quiet_day_adds_nothing(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_verdict_method", "e_process")
    monkeypatch.setattr(engine, "_spy_frame", lambda db: None)
    monkeypatch.setattr(verdict_stats, "adjusts_for_spy", lambda name: False)
    answer = {"verdict": "watching"}
    monkeypatch.setattr(verdict_stats, "e_process_verdict", lambda clusters, **options: {**answer, "trades": len(clusters), "reason": "test"})
    row = _strategy(db, "channel_breakout", parameters={"stop_loss_pct": 0.03})
    change = _exit_change(db, row)
    for opened, closed in ((-9, -8), (1, 2), (3, 4)):
        _attribution(db, strategy_type="channel_breakout", cause="edge", net_return=0.01,
                     opened_at=NOW + timedelta(days=opened), closed_at=NOW + timedelta(days=closed))
        if closed > 0:
            for hour in (0, 1):   # looked at twice: the same trades are one reading
                engine.review_changes(db, now=NOW + timedelta(days=closed, hours=hour))

    def state():
        return verdict_stats.elond_state(db)["changes"][change["change_id"]]

    assert [trades for trades, _ in state()["levels"]] == [1, 2] and state()["discovered"] is False
    answer["verdict"] = "working"
    review = engine.review_changes(db, now=NOW + timedelta(days=5))["reviewed"][0]
    assert review["state"] == "confirmed" and not review["reverted"] and row.parameters == {"stop_loss_pct": 0.05}
    assert state()["discovered"] is True and state()["decision"]["verdict"] == "working"
