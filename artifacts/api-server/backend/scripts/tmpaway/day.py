"""Monday 4 January 2027, 08:00-17:30 ET, through the real jobs at the real schedule's times."""
import __main__ as M
from __main__ import *
from sqlalchemy import text
import signal as sig, collections, types, yfinance as yf, redis
w = World(datetime.combine(date(2026, 12, 31), time(20, 0), tzinfo=ET), saved=OUT)
LOG = open(f"{OUT}/{NAME}.log", "w"); T0 = walltime.time(); NOW = lambda: w.clock.now.astimezone(ET).strftime("%H:%M")
def say(*a): print(NOW(), *a, file=LOG, flush=True)
B = w.broker
before = {k: o.status for k, o in B.order_book.items()}
say("== the app is off; the market and Alpaca go on")
for d in [x for x in WEEK if x < MONDAY]:
    o, c = session_bounds(d)
    for k in range(0, 395, 5): w.clock.advance_to(o + timedelta(minutes=k)); B.advance()
    w.clock.advance_to(c + timedelta(minutes=16)); B.advance(); B.end_session()
    for k, x in B.order_book.items():
        if before.get(k) != x.status: print(d, "while away at Alpaca:", x.symbol, x.side, x.type, str(x.qty), before.get(k), "->", x.status, "filled", str(x.filled), file=LOG, flush=True); before[k] = x.status
w.clock.advance_to(datetime.combine(MONDAY, time(7, 40), tzinfo=ET)); B.advance()

# ---- what is odd about the book on Monday morning
held = sorted(s for s in B.holdings if s not in ("VOO", "SGOV")); bare = held[:2]
for o in B.order_book.values():
    if o.symbol in bare and o.side == "sell" and o.status in {"new", "accepted", "held", "partially_filled"}: o.status = "canceled"
c = sqlite3.connect(w.db.path); c.create_function("sim_now", 0, lambda: w.clock.now.strftime("%Y-%m-%d %H:%M:%S"))
say("held", len(held), held, "| stops cancelled at Alpaca over the holiday:", bare, "| cash", B.cash, {s: str(B.holdings[s]) for s in ("VOO", "SGOV") if s in B.holdings}); c.close()

# ---- stand-ins for what lives outside the app
class FakeRedis:
    store = {}
    @classmethod
    def from_url(cls, *a, **k): return cls()
    def _k(self, k): return k.decode() if isinstance(k, bytes) else str(k)
    def set(self, k, v, nx=False, ex=None, px=None, xx=False, **_):
        k = self._k(k); self._live(k)
        if nx and k in self.store: return None
        self.store[k] = (str(v).encode() if not isinstance(v, bytes) else v, w.clock.now + timedelta(seconds=ex or (px or 0) / 1000 or 10**8)); return True
    def _live(self, k):
        if k in self.store and isinstance(self.store[k], tuple) and self.store[k][1] <= w.clock.now: del self.store[k]
    def get(self, k): k = self._k(k); self._live(k); return self.store[k][0] if k in self.store else None
    def delete(self, *ks): return sum(self.store.pop(self._k(k), None) is not None for k in ks)
    def exists(self, k): return int(self.get(k) is not None)
    def hset(self, k, f=None, v=None, mapping=None): self.store.setdefault(self._k(k), {}).update(mapping or {f: str(v).encode()}); return 1
    def hget(self, k, f): return self.store.get(self._k(k), {}).get(f)
    def hgetall(self, k): return dict(self.store.get(self._k(k), {}))
    def scan_iter(self, match=None, **k): import fnmatch; return [x.encode() for x in list(self.store) if fnmatch.fnmatch(x, match or "*")]
    def keys(self, p="*"): return self.scan_iter(p)
    def info(self, *a): return {"uptime_in_seconds": max(1, int((w.clock.now - datetime.combine(MONDAY, time(7, 45), tzinfo=ET)).total_seconds()))}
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
    def __getattr__(self, name): say("?? redis", name); raise redis.RedisError(name)
