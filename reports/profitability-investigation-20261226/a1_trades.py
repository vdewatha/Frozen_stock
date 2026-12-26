"""Closed trades: ledger, benchmarks on the same money and dates, and the selection/entry/exit/size split."""
from common import *
import json
t = pd.read_csv(f"{D}/trades.csv"); 
for c in ("opened", "closed"): t[c] = pd.to_datetime(t[c], utc=True, format="ISO8601")
m5 = pd.read_csv(f"{P}/m5.csv.gz"); m5["at"] = pd.to_datetime(m5["at"], utc=True, format="ISO8601"); M = {s: x.sort_values("at") for s, x in m5.groupby("symbol")}
def px(sym, when):
    """Last 5-minute close at or before the END of the bar containing `when` start; open of the containing bar."""
    x = M[sym]; k = x["at"].searchsorted(when, side="right") - 1; return float(x["open"].iloc[k]) if k >= 0 else np.nan
div = pd.read_csv(f"{P}/dividends.csv")
def dvd(sym, a, b): x = div[(div.symbol == sym) & (div.date > a) & (div.date <= b)]; return x.amount.sum()
print("== LEDGER"); print(t.groupby("book").agg(n=("pnl", "size"), pnl=("pnl", "sum"), bought=("cost", "sum")).round(2))
b = pd.read_csv(f"{D}/book_daily.csv"); print("passive price P&L", b.groupby("symbol").pnl.sum().round(2).to_dict(), "total", round(b.pnl.sum(), 2))
a = t[t.book == "active"].copy(); et = a.opened.dt.tz_convert("America/New_York"); xt = a.closed.dt.tz_convert("America/New_York")
a["day"] = et.dt.date.astype(str); a["xday"] = xt.dt.date.astype(str); a["hour"] = et.dt.hour + et.dt.minute / 60
early = a.opened < m5["at"].min()
a["spy_in"] = [px("SPY", w) for w in a.opened]; a["spy_out"] = [px("SPY", w) for w in a.closed]
print("trades opened before the 5-minute history:", int(early.sum()))
a["sec"] = [sec(s) for s in a.symbol]; a["sec_ret"] = [px(s, y) / px(s, x) - 1 for s, x, y in zip(a.sec, a.opened, a.closed)]
a["spy_ret"] = a.spy_out / a.spy_in - 1; a["div"] = [dvd(s, x, y) for s, x, y in zip(a.symbol, a.day, a.xday)]; a["div_ret"] = a["div"] / a.entry
a["held"] = [IX[y] - IX[x] for x, y in zip(a.day, a.xday)]
a["xs_spy"] = a.ret - a.spy_ret; a["xs_sec"] = a.ret - a.sec_ret; a["sec_vs_spy"] = a.sec_ret - a.spy_ret
print("\n== ACTIVE n", len(a), "entry days", a.day.nunique(), "| per entry day", a.groupby("day").size().to_dict())
print("mean ret by trade", fmt(boot([[x] for x in a.ret])), "| clustered by entry day", fmt(cl(a, "ret", "day")), "| day means t", fmt(tcrit_ci(a.groupby("day").ret.mean())))
print("dollar weighted", round(a.pnl.sum() / a.cost.sum() * 100, 3), "%; unpaid dividends on active lots $", round((a["div"] * a.qty).sum(), 2))
for c in ("spy_ret", "sec_vs_spy", "xs_sec", "xs_spy"): print(f"{c:11s} mean", fmt(cl(a, c, "day")), "sum $", round((a[c] * a.cost).sum(), 2))
icc = lambda c: (lambda g, N, k: ((g.size() * (g.mean() - a[c].mean()) ** 2).sum() / (k - 1) - ((a[c] - g.transform("mean")) ** 2).sum() / (N - k)) / ((g.size() * (g.mean() - a[c].mean()) ** 2).sum() / (k - 1) + (N / k - 1) * ((a[c] - g.transform("mean")) ** 2).sum() / (N - k)))(a.groupby("day")[c], len(a), a.day.nunique())
print("ICC ret", round(icc("ret"), 3), "sd per trade", round(a.ret.std() * 100, 2))
# concentration of capital: daily exposure
exp = pd.Series({d: a[(a.day <= d) & (a.xday > d)].cost.sum() for d in CAL if d >= "2026-10-30"}); print("active capital at close: mean $", round(exp.mean()), "peak $", round(exp.max()), exp.idxmax(), "lots peak", max(((a.day <= d) & (a.xday > d)).sum() for d in exp.index))
print("dollar-days: active return on average capital in use", round(a.pnl.sum() / exp.mean() * 100, 2), "%")
sg = lambda x, y: (PX["adj"]["SGOV"][y] / PX["adj"]["SGOV"][x] - 1)
a["cash_ret"] = [sg(x, y) for x, y in zip(a.day, a.xday)]
U = sorted((set(pd.read_csv(f"{D}/withheld.csv.gz").symbol) | set(a.symbol)) - {"^VIX"}); print("universe", len(U))
ew = PX["adj"][U].pct_change().mean(axis=1); 
a["ew_ret"] = [np.prod(1 + ew[(ew.index > x) & (ew.index <= y)]) - 1 for x, y in zip(a.day, a.xday)]
for c in ("cash_ret", "spy_ret", "ew_ret"): print("same money, same dates:", c, "$", round((a[c] * a.cost).sum(), 2), "| active minus it", fmt(cl(a.assign(z=a.ret + a.div_ret - a[c]), "z", "day")))
print("\n== BY GROUP")
for g in ("strategy", "sec", "day"):
    r = a.groupby(g).agg(n=("ret", "size"), pnl=("pnl", "sum"), ret=("ret", "mean"), spy=("spy_ret", "mean"), xs=("xs_spy", "mean"), win=("ret", lambda x: (x > 0).mean())); print(r.sort_values("pnl").round(4).to_string())
