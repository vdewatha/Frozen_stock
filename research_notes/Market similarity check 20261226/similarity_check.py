"""Run the app's market similarity engine on the local whole-market daily bar cache (SPY plus the app's stocks).

Usage (from artifacts/api-server/backend, with the app's Python environment):
    python "../../../research_notes/Market similarity check 20261226/similarity_check.py" ~/.paper-training/dip-rules-full-market-20261112

The cache holds no sector ETFs, so the two sector numbers are left out by the engine and named as left out.
"""
import glob
import json
import sys
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

sys.path.insert(0, ".")
from app.db.base import Base  # noqa: E402
from app.models import MarketPrice, Strategy, StrategySignal  # noqa: E402
from app.services import market_similarity as sim  # noqa: E402
from app.services.trading_universe import SECTOR_GROUPS  # noqa: E402

work = Path(sys.argv[1]).expanduser()
spy = pd.read_pickle(work / "spy.pkl.gz")
frames = []
for path in glob.glob(str(work / "bars" / "*.pkl.gz")):
    part = pd.read_pickle(path)
    part = part[part.ticker.isin(set(SECTOR_GROUPS))]
    if len(part):
        frames.append(part[["ticker", "date", "close"]])
bars = pd.concat(frames).drop_duplicates(["ticker", "date"])
closes = bars.pivot(index="date", columns="ticker", values="close")
closes["SPY"] = spy.set_index("date")["close"]
closes = closes[closes.SPY.notna()].sort_index()
closes.index = pd.to_datetime(closes.index).date
volume = spy.set_index("date")["volume"].astype(float)
volume.index = pd.to_datetime(volume.index).date
sim._frames = lambda db: (closes, volume)
engine = create_engine("sqlite://")
Base.metadata.create_all(engine, tables=[MarketPrice.__table__, Strategy.__table__, StrategySignal.__table__])
with Session(engine) as db:
    view = sim.build(db)
print(json.dumps({key: view[key] for key in ("status", "history", "numbers_used", "numbers_left_out", "validation")}, indent=1))
