"""Replay a live strategy's paper path over daily history under a given gate setup.

This is the engine behind ``scripts/run_market_gate_backtest.py`` (the market
gate, slot allocation and VIX reports), moved into a service so the bot can run
the same experiments itself (``experiment_engine.py``).  Nothing here places or
blocks an order; it only replays history.

Each strategy is replayed as it trades on paper:

* the vectorised replicas in ``meta_label_primary`` (parity-tested against the
  strategy classes); a BUY needs confidence >= 0.55 as in the backtester;
* RSI(14) and Bollinger keep their live ADX ``range`` gate, RSI(2) its widened
  scope, IBS its seeded IBS < 0.1 on the index ETFs;
* exits: the tested 3% stop / 6% target / 20 sessions for the technical
  strategies, 10% stop / 10 sessions / indicator exit for RSI(2) and IBS;
* fills follow ``triple_barrier.label_events``: decision on the close,
  next-open entry, volatility-scaled costs both sides, stop first, gaps at the
  open; one position per symbol per strategy.  When a paper cost calibration
  has been recorded (``paper_cost_calibration``), the modelled cost of each
  side is scaled by the multiplier fitted to the bot's own fills for that
  symbol's class; ``simulate(..., calibration=None)`` replays with the
  published model.

A *setup* is the gate configuration the strategy trades with:

* ``market_gate_sma``: no entry while SPY's close is at or below its N-day
  average (``market_gate.spy_above_sma``, the live rule);
* ``vix_gate`` / ``vix_level``: ``"below"`` enters only when the VIX close of
  the decision bar is under the level, ``"above"`` only at or over it;
* ``earnings_blackout_sessions``: no entry when an earnings report lands
  within the next N sessions (the live ``earnings_calendar`` rule, replayed
  from the ``earn_report_day`` bars that ``earnings_history`` attaches);
* ``sector_gate_sma``: no entry in a symbol while its sector ETF's close is at
  or below its N-day average (``market_gate.sector_symbol`` names the ETF;
  ``sector_gate_on``); the ETF frames come from ``frames`` (or ``sectors=``),
  a missing ETF frame fails closed as live, a symbol without a sector ETF is
  never gated;
* ``breadth_gate_min``: no entry while the share of S&P 500 members above
  their 200-day average (``breadth=``, the ``market_gauges.breadth_series``
  of the point-in-time history) is below P percent on the decision bar
  (``breadth_gate_on``); an unknown reading fails open as live;
* ``stop_loss_pct`` / ``take_profit_pct`` / ``max_holding_sessions``: the exit
  geometry (``barrier_for``), the same keys a strategy row's parameters use
  to override its exit policy.  Missing keys keep the fixed barrier above, so
  a setup built from the live policy replays exactly as before;
* ``scope``: a one-condition entry rule in the ``rules.py`` format
  (``{"f": "rsi_2", "op": "<", "v": 10}``) ANDed into the entries on the
  decision bar, the live ``strategies/scope.py`` wrapper replayed; it comes
  from the signal autopsy (``signal_autopsy.py``).

``simulate(..., universe=mask)`` takes an optional per-date membership mask
(``symbol, dates -> bool array``, e.g. ``point_in_time_universe.Membership``)
that is ANDed into the entries: a bar outside the symbol's membership never
opens a trade.  ``None`` (the default) replays today's list as before.

``sector_reversal`` replays its default rule (``meta_label_primary.
sector_reversal``) on the single stocks whose frame carries a
``sector_close`` column (``sector_relative``; ``strategy_discovery.
load_frames`` attaches it), with the reversion exits (10% stop, 10 sessions,
its indicator exit).  A ``replays`` dict built without it is completed on the
fly.

Model Predictive Long refits a forest per bar and is not replayable.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Callable, Mapping, Optional

import numpy as np
import pandas as pd

from app.services import meta_label_primary as primary
from app.services.earnings_history import REPORT_DAY_COLUMN, SURPRISE_COLUMN
from app.services.market_gate import above_sma, sector_symbol, spy_above_sma
from app.services.meta_label import REVERSION_BARRIER
from app.services.seed import RSI2_WIDENED_SCOPE
from app.services.strategies.regime import DEFAULT_RANGE_ADX, wilder_adx
from app.services.strategies.scope import SCOPE_KEY, scope_condition, scope_mask
from app.services.strategy_discovery import _executable, _marked_returns
from app.services.strategy_scorecard import trade_statistics
from app.services.triple_barrier import BarrierConfig, CostMultipliers, label_events

INDEX = ("SPY", "QQQ", "IWM", "DIA")
BRACKET = BarrierConfig(take_profit_pct=0.06, stop_loss_pct=0.03, max_holding_days=20)
TECHNICAL = ("moving_average_crossover", "rsi_mean_reversion", "macd_momentum", "ensemble",
             "bollinger_mean_reversion", "channel_breakout", "trend_pullback")
RANGE_GATED = {"rsi_mean_reversion", "bollinger_mean_reversion"}
REVERSION = ("rsi2_pullback", "ibs_mean_reversion", "sector_reversal")
STRATEGIES = (*TECHNICAL, *REVERSION)
WINDOWS = {"all": None, "2015+": "2015-01-01", "2020+": "2020-01-01"}
MIN_CONFIDENCE = 0.55
GATE_KEYS = ("market_gate_sma", "vix_gate", "vix_level", "earnings_blackout_sessions", "sector_gate_sma",
             "breadth_gate_min")
EXIT_KEYS = ("stop_loss_pct", "take_profit_pct", "max_holding_sessions")
SCOPE_KEYS = (SCOPE_KEY,)
SETUP_KEYS = (*GATE_KEYS, *EXIT_KEYS, *SCOPE_KEYS)
LATEST_CALIBRATION = object()  # ``simulate`` default: read the latest recorded cost calibration
CALIBRATION_CACHE_SECONDS = 300.0
_calibration_cache: dict = {"at": None, "value": None}


def cost_calibration(db=None, *, max_age_seconds: float = CALIBRATION_CACHE_SECONDS):
    """The latest ``paper_cost_calibration`` in force, or ``None`` (replay with the published model).

    Without a session the lookup opens its own and the answer is cached for
    ``max_age_seconds`` so one engine run reads the ledger once.
    """
    from time import monotonic

    from app.services.paper_cost_calibration import latest_calibration

    if db is None and _calibration_cache["at"] is not None \
            and monotonic() - _calibration_cache["at"] < max_age_seconds:
        return _calibration_cache["value"]
    calibration = latest_calibration(db)
    value = None if calibration is None or calibration.is_identity else calibration
    if db is None:
        _calibration_cache.update(at=monotonic(), value=value)
    return value


def reset_calibration_cache() -> None:
    _calibration_cache.update(at=None, value=None)


# Discovered rule rows (``rule_<id>``) the caller has registered for replay:
# strategy type -> the row's parameters (rule, exits, symbol scope).  The
# hand-written strategies replay from fixed replicas; a rule row carries its
# own rule, so it has to be handed in (``register_rule_rows``).
_RULE_ROWS: dict[str, dict] = {}


def rule_replay_problem(parameters: Optional[Mapping]) -> Optional[str]:
    """Why a rule row cannot be replayed over daily history, or None."""
    from app.services.strategies import rules

    try:
        rule = rules.validate_rule((parameters or {}).get("rule"))
    except Exception as exc:
        return f"no valid rule ({exc.__class__.__name__})"
    if not rule.get("entry"):
        return "the rule has no entry conditions"
    if rules.timing(rule) == "open":
        return "the rule trades at the open; the daily replay decides on the close"
    if rules.uses_news(rule):
        return "the rule reads news tone, which the replay frames do not carry"
    return None


def register_rule_rows(rows: Mapping[str, Optional[Mapping]]) -> dict[str, str]:
    """Replace the registered rule rows; returns ``{strategy_type: why not}`` for the ones left out."""
    _RULE_ROWS.clear()
    problems: dict[str, str] = {}
    for strategy_type, parameters in rows.items():
        if strategy_type in STRATEGIES:
            continue
        problem = rule_replay_problem(parameters)
        if problem is None:
            _RULE_ROWS[strategy_type] = dict(parameters or {})
        else:
            problems[strategy_type] = problem
    return problems


def _rule_of(strategy: str) -> Optional[dict]:
    from app.services.strategies import rules

    parameters = _RULE_ROWS.get(strategy)
    return None if parameters is None else rules.validate_rule(parameters.get("rule"))


def replayable(strategy: str) -> bool:
    return strategy in STRATEGIES or strategy in _RULE_ROWS


def scope(strategy: str, symbols: list[str]) -> list[str]:
    if strategy in _RULE_ROWS:
        declared = {str(s).strip().upper() for s in (_RULE_ROWS[strategy].get("symbol_scope") or [])}
        return [s for s in symbols if s in declared] if declared else symbols
    if strategy == "rsi2_pullback":
        return [s for s in symbols if s in RSI2_WIDENED_SCOPE]
    if strategy == "ibs_mean_reversion":
        return [s for s in symbols if s in INDEX]
    if strategy == "sector_reversal":
        from app.services.trading_universe import ETF_SYMBOLS

        return [s for s in symbols if s not in ETF_SYMBOLS]
    return symbols


def _rule_entries(frame: pd.DataFrame, rule: dict) -> np.ndarray:
    """A rule row's BUY bars: its entry conditions on the close, with enough history (``RuleStrategy``)."""
    from app.services.strategies import rules

    if (rules.uses_sector(rule) and rules.SECTOR_CLOSE_COLUMN not in frame.columns) or \
            (rules.uses_feature(rule, SURPRISE_COLUMN) and SURPRISE_COLUMN not in frame.columns):
        return np.zeros(len(frame), dtype=bool)   # live, the rule holds without the history it reads
    buy = np.asarray(rules.entry_signals(frame, rule), dtype=bool)
    valid = np.arange(len(frame)) >= rules.rule_lookback(rule) - 1
    return buy & valid


