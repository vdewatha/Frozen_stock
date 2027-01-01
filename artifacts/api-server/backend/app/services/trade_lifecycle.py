"""What happened after entry?  A read-only review of every paper position, closed and open.

The earlier reviews judged the BUY.  This one follows the position: how far it went for and against,
when, how much of the best gain the exit kept, how long it sat under water, what the money would have
done in SPY, what the price did after the exit, and how the same entries would have ended under a
handful of exit rules fixed in advance.

Everything is read from stored fills and stored daily bars, so a move inside a day is only known as
that day's high and low.  Alternative exits start on the session after the entry, fill at the rule's
price (or the open when the day opens beyond it), and take the stop first when a day touches both.

Contract: read-only.  It changes no exit, stop, order, strategy, holdout or model.  The best possible
exit is an upper bound seen only afterwards: it is shown as a ceiling and never as a result a rule
could have earned.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import MarketPrice, Strategy
from app.models import StockPaperFill, StockPaperOrder, StockPaperTrial, StockPaperTrialLot

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
BENCHMARK = "SPY"
WINDOW = 20               # sessions after entry every alternative exit is given
AFTER_EXIT = (1, 5)       # sessions after the exit the price is followed for
ATR_DAYS = 14
MIN_GAIN = 0.002          # a best gain under this is too small to speak of a share kept
CACHE_SECONDS = 1800
MAX_POSITIONS = 200       # newest positions listed one by one; the totals cover all of them
POLICIES: tuple[dict, ...] = (
    {"id": "time_3", "label": "Sell at the close after 3 sessions", "kind": "time", "sessions": 3},
    {"id": "time_5", "label": "Sell at the close after 5 sessions", "kind": "time", "sessions": 5},
    {"id": "time_10", "label": "Sell at the close after 10 sessions", "kind": "time", "sessions": 10},
    {"id": "fixed_3_6", "label": "Stop 3% below, target 6% above", "kind": "fixed", "stop": 0.03, "target": 0.06},
    {"id": "fixed_5_10", "label": "Stop 5% below, target 10% above", "kind": "fixed", "stop": 0.05, "target": 0.10},
    {"id": "trail_5", "label": "Trail 5% under the highest price", "kind": "trail", "trail": 0.05},
    {"id": "atr_2_4", "label": "Stop 2 daily ranges below, target 4 above", "kind": "atr", "stop": 2.0, "target": 4.0},
)
SCOPE = ("Research only, from stored fills and daily bars. Alternative exits start the session after the entry, "
         "fill at the rule's price or at the open when the day opens beyond it, take the stop first when one day "
         "touches both, and close after 20 sessions at the latest. All figures are before costs: every rule "
         "trades once, so costs do not separate them. Nothing here changes how positions are closed.")
LIMITS = ("Daily bars hide the order of moves inside a day, so the entry day's own high and low may include "
          "prices from before the fill. The positions overlap in time and move with the market, so they are "
          "worth fewer independent observations than their count. Seven exit rules are compared at once: the "
          "best of seven looks better than it is.")
CEILING = ("Best possible exit: the highest price reached in the window. Known only afterwards. It is a ceiling, "
           "not a result any rule could have earned.")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _session(value: datetime) -> date:
    return _aware(value).astimezone(NY).date()


def _r(value: Optional[float], digits: int = 5) -> Optional[float]:
    return None if value is None or not math.isfinite(value) else round(float(value), digits)


def _mean(values: list[float]) -> Optional[float]:
    return float(np.mean(values)) if values else None


def _bars(db: Session, symbols: list[str], first: date) -> dict[str, list[tuple[date, float, float, float, float]]]:
    """(day, open, high, low, close) by symbol in date order; the most recently imported source wins a day."""
    rows = db.execute(
        select(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.open, MarketPrice.high, MarketPrice.low,
               MarketPrice.close)
        .where(MarketPrice.symbol.in_(symbols), MarketPrice.price_date >= first)
        .order_by(MarketPrice.symbol, MarketPrice.price_date, MarketPrice.imported_at, MarketPrice.id)).all()
    by_day: dict[str, dict[date, tuple]] = {}
    for symbol, day, open_, high, low, close in rows:
        if None in (open_, high, low, close) or float(low) <= 0:
            continue
        by_day.setdefault(symbol, {})[day] = (day, float(open_), float(high), float(low), float(close))
    return {symbol: [days[d] for d in sorted(days)] for symbol, days in by_day.items()}


def policy_exit(policy: dict, entry: float, path: list[tuple], atr: Optional[float]) -> Optional[dict]:
    """The exit one rule gives on ``path``: the bars from the session after entry, WINDOW at most.

    ``None`` when the rule cannot be judged: no bars yet, a time rule whose day has not come, a
    range rule with no range, or a stop/target rule whose window is still open.
    """
    if not path:
        return None
    kind = policy["kind"]
    if kind == "time":
        if len(path) < policy["sessions"]:
            return None
        bar = path[policy["sessions"] - 1]
        return {"return": bar[4] / entry - 1, "sessions": policy["sessions"], "how": "time"}
    if kind == "atr":
        if not atr or atr <= 0:
            return None
        stop, target = entry - policy["stop"] * atr, entry + policy["target"] * atr
    elif kind == "fixed":
        stop, target = entry * (1 - policy["stop"]), entry * (1 + policy["target"])
    else:
        stop, target = entry * (1 - policy["trail"]), None
    highest = entry
    for index, (_day, open_, high, low, _close) in enumerate(path, start=1):
        if open_ <= stop:
            return {"return": open_ / entry - 1, "sessions": index, "how": "stop"}
        if low <= stop:
            return {"return": stop / entry - 1, "sessions": index, "how": "stop"}
        if target is not None and open_ >= target:
            return {"return": open_ / entry - 1, "sessions": index, "how": "target"}
        if target is not None and high >= target:
            return {"return": target / entry - 1, "sessions": index, "how": "target"}
        if kind == "trail":
            highest = max(highest, high)
            stop = max(stop, highest * (1 - policy["trail"]))
    if len(path) < WINDOW:
        return None
    return {"return": path[-1][4] / entry - 1, "sessions": len(path), "how": "time"}


EXIT_WORDS = {"take_profit_leg": "take profit", "stop_loss_leg": "stop", "protective_stop": "protective stop",
              "sell_signal": "sell signal", "manual": "manual", "recovery": "recovery", "other": "other"}


def _positions(db: Session) -> list[dict]:
    """Every position: the governed trials' lots, then the paper account's own round trips."""
    trial = _trial_positions(db)
    return trial + _account_positions(db, {p["entry_order_id"] for p in trial})


def _account_positions(db: Session, skip: set) -> list[dict]:
    """The strategies' round trips on the paper account, rebuilt from its orders and fills as the scorecard
    rebuilds them.  The trial lots alone left this screen empty: the account's trades are not trial lots."""
    from app.services.paper_trade_scorecard import BOT_SOURCES, reconstruct_round_trips
    from app.services.stock_paper_ledger import active_paper_account

    account = active_paper_account(db)
    if account is None:
        return []
    rebuilt = reconstruct_round_trips(db, account.id)
    names = {key: row.name for key, row in rebuilt["strategies"].items()}
    out = []
    for lot in rebuilt["lots"]:
        if lot.quantity <= 0 or lot.entered_at is None or lot.source not in BOT_SOURCES or lot.entry_order.id in skip:
            continue
        closed = lot.closed
        sold = sum(float(item["quantity"]) for item in lot.exits)
        reasons: dict[str, float] = {}
        for item in lot.exits:
            reasons[item["reason"]] = reasons.get(item["reason"], 0.0) + float(item["quantity"])
        out.append({
            "lot_id": -int(lot.entry_order.id), "entry_order_id": lot.entry_order.id, "symbol": lot.symbol,
            "strategy": names.get(lot.strategy_id, "Unattributed"), "quantity": float(lot.quantity),
            "entry_price": float(lot.entry_price), "entry_session": _session(lot.entered_at), "closed": closed,
            "exit_reason": EXIT_WORDS.get(max(reasons, key=reasons.get), "other") if closed and reasons else None,
            "exit_price": sum(float(item["quantity"]) * float(item["price"]) for item in lot.exits) / sold if closed and sold else None,
            "exit_session": _session(max(item["filled_at"] for item in lot.exits)) if closed and lot.exits else None,
            "sold_quantity": sold, "sold_value": sum(float(item["quantity"]) * float(item["price"]) for item in lot.exits)})
    return out


