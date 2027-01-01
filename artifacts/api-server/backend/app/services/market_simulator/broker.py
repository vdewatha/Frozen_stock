"""A paper broker that lives in memory and fills from historical prices.

It implements the gateway the live ledger talks to (``account``, ``positions``,
``orders``, ``fills``, ``submit_order``, ``cancel_order``,
``order_by_client_id``) in the same shapes, so submission, reconciliation, the
cash equation and exit-leg handling are the live code.

Execution model
    * An order can first trade ``latency`` after submission.
    * Bid and ask are the known price minus/plus half the assumed spread. A
      marketable order crosses it and pays slippage, never beyond its limit.
    * Live entries are limits at the last price, so they usually rest. With
      five-minute bars a resting limit fills at its limit once a later bar
      trades through it by half a spread. Without bars it fills at once with
      ``resting_fill_probability`` and otherwise only if the day traded
      through it.
    * Stops fill at the worse of the stop and the bar's open, less spread and
      slippage. If a bar touches both stop and target, the stop is taken. In
      the bar where the entry filled, only the stop counts.
    * Random draws depend on the seed and the order's client id, not on how
      many draws came before. Two branches therefore give the same order the
      same luck, and their difference is the decision.
"""
from __future__ import annotations

import copy
import hashlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal

from app.services.stock_paper_ledger import StockPaperUnavailable

from .asof import AsOfStore, Bar, session_bounds
from .clock import SimClock

ZERO, CENT_FRACTION = Decimal("0"), Decimal("0.0001")
OPEN = {"new", "partially_filled", "pending_cancel"}


@dataclass(frozen=True)
class ExecutionAssumptions:
    """Every execution number that is assumed rather than observed."""

    half_spread_bps: float = 1.5
    slippage_bps: float = 1.0
    # Booked as a commission on every fill: what a mid-price fill hides.
    fee_bps: float = 1.0
    latency_seconds: float = 2.0
    delay_probability: float = 0.02
    delay_seconds: float = 180.0
    reject_probability: float = 0.02
    partial_fill_probability: float = 0.03
    max_participation: float = 0.01
    # 51 of the 56 most recent accepted limit entries on the paper account filled.
    resting_fill_probability: float = 0.91

    def as_dict(self) -> dict:
        return asdict(self)

    def __post_init__(self) -> None:
        for name, value in asdict(self).items():
            if value < 0 or (name.endswith("probability") and value > 1) or value != value:
                raise ValueError(f"{name}={value} is not a valid execution assumption")


@dataclass
class SimOrder:
    id: str
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    type: str
    time_in_force: str
    submitted_at: datetime
    eligible_at: datetime
    limit_price: str | None = None
    stop_price: str | None = None
    order_class: str = "simple"
    status: str = "new"
    filled: Decimal = ZERO
    paid: Decimal = ZERO
    legs: list[str] = field(default_factory=list)
    parent: str | None = None
    attempted: bool = False

    @property
    def remaining(self) -> Decimal:
        return self.qty - self.filled


def _unit(seed: int, *parts: object) -> float:
    digest = hashlib.sha256("|".join(str(part) for part in (seed, *parts)).encode()).digest()
    return int.from_bytes(digest[:8], "big") / 2**64


def _money(value: Decimal | float) -> Decimal:
    return Decimal(str(value)).quantize(CENT_FRACTION)


