"""Local stand-in for Alpaca (paper trading, bars, news) and a few public pages. In memory; synthetic prices."""
import json, os, random, sys, threading, time, uuid
from datetime import datetime, timedelta, timezone, date
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs, unquote
sys.path.insert(0,os.path.join(os.path.dirname(os.path.abspath(__file__)),"shim")); import soakmarket as M
import numpy as np
UTC,NY=timezone.utc,M.NY; now=lambda: datetime.now(UTC); iso=lambda t:t.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00","Z")
L=threading.RLock(); OPEN={"new","accepted","partially_filled","held"}; rng=random.Random(5)
class B:
    cash=D("100000"); last_equity=D("100000"); pos={}; cost={}; orders={}; acts=[]; fees=[]; day=None; lastmin=None; stats={}
def ev(o,s): o["status"]=s; o["updated_at"]=iso(now())
def fill(o,q,p,t):
    p=D(str(round(p,2))); s=o["symbol"]
    # Alpaca books each order's total in whole cents
    def book(amount):
        old=D(o.get("x_raw","0")); new=old+amount; o["x_raw"]=str(new); c=lambda v:v.quantize(D("0.01"),rounding="ROUND_HALF_UP"); B.cash+=c(new)-c(old)
    if o["side"]=="buy": book(-q*p); B.pos[s]=B.pos.get(s,D(0))+q; B.cost[s]=B.cost.get(s,D(0))+q*p
    else:
        h=B.pos.get(s,D(0)); q=min(q,h)
        if q<=0: ev(o,"canceled"); return
        book(q*p); B.cost[s]-=B.cost[s]*q/h; B.pos[s]=h-q
        if not B.pos[s]: del B.pos[s],B.cost[s]
    f=D(o["filled_qty"]); a=D(o["filled_avg_price"] or 0); o["filled_avg_price"]=str(((a*f+q*p)/(f+q)).quantize(D("0.0001"))); o["filled_qty"]=str(f+q)
    full=f+q>=D(o["qty"]); ev(o,"filled" if full else "partially_filled")
    if full: o["filled_at"]=iso(t)
    B.acts.append({"id":f"{t.astimezone(UTC):%Y%m%d%H%M%S%f}"[:17]+"::"+str(uuid.uuid4()),"activity_type":"FILL","type":"fill" if full else "partial_fill","transaction_time":iso(t),"symbol":s,"side":o["side"],"qty":str(q),"price":str(p),"order_id":o["id"],"cum_qty":o["filled_qty"],"leaves_qty":str(D(o["qty"])-f-q),"order_status":o["status"]})
    if o["side"]=="sell": B.fees.append((t.date(),q*p,q))
    if full:
        for l in o["_legs"]: 
            if B.orders[l]["status"]=="held": ev(B.orders[l],"new")
        par=o.get("_parent")
        if par:
            for l in sibs(o):
                if l is not o and l["status"] in OPEN: ev(l,"canceled")
def sibs(o):
    p=B.orders[o["_parent"]]; r=[B.orders[l] for l in p["_legs"]]; return r+([p] if p["order_class"]=="oco" else [])
