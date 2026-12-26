"""Forensic audit of the whole-market daily bar cache and of the studies computed on it.  Read-only.

    python forensic_audit.py saved <output folder>
        What the committed trade files prove without the cache: holds that jump between two companies,
        overnight crashes, provider disagreements, and whether any published verdict depends on them.
    python forensic_audit.py bars <cache> <output folder>
        Every series of ~/.paper-training/dip-rules-full-market-20261112: flags.csv, one row per defect, and
        trace.csv, the replay returns above 1,000% with the bars that made them.
    python forensic_audit.py rerun <cache> <output folder>
        The shadow-rank replay again without the series that flags.csv calls broken, beside the published result.

The cache is never written to.  A flag is a reason to look, not a correction: nothing is removed or repaired.
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

NOTES = Path(__file__).resolve().parents[1]
DIP = NOTES / "Dip rules full market 20261112"
INSIDER = NOTES / "Insider cluster buys 20261111"
REPLAY = NOTES / "Shadow rank replay 20261226" / "shadow_rank_replay.py"

GAP_SESSIONS = 20            # missing sessions in a row before a series counts as interrupted
MOVE = math.log(1.6)         # a one-session move worth explaining: +60% or -37.5%
QUIET = math.log(1.25)       # the raw price barely moved
SPLITS = [a / b for a in range(1, 11) for b in range(1, 11) if a != b and min(a, b) <= 3] + [15, 20, 25, 30, 40, 50, 100]
SPLITS = sorted({r for s in SPLITS for r in (s, 1 / s)})
SPLIT_TOLERANCE = 0.03
STALE_SESSIONS = 5
EARLY_DAYS = 730             # bars this long before the issuer's first filing may be another company's
IMPOSSIBLE = 10.0            # +1,000% within a replay hold
CRASH, SPIKE = -0.35, 0.60
# Flags that make a series' returns wrong, as opposed to thin or unusual.
BREAKS = ("adjustment_error", "unadjusted_split", "interrupted", "bad_ohlc", "duplicate_date")


def clustered_t(values, clusters) -> float:
    frame = pd.DataFrame({"v": np.asarray(values, float), "c": np.asarray(clusters)})
    mean, groups = frame["v"].mean(), frame.groupby("c")["v"]
    sums = groups.sum() - mean * groups.size()
    return float(mean / math.sqrt((sums ** 2).sum() * len(sums) / (len(sums) - 1) / len(frame) ** 2))


# --------------------------------------------------------------------- saved trade files

def pass_rule(trades: pd.DataFrame, needed: float) -> dict:
    """The dip-rules study's four frozen criteria (its PREREGISTRATION.md)."""
    month, year = trades["decision_date"].str[:7], trades["decision_date"].str[:4]
    net, excess = trades["net_return"], trades["excess_spy"]
    years = excess.groupby(year).agg(["mean", "size"]).query("size >= 20")
    kept = trades.sort_values("excess_spy").iloc[: len(trades) - math.ceil(0.01 * len(trades))]
    t = clustered_t(net, month)
    checks = [net.mean() > 0 and t >= needed, excess.mean() > 0, (years["mean"] > 0).sum() > len(years) / 2,
              kept["net_return"].mean() > 0 and kept["excess_spy"].mean() > 0]
    return {"trades": len(trades), "net_bps": round(1e4 * net.mean(), 1), "t": round(t, 2),
            "vs_spy_bps": round(1e4 * excess.mean(), 1), "criteria_met": int(sum(map(bool, checks))),
            "passes": bool(all(checks))}


