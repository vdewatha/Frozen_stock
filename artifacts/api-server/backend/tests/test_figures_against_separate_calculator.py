"""The account's figures worked out twice: by the app, and by a small calculator that shares no code with it.

Both are given the same invented history: orders filled in pieces, fractional shares, several lots of one
stock, whole and part sales, commissions or separate fee entries, dividends, interest, and money paid in and
out.  Every figure must agree to the cent.
"""
import random
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.core.config import settings
from app.db.base import Base
from app.models import (MarketPrice, StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot, StockPaperFill,
                        StockPaperOrder, StockPaperPosition, Strategy)
from app.services import accounting_reconstruction, trade_lifecycle
from app.services.headline_return import headline_return
from app.services.paper_overview import paper_overview
from app.services.paper_trade_scorecard import build_scorecard

NY, UTC, ZERO = ZoneInfo("America/New_York"), timezone.utc, D(0)
HOLIDAYS = {date(2026, 11, 26), date(2026, 12, 25)}
DAYS = [day for day in (date(2026, 11, 2) + timedelta(n) for n in range(59)) if day.weekday() < 5 and day not in HOLIDAYS]
START = D(100000)


def ny(day, hour, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=NY).astimezone(UTC)


# ------------------------------------------------------------ the invented history

def invent(seed, *, commissions, now):
    rng = random.Random(seed)
    closes = {}
    for symbol in ("AAA", "BBB", "CCC", "VOO", "SPY"):
        price = 100 * rng.uniform(0.4, 4)
        for day in DAYS:
            price *= 1 + rng.gauss(0, 0.018)
            closes[symbol, day] = D(str(round(price, 2)))
    orders, held = [], []

    def order(symbol, side, strategy, bot, day, hour, pieces, closes_order=None):
        fills = [{"quantity": quantity, "price": (closes[symbol, day] * (1 + D(rng.randint(-90, 90)) / 10000)).quantize(D("0.0001")),
                  "fee": D(rng.randint(0, 99)) / 100 if commissions else None, "at": ny(day, hour, n)} for n, quantity in enumerate(pieces)]
        orders.append({"id": len(orders) + 1, "symbol": symbol, "side": side, "strategy": strategy, "bot": bot, "fills": fills,
                       "closes": closes_order})
        return len(orders)

    order("VOO", "buy", 3, False, DAYS[1], 10, [D("61.123456789")])
    for day in DAYS[1:]:
        for _ in range(rng.randint(0, 3)):
            pieces = [D(rng.randint(1, 9)) if rng.random() < 0.5 else D(rng.randint(1, 10**9)) / 10**8 for _ in range(rng.randint(1, 4))]
            symbol, strategy, bot = rng.choice(["AAA", "BBB", "CCC"]), rng.choice([1, 2]), rng.random() < 0.8
            held.append([order(symbol, "buy", strategy, bot, day, rng.randint(10, 11), pieces), symbol, strategy, bot, sum(pieces), day])
        for lot in list(held):
            if lot[5] < day and rng.random() < 0.12:
                whole = rng.random() < 0.6
                quantity = lot[4] if whole else (lot[4] * rng.randint(20, 80) / 100).quantize(D("1e-9"))
                first = (quantity * D("0.4")).quantize(D("1e-9"))
                order(lot[1], "sell", lot[2], lot[3], day, 12, [first, quantity - first], closes_order=lot[0])
                lot[4] -= quantity
                if not lot[4]:
                    held.remove(lot)
    cash = [("DIV", DAYS[12], D("31.17"), "AAA"), ("DIV", DAYS[30], D("8.42"), "BBB"), ("INT", DAYS[20], D("3.33"), None),
            ("CSD", DAYS[15], D("5000"), None), ("CSW", DAYS[25], D("-1200.55"), None)]
    if not commissions:
        cash += [("FEE", day, -D(rng.randint(1, 60)) / 100, None) for day in DAYS[3::2]]
    for row in orders:
        row["fills"] = [fill for fill in row["fills"] if fill["at"] <= now]
    return {"closes": closes, "orders": [row for row in orders if row["fills"]], "cash": cash}