def exit_signals_for(strategy: str, frame: pd.DataFrame) -> Optional[np.ndarray]:
    """Per-bar indicator exit of a strategy or a registered rule row (None when it has none)."""
    rule = _rule_of(strategy)
    if rule is None:
        return primary.replay_exit_signals(frame, strategy)
    if not rule.get("exit"):
        return None
    from app.services.strategies import rules

    return np.asarray(rules.exit_signals(frame.reset_index(drop=True), rule), dtype=bool)


def entries(strategy: str, frame: pd.DataFrame, replay: dict) -> np.ndarray:
    rule = _rule_of(strategy)
    if rule is not None:
        return _rule_entries(frame.reset_index(drop=True), rule)
    if strategy == "ibs_mean_reversion":
        signal = primary.ibs_mean_reversion(frame, entry_threshold=0.1)
    elif strategy not in replay and strategy in primary.SECTOR_STRATEGIES:
        signal = primary.replay_signals(frame, (strategy,))[strategy]
    else:
        signal = replay[strategy]
    buy = (signal["action"].to_numpy() == "BUY") & (signal["confidence"].to_numpy() >= MIN_CONFIDENCE)
    if strategy in RANGE_GATED:
        adx = wilder_adx(frame)["adx"].to_numpy()
        buy &= np.isfinite(adx) & (adx < DEFAULT_RANGE_ADX)
    return buy


