"""Explain cent rounding without treating a matching hypothesis as qualification."""
from decimal import Decimal, ROUND_HALF_EVEN

from app.services.alpaca_activity_v2 import amount, normalize, reconcile_baseline

POLICY = "alpaca-usd-cent-diagnostic-v1"
CENT = Decimal("0.01")
AVERAGE_STEP = Decimal("0.0001")  # A shorter average is read as one whose last zeros were left out.
FINISHED = frozenset({"filled", "canceled", "expired"})
# Still working at the broker, so its cash is not settled to the cent yet.
UNFINISHED = frozenset({"new", "accepted", "pending_new", "partially_filled", "pending_cancel", "pending_replace",
                        "held", "stopped", "suspended", "calculated", "done_for_day"})


def _average_fits(average, quantity, gross):
    """Whether the broker's average price belongs to these fills, as far as its own decimals go.

    The broker rounds the average it reports. Over 193 shares an average with
    four decimals leaves about a cent open, so an exact comparison refused
    honest orders and the account stayed halted. This only says which fills the
    average belongs to: the cash itself still has to match to the cent.
    """
    step = min(Decimal(1).scaleb(average.as_tuple().exponent), AVERAGE_STEP)
    return average > 0 and abs(quantity * average - abs(gross)) <= quantity * step


def _cent(value):
    if abs(value * 100) % 1 == Decimal("0.5"):
        raise ValueError("Half-cent tie needs an evidenced rounding rule")
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def _adjustment(rows, orders, *, allow_unfinished=False):
    groups = {}
    seen = set()
    for raw in rows:
        event = normalize(raw)
        if event["id"] in seen:
            continue  # reconcile_baseline already rejects conflicting duplicates.
        seen.add(event["id"])
        if event["type"] != "FILL":
            continue
        group = groups.setdefault(event["order_id"], [])
        group.append(event)
    adjustment = Decimal(0)
    details = []
    for identifier, events in sorted(groups.items()):
        order = orders.get(identifier)
        unfinished = bool(order) and allow_unfinished and order.get("status") in UNFINISHED
        if not order or not (unfinished or order.get("status") in FINISHED):
            raise ValueError("Every included order needs terminal broker evidence")
        side = order.get("side")
        if side not in {"buy", "sell"}:
            raise ValueError("Invalid order side")
        sign = Decimal(1) if side == "buy" else Decimal(-1)
        if any(e["symbol"] != order.get("symbol") or amount(e["quantity_delta"]) * sign <= 0 for e in events):
            raise ValueError("Fill and order identities differ")
        quantity = sum((amount(e["quantity_delta"]) * sign for e in events), Decimal(0))
        if quantity != amount(order.get("filled_qty")):
            raise ValueError("Baseline or current journal contains an incomplete order")
        gross = sum((amount(e["gross_cash_delta"]) for e in events), Decimal(0))
        if unfinished:
            # What the finished-order rule would give if the order ended now. No tie or average
            # check: ``diagnose`` allows for the broker rounding this one differently until it ends.
            so_far = gross.quantize(CENT, rounding=ROUND_HALF_EVEN)
            adjustment += so_far - gross
            details.append({"order_id": identifier, "fill_count": len(events), "unfinished": True,
                            "unrounded_cash_delta": format(gross, "f"), "rounded_cash_delta": format(so_far, "f"),
                            "rounding_adjustment": format(so_far - gross, "f")})
            continue
        per_order = _cent(gross)
        per_fill = sum((_cent(amount(e["gross_cash_delta"])) for e in events), Decimal(0))
        average = amount(order.get("filled_avg_price"))
        if average <= 0 or not (_average_fits(average, quantity, gross) or _cent(-sign * quantity * average) == per_order):
            raise ValueError("Order average price does not corroborate fill proceeds")
        if per_fill != per_order:
            raise ValueError("Per-fill and per-order rounding disagree")
        adjustment += per_order - gross
        details.append({"order_id": identifier, "fill_count": len(events),
                        "unrounded_cash_delta": format(gross, "f"), "rounded_cash_delta": format(per_order, "f"),
                        "rounding_adjustment": format(per_order - gross, "f")})
    return adjustment, details


def diagnose(baseline, activities, orders, cash, positions, *, currency, broker, allow_unfinished=False):
    """Whether the cash residual is exactly the broker's rounding of each order to the cent.

    ``allow_unfinished`` also accepts orders still working at the broker. Every
    fill they report must be in the journal. How the broker rounds an order
    before it ends is not known, so while one is open a remainder of at most
    half a cent is put down to it (``unfinished_rounding``). A whole cent is not.
    """
    result = {"policy": POLICY, "qualifying": False, "launch_authorized": False,
              "costs_verified": False, "status": "unavailable"}
    try:
        if broker != "alpaca_paper" or currency != "USD":
            raise ValueError("Diagnostic requires Alpaca paper USD evidence")
        replay = reconcile_baseline(baseline, activities, cash, positions,
                                    previously_seen_ids={r["id"] for r in baseline["activities"]})
        index = {}
        for order in orders:
            if not isinstance(order, dict):
                raise ValueError("Invalid broker order evidence")
            identifier = order.get("id")
            if not isinstance(identifier, str) or not identifier or identifier in index:
                raise ValueError("Missing or duplicate broker order ID")
            index[identifier] = order
        represented = {r.get("order_id") for r in activities if r.get("activity_type") == "FILL"}
        if any(amount(order.get("filled_qty")) > 0 and identifier not in represented
               for identifier, order in index.items()):
            raise ValueError("Filled broker order is missing from the activity journal")
        old, _ = _adjustment(baseline["activities"], index, allow_unfinished=allow_unfinished)
        new, details = _adjustment(activities, index, allow_unfinished=allow_unfinished)
        adjustment = new - old
        raw_residual = amount(replay["cash_residual"])
        residual = raw_residual - adjustment
        extra = {}
        unfinished = [row["order_id"] for row in details if row.get("unfinished")]
        if unfinished:
            cents = residual.quantize(CENT, rounding=ROUND_HALF_EVEN)
            extra = {"unfinished_orders": unfinished, "unfinished_rounding": format(residual - cents, "f")}
            adjustment, residual = adjustment + residual - cents, cents
        consistent = residual == 0 and replay["inventory_equation_matches"] is True
        return {**result, "status": "consistent" if consistent else "mismatch",
                "reason": "Rounding hypothesis only; no accounting approval or cost completeness implied",
                "unrounded_cash_residual": format(raw_residual, "f"),
                "rounding_adjustment_since_baseline": format(adjustment, "f"),
                "cash_residual_after_rounding": format(residual, "f"),
                "inventory_matches": replay["inventory_equation_matches"],
                "orders": details, **extra}
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        return {**result, "reason": str(exc) if isinstance(exc, ValueError) else "Invalid numeric or structural evidence"}
