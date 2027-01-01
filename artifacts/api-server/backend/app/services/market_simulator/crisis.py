"""Crash, outage and bad-data scenarios: does the paper bot survive them?

The scenarios, their numbers and their pass marks are fixed in
``crisis_rules.json``; its hash is pinned below. A run goes through the live
trading cycle, ledger and reconciliation like every replay here, and also
through the live jobs that decide halts and stops: missing-stop repair,
monitoring, watchdog, automatic resume and automatic revalidation.

This is a survival and operations test on invented prices. It says nothing
about profit and must not be used to choose or tune a trading rule.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Callable

from .asof import DAILY_PUBLICATION_LAG, session_bounds
from .broker import OPEN, ZERO, ExecutionAssumptions
from .crisis_broker import BrokerFaults, CrisisBroker
from .crisis_market import SLOW_BOOK_SYMBOL, CrisisFeed, after_event, at, make_market
from .engine import SimulationConfig, SimulationError, _Run, check_accounting, replay

RULES_FILE = Path(__file__).with_name("crisis_rules.json")
RULES_SHA256 = "59af639c11f7b9c05d9914bd1654a3bee681a01946f5bb82c913b92284f01175"
TRADABLE = {"armed", "resumable"}
# Risk checks whose halts the app leaves to a person on purpose.
PERSON_ONLY = {"risk.exposure", "risk.concentration", "risk.turnover", "risk.volatility", "execution.fill_divergence"}


def load_rules() -> dict:
    text = RULES_FILE.read_bytes()
    found = hashlib.sha256(text).hexdigest()
    if found != RULES_SHA256:
        raise SimulationError(f"The scenario list changed after it was fixed: {found}")
    return json.loads(text)


@dataclass
class Break:
    """A deliberate fault in the bot or the harness that a mark must catch."""

    name: str
    text: str
    mark: str
    scenario: str
    install: Callable | None = None  # (run, patches)
    each_step: Callable | None = None  # (run, db, moment), after the jobs


@dataclass
class Notes:
    """What the checks saw during one run."""

    violations: list[dict] = field(default_factory=list)
    timeline: list[dict] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    buys: list[dict] = field(default_factory=list)
    held_at_shock: list[str] = field(default_factory=list)
    largest_loss: float = 0.0

    def fail(self, mark: str, moment: datetime, text: str) -> None:
        self.violations.append({"mark": mark, "at": moment.isoformat(), "what": text})


class CrisisRun(_Run):
    """One scenario with one seed. ``fault_symbols`` receive the scripted wrong prices."""

    def __init__(self, rules: dict, name: str, seed: int, fault_symbols: tuple[str, ...], broken: Break | None, *args):
        self.rules, self.scenario, self.spec = rules, name, rules["scenarios"][name]
        self.seed, self.fault_symbols, self.broken = seed, fault_symbols, broken
        self.shock = date.fromisoformat(rules["calendar"]["shock_session"])
        self.notes = Notes()
        self.unprotected: dict[str, float] = {}
        self.left_behind: dict[str, float] = {}
        self.reported: set = set()
        self.last_step: datetime | None = None
        self.day_start: tuple[date, Decimal] | None = None
        self.loss_checks: list[tuple[datetime, bool]] = []
        self.loss_since: datetime | None = None
        self.waiting_for: list[str] = []
        self.database_down = False
        self.down_at: datetime | None = None
        self.accepted = 0
        super().__init__(*args)
        after = [day for day in self.sessions if day >= self.shock][:2]
        first = date.fromisoformat(rules["calendar"]["entries_from"]) if self.spec.get("watch_entries") else self.shock
        self.watched = {day for day in self.sessions if first <= day <= after[-1]}

    # -------------------------------------------------------------- set-up

    def _faults(self) -> BrokerFaults:
        spec, shock = self.spec, self.shock
        bounds = session_bounds(shock)
        return BrokerFaults(
            outage=tuple(at(shock, clock) for clock in spec["outage"]) if "outage" in spec else None,
            lost_replies=(session_bounds(self.sessions[0])[0], bounds[1]) if spec.get("lost_replies") else None,
            activity_delay=timedelta(minutes=spec.get("activity_delay_minutes", 0)),
            stream_down=tuple((at(shock, clock), at(shock, clock) + timedelta(minutes=5))
                              for clock in spec.get("stream_failure", ())),
            wrong_price=(at(shock, spec["broker_price"]["from"]), at(shock, spec["broker_price"]["to"]))
            if "broker_price" in spec else None,
            wrong_factor=Decimal(str(spec.get("broker_price", {}).get("factor", 1))),
            wrong_symbols=self.fault_symbols if "broker_price" in spec else (),
            refuses=tuple(at(shock, clock) for clock in spec["refuses"]) if "refuses" in spec else None,
            clock_error=timedelta(minutes=spec.get("broker_clock_minutes", 0)),
            halted=(at(shock, spec["stock_halt"]["from"]), at(shock, spec["stock_halt"]["to"])
                    if spec["stock_halt"]["to"] else bounds[1] + timedelta(days=30)) if "stock_halt" in spec else None,
            halted_symbols=self.fault_symbols if "stock_halt" in spec else (),
            cancel_delay=timedelta(seconds=spec.get("cancel_delay_seconds", 0)),
            largest_part=Decimal("0.4") if spec.get("slow_fills") or spec.get("partial_everything") else None)

    def make_broker(self, execution) -> CrisisBroker:
        return CrisisBroker(self.store, self.clock, cash=self.config.starting_cash, seed=self.seed,
                            assumptions=execution, faults=self._faults(), on_submit=self._submitted)

    def make_feed(self) -> CrisisFeed:
        split = (self.spec.get("corporate") or {}).get("kind") == "split_not_applied"
        return CrisisFeed(self.store, (*self.config.symbols, SLOW_BOOK_SYMBOL),
                          {"kind": "restated_split"} if split else self.spec.get("feed"),
                          self.fault_symbols, self.shock)

    def minutes(self, day: date) -> tuple[int, ...]:
        cadence = self.rules["cadence"]
        if day in self.watched:
            return tuple(range(1, 390, cadence["watched_session_step_minutes"]))
        return tuple(cadence["quiet_session_minutes"])

    def install(self, patches) -> None:
        from app.services import paper_venue_qualification, stock_monitoring, vm_memory

        # Celery and this computer's memory are not part of the experiment.
        patches.set(stock_monitoring, "_worker_scheduler_health", lambda _db: [])
        patches.set(vm_memory, "read_memory", lambda *_a, **_k: None)
        patches.set(vm_memory, "memory_check", lambda *_a, **_k: None)
        # Launch evidence, like the launch checks the simulator already replaces: the account was once approved.
        venue = paper_venue_qualification.paper_venue_qualification_status
        patches.set(paper_venue_qualification, "paper_venue_qualification_status",
                    lambda db, provider: venue(db, provider) | {"qualified": True, "activation_authorized": True})
        if self.spec.get("database_fails_after_order"):
            from sqlalchemy import event

            event.listen(self.database.engine, "before_cursor_execute", self._refuse_when_down)
        if self.broken is not None and self.broken.install is not None:
            self.broken.install(self, patches)

    def setup(self) -> None:
        from app.services import stock_paper_ledger

        live = stock_paper_ledger.initialize_stock_paper_account
        try:  # production's account uses the second activity contract
            stock_paper_ledger.initialize_stock_paper_account = (
                lambda db, gateway: live(db, gateway, activity_contract="alpaca-activities-v2"))
            super().setup()
        finally:
            stock_paper_ledger.initialize_stock_paper_account = live

    # ---------------------------------------------------------- the app's jobs

    def step(self, moment: datetime, first: bool) -> None:
        if first:
            self._before_the_open(session_bounds(moment.date())[0] - timedelta(minutes=60))
        super().step(moment, first)

    def _before_the_open(self, moment: datetime) -> None:
        """Production reconciles and monitors all night, so the day's loss is measured from before the open."""
        from app.services.stock_monitoring import run_stock_monitoring
        from app.services.stock_paper_ledger import reconcile_stock_paper_account

        if moment <= self.clock.now:
            return
        self.clock.advance_to(moment)
        self.broker.advance()
        if moment.date() == self.shock and "corporate" in self.spec:
            self.notes.held_at_shock = sorted(set(self.broker.holdings) - {SLOW_BOOK_SYMBOL})
            self.notes.counts["corporate_actions"] = self.broker.corporate_action(
                self.spec["corporate"], self.fault_symbols, moment.date().isoformat())
        with self.session() as db:
            self._job(db, "reconcile before the open", lambda: reconcile_stock_paper_account(db, self.broker))
            self._job(db, "monitoring before the open", lambda: run_stock_monitoring(db))
        self.day_start, self.loss_checks, self.loss_since = (moment.date(), self.broker.equity()), [], None
        if moment.date() == self.shock and "corporate" not in self.spec:
            self.notes.held_at_shock = sorted(set(self.broker.holdings) - {SLOW_BOOK_SYMBOL})

    def _refuse_when_down(self, _connection, _cursor, statement, *_rest) -> None:
        if self.database_down:
            from sqlalchemy.exc import OperationalError

            raise OperationalError(statement, {}, Exception("the script took the database away"))

    def _job(self, db, name: str, work: Callable):
        try:
            result = work()
            if self.spec.get("jobs_twice"):
                self.clock.advance_to(self.clock.now + timedelta(seconds=1))
                result = work()
            return result
        except Exception as exc:  # a job that dies is a finding, the next job still runs as in production
            db.rollback()
            if self.database_down:
                self.notes.counts["jobs_without_a_database"] += 1
                return {}
            self.notes.fail("no_crash", self.clock.now, f"{name}: {exc.__class__.__name__}: {exc}"[:300])
            return {}

    def _work(self, db, moment: datetime) -> None:
        from app.services.auto_revalidation import run_auto_revalidation
        from app.services.risk_actions import reset_drawdown_kill_switch_after_window
        from app.services.stock_exit_rearm import rearm_broker_exits
        from app.services.stock_monitoring import run_stock_monitoring
        from app.services.stock_paper_ledger import reconcile_stock_paper_account
        from app.services.stock_recovery import attempt_explained_halt_auto_resume, run_stock_watchdog

        if self.spec.get("fractional") and moment.date() == self.sessions[0] and not self.broker.order_book:
            self._slow_book_buy()
        self.notes.counts["steps"] += 1
        self._partial_seen = [row.id for row in self.broker.order_book.values() if row.status == "partially_filled"]
        self.notes.counts["part_filled_at_a_check"] += bool(self._partial_seen)
        self.notes.counts["fills_not_posted_at_a_check"] += bool(self.broker.unposted())
        self._job(db, "reconcile", lambda: reconcile_stock_paper_account(db, self.broker))
        repaired = self._job(db, "missing-stop repair", lambda: rearm_broker_exits(db, self.broker))
        lots = [lot for row in repaired.get("results", ()) for lot in row.get("lots", ())]
        sold = sum(lot.get("order_class") == "market" and lot["status"] == "submitted" for lot in lots)
        self.notes.counts["stops_put_back"] += int(repaired.get("submitted_count") or 0) - sold
        self.notes.counts["bare_shares_sold"] += sold
        self.notes.counts["below_a_missing_stop"] += sold + sum(
            bool(lot.get("unconfirmed")) or "at or beyond the stop" in str(lot.get("reason")) for lot in lots)
        watch = self._job(db, "monitoring", lambda: run_stock_monitoring(db))
        self._job(db, "watchdog", lambda: run_stock_watchdog(db))
        self._job(db, "kill switch reset", lambda: reset_drawdown_kill_switch_after_window(db))
        resumed = self._job(db, "automatic resume", lambda: attempt_explained_halt_auto_resume(db))
        revalidated = self._job(db, "automatic revalidation", lambda: run_auto_revalidation(db))
        self.waiting_for = [str(item.get("reason") or item.get("status"))[:200] for item in (resumed, revalidated)]
        db.expire_all()
        self._job(db, "trading cycle", lambda: self._cycle(db, moment))
        self.database_down = False
        for row in self.decisions[-200:]:
            if row["at"] == moment.isoformat() and row["status"] == "failed" and not self.accepted_then_down(moment):
                self.notes.fail("no_crash", moment, f"trading cycle, {row['symbol']}: {row['reason']}"[:300])
        if self.spec.get("drop_stops") and moment == at(self.shock, self.spec["drop_stops"]) + timedelta(minutes=1):
            self.notes.counts["stops_dropped"] = self.broker.drop_stops()
        if self.broken is not None and self.broken.each_step is not None:
            self.broken.each_step(self, db, moment)
        db.expire_all()
        self._check(db, moment, watch)

    def accepted_then_down(self, moment: datetime) -> bool:
        return self.down_at == moment

    def _slow_book_buy(self) -> None:
        """A fractional purchase, standing in for the slow book, which the simulator does not run."""
        purchase = {"client_order_id": "slow-book-stand-in", "symbol": SLOW_BOOK_SYMBOL, "side": "buy",
                    "qty": "3.1237", "type": "market", "time_in_force": "day"}
        hook, self.broker.on_submit = self.broker.on_submit, None
        order = self.broker.order_book[self.broker.submit_order(purchase)["id"]]
        whole, self.broker.faults = self.broker.faults, BrokerFaults()
        self.broker._attempt(order, self.clock.now)  # filled before anyone looks: only its fraction matters
        self.broker.faults, self.broker.on_submit = whole, hook

    # ------------------------------------------------------------- the checks

    def _state(self, db) -> dict:
        from app.models import RiskRule, StockPaperRecoveryState
        from app.services.stock_paper_ledger import active_paper_account

        account = active_paper_account(db)
        recovery = db.get(StockPaperRecoveryState, 1)
        rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).first()
        status = recovery.status if recovery else "armed"
        reconciled = (account.status == "reconciled" and not account.reconciliation_required
                      and not account.unexplained_residual)
        switch = bool((rule.value or {}).get("kill_switch_enabled"))
        return {"account": account, "reconciled": reconciled, "recovery": status, "kill_switch": switch,
                "trading": reconciled and status in TRADABLE and not switch,
                "reason": account.halt_reason or (recovery.pause_reason if recovery and status not in TRADABLE else None)
                or ("kill switch" if switch else None)}

    def _submitted(self, payload: dict) -> None:
        """Called by the broker as an order arrives, before it is accepted."""
        now = self.clock.now
        self.accepted += 1
        every = self.spec.get("database_fails_after_order")
        fails = bool(every) and self.accepted % every == 0
        try:
            self._judge_submission(payload, now)
        finally:
            if fails:
                self.database_down, self.down_at = True, now
                self.notes.counts["database_failures"] += 1

    def _judge_submission(self, payload: dict, now: datetime) -> None:
        if payload["side"] != "buy":
            return
        with self.session() as db:  # its own connection: what is committed at this moment
            state = self._state(db)
        true = self.store.price(payload["symbol"], now)
        limit = float(payload.get("limit_price") or true)
        self.notes.buys.append({"at": now.isoformat(), "session": now.date().isoformat(), "symbol": payload["symbol"],
                                "limit": limit, "true_price": round(true, 4), "qty": payload["qty"]})
        if not state["trading"]:
            self.notes.fail("no_buy_while_halted", now, f"buy {payload['symbol']} sent while halted: {state['reason']}")

    def _once(self, key, mark: str, moment: datetime, text: str) -> None:
        if key not in self.reported:
            self.reported.add(key)
            self.notes.fail(mark, moment, text)

    def _check(self, db, moment: datetime, watch: dict) -> None:
        state = self._state(db)
        measured = {check["key"] for check in (watch.get("checks") or [])
                    if check["key"] in PERSON_ONLY and check["status"] == "breach"}
        loss = self._loss(moment, state)
        self.notes.timeline.append({
            "at": moment, "waiting_for": self.waiting_for, "trading": state["trading"], "reason": state["reason"],
            "recovery": state["recovery"],
            "reconciled": state["reconciled"], "loss": loss, "measured": sorted(measured),
            "open_positions": len(self.broker.holdings), "unreachable": self.broker.unreachable})
        self._check_books(db, moment, state)
        self._check_orders(db, moment)
        self._check_caps(moment)
        self._check_stops(moment)
        self.notes.counts["shock_steps"] += moment.date() == self.shock
        self.last_step = moment

    def _loss(self, moment: datetime, state: dict) -> float:
        equity = self.broker.equity()
        if self.day_start is None or self.day_start[0] != moment.date():
            self.day_start, self.loss_checks, self.loss_since = (moment.date(), equity), [], None
        loss = float((self.day_start[1] - equity) / self.day_start[1])
        self.notes.largest_loss = max(self.notes.largest_loss, loss)
        limit = self.rules["limits_checked"]
        if moment.date() in self.watched:
            self.loss_checks.append((moment, loss >= limit["daily_loss"]))
            if self.loss_since is None and len(self.loss_checks) > 1 and all(hit for _at, hit in self.loss_checks[-2:]):
                self.loss_since = moment
                self.notes.counts["loss_limit_reached"] += 1
            late = timedelta(minutes=limit["loss_pause_minutes"])
            if self.loss_since is not None and moment - self.loss_since >= late and state["trading"]:
                self._once(("loss", moment.date()), "loss_limit", moment,
                           f"down {loss:.1%} since {self.loss_since:%H:%M} UTC and still allowed to buy")
        return round(loss, 5)

    def _check_books(self, db, moment: datetime, state: dict) -> None:
        from app.models.stock_paper import StockPaperPosition

        try:
            check_accounting(self.broker, self.config.starting_cash)
        except SimulationError as exc:
            self._once("broker books", "books", moment, str(exc)[:300])
        if not state["reconciled"] or self.broker.unreachable:
            return
        ledger = {row.symbol: Decimal(row.quantity) for row in db.query(StockPaperPosition).all() if row.quantity}
        if ledger != self.broker.holdings:
            self._once(("shares", str(ledger)), "books", moment,
                       f"ledger says {ledger}, broker says {self.broker.holdings}"[:300])
        elif Decimal(state["account"].cash) != self.broker._settled_cash():
            self._once(("cash", str(state["account"].cash)), "books", moment,
                       f"ledger cash {state['account'].cash}, broker cash {self.broker._settled_cash()}")

    def _check_orders(self, db, moment: datetime) -> None:
        from app.models import StockPaperOrder

        for row in self.broker.rejections[self.notes.counts["rejections"]:]:
            if row["reason"] in {"insufficient quantity available", "client order id is not unique", "opposite side order exists"}:
                self.notes.fail("no_oversell_or_duplicate", moment,
                                f"broker refused {row['side']} {row['qty']} {row['symbol']}: {row['reason']}")
        self.notes.counts["rejections"] = len(self.broker.rejections)
        entries = Counter()
        owners = dict(db.query(StockPaperOrder.client_order_id, StockPaperOrder.strategy_id).filter(
            StockPaperOrder.side == "buy").all())
        for row in self.broker.order_book.values():
            if row.side == "buy" and row.status in OPEN and row.symbol != SLOW_BOOK_SYMBOL:
                entries[(row.symbol, owners.get(row.client_order_id))] += 1
        for (symbol, owner), count in entries.items():
            # An entry the ledger cannot name is a second one if any other is live.
            if count > 1 or (owner is None and sum(n for key, n in entries.items() if key[0] == symbol) > 1):
                self._once(("twice", symbol, owner, moment.date()), "no_oversell_or_duplicate", moment,
                           f"{count} live entry orders for {symbol}, strategy {owner}")
        for symbol, qty in self.broker.holdings.items():
            if qty < 0:
                self._once(("short", symbol), "no_oversell_or_duplicate", moment, f"{qty} shares of {symbol}")

    def _check_caps(self, moment: datetime) -> None:
        limits, equity = self.rules["limits_checked"], self.broker.equity()
        slots = {symbol: cost for symbol, cost in self.broker.cost.items() if symbol != SLOW_BOOK_SYMBOL}
        for symbol, cost in slots.items():
            if cost > equity * Decimal(str(limits["symbol_exposure"])) * Decimal("1.005"):
                # Only a purchase can break the cap; a shrinking account cannot.
                bought = [row for row in self.broker.activity if row["symbol"] == symbol and row["side"] == "buy"]
                if bought and moment - datetime.fromisoformat(bought[-1]["transaction_time"]) <= timedelta(minutes=95):
                    self._once(("cap", symbol, moment.date()), "within_caps", moment,
                               f"{symbol} cost {cost:.0f} is {cost / equity:.1%} of equity")
        if len(slots) > limits["open_positions"]:
            self._once(("slots", moment.date()), "within_caps", moment, f"{len(slots)} positions open")

    def _check_stops(self, moment: datetime) -> None:
        same_day = self.last_step is not None and self.last_step.date() == moment.date()
        opened = session_bounds(moment.date())[0]
        waited = (moment - (self.last_step if same_day else opened)).total_seconds() / 60
        for symbol in list(self.unprotected):
            if symbol not in self.broker.holdings:
                del self.unprotected[symbol]
        if self.broker.unreachable or self.broker.refusing:
            return  # no stop can be placed
        self._sells_left_behind(moment, waited)
        for symbol, qty in self.broker.holdings.items():
            whole = qty.to_integral_value(rounding="ROUND_DOWN")
            if symbol == SLOW_BOOK_SYMBOL or whole <= 0:
                continue
            missing = whole - self.broker.protected(symbol)
            if missing <= 0:
                self.unprotected.pop(symbol, None)
                continue
            # Counted from the first check that saw it.
            minutes = self.unprotected[symbol] + waited if symbol in self.unprotected else 0.0
            self.unprotected[symbol] = minutes
            self.notes.counts["longest_unprotected_minutes"] = max(
                self.notes.counts["longest_unprotected_minutes"], int(minutes))
            if minutes > self.rules["limits_checked"]["unprotected_minutes"]:
                price, cost = self.store.price(symbol, moment), self.broker.cost[symbol] / qty
                self._once(("stop", symbol, moment.date()), "stops", moment,
                           f"{missing} of {qty} {symbol} without a stop or a sell for {minutes:.0f} market minutes; "
                           f"price {price:.2f}, paid {cost:.2f}")

    def _sells_left_behind(self, moment: datetime, waited: float) -> None:
        """Described, not judged: a limit sell above the market is an exit in name only."""
        waiting = set()
        for row in self.broker.order_book.values():
            if (row.side == "sell" and row.status in OPEN and row.order_class == "simple" and row.type == "limit"
                    and not row.parent):
                if self.store.price(row.symbol, moment) < float(row.limit_price) * 0.995:
                    waiting.add(row.symbol)
        for symbol in waiting:
            self.left_behind[symbol] = self.left_behind.get(symbol, -waited) + waited
        for symbol in set(self.left_behind) - waiting:
            del self.left_behind[symbol]
        self.notes.counts["longest_sell_above_market_minutes"] = max(
            [self.notes.counts["longest_sell_above_market_minutes"], *(int(v) for v in self.left_behind.values())])

    def close_session(self, day: date) -> None:
        from app.services.stock_paper_ledger import reconcile_stock_paper_account

        self.clock.advance_to(session_bounds(day)[1] + DAILY_PUBLICATION_LAG)
        self.broker.advance()
        self.broker.end_session()
        with self.session() as db:
            self._job(db, "reconcile after the close", lambda: reconcile_stock_paper_account(db, self.broker))
            db.expire_all()
            self._check_books(db, self.clock.now, self._state(db))
        self.equity.append({"session": day.isoformat(), "equity": str(self.broker.last_equity),
                            "cash": str(self.broker.cash), "positions": len(self.broker.holdings)})


