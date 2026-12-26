"""The data audit's bar checks (research_notes/Data forensic audit 20261226) on a cache with planted defects."""
from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

SCRIPT = Path(__file__).resolve().parents[4] / "research_notes" / "Data forensic audit 20261226" / "forensic_audit.py"
DAYS = pd.bdate_range("2017-01-02", periods=330).strftime("%Y-%m-%d").tolist()
BREAK = 300


@pytest.fixture(scope="module")
def audit():
    spec = importlib.util.spec_from_file_location("forensic_audit", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def healthy(ticker: str, seed: int, days=DAYS, level=50.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = level * np.exp(np.cumsum(rng.normal(0, 0.01, len(days))))
    open_ = close * np.exp(rng.normal(0, 0.003, len(days)))
    return pd.DataFrame({"ticker": ticker, "date": days, "open": open_, "high": np.maximum(open_, close) * 1.004,
                         "low": np.minimum(open_, close) * 0.996, "close": close, "volume": 1e6,
                         "raw_close": close, "raw_volume": rng.integers(900_000, 1_100_000, len(days)).astype(float)})


def scale(frame: pd.DataFrame, rows, factor: float, columns=("open", "high", "low", "close")) -> pd.DataFrame:
    frame.loc[rows, list(columns)] *= factor
    return frame


def planted() -> dict[str, pd.DataFrame]:
    after, before = slice(BREAK, None), slice(None, BREAK - 1)
    everything = ("open", "high", "low", "close", "raw_close")
    stocks = {f"OK{i}": healthy(f"OK{i}", i) for i in range(3)}
    stocks["SPLIT"] = scale(healthy("SPLIT", 10), before, 2.0, ("raw_close",))         # 2-for-1, adjusted properly
    stocks["NOADJ"] = scale(healthy("NOADJ", 11), before, 2.0, everything)             # 2-for-1, never adjusted
    stocks["SPIN"] = scale(healthy("SPIN", 12), after, 0.55, everything)               # spin-off left in the price
    stocks["BADADJ"] = scale(healthy("BADADJ", 13), after, 4000.0)                     # the adjustment is the jump
    stocks["REUSE"] = pd.concat([healthy("REUSE", 14, DAYS[:200]), healthy("REUSE", 15, DAYS[260:], 9.0)], ignore_index=True)
    stocks["GONE"] = healthy("GONE", 16, DAYS[:280])
    stale = healthy("STALE", 17)
    stale.loc[100:107, ["raw_close", "raw_volume"]] = stale.loc[100, ["raw_close", "raw_volume"]].to_numpy()
    stocks["STALE"] = stale
    ohlc = healthy("OHLC", 18)
    ohlc.loc[50, "high"] = ohlc.loc[50, "close"] * 0.5
    stocks["OHLC"] = ohlc
    stocks["EARLY"] = healthy("EARLY", 19)
    return stocks


@pytest.fixture(scope="module")
def cache(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("cache")
    (root / "bars").mkdir()
    healthy("SPY", 99).to_pickle(root / "spy.pkl.gz")
    stocks = planted()
    names = [f"{i:010d}:{ticker}" for i, ticker in enumerate(stocks)]
    pd.DataFrame({"series": names, "ticker": list(stocks), "asof": "2017-06-01",
                  "first_filing": ["2025-01-02" if t == "EARLY" else "2016-05-02" for t in stocks]}).to_csv(root / "series.csv", index=False)
    pd.DataFrame({"series": names, "kept": True}).to_csv(root / "identity.csv.gz", index=False)
    pd.concat(stocks.values(), ignore_index=True).to_pickle(root / "bars" / "2017-06-01.pkl.gz")
    return root


def digest(folder: Path) -> dict[str, str]:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_every_planted_defect_is_found_and_the_cache_is_untouched(audit, cache, tmp_path):
    before = digest(cache)
    audit.bars(cache, tmp_path)
    assert digest(cache) == before
    flags = pd.read_csv(tmp_path / "flags.csv")
    found = {(name.split(":")[1], kind) for name, kind in zip(flags["series"], flags["kind"])}
    assert found == {("NOADJ", "unadjusted_split"), ("SPIN", "unexplained_gap"), ("BADADJ", "adjustment_error"),
                     ("REUSE", "interrupted"), ("GONE", "delisted_without_payout"), ("STALE", "stale"),
                     ("OHLC", "bad_ohlc"), ("EARLY", "before_first_filing")}
    dated = flags.set_index("kind")["date"].to_dict()
    assert dated["adjustment_error"] == DAYS[BREAK] and dated["interrupted"] == DAYS[260]


def test_the_trace_names_the_stock_behind_an_impossible_return(audit, cache, tmp_path):
    traced = audit.trace(cache)
    assert set(traced["series"].str.split(":").str[1]) == {"BADADJ"}
    assert traced["gross_return"].min() > 3000
    # Bought at an open before the jump, sold at a close after it: never within one session.
    assert 1 not in set(traced["hold"]) and {3, 5, 10, 20} == set(traced["hold"])
    assert DAYS[BREAK] in traced.iloc[0]["bars"]


def test_a_real_crash_during_the_session_is_not_called_a_data_error(audit):
    crash = scale(healthy("BIO", 20), slice(BREAK + 1, None), 0.2, ("open", "high", "low", "close", "raw_close"))
    crash.loc[BREAK, ["close", "low", "raw_close"]] = [crash.loc[BREAK, "open"] * 0.2, crash.loc[BREAK, "open"] * 0.19,
                                                       crash.loc[BREAK, "open"] * 0.2]
    row = pd.Series({"series": "1:BIO", "first_filing": "2016-05-02"})
    assert audit.series_flags(row, crash, {day: i for i, day in enumerate(DAYS)}) == []


def test_the_saved_studies_reproduce_and_no_verdict_depends_on_a_suspect_trade(audit, tmp_path):
    import json

    audit.saved(tmp_path)
    verdicts = json.loads((tmp_path / "saved.json").read_text())["dip_rules"]["verdicts"]
    assert verdicts["H2:none"]["published"]["net_bps"] == -18.8 and verdicts["H2:none"]["published"]["t"] == -1.88
    assert not any(case["passes"] for variant in verdicts.values() for case in variant.values())
