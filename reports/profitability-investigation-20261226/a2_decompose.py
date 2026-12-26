"""Entry timing, exit rule, size and stock choice, each changed on its own while the rest is held fixed."""
from common import *
a = pd.read_csv(f"{D}/active_enriched.csv"); a["opened"] = pd.to_datetime(a.opened, utc=True, format="ISO8601"); a["closed"] = pd.to_datetime(a.closed, utc=True, format="ISO8601")
m5 = pd.read_csv(f"{P}/m5.csv.gz"); m5["at"] = pd.to_datetime(m5["at"], utc=True, format="ISO8601"); m5["day"] = m5["at"].dt.tz_convert("America/New_York").dt.date.astype(str)
lim = daily.set_index(["symbol", "date"])[["high", "low"]]; m5 = m5.join(lim, on=["symbol", "day"], rsuffix="_d"); m5["high"] = m5[["high", "high_d"]].min(axis=1); m5["low"] = m5[["low", "low_d"]].max(axis=1)  # one bad tick (SPY 2026-11-13)
M = {s: x.sort_values("at").reset_index(drop=True) for s, x in m5.groupby("symbol")}
DAYX = {s: x.day.map(IX).to_numpy(float) for s, x in M.items()}
def path(r, stop, take, hold):
    """Walk 5-minute bars from the actual fill. The entry bar itself is skipped (its order against the fill is unknown)."""
    x = M[r.symbol]; k = x["at"].searchsorted(r.opened, side="right"); d0 = IX[r.day]; ds = DAYX[r.symbol]
    S, T = r.entry * (1 - stop) if stop else -1, r.entry * (1 + take) if take else np.inf
    o, h, l, c = (x[f].to_numpy(float) for f in ("open", "high", "low", "close")); end = d0 + hold
    n = np.searchsorted(ds, end, side="right")
    lo, hi = np.flatnonzero(l[k:n] <= S), np.flatnonzero(h[k:n] >= T); i = lo[0] if len(lo) else 10**9; j = hi[0] if len(hi) else 10**9
    if i == j == 10**9: return c[n - 1] / r.entry - 1, "time" if end < len(CAL) else "open"
    if i <= j: return min(S, o[k + i]) / r.entry - 1, "stop"
    return max(T, o[k + j]) / r.entry - 1, "take"
rows = list(a.itertuples())
tech = ~a.strategy.isin(["rsi2_pullback", "rule_1cd460d679", "rule_7df4090f31"])
print("== EXIT RULE, same entries, same size.  Technical trades n", tech.sum(), "| first check: replaying the rule actually used")
used = lambda r: (.03, .03 if r.day <= "2026-11-05" else .06, 20)
z = [path(r, *used(r))[0] if q else np.nan for r, q in zip(rows, tech)]; a["re"] = z; print("actual mean", round(a.ret[tech].mean() * 100, 3), "replayed", round(a.re[tech].mean() * 100, 3), "corr", round(a.re[tech].corr(a.ret[tech]), 3), "| within 0.5pt:", int(((a.re - a.ret).abs() < .005)[tech].sum()))
plans = {"3/3/20": (.03, .03, 20), "3/6/20": (.03, .06, 20), "3/none/20": (.03, 0, 20), "5/5/20": (.05, .05, 20), "5/10/20": (.05, .10, 20), "10/none/20": (.10, 0, 20), "hold 1": (0, 0, 1), "hold 5": (0, 0, 5), "hold 10": (0, 0, 10), "hold 20": (0, 0, 20)}
T = a[tech].copy(); Tr = [r for r, q in zip(rows, tech) if q]
import copy
for n, p in plans.items():
    T["alt"] = [path(r, *p)[0] for r in Tr]; T["d"] = T.alt - T.ret
    # the same rule run on SPY, bought at the same minute
    sp = []
    for r in Tr:
        x = M["SPY"]; k = x["at"].searchsorted(r.opened, side="right") - 1; q = r._replace(symbol="SPY", entry=float(x.open[k])); sp.append(path(q, *p)[0])
    T["s"] = sp; T["x"] = T.alt - T.s
    print(f"{n:11s} mean {T.alt.mean()*100:+.2f}%  $ {(T.alt*T.cost).sum():+8.0f}  minus actual {fmt(cl(T,'d','day'))}   SPY same rule {T.s.mean()*100:+.2f}%  excess {fmt(cl(T,'x','day'))}")
