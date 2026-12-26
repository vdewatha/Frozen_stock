"""Shared pieces: production functions under test, synthetic markets, learners, learning policies.

Everything is counted in blocks of five sessions, the app's five-day holding period, so one
block gives one non-overlapping trade result.  A trade's result is its "excess": the return
of the picked stock minus the mean of all stocks over the same five sessions, which is the
measure ``decision_evidence`` uses.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
from scipy.signal import lfilter
from scipy.special import ndtri

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "artifacts/api-server/backend"))
from app.services.decision_evidence import MAX_LAG, MIN_TRADES, dependence_factor, sequential_verdict  # noqa: E402

BLOCK = 5            # sessions per block
PURGE = 7            # sessions between the last training decision and a prediction (5-day label, entry lag, embargo)
START = 252          # block at which forward operation begins: 1,260 sessions of history, about the app's own
FORWARD = 302        # 1,510 sessions, about six years
TOTAL = START + FORWARD
FIRST_FIT = 100
K = 10
RIDGE = 100.0
Z = 1.645
# (window in sessions or None for all history, feature slice, exponential half-life or None)
RECIPES = [
    (None, slice(0, 10), None), (756, slice(0, 10), None), (378, slice(0, 10), None),
    (None, slice(0, 5), None), (None, slice(5, 10), None),
    (756, slice(0, 5), None), (756, slice(5, 10), None), (None, slice(0, 10), 189),
]
EXPANDING, ROLLING, SHORT, ONLINE = 0, 1, 2, 7


# --------------------------------------------------------------- the app's sequential test, all prefixes at once

def sequential_path(values: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(evidence ratio, effective count, mean) after each trade; equals ``sequential_verdict`` on every prefix."""
    v = np.asarray(values, dtype=float)
    n = len(v)
    count = np.arange(1, n + 1, dtype=float)
    s, q = np.cumsum(v), np.cumsum(v * v)
    mean = s / count
    base = np.maximum(q - count * mean ** 2, 0.0)
    lags = np.minimum(np.minimum(MAX_LAG, count - 1), np.floor(1.5 * np.cbrt(count) + 1e-12)).astype(int)
    summed, first = np.ones(n), np.zeros(n)
    with np.errstate(divide="ignore", invalid="ignore"):
        for k in range(1, MAX_LAG + 1):
            if n <= k:
                break
            cross = np.zeros(n)
            cross[k:] = np.cumsum(v[k:] * v[:-k])
            head, tail = np.zeros(n), np.zeros(n)
            head[k:] = s[k:] - s[k - 1]          # sum of v[k..]
            tail[k:] = s[:-k]                    # sum of v[..n-k]
            corr = (cross - mean * (head + tail) + (count - k) * mean ** 2) / base
            corr = np.where(count > k, corr, 0.0)
            if k == 1:
                first = np.clip(corr + (1 + 3 * corr) / count, 0.0, 0.9)
            summed += np.where(k <= lags, 2 * (1 - k / (lags + 1)) * corr, 0.0)
        factor = np.where(count < 3, 1.0, np.maximum(1.0, np.maximum((1 + first) / (1 - first), summed)))
        effective = count / factor
        spread = np.sqrt(base / np.maximum(count - 1, 1))
        score2 = mean ** 2 * effective / spread ** 2
        weight = MIN_TRADES + effective
        ratio = np.sqrt(MIN_TRADES / weight) * np.exp(np.minimum(score2 * effective / (2 * weight), 700.0))
    ratio[~np.isfinite(ratio)] = 0.0
    return ratio, effective, mean


def crossing(values: np.ndarray, alpha: float = 0.05) -> int | None:
    """Index of the first trade at which the app's verdict would read ``adds_value`` at this alpha."""
    if len(values) < MIN_TRADES:
        return None
    ratio, effective, mean = sequential_path(values)
    hit = np.flatnonzero((ratio >= 1 / alpha) & (mean > 0) & (effective >= MIN_TRADES))
    return int(hit[0]) if len(hit) else None


def t_stat(values: np.ndarray) -> float:
    n = len(values)
    sd = values.std(ddof=1) if n > 1 else 0.0
    return float(values.mean() / sd * math.sqrt(n)) if sd > 0 else 0.0


# --------------------------------------------------------------- synthetic markets

SCENARIOS = {
    # edge: what a perfect model would add per five-session trade (four stocks, one pick), in basis points
    "no_edge": dict(edge=0), "no_edge_correlated": dict(edge=0, correlated=True),
    "edge_30": dict(edge=30), "edge_100": dict(edge=100), "edge_100_correlated": dict(edge=100, correlated=True),
    "edge_10": dict(edge=10), "decay_100": dict(edge=100, path="decay"), "regime_100": dict(edge=100, path="regime"),
}


