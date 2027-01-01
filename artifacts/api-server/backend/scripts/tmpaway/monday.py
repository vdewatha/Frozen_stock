"""Rehearse Monday 4 January 2027: build a December book with the app's own cycle, then run the real beat schedule.
usage (backend folder of the combined branch, .replit values in the environment):
  monday.py book OUTDIR        December 1-31, saved
  monday.py day OUTDIR [NAME]  Monday 08:00-17:30 ET"""
import json, os, pickle, shutil, sqlite3, sys, time as walltime, tomllib, traceback, warnings, logging
warnings.filterwarnings("ignore"); sys.path.insert(0, ".")
ROOT = os.path.abspath("../../.."); E = tomllib.load(open(ROOT + "/.replit", "rb"))["userenv"]
from app.services.market_simulator import isolation
for name, v in {**E["shared"], **E["production"]}.items():
    if name not in {"ENVIRONMENT", "CLERK_ROLE_MAPPINGS"} and not any(m in name for m in ("KEY", "SECRET", "TOKEN", "PASSWORD", "DATABASE", "REDIS")):
        os.environ[name] = str(v); isolation.PRODUCTION_LIKE_ENV[name] = str(v)
isolation.import_app_without_dotenv()
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
import numpy as np, pandas as pd
from app.core.config import settings
import app.tasks.jobs as jobs
from app.tasks.celery_app import celery_app
from app.services.market_simulator import engine, evidence
from app.services.market_simulator.asof import AsOfStore, session_bounds, DAILY_PUBLICATION_LAG
from app.services.market_simulator.broker import ExecutionAssumptions, SimOrder
from app.services.market_simulator.clock import ET, UTC, sessions_between, SimClock, frozen_time
from app.services.market_simulator.crisis_broker import CrisisBroker
from app.services.market_simulator.database import SimDatabase
from app.services.market_simulator.dataset import Dataset
from app.services.market_simulator.feed import MarketFeed

MODE, OUT = sys.argv[1:3]; NAME = sys.argv[3] if len(sys.argv) > 3 else "day"; os.makedirs(OUT, exist_ok=True)
SYMS = [*settings.paper_execution_symbols, "VOO", "SGOV"]; MONDAY = date.fromisoformat(os.environ.get("DAYOF", "2027-01-04")); SEED = 34; WEEK = sessions_between(date(2027, 1, 4), date(2027, 1, 22))
INDEX = {"SPY", "QQQ", "IWM", "DIA", "VOO"}
DIVIDENDS = {"SGOV": {date(2026, 12, 1): .33, date(2027, 1, 4): .34}, "VOO": {date(2026, 12, 22): 1.79}, "KO": {date(2026, 12, 15): .51}}

