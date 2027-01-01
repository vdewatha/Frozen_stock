"""The Overview adds up a whole session instead of showing its last minute."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.db.base import Base
from app.models import (
    AuditLog,
    StockPaperAccount,
    StockPaperBrokerActivity,
    StockPaperEquitySnapshot,
    StockPaperFill,
    StockPaperOrder,
    Strategy,
)
from app.services import paper_day_summary as summary
from app.services.stock_paper_autotrader import _record_buy_outcomes

UTC = timezone.utc
OPEN = datetime(2026, 12, 30, 14, 30, tzinfo=UTC)
EVENING = datetime(2026, 12, 31, 0, 15, tzinfo=UTC)
MODEL = "model_predictive_long"


@pytest.fixture
def book():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        account = StockPaperAccount(broker="alpaca_paper", broker_account_id="day", cash=Decimal(1), buying_power=Decimal(1),
                                    equity=Decimal(1), status="reconciled", raw_payload={})
        strategy = Strategy(name="Model Predictive Long", strategy_type=MODEL, parameters={}, current_status="paper_trading_active")
        db.add_all([account, strategy])
        db.commit()
        yield db, account, strategy
    engine.dispose()


def outcomes(db, at, *rows):
    """One cycle's BUYs as the trader records them: ``(symbol, status, reason, code)``."""
    _record_buy_outcomes(db, [{"symbol": symbol, "strategy": MODEL, "signal_action": "BUY", "status": status,
                               "reason": reason, "reason_code": code} for symbol, status, reason, code in rows], at)
    row = db.query(AuditLog).order_by(AuditLog.id.desc()).first()
    row.created_at = at.replace(tzinfo=None)
    db.commit()


CLOSING = "entry protection time_of_day: no new entries in the last 10 minutes before the regular-session close (16:00 ET)"
CAP = "entry protection exploration_date_cap: model_predictive_long already took 3 exploration entries this session"
HELD = "strategy already holds or is buying this symbol; no pyramiding on a persistent signal"


def a_day(db):
    outcomes(db, OPEN, *[(s, "skipped", "entry protection time_of_day: early", "time_of_day") for s in ("AAPL", "KO", "XOM")])
    outcomes(db, OPEN + timedelta(minutes=15), ("AAPL", "skipped", CAP, "exploration_date_cap"), ("KO", "submitted", None, None),
             ("MSFT", "skipped", HELD, "no_pyramiding"), ("HD", "observed", "shadow strategy: signal recorded, no capital", "shadow"))
    outcomes(db, OPEN + timedelta(minutes=380), ("AAPL", "skipped", CLOSING, "time_of_day"), ("KO", "skipped", HELD, "no_pyramiding"),
             ("MSFT", "skipped", CLOSING, "time_of_day"), ("GS", "skipped", CLOSING, "time_of_day"))


def test_each_buy_counts_once_under_the_reason_that_decided_it(book):
    db, account, _ = book
    a_day(db)
    buys = summary.day_summary(db, account, {}, EVENING)["buys"]
    assert buys["sent"] == ["KO"]  # later "already held" rows do not undo the purchase
    assert buys["already_held"] == ["MSFT"]
    assert buys["research_only"] == 1
    # AAPL was refused by the daily limit; the closing rule repeated at 15:50 is not the reason.
    assert {row["code"]: row["symbols"] for row in buys["skipped_by_reason"]} == {
        "time_of_day": ["GS", "XOM"], "exploration_date_cap": ["AAPL"]}
    assert buys["skipped"] == 3
    assert buys["skipped_by_reason"][1]["label"] == "daily limit on new positions reached"


def test_a_failed_dispatch_never_shows_the_provider_text(book):
    db, account, _ = book
    outcomes(db, OPEN, ("AAPL", "failed", "secret provider payload", None))
    result = summary.day_summary(db, account, {}, EVENING)
    assert result["buys"]["skipped_by_reason"] == [{"code": "failed", "label": "order failed", "symbols": ["AAPL"]}]
    assert "secret" not in str(result)


def test_a_refresh_reads_only_new_rows_and_a_new_session_starts_empty(book):
    db, account, _ = book
    a_day(db)
    first = summary.day_summary(db, account, {}, EVENING)
    seen = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "audit_logs" in statement:
            seen.append(cursor.connection.execute(statement, parameters).fetchall())
    event.listen(db.bind, "before_cursor_execute", capture)
    try:
        assert summary.day_summary(db, account, {}, EVENING) == first
        assert seen == [[]]
    finally:
        event.remove(db.bind, "before_cursor_execute", capture)
    outcomes(db, OPEN + timedelta(minutes=385), ("XOM", "submitted", None, None))
    assert summary.day_summary(db, account, {}, EVENING)["buys"]["sent"] == ["KO", "XOM"]
    next_day = summary.day_summary(db, account, {}, OPEN + timedelta(days=1, minutes=5))
    assert next_day["session"] == "2026-12-31" and next_day["buys"]["sent"] == []


