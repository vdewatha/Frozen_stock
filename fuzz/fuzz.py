"""Random days on the real code with the stand-in broker. Run from a backend folder with PYTHONPATH=.

fuzz.py run OUT FIRST LAST            one random plan per seed; appends one line each, skips seeds already there
fuzz.py replay PLANFILE OUT           the plans of another run's lines (same plans on other code)
fuzz.py shrink LINEFILE SEED OUT      drop events one by one while the same failure stays
"""
import json, os, re, sys, time
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from random import Random

for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
    os.environ.setdefault(name, "1")
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.getcwd() + "/scripts")
from run_crisis_scenarios import _load_app

_load_app()
from app.services.market_simulator import crisis
from app.services.market_simulator.asof import session_bounds
from app.services.market_simulator.broker import OPEN, ExecutionAssumptions
from app.services.market_simulator.crisis import CrisisRun, SLOW_BOOK_SYMBOL, SimulationConfig, _settings, at, load_rules, make_market, replay
from app.services.market_simulator.crisis_broker import CENT, BrokerFaults

RULES = load_rules()
SYMBOLS = RULES["symbols"]
DAYS = ["2023-03-10", "2023-03-13", "2023-03-14", "2023-03-15", "2023-03-16"]  # shock on the 15th
LAST = date(2023, 3, 17)  # a quiet day: everything must come right, if need be by a person
WINDOWS = {"outage": (4, 75), "lost_replies": (10, 240), "refuses": (5, 90), "parts": (30, 300), "stream_down": (5, 60),
           "wrong_price": (5, 60), "stock_halt": (10, 180), "jobs_twice": (10, 200)}
PRESSES = ["kill_on", "kill_off", "halt", "cancel_orders", "flatten", "resume", "pause_strategies", "resume_strategies", "close_one", "reduce_one"]


# ------------------------------------------------------------------ the plan

def make_plan(seed: int) -> dict:
    rng = Random(seed)
    shape = rng.choice([("none", 0), ("none", 0), ("slide", -0.05), ("slide", -0.10), ("slide", -0.20), ("gap", -0.08), ("flash", -0.10), ("volatility", 4.0)])
    count = rng.choice([1, 2, 2, 3])
    first = rng.randrange(0, len(DAYS) - count + 1)
    days = DAYS[first:first + count]
    spacing = rng.choice([5, 5, 10, 15, 30])
    minutes = [m for m in range(1, 390, spacing) if rng.random() > 0.05]
    plan = {"seed": seed, "market": {"text": "fuzz", "shape": shape[0], "size": shape[1]}, "days": days, "minutes": minutes,
            "slow": rng.random() < 0.3, "activity_delay": rng.choice([0, 0, 0, 3, 20]), "clock_error": rng.choice([0, 0, 0, 0, -2, 2]),
            "slow_book": rng.random() < 0.3, "events": []}
    for number in range(rng.randrange(2, 13)):
        day, minute = rng.choice(days), rng.choice(minutes)
        kind = rng.choice([*WINDOWS, *WINDOWS, "press", "press", "press", "press", "database", "database", "app_down", "app_down",
                           "drop_stops", "dividend", "feed"])
        event = {"n": number, "day": day, "minute": minute, "kind": kind}
        if kind in WINDOWS:
            event["length"] = rng.randint(*WINDOWS[kind])
        if kind == "press":
            event["press"] = rng.choice(PRESSES)
        if kind in {"wrong_price", "stock_halt", "drop_stops", "dividend", "close_one"} or kind == "press":
            event["pick"] = [rng.random() for _ in range(rng.choice([1, 1, 2, 3]))]
        if kind == "wrong_price":
            event["factor"] = rng.choice([0.5, 0.7, 0.9, 0.96, 1.05, 1.3, 2.0])
        if kind == "database":
            event["after"] = rng.choice([1, 5, 20, 60, 150, 300, 600, 1000])
        if kind == "app_down":
            event["length"] = rng.choice([5, 15, 45, 120, 390])
        if kind == "feed":
            event |= rng.choice([{"feed": "missing", "symbols": 0, "length": rng.choice([10, 30, 90])},
                                 {"feed": "missing", "symbols": 3, "length": rng.choice([30, 90, 200])},
                                 {"feed": "stale", "symbols": 3}, {"feed": "print", "symbols": 3, "factor": rng.choice([0.7, 0.9, 1.3])}])
        plan["events"].append(event)
    plan["events"].sort(key=lambda row: (row["day"], row["minute"], row["n"]))
    return plan


