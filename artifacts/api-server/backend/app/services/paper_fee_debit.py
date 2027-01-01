"""Hold, instead of halting, while the broker has listed a fee it has not yet charged.

The morning after a sale Alpaca posts the regulatory fees (a cent or two each)
to the activity feed around 03:00 New York time and takes them out of cash some
minutes later.  In between, the activity replay is lower than broker cash by
exactly those fees.  From 2026-11-14 on that halted the paper account on almost
every night after a sale, and each halt ended by itself once the fee was charged.
Watched on 2026-12-30: the fee records were in the journal from 02:55 ET, cash
fell by exactly their $0.02 at 03:14 ET, and the journal did not change between.

The gap is explained only when all of this holds:

* inventory matches, and what is left after the broker's per-order cent rounding
  is exactly the sum of fee records first seen while no residual was open;
* those fees total at most ``MAX_TOTAL`` and were first seen at most
  ``MAX_WAIT`` ago.

Anything else halts as before.  A hold never clears a halt that already exists:
only a replay with nothing pending does that.  It is not a cost approval either:
``all_in_costs`` stays unknown and ``launch_authorized`` stays False.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import combinations
from typing import Any

from sqlalchemy.orm import Session

from app.models import StockPaperAccount, StockPaperLedgerEvent
from app.services.alpaca_activity_v2 import amount

FEE_TYPES = frozenset({"FEE", "CFEE"})
EVENT = "fee_debit"
PENDING, SETTLED = "pending", "settled"
MAX_WAIT = timedelta(hours=24)
MAX_TOTAL = Decimal("1.00")
MAX_FEES = 10
REPORT_KEY = "fees_awaiting_debit"
# The longest wait seen between the listing and the charge was 90 minutes.
USUALLY_CHARGED_WITHIN = timedelta(hours=3)
LISTED_KEY = "fees_listed_lately"


def _open_fees(db: Session, account: StockPaperAccount) -> list[dict]:
    """The fees the latest hold is still waiting for."""
    row = (db.query(StockPaperLedgerEvent).filter_by(account_id=account.id, event_type=EVENT)
           .order_by(StockPaperLedgerEvent.id.desc()).first())
    return list((row.payload or {}).get("fees") or []) if row is not None and row.status == PENDING else []


def _within_wait(fees: list[dict], observed: datetime) -> list[dict]:
    return [fee for fee in fees
            if observed - datetime.fromisoformat(fee["first_seen_at"]).astimezone(timezone.utc) <= MAX_WAIT]


def waits_for_fee_debit(db: Session, account: StockPaperAccount, observed: datetime) -> bool:
    """A hold is open, for as long as one may last: cash can still be those cents too high."""
    return bool(_within_wait(_open_fees(db, account), observed))


def _new_fees(raw_activities: list[dict], known_ids: set[str], observed: datetime) -> list[dict]:
    fees: dict[str, dict] = {}
    for row in raw_activities:
        identifier = str(row.get("id") or "")
        if str(row.get("activity_type") or "").upper() not in FEE_TYPES or not identifier or identifier in known_ids:
            continue
        value = amount(row.get("net_amount"))
        if value < 0:
            fees[identifier] = {"activity_id": identifier, "date": row.get("date"), "amount": format(-value, "f"),
                                "description": row.get("description"), "first_seen_at": observed.isoformat()}
    return list(fees.values())


def listed_lately(previous: dict, raw_activities: list[dict], known_ids: set[str], observed: datetime) -> dict[str, str]:
    """``{fee id: first seen}`` of the fees that may still be uncharged, carried from one check's report to the next.

    Until they are charged, cash is a cent or two too high. An order that can be
    rounded two ways can explain that cent as well, which must not be recorded.
    """
    seen = dict(previous.get(LISTED_KEY) or {})
    seen |= {fee["activity_id"]: fee["first_seen_at"] for fee in _new_fees(raw_activities, known_ids, observed)}
    return {identifier: first for identifier, first in seen.items()
            if observed - datetime.fromisoformat(first).astimezone(timezone.utc) <= USUALLY_CHARGED_WITHIN}


def _gap(report: dict, *, rounding: bool) -> Decimal:
    """Broker cash less replayed cash, after the per-order cent rounding when that could be worked out."""
    raw = amount(report["cash_residual"])
    diagnostic = report.get("cash_precision_diagnostic") or {}
    if rounding and diagnostic.get("cash_residual_after_rounding") is not None:
        return amount(diagnostic["cash_residual_after_rounding"])
    return raw


def _explaining(gap: Decimal, fees: list[dict]) -> list[dict] | None:
    """The largest set of these fees that adds up to the gap: some may already have been charged."""
    if gap <= 0 or gap > MAX_TOTAL or not fees or len(fees) > MAX_FEES:
        return None
    for size in range(len(fees), 0, -1):
        for chosen in combinations(fees, size):
            if sum((Decimal(fee["amount"]) for fee in chosen), Decimal("0")) == gap:
                return list(chosen)
    return None


def hold_for_fee_debit(db: Session, account: StockPaperAccount, report: dict, raw_activities: list[dict],
                       known_ids: set[str], observed: datetime) -> dict[str, Any]:
    """The report as matched with the pending fees named, or the report unchanged."""
    from app.core.config import settings
    from app.services.stock_paper_ledger import _event

    waiting = _open_fees(db, account)
    if report["status"] == "matched":
        recorded = report.get("settled_roundings") or {}
        undecided = [order for order in (report.get("cash_precision_diagnostic") or {}).get("ambiguous_rounding") or {}
                     if order not in recorded]
        # An order that can be rounded two ways explains the same cent, so this match does not prove the charge.
        if waiting and not (undecided and _within_wait(waiting, observed)):
            _event(db, account, EVENT, SETTLED, "The broker charged the listed fees; cash matches again",
                   {"fees": waiting, "settled_at": observed.isoformat()})
        return report
    if (not settings.alpaca_paper_fee_debit_hold or account.broker != "alpaca_paper" or account.currency != "USD"
            or account.unexplained_residual or report.get("inventory_equation_matches") is not True):
        return report
    fees = _within_wait(waiting + _new_fees(raw_activities, known_ids, observed), observed)
    gap = _gap(report, rounding=settings.alpaca_paper_cent_rounding_explained)
    pending = _explaining(gap, fees)
    if pending is None:
        return report
    if [fee["activity_id"] for fee in pending] != [fee["activity_id"] for fee in waiting]:
        _event(db, account, EVENT, PENDING, "The broker listed these fees and has not taken them out of cash yet",
               {"fees": pending, "total": format(gap, "f"), "max_wait_hours": MAX_WAIT.total_seconds() / 3600})
    raw = amount(report["cash_residual"])
    return {**report, "status": "matched", "cash_equation_matches": True, "cash_residual": "0",
            "unrounded_cash_residual": format(raw, "f"), "unrounded_cash_equation_matches": False,
            "cash_rounding_adjustment": format(raw - gap, "f"),
            REPORT_KEY: {"fees": pending, "total": format(gap, "f")},
            "all_in_costs": "unknown", "launch_authorized": False}
