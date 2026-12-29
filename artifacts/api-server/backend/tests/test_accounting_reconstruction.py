"""The paper account rebuilt from broker activities, set against the app's own records."""
import inspect
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.core.security import required_role
from app.db.base import Base
from app.models import (AuditLog, MarketPrice, StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot,
                        StockPaperFill, StockPaperPosition)
from app.services import accounting_reconstruction as books
from app.services.target_weight_book import DISTRIBUTION_ACTION, EVENT

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 22, 0, tzinfo=UTC)


def at(day: int, hour: int = 21) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        books._CACHE.clear()
        yield session


def account(db, *, cash="99230.00", equity="100330.00"):
    row = StockPaperAccount(broker="alpaca_paper", broker_account_id="acct", currency="USD", cash=Decimal(cash),
                            buying_power=Decimal(cash), equity=Decimal(equity), last_equity=Decimal(equity), status="reconciled",
                            costs_known=True, accounting_verified=True, reconciliation_required=False, unexplained_residual=False,
                            raw_payload={})
    db.add(row)
    db.flush()
    return row


def fill(db, acct, n, day, side, qty, price, *, hour=15, store=True):
    raw = {"id": f"f{n}", "activity_type": "FILL", "transaction_time": at(day, hour).isoformat(), "qty": str(qty),
           "price": str(price), "symbol": "AAPL", "order_id": f"o{n}", "side": side}
    db.add(StockPaperBrokerActivity(account_id=acct.id, broker_activity_id=f"f{n}", activity_type="FILL", occurred_at=at(day, hour),
                                    raw_payload=raw))
    if store:
        db.add(StockPaperFill(account_id=acct.id, broker_activity_id=f"f{n}", symbol="AAPL", side=side, quantity=Decimal(str(qty)),
                              price=Decimal(str(price)), cost_known=True, filled_at=at(day, hour), raw_payload={}))


def cash_activity(db, acct, n, day, kind, amount, symbol=None):
    raw = {"id": f"c{n}", "activity_type": kind, "date": date(2026, 12, day).isoformat(), "net_amount": str(amount)}
    if symbol:
        raw["symbol"] = symbol
    db.add(StockPaperBrokerActivity(account_id=acct.id, broker_activity_id=f"c{n}", activity_type=kind, occurred_at=at(day, 5),
                                    raw_payload=raw))


def snapshot(db, acct, day, cash, equity, hour=21):
    db.add(StockPaperEquitySnapshot(account_id=acct.id, cash=Decimal(str(cash)), equity=Decimal(str(equity)),
                                    buying_power=Decimal(str(cash)), observed_at=at(day, hour), raw_payload={}))


def clean_books(db):
    """$100,000; buy 20 at 100 on the 2nd, sell 10 at 110 on the 4th, $30 dividend on the 8th; 10 shares left at 120."""
    acct = account(db)
    for day, close in ((1, 100), (2, 101), (3, 105), (4, 110), (7, 112), (8, 115), (9, 118), (10, 120)):
        db.add(MarketPrice(symbol="AAPL", price_date=date(2026, 12, day), open=Decimal(close), high=Decimal(close),
                           low=Decimal(close), close=Decimal(close), volume=1, source="test"))
    snapshot(db, acct, 1, 100000, 100000)
    fill(db, acct, 1, 2, "buy", 20, 100)
    snapshot(db, acct, 2, 98000, 100020)
    snapshot(db, acct, 3, 98000, 100100, hour=15)       # an earlier snapshot the same day is not the day's last
    snapshot(db, acct, 3, 98000, 100100)
    fill(db, acct, 2, 4, "sell", 10, 110)
    snapshot(db, acct, 4, 99100, 100200)
    cash_activity(db, acct, 1, 8, "DIV", "30.00", "AAPL")
    snapshot(db, acct, 8, 99130, 100280)
    snapshot(db, acct, 10, 99130, 100330)
    db.add(StockPaperPosition(account_id=acct.id, symbol="AAPL", quantity=Decimal("10"), observed_at=at(10), raw_payload={}))
    db.commit()
    return acct


def by_name(view):
    return {row["name"]: row for row in view["figures"]}


