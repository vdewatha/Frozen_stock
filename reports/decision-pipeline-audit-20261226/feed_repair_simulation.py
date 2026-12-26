"""How long does the in-session repair take after a one-hour outage?  Constructed feed, no network, in-memory database.

Assumes 1.5 s per request, 48 symbols, 8 of them thin (pass ``nothin`` for none).
Run from artifacts/api-server/backend: PYTHONPATH=. python3.11 <this file> [nothin]
"""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import app.models  # noqa: F401
from app.db import schema  # noqa: F401
from app.db.base import Base
engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(engine)
Session = sessionmaker(bind=engine, autoflush=False)
import sys, types, statistics
from unittest.mock import patch
from datetime import *
from app.services import intraday_data as I
from app.core.config import settings
I.MARKET_DATA_PROVIDER='alpaca_iex'; I.MARKET_DATA_FEED_CLASS='iex'
from app.models import *
UTC=timezone.utc; M=timedelta(minutes=1)
N=48; LAT=1.5
allsyms=sorted(I.intraday_symbols())[:N]
thin=set(allsyms[::6]) if len(sys.argv)<2 or sys.argv[1]!='nothin' else set()
day=date(2026,12,16); prev=date(2026,12,15)
o=I.session_bounds(day)[0].astimezone(UTC); po,pc=[x.astimezone(UTC) for x in I.session_bounds(prev)]
def quiet(s,t):
    if s not in thin: return False
    if t.date()==day: return 10<=(t-o)/M<20
    k=(t-po)/M; return any(a<=k<a+12 for a in (30,120,210,300))
def bar(t): return {'t':t.isoformat().replace('+00:00','Z'),'o':100,'h':101,'l':99,'c':100,'v':100,'vw':100,'n':5}
def get(s,a,b):
    out=[];t=a
    while t<b:
        if not quiet(s,t): out.append(bar(t))
        t+=M
    return out
clock=[0.0]; reqs=[]
def one(s,a,b,**k): clock[0]+=LAT; reqs.append((s,a)); return get(s,a,b),0,False
def multi(ss,a,b): return {s:(get(s,a,b),0,False) for s in ss}
db=Session()
for s in allsyms: db.add(Asset(symbol=s,name=s,asset_type='stock',is_active=True))
db.commit()
import logging,io,contextlib
out0=o+30*M; out1=o+90*M     # one-hour import outage 10:00-11:00 ET
with patch.object(I,'_fetch_bars',one),patch.object(I,'_fetch_bars_multi',multi),patch.object(I,'time',types.SimpleNamespace(monotonic=lambda:clock[0])),\
     patch.object(settings,'intraday_backfill_chunks_per_cycle',8),patch.object(settings,'active_market_data_provider','alpaca_iex'):
    for s in allsyms:
        rows=get(s,po,pc)+get(s,o,out0)
        I.upsert_intraday_bars(db,s,rows,ingested_at=o+40*M,verify_entitlement=True)
        I.upsert_intraday_bars(db,s,get(s,out1,o+151*M),ingested_at=o+152*M,verify_entitlement=True)
    db.commit()
    done={}; per=[]
    now=o+152*M+timedelta(seconds=20)
    for k in range(75):
        n0=len(reqs)
        with contextlib.redirect_stdout(io.StringIO()):
            I.ingest_intraday(db,allsyms,now=now+k*M,backfill_time_budget_seconds=8); db.commit()
        r=reqs[n0:]; per.append((len(r),len({x[0] for x in r}),sum(x[1]<o for x in r),sum(x[0] in thin for x in r)))
        for s in allsyms:
            if s not in done and s not in thin and not I._session_missing(db,s,o,now+(k-2)*M): done[s]=k+1
liq=[s for s in allsyms if s not in thin]
print('symbols',N,'thin',len(thin),'latency',LAT,'s; repaired liquid symbols',len(done),'of',len(liq))
v=sorted(done.values()); print('minutes until gap-free: median',statistics.median(v),'max',v[-1],'| 10 slowest',v[-10:])
print('requests/run mean',statistics.mean(p[0] for p in per),'total requests',sum(p[0] for p in per),'on yesterday',sum(p[2] for p in per),'for thin symbols (unfillable)',sum(p[3] for p in per))
print('first symbols of each run (run: requests,symbols):',per[:8])