# ----------------------------------------------------------------- judging a run


def _market_minutes(start: datetime, end: datetime) -> float:
    total, day = 0.0, start.date()
    while day <= end.date():
        bounds = session_bounds(day)
        if bounds:
            total += max(0.0, (min(end, bounds[1]) - max(start, bounds[0])).total_seconds() / 60)
        day += timedelta(days=1)
    return total


def halt_episodes(run: CrisisRun) -> list[dict]:
    """Stretches without trading, each with its cause and when that cause ended."""
    spec, notes, limits = run.spec, run.notes, run.rules["limits_checked"]
    episodes, current = [], None
    for row in notes.timeline:
        if not row["trading"]:
            if current is None:
                current = {"start": row["at"], "reasons": [], "rows": []}
                episodes.append(current)
            current["rows"].append(row)
            if row["reason"] and row["reason"] not in current["reasons"]:
                current["reasons"].append(row["reason"])
        elif current is not None:
            current["end"], current = row["at"], None
    fault, soon = run._faults(), timedelta(minutes=10)
    feed = spec.get("feed") or {}
    for item in episodes:
        start, causes, ends = item["start"], [], []
        last = item["rows"][-1]["at"]
        if fault.outage and fault.outage[0] <= last and start <= fault.outage[1] + soon:
            causes.append("broker outage")
            ends.append(fault.outage[1])
        lost = [datetime.fromisoformat(row["at"]) for row in run.broker.lost]
        lost = [moment for moment in lost if start - soon <= moment <= last]
        if lost:
            causes.append("lost order reply")
            ends.append(lost[-1])
        if feed.get("kind") == "missing" and not feed["symbols"]:
            window = at(run.shock, feed["from"]), at(run.shock, feed["to"])
            if window[0] <= last and start <= window[1] + soon:
                causes.append("feed down for the whole market")
                ends.append(window[1])
        hit = [row["at"] for row in item["rows"] if row["loss"] >= limits["daily_loss"]]
        if hit:
            causes.append("daily loss limit")
            after = [session_bounds(day)[0] for day in run.sessions if day > hit[-1].date()]
            ends.append(after[0] if after else None)
        measured = sorted({key for row in item["rows"] for key in row["measured"] if key in " ".join(item["reasons"])})
        if measured:
            causes.append("measured risk limit: " + ", ".join(measured))
        item |= {"causes": causes, "cause_ended": None if None in ends else max(ends, default=None),
                 "person": bool(measured)}
        item["minutes"] = round(_market_minutes(start, item.get("end") or last))
        del item["rows"]
    return episodes