def _clock(minute: int) -> str:
    total = 9 * 60 + 30 + min(minute, 389)
    return f"{total // 60:02d}:{total % 60:02d}"


# ------------------------------------------------------------------- the run

class FuzzRun(CrisisRun):
    def __init__(self, plan, *args):
        self.plan, self.extra = plan, []
        self.starts = [(at(date.fromisoformat(e["day"]), _clock(e["minute"])), e) for e in plan["events"]]
        self.done, self.results, self.bare = set(), {}, {}
        self.no_stops_by_hand = self.strategies_paused = False
        self.statements_left = None
        self.presses = Counter()
        self.unfinished, self.tries = None, 0
        super().__init__(*args)
        self.watched = {date.fromisoformat(day) for day in plan["days"]}

    # which sessions and minutes
    def minutes(self, day):
        quiet = tuple(self.rules["cadence"]["quiet_session_minutes"])
        if day in self.watched:
            return tuple(self.plan["minutes"])
        if day == LAST:
            return tuple(range(6, 151, 5)) + (241, 361)
        return quiet

    def install(self, patches):
        from sqlalchemy import event

        super().install(patches)
        event.listen(self.database.engine, "before_cursor_execute", self._count)

    def _count(self, _conn, _cursor, statement, *_rest):
        if self.statements_left is None:
            return
        self.statements_left -= 1
        if self.statements_left < 0:
            from sqlalchemy.exc import OperationalError

            self.database_down = True
            raise OperationalError(statement, {}, Exception("the script took the database away"))

    # the broker's faults of this moment
    def _faults_at(self, moment) -> BrokerFaults:
        base = BrokerFaults(activity_delay=timedelta(minutes=self.plan["activity_delay"]),
                            clock_error=timedelta(minutes=self.plan["clock_error"]),
                            largest_part=Decimal("0.4") if self.plan["slow"] else None)
        for start, e in self.starts:
            if e["kind"] not in WINDOWS:
                continue
            end = min(start + timedelta(minutes=e["length"]), at(start.date(), "15:58"))
            if not start <= moment + timedelta(minutes=60) or moment >= end:
                continue
            window = (start, end)
            if e["kind"] in {"outage", "lost_replies", "refuses"} and getattr(base, e["kind"]) is None:
                base = replace(base, **{e["kind"]: window})
            elif e["kind"] == "parts" and start <= moment:
                base = replace(base, largest_part=Decimal("0.4"))
            elif e["kind"] == "stream_down":
                base = replace(base, stream_down=(*base.stream_down, window))
            elif e["kind"] == "wrong_price" and base.wrong_price is None:
                base = replace(base, wrong_price=window, wrong_factor=Decimal(str(e["factor"])), wrong_symbols=self._pick(e))
            elif e["kind"] == "stock_halt" and base.halted is None:
                base = replace(base, halted=window, halted_symbols=self._pick(e))
        return base

    def _pick(self, e) -> tuple[str, ...]:
        """The stocks of an event: chosen once, among those held when it is first looked at."""
        if "chosen" not in e:
            names = sorted(set(self.broker.holdings) - {SLOW_BOOK_SYMBOL}) or SYMBOLS
            e["chosen"] = sorted({names[int(part * len(names))] for part in e["pick"]})
        return tuple(e["chosen"])

    def step(self, moment, first):
        self.extra = [e for start, e in self.starts if start <= moment and e["n"] not in self.done]
        self.broker.faults = self._faults_at(moment)
        self.twice = any(e["kind"] == "jobs_twice" and start <= moment < start + timedelta(minutes=e["length"]) for start, e in self.starts)
        down = next((e for start, e in self.starts if e["kind"] == "app_down" and start <= moment < start + timedelta(minutes=e["length"])), None)
        self.done |= {e["n"] for e in self.extra}
        if down is not None and moment.date() != LAST:
            self.clock.advance_to(moment)
            self.broker.advance()
            self._events_at_the_broker(moment)
            if first:
                with self.session() as db:
                    self.feed.drop_minutes(db)
            self.last_step = moment  # nothing could act in these minutes
            self.notes.counts["steps_down"] += 1
            self.extra = []
            return
        super().step(moment, first)

    def _events_at_the_broker(self, moment):
        for e in self.extra:
            if e["kind"] == "drop_stops":
                wanted = set(self._pick(e))
                for row in list(self.broker.order_book.values()):
                    if row.side == "sell" and row.type == "stop" and row.status in OPEN and row.symbol in wanted:
                        self.broker._end(self.broker.order_book[row.parent] if row.parent else row, "canceled")
            if e["kind"] == "dividend":
                for symbol in self._pick(e):
                    held = self.broker.holdings.get(symbol)
                    if held:
                        paid = (held * Decimal(str(self.store.price(symbol, self.clock.now))) * Decimal("0.006")).quantize(CENT)
                        self.broker.other_cash += paid
                        self.broker.dividends.append({
                            "id": f"{moment:%Y%m%d}000000000::{symbol}-{e['n']}", "date": moment.date().isoformat(), "symbol": symbol,
                            "qty": str(held), "net_amount": str(paid), "status": "executed", "activity_type": "DIV"})

    def _work(self, db, moment):
        self._events_at_the_broker(moment)
        kill = next((e for e in self.extra if e["kind"] == "database"), None)
        if self.plan["slow_book"] and moment.date() == self.sessions[0] and not self.broker.order_book:
            self._slow_book_buy()
        if kill is not None:
            self.statements_left, self.down_at = kill["after"], moment
        super()._work(db, moment)
        self._person(db, moment)

    def _check(self, db, moment, watch):
        self.statements_left = None
        db.rollback()
        kept = len(self.notes.violations)
        super()._check(db, moment, watch or {})
        if self.down_at == moment:  # no reconciliation got through this time; the next one is compared
            self.notes.violations[kept:] = [row for row in self.notes.violations[kept:] if row["mark"] != "books"]

    def _job(self, db, name, work):
        def run():
            result = work()
            if getattr(self, "twice", False):
                self.clock.advance_to(self.clock.now + timedelta(seconds=1))
                result = work()
            return result

        result = super()._job(db, name, run)
        self.results[name] = result
        return result

    # a person
    def _person(self, db, moment):
        for e in self.extra:
            if e["kind"] == "press":
                self._press(db, e["press"], e)
        if self.unfinished and not any(e["kind"] == "press" for e in self.extra):
            self._press(db, self.unfinished, {})  # the answer said: press it again once the orders are gone
        if moment.date() == LAST and moment >= at(LAST, "10:00") and moment < at(LAST, "11:55"):
            if self.strategies_paused:
                self._press(db, "resume_strategies", {})
            if not self._state(db)["trading"]:
                self._press(db, "kill_off", {})
                self._press(db, "resume", {})

    def _press(self, db, what, e):
        from app.services import safety_controls, stock_paper_ledger as ledger, stock_recovery as recovery

        said = []

        def go(work):
            self.clock.advance_to(self.clock.now + timedelta(seconds=1))  # two readings never share a moment
            try:
                out = work()
                said.append("ok")
                return out
            except (ledger.StockPaperError, ledger.StockPaperUnavailable) as exc:
                db.rollback()
                said.append(str(exc)[:250])
            except Exception as exc:
                db.rollback()
                if self.database_down:
                    said.append("no database")
                else:
                    self.notes.fail("no_crash", self.clock.now, f"button {what}: {exc.__class__.__name__}: {exc}"[:300])
                    said.append("crash")

        who = {"actor": "operator", "reason": "pressed by the fuzzer"}
        if what == "kill_on":
            go(lambda: safety_controls.enable_kill_switch(db, who["reason"], actor="operator"))
        elif what == "kill_off":
            go(lambda: safety_controls.disable_kill_switch(db, who["reason"], actor="operator"))
        elif what == "halt":
            go(lambda: ledger.halt_stock_paper_account(db, who["reason"]))
        elif what == "pause_strategies":
            go(lambda: safety_controls.pause_all_strategies(db, who["reason"], actor="operator"))
            self.strategies_paused = said[-1] == "ok" or self.strategies_paused
        elif what == "resume_strategies":
            go(lambda: safety_controls.resume_candidate_strategies(db, who["reason"], actor="operator"))
            self.strategies_paused = self.strategies_paused and said[-1] != "ok"
        elif what in {"cancel_orders", "flatten"}:
            out = go(lambda: recovery.cancel_open_stock_orders(db, actor="operator", flatten_policy="positions" if what == "flatten" else "none", gateway=self.broker))
            self.no_stops_by_hand = True
            self.tries = self.tries + 1 if self.unfinished == what else 1
            self.unfinished = what if (out or {}).get("status") != "complete" and self.tries < 12 else None
        elif what == "resume":
            go(lambda: recovery.acknowledge_stock_paper_accounting_review(db, **who, confirm_residual_review=True))
            go(lambda: recovery.resume_stock_paper_after_revalidation(db, **who))
        elif what in {"close_one", "reduce_one"}:
            symbol = self._pick({"pick": e["pick"]})[0]
            key = f"fuzz-{e['n']}-{self.clock.now.isoformat()}"
            order = go(lambda: ledger.reserve_full_close(db, symbol, key) if what == "close_one" else ledger.reserve_position_reduction(db, symbol, Decimal("50"), key))
            if order is not None:
                go(lambda: ledger.dispatch_reserved_order(db, order.id, gateway=self.broker))
        self.presses[what] += 1
        self.waiting_for = [f"{what}: {text}" for text in said]
        self.last_said = said

    # checks that differ from the scripted scenarios
    def _judge_submission(self, payload, now):
        super()._judge_submission(payload, now)
        if payload["side"] == "buy" and self.strategies_paused and payload["symbol"] != SLOW_BOOK_SYMBOL:
            self.notes.fail("no_buy_while_halted", now, f"buy {payload['symbol']} sent while the strategies are paused")

    def _check_stops(self, moment):
        if self.no_stops_by_hand:
            with self.session() as db:
                if self._state(db)["trading"]:
                    self.no_stops_by_hand = False
            self.unprotected.clear()
            return
        before = set(self.reported)
        kept = len(self.notes.violations)
        super()._check_stops(moment)
        new = [row for row in self.notes.violations[kept:] if row["mark"] == "stops"]
        self.notes.violations[kept:] = [row for row in self.notes.violations[kept:] if row["mark"] != "stops"]
        reasons = self._why_bare()
        for symbol, minutes in self.unprotected.items():
            if minutes > self.rules["limits_checked"]["unprotected_minutes"]:
                why = reasons.get(symbol) or reasons.get("*")
                key = generic(why) if why else "NO REASON"
                self.bare[key] = max(self.bare.get(key, 0), int(minutes))
        for row in new:
            symbol = row["what"].split(" of ")[1].split()[1]
            if not (reasons.get(symbol) or reasons.get("*")):
                self.notes.violations.append(row | {"what": row["what"] + "; no reason recorded"})
        del before

    def _why_bare(self) -> dict:
        repaired = self.results.get("missing-stop repair") or {}
        out = {"*": repaired.get("reason")}
        for row in repaired.get("results", ()):
            words = [str(lot.get("reason") or lot.get("status")) for lot in row.get("lots", ())] + ([str(row["reason"])] if row.get("reason") else [])
            out[row["symbol"]] = "; ".join(sorted(set(words))) or None
        return out


