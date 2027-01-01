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
* The account's equity is priced to the minute and the last daily close can be
  a day (after a weekend, a Friday) behind it.  When the account holds the
  index fund, the broker's price for it from the same reading carries the
  index side to the same moment; otherwise it stops at the close it names.

* Alpaca's paper account does not pay most dividends.  A fund that pays one
  (SGOV pays monthly) drops in price by the payment and the cash never
  arrives, so the account is short of what a real one would hold.  The
  passive book already records each such payment as a modelled entry; the
  ones the broker has not paid are added to the comparison with the index,
  and shown separately, never folded into the broker-equity profit.

Read-only.  A handful of small queries; nothing here loads a whole table.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import AuditLog, MarketPrice, StockPaperBrokerActivity, StockPaperEquitySnapshot, StockPaperPosition
from app.services.exchange_sessions import session_bounds
from app.services.market_data import covering_source

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
ZERO = Decimal("0")
CENT = Decimal("0.01")
FUNDING_TYPES = ("CSD", "CSW")
UNCLASSIFIED_CASH_TYPES = ("JNLC",)
MIN_DAYS = 1
# The broker's price for the fund and the account's equity must come from one reading.
SAME_READING = timedelta(minutes=5)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _unavailable(reason: str, symbol: str) -> dict:
    return {"status": "unavailable", "reason": reason, "benchmark_symbol": symbol, "paper_only": True}


def _money(value: Decimal) -> str:
    return str(value.quantize(CENT))


def _pct(value: Decimal) -> float:
    return round(float(value * 100), 4)


def _close(db: Session, symbol: str, day: date, source: Optional[str], *, first_on_or_after: bool = False):
    """``(price_date, close, adjusted_close)`` nearest ``day``: the last on or before it, or the first on or after."""
    query = select(MarketPrice.price_date, MarketPrice.close, MarketPrice.adjusted_close).where(
        MarketPrice.symbol == symbol, MarketPrice.source == source, MarketPrice.close.isnot(None), MarketPrice.close > 0)
    if first_on_or_after:
        query = query.where(MarketPrice.price_date >= day).order_by(MarketPrice.price_date, MarketPrice.id.desc())
    else:
        query = query.where(MarketPrice.price_date <= day).order_by(MarketPrice.price_date.desc(), MarketPrice.id.desc())
    return db.execute(query.limit(1)).first()


def _broker_price(db: Session, account, symbol: str, close_day: date) -> Optional[tuple[datetime, Decimal]]:
    """The broker's price for ``symbol`` read with the account's equity, when it is newer than ``close_day``'s close."""
    row = db.execute(select(StockPaperPosition.observed_at, StockPaperPosition.current_price).where(
        StockPaperPosition.account_id == account.id, StockPaperPosition.symbol == symbol,
        StockPaperPosition.quantity > 0, StockPaperPosition.current_price > 0).limit(1)).first()
    bounds = session_bounds(close_day)
    if row is None or bounds is None or account.last_reconciled_at is None:
        return None
    observed = _utc(row[0])
    if abs(observed - _utc(account.last_reconciled_at)) > SAME_READING or observed <= _utc(bounds[1]):
        return None
    return observed, Decimal(row[1])


def _invested(db: Session, account, equity: Decimal) -> Optional[dict]:
    """Share of the account in stocks and stock funds, and in the treasury-bill fund, at the broker's prices."""
    if equity <= 0:
        return None
    bills_symbol = str(settings.passive_arm_tbill_symbol or "").upper()
    stocks = bills = ZERO
    for symbol, quantity, price in db.execute(select(
            StockPaperPosition.symbol, StockPaperPosition.quantity, StockPaperPosition.current_price).where(
            StockPaperPosition.account_id == account.id, StockPaperPosition.quantity > 0)).all():
        if price is None:
            return None
        if symbol.upper() == bills_symbol:
            bills += Decimal(quantity) * Decimal(price)
        else:
            stocks += Decimal(quantity) * Decimal(price)
    return {"stocks_pct": round(float(stocks / equity * 100), 1), "bills_pct": round(float(bills / equity * 100), 1)}


def _external_cash(db: Session, account_id: int, after: date, through: date = date.max) -> tuple[Decimal, Optional[str]]:
    """Money paid in (positive) or out since ``after``, up to ``through``; a reason when it cannot be classified."""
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
        if not after < effective <= through or not amount:
            continue
        if kind in UNCLASSIFIED_CASH_TYPES:
            return ZERO, "a cash journal since the start has not been classified as funding or not"
        total += amount
    return total, None