def market():
    days = sessions_between(date(2024, 12, 2), date(2027, 1, 5)); frames, bars = {}, {}; n = len(days)
    common = np.random.default_rng(SEED).normal(.0004, .006, n); common[-70:] = np.random.default_rng(SEED + 1).normal(.0011, .004, 70)
    for number, s in enumerate(SYMS):
        r = np.random.default_rng([SEED, number]); m = common * (1 if s in INDEX else r.uniform(.7, 1.3)) + (0 if s in INDEX else r.normal(0, .007, n))
        if s not in INDEX and s != "SGOV":
            for i in range(n):  # short dips inside a rise, so that the dip rules buy, as in December
                if (i + 3 * number) % 29 < 4: m[i] = -.017 + r.normal(0, .003)
                elif (i + 3 * number) % 29 < 12: m[i] += .006
        close = 60 * (1 + number / 4) * np.exp(np.cumsum(m)) if s != "SGOV" else 100.4 + np.array([d.day for d in days]) * .011
        opened = np.r_[close[0], close[:-1]] * np.exp(r.normal(0, .002, n)) if s != "SGOV" else close - .006
        close, opened = close.round(2), opened.round(2); hi = np.maximum(close, opened) * (1 + r.uniform(0, .006, n)); lo = np.minimum(close, opened) * (1 - r.uniform(0, .006, n))
        if s == "SGOV": hi, lo = np.maximum(close, opened), np.minimum(close, opened)
        frames[s] = pd.DataFrame({"open": opened, "high": hi.round(2), "low": lo.round(2), "close": close, "volume": 5e6, "factor": 1.0}, index=pd.Index(days))
        f = frames[s]; beta = 1.0 if s in INDEX else float(np.random.default_rng([64, number]).uniform(.7, 1.3)); parts = []
        for d in WEEK:
            q = np.random.default_rng([65, number, d.day])
            if d > days[-1]:
                gap, move = {6: (-.004, -.024), 7: (.003, .006), 8: (.009, -.003)}.get(d.day, (.001, (-.012, .009, .004)[d.day % 3])); last = float(f["close"].iloc[-1])
                if s == "SGOV": o = last + .005; c = o + .006
                else: o = last * np.exp(beta * gap + q.normal(0, .002)); c = o * np.exp(beta * move + (0 if s in INDEX else q.normal(0, .006)))
                f.loc[d] = [round(o, 2), 0, 0, round(c, 2), 5e6, 1.0]
            k = f.index.get_loc(d); o, c = float(f["open"].iloc[k]), float(f["close"].iloc[k])
            steps = q.normal(0, .0009 if s != "SGOV" else 0, 78); steps += (np.log(c / o) - steps.sum()) / 78; edge = (o * np.exp(np.r_[0, np.cumsum(steps)])).round(2); start = session_bounds(d)[0]
            b = pd.DataFrame({"open": edge[:-1], "high": np.maximum(edge[:-1], edge[1:]) * 1.0003, "low": np.minimum(edge[:-1], edge[1:]) * .9997, "close": edge[1:], "volume": 5e6 / 78}, index=pd.DatetimeIndex([start + timedelta(minutes=5 * x) for x in range(78)]))
            parts.append(b); f.loc[d, ["open", "high", "low", "close"]] = (edge[0], b.high.max(), b.low.min(), edge[-1])
        bars[s] = pd.concat(parts)
    days = list(frames["SPY"].index)
    return Dataset("monday rehearsal (invented)", frames, pd.Series([21.5 if date(2026, 12, 1) <= d <= date(2026, 12, 31) else 17.5 for d in days], index=days), intraday=bars, synthetic=True)

class Broker(CrisisBroker):
    base_url = "https://paper-api.alpaca.markets"
    def asset(self, symbol): return {"symbol": symbol, "tradable": True, "fractionable": True, "status": "active", "class": "us_equity"}
    def clock_(self): return None
    def submit_order(self, payload):
        """Alpaca keeps an order sent while the market is closed for the next session."""
        from app.services.market_simulator import broker as bm
        now, real = self.clock.now, bm.session_bounds; b = real(now.date())
        if b and b[0] <= now < b[1]: return super().submit_order(payload)
        day = now.date() if b and now < b[0] else now.date() + timedelta(days=1)
        while not real(day): day += timedelta(days=1)
        known = set(self.order_book); bm.session_bounds = lambda d: (now, now + timedelta(minutes=1))
        try: raw = super().submit_order(payload)
        finally: bm.session_bounds = real
        for k in set(self.order_book) - known: self.order_book[k].eligible_at = real(day)[0]
        return raw
    def equity(self): return super().equity() - self.cash + self._settled_cash()