def test_before_the_open_and_at_the_weekend_the_last_session_is_named(book):
    db, account, _ = book
    a_day(db)
    early = summary.day_summary(db, account, {}, datetime(2026, 12, 31, 13, 0, tzinfo=UTC))
    assert (early["session"], early["is_today"]) == ("2026-12-30", False)
    assert early["buys"]["sent"] == ["KO"]
    # New Year's Day and the weekend after it are not sessions.
    assert summary.latest_session(datetime(2027, 1, 3, 17, 0, tzinfo=UTC)).isoformat() == "2026-12-31"
    assert summary.day_summary(db, None, {}, EVENING) is None


def add_order(db, account, strategy, name, symbol, side, *, at, status="filled", leg=None, fills=()):
    order = StockPaperOrder(account_id=account.id, strategy_id=strategy.id, client_order_id=name, symbol=symbol, side=side,
                            quantity=Decimal(5), status=status, source="test", leg_role=leg, created_at=at)
    db.add(order)
    db.flush()
    for index, (quantity, price, filled_at) in enumerate(fills):
        db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id=f"{name}-{index}", symbol=symbol,
                              side=side, quantity=Decimal(quantity), price=Decimal(price), filled_at=filled_at, raw_payload={}))
    db.commit()


def test_orders_and_fills_of_the_session(book):
    db, account, strategy = book
    later = OPEN + timedelta(minutes=16)
    add_order(db, account, strategy, "ko", "KO", "buy", at=OPEN + timedelta(minutes=15),
              fills=[("2", "94", later), ("3", "95", later + timedelta(minutes=1))])
    add_order(db, account, strategy, "ko-stop", "KO", "sell", at=OPEN + timedelta(minutes=15), status="held", leg="stop_loss")
    add_order(db, account, strategy, "mrk", "MRK", "buy", at=OPEN + timedelta(minutes=15), status="canceled")
    # A stop placed on an earlier day that sold today: a trade of today, not an order of today.
    add_order(db, account, strategy, "googl-stop", "GOOGL", "sell", at=OPEN - timedelta(days=5), leg="stop_loss",
              fills=[("1", "281.06", OPEN + timedelta(minutes=76))])
    add_order(db, account, strategy, "old", "SPY", "buy", at=OPEN - timedelta(days=1), fills=[("1", "700", OPEN - timedelta(days=1))])
    result = summary.day_summary(db, account, {strategy.id: strategy}, EVENING)
    assert result["orders"] == {"buy": 2, "sell": 0, "not_filled": 1}
    assert [(t["symbol"], t["side"], t["quantity"], t["price"], t["exit"]) for t in result["trades"]] == [
        ("KO", "buy", "5", "94.6000", None), ("GOOGL", "sell", "1", "281.0600", "stop_loss")]
    assert result["trades"][0]["strategy"] == "Model Predictive Long"


def test_a_cost_probe_is_named_like_on_the_rest_of_the_page(book):
    """It said "Unattributed" here and "Cost probe" under Recent activity, for the same fill."""
    db, account, _ = book
    db.add(StockPaperOrder(id=9001, account_id=account.id, client_order_id="probe", symbol="SPY", side="buy", quantity=Decimal(1),
                           status="filled", source="cost_probe", created_at=OPEN + timedelta(hours=1)))
    db.flush()
    db.add(StockPaperFill(account_id=account.id, order_id=9001, broker_activity_id="probe-fill", symbol="SPY", side="buy",
                          quantity=Decimal(1), price=Decimal(600), filled_at=OPEN + timedelta(hours=1), raw_payload={}))
    db.commit()
    assert [t["strategy"] for t in summary.day_summary(db, account, {}, EVENING)["trades"]] == ["Cost probe"]


def test_the_day_says_what_the_whole_account_gained_or_lost(book):
    db, account, _strategy = book

    def reading(at, equity):
        db.add(StockPaperEquitySnapshot(account_id=account.id, cash=Decimal(1), buying_power=Decimal(1),
                                        equity=Decimal(equity), observed_at=at, raw_payload={}))
        db.commit()

    assert summary.day_summary(db, account, {}, EVENING)["account"] is None
    reading(OPEN - timedelta(days=1), "100500")
    reading(OPEN - timedelta(hours=17), "100000")  # the evening before
    assert summary.day_summary(db, account, {}, EVENING)["account"] is None  # nothing read on the day itself yet
    reading(OPEN + timedelta(hours=1), "100200")
    reading(OPEN + timedelta(hours=7), "99940")
    reading(OPEN + timedelta(days=1), "5")  # the next day is not this one
    # Money paid in the evening before is in the first reading already; the day's own 1,000 is no gain.
    for key, day, amount in (("before", "2026-12-29", "700"), ("on", "2026-12-30", "1000")):
        db.add(StockPaperBrokerActivity(
            account_id=account.id, broker_activity_id=key, activity_type="CSD", raw_payload={},
            normalized_payload={"effective_date": day, "gross_cash_delta": amount}))
    db.commit()
    out = summary.day_summary(db, account, {}, EVENING)["account"]
    assert (out["change"], out["equity"], out["unpaid_dividends"]) == (-1060.0, 99940.0, 0.0)
    assert out["from"] == (OPEN - timedelta(hours=17)).isoformat()
