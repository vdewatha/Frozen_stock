"""Task 172: fuzz80.py, and an order the app cancels often fills first.

Half of all cancellations meet a fill: a third of those whole before the request arrives (Alpaca answers 422,
"not cancelable"), the rest after it was accepted, whole or in part. RACE=0 plays the same plans without it.
"""
import os, sys
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from random import Random

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fuzz80
from fuzz80 import OPEN, fuzz
from app.services.stock_paper_ledger import StockPaperUnavailable

RACE = float(os.environ.get("RACE", "0.5"))


class Broker(fuzz80.Broker):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.raced, self.races = set(), {}

    def _fate(self, order):
        rng = Random(f"race|{self.seed}|{order.symbol}|{order.side}|{order.type}|{order.submitted_at.isoformat()}|{order.qty}")
        if rng.random() >= RACE:
            return None
        return rng.choice(["before", "whole", "part"])

    def _race(self, order, how):
        self.raced.add(order.id)
        self.waiting.pop(order.id, None)
        size = order.remaining
        if how == "part":
            if size <= 1:
                return
            size = max(Decimal(1), (size * Decimal("0.4")).to_integral_value())
        price = Decimal(str(self._mark(order.symbol)))
        if order.limit_price:
            price = Decimal(order.limit_price)
        kind = f"{order.side} {order.type} {how}"
        self.races[kind] = self.races.get(kind, 0) + 1
        self._one(order, size, price, self.clock.now)

    def _can(self, order):
        return order is not None and order.id not in self.raced and order.status in OPEN and order.remaining > 0

    def cancel_order(self, broker_order_id):
        order = self.order_book.get(broker_order_id)
        if self._can(order) and order.status != "pending_cancel" and not self.unreachable and self._fate(order) == "before":
            self._race(order, "before")
            raise StockPaperUnavailable("simulated broker: order is not cancelable", status_code=422)
        super().cancel_order(broker_order_id)

    def _cancel(self, broker_order_id):
        order = self.order_book.get(broker_order_id)
        fate = self._fate(order) if self._can(order) else None
        if fate in {"whole", "part"}:
            self._race(order, fate)
        super()._cancel(broker_order_id)


class Run(fuzz80.Run80):
    def make_broker(self, execution):
        fuzz80.Broker = Broker
        return super().make_broker(execution)

    def _check(self, db, moment, watch):
        # A fill of this very moment is in the books after the next reading; compare from then on.
        kept, known, count = len(self.notes.violations), set(self.reported), sum(self.broker.races.values())
        super()._check(db, moment, watch)
        if count != getattr(self, "seen_races", 0):
            self.seen_races = count
            self.notes.violations[kept:] = [row for row in self.notes.violations[kept:] if row["mark"] != "books"]
            self.reported.clear()
            self.reported.update(known)  # so the same difference is told if it stays

    def _events_at_the_broker(self, moment):
        known = len(self.broker.rejections)
        super()._events_at_the_broker(moment)
        del self.broker.rejections[known:]  # what a person was refused at Alpaca is not the app's

    def _faults_at(self, moment):
        return replace(super()._faults_at(moment), cancel_delay=timedelta(seconds=self.plan["cancel_delay"]))


_plan, _play = fuzz80.make_plan, fuzz80.play
fuzz80.Run80 = Run


def make_plan(seed):
    plan, rng = _plan(seed), Random(seed * 11 + 3)
    plan["cancel_delay"] = rng.choice([0, 0, 2, 20, 360])
    # More reasons to cancel: the buttons and manual sales.
    for number in range(rng.choice([1, 2, 3])):
        plan["events"].append({"n": 200 + number, "day": rng.choice(plan["days"]), "minute": rng.choice(plan["minutes"]), "kind": "press",
                               "press": rng.choice(["flatten", "flatten", "cancel_orders", "close_one", "close_one", "reduce_one", "reduce_one"]),
                               "pick": [rng.random()]})
    plan["events"].sort(key=lambda row: (row["day"], row["minute"], row["n"]))
    return plan


def play(plan):
    seen = {}
    init = Broker.__init__

    def keep(self, *a, **k):
        seen["b"] = self
        init(self, *a, **k)

    Broker.__init__ = keep
    try:
        out = _play(plan)
    finally:
        Broker.__init__ = init
    if "b" in seen:
        out["races"] = seen["b"].races
        out["cancellations"] = seen["b"].cancellations
    return out


fuzz.play, fuzz.make_plan, fuzz80.play, fuzz80.make_plan = play, make_plan, play, make_plan

if __name__ == "__main__":
    out, first, last = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
    import json
    have = {json.loads(line)["seed"] for line in open(out)} if os.path.exists(out) else set()
    for seed in range(first, last + 1):
        if seed not in have:
            plan = make_plan(seed)
            row = {"seed": seed, "plan": plan, **play(plan)}
            fuzz.write(out, row)
            print("   ", row.get("races"), row.get("cancellations"), row.get("rejections"), row.get("trace", "")[-700:], flush=True)
