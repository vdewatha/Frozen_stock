"""The cost probe's own limits and its measured round trip (12-31 deliberate-mistake run).

No test bought, sold and recorded a whole probe, and none showed that a held
symbol, an open order, a full book or a used-up week stops one.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models import IntradayBar, RiskRule
from app.models.stock_paper import StockPaperFill, StockPaperOrder, StockPaperPosition
from app.services import cost_probes, stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

UTC = timezone.utc
TUESDAY = datetime(2026, 10, 27, 16, 0, tzinfo=UTC)  # 12:00 ET
MONDAY = TUESDAY - timedelta(days=1)


@pytest.fixture()
def desk(sqlite_db):  # noqa: F811
    """A Tuesday at noon with one probe a weekday allowed and a stand-in ledger that accepts every order."""
    db = sqlite_db
    account = _seed_account(db)
    db.add(RiskRule(name="probe", value={"max_open_positions": 4}))
    _bar(db, "90", TUESDAY - timedelta(minutes=1))

    def reserve(db_, *, symbol, side, quantity, reference_price, idempotency_key, source, **_):
        row = StockPaperOrder(account_id=account.id, client_order_id=cost_probes.probe_client_order_id(idempotency_key),
                              symbol=symbol, side=side, quantity=quantity, limit_price=reference_price, status="reserved",
                              source=source, created_at=TUESDAY)
        db_.add(row)
        db_.commit()
        return row

    def dispatch(db_, order_id, **_):
        row = db_.get(StockPaperOrder, order_id)
        row.status, row.broker_order_id = "accepted", f"b-{order_id}"
        db_.commit()
        return row

    with ExitStack() as stack:
        for item in (patch.object(settings, "cost_probe_per_week", 5), patch.object(settings, "cost_probe_hold_minutes", 30),
                     patch.object(settings, "active_paper_broker", "alpaca_paper"),
                     patch.object(settings, "cost_probe_quantity", 1), patch.object(settings, "cost_probe_max_notional", 1000.0),
                     patch.object(cost_probes, "probe_symbols", return_value=["SPY"]),
                     patch.object(ledger, "active_paper_account", return_value=account),
                     patch.object(ledger, "reserve_stock_paper_order", side_effect=reserve),
                     patch.object(ledger, "dispatch_reserved_order", side_effect=dispatch)):
            stack.enter_context(item)
        db.commit()
        yield db, account


def _bar(db, close, at):
    from app.services.intraday_data import MARKET_DATA_FEED_CLASS, MARKET_DATA_PROVIDER

    price = Decimal(close)
    values = {"symbol": "SPY", "timeframe": "1m", "provider": MARKET_DATA_PROVIDER, "opened_at": at, "open": price,
              "high": price, "low": price, "close": price, "volume": 100}
    columns = {c.name: c for c in IntradayBar.__table__.columns}
    for name, column in columns.items():
        if name in values or column.nullable or column.default is not None or column.primary_key or column.server_default is not None:
            continue
        kind = column.type.python_type
        values[name] = (at if kind is datetime else MARKET_DATA_FEED_CLASS if "feed" in name else True if kind is bool
                        else {} if kind is dict else "x" if kind is str else 1)
    db.add(IntradayBar(**values))


def _fill(db, account, order, price, at):
    order.status = "filled"
    db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id=f"a{order.id}", symbol="SPY",
                          side=order.side, quantity=order.quantity, price=Decimal(price), fee=Decimal("0.01"),
                          filled_at=at, raw_payload={}))
    held = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol="SPY").one_or_none()
    if held is None:
        held = StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("0"), observed_at=at, raw_payload={})
        db.add(held)
    held.quantity = order.quantity if order.side == "buy" else Decimal("0")
    db.commit()


def _run(db, at):
    return cost_probes.run_probe_cycle(db, now=at)


def test_a_probe_buys_holds_sells_and_records_what_the_round_trip_cost(desk):
    db, account = desk
    assert _run(db, TUESDAY)["status"] == "buy_submitted"
    buy = db.query(StockPaperOrder).one()
    _fill(db, account, buy, "90.09", TUESDAY)  # 10 bps above the decision price
    assert _run(db, TUESDAY + timedelta(minutes=29))["status"] == "holding"
    assert _run(db, TUESDAY + timedelta(minutes=30))["status"] == "sell_submitted"
    sell = db.query(StockPaperOrder).filter_by(side="sell").one()
    assert _run(db, TUESDAY + timedelta(minutes=31)) == {
        "paper_only": True, "live_authorized": False, "status": "waiting_for_sell_fill", "recorded": 0}
    _fill(db, account, sell, "89.91", TUESDAY + timedelta(minutes=32))  # 10 bps below
    done = _run(db, TUESDAY + timedelta(minutes=35))
    assert done["recorded"] == 1 and done["reason"] == "today's probe already ran"
    row, = cost_probes._rows(db, cost_probes.ACTION_ROUND_TRIP)
    assert row.payload["held_minutes"] == 32.0 and row.payload["paper_only"] is True and row.payload["quantity"] == 1.0
    assert row.payload["round_trip_bps"] == pytest.approx(20 + 0.02 / 90.09 * 10_000, abs=0.01)
    assert row.payload["price_move_bps"] == pytest.approx((89.91 / 90.09 - 1) * 10_000, abs=0.01)
    assert _run(db, TUESDAY + timedelta(minutes=40))["recorded"] == 0  # once only


def test_a_probe_is_sold_by_half_past_three_however_short_the_hold(desk):
    db, account = desk
    _run(db, TUESDAY)
    late = TUESDAY.replace(hour=19, minute=30)  # 15:30 ET
    _fill(db, account, db.query(StockPaperOrder).one(), "90", late - timedelta(minutes=5))
    assert _run(db, late - timedelta(minutes=1))["status"] == "holding"
    assert _run(db, late)["status"] == "sell_submitted"


def test_pause_strategies_stops_a_new_probe_and_still_sells_an_open_one(desk):
    from app.services.safety_controls import pause_all_strategies, resume_candidate_strategies

    db, account = desk
    pause_all_strategies(db)
    assert _run(db, TUESDAY)["reason"] == "strategies are paused" and not db.query(StockPaperOrder).count()
    resume_candidate_strategies(db)
    assert _run(db, TUESDAY)["status"] == "buy_submitted"
    _fill(db, account, db.query(StockPaperOrder).one(), "90", TUESDAY)
    pause_all_strategies(db)
    assert _run(db, TUESDAY + timedelta(minutes=30))["status"] == "sell_submitted"


def _skips(db, at=TUESDAY):
    result = _run(db, at)
    assert result["status"] == "skipped", result
    return result.get("skipped") or result["reason"]


def test_a_held_symbol_or_an_open_order_in_it_stops_the_probe(desk):
    db, account = desk
    db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"), observed_at=TUESDAY, raw_payload={}))
    db.commit()
    assert _skips(db) == [{"symbol": "SPY", "reason": "symbol is held"}]
    db.query(StockPaperPosition).delete()
    db.add(StockPaperOrder(account_id=account.id, client_order_id="o", symbol="SPY", side="buy", quantity=Decimal("1"),
                           status="accepted", source="manual_close", created_at=TUESDAY))
    db.commit()
    assert _skips(db) == [{"symbol": "SPY", "reason": "symbol has an open order"}]


def test_a_probe_costs_no_more_than_its_limit_and_needs_a_price(desk):
    db, _ = desk
    with patch.object(settings, "cost_probe_quantity", 2), patch.object(settings, "cost_probe_max_notional", 179.0):
        assert "more than $179" in _skips(db)[0]["reason"]
    db.query(IntradayBar).delete()
    db.commit()
    assert _skips(db) == [{"symbol": "SPY", "reason": "no 1-minute reference bar"}]
    _bar(db, "90", TUESDAY - timedelta(minutes=1))
    with patch.object(settings, "cost_probe_quantity", 2), patch.object(settings, "cost_probe_max_notional", 180.0):
        assert _run(db, TUESDAY)["status"] == "buy_submitted"  # exactly at the limit is allowed


def test_two_position_slots_must_stay_free(desk):
    db, account = desk
    for symbol in ("AAA", "BBB"):
        db.add(StockPaperPosition(account_id=account.id, symbol=symbol, quantity=Decimal("1"), observed_at=TUESDAY, raw_payload={}))
    db.add(StockPaperPosition(account_id=account.id, symbol="GONE", quantity=Decimal("0"), observed_at=TUESDAY, raw_payload={}))
    db.add(StockPaperOrder(account_id=account.id, client_order_id="s", symbol="AAA", side="sell", quantity=Decimal("1"),
                           status="accepted", source="manual_close", created_at=TUESDAY))
    db.commit()
    db.add(StockPaperOrder(account_id=account.id, client_order_id="b", symbol="CCC", side="buy", quantity=Decimal("1"),
                           status="accepted", source="manual_close", created_at=TUESDAY))
    db.commit()
    assert _skips(db).startswith("3 of 4 open-position slots")
    db.query(StockPaperOrder).filter_by(symbol="CCC").delete()
    db.commit()
    assert _run(db, TUESDAY)["status"] == "buy_submitted"


def _ran(db, at, number):
    """A finished probe of an earlier tick."""
    order = StockPaperOrder(account_id=1, client_order_id=f"old{number}", symbol="QQQ", side="buy", quantity=Decimal("1"),
                            status="cancelled", source=ledger.PROBE_SOURCE, created_at=at)
    db.add(order)
    db.flush()
    cost_probes._audit(db, cost_probes.ACTION_BUY, {
        "buy_key": f"k{number}", "sell_key": f"s{number}", "buy_order_id": order.id, "symbol": "QQQ",
        "session": at.astimezone(cost_probes.ET).date().isoformat(), "started_at": at.isoformat()}, "earlier probe")
    db.commit()


def test_the_weekly_plan_counts_this_week_from_monday_and_not_last_week(desk):
    db, _ = desk
    with patch.object(settings, "cost_probe_per_week", 2):  # planned for Monday and Wednesday
        _ran(db, MONDAY - timedelta(days=3), 1)
        _ran(db, datetime(2026, 10, 26, 4, 0, tzinfo=UTC), 2)  # Monday 00:00 ET exactly
        assert _skips(db) == "next probe is planned from weekday 2"
        _ran(db, MONDAY, 3)
        assert _skips(db) == "2 probes this week (target 2)"


def test_a_probe_runs_on_its_planned_day(desk):
    db, _ = desk
    with patch.object(settings, "cost_probe_per_week", 2):
        _ran(db, MONDAY, 1)
        assert _run(db, TUESDAY + timedelta(days=1))["status"] == "buy_submitted"


def test_an_unknown_or_unreconciled_account_runs_no_probe(desk):
    db, account = desk
    account.status = "halted"
    db.commit()
    assert _skips(db) == "paper account is not reconciled"
    with patch.object(ledger, "active_paper_account", return_value=None):
        assert _skips(db) == "paper account is not reconciled"


@pytest.mark.parametrize("hour,minute,status", [(10, 59, "buy_submitted"), (11, 0, "skipped"), (12, 45, "skipped")])
def test_no_probe_is_bought_when_an_early_close_leaves_no_time_to_sell_it(desk, hour, minute, status):
    """24 December 2026 closes at 13:00, and the next session is four days later."""
    db, _account = desk
    at = datetime(2026, 12, 24, hour + 5, minute, tzinfo=TUESDAY.tzinfo)
    _bar(db, "90", at - timedelta(minutes=1))
    db.commit()
    assert _run(db, at)["status"] == status
