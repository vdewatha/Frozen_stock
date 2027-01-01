"""Re-arm broker-side exits for stock-paper long positions (paper only).

Bracket entries carry their own broker stop/take-profit legs, but some shares
can still have no live broker stop:

* positions opened before bracket exits existed,
* partially filled bracket entries (Alpaca activates the legs only when the
  entry fills completely),
* a lot whose legs were cancelled for an app-side SELL that then did not go out,
  for example because the kill switch was turned on in between.

This module places an Alpaca **OCO** exit (take-profit limit root plus a
stop-loss child) for the uncovered **whole** shares of each strategy-owned
lot. It places a plain GTC stop order when no take-profit applies. Alpaca
accepts OCO only as an exit on an existing position, only for whole shares,
and with ``type: limit``. Fractional quantities can only be simple DAY orders,
so a fractional remainder is reported and left to the app-side protective
stop.

One case is a sale instead of a resting order. A stop placed above the market
is refused or fires at once, so shares whose price is already at or below their
stop normally wait for the app-side stop. That one does not run while the
account is halted or recovery is paused, and the shares then had no protection
at all until the resume. In that case only, in the regular session, their
uncovered whole shares are sold at the market (``paper_sell_below_stop_while_paused``).
The broker's price alone never triggers it (``unconfirmed_breach``): a second,
independent reading must also be at or below the stop.

Safety contract:

* It only submits SELL exit orders, never an entry. The quantity is limited by
  the ledger position less every live exit group and in-flight sell, and by
  the broker's ``qty_available``, read from a fresh positions call. So it can
  never double-sell or open a short.
* A recovery pause that cancels orders or sells positions blocks it, because
  that pause wants no resting orders. It does run during an operator's Halt and
  during the app's own pauses (monitor, watchdog, automatic recovery): they stop
  new exposure only, and the app-side stop does not run meanwhile. Any uncertain
  submission, external (broker_import) order, pending cancel, open entry or
  in-flight app-side sell on a symbol also blocks that symbol.
* While halted or with the kill switch on it still runs by default
  (``paper_exit_rearm_while_halted``). A protective exit reduces risk, and the
  kill switch's job is to stop new exposure. Turn the setting off to make the
  kill switch block re-arm too.
* Submission follows the exactly-once contract of ``dispatch_reserved_order``.
  The row is committed as ``submitting`` before the POST. A broker 4xx is a
  definite rejection: the row becomes ``rejected`` and the symbol backs off. An
  order that never reached the broker is not one, so it does not back off. Any
  other failure marks the row ``unknown`` and halts the account for
  reconciliation, which recovers the order by client-id lookup. Until then only
  that symbol waits: an order in one stock says nothing about the shares of
  another. Everything waiting for one answer once left six stocks without a stop
  for up to 50 minutes while replies were lost.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import hashlib
import logging
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import IntradayBar, MarketPrice, Notification, RiskRule, StockPaperRecoveryState, Strategy
from app.models.stock_paper import StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition
from app.services.exchange_sessions import session_bounds
from app.services.intraday_data import MARKET_DATA_PROVIDER
from app.services.notifications import LEFT_UNSOLD_CATEGORY, create_notification
from app.services.stock_paper_ledger import (
    ENTRY_EXIT_ORDER_CLASSES,
    MAX_BROKER_SNAPSHOT_AGE,
    NONTERMINAL_ORDER_STATUSES,
    ORDER_NEVER_ARRIVED,
    StockPaperError,
    StockPaperUnavailable,
    _account_then_order,
    _committed_sell_quantity,
    _event,
    _exit_group_exposure,
    _halt,
    _price_tick,
    _record_exit_legs,
    _utc,
    account_restriction,
    active_paper_account,
    active_paper_broker_name,
    active_paper_gateway,
    broker_stop_coverage,
    build_exit_plan,
    cancel_broker_exit_orders,
    ledger_status,
    live_exit_orders,
)
from app.services.strategy_execution_policy import exit_leg_percentages, exit_policy_for

logger = logging.getLogger(__name__)
UTC = timezone.utc
WHOLE_SHARE = Decimal("1")
# Mirrors the autotrader defaults (``position_stop_loss_pct`` /
# ``position_take_profit_pct`` risk rules override them).
DEFAULT_STOP_LOSS_PCT = Decimal("0.03")
DEFAULT_TAKE_PROFIT_PCT = Decimal("0.03")
REARM_CLIENT_PREFIX = "rearm-"
REARM_SOURCE = "exit_rearm"
# Recovery states in which resting protective orders are welcome.
REARM_RECOVERY_STATES = frozenset({"armed", "resumable"})
# After this many lost answers in a row the broker is most likely not answering at all. Each unclear order
# also keeps "Cancel and flatten" from selling that stock for some minutes, so the rest waits for the next run.
LOST_IN_A_ROW = 2
# A definite broker rejection is not retried for this long per symbol.
REJECTION_BACKOFF = timedelta(minutes=60)
# A fresh app-side sell reservation is about to replace exits; give it this long.
RESERVED_SELL_GRACE = timedelta(minutes=10)
# What confirms that a price really is below its stop before shares are sold for it.
CONFIRMING_BAR_MAX_AGE = timedelta(minutes=10)
SECOND_READING_AFTER, SECOND_READING_WITHIN = timedelta(minutes=3), timedelta(minutes=20)
# A larger fall looks like a split the broker's share count does not show yet (3:2 is a third off).
LARGEST_CREDIBLE_FALL = Decimal("0.30")
BREACH_UNCONFIRMED = "below_stop_unconfirmed"
UNCERTAIN_STATUSES = frozenset({"unknown", "submitting"})
# 4xx answers that refuse nothing (timeout, conflict, too early, too many
# requests). As for every other order, the broker is asked whether it has the
# order; counted as a rejection, one left the shares without a stop for an hour.
NOT_A_REFUSAL = frozenset({408, 409, 425, 429})
BACKING_OFF = "the broker rejected a re-arm for this symbol recently; backing off"
ET = ZoneInfo("America/New_York")


def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return result if result.is_finite() else None


def _fmt(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _session_open(now: datetime) -> bool:
    bounds = session_bounds(now.astimezone(ET).date())
    return bounds is not None and _utc(bounds[0]) <= now < _utc(bounds[1])


def recent_minute_closes(db: Session, symbol: str, now: datetime) -> list:
    """``(opened_at, close)`` of the newest two minute bars of this session, newest first; none older than ten minutes."""
    session = session_bounds(now.astimezone(ET).date())
    return db.query(IntradayBar.opened_at, IntradayBar.close).filter(
        IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m", IntradayBar.provider == MARKET_DATA_PROVIDER,
        IntradayBar.opened_at >= max(now - CONFIRMING_BAR_MAX_AGE, _utc(session[0]) if session else now),
        IntradayBar.opened_at <= now, IntradayBar.close > 0,
    ).order_by(IntradayBar.opened_at.desc()).limit(2).all()


def split_like_fall(db: Session, symbol: str, price: Decimal, average: Decimal, now: datetime,
                    ratio: Decimal = Decimal("1")) -> Decimal | None:
    """What the shares were worth (cost or last close), when ``price`` is so far under it that it looks like a split.

    ``ratio`` is that of a listed split ``average`` already counts: the close is then put in new shares too.
    """
    today = now.astimezone(ET).date()
    close = db.query(MarketPrice.close).filter(
        MarketPrice.symbol == symbol, MarketPrice.price_date < today,
        MarketPrice.price_date >= today - timedelta(days=7), MarketPrice.close > 0,
    ).order_by(MarketPrice.price_date.desc(), MarketPrice.id.desc()).first()
    usual = max(average, close[0] / ratio if close else average)
    return usual if price < usual * (1 - LARGEST_CREDIBLE_FALL) else None


def _alert_left_unsold(db: Session, account, unsold: dict[str, str]) -> None:
    """One critical alert for each holding that nothing sells until a person looks; closed once that is over."""
    still = set(unsold)
    for row in db.query(Notification).filter(Notification.category == LEFT_UNSOLD_CATEGORY,
                                             Notification.status != "resolved").all():
        symbol = (row.payload or {}).get("symbol")
        if symbol in still:
            still.discard(symbol)
        else:
            row.status, row.resolved_at = "resolved", datetime.utcnow()
    for symbol in sorted(still):
        create_notification(
            db, category=LEFT_UNSOLD_CATEGORY, severity="critical", source="stock_exit_rearm",
            title=f"{symbol} is far below its stop and is not sold during the pause",
            message=(f"{unsold[symbol]}. If the company split its stock, the broker's share count is out of date and "
                     f"nothing is lost: look before you press Resume, because the app's own stop can sell it from then on. "
                     "If the fall is real, that is what should happen."),
            entity_type="stock_paper_account", entity_id=account.id, payload={"symbol": symbol})


def unconfirmed_breach(db: Session, account, symbol: str, price: Decimal, stop: Decimal, now: datetime,
                       *, read_at: datetime | None = None, average: Decimal | None = None,
                       ratio: Decimal = Decimal("1")) -> str | None:
    """Why ``price`` alone does not prove that the stop was passed; ``None`` when a second reading agrees.

    ``price`` is one number in one broker reply. A single wrong print there would
    sell a healthy holding, and nothing can undo that. The second reading is the
    app's own newest minute bar or, when the last ten minutes have none, the
    broker's price from an earlier run. Each reading that is not enough yet is
    recorded, so the next run (five minutes later) can count it. ``read_at`` is
    when the broker gave ``price`` (now, unless it was stored): one stored price
    looked at twice is still one reading. The app's ordinary stop asks the same
    question when the broker's price is all it has.
    With ``average``, a fall the size of a stock split is never confirmed, unless
    ``ratio`` gives the ratio of a listed one: then yesterday's close counts in new shares.
    """
    usual = None if average is None else split_like_fall(db, symbol, price, average, now, ratio)
    split = usual is not None
    read_at = _utc(read_at or now)
    bars = recent_minute_closes(db, symbol, now)
    bar = bars[0].close if bars else None
    if not split and bar is not None and bar <= stop:
        return None
    if not split and bar is None:
        if any(SECOND_READING_AFTER <= read_at - earlier <= SECOND_READING_WITHIN
               for earlier in _unconfirmed_readings(db, account, symbol)):
            return None
    reason = (f"price {_fmt(price)} is more than {LARGEST_CREDIBLE_FALL:.0%} under {_fmt(usual)}, as after a stock split; "
              "a person should look before anything is sold"
              if split else
              f"the broker's price {_fmt(price)} is below the stop but the newest minute price {_fmt(bar)} is not"
              if bar is not None else
              f"the broker's price {_fmt(price)} is below the stop and no recent minute price confirms it; "
              "a second reading is needed")
    record_unconfirmed(db, account, symbol, price, stop, bar, read_at, reason)
    return reason


def _unconfirmed_readings(db: Session, account, symbol: str) -> list[datetime]:
    """When the prices that were not enough to sell ``symbol`` were read, newest first."""
    rows = db.query(StockPaperLedgerEvent.payload).filter(
        StockPaperLedgerEvent.account_id == account.id, StockPaperLedgerEvent.event_type == "exit_rearm",
        StockPaperLedgerEvent.status == BREACH_UNCONFIRMED,
    ).order_by(StockPaperLedgerEvent.id.desc()).limit(200).all()
    return [datetime.fromisoformat(payload["read_at"]) for (payload,) in rows if payload["symbol"] == symbol]


def record_unconfirmed(db: Session, account, symbol: str, price: Decimal, stop: Decimal, other: Decimal | None,
                       read_at: datetime, reason: str) -> None:
    """Keep the reading, at most one every three minutes per symbol: the trading cycle asks every minute."""
    if any(timedelta(0) <= read_at - earlier < SECOND_READING_AFTER
           for earlier in _unconfirmed_readings(db, account, symbol)[:1]):
        return
    _event(db, account, "exit_rearm", BREACH_UNCONFIRMED, f"{symbol} was not sold: {reason}",
           {"symbol": symbol, "price": str(price), "stop_price": str(stop), "read_at": read_at.isoformat(),
            "other_price": str(other) if other is not None else None})


def is_rearm_order(order: StockPaperOrder) -> bool:
    return str(order.client_order_id or "").startswith(REARM_CLIENT_PREFIX)


def exit_percentages(rules: dict, strategy: Strategy | None) -> tuple[Decimal, Decimal]:
    """Stop-loss / take-profit distances for a lot.

    Uses the same resolution as the entry path: the owning strategy's declared
    exit policy (with its row-parameter overrides) wins, and anything it leaves
    unset falls back to the active risk rules. A take-profit of 0 means a
    stop-only exit (e.g. rsi2_pullback's catastrophe stop).
    """
    default_stop = rules.get("position_stop_loss_pct", DEFAULT_STOP_LOSS_PCT)
    default_take = rules.get("position_take_profit_pct", DEFAULT_TAKE_PROFIT_PCT)
    policy = exit_policy_for(strategy) if strategy is not None else None
    stop, take = exit_leg_percentages(policy, default_stop, default_take)
    return Decimal(str(stop or 0)), Decimal(str(take or 0))


def _owner_buckets(db: Session, account_id: int, symbol: str, position_qty: Decimal) -> tuple[dict, bool]:
    """Split the position into strategy-owned lots (``None`` = unattributed).

    Returns ``(buckets, ambiguous)``. App-side sells carry the owning lot's
    strategy only when the owner is unambiguous, so when several strategies
    hold the symbol and unattributed sells have reduced it, the owner of the
    remaining shares is unknown. Those shares are then
    protected as one unattributed lot (``ambiguous``), the same fallback the
    autotrader uses for unattributed SELLs.

    Only the current holding counts (the autotrader's ``_strategy_lots`` rule):
    once the symbol was sold out, an old sell by hand says nothing about who
    owns the shares bought since.
    """
    from app.services.stock_splits import holding_fills

    fills = holding_fills(db, account_id, symbol)
    order_ids = {row.order_id for row in fills if row.order_id is not None}
    orders = {
        row.id: row for row in db.query(StockPaperOrder).filter(StockPaperOrder.id.in_(order_ids)).all()
    } if order_ids else {}
    # Shares held since before the ledger's first fill have no fill of their own.
    held = max(Decimal("0"), position_qty - sum(
        ((1 if fill.side == "buy" else -1) * fill.quantity for fill in fills), Decimal("0")))
    net: dict[int | None, Decimal] = {}
    for fill in sorted(fills, key=lambda row: (_utc(row.filled_at), row.id)):
        order = orders.get(fill.order_id)
        owner = order.strategy_id if order is not None else None
        sign = Decimal("1") if fill.side == "buy" else Decimal("-1")
        net[owner] = net.get(owner, Decimal("0")) + sign * fill.quantity
        held += sign * fill.quantity
        if held <= 0:
            net, held = {}, Decimal("0")
    positive = sorted(sid for sid, qty in net.items() if sid is not None and qty > 0)
    if len(positive) > 1 and net.get(None, Decimal("0")) < 0:
        return {None: position_qty}, True
    buckets: dict[int | None, Decimal] = {}
    remaining = position_qty
    for sid in positive:
        take = min(net[sid], remaining)
        if take > 0:
            buckets[sid] = take
            remaining -= take
    if remaining > 0:
        buckets[None] = remaining
    return buckets, False


def _anchor_order(db: Session, account_id: int, symbol: str, strategy_id: int | None) -> StockPaperOrder | None:
    """The newest filled entry of a lot; its source/trial/evidence tag the exit."""
    if strategy_id is None:
        return None
    from app.services.stock_splits import names_of

    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id,
        StockPaperOrder.symbol.in_(names_of(db, account_id, symbol)),
        StockPaperOrder.side == "buy",
        StockPaperOrder.strategy_id == strategy_id,
        StockPaperOrder.status.in_({"filled", "partially_filled", "canceled", "cancelled", "expired"}),
    ).order_by(StockPaperOrder.id.desc()).all()
    filled_ids = {
        row.order_id for row in db.query(StockPaperFill.order_id).filter(
            StockPaperFill.order_id.in_([row.id for row in rows])
        ).all()
    } if rows else set()
    return next((row for row in rows if row.id in filled_ids), rows[0] if rows else None)


def _stop_coverage_by_owner(db: Session, account_id: int, symbol: str) -> dict[int | None, Decimal]:
    groups: dict[int, list[StockPaperOrder]] = {}
    for row in live_exit_orders(db, account_id, symbol):
        if row.leg_role == "stop_loss":
            groups.setdefault(row.parent_order_id or row.id, []).append(row)
    coverage: dict[int | None, Decimal] = {}
    for key, legs in groups.items():
        owner = legs[0].strategy_id
        coverage[owner] = coverage.get(owner, Decimal("0")) + _exit_group_exposure(db, key, legs)
    return coverage


def _kill_switch(db: Session) -> tuple[bool, dict]:
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    rules = dict(rule.value or {}) if rule else {}
    return bool(rules.get("kill_switch_enabled", False)), rules


def _cancel_stuck_partial_entries(db: Session, account, gateway, now: datetime) -> tuple[list[int], list[str]]:
    """Cancel bracket entries that stay partially filled past the grace period.

    The legs of a partially filled entry are held until it fills completely,
    so its filled shares have no broker stop. Cancelling the rest of the entry
    reduces exposure; Alpaca cancels the held legs with it, and the next re-arm
    covers the filled shares with an OCO once reconciliation confirms the
    cancel. Returns the cancelled ids, and a line for each entry the broker
    refused to cancel: the filled shares of that one still have no stop.
    """
    grace = timedelta(minutes=int(settings.paper_exit_rearm_partial_entry_grace_minutes))
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.side == "buy",
        StockPaperOrder.status == "partially_filled",
        StockPaperOrder.order_class.in_(ENTRY_EXIT_ORDER_CLASSES),
    ).all()
    cancelled, refused = [], []
    for row in rows:
        if not row.broker_order_id:
            continue
        first_fill = db.query(StockPaperFill.filled_at).filter(
            StockPaperFill.order_id == row.id
        ).order_by(StockPaperFill.filled_at).first()
        started = first_fill[0] if first_fill else (row.submitted_at or row.created_at)
        if started is None or now - _utc(started) < grace:
            continue
        try:
            gateway.cancel_order(row.broker_order_id)
        except StockPaperUnavailable as exc:
            if exc.status_code is None or exc.status_code >= 500 or exc.status_code in {401, 403, 408, 429}:
                raise  # the broker does not answer: a stop sent now could be lost as well
            # A refusal is about this entry alone. It used to keep the stops of every other stock away too.
            logger.warning("the rest of entry order %s could not be cancelled: %s", row.id, exc)
            refused.append(f"{row.symbol}: the rest of a purchase could not be cancelled, and its shares have no stop at "
                           f"the broker until it ends ({exc})")
            continue
        row.status = "pending_cancel"
        cancelled.append(row.id)
    if cancelled:
        _event(db, account, "exit_rearm", "entry_cancel_requested",
               "Partially filled bracket entry cancelled so its filled shares can get a broker stop",
               {"order_ids": cancelled})
        db.commit()
    return cancelled, refused


def _recovery_gate(db: Session) -> tuple[bool, str | None]:
    """Whether recovery is paused, and why that forbids a resting order right now."""
    from app.services.stock_recovery import paused_with_stops_kept

    recovery = db.get(StockPaperRecoveryState, 1, populate_existing=True)
    if recovery is None or recovery.status in REARM_RECOVERY_STATES:
        return False, None
    if paused_with_stops_kept(db):
        return True, None
    return True, f"recovery is {recovery.status}; resting orders would fight cancel/flatten"


def _never_reached_the_broker(db: Session, account_id: int, now: datetime) -> set[int]:
    """Orders the ledger closed as ``rejected`` because the broker never received them: nothing was refused."""
    events = db.query(StockPaperLedgerEvent).filter(
        StockPaperLedgerEvent.account_id == account_id,
        StockPaperLedgerEvent.event_type == ORDER_NEVER_ARRIVED,
        StockPaperLedgerEvent.created_at >= now - REJECTION_BACKOFF,
    ).all()
    return {event.payload["order_id"] for event in events if (event.payload or {}).get("order_id")}


def _symbol_block(db: Session, account_id: int, symbol: str, now: datetime, *, trading_enabled: bool) -> str | None:
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id,
        StockPaperOrder.symbol == symbol,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).all()
    if any(row.source == "broker_import" for row in rows):
        return "externally submitted order is open for this symbol; manual review first"
    if any(row.status in UNCERTAIN_STATUSES for row in rows):
        return "the outcome of an order is uncertain for this symbol; reconcile first"
    if any(row.status == "pending_cancel" for row in rows):
        return "a cancellation is pending for this symbol; re-arm after it is confirmed"
    if any(row.side == "buy" for row in rows):
        return "an entry order is open for this symbol; its bracket legs or the next re-arm will cover it"
    for row in rows:
        if row.side != "sell" or row.leg_role:
            continue
        if row.status != "reserved":
            return "an app-side sell is in flight for this symbol"
        created = _utc(row.created_at) if row.created_at else now
        if trading_enabled and now - created < RESERVED_SELL_GRACE:
            return "an app-side sell reservation is about to replace the exits"
    recent = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id,
        StockPaperOrder.symbol == symbol,
        StockPaperOrder.status == "rejected",
        StockPaperOrder.client_order_id.like(f"{REARM_CLIENT_PREFIX}%"),
    ).all()
    recent = [row for row in recent if row.created_at and now - _utc(row.created_at) < REJECTION_BACKOFF]
    if recent and {row.id for row in recent} - _never_reached_the_broker(db, account_id, now):
        return BACKING_OFF
    return None


def _payload(order: StockPaperOrder) -> dict:
    qty = str(order.quantity.to_integral_value())
    payload = {"symbol": order.symbol, "qty": qty, "side": "sell", "time_in_force": "gtc",
               "client_order_id": order.client_order_id}
    if order.order_type == "market":
        return payload | {"type": "market", "time_in_force": "day"}
    stop = str(order.stop_price.quantize(_price_tick(order.stop_price)))
    if order.order_class == "oco":
        take = str(order.take_profit_price.quantize(_price_tick(order.take_profit_price)))
        payload |= {"type": "limit", "order_class": "oco",
                    "take_profit": {"limit_price": take}, "stop_loss": {"stop_price": stop}}
    else:
        payload |= {"type": "stop", "stop_price": stop}
    return payload


def _submit(db: Session, account, gateway, order: StockPaperOrder) -> str:
    """Exactly-once POST. Returns submitted / withdrawn / rejected / unknown."""
    order_id, account_id = order.id, account.id
    order.status, order.submission_attempted_at = "submitting", datetime.now(UTC)
    db.commit()
    try:
        raw = gateway.submit_order(_payload(order))
        broker_id = str(raw.get("id") or "").strip()
        if not broker_id:
            raise StockPaperUnavailable("Broker accepted an order without an identifier")
    except StockPaperUnavailable as exc:
        db.rollback()
        code = exc.status_code
        if code is not None and 400 <= code < 500 and code not in NOT_A_REFUSAL and not exc.names_client_order_id:
            account, order = _account_then_order(db, account_id, order_id)
            order.status = "rejected"
            _event(db, account, "exit_rearm", "rejected",
                   f"Broker rejected the protective exit (HTTP {exc.status_code})",
                   {"order_id": order_id, "client_order_id": order.client_order_id, "symbol": order.symbol})
            db.commit()
            return "rejected"
        return _uncertain(db, account_id, order_id)
    except Exception:
        db.rollback()
        return _uncertain(db, account_id, order_id)
    account, order = _account_then_order(db, account_id, order_id)
    order.broker_order_id = broker_id
    order.status = ledger_status(raw, "accepted")
    order.submitted_at = datetime.now(UTC)
    order.raw_payload = raw
    legs = []
    if order.order_class == "oco":
        try:
            legs = _record_exit_legs(db, order, raw.get("legs"))
        except StockPaperError:
            legs = []  # reconciliation adopts the child by client-id lookup
    _event(db, account, "exit_rearm", "submitted",
           "Shares with no stop, already below it, sold at the market"
           if order.order_type == "market" else "Broker-side protective exit re-armed",
           {"order_id": order_id, "client_order_id": order.client_order_id, "broker_order_id": broker_id,
            "symbol": order.symbol, "quantity": str(order.quantity), "order_class": order.order_class,
            "stop_price": str(order.stop_price), "take_profit_price":
                str(order.take_profit_price) if order.take_profit_price is not None else None,
            "strategy_id": order.strategy_id,
            "exit_leg_broker_order_ids": [leg.broker_order_id for leg in legs]})
    db.commit()
    return "withdrawn" if _withdraw_if_cancelled(db, gateway, account_id, order_id) else "submitted"


def _withdraw_if_cancelled(db: Session, gateway, account_id: int, order_id: int) -> bool:
    """Take the exit back if an operator's Cancel orders landed while it was being sent.

    The cancel could not include it: the order had no broker id yet. A cancel
    that lands after this check finds the id and handles the order itself.
    """
    reason = _recovery_gate(db)[1]
    if reason is None:
        return False
    account, order = _account_then_order(db, account_id, order_id)
    if order.status in {"pending_cancel", "canceled", "cancelled"}:
        db.rollback()  # the operator's cancel found it after all; a second request would make theirs look refused
        return True
    try:
        gateway.cancel_order(order.broker_order_id)
    except Exception as exc:
        db.rollback()
        logger.warning("exit re-arm order %s could not be withdrawn: %s", order_id, exc)
        account, order = _account_then_order(db, account_id, order_id)
        _event(db, account, "exit_rearm", "withdrawal_failed",
               "Orders were cancelled while this protective exit was sent, and it could not be taken back: "
               "it may still rest at the broker",
               {"order_id": order_id, "client_order_id": order.client_order_id, "symbol": order.symbol})
        db.commit()
        return False
    for row in db.query(StockPaperOrder).filter(
        (StockPaperOrder.id == order_id) | (StockPaperOrder.parent_order_id == order_id)
    ).all():
        row.status = "pending_cancel"
    _event(db, account, "exit_rearm", "withdrawn", "Protective exit withdrawn: orders were cancelled while it was sent",
           {"order_id": order_id, "client_order_id": order.client_order_id, "symbol": order.symbol, "reason": reason})
    db.commit()
    return True


def _uncertain(db: Session, account_id: int, order_id: int) -> str:
    account, order = _account_then_order(db, account_id, order_id)
    order.status, order.uncertain_submission = "unknown", True
    _halt(account, "Order submission outcome is uncertain; read-only broker lookup/reconciliation required")
    _event(db, account, "order_submission", "unknown", account.halt_reason,
           {"client_order_id": order.client_order_id, "exit_rearm": True})
    db.commit()
    return "unknown"


def _pull_exits_before_split(db: Session, account, gateway, symbol: str, day) -> dict:
    """Cancel a holding's resting exits while the market is closed before a split; the next run in the session replaces them."""
    resting = [row for row in live_exit_orders(db, account.id, symbol) if row.broker_order_id]
    out = {"status": "skipped", "reason": f"splits on {day.isoformat()}: the stop goes back at the adjusted price after the open"}
    if not resting:
        return out
    try:
        outcome = cancel_broker_exit_orders(db, resting, gateway)
    except (StockPaperError, StockPaperUnavailable) as exc:
        db.rollback()
        return out | {"reason": f"splits on {day.isoformat()}, but its resting exits could not be cancelled yet: {exc}"}
    return out | {"cancelled_order_ids": outcome["cancelled_order_ids"]}


def rearm_broker_exits(db: Session, gateway=None, *, now: datetime | None = None) -> dict:
    """Place broker exits for uncovered whole shares of every long position."""
    now = _utc(now or datetime.now(UTC))
    base = {"job": "stock_exit_rearm", "paper_only": True}
    if not settings.paper_exit_rearm_enabled:
        return base | {"status": "skipped", "reason": "exit re-arm is disabled"}
    account = active_paper_account(db, for_update=True)
    if account is None:
        return base | {"status": "skipped", "reason": "stock paper account is not initialized"}
    if active_paper_broker_name() != "alpaca_paper":
        return base | {"status": "skipped", "reason": "broker-side OCO exits are only supported on Alpaca paper"}
    gateway = gateway or active_paper_gateway()
    if not getattr(gateway, "supports_bracket_orders", True):
        return base | {"status": "skipped", "reason": "active paper broker cannot carry broker-side exits"}
    paused, recovery_block = _recovery_gate(db)
    if recovery_block:
        return base | {"status": "skipped", "reason": recovery_block}
    kill_switch, rules = _kill_switch(db)
    halted = account.status != "reconciled" or account.reconciliation_required or account.unexplained_residual
    if (halted or kill_switch) and not settings.paper_exit_rearm_while_halted:
        return base | {"status": "skipped", "reason": "account is halted or the kill switch is on"}
    if not account.source_timestamp or _utc(account.source_timestamp) < now - MAX_BROKER_SNAPSHOT_AGE:
        return base | {"status": "skipped", "reason": "broker snapshot is stale; reconcile first"}
    try:
        broker_rows = gateway.positions()
    except (StockPaperError, StockPaperUnavailable) as exc:
        db.rollback()
        return base | {"status": "skipped", "reason": f"broker positions unavailable: {exc}"}
    broker = {str(row.get("symbol") or "").upper(): row for row in broker_rows if isinstance(row, dict)}
    cancelled_entries, refused_entries = _cancel_stuck_partial_entries(db, account, gateway, now)
    trading_enabled = not halted and not kill_switch
    strategies = {row.id: row for row in db.query(Strategy).all()}
    results: list[dict] = []
    unsold: dict[str, str] = {}
    refused_stops: list[str] = []
    halted_now = False
    positions = db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account.id, StockPaperPosition.quantity > 0,
    ).order_by(StockPaperPosition.symbol).all()
    from app.services.target_weight_book import book_symbols

    target_book = book_symbols(db)
    from app.services.cost_probes import open_probe_symbols
    from app.services.stock_paper_autotrader import exit_sells_exhausted

    probe_held = open_probe_symbols(db)
    from app.services.stock_splits import report_ignored, splits_before_next_open, stop_basis

    splitting = splits_before_next_open(db, [position.symbol for position in positions], now)

    lost_in_a_row = 0
    for position in positions:
        if lost_in_a_row >= LOST_IN_A_ROW:
            break
        symbol = position.symbol
        entry = {"symbol": symbol, "position_quantity": _fmt(position.quantity)}
        if symbol in target_book:
            # Slow-book holdings (target_weight_book.py) are rebalanced to target
            # weights; they carry no stop or take-profit by design.
            results.append(entry | {"status": "skipped", "reason": "target-weight book holding; no broker exits"})
            continue
        if symbol in probe_held:
            # A cost probe sells its share itself after a short hold; resting
            # exits would commit the share and block that sell.
            results.append(entry | {"status": "skipped", "reason": "open cost probe; it sells its own share"})
            continue
        if symbol in splitting:
            # At that open the old stop is about double the price and would sell at once.
            results.append(entry | _pull_exits_before_split(db, account, gateway, symbol, splitting[symbol]))
            account = active_paper_account(db, for_update=True)  # the cancel ended the account lock
            continue
        raw = broker.get(symbol)
        broker_qty = _dec(raw.get("qty")) if raw else None
        available = _dec(raw.get("qty_available")) if raw else None
        price = _dec(raw.get("current_price")) if raw else None
        average = _dec(raw.get("avg_entry_price")) if raw else None
        average = average or position.average_entry_price
        if broker_qty is None or broker_qty != position.quantity:
            results.append(entry | {"status": "skipped", "reason": "ledger and broker position differ; reconcile first"})
            continue
        if available is None or price is None or price <= 0 or not average or average <= 0:
            results.append(entry | {"status": "skipped",
                                    "reason": "broker did not report available quantity, price and entry price"})
            continue
        basis = stop_basis(db, account.id, symbol, position.quantity, average, price, now)
        if basis != average:
            report_ignored(db, symbol, position.quantity, average, basis)
            entry["split_adjusted_entry"] = str(basis)
        ratio, average = average / basis, basis
        block = _symbol_block(db, account.id, symbol, now, trading_enabled=trading_enabled)
        if block:
            if block == BACKING_OFF and position.quantity - broker_stop_coverage(db, account.id, symbol) >= WHOLE_SHARE:
                refused_stops.append(symbol)
            results.append(entry | {"status": "skipped", "reason": block})
            continue
        reserved_rows = db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == account.id, StockPaperOrder.symbol == symbol,
            StockPaperOrder.side == "sell", StockPaperOrder.status == "reserved",
        ).all()
        reserved_ids = {row.id for row in reserved_rows}
        # ``_symbol_block`` let these through, so each is a sell reservation
        # that did not go out in its grace (or cannot while trading is off).
        # This run covers its shares with broker exits instead, so release the
        # ones that never reached the broker: left reserved, one kept every
        # later exit sell out as "would create a short position" (NFLX,
        # reserved 2026-11-25 and still blocking exits a week later).
        released = [
            row for row in reserved_rows
            if not row.leg_role and row.submission_attempted_at is None and not row.broker_order_id
        ]
        for row in released:
            row.status, row.reserved_cash = "cancelled", Decimal("0")
            _event(db, account, "order_reservation", "released",
                   "App-side sell reservation was never sent; exit re-arm covers the shares",
                   {"client_order_id": row.client_order_id, "exit_rearm": True})
        if released:
            entry["released_reservation_ids"] = [row.id for row in released]
            db.commit()
            # The commit ended the account lock this run works under.
            account = active_paper_account(db, for_update=True)
        # Shares the broker already holds for a live exit group or sell.
        committed = _committed_sell_quantity(db, account.id, symbol, exclude_ids=reserved_ids)
        capacity = min(position.quantity - committed, available).quantize(WHOLE_SHARE, rounding=ROUND_DOWN)
        buckets, ambiguous = _owner_buckets(db, account.id, symbol, position.quantity)
        coverage = _stop_coverage_by_owner(db, account.id, symbol)
        uncovered: dict[int | None, Decimal] = {}
        if ambiguous:
            uncovered[None] = max(Decimal("0"), position.quantity - sum(coverage.values(), Decimal("0")))
        else:
            spill = Decimal("0")
            for owner, cover in coverage.items():
                held = buckets.get(owner, Decimal("0"))
                spill += max(Decimal("0"), cover - held)
            for owner, held in buckets.items():
                left = max(Decimal("0"), held - coverage.get(owner, Decimal("0")))
                if owner is None:
                    left = max(Decimal("0"), left - spill)
                if left > 0:
                    uncovered[owner] = left
        total_uncovered = sum(uncovered.values(), Decimal("0"))
        entry["uncovered_quantity"] = _fmt(total_uncovered)
        fractional = total_uncovered - sum(
            (qty.quantize(WHOLE_SHARE, rounding=ROUND_DOWN) for qty in uncovered.values()), Decimal("0"))
        if fractional > 0:
            entry["fractional_uncovered"] = _fmt(fractional)
        if total_uncovered <= 0:
            results.append(entry | {"status": "covered", "reason": "live broker stop legs cover the position"})
            continue
        lots = []
        for owner in sorted(uncovered, key=lambda sid: (sid is None, sid or 0)):
            whole = uncovered[owner].quantize(WHOLE_SHARE, rounding=ROUND_DOWN)
            whole = min(whole, capacity)
            lot = {"strategy_id": owner, "uncovered_quantity": _fmt(uncovered[owner])}
            if whole <= 0:
                lot |= {"status": "skipped", "reason": (
                    "only a fractional remainder is uncovered; Alpaca accepts OCO/GTC stops for whole shares "
                    "only, so the app-side protective stop covers it"
                    if uncovered[owner] < WHOLE_SHARE else "no broker-available shares left to cover")}
                lots.append(lot)
                continue
            anchor = _anchor_order(db, account.id, symbol, owner)
            if anchor is not None and anchor.trial_id:
                lots.append(lot | {"status": "skipped",
                                   "reason": "forward-trial lot; exits are governed by its approval"})
                continue
            stop_pct, take_pct = exit_percentages(rules, strategies.get(owner))
            if stop_pct <= 0:
                lots.append(lot | {"status": "skipped", "reason": "stop-loss distance is 0 (disabled)"})
                continue
            try:
                plan = build_exit_plan(average, stop_loss_pct=stop_pct, take_profit_pct=take_pct)
            except StockPaperError as exc:
                lots.append(lot | {"status": "skipped", "reason": str(exc)})
                continue
            stop_price, take_price = plan["stop_price"], plan["take_profit_price"]
            breached = price <= stop_price
            # The app's own stop sells these, unless it is off (a pause) or has
            # used up its tries for the day and left them to this job.
            app_stop_off = ((halted or paused) and settings.paper_sell_below_stop_while_paused) or (
                breached and exit_sells_exhausted(db, account.id, symbol, now))
            if breached and not (app_stop_off and _session_open(now)):
                lots.append(lot | {"status": "skipped", "stop_price": str(stop_price), "reason": (
                    "price is already at or beyond the stop; the app-side protective stop exits it"
                    + (" once trading resumes" if halted or paused else ""))})
                continue
            doubt = unconfirmed_breach(db, account, symbol, price, stop_price, now, average=average,
                                       ratio=ratio) if breached else None
            if doubt:
                if split_like_fall(db, symbol, price, average, now, ratio):
                    unsold[symbol] = doubt
                lots.append(lot | {"status": "skipped", "stop_price": str(stop_price), "unconfirmed": True,
                                   "reason": doubt})
                continue
            if breached or (take_price is not None and price >= take_price):
                take_price = None  # a take-profit below the market would sell at once
            # Each submission ends the account lock, so an operator's Cancel
            # orders can land in the middle of this run: nothing goes out after it.
            recovery_block = _recovery_gate(db)[1]
            if recovery_block:
                lots.append(lot | {"status": "skipped", "reason": recovery_block})
                continue
            capacity -= whole
            key = f"exit-rearm:{account.id}:{symbol}:{owner}:{whole}:{now.isoformat()}"
            client_order_id = REARM_CLIENT_PREFIX + hashlib.sha256(key.encode()).hexdigest()[:45]
            oco = take_price is not None
            order = StockPaperOrder(
                account_id=account.id, client_order_id=client_order_id, symbol=symbol, side="sell",
                quantity=whole, order_type="market" if breached else "limit" if oco else "stop",
                time_in_force="day" if breached else "gtc",
                limit_price=take_price if oco else None, reserved_cash=Decimal("0"), status="reserved",
                source=anchor.source if anchor is not None else REARM_SOURCE,
                strategy_id=owner, trial_id=None,
                evidence_id=anchor.evidence_id if anchor is not None else None,
                order_class="oco" if oco else "simple", leg_role="take_profit" if oco else "stop_loss",
                stop_price=stop_price, take_profit_price=take_price,
            )
            db.add(order)
            db.flush()
            outcome = _submit(db, account, gateway, order)
            lots.append(lot | {"status": outcome, "order_id": order.id, "quantity": _fmt(whole),
                               "order_class": "market" if breached else "oco" if oco else "stop",
                               "stop_price": str(stop_price),
                               "take_profit_price": str(take_price) if take_price is not None else None})
            if outcome == "unknown":
                halted_now, lost_in_a_row = True, lost_in_a_row + 1
                account = active_paper_account(db, for_update=True)
                break
            lost_in_a_row = 0

            account = active_paper_account(db, for_update=True)  # also for the next stock after a refusal
            if outcome == "rejected":
                refused_stops.append(symbol)
                break
        results.append(entry | {"status": "evaluated", "lots": lots})
    if _session_open(now):
        _alert_left_unsold(db, account, unsold)
    db.commit()  # keeps the readings that were not enough yet
    reasons = list(refused_entries)
    if refused_stops:
        reasons.append(f"Alpaca refused the stop-loss for {', '.join(refused_stops)}; it is offered again "
                       f"{int(REJECTION_BACKOFF.total_seconds() // 60)} minutes after the refusal. " + (account_restriction(account.raw_payload) or ""))
    submitted = sum(1 for item in results for lot in item.get("lots", []) if lot.get("status") == "submitted")
    return base | {
        # "failed" keeps the alert about missing stops open; every other stock has been looked at all the same.
        "status": "halted" if halted_now else "failed" if reasons else "complete",
        **({"reason": "; ".join(reasons).strip()} if reasons else {}),
        "kill_switch": kill_switch,
        "account_halted": halted,
        "submitted_count": submitted,
        "cancelled_partial_entries": cancelled_entries,
        "results": results,
    }
