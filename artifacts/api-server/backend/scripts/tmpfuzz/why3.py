"""Why a buy of 8 March moved a day: the state and the cycle's answer at each step, undisturbed and with kills."""
import os, sys
sys.path.insert(0, os.getcwd())
import pytest
from tests import test_killed_at_every_step as t
import app.services.market_simulator.crisis as c
import app.services.stock_paper_autotrader as auto
t.RULES["calendar"] |= {"last_session": "2023-03-14"}
old = c.CrisisRun._check
def check(self, db, moment, watch):
    old(self, db, moment, watch)
    if str(moment)[:10] in ("2023-03-07", "2023-03-08"):
        st = self._state(db)
        from app.models import StrategySignal
        from app.models.models import AuditLog
        n = db.query(StrategySignal).count()
        ev = [(a.event_type, a.action, a.status, str(a.message)[:160]) for a in db.query(AuditLog).order_by(AuditLog.id.desc()).limit(3)]
        print("  ", str(moment)[5:16], st["trading"], str(st.get("reason"))[:100], "signals", n, ev if str(moment)[11:16] in ("14:36", "15:01", "15:36") else "", [r for r in self.decisions[-40:] if r["at"] == moment.isoformat()][:3])
c.CrisisRun._check = check
for kill in (False, True):
    print("KILL", kill); mp = pytest.MonkeyPatch()
    try: t._play(mp, kill=kill)
    finally: mp.undo()
