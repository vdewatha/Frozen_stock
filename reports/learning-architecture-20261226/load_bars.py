"""Build the historical panel used by run_history.py from the permitted local bars (read-only).

Stops at 2024-09-13, the session before the first reserved holdout begins, and leaves out AAPL, MSFT, QQQ and SPY.
Keeps the 200 most traded stocks with a complete record, so survivorship is present: fine for
comparing evaluation methods, useless as evidence of an edge.   python load_bars.py <cache.npz>
"""
import sys
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import pandas as pd

import core  # noqa: F401
from app.services.feature_pipeline import generate_features
from app.services.stock_training import FEATURES

BARS = Path.home() / ".paper-training/dip-rules-full-market-20261112/bars"
LAST = "2024-09-13"
RESERVED = {"AAPL", "MSFT", "QQQ", "SPY"}


def read(path):
    frame = pd.read_pickle(path)[["ticker", "date", "open", "close", "volume"]]
    frame = frame[(frame.date <= LAST) & ~frame.ticker.isin(RESERVED)]
    size = frame.groupby("ticker").date.transform("size")
    return frame[size >= 2100].assign(source=path.name)


if __name__ == "__main__":
    with Pool(3) as pool:
        parts = [p for p in pool.imap_unordered(read, sorted(BARS.glob("*.pkl.gz")), chunksize=40) if len(p)]
    bars = pd.concat(parts).drop_duplicates(["ticker", "date"])
    calendar = bars.groupby("date").size()
    calendar = sorted(calendar[calendar > 0.5 * calendar.max()].index)
    bars = bars[bars.date.isin(calendar) & (bars.volume > 0) & (bars.open > 0) & (bars.close > 0)]
    full = bars.groupby("ticker").size()
    bars = bars[bars.ticker.isin(full[full == len(calendar)].index)]
    traded = (bars.close * bars.volume).groupby(bars.ticker).median().nlargest(200)
    names, xs, ys = sorted(traded.index), [], []
    for name in names:
        raw = bars[bars.ticker == name].sort_values("date").reset_index(drop=True)
        xs.append(generate_features(raw[["date", "open", "close", "volume"]], version="1")[FEATURES].to_numpy())
        ys.append((raw.open.shift(-6) / raw.open.shift(-1) - 1).to_numpy())        # next open to the open five sessions on
    x, y = np.stack(xs, axis=1)[50:], np.stack(ys, axis=1)[50:]
    # Each day's cross-section is ranked and centred: scale free, and causal.
    rank = np.argsort(np.argsort(np.nan_to_num(x), axis=1, kind="stable"), axis=1)
    np.savez_compressed(sys.argv[1], x=(rank / (len(names) - 1) - 0.5) * np.sqrt(12), y=y, names=names, dates=calendar[50:])
    print(len(names), "stocks", len(calendar) - 50, "sessions", calendar[50], calendar[-1], "largest 5-day move", np.nanmax(np.abs(y)))
