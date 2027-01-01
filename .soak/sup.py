import os, subprocess, sys, time, signal
S=os.path.dirname(os.path.abspath(__file__)); BE=os.environ["BE"]; PY=os.environ["PY"]; os.makedirs(S+"/run/logs",exist_ok=True); os.makedirs(S+"/run/pids",exist_ok=True)
C=[PY,"-m","celery","-A","app.tasks.celery_app:celery_app","worker","--loglevel=INFO"]
def w(n,q,pool="threads",c=1,*x): return C+[f"--hostname={n}@%h",f"--queues={q}",f"--pool={pool}",f"--concurrency={c}","--prefetch-multiplier=1",*x]
P={"api":[PY,"-m","uvicorn","app.main:app","--host","127.0.0.1","--port","57000"],
"paper-core":w("paper-core","default,market_data,intraday_market_data,research_market_data,scalp_research,learning_fast,paper_trading,risk,monitoring",c=2),
"paper-research":w("paper-research","learning","prefork",1,"--max-tasks-per-child=1"),
"paper-fast":w("paper-fast","paper_trading,risk,monitoring,learning_fast",c=2),
"paper-intraday":w("paper-intraday","intraday_market_data"),"paper-broker":w("paper-broker","broker_reconciliation"),
"watchdog":[PY,"scripts/run_stock_watchdog.py"],"direct-monitor":[PY,"scripts/run_stock_monitor_loop.py"],"beat":[PY,"scripts/run_beat_with_lease.py"]}
now=time.time; iso=lambda: time.strftime("%Y-%m-%dT%H:%M:%S%z")
os.environ["PAPER_BOOT_AT"]=os.environ["PAPER_WORKERS_STARTED_AT"]=iso()[:-2]+":00"
run={}; stop=False
def term(*a):
    global stop; stop=True
signal.signal(signal.SIGTERM,term); signal.signal(signal.SIGINT,term)
def start(n):
    f=open(f"{S}/run/logs/{n}.log","ab"); run[n]=subprocess.Popen(P[n],cwd=BE,stdout=f,stderr=f); open(f"{S}/run/pids/{n}","w").write(str(run[n].pid)); print(iso(),"start",n,run[n].pid,flush=True)
start("api"); time.sleep(15)
for n in P:
    if n!="api": start(n)
due={}
while not stop:
    time.sleep(1)
    for n,p in list(run.items()):
        if p.poll() is not None:
            if n not in due: print(iso(),"EXIT",n,p.returncode,flush=True); due[n]=time.monotonic()+5
            elif time.monotonic()>=due[n]: del due[n]; start(n)
for p in run.values(): p.terminate()
for p in run.values():
    try: p.wait(40)
    except subprocess.TimeoutExpired: p.kill()
