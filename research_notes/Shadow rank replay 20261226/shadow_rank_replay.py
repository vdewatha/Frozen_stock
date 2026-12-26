"""Historical replay of the research shadow book's ranking (rank-v1) on the whole-market daily bar cache.

Historical exploration only: this history has been searched many times, so nothing here is forward evidence
and nothing here changes the shadow book, a strategy, a holdout or a model.

Fixed before the run (written before any result was seen):

* Ranking: rank-v1 exactly as the live book computes it: the mean of three percentiles across the session's
  stocks: six-month momentum skipping the last week, minus the one-week return, minus 20-day volatility.
  Top and bottom buckets are the best and worst tenth.
* Eligibility on the day, from that day's data only: a bar that day, at least 250 bars in the last 252
  sessions, unadjusted close of $5 or more, 20-day median dollar volume of $20m or more.
* Entry at the next session's open, exit at the close of the h-th held session, h in 1, 3, 5, 10, 20.
* THE TEST: top tenth minus all eligible, 5 sessions, on sessions 5 apart, in the "liquid 100" universe (the
  100 eligible stocks with the highest dollar volume that day: the point-in-time stand-in for the live
  book's hand-picked 100). Everything else is description: 3 universes x 5 horizons x 3 comparisons.
* A stock with no bar on the exit day (halted or delisted during the hold) leaves at its last close in the
  hold; a stock with no bar on the entry day is not counted.

Usage: python shadow_rank_replay.py <cache dir> <output json>
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HORIZONS = (1, 3, 5, 10, 20)
MIN_PRICE, MIN_DOLLAR_VOLUME, COST = 5.0, 20_000_000, 0.0025
UNIVERSES = {"liquid_100": 100, "liquid_500": 500, "all_eligible": None}
PRIMARY = ("liquid_100", 5, "top_vs_all")


def load(work: Path):
    spy = pd.read_pickle(work / "spy.pkl.gz").sort_values("date")
    calendar = list(spy["date"].astype(str))
    index = {day: i for i, day in enumerate(calendar)}
    identity = pd.read_csv(work / "identity.csv.gz", dtype=str)
    kept = identity[identity["kept"] == "True"]
    series = pd.read_csv(work / "series.csv", dtype=str)
    series = series[series["series"].isin(set(kept["series"]))]
    names = list(series["series"])
    column = {name: i for i, name in enumerate(names)}
    shape = (len(calendar), len(names))
    fields = {f: np.full(shape, np.nan, dtype=np.float32) for f in ("open", "low", "close", "raw_close", "dollar")}
    for asof, rows in series.groupby("asof"):
        path = work / "bars" / f"{asof}.pkl.gz"
        if not path.exists():
            continue
        frame = pd.read_pickle(path)
        parts = {ticker: part for ticker, part in frame.groupby("ticker", sort=False)}
        for row in rows.itertuples(index=False):
            part = parts.get(row.ticker)
            if part is None or not len(part):
                continue
            at = np.array([index.get(str(d), -1) for d in part["date"]])
            ok = at >= 0
            j = column[row.series]
            for f in ("open", "low", "close", "raw_close"):
                fields[f][at[ok], j] = part[f].to_numpy(float)[ok]
            fields["dollar"][at[ok], j] = (part["raw_close"].to_numpy(float) * part["raw_volume"].to_numpy(float))[ok]
    spy_open = spy["open"].to_numpy(float)
    spy_close = spy["close"].to_numpy(float)
    return calendar, names, fields, spy_open, spy_close


def t_stat(values: list[float]):
    if len(values) < 3:
        return None
    a = np.array(values)
    sd = a.std(ddof=1)
    return None if sd == 0 else float(a.mean() / sd * math.sqrt(len(a)))


def main(work: Path, out: Path) -> None:
    calendar, names, f, spy_open, spy_close = load(work)
    days, count = f["close"].shape
    print(f"{days} sessions {calendar[0]} to {calendar[-1]}, {count} series", flush=True)
    close = pd.DataFrame(f["close"])
    have = close.notna()
    bars_252 = have.rolling(252, min_periods=1).sum().to_numpy()
    ret = close.pct_change(fill_method=None)
    vol_20 = (ret.rolling(20, min_periods=18).std() * math.sqrt(252)).to_numpy()
    ret_5 = (close / close.shift(5) - 1).to_numpy()
    momentum = (close.shift(5) / close.shift(131) - 1).to_numpy()
    dollar_20 = pd.DataFrame(f["dollar"]).rolling(20, min_periods=18).median().to_numpy()
    eligible = (have.to_numpy() & (bars_252 >= 250) & (f["raw_close"] >= MIN_PRICE) & (dollar_20 >= MIN_DOLLAR_VOLUME)
                & np.isfinite(momentum) & np.isfinite(ret_5) & np.isfinite(vol_20))
    last_close = close.ffill().to_numpy()
    low = f["low"]
    open_ = f["open"]
    names_arr = np.array(names)

    def pct(values: np.ndarray) -> np.ndarray:
        return pd.Series(values).rank(pct=True).to_numpy()

    records = {u: [] for u in UNIVERSES}
    sizes = {u: [] for u in UNIVERSES}
    carried = {u: 0 for u in UNIVERSES}
    for t in range(252, days - 1):
        base = np.flatnonzero(eligible[t])
        if len(base) < 30:
            continue
        order = base[np.argsort(-dollar_20[t, base], kind="stable")]
        entry = open_[t + 1]
        for u, size in UNIVERSES.items():
            members = order if size is None else order[:size]
            if len(members) < 30:
                continue
            parts = {"momentum": pct(momentum[t, members]), "reversal": pct(-ret_5[t, members]),
                     "calm": pct(-vol_20[t, members])}
            score = np.round((parts["momentum"] + parts["reversal"] + parts["calm"]) / 3, 6)
            tenth = max(1, math.ceil(len(members) / 10))

            def buckets(values):
                ranked = np.lexsort((names_arr[members], -values))
                return members[ranked[:tenth]], members[ranked[-tenth:]]

            top, bottom = buckets(score)
            singles = {name: buckets(np.round(values, 6))[0] for name, values in parts.items()}
            record = {"day": calendar[t], "t": t, "n": int(len(members)), "h": {}}
            sizes[u].append(len(members))
            for h in HORIZONS:
                end = t + h
                if end >= days:
                    continue

                def group(idx):
                    idx = idx[np.isfinite(entry[idx])]
                    if not len(idx):
                        return None, None, 0
                    leave = last_close[end, idx]
                    gone = int(np.sum(~np.isfinite(f["close"][end, idx])))
                    gross = leave / entry[idx] - 1
                    worst = np.nanmin(low[t + 1:end + 1, idx], axis=0) / entry[idx] - 1
                    return float(np.mean(gross)), float(np.nanmean(worst)), gone

                all_, all_worst, gone = group(members)
                top_, top_worst, _ = group(top)
                bottom_, _, _ = group(bottom)
                if h == 5:
                    carried[u] += gone
                record["h"][h] = {"all": all_, "top": top_, "bottom": bottom_, "top_worst": top_worst,
                                  "all_worst": all_worst, "spy": float(spy_close[end] / spy_open[t + 1] - 1),
                                  **{name: group(idx)[0] for name, idx in singles.items()}}
            records[u].append(record)
        if t % 500 == 0:
            print("session", calendar[t], flush=True)

    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "artifacts" / "api-server" / "backend"))
        from app.services.decision_evidence import sequential_verdict
    except Exception as error:  # the plain t-statistic is still reported
        print("sequential test unavailable:", error, flush=True)
        sequential_verdict = None

    result = {"calendar": [calendar[0], calendar[-1]], "series": count, "primary": list(PRIMARY),
              "cost_round_trip": COST, "universes": {}}
    for u, rows in records.items():
        block = {"sessions": len(rows), "first": rows[0]["day"], "last": rows[-1]["day"],
                 "median_stocks": float(np.median(sizes[u])), "exit_at_last_close_5d": carried[u], "horizons": {}}
        for h in HORIZONS:
            have_h = [r for r in rows if h in r["h"] and r["h"][h]["top"] is not None]
            spaced = have_h[::h]
            line = {"sessions": len(have_h), "independent_sessions": len(spaced)}
            for field in ("all", "top", "bottom", "spy", "top_worst", "all_worst", "momentum", "reversal", "calm"):
                line[f"{field}_pct"] = round(100 * float(np.mean([r["h"][h][field] for r in have_h])), 4)
            line["top_net_pct"] = round(line["top_pct"] - 100 * COST, 4)
            line["comparisons"] = {}
            for name, a, b in (("top_vs_all", "top", "all"), ("top_vs_bottom", "top", "bottom"), ("top_vs_spy", "top", "spy"),
                               ("all_vs_spy", "all", "spy"), ("momentum_vs_all", "momentum", "all"),
                               ("reversal_vs_all", "reversal", "all"), ("calm_vs_all", "calm", "all")):
                apart = [r["h"][h][a] - r["h"][h][b] for r in spaced]
                item = {"mean_pct": round(100 * float(np.mean(apart)), 4), "t": t_stat(apart), "sessions": len(apart),
                        "positive_share": round(float(np.mean(np.array(apart) > 0)), 3)}
                if (u, h, name) == PRIMARY:
                    item["role"] = "the test"
                    if sequential_verdict:
                        item["sequential"] = sequential_verdict(apart)
                    half = len(apart) // 2
                    item["first_half"] = {"mean_pct": round(100 * float(np.mean(apart[:half])), 4), "t": t_stat(apart[:half])}
                    item["second_half"] = {"mean_pct": round(100 * float(np.mean(apart[half:])), 4), "t": t_stat(apart[half:])}
                if name == "top_vs_all":
                    years: dict[str, list] = {}
                    for r, value in zip(spaced, apart):
                        years.setdefault(r["day"][:4], []).append(value)
                    item["years"] = {y: round(100 * float(np.mean(v)), 4) for y, v in sorted(years.items())}
                    item["years_positive"] = sum(1 for v in years.values() if np.mean(v) > 0)
                line["comparisons"][name] = item
            block["horizons"][str(h)] = line
        result["universes"][u] = block
    out.write_text(json.dumps(result, indent=1))
    print("written", out, flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).expanduser(), Path(sys.argv[2]))
