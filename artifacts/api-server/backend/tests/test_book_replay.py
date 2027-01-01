"""The book replay fills slots as the paper account can, and replays discovered rules."""
import numpy as np
import pandas as pd
import pytest

import app.models  # noqa: F401  register all tables
from app.services import book_replay, gate_replay
from app.services.experiment_engine import LazyReplays

DATES = pd.bdate_range("2026-01-01", periods=30).strftime("%Y-%m-%d")
ONE_SLOT = {"caps": {"total": 1, "strategy": 5, "sector": 3}}


def _flat():
    return pd.DataFrame({"date": DATES, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6})


def _trade(symbol, entry, leave, barrier):
    return {"symbol": symbol, "strategy": "a", "entry_idx": entry, "exit_idx": leave, "entry_date": DATES[entry],
            "exit_date": DATES[leave], "decision_date": DATES[entry - 1], "barrier": barrier, "net_return": 0.0,
            "confidence": 0.6, "live_rank": 0}


@pytest.mark.parametrize("barrier,free_at_the_open", [
    ("stop_loss", False), ("take_profit", False),
    ("stop_loss_gap", True), ("take_profit_gap", True), ("vertical", True), ("indicator", True)])
def test_a_slot_is_free_only_after_the_sale_that_frees_it(barrier, free_at_the_open):
    """A position stopped out during day 5 was replaced at that day's open, hours before."""
    rows = pd.DataFrame([_trade("AAPL", 1, 5, barrier), _trade("MSFT", 5, 9, "vertical"), _trade("PEP", 6, 9, "vertical")])
    frames = {symbol: _flat() for symbol in ("AAPL", "MSFT", "PEP")}
    kept = list(book_replay.allocate(rows, frames, ONE_SLOT)["symbol"])
    assert kept == ["AAPL", "MSFT" if free_at_the_open else "PEP"]


def test_a_stop_during_the_day_still_starts_the_cooldown():
    rows = pd.DataFrame([_trade("AAPL", 1, 5, "stop_loss"), _trade("AAPL", 6, 9, "vertical"), _trade("AAPL", 8, 12, "vertical")])
    kept = book_replay.allocate(rows, {"AAPL": _flat()}, {**ONE_SLOT, "stop_cooldown": 3})
    assert list(kept["entry_idx"]) == [1, 8]


def test_a_discovered_rule_can_be_replayed():
    """It has no replayed signals of its own, and looking its confidence up there ended the whole experiment."""
    random = np.random.default_rng(1)
    close = 100 * np.exp(np.cumsum(random.normal(0.0006, 0.02, 700)))
    opened = close * np.exp(random.normal(0, 0.004, 700))
    frames = {"AAPL": pd.DataFrame({
        "date": pd.bdate_range("2022-01-03", periods=700).strftime("%Y-%m-%d"), "open": opened,
        "high": np.maximum(opened, close) * 1.004, "low": np.minimum(opened, close) * 0.996, "close": close,
        "volume": 5e6})}
    parameters = {"rule": {"entry": [{"f": "rsi_2", "op": "<", "v": 10}], "exit": []}, "symbol_scope": ["AAPL"]}
    try:
        assert not gate_replay.register_rule_rows({"rule_test": parameters})
        rows = book_replay.candidates(frames, None, LazyReplays(frames), {"rule_test": {}}, vix=None, calibration=None)
    finally:
        gate_replay.register_rule_rows({})
    assert len(rows) and set(rows["confidence"]) == {0.6}