def generic(text: str) -> str:
    """The same words for the same kind of event, whatever the stock, number or time."""
    text = re.sub(r"\d{4}-\d\d-\d\d[T ]?[\d:.+]*(Z|\+00:00)?", "<time>", str(text))
    text = re.sub(r"\b(" + "|".join([*SYMBOLS, SLOW_BOOK_SYMBOL]) + r")\b", "<stock>", text)
    text = re.sub(r"\b[0-9a-f]{8,}[0-9a-f-]*\b|sp-\w+", "<id>", text)
    return re.sub(r"-?\d+(\.\d+)?", "#", text)[:260]


def play(plan: dict) -> dict:
    plan = json.loads(json.dumps(plan))
    for e in plan["events"]:
        e.pop("chosen", None)
    feed = next((e for e in plan["events"] if e["kind"] == "feed"), None)
    spec = dict(plan["market"])
    rng = Random(plan["seed"] + 7)
    fault_symbols = ()
    if feed is not None:
        fault = {"kind": feed["feed"], "symbols": feed["symbols"]}
        start = _clock(feed["minute"])
        if fault["kind"] == "missing":
            fault |= {"from": start, "to": _clock(feed["minute"] + feed["length"])}
        elif fault["kind"] == "stale":
            fault |= {"from": start}
        else:
            fault |= {"factor": feed["factor"], "times": [start]}
        spec["feed"] = fault
        fault_symbols = tuple(SYMBOLS) if not feed["symbols"] else tuple(rng.sample(SYMBOLS, feed["symbols"]))
    rules = {**RULES, "scenarios": {**RULES["scenarios"], "fuzz": spec}}
    dataset = make_market(spec, plan["seed"], rules)
    slow = plan["slow"]
    config = SimulationConfig(
        name="crisis-fuzz", start=date.fromisoformat(rules["calendar"]["first_session"]), end=LAST, symbols=tuple(SYMBOLS), seed=plan["seed"],
        execution=ExecutionAssumptions(fee_bps=0, reject_probability=0.02, delay_probability=0.5 if slow else 0.05, delay_seconds=900 if slow else 180,
                                       partial_fill_probability=0.8 if slow else 0.1), settings=_settings(rules, spec))
    holder = {}

    def build(*args):
        holder["run"] = FuzzRun(plan, rules, "fuzz", plan["seed"], fault_symbols, None, *args)
        return holder["run"]

    started = time.perf_counter()
    try:
        replay(config, dataset, run_type=build)
    except Exception as exc:
        import traceback

        return {"error": f"{exc.__class__.__name__}: {exc}"[:400], "trace": traceback.format_exc()[-1500:], "seconds": round(time.perf_counter() - started, 1)}
    run = holder["run"]
    failures = [{"mark": v["mark"], "at": v["at"], "what": v["what"], "key": f"{v['mark']}: {generic(v['what'])}"} for v in run.notes.violations]
    last = run.notes.timeline[-1]
    if not last["trading"]:
        failures.append({"mark": "exit", "at": str(last["at"]), "what": f"still no trading at the end: {last['reason']}; last answers {run.waiting_for}",
                         "key": f"exit: {generic(last['reason'])} | {generic(run.waiting_for)}"})
    reasons = Counter(generic(row["reason"]) for row in run.notes.timeline if not row["trading"])
    return {"failures": failures, "bare": run.bare, "halted_steps": sum(not row["trading"] for row in run.notes.timeline), "steps": len(run.notes.timeline),
            "halt_reasons": dict(reasons.most_common(8)), "buys": len(run.notes.buys), "orders": len(run.broker.order_book), "fills": len(run.broker.activity),
            "presses": dict(run.presses), "rejections": Counter(row["reason"] for row in run.broker.rejections), "longest_bare": run.notes.counts["longest_unprotected_minutes"],
            "equity": str(run.broker.equity()), "seconds": round(time.perf_counter() - started, 1)}


