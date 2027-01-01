"""Buyouts, renames, delistings and spin-offs: a person says what became of a holding.

The broker takes the shares away, or shows a stock nobody bought. Shares then no
longer match the recorded trades and the account halts, rightly, but nothing in
the app could ever end that halt. Alpaca does not document what its paper
accounts do with such events, so every outcome is covered:

* ``paid``      the shares are gone, for cash or for nothing;
* ``became``    the shares are gone and another stock stands in their place;
* ``received``  a new stock was added beside the old one.

Nothing is settled by itself. The whole difference must be explained, and the
person names the numbers they saw. The record is one ledger event that
``stock_splits`` adds to the account's starting point and to the lots; the
recorded trades are never altered.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN

from sqlalchemy.orm import Session

from app.models import MarketPrice
from app.models.stock_paper import StockPaperBrokerActivity, StockPaperOrder, StockPaperPosition
from app.services.alpaca_activity_v2 import REORGANISATION_TYPES
from app.services.stock_splits import (
    ET, ONE, SETTLED, SHARE, ZERO, _held_by_trial, _text, _utc, accepted_changes, holding_fills, midnight, open_differences,
)

CENT = Decimal("0.01")
OUTCOMES = ("paid", "became", "received")
# Cash without any record at the broker is accepted as the price of the shares only near what they were worth.
LOWEST_PRICE, HIGHEST_PRICE = Decimal("0.5"), Decimal("2")


def _reported_cash(db: Session, account_id: int, symbol: str) -> tuple[Decimal, list[str]]:
    """What the broker's own records say it paid for ``symbol`` and no settlement has used yet."""
    used = {name for change in accepted_changes(db, account_id) for name in change.get("activity_ids") or ()}
    total, names = ZERO, []
    for row in db.query(StockPaperBrokerActivity).filter(
            StockPaperBrokerActivity.account_id == account_id,
            StockPaperBrokerActivity.activity_type.in_(REORGANISATION_TYPES)).order_by(StockPaperBrokerActivity.id):
        raw = row.raw_payload or {}
        if row.broker_activity_id not in used and str(raw.get("symbol") or "").upper() == symbol:
            total += Decimal(str(raw.get("net_amount") or "0"))
            names.append(row.broker_activity_id)
    return total, names


def settlement_review(db: Session, account) -> dict | None:
    """What a person has to settle: holdings that are gone, stocks that are new, and cash nothing explains."""
    report, differences = open_differences(db, account)
    gone = {symbol: expected for symbol, (expected, broker) in differences.items() if expected > 0 and broker == 0}
    more = {symbol: broker - expected for symbol, (expected, broker) in differences.items() if broker > expected}
    new = {symbol for symbol in more if differences[symbol][0] == 0}
    if not gone and not new:
        return None
    unexplained = ZERO if report.get("cash_matches_apart_from_shares") is True else Decimal(str(report.get("cash_residual") or "0"))
    return {"gone": [{"symbol": symbol, "shares": _text(shares),
                      "cash_reported": str(_reported_cash(db, account.id, symbol)[0].quantize(CENT))}
                     for symbol, shares in gone.items()],
            # A stock already held can take in the shares of a merger too.
            "appeared": [{"symbol": symbol, "shares": _text(shares)} for symbol, shares in more.items() if gone or symbol in new],
            "cash_unexplained": str(unexplained)}


def _worth(db: Session, symbol: str, fills: list, when: date) -> Decimal | None:
    """A share's last known close before ``when``, else what was last paid for it."""
    close = db.query(MarketPrice.close).filter(
        MarketPrice.symbol == symbol, MarketPrice.price_date < when, MarketPrice.price_date >= when - timedelta(days=30),
        MarketPrice.close > 0).order_by(MarketPrice.price_date.desc(), MarketPrice.id.desc()).first()
    buys = [fill for fill in fills if fill.side == "buy"]
    return close[0] if close else buys[-1].price if buys else None