def _trial_positions(db: Session) -> list[dict]:
    lots = db.execute(select(StockPaperTrialLot).order_by(StockPaperTrialLot.id)).scalars().all()
    if not lots:
        return []
    trials = {t.id: t.strategy_id for t in db.execute(select(StockPaperTrial)).scalars()}
    names = {s.id: s.name for s in db.execute(select(Strategy)).scalars()}
    lot_ids = [lot.id for lot in lots]
    sells = db.execute(select(StockPaperOrder.id, StockPaperOrder.trial_lot_id)
                       .where(StockPaperOrder.trial_lot_id.in_(lot_ids), StockPaperOrder.side == "sell")).all()
    sell_lot = {order_id: lot_id for order_id, lot_id in sells}
    order_ids = [lot.entry_order_id for lot in lots if lot.entry_order_id] + list(sell_lot)
    fills = db.execute(select(StockPaperFill.order_id, StockPaperFill.side, StockPaperFill.quantity, StockPaperFill.price,
                              StockPaperFill.filled_at).where(StockPaperFill.order_id.in_(order_ids))).all() if order_ids else []
    bought: dict[int, list] = {}
    sold: dict[int, list] = {}
    for order_id, side, quantity, price, filled_at in fills:
        if side == "buy":
            bought.setdefault(order_id, []).append((float(quantity), float(price), filled_at))
        elif order_id in sell_lot:
            sold.setdefault(sell_lot[order_id], []).append((float(quantity), float(price), filled_at))
    out = []
    for lot in lots:
        entries = bought.get(lot.entry_order_id or -1, [])
        quantity = sum(q for q, _, _ in entries)
        if quantity <= 0:
            continue
        exits = sold.get(lot.id, [])
        exit_quantity = sum(q for q, _, _ in exits)
        closed = exit_quantity >= quantity - 1e-9
        strategy_id = trials.get(lot.trial_id)
        out.append({
            "lot_id": lot.id, "entry_order_id": lot.entry_order_id, "symbol": lot.symbol,
            "strategy": names.get(strategy_id, "Unattributed"),
            "quantity": quantity, "entry_price": sum(q * p for q, p, _ in entries) / quantity,
            "entry_session": _session(min(t for _, _, t in entries)),
            "closed": closed, "exit_reason": lot.exit_reason if closed else None,
            "exit_price": sum(q * p for q, p, _ in exits) / exit_quantity if closed else None,
            "exit_session": _session(max(t for _, _, t in exits)) if closed else None,
            "sold_quantity": exit_quantity, "sold_value": sum(q * p for q, p, _ in exits)})
    return out