def saved(out: Path) -> None:
    import exchange_calendars

    trades = pd.read_csv(DIP / "trades_25bps.csv.gz", dtype={"cik": str})
    days = exchange_calendars.get_calendar("XNYS", start="2015-12-01", end="2026-12-24").sessions
    at = {day: i for i, day in enumerate(days.strftime("%Y-%m-%d"))}
    skipped = trades["exit_date"].map(at) - trades["entry_date"].map(at) - trades["holding_days"]
    trades["skipped_sessions"] = skipped
    trades["two_companies"] = skipped >= GAP_SESSIONS
    trades["crash"] = (trades["barrier"] == "stop_loss_gap") & (trades["gross_return"] < CRASH) & ~trades["two_companies"]
    trades["spike"] = (trades["holding_days"] <= 2) & (trades["gross_return"] > SPIKE)
    suspects = trades[trades["two_companies"] | trades["crash"] | trades["spike"]].copy()
    suspects["kind"] = np.select([suspects["two_companies"], suspects["crash"]], ["two_companies", "crash"], "spike")
    suspects = suspects.sort_values("holding_days").groupby(["kind", "ticker", "cik", "exit_date"], as_index=False).agg(
        first_entry=("entry_date", "min"), trades=("ticker", "size"), best=("gross_return", "max"),
        worst=("gross_return", "min"), skipped_sessions=("skipped_sessions", "max"), verified=("verified", "first"))
    suspects.to_csv(out / "suspect_trades.csv", index=False)

    result: dict = {"dip_rules": {"two_company_trades": int(trades["two_companies"].sum()), "suspect_events":
                                  suspects["kind"].value_counts().to_dict(), "verdicts": {}}}
    for variant, part in trades.groupby("variant"):
        needed = 2.5 if variant.startswith("HB") else 2.0
        result["dip_rules"]["verdicts"][variant] = {
            "published": pass_rule(part, needed),
            "without_two_company_trades": pass_rule(part[~part["two_companies"]], needed),
            # Leaves out real crashes too, so it flatters the rule: an upper bound.
            "without_any_crash": pass_rule(part[~part["two_companies"] & ~part["crash"]], needed)}

    keys = ["issuer_cik", "ticker", "event_date"]
    alpaca, yahoo = (pd.read_csv(INSIDER / f"{name}_trades.csv.gz", dtype={"issuer_cik": str}) for name in ("alpaca", "yfinance"))
    both = alpaca[alpaca["status"] == "traded"].merge(yahoo[yahoo["status"] == "traded"], on=keys, suffixes=("_alpaca", "_yahoo"))
    price_gap = (both["price_at_event_alpaca"] / both["price_at_event_yahoo"] - 1).abs() >= 0.02
    rows = []
    for field, exit_ in (("return", "exit_date"), ("return_long", "exit_date_long")):
        same = both[(both["entry_date_alpaca"] == both["entry_date_yahoo"]) & (both[f"{exit_}_alpaca"] == both[f"{exit_}_yahoo"])]
        gap = (same[f"{field}_alpaca"] - same[f"{field}_yahoo"]).dropna()
        result.setdefault("providers", {})[field] = {
            "events": len(gap), "median_abs_gap": round(float(gap.abs().median()), 6),
            **{f"gap_over_{int(100 * k)}pct": int((gap.abs() > k).sum()) for k in (0.01, 0.05, 0.20)}}
        worst = same.loc[gap[gap.abs() > 0.05].index]
        rows.append(worst.assign(horizon=field, exit_date=worst[f"{exit_}_alpaca"], alpaca=worst[f"{field}_alpaca"],
                                 yahoo=worst[f"{field}_yahoo"], start_price_differs=price_gap.loc[worst.index])[
            ["ticker", "issuer_cik", "event_date", "exit_date", "horizon", "alpaca", "yahoo", "price_at_event_alpaca",
             "price_at_event_yahoo", "start_price_differs"]])
    pd.concat(rows).to_csv(out / "provider_disagreements.csv", index=False)
    month = both["event_date"].str[:7]
    for field in ("excess_iwm", "excess_spy"):
        agree = (both["exit_date_alpaca"] == both["exit_date_yahoo"]) & ~price_gap & both[[f"{field}_alpaca", f"{field}_yahoo"]].notna().all(axis=1)
        result["providers"][field] = {source: {"mean_pct": round(100 * both.loc[agree, f"{field}_{source}"].mean(), 3),
                                               "t": round(clustered_t(both.loc[agree, f"{field}_{source}"], month[agree]), 2)}
                                      for source in ("alpaca", "yahoo")} | {"events": int(agree.sum())}
    (out / "saved.json").write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))


# --------------------------------------------------------------------- the bar cache

def read_series(cache: Path):
    """(series row, its bars) for every series the studies kept."""
    identity = pd.read_csv(cache / "identity.csv.gz", dtype=str)
    series = pd.read_csv(cache / "series.csv", dtype=str)
    series = series[series["series"].isin(set(identity.loc[identity["kept"] == "True", "series"]))]
    for asof, rows in series.groupby("asof"):
        path = cache / "bars" / f"{asof}.pkl.gz"
        if not path.exists():
            continue
        parts = dict(tuple(pd.read_pickle(path).groupby("ticker", sort=False)))
        for row in rows.itertuples(index=False):
            if row.ticker in parts:
                yield row, parts[row.ticker].sort_values("date", kind="stable").reset_index(drop=True)