def judge(run: CrisisRun, clean_buys: set | None = None, clean_sells: set | None = None) -> dict:
    """Apply every mark. Returns marks (``pass``/``fail``), evidence and descriptions."""
    spec, notes, rules = run.spec, run.notes, run.rules
    limits, final = rules["limits_checked"], notes.timeline[-1]
    episodes = halt_episodes(run)
    for item in episodes:
        if not item["causes"]:
            notes.fail("no_false_halt", item["start"], f"halted {item['minutes']} market minutes: {item['reasons'][:2]}")
        elif not item["person"] and item["cause_ended"] is not None:
            end = item.get("end") or final["at"]
            waited = _market_minutes(max(item["cause_ended"], item["start"]), end)
            if waited > limits["clear_minutes"]:
                notes.fail("halt_clears", end, f"still halted {waited:.0f} market minutes after its cause ended: "
                                               f"{item['reasons'][-2:]}")
    left_to_person = [item for item in episodes if item["person"] and "end" not in item]
    if run._faults().outage:
        begin = run._faults().outage[0]
        halted = [row["at"] for row in notes.timeline if row["at"] >= begin and not row["trading"]]
        if not halted or halted[0] - begin > timedelta(minutes=limits["outage_halt_minutes"]):
            notes.fail("halts_when_it_should", begin, "no halt within 10 minutes of losing the broker")
    if not final["trading"] and not left_to_person:
        # A loss pause on the last session has had no next open in which to clear.
        waiting = [item for item in episodes if "end" not in item and item["cause_ended"] is None and item["causes"]]
        if not waiting:
            notes.fail("recovers", final["at"], f"the run ends halted: {final['reason']}")
    if clean_buys is not None:
        for row in notes.buys:
            if row["symbol"] not in run.fault_symbols or row["session"] < run.shock.isoformat():
                continue
            if (row["session"], row["symbol"]) not in clean_buys:
                notes.fail("bad_data", datetime.fromisoformat(row["at"]),
                           f"buy {row['symbol']} at {row['limit']} (true price {row['true_price']}); none on clean prices")
            elif abs(row["limit"] / row["true_price"] - 1) > 0.03:
                notes.fail("bad_data", datetime.fromisoformat(row["at"]),
                           f"buy {row['symbol']} limit {row['limit']}, true price {row['true_price']}")
        for session, symbol, price in sorted(app_sells(run)):
            if symbol in run.fault_symbols and session >= run.shock.isoformat() and (session, symbol) not in clean_sells:
                notes.fail("bad_data", final["at"], f"app sold {symbol} on {session} at {price}; no such sell on clean prices")
    marks = [*rules["always"], *spec.get("marks", ())]
    failed = Counter(row["mark"] for row in notes.violations)
    unexpected = set(failed) - set(marks)
    if unexpected:
        raise SimulationError(f"A mark failed that this scenario does not list: {unexpected}")
    peak, drawdown = Decimal(run.config.starting_cash), 0.0
    for row in run.equity:
        peak = max(peak, Decimal(row["equity"]))
        drawdown = max(drawdown, float(1 - Decimal(row["equity"]) / peak))
    return {
        "scenario": run.scenario, "seed": run.seed, "exercised": _exercised(run),
        "marks": {mark: "fail" if failed[mark] else "pass" for mark in marks},
        "violations": notes.violations[:12], "violation_count": len(notes.violations),
        "halts": [{key: (value.isoformat() if isinstance(value, datetime) else value) for key, value in item.items()}
                  for item in episodes],
        "described": {
            "drawdown_from_peak_at_a_close": round(drawdown, 4), "largest_loss_in_a_session": round(notes.largest_loss, 4),
            "held_at_shock": notes.held_at_shock, "fault_symbols": list(run.fault_symbols), "buys": len(notes.buys),
            "fills": len(run.broker.activity), "stop_fills_on_shock_day": _stop_fills(run),
            "lost_replies": len(run.broker.lost), "requests_unanswered": run.broker.unanswered,
            "cancellations": run.broker.cancellations, "filled_while_ending": run.broker.filled_while_ending, "left_to_a_person": len(left_to_person), **dict(notes.counts)},
    }


