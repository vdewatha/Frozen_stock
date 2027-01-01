"""After a losing trade: what else was on the table that day, and would it have paid?

``loss_diagnosis`` says why a trade lost.  This module asks the next question:
on the session the losing trade was opened, the paper cycle also saw other BUY
signals and withheld them (a gate, a cap, the one-position rule).
``gate_cost`` already replays every withheld BUY from that session's open under the
strategy's tested exits, with costs.  Here each loss is joined to the withheld
BUYs of its own entry session, so the report can say, loss by loss, which of
the trades the app passed over would have made money.

Hindsight is the trap.  Among any handful of alternatives one will nearly
always have won, and "we should have bought that one" teaches nothing, because
nothing known at the time picked it out (``BY_LUCK`` says how often that
happens with stocks picked blindly).  So the report keeps two numbers
apart:

* ``best``: the single best alternative of the day.  Shown for the record and
  marked hindsight; never used for a verdict.
* ``mean_net_bps``: the average of every replayed alternative of the day, open
  ones at their latest price, which
  is what choosing among them with no foresight would have earned.

The lesson comes from the pattern across many losses, not from one day:
``by_gate`` groups the alternatives of all loss days by the reason they were
withheld, judged like the gate-cost report itself: one figure a day, against
the other listed stocks bought that day (or cash, for a gate that stops the
whole day).  A reason whose withheld trades did better beyond chance is listed
in ``lessons`` as worth a test; anything else is no lesson.  Nothing here places, blocks or exits an order, and
nothing changes a strategy: the experiment engine's pre-registered rule stays
the only way a gate is changed.

Read on demand from the latest stored gate-cost report and the trade
attributions (two reads, no price loading, no table of its own).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.decision_evidence import MIN_TRADES
from app.services.gate_cost import COSTLY, TOO_EARLY, compared_with, latest_gate_costs, summarise, trade_value

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
VERSION = "loss-alternatives-v4"
MAX_LOSSES = 200
ALTERNATIVE_KEYS = ("symbol", "strategy", "gate", "gates", "reason", "status", "entry_date", "exit_date", "barrier",
                    "net_return", "win")
# How often at least one of N stocks picked blindly wins on a day another blind pick lost: the 29 single
# stocks of the fixed list, 2021 to September 2026, 3% stop / 6% target / 20 sessions, after costs.
BY_LUCK = {3: 0.65, 5: 0.80, 10: 0.92}
METHOD = ("Each losing trade is matched to the BUY signals the app saw and withheld on the session the losing "
          "trade was opened, leaving out the losing trade's own symbol. Each withheld BUY is replayed from the "
          "open of that session (from the price of the minute it was first seen, if that was later in the day) "
          "under its strategy's tested exits, with costs (the gate-cost report); one still "
          "open counts at the latest price. The best "
          "alternative of a day is hindsight; the average of all of them is the honest comparison. Stocks picked "
          f"blindly on the day of a loss include a winner {BY_LUCK[3]:.0%} of the time with 3 to choose from, "
          f"{BY_LUCK[5]:.0%} with 5 and {BY_LUCK[10]:.0%} with 10.")


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _bps(value: Optional[float]) -> Optional[float]:
    return round(value * 10_000, 1) if value is not None else None


def _loss_return(row) -> float:
    return float(row.net_return if row.net_return is not None else row.gross_return)


def _compact(trade: Mapping) -> dict:
    return {key: trade.get(key) for key in ALTERNATIVE_KEYS if trade.get(key) is not None}


def _signals(trades: Iterable[Mapping]) -> list[dict]:
    """One entry per BUY signal: a signal two gates stopped is one trade that could have been made, not two."""
    out: dict[tuple, dict] = {}
    for trade in trades:
        known = out.setdefault((trade.get("symbol"), trade.get("strategy"), trade.get("session")),
                               {**trade, "gates": []})
        if trade.get("gate") not in known["gates"]:
            known["gates"].append(trade.get("gate"))
    return list(out.values())


def alternatives_for(row, by_session: Mapping[str, list[dict]]) -> dict:
    """One losing trade next to the BUYs withheld on its entry session."""
    session = _utc(row.opened_at).astimezone(ET).date().isoformat()
    symbol = str(row.symbol).upper()
    candidates = _signals(trade for trade in by_session.get(session, []) if trade.get("symbol") != symbol)
    scored = [trade for trade in candidates if trade.get("status") == "scored"]
    valued = [{**trade, "net_return": value} for trade in candidates if (value := trade_value(trade)) is not None]
    returns = [trade["net_return"] for trade in valued]
    winners = sorted((trade for trade in valued if trade["net_return"] > 0), key=lambda trade: -trade["net_return"])
    mean = sum(returns) / len(returns) if returns else None
    loss = _loss_return(row)
    return {
        "attribution_id": row.id, "symbol": symbol, "strategy": row.strategy_type, "entry_session": session,
        "closed_at": _utc(row.closed_at).isoformat(), "exit_cause": row.exit_cause,
        "loss_net_bps": _bps(loss), "costs_known": bool(row.costs_known),
        "cause": ((row.detail or {}).get("diagnosis") or {}).get("cause"),
        "alternatives": len(candidates), "stocks": len({trade.get("symbol") for trade in candidates}),
        "scored": len(scored), "valued": len(valued),
        "open": sum(trade.get("status") == "open" for trade in candidates),
        "no_price": sum(trade.get("status") == "unscorable" for trade in candidates),
        "profitable": len(winners),
        "mean_net_bps": _bps(mean),
        # What picking among the day's alternatives with no foresight would have changed.
        "mean_vs_loss_bps": _bps(mean - loss) if mean is not None else None,
        "average_alternative_profitable": (mean > 0) if mean is not None else None,
        "best": (_compact(winners[0]) | {"hindsight": True}) if winners else None,
        "winners": [_compact(trade) for trade in winners[:5]],
    }


def _verdict(losses: list[dict], pooled: Mapping) -> str:
    judged = [loss for loss in losses if loss["valued"]]
    if not losses:
        return "No losing trades in the window."
    if not judged:
        return ("No withheld BUY from a losing trade's entry session has a replay yet, "
                "so there is nothing to compare.")
    with_winner = sum(1 for loss in judged if loss["profitable"])
    text = (f"{len(judged)} of {len(losses)} losing trades had other BUY signals that session with a "
            f"replay; on {with_winner} of those days at least one would have made money (hindsight, and mostly luck: "
            f"blind picks manage that on most days too). "
            f"Taken together the {pooled['valued']} alternatives averaged {pooled['mean_net_bps'] / 100:+.2f}% after costs")
    if pooled["verdict"] == TOO_EARLY:
        return text + f". Too early to judge: {pooled['evidence']}."
    if pooled["verdict"] == COSTLY:
        return text + ", and did better than other stocks bought the same day, beyond chance. See the lessons by reason."
    return text + ", and did worse than other stocks bought the same day, beyond chance: swapping would not have helped."


def build_loss_alternatives(rows: Iterable, gate_report: Optional[Mapping], *, now: Optional[datetime] = None) -> dict:
    """Join losing trades to the withheld BUYs of their entry session (pure; no database)."""
    now = _utc(now or datetime.now(UTC))
    base = {"version": VERSION, "generated_at": now.isoformat(), "min_days": MIN_TRADES, "method": METHOD,
            "paper_only": True, "mutates_strategy_state": False}
    if not gate_report:
        return base | {"status": "waiting", "gate_costs_as_of": None, "losses": [], "by_gate": [], "lessons": [],
                       "totals": None,
                       "verdict": "No gate-cost report yet; the first runs after the next session's close."}
    by_session: dict[str, list[dict]] = defaultdict(list)
    for trade in gate_report.get("trades") or []:
        if trade.get("session"):
            by_session[str(trade["session"])].append(trade)
    first = str((gate_report.get("window") or {}).get("first_session") or "")
    losses = [alternatives_for(row, by_session) for row in rows
              if row.is_loss and _utc(row.opened_at).astimezone(ET).date().isoformat() >= first]
    losses.sort(key=lambda item: item["closed_at"], reverse=True)
    # Every alternative of a loss day once, however many losses were opened that day.
    pool: dict[tuple, dict] = {}
    loss_days: dict[str, set[str]] = defaultdict(set)
    for loss in losses:
        loss_days[loss["entry_session"]].add(loss["symbol"])
    for session, symbols in loss_days.items():
        for trade in by_session.get(session, []):
            if symbols - {trade.get("symbol")}:  # an alternative to at least one of the day's losses
                pool[(trade.get("symbol"), trade.get("strategy"), session, trade.get("gate"))] = trade
    pooled = summarise(_signals(pool.values()))
    groups: dict[str, list[dict]] = defaultdict(list)
    for trade in pool.values():
        groups[str(trade.get("gate"))].append(trade)
    by_gate = sorted(({"gate": gate} | summarise(trades, against=compared_with(gate)) for gate, trades in groups.items()),
                     key=lambda item: (-(item["scored"]), item["gate"]))
    lessons = [{"gate": item["gate"], "scored": item["scored"], "valued": item["valued"], "mean_net_bps": item["mean_net_bps"],
                "win_rate": item["win_rate"], "days_compared": item["days_compared"], "versus_bps": item["versus_bps"],
                "lesson": (f"On {item['days_compared']} days a trade was opened that lost, the BUYs withheld for "
                           f"'{item['gate']}' did {item['versus_bps'] / 100:.2f}% a day better than "
                           f"{item['compared_with']}: test this gate."),
                "auto_apply": False}
               for item in by_gate if item["verdict"] == COSTLY]
    loss_returns = [loss["loss_net_bps"] for loss in losses]
    return base | {
        "status": "ok", "gate_costs_as_of": gate_report.get("as_of"), "window": gate_report.get("window"),
        "alternatives_truncated": int(gate_report.get("trades_truncated") or 0),
        "totals": {
            "losses": len(losses), "losses_with_alternatives": sum(1 for loss in losses if loss["alternatives"]),
            "losses_with_scored_alternatives": sum(1 for loss in losses if loss["valued"]),
            "losses_with_a_profitable_alternative": sum(1 for loss in losses if loss["profitable"]),
            "losses_where_average_alternative_was_profitable": sum(
                1 for loss in losses if loss["average_alternative_profitable"]),
            "mean_loss_bps": round(sum(loss_returns) / len(loss_returns), 1) if loss_returns else None,
            "alternatives": pooled,
        },
        "by_gate": by_gate, "lessons": lessons,
        "verdict": _verdict(losses, pooled),
        "losses": losses[:MAX_LOSSES], "losses_truncated": max(len(losses) - MAX_LOSSES, 0),
    }


def loss_alternatives_view(db: Session, *, now: Optional[datetime] = None) -> dict:
    """``GET /stock-paper/loss-alternatives``: the latest gate-cost report joined to the attributed losses."""
    from app.services.trade_attribution import current_attributions

    now = _utc(now or datetime.now(UTC))
    report = latest_gate_costs(db)
    # Calendar days that safely cover the report's session window; the session filter does the rest.
    since = now - timedelta(days=int(settings.gate_cost_lookback_sessions) * 2 + 30)
    rows = current_attributions(db, since=since) if report else []
    return build_loss_alternatives(rows, report, now=now)


def scoreboard_loss_alternatives(db: Session, *, now: Optional[datetime] = None) -> dict:
    """The ``loss_alternatives`` section of the learning scoreboard (no per-loss rows beyond the newest ten)."""
    view = loss_alternatives_view(db, now=now)
    return {key: view.get(key) for key in ("status", "gate_costs_as_of", "window", "totals", "by_gate", "lessons",
                                           "verdict", "method")} | {"recent": (view.get("losses") or [])[:10]}