print("\n== ENTRY TIMING, 3/6/20 rule on daily bars, only the entry moment changes (technical trades)")
base = [replay(r.symbol, IX[r.day], .03, .06, 20)[0] for r in Tr]
act = [path(r, .03, .06, 20)[0] for r in Tr]
nxt = [replay(r.symbol, IX[r.day] + 1, .03, .06, 20)[0] for r in Tr]
T["a"] = act
for n, v in (("day open", base), ("next open", nxt)): T["v"] = v; T["d"] = T.v - T.a; print(f"{n:10s} mean {T.v.mean()*100:+.2f}% vs actual entry {T.a.mean()*100:+.2f}%  diff {fmt(cl(T,'d','day'))}")
dayrng = [(r.entry - A[r.symbol][2][IX[r.day]]) / (A[r.symbol][1][IX[r.day]] - A[r.symbol][2][IX[r.day]]) for r in rows]
a["pos"] = dayrng; a["to_close"] = [A[r.symbol][3][IX[r.day]] / r.entry - 1 for r in rows]; a["spy_close"] = [A["SPY"][3][IX[r.day]] / r.spy_in - 1 for r in rows]; a["xc"] = a.to_close - a.spy_close
print(pd.DataFrame(dict(day=T.day, actual=act, next_open=nxt, day_open=base)).groupby("day").agg(["mean"]).round(4).to_string())
print("entry price position in the day's range (0 low, 1 high)", fmt(cl(a, "pos", "day"), 1, "")); print("entry to same-day close", fmt(cl(a, "to_close", "day")), "SPY", fmt(cl(a, "spy_close", "day")), "excess", fmt(cl(a, "xc", "day")))
print("fill vs decision price bps", round(((a.entry / a.decision - 1) * 1e4).mean(), 2))
print("\n== STOCK CHOICE: next-k-session return from the entry-day close, against every stock in the 61-name list the same day")
U = sorted((set(pd.read_csv(f"{D}/withheld.csv.gz").symbol) | set(a.symbol)) - {"^VIX"}); C = PX["adj"][U].to_numpy()
for k in (1, 5, 10, 20):
    v, rk = [], []
    for r in rows:
        i = IX[r.day]; j = i + k
        if j >= len(CAL): v.append(np.nan); rk.append(np.nan); continue
        f = C[j] / C[i] - 1; m = f[U.index(r.symbol)]; v.append(m - np.nanmean(f)); rk.append((f < m).mean() / (1 - 1 / len(U)))
    a["v"], a["rk"] = v, rk; b = a.dropna(subset=["v"]); print(f"k={k:2d} n={len(b)} excess {fmt(cl(b,'v','day'))}  rank percentile {fmt(cl(b,'rk','day'),1,'')}  names {b.symbol.nunique()}")
print("\n== SIZE"); m = a.cost.mean(); eq = (a.ret * m).sum(); print("actual $", round(a.pnl.sum(), 2), "equal size, same total money $", round(eq, 2), "effect of sizing $", round(a.pnl.sum() - eq, 2), "corr(size, ret)", round(a.cost.corr(a.ret), 3), "size range", a.cost.min().round(), a.cost.median().round(), a.cost.max().round())
w = a.cost / a.cost.mean(); perm = np.array([(RNG.permutation(a.cost.to_numpy()) * a.ret).sum() for _ in range(5000)]); print("size shuffle 95% range $", np.percentile(perm, [2.5, 97.5]).round(0), "p", round((np.abs(perm - eq) >= abs(a.pnl.sum() - eq)).mean(), 3))
print("\n== 'LOSSES THAT HAD BEEN 1% AHEAD': daily bars against 5-minute bars after the fill")
def mfe(r):
    x = M[r.symbol]; i, j = x["at"].searchsorted(r.opened, side="right"), x["at"].searchsorted(r.closed, side="right") - 1
    return (x.high[i:j].max() / r.entry - 1) if j > i else 0.0
a["mfe5"] = [mfe(r) for r in rows]; L = a[a.ret <= 0]; app = pd.read_csv(f"{D}/app_losses.csv").set_index("key"); print("losing trades", len(L), "| app (daily bars, whole entry day)", int((app.mfe >= .01).sum()), "| 5-minute after the fill", int((L.mfe5 >= .01).sum()))
# what a coin-flip price would show: driftless walk with the same daily volatility and barriers
sig = np.median([np.nanstd(np.diff(np.log(A[s][3][-60:]))) for s in a.symbol]); st = sig / np.sqrt(78)
def null(take, n=20000, steps=78 * 20):
    hit = np.zeros(n, bool); done = np.zeros(n, bool); lose = np.zeros(n, bool); x = np.zeros(n)
    for _ in range(steps):
        x += RNG.normal(0, st, n) * ~done; hit |= (x >= .01) & ~done; s = (x <= -.03) & ~done; g = (x >= take) & ~done; lose |= s; done |= s | g
    lose |= ~done & (x <= 0); return hit[lose].mean(), lose.mean()
for tk in (.03, .06): h, l = null(tk); print(f"coin-flip price, 3% stop, {tk:.0%} target: {h:.0%} of losers were 1% ahead first; {l:.0%} lose")
import os; a.to_csv(f"{D}/.tmp.csv", index=False); os.replace(f"{D}/.tmp.csv", f"{D}/active_enriched.csv")  # atomic: a3 and a4 read this file