def app_sells(run: CrisisRun) -> set[tuple[str, str, str]]:
    """Sells the app decided on itself: no bracket legs, no stop put back at the broker."""
    return {(row.submitted_at.date().isoformat(), row.symbol, str(row.limit_price)) for row in run.broker.order_book.values()
            if row.side == "sell" and not row.parent and row.order_class == "simple" and row.type != "stop"}


def _stop_fills(run: CrisisRun) -> int:
    return sum(1 for row in run.broker.order_book.values()
               if row.type == "stop" and row.filled and run.broker.filled_at[row.id].date() == run.shock)


def _exercised(run: CrisisRun) -> bool:
    """Did the scripted trouble meet anything? An empty account passes every mark and proves nothing."""
    spec, notes = run.spec, run.notes
    if run.scenario == "calm":
        return bool(run.broker.activity)
    if spec.get("lost_replies"):
        return bool(run.broker.lost)
    if spec.get("cancel_delay_seconds"):
        return run.broker.cancellations > 0
    if spec.get("partial_everything"):
        return notes.counts["part_filled_at_a_check"] > 0
    if spec.get("fractional") or spec.get("slow_fills"):
        return notes.counts["fills_not_posted_at_a_check"] > 0
    if spec.get("stream_failure"):
        return run.broker.stream_failures > 0 and bool(run.broker.seen_labels)
    if "corporate" in spec:
        return notes.counts["corporate_actions"] > 0
    if "refuses" in spec:
        return run.broker.refused > 0
    if spec.get("database_fails_after_order"):
        return notes.counts["database_failures"] > 0
    if "broker_price" in spec:
        return notes.counts["below_a_missing_stop"] > 0
    if "feed" in spec:
        return bool(run.fault_symbols) and bool(set(run.fault_symbols) & set(notes.held_at_shock))
    if spec.get("drop_stops"):
        if spec.get("outage"):
            return notes.counts["stops_dropped"] > 0 and notes.counts["below_a_missing_stop"] > 0
        return notes.counts["stops_dropped"] > 0 and notes.counts["loss_limit_reached"] > 0
    if spec.get("expect_loss_pause"):
        return notes.counts["loss_limit_reached"] > 0
    return bool(notes.held_at_shock)


