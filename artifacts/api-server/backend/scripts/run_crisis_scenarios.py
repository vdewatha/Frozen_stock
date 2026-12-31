#!/usr/bin/env python3
"""Put the paper bot through crashes, outages and bad data on invented prices.

    cd artifacts/api-server/backend
    PYTHONPATH=. python scripts/run_crisis_scenarios.py run --out /tmp/crisis.json
    PYTHONPATH=. python scripts/run_crisis_scenarios.py run --only crash_10 --seeds 1 --out /tmp/one.json
    PYTHONPATH=. python scripts/run_crisis_scenarios.py breaks --out /tmp/breaks.json

A survival and operations test. It says nothing about profit. No network, no
broker, no application database, no ``.env``. Scenarios and pass marks:
``app/services/market_simulator/crisis_rules.json``. Guide: ``docs/market-simulator.md``.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from app.services.market_simulator import isolation


def _load_app() -> None:
    if "app.core.config" not in sys.modules:
        isolation.import_app_without_dotenv()


def _execute(job: tuple[str, int, str | None]) -> dict:
    _load_app()
    from app.services.market_simulator.crisis import run_scenario

    name, seed, broken = job
    found = None
    if broken:
        from app.services.market_simulator.crisis_breaks import BREAKS

        found = BREAKS[broken]
    started = time.perf_counter()
    try:
        result = run_scenario(name, seed, found)
    except Exception as exc:  # name the run; one broken run must not hide the others
        result = {"scenario": name, "seed": seed, "error": f"{exc.__class__.__name__}: {exc}"[:500]}
    return result | {"break": broken, "seconds": round(time.perf_counter() - started, 1)}


def table(results: list[dict]) -> str:
    groups = defaultdict(list)
    for row in results:
        groups[row["scenario"]].append(row)
    lines = ["| scenario | runs | met trouble | passed every mark | failed marks (runs) |", "|---|---|---|---|---|"]
    for name, rows in groups.items():
        failed = defaultdict(int)
        for row in rows:
            for mark, verdict in (row.get("marks") or {"error": "fail"}).items():
                failed[mark] += verdict == "fail"
        passed = sum(1 for row in rows if row.get("exercised") and "fail" not in row["marks"].values())
        bad = ", ".join(f"{mark} ({count})" for mark, count in failed.items() if count) or "none"
        lines.append(f"| {name} | {len(rows)} | {sum(bool(row.get('exercised')) for row in rows)} | {passed} | {bad} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("run", help="scenarios against their pass marks")
    one.add_argument("--only", nargs="+", help="scenario names")
    one.add_argument("--seeds", nargs="+", type=int)
    commands.add_parser("breaks", help="deliberate breaks, each of which its mark must catch")
    for command in commands.choices.values():
        command.add_argument("--workers", type=int, default=5)
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    _load_app()
    from app.services.market_simulator.crisis import RULES_SHA256, load_rules
    from app.services.market_simulator.record import code_commit

    rules = load_rules()
    if args.command == "run":
        names = args.only or list(rules["scenarios"])
        jobs = [(name, seed, None) for name in names for seed in args.seeds or rules["seeds"]]
    else:
        from app.services.market_simulator.crisis_breaks import BREAKS

        jobs = [(item.scenario, 1, name) for name, item in BREAKS.items()]
    with ProcessPoolExecutor(max_workers=min(args.workers, 5, len(jobs))) as pool:
        results = list(pool.map(_execute, jobs))
    args.out.write_text(json.dumps({"rules_sha256": RULES_SHA256, "code_commit": code_commit(), "results": results},
                                   indent=1, default=str) + "\n")
    if args.command == "run":
        print(table(results))
        return 0
    missed = 0
    for row in results:
        mark = BREAKS[row["break"]].mark
        caught = (row.get("marks") or {}).get(mark) == "fail"
        missed += not caught
        print(f"{'caught' if caught else 'MISSED'}  {row['break']}  by {mark}  {row.get('error', '')}")
    return 1 if missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
