"""What each entry gate costs: the trades it stopped, scored as if they had been taken.

Every BUY signal the paper autotrader withholds is recorded in a
``buy_signal_outcomes`` audit row with the reason (``stock_paper_autotrader
._record_buy_outcomes``).  Until now those reasons were only counted
(``weekly_report.blocked_buy_reasons``): a gate earned its verdict on the
trades it let through, never on the ones it stopped.  This module follows the
stopped trades up.

1. **Blocked trades.**  Each withheld BUY of the last ``N`` sessions is
   attributed to a gate (``gate_for_reason``: the entry protection name, the
   VIX or regime gate, the earnings or announcement blackout, the
   one-position-per-symbol rule, ...) and deduplicated to one
   ``(symbol, strategy, session, gate)`` per session, since the cycle records
   the same block again every time the picture changes.  A signal that was
   bought later the same session was not blocked and is left out.  A BUY held
   back by an outage (``OUTAGE_GATES``) says nothing about a gate: it is
   counted under ``outages`` and never scored.
2. **Counterfactual.**  The blocked trade is replayed the way the backtester
   would have executed it: a BUY withheld today was decided on the last
   completed bar before today, so it enters at today's open, then the
   strategy's own tested exit plan (``strategy_execution_policy
   .exit_policy_for``: 3% stop / 6% target / 20 sessions for the technical
   strategies, 10% stop / 10 sessions / indicator exit for RSI(2), IBS and
   the discovered rules, each with its own exit condition)
   over the stored daily bars, with ``triple_barrier.label_events`` costs on
   both sides.  A stock the cycle first saw later in the day (news discovery
   admits stocks at any hour) enters at the price of that minute instead: its
   opening price was gone, and often moved by the very news that brought it in
   (``seen_bar``).  A trade still inside its horizon is ``open`` and valued at the
   latest close as if sold there, with the same costs (``marked_return``).
   Leaving open trades out would lean the average down: a 3% stop is reached
   sooner than a 6% target, so the losers finish first.
3. **Totals per gate and per strategy.**  Blocked, scored and open counts,
   mean net return, win rate, the net profit the gate forfeited (the blocked
   winners) against the losses it avoided (the blocked losers), over finished
   and open trades together.  These describe what happened; they decide nothing.
4. **Verdict.**  Trades blocked on one day share that day's market, so a count
   of trades says little and the sign of their average mostly repeats what the
   market did: judged that way, a gate that blocks at random was called costly
   half the time.  So each day gives one figure, and the figure is a
   comparison (``compared_with``):

   * a gate that picks *which stock* is stopped: the blocked trade minus the
     average of the other listed stocks bought at the same open under the same
     exits (stocks against stocks, ETFs against ETFs, ``same_day_returns``);
   * a gate that stops *the whole day* (``WHOLE_DAY_GATES``: the market, VIX
     and breadth gates, pauses): the blocked trade against holding cash.  Other
     stocks of the same day are stopped too, so comparing with them would hide
     the one thing such a gate decides.

   A trade is judged once its longest possible holding time is over, however
   early it ended (``settled_return``): stops are reached sooner than targets,
   so counting trades as they finish would let the losers in first.  Days are
   kept after they leave the window (``evidence_days``).  The daily figures are
   read with ``decision_evidence.sequential_verdict``, valid however often it is
   read, and days that share a holding period count as fewer: above zero beyond chance is ``costly``, below is ``earning its keep``,
   anything else is ``too early``.  Symbols off the fixed list have no
   like-for-like comparison and are left out of the verdict.

The BUYs that were sent are replayed the same way (``taken``), so a reader can
set taken against withheld on one entry, one exit plan and one cost.

The result is a ``gate_cost`` audit row (no migration), read by
``GET /stock-paper/gate-costs`` and the learning scoreboard.  A gate flagged
costly for a strategy becomes a lesson for the experiment engine
(``costly_gate_lessons``), which plans the matching template with "off" among
its candidates under the engine's unchanged pre-registered rule.  Nothing
here places, blocks or exits an order.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import logging
import math
from statistics import fmean
import time
from typing import Any, Callable, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Asset, AuditLog, IntradayBar, Strategy
from app.services.audit import write_audit_log
from app.services.decision_evidence import MIN_TRADES, sequential_verdict
from app.services.exchange_sessions import is_nyse_session, session_bounds
from app.services.triple_barrier import BarrierConfig, label_events

logger = logging.getLogger(__name__)
UTC = timezone.utc
ET = ZoneInfo("America/New_York")
EVENT = "stock_paper"
ACTION = "gate_cost"
BUY_OUTCOME_ACTION = "buy_signal_outcomes"
MAX_STORED_TRADES = 2000
COSTLY = "costly"
EARNING = "earning its keep"
TOO_EARLY = "too early"
# Stored with every report; a report judged under another rule carries no verdict and no evidence forward.
RULE = "daily-comparison-v1"
SAME_DAY = "other stocks the same day"
CASH = "holding cash"
# Gates that stop every BUY of the day (or of the strategy that day), whichever stock it is in.
WHOLE_DAY_GATES = frozenset({"market_gate", "vix_gate", "breadth_gate", "announcement_blackout", "session_drawdown",
                             "stoploss_guard", "strategy_drawdown", "model_monitoring", "kill_switch"})
# Fewer comparable stocks than this on a day is no comparison.
MIN_PEERS = 10
# Gates the experiment engine has a template for, and the lesson cause that plans it.
ENGINE_GATES = {"market_gate": "costly_market_gate", "vix_gate": "costly_vix_gate",
                "earnings_blackout": "costly_earnings_blackout", "sector_gate": "costly_sector_gate",
                "breadth_gate": "costly_breadth_gate", "entry_cap": "costly_entry_cap"}
LESSON_TEXT = ("Over {days} days the trades the {gate} gate stopped, taken with the strategy's tested exits, did "
               "{versus_bps:.1f} bps a day better than {compared_with}: the gate forfeits more than it saves.")
PROPOSAL_TEXT = "Replay the strategy with the gate off against its current setup under the pre-registered rule."
# Reasons that are a stop in service, not a judgement on the signal.
OUTAGE_GATES = frozenset({"launch_admission", "account_not_reconciled", "no_reference_price", "idempotency_key"})
# Risk-rule bracket a policy leg of ``None`` falls back to (``stock_paper_autotrader``).
DEFAULT_STOP = 0.03
DEFAULT_TAKE = 0.03
DEFAULT_HOLD_SESSIONS = 20
# How far apart two blocked days can be and still share a holding period.
OVERLAP_DAYS = DEFAULT_HOLD_SESSIONS
# Daily bars loaded per symbol: the lookback window plus the longest horizon
# plus the cost model's volatility lookback, with room for holidays.
HISTORY_BARS = 260
# A BUY first seen this long after the open could not have had the opening price.
# No entry is allowed in the first 15 minutes, so every signal known at the open is seen by then.
SEEN_LATE = timedelta(minutes=20)
# Minute prices are raw and the daily bars adjusted; a smaller gap between the two is rounding or the closing auction.
SAME_BASIS = 0.002
# A news stock leaves the daily price import after a few days, long before its replay can end.  The evening job
# fetches those itself, at most this many a run, newest trades first.
MAX_LAPSED_IMPORTS = 40
# A provider that hangs costs up to a minute a stock; the rest waits for the next evening.
LAPSED_IMPORT_SECONDS = 180.0
# Sessions after which every replay is over and the stored bars are enough.
REPLAY_SESSIONS = DEFAULT_HOLD_SESSIONS + 2


# --------------------------------------------------------------- gate names

def gate_for_reason(reason: Any, status: Any = None) -> Optional[str]:
    """Which gate a withheld BUY's reason names; ``None`` for a submitted or failed signal.

    The wording is mapped in ``reason_codes`` only; outcome rows written since
    the cycle stamps ``reason_code`` are read by that code (``outcome_gate``).
    """
    from app.services.reason_codes import reason_code

    return reason_code(reason, status)


def outcome_gate(outcome: Mapping) -> Optional[str]:
    """The gate of one BUY-outcome row: its stored code, else its wording (older rows)."""
    if outcome.get("status") in {"submitted", "failed"}:
        return None
    return outcome.get("reason_code") or gate_for_reason(outcome.get("reason"), outcome.get("status"))


# ---------------------------------------------------------------- sessions

def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _session_date(stamp: datetime) -> date:
    return _utc(stamp).astimezone(ET).date()


def sessions_back(day: date, count: int) -> date:
    """The NYSE session ``count`` sessions before ``day`` (``day`` itself when ``count`` is 0)."""
    seen = 0
    cursor = day
    guard = 0
    while seen < count and guard < count * 3 + 30:
        cursor -= timedelta(days=1)
        guard += 1
        if is_nyse_session(cursor):
            seen += 1
    return cursor


def last_completed_session(now: datetime) -> date:
    """The latest NYSE session whose close is at or before ``now``."""
    day = now.astimezone(ET).date()
    for _ in range(14):
        bounds = session_bounds(day)
        if bounds is not None and _utc(bounds[1]) <= now:
            return day
        day -= timedelta(days=1)
    return day


# ------------------------------------------------------------ blocked trades

def _outcome_rows(db: Session, start: datetime, end: datetime) -> list[AuditLog]:
    return db.query(AuditLog).filter(
        AuditLog.event_type == EVENT, AuditLog.action == BUY_OUTCOME_ACTION,
        AuditLog.created_at >= start.astimezone(UTC).replace(tzinfo=None),
        AuditLog.created_at <= end.astimezone(UTC).replace(tzinfo=None),
    ).order_by(AuditLog.id).all()


def _observed(row: AuditLog) -> datetime:
    """When the cycle saw these outcomes; the row's own time when it did not say."""
    observed = (row.payload or {}).get("observed_at")
    try:
        return datetime.fromisoformat(str(observed)) if observed else _utc(row.created_at)
    except ValueError:
        return _utc(row.created_at)


