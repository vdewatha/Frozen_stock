"""Run the app's real beat schedule on a simulated clock against in-process stand-ins for every outside service.
usage (backend folder):  jan.py OUTDIR FIRST LAST      e.g. 2026-12-28 2027-01-29
Every job is the app's own. Thinned: what runs each minute runs every STEP minutes in the session, hourly outside it."""
import json, os, sys, time as walltime, tomllib, traceback, warnings, logging, types, threading, collections, pickle, signal as sig
warnings.filterwarnings("ignore"); HERE = os.path.dirname(os.path.abspath(__file__)); sys.path[:0] = [os.path.join(HERE, "shim"), "."]
OUT, FIRST, LAST = sys.argv[1:4]; os.makedirs(OUT, exist_ok=True); STEP = int(os.environ.get("STEP", "5"))
E = tomllib.load(open("../../../.replit", "rb"))["userenv"]
for name, v in {**E["shared"], **E["production"]}.items():
    if name not in {"ENVIRONMENT", "CLERK_ROLE_MAPPINGS"} and not any(m in name for m in ("KEY", "SECRET", "TOKEN", "PASSWORD", "DATABASE", "REDIS", "URL")): os.environ[name] = str(v)
SYMS = os.environ.get("SYMS", "SPY,QQQ,IWM,DIA,XLK,XLF,AAPL,MSFT,NVDA,JPM,XOM,KO").split(",")
os.environ.update({"ENVIRONMENT": "local", "ALLOW_LIVE_TRADING": "false", "PAPER_ALPACA_API_KEY": "soak-fake", "PAPER_ALPACA_API_SECRET": "soak-fake", "DATABASE_URL": f"sqlite:///{OUT}/unused.sqlite",
                   "REDIS_URL": "redis://127.0.0.1:1/0", "PAPER_EXECUTION_SYMBOLS": json.dumps(SYMS), "PAPER_BUILD_ID": "jan", "PAPER_BOOT_ID": "jan1", "OMP_NUM_THREADS": "1", "HOME": OUT, "FRED_API_KEY": "soak-fake",
                   "ACTIVE_PAPER_BROKER": "alpaca_paper", "ACTIVE_MARKET_DATA_PROVIDER": "alpaca_iex", "ALPACA_PAPER_ZERO_COMMISSION_CONTRACT": "true", "ALPACA_ACTIVITY_SSE_ENABLED": "true"})
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
from app.services.market_simulator.clock import ET, UTC, SimClock, frozen_time, _fakes
from app.services.market_simulator.database import SimDatabase
from app.services.exchange_sessions import session_bounds, is_nyse_session
START = datetime.combine(date.fromisoformat(FIRST), time(*map(int, os.environ.get("FROM", "06:00").split(":"))), tzinfo=ET); CLOCK = SimClock(START); FAKE = _fakes(CLOCK)
import httpx, redis, requests.adapters, urllib.request, yfinance as yf, soakmarket as M
# ---- the outside world
src = open(os.path.join(HERE, "server.py")).read(); src = src[:src.index("CTL={")]; SV = types.ModuleType("fakeserver"); SV.__file__ = os.path.join(HERE, "server.py"); exec(compile(src, "server.py", "exec"), SV.__dict__)
SV.now = lambda: CLOCK.now
for m in (SV, M, yf): m.datetime = FAKE["datetime"]
CALLS = collections.Counter(); MISSING = collections.Counter()
CL = threading.RLock()
def sleep(s=0):
    with CL: CLOCK.advance_to(CLOCK.now + timedelta(seconds=max(0, float(s))))
