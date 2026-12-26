"""The price ticks US equity orders must be on. Pure functions, no broker.

Shared by the paper and the live order path, which otherwise share no code.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR


def price_tick(price: Decimal) -> Decimal:
    # Alpaca accepts at most two decimals at or above $1 and four below.
    return Decimal("0.01") if price >= 1 else Decimal("0.0001")


def broker_limit_price(side: str, price: Decimal) -> Decimal:
    """``price`` on a tick Alpaca accepts, rounded toward the marketable side.

    Alpaca rejects a limit with more than two decimals at or above $1 (four
    below) as HTTP 422, code 42210000. A decision price on a half cent
    (a quote midpoint such as 656.335) used to go out unrounded, so 11 of 200
    orders were rejected (a QQQ protective stop on 2026-11-17 among them).
    A buy rounds up and a sell down, so rounding never makes an order less
    likely to fill; it moves the price by less than one tick.
    """
    return price.quantize(price_tick(price), rounding=ROUND_CEILING if side == "buy" else ROUND_FLOOR)
