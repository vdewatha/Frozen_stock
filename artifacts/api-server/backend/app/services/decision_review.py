"""Were the decisions right?  Taken trades against the ones the app passed over.

Five questions, answered from what the app already records.  No order is
placed to answer any of them, and nothing here changes a strategy, a gate or
a model.

1. **Did we buy the right stock?**  On each session a trade was opened, the
   app also saw other BUY signals and withheld them.  ``gate_cost`` replays
   every withheld BUY from that session's open under its strategy's tested exits,
   with costs, and every BUY that was sent the same way.  The replays of the
   trades taken on a session are set against the average of that session's
   withheld BUYs in other symbols: one entry time, one exit plan per
   strategy, one cost model, and open trades on both sides at their latest
   price.  Real fills would compare our execution with a replay's.
2. **Did we reject a better opportunity?**  The same comparison, counted by
   session.  The single best withheld trade of a day is hindsight (among
   several, one nearly always wins) and is counted apart, never judged.
3. **Did we exit too early or too late?**  The price move from each exit to
   the trade's planned horizon, and how far the trade ran in our favour and
   against us while it was held (``trade_attribution``).
4. **Did a filter prevent a loss or block a profit?**  Each gate's withheld
   BUYs, replayed, against the other stocks bought the same day (or against
   cash for a gate that stops the whole day), with the gate-cost report's days.
5. **Which signals separate wins from losses?**  The candidates the signal
   autopsy already tests with a permutation test and a false-discovery limit.

Opportunities overlap.  Trades opened on the same session share that day's
market move, so every comparison is first reduced to one number per session,
and the session series is then read with ``decision_evidence
.sequential_verdict``: valid however often it is read, with the session count
shrunk when results run in streaks, and no verdict below 30 effective
sessions.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import fmean
from typing import Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.decision_evidence import sequential_verdict
from app.services.gate_cost import OVERLAP_DAYS, compared_with, latest_gate_costs, merged_days, trade_value

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
VERSION = "decision-review-v3"
MAX_SESSIONS = 60
SCOPE = ("Diagnostic only. Taken and withheld trades are both replays, not fills. One figure per session, so trades that "
         "share a day's market move are not counted as separate evidence. Nothing here changes a strategy, "
         "a gate or a model.")
VERDICT_TEXT = {
    "none": "nothing to compare yet",
    "collecting": "too few sessions to judge",
    "undecided": "no difference beyond chance so far",
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _bps(value: Optional[float]) -> Optional[float]:
    return round(value * 10_000, 1) if value is not None else None


def _mean(values: list[float]) -> Optional[float]:
    return fmean(values) if values else None


def _test(values: list[float], *, overlap: int = 0) -> dict:
    """The sequential verdict on one figure per session, in basis points."""
    result = sequential_verdict(values, overlap=overlap)
    return {"sessions": result["count"], "effective_sessions": round(result["effective_count"], 1),
            "minimum_sessions": result["minimum_trades"], "serial_correlation": result["serial_correlation"],
            "mean_bps": _bps(_mean(values)),
            "low_bps": None if result["low_pct"] is None else round(result["low_pct"] * 100, 1),
            "high_bps": None if result["high_pct"] is None else round(result["high_pct"] * 100, 1),
            "verdict": result["verdict"]}


def _say(test: Mapping, above: str, below: str) -> str:
    if test["verdict"] == "adds_value":
        return above
    if test["verdict"] == "loses_value":
        return below
    text = VERDICT_TEXT[test["verdict"]]
    if test["verdict"] == "collecting":
        text += f" ({int(test['effective_sessions'])} of {test['minimum_sessions']})"
    return text


def _selection(replays: Iterable[Mapping], by_session: Mapping[str, list[dict]]) -> dict:
    taken: dict[str, list] = defaultdict(list)
    for trade in replays:
        if trade_value(trade) is not None:
            taken[str(trade["session"])].append(trade)
    sessions = []
    for session in sorted(taken):
        symbols = {trade["symbol"] for trade in taken[session]}
        # A signal two gates stopped is one signal.
        others = list({(trade["symbol"], trade["strategy"]): value for trade in by_session.get(session, [])
                       if trade.get("symbol") not in symbols and (value := trade_value(trade)) is not None}.values())
        if not others:
            continue
        ours = fmean(trade_value(trade) for trade in taken[session])
        sessions.append({"session": session, "taken": len(taken[session]), "withheld": len(others),
                         "taken_net_bps": _bps(ours), "withheld_mean_bps": _bps(fmean(others)),
                         "difference_bps": _bps(ours - fmean(others)),
                         "best_withheld_bps": _bps(max(others)), "_difference": ours - fmean(others),
                         "_best_beat": max(others) > ours})
    test = _test([item["_difference"] for item in sessions])
    summary = {
        "sessions_with_a_taken_trade": len(taken), "sessions_compared": len(sessions),
        "taken_mean_bps": _bps(_mean([item["taken_net_bps"] / 10_000 for item in sessions])),
        "withheld_mean_bps": _bps(_mean([item["withheld_mean_bps"] / 10_000 for item in sessions])),
        "sessions_taken_did_better": sum(1 for item in sessions if item["difference_bps"] > 0),
        "sessions_withheld_did_better": sum(1 for item in sessions if item["difference_bps"] < 0),
        # Hindsight: shown for the record, never judged.
        "sessions_best_withheld_beat_taken": sum(1 for item in sessions if item["_best_beat"]),
        "test": test,
        "answer": _say(test, "the trades taken did better than the ones passed over, beyond chance",
                       "the trades passed over did better than the ones taken, beyond chance"),
    }
    recent = [{key: value for key, value in item.items() if not key.startswith("_")} for item in sessions[::-1]]
    return summary | {"recent": recent[:MAX_SESSIONS]}


def _timing(rows: list) -> dict:
    """What the price did after each exit, one figure per exit session, and the path while held."""
    after: dict[str, list[float]] = defaultdict(list)
    by_cause: dict[str, list[float]] = defaultdict(list)
    gave_back = ran_against = measured = 0
    for row in rows:
        detail = row.detail or {}
        path = detail.get("excursion") or {}
        if path.get("mfe") is not None and path.get("mae") is not None:
            measured += 1
            # A loss that had been at least 1% ahead, and a win that had been at least 1% behind.
            gave_back += bool(row.is_loss and float(path["mfe"]) >= 0.01)
            ran_against += bool(not row.is_loss and float(path["mae"]) <= -0.01)
        post = detail.get("post_exit") or {}
        if post.get("horizon_reached") and post.get("return") is not None and post.get("sessions"):
            after[_utc(row.closed_at).astimezone(ET).date().isoformat()].append(float(post["return"]))
            by_cause[str(row.exit_cause)].append(float(post["return"]))
    series = [fmean(after[day]) for day in sorted(after)]
    test = _test(series, overlap=OVERLAP_DAYS)     # the moves after neighbouring exits share market days
    return {
        "exits_followed_to_horizon": sum(len(values) for values in after.values()),
        "mean_move_after_exit_bps": _bps(_mean([value for values in after.values() for value in values])),
        "by_exit_cause": sorted(({"exit_cause": cause, "exits": len(values), "mean_move_after_exit_bps": _bps(fmean(values)),
                                  "price_rose_after": sum(1 for value in values if value > 0)}
                                 for cause, values in by_cause.items()), key=lambda item: -item["exits"]),
        "paths_measured": measured, "losses_that_had_been_1pct_ahead": gave_back,
        "wins_that_had_been_1pct_behind": ran_against,
        "test": test,
        "answer": _say(test, "the price kept rising after our exits, beyond chance: exits were early",
                       "the price kept falling after our exits, beyond chance: exits were not early"),
    }


def _filters(report: Mapping) -> list[dict]:
    """Per gate: its withheld BUYs, against the other stocks of the day or against cash, from the gate-cost report's own days.

    They used to be set against zero.  Every replay pays costs, so a gate that
    blocks at random was in time always praised for stopping losing trades.
    """
    by_gate: dict[str, list[Mapping]] = defaultdict(list)
    for trade in report.get("trades") or []:
        if trade_value(trade) is not None and trade.get("session") and trade.get("gate"):
            by_gate[str(trade["gate"])].append(trade)
    kept: dict[str, list] = defaultdict(list)     # days before the report's window count too
    for item in report.get("evidence_days") or []:
        kept[str(item["gate"])].append(item["days"])
    out = []
    for gate, blocked in by_gate.items():
        returns = [trade_value(trade) for trade in blocked]
        against = compared_with(gate)
        test = _test([mean for _day, _count, mean in merged_days(kept[gate])], overlap=OVERLAP_DAYS)
        out.append({"gate": gate, "replays": len(returns), "mean_net_bps": _bps(fmean(returns)),
                    "blocked_winners": sum(1 for value in returns if value > 0),
                    "blocked_losers": sum(1 for value in returns if value <= 0), "compared_with": against, "test": test,
                    "answer": _say(test, f"it blocked trades that did better than {against}, beyond chance",
                                   f"it blocked trades that did worse than {against}, beyond chance")})
    return sorted(out, key=lambda item: (-item["replays"], item["gate"]))


def build_decision_review(rows: Iterable, gate_report: Optional[Mapping], signals: Optional[Mapping] = None, *,
                          now: Optional[datetime] = None) -> dict:
    """Pure: closed-trade attributions and the latest gate-cost report in, the review out."""
    now = _utc(now or datetime.now(UTC))
    rows = list(rows)
    base = {"version": VERSION, "generated_at": now.isoformat(), "scope": SCOPE, "paper_only": True,
            "mutates_strategy_state": False, "trades": len(rows), "timing": _timing(rows),
            "signals": [{"strategy": name, "trades": payload.get("trades"),
                         "candidates": [candidate.get("description") or candidate.get("label")
                                        for candidate in payload.get("candidates") or []]}
                        for name, payload in sorted((signals or {}).items())]}
    if not gate_report:
        return base | {"status": "waiting", "window": None, "selection": None, "filters": [],
                       "reason": "No replay of withheld trades yet; the first runs after the next session's close."}
    by_session: dict[str, list[dict]] = defaultdict(list)
    for trade in gate_report.get("trades") or []:
        if trade.get("session"):
            by_session[str(trade["session"])].append(trade)
    return base | {
        "status": "ok", "reason": None, "window": gate_report.get("window"),
        "replays_as_of": gate_report.get("as_of"),
        "replays_truncated": int(gate_report.get("trades_truncated") or 0),
        "selection": _selection(gate_report.get("taken") or [], by_session),
        "filters": _filters(gate_report),
    }


def decision_review_view(db: Session, *, now: Optional[datetime] = None) -> dict:
    """``GET /stock-paper/decision-review``: three reads, no price loading, no table of its own."""
    from app.services.signal_autopsy import latest_autopsies
    from app.services.trade_attribution import current_attributions

    now = _utc(now or datetime.now(UTC))
    since = now - timedelta(days=int(settings.gate_cost_lookback_sessions) * 2 + 30)
    return build_decision_review(current_attributions(db, since=since), latest_gate_costs(db),
                                 latest_autopsies(db), now=now)