def review(position: dict, bars: list[tuple], market: dict[date, tuple]) -> dict:
    """One position's path.  ``bars`` are the symbol's daily bars; ``market`` SPY's by day."""
    entry, start = position["entry_price"], position["entry_session"]
    index = {bar[0]: i for i, bar in enumerate(bars)}
    out = {**position, "entry_session": start.isoformat(),
           "exit_session": position["exit_session"].isoformat() if position["exit_session"] else None,
           "entry_price": _r(entry, 4), "exit_price": _r(position["exit_price"], 4), "quantity": _r(position["quantity"], 6),
           "status": "closed" if position["closed"] else "open", "policies": {}}
    first = index.get(start)
    if first is None:
        return {**out, "path": None, "why": "no daily bar for the entry session"}
    last = index.get(position["exit_session"]) if position["closed"] else len(bars) - 1
    if last is None or last < first:
        return {**out, "path": None, "why": "no daily bar for the exit session"}
    hold = bars[first:last + 1]
    highs, lows, closes = [b[2] for b in hold], [b[3] for b in hold], [b[4] for b in hold]
    best_at, worst_at = int(np.argmax(highs)), int(np.argmin(lows))
    best, worst = max(0.0, highs[best_at] / entry - 1), min(0.0, lows[worst_at] / entry - 1)
    if position["closed"]:
        value = position["exit_price"]
    else:  # shares already sold count at what they fetched, the rest at the latest close
        quantity, sold = position["quantity"], position["sold_quantity"]
        value = (position["sold_value"] + (quantity - sold) * closes[-1]) / quantity
    result = value / entry - 1
    under = sum(1 for close in closes if close < entry)
    spy_in, spy_out = market.get(start), market.get(hold[-1][0])
    spy = spy_out[4] / spy_in[1] - 1 if spy_in and spy_out else None
    path = {
        "sessions_held": len(hold), "result": _r(result), "best": _r(best), "worst": _r(worst),
        "sessions_to_best": best_at, "sessions_to_worst": worst_at,
        "kept_share": _r(max(-1.0, min(1.0, result / best)), 3) if best >= MIN_GAIN else None,
        "given_back": _r(best - result), "sessions_under_water": under, "under_water_share": _r(under / len(hold), 3),
        "spy_same_days": _r(spy), "against_spy": _r(result - spy) if spy is not None else None,
        "dollars": _r(result * entry * position["quantity"], 2),
        "dollars_against_spy": _r((result - spy) * entry * position["quantity"], 2) if spy is not None else None}
    if position["closed"]:
        after = {}
        for sessions in AFTER_EXIT:
            later = bars[last + sessions] if last + sessions < len(bars) else None
            after[str(sessions)] = _r(later[4] / position["exit_price"] - 1) if later else None
        path["after_exit"] = after
    before = bars[max(0, first - ATR_DAYS - 1):first]
    ranges = [max(b[2] - b[3], abs(b[2] - p[4]), abs(b[3] - p[4])) for p, b in zip(before, before[1:])]
    atr = float(np.mean(ranges)) if len(ranges) >= ATR_DAYS - 2 else None
    window = bars[first + 1:first + 1 + WINDOW]
    for policy in POLICIES:
        found = policy_exit(policy, entry, window, atr)
        out["policies"][policy["id"]] = None if found is None else {"return": _r(found["return"]), "sessions": found["sessions"],
                                                                    "how": found["how"]}
    ceiling = bars[first:first + 1 + WINDOW]
    out["ceiling"] = _r(max(b[2] for b in ceiling) / entry - 1) if len(ceiling) == WINDOW + 1 else None
    return {**out, "path": path, "why": None}


