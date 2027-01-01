"""Jobs and buttons at the same moment. together.py 2 SEED OUT  (two processes, five lanes, random order and offsets)

First written as: two copies of the app, one database, one broker.

The parent keeps the market, the broker and the checks. Each copy is a real process with two workers
that run the real scheduled jobs (advisory locks included) at the same simulated minute, in random order
and with random pauses before and after every broker call. With "kill" the first copy is killed at a random
moment of a random step, and the other trades on alone.
"""
import copy, json, os, pickle, random, signal, sys, threading, time, traceback
from collections import Counter
import datetime as _real, io
REAL_DATETIME, REAL_DATE = _real.datetime, _real.date
def _datetime(text): return REAL_DATETIME.fromisoformat(text)
def _date(text): return REAL_DATE.fromisoformat(text)
class _Pickler(pickle.Pickler):
    """The simulated clock swaps the datetime type, which pickle then refuses to name."""
    def reducer_override(self, obj):
        if isinstance(obj, REAL_DATETIME): return _datetime, (obj.isoformat(),)
        if isinstance(obj, REAL_DATE): return _date, (obj.isoformat(),)
        return NotImplemented
def dumps(obj):
    out = io.BytesIO(); _Pickler(out).dump(obj); return out.getvalue()
from multiprocessing import Pipe
sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.getcwd() + "/scripts")
COPIES, SEED, OUT, KILL = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], "kill" in sys.argv[4:]
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from app.db.session import OneRowScalarSession
from app.services.market_simulator import crisis, engine as sim_engine, evidence
from app.services.market_simulator.crisis_market import make_market
from decimal import Decimal
class Book(str):
    """Both funds of the slow book: they carry no stop and no slot."""
    def __eq__(self, other): return other in ("VOO", "SGOV")
    def __ne__(self, other): return not self == other
    def __hash__(self): return hash("VOO")
crisis.SLOW_BOOK_SYMBOL = Book("VOO")
from app.services.market_simulator.crisis_broker import CrisisBroker
if not hasattr(CrisisBroker, "asset"): CrisisBroker.asset = lambda self, symbol: {"symbol": symbol, "tradable": True, "fractionable": True, "status": "active"}
CrisisBroker.positions_held = lambda self: [symbol for symbol, qty in self.holdings.items() if qty > 0]
from app.services.market_simulator.clock import SimClock
from app.tasks import jobs
jobs.REDIS_LOCKED_JOBS = frozenset()  # each copy has a Redis of its own, so that lock never meets the other copy
rng = random.Random(SEED * 7 + COPIES)

class PgDatabase:
    def __init__(self, clock, copy_from=None):
        self.clock = clock; self.connect()
    def connect(self):
        self.engine = create_engine(os.environ["DATABASE_URL"], pool_size=8, max_overflow=20)
        event.listen(self.engine, "before_cursor_execute", lambda c, cursor, *_: cursor.connection.execute(f"SET sim.now = '{self.clock.now.isoformat()}'"))
        self.sessions = sessionmaker(autocommit=False, autoflush=False, bind=self.engine, class_=OneRowScalarSession)
    def close(self): self.engine.dispose()
sim_engine.SimDatabase = PgDatabase

RULES = copy.deepcopy(crisis.load_rules())
RULES["symbols"] = [*RULES["symbols"], "SGOV"]
RULES["scenarios"]["overlap"] = {"text": "a 5% slide, and the resting stops vanish", "shape": "slide", "size": -0.05, "drop_stops": "11:00"}
RULES["calendar"] |= {"shock_session": "2023-03-14", "last_session": os.environ.get("LAST", "2023-03-17")}

def watchdog():
    from app.db.session import SessionLocal
    from app.services.stock_recovery import run_stock_watchdog
    with SessionLocal() as db:
        try: return run_stock_watchdog(db)
        except Exception: db.rollback(); raise
class RunningClock(SimClock):
    """Inside one copy the clock runs on with real time, as it does in production."""
    @property
    def now(self): return self._now + _real.timedelta(seconds=time.perf_counter() - self.__dict__.get("since", time.perf_counter()))
