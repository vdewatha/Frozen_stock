"""Stock splits on the paper account: know them in time, and let a person settle them.

A split changes the share count and the price on one morning. Three things went
wrong. Resting stops, still at the old price, sell a healthy holding at the
open. If the broker changes the share count, cash and shares no longer match
the recorded trades and the account halts with no way out. If it does not, the
halved price reads as a 50% loss. Alpaca does not document which of the two its
paper accounts do, so both are handled.

* ``refresh_share_changes`` stores the splits Alpaca lists for the coming weeks.
  Dividends are not asked for: cash is already explained by its own activity.
* ``buy_block`` refuses buys from the session before a split until the day
  after, and for as long as the broker leaves a holding unchanged.
* ``stop_basis`` is the entry price the stop is measured from. It is divided by
  the ratio only when the shares are unchanged and the price did move by it.
* ``accept_split`` is a person's decision. It records the broker's new share
  count, which the reconciliation then counts like a trade. Nothing here
  accepts a share count by itself.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import logging
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import CorporateAction
from app.models.stock_paper import (
    StockPaperBrokerActivity, StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition,
)
from app.services.exchange_sessions import is_nyse_session, session_bounds

logger = logging.getLogger(__name__)
UTC, ET = timezone.utc, ZoneInfo("America/New_York")
ZERO, ONE = Decimal("0"), Decimal("1")
SHARE = Decimal("0.000000001")  # the smallest share amount the ledger stores
ACTIONS_PATH = "/v1/corporate-actions"
GROUPS = {"forward_splits": "forward_split", "reverse_splits": "reverse_split", "stock_dividends": "stock_dividend"}
LOOK_BACK, LOOK_AHEAD = timedelta(days=7), timedelta(days=45)
REMEMBERED = timedelta(days=400)  # how long after a split its holding can still be unsettled
SYMBOLS_PER_REQUEST, MAX_PAGES = 100, 10
ACCEPTED = "split_accepted"
SETTLED = "holding_settled"  # a buyout, rename or spin-off: ``holding_settlements``
NOTICE_CATEGORY, NOTICE_SOURCE = "stock_split", "stock_splits"


class SplitListUnavailable(RuntimeError):
    """The list of coming splits could not be read. What was stored before stays."""


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _text(value: Decimal) -> str:
    return format(value.normalize(), "f") if value else "0"


def _positive(value) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() and number > 0 else None


def midnight(day: date) -> datetime:
    """The start of ``day`` in New York: trades before it are in old shares, later ones in new shares."""
    return datetime.combine(day, datetime.min.time(), tzinfo=ET).astimezone(UTC)


def _next_session(day: date) -> date:
    day += timedelta(days=1)
    while not is_nyse_session(day):
        day += timedelta(days=1)
    return day


# ------------------------------------------------------------------ the list

def fetch_share_changes(symbols: list[str], start: date, end: date, *, client=None) -> list[dict]:
    """Splits and stock dividends Alpaca lists for ``symbols``, in the shape ``upsert_corporate_actions`` stores."""
    key, secret = settings.research_alpaca_credentials()
    if not key or not secret:
        raise SplitListUnavailable("Alpaca market-data credentials are not configured")
    owned = client is None
    client = client or httpx.Client(base_url=settings.alpaca_data_url, timeout=20.0, headers={
        "APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "Accept": "application/json"})
    rows: list[dict] = []
    try:
        for first in range(0, len(symbols), SYMBOLS_PER_REQUEST):
            params = {"symbols": ",".join(symbols[first:first + SYMBOLS_PER_REQUEST]), "types": ",".join(GROUPS.values()),
                      "start": start.isoformat(), "end": end.isoformat(), "limit": 1000,
                      # Without this Alpaca leaves out a coming split until its last details are known.
                      "data_quality": "all"}
            for _ in range(MAX_PAGES):
                response = client.get(ACTIONS_PATH, params=params)
                if response.status_code != 200:
                    raise SplitListUnavailable(f"Alpaca corporate actions returned HTTP {response.status_code}")
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get("corporate_actions"), dict):
                    raise SplitListUnavailable("Alpaca corporate actions returned an unexpected answer")
                for group, kind in GROUPS.items():
                    rows += [{**row, "type": kind} for row in payload["corporate_actions"].get(group) or []]
                if not payload.get("next_page_token"):
                    break
                params = {**params, "page_token": payload["next_page_token"]}
            else:
                raise SplitListUnavailable("Alpaca corporate actions never reached a last page")
    except (httpx.HTTPError, ValueError) as exc:
        raise SplitListUnavailable(f"Alpaca corporate actions could not be read: {exc.__class__.__name__}") from exc
    finally:
        if owned:
            client.close()
    return rows


def ratio(action: CorporateAction) -> Decimal | None:
    """New shares for each old share; ``None`` when the row does not say."""
    raw = action.raw_payload or {}
    if action.action_type == "stock_dividend":
        extra = _positive(raw.get("rate"))  # Alpaca: extra shares for each share held, 0.05 for 5%
        return ONE + extra if extra else None
    if action.action_type not in GROUPS.values():
        return None
    new, old = _positive(raw.get("new_rate")), _positive(raw.get("old_rate"))
    return new / old if new and old else None


def known_splits(db: Session, symbols, first: date, last: date) -> dict[str, list[tuple[date, Decimal, CorporateAction]]]:
    """Listed share changes by symbol, oldest first; the newest row wins when a day's ratio was corrected."""
    rows = db.query(CorporateAction).filter(
        CorporateAction.symbol.in_(sorted(symbols)), CorporateAction.action_type.in_(GROUPS.values()),
        CorporateAction.ex_date >= first, CorporateAction.ex_date <= last,
    ).order_by(CorporateAction.ex_date, CorporateAction.id).all() if symbols else []
    by_day = {(row.symbol, row.ex_date): (row.ex_date, ratio(row), row) for row in rows}
    out: dict[str, list] = {}
    for (symbol, _day), (day, factor, row) in by_day.items():
        if factor is not None and factor != ONE:
            out.setdefault(symbol, []).append((day, factor, row))
    return out