KEEP = ("cash", "last_equity", "holdings", "cost", "order_book", "activity", "rejections", "marks", "_advanced_to", "filled_at")
class World:
    def __init__(self, start, saved=None):
        self.clock = SimClock(start); self.store = AsOfStore(market(), self.clock); self.feed = MarketFeed(self.store, SYMS)
        self.db = SimDatabase(self.clock); self.broker = Broker(self.store, self.clock, cash=D(100000), seed=SEED,
            assumptions=ExecutionAssumptions(fee_bps=0, reject_probability=0, delay_probability=.02, delay_seconds=180, partial_fill_probability=float(os.environ.get('PART', '0'))))
        self.memo = evidence.DailyHistoryMemo(); self.log = []
        if saved:
            self.db.engine.dispose(); s, t = sqlite3.connect(saved + "/book.sqlite"), sqlite3.connect(self.db.path); s.backup(t); s.close(); t.close()
            for k, v in pickle.load(open(saved + "/broker.pkl", "rb")).items(): setattr(self.broker, k, v)
            self.feed.restore(pickle.load(open(saved + "/feed.pkl", "rb")))
    def save(self, to):
        t = sqlite3.connect(to + "/book.sqlite"); s = sqlite3.connect(self.db.path); s.backup(t); s.close(); t.close()
        pickle.dump({k: getattr(self.broker, k) for k in KEEP}, open(to + "/broker.pkl", "wb")); pickle.dump(self.feed.state(), open(to + "/feed.pkl", "wb"))
    def enter(self):
        self.iso = isolation.isolated(self.db, {"alpaca_activity_sse_enabled": True, "paper_signal_load_workers": 1, "dev_paper_shorts_enabled": False, "dev_paper_shorts_automation_enabled": False})
        p = self.iso.__enter__(); self.frozen = frozen_time(self.clock); self.frozen.__enter__()
        evidence.clear_live_caches(); evidence.install(p, lambda: self.broker, ()); self.memo.install(p)
        from app.services import paper_venue_qualification as q, stock_monitoring, vm_memory
        p.set(vm_memory, "read_memory", lambda *a, **k: None); p.set(vm_memory, "memory_check", lambda *a, **k: None)
        p.set(stock_monitoring, "_worker_scheduler_health", lambda _db: [])
        v = q.paper_venue_qualification_status; qualified = lambda db, provider: v(db, provider) | {"qualified": True, "activation_authorized": True, "ready_for_paper_admission": True, "evidence_verified_for_current_account": True, "qualification_status": "qualified"}
        for n, m in list(sys.modules.items()):
            if n.startswith("app.") and getattr(m, "paper_venue_qualification_status", None) is v: p.set(m, "paper_venue_qualification_status", qualified)
        return p
    def day_open(self, db, moment):
        self.feed.drop_minutes(db); self.feed.load_daily(db, moment); self.memo.forget(); evidence.pin_session_inputs(self.store, moment)

def dividends(now):
    return lambda symbol: [(d, D(str(a))) for d, a in DIVIDENDS.get(symbol, {}).items() if d <= now.date()]
class NoBars:
    def __getattr__(self, name):
        def none(*a, **k): raise RuntimeError("no tape")
        return none

def topup(w, db, want=20):
    """Bring the book to about twenty stocks through the app's own reserve and send, stops at the broker."""
    from app.models import IntradayBar, Strategy, StrategySignal
    from app.services import stock_paper_ledger as L
    from app.services.stock_paper_autotrader import build_exit_plan
    EXPLORATION_SOURCE = L.EXPLORATION_SOURCE
    active = [s for s in db.query(Strategy).order_by(Strategy.id) if s.strategy_type not in ("passive_arm", "momentum_arm")]
    print("strategies", [(s.id, s.strategy_type, s.current_status) for s in active])
    pick = [s for s in active if s.strategy_type in ("rule_213239cdf2", "rule_7df4090f31", "rule_c8e129d06c", "channel_breakout", "rsi2_pullback", "ibs_mean_reversion")]
    n = len([s for s in w.broker.holdings if s not in ("VOO", "SGOV")]); now = w.clock.now; said = set()
    for i, sym in enumerate(x for x in SYMS if x not in w.broker.holdings and x not in ("VOO", "SGOV", "XLE")):
        if n >= want: break
        bar = db.query(IntradayBar).filter_by(symbol=sym).order_by(IntradayBar.opened_at.desc()).first(); px = D(str(bar.close if bar else w.broker._mark(sym))).quantize(D("0.01")); q = max(D(1), (D(300) / px).to_integral_value(rounding="ROUND_DOWN"))
        for st in pick[i % len(pick):] + pick[:i % len(pick)]:
            try:
                last = db.query(StrategySignal).filter_by(strategy_id=st.id, symbol=sym).order_by(StrategySignal.id.desc()).first()
                g = StrategySignal(strategy_id=st.id, symbol=sym, signal_time=now.replace(tzinfo=None), action="BUY", confidence=D("0.6"), reason="top-up for the rehearsal", features=dict(last.features or {}) if last else {}, created_at=now.replace(tzinfo=None))
                db.add(g); db.commit()
                o = L.reserve_stock_paper_order(db, symbol=sym, side="buy", quantity=q, reference_price=px * D("1.002"), idempotency_key=f"topup:{sym}:{st.id}", source=EXPLORATION_SOURCE, signal_id=g.id, exit_plan=L.build_exit_plan(px, stop_loss_pct=D("0.06"), take_profit_pct=D("0.12")) if hasattr(L, "build_exit_plan") else None)
                L.dispatch_reserved_order(db, o.id, w.broker); n += 1; break
            except Exception as e:
                db.rollback(); k = (type(e).__name__, str(e)[:160])
                if k not in said: said.add(k); print("   top-up", sym, st.strategy_type, *k)
    L.reconcile_stock_paper_account(db, w.broker)