def market(rng: np.random.Generator, symbols: int, *, edge: float, correlated: bool = False, path: str = "constant"):
    """(features, five-day returns, true five-day expected returns); days x symbols (x features)."""
    days = TOTAL * BLOCK + 10
    phi = 0.95
    shock = math.sqrt(0.3) * rng.standard_normal((days, 1, K)) + math.sqrt(0.7) * rng.standard_normal((days, symbols, K))
    shock[1:] *= math.sqrt(1 - phi * phi)
    x = lfilter([1.0], [1.0, -phi], shock, axis=0)

    def direction():
        w = np.zeros(K)
        w[rng.choice(K, 3, replace=False)] = rng.standard_normal(3)
        return w / np.linalg.norm(w)

    weights = np.repeat(direction()[None], days, axis=0)
    start = START * BLOCK
    if path == "decay":                     # the edge halves every 18 months once the app is running
        weights *= 0.5 ** (np.maximum(np.arange(days) - start, 0) / 378)[:, None]
    elif path == "regime":                  # and here it is replaced by an unrelated one at an unknown date
        weights[start + int(rng.integers(150, 1000)):] = direction()
    signal = np.einsum("tnk,tk->tn", x, weights)
    # A perfect model's pick of four beats the mean by 1.03 standard deviations of the cross-section (sqrt .7).
    signal *= edge / 1e4 / (1.03 * math.sqrt(0.7) * BLOCK)

    volatility = np.exp(lfilter([0.07], [1.0, -0.98], rng.standard_normal(days)) - 0.06)    # slow volatility cycles
    noise = rng.standard_t(5, (days, symbols)) / math.sqrt(5 / 3) * 0.013
    if correlated:
        # Three sectors that move together, and slow stock-specific drifts, so results run in streaks.
        sector = rng.integers(0, 3, symbols)
        noise = noise * 0.8 + (0.009 * rng.standard_normal((days, 3)))[:, sector]
        push = rng.standard_normal((days, symbols))
        push[1:] *= math.sqrt(1 - 0.98 ** 2)
        noise = noise + 0.0028 * lfilter([1.0], [1.0, -0.98], push, axis=0)
    common = 0.0003 + 0.010 * rng.standard_normal(days)
    returns = signal + volatility[:, None] * (common[:, None] * (1 + 0.2 * rng.standard_normal(symbols)) + noise)
    kernel = np.ones(BLOCK)
    y = np.full((days, symbols), np.nan)
    truth = np.full((days, symbols), np.nan)
    for i in range(symbols):
        y[:days - BLOCK + 1, i] = np.convolve(returns[:, i], kernel, "valid")
    # Expected five-day signal given today's features (they fade at phi a day).
    truth = signal * (1 - phi ** BLOCK) / (1 - phi)
    return x, y, truth


# --------------------------------------------------------------- learners: every refit date of every recipe