def _words(factor: Decimal, action: CorporateAction | None = None) -> str:
    raw = (action.raw_payload or {}) if action is not None else {}
    if raw.get("new_rate") and raw.get("old_rate"):
        return f"{raw['new_rate']} for {raw['old_rate']}"
    return f"{_text(factor.quantize(Decimal('0.000001')))} for 1"


def _notify_once(db: Session, title: str, message: str, payload: dict) -> bool:
    from app.models import Notification
    from app.services.notifications import create_notification

    if db.query(Notification.id).filter_by(category=NOTICE_CATEGORY, title=title).first():
        return False
    create_notification(db, category=NOTICE_CATEGORY, severity="warning", source=NOTICE_SOURCE,
                        title=title, message=message, entity_type="stock_paper", payload=payload)
    return True


def refresh_share_changes(db: Session, symbols: list[str], *, now: datetime | None = None, client=None) -> dict:
    """Store the coming splits of ``symbols`` and of every holding; tell the owner about those of a holding."""
    from app.services.intraday_data import upsert_corporate_actions
    from app.services.stock_paper_ledger import active_paper_account

    today = _utc(now or datetime.now(UTC)).astimezone(ET).date()
    account = active_paper_account(db)
    held = {row.symbol: row.quantity for row in db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account.id, StockPaperPosition.quantity > 0)} if account else {}
    wanted = sorted({symbol.strip().upper() for symbol in symbols} | set(held))
    if not wanted:
        return {"status": "complete", "symbols": 0, "listed": 0, "added": 0}
    try:
        rows = fetch_share_changes(wanted, today - LOOK_BACK, today + LOOK_AHEAD, client=client)
    except SplitListUnavailable as exc:
        logger.warning("coming stock splits were not read: %s", exc)
        return {"status": "unavailable", "symbols": len(wanted), "reason": str(exc)}
    added = 0
    for symbol in sorted({str(row.get("symbol") or "").upper() for row in rows} & set(wanted)):
        added += upsert_corporate_actions(db, symbol, [row for row in rows if str(row.get("symbol")).upper() == symbol])
    for symbol, changes in known_splits(db, held, today, today + LOOK_AHEAD).items():
        for day, factor, action in changes:
            _notify_once(db, f"{symbol} splits {_words(factor, action)} on {day.isoformat()}",
                         f"The account holds {_text(held[symbol])} shares. The app pulls the resting stop before that open and puts "
                         "it back at the adjusted price. It buys no more until the day after. If Alpaca changes the share count, "
                         "trading halts until you accept the new count under Recovery.",
                         {"symbol": symbol, "ex_date": day.isoformat(), "ratio": str(factor)})
    db.commit()
    return {"status": "complete", "symbols": len(wanted), "listed": len(rows), "added": added}