def build_book():
    days = sessions_between(date(2026, 12, 1), date(2026, 12, 31)); w = World(session_bounds(days[0])[0] - timedelta(minutes=60)); w.enter()
    from app.services import stock_paper_ledger as L, target_weight_book as T
    from app.services.seed import seed_defaults, ensure_target_weight_assets
    from app.services.stock_paper_autotrader import run_stock_paper_signal_cycle
    from app.services.stock_exit_rearm import rearm_broker_exits
    from app.services.stock_monitoring import run_stock_monitoring
    with w.db.sessions() as db:
        w.feed.ensure_assets(db); seed_defaults(db); db.commit(); ensure_target_weight_assets(db); db.commit(); w.feed.load_daily(db, w.clock.now)
        L.initialize_stock_paper_account(db, w.broker, activity_contract="alpaca-activities-v2"); db.commit()
    t0 = walltime.time()
    for day in days:
        o, c = session_bounds(day)
        for k, minute in enumerate((-45, 21, 61, 151, 241, 365)):
            moment = o + timedelta(minutes=minute)
            if moment >= c: continue
            w.clock.advance_to(moment); w.broker.advance()
            with w.db.sessions() as db:
                try:
                    if k == 0: w.day_open(db, moment); L.reconcile_stock_paper_account(db, w.broker); run_stock_monitoring(db); T.run_daily(db, now=moment, dividend_fetcher=dividends(moment), bars_client=NoBars()); continue
                    w.feed.load_minutes(db, moment); L.reconcile_stock_paper_account(db, w.broker); rearm_broker_exits(db, w.broker); run_stock_monitoring(db); db.expire_all()
                    if k in (2, 3, 4): T.run_rebalance(db, now=moment)
                    r = run_stock_paper_signal_cycle(db)
                    if day == days[-1] and k == 4:
                        w.clock.advance_to(moment + timedelta(minutes=5)); w.broker.advance(); topup(w, db)
                    if r.get("status") == "skipped": print(day, minute, "cycle skipped", r.get("reason"))
                except Exception as e: db.rollback(); print("!!", day, minute, type(e).__name__, str(e)[:200], [f"{f.filename.split('/app/')[-1]}:{f.lineno}" for f in traceback.extract_tb(e.__traceback__)][-3:])
        w.clock.advance_to(c + DAILY_PUBLICATION_LAG); w.broker.advance(); w.broker.end_session()
        if day == days[-1]:
            with w.db.sessions() as db: w.feed.load_minutes(db, w.clock.now)
        with w.db.sessions() as db: L.reconcile_stock_paper_account(db, w.broker); a = L.active_paper_account(db); print(day, f"{walltime.time()-t0:.0f}s", a.status, a.halt_reason, "cash", a.cash, "equity", a.equity, len(w.broker.holdings), "held", flush=True)
    w.frozen.__exit__(None, None, None); w.save(OUT); print("saved", sorted(w.broker.holdings))

if __name__ == "__main__":
    logging.getLogger("app").setLevel(logging.CRITICAL); isolation.preload_services(); engine.code_commit()
    if MODE == "book": build_book(); sys.stdout.flush(); os._exit(0)
    else:
        import day as _  # B/t34/day.py