def tick():
    t=now(); n=t.astimezone(NY); b=M.bounds(n.date())
    if B.day!=n.date():
        if B.day is not None: B.last_equity=equity()
        B.day=n.date()
    # regulatory fees: listed at 03:00, taken from cash 40 minutes later
    due=[f for f in B.fees if f[0]<n.date()]
    if due and n.hour>=3:
        B.fees=[f for f in B.fees if f not in due]; amt=sum(f[1] for f in due)
        for name,v in(("REG",(amt*D("0.0000278")).quantize(D("0.01"),rounding="ROUND_UP")),("TAF",D("0.01"))):
            B.acts.append({"id":f"{n:%Y%m%d}000000000::"+str(uuid.uuid4()),"activity_type":"FEE","activity_sub_type":name,"date":str(due[-1][0]),"net_amount":str(-v),"description":f"{name} fee","status":"executed"})
            B.stats.setdefault("debits",[]).append((t+timedelta(minutes=40),v))
    for x in list(B.stats.get("debits",[])):
        if t>=x[0]: B.cash-=x[1]; B.stats["debits"].remove(x)
    if not b: return
    if t>=b[1]:
        for o in B.orders.values():
            if o["status"] in OPEN and o["time_in_force"]=="day": ev(o,"expired")
        return
    if t<b[0]: return
    for o in list(B.orders.values()):
        if o["status"] not in OPEN or o["status"]=="held" or (t-o["_at"]).total_seconds()<o["_lat"]: continue
        if o["status"]=="accepted": ev(o,"new")
        p=M.price(o["symbol"],t); buy=o["side"]=="buy"; ask,bid=p*1.00015,p*0.99985; q=D(o["qty"])-D(o["filled_qty"]); lim=o["limit_price"] and float(o["limit_price"])
        if o["type"]=="market": fill(o,q,ask if buy else bid,t)
        elif o["type"]=="stop":
            if p<=float(o["stop_price"]): fill(o,q,bid,t)
        elif (buy and p<=lim) or (not buy and p>=lim):
            part=q
            if q>=2 and q==q.to_integral_value() and o["_part"]: o["_part"]=False; part=q//2
            fill(o,part,min(ask,lim) if buy else max(bid,lim),t)
def equity(): return B.cash+sum((q*D(str(M.price(s,now()))) for s,q in B.pos.items()),D(0))
def pub(o,nested=False):
    r={k:v for k,v in o.items() if k[0]!="_"}; r["legs"]=[pub(B.orders[l]) for l in o["_legs"]] or None if nested else None; return r
def new(p,parent=None,**k):
    t=now(); i=str(uuid.uuid4()); o={"id":i,"client_order_id":p.get("client_order_id") or str(uuid.uuid4()),"created_at":iso(t),"updated_at":iso(t),"submitted_at":iso(t),"filled_at":None,"symbol":p["symbol"],"asset_class":"us_equity","qty":str(p["qty"]),"filled_qty":"0","filled_avg_price":None,"side":p["side"],"type":p["type"],"order_type":p["type"],"time_in_force":p["time_in_force"],"order_class":p.get("order_class") or "simple","limit_price":p.get("limit_price"),"stop_price":p.get("stop_price"),"status":"accepted","extended_hours":False,"_legs":[],"_parent":parent,"_at":t,"_lat":rng.choice([1,2,2,3,30]),"_part":rng.random()<.1}
    o.update(k); B.orders[i]=o; return o
def submit(p):
    if any(o["client_order_id"]==p.get("client_order_id") for o in B.orders.values()): return 422,{"code":40010001,"message":"client_order_id must be unique"}
    q=D(str(p["qty"])); s=p["symbol"]; oco=p.get("order_class")=="oco"
    for k in("limit_price","stop_price"):
        v=p.get(k)
        if v and D(str(v))>=1 and D(str(v)).quantize(D("0.01"))!=D(str(v)): return 422,{"code":42210000,"message":"sub-penny increment"}
    if p.get("order_class") not in(None,"simple") and q!=q.to_integral_value(): return 422,{"code":42210000,"message":"fractional orders must be simple orders"}
    if p["side"]=="sell":
        held=B.pos.get(s,D(0)); com=D(0); done=set()
        for o in B.orders.values():
            if o["symbol"]==s and o["side"]=="sell" and o["status"] in OPEN:
                g=o["_parent"] or o["id"]
                if g not in done: done.add(g); com+=D(o["qty"])-D(o["filled_qty"])
        if q>held-com: return 403,{"code":40310000,"message":f"insufficient qty available for order (requested: {q}, available: {held-com})"}
    elif q*D(str(p.get("limit_price") or M.price(s,now())))>bp(): return 403,{"code":40310000,"message":"insufficient buying power"}
    if any(o["symbol"]==s and o["side"]!=p["side"] and o["status"] in OPEN and not o["_parent"] and p["side"]=="buy" for o in B.orders.values()): return 403,{"code":40310000,"message":"potential wash trade detected"}
    if rng.random()<.01: return 422,{"code":42210000,"message":"rejected"}
    if oco: p=dict(p,limit_price=p["take_profit"]["limit_price"],type="limit")
    o=new(p)
    for k,ty in(("take_profit","limit"),("stop_loss","stop")):
        if p.get(k) and not(oco and k=="take_profit"):
            l=new({"symbol":s,"qty":p["qty"],"side":"sell","type":ty,"time_in_force":p["time_in_force"],"order_class":p["order_class"],"limit_price":p[k].get("limit_price") if ty=="limit" else None,"stop_price":p[k].get("stop_price")},parent=o["id"],status="new" if oco else "held"); o["_legs"].append(l["id"])
    if oco: o["_parent"]=o["id"]
    return 200,pub(o,True)