def _aligned(frame: pd.DataFrame, series: pd.Series, fill) -> np.ndarray:
    dates = pd.to_datetime(frame["date"])
    return series.reindex(dates, method="ffill").fillna(fill).to_numpy()


def spy_gate_on(frame: pd.DataFrame, spy: Optional[pd.DataFrame], window: int) -> np.ndarray:
    """Per bar: the market gate lets an entry through (always when ``window`` is 0)."""
    if not window:
        return np.ones(len(frame), dtype=bool)
    if spy is None:
        return np.zeros(len(frame), dtype=bool)  # the live gate fails closed without SPY
    above = pd.Series(spy_above_sma(spy["close"], window), index=pd.to_datetime(spy["date"]))
    return _aligned(frame, above, False).astype(bool)


def vix_gate_on(frame: pd.DataFrame, vix: Optional[pd.DataFrame], gate: Optional[str],
                level: Optional[float]) -> np.ndarray:
    """Per bar: the VIX gate lets an entry through.  No VIX history fails open, as live."""
    if not gate:
        return np.ones(len(frame), dtype=bool)
    if vix is None or vix.empty:
        return np.ones(len(frame), dtype=bool)
    closes = pd.Series(pd.to_numeric(vix["close"], errors="coerce").to_numpy(float), index=pd.to_datetime(vix["date"]))
    reading = _aligned(frame, closes, np.nan)
    known = np.isfinite(reading)
    threshold = float(level if level is not None else (25.0 if gate == "below" else 20.0))
    if gate == "below":
        return ~known | (reading < threshold)
    if gate == "above":
        return ~known | (reading >= threshold)
    raise ValueError(f"unsupported vix_gate {gate!r} for replay")


