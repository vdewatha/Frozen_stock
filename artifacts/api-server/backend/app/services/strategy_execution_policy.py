"""Per-strategy paper execution policy: symbol scope and exit plan.

A strategy class may declare ``default_exit_policy`` and
``default_symbol_scope`` (see ``app/services/strategies/base.py``); a Strategy
row's ``parameters`` can override both.  Strategies that declare neither keep
today's behaviour: the risk-rule bracket legs, SELL-signal exits and the whole
paper execution universe.

Exit timing (paper vs backtest).  Both decide on *completed* daily bars only.
The backtester fills an indicator or time-stop exit at the next bar's open.
The paper cycle evaluates the same rule on the trusted daily frame, which
withholds today's in-progress bar, so a condition set by session D's close is
acted on by the first regular-session cycle of session D+1 (from the open on,
once the daily import has stored bar D), as a limit sell at the current
intraday reference price.  Fills therefore land near, not exactly at, the
next open.  The time stop counts NYSE sessions from the entry session
(inclusive) to today (exclusive), which equals the backtester's
``holding_days = idx - entry_idx`` and does not depend on the daily import.

Entry timing (daily-bar strategies).  The backtester decides an entry on the
completed bars through session D-1 and fills it at session D's open
(``execution_model = "next_open_no_lookahead"``).  The paper cycle sees the
same completed bars all through session D, so for strategies with
``daily_bar_execution`` a BUY is allowed only in an early-session window,
``[open + paper_daily_bar_entry_window_start_minutes,
open + paper_daily_bar_entry_window_end_minutes)`` (clamped to the session
close), and is withheld as a HOLD outside it.  The window and evaluation time
are recorded in the signal's ``features["entry_timing"]``.  Exits are not
gated.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import logging
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from app.core.config import settings
from app.services.exchange_sessions import is_nyse_session, session_bounds
from app.services.strategies.base import BaseStrategy, ExitPolicy, neutral_signal
from app.services.strategies.registry import get_strategy

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
# A lot older than this many calendar days has certainly passed any time stop
# we allow; the count is capped rather than walking an unbounded calendar.
_MAX_SESSION_SCAN_DAYS = 120


def strategy_instance(strategy: Any) -> BaseStrategy | None:
    """The registry strategy for a Strategy row (or test double); None if unknown."""
    strategy_type = getattr(strategy, "strategy_type", None)
    if not strategy_type:
        return None
    try:
        return get_strategy(strategy_type, getattr(strategy, "parameters", None) or {})
    except Exception:
        return None


def exit_policy_for(strategy: Any) -> ExitPolicy | None:
    instance = strategy_instance(strategy)
    return instance.exit_policy() if instance is not None else None


def symbol_scope_for(strategy: Any) -> frozenset[str] | None:
    instance = strategy_instance(strategy)
    return instance.symbol_scope() if instance is not None else None


def daily_bar_execution(strategy: Any) -> bool:
    instance = strategy_instance(strategy)
    return bool(instance is not None and instance.daily_bar_execution)


def needs_every_minute(strategy: Any) -> bool:
    """True when a minute missing earlier in the session refuses this strategy's signals.

    False only for a strategy that declares it decides on completed daily bars
    (``reads_daily_bars_only`` or ``daily_bar_execution``); an unknown one is refused.
    """
    instance = strategy_instance(strategy)
    return not (instance is not None and (instance.reads_daily_bars_only or instance.daily_bar_execution))


def daily_bar_entry_window(now: datetime) -> tuple[datetime, datetime] | None:
    """The ``[start, end)`` entry window for daily-bar strategies in ``now``'s session.

    ``None`` on a non-session day or when the configured window is empty, so
    callers fail closed (no entries).  The end is clamped to the session close
    (early-close days).
    """
    bounds = session_bounds(now.astimezone(ET).date())
    if bounds is None:
        return None
    opened, closes = bounds
    start = opened + timedelta(minutes=int(settings.paper_daily_bar_entry_window_start_minutes))
    end = min(opened + timedelta(minutes=int(settings.paper_daily_bar_entry_window_end_minutes)), closes)
    if end <= start:
        return None
    return start, end


def _last_bar_date(prices: Any) -> str | None:
    try:
        value = pd.to_datetime(prices["date"].iloc[-1], utc=True)
    except Exception:
        return None
    return None if pd.isna(value) else value.date().isoformat()


def previous_session(day: date) -> date:
    """The last NYSE session before ``day``."""
    probe = day - timedelta(days=1)
    for _ in range(14):
        if is_nyse_session(probe):
            return probe
        probe -= timedelta(days=1)
    return probe


def stale_signal_bar(signal_bar: str | None, now: datetime) -> str | None:
    """Why a daily-bar BUY's bar is too old to act on today, or None.

    The tested rule decides on session D's close and fills at D+1's open.
    Trusted history accepts bars up to a week old, so when the daily import
    missed a symbol the rule fired on an older bar and the BUY was recorded
    as an ordinary next-open entry.  An unknown bar date is not refused.
    """
    if not signal_bar:
        return None
    try:
        bar = date.fromisoformat(signal_bar)
    except ValueError:
        return None
    expected = previous_session(now.astimezone(ET).date())
    if bar >= expected:
        return None
    return f"the newest daily bar is {bar.isoformat()}, not the previous session {expected.isoformat()}"


HOLE_LOOKBACK_SESSIONS = 10


def missing_signal_bars(prices: Any) -> str | None:
    """Which of the last sessions has no daily bar, or None.

    A rule that counts days in a row reads a lost up day as part of a losing
    streak.  Only the newest bar was checked before.  Dates that cannot be
    read are not refused.
    """
    try:
        days = set(pd.to_datetime(prices["date"], utc=True).dt.date)
        day, first = max(days), min(days)
    except Exception:
        return None
    missing = []
    for _ in range(HOLE_LOOKBACK_SESSIONS):
        day = previous_session(day)
        if day > first and day not in days:
            missing.append(day.isoformat())
    return f"no daily bar for {', '.join(sorted(missing))}" if missing else None


def gate_daily_bar_entry(generated: Any, now: datetime, prices: Any = None) -> Any:
    """Apply the daily-bar entry window to a strategy's signal.

    Records ``features["entry_timing"]`` on every signal; a BUY outside the
    window becomes a HOLD (``withheld_action = "BUY"``).  Other actions are
    returned unchanged apart from the timing record.
    """
    window = daily_bar_entry_window(now)
    in_window = window is not None and window[0] <= now < window[1]
    timing = {
        "model": "daily_bar_next_open_window",
        "backtest_execution_model": "next_open_no_lookahead",
        "evaluated_at": now.astimezone(ET).isoformat(),
        "session": now.astimezone(ET).date().isoformat(),
        "signal_bar": _last_bar_date(prices),
        "window_start": window[0].astimezone(ET).isoformat() if window else None,
        "window_end": window[1].astimezone(ET).isoformat() if window else None,
        "window_minutes_after_open": [
            int(settings.paper_daily_bar_entry_window_start_minutes),
            int(settings.paper_daily_bar_entry_window_end_minutes),
        ],
        "in_window": in_window,
    }
    features = dict(getattr(generated, "features", None) or {})
    stale = stale_signal_bar(timing["signal_bar"], now)
    if stale is not None:
        timing["stale_signal_bar"] = stale
    hole = missing_signal_bars(prices)
    if hole is not None:
        timing["missing_daily_bars"] = hole
    if getattr(generated, "action", None) == "BUY" and in_window and stale is not None:
        timing["withheld_action"] = "BUY"
        reason = f"BUY withheld: {stale} (the rule fills at the open after its signal bar). {getattr(generated, 'reason', '')}"
        return neutral_signal(reason.strip(), {**features, "entry_timing": timing})
    if getattr(generated, "action", None) == "BUY" and in_window and hole is not None:
        timing["withheld_action"] = "BUY"
        reason = f"BUY withheld: {hole} (the rule counts days). {getattr(generated, 'reason', '')}"
        return neutral_signal(reason.strip(), {**features, "entry_timing": timing})
    if getattr(generated, "action", None) == "BUY" and not in_window:
        timing["withheld_action"] = "BUY"
        if window is None:
            where = "no daily-bar entry window this session"
        else:
            where = (f"outside the daily-bar entry window "
                     f"{window[0].astimezone(ET):%H:%M}-{window[1].astimezone(ET):%H:%M} ET")
        reason = f"BUY withheld: {where} (backtest fills at the next open). {getattr(generated, 'reason', '')}"
        return neutral_signal(reason.strip(), {**features, "entry_timing": timing})
    generated.features = {**features, "entry_timing": timing}
    return generated


# What a BUY believes. A wrong daily row, or a split that only half of the data
# shows, looks exactly like the dip that the mean-reversion rules wait for. Of
# 79,170 real stock-days of 29 traded stocks (2016-2026), 8 opened further from
# the close before than this gap, and no close was further from it than this day.
LARGEST_BELIEVED_GAP = 0.20
LARGEST_BELIEVED_DAY = 0.40
BELIEVED_ROWS = 20


def unbelievable_prices(prices: Any, live_price: Any) -> str | None:
    """Why the daily closes behind a signal do not fit each other or the live price, or None.

    ``live_price`` may be up to 20% under or 25% over the newest daily close,
    and each of the last 20 closes up to 40% under or 67% over the one before.
    """
    if not isinstance(prices, pd.DataFrame) or prices.empty or "close" not in prices:
        return None
    closes = [float(value) for value in prices["close"].tail(BELIEVED_ROWS + 1)]
    steps = [(before, after, LARGEST_BELIEVED_DAY, "the next one") for before, after in zip(closes, closes[1:])]
    if live_price is not None:
        steps.append((closes[-1], float(live_price), LARGEST_BELIEVED_GAP, "the live price"))
    for before, after, limit, what in reversed(steps):
        if not before > 0 or not after > 0 or not 1 - limit <= after / before <= 1 / (1 - limit):
            return f"a daily close of {before:.2f} does not fit {what}, {after:.2f}"
    return None


def refuse_unbelievable_prices(generated: Any, prices: Any, live_price: Any) -> Any:
    """A BUY computed on prices that cannot all be right becomes a HOLD; every other signal passes."""
    if getattr(generated, "action", None) != "BUY":
        return generated
    problem = unbelievable_prices(prices, live_price)
    if problem is None:
        return generated
    features = dict(getattr(generated, "features", None) or {})
    return neutral_signal(f"BUY withheld: price check failed, {problem}. {getattr(generated, 'reason', '')}".strip(),
                          {**features, "price_check": {"withheld_action": "BUY", "problem": problem}})


def in_symbol_scope(strategy: Any, symbol: str) -> bool:
    scope = symbol_scope_for(strategy)
    return scope is None or str(symbol).strip().upper() in scope


def exit_leg_percentages(policy: ExitPolicy | None, default_stop: Any, default_take: Any) -> tuple[Any, Any]:
    """Broker-side (stop, take-profit) percentages for an entry.

    A policy value of ``None`` falls back to the risk-rule default; ``0``
    disables that leg (stop-only entries become OTO orders).
    """
    if policy is None:
        return default_stop, default_take
    stop = default_stop if policy.stop_loss_pct is None else Decimal(str(policy.stop_loss_pct))
    take = default_take if policy.take_profit_pct is None else Decimal(str(policy.take_profit_pct))
    return stop, take


def sessions_held(entry_session: date, today: date) -> int:
    """NYSE sessions in ``[entry_session, today)``: completed sessions since entry."""
    if entry_session >= today:
        return 0
    start = max(entry_session, today - timedelta(days=_MAX_SESSION_SCAN_DAYS))
    count = 0
    day = start
    while day < today:
        if is_nyse_session(day):
            count += 1
        day += timedelta(days=1)
    return count


def _completed_frame(prices: Any, today: date) -> tuple[pd.DataFrame, pd.Series] | None:
    if not isinstance(prices, pd.DataFrame) or prices.empty or "date" not in prices or "close" not in prices:
        return None
    dates = pd.to_datetime(prices["date"], utc=True, errors="coerce").dt.date
    keep = (dates.notna() & (dates < today)).to_numpy()
    frame = prices.loc[keep].reset_index(drop=True)
    return frame, dates.loc[keep].reset_index(drop=True)


def evaluate_policy_exit(strategy: Any, symbol: str, prices: Any, opened_at: datetime,
                         now: datetime) -> dict | None:
    """Decide whether a held lot must exit under its strategy's exit policy.

    Returns ``None`` to keep holding, else ``{"reason": ..., ...details}``.
    ``prices`` is the trusted daily frame (completed bars).  The time stop is
    checked first, as in the backtester.  The indicator exit needs the entry
    session's bar to be complete, so it never fires in the entry session.

    The exit is due from the first completed bar since entry that signalled
    it, as in the backtester, not only while the newest bar still does.  A
    sell held back by a halt, a refused order or an outage used to be
    forgotten once the condition passed (AAPL, due 2026-12-08, sold 12-21).
    """
    instance = strategy_instance(strategy)
    policy = instance.exit_policy() if instance is not None else None
    if policy is None or opened_at is None:
        return None
    today = now.astimezone(ET).date()
    entry_session = opened_at.astimezone(ET).date() if opened_at.tzinfo else opened_at.date()
    held = sessions_held(entry_session, today)
    details: dict = {"entry_session": entry_session.isoformat(), "sessions_held": held}
    if policy.max_holding_sessions:
        details["max_holding_sessions"] = policy.max_holding_sessions
        if held >= policy.max_holding_sessions:
            return {"reason": "time_stop", **details}
    if not policy.indicator_exit:
        return None
    completed = _completed_frame(prices, today)
    if completed is None:
        details["indicator"] = "daily bars unavailable"
        return None
    frame, dates = completed
    if frame.empty:
        return None
    details["last_completed_bar"] = dates.iloc[-1].isoformat()
    on_or_after_entry = [index for index, value in enumerate(dates) if value >= entry_session]
    if not on_or_after_entry:
        return None  # entry session's bar is not complete yet
    entry_index = on_or_after_entry[0]
    for last in reversed(on_or_after_entry):  # the newest bar first: the usual case
        try:
            reason = instance.exit_signal(symbol, frame.iloc[:last + 1], entry_index)
        except Exception as exc:  # a broken indicator must not stop the cycle
            logger.warning("exit policy: %s exit_signal failed for %s: %s", instance.slug, symbol, exc)
            return None
        if isinstance(reason, str) and reason:
            if last != len(frame) - 1:
                details["overdue_since_bar"] = dates.iloc[last].isoformat()
            return {"reason": f"indicator_exit:{reason}", **details}
    return None
