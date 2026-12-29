"""Every read the research screens and the overnight cycle make, run on real PostgreSQL.

Their own tests run on SQLite, which let through a query PostgreSQL refuses: the first production
cycle lost its market step to it.  This runs each reading once on the server the app really uses.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pandas as pd
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import (MarketPrice, ResearchLabReport, StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot,
                        StockPaperFill, StockPaperOrder, StockPaperPosition, Strategy, StrategySignal)
from app.services import accounting_reconstruction as books
from app.services import market_similarity as sim
from app.services import research_lab as lab
from app.services import research_shadow_book
from app.services import strategy_diversification as audit
from app.services import trade_lifecycle as life
from app.services.exchange_sessions import is_nyse_session
from app.services.stock_paper_ledger import active_paper_broker_name

UTC = timezone.utc
FIRST = date(2026, 9, 1)
DAYS = [FIRST + timedelta(days=i) for i in range(120) if is_nyse_session(FIRST + timedelta(days=i))][:60]
NOW = datetime(DAYS[-1].year, DAYS[-1].month, DAYS[-1].day, 23, 30, tzinfo=UTC)
SYMBOLS = ["SPY", "AAPL", "MSFT", "KO"]


def seed(db):
    for n, symbol in enumerate(SYMBOLS):
        for i, day in enumerate(DAYS):
            close = Decimal(str(100 + n * 10 + (i % 7) - (i % 3)))
            db.add(MarketPrice(symbol=symbol, price_date=day, open=close, high=close + 1, low=close - 1, close=close,
                               adjusted_close=close, volume=1_000_000, source="test"))
    strategies = [Strategy(name=name, strategy_type=name.lower(), parameters={}, current_status="shadow") for name in ("Dip", "Trend")]
    db.add_all(strategies)
    db.flush()
    for k, strategy in enumerate(strategies):
        for i, day in enumerate(DAYS):
            for symbol in SYMBOLS[1:]:
                action = "BUY" if (i + k * 2) % 4 == 0 and (symbol != "KO" or k == 0) else "HOLD"
                db.add(StrategySignal(strategy_id=strategy.id, symbol=symbol, action=action,
                                      signal_time=datetime(day.year, day.month, day.day, 14, 35), features={"rsi_14": 1}))
    account = StockPaperAccount(broker=active_paper_broker_name(), broker_account_id="acct", currency="USD", cash=Decimal("99000"),
                                buying_power=Decimal("99000"), equity=Decimal("100000"), last_equity=Decimal("100000"),
                                status="reconciled", reconciliation_required=False, raw_payload={})
    db.add(account)
    db.flush()
    bought_at = datetime(DAYS[40].year, DAYS[40].month, DAYS[40].day, 15, 0, tzinfo=UTC)
    order = StockPaperOrder(account_id=account.id, client_order_id="o1", symbol="AAPL", side="buy", quantity=Decimal("10"),
                            status="filled", source="scheduled_paper_signal", strategy_id=strategies[0].id)
    db.add(order)
    db.flush()
    db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id="f1", symbol="AAPL", side="buy",
                          quantity=Decimal("10"), price=Decimal("100"), cost_known=True, filled_at=bought_at, raw_payload={}))
    db.add(StockPaperBrokerActivity(account_id=account.id, broker_activity_id="f1", activity_type="FILL", occurred_at=bought_at,
                                    raw_payload={"id": "f1", "activity_type": "FILL", "transaction_time": bought_at.isoformat(),
                                                 "qty": "10", "price": "100", "symbol": "AAPL", "order_id": "o1", "side": "buy"}))
    for index, cash in ((39, "100000"), (40, "99000"), (59, "99000")):
        day = DAYS[index]
        db.add(StockPaperEquitySnapshot(account_id=account.id, cash=Decimal(cash), equity=Decimal("100000"), buying_power=Decimal(cash),
                                        observed_at=datetime(day.year, day.month, day.day, 21, 0, tzinfo=UTC), raw_payload={}))
    db.add(StockPaperPosition(account_id=account.id, symbol="AAPL", quantity=Decimal("10"), market_value=Decimal("1000"),
                              observed_at=NOW, raw_payload={}))
    db.commit()


@pytest.mark.postgres
def test_every_research_screen_reads_on_postgresql(monkeypatch):
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("Requires isolated PostgreSQL validation stack")
    owner = create_engine(url)
    schema = "screens_" + uuid4().hex
    with owner.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url.update_query_dict({"options": f"-csearch_path={schema}"}))
    for module in (audit, life, sim, books):
        module._CACHE.clear()
    monkeypatch.setattr(research_shadow_book, "read_memory", lambda: None)      # the test process is not a task process
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 10 ** 6)
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            seed(db)
            closes = pd.DataFrame({symbol: [float(100 + i) for i in range(len(DAYS))] for symbol in SYMBOLS}, index=DAYS)
            found = sim._strategies(db, closes, [str(DAYS[0]), str(DAYS[4])])
            assert found["episodes_with_signals"] == 2 and {row["name"] for row in found["rows"]} == {"Dip"}
            windows = audit.build_windows(db, now=NOW)
            assert windows["60"]["status"] == "ok" and len(windows["60"]["strategies"]) == 2
            followed = life.build(db, now=NOW)
            assert followed["status"] == "ok" and followed["counts"]["open"] == 1
            rebuilt = books.build(db, now=NOW)
            assert rebuilt["status"] == "ok" and rebuilt["summary"]["unresolved"] == 0
            assert sim.build(db, now=NOW)["status"] != "unavailable"
            # the whole cycle: no step may fail, and what it keeps must be storable as JSON
            result = lab.run_cycle(db, now=NOW)
            assert result["status"] == "completed" and result["failures"] == 0
            row = db.execute(select(ResearchLabReport)).scalar_one()
            assert set(row.detail["steps"].values()) == {"ok"} and row.detail["failures"] == []
            assert lab.briefing_view(db)["status"] == "ok"
            # the strategy screen now serves what the cycle kept instead of reading every signal again
            monkeypatch.setattr(audit, "LIVE_SIGNALS", 0)
            served = audit.diversification_view(db, days=60)
            assert served["status"] == "ok" and served["calculated_by"] == "overnight research cycle"
    finally:
        engine.dispose()
        with owner.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        owner.dispose()