class Pipe:
    def __init__(self, c): self.c, self.todo = c, []
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __getattr__(self, name): return lambda *a, **k: (self.todo.append((name, a, k)), self)[1]
    def execute(self): out = [getattr(self.c, n)(*a, **k) for n, a, k in self.todo]; self.todo = []; return out
import threading
redis.Redis.from_url = FakeRedis.from_url
jobs._acquire_job_lock = lambda name: types.SimpleNamespace(release=lambda: None, redis=FakeRedis())
def frame(s, start=None, end=None, period=None, **k):
    f = w.store.daily_history(s, w.clock.now) if s in SYMS else pd.DataFrame(columns=["open", "high", "low", "close", "adjusted_close", "volume"])
    f = f.rename(columns={"open": "Open", "high": "High", "low": "Low", "close": "Close", "volume": "Volume"}); f.index = pd.DatetimeIndex(f.index, name="Date")
    if start is not None: f = f[f.index >= pd.Timestamp(str(start)[:10])]
    return f
class Ticker:
    def __init__(self, s, *a, **k): self.s = s
    @property
    def dividends(self):
        q = [d for d in DIVIDENDS.get(self.s, {}) if d <= w.clock.now.date()]; return pd.Series([DIVIDENDS[self.s][d] for d in q], index=pd.DatetimeIndex(q).tz_localize("America/New_York"), dtype=float)
    calendar, news, info = {}, [], {}
    def history(self, **k): return frame(self.s, **k)
    def get_earnings_dates(self, limit=12): return pd.DataFrame()
def download(t, **k):
    L = t.replace(",", " ").split() if isinstance(t, str) else list(t); d = pd.concat({s: frame(s, **k) for s in L}, axis=1); d.columns = d.columns.swaplevel(0, 1); return d
yf.Ticker, yf.download = Ticker, download

p = w.enter()
from app.services import stock_learning_cycle as SL
REAL = next(o for t, n, o in p._undo if t is SL and n == "evaluate_launch_admission_prerequisites"); GATES = {"last": None}
def gates(db, *, now=None):
    out = REAL(db, now=now)
    if os.environ.get("DEBUG") and "unavailable" in str(out["recovery_state"].get("reason")):
        real_gate = SL._gate; seen = []
        def spy(status, **k):
            if sys.exc_info()[0] and "recovery" in str(k.get("reason")): seen.append(traceback.format_exc()[-900:])
            return real_gate(status, **k)
        SL._gate = spy; REAL(db, now=now); SL._gate = real_gate; say(*seen)
    bad = {k: v.get("reason") for k, v in out.items() if v.get("status") != "pass"}
    if bad != GATES["last"]: GATES["last"] = bad; say("LAUNCH CHECKS", "all pass" if not bad else bad, {k: str(out[k].get("evidence"))[:500] for k in bad})
    return out
p.set(SL, "evaluate_launch_admission_prerequisites", gates if os.environ.get("REALGATES", "1") == "1" else SL.evaluate_launch_admission_prerequisites)
from app.services import deployment_monitor as DM, readiness as RD
for _f, _n in (("_check_redis", "Redis"), ("_check_celery_workers", "Celery workers"), ("_check_celery_beat", "Celery beat scheduler")):
    p.set(DM, _f, lambda n=_n: {"name": n, "status": "ready", "message": "healthy (stand-in)", "details": {"workers": ["w1"], "configured": True, "reachable": True, "count": 1}})
p.set(RD, "_bounded_worker_ping", lambda *a, **k: ({"w1": {"ok": "pong"}}, None))
SENT = []
from app.services import stock_paper_ledger as _L
for _n, _m in list(sys.modules.items()):  # every module that took its own copy of the name
    if _n.startswith("app.") and "active_paper_gateway" in vars(_m): p.set(_m, "active_paper_gateway", lambda: w.broker)
    if _n.startswith("app.") and "AlpacaPaperClient" in vars(_m) and _n != "app.services.stock_paper_ledger": p.set(_m, "AlpacaPaperClient", lambda *a, **k: w.broker)
