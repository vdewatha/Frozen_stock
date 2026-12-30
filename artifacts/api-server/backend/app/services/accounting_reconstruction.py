"""The paper account rebuilt from the broker's own activity records, set against what the app holds.

Every figure the app reports about money rests on its ledger.  This rebuilds the account a second
way, from nothing but the stored broker activities (fills, dividends, interest, fees, deposits and
withdrawals) and the broker's own equity snapshots, with its own arithmetic: cash by day, shares by
day, first-in-first-out realized profit, and the identity

    change in equity - money paid in = realized + unrealized + dividends + interest - fees

and then sets the result beside the app's cash, positions, fills and headline profit.  Where the two
disagree it names the first day they did, the amount and what the amount does to the reported return.

Contract: read-only.  It changes no broker record, ledger row, snapshot, order or setting, and it
corrects nothing: a difference is listed, dated and left for a person to resolve.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (AuditLog, MarketPrice, StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot,
                        StockPaperFill, StockPaperLedgerEvent, StockPaperPosition)

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
ZERO, CENT = Decimal("0"), Decimal("0.01")
SHARE = Decimal("0.000001")
FUNDING, JOURNAL = {"CSD", "CSW"}, {"JNLC"}
DIVIDENDS, INTEREST, FEES = {"DIV", "DIVNRA"}, {"INT"}, {"FEE", "CFEE"}
DAILY_ROWS = 120
CACHE_SECONDS = 900
SCOPE = ("Read-only. The account is rebuilt from the broker's stored activity records and equity snapshots with separate "
         "arithmetic, then set beside the app's own figures. Nothing is corrected here: a difference is dated, sized "
         "and left open.")
CONFIDENCE = {
    "exact": "Exact: added up from broker records to the cent.",
    "approximate": "Approximate: uses a stored daily closing price, which is not the moment the broker valued the account.",
    "modelled": "Modelled: calculated by the app, never confirmed by the broker.",
    "by_subtraction": "By subtraction: what is left after the exact figures are taken from the broker's own equity change.",
}


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _money(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else str(Decimal(value).quantize(CENT))


def _events(rows) -> tuple[list[dict], list[dict]]:
    """Broker activities as dated cash and share movements; the ones that cannot be read are returned apart."""
    from app.services import alpaca_activity_v2 as activity

    events, unread = [], []
    for activity_id, kind, occurred_at, normalized, raw in rows:
        try:
            event = normalized or activity.normalize(raw)
            cash = Decimal(str(event["gross_cash_delta"]))
            shares = Decimal(str(event.get("quantity_delta") or "0"))
            fee = Decimal(str(event["reported_fill_commission"])) if event.get("reported_fill_commission") is not None else ZERO
            if event.get("execution_at"):
                at = _aware(datetime.fromisoformat(str(event["execution_at"]).replace("Z", "+00:00")))
                day = at.astimezone(NY).date()
            else:
                day = date.fromisoformat(str(event["effective_date"])[:10])
                at = datetime(day.year, day.month, day.day, tzinfo=NY).astimezone(UTC)
        except (ValueError, KeyError, TypeError, ArithmeticError) as error:
            unread.append({"id": activity_id, "type": kind, "when": occurred_at.isoformat() if occurred_at else None,
                           "why": str(error) or error.__class__.__name__})
            continue
        symbol = event.get("symbol") or (raw or {}).get("symbol")
        events.append({"id": activity_id, "type": event.get("type") or kind, "at": at, "day": day, "cash": cash - fee, "fee": fee,
                       "shares": shares, "symbol": str(symbol).upper() if symbol else None,
                       "price": (-cash / shares) if shares else None})
    events.sort(key=lambda e: (e["at"], e["id"]))
    return events, unread


def _fifo(events: list[dict]) -> tuple[Decimal, dict[str, deque]]:
    """Realized profit first-in-first-out, and the lots still held."""
    lots: dict[str, deque] = defaultdict(deque)
    realized = ZERO
    for event in events:
        if not event["shares"] or not event["symbol"]:
            continue
        if event["shares"] > 0:
            lots[event["symbol"]].append([event["shares"], event["price"]])
            continue
        left = -event["shares"]
        while left > 0 and lots[event["symbol"]]:
            lot = lots[event["symbol"]][0]
            used = min(left, lot[0])
            realized += used * (event["price"] - lot[1])
            lot[0] -= used
            left -= used
            if lot[0] <= 0:
                lots[event["symbol"]].popleft()
    return realized, lots


def build(db: Session, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = _aware(now or datetime.now(UTC))
    base = {"scope": SCOPE, "confidence_meanings": CONFIDENCE, "read_only": True, "generated_at": now.isoformat()}
    account = db.execute(select(StockPaperAccount).where(StockPaperAccount.archived_at.is_(None))
                         .order_by(StockPaperAccount.id.desc()).limit(1)).scalar_one_or_none()
    if account is None:
        return {**base, "status": "no account", "figures": [], "discrepancies": [], "daily": []}
    events, unread = _events(db.execute(
        select(StockPaperBrokerActivity.broker_activity_id, StockPaperBrokerActivity.activity_type, StockPaperBrokerActivity.occurred_at,
               StockPaperBrokerActivity.normalized_payload, StockPaperBrokerActivity.raw_payload)
        .where(StockPaperBrokerActivity.account_id == account.id)).all())
    day_of = func.date(StockPaperEquitySnapshot.observed_at)
    latest = (select(func.max(StockPaperEquitySnapshot.id)).where(StockPaperEquitySnapshot.account_id == account.id)
              .group_by(day_of).scalar_subquery())
    snapshots = db.execute(select(StockPaperEquitySnapshot.observed_at, StockPaperEquitySnapshot.cash, StockPaperEquitySnapshot.equity)
                           .where(StockPaperEquitySnapshot.id.in_(latest)).order_by(StockPaperEquitySnapshot.observed_at)).all()
    first = db.execute(select(StockPaperEquitySnapshot.observed_at, StockPaperEquitySnapshot.cash, StockPaperEquitySnapshot.equity)
                       .where(StockPaperEquitySnapshot.account_id == account.id)
                       .order_by(StockPaperEquitySnapshot.observed_at, StockPaperEquitySnapshot.id).limit(1)).first()
    if first is None or not snapshots:
        return {**base, "status": "no snapshots", "figures": [], "discrepancies": [], "daily": []}
    start_at, start_cash, start_equity = _aware(first[0]), Decimal(first[1]), Decimal(first[2])
    symbols = sorted({e["symbol"] for e in events if e["symbol"]})
    closes: dict[str, dict[date, Decimal]] = defaultdict(dict)
    if symbols:
        for symbol, day, close in db.execute(
                select(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.close)
                .where(MarketPrice.symbol.in_(symbols), MarketPrice.price_date >= start_at.astimezone(NY).date())
                .order_by(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.imported_at, MarketPrice.id)).all():
            if close is not None:
                closes[symbol][day] = Decimal(close)

    # Cash and shares at each day's last snapshot, from the activities up to that moment.
    opening_cash = start_cash - sum((e["cash"] for e in events if e["at"] <= start_at), ZERO)
    daily, cursor, cash, shares = [], 0, opening_cash, defaultdict(lambda: ZERO)
    for observed_at, broker_cash, broker_equity in snapshots:
        observed_at = _aware(observed_at)
        day = observed_at.astimezone(NY).date()
        while cursor < len(events) and events[cursor]["at"] <= observed_at:
            cash += events[cursor]["cash"]
            if events[cursor]["symbol"]:
                shares[events[cursor]["symbol"]] += events[cursor]["shares"]
            cursor += 1
        value, priced = ZERO, True
        for symbol, quantity in shares.items():
            if not quantity:
                continue
            marks = [d for d in closes.get(symbol, {}) if d <= day]
            if not marks:
                priced = False
                continue
            value += quantity * closes[symbol][max(marks)]
        daily.append({"day": day, "broker_cash": Decimal(broker_cash), "rebuilt_cash": cash,
                      "cash_difference": Decimal(broker_cash) - cash, "broker_equity": Decimal(broker_equity),
                      "rebuilt_equity": cash + value if priced else None})

    discrepancies: list[dict] = []

    def add(kind: str, what: str, first_day: Optional[date], amount: Optional[Decimal], effect: str, status: str = "unresolved",
            confidence: str = "exact") -> None:
        share = (amount / start_equity * 100).quantize(Decimal("0.0001")) if amount is not None and start_equity else None
        discrepancies.append({"kind": kind, "what": what, "first_date": first_day.isoformat() if first_day else None,
                              "amount": _money(amount), "share_of_starting_equity_pct": float(share) if share is not None else None,
                              "effect": effect, "status": status, "confidence": confidence})

    # 1. Cash the broker reports that no stored activity explains: a step that is still there the next day.
    previous, steps = ZERO, []
    for index, row in enumerate(daily):
        step = row["cash_difference"] - previous
        lasting = index + 1 == len(daily) or abs(daily[index + 1]["cash_difference"] - row["cash_difference"]) < CENT
        if abs(step) >= CENT and lasting:
            steps.append((row["day"], step))
            previous = row["cash_difference"]
    off = [row for row in daily if abs(row["cash_difference"]) >= CENT]
    if steps and abs(daily[-1]["cash_difference"]) < CENT:
        # The difference went away with no new record.  A missing activity stays missing, so this is not one.
        largest = max((row["cash_difference"] for row in off), key=abs)
        matched = next(row["day"] for row in daily if row["day"] > off[-1]["day"])
        add("cash", f"Broker cash and the rebuilt cash differed by up to {_money(largest)} between {off[0]['day'].isoformat()} and "
                    f"{off[-1]['day'].isoformat()}, and have matched to the cent since {matched.isoformat()}.", off[0]["day"], largest,
            "No report is off by it now. A missing activity would not have closed by itself; this is what cents rounded on "
            "fractional-share fills look like, and fees the broker lists for a day but takes out of cash the next morning.", status="explained")
    else:
        for day, step in steps:
            add("cash", f"Broker cash moved by {_money(step)} with no stored broker activity to explain it.", day, step,
                "Realized profit, dividends or fees in every report are off by this amount until the activity is found.")
    # 2. Activities that could not be read.
    for item in unread[:20]:
        add("activity", f"Broker activity {item['id']} ({item['type']}) could not be read: {item['why']}.",
            date.fromisoformat(item["when"][:10]) if item["when"] else None, None,
            "It is left out of every rebuilt figure, so cash or shares may be off by its amount.")
    # 3. Journals nobody classified as funding or not.
    journals = [e for e in events if e["type"] in JOURNAL and e["at"] > start_at]
    if journals:
        add("funding", f"{len(journals)} cash journal(s) not classified as money paid in or out.", min(e["day"] for e in journals),
            sum((e["cash"] for e in journals), ZERO), "Counted as profit here; if they are funding, profit is overstated by this amount.")
    # 4. Shares: rebuilt from activities against the app's position table.
    held = {symbol: quantity for symbol, quantity in shares.items() if abs(quantity) >= SHARE}
    stored = {symbol: Decimal(quantity) for symbol, quantity in db.execute(
        select(StockPaperPosition.symbol, StockPaperPosition.quantity).where(StockPaperPosition.account_id == account.id)).all()
        if Decimal(quantity) >= SHARE}
    for symbol in sorted(set(held) | set(stored)):
        gap = stored.get(symbol, ZERO) - held.get(symbol, ZERO)
        if abs(gap) >= SHARE:
            trades = [e["day"] for e in events if e["symbol"] == symbol]
            add("position", f"{symbol}: the app holds {stored.get(symbol, ZERO).normalize()} shares, the broker's activities add up to "
                            f"{held.get(symbol, ZERO).normalize()}.", max(trades) if trades else None, None,
                "Unrealized profit, exposure and risk checks for this stock use the wrong share count.")
    # 5. Fills: the app's fill table against the broker's FILL activities.
    broker_fills = {e["id"] for e in events if e["shares"]}
    app_fills = {row[0]: _aware(row[1]) for row in db.execute(
        select(StockPaperFill.broker_activity_id, StockPaperFill.filled_at).where(StockPaperFill.account_id == account.id)).all()}
    missing_in_app = sorted(broker_fills - set(app_fills))
    missing_at_broker = sorted(set(app_fills) - broker_fills)
    if missing_in_app:
        days = [e["day"] for e in events if e["id"] in set(missing_in_app)]
        add("fill", f"{len(missing_in_app)} broker fill(s) have no row in the app's fill table.", min(days), None,
            "Per-strategy results and trade reviews leave these trades out.")
    if missing_at_broker:
        add("fill", f"{len(missing_at_broker)} fill(s) in the app have no stored broker activity.",
            min(app_fills[i] for i in missing_at_broker).astimezone(NY).date(), None,
            "These trades count in strategy results but cannot be checked against the broker.")
    # 6. The app's current cash against the rebuilt cash.
    rebuilt_now = opening_cash + sum((e["cash"] for e in events), ZERO)
    if abs(Decimal(account.cash) - rebuilt_now) >= CENT:
        add("cash", f"The app's cash is {_money(Decimal(account.cash))}; the broker's activities add up to {_money(rebuilt_now)}.",
            daily[-1]["day"], Decimal(account.cash) - rebuilt_now, "Buying power and the cash checks before each order use the app's figure.")
    # 7. Dividends the app modelled that the broker never paid.
    since = start_at.astimezone(NY).date()
    after = [e for e in events if e["at"] > start_at]
    paid: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for event in after:
        if event["type"] in DIVIDENDS and event["symbol"]:
            paid[event["symbol"]] += event["cash"]
    modelled: dict[str, Decimal] = defaultdict(lambda: ZERO)
    first_ex: dict[str, date] = {}
    try:
        from app.services.target_weight_book import DISTRIBUTION_ACTION, EVENT
        entries = db.execute(select(AuditLog.payload).where(AuditLog.event_type == EVENT, AuditLog.action == DISTRIBUTION_ACTION)).all()
    except Exception:  # the modelled dividends are an extra, never a reason to fail the rebuild
        entries = []
    for (payload,) in entries:
        try:
            symbol, ex_date = str(payload["symbol"]).upper(), date.fromisoformat(str(payload["ex_date"])[:10])
            amount = Decimal(str(payload["amount"]))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        if ex_date > since and amount > 0:
            modelled[symbol] += amount
            first_ex[symbol] = min(first_ex.get(symbol, ex_date), ex_date)
    unpaid_total = ZERO
    for symbol in sorted(modelled):
        unpaid = max(modelled[symbol] - max(paid[symbol], ZERO), ZERO).quantize(CENT)
        if unpaid > 0:
            unpaid_total += unpaid
            add("dividend", f"{symbol}: {_money(modelled[symbol])} of dividends were due on the shares held; the paper broker paid "
                            f"{_money(paid[symbol])}.", first_ex[symbol], unpaid,
                "Not a bookkeeping error: the paper broker does not pay these. Account profit is understated by this amount against "
                "a real account; the comparison with the index already adds it back.", status="explained", confidence="modelled")

    # The identity, over the period the broker's snapshots cover.
    funding = sum((e["cash"] for e in after if e["type"] in FUNDING), ZERO)
    dividends = sum((e["cash"] for e in after if e["type"] in DIVIDENDS), ZERO)
    interest = sum((e["cash"] for e in after if e["type"] in INTEREST), ZERO)
    fees = sum((e["fee"] for e in after), ZERO) - sum((e["cash"] for e in after if e["type"] in FEES), ZERO)
    realized, lots = _fifo(events)
    realized_before, _ = _fifo([e for e in events if e["at"] <= start_at])
    realized -= realized_before
    last = daily[-1]
    total = last["broker_equity"] - start_equity - funding
    cost_left = sum((quantity * price for queue in lots.values() for quantity, price in queue), ZERO)
    marked = (last["rebuilt_equity"] - last["rebuilt_cash"] - cost_left) if last["rebuilt_equity"] is not None else None
    start_unrealized_unknown = any(e["at"] <= start_at and e["shares"] for e in events)
    unrealized = total - realized - dividends - interest + fees
    figures = [
        {"name": "Starting equity", "value": _money(start_equity), "as_of": start_at.isoformat(), "confidence": "exact",
         "source": "the broker's first equity snapshot"},
        {"name": "Equity now", "value": _money(last["broker_equity"]), "as_of": last["day"].isoformat(), "confidence": "exact",
         "source": "the broker's latest equity snapshot"},
        {"name": "Money paid in or out", "value": _money(funding), "confidence": "exact", "source": "deposit and withdrawal activities"},
        {"name": "Total profit", "value": _money(total), "confidence": "exact", "source": "equity now less starting equity less money paid in"},
        {"name": "Realized profit", "value": _money(realized), "confidence": "exact", "source": "fills, first in first out"},
        {"name": "Dividends received", "value": _money(dividends), "confidence": "exact", "source": "dividend activities"},
        {"name": "Interest", "value": _money(interest), "confidence": "exact", "source": "interest activities"},
        {"name": "Fees", "value": _money(fees), "confidence": "exact", "source": "fill commissions and fee activities"},
        {"name": "Unrealized profit", "value": _money(unrealized), "confidence": "by_subtraction",
         "source": "total profit less realized, dividends and interest, plus fees"},
        {"name": "Unrealized profit at stored closes", "value": _money(marked), "confidence": "approximate",
         "source": "shares held at the latest stored daily close, less their cost"},
        {"name": "Cash now", "value": _money(rebuilt_now), "confidence": "exact", "source": "starting cash plus every activity since"},
        {"name": "Dividends due but not paid by the paper broker", "value": _money(unpaid_total), "confidence": "modelled",
         "source": "the app's modelled distributions on the shares held at each ex-date"},
    ]
    mark_gap = (marked - unrealized) if marked is not None and not start_unrealized_unknown else None
    headline = None
    try:
        from app.services.headline_return import headline_return
        shown = headline_return(db, account, now=now)
        if shown.get("status") == "ok":
            headline = Decimal(str(shown["profit"]).replace("$", "").replace(",", "").replace("−", "-"))
    except Exception:  # the comparison is an extra
        headline = None
    if headline is not None and abs(headline - (Decimal(account.equity) - start_equity - funding)) >= CENT:
        add("report", f"The Overview's profit is {_money(headline)}; equity less starting equity less money paid in is "
                      f"{_money(Decimal(account.equity) - start_equity - funding)}.", None,
            headline - (Decimal(account.equity) - start_equity - funding), "The leading profit figure is off by this amount.")
    open_items = [d for d in discrepancies if d["status"] == "unresolved"]
    return {**base, "status": "ok",
            "account": {"broker": account.broker, "reconciled_by_the_app": account.status == "reconciled" and not account.reconciliation_required,
                        "app_reports_unexplained_residual": bool(account.unexplained_residual)},
            "period": {"from": start_at.isoformat(), "to": last["day"].isoformat(), "snapshot_days": len(daily),
                       "activities": len(events), "activities_unread": len(unread)},
            "summary": {"unresolved": len(open_items), "explained": len(discrepancies) - len(open_items),
                        "first_unresolved_date": min((d["first_date"] for d in open_items if d["first_date"]), default=None),
                        "opening_cash_implied": _money(opening_cash),
                        "unrealized_check_difference": _money(mark_gap),
                        "headline_profit": _money(headline),
                        "profit_with_unpaid_dividends": _money(total + unpaid_total)},
            "figures": figures, "discrepancies": discrepancies,
            "daily": [{"day": row["day"].isoformat(), "broker_cash": _money(row["broker_cash"]), "rebuilt_cash": _money(row["rebuilt_cash"]),
                       "cash_difference": _money(row["cash_difference"]), "broker_equity": _money(row["broker_equity"]),
                       "rebuilt_equity": _money(row["rebuilt_equity"]),
                       "equity_difference": _money(row["broker_equity"] - row["rebuilt_equity"]) if row["rebuilt_equity"] is not None else None}
                      for row in daily[-DAILY_ROWS:]][::-1]}


def reconciliation_check(db: Session) -> dict[str, Any] | None:
    """The last broker cash check line by line, as it was made: what decides whether the account may trade."""
    from app.services.paper_fee_debit import REPORT_KEY

    account = db.execute(select(StockPaperAccount).where(StockPaperAccount.archived_at.is_(None))
                         .order_by(StockPaperAccount.id.desc()).limit(1)).scalar_one_or_none()
    if account is None:
        return None
    event = db.execute(select(StockPaperLedgerEvent).where(StockPaperLedgerEvent.account_id == account.id,
                                                           StockPaperLedgerEvent.event_type == "activity_reconciliation")
                       .order_by(StockPaperLedgerEvent.id.desc()).limit(1)).scalar_one_or_none()
    if event is None:
        return None
    report = event.payload or {}
    raw = Decimal(str(report.get("unrounded_cash_residual", report.get("cash_residual"))))
    diagnostic = report.get("cash_precision_diagnostic") or {}
    measured = diagnostic.get("rounding_adjustment_since_baseline")
    rounding = Decimal(str(measured)) if measured is not None else ZERO
    waiting = report.get(REPORT_KEY) or {}
    fees = Decimal(str(waiting.get("total") or "0"))
    left = raw - rounding - fees
    recent = [{"date": raw_row.get("date"), "amount": raw_row.get("net_amount"), "description": raw_row.get("description"),
               "awaiting_debit": activity_id in {fee["activity_id"] for fee in waiting.get("fees") or []}}
              for activity_id, raw_row in db.execute(
                  select(StockPaperBrokerActivity.broker_activity_id, StockPaperBrokerActivity.raw_payload)
                  .where(StockPaperBrokerActivity.account_id == account.id, StockPaperBrokerActivity.activity_type.in_(sorted(FEES)))
                  .order_by(StockPaperBrokerActivity.id.desc()).limit(10)).all()]
    plain = lambda value: format(value.normalize(), "f") if value else "0"  # noqa: E731
    return {"checked_at": _aware(event.created_at).isoformat(), "matched": report.get("status") == "matched",
            "shares_match": report.get("inventory_equation_matches"), "account_status": account.status,
            "halt_reason": account.halt_reason, "broker_cash": plain(Decimal(account.cash)),
            "replayed_cash": plain(Decimal(account.cash) - raw), "difference": plain(raw),
            "rounding": plain(rounding), "rounding_measured": measured is not None,
            "rounding_note": None if measured is not None else diagnostic.get("reason"),
            "fees_awaiting_debit": plain(fees), "unexplained": plain(left), "recent_fees": recent}


_CACHE: dict[str, tuple[float, dict]] = {}


def reconstruction_view(db: Session) -> dict[str, Any]:
    """``GET /stock-paper/accounting-reconstruction``: the rebuild (cached for fifteen minutes) and the current cash check (never cached)."""
    result = _rebuilt(db)
    try:
        return {**result, "check": reconciliation_check(db)}
    except Exception as error:  # a report: never break the page that shows it
        return {**result, "check": None, "check_error": error.__class__.__name__}


def _rebuilt(db: Session) -> dict[str, Any]:
    held = _CACHE.get("view")
    if held and time.monotonic() - held[0] < CACHE_SECONDS:
        return held[1]
    try:
        result = build(db)
    except Exception as error:  # a report: never break the page that shows it
        return {"status": "unavailable", "scope": SCOPE, "confidence_meanings": CONFIDENCE, "read_only": True, "figures": [],
                "discrepancies": [], "daily": [], "reason": f"The rebuild could not be calculated ({error.__class__.__name__})"}
    _CACHE["view"] = (time.monotonic(), result)
    return result