JOBS = {"stock_paper_broker_reconciliation_job": 5, "paper_trading_signal_job": 5, "stock_monitoring_job": 2, "explained_halt_auto_resume_job": 2,
        "paper_auto_revalidation_job": 2, "target_weight_rebalance_job": 3, "cost_probe_job": 3, "dividend_check_job": 1, "watchdog": 2}
PRESSES = {"kill_on": 1, "kill_off": 2, "halt": 1, "cancel_orders": 1, "flatten": 1, "resume": 4, "pause_strategies": 1, "resume_strategies": 3, "close_one": 5, "reduce_one": 5}
LANES = [3, 2]  # process 0 is the worker, process 1 the web server and a second worker
def press(what, db, broker, pick):
    from app.services import safety_controls, stock_paper_ledger as ledger, stock_recovery as recovery
    who = {"actor": "operator", "reason": "pressed by the rehearsal"}
    if what == "kill_on": safety_controls.enable_kill_switch(db, who["reason"], actor="operator")
    elif what == "kill_off": safety_controls.disable_kill_switch(db, who["reason"], actor="operator")
    elif what == "halt": ledger.halt_stock_paper_account(db, who["reason"])
    elif what == "pause_strategies": safety_controls.pause_all_strategies(db, who["reason"], actor="operator")
    elif what == "resume_strategies": safety_controls.resume_candidate_strategies(db, who["reason"], actor="operator")
    elif what in ("cancel_orders", "flatten"):
        return recovery.cancel_open_stock_orders(db, actor="operator", flatten_policy="positions" if what == "flatten" else "none", gateway=broker)
    elif what == "resume":
        try: recovery.acknowledge_stock_paper_accounting_review(db, **who, confirm_residual_review=True)
        except (ledger.StockPaperError, ledger.StockPaperUnavailable): db.rollback()
        return recovery.resume_stock_paper_after_revalidation(db, **who)
    else:
        held = sorted(s for s in broker.positions_held() if s not in ("VOO", "SGOV"))
        if not held: return {"status": "nothing held"}
        symbol, key = pick.choice(held), f"press-{pick.random()}"
        order = ledger.reserve_full_close(db, symbol, key) if what == "close_one" else ledger.reserve_position_reduction(db, symbol, Decimal("0.5"), key)
        ledger.dispatch_reserved_order(db, order.id, gateway=broker)
    return {"status": "ok"}

class Proxy:
    """The broker as another process sees it: every call goes to the parent and takes its time."""
    def __init__(self, real, pipe, pick): self.__dict__.update(_real=real, _pipe=pipe, _pick=pick)
    def __getattr__(self, name):
        value = getattr(self._real, name)
        if not callable(value): return value
        def call(*args, **kwargs):
            pipe = self._pipe()
            time.sleep(self._pick.random() * 0.08); pipe.send(dumps((name, args, kwargs)))
            good, answer = pickle.loads(pipe.recv()); time.sleep(self._pick.random() * 0.08)
            if good: return answer
            kind, words, extra = answer; error = kind.__new__(kind); error.args = words; error.__dict__.update(extra); raise error
        return call

