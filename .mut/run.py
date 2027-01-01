import json,subprocess,sys,re,shutil,tempfile,os,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
k,n=int(sys.argv[1]),int(sys.argv[2]); back=Path("artifacts/api-server/backend").resolve(); SRC={}
CASH="test_alpaca_cash_precision.py test_paper_cash_policy.py test_paper_cash_policy_adoption.py test_paper_monetary_review.py test_paper_probe_review.py test_cent_rounding_residual.py test_alpaca_activity_ledger.py test_missed_mistakes_late_fills.py test_fee_listed_before_debit.py test_missed_mistakes_cash_equation.py test_paper_transport_recovery.py"
BOOK="test_target_weight_book.py test_missed_mistakes_slow_book.py test_book_sparse_feed.py test_math_audit_findings.py test_math_audit_fixes.py test_trade_lifecycle.py test_stock_recovery_flatten.py"
TS={m:["tests/"+t for t in l.split()] for m,l in (("paper_cash_policy",CASH),("alpaca_cash_precision",CASH),("target_weight_book",BOOK))}
q=Queue()
for i in range(4):
    c=Path(tempfile.mkdtemp())/"b"; shutil.copytree(back,c,ignore=shutil.ignore_patterns("__pycache__")); q.put(c)
def run(c,t,limit):
    e=dict(os.environ,PYTHONPATH=".",ENVIRONMENT="local",DATABASE_URL=f"sqlite:///{c}/l.db",PYTHONDONTWRITEBYTECODE="1",OMP_NUM_THREADS="1")
    try: p=subprocess.run([sys.executable,"-m","pytest","-q","-x","--tb=line","-p","no:cacheprovider",*t],cwd=c,env=e,capture_output=True,text=True,timeout=limit); return p.returncode,p.stdout
    except subprocess.TimeoutExpired: return 99,""
c=q.get(); LIM={}
for m in ("paper_cash_policy","target_weight_book"):
    t=time.time(); r=run(c,TS[m],1200); print("baseline",m,r[0],round(time.time()-t),r[1][-200:],flush=True)
    if r[0]: print(r[1][-2500:]); sys.exit(1)
    LIM[m]=max(120,4*(time.time()-t))
LIM["alpaca_cash_precision"]=LIM["paper_cash_policy"]; q.put(c)
def one(m):
    c=q.get()
    try:
        rel=f"app/services/{m['m']}.py"; src=(back/rel).read_text()
        L=src.splitlines(keepends=True); L[m["line"]-1]=m["after"]+"\n"; new="".join(L)
        try: compile(new,"x","exec")
        except SyntaxError: return dict(m,status="invalid")
        (c/rel).write_text(new); k,o=run(c,TS[m["m"]],LIM[m["m"]]); (c/rel).write_text(src)
        f=re.search(r"^FAILED (\S+)",o,re.M); return dict(m,status={0:"survived",1:"caught",99:"timeout"}.get(k,"error"),by=f.group(1) if f else "")
    finally: q.put(c)
items=[json.loads(l) for l in open(".mut/items.jsonl")][k::n]
with ThreadPoolExecutor(4) as x, open(f"out-{k}.jsonl","w",buffering=1) as f:
    for m in x.map(one,items): f.write(json.dumps(m)+"\n")
