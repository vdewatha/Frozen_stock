"""Reproduce the earlier session's figures, then stress the results that look strongest."""
from common import *
a = pd.read_csv(f"{D}/active_enriched.csv"); u = pd.read_csv(f"{D}/withheld_scored.csv.gz"); app = pd.read_csv(f"{D}/app_losses.csv")
print("== EARLIER FIGURES"); s = u[u.status == "scored"]; T, W = [], []
for d, x in a.groupby("day"):
    o = s[(s.session == d) & ~s.symbol.isin(x.symbol)]
    if len(o): T.append(x.ret.mean()); W.append(o.net_return.mean())
print("taken, mean of", len(T), "sessions", round(np.mean(T) * 100, 2), "%; passed over", round(np.mean(W) * 100, 2), "%; difference", fmt(tcrit_ci(np.array(T) - np.array(W))), "| taken by trade", round(a.ret.mean() * 100, 2), "%")
for g in ("shadow", "time_of_day", "launch_admission"): x = u[u.gate == g]; print(g, "app rows, finished only", round(x[x.status == "scored"].net_return.mean() * 100, 2), "| unfinished included", round(x.full_net.mean() * 100, 2), "| SPY same days", round(x.spy.mean() * 100, 2), "| sessions", x.session.nunique())
C = PX["close"]; r = []
for x in a.itertuples():
    h = IX[x.day] + (10 if x.strategy in ("rsi2_pullback", "rule_1cd460d679", "rule_7df4090f31") else 20) - 1; e = IX[x.xday]
    if h < len(CAL) and h > e: r.append((x.xday, x.exit_kind, C[x.symbol].iloc[h] / x.exit - 1, C["SPY"].iloc[h] / x.spy_out - 1))
r = pd.DataFrame(r, columns=["xday", "kind", "after", "spy"]); r["xs"] = r.after - r.spy
print("after exit to the planned horizon: n", len(r), fmt(cl(r, "after", "xday")), "SPY", round(r.spy.mean() * 100, 2), "minus SPY", fmt(cl(r, "xs", "xday"))); print(r.groupby("kind").agg(n=("after", "size"), after=("after", "mean"), xs=("xs", "mean")).round(4).to_string())
print("\n== REPLAY DISAGREEMENTS (technical trades, more than 0.5 points)"); z = a[(a.re - a.ret).abs() >= .005]; print(z[["entry_id", "symbol", "strategy", "day", "xday", "entry", "exit", "ret", "re", "exit_kind"]].round(4).to_string(index=False))
m5 = pd.read_csv(f"{P}/m5.csv.gz"); q = m5[(m5.symbol == "AAPL") & m5["at"].str.startswith("2026-10-30 18:2")]; print(q[["at", "low", "high"]].to_string(index=False))
print("\n== RE-ENTRY BLOCKS POOLED (stop_cooldown, stoploss_guard, exit_cooldown)"); x = u[u.gate.isin(["stop_cooldown", "stoploss_guard", "exit_cooldown"])].drop_duplicates(["symbol", "session", "strategy"])
print("n", len(x), "stocks", x.symbol.nunique(), "by session", x.groupby("session").agg(n=("xs", "size"), net=("full_net", "mean"), xs=("xs", "mean")).round(4).to_dict("index")); print("minus SPY", fmt(cl(x, "xs", "session")), "t over sessions", fmt(tcrit_ci(x.groupby("session").xs.mean())))
print("\n== STABILITY of the all-signals result, one per stock-strategy-day"); d1 = u.drop_duplicates(["symbol", "session", "strategy"])
for n, q in (("2-6 Nov", d1[d1.session <= "2026-11-06"]), ("11-30 Nov", d1[(d1.session > "2026-11-06") & (d1.session < "2026-12")]), ("December", d1[d1.session >= "2026-12"])): print(f"{n:10s} n={len(q)} net {q.full_net.mean()*1e4:+.0f}bp SPY {q.spy.mean()*1e4:+.0f}bp minus SPY {fmt(cl(q,'xs','session'),1e4,'bp')}")
print("weekly mean of net minus SPY", (d1.groupby("week").xs.mean() * 1e4).round().to_dict(), "t interval", fmt(tcrit_ci(d1.groupby("week").xs.mean()), 1e4, "bp"))
fx = d1[d1.strategy == "rule_7df4090f31"]; print("rule_7df4090f31 by session", {k: (len(v), round(v["xs"].mean() * 1e4)) for k, v in fx.groupby("session")}, "weekly t", fmt(tcrit_ci(fx.groupby("week").xs.mean()), 1e4, "bp"))
bb = d1[d1.strategy == "bollinger_mean_reversion"]; print("bollinger by session", {k: (len(v), round(v["xs"].mean() * 1e4)) for k, v in bb.groupby("session")}, "weekly t", fmt(tcrit_ci(bb.groupby("week").xs.mean()), 1e4, "bp"))

print("\n== AGAINST A RANDOM STOCK, one mean per week, small-sample t interval")
U = sorted((set(u.symbol) | set(a.symbol)) & set(A)); memo = {}
def R(s, d):
    if (s, d) not in memo: memo[(s, d)] = replay(s, IX[d] + 1, .03, .06, 20)[0] if IX[d] + 1 < len(CAL) else np.nan
    return memo[(s, d)]
def skill(q):
    q = q[~q.plan_indicator_exit.astype(bool)].copy(); q["skill"] = [R(s, d) - np.nanmean([R(v, d) for v in U]) for s, d in zip(q.symbol, q.session)]; return q.dropna(subset=["skill"])
k = skill(d1); from scipy import stats
for n, q in k.groupby("strategy"):
    w = q.groupby("week").skill.mean(); 
    if len(w) > 3: print(f"{n:26s} n={len(q)} weeks={len(w)} {fmt(tcrit_ci(w),1e4,'bp')}  p={stats.ttest_1samp(w,0).pvalue:.3f} (8 strategies tested, so p must be under 0.006)  weeks above zero {(w>0).sum()}")
print("all signals", fmt(tcrit_ci(k.groupby("week").skill.mean()), 1e4, "bp")); r = skill(x); print("re-entry blocks: n", len(r), fmt(cl(r, "skill", "session"), 1e4, "bp"), "sessions", r.session.nunique(), "| t over sessions", fmt(tcrit_ci(r.groupby("session").skill.mean()), 1e4, "bp"))
