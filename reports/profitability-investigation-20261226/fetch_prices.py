"""Free daily and 5-minute bars (Yahoo chart API; tickers only are sent).  usage: fetch_prices.py DATA_DIR CACHE_DIR
Yahoo keeps 5-minute bars for about 60 days, so the 5-minute set cannot be fetched again after late December 2026."""
import json, os, sys, time, urllib.request, urllib.parse
import pandas as pd
D, C = sys.argv[1], sys.argv[2]; os.makedirs(C, exist_ok=True)
w = pd.read_csv(f"{D}/withheld.csv.gz"); t = pd.read_csv(f"{D}/trades.csv"); tr = sorted(set(t[t.book != "qa"].symbol))
sect = "XLK XLF XLV XLE XLI XLY XLP XLU XLB XLRE XLC SMH".split(); bench = ["SPY", "VOO", "RSP", "SGOV", "BIL", "QQQ", "IWM", "DIA", "^VIX"]
allsym = sorted(set(w.symbol) | set(tr) | set(sect) | set(bench))
def get(s, interval, p1, p2):
    q = urllib.parse.urlencode(dict(period1=p1, period2=p2, interval=interval, events="div,split", includePrePost="false"))
    r = urllib.request.Request(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(s.replace('.', '-'))}?{q}", headers={"User-Agent": "Mozilla/5.0"})
    return json.load(urllib.request.urlopen(r, timeout=30))["chart"]["result"][0]
now = int(time.time())
def frame(x, s):
    q = x["indicators"]["quote"][0]; o = pd.DataFrame(dict(ts=x["timestamp"], open=q["open"], high=q["high"], low=q["low"], close=q["close"], volume=q["volume"]))
    if "adjclose" in x["indicators"]: o["adj"] = x["indicators"]["adjclose"][0]["adjclose"]
    o.insert(0, "symbol", s); return o
dl, dv, il = [], [], []
for s in allsym:
    x = get(s, "1d", 1767225600, now); dl.append(frame(x, s))
    for e in (x.get("events") or {}).get("dividends", {}).values(): dv.append(dict(symbol=s, ts=e["date"], amount=e["amount"]))
    for e in (x.get("events") or {}).get("splits", {}).values(): print("split", s, e)
    time.sleep(.25)
d = pd.concat(dl); d["date"] = pd.to_datetime(d.ts, unit="s", utc=True).dt.tz_convert("America/New_York").dt.date.astype(str)
d.drop(columns="ts").round(6).to_csv(f"{C}/daily.csv.gz", index=False)
v = pd.DataFrame(dv); v["date"] = pd.to_datetime(v.ts, unit="s", utc=True).dt.tz_convert("America/New_York").dt.date.astype(str); v.drop(columns="ts").to_csv(f"{C}/dividends.csv", index=False)
for s in sorted(set(tr) | set(sect) | {"SPY"}):
    try: il.append(frame(get(s, "5m", now - 59 * 86400, now), s))
    except Exception as e: print("5m failed", s, e)
    time.sleep(.25)
i = pd.concat(il).dropna(subset=["close"]); i["at"] = pd.to_datetime(i.ts, unit="s", utc=True); i.drop(columns="ts").round(4).to_csv(f"{C}/m5.csv.gz", index=False)
print(len(allsym), "symbols daily", d.date.min(), d.date.max(), "| 5m", i.symbol.nunique(), i["at"].min(), i["at"].max())
