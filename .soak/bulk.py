"""Make the tables as long as on the live site: copies of the rows there are, further back in time."""
import psycopg, sys
WANT={"strategy_signals":800000,"stock_monitoring_snapshots":60000,"job_runs":150000,"intraday_bars":700000,"strategy_experiments":60000,"stock_paper_equity_snapshots":40000,"notifications":1500}
with psycopg.connect("host=127.0.0.1 port=57441 user=loadtest dbname=soak",autocommit=True) as c:
    c.execute("set session_replication_role=replica"); c.execute("set statement_timeout='300s'")
    for t,want in WANT.items():
        try:
            n=c.execute(f"select count(*) from {t}").fetchone()[0]
            if not n: print(t,"is empty"); continue
            cols=c.execute("select column_name,data_type,column_default,character_maximum_length from information_schema.columns where table_name=%s and table_schema='public' order by ordinal_position",(t,)).fetchall()
            uniq={r[0] for r in c.execute("select a.attname from pg_index i join pg_attribute a on a.attrelid=i.indrelid and a.attnum=any(i.indkey) where i.indrelid=%s::regclass and i.indisunique and not i.indisprimary",(t,)).fetchall()}
            take=min(n,3000); times=want//take; names=[]; vals=[]
            for name,kind,default,length in cols:
                if name=="id": continue
                names.append(f'"{name}"')
                if kind.startswith("timestamp") : vals.append(f'"{name}"-g*interval \'1 day\'-interval \'3 days\'')
                elif kind=="date": vals.append(f'"{name}"-g')
                elif name in uniq and kind in("character varying","text"): vals.append(f"left(md5(\"{name}\"||g),{min(length or 64,32)})")
                elif t=="notifications" and name=="status": vals.append("'resolved'")
                else: vals.append(f'"{name}"')
            c.execute(f"insert into {t} ({','.join(names)}) select {','.join(vals)} from (select * from {t} {'where status in ($$success$$,$$completed$$,$$complete$$,$$succeeded$$)' if t=='job_runs' else ''} order by id desc limit {take}) x, generate_series(1,{times}) g on conflict do nothing")
            print(t,n,"->",c.execute(f"select count(*) from {t}").fetchone()[0],flush=True)
        except Exception as e: print(t,"failed:",str(e)[:300],flush=True)
    c.execute("set session_replication_role=default"); c.execute("analyze")
    print(c.execute("select pg_size_pretty(pg_database_size('soak'))").fetchone()[0])