def bp(): return 2*B.cash-sum((D(o["limit_price"] or 0)*(D(o["qty"])-D(o["filled_qty"])) for o in B.orders.values() if o["side"]=="buy" and o["status"] in OPEN),D(0))
def T(s,d): return datetime.fromisoformat(s.replace("Z","+00:00")).astimezone(UTC) if s and "T" in s else datetime.fromisoformat(s).replace(tzinfo=UTC) if s else d
def bars(q):
    syms=q["symbols"].split(","); a=T(q.get("start"),now()-timedelta(days=1)); z=min(T(q.get("end"),now()),now()); out={}; lim=int(q.get("limit",1000)); skip=int(q.get("page_token") or 0); n=0; tok=None; sip=q.get("feed")=="sip"
    for s in sorted(syms):
        rows=[]
        if q["timeframe"]=="1Day":
            f=M.visible(s); f=f.loc[(f.index>=np.datetime64(a.date()))&(f.index<=np.datetime64(z.date()))]
            rows=[{"t":f"{i:%Y-%m-%d}T05:00:00Z","o":r.open,"h":r.high,"l":r.low,"c":r.close,"v":int(r.volume),"n":100,"vw":r.close} for i,r in zip(f.index,f.itertuples())]
        else:
            d=a.astimezone(NY).date()
            while d<=z.astimezone(NY).date():
                b=M.bounds(d)
                if b:
                    p,v,ok=M.minutes(s,d); i0=max(0,int(np.ceil((a-b[0]).total_seconds()/60))); i1=min(390,int((z-b[0]).total_seconds()//60)+1)
                    for i in range(i0,i1):
                        t=b[0]+timedelta(minutes=i)
                        if (ok[i] or sip) and t+timedelta(minutes=1)<=now(): x,y=float(p[i]),float(p[i+1]); rows.append({"t":t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),"o":x,"h":max(x,y),"l":min(x,y),"c":y,"v":int(v[i])*(30 if sip else 1),"n":9,"vw":x})
                d+=timedelta(days=1)
        for r in rows:
            if n>=skip+lim: tok=str(n); break
            if n>=skip: out.setdefault(s,[]).append(r)
            n+=1
        if tok: break
    return {"bars":out,"next_page_token":tok}
def news(q):
    a,z=T(q.get("start"),now()),T(q.get("end"),now()); out=[]; S=["AAPL","MSFT","NVDA","F","GE","INTC","PFE","UBER","DIS","KO"]; m=int(a.timestamp()//900)+1
    while m*900<z.timestamp():
        r=random.Random(m); s=r.choice(S); t=iso(datetime.fromtimestamp(m*900,UTC)); out.append({"id":m,"headline":r.choice([f"{s} beats estimates and raises guidance",f"{s} shares fall after weak outlook",f"Firm Maintains Buy on {s}, Raises Price Target",f"{s} wins major contract"]),"summary":"","author":"x","created_at":t,"updated_at":t,"url":f"https://example.invalid/{m}","source":"benzinga","symbols":[s],"content":""}); m+=1
    return {"news":out[::-1][:50],"next_page_token":None}
def trade(m,path,q,body):
    if path=="/v2/account":
        e=equity(); return 200,{"id":"11111111-soak","account_number":"PASOAK1","status":"ACTIVE","currency":"USD","cash":str(B.cash.quantize(D("0.01"))),"buying_power":str(bp()),"equity":str(e.quantize(D("0.01"))),"portfolio_value":str(e.quantize(D("0.01"))),"last_equity":str(B.last_equity.quantize(D("0.01"))),"pattern_day_trader":False,"trading_blocked":False,"account_blocked":False,"shorting_enabled":True,"created_at":"2026-01-01T00:00:00Z","accrued_fees":"0"}
    if path=="/v2/positions": return 200,[{"asset_id":s,"symbol":s,"qty":str(x),"side":"long","avg_entry_price":str((B.cost[s]/x).quantize(D("0.0001"))),"current_price":str(M.price(s,now())),"market_value":str((x*D(str(M.price(s,now())))).quantize(D("0.0001"))),"cost_basis":str(B.cost[s]),"unrealized_pl":str(x*D(str(M.price(s,now())))-B.cost[s]),"qty_available":str(x)} for s,x in sorted(B.pos.items())]
    if path=="/v2/orders" and m=="GET":
        r=[o for o in B.orders.values() if (q.get("status")=="all" or (o["status"] in OPEN)==(q.get("status","open")=="open")) and (not q.get("after") or T(o["submitted_at"],0)>T(q["after"],0)) and (not q.get("until") or T(o["submitted_at"],0)<T(q["until"],0))]
        r.sort(key=lambda o:o["submitted_at"],reverse=q.get("direction","desc")=="desc"); return 200,[pub(o,q.get("nested")=="true") for o in r[:int(q.get("limit",50))]]
    if path=="/v2/orders" and m=="POST": return submit(body)
    if path=="/v2/orders:by_client_order_id":
        o=next((o for o in B.orders.values() if o["client_order_id"]==q["client_order_id"]),None); return (200,pub(o,True)) if o else (404,{"code":40410000,"message":"order not found"})
    if path.startswith("/v2/orders/"):
        o=B.orders.get(path.split("/")[3])
        if not o: return 404,{"code":40410000,"message":"not found"}
        if m=="GET": return 200,pub(o,True)
        if o["status"] not in OPEN: return 422,{"code":42210000,"message":"order is not cancelable"}
        for x in ({id(o):o}|{id(y):y for y in (sibs(o) if o["_parent"] else [])}|({} if D(o["filled_qty"]) else {id(B.orders[l]):B.orders[l] for l in o["_legs"]})).values():
            if x["status"] in OPEN: ev(x,"canceled")
        if D(o["filled_qty"]) and not o["_parent"]:
            for l in o["_legs"]: B.orders[l]["qty"]=o["filled_qty"]; ev(B.orders[l],"new")
        return 204,None
    if path=="/v2/account/activities":
        ty=q.get("activity_types"); r=sorted((a for a in B.acts if not ty or a["activity_type"] in ty.split(",")),key=lambda a:a["id"],reverse=q.get("direction","desc")=="desc"); k=q.get("page_token")
        if k: r=r[[a["id"] for a in r].index(k)+1:]
        return 200,r[:int(q.get("page_size",100))]
    if path=="/v2/clock":
        b=M.bounds(now().astimezone(NY).date()); return 200,{"timestamp":iso(now()),"is_open":bool(b and b[0]<=now()<b[1])}
    if path.startswith("/v2/assets/"): s=path.split("/")[-1]; return 200,{"id":s,"symbol":s,"class":"us_equity","exchange":"NASDAQ","status":"active","name":s+" Inc. Common Stock","tradable":True,"fractionable":True,"shortable":True,"easy_to_borrow":True,"marginable":True}
    return 404,{"message":"unknown"}
SLOW=[x for x in os.environ.get("SLOW","").split(",") if x]  # from, until, least and most seconds per answer
def late():
    if SLOW and SLOW[0]<=now().astimezone(NY).strftime("%H:%M")<SLOW[1]: B.stats["late"]=B.stats.get("late",0)+1; time.sleep(random.uniform(float(SLOW[2]),float(SLOW[3])))
CTL={"fail":0.004,"down_until":0.0}
class H(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*a): pass
    def out(self,c,b,ct="application/json"):
        b=b if isinstance(b,bytes) else b"" if b is None else json.dumps(b).encode(); self.send_response(c); self.send_header("Content-Type",ct); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def go(self):
        u=urlsplit(self.path); _,host,*rest=u.path.split("/"); path="/"+unquote("/".join(rest)); q={k:v[0] for k,v in parse_qs(u.query).items()}; n=int(self.headers.get("Content-Length") or 0); body=json.loads(self.rfile.read(n)) if n else None
        key=f"{self.command} {host}{'/'.join(path.split('/')[:4])}"
        with L: B.stats.setdefault("calls",{}).setdefault(key,0); B.stats["calls"][key]+=1
        if host=="ctl" and ("dump" in q or "load" in q):
            import pickle; keys=("cash","last_equity","pos","cost","orders","acts","fees","day","stats")
            with L:
                if "dump" in q: pickle.dump({k:getattr(B,k) for k in keys},open(q["dump"],"wb"))
                else: [setattr(B,k,v) for k,v in pickle.load(open(q["load"],"rb")).items()]
            return self.out(200,{"ok":True})
        if host=="ctl":
            CTL.update({k:float(v) for k,v in q.items()}); return self.out(200,{"ctl":CTL,"calls":B.stats["calls"],"orders":len(B.orders),"acts":len(B.acts),"pos":{k:str(v) for k,v in B.pos.items()},"cash":str(B.cash),"equity":str(equity()),"now":iso(now()),"st":{s:sum(o["status"]==s for o in B.orders.values()) for s in {o["status"] for o in B.orders.values()}}})
        time.sleep(random.uniform(.05,.25))
        if time.monotonic()<CTL["down_until"] or random.random()<CTL["fail"]: return self.out(503 if random.random()<.5 else 429,{"message":"unavailable"})
        if host=="paper-api.alpaca.markets":
            if path=="/v2beta1/events/activities":
                with L: ev_=b"".join(b"data: "+json.dumps({"ref_id":a["id"].split("::")[-1],"event_id":a["id"],"at":a.get("transaction_time") or a["date"]+"T00:00:00Z","activity_type":"TRD" if a["activity_type"]=="FILL" else a["activity_type"],"details":{},"net_amount":a.get("net_amount")}).encode()+b"\n\n" for a in B.acts)
                return self.out(200,ev_,"text/event-stream")
            with L: tick(); r=trade(self.command,path,q,body)
            late()  # the order has arrived; only the answer is slow
            return self.out(*r)
        if host=="data.alpaca.markets": late()
        if host=="data.alpaca.markets": return self.out(200,bars(q) if path=="/v2/stocks/bars" else news(q) if path=="/v1beta1/news" else {})
        return self.out(503,{"message":"offline"})
    do_GET=do_POST=do_DELETE=do_PATCH=go
def loop():
    while True:
        try:
            with L: tick()
        except Exception as e: print("tick",repr(e),flush=True)
        time.sleep(2)
threading.Thread(target=loop,daemon=True).start()
class S(ThreadingHTTPServer): daemon_threads=True; request_queue_size=128
S(("127.0.0.1",int(sys.argv[1])),H).serve_forever()
