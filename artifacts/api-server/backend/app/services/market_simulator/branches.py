"""Named alternatives to the behaviour as it is.

``as_live`` changes nothing. Every other branch states one difference and
applies it as a wrapper for the length of the run; no live file is edited.
Fork a run with ``engine.replay(..., checkpoint_at=...)`` and pass the
checkpoint back with another branch to compare from one decision onward.
"""
from __future__ import annotations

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


def _exits_wait_for_launch_checks(patches, _seed: int) -> None:
    """The behaviour before 26 December 2026 (audit finding 2): a failed launch check refused sells too."""
    from app.services import stock_learning_cycle as cycle
    from app.services import stock_paper_autotrader as trader
    from app.services.stock_paper_ledger import StockPaperError
    from datetime import datetime, timezone  # the simulated clock while a replay runs

    reserve = trader.reserve_stock_paper_order

    def reserve_order(db, **order):
        if order.get("side") == "sell":
            gates = cycle.evaluate_launch_admission_prerequisites(db, now=datetime.now(timezone.utc))
            if not all(gate.get("status") == "pass" for gate in gates.values()):
                _status, reason = cycle.classify_launch_prerequisites(gates)
                raise StockPaperError(f"Scheduled paper execution blocked by launch admission: {reason}")
        return reserve(db, **order)

    patches.set(trader, "reserve_stock_paper_order", reserve_order)


def _ties_by_ticker(patches, _seed: int) -> None:
    """The behaviour before 26 December 2026 (audit finding 6): equal entries went to the first ticker."""
    from app.services import exploration_budget
    from app.services import stock_paper_autotrader as trader

    patches.set(exploration_budget, "tie_break", lambda _session, name: name)
    patches.set(trader, "shuffle_symbols", lambda symbols, _session: list(symbols))


AS_LIVE = Branch("as_live", "The live decision path as it is.")

BRANCHES: dict[str, Branch] = {branch.name: branch for branch in (
    AS_LIVE,
    Branch("exits_wait_for_launch_checks", "A failed launch check refuses sells as well as buys, as before "
           "26 December 2026.", _exits_wait_for_launch_checks),
    Branch("ties_by_ticker", "Ties for the learning budget and the daily limits go to the first ticker in the "
           "alphabet, as before 26 December 2026.", _ties_by_ticker),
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