def _summary(rows: list[dict]) -> dict:
    paths = [r["path"] for r in rows if r["path"]]
    pick = lambda key: [p[key] for p in paths if p.get(key) is not None]  # noqa: E731
    kept = pick("kept_share")
    losers_that_were_up = [p for p in paths if p["result"] < 0 and p["best"] >= 0.01]
    after5 = [p["after_exit"]["5"] for p in paths if p.get("after_exit") and p["after_exit"].get("5") is not None]
    return {
        "positions": len(rows), "with_a_path": len(paths), "mean_result": _r(_mean(pick("result"))),
        "mean_best": _r(_mean(pick("best"))), "mean_worst": _r(_mean(pick("worst"))),
        "median_sessions_to_best": float(np.median(pick("sessions_to_best"))) if paths else None,
        "median_sessions_to_worst": float(np.median(pick("sessions_to_worst"))) if paths else None,
        "median_kept_share": _r(float(np.median(kept)), 3) if kept else None,
        "mean_given_back": _r(_mean(pick("given_back"))), "mean_under_water_share": _r(_mean(pick("under_water_share")), 3),
        "mean_sessions_held": _r(_mean(pick("sessions_held")), 1),
        "losers_that_were_up_1pct": len(losers_that_were_up),
        "mean_against_spy": _r(_mean(pick("against_spy"))), "dollars": _r(sum(pick("dollars")), 2),
        "dollars_against_spy": _r(sum(pick("dollars_against_spy")), 2),
        "mean_after_exit_5": _r(_mean(after5)), "rose_after_exit_5_share": _r(float(np.mean([v > 0 for v in after5])), 3) if after5 else None}