def _by_owner(db: Session, fills: list) -> list[dict]:
    """The holding split by the strategy that owns it, each part under that strategy's latest buy."""
    owners = dict(db.query(StockPaperOrder.id, StockPaperOrder.strategy_id).filter(
        StockPaperOrder.id.in_({fill.order_id for fill in fills if fill.order_id is not None})).all())
    net: dict[int | None, Decimal] = {}
    latest: dict[int | None, int | None] = {}
    for fill in fills:
        owner = owners.get(fill.order_id)
        net[owner] = net.get(owner, ZERO) + (fill.quantity if fill.side == "buy" else -fill.quantity)
        if fill.side == "buy":
            latest[owner] = fill.order_id
    # A sale without an owner came out of somebody's part: then only the whole is known.
    if any(shares < 0 for shares in net.values()):
        return [{"order_id": next(fill.order_id for fill in reversed(fills) if fill.side == "buy"), "shares": str(sum(net.values()))}]
    return [{"order_id": latest[owner], "shares": str(shares)} for owner, shares in net.items() if shares > 0]


def _present_holding(fills: list) -> list:
    """The trades since the holding was last empty, oldest first."""
    net, episode = ZERO, []
    for fill in sorted(fills, key=lambda row: (_utc(row.filled_at), row.id)):
        episode.append(fill)
        net += fill.quantity if fill.side == "buy" else -fill.quantity
        if net <= 0:
            net, episode = ZERO, []
    return episode


def _settle(db: Session, account, *, outcome: str, symbol: str, into_symbol: str | None, into_shares: Decimal | None,
            cash_received: Decimal, effective_date: date, new_shares: Decimal | None, old_shares: Decimal | None) -> tuple[dict, str]:
    """The record of one settlement and its wording. Raises ``ValueError`` when the numbers do not explain everything."""
    report, differences = open_differences(db, account)
    expected, broker = differences.get(symbol, (None, None))
    out = {"kind": outcome, "symbol": symbol, "effective_at": midnight(effective_date).isoformat(), "ex_date": effective_date.isoformat()}
    if outcome == "received":
        position = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol=symbol).one_or_none()
        if position is None or position.quantity <= 0 or symbol in differences:
            raise ValueError(f"{symbol} is not held in the recorded number of shares")
        held = position.quantity
    else:
        if expected is None or expected <= 0 or broker != 0:
            raise ValueError(f"{symbol} is not a holding that is gone at the broker")
        held = expected
    fills = _present_holding(holding_fills(db, account.id, symbol))
    if any(_utc(fill.filled_at) >= midnight(effective_date) for fill in fills):
        raise ValueError(f"{symbol} was still traded on or after {effective_date.isoformat()}")
    if sum((fill.quantity if fill.side == "buy" else -fill.quantity for fill in fills), ZERO) != held and fills:
        raise ValueError(f"the recorded trades of {symbol} do not add up to {_text(held)} shares")
    words = f"{_text(held)} {symbol}"
    if outcome == "paid":
        if into_symbol:
            raise ValueError("shares that were paid out did not become another stock")
        out |= {"shares_before": str(held), "shares_after": "0", "paid_out_by_order": _by_owner(db, fills)}
        words += " were paid out"
    else:
        was, now = differences.get(into_symbol or "", (ZERO, ZERO))
        gained = now - was
        if not into_symbol or into_symbol == symbol or gained <= 0:
            raise ValueError("the broker shows no added shares of the stock you named")
        if into_shares is None or into_shares != gained:
            raise ValueError(f"the broker shows {_text(gained)} added shares of {into_symbol}, not {_text(into_shares or ZERO)}")
        step = new_shares / old_shares if new_shares is not None else ONE
        exact = held * step
        if abs(gained - exact) > Decimal("0.000001") and gained != exact.quantize(ONE, rounding=ROUND_DOWN):
            raise ValueError(f"{_text(held)} {symbol} would give {_text(exact.quantize(SHARE))} {into_symbol}, not {_text(gained)}; check the ratio")
        gone = outcome == "became"
        out |= {"shares_before": str(held), "shares_after": "0" if gone else str(held),
                "into_symbol": into_symbol, "into_shares": str(gained), "ratio": str(step)}
        words += f" became {_text(gained)} {into_symbol}" if gone else f" brought {_text(gained)} {into_symbol}"
    reported, activities = _reported_cash(db, account.id, symbol)
    unrecorded = ZERO
    if report.get("cash_matches_apart_from_shares") is not True:
        unrecorded = Decimal(str(report.get("cash_residual") or "0"))
        worth = _worth(db, symbol, fills, effective_date)
        lowest = LOWEST_PRICE if outcome == "paid" else ZERO
        if unrecorded <= 0 or worth is None or not lowest * worth * held <= unrecorded <= HIGHEST_PRICE * worth * held:
            raise ValueError(f"cash differs by ${unrecorded.quantize(CENT)}, which is not a likely payment for these shares")
    if (reported + unrecorded).quantize(CENT) != cash_received.quantize(CENT):
        raise ValueError(f"the account received ${(reported + unrecorded).quantize(CENT)} for {symbol}, not ${cash_received.quantize(CENT)}")
    out |= {"cash_received": str(reported + unrecorded), "cash_unrecorded": str(unrecorded), "activity_ids": activities}
    return out, words + f", with ${cash_received.quantize(CENT)} in cash, on {effective_date.isoformat()}"