# ------------------------------------------------------- what a person accepted

def accepted_changes(db: Session, account_id: int) -> list[dict]:
    """Changes of shares a person accepted, oldest first. Each is one ledger event, so the decision and its evidence are one record."""
    rows = db.query(StockPaperLedgerEvent.payload).filter(
        StockPaperLedgerEvent.account_id == account_id, StockPaperLedgerEvent.event_type.in_((ACCEPTED, SETTLED)),
        StockPaperLedgerEvent.status == "recorded").order_by(StockPaperLedgerEvent.id).all()
    return [payload for (payload,) in rows]


def baseline_with_accepted(db: Session, account) -> dict | None:
    """The account's frozen starting point plus every accepted change of shares. The stored one is never altered."""
    baseline = account.activity_baseline
    changes = accepted_changes(db, account.id)
    if not changes or not isinstance(baseline, dict) or not isinstance(baseline.get("positions"), dict):
        return baseline
    positions = {symbol: Decimal(str(value)) for symbol, value in baseline["positions"].items()}
    for change in changes:
        positions[change["symbol"]] = (positions.get(change["symbol"], ZERO)
                                       + Decimal(change["shares_after"]) - Decimal(change["shares_before"]))
        if change.get("into_symbol"):
            positions[change["into_symbol"]] = positions.get(change["into_symbol"], ZERO) + Decimal(change["into_shares"])
    # Cash the broker paid for the shares without any record of its own.
    unrecorded = sum((Decimal(change.get("cash_unrecorded") or "0") for change in changes), ZERO)
    return {**baseline, "positions": {symbol: str(value) for symbol, value in positions.items()},
            "cash": str(Decimal(str(baseline["cash"])) + unrecorded)}


class _PlanInNewShares:
    """A slow-book plan from before an accepted split, in today's shares. The stored plan is never altered."""

    __slots__ = ("_row", "payload")

    def __init__(self, row, payload: dict):
        self._row, self.payload = row, payload

    def __getattr__(self, name):
        return getattr(self._row, name)


def plans_in_todays_shares(db: Session, rows: list) -> list:
    """The slow book's plans with the shares and prices of a split holding restated.

    They hold share counts, and the book sells what it holds above them: after
    an accepted 2 for 1 split it would have sold shares nobody wanted sold.
    """
    from app.services.stock_paper_ledger import active_paper_account

    account = active_paper_account(db) if rows else None
    for change in accepted_changes(db, account.id) if account is not None else []:
        if change.get("kind"):
            continue  # a buyout, rename or spin-off: no ratio to restate a plan with
        symbol, factor = change["symbol"], Decimal(change["shares_after"]) / Decimal(change["shares_before"])
        for place, row in enumerate(rows):
            plan = row.payload or {}
            if str(plan.get("executed_on") or "") >= change["ex_date"]:
                continue  # planned in new shares already
            new = dict(plan)
            for part in ("sleeves", "previous"):
                new[part] = {sid: {name: str((Decimal(qty) * factor).quantize(SHARE)) if name == symbol else qty
                                   for name, qty in (shares or {}).items()} for sid, shares in (plan.get(part) or {}).items()}
            if symbol in (plan.get("prices") or {}):
                new["prices"] = {**plan["prices"], symbol: str(Decimal(plan["prices"][symbol]) / factor)}
            rows[place] = _PlanInNewShares(row, new)
    return rows