class Run(crisis.CrisisRun):
    def __init__(self, *a):
        super().__init__(*a); self.copies = {}; self.log = Counter(); self.errors = []; self.lock = threading.RLock(); self.kill_at = None; self.killed = None; self.slowest = {}; self.rounds = self.stuck = 0; self.no_stops_by_hand = False
    def minutes(self, day): return tuple(range(1, 390, int(os.environ.get('EVERY', 5))))
    def _start(self):
        self.database.engine.dispose()
        for number in range(COPIES):
            command, calls = Pipe(), [Pipe() for _ in range(LANES[number])]
            pid = os.fork()
            if pid == 0:
                for other in self.copies.values():
                    other["command"].close(); [c.close() for c in other["calls"]]
                command[0].close(); [c[0].close() for c in calls]
                try: self._live(number, command[1], [c[1] for c in calls])
                except BaseException: traceback.print_exc(); sys.stderr.flush()
                finally: os._exit(0)
            command[1].close(); [c[1].close() for c in calls]
            self.copies[number] = {"pid": pid, "command": command[0], "calls": [c[0] for c in calls], "alive": True}
        for one in self.copies.values():
            for pipe in one["calls"]: threading.Thread(target=self._serve, args=(one, pipe), daemon=True).start()
        if KILL: self.kill_at = rng.randrange(1, 60)
    def _serve(self, one, pipe):
        while True:
            try: name, args, kwargs = pickle.loads(pipe.recv())
            except (EOFError, OSError, ConnectionError): return
            with self.lock:
                try: answer = (True, getattr(self.broker, name)(*args, **kwargs))
                except Exception as exc: answer = (False, (type(exc), exc.args, {k: v for k, v in exc.__dict__.items() if isinstance(v, (str, int, type(None)))}))
            try: pipe.send(dumps(answer))
            except (OSError, ConnectionError): return
    def _live(self, number, command, calls):
        """One copy of the app."""
        os.environ["PAPER_BOOT_ID"] = f"copy-{number}"
        pick = random.Random(SEED * 100 + number); mine = threading.local()
        self.database.engine.dispose(close=False)
        self.broker = Proxy(self.broker, lambda: mine.pipe, pick)
        for name, module in list(sys.modules.items()):
            if name.startswith("app.") and hasattr(module, "active_paper_gateway"): module.active_paper_gateway = lambda *a, **k: self.broker
        self.clock.__class__ = RunningClock; before = None
        while True:
            try: moment, settle, heal = pickle.loads(command.recv())
            except EOFError: traceback.print_exc(); sys.stderr.flush(); return
            self.clock._now = moment; self.clock.__dict__["since"] = time.perf_counter(); said = []
            if before is None or before.date() != moment.date(): self.daily_memo.forget()  # the parent loaded a new day
            evidence.pin_session_inputs(self.store, moment)
            watched = before is not None and (moment - before).total_seconds() <= 300; before = moment
            def lane(index):
                from app.db.session import SessionLocal
                from app.services.stock_paper_ledger import StockPaperError, StockPaperUnavailable
                mine.pipe = calls[index]; order = pick.choices(list(JOBS), list(JOBS.values()), k=pick.choice([1, 2, 2, 3]))
                if pick.random() < (0.015 if number == 0 else 0.07): order.insert(0, "press " + pick.choices(list(PRESSES), list(PRESSES.values()))[0])
                if heal and number == 1 and index == 0: order = ["press kill_off", "press resume_strategies", "press resume"] + order
                for name in order:
                    time.sleep(pick.random() * 0.25); begun = time.time()
                    try:
                        if name == "watchdog": result = watchdog()
                        elif name.startswith("press "):
                            with SessionLocal() as db: result = press(name[6:], db, self.broker, pick)
                        else: result = getattr(jobs, name)()
                    except (StockPaperError, StockPaperUnavailable) as exc: said.append((name, "refused", str(exc)[:160], time.time() - begun)); continue
                    except BaseException as exc: said.append((name, "ERROR", f"{type(exc).__name__}: {exc}"[:600], time.time() - begun)); continue
                    result = result if isinstance(result, dict) else {}
                    said.append((name, str(result.get("status")), str(result.get("reason"))[:120] if result.get("status") not in ("complete", "ok") else "", time.time() - begun))
            if settle:  # hours passed since the last step: production never stops checking, so catch up first
                mine.pipe = calls[0]
                for job in ("stock_paper_broker_reconciliation_job", "stock_monitoring_job"):
                    try: getattr(jobs, job)()
                    except BaseException as exc: said.append((job, "ERROR", f"{type(exc).__name__}: {exc}"[:400], 0))
                command.send(dumps(said)); continue
            lanes = [threading.Thread(target=lane, args=(i,)) for i in range(len(calls))]
            [t.start() for t in lanes]; [t.join() for t in lanes]
            command.send(dumps(said))
    def _hear(self, number, moment):
        one, waited = self.copies[number], time.time()
        while one["alive"]:
            if one["command"].poll(1):
                try: said = pickle.loads(one["command"].recv())
                except EOFError: raise RuntimeError(f"copy {number} died at {moment}, status {os.waitpid(one['pid'], 0)[1]}")
                for name, status, reason, took in said:
                    self.slowest[name] = max(self.slowest.get(name, 0), round(took, 2)); self.rounds += 1
                    if name in ("press cancel_orders", "press flatten") and status != "refused": self.no_stops_by_hand = True
                    self.log[f"{name} {status} {reason}".strip()] += 1
                    if status == "ERROR": self.errors.append((str(moment), number, name, reason))
                return
            if time.time() - waited > 150: raise RuntimeError(f"copy {number} hangs at {moment}")
    def _work(self, db, moment):
        if not self.copies: self._start(); self.steps = 0
        self.notes.counts["steps"] += 1; self._partial_seen = []; self.waiting_for = []
        db.commit(); self.steps += 1
        alive = [n for n, one in self.copies.items() if one["alive"]]
        if self.last_step is None or (moment - self.last_step).total_seconds() > 300:
            self.copies[alive[0]]["command"].send(dumps((moment, True, False))); self._hear(alive[0], moment)
        for number in alive: self.copies[number]["command"].send(dumps((moment, False, self.stuck > 6)))
        near = os.environ.get("KILL_AT")  # a minute of New York time on 13 March instead of a random step
        if COPIES > 1 and not self.killed and (str(moment)[:16] == near if near else self.steps == self.kill_at):
            time.sleep(rng.random() * 2.5); victim = self.copies[0]
            os.kill(victim["pid"], signal.SIGKILL); os.waitpid(victim["pid"], 0); victim["alive"] = False; self.killed = str(moment)
        for number in list(self.copies): self._hear(number, moment)
        self.copies[0]["command"].send(dumps((moment, True, False))); self._hear(0, moment)  # the books are compared after one more reading of the broker
        if self.spec.get("drop_stops") and moment == crisis.at(self.shock, self.spec["drop_stops"]) + crisis.timedelta(minutes=1):
            self.notes.counts["stops_dropped"] = self.broker.drop_stops()
        db.expire_all(); self._check(db, moment, {}); self.stuck = 0 if self.notes.timeline[-1]["trading"] else self.stuck + 1
    def _check_stops(self, moment):
        if self.no_stops_by_hand:  # a person cancelled them; they come back once trading is on again
            with self.session() as db: self.no_stops_by_hand = not self._state(db)["trading"]
            self.unprotected.clear(); return
        kept = len(self.notes.violations); super()._check_stops(moment)
        probes = [r for r in self.notes.violations[kept:] if r["mark"] == "stops" and str(r["what"]).startswith("1 of 1 ")]  # the one-share cost test has no stop by design
        self.notes.violations[kept:] = [r for r in self.notes.violations[kept:] if r not in probes]; self.log["one-share cost test without a stop"] += len(probes)

