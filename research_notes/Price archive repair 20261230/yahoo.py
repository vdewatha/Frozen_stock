"""Second source: Yahoo daily prices for every kept ticker, into <work>/yahoo/. Resumable; Yahoo answers 429 when asked quickly.

The pickles used on 2026-12-30 were fetched in several batches with the same request arguments as here."""
import sys, time
from pathlib import Path

import pandas as pd
import yfinance as yf

work = Path(sys.argv[1]).expanduser() / "yahoo"
work.mkdir(parents=True, exist_ok=True)
identity = pd.read_csv(Path.home() / ".paper-training/dip-rules-full-market-20261112/identity.csv.gz", dtype=str, keep_default_na=False)
got = {t for p in work.glob("*.pkl") for t in pd.read_pickle(p).yticker.unique()}
todo = [t for t in dict.fromkeys(identity[identity.kept == "True"].ticker.str.replace(".", "-", regex=False)) if t not in got]
print("to fetch", len(todo))
for i in range(0, len(todo), 40):
    data = yf.download(todo[i:i + 40], start="2016-01-01", end="2026-11-12", auto_adjust=False, actions=True,
                       progress=False, threads=2, group_by="ticker")
    parts = [data[t].dropna(subset=["Close"]).assign(yticker=t) for t in data.columns.get_level_values(0).unique()] if len(data) else []
    parts = [p for p in parts if len(p)]
    if parts:
        pd.concat(parts).reset_index().to_pickle(work / f"batch_{int(time.time())}_{i}.pkl")
    else:
        print("nothing returned at", i, "(delisted names, or rate limited); waiting")
        time.sleep(90)
    time.sleep(2)
