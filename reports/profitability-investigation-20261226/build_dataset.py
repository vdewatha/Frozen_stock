"""Raw production JSON (saved from GET endpoints) -> compact CSVs.  No account identifiers are kept.

usage: python3 build_dataset.py RAW_DIR OUT_DIR
RAW_DIR holds: cost.json (/stock-paper/cost-calibration), status.json (/stock-paper/status),
attr.json (/stock/forward-trials/learning/trade-attributions?days=365&limit=500),
scorecard.json (/stock-paper/scorecard?days=120), gate.json (/stock-paper/gate-costs),
book_audit.json (/audit-logs?event_type=target_weight_book)
"""
import json, sys, os
from collections import defaultdict, deque
import pandas as pd
raw, out = sys.argv[1], sys.argv[2]
J = lambda n: json.load(open(os.path.join(raw, n)))
cost, status, attr, card, gate, book = (J(n + ".json") for n in ("cost", "status", "attr", "scorecard", "gate", "book_audit"))

# ---- every fill: calibration rows (first..2026-12-18) + the newest 200 from /status
rows = {}
oid = {o["broker_order_id"]: o for o in status["orders"]}
for f in cost["latest"]["fills"]["rows"]:
    rows[(f["symbol"], f["side"], f["filled_at"][:23], float(f["quantity"]))] = dict(
        order_id=f["order_id"], symbol=f["symbol"], side=f["side"], qty=float(f["quantity"]), price=float(f["fill_price"]),
        at=f["filled_at"], decision_price=f["decision_price"], sip_bps=f["sip_slippage_bps"], kind=f["order_kind"])
n_cal = len(rows)
for f in status["fills"]:
    key = (f["symbol"], f["side"], f["filled_at"][:23], float(f["quantity"]))
    o = oid.get(f["broker_order_id"])
    if key not in rows:
        rows[key] = dict(order_id=o["id"] if o else None, symbol=f["symbol"], side=f["side"], qty=float(f["quantity"]),
                         price=float(f["price"]), at=f["filled_at"], decision_price=None, sip_bps=None, kind=o["order_type"] if o else None)
fills = pd.DataFrame(rows.values()).sort_values("at").reset_index(drop=True)
print("fills: calibration", n_cal, "total", len(fills), fills["at"].min(), fills["at"].max())
meta = {o["id"]: o for o in status["orders"]}
strat = {r["key"]: r["strategy_name"] for r in card["by_strategy"]}
fills["strategy_id"] = [meta.get(i, {}).get("strategy_id") if i == i else None for i in fills["order_id"]]
fills["client"] = [str(meta.get(i, {}).get("client_order_id", ""))[:8] if i == i else "" for i in fills["order_id"]]
fills["parent"] = [meta.get(i, {}).get("parent_order_id") if i == i else None for i in fills["order_id"]]
fills["leg"] = [meta.get(i, {}).get("leg_role") if i == i else None for i in fills["order_id"]]
fills.to_csv(os.path.join(out, "fills.csv"), index=False)

# ---- app's own per-trade rows, for comparison only
losses = {r["source_key"].split(":")[1]: r for r in attr["recent_losses"]}
app = {str(t["entry_order_id"]): t for t in card["trades"]}
pd.DataFrame([dict(key=k, strategy=r["strategy_type"], symbol=r["symbol"], opened=r["opened_at"], closed=r["closed_at"],
                   gross=r["gross_return"], cause=r["exit_cause"], mfe=(r["excursion"] or {}).get("mfe"),
                   mae=(r["excursion"] or {}).get("mae"), diagnosis=(r["diagnosis"] or {}).get("cause"),
                   entry=r["slippage"]["entry_price"], exit=r["slippage"]["exit_price"], decision=r["slippage"]["decision_price"],
                   spy=(r["diagnosis"] or {}).get("benchmark_return"), sector=(r["diagnosis"] or {}).get("sector_return"),
                   vix=(r["diagnosis"] or {}).get("entry_vix")) for k, r in losses.items()]).to_csv(os.path.join(out, "app_losses.csv"), index=False)
pd.DataFrame([{k: v for k, v in t.items() if not isinstance(v, (dict, list))} for t in card["trades"]]).to_csv(os.path.join(out, "app_last50.csv"), index=False)
g = pd.DataFrame([{k: v for k, v in t.items() if k not in ("exit_plan",)} | {f"plan_{k}": v for k, v in (t.get("exit_plan") or {}).items()} for t in gate["latest"]["trades"]])
g.to_csv(os.path.join(out, "withheld.csv.gz"), index=False)
b = []
for x in book:
    if x["action"] == "sleeve_daily_pnl":
        p = x["payload"]
        for s, v in p["symbols"].items():
            b.append(dict(session=p["session"], symbol=s, **{k: float(v[k]) for k in ("close", "previous_close", "shares_previous", "shares", "net_flow", "pnl", "distribution")}))
pd.DataFrame(b).drop_duplicates(["session", "symbol"]).sort_values(["session", "symbol"]).to_csv(os.path.join(out, "book_daily.csv"), index=False)
print("withheld", len(g), "book rows", len(b), "app losses", len(losses), "app trades", len(app))
