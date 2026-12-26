import sys, numpy as np, pandas as pd
D, P = sys.argv[1], sys.argv[2]
RNG = np.random.default_rng(20261226)
daily = pd.read_csv(f"{P}/daily.csv.gz"); daily = daily[daily.date <= "2026-12-24"].dropna(subset=["close"])
CAL = sorted(daily[daily.symbol == "SPY"].date); IX = {d: i for i, d in enumerate(CAL)}
daily = daily[daily.date.isin(IX)]
PX = {f: daily.pivot(index="date", columns="symbol", values=f).reindex(CAL) for f in ("open", "high", "low", "close", "adj")}
A = {s: tuple(PX[f][s].to_numpy(float) for f in ("open", "high", "low", "close")) for s in PX["close"].columns}
SECTOR = {**dict.fromkeys("AAPL MSFT AVGO AMD CRM ADBE NVDA ORCL QCOM INTC CSCO SMH TXN IBM NOW".split(), "XLK"),
          **dict.fromkeys("GOOGL META NFLX DIS CMCSA T VZ TMUS".split(), "XLC"), **dict.fromkeys("AMZN TSLA HD MCD NKE LOW SBUX".split(), "XLY"),
          **dict.fromkeys("JNJ UNH LLY ABBV MRK PFE TMO ABT AMGN".split(), "XLV"), **dict.fromkeys("PG KO PEP COST WMT PM".split(), "XLP"),
          **dict.fromkeys("JPM BAC V MA GS WFC MS C AXP SPGI SF BLK".split(), "XLF"), **dict.fromkeys("XOM CVX COP".split(), "XLE"),
          **dict.fromkeys("CAT BA HON UPS GE RTX DE".split(), "XLI"), **dict.fromkeys("LIN".split(), "XLB")}
sec = lambda s: SECTOR.get(s, s if s.startswith("XL") else ("XLK" if s == "SMH" else "SPY"))

def replay(sym, i, stop, take, hold, entry=None, cost=0.0):
    """Enter at the open of bar i (or at `entry` during bar i); stop before target, gaps fill at the open. -> (ret, exit index, how)"""
    o, h, l, c = A[sym]; e = o[i] if entry is None else entry
    S, T = e * (1 - stop) if stop else -1, e * (1 + take) if take else np.inf
    last = min(i + hold - 1, len(c) - 1)
    for k in range(i, last + 1):
        if k > i or entry is None:
            if k > i and o[k] <= S: return o[k] / e - 1 - cost, k, "stop_gap"
            if k > i and o[k] >= T: return o[k] / e - 1 - cost, k, "take_gap"
        if l[k] <= S: return -stop - cost, k, "stop"
        if h[k] >= T: return take - cost, k, "take"
    return c[last] / e - 1 - cost, last, "time" if last == i + hold - 1 else "open"

def boot(groups, stat=np.mean, n=10000):
    """Cluster bootstrap: resample whole groups.  groups: list of arrays. -> (point, lo, hi)"""
    g = [np.asarray(x, float) for x in groups if len(x)]; s = np.array([x.sum() for x in g]); m = np.array([len(x) for x in g])
    k = RNG.integers(0, len(g), (n, len(g))); b = s[k].sum(1) / m[k].sum(1)
    return s.sum() / m.sum(), *np.percentile(b, [2.5, 97.5])
def cl(df, col, by): return boot([x[col].dropna().to_numpy() for _, x in df.groupby(by)])
def fmt(x, k=100, u="%"): return f"{x[0]*k:+.2f}{u} [{x[1]*k:+.2f}, {x[2]*k:+.2f}]"
def tcrit_ci(v):
    from scipy import stats
    v = np.asarray(v, float); v = v[~np.isnan(v)]; m = v.mean(); se = v.std(ddof=1) / np.sqrt(len(v)); q = stats.t.ppf(.975, len(v) - 1); return m, m - q * se, m + q * se
