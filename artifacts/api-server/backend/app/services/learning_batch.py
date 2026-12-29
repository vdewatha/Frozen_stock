"""Which symbol and strategy scopes one six-hourly research batch runs.

The batch (``strategy_learning_batch_job``) used to take the first 25 active
symbols in alphabetical order, every time, and pair each with every strategy
row.  Symbols past the 25th (SPY and QQQ among them) were never tested;
paused and retired rows were; and a strategy was run on symbols it never
trades (the index-ETF reversion rows on single stocks, the hedge on anything
but SH, where it can only answer HOLD).

``plan_learning_scopes`` fixes the three:

* **Rotation.**  The symbols are taken in alphabetical order starting after
  the last symbol the previous batch planned, wrapping at the end, so every
  active symbol is reached within ``ceil(symbols / limit)`` batches.  The
  cursor is the newest dispatch row; nothing new is stored.
* **Scope.**  A strategy is paired only with symbols inside its
  ``symbol_scope()`` (its class default or the row's ``symbol_scope``).
* **Status.**  A row that is paused, retired or inactive is not tested, and
  neither is one with no proposal that differs from what it runs now
  (``learning.propose_parameter_experiments``): its scope would write nothing.

This only chooses what is tested.  No gate, threshold or promotion rule is
read or changed here.
"""
from __future__ import annotations

import bisect

from sqlalchemy.orm import Session

from app.models import Asset, StockLearningWorkerDispatch, Strategy

# Rows the paper engine does not run; a research result for them changes nothing.
UNTESTED_STATUSES = frozenset({"paused", "retired"})
MAX_BATCH_SYMBOLS = 25
MAX_BATCH_STRATEGIES = 25


def testable_strategies(db: Session) -> list[Strategy]:
    """Strategy rows the batch may test, loss-implicated ones first."""
    from app.services.learning import propose_parameter_experiments
    from app.services.parameter_application import agenda_strategy_order
    from app.services.strategies.registry import is_known_strategy

    # Only indicator strategies can be backtested; target-weight rows
    # (passive_arm, defensive_tsmom_iv) have no class to run.
    rows = [
        row for row in db.query(Strategy).order_by(Strategy.name).all()
        if is_known_strategy(row.strategy_type)
        and row.is_active is not False
        and row.current_status not in UNTESTED_STATUSES
        and propose_parameter_experiments(row.strategy_type, row.parameters or {})
    ]
    by_type = {row.strategy_type: row for row in rows}
    return [by_type[key] for key in agenda_strategy_order(db, [row.strategy_type for row in rows])]


def rotate(symbols: list[str], after: str | None, limit: int) -> list[str]:
    """Up to ``limit`` of the sorted ``symbols``, starting after ``after`` and wrapping at the end."""
    if not symbols:
        return []
    start = bisect.bisect_right(symbols, after) if after else 0
    return [symbols[(start + offset) % len(symbols)] for offset in range(min(limit, len(symbols)))]


def plan_learning_scopes(db: Session, *, limit_symbols: int = MAX_BATCH_SYMBOLS,
                         limit_strategies: int = MAX_BATCH_STRATEGIES) -> dict:
    """The next batch: its symbols in rotation order, its strategies, and the ``(symbol, strategy)`` pairs."""
    from app.services.strategy_execution_policy import symbol_scope_for

    strategies = testable_strategies(db)[: max(1, min(limit_strategies, MAX_BATCH_STRATEGIES))]
    scopes = {row.strategy_type: symbol_scope_for(row) for row in strategies}
    active = sorted(symbol for (symbol,) in db.query(Asset.symbol).filter(Asset.is_active.is_(True)).all())
    # A symbol no strategy trades takes no place in the rotation.
    eligible = [symbol for symbol in active
                if any(scope is None or symbol.upper() in scope for scope in scopes.values())]
    last = db.query(StockLearningWorkerDispatch.symbol).order_by(StockLearningWorkerDispatch.id.desc()).limit(1).scalar()
    symbols = rotate(eligible, last, max(1, min(limit_symbols, MAX_BATCH_SYMBOLS)))
    pairs = [(symbol, row.strategy_type) for symbol in symbols for row in strategies
             if scopes[row.strategy_type] is None or symbol.upper() in scopes[row.strategy_type]]
    return {"symbols": symbols, "strategies": [row.strategy_type for row in strategies], "scopes": pairs,
            "active_symbols": len(active), "eligible_symbols": len(eligible), "rotation_after": last}
