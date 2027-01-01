"""Two copies of the app, one database, one broker. overlap.py COPIES(1|2) SEED OUT [kill]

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
from app.services.market_simulator import crisis, engine as sim_engine
from app.services.market_simulator.crisis_market import make_market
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
RULES["scenarios"]["overlap"] = {"text": "a 10% slide, and the resting stops vanish", "shape": "slide", "size": -0.1, "drop_stops": "11:00"}
RULES["calendar"] |= {"shock_session": "2023-03-14", "last_session": os.environ.get("LAST", "2023-03-17")}

def watchdog():
    from app.db.session import SessionLocal
    from app.services.stock_recovery import run_stock_watchdog
    with SessionLocal() as db:
        try: return run_stock_watchdog(db)
        except Exception: db.rollback(); raise
WORK = [["stock_paper_broker_reconciliation_job", watchdog, "explained_halt_auto_resume_job", "paper_auto_revalidation_job"],
        ["paper_trading_signal_job", "stock_monitoring_job", "paper_trading_signal_job"]]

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
        super().__init__(*a); self.copies = {}; self.log = Counter(); self.errors = []; self.lock = threading.RLock(); self.kill_at = None; self.killed = None
    def minutes(self, day): return super().minutes(day) if day in self.watched else tuple(range(1, 75, 5)) + (121, 241, 361)
    def _start(self):
        self.database.engine.dispose()
        for number in range(COPIES):
            command, calls = Pipe(), [Pipe(), Pipe()]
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
        while True:
            try: moment = pickle.loads(command.recv())
            except EOFError: traceback.print_exc(); sys.stderr.flush(); return
            self.clock.advance_to(moment); said = []
            def lane(index):
                mine.pipe = calls[index]; order = list(WORK[index])
                if pick.random() < 0.5: order.reverse()
                for job in order:
                    time.sleep(pick.random() * 0.25)
                    name = job if isinstance(job, str) else job.__name__
                    try: result = getattr(jobs, job)() if isinstance(job, str) else job()
                    except BaseException as exc: said.append((name, "ERROR", f"{type(exc).__name__}: {exc}"[:400])); continue
                    result = result if isinstance(result, dict) else {}
                    said.append((name, str(result.get("status")), str(result.get("reason"))[:120] if result.get("status") in ("skipped", "failed") else ""))
            lanes = [threading.Thread(target=lane, args=(i,)) for i in (0, 1)]
            [t.start() for t in lanes]; [t.join() for t in lanes]
            command.send(dumps(said))
    def _work(self, db, moment):
        if not self.copies: self._start(); self.steps = 0
        self.notes.counts["steps"] += 1; self._partial_seen = []; self.waiting_for = []
        db.commit(); self.steps += 1
        for one in self.copies.values():
            if one["alive"]: one["command"].send(dumps(moment))
        if self.kill_at is not None and self.steps == self.kill_at and COPIES > 1:
            time.sleep(rng.random() * 2.5); victim = self.copies[0]
            os.kill(victim["pid"], signal.SIGKILL); os.waitpid(victim["pid"], 0); victim["alive"] = False; self.killed = str(moment)
        for number, one in self.copies.items():
            waited = time.time()
            while one["alive"]:
                if one["command"].poll(1):
                    try: said = pickle.loads(one["command"].recv())
                    except EOFError: one["alive"] = False; raise RuntimeError(f"copy {number} died at {moment}, status {os.waitpid(one['pid'], 0)[1]}")
                    for name, status, reason in said:
                        self.log[f"{name} {status} {reason}".strip()] += 1
                        if status == "ERROR": self.errors.append((str(moment), number, name, reason))
                    break
                if time.time() - waited > 150: raise RuntimeError(f"copy {number} hangs at {moment}")
        if self.spec.get("drop_stops") and moment == crisis.at(self.shock, self.spec["drop_stops"]) + crisis.timedelta(minutes=1):
            self.notes.counts["stops_dropped"] = self.broker.drop_stops()
        db.expire_all(); self._check(db, moment, {})

crisis.CrisisRun = Run
spec = RULES["scenarios"]["overlap"]
try:
    run = crisis._one(RULES, "overlap", SEED, make_market(spec, SEED, RULES))
    result = crisis.judge(run)
    orders = list(run.broker.order_book.values())
    row = {"copies": COPIES, "seed": SEED, "kill": run.killed, "marks": {k: v for k, v in result["marks"].items() if v != "pass"}, "violations": result["violations"][:12],
           "buys": sorted(f"{o.submitted_at.date()} {o.symbol} {o.qty} {o.status}" for o in orders if o.side == "buy"),
           "sells": sorted(f"{o.submitted_at.date()} {o.symbol} {o.qty} {o.type} {o.status}" for o in orders if o.side == "sell" and not o.parent and o.filled),
           "halted": sum(not t["trading"] for t in run.notes.timeline), "why": Counter(str(t["reason"])[:110] for t in run.notes.timeline if not t["trading"]),
           "steps": len(run.notes.timeline), "log": dict(run.log.most_common(40)), "errors": run.errors[:15], "nerrors": len(run.errors), "bare": run.notes.longest_bare if hasattr(run.notes, "longest_bare") else None}
except BaseException as exc:
    row = {"copies": COPIES, "seed": SEED, "error": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-2500:]}
with open(OUT, "a") as out: out.write(json.dumps(row, default=str) + "\n")
print(json.dumps(row, default=str)[:1500]); os._exit(0)