def _first_seen(rows: Iterable[AuditLog]) -> dict[tuple[str, str, str], Optional[str]]:
    """When each ``(symbol, strategy, session)`` BUY signal appeared, or ``None`` if it may have been there from the open.

    A signal appeared during the day when an earlier row of that session did
    not have it, or when its stock is not on the fixed list (news discovery
    admits at any hour).  The first row of a day can come late for another
    reason (the app was down, or older rows that skipped an unchanged
    picture), which says nothing about a stock on the list.
    """
    listed = {str(symbol).upper() for symbol in settings.paper_execution_symbols}
    opened: dict[str, str] = {}
    out: dict[tuple[str, str, str], Optional[str]] = {}
    for stamp, row in sorted(((_utc(_observed(row)).isoformat(), row) for row in rows), key=lambda item: item[0]):
        session = _session_date(datetime.fromisoformat(stamp)).isoformat()
        first = opened.setdefault(session, stamp)
        for outcome in (row.payload or {}).get("outcomes") or []:
            symbol = str(outcome.get("symbol")).upper()
            out.setdefault((symbol, str(outcome.get("strategy")), session),
                           stamp if stamp > first or symbol not in listed else None)
    return out


def blocked_trades(rows: Iterable[AuditLog]) -> list[dict]:
    """One blocked BUY per ``(symbol, strategy, session, gate)`` from the outcome rows, oldest first.

    A signal an order was sent for in the same session is not a blocked trade,
    whatever held it back before or after (the opening buffer, then "already
    holds it").
    """
    seen: set[tuple] = set()
    bought: set[tuple] = set()
    first_seen = _first_seen(rows := list(rows))
    out = []
    for row in rows:
        payload = row.payload or {}
        stamp = _observed(row)
        session = _session_date(stamp)
        for outcome in payload.get("outcomes") or []:
            if outcome.get("status") == "submitted":
                bought.add((str(outcome.get("symbol")).upper(), str(outcome.get("strategy")), session.isoformat()))
            gate = outcome_gate(outcome)
            if gate is None or not outcome.get("symbol") or not outcome.get("strategy"):
                continue
            key = (str(outcome["symbol"]).upper(), str(outcome["strategy"]), session.isoformat(), gate)
            if key in seen:
                continue
            seen.add(key)
            out.append({"symbol": key[0], "strategy": key[1], "session": key[2], "gate": gate,
                        "reason": outcome.get("reason"), "mode": outcome.get("mode"),
                        "observed_at": _utc(stamp).isoformat(), "seen_at": first_seen[key[:3]]})
    return [trade for trade in out if (trade["symbol"], trade["strategy"], trade["session"]) not in bought]


