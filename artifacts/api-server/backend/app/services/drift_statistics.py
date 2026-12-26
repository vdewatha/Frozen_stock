"""Small statistics shared by the drift and execution checks (stock_monitoring, stock_accuracy)."""
from __future__ import annotations

from statistics import mean, pstdev
from typing import Sequence

# A baseline whose spread is under this share of its level never varied in any
# useful sense, so its spread is no yardstick for a change.
DEGENERATE_SPREAD = 1e-3


def standardized_mean_shift(baseline: Sequence[float], recent: Sequence[float]) -> float:
    """How far the recent mean moved, in standard deviations of the baseline.

    The baseline's own spread is the yardstick.  Pooling both windows would let
    the shift itself inflate the yardstick and cap the score near 2.

    A constant baseline has no spread, and dividing by almost nothing turns one
    slightly different reading into millions of deviations.  The recent
    window's spread stands in for it, so a stray reading stays small while a
    move of the whole window still scores far above any threshold.
    """
    level = max(abs(mean(baseline)), abs(mean(recent)))
    spread = pstdev(baseline)
    smallest = max(level * DEGENERATE_SPREAD, 1e-9)
    if spread < smallest:
        spread = max(pstdev(recent), smallest)
    return abs(mean(recent) - mean(baseline)) / spread


def nearest_rank_percentile(values: Sequence[float], percent: int) -> float:
    """The smallest value with at least ``percent`` percent of the sample at or below it.

    Under 20 values the 95th percentile is therefore the largest one.
    """
    if not values or not 0 < percent <= 100:
        raise ValueError("A percentile needs values and a percent above 0 and at most 100")
    rank = -(-percent * len(values) // 100)  # integer ceiling: no rounding error at exact ranks
    return sorted(values)[rank - 1]
