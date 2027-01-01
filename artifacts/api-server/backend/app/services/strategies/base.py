from __future__ import annotations

import logging
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExitPolicy:
    """A strategy's own exit plan for paper execution.

    ``None`` for a percentage means "use the risk-rule default"
    (``position_stop_loss_pct`` / ``position_take_profit_pct``); ``0`` means
    "no leg" (a stop-only entry is sent as an OTO order).  The catastrophe stop
    is the broker-side stop leg.  ``max_holding_sessions`` is a time stop in
    completed regular sessions since the entry session (the backtester's
    ``max_holding_days``), and ``indicator_exit`` makes the paper cycle consult
    :meth:`BaseStrategy.exit_signal` on completed daily bars.
    ``sell_signal_exit=False`` stops a strategy SELL from closing the
    position, for strategies whose backtests never exited on one (the
    backtester exits only on the stop, target, time stop and ``exit_signal``).
    """

    stop_loss_pct: Optional[float] = None
    take_profit_pct: Optional[float] = None
    max_holding_sessions: Optional[int] = None
    indicator_exit: bool = False
    sell_signal_exit: bool = True


@dataclass
class StrategySignalResult:
    action: str
    probability_up: float
    probability_down: float
    confidence: float
    reason: str
    features: dict


class BaseStrategy(ABC):
    name: str
    slug: str
    # Strategies that declare an exit policy / symbol scope override these.
    # ``None`` keeps today's defaults: risk-rule bracket legs, SELL-signal
    # exits only, and the whole paper execution universe.
    default_exit_policy: Optional[ExitPolicy] = None
    default_symbol_scope: Optional[tuple[str, ...]] = None
    # Strategies that decide on completed daily bars only need a recent price
    # for the limit order, so their paper orders tolerate a minute feed that is
    # merely late (see ``stock_paper_ledger.DAILY_BAR_MAX_MINUTE_BAR_AGE``).
    daily_bar_execution: bool = False
    # True when the signal is computed from completed daily bars alone, so a
    # minute missing earlier in the session cannot change it. It loosens only
    # that check: entry times stay as they are and the newest minute must still
    # be fresh. The default refuses, so a new strategy has to declare it. A
    # ``daily_bar_execution`` strategy needs no declaration
    # (``strategy_execution_policy.needs_every_minute``).
    reads_daily_bars_only: bool = False

    def __init__(self, parameters: Optional[dict] = None) -> None:
        self.parameters = parameters or {}

    @abstractmethod
    def generate_signal(self, symbol: str, data: pd.DataFrame) -> StrategySignalResult:
        raise NotImplementedError

    def exit_signal(self, symbol: str, data: pd.DataFrame, entry_index: int) -> Optional[str]:
        """Optional indicator exit for an open long position.

        ``data`` holds completed bars only (the last row is the latest
        completed bar) and ``entry_index`` is the positional row of the entry
        bar inside ``data``. Return a short reason string to exit at the next
        open, or ``None`` to keep holding. The default never exits, so
        strategies without an indicator exit rely on the stop, target and time
        stop only.
        """
        return None

    def exit_policy(self) -> Optional[ExitPolicy]:
        """The declared exit policy with per-row parameter overrides applied.

        ``parameters`` may override ``stop_loss_pct`` (0 < x < 1),
        ``take_profit_pct`` (>= 0; 0 = no take-profit leg) and
        ``max_holding_sessions`` (>= 1).  Invalid overrides are ignored so a bad
        row can never remove the declared catastrophe stop.
        """
        policy = self.default_exit_policy
        if policy is None:
            return None
        stop = _float_param(self.parameters.get("stop_loss_pct"), lambda v: 0 < v < 1)
        take = _float_param(self.parameters.get("take_profit_pct"), lambda v: v >= 0)
        hold = _float_param(self.parameters.get("max_holding_sessions"), lambda v: v >= 1 and v == int(v))
        return ExitPolicy(
            stop_loss_pct=stop if stop is not None else policy.stop_loss_pct,
            take_profit_pct=take if take is not None else policy.take_profit_pct,
            max_holding_sessions=int(hold) if hold is not None else policy.max_holding_sessions,
            indicator_exit=policy.indicator_exit,
            sell_signal_exit=policy.sell_signal_exit,
        )

    def symbol_scope(self) -> Optional[frozenset[str]]:
        """Symbols this strategy may trade; ``None`` = the whole universe.

        ``parameters["symbol_scope"]`` (a list or a comma-separated string)
        overrides the class default.
        """
        raw = self.parameters.get("symbol_scope", self.default_symbol_scope)
        if raw is None:
            return None
        if isinstance(raw, str):
            raw = raw.split(",")
        symbols = frozenset(str(item).strip().upper() for item in raw if str(item).strip())
        return symbols or None


# ---------------------------------------------------------- prepared signals
#
# ``run_backtest`` asks for a signal on every prefix of one frame.  A strategy
# may opt in to computing its indicators once for that frame by defining
#
#     @prepares(generate_signal)
#     def prepare_signals(self, symbol, prices) -> Optional[PreparedSignals]
#
# whose result, called with ``rows``, must equal
# ``generate_signal(symbol, prices.iloc[:rows])`` bit for bit.  ``rows`` is the
# number of completed bars, so row ``rows - 1`` is the last one it may use, and
# every indicator must be causal (row i computed from rows <= i, the same way
# whether or not later rows exist).  Returning None means "not for this frame".
PreparedSignals = Callable[[int], StrategySignalResult]