def _unpaid_distributions(db: Session, account_id: int, after: date, through: date = date.max) -> dict:
    """Modelled dividends since ``after``, up to ``through``, that the paper broker has not paid in cash, per symbol.

    A symbol's modelled entries are netted against the broker's own dividend
    credits for it over the same period, so a payment that does arrive is
    never counted twice.
    """
    from app.services.target_weight_book import DISTRIBUTION_ACTION, EVENT

    modelled: dict[str, Decimal] = {}
    entries = 0
    for (payload,) in db.execute(select(AuditLog.payload).where(
            AuditLog.event_type == EVENT, AuditLog.action == DISTRIBUTION_ACTION)).all():
        try:
            symbol = str(payload["symbol"]).upper()
            ex_date = date.fromisoformat(str(payload["ex_date"])[:10])
            amount = Decimal(str(payload["amount"]))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        if not after < ex_date <= through or amount <= 0:
            continue
        modelled[symbol] = modelled.get(symbol, ZERO) + amount
        entries += 1
    if not modelled:
        return {"amount": ZERO, "entries": 0, "symbols": []}
    paid: dict[str, Decimal] = {}
    for raw, normalized in db.execute(select(
            StockPaperBrokerActivity.raw_payload, StockPaperBrokerActivity.normalized_payload).where(
            StockPaperBrokerActivity.account_id == account_id,
            StockPaperBrokerActivity.activity_type.like("DIV%"))).all():
        try:
            symbol = str((raw or {}).get("symbol") or "").upper()
            effective = date.fromisoformat(str((normalized or {}).get("effective_date") or (raw or {}).get("date"))[:10])
            cash = Decimal(str((normalized or {}).get("gross_cash_delta") or (raw or {}).get("net_amount")))
        except (TypeError, ValueError, ArithmeticError):
            continue
        if symbol in modelled and effective > after:
            paid[symbol] = paid.get(symbol, ZERO) + cash
    # To the cent: the model carries fractions of a cent the broker rounds away.
    unpaid = {symbol: max(amount - max(paid.get(symbol, ZERO), ZERO), ZERO).quantize(CENT)
              for symbol, amount in modelled.items()}
    return {"amount": sum(unpaid.values(), ZERO), "entries": entries,
            "symbols": sorted(symbol for symbol, amount in unpaid.items() if amount > 0)}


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
    invested = _invested(db, account, equity)
    if invested is not None:
        result["invested"] = invested | {
            "note": (f"Now {invested['stocks_pct']:g}% of the account is in stocks and {invested['bills_pct']:g}% in "
                     f"treasury bills, so it falls and rises far less than {symbol} does: being ahead after a fall, or "
                     "behind after a rise, says little about the strategies." if invested["stocks_pct"] < 50 else None)}
    # The index starts from the start day's own close, or the last one before it;
    # with neither, from the first one after.
    # Both ends come from one provider: two can be adjusted for different dividends.
    source = covering_source(db, symbol, start_day, today)
    opening = _close(db, symbol, start_day, source) or _close(db, symbol, start_day, source, first_on_or_after=True)
    closing = _close(db, symbol, today, source)
    if opening is None or closing is None or closing[0] <= opening[0]:
        result["benchmark"] = {"status": "unavailable", "reason": f"no {symbol} daily closes cover the period"}
        return result
    adjusted = bool(opening[2] and closing[2] and opening[2] > 0)
    begin, end = (Decimal(opening[2]), Decimal(closing[2])) if adjusted else (Decimal(opening[1]), Decimal(closing[1]))
    # From the last close to now by the broker's own price, so that both sides end at the same moment.
    live = _broker_price(db, account, symbol, closing[0])
    if live is not None:
        end *= live[1] / Decimal(closing[1])
    index_return = end / begin - 1
    index_profit = start_equity * index_return
    # Like for like: when the index side counts its dividends, the account
    # side counts the ones the paper broker modelled but never paid.
    unpaid = _unpaid_distributions(db, account.id, start_day) if adjusted else {"amount": ZERO, "entries": 0, "symbols": []}
    compared = profit + unpaid["amount"]
    if unpaid["amount"] > 0:
        result["unpaid_distributions"] = {
            "amount": _money(unpaid["amount"]), "entries": unpaid["entries"], "symbols": unpaid["symbols"],
            "profit_with_distributions": _money(compared),
            "note": ("Dividends the paper broker did not pay in cash, modelled from the shares held on each "
                     "ex-dividend date. Counted in the difference with the index, not in the account profit."),
        }
    result["benchmark"] = {
        "status": "ok", "from_date": opening[0].isoformat(), "to_date": closing[0].isoformat(),
        "priced_at": live[0].isoformat() if live else None,
        "return_pct": _pct(index_return), "profit": _money(index_profit),
        "includes_dividends": adjusted,
        "basis": (f"The starting equity held in {symbol} from the {opening[0].isoformat()} close to the "
                  f"{closing[0].isoformat()} close"
                  + (", then to the broker's price at the time of the account's equity, " if live else ", ") + ("dividends included." if adjusted else "price only (no dividends).")),
    }
    result["versus_benchmark"] = {
        "profit": _money(compared - index_profit),
        "return_pct_points": round(_pct(compared / start_equity) - _pct(index_return), 4),
        "ahead": compared > index_profit,
    }
    return result


def account_change(db: Session, start: datetime, end: datetime, account=None) -> Optional[dict]:
    """The account's gain from its last equity reading at ``start`` to the last one at ``end``; None when not known."""
    from app.services.stock_paper_ledger import active_paper_account

    account = account or active_paper_account(db)
    if account is None:
        return None

    def reading(moment: datetime, *, newest: bool = True):
        query = select(StockPaperEquitySnapshot.observed_at, StockPaperEquitySnapshot.equity).where(
            StockPaperEquitySnapshot.account_id == account.id, StockPaperEquitySnapshot.equity > 0)
        query = (query.where(StockPaperEquitySnapshot.observed_at <= moment)
                 .order_by(StockPaperEquitySnapshot.observed_at.desc()) if newest
                 else query.where(StockPaperEquitySnapshot.observed_at > moment)
                 .order_by(StockPaperEquitySnapshot.observed_at))
        return db.execute(query.limit(1)).first()

    first, last = reading(start) or reading(start, newest=False), reading(end)
    if first is None or last is None or last[0] <= first[0]:
        return None
    since = _utc(first[0]).astimezone(ET).date()
    until = _utc(last[0]).astimezone(ET).date()
    funding, problem = _external_cash(db, account.id, since, until)
    if problem:
        return None
    return {"change": float((Decimal(last[1]) - Decimal(first[1]) - funding).quantize(CENT)),
            "equity": float(Decimal(last[1]).quantize(CENT)), "from": _utc(first[0]).isoformat(),
            "to": _utc(last[0]).isoformat(),
            "unpaid_dividends": float(_unpaid_distributions(db, account.id, since, until)["amount"])}