def _policies(closed: list[dict]) -> list[dict]:
    table = []
    for policy in POLICIES:
        both = [(r["policies"][policy["id"]]["return"], r["path"]["result"], r["entry_session"]) for r in closed
                if r["path"] and r["policies"].get(policy["id"])]
        row = {"id": policy["id"], "label": policy["label"], "positions": len(both), "mean": None, "actual_mean": None,
               "difference": None, "better_share": None, "entry_days": 0, "t": None, "win_rate": None}
        if both:
            values, actual = [b[0] for b in both], [b[1] for b in both]
            by_day: dict[str, list[float]] = {}
            for value, real, day in both:
                by_day.setdefault(day, []).append(value - real)
            days = np.array([np.mean(v) for v in by_day.values()])
            t = float(days.mean() / days.std(ddof=1) * math.sqrt(len(days))) if len(days) > 2 and days.std(ddof=1) > 0 else None
            row.update(mean=_r(_mean(values)), actual_mean=_r(_mean(actual)), difference=_r(_mean(values) - _mean(actual)),
                       better_share=_r(float(np.mean([v > a for v, a in zip(values, actual)])), 3), entry_days=len(days),
                       t=_r(t, 2), win_rate=_r(float(np.mean([v > 0 for v in values])), 3))
        table.append(row)
    return table


def build(db: Session, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    base = {"scope": SCOPE, "limits": LIMITS, "ceiling_note": CEILING, "research_only": True, "generated_at": now.isoformat(),
            "window_sessions": WINDOW}
    positions = _positions(db)
    if not positions:
        return {**base, "status": "no positions", "positions": [], "policies": [], "by_strategy": [], "by_exit": []}
    first = min(p["entry_session"] for p in positions) - timedelta(days=40)
    bars = _bars(db, sorted({p["symbol"] for p in positions} | {BENCHMARK}), first)
    market = {bar[0]: bar for bar in bars.get(BENCHMARK, [])}
    rows = [review(p, bars.get(p["symbol"], []), market) for p in positions]
    closed, open_ = [r for r in rows if r["status"] == "closed"], [r for r in rows if r["status"] == "open"]

    def grouped(key: str, source: list[dict]) -> list[dict]:
        groups: dict[str, list[dict]] = {}
        for row in source:
            groups.setdefault(row[key] or "not recorded", []).append(row)
        return sorted(({"name": name, **_summary(members)} for name, members in groups.items()), key=lambda g: -g["positions"])

    ceilings = [r["ceiling"] for r in closed if r.get("ceiling") is not None]
    return {**base, "status": "ok",
            "counts": {"closed": len(closed), "open": len(open_), "without_bars": sum(1 for r in rows if not r["path"])},
            "closed": _summary(closed), "open": _summary(open_),
            "policies": _policies(closed), "ceiling": {"positions": len(ceilings), "mean": _r(_mean(ceilings))},
            "by_strategy": grouped("strategy", closed), "by_exit": grouped("exit_reason", closed),
            "positions": sorted(rows, key=lambda r: r["entry_session"], reverse=True)[:MAX_POSITIONS],
            "positions_listed": min(len(rows), MAX_POSITIONS), "positions_total": len(rows)}


_CACHE: dict[str, tuple[float, dict]] = {}


def lifecycle_view(db: Session) -> dict[str, Any]:
    """``GET /stock-paper/trade-lifecycle``. Cached for half an hour: daily bars move once a day."""
    held = _CACHE.get("view")
    if held and time.monotonic() - held[0] < CACHE_SECONDS:
        return held[1]
    try:
        result = build(db)
    except Exception as error:  # a report: never break the page that shows it
        return {"status": "unavailable", "scope": SCOPE, "limits": LIMITS, "ceiling_note": CEILING, "research_only": True,
                "positions": [], "policies": [], "by_strategy": [], "by_exit": [],
                "reason": f"The review could not be calculated ({error.__class__.__name__})"}
    _CACHE["view"] = (time.monotonic(), result)
    return result
