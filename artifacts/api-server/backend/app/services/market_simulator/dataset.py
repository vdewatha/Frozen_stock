"""Historical inputs of a replay, and the id that pins them.

Prices are kept in split-adjusted dollars together with a dividend factor, so
the as-of store can rebuild the adjusted history as it stood on any past day.
Loaders read the read-only research caches; nothing is downloaded.
"""
from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Iterable, Mapping

import numpy as np
import pandas as pd

CACHE = Path.home() / ".paper-training"
FULL_MARKET = CACHE / "dip-rules-full-market-20261112"
RECENT_PAPER = CACHE / "profitability-investigation-20261226" / "prices"
# A one-day change of the adjustment factor beyond this is a split, not a dividend.
SPLIT_JUMP = 0.20

COMMON_LIMITS = (
    "Prices are a later extraction. Dividend adjustments are rebuilt as of each day, but splits are applied to the "
    "whole history, so share counts before a split are in later shares.",
    "Vendor corrections made after the day are already in the data and cannot be undone.",
    "No delisting returns: only symbols with a price on the day can be held or sold.",
    "The symbol list is today's list, which is a survivorship choice.",
    "No historical quotes or spreads: bid, ask and slippage are assumptions, not observations.",
    "Dividends are not paid in cash, as on the paper account, so returns are understated by the yield.",
)


@dataclass(frozen=True)
class Dataset:
    """``daily``: symbol -> frame by session date (open high low close volume factor)."""

    name: str
    daily: Mapping[str, pd.DataFrame]
    vix: pd.Series
    # symbol -> frame by bar start in UTC (open high low close volume), five-minute bars.
    intraday: Mapping[str, pd.DataFrame] = field(default_factory=dict)
    source: Mapping[str, object] = field(default_factory=dict)
    limits: tuple[str, ...] = COMMON_LIMITS
    # Made-up prices for tests: no protected window applies.
    synthetic: bool = False

    @property
    def symbols(self) -> list[str]:
        return sorted(self.daily)

    @property
    def dataset_id(self) -> str:
        """SHA-256 of every value, so an edited price is a different dataset."""
        digest = hashlib.sha256()
        for label, frames in (("daily", self.daily), ("intraday", self.intraday), ("vix", {"^VIX": self.vix.to_frame()})):
            for symbol in sorted(frames):
                frame = frames[symbol]
                digest.update(f"{label}:{symbol}:{list(frame.columns)}:{len(frame)}".encode())
                digest.update("|".join(str(value) for value in frame.index).encode())
                digest.update(np.ascontiguousarray(frame.to_numpy(dtype="float64")).tobytes())
        return digest.hexdigest()

    def describe(self) -> dict:
        starts = [frame.index[0] for frame in self.daily.values()]
        ends = [frame.index[-1] for frame in self.daily.values()]
        return {"name": self.name, "dataset_id": self.dataset_id, "symbols": len(self.daily),
                "first_session": min(starts).isoformat(), "last_session": max(ends).isoformat(),
                "five_minute_symbols": len(self.intraday), "source": dict(self.source), "limits": list(self.limits)}


def _frame(rows: pd.DataFrame, adjusted: pd.Series) -> pd.DataFrame:
    out = rows[["open", "high", "low", "close", "volume"]].astype("float64").copy()
    out["factor"] = (adjusted.astype("float64") / out["close"]).to_numpy()
    # Rounded vendor prices can sit a fraction of a cent outside the range.
    out["high"] = out[["open", "high", "low", "close"]].max(axis=1)
    out["low"] = out[["open", "high", "low", "close"]].min(axis=1)
    return out


def split_adjusted(adjusted: pd.DataFrame, raw_close: pd.Series) -> pd.DataFrame:
    """Split-adjusted prices plus a dividend-only factor, from fully adjusted and raw closes."""
    factor = (adjusted["close"] / raw_close).to_numpy(dtype="float64")
    steps = np.ones(len(factor))
    steps[1:] = factor[1:] / factor[:-1]
    is_split = np.abs(np.log(steps)) > np.log(1 + SPLIT_JUMP)
    # Going back in time, undo every split after the row but no dividend.
    later = np.ones(len(factor))
    for index in range(len(factor) - 2, -1, -1):
        later[index] = later[index + 1] / (steps[index + 1] if is_split[index + 1] else 1.0)
    close = raw_close.to_numpy(dtype="float64") * later
    scale = close / adjusted["close"].to_numpy(dtype="float64")
    out = adjusted[["open", "high", "low", "close"]].mul(scale, axis=0)
    out["volume"] = adjusted["volume"].astype("float64")
    out["factor"] = 1.0 / scale
    return out


