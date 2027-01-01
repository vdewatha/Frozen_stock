"""The alert about an automatic pause, in words for the person who reads it on a phone.

The stored reason stays as it is ("... monitoring breach: health.broker"): other code reads it.
"""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.services.stock_paper_ledger import active_paper_account

CHECKS = {
    "health.broker": "the paper account could not be checked against Alpaca",
    "health.reconciliation": "the paper account could not be checked against Alpaca",
    "health.worker_scheduler": "a part of the app that runs in the background gives no sign of life",
    "data.freshness_provenance": "recent prices are missing or too old",
    "execution.fill_divergence": "orders were filled at much worse prices than expected",
    "risk.daily_loss": "the daily loss limit was reached",
    "risk.exposure": "more money is invested than the limit allows",
    "risk.concentration": "one stock is a larger part of the account than the limit allows",
    "risk.turnover": "much more was traded in a day than usual",
    "risk.volatility": "the value of the account moves much more than usual",
}
BROKER_CHECKS = {"health.broker", "health.reconciliation"}
STATUS = {"401": "Alpaca does not accept the API keys", "403": "Alpaca does not allow this account to do that",
          "429": "Alpaca received too many requests"}


def explain_pause(db: Session, reason: str) -> str:
    """``reason`` in plain words, or unchanged when it names no check that is known here."""
    keys = [key for key in re.findall(r"[a-z_]+\.[a-z_]+", reason.partition("monitoring breach:")[2]) if key in CHECKS]
    if not keys:
        return reason
    why = "; ".join(dict.fromkeys(CHECKS[key] for key in keys))
    account = active_paper_account(db) if BROKER_CHECKS & set(keys) else None
    halt = str(account.halt_reason or "").strip() if account is not None else ""
    if halt:
        code = re.search(r"HTTP (\d{3})\b", halt)
        meaning = STATUS.get(code[1]) or ("Alpaca itself has a problem" if code[1] >= "500" else None) if code else None
        why += f" ({halt}{f': {meaning}' if meaning else ''})"
    return (f"Paper trading paused itself: {why}. No new purchases until it goes on. Stop-losses that are at Alpaca stay there. "
            f"If the app needs you to go on, a second alert says so. [{', '.join(keys)}]")