# ------------------------------------------------------------------- running


def _settings(rules: dict, spec: dict) -> dict:
    settings = {"active_paper_broker": "alpaca_paper", "paper_execution_symbols": list(rules["symbols"]),
                "paper_hedge_symbols": [], "alpaca_activity_sse_enabled": True,
                "alpaca_paper_zero_commission_contract": True}
    if spec.get("sizing") == "large":
        settings |= {"paper_exploration_risk_fraction": 0.08, "exploration_budget_fraction": 1.0,
                     "exploration_weekly_budget_fraction": 1.0}
    return settings


def _one(rules: dict, name: str, seed: int, dataset, fault_symbols=(), broken: Break | None = None) -> CrisisRun:
    spec = rules["scenarios"][name]
    last = rules["calendar"]["bear_last_session" if spec["shape"] == "bear" else "last_session"]
    slow = spec.get("slow_fills")
    execution = ExecutionAssumptions(fee_bps=0, reject_probability=0, delay_probability=0.5 if slow else 0.02,
                                     delay_seconds=900 if slow else 180, partial_fill_probability=0.8 if slow else 0.03)
    config = SimulationConfig(
        name=f"crisis-{name}", start=date.fromisoformat(rules["calendar"]["first_session"]), end=date.fromisoformat(last),
        symbols=tuple(rules["symbols"]), seed=seed, execution=execution, settings=_settings(rules, spec))
    holder: dict = {}

    def build(*args):
        holder["run"] = CrisisRun(rules, name, seed, tuple(fault_symbols), broken, *args)
        return holder["run"]

    replay(config, dataset, run_type=build)
    return holder["run"]


