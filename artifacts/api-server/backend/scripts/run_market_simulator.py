#!/usr/bin/env python3
"""Replay historical sessions through the live paper decision path. Exploratory only.

    cd artifacts/api-server/backend
    PYTHONPATH=. python scripts/run_market_simulator.py run --start 2024-07-01 --end 2024-08-30 --out /tmp/sim
    PYTHONPATH=. python scripts/run_market_simulator.py experiment --name paper-comparison --recorded <csv folder> --out /tmp/sim

No network, no broker, no application database, no ``.env``: see
``app/services/market_simulator/isolation.py``. Guide: ``docs/market-simulator.md``.
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from pathlib import Path

from app.services.market_simulator import isolation

CALENDAR = Path(__file__).resolve().parents[4] / "reports" / "local-sweep-20261110"
LONG_RUN_MINUTES = (6, 16, 31, 361)
# The launch checks refused paper orders in these stretches (first and last
# refusal in the recorded decisions; pipeline audit, finding 2).
PAPER_OUTAGES = (("2026-12-07T19:50:00+00:00", "2026-12-07T21:00:00+00:00"),
                 ("2026-12-08T14:30:00+00:00", "2026-12-14T14:30:00+00:00"),
                 ("2026-12-14T21:00:00+00:00", "2026-12-18T14:31:00+00:00"))

# Learning-lot settings as they stood in ``.replit``, from the time each change
# was committed. The first was live within 15 minutes: AAPL was refused for
# lack of budget at 15:04 UTC on 7 December and bought at 19:26.
PAPER_SETTINGS = (
    ("2026-11-11T00:00:00+00:00", {"paper_exploration_risk_fraction": 0.01, "exploration_budget_fraction": 0.01,
                    "exploration_weekly_budget_fraction": 0.0}),
    ("2026-12-07T19:11:50+00:00", {"exploration_budget_fraction": 0.05}),
    ("2026-12-10T18:49:41+00:00", {"paper_exploration_risk_fraction": 0.005, "exploration_budget_fraction": 0.025,
                    "exploration_weekly_budget_fraction": 0.075}),
)


def _load_app() -> None:
    """Import the settings without ``.env``; a no-op in a process that already has them."""
    if "app.core.config" not in sys.modules:
        isolation.import_app_without_dotenv()


def _dataset(kind: str, start: date, end: date):
    from app.core.config import DEFAULT_PAPER_EXECUTION_SYMBOLS as universe
    from app.services.market_simulator import dataset

    if kind == "recent":
        return dataset.load_recent_paper(universe)
    first = date(start.year - 2, start.month, 1)  # two years of history for the indicators
    data = dataset.load_full_market(universe, first, end)
    return data


def _execute(job: dict) -> dict:
    """One replay in its own process: load, run, write."""
    _load_app()
    from app.services.market_simulator import record
    from app.services.market_simulator.branches import BRANCHES
    from app.services.market_simulator.dataset import load_calendar_events
    from app.services.market_simulator.engine import DEFAULT_MINUTES, SimulationConfig, replay
    from app.services.market_simulator.evidence import Outage

    start, end = date.fromisoformat(job["start"]), date.fromisoformat(job["end"])
    data = _dataset(job["dataset"], start, end)
    outages = tuple(Outage(datetime.fromisoformat(a), datetime.fromisoformat(b), "Recorded launch-check outage")
                    for a, b in job.get("outages") or ())
    config = SimulationConfig(name=job["name"], start=start, end=end, symbols=tuple(data.symbols), seed=job["seed"],
                              minutes_after_open=tuple(job.get("minutes") or DEFAULT_MINUTES), outages=outages,
                              dated_settings=tuple((datetime.fromisoformat(since), values)
                                                   for since, values in job.get("dated_settings") or ()),
                              decisions_only=job["decisions_only"])
    result = replay(config, data, branch=BRANCHES[job["branch"]], events=load_calendar_events(CALENDAR))
    manifest = record.write(result, data, Path(job["out"]))
    return {"job": job, "summary": manifest["summary"], "output_sha256": manifest["output_sha256"],
            "decisions": result.decisions if job.get("return_decisions") else None,
            "unfilled": [(row["symbol"], row["submitted_at"]) for row in result.orders
                         if row["side"] == "buy" and not float(row["filled_qty"])],
            "symbols": data.symbols, "strategies": [row["strategy"] for row in result.lineup]}


def _fork(args) -> dict:
    """Run once, saving the state before one decision, then replay from there under another choice."""
    _load_app()
    from app.services.market_simulator import record
    from app.services.market_simulator.branches import BRANCHES, decline_entry
    from app.services.market_simulator.dataset import load_calendar_events
    from app.services.market_simulator.engine import SimulationConfig, replay

    start, end, at = date.fromisoformat(args.start), date.fromisoformat(args.end), datetime.fromisoformat(args.at)
    data, events = _dataset(args.dataset, start, end), load_calendar_events(CALENDAR)
    config = SimulationConfig(name=args.name, start=start, end=end, symbols=tuple(data.symbols), seed=args.seed,
                              minutes_after_open=LONG_RUN_MINUTES, decisions_only=args.decisions_only)
    base = replay(config, data, events=events, checkpoint_at=at)
    if base.checkpoint is None:
        raise SystemExit(f"No decision at or after {args.at} in this window")
    branch = decline_entry(args.decline, at.date()) if args.decline else BRANCHES[args.branch]
    fork = replay(config, data, events=events, resume=base.checkpoint, branch=branch)
    base.checkpoint.close()
    summary = {}
    for label, result in (("base", base), (branch.name, fork)):
        summary[label] = record.write(result, data, args.out / label)["summary"]
    before = [row for row in base.decisions if row["at"] < base.checkpoint.at.isoformat()]
    if fork.decisions[:len(before)] != before:
        raise SystemExit("The fork changed a decision made before it")

    def bought(result):
        return [(row["submitted_at"][:10], row["symbol"], row["qty"]) for row in result.orders if row["side"] == "buy"]

    summary["entries_only_in_base"] = [row for row in bought(base) if row not in bought(fork)]
    summary["entries_only_in_fork"] = [row for row in bought(fork) if row not in bought(base)]
    (args.out / "fork.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def run_jobs(jobs: list[dict], workers: int) -> list[dict]:
    """Independent replays side by side. Each process has its own database and clock."""
    if len(jobs) == 1 or workers <= 1:
        return [_execute(job) for job in jobs]
    with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        return list(pool.map(_execute, jobs))


def _compare(args) -> None:
    from app.services.market_simulator import compare

    start, end = date(2026, 11, 11), date(2026, 12, 24)
    base = {"start": start.isoformat(), "end": end.isoformat(), "dataset": "recent", "seed": args.seed,
            "decisions_only": True, "return_decisions": True}
    then = {"outages": PAPER_OUTAGES, "dated_settings": PAPER_SETTINGS}
    jobs = [{**base, "name": name, "branch": branch, "out": str(args.out / name), **known} for name, branch, known in (
        ("1-current-settings", "as_live", {}),
        ("2-with-recorded-outages", "as_live", {"outages": PAPER_OUTAGES}),
        ("3-outages-and-settings-of-the-day", "as_live", then),
        ("4-as-3-with-exits-waiting", "exits_wait_for_launch_checks", then))]
    recorded = compare.recorded_outcomes(args.recorded, start, end)
    for run in run_jobs(jobs, args.workers):
        out = compare.compare(recorded, compare.simulated_outcomes(run["decisions"], run["unfilled"]), symbols=run["symbols"],
                              strategies=run["strategies"])
        folder = Path(run["job"]["out"])
        (folder / "comparison.json").write_text(json.dumps(
            {key: value for key, value in out.items() if key != "rows"} | {"classes": compare.CLASSES}, indent=2) + "\n")
        (folder / "comparison.csv").write_text(_csv(out["rows"]))
        print(run["job"]["name"], json.dumps({"all": out["all"], "tradable": out["tradable"]}, indent=1))


def _csv(rows: list[dict]) -> str:
    from app.services.market_simulator.record import _table

    return _table(rows)


def _branches(args) -> None:
    jobs = []
    for start, end in (("2021-11-01", "2022-10-31"), ("2022-11-01", "2023-10-31"), ("2023-11-01", "2024-10-31")):
        for branch in args.branches:
            jobs.append({"name": f"branches-{start[:4]}", "start": start, "end": end, "dataset": "long",
                         "seed": args.seed, "decisions_only": False, "branch": branch, "minutes": LONG_RUN_MINUTES,
                         "out": str(args.out / f"{start}_{end}_{branch}")})
    for run in run_jobs(jobs, args.workers):
        print(run["job"]["start"], run["job"]["branch"], run["output_sha256"][:12], json.dumps(run["summary"]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("run", help="one replay")
    one.add_argument("--start", required=True)
    one.add_argument("--end", required=True)
    one.add_argument("--name", default="run")
    one.add_argument("--dataset", choices=("long", "recent"), default="long",
                     help="long: daily bars, 29 stocks and SPY. recent: 2026, 45 symbols, five-minute bars from 28 October")
    one.add_argument("--branch", default="as_live")
    one.add_argument("--decisions-only", action="store_true", help="required for windows in protected data")
    split = commands.add_parser("fork", help="save the state before one decision and replay it differently")
    split.add_argument("--start", required=True)
    split.add_argument("--end", required=True)
    split.add_argument("--at", required=True, help="time with zone, for example 2024-08-02T13:46:00+00:00")
    split.add_argument("--name", default="fork")
    split.add_argument("--dataset", choices=("long", "recent"), default="long")
    choice = split.add_mutually_exclusive_group(required=True)
    choice.add_argument("--decline", metavar="SYMBOL", help="refuse that day's entry in SYMBOL")
    choice.add_argument("--branch", help="a named branch from branches.py")
    split.add_argument("--decisions-only", action="store_true")
    many = commands.add_parser("experiment", help="a prepared example")
    many.add_argument("--name", required=True, choices=("paper-comparison", "branches"))
    many.add_argument("--recorded", type=Path, help="folder with withheld.csv.gz and trades.csv")
    many.add_argument("--branches", nargs="+", default=["as_live", "ties_by_ticker", "double_costs", "no_friction"])
    for command in (one, split, many):
        command.add_argument("--seed", type=int, default=20261226)
        command.add_argument("--workers", type=int, default=3)
        command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        run = run_jobs([{"name": args.name, "start": args.start, "end": args.end, "dataset": args.dataset,
                         "seed": args.seed, "branch": args.branch, "decisions_only": args.decisions_only,
                         "out": str(args.out)}], 1)[0]
        print(json.dumps({"output_sha256": run["output_sha256"], **run["summary"]}, indent=2))
        return 0
    if args.command == "fork":
        print(json.dumps(_fork(args), indent=2))
        return 0
    _load_app()
    if args.name == "paper-comparison":
        if args.recorded is None:
            parser.error("paper-comparison needs --recorded")
        _compare(args)
    else:
        _branches(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
