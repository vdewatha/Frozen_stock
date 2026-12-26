"""Named alternatives to the behaviour as it is.

``as_live`` changes nothing. Every other branch states one difference and
applies it as a wrapper for the length of the run; no live file is edited.
Fork a run with ``engine.replay(..., checkpoint_at=...)`` and pass the
checkpoint back with another branch to compare from one decision onward.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import date
from typing import Callable

from .broker import ExecutionAssumptions


@dataclass(frozen=True)
class Branch:
    name: str
    description: str
    install: Callable | None = None
    execution: Callable[[ExecutionAssumptions], ExecutionAssumptions] | None = None


def _exits_skip_launch_checks(patches, _seed: int) -> None:
    """Audit finding 2: a reducing sell should not wait for the launch checks."""
    from app.services import stock_learning_cycle as cycle
    from app.services import stock_paper_autotrader as trader
    from app.services import stock_paper_ledger as ledger

    reserve, evaluate = trader.reserve_stock_paper_order, cycle.evaluate_launch_admission_prerequisites
    selling = {"now": False}

    def gates(db, *, now=None):
        return {"reducing_sell": {"status": "pass", "reason": None}} if selling["now"] else evaluate(db, now=now)

    def reserve_order(db, **order):
        if order.get("side") != "sell":
            return reserve(db, **order)
        cached = db.info.pop(ledger.LAUNCH_GATES_CACHE, None)
        selling["now"] = True
        try:
            return reserve(db, **order)
        finally:
            selling["now"] = False
            db.info.pop(ledger.LAUNCH_GATES_CACHE, None)  # a sell's pass must not admit a buy
            if cached is not None:
                db.info[ledger.LAUNCH_GATES_CACHE] = cached

    patches.set(cycle, "evaluate_launch_admission_prerequisites", gates)
    patches.set(trader, "reserve_stock_paper_order", reserve_order)


def _shuffled_ties(patches, seed: int) -> None:
    """Audit finding 6: equal learning entries ranked by a seeded draw, not by ticker."""
    from app.services import exploration_budget
    from app.services import stock_paper_autotrader as trader
    from datetime import datetime  # the simulated clock while a replay runs

    rank, order = exploration_budget.rank_entries, trader.order_symbols

    def draw(symbol: str) -> str:
        day = datetime.now().date().isoformat()
        return hashlib.sha256(f"{seed}|tie|{day}|{symbol}".encode()).hexdigest()

    def rank_entries(entries, items, **options):
        alias = {entry["symbol"]: f"{draw(entry['symbol'])}:{entry['symbol']}" for entry in entries}
        back = {value: key for key, value in alias.items()}
        ranked = rank([{**entry, "symbol": alias[entry["symbol"]]} for entry in entries], items, **options)
        return {(back[symbol], strategy): {**decision, "symbol": back[symbol]}
                for (symbol, strategy), decision in ranked.items()}

    patches.set(exploration_budget, "rank_entries", rank_entries)
    patches.set(trader, "order_symbols", lambda symbols, outcomes: order(sorted(symbols, key=draw), outcomes))


AS_LIVE = Branch("as_live", "The live decision path as it is.")

BRANCHES: dict[str, Branch] = {branch.name: branch for branch in (
    AS_LIVE,
    Branch("exits_skip_launch_checks", "Sells are exempt from the launch checks; buys are not.",
           _exits_skip_launch_checks),
    Branch("shuffled_ties", "Ties for the learning budget and the symbol order use a seeded draw, not the ticker.",
           _shuffled_ties),
    Branch("double_costs", "Spread, slippage and fees are doubled.", execution=lambda base: replace(
        base, half_spread_bps=base.half_spread_bps * 2, slippage_bps=base.slippage_bps * 2, fee_bps=base.fee_bps * 2)),
    Branch("no_friction", "No costs, delays, rejections or partial fills. Not achievable; a ceiling.",
           execution=lambda base: replace(base, half_spread_bps=0, slippage_bps=0, fee_bps=0, delay_probability=0,
                                          reject_probability=0, partial_fill_probability=0,
                                          resting_fill_probability=1)),
)}


def decline_entry(symbol: str, session: date, strategy: str | None = None) -> Branch:
    """The same run without one entry: what did that decision change?"""

    def install(patches, _seed: int) -> None:
        from app.services import stock_paper_autotrader as trader
        from datetime import datetime

        refuse = trader._entry_refusal

        def entry_refusal(gates, name, row, signal, **options):
            if (name == symbol and datetime.now().date() == session
                    and (strategy is None or row.strategy_type == strategy)):
                return {"status": "skipped", "reason": "declined by the simulated branch",
                        "reason_code": "branch_declined"}, {}
            return refuse(gates, name, row, signal, **options)

        patches.set(trader, "_entry_refusal", entry_refusal)

    label = f"decline_{symbol}_{session.isoformat()}" + (f"_{strategy}" if strategy else "")
    return Branch(label, f"The {symbol} entry of {session} is declined.", install)
