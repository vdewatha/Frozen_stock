"""When was each December exit due by the rule's own bars, and when was it sent?

Entry and sale times were read from the deployed app on 2026-12-26 (GET /api/stock-paper/status); bars are free
yfinance daily bars.  Exit rules are the production rows: rule_1cd4 leaves after an up close (ret_1 > 0), rule_7df4
after a close above its 5-day average.  A signal on bar D is due at the open of the next session.
Run from artifacts/api-server/backend: PYTHONPATH=. python3.11 <this file>
"""
import warnings
warnings.filterwarnings("ignore")
import numpy as np
import yfinance as yf
from app.services.strategies.rules import exit_signals

UP, MA = {"f": "ret_1", "op": ">", "v": 0}, {"f": "dist_sma_5", "op": ">", "v": 0}
LOTS = [("MRK", UP, "2026-11-23", "2026-11-24 14:33"), ("NFLX", MA, "2026-11-18", "2026-12-07 19:26"),
        ("MSFT", UP, "2026-12-07", "2026-12-18 14:34"), ("AAPL", MA, "2026-12-07", "2026-12-21 14:33"),
        ("COST", MA, "2026-12-14", "2026-12-21 14:46"), ("GOOGL", MA, "2026-12-14", "2026-12-18 14:46"),
        ("PEP", MA, "2026-12-14", "2026-12-21 14:47"), ("KO", MA, "2026-12-18", "2026-12-21 14:34"),
        ("LLY", MA, "2026-12-18", "2026-12-23 14:33")]
raw = yf.download(sorted({x[0] for x in LOTS}), start="2026-09-01", end="2026-12-25", auto_adjust=True, progress=False,
                  threads=2)
for symbol, rule, bought, sold in LOTS:
    f = raw.xs(symbol, axis=1, level=1).dropna(subset=["Close"]).rename(columns=str.lower).reset_index()
    f["date"] = f["Date"].dt.strftime("%Y-%m-%d")
    on = np.asarray(exit_signals(f, {"entry": [], "exit": [rule]}), dtype=bool)
    days = list(f["date"])
    start = days.index(bought)
    fired = [i for i in range(start, len(days) - 1) if on[i]]
    timed = start + 10
    due = min([fired[0] + 1] if fired else [], default=timed)
    due = min(due, timed) if timed < len(days) else due
    late = days.index(sold[:10]) - due
    print(f"{symbol:6} bought {bought}  exit due {days[due]} ({'rule' if fired and fired[0] + 1 == due else '10 sessions'})"
          f"  sold {sold} UTC  sessions late: {late}  open on due day {f['open'][due]:.2f}")

print("\nWas the exit condition true on the newest completed bar, session by session (what each cycle would ask for)?")
print("Critical alert open: 12-07 19:29 to 12-14 14:33 and 12-14 16:05 to 12-18 14:30 UTC.")
for symbol, rule, bought, sold in LOTS:
    if symbol not in {"MSFT", "AAPL", "PEP", "COST", "GOOGL"}:
        continue
    f = raw.xs(symbol, axis=1, level=1).dropna(subset=["Close"]).rename(columns=str.lower).reset_index()
    f["date"] = f["Date"].dt.strftime("%Y-%m-%d")
    on = np.asarray(exit_signals(f, {"entry": [], "exit": [rule]}), dtype=bool)
    days = list(f["date"])
    a, b = days.index(bought) + 1, days.index(sold[:10])
    print(f"{symbol:6}", " ".join(f"{days[i][5:]}:{'SELL' if on[i - 1] else '-'}" for i in range(a, b + 1)))
