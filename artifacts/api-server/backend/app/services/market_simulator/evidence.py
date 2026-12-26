"""Stand-ins for live state that has no historical record.

* Launch evidence (broker qualification, notifications, recovery, audit chain)
  cannot be rebuilt for a past day. By default it passes; ``Outage`` windows
  make it fail for stated times.
* The earnings calendar is a live lookup of *upcoming* dates with no history,
  so it is unavailable and the live gate passes, as it does in production when
  the lookup fails.
* Scheduled Fed, inflation and jobs dates are published months ahead and are
  stored through the live audit record the gate reads.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Mapping

import pandas as pd

from .asof import AsOfStore
from .clock import ET, UTC

EVENT_HORIZON = timedelta(days=120)
EVENT_HISTORY = timedelta(days=400)


@dataclass(frozen=True)
class Outage:
    """A stretch in which the launch checks refused every order."""

    start: datetime
    end: datetime
    reason: str

    def covers(self, moment: datetime) -> bool:
        return self.start <= moment < self.end

    def as_dict(self) -> dict:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "reason": self.reason}


def launch_gates(outages: Iterable[Outage]):
    outages = tuple(outages)

    def evaluate(_db, *, now: datetime | None = None) -> dict[str, dict]:
        blocked = next((item for item in outages if now is not None and item.covers(now)), None)
        return {"simulated_launch_evidence": {
            "status": "fail" if blocked else "pass", "reason": blocked.reason if blocked else None}}

    return evaluate


def _no_earnings_calendar(_symbol: str) -> list[date]:
    raise RuntimeError("no historical earnings calendar")


def clear_live_caches() -> None:
    """Live modules keep short-lived caches; a replay must not inherit another run's."""
    from app.services import earnings_calendar, exploration_universe, market_events, news_discovery
    from app.services.stock_paper_signal_batch import clear_signal_cache
    from app.services.strategies import market_hedge, vix_gate

    clear_signal_cache()
    for module in (earnings_calendar, exploration_universe, market_events, news_discovery):
        module.clear_cache()
    market_hedge.set_market_history(None)
    vix_gate.set_vix_history(None)


def install(patches, broker_ref, outages: Iterable[Outage]) -> None:
    """Point the live code at the simulated broker and the scripted evidence."""
    from app.services import earnings_calendar, stock_learning_cycle, stock_paper_ledger

    patches.set(stock_paper_ledger, "active_paper_gateway", broker_ref)
    patches.set(stock_learning_cycle, "evaluate_launch_admission_prerequisites", launch_gates(outages))
    patches.set(earnings_calendar, "_fetch", _no_earnings_calendar)


class DailyHistoryMemo:
    """Remembers what the live ``trusted_history`` returned until daily prices change.

    Each cycle asks for the same daily rows again and re-validates them; a
    replay spends most of its time there. Results and refusals are the live
    function's own. ``forget`` runs whenever daily prices are written and at
    the start of each session, because the staleness check reads the clock.
    """

    def __init__(self) -> None:
        self._kept: dict = {}

    def forget(self) -> None:
        self._kept.clear()

    def install(self, patches) -> None:
        from app.services import trusted_data

        live = trusted_data.trusted_history

        def trusted_history(db, symbol, *args, **kwargs):
            key = (str(symbol).strip().upper(), args, tuple(sorted(kwargs.items())))
            if key not in self._kept:
                try:
                    self._kept[key] = live(db, symbol, *args, **kwargs)
                except trusted_data.UntrustedMarketData as exc:
                    self._kept[key] = exc
            kept = self._kept[key]
            if isinstance(kept, Exception):
                raise trusted_data.UntrustedMarketData(str(kept))
            return kept[0].copy(), kept[1]

        for name, module in list(sys.modules.items()):
            if name.startswith("app.") and getattr(module, "trusted_history", None) is live:
                patches.set(module, "trusted_history", trusted_history)


def pin_session_inputs(store: AsOfStore, now: datetime) -> None:
    """Give the VIX gate the closes published by ``now``; drop the previous session's SPY copy."""
    from app.services.strategies import market_hedge, vix_gate

    closes = store.vix_history(now)
    vix_gate.set_vix_history(pd.DataFrame({
        "date": [day.isoformat() for day in closes.index], "close": closes.to_numpy()}))
    market_hedge.set_market_history(None)


def record_calendar(db, events: Iterable[Mapping], now: datetime) -> int:
    """Store the scheduled announcements the way the live refresh job does."""
    from app.services import market_events
    from app.services.audit import write_audit_log

    today = now.astimezone(ET).date()
    kept = [dict(event) for event in events
            if today - EVENT_HISTORY <= date.fromisoformat(event["date"]) <= today + EVENT_HORIZON]
    kinds = {event["kind"] for event in kept}
    if not kept:
        return 0
    write_audit_log(db, event_type=market_events.EVENT_TYPE, entity_type="market_event_calendar", action="refresh",
                    status="complete", message=f"{len(kept)} scheduled events",
                    payload={"events": kept, "sources": {kind: "repository schedule" for kind in sorted(kinds)},
                             "errors": {}, "observed_at": now.astimezone(UTC).isoformat(), "status": "complete",
                             "missing": sorted(set(market_events.RELEASE_TIME) - kinds)})
    db.commit()
    market_events.clear_cache()
    return len(kept)