class _InNewShares:
    """A fill from before an accepted change, in today's shares and name. The stored fill is never altered."""

    __slots__ = ("_fill", "symbol", "quantity", "price", "price_step")

    def __init__(self, fill, quantity: Decimal, symbol: str | None = None, cash_back: Decimal = ZERO):
        price = getattr(fill, "price", None)
        self._fill, self.symbol, self.quantity = fill, symbol or fill.symbol, quantity
        # ``cash_back`` is what the broker paid beside the new shares: it lowers their cost.
        self.price = max(price * fill.quantity - cash_back, SHARE) / quantity if price is not None and quantity else price
        # What one old dollar of price is now; the prices on the order, its stop and target, are still in old shares.
        self.price_step = getattr(fill, "price_step", ONE) * (self.price / price if price else ONE)

    def __getattr__(self, name):
        return getattr(self._fill, name)


class _PaidOut:
    """The end of a holding the broker closed itself: reads like a sale at what it paid for each share."""

    id, side, fee, cost_known, broker_order_id = 0, "sell", ZERO, True, None

    def __init__(self, change: dict, part: dict):
        self.symbol, self.order_id, self.quantity = change["symbol"], part["order_id"], Decimal(part["shares"])
        self.price = Decimal(change["cash_received"]) / Decimal(change["shares_before"])
        self.filled_at = datetime.fromisoformat(change["effective_at"])
        self.broker_activity_id, self.raw_payload = f"settled-{change['symbol']}-{change['ex_date']}", {}


def in_todays_shares(db: Session, account_id: int, fills: list) -> list:
    """``fills`` with those of a holding that was split, renamed or paid out restated, so lots still add up to the holding.

    Money is unchanged: the quantity goes up by the ratio and the price down by
    it. Trades closed before the change keep their own numbers. To read one
    symbol use ``holding_fills``: its trades may carry an earlier name.
    """
    fills = list(fills)
    for change in accepted_changes(db, account_id) if fills else []:
        if change.get("kind") == "received":
            continue  # a spin-off: the old shares stay as they are, the new ones were never bought
        before, after = Decimal(change["shares_before"]), Decimal(change["shares_after"])
        moment = datetime.fromisoformat(change["effective_at"])
        places = sorted((i for i, fill in enumerate(fills)
                         if fill.symbol == change["symbol"] and _utc(fill.filled_at) < moment),
                        key=lambda i: (_utc(fills[i].filled_at), i))
        net = ZERO
        episode: list[int] = []
        for i in places:
            episode.append(i)
            net += fills[i].quantity if fills[i].side == "buy" else -fills[i].quantity
            if net <= 0:
                net, episode = ZERO, []
        if not episode or before <= 0:
            continue
        if change.get("paid_out_by_order") is not None:
            fills += [_PaidOut(change, part) for part in change["paid_out_by_order"]]
            continue
        name = change.get("into_symbol")
        if name:
            after = Decimal(change["into_shares"])
        quantities = {i: (fills[i].quantity * after / before).quantize(SHARE) for i in episode}
        if net == before:  # rounding must not leave a crumb of a share behind, in the whole or with an owner who sold all
            owners = dict(db.query(StockPaperOrder.id, StockPaperOrder.strategy_id).filter(
                StockPaperOrder.id.in_({fills[i].order_id for i in episode if fills[i].order_id is not None})).all())
            parts: dict[int | None, list[int]] = {}
            for i in episode:
                parts.setdefault(owners.get(fills[i].order_id), []).append(i)

            def left(places: list[int], amounts: dict) -> Decimal:
                return sum((amounts[i] if fills[i].side == "buy" else -amounts[i] for i in places), ZERO)

            old = {i: fills[i].quantity for i in episode}
            holding = []
            for part in parts.values():
                sales = [i for i in part if fills[i].side != "buy"]
                if sales and left(part, old) == 0:
                    quantities[max(sales, key=lambda i: quantities[i])] += left(part, quantities)
                else:
                    holding += part
            buys = [i for i in holding if fills[i].side == "buy"] or [i for i in episode if fills[i].side == "buy"]
            quantities[max(buys, key=lambda i: quantities[i])] += after - left(episode, quantities)
        bought = sum((fills[i].quantity for i in episode if fills[i].side == "buy"), ZERO)
        cash = Decimal(change.get("cash_received") or "0")
        for i in episode:
            back = cash * fills[i].quantity / bought if fills[i].side == "buy" else ZERO
            fills[i] = _InNewShares(fills[i], quantities[i], name, back)
    return fills


