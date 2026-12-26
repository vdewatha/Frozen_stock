"""How often could each live rule buy?  Counts entry signals only; no returns are computed.

Uses the app's own rule evaluator on free yfinance daily bars, 2016-01-01 to 2026-12-24, and removes one
condition at a time.  Rule definitions are the production rows read on 2026-12-26.
Run from artifacts/api-server/backend: PYTHONPATH=. python3.11 <this file>
"""
import warnings
warnings.filterwarnings("ignore")
import numpy as np
import pandas as pd
import yfinance as yf

from app.services.strategies.rules import entry_signals

INDEX = ["SPY", "QQQ", "IWM", "DIA"]
SECTOR = "XLK XLF XLE XLV XLY XLP XLI XLU XLB XLRE XLC SMH".split()
STOCK = ("AAPL MSFT NVDA AMZN GOOGL META TSLA AVGO JPM V MA UNH XOM LLY COST HD PG JNJ ABBV MRK PEP KO BAC WMT "
         "NFLX AMD CRM ORCL ADBE").split()
c = lambda f, op, v: {"f": f, "op": op, "v": v}
UP = c("dist_sma_200", ">", 0)
CALM = c("vol_ratio_20_100", "<", 1.0)
RULES = {
    "rule_131a87e5c1 (id 20)": (INDEX, [UP, CALM, c("rsi_2", "<", 5)], None, None),
    "rule_c8e129d06c (id 15)": (SECTOR, [UP, c("ret_5", "<", -0.05)], None, None),
    "rule_1cd460d679 (id 16)": (STOCK, [UP, c("ret_5", "<", -0.08)], None, None),
    "rule_213239cdf2 (id 17)": (SECTOR, [c("ret_5", "<", -0.05)], None, 50),
    "rule_4ec6c68526 (id 18)": (INDEX, [UP, CALM, c("rsi_2", "<", 10)], 20, None),
    "rule_7df4090f31 (id 19)": (STOCK, [c("down_streak", ">=", 4)], 20, None),
}
raw = yf.download(sorted({*INDEX, *SECTOR, *STOCK, "^VIX"}), start="2014-06-01", end="2026-12-25", auto_adjust=True,
                  progress=False, threads=2)
frames = {}
for s in [*INDEX, *SECTOR, *STOCK]:
    f = raw.xs(s, axis=1, level=1).dropna(subset=["Close"]).rename(columns=str.lower).reset_index()
    f["date"] = f["Date"].dt.strftime("%Y-%m-%d")
    frames[s] = f
vix = raw["Close"]["^VIX"].dropna()
vix.index = vix.index.strftime("%Y-%m-%d")
spy = frames["SPY"].set_index("date")["close"]


def signals(symbols, entry, vix_min, gate, start="2016-01-01"):
    out = []
    for s in symbols:
        f = frames[s]
        on = np.asarray(entry_signals(f, {"entry": entry, "exit": [c("dist_sma_5", ">", 0)]}), dtype=bool)
        d = f["date"][on & (f["date"] >= start)]
        if vix_min is not None:
            d = d[d.map(vix).fillna(0) >= vix_min]
        if gate:
            ok = spy > spy.rolling(gate).mean()
            d = d[d.map(ok).fillna(False).astype(bool)]
        out += [(day, s) for day in d]
    return pd.DataFrame(out, columns=["date", "symbol"])


print("bars to", frames["SPY"]["date"].iloc[-1], "| sessions since 2016:", int((frames["SPY"]["date"] >= "2016-01-01").sum()))
for name, (symbols, entry, vix_min, gate) in RULES.items():
    full = signals(symbols, entry, vix_min, gate)
    recent = full[full["date"] >= "2026-01-01"]
    since = full[full["date"] >= "2026-10-07"]
    print(f"\n{name}: signals/yr {len(full) / 10.98:.1f}, days/yr with one {full['date'].nunique() / 10.98:.1f}, "
          f"2026: {len(recent)}, since 7 Oct 2026: {len(since)}")
    for i, cond in enumerate(entry):
        if len(entry) > 1:
            rest = signals(symbols, entry[:i] + entry[i + 1:], vix_min, gate)
            print(f"   without {cond['f']} {cond['op']} {cond['v']}: {len(rest) / 10.98:.1f}/yr")
    if vix_min is not None:
        print(f"   without VIX >= {vix_min}: {len(signals(symbols, entry, None, gate)) / 10.98:.1f}/yr")
    if gate:
        print(f"   without SPY > {gate}-day average: {len(signals(symbols, entry, vix_min, None)) / 10.98:.1f}/yr")

full = signals(STOCK, RULES["rule_7df4090f31 (id 19)"][1], 20, None)
per = full.groupby("date").size()
print("\nrule_7df4: days with more than 3 signals (cap 3 per strategy per day):", int((per > 3).sum()), "of", len(per),
      f"| share of its signals on those days {per[per > 3].sum() / per.sum():.0%}, median that day {per[per > 3].median():.0f}")
crowded = full[full["date"].isin(per[per > 3].index)].sort_values(["date", "symbol"])
first = crowded.groupby("date").head(3)["symbol"].value_counts()
rate = (first / crowded["symbol"].value_counts()).fillna(0).sort_index()
print("chance of being one of the first three alphabetically on a crowded day:")
print("  " + ", ".join(f"{s} {v:.0%}" for s, v in rate.items()))
a = set(map(tuple, signals(SECTOR, RULES["rule_c8e129d06c (id 15)"][1], None, None).values))
b = set(map(tuple, signals(SECTOR, RULES["rule_213239cdf2 (id 17)"][1], None, 50).values))
print(f"\nrule_c8e1 {len(a)} and rule_2132 {len(b)} signals; shared {len(a & b)} "
      f"({len(a & b) / len(b):.0%} of rule_2132's are also rule_c8e1's)")

print("\nsignals since 7 Oct 2026, by the day the bar closed (the app can buy on the next session):")
for name, (symbols, entry, vix_min, gate) in RULES.items():
    since = signals(symbols, entry, vix_min, gate, start="2026-10-07")
    print(name)
    for day, group in since.groupby("date"):
        print(f"   {day} VIX {vix.get(day, float('nan')):.1f}: {' '.join(sorted(group['symbol']))}")