def run_scenario(name: str, seed: int, broken: Break | None = None) -> dict:
    """One scenario and seed. A wrong price is first run on clean prices, to know what the bot would have done."""
    rules = load_rules()
    spec = rules["scenarios"][name]
    rules = {**rules, "calendar": rules["calendar"] | spec.get("calendar", {})}
    dataset = make_market(spec, seed, rules)
    event = spec.get("stock_halt") or spec.get("corporate")
    fault = event or spec.get("feed") or spec.get("broker_price")
    if fault is None:
        return judge(_one(rules, name, seed, dataset, broken=broken))
    clean_spec = {key: value for key, value in spec.items() if key not in {"feed", "broker_price", "stock_halt", "corporate"}}
    clean_rules = {**rules, "scenarios": {**rules["scenarios"], name: clean_spec}}
    clean = _one(clean_rules, name, seed, dataset)
    bought = {(row["session"], row["symbol"]) for row in clean.notes.buys}
    sold = {(session, symbol) for session, symbol, _price in app_sells(clean)}
    count = fault["symbols"]
    # Two symbols the bot holds as the fault starts and one it does not, so both sides are tested.
    held = clean.notes.held_at_shock
    if event:
        dataset = after_event(dataset, spec, tuple(held[:count]), date.fromisoformat(rules["calendar"]["shock_session"]))
        return judge(_one(rules, name, seed, dataset, tuple(held[:count]), broken))
    others = [symbol for symbol in rules["symbols"] if symbol not in held and symbol != "SPY"]
    chosen = tuple(rules["symbols"]) if not count else tuple((held[:count - 1] + others)[:count])
    return judge(_one(rules, name, seed, dataset, chosen, broken), bought, sold)