def fills_in_todays_shares(db: Session, account_id: int, symbols=None, since: datetime | None = None) -> list:
    """The account's trades in today's shares, of some symbols or since a moment only.

    A split restates a holding from its first buy on, so that buy is read too
    when it is older than ``since``.
    """
    changes = accepted_changes(db, account_id)
    query = db.query(StockPaperFill).filter(StockPaperFill.account_id == account_id)
    if symbols is not None:
        # A renamed holding was bought under one name and may have been sold under the next.
        wanted, before = set(symbols), None
        while wanted != before:
            before = set(wanted)
            for change in changes:
                if change.get("kind") == "became" and {change["symbol"], change["into_symbol"]} & wanted:
                    wanted |= {change["symbol"], change["into_symbol"]}
        query = query.filter(StockPaperFill.symbol.in_(wanted))
    if since is not None:
        query = query.filter(or_(StockPaperFill.filled_at >= since,
                                 StockPaperFill.symbol.in_({change["symbol"] for change in changes})))
    return [fill for fill in in_todays_shares(db, account_id, query.all())
            if since is None or _utc(fill.filled_at) >= _utc(since)]


def names_of(db: Session, account_id: int, symbol: str) -> set[str]:
    """``symbol`` and every earlier name its present shares were bought under."""
    names = {symbol}
    for change in reversed(accepted_changes(db, account_id)):
        if change.get("into_symbol") in names and change.get("kind") == "became":
            names.add(change["symbol"])
    return names


def holding_fills(db: Session, account_id: int, symbol: str) -> list:
    """The trades of ``symbol`` in today's shares, with those made under an earlier name."""
    fills = db.query(StockPaperFill).filter(
        StockPaperFill.account_id == account_id, StockPaperFill.symbol.in_(names_of(db, account_id, symbol))).all()
    return [fill for fill in in_todays_shares(db, account_id, fills) if fill.symbol == symbol]


# --------------------------------------------------- a split the broker ignored

def _holding(db: Session, account_id: int, symbol: str) -> tuple[Decimal, date | None]:
    """Shares the recorded trades add up to, and the day the present holding began."""
    net, began = ZERO, None
    for fill in sorted(holding_fills(db, account_id, symbol), key=lambda row: (_utc(row.filled_at), row.id)):
        if net <= 0:
            net, began = ZERO, _utc(fill.filled_at).astimezone(ET).date()
        net += fill.quantity if fill.side == "buy" else -fill.quantity
    return net, began if net > 0 else None


def ignored_ratio(db: Session, account_id: int, symbol: str, quantity: Decimal, today: date) -> Decimal:
    """By how much the shares of a holding should have multiplied but did not; 1 when nothing is missing."""
    splits = known_splits(db, [symbol], today - REMEMBERED, today).get(symbol)
    if not splits:
        return ONE
    net, began = _holding(db, account_id, symbol)
    if began is None or net != quantity:
        return ONE  # the count did change; the reconciliation holds the account until a person accepts it
    done = {change["ex_date"] for change in accepted_changes(db, account_id) if change["symbol"] == symbol}
    factor = ONE
    for day, step, _action in splits:
        if day > began and day.isoformat() not in done:
            factor *= step
    return factor


