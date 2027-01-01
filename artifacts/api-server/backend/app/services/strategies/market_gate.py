"""The SPY market gate inside a backtest.

Paper trading applies ``market_gate_sma`` outside the strategy, in the entry
protections (``app/services/market_gate.py``): no new long while SPY's last
completed close is at or below the average of its last N closes.  A backtest
that calls the strategy directly never saw that rule, so a gated row was
tested as if it bought through every market drop.

``get_strategy(..., market_prices=frame)`` wraps a gated row with this class,
which turns the strategy's BUY into a HOLD on the bars where the paper gate
would have withheld it.  The decision uses the same ``above_sma`` on SPY's
close of the decision bar's date (the last completed bar; the backtester fills
at the next open), and a missing or too-short SPY history fails closed, as it
does in paper trading.  Sells and exits are not touched.

Only backtests pass ``market_prices``.  The paper cycle calls ``get_strategy``
without it and keeps applying the gate in the entry protections, once.
"""
from __future__ import annotations

import bisect
from dataclasses import replace
from typing import Any, Optional

import numpy as np
import pandas as pd

from app.services.market_gate import MARKET_SYMBOL, above_sma, gate_window
from app.services.strategies.base import BaseStrategy, PreparedSignals, StrategySignalResult, prepared_buys, prepared_signals, prepares


def _bar_dates(frame: Optional[pd.DataFrame]) -> list[Optional[str]]:
    if frame is None or "date" not in frame or not len(frame):
        return []
    stamps = pd.to_datetime(frame["date"], errors="coerce", utc=True)
    return [None if pd.isna(stamp) else stamp.strftime("%Y-%m-%d") for stamp in stamps]


class MarketGatedStrategy:
    """Wraps a strategy so its BUYs pass only while SPY is above its N-day average."""

    def __init__(self, inner: BaseStrategy, window: int, market_prices: Optional[pd.DataFrame]) -> None:
        self._inner = inner
        self.window = int(window)
        dates = _bar_dates(market_prices)
        if dates and "close" in market_prices:
            above = above_sma(market_prices["close"], self.window)
            close = pd.to_numeric(market_prices["close"], errors="coerce").astype(float).to_numpy()
            rows = sorted((day, bool(flag), float(value)) for day, flag, value in zip(dates, above, close)
                          if day is not None)
        else:
            rows = []
        self._dates = [row[0] for row in rows]
        self._above = [row[1] for row in rows]
        self._close = [row[2] for row in rows]

    def __getattr__(self, name: str) -> Any:
        # slug, name, parameters, exit_signal, exit_policy, symbol_scope, ...
        return getattr(self._inner, name)

    def market_state(self, on: Optional[str]) -> dict:
        """The gate on the last SPY bar dated on or before ``on`` (ISO date); closed when there is none."""
        index = bisect.bisect_right(self._dates, on) - 1 if on else -1
        if index < 0 or index + 1 < self.window:
            return {"allowed": False, "window": self.window, "symbol": MARKET_SYMBOL, "bar": None,
                    "reason": f"{MARKET_SYMBOL} history is shorter than {self.window} bars (fail closed)"}
        allowed = self._above[index]
        return {"allowed": allowed, "window": self.window, "symbol": MARKET_SYMBOL, "bar": self._dates[index],
                "close": round(self._close[index], 4) if np.isfinite(self._close[index]) else None,
                "reason": f"{MARKET_SYMBOL} {'above' if allowed else 'at or below'} its {self.window}-day average"}

    def _gated(self, result: StrategySignalResult, on: Optional[str]) -> StrategySignalResult:
        if result.action != "BUY":
            return result
        state = self.market_state(on)
        features = {**(result.features or {}), "market_gate": state}
        if state["allowed"]:
            return replace(result, features=features)
        return replace(result, action="HOLD", features={**features, "gated_action": "BUY"},
                       reason=f"Market gate: {state['reason']} blocks entry. {result.reason}")

    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        dates = _bar_dates(data.iloc[-1:]) if len(data) else []
        return self._gated(self._inner.generate_signal(symbol, data), dates[0] if dates else None)

    @prepares(generate_signal)
    def prepare_signals(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        return self._gate_all(prepared_signals(self._inner, symbol, prices), prices)

    @prepares(generate_signal)
    def prepare_entries(self, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
        return self._gate_all(prepared_buys(self._inner, symbol, prices), prices)

    def _gate_all(self, inner: Optional[PreparedSignals], prices: pd.DataFrame) -> Optional[PreparedSignals]:
        if inner is None:
            return None
        dates = _bar_dates(prices)
        return lambda rows: self._gated(inner(rows), dates[rows - 1] if 0 < rows <= len(dates) else None)


def apply_market_gate(strategy: BaseStrategy, parameters: Optional[dict],
                      market_prices: Optional[pd.DataFrame]) -> BaseStrategy:
    """``strategy`` behind its row's market gate; unchanged when the row has none."""
    window = gate_window(parameters)
    if window <= 0:
        return strategy
    return MarketGatedStrategy(strategy, window, market_prices)  # type: ignore[return-value]
