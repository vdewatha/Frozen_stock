"""Clustering, the passive arm, the account headline, costs, and how many trades a verdict needs."""
from common import *
a = pd.read_csv(f"{D}/active_enriched.csv"); b = pd.read_csv(f"{D}/book_daily.csv"); f = pd.read_csv(f"{D}/fills.csv"); t = pd.read_csv(f"{D}/trades.csv"); div = pd.read_csv(f"{P}/dividends.csv")
print("== PASSIVE ARM"); sh = b.pivot(index="session", columns="symbol", values="shares"); tot = 0
for s in ("SGOV", "VOO"):
    x = div[(div.symbol == s) & (div.date > "2026-11-10") & (div.date <= "2026-12-24")]
    for r in x.itertuples():
        prev = [d for d in sh.index if d < r.date][-1]; v = sh.loc[prev, s] * r.amount; tot += v; print(s, r.date, r.amount, "shares", sh.loc[prev, s], "$", round(v, 2))
pp = b.pnl.sum(); print("price P&L", round(pp, 2), "dividends the paper broker never paid", round(tot, 2), "total return $", round(pp + tot, 2), "| T-bill leg", round(b[b.symbol == "SGOV"].pnl.sum(), 2), "VOO leg", round(b[b.symbol == "VOO"].pnl.sum(), 2))
val = b.assign(v=b.close * b.shares).groupby("session").v.sum(); print("average passive value $", round(val.mean()), "final", round(val.iloc[-1]))
print("\n== ACCOUNT"); act, prb = a.pnl.sum(), t[t.book == "probe"].pnl.sum(); cash = 5969.92; ident = 100000 + act + prb + t[t.book == "qa"].pnl.sum() + pp; print("rebuilt equity before fees", round(ident, 2), "broker", 99630.31, "fees", round(ident - 99630.31, 2))
voo = 100000 * (PX["adj"]["VOO"]["2026-12-24"] / PX["adj"]["VOO"]["2026-09-11"] - 1); print("VOO since 2026-09-11 $", round(voo, 2), "gap to account incl. unpaid dividends $", round(-369.69 + tot - voo, 2))
sg = 100000 * (PX["adj"]["SGOV"]["2026-12-24"] / PX["adj"]["SGOV"]["2026-09-11"] - 1); print("all in T-bills since 2026-09-11 $", round(sg, 2), "| account minus T-bills $", round(-369.69 + tot - sg, 2))
gross = pd.Series(0.0, CAL); 
for r in a.itertuples(): gross += [r.cost if r.day <= d < r.xday else 0 for d in CAL]
eqx = gross.add((b[b.symbol == "VOO"].set_index("session").eval("close*shares")).reindex(CAL).fillna(0)); w = [d for d in CAL if d >= "2026-09-11"]; print("average share of the account in stocks since 2026-09-11", round(eqx[w].mean() / 1000, 1), "%")
# same average exposure, held steadily
steady = gross[[d for d in CAL if d >= "2026-10-30"]].mean(); s0 = PX["adj"]["SPY"]; st = steady * (s0["2026-12-24"] / s0["2026-10-30"] - 1); spy = (a.spy_ret * a.cost).sum(); print("\n== WHERE THE ACTIVE LOSS CAME FROM ($)"); print("steady SPY holding of the average active capital", round(st, 2)); print("being invested on those days rather than steadily", round(spy - st, 2)); print("stock result beyond SPY", round(act - spy, 2)); 
g = a.assign(x=a.xs_spy * a.cost).groupby("day").x.sum(); bs = [g.sample(len(g), replace=True, random_state=i).sum() for i in range(5000)]; print("  95% range, resampling the 9 entry days", np.percentile(bs, [2.5, 97.5]).round(0), {k: round(v) for k, v in g.items()})
print("\n== CLUSTERING"); top4 = a[a.day <= "2026-11-06"]; print("first four entry days: trades", len(top4), "pnl", round(top4.pnl.sum(), 2), "| everything after", len(a) - len(top4), round(a.pnl.sum() - top4.pnl.sum(), 2))
d = a.groupby("day").agg(ret=("ret", "mean"), spy=("spy_ret", "mean")); print("corr(trade return, SPY over the same hold)", round(a.ret.corr(a.spy_ret), 3), "by day", round(d.ret.corr(d.spy), 3)); x = np.polyfit(a.spy_ret, a.ret, 1); print("slope on SPY", x.round(3))
print("stops by exit day", a[a.exit_kind.str.contains("stop")].groupby("xday").size().to_dict())
def perm(col, y, n=4000):
    """Shuffle results inside each entry day; how often do group averages differ as much as the real ones?"""
    z = a[[col, y, "day"]].dropna().sort_values("day"); v = z[y].to_numpy(); G = pd.get_dummies(z[col]).to_numpy(float); m = G.sum(0); idx = np.split(np.arange(len(v)), np.flatnonzero(z.day.to_numpy()[1:] != z.day.to_numpy()[:-1]) + 1)
    F = lambda w: (((w @ G) / m - w.mean()) ** 2 * m).sum(); o = F(v)
    return np.mean([F(np.concatenate([RNG.permutation(v[i]) for i in idx])) >= o - 1e-12 for _ in range(n)])
a["tod"] = pd.cut(a.hour, [9, 10, 11.5, 14, 16]).astype(str)
for c in ("strategy", "tod", "sec"): print("does", c, "matter beyond the entry day? shuffled p, raw return", round(perm(c, "ret"), 3), "minus SPY", round(perm(c, "xs_spy"), 3))
print("symbols traded more than once and always losing:", [(s, len(x), round(x.pnl.sum(), 1)) for s, x in a.groupby("symbol") if len(x) > 1 and (x.ret <= 0).all()]); p = (a.ret <= 0).mean(); print("chance expectation of such symbols", round(sum(p ** len(x) for _, x in a.groupby("symbol") if len(x) > 1), 1))
print("\n== COST"); q = f[f.sip_bps.notna()]; print("fills with a consolidated-tape reference", len(q), "mean slippage per side bps", round(q.sip_bps.mean(), 2), "notional weighted", round(np.average(q.sip_bps, weights=q.qty * q.price), 2), "ci", np.round(tcrit_ci(q.sip_bps), 2))
for c in (10, 25): print(f"extra {c} bps a round trip on the active trades $", round(-c / 1e4 * a.cost.sum(), 2))
print("notional traded, active, one way $", round(a.cost.sum()))
print("\n== HOW MUCH EVIDENCE A VERDICT NEEDS"); sd = a.xs_spy.std(); day = a.groupby("day").xs_spy.mean().std()
for e in (.0025, .005, .01): print(f"edge {e*1e4:.0f} bps a trade beyond SPY, trade sd {sd*100:.1f}%: independent trades for 80% power", int(np.ceil((2.8 * sd / e) ** 2)), "| entry days at day sd", int(np.ceil((2.8 * day / e) ** 2)))
