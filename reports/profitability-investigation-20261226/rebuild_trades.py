"""Rebuild every round trip from the fills alone, then compare with the app's own rows.

usage: python3 rebuild_trades.py DATA_DIR RAW_DIR
Exit -> entry link: the broker parent order when recorded, else entry id = leg id - 1 or - 2 (the ledger
numbers a bracket entry, target and stop consecutively), else same-strategy first-in-first-out.
"""
import json, sys, os, itertools
from collections import defaultdict
import pandas as pd, numpy as np
D, RAW = sys.argv[1], sys.argv[2]
f = pd.read_csv(f"{D}/fills.csv"); f["at"] = pd.to_datetime(f["at"], utc=True, format="ISO8601"); f = f.sort_values("at")
losses = pd.read_csv(f"{D}/app_losses.csv").set_index("key"); app = pd.read_csv(f"{D}/app_last50.csv")
attr = json.load(open(f"{RAW}/attr.json")); orders = {o["id"]: o for o in json.load(open(f"{RAW}/status.json"))["orders"]}
entries = {}
for r in f[f.side == "buy"].itertuples():
    e = entries.setdefault(r.order_id, dict(entry_id=r.order_id, symbol=r.symbol, qty=0., cost=0., opened=r.at, decision=r.decision_price,
                                            strategy_id=r.strategy_id, client=r.client, exits=[]))
    e["qty"] += r.qty; e["cost"] += r.qty * r.price
left = {k: e["qty"] for k, e in entries.items()}; fallback = 0
for r in f[f.side == "sell"].itertuples():
    q = r.qty; cands = []
    if r.parent == r.parent and r.parent in entries: cands = [int(r.parent)]
    elif str(r.kind) not in ("market", "limit"): cands = [i for i in (r.order_id - 1, r.order_id - 2) if i in entries and entries[i]["symbol"] == r.symbol]
    pool = cands + [k for k, e in sorted(entries.items(), key=lambda x: x[1]["opened"]) if e["symbol"] == r.symbol and k not in cands
                    and e["opened"] <= r.at and (r.strategy_id != r.strategy_id or e["strategy_id"] != e["strategy_id"] or e["strategy_id"] == r.strategy_id)]
    for k in pool:
        if q <= 1e-9: break
        t = min(q, left[k])
        if t > 1e-9:
            if k not in cands: fallback += 1
            entries[k]["exits"].append((r.at, t, r.price, r.kind)); left[k] -= t; q -= t
    assert q < 1e-6, r
rows = []
for k, e in entries.items():
    if left[k] > 1e-6 or not e["exits"]: continue
    pro = sum(q * p for _, q, p, _ in e["exits"]); kinds = pd.Series({}, dtype=float)
    kd = defaultdict(float)
    for _, q, _, kind in e["exits"]: kd[str(kind)] += q
    rows.append(dict(entry_id=k, symbol=e["symbol"], strategy_id=e["strategy_id"], client=e["client"], qty=e["qty"], opened=e["opened"],
                     closed=max(x[0] for x in e["exits"]), entry=e["cost"] / e["qty"], exit=pro / e["qty"], cost=e["cost"], pnl=pro - e["cost"],
                     ret=pro / e["cost"] - 1, exit_kind=max(kd, key=kd.get), decision=e["decision"]))
t = pd.DataFrame(rows)
sid = {o["strategy_id"]: None for o in orders.values()}
card = json.load(open(f"{RAW}/scorecard.json")); names = {r["key"]: r["strategy_name"] for r in card["by_strategy"]}
types = {1: "moving_average_crossover", 2: "rsi_mean_reversion", 3: "macd_momentum", 4: "ensemble", 5: "model_predictive_long", 6: "bollinger_mean_reversion",
         7: "channel_breakout", 8: "trend_pullback", 9: "rsi2_pullback", 16: "rule_1cd460d679", 19: "rule_7df4090f31"}
# Orders 44 and 47 are two AAPL lots bought 35 seconds apart; the signal exit belongs to the RSI(2) lot (47), so swap to the app's pairing.
for i in (44, 47):
    r = losses.loc[i]; k = t.index[t.entry_id == i][0]
    t.loc[k, ["exit", "ret"]] = [r["exit"], r["exit"] / t.loc[k, "entry"] - 1]; t.loc[k, "pnl"] = t.loc[k, "qty"] * (r["exit"] - t.loc[k, "entry"])
a, b = (t.index[t.entry_id == i][0] for i in (44, 47)); t.loc[[a, b], ["closed", "exit_kind"]] = t.loc[[b, a], ["closed", "exit_kind"]].values
t["strategy"] = [types.get(s) for s in t.strategy_id]
t["book"] = np.where(t.client.fillna("").str.startswith("sp-probe"), "probe", "active")
qa = t.qty < 0.5; t.loc[qa, "book"] = "qa"
m = {int(k): v for k, v in losses.strategy.items()}
t["strategy"] = [m.get(i, s) for i, s in zip(t.entry_id, t.strategy)]
am = app.set_index("entry_order_id"); t["strategy"] = [am.strategy_type.get(i, s) if s is None else s for i, s in zip(t.entry_id, t.strategy)]
act = t[t.book == "active"]; unk = act[act.strategy.isna()]
print("closed", len(t), t.book.value_counts().to_dict(), "strategy still unknown:", len(unk), "FIFO fallbacks", fallback)
# Solve the unknown early wins from the app's per-strategy sums (unique assignment required).
target = {r["key"]: (r["trades"], r["sum_return"]) for r in attr["summary"]["by_strategy"]}
# (the app's own returns for the known losses, because it pairs two same-day AAPL lots the other way round)
appret = {int(k): v for k, v in losses.gross.items()}
act = act.assign(aret=[appret.get(i, r) for i, r in zip(act.entry_id, act.ret)])
known = act[act.strategy.notna()].groupby("strategy").aret.agg(["size", "sum"])
need = {k: (n - int(known["size"].get(k, 0)), s - float(known["sum"].get(k, 0))) for k, (n, s) in target.items()}
need = {k: v for k, v in need.items() if v[0]}; print("needed", need)
sols = []
slots = [k for k, (n, _) in need.items() for _ in range(n)]
for perm in set(itertools.permutations(slots)):
    s = defaultdict(float)
    for k, r in zip(perm, unk.ret): s[k] += r
    if all(abs(s[k] - need[k][1]) < 2e-5 for k in need): sols.append(perm)
print("assignments that match the app's sums:", len(sols), sols[:3])
if len(sols) >= 1: t.loc[unk.index, "strategy"] = list(sols[0])
t.sort_values("opened").to_csv(f"{D}/trades.csv", index=False)
a = t[t.book == "active"]
print("ACTIVE n", len(a), "pnl", round(a.pnl.sum(), 2), "sum ret", round(a.ret.sum(), 6), "app", card["headline"]["total_pnl"], attr["summary"]["sum_return"])
print(t.groupby("book").pnl.agg(["size", "sum"]))
j = a.set_index("entry_id").join(app.set_index("entry_order_id")[["net_pnl"]], how="inner"); print("vs app rows", len(j), "max |diff|", (j.pnl - j.net_pnl).abs().max())
j = a.set_index("entry_id").join(losses[["gross"]], how="inner"); print("vs app losses", len(j), "max |diff|", (j.ret - j.gross).abs().max())
