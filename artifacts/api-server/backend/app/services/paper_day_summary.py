"""One session's paper activity, added up: orders sent, fills, and the BUYs that were not taken.

The Overview's decision list is the newest ``buy_signal_outcomes`` row, the
picture of one minute.  From ten to four on, the closing rule refuses every
BUY, so for the rest of the evening a day with three purchases and ten names
refused by the daily entry limit read "0 submitted, all skipped: last 10
minutes before the close" (2026-12-30).  Here every row of the session counts,
and each symbol and strategy is listed once, under the reason that decided it.

Read only: no broker call, no signal, no write.
"""
from __future__ import annotations

import threading
import weakref
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AuditLog, StockPaperFill, StockPaperOrder
from app.services.exchange_sessions import session_bounds
from app.services.headline_return import account_change
from app.services.reason_codes import OTHER, reason_code
from app.services.stock_paper_ledger import PROBE_SOURCE

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
ZERO = Decimal("0")
# The clock refused the BUY, not the signal: any other reason of the day says more.
CLOCK_CODES = frozenset({"time_of_day", "entry_window", "exit_pending", "sell_pending"})
# The strategy (or the account) already had the stock: nothing was missed.
HELD_CODES = frozenset({"no_pyramiding", "one_position_per_symbol"})
# Recorded for research; these strategies have no capital to spend.
RESEARCH_CODES = frozenset({"shadow", "research_only"})
DEAD_ORDERS = frozenset({"cancelled", "canceled", "rejected", "expired", "blocked", "failed", "unknown"})
FAILED = "failed"
LABELS = {
    "exploration_date_cap": "daily limit on new positions reached",
    "exploration_budget": "daily learning budget spent",
    "exploration_limit": "below the learning-trade rules",
    "exploration_lane": "below the learning-trade rules",
    "sector_cap": "enough positions in that sector",
    "position_limit": "position limit reached",
    "earnings_blackout": "earnings due while it would be held",
    "announcement_blackout": "economic announcement due",
    "stop_cooldown": "stopped out recently",
    "exit_cooldown": "sold recently",
    "stoploss_guard": "too many recent stop-outs",
    "reentry_limit": "already traded today",
    "market_gate": "market trend rule",
    "vix_gate": "volatility rule",
    "regime_gate": "market regime rule",
    "sector_gate": "sector trend rule",
    "breadth_gate": "market breadth rule",
    "meta_label": "win-chance filter",
    "whole_share": "one share costs more than the trade size",
    "exit_legs_live": "an earlier exit order is still working",
    "time_of_day": "only wanted near the open or the close",
    "entry_window": "outside the entry window",
    "stale_signal_bar": "price data too old",
    "price_check": "prices that do not fit each other",
    "no_reference_price": "no trusted price",
    "account_not_reconciled": "account not reconciled",
    "kill_switch": "kill switch on",
    "launch_admission": "trading not admitted",
    FAILED: "order failed",
    OTHER: "other reason",
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def latest_session(now: datetime) -> date | None:
    """The newest session that has opened by ``now``: today's once it opens, else the one before."""
    day = _utc(now).astimezone(ET).date()
    for _ in range(15):
        bounds = session_bounds(day)
        if bounds is not None and _utc(bounds[0]) <= _utc(now):
            return day
        day -= timedelta(days=1)
    return None


# ------------------------------------------------------------- BUY outcomes

class _Outcomes:
    """The day's outcome rows folded so far. A session writes a few hundred of
    them, so a refresh reads only the rows added since the last one."""

    def __init__(self, day: date):
        self.day, self.last_id = day, 0
        self.pairs: dict[tuple[str, str], dict] = {}

    def add(self, payload: dict | None) -> None:
        for item in (payload or {}).get("outcomes") or []:
            status = item.get("status")
            pair = self.pairs.setdefault((str(item.get("symbol")), str(item.get("strategy"))),
                                         {"sent": False, "decided": None, "clock": None})
            if status == "submitted":
                pair["sent"] = True
                continue
            code = FAILED if status == FAILED else (
                item.get("reason_code") or reason_code(item.get("reason"), status) or OTHER)
            pair["clock" if code in CLOCK_CODES else "decided"] = code

    def summary(self) -> dict:
        sent, held, research, skipped = [], [], [], {}
        for (symbol, _strategy), pair in sorted(self.pairs.items()):
            code = pair["decided"] or pair["clock"]
            if pair["sent"]:
                sent.append(symbol)
            elif code in HELD_CODES:
                held.append(symbol)
            elif code in RESEARCH_CODES:
                research.append(symbol)
            else:
                skipped.setdefault(code, []).append(symbol)
        return {
            "sent": sent,
            "already_held": held,
            "research_only": len(research),
            "skipped": sum(len(symbols) for symbols in skipped.values()),
            "skipped_by_reason": [
                {"code": code, "label": LABELS.get(code, str(code).replace("_", " ")), "symbols": symbols}
                for code, symbols in sorted(skipped.items(), key=lambda item: (-len(item[1]), item[0]))
            ],
        }


_LOCK = threading.Lock()
_CACHE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _outcomes(db: Session, day: date, start: datetime, end: datetime) -> dict:
    with _LOCK:
        cached = _CACHE.get(db.get_bind())
        state = cached if cached is not None and cached.day == day else _Outcomes(day)
        rows = db.execute(select(AuditLog.id, AuditLog.payload).where(
            AuditLog.event_type == "stock_paper", AuditLog.action == "buy_signal_outcomes",
            AuditLog.id > state.last_id,
            AuditLog.created_at >= start.replace(tzinfo=None), AuditLog.created_at < end.replace(tzinfo=None),
        ).order_by(AuditLog.id)).all()
        for row_id, payload in rows:
            state.add(payload)
            state.last_id = row_id
        _CACHE[db.get_bind()] = state
        return state.summary()


# --------------------------------------------------------- orders and fills

def _trades(db: Session, account, strategies: dict, start: datetime, end: datetime) -> dict:
    orders = db.scalars(select(StockPaperOrder).where(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.created_at >= start, StockPaperOrder.created_at < end,
    )).all()
    # A bracket's protective legs are rows of their own; nobody decided them.
    placed = [row for row in orders if row.leg_role is None]
    fills = db.scalars(select(StockPaperFill).where(
        StockPaperFill.account_id == account.id,
        StockPaperFill.filled_at >= start, StockPaperFill.filled_at < end,
    ).order_by(StockPaperFill.filled_at, StockPaperFill.id)).all()
    known = {row.id: row for row in orders}
    earlier = {row.order_id for row in fills if row.order_id and row.order_id not in known}
    if earlier:  # a protective leg placed on an earlier day
        known.update({row.id: row for row in db.scalars(select(StockPaperOrder).where(StockPaperOrder.id.in_(earlier)))})
    grouped: dict = {}
    for fill in fills:  # one order may fill in several pieces
        grouped.setdefault((fill.order_id or f"fill-{fill.id}", fill.symbol, fill.side), []).append(fill)
    trades = []
    for (_order, symbol, side), parts in grouped.items():
        order = known.get(parts[0].order_id)
        strategy = strategies.get(order.strategy_id) if order is not None else None
        quantity = sum((part.quantity for part in parts), ZERO)
        value = sum((part.quantity * part.price for part in parts), ZERO)
        trades.append({
            "symbol": symbol, "side": side, "quantity": format(quantity.normalize(), "f"),
            "price": str((value / quantity).quantize(Decimal("0.0001"))),
            "strategy": (strategy.name if strategy
                         else "Cost probe" if order is not None and order.source == PROBE_SOURCE else None),
            "exit": order.leg_role if order is not None else None,
            "at": _utc(parts[-1].filled_at).isoformat(),
        })
    return {
        "orders": {
            "buy": sum(row.side == "buy" for row in placed),
            "sell": sum(row.side == "sell" for row in placed),
            "not_filled": sum(str(row.status) in DEAD_ORDERS for row in placed),
        },
        "trades": sorted(trades, key=lambda row: row["at"]),
    }


def day_summary(db: Session, account, strategies: dict, now: datetime) -> dict | None:
    """The newest session's totals up to ``now``; ``None`` when no session or account is known."""
    now = _utc(now)
    day = latest_session(now)
    if day is None or account is None:
        return None
    start = datetime(day.year, day.month, day.day, tzinfo=ET).astimezone(UTC)
    following = day + timedelta(days=1)
    end = datetime(following.year, following.month, following.day, tzinfo=ET).astimezone(UTC)
    return {
        "session": day.isoformat(),
        "is_today": day == now.astimezone(ET).date(),
        # Holdings move the account on a day without a single trade.
        "account": account_change(db, start, end, account),
        **_trades(db, account, strategies, start, end),
        "buys": _outcomes(db, day, start, end),
    }