def taken_trades(rows: Iterable[AuditLog]) -> list[dict]:
    """One sent BUY per ``(symbol, strategy, session)`` from the same outcome rows, oldest first."""
    out: dict[tuple, dict] = {}
    first_seen = _first_seen(rows := list(rows))
    for row in rows:
        payload = row.payload or {}
        for outcome in payload.get("outcomes") or []:
            if outcome.get("status") != "submitted" or not outcome.get("symbol") or not outcome.get("strategy"):
                continue
            session = _session_date(_observed(row)).isoformat()
            key = (str(outcome["symbol"]).upper(), str(outcome["strategy"]), session)
            out.setdefault(key, {"symbol": key[0], "strategy": key[1], "session": session, "mode": outcome.get("mode"),
                                 "seen_at": first_seen[key]})
    return list(out.values())


# ------------------------------------------------------------------ scoring

def barrier_for(policy: Any) -> BarrierConfig:
    """The strategy's tested exit plan as a triple-barrier config (costs as in ``triple_barrier``)."""
    stop = getattr(policy, "stop_loss_pct", None)
    take = getattr(policy, "take_profit_pct", None)
    hold = getattr(policy, "max_holding_sessions", None)
    return BarrierConfig(
        take_profit_pct=float(DEFAULT_TAKE if take is None else take),
        stop_loss_pct=float(DEFAULT_STOP if stop is None else stop),
        max_holding_days=int(hold) if hold else DEFAULT_HOLD_SESSIONS,
    )


def _active(db: Session, symbol: str) -> bool:
    return db.query(Asset.id).filter(Asset.symbol == symbol, Asset.is_active.is_(True)).first() is not None


def report_frame(db: Session, symbol: str) -> Optional[pd.DataFrame]:
    """``daily_frame``, keeping a stock whose prices ended (delisted, or no longer imported).

    Without it such a trade would drop out of the report a week after its
    last price, whatever it had done by then.
    """
    return daily_frame(db, symbol) if _active(db, symbol) else daily_frame(db, symbol, max_age_days=400)


def refresh_lapsed_prices(db: Session, trades: Iterable[Mapping], *, as_of: date,
                          importer: Callable[[Session, str], Any]) -> list[str]:
    """Import daily prices for stocks with an unfinished replay that the daily import no longer covers.

    The stock that was last traded longest ago goes first: its replays end
    soonest, and a newer one still gets its missing days when its turn comes.
    """
    since = sessions_back(as_of, REPLAY_SESSIONS).isoformat()
    recent = sorted((trade for trade in trades if trade["session"] >= since), key=lambda trade: trade["session"], reverse=True)
    out: list[str] = []
    started = time.monotonic()
    last_traded: dict[str, str] = {}
    for trade in recent:
        last_traded.setdefault(trade["symbol"], trade["session"])
    for symbol in sorted(last_traded, key=lambda name: last_traded[name]):
        if len(out) >= MAX_LAPSED_IMPORTS or time.monotonic() - started > LAPSED_IMPORT_SECONDS:
            break
        if _active(db, symbol):
            continue
        out.append(symbol)
        try:
            importer(db, symbol)
            db.commit()
        except Exception as exc:  # one stock must not stop the report
            db.rollback()
            logger.info("gate cost: no daily prices for %s: %s", symbol, exc.__class__.__name__)
    return out


def daily_frame(db: Session, symbol: str, bars: int = HISTORY_BARS, *, max_age_days: int = 7) -> Optional[pd.DataFrame]:
    """Trusted completed daily bars (``trusted_history`` over ``market_prices``), oldest first."""
    from app.services.trusted_data import UntrustedMarketData, trusted_history

    try:
        prices, _source = trusted_history(db, symbol, limit=bars, require_active=False, max_age_days=max_age_days)
    except UntrustedMarketData as exc:
        logger.info("gate cost: no trusted daily bars for %s: %s", symbol, exc)
        return None
    except Exception as exc:  # one symbol must not stop the run
        db.rollback()
        logger.warning("gate cost: daily bars unavailable for %s: %s", symbol, exc)
        return None
    return normalise_frame(prices)


