"""Only minutes of the regular session are stored, and one stock's minutes never hide another's gap."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import IntradayBar
import app.models.stock_paper  # noqa: F401
from app.services import intraday_data
from app.services.intraday_data import _MinuteIndex, _session_missing, upsert_intraday_bars

MINUTE = timedelta(minutes=1)
OPEN = datetime(2026, 9, 11, 13, 30, tzinfo=timezone.utc)  # a Friday
CLOSE = datetime(2026, 9, 11, 20, 0, tzinfo=timezone.utc)
LATER = CLOSE + timedelta(hours=3)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def bar(opened_at):
    return {"t": opened_at.isoformat().replace("+00:00", "Z"), "o": 100, "h": 101, "l": 99, "c": 100.5, "v": 300}


def stored(db):
    db.flush()
    return [row.opened_at.replace(tzinfo=timezone.utc) for row in db.query(IntradayBar).order_by(IntradayBar.opened_at)]


def test_minutes_before_the_open_and_after_the_close_are_left_out(db):
    offered = [OPEN - MINUTE, OPEN, CLOSE - MINUTE, CLOSE, CLOSE + timedelta(hours=1)]
    upsert_intraday_bars(db, "AAPL", [bar(minute) for minute in offered], ingested_at=LATER)
    assert stored(db) == [OPEN, CLOSE - MINUTE]


def test_a_closed_day_has_no_minutes(db):
    saturday = OPEN + timedelta(days=1)
    upsert_intraday_bars(db, "AAPL", [bar(saturday)], ingested_at=LATER + timedelta(days=1))
    assert stored(db) == []


@pytest.mark.parametrize("build", [
    lambda db, start, end: _MinuteIndex(db, "AAPL", start, end),
    lambda db, start, end: _MinuteIndex.load_many(db, ["AAPL", "MSFT"], start, end)["AAPL"],
])
def test_the_minute_index_holds_this_stock_this_window_and_this_feed(db, build):
    start, end = OPEN + 5 * MINUTE, OPEN + 10 * MINUTE
    upsert_intraday_bars(db, "AAPL", [bar(OPEN + n * MINUTE) for n in (4, 5, 9, 10)], ingested_at=LATER)
    upsert_intraday_bars(db, "MSFT", [bar(OPEN + 6 * MINUTE)], ingested_at=LATER)
    db.flush()
    other = bar(OPEN + 7 * MINUTE)
    db.add(IntradayBar(symbol="AAPL", timeframe="1m", opened_at=OPEN + 7 * MINUTE, open=other["o"], high=other["h"],
                       low=other["l"], close=other["c"], volume=other["v"], provider="another_feed", feed_class="sip",
                       exchange_timestamp=OPEN + 7 * MINUTE, ingested_at=LATER))
    db.flush()
    index = build(db, start, end)
    assert index.present == {start, OPEN + 9 * MINUTE}
    assert len(_session_missing(db, "AAPL", start, end, index=index)) == 3


def test_an_index_of_another_window_is_not_used(db):
    upsert_intraday_bars(db, "AAPL", [bar(OPEN + n * MINUTE) for n in range(20)], ingested_at=LATER)
    db.flush()
    index = _MinuteIndex(db, "AAPL", OPEN + 5 * MINUTE, OPEN + 10 * MINUTE)
    assert _session_missing(db, "AAPL", OPEN, OPEN + 10 * MINUTE, index=index) == []
    assert _session_missing(db, "AAPL", OPEN + 5 * MINUTE, OPEN + 20 * MINUTE, index=index) == []


def test_an_alpaca_feed_next_to_real_money_trading_is_never_ready(db):
    with patch.object(settings, "active_market_data_provider", "alpaca_iex"), \
         patch.object(settings, "allow_live_trading", True):
        answer = intraday_data.preflight_intraday(db, ["AAPL"], now=OPEN + timedelta(hours=1))
    assert (answer["status"], answer["ready"], answer["execution_eligible"]) == ("blocked", False, False)
    assert "live-disabled" in answer["reason"]
