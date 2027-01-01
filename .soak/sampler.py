import json, os, time, urllib.request
import psycopg, redis
S=os.path.dirname(os.path.abspath(__file__)); Q="default,market_data,intraday_market_data,research_market_data,scalp_research,learning,learning_fast,paper_trading,risk,monitoring,broker_reconciliation".split(",")
def fp(pid):
    try: return round(sum(int(l.split()[1]) for l in open(f"/proc/{pid}/smaps_rollup") if l.startswith(("Pss:","SwapPss:")))/1024,1)
    except OSError: return None
def kids():
    d={}
    for p in os.listdir("/proc"):
        if p.isdigit():
            try: d.setdefault(int(open(f"/proc/{p}/stat").read().rsplit(")",1)[1].split()[1]),[]).append(int(p))
            except OSError: pass
    return d
r=redis.Redis(port=57379); n=0
while True:
    try:
        row={"t":time.strftime("%Y-%m-%dT%H:%M:%S")}; k=kids(); m={}
        for f in os.listdir(S+"/run/pids"):
            p=int(open(f"{S}/run/pids/{f}").read()); m[f]=fp(p); c=[fp(x) or 0 for x in k.get(p,[])]
            if c: m[f+":kids"]=round(sum(c),1)
        row["mb"]=m; row["q"]={q:r.llen(q) for q in Q if r.llen(q)}; row["redis_mb"]=round(r.info("memory")["used_memory"]/1048576,1); row["redis_keys"]=r.dbsize()
        with psycopg.connect("host=127.0.0.1 port=57441 user=loadtest dbname=soak",autocommit=True) as c:
            row["conn"]=dict(c.execute("select coalesce(state,'-'),count(*) from pg_stat_activity where datname='soak' and pid<>pg_backend_pid() group by 1").fetchall())
            row["lockwait"]=c.execute("select count(*) from pg_stat_activity where wait_event_type='Lock'").fetchone()[0]
            row["maxtx"]=float(c.execute("select coalesce(max(extract(epoch from clock_timestamp()-xact_start)),0) from pg_stat_activity where datname='soak' and pid<>pg_backend_pid()").fetchone()[0])
            row["dead"],row["db_mb"]=c.execute("select deadlocks,pg_database_size('soak')/1048576 from pg_stat_database where datname='soak'").fetchone()
            a=c.execute("select status,coalesce(halt_reason,'') from stock_paper_accounts order by id desc limit 1").fetchone(); row["account"]=list(a) if a else None
            row["bare"]=[x[0] for x in c.execute("select p.symbol from stock_paper_positions p where p.quantity>=1 and not exists (select 1 from stock_paper_orders o where o.symbol=p.symbol and o.side='sell' and o.status not in ('filled','canceled','cancelled','rejected','expired'))").fetchall()]
            row["alerts"]=c.execute("select count(*) from notifications where status='open'").fetchone()[0]
            if n%20==0: row["tables"]={a:[b,s] for a,b,s in c.execute("select relname,n_live_tup,pg_total_relation_size(relid)/1024 from pg_stat_user_tables where n_live_tup>0").fetchall()}
        if n%10==0: row["fake"]=json.load(urllib.request.urlopen("http://127.0.0.1:57080/ctl/",timeout=5)); row["free"]=int([l for l in open("/proc/meminfo") if l.startswith("MemAvailable")][0].split()[1])//1024
        open(S+"/run/samples.jsonl","a").write(json.dumps(row)+"\n")
    except Exception as e: open(S+"/run/sampler.err","a").write(time.strftime("%H:%M:%S ")+repr(e)+"\n")
    n+=1; time.sleep(30)