SP500 = sorted(set(SYMS) | {"AMZN", "GOOGL", "META", "V", "MA", "PG", "HD", "COST", "WMT", "PEP", "CVX", "LLY", "MRK", "ABBV", "CRM", "AMD"} - {"SPY", "QQQ", "IWM", "DIA", "XLK", "XLF"})
def outside(method, url, body):
    from urllib.parse import urlsplit, parse_qs, unquote
    u = urlsplit(url); q = {k: v[0] for k, v in parse_qs(u.query).items()}; path = unquote(u.path); CALLS[f"{method} {u.netloc}{'/'.join(path.split('/')[:4])}"] += 1; sleep(.12)
    j = lambda c, b: (c, "application/json", b"" if b is None else json.dumps(b).encode())
    if u.netloc == "paper-api.alpaca.markets":
        if path == "/v2beta1/events/activities":
            return 200, "text/event-stream", b"".join(b"data: " + json.dumps({"ref_id": a["id"].split("::")[-1], "event_id": a["id"], "at": a.get("transaction_time") or a["date"] + "T00:00:00Z", "activity_type": "TRD" if a["activity_type"] == "FILL" else a["activity_type"], "details": {}, "net_amount": a.get("net_amount")}).encode() + b"\n\n" for a in SV.B.acts)
        SV.tick(); return j(*SV.trade(method, path, q, json.loads(body) if body else None))
    if u.netloc == "data.alpaca.markets" and path == "/v2/stocks/bars": return j(200, SV.bars(q))
    if u.netloc == "data.alpaca.markets" and path == "/v1beta1/news": return j(200, SV.news(q))
    if "constituents" in path or "sp500" in path or "components" in path: return 200, "text/csv", ("date,tickers\n2026-12-01,\"" + ",".join(SP500) + "\"\n").encode()
    if u.netloc == "en.wikipedia.org": return 200, "text/plain", "\n".join("{{NyseSymbol|%s}}" % x for x in [*SP500, *("Q" + chr(65 + i // 26) + chr(65 + i % 26) for i in range(470))]).encode()
    if u.netloc == "fred.stlouisfed.org" and "id" in q:
        f = M.daily("^VIX" if "VIX" in q["id"] else "^IRX").close.loc[:str(CLOCK.now.date() - timedelta(days=1))].tail(900)
        return 200, "text/csv", (f"observation_date,{q['id']}\n" + "\n".join(f"{i:%Y-%m-%d},{v:.2f}" for i, v in f.items())).encode()
    MISSING[f"{method} {u.netloc}{path[:60]}"] += 1; return 503, "text/plain", b"offline"
def handle(self, request):
    c, ct, b = outside(request.method, str(request.url), request.read()); return httpx.Response(c, headers={"content-type": ct}, content=b, request=request)
httpx.HTTPTransport.handle_request = handle
async def ahandle(self, request):
    c, ct, b = outside(request.method, str(request.url), await request.aread()); return httpx.Response(c, headers={"content-type": ct}, content=b, request=request)
httpx.AsyncHTTPTransport.handle_async_request = ahandle
def rsend(self, request, **k):
    c, ct, b = outside(request.method, request.url, request.body); r = requests.Response(); r.status_code, r._content, r.url, r.request = c, b, request.url, request; r.headers["Content-Type"] = ct; r.encoding = "utf-8"; return r
requests.adapters.HTTPAdapter.send = rsend
def uopen(self, full, data=None, *a, **k):
    import io, email.message, urllib.response
    url = getattr(full, "full_url", full); c, ct, b = outside(full.get_method() if hasattr(full, "get_method") else "GET", url, getattr(full, "data", None) or data)
    h = email.message.Message(); h["Content-Type"] = ct
    if c >= 400: raise urllib.error.HTTPError(url, c, "offline", h, io.BytesIO(b))
    return urllib.response.addinfourl(io.BytesIO(b), h, url, c)
urllib.request.OpenerDirector.open = uopen
class FakeRedis:
    store = {}
    @classmethod
    def from_url(cls, *a, **k): return cls()
    def _k(self, k): return k.decode() if isinstance(k, bytes) else str(k)
    def set(self, k, v, nx=False, ex=None, px=None, xx=False, **_):
        k = self._k(k); self._live(k)
        if nx and k in self.store: return None
        self.store[k] = (str(v).encode() if not isinstance(v, bytes) else v, CLOCK.now + timedelta(seconds=ex or (px or 0) / 1000 or 10**8)); return True
    def _live(self, k):
        if k in self.store and isinstance(self.store[k], tuple) and self.store[k][1] <= CLOCK.now: del self.store[k]
    def get(self, k): k = self._k(k); self._live(k); return self.store[k][0] if k in self.store else None
    def delete(self, *ks): return sum(self.store.pop(self._k(k), None) is not None for k in ks)
    def exists(self, k): return int(self.get(k) is not None)
    def hset(self, k, f=None, v=None, mapping=None): self.store.setdefault(self._k(k), {}).update(mapping or {f: str(v).encode()}); return 1
    def hget(self, k, f): return self.store.get(self._k(k), {}).get(f)
    def hgetall(self, k): return dict(self.store.get(self._k(k), {}))
    def scan_iter(self, match=None, **k): import fnmatch; return [x.encode() for x in list(self.store) if fnmatch.fnmatch(x, match or "*")]
    def keys(self, p="*"): return self.scan_iter(p)
    def info(self, *a): return {"uptime_in_seconds": max(1, int((CLOCK.now - START).total_seconds()))}
    def ping(self): return True
    def close(self): pass
    def llen(self, k): return 0
    def expire(self, *a, **k): return True
    def ttl(self, k): return 60
    def pipeline(self, *a, **k): return Pipe(self)
    def hincrby(self, k, f, n=1): v = int(self.hget(k, f) or 0) + int(n); self.hset(k, f, v); return v
    def hsetnx(self, k, f, v): return 0 if self.hget(k, f) is not None else self.hset(k, f, v)
    def eval(self, script, n, *a):
        if self.get(a[0]) == (a[1] if isinstance(a[1], bytes) else str(a[1]).encode()): return self.delete(a[0]) if "del" in script else 1
        return 0
    def lock(self, name, **k): return types.SimpleNamespace(acquire=lambda *a, **k: True, release=lambda: None, redis=self, owned=lambda: True, extend=lambda *a, **k: True, reacquire=lambda: True)
    def __getattr__(self, name): raise redis.RedisError(name)
class Pipe:
    def __init__(self, c): self.c, self.todo = c, []
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __getattr__(self, name): return lambda *a, **k: (self.todo.append((name, a, k)), self)[1]
    def execute(self): out = [getattr(self.c, n)(*a, **k) for n, a, k in self.todo]; self.todo = []; return out
redis.Redis.from_url = FakeRedis.from_url
# ---- the app
import app.tasks.jobs as jobs
from app.tasks.celery_app import celery_app
from app.core.config import settings
from app.db import session as app_session
import pkgutil, importlib, app.services
for m in pkgutil.iter_modules(app.services.__path__):
    if m.name != "market_simulator":
        try: importlib.import_module("app.services." + m.name)
        except Exception as e: print("import", m.name, repr(e)[:100])
DB = SimDatabase(CLOCK); app_session.SessionLocal.configure(bind=DB.engine); S = app_session.SessionLocal
frozen = frozen_time(CLOCK); frozen.__enter__(); [setattr(m, "datetime", FAKE["datetime"]) for m in (SV, M, yf)]
for v in {id(getattr(m, "time", None)): getattr(m, "time", None) for n, m in list(sys.modules.items()) if n.startswith("app.") and m}.values():
    if type(v).__name__ == "SimTime": v.sleep = sleep  # the app's waits move the simulated clock; libraries keep the real one
jobs._acquire_job_lock = lambda name: types.SimpleNamespace(release=lambda: None, redis=FakeRedis())
from app.services import deployment_monitor as DM, readiness as RD, vm_memory, stock_monitoring as SM
for f, n in (("_check_redis", "Redis"), ("_check_celery_workers", "Celery workers"), ("_check_celery_beat", "Celery beat scheduler")):
    setattr(DM, f, lambda n=n: {"name": n, "status": "ready", "message": "healthy (stand-in)", "details": {"workers": ["w1"], "configured": True, "reachable": True, "count": 1}})
RD._bounded_worker_ping = lambda *a, **k: ({"w1": {"ok": "pong"}}, None); SM._worker_scheduler_health = lambda _db: []
vm_memory.read_memory = lambda *a, **k: None; vm_memory.memory_check = lambda *a, **k: None
import sklearn.ensemble as PM
_forest = PM.RandomForestClassifier; PM.RandomForestClassifier = lambda **k: _forest(**{**k, "n_estimators": 3, "n_jobs": 1})
SENT = []
from celery.app.task import Task
def apply_async(self, args=None, kwargs=None, countdown=0, queue=None, **o):
    SENT.append((CLOCK.now + timedelta(seconds=countdown or 0), self.name.split(".")[-1], args or (), kwargs or {})); return types.SimpleNamespace(id=f"sent-{len(SENT)}")
Task.apply_async = apply_async; Task.delay = lambda self, *a, **k: apply_async(self, a, k)
celery_app.send_task = lambda name, args=(), kwargs=None, countdown=0, **o: (SENT.append((CLOCK.now + timedelta(seconds=countdown or 0), name.split(".")[-1], args or (), kwargs or {})), types.SimpleNamespace(id=f"sent-{len(SENT)}"))[1]
LOG = open(f"{OUT}/log.txt", "a"); NOW = lambda: CLOCK.now.astimezone(ET).strftime("%m-%d %H:%M")
def say(*a): print(NOW(), *a, file=LOG, flush=True)
COST = collections.Counter(); RUNS = open(f"{OUT}/runs.jsonl", "a"); STATE = {}; SKIP = set(filter(None, os.environ.get("SKIP", "").split(",")))
DONE = set()
class TooSlow(BaseException): pass
def alarm(*a): raise TooSlow()
import faulthandler; faulthandler.register(sig.SIGUSR1)
sig.signal(sig.SIGALRM, alarm); LIMIT = int(os.environ.get("LIMIT", "1500"))
def run(name, args=(), kwargs=None):
    if name in SKIP: return
    if name == "daily_feature_generation" and NOW()[6:8] == "02": return  # the same job again at 17:45; twelve stocks take minutes
    if name == "strategy_learning_scope_job":  # the same 148 settings are queued by every import; once a day is enough here
        k = (NOW()[:5], str(args), str(kwargs))
        if k in DONE: return
        DONE.add(k)
    sleep(.5); t = REAL(); sig.alarm(LIMIT)
    try:
        r = getattr(jobs, name)(*args, **(kwargs or {})); k = str(r.get("status") if isinstance(r, dict) else type(r).__name__); reason = (r.get("reason") or r.get("error")) if isinstance(r, dict) else None
    except TooSlow: k, reason, r = "TOO SLOW", f"stopped after {LIMIT} s", None
    except Exception as e: k, reason, r = "CRASH", f"{type(e).__name__}: {str(e)[:300]} @ {[f'{f.filename.split(chr(47)+chr(97)+chr(112)+chr(112)+chr(47))[-1]}:{f.lineno}' for f in traceback.extract_tb(e.__traceback__)][-4:]}", None
    finally: sig.alarm(0)
    x = REAL() - t; COST[name] += x
    def brief(v, depth=0):
        if isinstance(v, dict): return {str(a): brief(b, depth + 1) for a, b in list(v.items())[:14]} if depth < 2 else f"{{{len(v)}}}"
        if isinstance(v, (list, tuple, set)): return f"[{len(v)}]"
        return v if isinstance(v, (int, float, bool, type(None))) else str(v)[:160]
    RUNS.write(json.dumps({"at": NOW(), "job": name, "s": round(x, 1), "status": k, "reason": str(reason)[:400] if reason else None, "r": brief(r)}) + "\n"); RUNS.flush()
    if k in ("CRASH", "TOO SLOW", "failed", "error") or x > 60: say(f"JOB {name}: {k} {reason or ''} {x:.0f}s")
    watch(name)
import time as _t
REAL = _t.perf_counter
def watch(job):
    from app.models import RiskRule, StockPaperRecoveryState, Notification
    from app.services import stock_paper_ledger as L
    with S() as db:
        a = L.active_paper_account(db); r = db.get(StockPaperRecoveryState, 1); rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).first()
        m = (a and a.status, a and a.halt_reason, r and r.status, r and r.pause_reason, bool((rule.value or {}).get("kill_switch_enabled")) if rule else None)
        if m != STATE.get("m"): STATE["m"] = m; say(f"STATE after {job}:", *m)
        for n in db.query(Notification).filter(Notification.id > STATE.get("n", 0)).order_by(Notification.id): STATE["n"] = n.id; say(f"ALERT [{n.severity}] {n.source}: {n.title} | {str(n.message)[:220]}")
def save():
    import sqlite3
    t = sqlite3.connect(f"{OUT}/book.sqlite"); s = sqlite3.connect(DB.path); s.backup(t); s.close(); t.close()
def due(s, et): return et.minute in s.minute and et.hour in s.hour and (et.weekday() + 1) % 7 in s.day_of_week and et.day in s.day_of_month and et.month in s.month_of_year
def setup():
    exec(compile(open(os.path.join(HERE, "setup.py")).read(), "setup.py", "exec"), {"__name__": "setup"})
    from app.models import Asset
    with S() as db:
        for a in db.query(Asset): a.is_active = a.symbol in SYMS + ["VOO", "SGOV"]
        db.commit()
def main():
    jobs_first = ["daily_market_data_import", "daily_economic_data_import", "market_events_job"]
    setup(); [run(j) for j in jobs_first]
    from app.services.stock_recovery import run_stock_watchdog
    sched = dict(celery_app.conf.beat_schedule); say("beat entries", len(sched)); moment = START.astimezone(UTC); end = datetime.combine(date.fromisoformat(LAST) + timedelta(days=1), time(5, 30), tzinfo=ET)
    last = {}
    while moment <= end:
        et = moment.astimezone(ET); b = session_bounds(et.date()); inside = bool(b and b[0] - timedelta(minutes=35) <= moment < b[1] + timedelta(minutes=20)); beat = STEP if inside else 60
        if moment > CLOCK.now: CLOCK.advance_to(moment)
        todo = []
        for name, e in sched.items():
            s = e["schedule"]; job = e["task"].split(".")[-1]
            every = (len(s.minute) == 60) if hasattr(s, "minute") else True; gap = 1 if every and hasattr(s, "minute") else 0 if hasattr(s, "minute") else max(1, int(getattr(s, "total_seconds", lambda: s)() // 60))
            if gap:
                if hasattr(s, "minute") and not (et.hour in s.hour and (et.weekday() + 1) % 7 in s.day_of_week): continue
                if (moment - last.get(name, moment - timedelta(days=9))).total_seconds() >= 60 * max(gap, beat) and et.minute % min(beat, 60) == 0: last[name] = moment; todo.append((e, job))
            elif due(s, et): todo.append((e, job))
        if et.minute % beat == 0:
            if inside:
                if not STATE.get("inside"): run("stock_paper_broker_reconciliation_job"); run("stock_monitoring_job")
                with S() as db: run_stock_watchdog(db)
                watch("watchdog")
            STATE["inside"] = inside
            if "stock-monitoring-job" not in sched: todo.append(({}, "stock_monitoring_job"))
        for e, job in todo: run(job, e.get("args", ()), e.get("kwargs"))
        for item in sorted([x for x in SENT if x[0] <= CLOCK.now], key=lambda x: x[0]): SENT.remove(item); run(item[1], item[2], item[3])
        if et.hour == 23 and et.minute == 55: save(); print(NOW(), f"{REAL():.0f}s", {k: round(v) for k, v in COST.most_common(6)}, "equity", SV.equity(), len(SV.B.pos), "held", flush=True)
        moment += timedelta(minutes=1)
    save(); say("cost", dict(COST.most_common(30))); say("calls", dict(CALLS)); say("missing", dict(MISSING)); say("unsent", collections.Counter(x[1] for x in SENT))
if __name__ == "__main__":
    logging.getLogger().setLevel(logging.CRITICAL)
    try: main()
    except BaseException as e: traceback.print_exc(); save()
    sys.stdout.flush(); os._exit(0)
