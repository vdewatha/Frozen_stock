"""Experiment engine: lessons -> pre-registered experiments -> governed changes -> forward verdicts."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.security import required_role
from app.models import AuditLog, Strategy
from app.models.loss_feedback import StockTradeAttribution
from app.services import experiment_engine as engine
from app.services import gate_replay
from app.services import seed
from app.services.earnings_calendar import earnings_blackout, strategy_blackout_sessions
from app.services.earnings_history import REPORT_DAY_COLUMN
from app.tasks.celery_app import celery_app
from tests.test_loss_feedback_loop import _strategy, db  # noqa: F401  (fixture)
from tests.test_meta_label import _walk

UTC = timezone.utc
NOW = datetime(2026, 11, 8, 17, 0, tzinfo=UTC)  # Sunday
_counter = {"n": 0}


def _attribution(db, *, strategy_type, cause, net_return, closed_at, contributing=(), opened_at=None, symbol="AAPL"):
    _counter["n"] += 1
    is_loss = net_return <= 0
    detail = {"diagnosis": {"cause": cause, "family": "win" if not is_loss else "missed",
                            "contributing": list(contributing)}}
    row = StockTradeAttribution(
        source="scheduled_round_trip", source_key=f"round_trip:{_counter['n']}", revision=1,
        attribution_sha256="0" * 64, strategy_type=strategy_type, symbol=symbol,
        opened_at=opened_at or closed_at - timedelta(days=3), closed_at=closed_at, exit_cause="catastrophe_stop",
        net_return=Decimal(str(net_return)), gross_return=Decimal(str(net_return)),
        net_pnl=Decimal(str(net_return * 1000)), costs_known=True, is_loss=is_loss, detail=detail, paper_only=True)
    db.add(row)
    db.flush()
    return row


def _window(exp, dd, n=100):
    return {"trades": n, "expectancy_bps": exp, "total_profit_bps": n * exp, "portfolio_max_drawdown": dd}


def _rows(**labels):
    return {label: {w: _window(*spec) for w in engine.WINDOWS} for label, spec in labels.items()}


# ------------------------------------------------------------ decision rule

def test_decision_rule_is_the_pre_registered_one():
    rows = _rows(baseline=(10.0, 0.10), sma20=(13.0, 0.105), sma50=(20.0, 0.12))
    rows["sma10"] = {"all": _window(12.0, 0.09), "2015+": _window(9.0, 0.09), "2020+": _window(15.0, 0.09)}
    decision = engine.decide(rows)
    assert decision["adopted"] == "sma20"
    assert decision["eligible"] == {"sma20": pytest.approx(3.0)}
    assert "2015+: expectancy" in decision["failed"]["sma10"]
    assert "drawdown" in decision["failed"]["sma50"]
    assert decision["rule"] == engine.RULE


def test_decision_rule_counts_total_profit_and_sample_size():
    # Higher expectancy on far fewer trades earns less in total: rejected under the profit goal.
    rows = _rows(baseline=(10.0, 0.10, 100), below20=(15.0, 0.08, 50))
    assert engine.decide(rows)["adopted"] is None
    assert "total profit" in engine.decide(rows)["failed"]["below20"]
    # Too few trades in a window is never evidence.
    rows = _rows(baseline=(10.0, 0.10, 100), below20=(15.0, 0.08, 20))
    assert "only 20 trades" in engine.decide(rows)["failed"]["below20"]
    # Nothing beats the current setup: no change.
    rows = _rows(baseline=(10.0, 0.10), off=(9.0, 0.10))
    assert engine.decide(rows)["adopted"] is None


def test_templates_cover_the_diagnosed_causes():
    assert [t.name for t in engine.templates_for({"missed_market_move"})] == ["market_gate"]
    assert [t.name for t in engine.templates_for({"high_vix_entry"})] == ["vix_gate"]
    assert [t.name for t in engine.templates_for({"missed_earnings"})] == ["earnings_blackout"]
    assert [t.name for t in engine.templates_for({"signal_wrong", "news_wrong", "clustered_stops"})] == ["scope", "entry_cluster_cap"]
    assert engine.templates_for({"news_wrong"}) == []
    assert [t.name for t in engine.templates_for({"clustered_stops"})] == ["entry_cluster_cap"]
    assert [t.name for t in engine.templates_for({"premature_stop"})] == ["stop_width"]
    assert [t.name for t in engine.templates_for({"held_too_long"})] == ["time_stop"]
    # Turning a gate off is always one of the candidates.
    for template in engine.GATE_TEMPLATES:
        assert template.label(template.candidates[0]) == "off"
    assert {t.name for t in engine.EXIT_TEMPLATES} == {"stop_width", "time_stop"}


def test_current_setup_falls_back_to_the_account_blackout(monkeypatch):
    monkeypatch.setattr(settings, "paper_earnings_blackout_sessions", 7)
    assert engine.current_setup({})["earnings_blackout_sessions"] == 7
    assert engine.current_setup({"earnings_blackout_sessions": 0})["earnings_blackout_sessions"] == 0
    assert engine.current_setup({"market_gate_sma": "20", "vix_gate": "below", "vix_level": 25}) == {
        "market_gate_sma": 20, "vix_gate": "below", "vix_level": 25.0, "earnings_blackout_sessions": 7,
        "sector_gate_sma": 0, "breadth_gate_min": 0.0,
        "stop_loss_pct": None, "take_profit_pct": None, "max_holding_sessions": None}
    # With the strategy type, the baseline carries the exits its policy really trades with.
    technical = engine.current_setup({}, "channel_breakout")
    assert (technical["stop_loss_pct"], technical["take_profit_pct"], technical["max_holding_sessions"]) == (0.03, 0.06, 20)
    reversion = engine.current_setup({"stop_loss_pct": 0.08}, "rsi2_pullback")
    assert (reversion["stop_loss_pct"], reversion["take_profit_pct"], reversion["max_holding_sessions"]) == (0.08, 0.0, 10)


# ------------------------------------------------------------------ planning

def _lesson(strategy, cause, count, contributing=None):
    return {"strategy_type": strategy, "cause": cause, "count": count, "contributing": contributing or {},
            "lesson": "x", "proposal": "test it"}


def test_plan_maps_lessons_to_experiments_dedups_and_budgets():
    strategies = {"channel_breakout": object(), "rsi2_pullback": object(), "model_predictive_long": object()}
    lessons = [
        _lesson("all", "missed_market_move", 9),
        _lesson("channel_breakout", "missed_market_move", 4, {"high_vix_entry": 3}),
        _lesson("rsi2_pullback", "signal_wrong", 5),
        _lesson("ensemble", "missed_earnings", 3),
    ]
    history = [{"strategy_type": "rsi2_pullback", "template": "market_gate", "lesson_count": 8,
                "ran_at": (NOW - timedelta(days=7)).isoformat()}]
    plan = engine.plan_experiments(lessons, strategies, now=NOW, history=history, cooldown_days=28, max_experiments=1)
    planned = [(p["strategy_type"], p["template"], p["lesson_count"]) for p in plan["planned"]]
    deferred = [(p["strategy_type"], p["template"]) for p in plan["deferred"]]
    # The account-wide lesson expands to every active replayable strategy; the larger count wins the pair.
    assert planned == [("channel_breakout", "market_gate", 9)]
    assert deferred == [("channel_breakout", "vix_gate")]
    reasons = {(s["strategy_type"], s["template"]): s["reason"] for s in plan["skipped"]}
    assert "tested" in reasons[("rsi2_pullback", "market_gate")]          # within the cooldown, lesson grew by 1
    assert "replayed" in reasons[("model_predictive_long", "market_gate")]
    assert "not an active" in reasons[("ensemble", "earnings_blackout")]
    assert [u["cause"] for u in plan["untemplated"]] == ["signal_wrong"]
    # A lesson that grew by 3 since the last run is tested again inside the cooldown.
    lessons[0]["count"] = 11
    plan = engine.plan_experiments(lessons, strategies, now=NOW, history=history, cooldown_days=28, max_experiments=5)
    assert ("rsi2_pullback", "market_gate") in {(p["strategy_type"], p["template"]) for p in plan["planned"]}


def test_plan_tests_shadow_strategies_on_gates_only_and_never_a_frozen_row():
    """2026-11-11: with only active rows eligible, every lesson was skipped and nothing was ever tested."""
    strategies = {"channel_breakout": object(), "rsi2_pullback": object()}          # the learning set
    lessons = [
        _lesson("channel_breakout", "missed_market_move", 6, {"held_too_long": 4}),  # market gate + time stop
        _lesson("rule_abc123", "missed_market_move", 5),                             # a frozen forward experiment
        _lesson("model_predictive_long", "missed_market_move", 4),                   # paused, outside the set
    ]
    plan = engine.plan_experiments(lessons, strategies, now=NOW, history=[], cooldown_days=28, max_experiments=5,
                                   frozen={"rule_abc123"}, shadow={"channel_breakout"},
                                   statuses={"model_predictive_long": "paused"})
    assert [(p["strategy_type"], p["template"]) for p in plan["planned"]] == [("channel_breakout", "market_gate")]
    reasons = {(s["strategy_type"], s["template"]): s["reason"] for s in plan["skipped"]}
    assert reasons[("channel_breakout", "time_stop")] == engine.SHADOW_GATES_ONLY_REASON
    assert reasons[("rule_abc123", "market_gate")] == engine.FROZEN_REASON
    assert reasons[("model_predictive_long", "market_gate")] == "not an active strategy (paused)"


# ------------------------------------------------------------- engine runs

@pytest.fixture()
def small_universe(monkeypatch):
    monkeypatch.setattr(settings, "paper_execution_symbols", ["SPY", "AAPL"])
    monkeypatch.setattr(settings, "experiment_engine_max_experiments", 4)
    # These tests cover the fixed 20-trade judge; the acting default is the e-process.
    monkeypatch.setattr(settings, "experiment_verdict_method", "fixed_20")
    frames = {"SPY": _walk(rows=400, seed=3, start="2024-01-02"), "AAPL": _walk(rows=400, seed=4, start="2024-01-02")}
    return {"loader": lambda symbol: frames[symbol], "earnings_loader": lambda symbol: pd.DataFrame(),
            "vix_loader": lambda start: pd.DataFrame(columns=["date", "close"])}


def _fake_replay(monkeypatch, scores, baseline_label="off"):
    """``scores[label] = (expectancy, drawdown, trades)``: the replay's answer per market-gate setup.

    ``baseline_label`` is the strategy's current gate, which the engine replays as ``baseline``.
    """
    def simulate(strategy, frames, spy, setup, replays, vix=None):
        return pd.DataFrame({"gate": [int(setup.get("market_gate_sma") or 0)]})

    def window_rows(trades, frames):
        gate = int(trades["gate"].iloc[0])
        label = "off" if not gate else f"sma{gate}"
        if label == baseline_label:
            label = "baseline"
        return {w: _window(*scores.get(label, scores["baseline"])) for w in engine.WINDOWS}

    monkeypatch.setattr(gate_replay, "window_rows", window_rows)
    # The fake rows carry no confidence interval or trade moments, so the multiplicity hurdle
    # (verdict_stats.multiplicity_hurdle, tested in test_verdict_stats.py) could never pass them;
    # these tests are about RULE.
    monkeypatch.setattr(settings, "experiment_multiplicity_hurdle", False)
    return simulate


def _repeat_market_losses(db, strategy_type, count=4):
    for i in range(count):
        _attribution(db, strategy_type=strategy_type, cause="missed_market_move", net_return=-0.02,
                     closed_at=NOW - timedelta(days=10 - i), contributing=["market_down"])
    _attribution(db, strategy_type=strategy_type, cause="edge", net_return=0.03, closed_at=NOW - timedelta(days=4))


def test_run_adopts_the_gate_that_passes_and_keeps_a_ledger(db, monkeypatch, small_universe):  # noqa: F811
    row = _strategy(db, "channel_breakout")
    _repeat_market_losses(db, "channel_breakout")
    simulate = _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "sma20": (12.0, 0.15, 150),
                                          "sma50": (14.0, 0.25, 120)})
    result = engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    assert result["status"] == "complete" and result["planned"] == 1
    assert result["experiments"][0]["adopted"] == "sma20" and result["experiments"][0]["applied"]
    db.refresh(row)
    assert row.parameters["market_gate_sma"] == 20
    governance = db.scalars(select(AuditLog).where(AuditLog.action == "market_gate_update")).all()
    assert len(governance) == 1 and governance[0].payload["source"] == "experiment_engine"
    # The one-time seed step respects the bot's decision.
    assert seed.enable_market_gates(db) == []
    ledger = engine.experiment_ledger(db)
    change = ledger["changes"][0]
    assert change["state"] == "watching" and change["before"] == {"market_gate_sma": None}
    assert change["after"] == {"market_gate_sma": 20} and change["trigger"] == "missed_market_move"
    assert change["recent_before"]["trades"] == 5 and change["recent_before"]["cause_share"] == 1.0
    assert change["expected"]["adopted"]["all"]["expectancy_bps"] == 12.0
    assert ledger["experiments"][0]["decision"]["adopted"] == "sma20"
    assert ledger["latest_run"]["adopted"] == [change["change_id"]]
    # Same evidence a day later: the pair is inside its cooldown, nothing is re-run.
    again = engine.run_experiment_engine(db, now=NOW + timedelta(days=1), simulate=simulate, **small_universe)
    assert again["planned"] == 0 and "tested" in again["skipped"][0]["reason"]


def test_run_without_adoption_only_records(db, monkeypatch, small_universe):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_engine_adoption_enabled", False)
    row = _strategy(db, "channel_breakout")
    _repeat_market_losses(db, "channel_breakout")
    simulate = _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "sma20": (12.0, 0.15, 150)})
    result = engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    assert result["experiments"][0]["adopted"] == "sma20" and not result["experiments"][0]["applied"]
    db.refresh(row)
    assert "market_gate_sma" not in row.parameters
    assert engine.experiment_ledger(db)["changes"] == []
    assert db.scalar(select(AuditLog).where(AuditLog.action == engine.ACTION_EXPERIMENT)).status == "eligible"


def test_run_keeps_the_setup_when_nothing_beats_it(db, monkeypatch, small_universe):  # noqa: F811
    row = _strategy(db, "channel_breakout", {"market_gate_sma": 20})
    _repeat_market_losses(db, "channel_breakout")
    simulate = _fake_replay(monkeypatch, {"baseline": (12.0, 0.15, 150), "sma50": (14.0, 0.14, 100),
                                          "sma10": (11.0, 0.15, 160), "off": (5.0, 0.20, 200)}, baseline_label="sma20")
    result = engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    experiment = result["experiments"][0]
    assert experiment["adopted"] is None
    db.refresh(row)
    assert row.parameters == {"market_gate_sma": 20}
    payload = db.scalar(select(AuditLog).where(AuditLog.action == engine.ACTION_EXPERIMENT)).payload
    assert set(payload["setups"]) == {"baseline", "off", "sma10", "sma50"}   # the current value is the baseline
    assert "total profit" in payload["decision"]["failed"]["sma50"]


def test_lessons_without_a_template_are_reported_not_acted_on(db, monkeypatch, small_universe):  # noqa: F811
    _strategy(db, "rsi2_pullback")
    for i in range(4):
        _attribution(db, strategy_type="rsi2_pullback", cause="signal_wrong", net_return=-0.02,
                     closed_at=NOW - timedelta(days=10 - i))
    result = engine.run_experiment_engine(db, now=NOW, simulate=_fake_replay(monkeypatch, {"baseline": (1, 0.1)}),
                                          **small_universe)
    assert result["planned"] == 0
    assert result["untemplated"][0]["cause"] == "signal_wrong" and result["untemplated"][0]["proposal"]


def test_run_tests_a_shadow_strategy_and_never_touches_a_frozen_forward_experiment(db, monkeypatch, small_universe):  # noqa: F811
    from app.services.forward_experiments import PARAMETER_KEY

    shadow = _strategy(db, "channel_breakout", status="shadow")
    frozen_parameters = {"rule": {"all": []}, PARAMETER_KEY: {"candidate": 1}}
    frozen = _strategy(db, "rule_abc123", dict(frozen_parameters), status="paper_trading_candidate")
    paused = _strategy(db, "bollinger_mean_reversion", status="paused")
    _repeat_market_losses(db, "channel_breakout")
    _repeat_market_losses(db, "rule_abc123")
    _repeat_market_losses(db, "bollinger_mean_reversion")
    simulate = _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "sma20": (12.0, 0.15, 150)})
    result = engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    assert result["errors"] == []
    assert [(e["strategy_type"], e["adopted"]) for e in result["experiments"]] == [("channel_breakout", "sma20")]
    assert result["learning_set"] == {"active": [], "shadow": ["channel_breakout"], "frozen": ["rule_abc123"]}
    assert result["history"]["loaded"] == 2 and result["history"]["benchmark_loaded"]
    for row in (shadow, frozen, paused):
        db.refresh(row)
    assert shadow.parameters["market_gate_sma"] == 20 and shadow.current_status == "shadow"   # still places no orders
    assert frozen.parameters == frozen_parameters and paused.parameters == {}
    reasons = {s["strategy_type"]: s["reason"] for s in result["skipped"]}
    assert reasons["rule_abc123"] == engine.FROZEN_NOT_REPLAYABLE_REASON   # {"all": []} is not a rule
    assert reasons["bollinger_mean_reversion"] == "not an active strategy (paused)"


def test_a_shadow_strategys_change_is_judged_on_shadow_decisions_not_on_trades(db, monkeypatch, small_universe):  # noqa: F811
    from app.services import verdict_stats as vs

    monkeypatch.setattr(settings, "experiment_verdict_min_trades", 2)
    row = _strategy(db, "channel_breakout", status="shadow")
    change = _adopt(db, row, monkeypatch, small_universe)
    assert settings.experiment_verdict_method == vs.METHOD_FIXED
    # A shadow strategy closes no trades: the 20-trade rule would wait forever, so the always-valid judge acts.
    review = engine.review_changes(db, now=NOW + timedelta(days=30))
    assert review["reviewed"] == []
    pending = review["pending"][0]
    assert pending["change_id"] == change["change_id"] and pending["shadow_strategy"] is True
    assert pending["verdict_method"] == vs.METHOD_E_PROCESS and pending["trades"] == 0
    # The same change on a trading strategy keeps the acting 20-trade rule.
    row.current_status = "paper_trading_active"
    db.flush()
    pending = engine.review_changes(db, now=NOW + timedelta(days=30))["pending"][0]
    assert pending["verdict_method"] == vs.METHOD_FIXED and "shadow_strategy" not in pending


def test_a_failed_history_load_says_what_was_loaded_and_why(db, monkeypatch, small_universe):  # noqa: F811
    """Three production runs ended in a bare "no price history to replay" with nothing recorded about the load."""
    _strategy(db, "channel_breakout")
    _repeat_market_losses(db, "channel_breakout")
    good = small_universe["loader"]

    def loader(symbol):
        if symbol == "SPY":
            raise ValueError("the download returned no bars for SPY")
        return good(symbol)

    result = engine.run_experiment_engine(db, now=NOW, simulate=_fake_replay(monkeypatch, {"baseline": (1, 0.1)}),
                                          **{**small_universe, "loader": loader})
    assert result["experiments"] == []
    error = result["errors"][0]["error"]
    assert "1 of 2 symbols loaded" in error and "SPY" in error and "returned no bars" in error
    assert result["history"] == {"requested": 2, "loaded": 1, "missing": 1, "benchmark_loaded": False,
                                 "benchmark": "ValueError: the download returned no bars for SPY",
                                 "dropped": {"SPY": "ValueError: the download returned no bars for SPY"}}


def test_a_lost_benchmark_is_retried_with_a_fresh_download(monkeypatch):
    from app.services import strategy_discovery

    spy, aapl = _walk(rows=400, seed=3, start="2024-01-02"), _walk(rows=400, seed=4, start="2024-01-02")
    calls = []

    def load_frames(symbols, **kwargs):
        calls.append((list(symbols), kwargs.get("loader")))
        return {"SPY": spy}, []

    monkeypatch.setattr(strategy_discovery, "load_frames", load_frames)
    reasons = {"SPY": "only 12 bars since 2000-01-01 (needs more than 252)"}
    frames = engine._recover_benchmark({"AAPL": aapl}, reasons)
    assert set(frames) == {"AAPL", "SPY"} and calls == [(["SPY"], None)]       # no loader: a real download
    assert reasons["SPY"].startswith("recovered by a fresh download after: only 12 bars")
    # Still unavailable: the frames are returned as they were and the reason carries both failures.
    monkeypatch.setattr(strategy_discovery, "load_frames",
                        lambda symbols, **kwargs: (kwargs["reasons"].update(SPY="ValueError: no bars") or ({}, ["SPY"])))
    reasons = {"SPY": "FileNotFoundError: gone"}
    assert set(engine._recover_benchmark({"AAPL": aapl}, reasons)) == {"AAPL"}
    assert reasons["SPY"] == "FileNotFoundError: gone; a fresh download also failed: ValueError: no bars"


def test_engine_can_be_disabled(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_engine_enabled", False)
    assert engine.run_experiment_engine(db, now=NOW)["status"] == "disabled"


# ------------------------------------------------------------------ verdicts

def _adopt(db, row, monkeypatch, small_universe, before_trades=5):
    _repeat_market_losses(db, row.strategy_type, count=before_trades - 1)
    simulate = _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "sma20": (12.0, 0.15, 150)})
    engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    return engine.adopted_changes(db)[0]


def test_verdict_waits_for_enough_trades_then_confirms(db, monkeypatch, small_universe):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_verdict_min_trades", 6)
    row = _strategy(db, "channel_breakout")
    change = _adopt(db, row, monkeypatch, small_universe)
    assert change["watch"]["min_trades"] == 6
    for i in range(3):
        _attribution(db, strategy_type="channel_breakout", cause="edge", net_return=0.02,
                     closed_at=NOW + timedelta(days=2 + i), opened_at=NOW + timedelta(days=1 + i))
    review = engine.review_changes(db, now=NOW + timedelta(days=6))
    assert review["reviewed"] == [] and review["pending"][0]["needed"] == 3
    for i in range(3):
        _attribution(db, strategy_type="channel_breakout", cause="signal_wrong", net_return=-0.01,
                     closed_at=NOW + timedelta(days=6 + i), opened_at=NOW + timedelta(days=5 + i))
    review = engine.review_changes(db, now=NOW + timedelta(days=10))
    verdict = review["reviewed"][0]
    assert verdict["verdict"] == "working" and verdict["state"] == "confirmed" and not verdict["reverted"]
    assert verdict["after"]["trades"] == 6 and verdict["after"]["cause_share"] == 0.0
    change = engine.adopted_changes(db)[0]
    assert change["state"] == "confirmed" and change["verdict"] == "working"
    db.refresh(row)
    assert row.parameters["market_gate_sma"] == 20
    # A confirmed change is not judged again.
    assert engine.review_changes(db, now=NOW + timedelta(days=11))["reviewed"] == []


def test_verdict_reverts_a_change_that_is_not_helping(db, monkeypatch, small_universe):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_verdict_min_trades", 5)
    row = _strategy(db, "channel_breakout")
    change = _adopt(db, row, monkeypatch, small_universe)
    # Trades opened before the change do not count, even if they closed after it.
    _attribution(db, strategy_type="channel_breakout", cause="missed_market_move", net_return=-0.05,
                 closed_at=NOW + timedelta(days=1), opened_at=NOW - timedelta(days=1))
    for i in range(5):
        _attribution(db, strategy_type="channel_breakout", cause="missed_market_move", net_return=-0.04,
                     closed_at=NOW + timedelta(days=2 + i), opened_at=NOW + timedelta(days=1 + i),
                     contributing=["market_down"])
    review = engine.review_changes(db, now=NOW + timedelta(days=8))
    verdict = review["reviewed"][0]
    assert verdict["verdict"] == "not_helping" and verdict["state"] == "reverted" and verdict["reverted"]
    assert verdict["after"]["trades"] == 5
    db.refresh(row)
    assert "market_gate_sma" not in row.parameters
    governance = db.scalars(select(AuditLog).where(AuditLog.action == "market_gate_update").order_by(AuditLog.id)).all()
    assert governance[-1].payload["reverted_change"] == change["change_id"]
    # The seed step still leaves the row alone after the revert.
    assert seed.enable_market_gates(db) == []
    assert engine.adopted_changes(db)[0]["state"] == "reverted"


def test_the_acting_forward_judge_defaults_to_the_e_process():
    from app.core.config import Settings

    assert Settings.model_fields["experiment_verdict_method"].default == "e_process"


def test_judge_rules():
    judge = engine.judge
    assert judge({"expectancy_bps": 10.0, "cause_share": 0.8}, {"expectancy_bps": 12.0, "cause_share": 0.8, "trades": 20},
                 max_trades=60) == "working"
    assert judge({"expectancy_bps": 10.0, "cause_share": 0.8}, {"expectancy_bps": 5.0, "cause_share": 0.3, "trades": 20},
                 max_trades=60) == "watching"                      # a rarer cause alone confirms nothing
    assert judge({"expectancy_bps": 10.0, "cause_share": 0.8}, {"expectancy_bps": -5.0, "cause_share": 0.9, "trades": 20},
                 max_trades=60) == "not_helping"
    assert judge({"expectancy_bps": 10.0, "cause_share": 0.8}, {"expectancy_bps": 5.0, "cause_share": 0.6, "trades": 20},
                 max_trades=60) == "watching"                      # mixed: keep watching
    assert judge({"expectancy_bps": 10.0, "cause_share": 0.8}, {"expectancy_bps": 5.0, "cause_share": 0.6, "trades": 60},
                 max_trades=60) == "inconclusive"
    assert judge({"expectancy_bps": None, "cause_share": None}, {"expectancy_bps": 5.0, "cause_share": 0.6, "trades": 20},
                 max_trades=60) == "inconclusive"


# ------------------------------------------------------------- gate replay

def test_earnings_gate_blocks_the_sessions_before_a_report():
    frame = _walk(rows=30, seed=1)
    frame[REPORT_DAY_COLUMN] = 0.0
    frame.loc[10, REPORT_DAY_COLUMN] = 1.0
    allowed = gate_replay.earnings_gate_on(frame, 3)
    # Decided on bar t, bought on t + 1: the report is on the buy day (t = 9) or up to 3 sessions later (t = 6).
    assert allowed[5] and not allowed[6] and not allowed[9] and allowed[10]
    assert gate_replay.earnings_gate_on(frame, 0).all()
    assert gate_replay.earnings_gate_on(frame.drop(columns=[REPORT_DAY_COLUMN]), 5).all()


@pytest.mark.parametrize("hour,minute", [(7, 0), (12, 0), (16, 30)])
@pytest.mark.parametrize("sessions", [1, 5, 10])
def test_the_replayed_earnings_blackout_is_the_live_one(hour, minute, sessions):
    """The replay counted from the session that reacts, so it began one or two sessions later than paper."""
    from app.services import earnings_calendar, earnings_history

    et, report = ZoneInfo("America/New_York"), date(2026, 10, 14)
    days = [day.strftime("%Y-%m-%d") for day in pd.bdate_range("2026-09-08", "2026-11-20")]
    frame = pd.DataFrame({"date": days, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0})
    events = earnings_history.clean_surprises(pd.DataFrame(
        {"reported_at": [datetime(2026, 10, 14, hour, minute, tzinfo=et)], "surprise_pct": [5.0]}))
    allowed = gate_replay.earnings_gate_on(earnings_history.attach_surprises(frame, events), sessions)
    replay = {days[bar + 1] for bar in range(len(days) - 1) if not allowed[bar]}
    live = {day for day in days if earnings_calendar.dates_in_window(
        [report], datetime.fromisoformat(day + "T10:00:00").replace(tzinfo=et), sessions)}
    assert replay == live and len(live) == sessions + 1


def test_vix_and_market_gates_in_replay():
    frame = _walk(rows=6, seed=2, start="2024-01-02")
    vix = pd.DataFrame({"date": frame["date"], "close": [15, 22, 28, 18, 35, 19]})
    np.testing.assert_array_equal(gate_replay.vix_gate_on(frame, vix, "below", 20), [1, 0, 0, 1, 0, 1])
    np.testing.assert_array_equal(gate_replay.vix_gate_on(frame, vix, "above", 20), [0, 1, 1, 0, 1, 0])
    assert gate_replay.vix_gate_on(frame, None, "below", 20).all()         # fails open, as live
    assert gate_replay.vix_gate_on(frame, vix, None, None).all()
    assert not gate_replay.spy_gate_on(frame, None, 20).any()              # fails closed, as live
    assert gate_replay.spy_gate_on(frame, None, 0).all()
    assert gate_replay.setup_from_parameters({"vix_gate": "not_rising"})["vix_gate"] is None


def test_setup_replay_matches_the_market_gate_script():
    import sys
    from pathlib import Path

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        import run_market_gate_backtest as bt
    finally:
        sys.path.remove(str(scripts))
    frames = {"SPY": _walk(rows=700, seed=11), "QQQ": _walk(rows=700, seed=12)}
    from app.services import meta_label_primary as primary
    replays = {s: primary.replay_signals(f) for s, f in frames.items()}
    for strategy in ("channel_breakout", "ibs_mean_reversion"):
        legacy = bt.simulate(strategy, frames, frames["SPY"], 20, replays)
        new = gate_replay.simulate(strategy, frames, frames["SPY"], {"market_gate_sma": 20}, replays)
        pd.testing.assert_frame_equal(legacy.reset_index(drop=True), new.reset_index(drop=True))
    trades = gate_replay.simulate("channel_breakout", frames, frames["SPY"], {}, replays)
    rows = gate_replay.window_rows(trades, frames)
    assert set(rows) == set(engine.WINDOWS)
    assert rows["all"]["total_profit_bps"] == pytest.approx(rows["all"]["trades"] * rows["all"]["expectancy_bps"], abs=0.1)
    assert gate_replay.window_rows(pd.DataFrame(), frames)["2020+"]["trades"] == 0


# ------------------------------------------------------- wiring and surfaces

def test_per_strategy_earnings_blackout():
    assert strategy_blackout_sessions(None) is None and strategy_blackout_sessions({}) is None
    assert strategy_blackout_sessions({"earnings_blackout_sessions": 0}) == 0
    assert strategy_blackout_sessions({"earnings_blackout_sessions": "20"}) == 20
    assert strategy_blackout_sessions({"earnings_blackout_sessions": "x"}) is None
    # A strategy that turned its blackout off is not blocked by the account-wide one.
    assert earnings_blackout("AAPL", NOW, sessions=0, fetch=lambda symbol: [NOW.date()]) is None


def test_jobs_route_and_scoreboard_are_wired(db, monkeypatch, small_universe):  # noqa: F811
    beat = celery_app.conf.beat_schedule
    assert beat["experiment-engine"]["task"] == "app.tasks.jobs.experiment_engine_job"
    assert beat["experiment-verdict"]["task"] == "app.tasks.jobs.experiment_verdict_job"
    assert celery_app.conf.task_routes["app.tasks.jobs.experiment_engine_job"] == {"queue": "learning"}
    assert celery_app.conf.task_routes["app.tasks.jobs.experiment_verdict_job"] == {"queue": "learning"}
    assert required_role("GET", "/stock-paper/learning-experiments") == "viewer"
    from app.services.learning_scoreboard import build_learning_scoreboard

    monkeypatch.setattr("app.services.stock_paper_ledger.active_paper_broker_name", lambda: "alpaca_paper")
    row = _strategy(db, "channel_breakout")
    change = _adopt(db, row, monkeypatch, small_universe)
    changes = {c["key"]: c for c in build_learning_scoreboard(db, now=NOW + timedelta(days=1))["changes"]}
    item = changes[f"experiment:{change['change_id']}"]
    assert item["strategy_type"] == "channel_breakout" and item["state"] == "watching"
    assert item["before"]["trades"] == 5 and item["after"]["trades"] == 0


def test_real_replay_runs_end_to_end(db, monkeypatch, small_universe):  # noqa: F811
    """The unfaked path: synthetic history, real replay, real decision, JSON-safe ledger."""
    _strategy(db, "channel_breakout")
    _repeat_market_losses(db, "channel_breakout")
    result = engine.run_experiment_engine(db, now=NOW, **small_universe)
    assert result["status"] == "complete" and result["planned"] == 1 and result["errors"] == []
    payload = db.scalar(select(AuditLog).where(AuditLog.action == engine.ACTION_EXPERIMENT)).payload
    assert set(payload["rows"]["baseline"]) == set(engine.WINDOWS)
    assert {"trades", "expectancy_bps", "total_profit_bps", "portfolio_max_drawdown"} <= set(payload["rows"]["baseline"]["all"])
    assert payload["decision"]["rule"] == engine.RULE


# ------------------------------------------------------- successor proposals

RSI2_RULE = {"entry": [{"f": "rsi_2", "op": "<", "v": 15}], "exit": [{"f": "rsi_2", "op": ">", "v": 70}]}


def test_a_lesson_on_a_frozen_rule_row_becomes_a_proposal_and_never_changes_the_row(db, monkeypatch, small_universe):  # noqa: F811
    from app.services.forward_experiments import PARAMETER_KEY

    parameters = {"rule": RSI2_RULE, "stop_loss_pct": 0.1, "take_profit_pct": 0.0, "max_holding_sessions": 10,
                  "symbol_scope": ["AAPL"], PARAMETER_KEY: {"candidate": 2}}
    frozen = _strategy(db, "rule_1cd460d679", dict(parameters), status="paper_trading_candidate")
    _repeat_market_losses(db, "rule_1cd460d679")
    simulate = _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "sma20": (12.0, 0.15, 150)})
    result = engine.run_experiment_engine(db, now=NOW, simulate=simulate, **small_universe)
    assert result["errors"] == [] and result["adopted"] == []
    assert [(e["strategy_type"], e["template"], e["adopted"], e["applied"], e["proposal"])
            for e in result["experiments"]] == [("rule_1cd460d679", "market_gate", "sma20", False, True)]
    db.refresh(frozen)
    assert frozen.parameters == parameters                       # the pre-registered row is untouched
    assert engine.adopted_changes(db) == []
    row = db.scalars(select(AuditLog).where(AuditLog.event_type == engine.EVENT,
                                            AuditLog.action == engine.ACTION_EXPERIMENT)).one()
    assert row.status == "proposed" and row.message.startswith("successor proposal, frozen row unchanged")
    proposals = engine.successor_proposals(db)
    assert [(p["strategy_type"], p["template"], p["proposed"], p["applied"]) for p in proposals] == [
        ("rule_1cd460d679", "market_gate", "sma20", False)]
    assert proposals[0]["proposed_setup"]["market_gate_sma"] == 20 and proposals[0]["lesson_attribution_ids"]
    assert engine.experiment_ledger(db)["successor_proposals"] == proposals


def test_a_frozen_row_plans_a_proposal_only_when_its_row_is_given_and_replayable():
    gate_replay.register_rule_rows({"rule_abc": {"rule": RSI2_RULE}, "rule_open": {"rule": {**RSI2_RULE, "timing": "open"}}})
    try:
        lessons = [_lesson("rule_abc", "missed_market_move", 4, {"gave_back_gains": 3}), _lesson("rule_open", "missed_market_move", 4)]
        rows = {"rule_abc": object(), "rule_open": object()}
        plan = engine.plan_experiments(lessons, {}, now=NOW, history=[], cooldown_days=28, max_experiments=5,
                                       frozen=set(rows), frozen_rows=rows)
        # A trading row has trades to judge an exit change on, so every template kind may be proposed.
        assert {(p["strategy_type"], p["template"], p["proposal"]) for p in plan["planned"]} == {
            ("rule_abc", "market_gate", True), ("rule_abc", "time_stop", True)}
        assert {s["strategy_type"]: s["reason"] for s in plan["skipped"]} == {
            "rule_open": engine.FROZEN_NOT_REPLAYABLE_REASON}
        # Without the rows (older callers) a frozen row is skipped as before.
        plan = engine.plan_experiments(lessons, {}, now=NOW, history=[], cooldown_days=28, max_experiments=5,
                                       frozen=set(rows))
        assert plan["planned"] == [] and {s["reason"] for s in plan["skipped"]} == {engine.FROZEN_REASON}
    finally:
        gate_replay.register_rule_rows({})


def test_the_replay_trades_a_registered_rule_row_with_its_own_rule_scope_and_exits():
    from app.services.strategies import rules

    frames = {"SPY": _walk(rows=400, seed=3, start="2024-01-02"), "AAPL": _walk(rows=400, seed=4, start="2024-01-02")}
    gate_replay.register_rule_rows({"rule_abc": {"rule": RSI2_RULE, "symbol_scope": ["AAPL"],
                                                 "max_holding_sessions": 4, "stop_loss_pct": 0.07}})
    try:
        assert gate_replay.replayable("rule_abc") and not gate_replay.replayable("rule_other")
        assert gate_replay.scope("rule_abc", list(frames)) == ["AAPL"]
        expected = np.asarray(rules.entry_signals(frames["AAPL"].reset_index(drop=True), RSI2_RULE), dtype=bool)
        fired = gate_replay.entries("rule_abc", frames["AAPL"], {})
        assert fired.any() and (fired <= expected).all()
        barrier = gate_replay.barrier_for("rule_abc", {})
        assert (barrier.stop_loss_pct, barrier.take_profit_pct, barrier.max_holding_days) == (0.07, 0.0, 4)
        assert gate_replay.barrier_for("rule_abc", {"max_holding_sessions": 6}).max_holding_days == 6
        assert gate_replay.exit_signals_for("rule_abc", frames["AAPL"]) is not None
        trades = gate_replay.simulate("rule_abc", frames, frames["SPY"], {}, None, calibration=None)
        assert len(trades) and set(trades["symbol"]) == {"AAPL"} and set(trades["strategy"]) == {"rule_abc"}
    finally:
        gate_replay.register_rule_rows({})
    assert gate_replay.rule_replay_problem({"rule": {"all": []}}) is not None
    assert gate_replay.rule_replay_problem({"rule": RSI2_RULE}) is None