def stop_basis(db: Session, account_id: int, symbol: str, quantity: Decimal, entry: Decimal, price: Decimal,
               now: datetime) -> Decimal:
    """The entry price to measure a stop from: ``entry``, or ``entry`` in new shares after a split the broker ignored.

    A listed split alone is not enough, because the list can be wrong or the
    split postponed. The price must also be nearer to the adjusted entry.
    """
    factor = ignored_ratio(db, account_id, symbol, quantity, _utc(now).astimezone(ET).date())
    if factor == ONE or price <= 0 or entry <= 0:
        return entry
    adjusted = entry / factor
    # nearer as a proportion: price / adjusted < entry / price, or the reverse for a reverse split
    nearer = price * price < entry * adjusted if factor > 1 else price * price > entry * adjusted
    return adjusted if nearer else entry


def buy_block(db: Session, account_id: int, symbol: str, now: datetime) -> str | None:
    """Why no more of ``symbol`` may be bought because of a split."""
    today = _utc(now).astimezone(ET).date()
    near = known_splits(db, [symbol], today, _next_session(today)).get(symbol)
    if near:
        day, factor, action = near[0]
        return (f"{symbol} splits {_words(factor, action)} on {day.isoformat()}; no buys from the session before until the day after, "
                "when its price history is restated")
    position = db.query(StockPaperPosition).filter_by(account_id=account_id, symbol=symbol).one_or_none()
    if position is not None and position.quantity > 0 and ignored_ratio(
            db, account_id, symbol, position.quantity, today) != ONE:
        return f"{symbol} was split but Alpaca left the shares held unchanged; no more is bought while they are held"
    return None


def splits_before_next_open(db: Session, symbols, now: datetime) -> dict[str, date]:
    """Holdings whose next market open is the first after a split. Empty while the market is open."""
    now = _utc(now)
    day = now.astimezone(ET).date()
    bounds = session_bounds(day)
    if bounds and _utc(bounds[0]) <= now < _utc(bounds[1]):
        return {}
    opens = day if bounds and now < _utc(bounds[0]) else _next_session(day)
    last = opens - timedelta(days=1)
    while not is_nyse_session(last):
        last -= timedelta(days=1)
    return {symbol: rows[-1][0] for symbol, rows in
            known_splits(db, symbols, last + timedelta(days=1), opens).items()}


def report_ignored(db: Session, symbol: str, quantity: Decimal, entry: Decimal, basis: Decimal) -> None:
    """Tell the owner once that the shown loss of a split holding is not one the market made."""
    _notify_once(db, f"Alpaca did not apply the split of {symbol}: {_text(quantity)} shares bought near {_text(entry.quantize(Decimal('0.01')))}",
                 f"The price now follows the split but the share count does not, so the account shows a loss that is not real. "
                 f"The stop is measured from {_text(basis.quantize(Decimal('0.01')))}, so nothing is sold for it. If Alpaca corrects "
                 "the count later, trading halts until you accept it under Recovery.",
                 {"symbol": symbol, "quantity": str(quantity), "entry": str(entry), "basis": str(basis)})


# --------------------------------------------------------- a person settles it

def open_differences(db: Session, account) -> tuple[dict, dict[str, tuple[Decimal, Decimal]]]:
    """The last check's report and, by symbol, the shares the trades give and those the broker shows, where they differ."""
    if account is None or not account.unexplained_residual:
        return {}, {}
    event = db.query(StockPaperLedgerEvent).filter(
        StockPaperLedgerEvent.account_id == account.id,
        StockPaperLedgerEvent.event_type.in_(("activity_reconciliation", ACCEPTED, SETTLED))).order_by(StockPaperLedgerEvent.id.desc()).first()
    report = (event.payload or {}) if event is not None else {}
    # A change accepted after the last check is not in its report yet: read now,
    # a second person pressing the same button recorded the change twice.
    if event is None or event.event_type != "activity_reconciliation" or event.status != "mismatch":
        return {}, {}
    return report, {symbol: (Decimal(row["expected"]), Decimal(row["broker"]))
                    for symbol, row in sorted((report.get("position_differences") or {}).items())}