def sector_gate_on(frame: pd.DataFrame, sector_frame: Optional[pd.DataFrame], window: int) -> np.ndarray:
    """Per bar: the sector gate lets an entry through (always when ``window`` is 0 or ``sector_frame`` is the symbol's own).

    ``sector_frame`` is the symbol's sector ETF history; ``None`` fails closed
    as the live gate does when the ETF cannot be loaded.  The caller passes
    ``None`` only for symbols that *have* a sector ETF; a symbol without one
    is never gated (see ``simulate``).
    """
    if not window:
        return np.ones(len(frame), dtype=bool)
    if sector_frame is None or "close" not in sector_frame or len(sector_frame) < window:
        return np.zeros(len(frame), dtype=bool)
    above = pd.Series(above_sma(sector_frame["close"], window), index=pd.to_datetime(sector_frame["date"]))
    return _aligned(frame, above, False).astype(bool)


def breadth_gate_on(frame: pd.DataFrame, breadth_series: Optional[pd.Series], min_pct: float) -> np.ndarray:
    """Per bar: breadth on the decision bar at or above ``min_pct`` (0 = off).  Unknown readings fail open, as live."""
    if not min_pct or float(min_pct) <= 0:
        return np.ones(len(frame), dtype=bool)
    if breadth_series is None or not len(breadth_series):
        return np.ones(len(frame), dtype=bool)
    series = pd.Series(pd.to_numeric(breadth_series, errors="coerce").to_numpy(float),
                       index=pd.DatetimeIndex(pd.to_datetime(breadth_series.index)).normalize()).sort_index()
    reading = _aligned(frame, series, np.nan)
    known = np.isfinite(reading)
    return ~known | (reading >= float(min_pct))


def earnings_gate_on(frame: pd.DataFrame, sessions: int) -> np.ndarray:
    """Per bar: no report on the entry session or the ``sessions`` after it (decision on bar t, entry at t+1).

    The same days as ``earnings_calendar.earnings_blackout``, except that a
    report without a time of day is unknown here and blocks nothing.
    """
    if not sessions or REPORT_DAY_COLUMN not in frame:
        return np.ones(len(frame), dtype=bool)
    allowed = np.ones(len(frame), dtype=bool)
    for bar in np.flatnonzero(frame[REPORT_DAY_COLUMN].to_numpy(float) > 0):
        allowed[max(bar - sessions - 1, 0):bar] = False
    return allowed