def _file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def load_recent_paper(symbols: Iterable[str], root: Path = RECENT_PAPER) -> Dataset:
    """2026 daily bars for the paper universe, with five-minute bars from 28 October."""
    wanted = set(symbols)
    daily_rows = pd.read_csv(root / "daily.csv.gz", parse_dates=["date"])
    daily_rows["date"] = daily_rows["date"].dt.date
    vix = daily_rows[daily_rows.symbol == "^VIX"].set_index("date")["close"].astype("float64").sort_index()
    daily = {}
    for symbol, rows in daily_rows[daily_rows.symbol.isin(wanted)].groupby("symbol"):
        rows = rows.dropna(subset=["open", "high", "low", "close", "adj"]).set_index("date").sort_index()
        daily[str(symbol)] = _frame(rows, rows["adj"])
    bars = pd.read_csv(root / "m5.csv.gz", parse_dates=["at"])
    intraday = {}
    for symbol, rows in bars[bars.symbol.isin(wanted)].groupby("symbol"):
        rows = rows.dropna(subset=["open", "high", "low", "close"]).drop_duplicates("at").set_index("at").sort_index()
        intraday[str(symbol)] = rows[["open", "high", "low", "close", "volume"]].astype("float64")
    missing = sorted(wanted - set(intraday))
    limits = COMMON_LIMITS + (
        "Five-minute bars start on 28 October 2026" + (f" and are missing for {', '.join(missing)}." if missing else "."),)
    return Dataset("recent-paper-2026", daily, vix, intraday, limits=limits, source={
        "folder": "~/.paper-training/profitability-investigation-20261226/prices",
        "sha256": {name: _file_sha(root / name) for name in ("daily.csv.gz", "m5.csv.gz")}})


def load_full_market(symbols: Iterable[str], start: date, end: date, root: Path = FULL_MARKET) -> Dataset:
    """Daily bars from 2016 for the core stocks and SPY, from the frozen full-market snapshot."""
    series = pd.read_csv(root / "series.csv", dtype=str)
    manifest = json.loads((root / "SNAPSHOT.json").read_text())
    daily, missing = {}, []
    for symbol in sorted(set(symbols)):
        if symbol == "SPY":
            rows = pd.read_pickle(root / "spy.pkl.gz")
        else:
            match = series[series.ticker == symbol].sort_values("last_filing")
            if match.empty:
                missing.append(symbol)
                continue
            with gzip.open(root / "bars" / f"{match.iloc[-1]['asof']}.pkl.gz") as handle:
                rows = pd.read_pickle(handle)
            rows = rows[rows.ticker == symbol]
        if "date" not in rows.columns:
            rows = rows.reset_index()
        rows = rows.copy()
        rows["date"] = pd.to_datetime(rows["date"]).dt.date
        rows = rows[(rows.date >= start) & (rows.date <= end)].drop_duplicates("date").set_index("date").sort_index()
        if rows.empty:
            missing.append(symbol)
            continue
        raw = rows["raw_close"] if "raw_close" in rows.columns else rows["close"]
        frame = split_adjusted(rows, raw)
        daily[symbol] = _frame(frame, frame["close"] * frame["factor"])
    vix = pd.read_csv(root / "vix.csv", parse_dates=["date"])
    vix = pd.Series(vix["close"].to_numpy(dtype="float64"), index=vix["date"].dt.date).sort_index()
    vix = vix[(vix.index >= start) & (vix.index <= end)]
    limits = COMMON_LIMITS + ("Daily bars only: the price inside a session is held at the open until the close.",)
    if missing:
        limits += (f"No bars for {', '.join(missing)}.",)
    return Dataset("full-market-daily", daily, vix, limits=limits, source={
        "folder": "~/.paper-training/dip-rules-full-market-20261112",
        "snapshot_id": manifest.get("snapshot_id") or manifest.get("id"), "missing": missing})


def load_calendar_events(folder: Path) -> list[dict]:
    """Scheduled Fed, inflation and jobs dates kept in the repository (published well before the day)."""
    times = {"fomc": "14:00", "cpi": "08:30", "jobs": "08:30"}
    events = []
    for kind in ("cpi", "jobs"):
        path = folder / f"{kind}_dates.txt"
        if path.exists():
            events += [{"kind": kind, "date": line.strip()} for line in path.read_text().splitlines() if line.strip()]
    path = folder / "fomc_dates.csv"
    if path.exists():
        rows = pd.read_csv(path, dtype=str)
        events += [{"kind": "fomc", "date": day} for day in rows[rows.kind == "scheduled"]["date"]]
    for event in events:
        event["time_et"] = times[event["kind"]]
    return sorted(events, key=lambda item: (item["date"], item["time_et"], item["kind"]))
