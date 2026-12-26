"""A fair, repeatable order for signals the strategies rank equally.

Ties used to fall back on the ticker. When a rule gave more signals than its
daily limit allowed, the first names in the alphabet were always bought and the
last ones never, so the learning trades tested a rule on one end of the list
(reports/decision-pipeline-audit-20261226.md, finding 6).

The order is a hash of the session date and the name. It carries no view on
which stock is better, is the same in every cycle, process and restart of a
session, and changes from one session to the next.
"""
from __future__ import annotations

import hashlib
from typing import Iterable


def tie_break(session: str, name: str) -> str:
    """A sort key for ``name`` that is fixed within ``session`` (an ISO date) and unrelated to its spelling."""
    return hashlib.sha256(f"{session}|{name}".encode()).hexdigest()


def shuffle_symbols(symbols: Iterable[str], session: str) -> list[str]:
    return sorted(symbols, key=lambda symbol: (tie_break(session, symbol), symbol))