class SimBroker:
    supports_bracket_orders = True
    evidence_complete = True

    def __init__(self, store: AsOfStore, clock: SimClock, *, cash: Decimal, seed: int,
                 assumptions: ExecutionAssumptions = ExecutionAssumptions()):
        self.store, self.clock, self.seed, self.assumptions = store, clock, seed, assumptions
        self.cash = Decimal(cash)
        self.last_equity = Decimal(cash)
        self.holdings: dict[str, Decimal] = {}
        self.cost: dict[str, Decimal] = {}
        self.order_book: dict[str, SimOrder] = {}
        self.activity: list[dict] = []
        self.rejections: list[dict] = []
        self.marks: dict[str, Decimal] = {}
        self._advanced_to = clock.now

    def clone(self, store: AsOfStore, clock: SimClock, *, assumptions: ExecutionAssumptions | None = None) -> "SimBroker":
        twin = copy.copy(self)
        for name in ("holdings", "cost", "order_book", "activity", "rejections", "marks"):
            setattr(twin, name, copy.deepcopy(getattr(self, name)))
        twin.store, twin.clock = store, clock
        twin.assumptions = assumptions or self.assumptions
        return twin

    # ---------------------------------------------------------- gateway reads

    def _mark(self, symbol: str) -> Decimal:
        price = self.store.price(symbol, self.clock.now)
        if price is not None:
            self.marks[symbol] = _money(price)
        return self.marks[symbol]

    def equity(self) -> Decimal:
        return self.cash + sum((qty * self._mark(symbol) for symbol, qty in self.holdings.items()), ZERO)

    def account(self) -> dict:
        reserved = sum((row.remaining * Decimal(row.limit_price or "0") for row in self.order_book.values()
                        if row.side == "buy" and row.status in OPEN), ZERO)
        return {"id": "simulated-account", "status": "ACTIVE", "currency": "USD", "cash": str(self.cash),
                "buying_power": str(max(self.cash - reserved, ZERO)), "equity": str(self.equity()),
                "last_equity": str(self.last_equity)}

    def positions(self) -> list[dict]:
        rows = []
        for symbol, qty in sorted(self.holdings.items()):
            mark, cost = self._mark(symbol), self.cost[symbol]
            rows.append({"symbol": symbol, "qty": str(qty), "avg_entry_price": str((cost / qty).quantize(CENT_FRACTION)),
                         "current_price": str(mark), "market_value": str(qty * mark), "cost_basis": str(cost),
                         "unrealized_pl": str(qty * mark - cost), "updated_at": self.clock.now.isoformat()})
        return rows

    def _raw(self, order: SimOrder, nested: bool = True) -> dict:
        row = {"id": order.id, "client_order_id": order.client_order_id, "symbol": order.symbol, "side": order.side,
               "qty": str(order.qty), "filled_qty": str(order.filled), "type": order.type,
               "time_in_force": order.time_in_force, "order_class": order.order_class, "status": order.status,
               "submitted_at": order.submitted_at.isoformat(), "limit_price": order.limit_price,
               "stop_price": order.stop_price,
               "filled_avg_price": str((order.paid / order.filled).quantize(CENT_FRACTION)) if order.filled else None}
        if nested:
            row["legs"] = [self._raw(self.order_book[leg], nested=False) for leg in order.legs] or None
        return row

    def orders(self, after: datetime | None = None) -> list[dict]:
        # The app asks with nested=false: stops and targets are rows of their own, and no row names its legs.
        return [{**self._raw(order, nested=False), "legs": None} for order in self.order_book.values()]

    def fills(self, after: datetime | None = None) -> list[dict]:
        return [dict(row) for row in self.activity]

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        return next((self._raw(row) for row in self.order_book.values() if row.client_order_id == client_order_id), None)

    # --------------------------------------------------------- gateway writes

    def _draw(self, name: str, client_order_id: str) -> float:
        return _unit(self.seed, name, client_order_id)

    def _reject(self, payload: dict, reason: str, code: int):
        self.rejections.append({"at": self.clock.now.isoformat(), "symbol": payload["symbol"], "side": payload["side"],
                                "qty": payload["qty"], "reason": reason, "client_order_id": payload["client_order_id"]})
        raise StockPaperUnavailable(f"simulated broker rejection: {reason}", status_code=code)

    def submit_order(self, payload: dict) -> dict:
        now, client = self.clock.now, payload["client_order_id"]
        bounds = session_bounds(now.date())
        if any(row.client_order_id == client for row in self.order_book.values()):
            self._reject(payload, "client order id is not unique", 422)
        if bounds is None or not bounds[0] <= now < bounds[1]:
            self._reject(payload, "market is closed", 403)
        qty, limit = Decimal(payload["qty"]), payload.get("limit_price")
        if qty <= 0:
            self._reject(payload, "quantity must be positive", 422)
        if self._draw("reject", client) < self.assumptions.reject_probability:
            self._reject(payload, "random rejection from the execution assumptions", 422)
        if payload["side"] == "sell":
            committed = {}
            for row in self.order_book.values():
                if row.side == "sell" and row.symbol == payload["symbol"] and row.status in OPEN:
                    group = row.parent or row.id  # a stop and target of one entry share the same shares
                    committed[group] = max(committed.get(group, ZERO), row.remaining)
            if qty + sum(committed.values(), ZERO) > self.holdings.get(payload["symbol"], ZERO):
                self._reject(payload, "insufficient quantity available", 403)
        else:
            price = Decimal(limit) if limit else self._mark(payload["symbol"])
            if qty * price > Decimal(self.account()["buying_power"]):
                self._reject(payload, "insufficient buying power", 403)
        wait = self.assumptions.latency_seconds
        if self._draw("delay", client) < self.assumptions.delay_probability:
            wait += self.assumptions.delay_seconds
        order = SimOrder(id=f"sim-{len(self.order_book) + 1:06d}", client_order_id=client, symbol=payload["symbol"],
                         side=payload["side"], qty=qty, type=payload["type"], time_in_force=payload["time_in_force"],
                         limit_price=limit, order_class=payload.get("order_class") or "simple",
                         submitted_at=now, eligible_at=now + timedelta(seconds=wait))
        self.order_book[order.id] = order
        for key, kind, field_name in (("take_profit", "limit", "limit_price"), ("stop_loss", "stop", "stop_price")):
            if payload.get(key):
                leg = SimOrder(id=f"sim-{len(self.order_book) + 1:06d}", client_order_id=f"{order.id}-{key}",
                               symbol=order.symbol, side="sell", qty=qty, type=kind, time_in_force=order.time_in_force,
                               order_class=order.order_class, status="held", parent=order.id, submitted_at=now,
                               eligible_at=order.eligible_at, **{field_name: payload[key][field_name]})
                self.order_book[leg.id] = leg
                order.legs.append(leg.id)
        return self._raw(order)

    def cancel_order(self, broker_order_id: str) -> None:
        order = self.order_book.get(broker_order_id)
        if order is None or order.status not in OPEN | {"held"}:
            return
        order.status = "canceled"
        family = self.order_book[order.parent].legs if order.parent else order.legs
        if order.parent:
            for leg in family:  # cancelling one side of an OCO pair cancels both
                if self.order_book[leg].status in OPEN | {"held"}:
                    self.order_book[leg].status = "canceled"
        elif order.filled == 0:
            for leg in family:
                self.order_book[leg].status = "canceled"
        else:
            self._activate_legs(order, order.eligible_at)

    # -------------------------------------------------------------- execution

    def _activate_legs(self, parent: SimOrder, at: datetime) -> None:
        for leg_id in parent.legs:
            leg = self.order_book[leg_id]
            if leg.status == "held":
                leg.qty, leg.status, leg.eligible_at = parent.filled, "new", at

    def _fill(self, order: SimOrder, qty: Decimal, price: Decimal, at: datetime) -> None:
        # Whole cents, as the tape prints them; it also keeps the cash equation exact.
        price = Decimal(price).quantize(Decimal("0.01") if price >= 1 else CENT_FRACTION)
        fee = _money(qty * price * Decimal(str(self.assumptions.fee_bps)) / 10000)
        if order.side == "buy":
            self.cash -= qty * price + fee
            self.holdings[order.symbol] = self.holdings.get(order.symbol, ZERO) + qty
            self.cost[order.symbol] = self.cost.get(order.symbol, ZERO) + qty * price
        else:
            held = self.holdings[order.symbol]
            if qty > held:
                raise AssertionError(f"Simulated sell of {qty} {order.symbol} with {held} held")
            self.cash += qty * price - fee
            self.cost[order.symbol] -= self.cost[order.symbol] * qty / held
            self.holdings[order.symbol] = held - qty
            if self.holdings[order.symbol] == 0:
                del self.holdings[order.symbol], self.cost[order.symbol]
        order.filled += qty
        order.paid += qty * price
        order.status = "filled" if order.remaining == 0 else "partially_filled"
        self.activity.append({"id": f"{at.strftime('%Y%m%d%H%M%S')}::{len(self.activity) + 1:06d}",
                              "activity_type": "FILL", "transaction_time": at.isoformat(), "symbol": order.symbol,
                              "side": order.side, "qty": str(qty), "price": str(price), "order_id": order.id,
                              "commission": str(fee)})
        if order.parent and order.status == "filled":
            for leg_id in self.order_book[order.parent].legs:
                if leg_id != order.id and self.order_book[leg_id].status in OPEN | {"held"}:
                    self.order_book[leg_id].status = "canceled"
        elif order.legs and order.status == "filled":
            self._activate_legs(order, at)

    def _fill_quantity(self, order: SimOrder, at: datetime) -> Decimal:
        """How much trades now: the rest, a seeded part of it, or the volume cap."""
        qty = order.remaining
        if order.filled == 0 and self._draw("partial", order.client_order_id) < self.assumptions.partial_fill_probability:
            share = 0.2 + 0.6 * self._draw("partial-size", order.client_order_id)
            qty = qty * Decimal(str(round(share, 4)))
        # A 78th of the usual day's volume stands in for one five-minute bar.
        cap = Decimal(str(self.store.usual_volume(order.symbol, min(at, self.clock.now)) / 78
                          * self.assumptions.max_participation))
        whole = order.qty == order.qty.to_integral_value()
        qty = min(qty, cap) if cap > 0 else qty
        qty = qty.quantize(Decimal("1") if whole else Decimal("0.000001"), rounding=ROUND_DOWN)
        return min(max(qty, Decimal("1") if whole else Decimal("0.000001")), order.remaining)

    def _attempt(self, order: SimOrder, at: datetime) -> None:
        """First chance to trade, against the quote at ``at``."""
        order.attempted = True
        price = self.store.price(order.symbol, at)
        if price is None:
            return
        spread = Decimal(str(self.assumptions.half_spread_bps)) / 10000
        slip = Decimal(str(self.assumptions.slippage_bps)) / 10000
        mid, sign = Decimal(str(price)), 1 if order.side == "buy" else -1
        quote, taken = mid * (1 + sign * spread), mid * (1 + sign * (spread + slip))
        limit = Decimal(order.limit_price) if order.limit_price else None
        if limit is None or (quote - limit) * sign <= 0:
            fill = taken if limit is None else (min(taken, limit) if sign > 0 else max(taken, limit))
            self._fill(order, self._fill_quantity(order, at), fill, at)
        elif (not self.store.has_path(order.symbol, at.date()) and (mid - limit) * sign <= 0
              and self._draw("rest", order.client_order_id) < self.assumptions.resting_fill_probability):
            self._fill(order, self._fill_quantity(order, at), limit, at)

    def _on_bar(self, order: SimOrder, bar: Bar) -> None:
        """Resolve a resting order against a completed bar."""
        spread = Decimal(str(self.assumptions.half_spread_bps)) / 10000
        slip = Decimal(str(self.assumptions.slippage_bps)) / 10000
        opened, high, low = (Decimal(str(value)) for value in (bar.open, bar.high, bar.low))
        inside = order.eligible_at > bar.start  # part of the bar came before the order
        at = bar.end - timedelta(seconds=1)
        if at < order.eligible_at:
            return
        if order.type == "stop":
            stop = Decimal(order.stop_price)
            if low <= stop:
                self._fill(order, order.remaining, (stop if inside else min(stop, opened)) * (1 - spread - slip), at)
            return
        limit = Decimal(order.limit_price) if order.limit_price else None
        if limit is None:
            self._fill(order, order.remaining, opened * (1 + (spread + slip) * (1 if order.side == "buy" else -1)), at)
        elif inside and (order.parent or not bar.coarse):
            return
        elif order.side == "buy" and low * (1 + spread) <= limit:
            self._fill(order, order.remaining, limit if inside else min(limit, opened * (1 + spread)), at)
        elif order.side == "sell" and high * (1 - spread) >= limit:
            self._fill(order, order.remaining, limit if inside else max(limit, opened * (1 - spread)), at)

    def advance(self) -> None:
        """Play the market from the last call up to the clock."""
        start, now = self._advanced_to, self.clock.now
        bounds = session_bounds(now.date())
        symbols = sorted({row.symbol for row in self.order_book.values() if row.status in OPEN | {"held"}})
        events: list[tuple] = []
        for symbol in symbols:
            if bounds and start < bounds[0] <= now:
                opened = self.store.session_open(symbol, bounds[0].date(), now)
                if opened is not None:
                    # The opening print: gaps through a stop fill here, not later.
                    events.append((bounds[0] + timedelta(seconds=1), 0, symbol, Bar(
                        bounds[0], bounds[0] + timedelta(seconds=2), opened, opened, opened, opened, 0.0)))
            events += [(bar.end, 2, symbol, bar) for bar in self.store.completed_bars(symbol, start, now)]
        for order in self.order_book.values():
            if order.status == "new" and not order.attempted and not order.parent and order.eligible_at <= now:
                events.append((max(order.eligible_at, start), 1, order.id, None))
        for at, kind, key, bar in sorted(events, key=lambda item: item[:3]):
            if kind == 1:
                if self.order_book[key].status in OPEN:
                    self._attempt(self.order_book[key], at)
                continue
            # Stops before targets, so an ambiguous bar takes the loss.
            resting = [row for row in self.order_book.values() if row.symbol == key]
            for order in sorted(resting, key=lambda row: (row.type != "stop", row.id)):
                if order.status in OPEN and (order.parent or order.attempted):
                    self._on_bar(order, bar)
            # An entry filled in this bar may have been stopped in it too.
            for order in resting:
                if order.type == "stop" and order.status in OPEN and order.eligible_at > bar.start:
                    self._on_bar(order, bar)
        self._advanced_to = now

    def end_session(self) -> None:
        """Expire day orders and set the close that the next day's P&L starts from."""
        for order in self.order_book.values():
            if order.status in OPEN and order.time_in_force == "day":
                order.status = "canceled" if order.filled else "expired"
        self.last_equity = self.equity()
