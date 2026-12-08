"""The one number the Overview leads with: the paper account against holding the index.

No screen answered "is this making money, and would the index fund have made
more?".  The dashboard's profit fields were fixed at empty, and every other
report covered one book, one strategy or one window.

This measures the whole account from its first recorded equity to now, net of
money paid in or out, and sets it against the same starting money left in
``passive_arm_equity_symbol`` over the same dates.  It is a plain dollar
comparison between two observations, not a time-weighted return:

* The account side is the broker's own equity, so every cost the paper broker
  charged is already in it.  Paper fills can still be kinder than real ones.
* The index side uses adjusted daily closes (dividends included) when both
  ends have them, and says so when it falls back to plain closes.

Read-only.  Three small queries; nothing here loads a whole table.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import MarketPrice, StockPaperBrokerActivity, StockPaperEquitySnapshot

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
ZERO = Decimal("0")
CENT = Decimal("0.01")
FUNDING_TYPES = ("CSD", "CSW")
UNCLASSIFIED_CASH_TYPES = ("JNLC",)
MIN_DAYS = 1


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _unavailable(reason: str, symbol: str) -> dict:
    return {"status": "unavailable", "reason": reason, "benchmark_symbol": symbol, "paper_only": True}


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT))


def _pct(value: Decimal) -> float:
    return round(float(value * 100), 4)


def _close(db: Session, symbol: str, day: date, *, first_on_or_after: bool = False):
    """``(price_date, close, adjusted_close)`` nearest ``day``: the last on or before it, or the first on or after."""
    query = select(MarketPrice.price_date, MarketPrice.close, MarketPrice.adjusted_close).where(
        MarketPrice.symbol == symbol, MarketPrice.close.isnot(None), MarketPrice.close > 0)
    if first_on_or_after:
        query = query.where(MarketPrice.price_date >= day).order_by(MarketPrice.price_date, MarketPrice.id.desc())
    else:
        query = query.where(MarketPrice.price_date <= day).order_by(MarketPrice.price_date.desc(), MarketPrice.id.desc())
    return db.execute(query.limit(1)).first()


def _external_cash(db: Session, account_id: int, after: date) -> tuple[Decimal, Optional[str]]:
    """Money paid in (positive) or out since ``after``; a reason when it cannot be classified."""
    from app.services import alpaca_activity_v2 as activity

    rows = db.execute(select(StockPaperBrokerActivity.activity_type, StockPaperBrokerActivity.normalized_payload,
                             StockPaperBrokerActivity.raw_payload).where(
        StockPaperBrokerActivity.account_id == account_id,
        StockPaperBrokerActivity.activity_type.in_(FUNDING_TYPES + UNCLASSIFIED_CASH_TYPES))).all()
    total = ZERO
    for kind, normalized, raw in rows:
        try:
            event = normalized or activity.normalize(raw)
            amount = activity.amount(event["gross_cash_delta"])
            effective = date.fromisoformat(str(event.get("effective_date"))[:10])
        except (ValueError, KeyError, TypeError):
            return ZERO, "a cash activity could not be read"
        if effective <= after or not amount:
            continue
        if kind in UNCLASSIFIED_CASH_TYPES:
            return ZERO, "a cash journal since the start has not been classified as funding or not"
        total += amount
    return total, None


def headline_return(db: Session, account, *, now: Optional[datetime] = None) -> dict:
    symbol = str(settings.passive_arm_equity_symbol or "VOO").upper()
    if account is None:
        return _unavailable("the paper account is not initialized", symbol)
    now = _utc(now or datetime.now(UTC))
    first = db.execute(select(StockPaperEquitySnapshot.observed_at, StockPaperEquitySnapshot.equity).where(
        StockPaperEquitySnapshot.account_id == account.id, StockPaperEquitySnapshot.equity > 0,
    ).order_by(StockPaperEquitySnapshot.observed_at, StockPaperEquitySnapshot.id).limit(1)).first()
    if first is None or account.equity is None:
        return _unavailable("no account equity has been recorded yet", symbol)
    start_at, start_equity, equity = _utc(first[0]), Decimal(first[1]), Decimal(account.equity)
    start_day, today = start_at.astimezone(ET).date(), now.astimezone(ET).date()
    days = (today - start_day).days
    if days < MIN_DAYS:
        return _unavailable("the account has less than a day of history", symbol)
    funding, problem = _external_cash(db, account.id, start_day)
    if problem:
        return _unavailable(problem, symbol)

    profit = equity - start_equity - funding
    result = {
        "status": "ok", "paper_only": True,
        "start_at": start_at.isoformat(), "as_of": now.isoformat(), "days": days,
        "start_equity": _money(start_equity), "equity": _money(equity), "net_funding": _money(funding),
        "profit": _money(profit), "return_pct": _pct(profit / start_equity),
        "benchmark_symbol": symbol, "benchmark": None, "versus_benchmark": None,
        "basis": ("Broker-reported paper equity now against the first recorded equity, less money paid in or out. "
                  "Broker charges are included; paper fills can be kinder than real ones."),
    }
    # The opening snapshot is taken during a session, so the index starts from
    # the close before it; with no earlier bar, from the first one after.
    opening = _close(db, symbol, start_day) or _close(db, symbol, start_day, first_on_or_after=True)
    closing = _close(db, symbol, today)
    if opening is None or closing is None or closing[0] <= opening[0]:
        result["benchmark"] = {"status": "unavailable", "reason": f"no {symbol} daily closes cover the period"}
        return result
    adjusted = bool(opening[2] and closing[2] and opening[2] > 0)
    begin, end = (Decimal(opening[2]), Decimal(closing[2])) if adjusted else (Decimal(opening[1]), Decimal(closing[1]))
    index_return = end / begin - 1
    index_profit = start_equity * index_return
    result["benchmark"] = {
        "status": "ok", "from_date": opening[0].isoformat(), "to_date": closing[0].isoformat(),
        "return_pct": _pct(index_return), "profit": _money(index_profit),
        "includes_dividends": adjusted,
        "basis": (f"The starting equity held in {symbol} from the {opening[0].isoformat()} close to the "
                  f"{closing[0].isoformat()} close, " + ("dividends included." if adjusted else "price only (no dividends).")),
    }
    result["versus_benchmark"] = {
        "profit": _money(profit - index_profit),
        "return_pct_points": round(_pct(profit / start_equity) - _pct(index_return), 4),
        "ahead": profit > index_profit,
    }
    return result
