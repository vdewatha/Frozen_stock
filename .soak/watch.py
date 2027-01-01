"""Every 15 seconds: what the owner would see."""
import json, os, time, urllib.error, urllib.request
S=os.environ["SOAK"]; out=open(S+"/run/watch.jsonl","a",buffering=1)
def get(path):
    try:
        with urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:5000"+path),timeout=10) as r: return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try: return json.loads(e.read())|{"http":e.code}
        except Exception: return {"http":e.code}
    except Exception as e: return {"error":repr(e)[:150]}
from app.db.session import SessionLocal
from app.models import Notification, StockMonitoringSnapshot, StockPaperPosition, StockPaperOrder, AuditLog
from app.services.stock_recovery import recovery_status
from app.services.stock_paper_ledger import active_paper_account
last=None
while True:
    row={"t":time.strftime("%m-%d %H:%M:%S"),"up":{k:v for k,v in get("/api/startup").items() if k in("status","state","startup_state","boot_at","build_id","error","ready","service","http")}}
    b=get("/api/heartbeat"); row["beat"]={k:b.get(k) for k in("worker_alive","beat_alive","status","error") if k in b}
    try:
        with SessionLocal() as db:
            r=recovery_status(db); row["recovery"]={k:str(r.get(k))[:260] for k in("status","pause_reason","cooldown_until","accounting_review_required") if k in r}|{"grace":str((r.get("restart_warmup") or {}).get("status")),"resume":str(r.get("auto_resume"))[:200]}
            a=active_paper_account(db); row["account"]=[a.status,a.halt_reason,a.reconciliation_required,str(a.last_reconciled_at),str(a.cash)]
            m=db.query(StockMonitoringSnapshot).order_by(StockMonitoringSnapshot.id.desc()).first()
            row["monitor"]=[str(m.generated_at),m.status,[[c["key"],c["status"],str(c.get("message"))[:160]] for c in m.checks if c["status"] not in("clear",)]] if m else None
            row["open"]=[[n.id,n.severity,n.source,n.title,str(n.message)[:260]] for n in db.query(Notification).filter(Notification.status=="open").order_by(Notification.id.desc()).limit(25)]
            held=[p.symbol for p in db.query(StockPaperPosition) if p.quantity>=1]; legs={o.symbol for o in db.query(StockPaperOrder).filter(StockPaperOrder.side=="sell",StockPaperOrder.status.in_(("accepted","new","held","partially_filled","submitted")))}
            row["held"],row["bare"]=held,[s for s in held if s not in legs]
            row["failed"]=[[j.action,str(j.message)[:160]] for j in db.query(AuditLog).filter(AuditLog.status.in_(("failed","error"))).order_by(AuditLog.id.desc()).limit(4)]
    except Exception as e: row["db_error"]=repr(e)[:300]
    key=json.dumps({k:v for k,v in row.items() if k not in("t","account","monitor")}|{"m":(row.get("monitor") or [0,0,0])[1:]},default=str)
    row["same"]=key==last; last=key
    out.write(json.dumps(row if not row["same"] else {"t":row["t"],"same":True},default=str)+"\n"); time.sleep(15)