def price(history, symbol, moment):
    """What the broker says a share is worth: the latest close, 1.3% higher during a session."""
    local = moment.astimezone(NY)
    done = [day for day in DAYS if day < local.date() or (day == local.date() and local.hour >= 16)]
    value = history["closes"][symbol, (done or DAYS)[-1 if done else 0]]
    return (value * D("1.013")).quantize(D("0.01")) if local.date() in DAYS and 9 <= local.hour < 16 else value


# ------------------------------------------------------------ the separate calculator

def balance(history, moment):
    cash, shares = START, defaultdict(lambda: ZERO)
    for row in history["orders"]:
        sign = 1 if row["side"] == "buy" else -1
        for fill in row["fills"]:
            if fill["at"] <= moment:
                cash -= sign * fill["quantity"] * fill["price"] + (fill["fee"] or 0)
                shares[row["symbol"]] += sign * fill["quantity"]
    return cash + sum(amount for _, day, amount, _ in history["cash"] if ny(day, 0) <= moment), shares


def calculate(history, now):
    cash, shares = balance(history, now)
    exposure = sum(quantity * price(history, symbol, now) for symbol, quantity in shares.items())
    paid = defaultdict(lambda: ZERO)
    for kind, _day, amount, _symbol in history["cash"]:
        paid[kind] += amount
    commissions = sum((fill["fee"] or ZERO for row in history["orders"] for fill in row["fills"]), ZERO)
    # First in, first out, for the account as a whole.
    queue, realized = defaultdict(list), ZERO
    for symbol, side, fill in sorted(((row["symbol"], row["side"], fill) for row in history["orders"] for fill in row["fills"]),
                                     key=lambda item: item[2]["at"]):
        if side == "buy":
            queue[symbol].append([fill["quantity"], fill["price"]])
            continue
        left = fill["quantity"]
        while left:
            lot = queue[symbol][0]
            used = min(left, lot[0])
            realized += used * (fill["price"] - lot[1])
            lot[0], left = lot[0] - used, left - used
            if not lot[0]:
                queue[symbol].pop(0)
    # Each buy order as one trade, closed by the sales that named it.
    trades = {}
    for row in history["orders"]:
        quantity = sum(fill["quantity"] for fill in row["fills"])
        value = sum(fill["quantity"] * fill["price"] for fill in row["fills"])
        fees = sum(fill["fee"] or ZERO for fill in row["fills"])
        if row["side"] == "buy":
            trades[row["id"]] = {**row, "bought": quantity, "cost": value, "fees": fees, "sold": ZERO, "received": ZERO, "exit_fees": ZERO}
        else:
            trade = trades[row["closes"]]
            trade["sold"], trade["received"] = trade["sold"] + quantity, trade["received"] + value
            trade["exit_fees"] += fees
    groups = defaultdict(lambda: {"trades": 0, "wins": 0, "net": ZERO, "fees": ZERO})
    part_realized = part_open = open_dollars = ZERO
    for trade in trades.values():
        left, mark = trade["bought"] - trade["sold"], price(history, trade["symbol"], now)
        if left:
            entry_fees_sold = trade["fees"] * trade["sold"] / trade["bought"]
            cost_sold = trade["cost"] * trade["sold"] / trade["bought"]
            part_realized += trade["received"] - cost_sold - trade["exit_fees"] - entry_fees_sold
            part_open += left * mark - (trade["cost"] - cost_sold) - (trade["fees"] - entry_fees_sold)
            open_dollars += trade["received"] + left * mark - trade["cost"] if trade["bot"] else ZERO
        elif trade["bot"]:
            net = trade["received"] - trade["cost"] - trade["fees"] - trade["exit_fees"]
            for group in (groups[trade["strategy"]], groups["all"]):
                group["trades"] += 1
                group["wins"] += net > 0
                group["net"] += net
                group["fees"] += trade["fees"] + trade["exit_fees"]
    funding, fees = paid["CSD"] + paid["CSW"], commissions - paid["FEE"]
    profit = cash + exposure - START - funding
    cost_left = sum(quantity * paid_price for lots in queue.values() for quantity, paid_price in lots)
    assert abs(profit - (realized + exposure - cost_left + paid["DIV"] + paid["INT"] - fees)) < D("0.000001")
    voo = START * (price(history, "VOO", now) / price(history, "VOO", ny(DAYS[0], 17)) - 1)
    return {"cash": cash, "exposure": exposure, "equity": cash + exposure, "funding": funding, "profit": profit, "fees": fees,
            "dividends": paid["DIV"], "realized": realized, "unrealized": exposure - cost_left, "groups": groups,
            "part_realized": part_realized, "part_open": part_open, "open_dollars": open_dollars, "voo": voo}