p.set(_L.AlpacaPaperClient, "__new__", lambda cls, *a, **k: w.broker)
from celery.app.task import Task
def apply_async(self, args=None, kwargs=None, countdown=0, queue=None, **o):
    SENT.append((w.clock.now + timedelta(seconds=countdown or 0), self.name.split(".")[-1], args or (), kwargs or {})); return types.SimpleNamespace(id=f"sent-{len(SENT)}")
Task.apply_async = apply_async; Task.delay = lambda self, *a, **k: apply_async(self, a, k)
celery_app.send_task = lambda name, args=(), kwargs=None, countdown=0, **o: SENT.append((w.clock.now + timedelta(seconds=countdown or 0), name.split(".")[-1], args, kwargs or {}))
from app.models import Notification, RiskRule, StockPaperRecoveryState, AuditLog
from app.models.stock_paper import StockPaperOrder, StockPaperAccount, StockPaperPosition
from app.services import target_weight_book as T, stock_paper_ledger as L, vm_memory
from app.services.seed import seed_defaults
from app.services.notifications import create_notification
def dt(day, h, m): return datetime.combine(day, time(h, m), tzinfo=ET).astimezone(UTC)
if True:
  with w.db.sessions() as db:
    a = L.active_paper_account(db); px = B.marks["XLE"] if "XLE" in B.marks else B._mark("XLE"); px = D(str(px)).quantize(D("0.01"))
    db.add(StockPaperOrder(account_id=a.id, client_order_id="left-over-1", symbol="XLE", side="buy", status="reserved", quantity=D(2), limit_price=px, reserved_cash=px * 2,
                           source="paper_exploration", order_type="limit", time_in_force="day", created_at=dt(date(2026, 12, 31), 15, 48).replace(tzinfo=None)))
    for cat, sev, src, title in (("scheduled_job", "warning", "daily_news_import", "Scheduled job failed: daily_news_import"), ("system", "warning", "vm_memory", "Memory above 70%"),
                                 ("scheduled_job", "critical", "paper_trading_signal_job", "Scheduled job failed: paper_trading_signal_job")):
        create_notification(db, category=cat, severity=sev, source=src, title=title, message="left open from 31 December", entity_type="job", payload={"job": src})
    db.commit()

STATE = {"orders": {}, "alerts": {}, "misc": None}
def watch(job):
    with w.db.sessions() as db:
        for o in db.query(StockPaperOrder).order_by(StockPaperOrder.id):
            k = (o.status,); old = STATE["orders"].get(o.id)
            if old != k: STATE["orders"][o.id] = k; (STATE["misc"] is not None) and say(f"ORDER {job}: #{o.id} {o.symbol} {o.side} {float(o.quantity):g} {o.leg_role or o.order_class or ''} {o.source} limit={o.limit_price} stop={o.stop_price} {old and old[0]} -> {o.status} {o.rejection_reason if hasattr(o, 'rejection_reason') else ''}")
        for n in db.query(Notification).order_by(Notification.id):
            k = (n.status, n.severity, n.title); old = STATE["alerts"].get(n.id)
            if old != k: STATE["alerts"][n.id] = k; (STATE["misc"] is not None) and say(f"ALERT {job}: #{n.id} {old and old[0]} -> {n.status} [{n.severity}] {n.source}: {n.title} | {str(n.message)[:260]}")
        a = L.active_paper_account(db); r = db.get(StockPaperRecoveryState, 1); rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).first()
        m = (a.status, bool(a.reconciliation_required), a.halt_reason, r and r.status, r and r.pause_reason, bool((rule.value or {}).get("kill_switch_enabled")))
        if m != STATE["misc"]: say(f"STATE {job}: account={m[0]} review={m[1]} halt={m[2]} | recovery={m[3]} {m[4]} | kill switch={m[5]}"); STATE["misc"] = m
