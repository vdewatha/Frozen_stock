"""Offline stand-in for yfinance, backed by soakmarket."""
import random, time
from datetime import datetime, timedelta
import pandas as pd
import soakmarket as M
FUNDS={"SPY","QQQ","IWM","DIA","SMH","VOO","SGOV","BIL"}
def _span(period,start,end):
    now=pd.Timestamp(datetime.now()).normalize()
    if start is None and period and period!="max":
        n=int("".join(c for c in period if c.isdigit())); u=period.lstrip("0123456789"); start=now-pd.Timedelta(days=n*{"y":365,"mo":31,"d":1,"wk":7}[u])
    return pd.Timestamp(start) if start is not None else pd.Timestamp("1990-01-01"), pd.Timestamp(end) if end is not None else now+pd.Timedelta(days=1)
def _one(s,a,b,auto,actions=False):
    f=M.visible(s); f=f.loc[(f.index>=a.tz_localize(None))&(f.index<b.tz_localize(None))].rename(columns=str.title)
    if not auto: f.insert(3,"Adj Close",f["Close"])
    if actions: f["Dividends"]=0.0; f["Stock Splits"]=0.0
    f.index.name="Date"; return f
def download(tickers,start=None,end=None,period=None,interval="1d",auto_adjust=True,progress=False,threads=True,group_by="column",actions=False,**k):
    time.sleep(random.uniform(.1,.5)); a,b=_span(period,start,end); T=[tickers] if isinstance(tickers,str) else list(tickers)
    if isinstance(tickers,str) and " " in tickers: T=tickers.split()
    out=pd.concat({t:_one(t,a,b,auto_adjust,actions) for t in T},axis=1)
    if group_by!="ticker": out=out.swaplevel(axis=1).sort_index(axis=1)
    return out
class Ticker:
    def __init__(self,s): self.ticker=s
    def history(self,period="1mo",start=None,end=None,auto_adjust=True,**k): a,b=_span(period,start,end); return _one(self.ticker,a,b,auto_adjust,True)
    @property
    def dividends(self):
        d=M.days()[62::63]; d=d[d<=pd.Timestamp(datetime.now())]; c=M.daily(self.ticker).close.reindex(d); s=(c*.003).round(4); s.index=s.index.tz_localize("America/New_York"); return s
    @property
    def calendar(self): return {} if self.ticker in FUNDS or self.ticker.startswith("XL") else {"Earnings Date":[(datetime.now()+timedelta(days=20+hash(self.ticker)%40)).date()]}
    def get_earnings_dates(self,limit=12):
        ix=pd.DatetimeIndex([pd.Timestamp(datetime.now()).normalize()-pd.Timedelta(days=30+91*i)+pd.Timedelta(hours=16) for i in range(limit)]).tz_localize("America/New_York")
        return pd.DataFrame({"EPS Estimate":1.0,"Reported EPS":1.1,"Surprise(%)":[((i*37)%21)-8.0 for i in range(limit)]},index=ix)
    @property
    def news(self): return []
    @property
    def info(self): return {}
