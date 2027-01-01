"""Record, per transaction, the order in which locks are taken (what each statement waits for while holding what)."""
import json, os, re, sys, threading
OUT=os.environ.get("LOCKTRACE_OUT"); seen=set(); mu=threading.Lock(); fk={}
def fks(t):
    if not fk:
        from app.db.base import Base
        for x in Base.metadata.tables.values(): fk[x.name]={f.parent.name:f.column.table.name for f in x.foreign_keys}
    return fk.get(t,{})
R=[(re.compile(r"pg_advisory_xact_lock\((\d+|%\(\w+\)s)"),"A"),(re.compile(r"FROM\s+\"?(\w+)[\s\S]*FOR UPDATE",re.I),"U"),(re.compile(r"^\s*UPDATE\s+\"?(\w+)",re.I),"W"),(re.compile(r"^\s*DELETE FROM\s+\"?(\w+)",re.I),"W"),(re.compile(r"^\s*INSERT INTO\s+\"?(\w+)\"?\s*\(([^)]*)\)",re.I),"I")]
def where():
    f=sys._getframe(2); o=[]
    while f and len(o)<40:
        n=f.f_code.co_filename
        if "/app/" in n and "site-packages" not in n: o.append(f"{os.path.basename(n)[:-3]}.{f.f_code.co_name}:{f.f_lineno}")
        f=f.f_back
    return o
def install(engine):
    from sqlalchemy import event
    @event.listens_for(engine,"before_cursor_execute")
    def b(conn,cur,st,params,ctx,many):
        want=[]
        for r,m in R:
            x=r.search(st)
            if not x: continue
            n=x.group(1)
            if m=="A": n="adv:"+(n if n[0].isdigit() else "bars")
            if m=="I":
                c=x.group(2); want+=[(p,"K",False) for k,p in fks(n).items() if re.search(r"\b"+k+r"\b",c)]; want.append((n,"I",False)); break
            want.append((n,m,bool(re.search("NOWAIT|SKIP LOCKED",st)))); break
        if not want: return
        held=conn.info.setdefault("lt",[]); w=None
        for n,m,tr in want:
            if any(h[0]==n and (h[1]==m or h[1]=="U" or (h[1]=="W" and m=="K")) for h in held): continue
            w=w or where()
            for h in held:
                k=(h[0],h[1],n,m,tr,h[2].split(":")[0],(w or ["?"])[0].split(":")[0],(w or ["?"])[-1].split(":")[0])
                if k in seen or tr: continue
                with mu:
                    seen.add(k); open(OUT,"a").write(json.dumps({"h":[h[0],h[1]],"w":[n,m],"hat":h[2],"wat":w[:6],"root":w[-3:]})+"\n")
            held.append((n,m,(w or ["?"])[0]))
    def clear(conn,*a): conn.info.pop("lt",None)
    for e in("commit","rollback"): event.listen(engine,e,clear)