def keys(result: dict) -> set:
    return {row["key"] for row in result.get("failures", ())} | ({"error: " + generic(result["error"])} if "error" in result else set())


def shrink(plan: dict, wanted: str) -> tuple[dict, int]:
    """Leave out one event after another, then one setting after another, while the same failure stays."""
    tries = 0
    changed = True
    while changed:
        changed = False
        for index in range(len(plan["events"]) - 1, -1, -1):
            smaller = {**plan, "events": plan["events"][:index] + plan["events"][index + 1:]}
            tries += 1
            if wanted in keys(play(smaller)):
                plan, changed = smaller, True
    for name, plain in (("slow", False), ("activity_delay", 0), ("clock_error", 0), ("slow_book", False), ("market", {"text": "fuzz", "shape": "none", "size": 0})):
        if plan[name] != plain:
            tries += 1
            if wanted in keys(play({**plan, name: plain})):
                plan = {**plan, name: plain}
    return plan, tries


def write(path, row):
    with open(path, "a") as out:
        out.write(json.dumps(row, default=str) + "\n")
    print(row["seed"], row.get("seconds"), row.get("steps"), sorted(keys(row))[:4], row.get("bare"), flush=True)


def small_jobs():
    """My other small jobs use this place between two seeds, so they need no place of their own."""
    import glob, subprocess

    folder = os.path.dirname(os.path.abspath(__file__)) + "/jobs"
    while True:
        waiting = sorted(glob.glob(folder + "/*.sh"))
        if os.path.exists(folder + "/stop"):
            sys.exit(0)
        if not waiting:
            return
        job = waiting[0]
        os.rename(job, job + ".running")
        with open(job[:-3] + ".out", "w") as out:
            subprocess.call(["bash", job + ".running"], stdout=out, stderr=subprocess.STDOUT)
        os.rename(job + ".running", job + ".done")


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "run":
        out, first, last = sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
        have = {json.loads(line)["seed"] for line in open(out)} if os.path.exists(out) else set()
        last = max(last, int(os.environ.get("FUZZ_LAST", 4000)))
        for seed in range(first, last + 1):
            if seed not in have:
                small_jobs()
                plan = make_plan(seed)
                write(out, {"seed": seed, "plan": plan, **play(plan)})
    elif mode == "replay":
        have = {json.loads(line)["seed"] for line in open(sys.argv[3])} if os.path.exists(sys.argv[3]) else set()
        for line in open(sys.argv[2]):
            row = json.loads(line)
            if row["seed"] not in have:
                write(sys.argv[3], {"seed": row["seed"], "plan": row["plan"], **play(row["plan"])})
    elif mode == "shrink":
        row = next(json.loads(line) for line in open(sys.argv[2]) if json.loads(line)["seed"] == int(sys.argv[3]))
        for wanted in sorted(keys(row)):
            plan, tries = shrink(row["plan"], wanted)
            result = play(plan)
            write(sys.argv[4], {"seed": row["seed"], "wanted": wanted, "tries": tries, "plan": plan, **result})
