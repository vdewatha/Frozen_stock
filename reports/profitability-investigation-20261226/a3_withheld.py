"""The BUY signals the app passed over: recheck its replay, finish the unfinished ones, compare with random stocks and SPY."""
from common import *
w = pd.read_csv(f"{D}/withheld.csv.gz"); print("no exit plan, dropped:", w.plan_max_holding_sessions.isna().sum(), w[w.plan_max_holding_sessions.isna()].strategy.unique()); w = w[w.plan_max_holding_sessions.notna()].reset_index(drop=True); a = pd.read_csv(f"{D}/active_enriched.csv")
print("rows", len(w), "unique stock-days", len(w.drop_duplicates(["symbol", "session"])), "unique stock-strategy-days", len(w.drop_duplicates(["symbol", "session", "strategy"])), "sessions", w.session.nunique())
w["i"] = w.session.map(IX) + 1; tech = w.plan_indicator_exit == False
def rp(r, cost=0.0):
    if r.symbol not in A or r.i >= len(CAL) or r.plan_max_holding_sessions != r.plan_max_holding_sessions: return (np.nan, -1, "none")
    return replay(r.symbol, int(r.i), r.plan_stop_loss_pct, r.plan_take_profit_pct, int(r.plan_max_holding_sessions))
r = [rp(x) for x in w.itertuples()]; w["mine"], w["x"], w["how"] = [z[0] for z in r], [z[1] for z in r], [z[2] for z in r]
c = w[tech & (w.status == "scored")]; same = (c.mine - c.gross_return).abs() < .002
print("\n== CHECK of the app's replay (fixed-exit strategies, scored)", len(c), "agree within 0.2pt", round(same.mean(), 3), "app gross", round(c.gross_return.mean() * 1e4, 1), "mine", round(c.mine.mean() * 1e4, 1), "bps; modelled cost", round((c.gross_return - c.net_return).mean() * 1e4, 1), "bps")
w["cost"] = (w.gross_return - w.net_return); w["cost"] = w.cost.fillna(w.groupby("symbol").cost.transform("mean")).fillna(w.cost.mean())
# indicator-exit strategies: the app's exit when it has one, else marked to 24 December
def fin(x):
    if x.status == "scored": return x.gross_return
    return np.nan if x.symbol not in A or x.i >= len(CAL) else (x.mine if x.plan_indicator_exit is False or not x.plan_indicator_exit else A[x.symbol][3][-1] / A[x.symbol][0][int(x.i)] - 1)
w["full"] = [fin(x) for x in w.itertuples()]; w["full_net"] = w.full - w.cost
ex = [IX.get(str(d), len(CAL) - 1) if isinstance(d, str) else len(CAL) - 1 for d in w.exit_date]; w["ex"] = ex
so, sc = A["SPY"][0], A["SPY"][3]
gap = w.barrier.isin(["stop_loss_gap", "take_profit_gap"])
w["spy"] = [np.nan if i >= len(CAL) else ((so[e] if g else sc[e]) / so[int(i)] - 1) for i, e, g in zip(w.i, w.ex, gap)]
w["xs"] = w.full_net - w.spy
print("\n== UNFINISHED TRADES. share unfinished by month:", w.groupby(w.session.str[:7]).status.apply(lambda x: round((x == "open").mean(), 2)).to_dict())
o = w[w.status == "open"]; print("scored only", round(w[w.status == "scored"].net_return.mean() * 1e4, 1), "bps | unfinished marked to 24 Dec", round(o.full_net.mean() * 1e4, 1), "bps, n", o.full_net.notna().sum(), "| all together", round(w.full_net.mean() * 1e4, 1))
u = w.dropna(subset=["full_net"]).copy(); u["week"] = pd.to_datetime(u.session).dt.strftime("%G-%V")
d1 = u.drop_duplicates(["symbol", "session", "strategy"])
for nm, q in (("app's rows", u), ("one per stock-strategy-day", d1), ("one per stock-day", u.drop_duplicates(["symbol", "session"]))):
    print(f"{nm:28s} n={len(q)} net {fmt(cl(q,'full_net','session'),1e4,'bp')} by week {fmt(cl(q,'full_net','week'),1e4,'bp')} | SPY same days {q.spy.mean()*1e4:+.0f}bp | minus SPY {fmt(cl(q,'xs','week'),1e4,'bp')}")