def test_clean_books_rebuild_to_the_cent_with_nothing_open(db):
    acct = clean_books(db)
    acct.cash = Decimal("99130.00")
    db.commit()
    view = books.build(db, now=NOW)
    assert view["status"] == "ok" and view["read_only"] is True
    figures = by_name(view)
    assert figures["Starting equity"]["value"] == "100000.00" and figures["Equity now"]["value"] == "100330.00"
    assert figures["Total profit"]["value"] == "330.00"
    assert figures["Realized profit"]["value"] == "100.00" and figures["Realized profit"]["confidence"] == "exact"
    assert figures["Dividends received"]["value"] == "30.00" and figures["Fees"]["value"] == "0.00"
    # 330 total = 100 realized + 30 dividends + 200 still unrealized on the 10 shares left (120 - 100)
    assert figures["Unrealized profit"]["value"] == "200.00" and figures["Unrealized profit"]["confidence"] == "by_subtraction"
    assert figures["Unrealized profit at stored closes"]["value"] == "200.00"
    assert figures["Cash now"]["value"] == "99130.00"
    assert view["summary"]["unresolved"] == 0 and view["summary"]["opening_cash_implied"] == "100000.00"
    assert view["summary"]["unrealized_check_difference"] == "0.00"
    assert view["period"]["snapshot_days"] == 6 and view["period"]["activities"] == 3
    newest = view["daily"][0]
    assert newest == {"day": "2026-12-10", "broker_cash": "99130.00", "rebuilt_cash": "99130.00", "cash_difference": "0.00",
                      "broker_equity": "100330.00", "rebuilt_equity": "100330.00", "equity_difference": "0.00"}


def test_cash_no_activity_explains_is_dated_to_its_first_day(db):
    acct = clean_books(db)
    # from the 8th the broker's cash is $12.50 higher than the activities add up to
    for row in db.execute(select(StockPaperEquitySnapshot).where(StockPaperEquitySnapshot.observed_at >= at(8, 0))).scalars():
        row.cash += Decimal("12.50")
    acct.cash = Decimal("99142.50")
    db.commit()
    view = books.build(db, now=NOW)
    items = [d for d in view["discrepancies"] if d["kind"] == "cash"]
    assert len(items) == 2
    step = items[0]
    assert step["first_date"] == "2026-12-08" and step["amount"] == "12.50" and step["status"] == "unresolved"
    assert step["share_of_starting_equity_pct"] == 0.0125
    assert "no stored broker activity" in step["what"]
    assert "99142.50" in items[1]["what"] and "99130.00" in items[1]["what"]
    assert view["summary"]["unresolved"] == 2 and view["summary"]["first_unresolved_date"] == "2026-12-08"


def test_share_and_fill_differences_are_listed(db):
    acct = clean_books(db)
    acct.cash = Decimal("99130.00")
    db.execute(StockPaperPosition.__table__.update().values(quantity=Decimal("12")))
    fill(db, acct, 9, 9, "buy", 1, 118, store=False)      # at the broker, never stored as a fill by the app
    db.add(StockPaperFill(account_id=acct.id, broker_activity_id="ghost", symbol="AAPL", side="buy", quantity=Decimal("1"),
                          price=Decimal("100"), cost_known=True, filled_at=at(3), raw_payload={}))
    db.commit()
    kinds = {}
    for item in books.build(db, now=NOW)["discrepancies"]:
        kinds.setdefault(item["kind"], []).append(item)
    assert "the app holds 12 shares, the broker's activities add up to 11" in kinds["position"][0]["what"]
    whats = " | ".join(item["what"] for item in kinds["fill"])
    assert "1 broker fill(s) have no row in the app's fill table" in whats
    assert "1 fill(s) in the app have no stored broker activity" in whats
    assert {item["first_date"] for item in kinds["fill"]} == {"2026-12-09", "2026-12-03"}


