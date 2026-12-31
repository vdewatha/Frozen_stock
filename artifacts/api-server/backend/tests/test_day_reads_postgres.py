"""The session totals and the after-close quiet-minute check, run once on real PostgreSQL.

Both compare stored timestamps with zone-aware bounds, one groups by minute and counts distinct
symbols; SQLite accepts forms of these that the server the app uses would not.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import AuditLog, IntradayBar, IntradayNoTradeInterval, StockPaperAccount, StockPaperFill, StockPaperOrder
from app.services import intraday_data, paper_day_summary, paper_short_pilot

UTC = timezone.utc
OPEN = datetime(2026, 12, 30, 14, 30, tzinfo=UTC)
CLOSE = datetime(2026, 12, 30, 21, 0, tzinfo=UTC)
EVENING = datetime(2026, 12, 31, 0, 15, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def seed(db):
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="day", cash=Decimal(1), buying_power=Decimal(1),
                                equity=Decimal(1), status="reconciled", raw_payload={})
    db.add(account)
    db.flush()
    at = OPEN + 15 * MINUTE
    order = StockPaperOrder(account_id=account.id, client_order_id="ko", symbol="KO", side="buy", quantity=Decimal(5),
                            status="filled", source="test", created_at=at)
    db.add(order)
    db.flush()
    db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id="ko", symbol="KO", side="buy",
                          quantity=Decimal(5), price=Decimal("94.66"), filled_at=at, raw_payload={}))
    readings = [{"symbol": "AAPL", "action": "hold_flat"}]
    for index, (event, action, when, payload) in enumerate((
        ("stock_paper", "buy_signal_outcomes", at, {"outcomes": [
            {"symbol": "KO", "strategy": "m", "status": "submitted"},
            {"symbol": "AMD", "strategy": "m", "status": "skipped", "reason": "x", "reason_code": "exploration_date_cap"}]}),
        ("development_paper_short", "automation_cycle", CLOSE - MINUTE, {"action": "hold", "decisions": readings}),
        ("development_paper_short", "automation_cycle", EVENING, {"action": "market_closed"}),
    )):
        db.add(AuditLog(event_type=event, action=action, status="recorded", payload=payload,
                        event_sha256=f"{index:064d}", created_at=when.replace(tzinfo=None)))
        db.flush()
    quiet = set(range(62, 217)) | set(range(1, 389, 2))
    for name, skip in [*((f"PEER{n}", set()) for n in range(10)), ("SGOV", quiet)]:
        db.add_all(IntradayBar(symbol=name, timeframe="1m", opened_at=OPEN + i * MINUTE, open=1, high=1, low=1, close=1, volume=1,
                               provider="alpaca_iex", feed_class="iex", exchange_timestamp=OPEN + i * MINUTE,
                               last_verified_at=EVENING) for i in range(390) if i not in skip)
    db.commit()
    return account, readings


@pytest.mark.postgres
def test_session_totals_and_quiet_minutes_read_on_postgresql():
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("Requires isolated PostgreSQL validation stack")
    owner = create_engine(url)
    schema = "day_" + uuid4().hex
    with owner.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url.update_query_dict({"options": f"-csearch_path={schema}"}))
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            account, readings = seed(db)
            day = paper_day_summary.day_summary(db, account, {}, EVENING)
            assert day["session"] == "2026-12-30" and day["orders"] == {"buy": 1, "sell": 0, "not_filled": 0}
            assert day["trades"][0]["price"] == "94.6600"
            assert day["buys"]["sent"] == ["KO"] and day["buys"]["skipped_by_reason"][0]["symbols"] == ["AMD"]
            assert paper_short_pilot.pilot_status(db)["last_decisions"]["decisions"] == readings
            with patch.object(intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex"), \
                    patch.object(intraday_data, "MARKET_DATA_FEED_CLASS", "iex"):
                for _ in range(2):  # asking again adds nothing
                    intraday_data.record_verified_no_trade_minutes(
                        db, "SGOV", OPEN, CLOSE, observed_at=EVENING, provider="alpaca_iex", feed_class="iex")
                assert intraday_data._session_missing(db, "SGOV", OPEN, CLOSE) == []
            quiet = 390 - db.query(IntradayBar).filter_by(symbol="SGOV").count()
            assert db.query(IntradayNoTradeInterval).count() == quiet
            assert db.query(IntradayNoTradeInterval).filter_by(reason=intraday_data.QUIET_RUN_REASON).count() >= 155
    finally:
        engine.dispose()
        with owner.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        owner.dispose()
