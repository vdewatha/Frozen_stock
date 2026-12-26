"""Isolated historical replay of the live paper decision path.

The signal cycle, the ledger, reconciliation and every entry gate are the
production functions. Only four edges are replaced: the clock, the data feed,
the broker, and the launch evidence. See ``docs/market-simulator.md``.

Nothing in the application imports this package. Every result it produces is
exploratory: it is never promotion, holdout or forward evidence.
"""

EXPLORATORY_LABEL = "exploratory replay; not holdout, forward or promotion evidence"