def split_ratio(ratio: float) -> float | None:
    near = min(SPLITS, key=lambda s: abs(math.log(ratio / s)))
    return near if abs(ratio / near - 1) <= SPLIT_TOLERANCE else None


def series_flags(row, bars: pd.DataFrame, at: dict[str, int]) -> list[dict]:
    flags: list[dict] = []

    def flag(kind: str, date: str, **evidence) -> None:
        flags.append({"series": row.series, "kind": kind, "date": date,
                      **{k: round(float(v), 6) if isinstance(v, (float, np.floating)) else v for k, v in evidence.items()}})

    dates = bars["date"].astype(str)
    for date in dates[dates.duplicated()]:
        flag("duplicate_date", date)
    unknown = dates[~dates.isin(at)]
    if len(unknown):
        flag("not_a_session", unknown.iloc[0], count=len(unknown))
    bars = bars[dates.isin(at) & ~dates.duplicated()].reset_index(drop=True)
    if len(bars) < 2:
        return flags
    dates = bars["date"].astype(str).to_numpy()
    position = np.array([at[d] for d in dates])
    o, h, low, c, raw, volume = (bars[f].to_numpy(float) for f in ("open", "high", "low", "close", "raw_close", "raw_volume"))
    with np.errstate(all="ignore"):
        slack = 1e-6 * np.abs(h)
        bad = ~((np.minimum(np.minimum(o, c), low) > 0) & (h + slack >= np.maximum(o, c)) & (low - slack <= np.minimum(o, c)))
        for i in np.flatnonzero(bad):
            flag("bad_ohlc", dates[i], open=o[i], high=h[i], low=low[i], close=c[i])
        missing = np.diff(position) - 1
        adjusted, unadjusted = np.log(c[1:] / c[:-1]), np.log(raw[1:] / raw[:-1])
        overnight = np.log(o[1:] / c[:-1])
    for i in np.flatnonzero(missing >= GAP_SESSIONS):
        flag("interrupted", dates[i + 1], last_before=dates[i], missing_sessions=int(missing[i]),
             raw_ratio=raw[i + 1] / raw[i])
    for i in np.flatnonzero((np.maximum(np.abs(adjusted), np.abs(unadjusted)) > MOVE) & (missing < GAP_SESSIONS)):
        evidence = dict(adjusted_ratio=math.exp(adjusted[i]), raw_ratio=math.exp(unadjusted[i]),
                        overnight_ratio=math.exp(overnight[i]), missing_sessions=int(missing[i]))
        factor = adjusted[i] - unadjusted[i]
        if abs(adjusted[i]) <= MOVE:
            continue                                      # a split or payout, and the adjustment absorbed it
        if abs(factor) > QUIET:
            flag("adjustment_error", dates[i + 1], **evidence)  # the adjustment itself made the jump
        elif split_ratio(math.exp(overnight[i])) and abs(adjusted[i] - overnight[i]) < math.log(1.1):
            flag("unadjusted_split", dates[i + 1], split=split_ratio(math.exp(overnight[i])), **evidence)
        elif abs(overnight[i]) > MOVE:
            flag("unexplained_gap", dates[i + 1], **evidence)   # news, or a spin-off: needs a second source
    same = np.r_[False, (raw[1:] == raw[:-1]) & (volume[1:] == volume[:-1])]
    run = 0
    for i, repeated in enumerate(np.r_[same, False]):
        if repeated:
            run += 1
        else:
            if run >= STALE_SESSIONS:
                flag("stale", dates[i - run], sessions=run + 1)
            run = 0
    first = getattr(row, "first_filing", None)
    if isinstance(first, str) and (pd.Timestamp(first) - pd.Timestamp(dates[0])).days > EARLY_DAYS:
        flag("before_first_filing", dates[0], first_filing=first, bars=int((dates < first).sum()))
    if position[-1] < len(at) - 10:
        flag("delisted_without_payout", dates[-1], raw_close=raw[-1])
    return flags


