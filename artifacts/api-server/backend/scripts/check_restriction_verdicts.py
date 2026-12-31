"""How often does the gate-cost verdict call a restriction something it is not?

Simulated bots with 45 stocks each, on real past prices, have trades blocked by
a restriction with no effect (or one worth exactly 1% a trade).  The app's own
``gate_cost.daily_figures`` and ``judge`` read the result every ten sessions for
three years.  Read only: no database, network or order.

    PYTHONPATH=. python scripts/check_restriction_verdicts.py PANEL "similar stocks" 1000

PANEL is an .npz with one row per day and one column per stock: ``pool`` (may be
drawn), ``tech_net`` (net return of a BUY at that day's open under the 3%/6%/20
exits), ``rawopen`` and the traits ``ibs``, ``rsi2``, ``d50``, ``atr``.
Results: reports/restriction-verdicts-20261231.md.
"""
from __future__ import annotations

import json
import sys

import numpy as np

from app.services import gate_cost as gc

STOCKS, DAYS, HOLD, FIRST_DAY = 45, 750, gc.OVERLAP_DAYS, 280
READINGS = (60, 125, 250, 500, 750)
TRAITS = ("ibs", "rsi2", "d50", "atr")
# name: (how it picks, share of days with a block, blocked trades on such a day, a gate of that kind)
CASES = {
    "random, every day": ("random", 0.97, 9, "shadow"),
    "random, half the days": ("random", 0.5, 10, "time_of_day"),
    "random, few a day": ("random", 0.5, 2.5, "sector_gate"),
    "same stocks for weeks": ("same", 0.97, 4, "sector_gate"),
    "one stock for weeks": ("same", 0.97, 1, "earnings_blackout"),
    "similar stocks": ("similar", 0.97, 9, "shadow"),
    "random whole days": ("days", 0.3, 6, "market_gate"),
}


def active_days(rng, kind: str, share: float) -> np.ndarray:
    if kind != "days":
        return rng.random(DAYS) < share
    on, day = np.zeros(DAYS, bool), 0          # shut for spells of about ten days, open for longer ones
    while day < DAYS:
        day += int(rng.exponential(10 * (1 - share) / share)) + 1
        spell = int(rng.exponential(10)) + 1
        on[day:day + spell] = True
        day += spell
    return on


def blocked(rng, panel, kind: str, share: float, per_day: float, start: int, stocks: np.ndarray) -> np.ndarray:
    on = active_days(rng, kind, share)
    before = slice(start - 1, start + DAYS - 1)
    trait = np.nan_to_num(panel[TRAITS[rng.integers(4)]][before][:, stocks].astype(float))
    side = rng.choice([-1, 1], DAYS // 20 + 2)
    out = np.zeros((DAYS, STOCKS), bool)
    for day in np.flatnonzero(on):
        count = min(rng.poisson(per_day - 1) + 1, STOCKS) if per_day > 1 else 1
        if kind == "same":
            pick = np.random.default_rng(start * 1000 + day // 15).choice(STOCKS, int(per_day), replace=False)
        elif kind == "similar":
            pick = np.argsort(trait[day] * side[day // 20] + 1e-9 * rng.random(STOCKS))[:count]
        else:
            pick = rng.choice(STOCKS, count, replace=False)
        out[day, pick] = True
    return out


def first_verdict(days: list, against: str) -> tuple[int, str] | None:
    for reading in range(40, DAYS + 1, 10):
        verdict = gc.judge([row for row in days if int(row[0]) + HOLD < reading], against)["verdict"]
        if verdict != gc.TOO_EARLY:
            return reading, verdict
    return None


def run(panel, case: str, bots: int) -> dict:
    kind, share, per_day, gate = CASES[case]
    against = gc.compared_with(gate)
    rng = np.random.default_rng(20261231 + len(case))
    pool, last = panel["pool"], np.where(~np.isnan(panel["rawopen"]), np.arange(len(panel["pool"]))[:, None], -1).max(0)
    calls = {effect: {reading: [0, 0] for reading in READINGS} for effect in (0.0, -0.01, 0.01)}
    old = {reading: 0 for reading in READINGS}
    for _ in range(bots):
        start = int(rng.integers(FIRST_DAY, len(pool) - DAYS - 50))
        stocks = rng.choice(np.flatnonzero(pool[start] & (last >= start + 40)), STOCKS, replace=False)
        net = panel["tech_net"][start:start + DAYS][:, stocks].astype(float)
        mask = blocked(rng, panel, kind, share, per_day, start, stocks) & np.isfinite(net)
        total, known = np.nansum(net, 1), np.isfinite(net).sum(1)
        trades = [(day, net[day, stock], (total[day] - net[day, stock]) / (known[day] - 1)) for day, stock in zip(*np.nonzero(mask))]
        for effect, counts in calls.items():
            found = first_verdict(gc.daily_figures([
                {"session": f"{day:05d}", "settled_return": own + effect, "same_day_return": peers}
                for day, own, peers in trades], against), against)
            for reading in READINGS:
                if found and found[0] <= reading:
                    counts[reading][found[1] == gc.COSTLY] += 1
        for reading in READINGS:   # the rule before: 30 finished trades of the last 60 sessions, sign of their mean
            old[reading] += sum(reading - 60 <= day < reading - HOLD for day, _own, _peers in trades) >= 30
    rate = lambda values: {reading: round(values[reading] / bots, 3) for reading in READINGS}  # noqa: E731
    return {
        "case": case, "gate": gate, "bots": bots, "old_rule_any_verdict": rate(old),
        "false_verdict": rate({r: sum(calls[0.0][r]) for r in READINGS}),
        "false_costly": rate({r: calls[0.0][r][1] for r in READINGS}),
        "useful_found": rate({r: calls[-0.01][r][0] for r in READINGS}),
        "useful_called_costly": rate({r: calls[-0.01][r][1] for r in READINGS}),
        "harmful_found": rate({r: calls[0.01][r][1] for r in READINGS}),
        "harmful_called_useful": rate({r: calls[0.01][r][0] for r in READINGS}),
    }


if __name__ == "__main__":
    with np.load(sys.argv[1]) as stored:
        data = {name: stored[name] for name in ("pool", "tech_net", "rawopen", *TRAITS)}
    print(json.dumps(run(data, sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 1000), indent=1))