# ---- random stocks: every name in the same list, same next open, same exit rule
U = sorted((set(w.symbol) | set(a.symbol)) & set(A)); sess = sorted(u.session.unique())
R = {(s, d): replay(s, IX[d] + 1, .03, .06, 20)[0] for d in sess if IX[d] + 1 < len(CAL) for s in U}
rm = {d: np.nanmean([R[(s, d)] for s in U]) for d in sess if IX[d] + 1 < len(CAL)}
ft = d1[(d1.plan_indicator_exit == False)].copy(); ft["mine2"] = [R.get((s, d), np.nan) for s, d in zip(ft.symbol, ft.session)]; ft["rnd"] = ft.session.map(rm); ft["skill"] = ft.mine2 - ft.rnd; ft = ft.dropna(subset=["skill"])
print("\n== SIGNAL AGAINST A RANDOM STOCK, same day, same 3%/6%/20 exits, no costs. list", len(U)); print("signals", round(ft.mine2.mean() * 1e4), "bp random", round(ft.rnd.mean() * 1e4), "bp skill", fmt(cl(ft, "skill", "session"), 1e4, "bp"), "by week", fmt(cl(ft, "skill", "week"), 1e4, "bp"))
allr = pd.DataFrame([(d, v) for (s, d), v in R.items()], columns=["d", "v"]); print("random stock every session", round(allr.v.mean() * 1e4), "bp; win share", round((allr.v > 0).mean(), 3))
def table(q, by, col, mn=20):
    out = []
    for k, x in q.groupby(by):
        if len(x) < mn: continue
        m = cl(x, col, "session") if x.session.nunique() > 2 else (x[col].mean(), np.nan, np.nan); out.append((k, len(x), x.symbol.nunique(), x.session.nunique(), x.full_net.mean() * 1e4, x.spy.mean() * 1e4, m[0] * 1e4, m[1] * 1e4, m[2] * 1e4))
    print(pd.DataFrame(out, columns=[by, "n", "stocks", "sessions", "net", "spy", col, "lo", "hi"]).round(0).sort_values(col).to_string(index=False))
print("\n== PER STRATEGY: skill against random stock (fixed-exit rules)"); table(ft, "strategy", "skill")
print("\n== PER STRATEGY: net minus SPY over the same days (all rules)"); table(d1, "strategy", "xs", 8)
print("\n== PER FILTER: net return and net minus SPY, unfinished trades included"); g1 = u.drop_duplicates(["symbol", "session", "strategy", "gate"]); table(g1, "gate", "xs", 10)
rnd = ft.set_index(["symbol", "session", "strategy"]).skill; g1 = g1.join(rnd.rename("skill"), on=["symbol", "session", "strategy"]); print("\n== PER FILTER: skill against a random stock the same day"); table(g1.dropna(subset=["skill"]), "gate", "skill", 10)
# many-comparisons check: how extreme is the best/worst filter when labels are shuffled inside each session?
gg = g1.dropna(subset=["skill"]); cnt = gg.gate.value_counts(); keep = cnt[cnt >= 20].index; gg = gg[gg.gate.isin(keep)]
z = lambda lab: (lambda m, n, s: np.nanmax(np.abs((m - gg.skill.mean()) / (s / np.sqrt(n)))))(pd.Series(gg.skill.values).groupby(lab).mean(), pd.Series(gg.skill.values).groupby(lab).size(), gg.skill.std())
obs = z(gg.gate.values); codes = gg.session.astype("category").cat.codes.values; order = np.argsort(codes, kind="stable"); sorted_g = gg.gate.values[order]; bounds = np.flatnonzero(np.diff(codes[order])) + 1
null = []
for _ in range(400):
    p = np.empty(len(gg), object); p[order] = np.concatenate([RNG.permutation(x) for x in np.split(sorted_g, bounds)]); null.append(z(p))
print("largest filter deviation z", round(obs, 2), "shuffled-label p", round(np.mean(np.array(null) >= obs), 3))
# ---- taken against passed over, like for like
print("\n== TAKEN AGAINST PASSED OVER, same day, both from the next open, 3%/6%/20, no costs")
ta = a[~a.strategy.isin(["rsi2_pullback", "rule_1cd460d679", "rule_7df4090f31"])].copy(); ta["r"] = [R.get((s, d), replay(s, IX[d] + 1, .03, .06, 20)[0]) for s, d in zip(ta.symbol, ta.day)]
rows = []
for d, x in ta.groupby("day"):
    oth = ft[(ft.session == d) & ~ft.symbol.isin(x.symbol)].drop_duplicates("symbol"); al = [replay(s, IX[d] + 1, .03, .06, 20)[0] for s in U]; al = [v for v in al if v == v]
    rows.append((d, len(x), len(oth), x.ret.mean(), x.r.mean(), oth.mine2.mean() if len(oth) else np.nan, np.mean(al)))
q = pd.DataFrame(rows, columns=["day", "taken", "passed", "taken_actual", "taken_replay", "passed_replay", "random"]); print(q.round(4).to_string(index=False)); print("taken minus passed, per day", ((q.taken_replay - q.passed_replay) * 1e4).round(0).tolist(), "| mean", fmt(tcrit_ci(q.taken_replay - q.passed_replay), 1e4, "bp")); print("taken minus random, per day", ((q.taken_replay - q.random) * 1e4).round(0).tolist(), "| mean", fmt(tcrit_ci(q.taken_replay - q.random), 1e4, "bp"))
u.drop(columns=["reason"]).to_csv(f"{D}/withheld_scored.csv.gz", index=False)