def split_review(db: Session, account) -> list[dict]:
    """Holdings whose share count at the broker differs from the trades, for a person to settle. One that is gone
    or new is no split: ``holding_settlements.settlement_review``."""
    report, differences = open_differences(db, account)
    return [_review(db, account.id, symbol, expected, broker, report)
            for symbol, (expected, broker) in differences.items() if expected > 0 and broker > 0]


def _review(db: Session, account_id: int, symbol: str, expected: Decimal, broker: Decimal, report: dict,
            typed: Decimal | None = None, day: date | None = None) -> dict:
    """One differing holding: what the trades say, what the broker says, and whether a split explains all of it."""
    today = datetime.now(ET).date()
    done = {change["ex_date"] for change in accepted_changes(db, account_id) if change["symbol"] == symbol}
    listed = [(when, step, action) for when, step, action in
              known_splits(db, [symbol], today - REMEMBERED, today).get(symbol, []) if when.isoformat() not in done]
    activities = [row for row in db.query(StockPaperBrokerActivity).filter(
        StockPaperBrokerActivity.account_id == account_id, StockPaperBrokerActivity.activity_type.in_(("SPLIT", "SSP")))
        if str((row.raw_payload or {}).get("symbol") or "").upper() == symbol]
    step = typed or (listed[-1][1] if listed else None)
    when = day or (listed[-1][0] if listed else None)
    out = {"symbol": symbol, "expected_shares": _text(expected), "broker_shares": _text(broker),
           "listed_split": _words(listed[-1][1], listed[-1][2]) if listed else None,
           "ex_date": when.isoformat() if when else None,
           "activity_ids": [row.broker_activity_id for row in activities],
           "cash_matches": report.get("cash_matches_apart_from_shares") is True, "explained": False}
    if len(listed) > 1 and typed is None:
        return out | {"why": "more than one split is waiting for this stock; enter the ratio of one of them"}
    if step is None or when is None:
        return out | {"why": "no split of this stock is listed; enter the ratio and the day if you know of one"}
    later = sum((fill.quantity if fill.side == "buy" else -fill.quantity for fill in
                 db.query(StockPaperFill).filter(StockPaperFill.account_id == account_id, StockPaperFill.symbol == symbol,
                                                 StockPaperFill.filled_at >= midnight(when))), ZERO)
    before, after = expected - later, broker - later
    exact = before * step
    whole = exact.quantize(ONE, rounding=ROUND_DOWN)
    out |= {"ratio": str(step), "shares_before": str(before), "shares_after": str(after)}
    if before <= 0 or after <= 0:
        return out | {"why": f"no shares were held before {when.isoformat()}"}
    if abs(after - exact) > Decimal("0.000001") and after != whole:
        return out | {"why": f"{_text(before)} shares would become {_text(exact.quantize(SHARE))}, not {_text(after)}"}
    lost = exact - after if after == whole and abs(after - exact) > Decimal("0.000001") else ZERO
    return out | {"explained": True, "part_share_lost": _text(lost.quantize(SHARE)),
                  "why": f"{_text(before)} shares become {_text(after)}"
                         + (f"; the broker dropped {_text(lost.quantize(SHARE))} of a share" if lost else "")}


def _held_by_trial(db: Session, account_id: int, symbol: str) -> bool:
    began = _holding(db, account_id, symbol)[1]
    return began is not None and db.query(StockPaperFill.id).join(
        StockPaperOrder, StockPaperOrder.id == StockPaperFill.order_id).filter(
        StockPaperFill.account_id == account_id, StockPaperFill.symbol == symbol,
        StockPaperFill.filled_at >= midnight(began), StockPaperOrder.trial_id.is_not(None)).first() is not None


