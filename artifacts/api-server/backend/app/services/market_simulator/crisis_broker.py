"""The simulated broker with the behaviour that matters in a crisis.

Added to ``SimBroker``: unreachable for a while; an order whose reply is lost;
fills that reach the activity feed late; cash settled to the cent per order;
a wrong price reported with a holding; event-stream labels merged in by the
app's own code; protective orders sent on their own (OCO and stop), which the
app uses to put back missing stops.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, ROUND_UP, Decimal

from app.services.stock_paper_ledger import AlpacaPaperClient, StockPaperUnavailable

from .broker import OPEN, ZERO, SimBroker, SimOrder

UNREACHABLE = "Alpaca paper broker is unavailable or returned invalid data"  # the live client's own text
CENT = Decimal("0.01")
# Taken before a replay blocks the class: the merge itself needs no network.
_merge_history = AlpacaPaperClient._activity_history


@dataclass(frozen=True)
class BrokerFaults:
    outage: tuple[datetime, datetime] | None = None
    lost_replies: tuple[datetime, datetime] | None = None
    activity_delay: timedelta = timedelta(0)
    stream_down: tuple[tuple[datetime, datetime], ...] = ()
    # The largest part of an entry or app-side sell that trades at once. Stops fill whole.
    largest_part: Decimal | None = None
    # The price reported with a holding is off by this factor; the market itself is not.
    wrong_price: tuple[datetime, datetime] | None = None
    wrong_factor: Decimal = Decimal(1)
    wrong_symbols: tuple[str, ...] = ()
    # Answers, but refuses every order.
    refuses: tuple[datetime, datetime] | None = None
    clock_error: timedelta = timedelta(0)
    # Nothing in these stocks trades in this window.
    halted: tuple[datetime, datetime] | None = None
    halted_symbols: tuple[str, ...] = ()
    # How long a cancellation stays "pending_cancel". The order can still fill until it ends.
    cancel_delay: timedelta = timedelta(0)


def _inside(window, moment: datetime) -> bool:
    return window is not None and window[0] <= moment < window[1]


class CrisisBroker(SimBroker):
    def __init__(self, *args, faults: BrokerFaults = BrokerFaults(), on_submit=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.faults, self.on_submit = faults, on_submit
        self.filled_at: dict[str, datetime] = {}
        self.lost: list[dict] = []
        self.unanswered = 0
        self.stream_failures = 0
        self.seen_labels: set[str] = set()
        self.refused = 0
        self.ending: dict[str, datetime] = {}
        self.cancellations = self.filled_while_ending = 0
        self.dividends: list[dict] = []
        self.other_cash = ZERO

    # ------------------------------------------------------------- reads

    @property
    def unreachable(self) -> bool:
        return _inside(self.faults.outage, self.clock.now)

    def _answer(self) -> None:
        self._end_cancellations()
        if self.unreachable:
            self.unanswered += 1
            raise StockPaperUnavailable(UNREACHABLE)

    def _settled_cash(self) -> Decimal:
        """Alpaca settles each order to the cent; the fills keep every decimal."""
        gross: dict[str, Decimal] = {}
        for row in self.activity:
            sign = -1 if row["side"] == "buy" else 1
            gross[row["order_id"]] = gross.get(row["order_id"], ZERO) + sign * Decimal(row["qty"]) * Decimal(row["price"])
        return self.cash + self.other_cash + sum((value.quantize(CENT, rounding=ROUND_HALF_EVEN) - value for value in gross.values()), ZERO)

    def account(self) -> dict:
        self._answer()
        return super().account() | {"cash": str(self._settled_cash())}

    def committed(self, symbol: str) -> Decimal:
        groups: dict[str, Decimal] = {}
        for row in self.order_book.values():
            if row.side == "sell" and row.symbol == symbol and row.status in OPEN:
                key = row.parent or row.id
                groups[key] = max(groups.get(key, ZERO), row.remaining)
        return sum(groups.values(), ZERO)

    def positions(self) -> list[dict]:
        self._answer()
        rows = [row | {"qty_available": str(Decimal(row["qty"]) - self.committed(row["symbol"]))}
                for row in super().positions()]
        if _inside(self.faults.wrong_price, self.clock.now):
            for row in rows:
                if row["symbol"] in self.faults.wrong_symbols:
                    row["current_price"] = str(Decimal(row["current_price"]) * self.faults.wrong_factor)
        return [row | {"updated_at": self._told(row["updated_at"])} for row in rows]

    @property
    def refusing(self) -> bool:
        return _inside(self.faults.refuses, self.clock.now)

    def _told(self, stamp: str) -> str:
        """A time as the broker's own clock has it."""
        return (datetime.fromisoformat(stamp) + self.faults.clock_error).isoformat()

    def _raw(self, order: SimOrder, nested: bool = True) -> dict:
        row = super()._raw(order, nested)
        if order.id in self.filled_at:
            row["filled_at"] = self._told(self.filled_at[order.id].isoformat())
        return row | {"submitted_at": self._told(row["submitted_at"])}

    def orders(self, after=None) -> list[dict]:
        self._answer()
        return super().orders(after)

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        self._answer()
        return super().order_by_client_id(client_order_id)

    def _posted(self) -> list[dict]:
        return [row for row in self.activity
                if datetime.fromisoformat(row["transaction_time"]) + self.faults.activity_delay <= self.clock.now]

    def unposted(self) -> int:
        return len(self.activity) - len(self._posted())

    # The three names the live ``_activity_history`` calls on its client.
    _sse_activity_to_legacy = staticmethod(AlpacaPaperClient._sse_activity_to_legacy)

    def _activity_pages(self, _params) -> list[dict]:
        # Alpaca reports no commission on paper fills.
        fills = [{key: value for key, value in row.items() if key != "commission"} for row in self._posted()]
        return [row | {"transaction_time": self._told(row["transaction_time"])} for row in fills] + self.dividends

    def _activity_sse(self) -> list[dict]:
        if any(_inside(window, self.clock.now) for window in self.faults.stream_down):
            self.stream_failures += 1
            raise StockPaperUnavailable("Alpaca paper activity stream is unavailable or invalid")
        rows = []
        for row in (row | {"transaction_time": self._told(row["transaction_time"])} for row in self._posted()):
            sign = -1 if row["side"] == "buy" else 1
            rows.append({"ref_id": row["id"].split("::")[-1], "event_id": f"event-{row['id']}", "activity_type": "TRD",
                         "at": row["transaction_time"], "executed_at": row["transaction_time"], "qty": row["qty"],
                         "price": row["price"], "net_amount": str(sign * Decimal(row["qty"]) * Decimal(row["price"])),
                         "details": {"symbol": row["symbol"], "side": row["side"], "order_id": row["order_id"]}})
            self.seen_labels.add(row["id"])
        return rows

    def fills(self, after=None) -> list[dict]:
        self._answer()
        return _merge_history(self)

    # ------------------------------------------------------------ writes

    def submit_order(self, payload: dict) -> dict:
        self._answer()
        if self.on_submit is not None:
            self.on_submit(payload)
        if self.refusing:
            self.refused += 1
            self._reject(payload, "the broker refuses every order", 403)
        lost = None
        if _inside(self.faults.lost_replies, self.clock.now):
            draw = self._draw("lost", payload["client_order_id"])
            lost = "accepted" if draw < 1 / 3 else "never arrived" if draw < 2 / 3 else None
        if lost == "never arrived":
            self._lose(payload, lost)
        raw = self._accept(payload)
        if lost:
            self._lose(payload, lost)
        return raw

    def _lose(self, payload: dict, how: str):
        self.lost.append({"at": self.clock.now.isoformat(), "symbol": payload["symbol"], "side": payload["side"],
                          "what": how})
        raise StockPaperUnavailable(UNREACHABLE)

    def _accept(self, payload: dict) -> dict:
        stop = (payload.get("stop_loss") or {}).get("stop_price") or payload.get("stop_price")
        if payload["side"] == "sell" and stop and Decimal(stop) >= self._mark(payload["symbol"]):
            self._reject(payload, "stop price is not below the market", 422)
        opposite = "buy" if payload["side"] == "sell" else "sell"
        if any(row.side == opposite and row.symbol == payload["symbol"] and row.status in OPEN for row in self.order_book.values()):
            self._reject(payload, "opposite side order exists", 403)  # Alpaca: "potential wash trade detected"
        if payload.get("order_class") == "oco":
            # One order for the target, one for the stop, both working, one share count.
            plain = {key: value for key, value in payload.items() if key != "take_profit"}
            root = self.order_book[super().submit_order(plain | {"limit_price": payload["take_profit"]["limit_price"]})["id"]]
            for leg in root.legs:
                self.order_book[leg].status = "new"
            return self._raw(root)
        raw = super().submit_order(payload)
        if payload["type"] == "stop":
            order = self.order_book[raw["id"]]
            order.stop_price, order.attempted = payload["stop_price"], True  # it waits for its price
            return self._raw(order)
        return raw

    def cancel_order(self, broker_order_id: str) -> None:
        self._answer()
        order = self.order_book.get(broker_order_id)
        self.cancellations += 1
        if self.faults.cancel_delay:
            if order is None or order.status not in (OPEN | {"held"}) - {"pending_cancel"}:
                raise StockPaperUnavailable("simulated broker: order is not cancelable", status_code=422)
            self.ending[broker_order_id] = self.clock.now + self.faults.cancel_delay
            for row in self._ends_with(order):
                if row.status in OPEN:
                    row.status = "pending_cancel"
            return
        self._cancel(broker_order_id)

    def _ends_with(self, order: SimOrder) -> tuple[SimOrder, ...]:
        family = self.order_book[order.parent] if order.parent else order
        if family.order_class == "oco" and family.side == "sell":
            return (family, *(self.order_book[leg] for leg in family.legs))
        return tuple(self.order_book[leg] for leg in family.legs) if order.parent else (order,)

    def _end_cancellations(self) -> None:
        for order_id in [key for key, moment in self.ending.items() if moment <= self.clock.now]:
            del self.ending[order_id]
            self._cancel(order_id)

    def advance(self) -> None:
        super().advance()
        self._end_cancellations()

    def _cancel(self, broker_order_id: str) -> None:
        order = self.order_book.get(broker_order_id)
        if order is None or order.status not in OPEN | {"held"}:
            return
        family = self.order_book[order.parent] if order.parent else order
        if family.order_class == "oco" and family.side == "sell":
            self._end(family, "canceled")
        elif not order.parent and order.filled:
            self._end(order, "canceled")  # Alpaca drops the held exits with the rest of the entry
        else:
            super().cancel_order(broker_order_id)

    def _end(self, root: SimOrder, status: str) -> None:
        for row in (root, *(self.order_book[leg] for leg in root.legs)):
            if row.status in OPEN | {"held"}:
                row.status = status

    def _fill(self, order: SimOrder, qty: Decimal, price: Decimal, at: datetime) -> None:
        if self.faults.largest_part and not order.parent and order.order_class != "oco" and order.type != "stop":
            if order.qty == order.qty.to_integral_value():
                qty = min(qty, max(Decimal(1), (order.qty * self.faults.largest_part).to_integral_value(ROUND_UP)))
        ending = order.status == "pending_cancel"
        super()._fill(order, qty, price, at)
        if ending:
            self.filled_while_ending += 1
            if order.status == "partially_filled":
                order.status = "pending_cancel"
        self.filled_at[order.id] = at
        family = self.order_book[order.parent] if order.parent else order
        if order.status == "filled" and family.order_class == "oco" and family.side == "sell":
            self._end(family, "canceled")

    def _attempt(self, order: SimOrder, at: datetime) -> None:
        if order.symbol not in self.faults.halted_symbols or not _inside(self.faults.halted, at):
            super()._attempt(order, at)

    def corporate_action(self, action: dict, symbols: tuple[str, ...], day: str) -> int:
        """What the paper broker does before the open. Returns the stocks touched.

        A dividend is paid. A split changes nothing here: users of Alpaca paper
        accounts report that shares, cost and resting orders stay as they were.
        """
        touched = [symbol for symbol in symbols if self.holdings.get(symbol)]
        for symbol in touched if action["kind"] == "dividend" else ():
            held, price = self.holdings[symbol], Decimal(str(self.store.price(symbol, self.clock.now)))
            paid = (held * price * Decimal(str(action["size"]))).quantize(CENT)
            self.other_cash += paid
            self.dividends.append({"id": f"{day.replace('-', '')}000000000::{symbol}", "date": day, "symbol": symbol,
                                   "qty": str(held), "net_amount": str(paid), "status": "executed", "activity_type": "DIV"})
        return len(touched)

    def equity(self) -> Decimal:
        return super().equity() + self.other_cash

    def drop_stops(self) -> int:
        """The broker ends every resting protective order, as it may around a corporate action."""
        dropped = 0
        for row in list(self.order_book.values()):
            if row.side == "sell" and row.type == "stop" and row.status in OPEN:
                self._end(self.order_book[row.parent] if row.parent else row, "canceled")
                dropped += 1
        return dropped

    # ---------------------------------------------------------- questions

    def protected(self, symbol: str) -> Decimal:
        """Shares with a resting stop, or already being sold by an order that is not a stop's twin."""
        shares = ZERO
        for row in self.order_book.values():
            if row.symbol != symbol or row.side != "sell" or row.status not in OPEN:
                continue
            if row.type == "stop" or (row.order_class == "simple" and not row.parent):
                shares += row.remaining
        return shares
