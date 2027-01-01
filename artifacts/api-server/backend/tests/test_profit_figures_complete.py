"""The profit figures the owner judges the bot by: nothing left out, and compared with the same money at the same time."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import (
    MarketPrice,
    StockPaperAccount,
    StockPaperBrokerActivity,
    StockPaperEquitySnapshot,
    StockPaperPosition,
)
from app.models.loss_feedback import StockTradeAttribution
from app.services.audit import write_audit_log
from app.services.headline_return import account_change, headline_return
from app.services.learning_scoreboard import totals
from app.services.paper_trade_scorecard import (
    render_markdown,
    same_days_in_benchmark,
    slow_book_line,
)
from app.services.weekly_report import _account_sentence, _slow_book_section, build_weekly_report

NOW = datetime(2026, 12, 24, 22, 0, tzinfo=UTC)


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr("app.services.stock_paper_ledger.active_paper_broker_name", lambda: "alpaca_paper")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


# ------------------------------------------------------------- the slow book's dividends

def _day(db, session, pnl, ret, *, distributions=0.0, symbols=None, late=None):
    write_audit_log(db, event_type="target_weight_book", entity_type="target_weight_book", action="sleeve_daily_pnl",
                    status="recorded", message="pnl", payload={
                        "session": session, "symbols": symbols or {"SGOV": {"distribution": "0"}},
                        "book": {"pnl": pnl, "return": ret, "value": 50_000.0, "distributions": distributions},
                        "late_distributions": late or []})
    db.flush()


def _dividend(db, ex_date, amount, symbol="SGOV"):
    row = write_audit_log(db, event_type="target_weight_book", entity_type="target_weight_book",
                          action="distribution_accrual", status="accrued", message="dividend",
                          payload={"symbol": symbol, "ex_date": ex_date, "amount": str(amount)})
    db.flush()
    return row.id


def _line(db, start=datetime(2026, 11, 1, tzinfo=UTC)):
    return slow_book_line(db, window_start=start, now=NOW)


def test_a_dividend_no_daily_row_ever_booked_is_still_part_of_the_slow_books_profit(db):
    _day(db, "2026-11-30", 50.0, 0.001)
    _day(db, "2026-12-01", -170.0, -0.0034)  # the fund's price fell by the dividend that day
    _dividend(db, "2026-12-01", "170.6712")  # published that evening, after the row was written
    _day(db, "2026-12-02", 10.0, 0.0002)
    out = _line(db)["since_start"]
    assert (out["pnl"], out["distributions"]) == (60.67, 170.67)
    # On 1 December 170.00 was 0.34% of the money, so 170.6712 is 0.341342% of it.
    assert out["return"] == pytest.approx(1.001 * (1 - 0.0034 + 0.00341342) * 1.0002 - 1, abs=1e-6)
    # It belongs to its own day, not to every later window.
    assert _line(db, datetime(2026, 12, 2, 15, tzinfo=UTC))["window"]["distributions"] == 0.0


def test_a_dividend_a_daily_row_already_contains_is_not_counted_again(db):
    _dividend(db, "2026-12-18", "247.09")
    _day(db, "2026-12-18", 80.0, 0.0016, distributions=247.09, symbols={"SGOV": {"distribution": "247.09"}})
    late = _dividend(db, "2026-12-21", "56.86", "VOO")
    _day(db, "2026-12-21", -60.0, -0.0012, symbols={"VOO": {"distribution": "0"}})
    _day(db, "2026-12-22", 66.86, 0.0013, distributions=56.86, late=[{"distribution_audit_id": late}])
    _dividend(db, "2026-12-23", "9.99")
    _day(db, "2026-12-23", 1.0, 0.0001, symbols={"SGOV": {"distribution": "0", "dividend_adjusted": True}})
    out = _line(db)["since_start"]
    assert (out["pnl"], out["distributions"]) == (87.86, 303.95)


def test_a_dividend_on_a_flat_day_moves_the_return_by_its_share_of_the_book(db):
    _day(db, "2026-12-01", 0.0, 0.0)
    _dividend(db, "2026-12-01", "50")
    _dividend(db, "2026-12-29", "99")  # its day has no row yet
    assert _line(db)["since_start"] == {"sessions": 1, "pnl": 50.0, "return": 0.001, "distributions": 50.0}


def test_a_week_back_from_friday_evening_does_not_hold_last_friday_as_well(db):
    """The Friday report set six days of the slow book beside five days of the account."""
    for day in ("04", "07", "08", "09", "10", "11"):
        _day(db, f"2026-12-{day}", 10.0, 0.001)
    evening = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)
    assert _line(db, evening)["window"]["sessions"] == 5
    assert _line(db, evening - timedelta(hours=5))["window"]["sessions"] == 6  # that Friday's session still ran
    assert _line(db, evening + timedelta(days=1))["window"]["sessions"] == 5  # a Saturday


# ------------------------------------------------------------- the same money in the index

def _attribution(db, key, move, *, revision=1, closed=NOW, net=None, gross=-0.02, detail=None):
    row = StockTradeAttribution(
        source="exploration_round_trip", source_key=f"round_trip:{key}", revision=revision,
        attribution_sha256=f"{key}-{revision}", strategy_type="s", symbol="AAPL", opened_at=closed - timedelta(days=3),
        closed_at=closed, exit_cause="indicator", gross_return=Decimal(str(gross)),
        net_return=None, net_pnl=None if net is None else Decimal(str(net)), costs_known=net is not None,
        is_loss=gross <= 0, detail=(detail or {}) | {"diagnosis": {"benchmark_return": move}})
    db.add(row)
    db.flush()
    return row


def _trade(key, quantity, price, pnl, exited=NOW):
    return {"entry_order_id": key, "quantity": quantity, "entry_price": price, "net_pnl": pnl,
            "exited_at": exited.isoformat()}


def test_the_index_gets_each_trades_own_money_for_each_trades_own_days(db):
    _attribution(db, 1, 0.5)
    _attribution(db, 1, -0.01, revision=2)  # the newest revision is the one that counts
    _attribution(db, 2, 0.02, closed=NOW - timedelta(days=40))
    _attribution(db, 3, None)
    out = same_days_in_benchmark(db, [_trade(1, 10, 100.0, -20.0), _trade(2, 3, 50.0, 6.0, NOW - timedelta(days=40)),
                                      _trade(3, 1, 10.0, -1.0), _trade(4, 1, 10.0, -2.0), _trade(None, 1, 10.0, -4.0)])
    # 1,000 dollars lost 1% and 150 dollars gained 2%; the three without a market price are on neither side.
    assert (out["benchmark_pnl"], out["bot_pnl"]) == (-7.0, -14.0)
    assert (out["trades"], out["trades_without_a_price"]) == (2, 3)
    assert same_days_in_benchmark(db, [])["benchmark_pnl"] is None


def test_the_text_report_no_longer_sets_a_few_trades_against_a_whole_account_in_the_index(db):
    from app.services.paper_trade_scorecard import build_scorecard
    from tests.test_paper_trade_scorecard import NOW as FIXTURE_NOW
    from tests.test_paper_trade_scorecard import RoundTripTests

    case = RoundTripTests("test_aggregates_goal_benchmark_and_open_marks")
    case.setUp()
    try:
        case.build_book()
        first = build_scorecard(case.db, days=30, now=FIXTURE_NOW, account_id=case.account.id)["trades"]
        aapl = next(trade for trade in first if trade["symbol"] == "AAPL")
        _attribution(case.db, aapl["entry_order_id"], 0.01, closed=FIXTURE_NOW - timedelta(days=1))
        card = build_scorecard(case.db, days=30, now=FIXTURE_NOW, account_id=case.account.id)
    finally:
        case.tearDown()
    text = render_markdown(card)
    assert "SPY for the same days: $10.00; the trades made $29.80 (1 trades compared)" in text
    assert "excess" not in text and "with the whole account in it" in text
    assert card["open_mark_to_market"]["strategy_trades"] == {
        "positions": 1, "unrealized_pnl": 20.0, "unmarked_positions": 0}


# ------------------------------------------------------------- learning page, weekly report, overview

def test_the_learning_page_shows_dollars_although_the_broker_reports_no_costs(db):
    size = {"quantity": 4, "slippage": {"entry_price": 250.0}}
    rows = [_attribution(db, 1, 0.0, gross=-0.02, detail=size), _attribution(db, 2, 0.0, gross=0.03, detail=size),
            _attribution(db, 3, 0.0, net=-1.5)]
    out = totals(rows)
    assert (out["net_pnl"], out["costs_unknown"]) == (8.5, 2)  # -20 + 30 - 1.50
    assert totals([_attribution(db, 4, 0.0)])["net_pnl"] is None  # size unknown: no invented figure


def _account(db, equity="99600"):
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="p", cash=Decimal(5000),
                                buying_power=Decimal(5000), equity=Decimal(equity), status="reconciled",
                                reconciliation_required=False, raw_payload={}, last_reconciled_at=NOW)
    db.add(account)
    db.flush()
    return account


def _reading(db, account, when, equity):
    db.add(StockPaperEquitySnapshot(account_id=account.id, cash=Decimal(5000), equity=Decimal(equity),
                                    buying_power=Decimal(5000), observed_at=when, raw_payload={}))
    db.flush()


def test_the_week_of_the_whole_account_leaves_out_deposits_and_names_unpaid_dividends(db):
    account = _account(db)
    for days, equity in ((9, "99000"), (8, "99700"), (4, "99500"), (1, "100590")):
        _reading(db, account, NOW - timedelta(days=days), equity)
    _reading(db, account, NOW + timedelta(days=3), "5")  # after the week the report is about
    db.add(StockPaperBrokerActivity(account_id=account.id, broker_activity_id="d", activity_type="CSD",
                                    normalized_payload={"effective_date": "2026-12-21", "gross_cash_delta": "1000"},
                                    raw_payload={}))
    _dividend(db, "2026-12-10", "500")
    _dividend(db, "2026-12-18", "247.09")
    _dividend(db, "2026-12-28", "900")
    out = account_change(db, NOW - timedelta(days=7), NOW)
    assert (out["change"], out["equity"], out["unpaid_dividends"]) == (-110.0, 100590.0, 247.09)
    assert _account_sentence(out) == ("The whole account this week: -$110.00, and $247.09 of dividends the paper "
                                      "broker did not pay. ")
    assert build_weekly_report(db, now=NOW)["account"] == out


def test_the_week_of_the_account_is_unknown_without_two_readings(db):
    assert account_change(db, NOW - timedelta(days=7), NOW) is None
    account = _account(db)
    _reading(db, account, NOW - timedelta(days=2), "100000")
    assert account_change(db, NOW - timedelta(days=7), NOW) is None
    _reading(db, account, NOW - timedelta(days=1), "100050")  # an account younger than a week
    assert account_change(db, NOW - timedelta(days=7), NOW)["change"] == 50.0
    assert _account_sentence(None) == ""


def test_the_weekly_report_carries_the_slow_book_apart(db):
    week = {"books": {"slow_book": {"status": "available", "window": {"pnl": 40.1}}}}
    total = {"books": {"slow_book": {"status": "available", "value": 93660.39, "first_session": "2026-11-10",
                                     "since_start": {"pnl": 566.97}}}}
    assert _slow_book_section(week, total) == {"value": 93660.39, "first_session": "2026-11-10",
                                               "this_week": {"pnl": 40.1}, "since_start": {"pnl": 566.97}}
    assert _slow_book_section({}, total) is None


def test_the_overview_says_how_much_of_the_account_is_in_stocks(db):
    account = _account(db, "100000")
    _reading(db, account, datetime(2026, 9, 11, 15, tzinfo=UTC), "100000")
    for day, close in ((date(2026, 9, 11), 500), (date(2026, 12, 24), 480)):
        db.add(MarketPrice(symbol="VOO", price_date=day, close=Decimal(close), source="t"))
    for symbol, quantity, price in (("SGOV", 750, 100), ("VOO", 30, 500), ("AAPL", 20, 200)):
        db.add(StockPaperPosition(account_id=account.id, symbol=symbol, quantity=Decimal(quantity),
                                  average_entry_price=Decimal(price), current_price=Decimal(price), observed_at=NOW,
                                  raw_payload={}))
    db.flush()
    out = headline_return(db, account, now=NOW)["invested"]
    assert (out["stocks_pct"], out["bills_pct"]) == (19.0, 75.0)
    assert out["note"].startswith("Now 19% of the account is in stocks and 75% in treasury bills")
    db.query(StockPaperPosition).filter_by(symbol="VOO").one().quantity = Decimal(150)
    db.flush()
    assert headline_return(db, account, now=NOW)["invested"]["note"] is None  # mostly in stocks: nothing to explain
    db.query(StockPaperPosition).filter_by(symbol="VOO").one().current_price = None
    db.flush()
    assert "invested" not in headline_return(db, account, now=NOW)
