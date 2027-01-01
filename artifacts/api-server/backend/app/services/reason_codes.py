"""One stable code for why a paper-cycle result did not become an order.

Results carried free text only, and three modules read the wording back to
group it (``gate_cost``, the cycle log, the "why no orders" audit).  Anything
they did not recognise fell into "other": the learning-budget skip, the
exploration-lane limits, the same-day re-entry limit, the whole-share floor
and every ledger refusal.  A reworded message silently moved between groups.

``reason_code`` is the single place wording maps to a code.  The cycle stamps
it on every result and stores it in the BUY-outcome audit rows, so readers
group by the code and never parse text again.  Codes are append-only: rename
the wording freely, never a code.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, MutableMapping, Optional

OTHER = "other"
_ENTRY_PROTECTION = re.compile(r"entry protection ([a-z_]+):")
# (code, test) in priority order; the first match wins.
_RULES: tuple[tuple[str, Any], ...] = (
    ("vix_gate", lambda t, low: t.startswith("VIX gate")),
    ("regime_gate", lambda t, low: t.startswith("Regime gate")),
    ("stale_signal_bar", lambda t, low: t.startswith("BUY withheld:") and "signal bar" in t),
    ("price_check", lambda t, low: t.startswith("BUY withheld: price check failed")),
    ("entry_window", lambda t, low: "daily-bar entry window" in t),
    ("earnings_blackout", lambda t, low: "earnings on" in t and "hold window" in t),
    ("announcement_blackout", lambda t, low: "no new BUYs until" in t or "position would be held through it" in t),
    ("one_position_per_symbol", lambda t, low: t.startswith("one position per symbol")),
    ("sector_cap", lambda t, low: t.startswith("sector group")),
    ("meta_label", lambda t, low: "meta-label" in low or "meta label" in low),
    ("exit_pending", lambda t, low: "no same-cycle re-entry" in t),
    ("no_pyramiding", lambda t, low: "no pyramiding" in t),
    ("exit_legs_live", lambda t, low: "broker-side exit legs" in t),
    ("news_expired", lambda t, low: "news admission expired" in t),
    ("held_outside_symbol_list", lambda t, low: t.startswith("held outside today's symbol list")),
    ("position_limit", lambda t, low: "open-position risk limit" in t),
    ("exploration_budget", lambda t, low: t == "exploration_budget"),
    ("exploration_lane", lambda t, low: low.startswith("exploration-lane")),
    ("exploration_limit", lambda t, low: t.startswith("Exploration")),
    ("reentry_limit", lambda t, low: "already ended this session for this strategy" in t),
    ("reject_retry_wait", lambda t, low: "the broker rejected the last entry" in t),
    ("whole_share", lambda t, low: "below one whole share" in t or "rounded to zero" in t),
    ("shadow", lambda t, low: t.startswith("shadow strategy") or t.startswith("shadow scope")),
    ("research_only", lambda t, low: t.startswith("research-only strategy")),
    ("not_actionable", lambda t, low: t == "signal is not actionable"),
    ("protective_stop_exit", lambda t, low: t == "protective stop is exiting this symbol"),
    ("sell_pending", lambda t, low: t.startswith("sell order is already pending")),
    ("no_position_to_sell", lambda t, low: t.startswith("sell signal")),
    ("no_reference_price", lambda t, low: "no trusted" in t and "price" in t),
    ("account_not_reconciled", lambda t, low: "until reconciled" in low or "is not reconciled" in low),
    ("kill_switch", lambda t, low: "kill switch" in low),
    ("launch_admission", lambda t, low: "launch admission" in low),
    ("idempotency_key", lambda t, low: "idempotency" in low),
)


def reason_code(reason: Any, status: Any = None) -> Optional[str]:
    """The code for a result's reason; ``None`` when it was sent, failed outright or has no reason."""
    text = str(reason or "").strip()
    if status in {"submitted", "failed"} or not text:
        return None
    match = _ENTRY_PROTECTION.match(text)
    if match:
        return match.group(1)
    low = text.lower()
    for code, test in _RULES:
        if test(text, low):
            return code
    return OTHER


def stamp(results: Iterable[MutableMapping]) -> None:
    """Set ``reason_code`` on every result that has a reason and none yet."""
    for item in results:
        if item.get("reason_code") is None:
            code = reason_code(item.get("reason"), item.get("status"))
            if code is not None:
                item["reason_code"] = code