# ------------------------------------------------------------ the same history in the app's tables

def store(db, history, now):
    cash, shares = balance(history, now)
    equity = cash + sum(quantity * price(history, symbol, now) for symbol, quantity in shares.items())
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="invented", cash=cash, buying_power=cash, equity=equity,
                                status="reconciled", reconciliation_required=False, last_reconciled_at=now, raw_payload={})
    db.add(account)
    db.flush()
    local = now.astimezone(NY)
    for (symbol, day), close in history["closes"].items():
        if day < local.date() or (day == local.date() and local.hour >= 17):
            db.add(MarketPrice(symbol=symbol, price_date=day, open=close, high=close, low=close, close=close, adjusted_close=close,
                               volume=1, source="test"))
    db.add_all(Strategy(id=n, name=f"S{n}", strategy_type=f"t{n}", parameters={}, current_status="paper_trading_active") for n in (1, 2, 3))
    number = 0
    for row in history["orders"]:
        db.add(StockPaperOrder(
            id=row["id"], account_id=account.id, strategy_id=row["strategy"], client_order_id=f"c{row['id']}", broker_order_id=f"b{row['id']}",
            symbol=row["symbol"], side=row["side"], quantity=sum(fill["quantity"] for fill in row["fills"]), order_type="limit",
            status="filled", source="scheduled_paper_signal" if row["bot"] else "manual_control_room", order_class="bracket",
            parent_order_id=row["closes"], leg_role="take_profit" if row["closes"] else None, created_at=row["fills"][0]["at"]))
        for fill in row["fills"]:
            number += 1
            raw = {"id": f"f{number:05}", "activity_type": "FILL", "transaction_time": fill["at"].isoformat(), "qty": str(fill["quantity"]),
                   "price": str(fill["price"]), "symbol": row["symbol"], "order_id": f"b{row['id']}", "side": row["side"]}
            if fill["fee"] is not None:
                raw["commission"] = str(fill["fee"])
            db.add(StockPaperBrokerActivity(account_id=account.id, broker_activity_id=raw["id"], activity_type="FILL",
                                            occurred_at=fill["at"], raw_payload=raw))
            db.add(StockPaperFill(account_id=account.id, order_id=row["id"], broker_activity_id=raw["id"], symbol=row["symbol"],
                                  side=row["side"], quantity=fill["quantity"], price=fill["price"], fee=fill["fee"],
                                  cost_known=fill["fee"] is not None, filled_at=fill["at"], raw_payload={}))
    for index, (kind, day, amount, symbol) in enumerate(history["cash"]):
        raw = {"id": f"c{index}", "activity_type": kind, "date": day.isoformat(), "net_amount": str(amount), "symbol": symbol}
        db.add(StockPaperBrokerActivity(account_id=account.id, broker_activity_id=raw["id"], activity_type=kind, occurred_at=ny(day, 0),
                                        raw_payload=raw))
    for moment in [ny(DAYS[0], 17)] + [ny(day, 16, 10) for day in DAYS[1:] if ny(day, 16, 10) < now] + [now]:
        cash_then, shares_then = balance(history, moment)
        db.add(StockPaperEquitySnapshot(
            account_id=account.id, cash=cash_then, buying_power=cash_then, observed_at=moment, raw_payload={},
            equity=cash_then + sum(quantity * price(history, symbol, moment) for symbol, quantity in shares_then.items())))
    for symbol, quantity in shares.items():
        if quantity:
            mark = price(history, symbol, now)
            db.add(StockPaperPosition(account_id=account.id, symbol=symbol, quantity=quantity, current_price=mark,
                                      market_value=quantity * mark, observed_at=now, raw_payload={}))
    db.commit()
    return account


