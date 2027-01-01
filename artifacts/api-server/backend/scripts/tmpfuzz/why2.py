import sys,os; sys.path.insert(0,os.getcwd())
import pytest
from tests import test_killed_at_every_step as t
from app.models import StrategySignal, Strategy
import app.services.market_simulator.crisis as c
real=c.CrisisRun.close_session; seen=[0]
def close(self,day):
    if str(day) in ("2023-03-06","2023-03-07","2023-03-08","2023-03-09"):
        from app.models.models import AuditLog
        with self.session() as db:
            for a in db.query(AuditLog).filter(AuditLog.id>seen[0]).order_by(AuditLog.id):
                seen[0]=a.id
                if a.action=="buy_signal_outcomes": print("   audit",str(a.created_at)[:16],[(o["symbol"],o["strategy"],o["status"],str(o.get("reason"))[:110]) for o in a.payload["outcomes"] if o["status"]!="observed"])
            print("   signals",str(day),sorted(str(x.signal_time)[11:16] for x in db.query(StrategySignal).filter(StrategySignal.symbol=="MSFT",StrategySignal.action=="BUY") if str(x.signal_time)[:10]==str(day)))
    real(self,day)
c.CrisisRun.close_session=close
t.RULES["calendar"]|={"last_session":"2023-03-14"}
for kill in (True,):
    print("KILL",kill); seen[0]=0; mp=pytest.MonkeyPatch(); step=[0]
    old=t._caller
    def who(): return old.__wrapped__() if hasattr(old,"__wrapped__") else old()
    run=None
    import builtins
    class L(list):
        def append(self,x): print("   DEATH",holder["run"].clock.now,x); super().append(x)
    holder={}
    oi=c.CrisisRun.__init__
    def init(self,*a,**k): holder["run"]=self; oi(self,*a,**k)
    c.CrisisRun.__init__=init
    src=open("tests/test_killed_at_every_step.py").read().replace("dead, deaths = [False], []","dead, deaths = [False], L()")
    ns={"__name__":"x","L":L,"__file__":"x"}; exec(compile(src,"app_test.py","exec"),ns); ns["RULES"]["calendar"]|={}
    ns["_play"](mp,kill=kill); mp.undo(); c.CrisisRun.__init__=oi
