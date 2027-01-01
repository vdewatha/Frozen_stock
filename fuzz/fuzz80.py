"""Task 80: fuzz.py plus what the paper account really did.

* 41% of orders, stops too, fill in 2 to 7 pieces over up to 25 minutes, each at the price of its moment;
  whole shares in every piece but one. A pair's other half shrinks with each piece.
* A person trades at the broker, outside the app.
* Nights: every sale is followed by fees listed at 03:00 New York time and charged 15 to 90 minutes later.

fuzz80.py run OUT FIRST LAST | replay LINES OUT | shrink LINES SEED OUT
"""
import json, os, sys, uuid
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from random import Random

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fuzz
from fuzz import CENT, LAST, OPEN, SLOW_BOOK_SYMBOL, FuzzRun, at, session_bounds
from app.services.market_simulator.crisis_broker import CrisisBroker

HAND = ["hand_buy", "hand_buy_waits", "hand_sell_part", "hand_sell_all", "hand_cancel_stop"]
plain_plan = fuzz.make_plan
from app.services.stock_paper_ledger import reconcile_stock_paper_account as REAL_RECONCILE


def make_plan(seed):
    plan, rng = plain_plan(seed), Random(seed * 7 + 1)
    # The scripted "40% a go" is replaced by the real pattern.
    plan["slow"], plan["pieces"], plan["fees"] = False, 0.41, rng.random() < 0.85
    plan["events"] = [e for e in plan["events"] if e["kind"] != "parts"]
    for number in range(rng.choice([0, 0, 1, 1, 2, 3])):
        plan["events"].append({"n": 100 + number, "day": rng.choice(plan["days"]), "minute": rng.choice(plan["minutes"]),
                               "kind": rng.choice(HAND), "pick": [rng.random()], "size": rng.random()})
    plan["events"].sort(key=lambda row: (row["day"], row["minute"], row["n"]))
    return plan


