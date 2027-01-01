"""why.py SEED...: replay a failed sequence and print what the presses answered and how each bare share came about."""
import glob, json, os, sys
sys.path.insert(0, os.getcwd() + "/scripts/tmpfuzz"); sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.getcwd() + "/scripts")
import fuzz
from fuzz import FuzzRun, play, LAST
holder = {}
class Run(FuzzRun):
    def __init__(self, *a): super().__init__(*a); holder["run"] = self; self.lines = []; self.last_line = None
    def _press(self, db, what, e):
        super()._press(db, what, e); line = f"{what}: {self.last_said}"
        if line != self.last_line: self.lines.append(f"{str(self.clock.now)[5:16]} {line}"); self.last_line = line
    def _check(self, db, moment, watch):
        super()._check(db, moment, watch)
        bare = {s: str(q) for s, q in self.broker.holdings.items() if q >= 1 and self.broker.protected(s) < int(q)}
        rep = self.results.get("missing-stop repair") or {}
        from app.models import StockPaperPosition
        known = {p.symbol: str(p.quantity) for p in db.query(StockPaperPosition)} if bare else {}
        st = self._state(db)
        line = f"trading {st['trading']} {str(st.get('reason'))[:90]} | bare {bare} known {({s: known.get(s) for s in bare})} | repair {rep.get('status')} {str(rep.get('reason'))[:80]} {[(x['symbol'], x.get('status'), str(x.get('reason'))[:60], [(l.get('status'), str(l.get('reason'))[:60]) for l in x.get('lots', ())]) for x in rep.get('results', ()) if x['symbol'] in bare]}"
        if line != getattr(self, "old", None): self.lines.append(f"{str(moment)[5:16]} {line}"); self.old = line
fuzz.FuzzRun = Run
rows = {}
for f in ["scripts/tmpfuzz/rows.jsonl"]:
    for l in open(f): r = json.loads(l); rows[r["seed"]] = r
for s in sys.argv[1:]:
    plan = rows[int(s)]["plan"]; out = play(plan); run = holder["run"]
    print("=====", s, [f["what"][:200] for f in out.get("failures", ())], out.get("error"))
    for l in run.lines: print("  ", l[:700])
    for o in sorted(run.broker.order_book.values(), key=lambda o: o.submitted_at):
        if str(o.submitted_at)[:10] in (*plan["days"], "2023-03-16", "2023-03-17"): print("   order", str(o.submitted_at)[5:16], o.side, o.symbol, o.qty, o.type, o.order_class, o.status, "filled", str(run.broker.filled_at.get(o.id))[5:16], "parent", o.parent)
    sys.stdout.flush()