TICK = [w.clock.now + timedelta(minutes=1)]
class TooSlow(BaseException): pass
def alarm(*a): raise TooSlow()
sig.signal(sig.SIGALRM, alarm); TALLY = collections.defaultdict(collections.Counter); COST = collections.Counter(); LAST = {}
FED = {"daily_market_data_import", "intraday_market_data_import", "iex_research_collection_job", "delayed_sip_collection_job"}  # the invented feed stands in
HEAVY = {"meta_label_retrain_job", "strategy_discovery_job", "experiment_engine_job", "nightly_backtest_job", "research_lab_job"}
def run(name, args=(), kwargs=None):
    if name in FED: TALLY[name]["replaced by the invented feed"] += 1; return
    if name in HEAVY: TALLY[name]["not run (hours of research)"] += 1; return
    w.clock.advance_to(min(w.clock.now + timedelta(seconds=1.3), TICK[0])); t = walltime.time(); sig.alarm(90)
    try: r = getattr(jobs, name)(*args, **(kwargs or {})); k = str(r.get("status") if isinstance(r, dict) else type(r).__name__); reason = (r.get("reason") or r.get("error")) if isinstance(r, dict) else None
    except TooSlow: k, reason, r = "TOO SLOW", "stopped after 90 s", None
    except Exception as e: k, reason, r = "CRASH", f"{type(e).__name__}: {str(e)[:200]} @ {[f'{f.filename.split(chr(47)+chr(97)+chr(112)+chr(112)+chr(47))[-1]}:{f.lineno}' for f in traceback.extract_tb(e.__traceback__)][-3:]}", None
    finally: sig.alarm(0)
    COST[name] += walltime.time() - t; TALLY[name][f"{k}: {str(reason)[:150]}" if reason else k] += 1
    if (k, reason) != LAST.get(name) and (k in ("CRASH", "TOO SLOW", "failed", "error") or name in ("paper_trading_signal_job", "explained_halt_auto_resume_job", "paper_auto_revalidation_job", "target_weight_rebalance_job", "self_healing_job")): say(f"JOB {name}: {k} {reason or ''}")
    LAST[name] = (k, reason)
    if name == "stock_monitoring_job" and isinstance(r, dict):
        with w.db.sessions() as db:
            from app.models import StockMonitoringSnapshot as SMS
            x = db.query(SMS).order_by(SMS.id.desc()).first(); bad = {c["key"]: f"{c['status']}: {str(c.get('message'))[:140]}" for c in (x.checks or []) if c["status"] in ("breach", "warning")}
            if bad != LAST.get("~m"): LAST["~m"] = bad; say("MONITOR", bad or "clear")
    if name == "paper_trading_signal_job" and r:
        for x in r.get("results") or []:
            if x.get("signal_action") in ("BUY", "SELL") and x.get("status") in ("submitted", "failed", "deferred") or x.get("order_id"): say("  SIGNAL", x.get("symbol"), x.get("strategy"), x.get("signal_action"), x.get("gated_action"), x.get("status"), str(x.get("reason"))[:160])
        TALLY["~ why no order"].update(f"{x.get('signal_action')} {x.get('status')}: {str(x.get('reason'))[:70]}" for x in r.get("results") or [] if x.get("signal_action") in ("BUY", "SELL"))
    watch(f"{name}")