def test_unpaid_dividends_are_explained_not_an_error_and_journals_are_flagged(db):
    acct = clean_books(db)
    acct.cash = Decimal("99130.00")
    for ex_date, amount in (("2026-12-05", "20.00"), ("2026-12-09", "25.50")):
        db.add(AuditLog(event_type=EVENT, action=DISTRIBUTION_ACTION, status="accrued", message="modelled",
                        event_sha256=f"test-{ex_date}", payload={"symbol": "AAPL", "ex_date": ex_date, "amount": amount}))
    db.commit()
    view = books.build(db, now=NOW)
    dividend = [d for d in view["discrepancies"] if d["kind"] == "dividend"][0]
    # 45.50 was due, the broker paid 30.00
    assert dividend["amount"] == "15.50" and dividend["first_date"] == "2026-12-05"
    assert dividend["status"] == "explained" and dividend["confidence"] == "modelled"
    assert view["summary"]["unresolved"] == 0 and view["summary"]["explained"] == 1
    assert by_name(view)["Dividends due but not paid by the paper broker"]["value"] == "15.50"
    assert view["summary"]["profit_with_unpaid_dividends"] == "345.50"

    cash_activity(db, acct, 7, 9, "JNLC", "500.00")
    db.commit()
    journal = [d for d in books.build(db, now=NOW)["discrepancies"] if d["kind"] == "funding"][0]
    assert journal["amount"] == "500.00" and journal["first_date"] == "2026-12-09" and journal["status"] == "unresolved"


def test_an_unreadable_activity_is_named_and_nothing_is_written(db):
    acct = clean_books(db)
    acct.cash = Decimal("99130.00")
    db.add(StockPaperBrokerActivity(account_id=acct.id, broker_activity_id="odd", activity_type="SPLIT", occurred_at=at(9),
                                    raw_payload={"id": "odd", "activity_type": "SPLIT"}))
    db.commit()
    before = {table.name: db.execute(select(func.count()).select_from(table)).scalar() for table in Base.metadata.sorted_tables}
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    view = books.build(db, now=NOW)
    assert not [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert len(statements) <= 16 and not db.new and not db.dirty
    after = {table.name: db.execute(select(func.count()).select_from(table)).scalar() for table in Base.metadata.sorted_tables}
    assert before == after
    odd = [d for d in view["discrepancies"] if d["kind"] == "activity"][0]
    assert "odd" in odd["what"] and "SPLIT" in odd["what"] and odd["first_date"] == "2026-12-09"
    assert view["period"]["activities_unread"] == 1
    source = inspect.getsource(books)
    for word in ("db.add", "db.commit", "db.delete", "db.flush", ".cash =", ".equity ="):
        assert word not in source


def test_empty_failure_cache_and_role(db, monkeypatch):
    assert books.build(db, now=NOW)["status"] == "no account"
    account(db)
    db.commit()
    assert books.build(db, now=NOW)["status"] == "no snapshots"

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(books, "build", broken)
    view = books.reconstruction_view(db)
    assert view["status"] == "unavailable" and "RuntimeError" in view["reason"]
    assert required_role("GET", "/stock-paper/accounting-reconstruction") == "viewer"


def test_cents_that_come_and_go_without_a_record_are_dated_and_not_called_missing(db):
    """Seen on production: a cent from 28 November to 14 December, then gone.  A missing activity would have stayed."""
    acct = clean_books(db)
    acct.cash, acct.accounting_verified = Decimal("99130.00"), False
    for row in db.execute(select(StockPaperEquitySnapshot)).scalars():
        if row.observed_at.day in (3, 4):
            row.cash += Decimal("0.01")
    db.commit()
    view = books.build(db, now=NOW)
    cash = [d for d in view["discrepancies"] if d["kind"] == "cash"]
    assert len(cash) == 1 and cash[0]["status"] == "explained" and cash[0]["amount"] == "0.01"
    assert cash[0]["first_date"] == "2026-12-03"
    assert "between 2026-12-03 and 2026-12-04" in cash[0]["what"] and "since 2026-12-08" in cash[0]["what"]
    assert view["summary"]["unresolved"] == 0
    # reconciled is the account's own state, not the stricter "all costs verified" flag
    assert view["account"]["reconciled_by_the_app"] is True
    # the same cent still there at the latest snapshot is a missing record
    for row in db.execute(select(StockPaperEquitySnapshot)).scalars():
        if row.observed_at.day in (8, 10):
            row.cash += Decimal("0.01")
    acct.cash = Decimal("99130.01")
    db.commit()
    view = books.build(db, now=NOW)
    cash = [d for d in view["discrepancies"] if d["kind"] == "cash" and "Broker cash moved" in d["what"]]
    assert len(cash) == 1 and cash[0]["status"] == "unresolved" and cash[0]["first_date"] == "2026-12-03"
