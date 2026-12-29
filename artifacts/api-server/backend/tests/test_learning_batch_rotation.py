"""The six-hourly research batch reaches every active symbol and tests only what can trade it.

Until 2026-12-28 the batch took the first 25 active symbols in alphabetical
order every time (SPY and QQQ were never tested), paired each with every
strategy row (paused and retired ones too) and ran strategies on symbols
outside their scope.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db import schema  # noqa: F401  register all tables
from app.db.base import Base
from app.models import Asset, StockLearningWorkerDispatch as Dispatch, Strategy
from app.services.learning_batch import plan_learning_scopes, rotate
from app.tasks import jobs

MA = {"short_window": 20, "long_window": 50}
RULE = {"rule": {"entry": [{"f": "ret_5", "op": "<", "v": -0.05}], "exit": [{"f": "dist_sma_5", "op": ">", "v": 0}]}}


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _assets(db, symbols, active=True):
    for symbol in symbols:
        db.add(Asset(symbol=symbol, name="x", asset_type="stock", is_active=active))
    db.commit()


def _strategy(db, slug, parameters=None, status="shadow", active=True, name=None):
    db.add(Strategy(name=name or slug, strategy_type=slug, parameters=parameters or {}, is_active=active,
                    current_status=status))
    db.commit()


def _plan(db, **kwargs):
    with patch("app.services.parameter_application.agenda_strategy_order", side_effect=lambda _db, rows: rows):
        return plan_learning_scopes(db, **kwargs)


def _batch(db):
    with patch.object(jobs, "_run_job", lambda _name, work: work(db)), \
            patch.object(jobs.strategy_learning_scope_job, "apply_async",
                         side_effect=lambda **kwargs: SimpleNamespace(id=kwargs["task_id"])), \
            patch("app.services.parameter_application.agenda_strategy_order", side_effect=lambda _db, rows: rows):
        return jobs.strategy_learning_batch_job.run()


def test_successive_batches_rotate_through_every_active_symbol(db):
    symbols = [f"S{index:02d}" for index in range(60)]
    _assets(db, symbols)
    _assets(db, ["OFF"], active=False)
    _strategy(db, "moving_average_crossover", MA)

    first, second, third = _batch(db), _batch(db), _batch(db)
    assert first["symbols"] == symbols[:25] and first["rotation_after"] is None
    assert second["symbols"] == symbols[25:50] and second["rotation_after"] == "S24"
    assert third["symbols"] == symbols[50:] + symbols[:15]  # wraps at the end of the alphabet
    assert set(first["symbols"]) | set(second["symbols"]) | set(third["symbols"]) == set(symbols)
    assert first["active_symbols"] == 60 and first["queued_scopes"] == 25
    assert db.query(Dispatch).count() == 75 and db.query(Dispatch).filter(Dispatch.symbol == "OFF").count() == 0


def test_a_universe_smaller_than_the_limit_is_taken_whole_once(db):
    _assets(db, ["AAPL", "MSFT", "SPY"])
    _strategy(db, "moving_average_crossover", MA)
    assert _batch(db)["symbols"] == ["AAPL", "MSFT", "SPY"]
    assert _batch(db)["symbols"] == ["AAPL", "MSFT", "SPY"]  # after SPY the rotation starts over
    assert _plan(db, limit_symbols=2)["symbols"] == ["AAPL", "MSFT"]


def test_rotation_continues_after_a_symbol_that_was_deactivated():
    assert rotate(["A", "C", "D"], "B", 2) == ["C", "D"]
    assert rotate(["A", "C", "D"], "D", 2) == ["A", "C"]
    assert rotate(["A", "C", "D"], "ZZZ", 5) == ["A", "C", "D"]
    assert rotate(["A", "C", "D"], None, 2) == ["A", "C"]
    assert rotate([], "A", 5) == []


def test_a_strategy_is_paired_only_with_the_symbols_it_trades(db):
    _assets(db, ["AAPL", "IWM", "MSFT", "QQQ", "SPY"])
    _strategy(db, "moving_average_crossover", MA)
    _strategy(db, "ibs_mean_reversion", {"entry_threshold": 0.1})  # class scope: SPY, QQQ, IWM, DIA
    _strategy(db, "rsi2_pullback", {"symbol_scope": ["SPY", "AAPL"]})  # the row's own scope
    plan = _plan(db)
    by_strategy = {slug: sorted(symbol for symbol, strategy in plan["scopes"] if strategy == slug)
                   for slug in plan["strategies"]}
    assert by_strategy == {"moving_average_crossover": ["AAPL", "IWM", "MSFT", "QQQ", "SPY"],
                           "ibs_mean_reversion": ["IWM", "QQQ", "SPY"],
                           "rsi2_pullback": ["AAPL", "SPY"]}


def test_a_symbol_no_strategy_trades_takes_no_place_in_the_rotation(db):
    _assets(db, ["AAPL", "MSFT", "QQQ", "SPY"])
    _strategy(db, "ibs_mean_reversion", {"entry_threshold": 0.1})
    plan = _plan(db, limit_symbols=1)
    assert plan["symbols"] == ["QQQ"] and plan["eligible_symbols"] == 2 and plan["active_symbols"] == 4
    assert _batch(db)["symbols"] == ["QQQ", "SPY"]


def test_paused_retired_inactive_and_nothing_to_test_rows_are_left_out(db):
    _assets(db, ["AAPL", "SH", "SPY"])
    _strategy(db, "moving_average_crossover", MA, status="retired")
    _strategy(db, "macd_momentum", {"market_gate_sma": 50}, status="paused")
    _strategy(db, "trend_pullback", {}, active=False)
    _strategy(db, "rsi_mean_reversion", {}, status="shadow")
    _strategy(db, "bollinger_mean_reversion", {}, status="research")
    _strategy(db, "channel_breakout", {}, status="paper_trading_candidate")
    # No setting to test: the row's scope would run a baseline and store nothing.
    _strategy(db, "ensemble", {})
    _strategy(db, "market_hedge", {"symbol_scope": ["SH"]}, status="paper_trading_candidate")
    _strategy(db, "rule_abc", RULE, status="paper_trading_candidate")
    _strategy(db, "passive_arm", {}, status="target_weight_active")  # no indicator class at all
    plan = _plan(db)
    assert plan["strategies"] == ["bollinger_mean_reversion", "channel_breakout", "rsi_mean_reversion"]
    assert plan["symbols"] == ["AAPL", "SH", "SPY"] and len(plan["scopes"]) == 9
    result = _batch(db)
    assert result["strategies"] == plan["strategies"] and result["queued_scopes"] == 9
    assert {row.strategy_slug for row in db.query(Dispatch)} == set(plan["strategies"])


def test_a_batch_with_nothing_to_test_plans_no_scope(db):
    _assets(db, ["AAPL"])
    _strategy(db, "ensemble", {})
    result = _batch(db)
    assert (result["status"], result["queued_scopes"], result["symbols"], result["strategies"]) == ("queued", 0, [], [])
    assert db.query(Dispatch).count() == 0
