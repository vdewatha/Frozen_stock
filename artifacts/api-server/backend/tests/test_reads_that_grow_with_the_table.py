"""Two reads that loaded a whole growing table now load what they use, with the same answer."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from random import Random
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import IntradayBar
from app.models.stock_paper import StockPaperAccount, StockPaperEquitySnapshot
from app.services import stock_forward_trial as trials
from app.services.exchange_sessions import session_bounds
from app.services.paper_trade_scorecard import build_scorecard

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 22, 0, tzinfo=UTC)  # Tuesday, after the close


@pytest.fixture()
def db(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "reads.sqlite"))
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _bars(db, seed):
    """Regular, early, late, weekend and future minutes, some from another provider."""
    random, base = Random(seed), datetime(2026, 11, 6, 9, 0, tzinfo=UTC)
    minutes = random.sample(range(5 * 24 * 60), 60)
    if seed % 2:  # nothing but out-of-session minutes for the last day and a half
        minutes = [minute for minute in minutes if minute < 3 * 24 * 60 or 600 < minute % 1440]
    for minute in minutes:
        opened = base + timedelta(minutes=minute)
        db.add(IntradayBar(symbol=random.choice(["SPY", "SPY", "QQQ"]), timeframe=random.choice(["1m", "1m", "1m", "5m"]),
                           opened_at=opened, open=1, high=1, low=1, close=1, volume=1, feed_class="iex",
                           provider=random.choice([trials.MARKET_DATA_PROVIDER] * 3 + ["other"]),
                           exchange_timestamp=opened))
    db.commit()


def _every_bar(db):
    rows = db.scalars(select(IntradayBar).where(
        IntradayBar.symbol == "SPY", IntradayBar.timeframe == "1m",
        IntradayBar.provider == trials.MARKET_DATA_PROVIDER)).all()
    return sorted(rows, key=lambda bar: bar.opened_at, reverse=True)


@pytest.mark.parametrize("seed", range(12))
def test_the_newest_minute_is_the_one_a_full_read_finds(db, seed):
    _bars(db, seed)
    past = [bar for bar in _every_bar(db) if bar.opened_at.replace(tzinfo=UTC) < NOW]

    def in_session(bar):
        opened = bar.opened_at.replace(tzinfo=UTC)
        bounds = session_bounds(opened.date())
        return bounds and bounds[0] <= opened < bounds[1]

    with patch.object(trials, "BAR_PAGE", 4):
        assert trials._newest_session_bar(db, "SPY", NOW) is next(filter(in_session, past), None)
    assert trials._newest_bar(db, "SPY", NOW) is (past[0] if past else None)
    assert trials._newest_session_bar(db, "NONE", NOW) is None and trials._newest_bar(db, "NONE", NOW) is None


def test_the_scorecard_reads_no_broker_reply_with_the_equity_history(db):
    db.add(StockPaperAccount(id=1, broker="alpaca_paper", broker_account_id="a", currency="USD", cash=Decimal(1),
                             equity=Decimal(1), buying_power=Decimal(1), status="reconciled", raw_payload={}))
    db.add(StockPaperEquitySnapshot(account_id=1, cash=Decimal(1), equity=Decimal(1), buying_power=Decimal(1),
                                    observed_at=NOW, source="alpaca_paper", raw_payload={"big": "x" * 1000}))
    db.commit()
    seen = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda c, cur, sql, *rest: seen.append(sql))
    build_scorecard(db, days=30, now=NOW, account_id=1)
    history = [sql for sql in seen if "ORDER BY stock_paper_equity_snapshots.observed_at" in sql and "LIMIT" not in sql]
    assert history and not any("raw_payload" in sql for sql in history)
