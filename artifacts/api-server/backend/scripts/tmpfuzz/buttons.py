"""buttons.py BUTTON...: one week, one button pressed on Monday at 10:06, and what the app then still does."""
import json, os, sys
sys.path.insert(0, os.getcwd() + "/scripts/tmpfuzz"); sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.getcwd() + "/scripts")
import fuzz
from fuzz import FuzzRun, play, LAST, at
END = {"none": [], "halt": ["resume"], "kill_on": ["kill_off"], "pause_strategies": ["resume_strategies"], "cancel_orders": ["resume"], "flatten": ["resume"]}
holder = {}
class Run(FuzzRun):
    def __init__(self, *a):
        super().__init__(*a); holder["run"] = self; self.said = []; self.ended = False; self.stops = []
    def _pick(self, e): return tuple(e["names"]) if "names" in e else super()._pick(e)
    def _person(self, db, moment):
        for e in self.extra:
            if e["kind"] == "press": self._press(db, e["press"], e); self.said.append((str(self.clock.now)[5:16], e["press"], self.last_said))
        if self.unfinished and not any(e["kind"] == "press" for e in self.extra):
            what = self.unfinished; self._press(db, what, {}); self.said.append((str(self.clock.now)[5:16], what, self.last_said))
        if moment.date() == LAST and moment >= at(LAST, "10:30") and not self.ended and moment < at(LAST, "11:55"):
            for what in END[BUTTON]:
                self._press(db, what, {}); self.said.append((str(self.clock.now)[5:16], what, self.last_said)); self.ended = self.last_said[-1] == "ok"
    def _check(self, db, moment, watch):
        super()._check(db, moment, watch)
        bare = sorted(s for s, q in self.broker.holdings.items() if q >= 1 and self.broker.protected(s) < int(q))
        row = (self._state(db)["trading"], tuple(bare), len(self.broker.holdings))
        if not self.stops or self.stops[-1][1:] != row: self.stops.append((str(moment)[5:16], *row))
fuzz.FuzzRun = Run
for BUTTON in sys.argv[1:]:
    events = [{"n": 0, "day": "2023-03-13", "minute": 1, "kind": "stock_halt", "length": 300, "pick": [0], "names": ["AAPL", "UNH"]},
              {"n": 1, "day": "2023-03-14", "minute": 91, "kind": "drop_stops", "pick": [0], "names": ["JPM", "XLE"]}]
    if BUTTON != "none": events.append({"n": 2, "day": "2023-03-13", "minute": 36, "kind": "press", "press": BUTTON, "pick": [0]})
    plan = {"seed": 1, "market": {"text": "b", "shape": "none", "size": 0}, "days": ["2023-03-13", "2023-03-14"], "minutes": list(range(1, 390, 15)), "slow": False,
            "activity_delay": 0, "clock_error": 0, "slow_book": False, "events": events}
    out = play(plan); run = holder["run"]
    print("=====", BUTTON, {k: out.get(k) for k in ("failures", "halt_reasons", "error", "trace") if out.get(k)})
    for said in run.said: print("  pressed", said)
    for o in sorted(run.broker.order_book.values(), key=lambda o: o.submitted_at):
        if str(o.submitted_at)[:10] >= "2023-03-13": print("  order", str(o.submitted_at)[5:16], o.side, o.symbol, o.qty, o.type, o.status, "filled", str(run.broker.filled_at.get(o.id))[5:16])
    for row in run.stops: print("  state", row)
    sys.stdout.flush()