def normalise_frame(prices: pd.DataFrame) -> Optional[pd.DataFrame]:
    if prices is None or len(prices) == 0 or "date" not in prices or "close" not in prices:
        return None
    frame = prices.copy()
    frame["date"] = pd.to_datetime(frame["date"], utc=True, errors="coerce").dt.strftime("%Y-%m-%d")
    frame = frame.dropna(subset=["date"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    for column in ("open", "high", "low", "close"):
        if column not in frame:
            frame[column] = frame["close"]
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "volume" not in frame:
        frame["volume"] = np.nan
    return frame[["date", "open", "high", "low", "close", "volume"]]


# Only consolidated minute bars give the opening print the replay is scored
# against; an IEX-only first trade (about 3% of volume) is a sample of it, so
# without a SIP bar the consolidated daily open stands.
CONSOLIDATED_FEED_CLASSES = ("sip", "sip_delayed")


def intraday_opens(db: Session, session: date) -> dict[str, float]:
    """Each symbol's first consolidated minute bar's open of ``session``, where SIP 1m bars exist (the real opening print)."""
    bounds = session_bounds(session)
    if bounds is None:
        return {}
    opened = _utc(bounds[0])
    try:
        rows = db.query(IntradayBar.symbol, IntradayBar.open).filter(
            IntradayBar.timeframe == "1m", IntradayBar.feed_class.in_(CONSOLIDATED_FEED_CLASSES),
            IntradayBar.opened_at >= opened, IntradayBar.opened_at < opened + timedelta(minutes=5),
        ).order_by(IntradayBar.opened_at).all()
    except Exception:
        db.rollback()
        return {}
    first: dict[str, Any] = {}
    for symbol, price in rows:
        first.setdefault(symbol, price)
    return {symbol: float(price) for symbol, price in first.items() if price is not None and float(price) > 0}


def intraday_open(db: Session, symbol: str, session: date) -> Optional[float]:
    """``intraday_opens`` for one symbol."""
    return intraday_opens(db, session).get(symbol)


def _minutes(db: Session, symbol: str, start: datetime, end: datetime) -> list[IntradayBar]:
    try:
        rows = db.query(IntradayBar).filter(
            IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m",
            IntradayBar.opened_at >= start, IntradayBar.opened_at < end).order_by(IntradayBar.opened_at).all()
    except Exception:
        db.rollback()
        return []
    full = [row for row in rows if row.feed_class in CONSOLIDATED_FEED_CLASSES]
    return [row for row in full or rows if row.close and float(row.close) > 0]


def _basis(minutes: list[IntradayBar], end: datetime, daily_close: float) -> Optional[float]:
    """What turns the day's minute prices into the daily bars' basis (1.0 when they agree).

    The stored daily bars carry every later dividend and split, minute bars
    none.  Unmeasured (``None``) without a minute bar near the close.
    """
    if not minutes or _utc(minutes[-1].opened_at) < end - timedelta(minutes=30):
        return None
    ratio = daily_close / float(minutes[-1].close)
    return 1.0 if abs(ratio - 1) <= SAME_BASIS else ratio


def adjusted_open(db: Session, symbol: str, session: date, daily_close: float, raw: Optional[float]) -> Optional[float]:
    """The opening print ``raw`` in the daily bars' basis; ``None`` (the daily open stands) when that cannot be told."""
    bounds = session_bounds(session)
    if raw is None or bounds is None:
        return None
    end = _utc(bounds[1])
    basis = _basis(_minutes(db, symbol, end - timedelta(minutes=30), end), end, daily_close)
    return None if basis is None else raw * basis


def seen_bar(db: Session, symbol: str, session: date, seen_at: datetime, daily_close: float) -> Optional[dict]:
    """The rest of ``session`` from the minute the signal was first seen: ``open``, ``high``, ``low`` in the daily basis."""
    bounds = session_bounds(session)
    if bounds is None:
        return None
    end = _utc(bounds[1])
    minutes = _minutes(db, symbol, seen_at, end)
    # A quiet stock has no bar for every minute; much later is another price.
    if not minutes or _utc(minutes[0].opened_at) > seen_at + timedelta(minutes=15):
        return None
    basis = _basis(minutes, end, daily_close)
    if basis is None:
        return None
    first = float(minutes[0].open or minutes[0].close)
    return {"open": first * basis,
            "high": max(first, *(float(row.high or row.close) for row in minutes)) * basis,
            "low": min(first, *(float(row.low or row.close) for row in minutes)) * basis}


def _seen_late(trade: Mapping, session: Optional[date]) -> Optional[datetime]:
    """When a trade's signal was first seen, if that was too late for the opening price of ``session``."""
    if not trade.get("seen_at") or session is None or session.isoformat() != trade.get("session"):
        return None
    bounds, seen = session_bounds(session), _utc(datetime.fromisoformat(str(trade["seen_at"])))
    return seen if bounds is not None and seen > _utc(bounds[0]) + SEEN_LATE else None


def _decision_index(trade: Mapping, dates: np.ndarray) -> tuple[Optional[int], Optional[dict]]:
    """``(position of the decision bar, None)``, or ``(None, why it cannot be replayed yet)``.

    A trade names its ``decision_bar`` (the completed bar the signal was made
    on) or the ``session`` its BUY was withheld in, whose decision bar is the
    last one before it.
    """
    bar = trade.get("decision_bar")
    known = np.flatnonzero(dates <= bar) if bar else np.flatnonzero(dates < trade["session"])
    if not len(known):
        return None, {"status": "unscorable", "why": "no daily bar for the decision"}
    t = int(known[-1])
    if bar and dates[t] != bar:
        return None, {"status": "open", "why": "the decision's daily bar is not stored yet", "sessions_elapsed": 0}
    if not bar and t + 1 < len(dates) and dates[t + 1] != trade["session"]:
        return None, {"status": "unscorable", "why": "no daily bar for the session"}
    return t, None


def _marked(replay: pd.DataFrame, t: int, config: BarrierConfig) -> dict:
    """What an unfinished trade is worth: sold at the latest close, through the same cost code as a finished one."""
    last = replay.iloc[-1]
    now = {"date": str(last["date"]), **{name: float(last["close"]) for name in ("open", "high", "low", "close")},
           "volume": np.nan}
    labels = label_events(pd.concat([replay, pd.DataFrame([now])], ignore_index=True), [t],
                          replace(config, max_holding_days=len(replay) - (t + 1)))
    if labels.empty or not math.isfinite(float(labels.iloc[0]["net_return"])):
        return {}
    return {"marked_return": round(float(labels.iloc[0]["net_return"]), 6), "marked_date": now["date"]}


def trade_value(trade: Mapping) -> Optional[float]:
    """A replay's net return: at its exit when finished, at the latest close while open, ``None`` when neither is known."""
    value = {"scored": trade.get("net_return"), "open": trade.get("marked_return")}.get(str(trade.get("status")))
    return None if value is None else float(value)


def score_trade(trade: Mapping, frame: Optional[pd.DataFrame], policy: Any, *,
                exit_signals: Optional[np.ndarray] = None, entry_open: Optional[float] = None,
                entry_bar: Optional[Mapping[str, float]] = None) -> dict:
    """Replay one blocked BUY from the open after its decision bar, under the strategy's exit plan.

    ``trade["session"]`` is the session the BUY was withheld in: decided on
    the bar before it and entered at that session's open.  A caller that knows
    the bar the signal was made on passes ``trade["decision_bar"]`` instead;
    the entry is the next bar's open (``_decision_index``).
    ``entry_open`` replaces the stored daily open when an intraday opening
    print is known; ``entry_bar`` replaces the whole entry day by what was
    left of it when the signal was first seen (``seen_bar``).  Returns the trade with ``status`` ``scored`` /
    ``open`` / ``unscorable``; a scored trade carries its path and net return,
    an open one its value at the latest close (``marked_return``).
    """
    out = dict(trade)
    if policy is None:
        return out | {"status": "unscorable", "why": "strategy has no tested exit plan"}
    if frame is None or frame.empty:
        return out | {"status": "unscorable", "why": "no daily bars"}
    dates = frame["date"].astype(str).to_numpy()
    t, problem = _decision_index(trade, dates)
    if problem is not None:
        return out | problem
    config = barrier_for(policy)
    out["exit_plan"] = {"stop_loss_pct": config.stop_loss_pct, "take_profit_pct": config.take_profit_pct,
                        "max_holding_sessions": config.max_holding_days,
                        "indicator_exit": bool(getattr(policy, "indicator_exit", False))}
    if t + 1 >= len(frame):
        return out | {"status": "open", "why": "the entry session's daily bar is not stored yet", "sessions_elapsed": 0}
    replay = frame
    if entry_bar is not None:
        replay = frame.copy()
        for column in ("open", "high", "low"):
            replay.loc[t + 1, column] = float(entry_bar[column])
        replay.loc[t + 1, "high"] = max(float(entry_bar["high"]), float(replay.loc[t + 1, "close"]))
        replay.loc[t + 1, "low"] = min(float(entry_bar["low"]), float(replay.loc[t + 1, "close"]))
        out["entry_source"] = "first_seen"
    elif entry_open is not None and math.isfinite(entry_open) and entry_open > 0:
        replay = frame.copy()
        replay.loc[t + 1, "open"] = entry_open
        replay.loc[t + 1, "high"] = max(float(replay.loc[t + 1, "high"]), entry_open)
        replay.loc[t + 1, "low"] = min(float(replay.loc[t + 1, "low"]), entry_open)
        out["entry_source"] = "intraday_open"
    else:
        out["entry_source"] = "daily_open"
    signals = None
    if getattr(policy, "indicator_exit", False) and exit_signals is not None and len(exit_signals) == len(replay):
        signals = exit_signals
    labels = label_events(replay, [t], config, exit_signals=signals)
    if labels.empty:
        return out | {"status": "open", "sessions_elapsed": int(len(frame) - 1 - (t + 1)),
                      "entry_date": str(dates[t + 1]), "entry_price": float(replay.loc[t + 1, "open"]), **_marked(replay, t, config)}
    row = labels.iloc[0]
    return out | {
        "status": "scored", "decision_date": str(row["decision_date"]), "entry_date": str(row["entry_date"]),
        "exit_date": str(row["exit_date"]), "entry_price": round(float(row["entry_price"]), 6),
        "exit_price": round(float(row["exit_price"]), 6), "barrier": str(row["barrier"]),
        "holding_sessions": int(row["holding_days"]), "gross_return": round(float(row["gross_return"]), 6),
        "net_return": round(float(row["net_return"]), 6), "win": bool(row["net_return"] > 0),
    }


def _row_by_type(db: Session) -> dict[str, Strategy]:
    """One row per strategy type, the active one when a type has several."""
    rows = db.query(Strategy).order_by(Strategy.id).all()
    rows.sort(key=lambda row: (getattr(row, "current_status", "") != "paper_trading_active", row.id))
    out: dict[str, Strategy] = {}
    for row in rows:
        out.setdefault(row.strategy_type, row)
    return out


def _policy_by_type(rows: Mapping[str, Strategy]) -> dict[str, Any]:
    from app.services.strategy_execution_policy import exit_policy_for

    policies: dict[str, Any] = {}
    for strategy_type, row in rows.items():
        try:
            policies[strategy_type] = exit_policy_for(row)
        except Exception:
            policies[strategy_type] = None
    return policies


def _exit_signals(frame: pd.DataFrame, strategy_type: str, parameters: Optional[Mapping] = None) -> Optional[np.ndarray]:
    """Per-bar indicator exit: a discovered rule's own condition, else the fixed replica of the strategy."""
    from app.services import meta_label_primary as primary
    from app.services.strategies import rules

    try:
        rule = (parameters or {}).get("rule")
        if rule is not None:
            return np.asarray(rules.exit_signals(frame, rules.validate_rule(rule)), dtype=bool) if rule.get("exit") else None
        signals = primary.replay_exit_signals(frame, strategy_type)
    except Exception as exc:
        logger.info("gate cost: indicator exit unavailable for %s: %s", strategy_type, exc)
        return None
    return None if signals is None else np.asarray(signals, dtype=bool)


def score_trades(db: Session, trades: list[dict], *, loader: Optional[Callable] = None,
                 policies: Optional[Mapping[str, Any]] = None, opens: Optional[Callable] = None,
                 seen: Optional[Callable] = None) -> list[dict]:
    """Score every blocked trade; bars are loaded once per symbol, exits once per (symbol, strategy)."""
    loader = loader or (lambda symbol: daily_frame(db, symbol))
    prints: dict[date, dict[str, float]] = {}  # one question a session, not one a trade

    def opening(symbol: str, session: date) -> Optional[float]:
        if session not in prints:
            prints[session] = intraday_opens(db, session)
        return adjusted_open(db, symbol, session, closes(symbol, session), prints[session].get(symbol))

    opens = opens or opening
    seen = seen or (lambda symbol, session, at: seen_bar(db, symbol, session, at, closes(symbol, session)))
    rows = _row_by_type(db)
    policies = dict(policies) if policies is not None else _policy_by_type(rows)
    frames: dict[str, Optional[pd.DataFrame]] = {}
    exits: dict[tuple[str, str], Optional[np.ndarray]] = {}

    def closes(symbol: str, session: date) -> float:
        frame = frames[symbol]
        return float(frame.loc[frame["date"].astype(str) == session.isoformat(), "close"].iloc[0])

    out = []
    for trade in trades:
        symbol = trade["symbol"]
        if symbol not in frames:
            frames[symbol] = loader(symbol)
        frame = frames[symbol]
        policy = policies.get(trade["strategy"])
        key = (symbol, trade["strategy"])
        if key not in exits:
            exits[key] = _exit_signals(frame, trade["strategy"], getattr(rows.get(trade["strategy"]), "parameters", None)) if (
                frame is not None and getattr(policy, "indicator_exit", False)) else None
        entry_session = None
        if frame is not None:
            dates = frame["date"].astype(str).to_numpy()
            decided, _problem = _decision_index(trade, dates)
            if decided is not None and decided + 1 < len(dates):
                entry_session = date.fromisoformat(str(dates[decided + 1]))
        late = _seen_late(trade, entry_session)
        if late is not None:
            bar = seen(symbol, entry_session, late)
            out.append(score_trade(trade, frame, policy, exit_signals=exits[key], entry_bar=bar) if bar else dict(trade) | {
                "status": "unscorable", "why": "first seen later in the day, and no price of that minute is stored"})
            continue
        entry_open = opens(symbol, entry_session) if entry_session is not None else None
        out.append(score_trade(trade, frame, policy, exit_signals=exits[key], entry_open=entry_open))
    return out


def settled_returns(frame: Optional[pd.DataFrame], policy: Any, sessions: Iterable[str],
                    exit_signals: Optional[np.ndarray] = None) -> dict[str, float]:
    """Net return of a BUY at each session's open, for the sessions whose whole holding time the bars cover."""
    if frame is None or frame.empty or policy is None:
        return {}
    config = barrier_for(policy)
    position = {day: index for index, day in enumerate(frame["date"].astype(str))}
    decided = [index - 1 for day in sorted(set(sessions)) if (index := position.get(day)) is not None
               and index >= 1 and index + config.max_holding_days < len(frame)]
    if not decided:
        return {}
    if not getattr(policy, "indicator_exit", False) or exit_signals is None or len(exit_signals) != len(frame):
        exit_signals = None
    labels = label_events(frame, decided, config, exit_signals=exit_signals)
    return {str(day): float(net) for day, net in zip(labels["entry_date"], labels["net_return"]) if math.isfinite(net)}


def same_day_returns(db: Session, trades: list[dict], *, loader: Callable, policies: Optional[Mapping[str, Any]] = None,
                     listed: Optional[Iterable[str]] = None) -> list[dict]:
    """Attach ``settled_return`` and ``same_day_return`` (the average of the comparable stocks) to each trade.

    Both sides use the stored daily open, the strategy's exits and the same costs.
    """
    from app.services.trading_universe import ETF_SYMBOLS

    listed = sorted({str(symbol).upper() for symbol in (listed if listed is not None else settings.paper_execution_symbols)})
    rows = _row_by_type(db)
    policies = policies if policies is not None else _policy_by_type(rows)
    sessions: dict[str, set[str]] = defaultdict(set)
    for trade in trades:
        sessions[trade["strategy"]].add(trade["session"])
    settled: dict[str, dict[str, dict[str, float]]] = {}
    for strategy, days in sessions.items():
        policy = policies.get(strategy)
        settled[strategy] = {}
        for symbol in listed if policy is not None else ():
            frame = loader(symbol)
            signals = _exit_signals(frame, strategy, getattr(rows.get(strategy), "parameters", None)) if (
                frame is not None and getattr(policy, "indicator_exit", False)) else None
            settled[strategy][symbol] = settled_returns(frame, policy, days, signals)
    out = []
    for trade in trades:
        table, symbol, day = settled[trade["strategy"]], trade["symbol"], trade["session"]
        own = table.get(symbol, {}).get(day)
        if own is None:
            out.append(trade)
            continue
        peers = [values[day] for peer, values in table.items()
                 if peer != symbol and day in values and (peer in ETF_SYMBOLS) == (symbol in ETF_SYMBOLS)]
        out.append(trade | {"settled_return": round(own, 6)}
                   | ({"same_day_return": round(sum(peers) / len(peers), 6)} if len(peers) >= MIN_PEERS else {}))
    return out


# -------------------------------------------------------------- aggregation

def _bps(value: float) -> float:
    return round(value * 10_000, 1)


def compared_with(gate: Any) -> str:
    return CASH if gate in WHOLE_DAY_GATES else SAME_DAY


def daily_figures(trades: Iterable[Mapping], against: str) -> list[list]:
    """``[session, trades, mean of (blocked trade minus its comparison)]`` per day, oldest first."""
    days: dict[str, list[float]] = defaultdict(list)
    for trade in trades:
        own, other = trade.get("settled_return"), 0.0 if against == CASH else trade.get("same_day_return")
        if own is not None and other is not None:
            days[str(trade["session"])].append(float(own) - float(other))
    return [[day, len(days[day]), round(sum(days[day]) / len(days[day]), 6)] for day in sorted(days)]


def judge(days: Iterable[Iterable], against: str) -> dict:
    """The verdict on one group's daily figures, with what it rests on."""
    # Trades blocked up to a holding time apart share market days, so nearby days are not separate evidence.
    test = sequential_verdict([float(mean) for _day, _count, mean in sorted(days, key=lambda row: row[0])], overlap=OVERLAP_DAYS)
    count, worth = test["count"], test["effective_count"]
    versus = _bps(test["mean_pct"] / 100) if count else None
    label = {"adds_value": COSTLY, "loses_value": EARNING}.get(test["verdict"], TOO_EARLY)
    if not count:
        evidence = "no day can be compared yet"
    elif worth < MIN_TRADES:
        evidence = (f"{count} day{'s' if count != 1 else ''} compared with {against}, worth {int(worth)} separate ones; "
                    f"{MIN_TRADES} needed")
    elif label == TOO_EARLY:
        evidence = f"{count} days compared with {against}: no difference beyond chance yet"
    else:
        evidence = f"{count} days compared: {abs(versus):.0f} bps a day {'better' if versus > 0 else 'worse'} than {against}"
    return {"verdict": label, "evidence": evidence, "compared_with": against, "days_compared": count,
            "days_worth": round(worth, 1), "versus_bps": versus,
            "versus_low_bps": None if test["low_pct"] is None else _bps(test["low_pct"] / 100),
            "versus_high_bps": None if test["high_pct"] is None else _bps(test["high_pct"] / 100)}


def summarise(trades: Iterable[dict], *, against: str = SAME_DAY, days: Optional[Iterable[Iterable]] = None,
              notional: float = BarrierConfig().position_notional) -> dict:
    """Counts, mean net return, win rate and forfeited-vs-avoided totals for one group of trades, and its verdict.

    The totals cover finished trades and open ones at their latest value.
    ``finished_mean_net_bps`` is the finished trades alone, which leans low.
    The verdict reads the daily figures only: ``days``, or those of ``trades``.
    """
    trades = list(trades)
    scored = [trade for trade in trades if trade.get("status") == "scored"]
    returns = [value for trade in trades if (value := trade_value(trade)) is not None]
    finished = [float(trade["net_return"]) for trade in scored]
    wins = [value for value in returns if value > 0]
    losses = [value for value in returns if value <= 0]
    mean = sum(returns) / len(returns) if returns else None
    forfeited = sum(wins)
    avoided = -sum(losses)
    return {
        "blocked": len(trades), "scored": len(scored), "valued": len(returns),
        "open": sum(trade.get("status") == "open" for trade in trades),
        "unscorable": sum(trade.get("status") == "unscorable" for trade in trades),
        "mean_net_bps": _bps(mean) if mean is not None else None,
        "finished_mean_net_bps": _bps(sum(finished) / len(finished)) if finished else None,
        "win_rate": round(len(wins) / len(returns), 4) if returns else None,
        "forfeited_profit_bps": _bps(forfeited), "avoided_losses_bps": _bps(avoided),
        "net_bps": _bps(forfeited - avoided),
        # The same totals in dollars at the cost model's nominal order size.
        "forfeited_profit": round(forfeited * notional, 2), "avoided_losses": round(avoided * notional, 2),
        "net_profit_forfeited": round((forfeited - avoided) * notional, 2),
        **judge(daily_figures(trades, against) if days is None else days, against),
    }


def merged_days(groups: Iterable[Iterable[Iterable]]) -> list[list]:
    """Several strategies' daily figures as one gate's: the average trade of each day."""
    counts: Counter = Counter()
    totals: dict[str, float] = defaultdict(float)
    for days in groups:
        for day, count, mean in days:
            counts[day] += count
            totals[day] += count * mean
    return [[day, counts[day], round(totals[day] / counts[day], 6)] for day in sorted(counts)]


def aggregate(trades: list[dict], *, earlier: Optional[Mapping[tuple[str, str], list]] = None) -> dict:
    """Per gate (across strategies) and per (gate, strategy).

    ``earlier`` holds the daily figures of days before the window.  They count
    toward the verdict of a pair; the totals describe the window only, so a
    pair with no trade left in it is not listed but keeps its days.
    """
    by_gate: dict[str, list[dict]] = defaultdict(list)
    by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for trade in trades:
        by_gate[trade["gate"]].append(trade)
        by_pair[(trade["gate"], trade["strategy"])].append(trade)
    evidence = {pair: list(days) for pair, days in (earlier or {}).items()}
    for pair, members in by_pair.items():
        evidence[pair] = evidence.get(pair, []) + daily_figures(members, compared_with(pair[0]))
    gates = [{"gate": gate, **summarise(members, against=compared_with(gate),
                                        days=merged_days(days for pair, days in evidence.items() if pair[0] == gate))}
             for gate, members in by_gate.items()]
    gates.sort(key=lambda item: (-item["blocked"], item["gate"]))
    pairs = [{"gate": gate, "strategy_type": strategy,
              **summarise(members, against=compared_with(gate), days=evidence[(gate, strategy)])}
             for (gate, strategy), members in by_pair.items()]
    pairs.sort(key=lambda item: (-item["blocked"], item["gate"], item["strategy_type"]))
    return {"gates": gates, "by_strategy": pairs,
            "evidence_days": [{"gate": gate, "strategy_type": strategy, "days": days}
                              for (gate, strategy), days in sorted(evidence.items()) if days]}


def _earlier_days(report: Optional[Mapping], first: str) -> dict[tuple[str, str], list]:
    """The daily figures the last report kept for days before ``first``; those since are measured again."""
    if not report or report.get("rule") != RULE:
        return {}
    return {(item["gate"], item["strategy_type"]): kept for item in report.get("evidence_days") or []
            if (kept := [list(day) for day in item["days"] if day[0] < first])}


def taken_against_withheld(taken: Iterable[Mapping], trades: Iterable[Mapping]) -> list[dict]:
    """One row per session with a taken trade: its replays against the average withheld BUY in other symbols that day."""
    ours: dict[str, list] = defaultdict(list)
    for trade in taken:
        if trade_value(trade) is not None:
            ours[str(trade["session"])].append(trade)
    by_session: dict[str, list] = defaultdict(list)
    for trade in trades:
        if str(trade.get("session")) in ours:
            by_session[str(trade["session"])].append(trade)
    out = []
    for session in sorted(ours):
        symbols = {trade["symbol"] for trade in ours[session]}
        # A signal two gates stopped is one signal.
        others = list({(trade["symbol"], trade["strategy"]): value for trade in by_session[session]
                       if trade.get("symbol") not in symbols and (value := trade_value(trade)) is not None}.values())
        own = fmean(trade_value(trade) for trade in ours[session])
        out.append({"session": session, "taken": len(ours[session]), "withheld": len(others),
                    "taken_net": round(own, 6), "withheld_mean": round(fmean(others), 6) if others else None,
                    "best_withheld": round(max(others), 6) if others else None})
    return out


def _earlier_choices(report: Optional[Mapping], first: str) -> list[dict]:
    """What the last report kept of sessions before ``first``, for the decision review's comparison."""
    if not report or report.get("rule") != RULE:
        return []
    rows = report.get("choices")
    if rows is None:  # a report from before they were kept
        rows = taken_against_withheld(report.get("taken") or [], report.get("trades") or [])
    return [dict(row) for row in rows if row["session"] < first]


# ------------------------------------------------------------------- report

def build_gate_costs(db: Session, *, now: Optional[datetime] = None, sessions: Optional[int] = None,
                     loader: Optional[Callable] = None, listed: Optional[Iterable[str]] = None,
                     policies: Optional[Mapping[str, Any]] = None, opens: Optional[Callable] = None,
                     importer: Optional[Callable[[Session, str], Any]] = None) -> dict:
    now = _utc(now or datetime.now(UTC))
    sessions = int(sessions if sessions is not None else settings.gate_cost_lookback_sessions)
    as_of = last_completed_session(now)
    first = sessions_back(as_of, max(sessions - 1, 0))
    start = datetime.combine(first, datetime.min.time(), ET)
    outcome_rows = _outcome_rows(db, start, now)
    withheld = blocked_trades(outcome_rows)
    outages = Counter(trade["gate"] for trade in withheld if trade["gate"] in OUTAGE_GATES)
    blocked = [trade for trade in withheld if trade["gate"] not in OUTAGE_GATES]
    bought = taken_trades(outcome_rows)
    if importer is not None:
        refresh_lapsed_prices(db, blocked + bought, as_of=as_of, importer=importer)
    frames: dict[str, Optional[pd.DataFrame]] = {}
    load = loader or (lambda symbol: report_frame(db, symbol))

    def once(symbol: str) -> Optional[pd.DataFrame]:  # blocked and taken share most symbols
        if symbol not in frames:
            frames[symbol] = load(symbol)
        return frames[symbol]

    scored = same_day_returns(db, score_trades(db, blocked, loader=once, policies=policies, opens=opens),
                              loader=once, policies=policies, listed=listed)
    taken = score_trades(db, bought, loader=once, policies=policies, opens=opens)
    # A signal two gates stopped is one trade in the totals, and one in each gate.
    signals = {(trade["symbol"], trade["strategy"], trade["session"]): trade for trade in scored}
    last = latest_gate_costs(db)
    totals = aggregate(scored, earlier=_earlier_days(last, first.isoformat()))
    stored = scored[-MAX_STORED_TRADES:]
    return {
        "as_of": as_of.isoformat(), "generated_at": now.isoformat(),
        "window": {"sessions": sessions, "first_session": first.isoformat(), "last_session": as_of.isoformat()},
        "rule": RULE, "min_days": MIN_TRADES,
        "totals": summarise(signals.values()),
        "outages": {"withheld": sum(outages.values()), "by_reason": dict(outages.most_common())},
        **totals,
        "trades": stored, "trades_truncated": len(scored) - len(stored),
        "taken": taken[-MAX_STORED_TRADES:],
        # Like ``evidence_days``, kept after they leave the window: few sessions have a taken trade, and the
        # review needs more of them than one window can hold.
        "choices": _earlier_choices(last, first.isoformat()) + taken_against_withheld(taken, scored),
        "method": ("Each withheld BUY is replayed from the open of the session it was withheld in (from the price of the "
                   "minute it was first seen, if that was later in the day), under the "
                   "strategy's own tested exits, over stored daily bars, with volatility-scaled costs on both sides (triple_barrier). "
                   "Trades still inside their horizon count at the latest close, as if sold there. The verdict rests on "
                   "one figure a day: the blocked trades against the other listed stocks bought the same day under the "
                   "same exits, or against holding cash for a gate that stops the whole day."),
        "paper_only": True, "mutates_strategy_state": False,
    }


def latest_gate_costs(db: Session) -> Optional[dict]:
    row = db.query(AuditLog).filter(AuditLog.event_type == EVENT, AuditLog.action == ACTION).order_by(
        AuditLog.id.desc()).first()
    return (row.payload or {}).get("report") if row else None


def record_gate_costs(db: Session, *, now: Optional[datetime] = None, force: bool = False, **kwargs) -> dict:
    """Store one gate-cost report per completed session (paper only)."""
    now = _utc(now or datetime.now(UTC))
    as_of = last_completed_session(now).isoformat()
    latest = latest_gate_costs(db)
    if latest and latest.get("as_of") == as_of and latest.get("rule") == RULE and not force:
        return {"status": "complete", "recorded": False, "as_of": as_of,
                "reason": "gate costs already recorded for this session", "paper_only": True}
    report = build_gate_costs(db, now=now, **kwargs)
    costly = [f"{item['gate']}/{item['strategy_type']}" for item in report["by_strategy"] if item["verdict"] == COSTLY]
    totals = report["totals"]
    write_audit_log(
        db, event_type=EVENT, action=ACTION, status="recorded",
        message=(f"gate costs through {as_of}: {totals['blocked']} blocked BUYs, {totals['scored']} scored, "
                 f"{len(costly)} costly gate/strategy pairs"),
        payload={"report": report, "paper_only": True},
    )
    db.commit()
    return {"status": "complete", "recorded": True, "as_of": as_of, "blocked": totals["blocked"],
            "scored": totals["scored"], "open": totals["open"], "costly": costly, "paper_only": True}


# -------------------------------------------------------------- projections

def gate_costs_view(db: Session) -> dict:
    """The latest stored report for ``GET /stock-paper/gate-costs``."""
    latest = latest_gate_costs(db)
    return {"latest": latest, "min_days": MIN_TRADES, "rule": RULE,
            "lookback_sessions": int(settings.gate_cost_lookback_sessions),
            "verdicts": {COSTLY: "beyond chance, the blocked trades did better than their comparison: the gate forfeits "
                                 "more than it saves", EARNING: "beyond chance, they did worse: the gate avoids "
                                 "losses", TOO_EARLY: "too few separate days, or no difference beyond chance yet"},
            "whole_day_gates": sorted(WHOLE_DAY_GATES),
            "engine_gates": sorted(ENGINE_GATES), "paper_only": True}


def scoreboard_gate_costs(db: Session) -> dict:
    """The ``gate_costs`` section of the learning scoreboard."""
    latest = latest_gate_costs(db)
    if not latest:
        return {"as_of": None, "status": "waiting",
                "detail": "No gate-cost report yet; the first runs after the next session's close.",
                "gates": [], "by_strategy": [], "costly": []}
    if latest.get("rule") != RULE:
        return {"as_of": latest.get("as_of"), "status": "waiting",
                "detail": "The last report used the old verdict rule; the next run judges every gate again.",
                "gates": [], "by_strategy": [], "costly": []}
    totals = latest.get("totals") or {}
    keys = ("gate", "strategy_type", "blocked", "scored", "open", "valued", "mean_net_bps", "finished_mean_net_bps", "win_rate",
            "forfeited_profit_bps", "avoided_losses_bps", "net_bps", "verdict", "evidence", "compared_with",
            "days_compared", "days_worth", "versus_bps", "versus_low_bps", "versus_high_bps")
    pairs = [{key: item.get(key) for key in keys} for item in latest.get("by_strategy") or []]
    gates = [{key: item.get(key) for key in keys if key != "strategy_type"} for item in latest.get("gates") or []]
    costly = [item for item in pairs if item["verdict"] == COSTLY]
    return {
        "as_of": latest.get("as_of"), "window": latest.get("window"), "min_days": latest.get("min_days"),
        "status": "ok",
        "detail": (f"{totals.get('blocked', 0)} blocked BUYs in the window, {totals.get('scored', 0)} scored, "
                   f"{totals.get('open', 0)} still open at their latest value; {len(costly)} gate/strategy pairs are costly."),
        "totals": totals, "gates": gates, "by_strategy": pairs, "costly": costly,
    }


def costly_gate_lessons(db: Session, *, report: Optional[Mapping] = None) -> list[dict]:
    """Lessons for the experiment engine: one per costly (engine gate, strategy) pair.

    Shaped like ``loss_diagnosis.repeating_failures`` rows so ``plan_experiments``
    treats them as any other lesson; the cause names the gate's template.
    """
    report = report if report is not None else latest_gate_costs(db)
    if not report or report.get("rule") != RULE:
        return []
    out = []
    for item in report.get("by_strategy") or []:
        gate = item.get("gate")
        if item.get("verdict") != COSTLY or gate not in ENGINE_GATES:
            continue
        mean = float(item.get("mean_net_bps") or 0.0)
        out.append({
            "strategy_type": item["strategy_type"], "cause": ENGINE_GATES[gate], "family": "gate_cost",
            "count": int(item["days_compared"]), "blocked": int(item.get("blocked") or 0),
            "mean_net_bps": mean, "net_bps": item.get("net_bps"), "gate": gate,
            "versus_bps": item["versus_bps"], "compared_with": item["compared_with"],
            "lesson": LESSON_TEXT.format(gate=gate, days=item["days_compared"], versus_bps=item["versus_bps"],
                                         compared_with=item["compared_with"]),
            "proposal": PROPOSAL_TEXT, "contributing": {}, "source": "gate_cost",
            "as_of": report.get("as_of"), "auto_apply": False, "requires_fresh_holdout_and_forward_trial": True,
        })
    out.sort(key=lambda item: (-item["count"], item["strategy_type"], item["cause"]))
    return out
