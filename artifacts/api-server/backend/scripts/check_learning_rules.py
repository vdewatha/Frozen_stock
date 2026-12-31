"""How often do two automatic learning rules act on luck?  Real past prices; read only, offline.

* ``filter``: the trade filter starts blocking a strategy's BUYs
  (``meta_label_modes``).  Labels are random, or worth 1% a trade.
* ``pause``: a losing trial strategy is paused (``strategy_edge_decay``), read
  after every close in a 20-session trial.

    PYTHONPATH=. python scripts/check_learning_rules.py PANEL filter|pause 1000

PANEL is described in ``check_restriction_verdicts.py`` (also ``tech_exit``,
the row a trade is sold on).  Results: docs/learning-rule-errors-20261231.md.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

import numpy as np

from app.services import meta_label_modes as modes
from app.services.strategy_edge_decay import assess_edge_decay

STOCKS, FIRST_DAY = 45, 280
START = datetime(2020, 1, 1, 15, tzinfo=timezone.utc)
READINGS = (125, 250, 500, 750)
BAR = {"precision": 0.55, "recall": 0.5, "lift": 0.05}


def trades(rng, panel, average: float, exits: str, days: int, per_day: float) -> list[tuple[int, int, float]]:
    """(day bought, day sold, net return) for one bot; the long-run average of every trade is ``average``."""
    pool = panel["pool"]
    last = np.where(~np.isnan(panel["rawopen"]), np.arange(len(pool))[:, None], -1).max(0)
    start = int(rng.integers(FIRST_DAY, len(pool) - days - 50))
    stocks = rng.choice(np.flatnonzero(pool[start] & (last >= start + 40)), STOCKS, replace=False)
    out = []
    for day in range(days):
        for stock in rng.choice(stocks, min(rng.poisson(per_day), STOCKS), replace=False):
            net, sold = panel[f"{exits}_net"][start + day, stock], int(panel[f"{exits}_exit"][start + day, stock])
            if np.isfinite(net) and sold < 9000:
                out.append((day, sold - start, float(net) - average))
    return out


def clears_the_bar(seen: list[dict]) -> bool:
    found = modes.shadow_metrics(seen)
    return found["samples"] >= 30 and all(found[key] is not None and found[key] >= least for key, least in BAR.items())


def check_filter(rng, panel, bots: int) -> dict:
    out = {}
    for exits in ("tech", "rsi2"):
        for per_day in (2, 5):
            counts = {name: dict.fromkeys(READINGS, 0) for name in (
                f"{rule}, {name}" for rule in ("old", "new") for name in ("no effect", "1% better", "1% worse"))}
            for _ in range(bots):
                rows = trades(rng, panel, 0.0, exits, max(READINGS), per_day)
                label = rng.random(len(rows)) < 0.5
                for effect, name in ((0.0, "no effect"), (0.01, "1% better"), (-0.01, "1% worse")):
                    samples = [{"decision": "take" if take else "skip", "return": net + effect * take, "sold": sold,
                                "win": net + effect * take > 0, "opened_at": START + timedelta(days=day * 7 / 5)}
                               for (day, sold, net), take in zip(rows, label)]
                    old = new = None
                    for reading in range(20, max(READINGS) + 1, 10):
                        seen = [row for row in samples if row["sold"] < reading]
                        if clears_the_bar(seen):
                            old = old or reading
                            now = START + timedelta(days=reading * 7 / 5)
                            if modes.same_day_evidence(seen, now=now)["verdict"] == "adds_value":
                                new = reading
                                break
                    for reading in READINGS:
                        counts[f"old, {name}"][reading] += old is not None and old <= reading
                        counts[f"new, {name}"][reading] += new is not None and new <= reading
            out[f"{exits} exits, {per_day} a day"] = {
                name: {day: round(value / bots, 3) for day, value in row.items()} for name, row in counts.items()}
    return out


def by_day(rows: list[tuple[int, int, float]]) -> list[float]:
    days: dict[int, list[float]] = {}
    for bought, _sold, net in rows:
        days.setdefault(bought, []).append(net)
    return [sum(values) / len(values) for _day, values in sorted(days.items())]


def check_pause(rng, panel, bots: int) -> dict:
    pool = panel["pool"].copy()
    pool[:FIRST_DAY] = False
    average = float(np.nanmean(panel["tech_net"][pool]))
    edges = (-0.02, -0.01, 0.0, 0.005, 0.01)
    out = {}
    for per_day in (1, 3, 6):
        hits = {rule: dict.fromkeys(edges, 0) for rule in ("trades", "days")}
        for _ in range(bots):
            rows = sorted(trades(rng, panel, average, "tech", 20, per_day), key=lambda row: row[1])
            for edge in edges:
                shifted = [(bought, sold, net + edge) for bought, sold, net in rows]
                for rule, read in (("trades", lambda seen: [row[2] for row in seen]), ("days", by_day)):
                    hits[rule][edge] += any(
                        assess_edge_decay(read([row for row in shifted if row[1] <= day]))["status"] == "decayed"
                        for day in sorted({row[1] for row in shifted}))
        out[f"{per_day} a day"] = {rule: {f"{edge:+.1%}": round(value / bots, 3) for edge, value in row.items()}
                                   for rule, row in hits.items()}
    return out


if __name__ == "__main__":
    with np.load(sys.argv[1]) as stored:
        data = {name: stored[name] for name in ("pool", "rawopen", "tech_net", "tech_exit", "rsi2_net", "rsi2_exit")}
    check = {"filter": check_filter, "pause": check_pause}[sys.argv[2]]
    print(json.dumps(check(np.random.default_rng(20261231), data, int(sys.argv[3]) if len(sys.argv) > 3 else 1000), indent=1))