def coefficients(x: np.ndarray, y: np.ndarray, blocks: int = TOTAL) -> np.ndarray:
    """Ridge weights [recipe, refit block, feature], each fitted only on labels finished before its block."""
    days = blocks * BLOCK
    xd = x - x.mean(axis=1, keepdims=True)
    yd = np.nan_to_num(y - y.mean(axis=1, keepdims=True))
    xx = np.einsum("tnk,tnl->tkl", xd, xd)
    xy = np.einsum("tnk,tn->tk", xd, yd)
    cxx, cxy = np.cumsum(xx, axis=0), np.cumsum(xy, axis=0)
    out = np.zeros((len(RECIPES), blocks, K))
    faded = {}
    for r, (window, keep, half) in enumerate(RECIPES):
        if half:
            lam = 0.5 ** (1 / half)
            a, b, store = np.zeros((K, K)), np.zeros(K), []
            for t in range(days):
                a, b = lam * a + xx[t], lam * b + xy[t]
                if (t + PURGE) % BLOCK == 0:
                    store.append((t + PURGE, a, b))
            faded = {t // BLOCK: (a, b) for t, a, b in store}
        refits = np.arange(FIRST_FIT, blocks)
        last = refits * BLOCK - PURGE
        if half:
            a, b = np.stack([faded[j][0] for j in refits]), np.stack([faded[j][1] for j in refits])
        else:
            a, b = cxx[last].copy(), cxy[last].copy()
            if window:
                full = last >= window
                a[full] -= cxx[last[full] - window]
                b[full] -= cxy[last[full] - window]
        a = a[:, keep, keep] + RIDGE * np.eye(keep.stop - keep.start)
        out[r][FIRST_FIT:, keep] = np.linalg.solve(a, b[:, keep, None])[:, :, 0]
    return out


def results(x: np.ndarray, y: np.ndarray, truth: np.ndarray, beta: np.ndarray, basket: int = 1):
    """(realised, true) excess of each model on each block: arrays [recipe, refit block, scored block].

    ``basket`` is how many top-ranked stocks are held in equal parts.
    """
    recipes, blocks, _ = beta.shape
    realised = np.zeros((recipes, blocks, blocks))
    real_truth = np.zeros_like(realised)
    beta = beta.astype(np.float32)
    x = x.astype(np.float32)
    for k in range(FIRST_FIT, blocks):
        day, exists = k * BLOCK, slice(FIRST_FIT, k + 1)       # only models that already exist at block k
        flat = beta[:, exists].reshape(-1, K).T
        xd = x[day] - x[day].mean(axis=0)
        yd, td = y[day] - y[day].mean(), truth[day] - truth[day].mean()
        with np.errstate(all="ignore"):         # Accelerate raises spurious flags on finite input
            scores = xd @ flat
        if basket == 1:
            pick = scores.argmax(axis=0)
            realised[:, exists, k], real_truth[:, exists, k] = yd[pick].reshape(recipes, -1), td[pick].reshape(recipes, -1)
        else:
            ranked = -scores.T
            top = np.argpartition(ranked, basket - 1, axis=1)[:, :basket]
            realised[:, exists, k] = yd[top].mean(axis=1).reshape(recipes, -1)
            real_truth[:, exists, k] = td[top].mean(axis=1).reshape(recipes, -1)
    return realised, real_truth


# --------------------------------------------------------------- policies

class Replicate:
    """One market, with every policy's candidates, decisions and promotions read from the same results."""

    def __init__(self, realised: np.ndarray, truth: np.ndarray, start: int = START, blocks: int = TOTAL):
        self.e, self.m, self.start, self.blocks = realised, truth, start, blocks
        index = np.arange(blocks)
        self.live = realised[:, index, index]          # each recipe, refitted every block, scored before it learns
        self.live_truth = truth[:, index, index]
        self.sums = np.cumsum(self.live[:, FIRST_FIT:], axis=1), np.cumsum(self.live[:, FIRST_FIT:] ** 2, axis=1)

    def best(self, at: int, allowed=range(len(RECIPES))) -> int:
        """The recipe with the best purged walk-forward t on labels finished by block ``at``."""
        n = at - 1 - FIRST_FIT
        total, squares = self.sums[0][:, n - 1], self.sums[1][:, n - 1]
        score = total / np.sqrt(np.maximum(squares - total ** 2 / n, 1e-30))         # t, up to a common factor
        return max(allowed, key=lambda r: score[r])

    def outcome(self, promotions: list[tuple[int, int, int | None]], fits: int, decisions: int) -> dict:
        """promotions: (block, recipe, refit block or None when the recipe keeps refitting)."""
        served = np.zeros(self.blocks - self.start)
        wrong = 0
        for block, recipe, refit in promotions:
            line = self.live_truth[recipe] if refit is None else self.m[recipe, refit]
            ahead = line[block:min(block + 25, self.blocks)]
            wrong += int(len(ahead) > 0 and ahead.mean() <= 1e-9)
            served[max(block - self.start, 0):] = line[max(block, self.start):self.blocks]
        first = promotions[0][0] - self.start if promotions else None
        return {"promotions": len(promotions), "wrong": wrong, "any": int(bool(promotions)), "any_wrong": int(wrong > 0),
                "right": int(len(promotions) > wrong), "first": first, "served_bps": 1e4 * served.mean(),
                "fits": fits, "decisions": decisions}

    # A run's holdout: a fixed number of blocks, or a share of all (or of a rolling window's) history.
    def holdout_runs(self, size):
        """[(training block, decision block)]: each holdout starts where the last one ended."""
        out, last = [], self.start
        for now in range(self.start + 1, self.blocks):
            length = size(now)
            if now - length >= last + 1:          # one block for the label tail, as in ``_reserve_holdout``
                out.append((now - length, now))
                last = now
        return out

    def holdout(self, size, gate: str, allowed=range(len(RECIPES)), budget: str = "each") -> dict:
        promotions, runs = [], self.holdout_runs(size)
        for number, (cut, now) in enumerate(runs, 1):
            recipe = self.best(cut, allowed)
            values = self.e[recipe, cut, cut:now]
            if gate == "point":
                passed = values.mean() > 0
            elif budget == "each":
                passed = t_stat(values) >= Z
            else:                       # one 5% budget for every run, and the app's allowance for streaks
                passed = (t_stat(values) / math.sqrt(dependence_factor(values.tolist())[0])
                          >= ndtri(1 - 0.05 / (number * (number + 1))))
            if passed and now + 1 < self.blocks:      # the last trade finishes just after block ``now`` opens
                promotions.append((now + 1, recipe, cut))
        return self.outcome(promotions, len(runs) * (3 * len(allowed) + 2), len(runs))

    def lanes(self, length: int, firewall: bool) -> dict:
        """Research scores every recipe on its own holdouts; the qualified run then tests the winner.

        Without a firewall the qualified holdout covers dates the research lane had already scored when
        the recipe was chosen; with one, the choice rests only on dates that end before it begins.
        """
        promotions, runs = [], self.holdout_runs(lambda now: length)
        for cut, now in runs:
            seen = (cut, now) if not firewall else (cut - length, cut - 1)
            recipe = max(range(len(RECIPES)), key=lambda r: t_stat(self.e[r, seen[0], seen[0]:seen[1]]))
            if t_stat(self.e[recipe, cut, cut:now]) >= Z and now + 1 < self.blocks:
                promotions.append((now + 1, recipe, cut))
        return self.outcome(promotions, len(runs) * len(RECIPES) * 2, len(runs))

    def cadence(self, recipe: int, every: int) -> float:
        """True edge (basis points a trade) of always serving the newest model, refitted every ``every`` blocks."""
        k = np.arange(self.start, self.blocks)
        return 1e4 * float(self.m[recipe, self.start + (k - self.start) // every * every, k].mean())

    def reused_holdout(self, length: int, every: int) -> dict:
        """Retrain often and score each model on the same trailing holdout (what the rule forbids)."""
        promotions, runs = [], range(self.start, self.blocks, every)
        for now in runs:
            cut = now - length
            recipe = max(range(len(RECIPES)), key=lambda r: t_stat(self.e[r, cut, cut:now - 1]))
            if t_stat(self.e[recipe, cut, cut:now - 1]) >= Z:
                promotions.append((now, recipe, cut))
        return self.outcome(promotions, len(runs) * len(RECIPES), len(runs))

    def walk_forward_only(self, every: int) -> dict:
        """Promote on purged walk-forward results over the shared history; no untouched data at all."""
        promotions, runs = [], range(self.start, self.blocks, every)
        for now in runs:
            recipe = self.best(now)
            if t_stat(self.live[recipe, FIRST_FIT:now - 1]) >= Z:
                promotions.append((now, recipe, now))
        return self.outcome(promotions, len(runs) * len(RECIPES) * 3, len(runs))

    def shadow(self, every: int, length: int, budget: str) -> dict:
        """Freeze a model, then score it only on sessions that had not happened yet."""
        promotions, number, decisions = [], 0, 0
        for born in range(self.start, self.blocks, every):
            number += 1
            recipe = self.best(born)
            if budget == "each":                  # fixed length, 5% per model
                if born + length < self.blocks:
                    decisions += 1
                    if t_stat(self.e[recipe, born, born:born + length]) >= Z:
                        promotions.append((born + length + 1, recipe, born))
            else:                                 # read weekly for ``length`` blocks, one 5% budget for all models
                values = self.e[recipe, born, born:min(born + length, self.blocks)]
                decisions += 1
                hit = crossing(values, 0.05 / (number * (number + 1)))
                if hit is not None:
                    promotions.append((born + hit + 2, recipe, born))
        promotions = sorted(p for p in promotions if p[0] < self.blocks)
        return self.outcome(promotions, number * len(RECIPES) * 3, decisions)

    def prequential(self, recipe: int | None, alpha: float = 0.05) -> dict:
        """One registered recipe, refitted every week; every prediction is logged before its outcome."""
        recipe = self.best(self.start) if recipe is None else recipe
        hit = crossing(self.live[recipe, self.start:self.blocks], alpha)
        promotions = [] if hit is None else [(self.start + hit + 2, recipe, None)]
        return self.outcome([p for p in promotions if p[0] < self.blocks], self.blocks - self.start, 1)

    def challengers(self, every: int, restart: bool, budget: bool = True, slots: int = 4,
                    alpha: float = 0.05) -> dict:
        """Recipe ledgers side by side.  Every ``every`` blocks the best-looking recipe is registered.

        restart=True: a new recipe's evidence starts on the day it is registered (the firewall).
        restart=False: it keeps the scored days that made it look good (what a firewall prevents).
        The first proven recipe serves; a later one must beat it on the same days.
        """
        ledgers, number, promotions, serving, bad_swaps, swaps = [], 0, [], None, 0, 0
        for now in range(self.start, self.blocks):
            if (now - self.start) % every == 0:
                active = {row["recipe"] for row in ledgers if row["open"]}
                free = [r for r in range(len(RECIPES)) if r not in active and r != serving]
                if free and len(active) < slots:
                    number += 1
                    if restart or now == self.start:
                        recipe, begin = self.best(now, free), now
                    else:
                        recipe = max(free, key=lambda r: t_stat(self.live[r, self.start:now - 1]))
                        begin = self.start
                    level = alpha / (number * (number + 1)) if budget else alpha
                    ledgers.append({"recipe": recipe, "begin": begin, "level": level, "open": True, "against": serving,
                                    "born": now})
            for row in ledgers:
                if not row["open"]:
                    continue
                if "cross" not in row or row["against"] != serving:
                    row["against"] = serving
                    # When the serving recipe changes, a paired comparison with it starts from that day.
                    begin = row["begin"] if serving is None else max(row["begin"], promotions[-1][0])
                    values = self.live[row["recipe"], begin:self.blocks]
                    if serving is not None:
                        values = values - self.live[serving, begin:self.blocks]
                    hit = crossing(values, row["level"])
                    row["cross"] = None if hit is None else max(begin + hit + 2, row["born"] + 1)
                if row["cross"] is not None and now >= row["cross"]:
                    row["open"] = False
                    if serving is not None:
                        ahead = slice(now, min(now + 25, self.blocks))
                        gain = self.live_truth[row["recipe"], ahead] - self.live_truth[serving, ahead]
                        swaps, bad_swaps = swaps + 1, bad_swaps + int(gain.mean() <= 1e-9)
                    promotions.append((now, row["recipe"], None))
                    serving = row["recipe"]
        return self.outcome(promotions, (self.blocks - self.start) * slots, number) | {
            "swaps": swaps, "bad_swaps": bad_swaps}


def policies(rep: Replicate) -> dict[str, dict]:
    share = lambda now: math.ceil(0.2 * (now - 10))                    # 20% of usable dates (50 warm-up sessions)
    return {
        "current_point": rep.holdout(share, "point"),
        "current_test": rep.holdout(share, "test"),
        "current_budget": rep.holdout(share, "test", budget="shared"),
        "rolling_point": rep.holdout(lambda now: 30, "point", allowed=(1, 2, 5, 6)),
        "rolling_test": rep.holdout(lambda now: 30, "test", allowed=(1, 2, 5, 6)),
        "rolling_budget": rep.holdout(lambda now: 30, "test", allowed=(1, 2, 5, 6), budget="shared"),
        "fixed126_point": rep.holdout(lambda now: 25, "point"),
        "fixed126_test": rep.holdout(lambda now: 25, "test"),
        "fixed126_budget": rep.holdout(lambda now: 25, "test", budget="shared"),
        "fixed60_point": rep.holdout(lambda now: 12, "point"),
        "fixed60_test": rep.holdout(lambda now: 12, "test"),
        "fixed60_budget": rep.holdout(lambda now: 12, "test", budget="shared"),
        "reused_holdout": rep.reused_holdout(25, 1),
        "walk_forward_only": rep.walk_forward_only(4),
        "shadow_test": rep.shadow(4, 25, "each"),
        "shadow_budget": rep.shadow(12, 100, "shared"),
        "prequential": rep.prequential(None),
        # The app's test looks for gains and losses alike.  Asking only about gains needs half the evidence
        # ratio for the same 5% (a half-normal mixture is at most twice the two-sided ratio).
        "prequential_one_sided": rep.prequential(None, alpha=0.10),
        "online": rep.prequential(ONLINE),
        "challenger": rep.challengers(25, restart=True),
        "challenger_one_sided": rep.challengers(25, restart=True, alpha=0.10),
        "challenger_no_budget": rep.challengers(25, restart=True, budget=False),
        "challenger_no_firewall": rep.challengers(25, restart=False),
        "challenger_neither": rep.challengers(25, restart=False, budget=False),
        "lanes_overlap": rep.lanes(25, firewall=False),
        "lanes_firewall": rep.lanes(25, firewall=True),
    }
