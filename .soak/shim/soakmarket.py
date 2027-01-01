"""Synthetic, deterministic market shared by the fake server and the fake yfinance."""
import zlib, functools
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import numpy as np, pandas as pd
NY, UTC = ZoneInfo("America/New_York"), timezone.utc
@functools.lru_cache(1)
def days():
    from pandas.tseries.holiday import (AbstractHolidayCalendar, USMartinLutherKingJr, USPresidentsDay, GoodFriday,
        USMemorialDay, USLaborDay, USThanksgivingDay, Holiday, nearest_workday)
    class C(AbstractHolidayCalendar):
        rules=[Holiday("n",month=1,day=1,observance=nearest_workday),USMartinLutherKingJr,USPresidentsDay,GoodFriday,USMemorialDay,
          Holiday("j",month=6,day=19,observance=nearest_workday,start_date="2022-06-01"),Holiday("i",month=7,day=4,observance=nearest_workday),USLaborDay,USThanksgivingDay,Holiday("x",month=12,day=25,observance=nearest_workday)]
    d=pd.bdate_range("2012-01-03","2027-12-31"); h=C().holidays("2012-01-01","2027-12-31")
    return d.difference(h)
@functools.lru_cache(1)
def market():
    r=np.random.default_rng(7); n=len(days()); vol=0.009*np.exp(0.5*np.sin(np.arange(n)/90.0)); return r.standard_t(5,n)*vol*0.75+0.0004, vol
BASE={"SPY":600,"VOO":550,"SGOV":100.3,"^VIX":17,"^IRX":4.2,"BIL":91}
@functools.lru_cache(700)
def daily(symbol):
    m,vol=market(); n=len(m); r=np.random.default_rng(zlib.crc32(symbol.encode()))
    if symbol in("^VIX","^IRX"):
        x=np.zeros(n); e=r.standard_normal(n)
        for i in range(1,n): x[i]=0.95*x[i-1]+0.05*e[i]
        c=BASE[symbol]*np.exp(x*2 if symbol=="^VIX" else x); o=c*(1+r.normal(0,.01,n)); hi=np.maximum(o,c)*1.02; lo=np.minimum(o,c)*0.98; v=np.zeros(n)
    else:
        if symbol in("SGOV","BIL","SHV"): ret=np.full(n,0.00004)+r.normal(0,.00005,n)
        elif symbol in("SPY","VOO","IVV"): ret=m+r.normal(0,.0003,n)
        else: ret=m*r.uniform(.6,1.5)+r.standard_t(5,n)*0.009*r.uniform(.5,1.4)
        path=np.exp(np.cumsum(ret-0.5*ret**2*0)); last=BASE.get(symbol,r.uniform(40,500)); i=days().searchsorted(pd.Timestamp("2026-12-31"))
        c=path*last/path[i]; prev=np.r_[c[0],c[:-1]]; o=prev*np.exp(ret*r.uniform(.1,.5,n)); rng=np.abs(r.normal(0,1,n))*np.maximum(np.abs(ret),.3*vol)*.6+(0.0001 if symbol in("SGOV","BIL","SHV") else .001)
        hi=np.maximum(o,c)*(1+rng); lo=np.minimum(o,c)*(1-rng*r.uniform(.5,1,n)); v=np.round(np.exp(r.normal(16.3,.35,n)))
    return pd.DataFrame({"open":np.round(o,2),"high":np.round(np.maximum(hi,np.maximum(o,c)),2),"low":np.round(np.minimum(lo,np.minimum(o,c)),2),"close":np.round(c,2),"volume":v},index=days())
def bounds(d):
    if pd.Timestamp(d) not in days(): return None
    o=datetime(d.year,d.month,d.day,9,30,tzinfo=NY); return o,o.replace(hour=16,minute=0)
@functools.lru_cache(600)
def minutes(symbol,d):
    """(prices[391], volume[390], present[390]): price at each minute edge from open to close."""
    row=daily(symbol).loc[pd.Timestamp(d)]; r=np.random.default_rng(zlib.crc32(f"{symbol}{d}".encode()))
    w=np.r_[0,np.cumsum(r.normal(0,1,390))]; b=w-np.linspace(0,1,391)*w[-1]
    base=np.linspace(row.open,row.close,391); up=(row.high-np.maximum(row.open,row.close)); dn=(np.minimum(row.open,row.close)-row.low)
    b=np.where(b>0,b/max(b.max(),1e-9)*(up+0.3*abs(row.close-row.open)),-b/min(b.min(),-1e-9)*(dn+0.3*abs(row.close-row.open)))
    p=np.clip(base+b,row.low,row.high); p[0],p[-1]=row.open,row.close
    q=0.995 if symbol in("SPY","QQQ") else r.uniform(.86,.99)
    if symbol in ("SGOV","BIL"): q=.45
    return np.round(p,2), r.integers(100,6000,390), r.random(390)<q
def price(symbol,now):
    now=now.astimezone(NY); d=now.date(); b=bounds(d)
    if b and now>=b[0]:
        p,_,_=minutes(symbol,d); x=min((now-b[0]).total_seconds()/60,390); i=min(int(x),389); return round(float(p[i]+(p[i+1]-p[i])*(x-i)),2)
    f=daily(symbol); i=f.index.searchsorted(pd.Timestamp(d))-1; return float(f.close.iloc[i])
def visible(symbol,now=None):
    """Daily bars whose session has started (today's is in progress, as Yahoo serves it)."""
    now=(now or datetime.now(UTC)).astimezone(NY); f=daily(symbol); d=pd.Timestamp(now.date()); out=f.loc[f.index<d]
    b=bounds(now.date())
    if b and now>=b[1]: out=f.loc[f.index<=d]
    elif b and now>b[0]:
        p,v,_=minutes(symbol,now.date()); k=max(1,int((now-b[0]).total_seconds()//60)); q=p[:k+1]
        out=pd.concat([out,pd.DataFrame({"open":[q[0]],"high":[q.max()],"low":[q.min()],"close":[q[-1]],"volume":[float(v[:k].sum())]},index=[d])])
    return out