def accept_split(db: Session, *, symbol: str, broker_shares: Decimal, actor: str, reason: str,
                 new_shares: Decimal | None = None, old_shares: Decimal | None = None, ex_date: date | None = None,
                 gateway=None) -> dict:
    """Record that a person accepts the broker's share count after a split, then check the account again.

    The account is read from the broker first. The person names the count they
    saw, and the whole difference must be explained by the ratio: the listed
    one, or the one they enter when the list has none. Cash must already match.
    """
    from app.services.audit import write_audit_log
    from app.services.stock_paper_ledger import StockPaperError, _event, active_paper_account, reconcile_stock_paper_account
    from app.services.stock_recovery import _event as recovery_event, recovery_status

    symbol, actor, reason = symbol.strip().upper(), actor.strip(), reason.strip()
    if not actor or len(reason) < 3:
        raise StockPaperError("Accepting a split needs an actor and a reason")
    if (new_shares is None) != (old_shares is None):
        raise StockPaperError("Enter both numbers of the ratio, or neither")
    typed = None
    if new_shares is not None:
        if new_shares <= 0 or old_shares <= 0 or new_shares == old_shares:
            raise StockPaperError("The ratio needs two different numbers above zero")
        if ex_date is None or ex_date > datetime.now(ET).date():
            raise StockPaperError("Enter the day the split took effect; it cannot be in the future")
        typed = new_shares / old_shares
    reconcile_stock_paper_account(db, gateway)
    account = active_paper_account(db, for_update=True)
    waiting = next((row for row in split_review(db, account) if row["symbol"] == symbol), None)
    if waiting is None:
        db.rollback()
        raise StockPaperError(f"Alpaca's share count for {symbol} already matches the recorded trades; nothing is waiting")
    if Decimal(waiting["broker_shares"]) != broker_shares:
        db.rollback()
        raise StockPaperError(f"Alpaca now shows {waiting['broker_shares']} shares of {symbol}, not {_text(broker_shares)}; look again")
    if typed is not None:
        waiting = _review(db, account.id, symbol, Decimal(waiting["expected_shares"]), broker_shares,
                          {"cash_matches_apart_from_shares": waiting["cash_matches"]}, typed, ex_date)
    problem = None
    if not waiting["cash_matches"]:
        problem = "cash does not match either, and a split does not change cash"
    elif not waiting["explained"]:
        problem = waiting["why"]
    elif db.query(StockPaperOrder.id).filter(
            StockPaperOrder.account_id == account.id, StockPaperOrder.symbol == symbol, StockPaperOrder.side == "buy",
            StockPaperOrder.status.in_(("unknown", "submitting", "partially_filled"))).first():
        problem = f"a buy of {symbol} is still unfinished"
    elif _held_by_trial(db, account.id, symbol):
        problem = f"an approved trial still holds {symbol}, and its records cannot be restated"
    if problem:
        db.rollback()
        raise StockPaperError(f"The new share count of {symbol} cannot be accepted: {problem}")
    record = {key: waiting[key] for key in ("symbol", "ratio", "shares_before", "shares_after", "ex_date", "listed_split",
                                            "activity_ids", "part_share_lost")}
    record |= {"effective_at": midnight(date.fromisoformat(waiting["ex_date"])).isoformat(),
               "ratio_from": "person" if typed is not None else "alpaca_list", "broker_shares": str(broker_shares),
               "expected_shares": waiting["expected_shares"], "actor": actor, "reason": reason,
               "accepted_at": datetime.now(UTC).isoformat()}
    _event(db, account, ACCEPTED, "recorded", f"{symbol}: {waiting['why']}", record)
    recovery_event(db, action=ACCEPTED, status="complete", actor=actor, reason=reason, payload=record)
    write_audit_log(db, event_type="stock_recovery", action=ACCEPTED, status="complete", message=reason,
                    entity_type="stock_paper", entity_id=account.id, payload=record)
    db.commit()
    reconcile_stock_paper_account(db, gateway)
    return recovery_status(db)