@pytest.mark.parametrize("now", [ny(DAYS[-1], 18), ny(DAYS[-1], 13, 30)], ids=["after the close", "during the session"])
@pytest.mark.parametrize("commissions", [True, False], ids=["commission on each fill", "separate fee entries"])
@pytest.mark.parametrize("seed", range(4))
def test_every_figure_agrees_with_the_separate_calculator(seed, commissions, now, monkeypatch):
    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    history = invent(seed, commissions=commissions, now=now)
    mine = calculate(history, now)
    assert mine["groups"]["all"]["trades"] >= 5 and mine["part_realized"]      # the history has closed and part-sold trades
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    wrong = []

    def same(name, shown, expected, tolerance="0.0101"):
        if shown is None or abs(D(str(shown)) - expected) > D(tolerance):
            wrong.append(f"{name}: the app says {shown}, the calculator {expected:.4f}")

    with Session(engine) as db:
        account = store(db, history, now)
        headline = headline_return(db, account, now=now)
        same("headline profit", headline["profit"], mine["profit"])
        same("money paid in", headline["net_funding"], mine["funding"])
        same("the same money in VOO", headline["benchmark"]["profit"], mine["voo"])
        same("profit against VOO", headline["versus_benchmark"]["profit"], mine["profit"] - mine["voo"])

        accounting_reconstruction._CACHE.clear()
        rebuilt = accounting_reconstruction.build(db, now=now)
        figures = {row["name"]: row["value"] for row in rebuilt["figures"]}
        for name, key in (("Total profit", "profit"), ("Realized profit", "realized"), ("Unrealized profit", "unrealized"),
                          ("Dividends received", "dividends"), ("Fees", "fees"), ("Cash now", "cash")):
            same(f"rebuilt {name}", figures[name], mine[key])
        assert rebuilt["discrepancies"] == []

        card = build_scorecard(db, days=90, now=now, classify=False)
        for key, shown in [("all", card["headline"]), *((row["key"], row) for row in card["by_strategy"])]:
            same(f"scorecard {key} profit", shown["total_pnl"], mine["groups"][key]["net"])
            same(f"scorecard {key} fees", shown["fees"], mine["groups"][key]["fees"])
            assert (shown["trades"], shown["wins"]) == (mine["groups"][key]["trades"], mine["groups"][key]["wins"])
        same("part-sold trades, realized", sum(row["realized_partial_pnl"] for row in card["open_positions"]), mine["part_realized"])
        same("open trades, unrealized", card["open_mark_to_market"]["unrealized_pnl"], mine["part_open"])

        shown = paper_overview(db, now=now)["account"]
        same("exposure", shown["exposure"], mine["exposure"])
        same("exposure %", shown["exposure_pct"], mine["exposure"] / mine["equity"] * 100)

        if now.astimezone(NY).hour >= 16:      # the lifecycle report prices open trades at daily closes
            # A cent of rounding a trade: it adds up figures already rounded.
            same("lifecycle, open trades", trade_lifecycle.build(db, now=now)["open"]["dollars"], mine["open_dollars"], "0.15")
    assert wrong == []
