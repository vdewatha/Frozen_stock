"""One setting, one change under judgement: taking a change back must never undo or restore the wrong value."""
from __future__ import annotations

from datetime import timedelta

from app.core.config import settings
from app.services import experiment_engine as engine
from tests.test_experiment_engine import (  # noqa: F401  (fixtures)
    NOW,
    _adopt,
    _attribution,
    _fake_replay,
    _strategy,
    db,
    small_universe,
)


def _bad_trades(db, start, count=5):  # noqa: F811
    for i in range(count):
        _attribution(db, strategy_type="channel_breakout", cause="missed_market_move", net_return=-0.04,
                     opened_at=start + timedelta(days=1 + i), closed_at=start + timedelta(days=2 + i),
                     contributing=["market_down"])


def _sma50_is_best(monkeypatch):
    return _fake_replay(monkeypatch, {"baseline": (5.0, 0.20, 200), "sma50": (12.0, 0.15, 150)}, baseline_label="sma20")


def test_a_setting_still_being_judged_is_not_changed_again(db, monkeypatch, small_universe):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_verdict_min_trades", 5)
    row = _strategy(db, "channel_breakout")
    first = _adopt(db, row, monkeypatch, small_universe)
    assert first["state"] == "watching" and row.parameters["market_gate_sma"] == 20
    # The lesson keeps repeating and the 28 days are over, but the first change has no verdict yet.
    later = NOW + timedelta(days=35)
    _bad_trades(db, NOW, count=4)
    run = engine.run_experiment_engine(db, now=later, simulate=_sma50_is_best(monkeypatch), **small_universe)
    assert run["planned"] == 0 and run["adopted"] == []
    assert "still being judged" in run["skipped"][0]["reason"]
    db.refresh(row)
    assert row.parameters["market_gate_sma"] == 20
    # Once it is judged (here: taken back) the setting can be tested again.
    _bad_trades(db, later, count=1)
    assert engine.review_changes(db, now=later + timedelta(days=5))["reviewed"][0]["reverted"]
    db.refresh(row)
    assert "market_gate_sma" not in row.parameters
    plan = engine.run_experiment_engine(db, now=later + timedelta(days=6), simulate=_sma50_is_best(monkeypatch), **small_universe)
    assert plan["planned"] == 1


def test_a_value_someone_set_since_is_left_alone_and_ends_the_judgement(db, monkeypatch, small_universe):  # noqa: F811
    monkeypatch.setattr(settings, "experiment_verdict_min_trades", 5)
    row = _strategy(db, "channel_breakout")
    change = _adopt(db, row, monkeypatch, small_universe)
    row.parameters = {**row.parameters, "market_gate_sma": 50}  # a person's own choice
    db.flush()
    assert engine.revert_change(db, change, now=NOW, reason="test") is False
    _bad_trades(db, NOW)
    verdict = engine.review_changes(db, now=NOW + timedelta(days=8))["reviewed"][0]
    db.refresh(row)
    assert row.parameters["market_gate_sma"] == 50
    assert (verdict["verdict"], verdict["state"], verdict["reverted"]) == ("inconclusive", "closed", False)
    assert "changed again since" in verdict["reason"]
    # The setting is free to be tested again, now against the person's value.
    assert engine.review_changes(db, now=NOW + timedelta(days=9))["pending"] == []


def test_an_improvement_proven_on_a_setting_someone_changed_does_not_ease_later_tests(db, monkeypatch, small_universe):  # noqa: F811
    row = _strategy(db, "channel_breakout")
    change = _adopt(db, row, monkeypatch, small_universe)
    row.parameters = {**row.parameters, "market_gate_sma": 50}
    db.flush()
    seen = {}

    def proven(_db, judged, *, state, **_):
        state["changes"][judged["change_id"]] = {"index": 1, "levels": [], "discovered": True}
        seen.update(state)
        return {"method": "e_process", "verdict": "working", "trades": 40}

    monkeypatch.setattr(engine, "_e_process_safe", proven)
    verdict = engine.review_changes(db, now=NOW + timedelta(days=8))["reviewed"][0]
    assert verdict["state"] == "closed"
    assert seen["changes"][change["change_id"]]["discovered"] is False
