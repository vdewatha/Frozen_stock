"""What a run leaves behind, and what it may not leave behind.

A run is identified by its configuration, seed, branch, dataset id and code
commit; ``output_sha256`` then proves two runs gave the same result.

Protected data. Returns may be computed only for windows that end before the
discovery holdout. Later windows (the holdout, and forward evidence from
2026-11-10 on) can only be replayed with ``decisions_only``: prices, profit,
marks and how a position ended are left out of the output.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import subprocess
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Mapping

from . import EXPLORATORY_LABEL

# The two years before the frozen data end (``strategy_discovery.HOLDOUT_YEARS``)
# are the discovery holdout; the margin covers a position's holding time.
SCORING_ENDS = date(2024, 10, 31)


class ProtectedWindowError(RuntimeError):
    """A run asked for returns inside protected data."""


def assert_window_allowed(config, dataset) -> None:
    if dataset.synthetic or config.decisions_only or config.end <= SCORING_ENDS:
        return
    raise ProtectedWindowError(
        f"{config.end} is after {SCORING_ENDS}, inside the discovery holdout or forward evidence. "
        "Use decisions_only=True: decisions are compared, returns are not computed.")


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))


def output_sha256(result) -> str:
    digest = hashlib.sha256()
    for part in (result.decisions, result.fills, result.orders, result.rejections, result.equity, result.counters):
        digest.update(_canonical(part).encode())
    return digest.hexdigest()


@lru_cache(maxsize=1)
def code_commit() -> str:
    """The commit the code was loaded from. ``engine`` asks before a run, so a later commit cannot be named."""
    folder = Path(__file__).parent
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=folder, capture_output=True, text=True, check=True)
        dirty = subprocess.run(["git", "status", "--porcelain", "--", str(folder.parents[1])], cwd=folder,
                               capture_output=True, text=True, check=True)
        return head.stdout.strip() + ("+uncommitted" if dirty.stdout.strip() else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def round_trips(fills: Iterable[Mapping]) -> list[dict]:
    """First-in-first-out closed trades, net of the booked fees."""
    lots: dict[str, list] = {}
    trades = []
    for row in fills:
        qty, price, fee = Decimal(row["qty"]), Decimal(row["price"]), Decimal(row["commission"])
        if row["side"] == "buy":
            lots.setdefault(row["symbol"], []).append([qty, price, fee / qty, row["transaction_time"]])
            continue
        unit_fee = fee / qty
        while qty > 0:
            lot = lots[row["symbol"]][0]
            part = min(qty, lot[0])
            cost = part * (lot[1] + lot[2])
            trades.append({"symbol": row["symbol"], "opened": lot[3], "closed": row["transaction_time"],
                           "qty": str(part), "net": part * (price - unit_fee) - cost,
                           "net_return": float((price - unit_fee) / (lot[1] + lot[2]) - 1)})
            lot[0] -= part
            qty -= part
            if lot[0] == 0:
                lots[row["symbol"]].pop(0)
    return trades


def summarise(result) -> dict:
    """Counts for every run; money only where the window allows it."""
    reasons: dict[str, int] = {}
    keys = {}
    for row in result.decisions:
        if row.get("signal_action") == "BUY" or row.get("gated_action") == "BUY":
            keys.setdefault((row["session"], row["strategy"], row["symbol"]), []).append(row)
    for rows in keys.values():
        entered = any(row["status"] == "submitted" for row in rows)
        reasons_here = {"entered"} if entered else {row.get("reason_code") or row["status"] for row in rows}
        for reason in reasons_here:
            reasons[reason] = reasons.get(reason, 0) + 1
    entries = [row for row in result.orders if row["side"] == "buy"]
    out = {
        "label": EXPLORATORY_LABEL, "sessions": len({row["session"] for row in result.equity}) or None,
        "buy_signals": len(keys), "buy_signals_by_outcome": dict(sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))),
        "entry_orders": len(entries), "entries_filled": sum(Decimal(row["filled_qty"]) > 0 for row in entries),
        "entries_partly_filled_first": sum(1 for row in entries if sum(
            fill["order_id"] == row["id"] for fill in result.fills) > 1),
        "rejections": len(result.rejections), "cycles": result.counters["cycles"],
        "skipped_cycles": result.counters["skipped_cycles"], "halts": len(result.counters["halts"]), "final": result.final,
    }
    if result.config.decisions_only:
        return out
    trades = round_trips(result.fills)
    curve = [float(row["equity"]) for row in result.equity]
    peak, drawdown = float(result.config.starting_cash), 0.0
    for value in curve:
        peak = max(peak, value)
        drawdown = min(drawdown, value / peak - 1)
    wins = [trade for trade in trades if trade["net"] > 0]
    out["money"] = {
        "net_profit": str(Decimal(result.final["equity"]) - result.config.starting_cash),
        "account_return_pct": round(100 * (curve[-1] / float(result.config.starting_cash) - 1), 3) if curve else 0.0,
        "max_drawdown_pct": round(100 * drawdown, 3), "closed_trades": len(trades),
        "win_rate_pct": round(100 * len(wins) / len(trades), 1) if trades else None,
        "average_trade_pct": round(100 * sum(t["net_return"] for t in trades) / len(trades), 3) if trades else None,
        "fees": str(sum((Decimal(row["commission"]) for row in result.fills), Decimal("0"))),
    }
    return out


def _table(rows: list[dict]) -> str:
    columns: list[str] = []
    for row in rows:
        columns += [key for key in row if key not in columns]
    handle = io.StringIO()
    writer = csv.DictWriter(handle, columns, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return handle.getvalue()


def _public_rows(result) -> dict[str, list[dict]]:
    flat = [{key: value for key, value in row.items() if key != "legs"} for row in result.orders]
    if not result.config.decisions_only:
        return {"decisions": result.decisions, "fills": result.fills, "orders": flat, "equity": result.equity}
    priced = {"reference_price"}
    return {
        "decisions": [{key: value for key, value in row.items() if key not in priced} for row in result.decisions],
        "entries": [{"client_order_id": row["client_order_id"], "symbol": row["symbol"], "qty": row["qty"],
                     "submitted_at": row["submitted_at"], "filled": Decimal(row["filled_qty"]) > 0}
                    for row in flat if row["side"] == "buy"],
    }


def write(result, dataset, folder: Path) -> dict:
    """Write one run to ``folder`` and return its manifest."""
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {
        "label": EXPLORATORY_LABEL, "config": result.config.as_dict(), "branch": {
            "name": result.branch.name, "description": result.branch.description},
        "dataset": dataset.describe(), "code_commit": code_commit(), "output_sha256": output_sha256(result),
        "lineup": result.lineup, "counters": result.counters, "summary": summarise(result),
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str) + "\n")
    for name, rows in _public_rows(result).items():
        with (folder / f"{name}.csv.gz").open("wb") as raw:
            # mtime=0 keeps the compressed bytes identical between runs.
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as handle:
                handle.write(_table(rows).encode())
    return manifest