def settle_holding(db: Session, *, outcome: str, symbol: str, cash_received: Decimal, effective_date: date, actor: str, reason: str,
                   into_symbol: str | None = None, into_shares: Decimal | None = None,
                   new_shares: Decimal | None = None, old_shares: Decimal | None = None, gateway=None) -> dict:
    """Record what a person says became of a holding, then check the account again.

    The broker is read first, and the numbers the person names must be the ones
    it shows now. Every share and every cent of the difference must be explained.
    """
    from app.services.audit import write_audit_log
    from app.services.stock_paper_ledger import StockPaperError, _event, active_paper_account, reconcile_stock_paper_account
    from app.services.stock_recovery import _event as recovery_event, recovery_status

    symbol, actor, reason = symbol.strip().upper(), actor.strip(), reason.strip()
    into_symbol = (into_symbol or "").strip().upper() or None
    if outcome not in OUTCOMES:
        raise StockPaperError("Say whether the holding was paid out, became another stock or brought one")
    if not actor or len(reason) < 3:
        raise StockPaperError("Settling a holding needs an actor and a reason")
    if (new_shares is None) != (old_shares is None) or any(value is not None and value <= 0 for value in (new_shares, old_shares)):
        raise StockPaperError("Enter both numbers of the ratio, above zero, or neither")
    if effective_date > datetime.now(ET).date():
        raise StockPaperError("The day it took effect cannot be in the future")
    reconcile_stock_paper_account(db, gateway)
    account = active_paper_account(db, for_update=True)
    try:
        if settlement_review(db, account) is None:
            raise ValueError("no holding is gone and no stock is new at the broker")
        record, words = _settle(db, account, outcome=outcome, symbol=symbol, into_symbol=into_symbol, into_shares=into_shares,
                                cash_received=cash_received, effective_date=effective_date, new_shares=new_shares, old_shares=old_shares)
        if db.query(StockPaperOrder.id).filter(
                StockPaperOrder.account_id == account.id, StockPaperOrder.symbol == symbol, StockPaperOrder.side == "buy",
                StockPaperOrder.status.in_(("unknown", "submitting", "partially_filled"))).first():
            raise ValueError(f"a buy of {symbol} is still unfinished")
        if _held_by_trial(db, account.id, symbol):
            raise ValueError(f"an approved trial holds {symbol}, and its records cannot be restated")
    except ValueError as exc:
        db.rollback()
        raise StockPaperError(f"{symbol} cannot be settled like this: {exc}") from exc
    record |= {"actor": actor, "reason": reason, "accepted_at": datetime.now(timezone.utc).isoformat()}
    _event(db, account, SETTLED, "recorded", words, record)
    recovery_event(db, action=SETTLED, status="complete", actor=actor, reason=reason, payload=record)
    write_audit_log(db, event_type="stock_recovery", action=SETTLED, status="complete", message=f"{words}: {reason}",
                    entity_type="stock_paper", entity_id=account.id, payload=record)
    db.commit()
    reconcile_stock_paper_account(db, gateway)
    return recovery_status(db)