a["hold_bucket"] = pd.cut(a.held, [-1, 0, 1, 5, 10, 40], labels=["same day", "next day", "2-5", "6-10", "11+"]); a["tod"] = pd.cut(a.hour, [9, 10, 11.5, 14, 16], labels=["9:30-10", "10-11:30", "11:30-14", "14-16"])
for g in ("hold_bucket", "tod"): print(a.groupby(g, observed=True).agg(n=("ret", "size"), days=("day", "nunique"), pnl=("pnl", "sum"), ret=("ret", "mean"), xs=("xs_spy", "mean"), win=("ret", lambda x: (x > 0).mean())).round(4).to_string())
s = a[a.exit_kind.str.contains("stop")]; print("stops", len(s), "sum", s.pnl.sum().round(2), "mean", s.ret.mean().round(4), "slip beyond 3% $", round(((s.ret + .03).clip(upper=0) * s.cost).sum(), 2)); w = a.sort_values("pnl"); print("top5 losers", w.pnl.head(5).sum().round(2), "top5 winners", w.pnl.tail(5).sum().round(2))
a.to_csv(f"{D}/active_enriched.csv", index=False)
print("\n== WHOLE ACCOUNT benchmarks from 2026-09-11 close"); 
for s in ("SPY", "VOO", "RSP", "SGOV"): print(s, "price", round((PX["close"][s]["2026-12-24"] / PX["close"][s]["2026-09-11"] - 1) * 100, 3), "with dividends", round((PX["adj"][s]["2026-12-24"] / PX["adj"][s]["2026-09-11"] - 1) * 100, 3))
ews = (1 + ew[(ew.index > "2026-09-11")]).prod() - 1; print("equal weight universe (hindsight list)", round(ews * 100, 3)); 
for s0 in ("2026-10-30", "2026-11-10"): print("from", s0, {s: round((PX["adj"][s]["2026-12-24"] / PX["adj"][s][s0] - 1) * 100, 3) for s in ("SPY", "VOO", "RSP", "SGOV")})