class Broker(CrisisBroker):
    def __init__(self, *args, pieces=0.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.pieces, self.waiting, self.split_orders, self.split_stops = pieces, {}, 0, 0

    def _plan_pieces(self, order, at_):
        rng = Random(f"{self.seed}|{order.symbol}|{order.side}|{order.type}|{order.submitted_at.isoformat()}|{order.qty}")
        if rng.random() >= self.pieces:
            return None
        whole, part = int(order.remaining), order.remaining - int(order.remaining)
        count = min(rng.choice([2, 2, 2, 2, 3, 3, 4, 5, 7]), whole + (1 if part else 0))
        if count < 2:
            return None
        ways = count - 1 if part else count
        cuts = sorted(rng.sample(range(1, whole), ways - 1)) if whole > 1 and ways > 1 else []
        sizes = [Decimal(b - a) for a, b in zip([0, *cuts], [*cuts, whole])] if whole else []
        if part:
            sizes.insert(rng.randrange(len(sizes) + 1), part)
        quick, when, out = rng.random() < 0.5, at_, []
        for size in sizes:
            out.append((size, when))
            when += timedelta(seconds=rng.choice([0, 1, 2, 20]) if quick else rng.choice([5, 60, 240, 480]))
        return out

    def _fill(self, order, qty, price, at_):
        if order.id in self.waiting:
            return  # its other pieces are on their way
        plan = self._plan_pieces(order, at_) if order.filled == 0 else None
        if plan is None:
            return self._one(order, order.remaining if order.filled == 0 else min(qty, order.remaining), price, at_)
        self.split_orders += 1
        self.split_stops += order.type == "stop"
        self._one(order, plan[0][0], price, at_)
        if len(plan) > 1:
            self.waiting[order.id] = plan[1:]
            self._pieces_due()

    def _one(self, order, qty, price, at_):
        twins = [self.order_book[leg] for leg in self.order_book[order.parent].legs if leg != order.id] if order.parent else []
        family = self.order_book[order.parent] if order.parent else None
        if family is not None and family.order_class == "oco" and family.side == "sell":
            twins.append(family)
        elif order.order_class == "oco" and order.side == "sell" and not order.parent:
            twins = [self.order_book[leg] for leg in order.legs]
        super()._fill(order, qty, price, at_)
        if order.status != "filled":
            for twin in twins:
                if twin.status in OPEN and twin.remaining > order.remaining:
                    twin.qty = twin.filled + order.remaining

    def _pieces_due(self):
        for key in list(self.waiting):
            order, left = self.order_book[key], self.waiting[key]
            while left and left[0][1] <= self.clock.now and order.status in OPEN:
                size, when = left.pop(0)
                price = Decimal(str(self.store.price(order.symbol, when) or self._mark(order.symbol)))
                if order.limit_price:
                    limit = Decimal(order.limit_price)
                    price = min(price, limit) if order.side == "buy" else max(price, limit)
                self._one(order, min(size, order.remaining), price, when)
            if not left or order.status not in OPEN:
                del self.waiting[key]

    def advance(self):
        super().advance()
        self._pieces_due()

    def end_session(self):
        for left in self.waiting.values():
            left[:] = [(size, min(when, self.clock.now)) for size, when in left]
        self._pieces_due()
        super().end_session()


class Run80(FuzzRun):
    def make_broker(self, execution):
        self.hand, self.fee_days, self.nights = [], 0, 0
        # A flatten reads the broker twice. On a clock that stands still both reads carry the same time, which the
        # database refuses; real reads are a second apart.
        from app.services import stock_recovery
        def reading(*args, _real=REAL_RECONCILE, **kwargs):
            self.clock.advance_to(self.clock.now + timedelta(seconds=1))
            return _real(*args, **kwargs)
        stock_recovery.reconcile_stock_paper_account = reading
        return Broker(self.store, self.clock, cash=self.config.starting_cash, seed=self.seed, assumptions=execution,
                      faults=self._faults(), on_submit=self._submitted, pieces=self.plan["pieces"])

    def _slow_book_buy(self, *args, **kwargs):
        # Part of the set-up, not of the app: here a random refusal ended the whole sequence.
        rate, self.broker.assumptions = self.broker.assumptions, replace(self.broker.assumptions, reject_probability=0.0)
        try:
            return super()._slow_book_buy(*args, **kwargs)
        finally:
            self.broker.assumptions = rate

    # a person at the broker's own screen
    def _events_at_the_broker(self, moment):
        super()._events_at_the_broker(moment)
        for e in self.extra:
            if not e["kind"].startswith("hand_"):
                continue
            held = sorted(s for s in self.broker.holdings if s != SLOW_BOOK_SYMBOL)
            if e["kind"] == "hand_cancel_stop":
                wanted = self._pick(e)
                for row in list(self.broker.order_book.values()):
                    if row.side == "sell" and row.type == "stop" and row.status in OPEN and row.symbol in wanted:
                        CrisisBroker._end(self.broker, self.broker.order_book[row.parent] if row.parent else row, "canceled")
                self.hand.append(f"{e['kind']} {wanted}")
                continue
            symbol = (held or fuzz.SYMBOLS)[int(e["pick"][0] * len(held or fuzz.SYMBOLS))]
            price = Decimal(str(self.store.price(symbol, self.clock.now)))
            order = {"client_order_id": str(uuid.UUID(int=Random(f"{self.seed}{e['n']}").getrandbits(128))), "symbol": symbol,
                     "side": "buy", "type": "market", "time_in_force": "day", "qty": str(1 + int(e["size"] * 20))}
            if e["kind"] == "hand_buy_waits":
                order |= {"type": "limit", "limit_price": str((price * Decimal("0.97")).quantize(CENT))}
            if e["kind"].startswith("hand_sell"):
                if not held:
                    continue
                free = self.broker.holdings[symbol]
                for row in list(self.broker.order_book.values()):  # the broker asks to cancel the stop first
                    if row.side == "sell" and row.symbol == symbol and row.status in OPEN:
                        CrisisBroker._end(self.broker, self.broker.order_book[row.parent] if row.parent else row, "canceled")
                order |= {"side": "sell", "qty": str(free if e["kind"] == "hand_sell_all" else max(1, int(free * Decimal(str(e["size"])))) if free >= 1 else free)}
            hook, self.broker.on_submit = self.broker.on_submit, None
            try:
                self.broker.submit_order(order)
                self.hand.append(f"{e['kind']} {order['qty']} {symbol}")
            except Exception as exc:
                self.hand.append(f"{e['kind']} {symbol}: refused, {exc}"[:120])
            finally:
                self.broker.on_submit = hook

    # the night: the app looks at the account every few minutes, the trading jobs rest
    def _before_the_open(self, moment):
        from app.services.auto_revalidation import run_auto_revalidation
        from app.services.stock_monitoring import run_stock_monitoring
        from app.services.stock_paper_ledger import reconcile_stock_paper_account
        from app.services.stock_recovery import attempt_explained_halt_auto_resume, run_stock_watchdog

        day = moment.date()
        before = [d for d in self.sessions if d < day]
        if before and day > min(self.watched) and self.plan["fees"]:
            sold = {row["order_id"] for row in self.broker.activity
                    if row["side"] == "sell" and datetime.fromisoformat(row["transaction_time"]).date() == before[-1]}
            listed = at(day, "03:00")
            rng = Random(f"{self.seed}{day}")
            charged = listed + timedelta(minutes=rng.choice([15, 30, 60, 90]))
            fees = [Decimal("0.01")] * bool(sold) + [Decimal(rng.choice(["0.01", "0.02", "0.04"]))] * bool(sold)
            self.fee_days += bool(fees)
            times = [listed - timedelta(minutes=5), listed + timedelta(minutes=2), listed + timedelta(minutes=12), charged + timedelta(minutes=2),
                     charged + timedelta(minutes=40), charged + timedelta(minutes=80)]
            done_list = done_charge = False
            for when in times:
                self.clock.advance_to(when)
                self.broker.advance()
                if not done_list and when >= listed:
                    done_list = True
                    for n, fee in enumerate(fees):
                        self.broker.dividends.append({"id": f"{day:%Y%m%d}000000000::fee-{n}", "date": before[-1].isoformat(), "net_amount": str(-fee),
                                                      "status": "executed", "activity_type": "FEE", "description": ["CAT fee", "REG fee"][n]})
                if not done_charge and when >= charged:
                    done_charge = True
                    self.broker.other_cash -= sum(fees, Decimal(0))
                self.nights += 1
                with self.session() as db:
                    for name, work in (("night reconcile", lambda: reconcile_stock_paper_account(db, self.broker)), ("night monitoring", lambda: run_stock_monitoring(db)),
                                       ("night watchdog", lambda: run_stock_watchdog(db)), ("night resume", lambda: attempt_explained_halt_auto_resume(db)),
                                       ("night revalidation", lambda: run_auto_revalidation(db))):
                        self._job(db, name, work)
                    db.expire_all()
                    state = self._state(db)
                    if state["reconciled"] and fees and when not in (times[1], times[2]):
                        self._check_books(db, when, state)
        super()._before_the_open(moment)


def play(plan):
    fuzz.FuzzRun = Run80
    holder, init = {}, Run80.__init__

    def keep(self, *args):
        holder["run"] = self
        init(self, *args)

    Run80.__init__ = keep
    try:
        out = plain_play(plan)
    finally:
        Run80.__init__ = init
    run = holder.get("run")
    if run is not None:
        out |= {"hand": getattr(run, "hand", []), "fee_days": getattr(run, "fee_days", 0), "split": [run.broker.split_orders, run.broker.split_stops]}
    return out


plain_play = fuzz.play
fuzz.play, fuzz.make_plan, fuzz.small_jobs = play, make_plan, lambda: None

if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "run":
        out, first, last = sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
        have = {json.loads(line)["seed"] for line in open(out)} if os.path.exists(out) else set()
        for seed in range(first, last + 1):
            if seed not in have:
                plan = make_plan(seed)
                fuzz.write(out, {"seed": seed, "plan": plan, **play(plan)})
    elif mode == "replay":
        for line in open(sys.argv[2]):
            row = json.loads(line)
            fuzz.write(sys.argv[3], {"seed": row["seed"], "plan": row["plan"], **play(row["plan"])})
    elif mode == "shrink":
        row = next(json.loads(line) for line in open(sys.argv[2]) if json.loads(line)["seed"] == int(sys.argv[3]))
        for wanted in sorted(fuzz.keys(row)):
            plan, tries = fuzz.shrink(row["plan"], wanted)
            fuzz.write(sys.argv[4], {"seed": row["seed"], "wanted": wanted, "tries": tries, "plan": plan, **play(plan)})