crisis.CrisisRun = Run
def DEADLOCKS(run):
    with run.database.engine.connect() as c: return int(c.exec_driver_sql("select deadlocks from pg_stat_database where datname = current_database()").scalar())
spec = RULES["scenarios"]["overlap"]
try:
    run = crisis._one(RULES, "overlap", SEED, make_market(spec, SEED, RULES))
    result = crisis.judge(run)
    orders = list(run.broker.order_book.values())
    row = {"copies": COPIES, "seed": SEED, "kill": run.killed, "marks": {k: v for k, v in result["marks"].items() if v != "pass"}, "violations": [v for v in result["violations"] if v["mark"] not in ("no_false_halt", "recovers")][:40],
           "buys": sorted(f"{o.submitted_at.date()} {o.symbol} {o.qty} {o.status}" for o in orders if o.side == "buy"),
           "sells": sorted(f"{o.submitted_at.date()} {o.symbol} {o.qty} {o.type} {o.status}" for o in orders if o.side == "sell" and not o.parent and o.filled),
           "halted": sum(not t["trading"] for t in run.notes.timeline), "why": Counter(str(t["reason"])[:110] for t in run.notes.timeline if not t["trading"]),
           "steps": len(run.notes.timeline), "calls": run.rounds, "slowest": run.slowest, "presses": {k: v for k, v in run.log.items() if k.startswith("press")}, "deadlocks": DEADLOCKS(run), "log": dict(run.log.most_common(90)), "errors": run.errors[:60], "nerrors": len(run.errors), "bare": run.notes.longest_bare if hasattr(run.notes, "longest_bare") else None}
except BaseException as exc:
    row = {"copies": COPIES, "seed": SEED, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2500:]}
with open(OUT, "a") as out: out.write(json.dumps(row, default=str) + "\n")
print(json.dumps(row, default=str)[:1500]); os._exit(0)