def setup_from_parameters(parameters: Optional[Mapping]) -> dict:
    """The replayable gate setup a strategy row trades with (missing keys = off)."""
    params = dict(parameters or {})

    def integer(key: str) -> int:
        try:
            return max(int(params.get(key) or 0), 0)
        except (TypeError, ValueError):
            return 0

    gate = params.get("vix_gate") or None
    level = params.get("vix_level")
    try:
        level = float(level) if level is not None else None
    except (TypeError, ValueError):
        level = None

    def number(key: str, valid) -> Optional[float]:
        try:
            value = float(params[key])
        except (KeyError, TypeError, ValueError):
            return None
        return value if np.isfinite(value) and valid(value) else None

    hold = number("max_holding_sessions", lambda v: v >= 1 and v == int(v))
    breadth = number("breadth_gate_min", lambda v: 0 < v <= 100)
    return {"market_gate_sma": integer("market_gate_sma"), "vix_gate": gate if gate in ("below", "above") else None,
            "vix_level": level, "earnings_blackout_sessions": integer("earnings_blackout_sessions"),
            "sector_gate_sma": integer("sector_gate_sma"), "breadth_gate_min": float(breadth or 0.0),
            "stop_loss_pct": number("stop_loss_pct", lambda v: 0 < v < 1),
            "take_profit_pct": number("take_profit_pct", lambda v: v >= 0),
            "max_holding_sessions": int(hold) if hold is not None else None}


def barrier_for(strategy: str, setup: Optional[Mapping] = None) -> BarrierConfig:
    """The exit geometry a setup replays with: the strategy's fixed barrier, overridden key by key."""
    base = REVERSION_BARRIER if strategy in REVERSION or strategy in _RULE_ROWS else BRACKET
    if strategy in _RULE_ROWS:
        # A rule row's own exits (``RuleStrategy``: 10% stop, no target, 10
        # sessions unless the row says otherwise) are the base a setup overrides.
        own = setup_from_parameters(_RULE_ROWS[strategy])
        base = replace(base, **{name: kind(own[key]) for key, name, kind in (
            ("stop_loss_pct", "stop_loss_pct", float), ("take_profit_pct", "take_profit_pct", float),
            ("max_holding_sessions", "max_holding_days", int)) if own[key] is not None})
    setup = setup_from_parameters(setup)
    changes = {}
    if setup["stop_loss_pct"] is not None:
        changes["stop_loss_pct"] = float(setup["stop_loss_pct"])
    if setup["take_profit_pct"] is not None:
        changes["take_profit_pct"] = float(setup["take_profit_pct"])
    if setup["max_holding_sessions"] is not None:
        changes["max_holding_days"] = int(setup["max_holding_sessions"])
    return replace(base, **changes) if changes else base


