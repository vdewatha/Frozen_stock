import json,subprocess,sys,re,shutil,tempfile,os,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
k,n=int(sys.argv[1]),int(sys.argv[2]); back=Path("artifacts/api-server/backend").resolve(); rel="app/services/stock_exit_rearm.py"; src=(back/rel).read_text()
T=["tests/"+t for t in "test_stock_exit_rearm.py test_shares_without_stop.py test_stop_repair_alert.py test_operator_stops_hold.py test_lines_of_the_large_release.py test_cycle_rare_branches.py".split()]
WIDE=["tests/"+t for t in "test_stock_paper_autotrader.py test_decision_pipeline.py test_killed_at_every_step.py test_crisis_scenarios.py".split()]
q=Queue()
for i in range(4):
    c=Path(tempfile.mkdtemp())/"b"; shutil.copytree(back,c,ignore=shutil.ignore_patterns("__pycache__")); q.put(c)
def run(c,t,limit):
    e=dict(os.environ,PYTHONPATH=".",ENVIRONMENT="local",DATABASE_URL=f"sqlite:///{c}/l.db",PYTHONDONTWRITEBYTECODE="1",OMP_NUM_THREADS="1")
    try: p=subprocess.run([sys.executable,"-m","pytest","-q","-x","--tb=line","-p","no:cacheprovider",*t],cwd=c,env=e,capture_output=True,text=True,timeout=limit); return p.returncode,p.stdout
    except subprocess.TimeoutExpired: return 99,""
c=q.get(); t=time.time(); r=run(c,T,900); print("baseline",r[0],round(time.time()-t)); w=run(c,WIDE,1800); print("wide baseline",w[0],round(time.time()-t)); q.put(c)
if r[0]: print(r[1][-2000:]); sys.exit(1)
def one(m):
    c=q.get()
    try:
        L=src.splitlines(keepends=True); L[m["line"]-1]=m["after"]+"\n"; new="".join(L)
        try: compile(new,"x","exec")
        except SyntaxError: return dict(m,status="invalid")
        (c/rel).write_text(new); k,o=run(c,T,300)
        if k==0 and not w[0]:
            k2,o=run(c,WIDE,900); s="survived" if k2==0 else "caught wide"
        else: s={0:"survived",1:"caught",99:"timeout"}.get(k,"error")
        (c/rel).write_text(src); f=re.search(r"^FAILED (\S+)",o,re.M); return dict(m,status=s,by=f.group(1) if f else "")
    finally: q.put(c)
items=[json.loads(l) for l in open(".mut/items.jsonl")][k::n]
with ThreadPoolExecutor(4) as x, open(f"out-{k}.jsonl","w",buffering=1) as f:
    for m in x.map(one,items): f.write(json.dumps(m)+"\n")