def prepares(generate_signal: Callable) -> Callable[[Callable], Callable]:
    """Declare which ``generate_signal`` a ``prepare_signals`` method reproduces."""
    def mark(prepare: Callable) -> Callable:
        prepare.prepared_for = generate_signal  # type: ignore[attr-defined]
        return prepare
    return mark


def prepared_signals(strategy: BaseStrategy, symbol: str, prices: pd.DataFrame,
                     cls: Optional[type] = None, *, method: str = "prepare_signals") -> Optional[PreparedSignals]:
    """The strategy's prepared signals for ``prices``, or None to call ``generate_signal`` per bar.

    Used only when the ``generate_signal`` in effect is the very function the
    method was written for, so a subclass, wrapper or patch that replaces it is
    never bypassed.  The lookup is on the class because the gate wrappers
    forward unknown instance attributes to the strategy inside them.  ``cls``
    asks about a base class of the strategy (see ``market_hedge.fenced_class``);
    ``method`` is ``prepare_entries`` for the signals of ``prepared_buys``.
    """
    cls = cls or type(strategy)
    prepare = getattr(cls, method, None)
    source = getattr(prepare, "prepared_for", None)
    if source is None or getattr(cls, "generate_signal", None) is not source:
        return None
    if "generate_signal" in getattr(strategy, "__dict__", {}):
        return None
    try:
        return prepare(strategy, symbol, prices)
    except Exception:  # bad parameters or data: let generate_signal report it on the bar where it matters
        logger.debug("%s failed for %s", method, cls.__name__, exc_info=True)
        return None


def prepared_buys(strategy: BaseStrategy, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
    """Signals for a caller that acts only on a BUY: every BUY and its confidence are ``generate_signal``'s.

    On other bars the action is not BUY and nothing else may be read. A model
    strategy can then leave out the fits that could not have led to a buy
    (``prepare_entries``); the others give their prepared signals.
    """
    return (prepared_signals(strategy, symbol, prices, method="prepare_entries")
            or prepared_signals(strategy, symbol, prices))


def gated_buys(gate, inner: BaseStrategy, symbol: str, prices: pd.DataFrame) -> Optional[PreparedSignals]:
    """``prepare_entries`` of a wrapper that only ever withholds a BUY: it is asked where its inner strategy would buy."""
    buys = prepared_buys(inner, symbol, prices) or (lambda rows: inner.generate_signal(symbol, prices.iloc[:rows]))

    def entry(rows: int) -> StrategySignalResult:
        found = buys(rows)
        return gate.generate_signal(symbol, prices.iloc[:rows]) if found.action == "BUY" else found

    return entry


def float_closes(prices: pd.DataFrame) -> Optional[pd.Series]:
    """The close column when it is plain float64, the only type prepared signals support.

    Other types (strings, Decimal, nullable, integer) can convert differently,
    or fail, depending on which rows a prefix contains.
    """
    close = prices["close"] if "close" in prices else None
    return close if isinstance(close, pd.Series) and close.dtype == np.float64 else None


def valid_history_by_rows(close: pd.Series, required_rows: int) -> np.ndarray:
    """``has_valid_history(prices.iloc[:rows], required_rows)`` for rows 0..len, from float64 closes."""
    if required_rows < 1:
        raise ValueError("required_rows must be at least 1")
    invalid = np.concatenate([[0], np.cumsum(~(close.to_numpy() > 0))])  # NaN > 0 is False
    valid = np.zeros(len(invalid), dtype=bool)
    valid[required_rows:] = invalid[required_rows:] == invalid[:-required_rows]
    return valid


def _float_param(value, valid) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    return numeric if math.isfinite(numeric) and valid(numeric) else None


def clamp(value: float, minimum: float = 0.0, maximum: float = 1.0) -> float:
    """Bound ``value`` to ``[minimum, maximum]``.

    Non-finite input (NaN from a warm-up window, inf from a zero divisor) maps
    to the neutral midpoint.  Python's ``min``/``max`` silently turn NaN into
    the upper bound, which previously reported warm-up signals as 100%
    confident.
    """
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return (minimum + maximum) / 2
    if not math.isfinite(numeric):
        return (minimum + maximum) / 2
    return max(minimum, min(maximum, numeric))


def neutral_signal(reason: str, features: Optional[dict] = None) -> StrategySignalResult:
    """A HOLD that no confidence gate (>= 0.55) can act on."""
    return StrategySignalResult(
        action="HOLD",
        probability_up=0.5,
        probability_down=0.5,
        confidence=0.5,
        reason=reason,
        features=features or {},
    )


def has_valid_history(data: pd.DataFrame, required_rows: int) -> bool:
    """True when the frame has enough finite, positive closes for a window."""
    if data is None or "close" not in data or len(data) < required_rows:
        return False
    close = pd.to_numeric(data["close"], errors="coerce")
    tail = close.iloc[-required_rows:]
    return bool(tail.notna().all() and (tail > 0).all())


def rsi(close: pd.Series, window: int = 14) -> pd.Series:
    """Simple-average RSI with explicit flat-market handling.

    With no losses the RSI is 100 only when there were gains; a completely
    flat window is 50 (no momentum), not 0.  The previous ``loss.replace(0,
    1e-9)`` mapped a flat window to RSI 0, i.e. maximally "oversold", which
    fired mean-reversion BUY signals on halted or stale prices.
    """
    delta = close.diff()
    gain = delta.clip(lower=0).rolling(window).mean()
    loss = -delta.clip(upper=0).rolling(window).mean()
    values = 100 - (100 / (1 + gain / loss.where(loss != 0)))
    values = values.mask((loss == 0) & (gain > 0), 100.0)
    values = values.mask((loss == 0) & (gain == 0), 50.0)
    return values