def simulate(strategy: str, frames: Mapping[str, pd.DataFrame], spy: Optional[pd.DataFrame],
             setup: Optional[Mapping] = None, replays: Optional[Mapping[str, dict]] = None, *,
             vix: Optional[pd.DataFrame] = None, window: Optional[int] = None,
             calibration=LATEST_CALIBRATION,
             universe: Optional[Callable[[str, pd.DatetimeIndex], np.ndarray]] = None,
             sectors: Optional[Mapping[str, pd.DataFrame]] = None,
             breadth: Optional[pd.Series] = None) -> pd.DataFrame:
    """Every executable trade of ``strategy`` under ``setup`` (``window`` is the legacy market-gate-only form).

    ``calibration`` is a ``paper_cost_calibration.CostCalibration`` (or
    ``None`` for the published cost model); by default the latest recorded one.
    ``universe(symbol, dates)`` is an optional per-bar membership mask ANDed
    into the entries (point-in-time universe); ``None`` keeps today's list.
    ``sectors`` maps a sector ETF to its daily frame for the sector gate
    (default: ``frames`` itself, which carries the ETFs); ``breadth`` is the
    breadth history (``market_gauges.breadth_series``) for the breadth gate.
    """
    if calibration is LATEST_CALIBRATION:
        calibration = cost_calibration()
    setup = dict(setup or {})
    if window is not None:
        setup["market_gate_sma"] = window
    scope_rule = scope_condition(setup)   # the setup's ``scope`` key, validated; None = no scope
    setup = setup_from_parameters(setup)
    barrier = barrier_for(strategy, setup)
    sector_frames = sectors if sectors is not None else frames
    out = []
    for symbol in scope(strategy, list(frames)):
        frame = frames[symbol]
        replay = {} if strategy in _RULE_ROWS else (
            replays[symbol] if replays is not None else primary.replay_signals(frame))
        buy = (entries(strategy, frame, replay)
               & spy_gate_on(frame, spy, setup["market_gate_sma"])
               & vix_gate_on(frame, vix, setup["vix_gate"], setup["vix_level"])
               & earnings_gate_on(frame, setup["earnings_blackout_sessions"])
               & breadth_gate_on(frame, breadth, setup["breadth_gate_min"]))
        if setup["sector_gate_sma"]:
            etf = sector_symbol(symbol)
            if etf is not None:  # a symbol without a sector ETF is never sector-gated
                buy &= sector_gate_on(frame, sector_frames.get(etf), setup["sector_gate_sma"])
        if universe is not None:
            buy &= np.asarray(universe(symbol, pd.to_datetime(frame["date"])), dtype=bool)
        if scope_rule is not None:
            buy &= scope_mask(frame, scope_rule)
        positions = np.flatnonzero(buy)
        if not len(positions):
            continue
        costs: Optional[CostMultipliers] = calibration.for_symbol(symbol) if calibration is not None else None
        labels = label_events(frame, positions, barrier, exit_signals=exit_signals_for(strategy, frame),
                              calibration=costs)
        if labels.empty:
            continue
        out.append(_executable(labels).assign(symbol=symbol, strategy=strategy))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def window_metrics(trades: pd.DataFrame, frames: Mapping[str, pd.DataFrame], start) -> dict:
    """Per-trade statistics and the equal-weight portfolio drawdown from ``start`` (None = all)."""
    empty = {"trades": 0, "win_rate": None, "expectancy_bps": None, "expectancy_ci_bps": None,
             "profit_factor": None, "total_profit_bps": 0.0, "portfolio_max_drawdown": 0.0}
    if trades is None or trades.empty:
        return empty
    start = None if start is None else pd.Timestamp(start)
    sub = trades if start is None else trades.loc[pd.to_datetime(trades["decision_date"]) >= start]
    if sub.empty:
        return empty
    months = pd.to_datetime(sub["decision_date"]).dt.to_period("M").astype(str).tolist()
    stats = trade_statistics(sub["net_return"].to_numpy(), clusters=months)
    daily = []
    for symbol, group in sub.groupby("symbol"):
        frame = frames[symbol]
        series = pd.Series(_marked_returns(group, frame["close"].to_numpy(float)), index=pd.to_datetime(frame["date"]))
        daily.append(series if start is None else series.loc[series.index >= start])
    portfolio = pd.concat(daily, axis=1).mean(axis=1).sort_index() if daily else pd.Series(dtype=float)
    equity = np.cumprod(1 + portfolio.to_numpy()) if len(portfolio) else np.array([1.0])
    curve = np.concatenate([[1.0], equity])
    drawdown = float(np.max(1 - curve / np.maximum.accumulate(curve)))
    expectancy = stats["expectancy_bps"]
    return {"trades": stats["trades"], "win_rate": stats["win_rate"], "expectancy_bps": expectancy,
            "expectancy_ci_bps": stats.get("expectancy_ci_bps"), "profit_factor": stats["profit_factor"],
            "total_profit_bps": round(float(stats["trades"] * expectancy), 1) if expectancy is not None else 0.0,
            "portfolio_max_drawdown": round(drawdown, 4)}


def window_rows(trades: pd.DataFrame, frames: Mapping[str, pd.DataFrame]) -> dict:
    return {name: window_metrics(trades, frames, start) for name, start in WINDOWS.items()}
