"""Headline: the whole paper account against the same money left in the index."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.db.base import Base
from app.models import MarketPrice, StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot
from app.services.headline_return import headline_return

UTC = timezone.utc
START = datetime(2026, 9, 11, 15, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def account(db, equity="99192"):
    row = StockPaperAccount(broker="alpaca_paper", broker_account_id="headline", cash=Decimal("9000"),
                            buying_power=Decimal("9000"), equity=Decimal(equity), status="reconciled",
                            reconciliation_required=False, raw_payload={})
    db.add(row)
    db.flush()
    db.add(StockPaperEquitySnapshot(account_id=row.id, cash=Decimal("100000"), equity=Decimal("100000"),
                                    buying_power=Decimal("100000"), observed_at=START, raw_payload={}))
    # A later snapshot must not be taken for the start.
    db.add(StockPaperEquitySnapshot(account_id=row.id, cash=Decimal("5"), equity=Decimal("101000"),
                                    buying_power=Decimal("5"), observed_at=datetime(2026, 10, 1, 15, 0, tzinfo=UTC),
                                    raw_payload={}))
    db.commit()
    return row


def close(db, day, value, adjusted=None, symbol="VOO"):
    db.add(MarketPrice(symbol=symbol, price_date=day, close=Decimal(value), source="test",
                       adjusted_close=Decimal(adjusted) if adjusted else None))
    db.commit()


def test_account_loss_is_set_against_the_index_gain_on_the_same_money(db):
    row = account(db)
    close(db, date(2026, 9, 10), "500", "500")
    close(db, date(2026, 9, 11), "505", "505")
    close(db, date(2026, 12, 4), "520", "530")
    close(db, date(2026, 12, 7), "525", "535.35")
    out = headline_return(db, row, now=NOW)
    assert out["status"] == "ok" and out["days"] == 87
    assert (out["profit"], out["return_pct"]) == ("-808.00", -0.808)
    # From the 09-11 close (the last on or before the start) to the latest close, dividends included.
    bench = out["benchmark"]
    assert (bench["from_date"], bench["to_date"], bench["includes_dividends"]) == ("2026-09-11", "2026-12-07", True)
    assert (bench["return_pct"], bench["profit"]) == (6.0099, "6009.90")
    assert out["versus_benchmark"] == {"profit": "-6817.90", "return_pct_points": -6.8179, "ahead": False}


def test_plain_closes_are_used_and_named_when_an_adjusted_close_is_missing(db):
    row = account(db, equity="103000")
    close(db, date(2026, 9, 11), "500")
    close(db, date(2026, 12, 7), "510", "512")
    out = headline_return(db, row, now=NOW)
    assert out["benchmark"]["includes_dividends"] is False and out["benchmark"]["return_pct"] == 2.0
    assert "price only" in out["benchmark"]["basis"]
    assert out["versus_benchmark"]["ahead"] is True and out["versus_benchmark"]["profit"] == "1000.00"


def test_money_paid_in_after_the_start_is_not_counted_as_profit(db):
    row = account(db, equity="106000")
    for identifier, day, amount in (("early", "2026-09-10", "100000"), ("topup", "2026-10-15", "5000")):
        db.add(StockPaperBrokerActivity(
            account_id=row.id, broker_activity_id=identifier, activity_type="CSD",
            raw_payload={"id": identifier, "activity_type": "CSD", "date": day, "net_amount": amount},
            normalized_payload={"id": identifier, "type": "CSD", "effective_date": day, "gross_cash_delta": amount}))
    db.commit()
    out = headline_return(db, row, now=NOW)
    assert (out["net_funding"], out["profit"], out["return_pct"]) == ("5000.00", "1000.00", 1.0)
    # No index bars: the account side still stands and the index side says why it is missing.
    assert out["benchmark"]["status"] == "unavailable" and out["versus_benchmark"] is None


def test_an_unclassified_cash_journal_withholds_the_number(db):
    row = account(db)
    db.add(StockPaperBrokerActivity(
        account_id=row.id, broker_activity_id="j1", activity_type="JNLC", raw_payload={},
        normalized_payload={"id": "j1", "type": "JNLC", "effective_date": "2026-11-01", "gross_cash_delta": "250"}))
    db.commit()
    out = headline_return(db, row, now=NOW)
    assert out["status"] == "unavailable" and "cash journal" in out["reason"]


def test_no_account_or_no_history_is_unavailable(db):
    assert headline_return(db, None, now=NOW)["status"] == "unavailable"
    row = account(db)
    assert headline_return(db, row, now=START)["reason"] == "the account has less than a day of history"


def _modelled(db, symbol, ex_date, amount):
    from app.services.audit import write_audit_log
    from app.services.target_weight_book import DISTRIBUTION_ACTION, EVENT

    write_audit_log(db, event_type=EVENT, action=DISTRIBUTION_ACTION, status="accrued", message="modelled",
                    payload={"symbol": symbol, "ex_date": ex_date, "amount": amount, "modeled": True})
    db.commit()


def test_dividends_the_paper_broker_never_paid_count_in_the_comparison_only(db):
    row = account(db)
    close(db, date(2026, 9, 11), "505", "505")
    close(db, date(2026, 12, 7), "525", "535.35")
    _modelled(db, "SGOV", "2026-12-01", "170.6712")
    _modelled(db, "SGOV", "2026-09-01", "99")  # before the account's start: not counted
    out = headline_return(db, row, now=NOW)
    # The account's own profit is still the broker's equity.
    assert out["profit"] == "-808.00"
    unpaid = out["unpaid_distributions"]
    assert (unpaid["amount"], unpaid["entries"], unpaid["symbols"]) == ("170.67", 1, ["SGOV"])
    assert unpaid["profit_with_distributions"] == "-637.33"
    assert out["versus_benchmark"] == {"profit": "-6647.23", "return_pct_points": -6.6472, "ahead": False}


def test_a_dividend_the_broker_did_pay_is_not_counted_twice(db):
    row = account(db)
    close(db, date(2026, 9, 11), "505", "505")
    close(db, date(2026, 12, 7), "525", "535.35")
    _modelled(db, "SGOV", "2026-12-01", "170.6712")
    db.add(StockPaperBrokerActivity(
        account_id=row.id, broker_activity_id="d1", activity_type="DIV",
        raw_payload={"id": "d1", "activity_type": "DIV", "date": "2026-12-04", "net_amount": "170.67", "symbol": "SGOV"},
        normalized_payload={"id": "d1", "type": "DIV", "effective_date": "2026-12-04", "gross_cash_delta": "170.67"}))
    db.commit()
    out = headline_return(db, row, now=NOW)
    assert "unpaid_distributions" not in out
    assert out["versus_benchmark"]["profit"] == "-6817.90"