say("== start"); watch("before"); 
with w.db.sessions() as db: seed_defaults(db); db.commit(); w.feed.load_daily(db, w.clock.now); w.memo.forget(); M.evidence.pin_session_inputs(w.store, w.clock.now)
watch("seed_defaults")
from app.tasks import catchup
schedule = dict(celery_app.conf.beat_schedule); say("beat entries", len(schedule), "missing stock monitor (own loop)" if "stock-monitoring-job" not in schedule else "")
q = catchup.queue_missed_jobs_from_store(FakeRedis(), schedule, celery_app.send_task, now=w.clock.now, session_factory=w.db.sessions); say("catch-up queued", [(x["entry"], x["countdown"]) for x in q])
opened, closed = session_bounds(MONDAY); start = datetime.combine(MONDAY, time(8), tzinfo=ET).astimezone(UTC); end = start + timedelta(hours=9, minutes=30); fed = False
MON = int(os.environ.get("MON", "1")); STOP_AT = os.environ.get("UNTIL"); moment = start
while moment <= end and (not STOP_AT or moment.astimezone(ET).strftime("%H:%M") <= STOP_AT):
    w.clock.advance_to(moment); TICK[0] = moment + timedelta(seconds=58); B.advance(); et = moment.astimezone(ET); minute = int((moment - start).total_seconds() // 60)
    with w.db.sessions() as db:
        if not fed and et.time() >= time(8, 15): w.feed.load_daily(db, moment); w.memo.forget(); M.evidence.pin_session_inputs(w.store, moment); fed = True
        if moment == opened: w.feed.drop_minutes(db)
        if moment < opened: db.execute(text("update intraday_bars set last_verified_at=:n"), {"n": moment.replace(tzinfo=None).isoformat(sep=" ")}); db.commit()
        if opened <= moment < closed + timedelta(minutes=3): w.feed.load_minutes(db, moment)
        if et.time() == time(17, 15): w.memo.forget(); w.feed.load_daily(db, moment)
    if et.hour == 16 and et.minute == 15: B.end_session()
    from app.services.stock_recovery import run_stock_watchdog
    with w.db.sessions() as db: run_stock_watchdog(db)
    watch("watchdog")
    for name, entry in schedule.items():
        s = entry["schedule"]; job = entry["task"].split(".")[-1]
        due = (et.minute in s.minute and et.hour in s.hour and (et.weekday() + 1) % 7 in s.day_of_week and et.day in s.day_of_month and et.month in s.month_of_year) if hasattr(s, "minute") else minute % max(1, int(getattr(s, "total_seconds", lambda: s)() // 60)) == 0
        if due: run(job, entry.get("args", ()), entry.get("kwargs"))
    if "stock-monitoring-job" not in schedule and minute % MON == 0: run("stock_monitoring_job")
    for item in sorted([x for x in SENT if x[0] <= moment], key=lambda x: x[0]): SENT.remove(item); run(item[1], item[2], item[3])
    if minute % 10 == 5:
        with w.db.sessions() as db: gates(db, now=w.clock.now); db.rollback()
    if minute % 30 == 0: print(NOW(), f"{walltime.time()-T0:.0f}s", flush=True)
    moment += timedelta(minutes=1)
say("== end"); say("held", {s: str(x) for s, x in sorted(B.holdings.items())}); say("bare at Alpaca:", [s for s in B.holdings if s not in ("VOO", "SGOV") and B.protected(s) < B.holdings[s]])
for o in B.order_book.values():
    if o.submitted_at >= start - timedelta(hours=1): say("AT ALPACA", o.submitted_at.astimezone(ET).strftime("%H:%M"), o.symbol, o.side, str(o.qty), o.type, o.order_class, o.limit_price, o.stop_price, o.status, "filled", str(o.filled))
for x in B.rejections:
    if x["at"] >= "2027": say("REFUSED BY ALPACA", x)
for k in sorted(TALLY): say("TALLY", k, f"{COST[k]:.0f}s", dict(TALLY[k].most_common(8)))
say("unsent work left", collections.Counter(x[1] for x in SENT)); w.frozen.__exit__(None, None, None); w.save(OUT + "/" + NAME) if os.path.isdir(OUT + "/" + NAME) else None
print("day done", flush=True); LOG.flush(); shutil.rmtree(os.path.dirname(w.db.path), ignore_errors=True); os._exit(0)