def replay_module():
    spec = importlib.util.spec_from_file_location("shadow_rank_replay", REPLAY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def trace(cache: Path) -> pd.DataFrame:
    """Every hold of the shadow-rank replay above ``IMPOSSIBLE``, found with the replay's own eligibility."""
    replay = replay_module()
    calendar, names, f, _spy_open, _spy_close = replay.load(cache)
    close = pd.DataFrame(f["close"])
    have = close.notna()
    dollar = pd.DataFrame(f["dollar"]).rolling(20, min_periods=18).median().to_numpy()
    volatility = close.pct_change(fill_method=None).rolling(20, min_periods=18).std().to_numpy()
    eligible = (have.to_numpy() & (have.rolling(252, min_periods=1).sum().to_numpy() >= 250)
                & (f["raw_close"] >= replay.MIN_PRICE) & (dollar >= replay.MIN_DOLLAR_VOLUME) & np.isfinite(volatility)
                & np.isfinite((close.shift(5) / close.shift(131)).to_numpy()) & np.isfinite((close / close.shift(5)).to_numpy()))
    last, rows = close.ffill().to_numpy(), []
    for hold in replay.HORIZONS:
        start = np.arange(252, len(calendar) - hold)
        with np.errstate(all="ignore"):
            gross = last[start + hold] / f["open"][start + 1] - 1
        for i, j in np.argwhere((gross > IMPOSSIBLE) & eligible[start]):
            t = start[i]
            jump = t + 1 + int(np.argmax(np.nan_to_num(last[t + 1:t + hold + 1, j] / last[t:t + hold, j])))
            around = range(max(jump - 3, 0), min(jump + 3, len(calendar)))   # the bars either side of the largest jump
            rows.append({"series": names[j], "ranked_on": calendar[t], "hold": hold, "gross_return": float(gross[i, j]),
                         "bars": "; ".join(f"{calendar[k]} open {f['open'][k, j]:g} close {f['close'][k, j]:g} "
                                           f"raw close {f['raw_close'][k, j]:g}" for k in around)})
    return pd.DataFrame(rows, columns=["series", "ranked_on", "hold", "gross_return", "bars"])


def bars(cache: Path, out: Path) -> None:
    calendar = sorted(pd.read_pickle(cache / "spy.pkl.gz")["date"].astype(str))
    at, flags, count = {day: i for i, day in enumerate(calendar)}, [], 0
    for row, frame in read_series(cache):
        flags.extend(series_flags(row, frame, at))
        count += 1
    table = pd.DataFrame(flags, columns=list(dict.fromkeys(["series", "kind", "date", *(k for f in flags for k in f)])))
    table.to_csv(out / "flags.csv", index=False)
    traced = trace(cache)
    traced.to_csv(out / "trace.csv", index=False)
    summary = {"series": count, "flags": table["kind"].value_counts().to_dict(),
               "series_flagged": table.groupby("kind")["series"].nunique().to_dict(), "impossible_holds": len(traced)}
    (out / "bars.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps(summary, indent=1))
    print(traced.to_string())


def rerun(cache: Path, out: Path) -> None:
    table = pd.read_csv(out / "flags.csv")
    broken = set(table.loc[table["kind"].isin(BREAKS), "series"])
    replay = replay_module()
    load = replay.load

    def without_broken(work):
        calendar, names, fields, spy_open, spy_close = load(work)
        keep = np.array([name not in broken for name in names])
        return calendar, [n for n, k in zip(names, keep) if k], {k: v[:, keep] for k, v in fields.items()}, spy_open, spy_close

    replay.load = without_broken
    replay.main(cache, out / "replay_without_broken_series.json")
    before, after = (json.loads(p.read_text())["universes"] for p in (REPLAY.with_name("results.json"),
                                                                      out / "replay_without_broken_series.json"))
    print(f"{len(broken)} series left out")
    for universe in before:
        for hold in before[universe]["horizons"]:
            a, b = (x[universe]["horizons"][hold]["comparisons"]["top_vs_all"] for x in (before, after))
            print(f"{universe} {hold}: published {a['mean_pct']}% (t {a['t']:.2f}), without {b['mean_pct']}% (t {b['t']:.2f})")


if __name__ == "__main__":
    stage, *paths = sys.argv[1:]
    folders = [Path(p).expanduser() for p in paths]
    folders[-1].mkdir(parents=True, exist_ok=True)
    {"saved": saved, "bars": bars, "rerun": rerun}[stage](*folders)
