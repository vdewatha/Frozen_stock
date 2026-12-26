"""The in-session import's database cost does not grow with the symbol count.

Measured on 2026-12-26 with production's round-trip time: re-verifying the
newest hour named each bar as a ``(symbol, opened_at)`` pair, which PostgreSQL
plans as one OR branch a pair (8.5 s for 2,000 pairs), and the readiness check
after the import read the feed state one symbol at a time (14.8 s for 50).
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
import app.models.stock_paper  # noqa: F401
from app.models import IntradayBar
from app.services import intraday_data

UTC = timezone.utc
MINUTE = timedelta(minutes=1)
MONDAY_OPEN = datetime(2026, 9, 14, 13, 30, tzinfo=UTC)
NOW = datetime(2026, 9, 14, 15, 0, 30, tzinfo=UTC)
SYMBOLS = [f"SYM{index}" for index in range(12)]


def bar(opened_at, close=100.5):
    return {"t": opened_at.isoformat().replace("+00:00", "Z"), "o": 100, "h": 101, "l": 99, "c": close, "v": 300}


@pytest.fixture()
def engine(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    intraday_data._FUTILE_REPAIR_WINDOWS.clear()
    monkeypatch.setattr(settings, "paper_execution_symbols", SYMBOLS)
    with ExitStack() as stack:
        for target, name, value in ((settings, "active_market_data_provider", "alpaca_iex"),
                                    (settings, "active_paper_broker", "alpaca_paper"),
                                    (intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex"),
                                    (intraday_data, "MARKET_DATA_FEED_CLASS", "iex"),
                                    (settings, "paper_hedge_symbols", [])):
            stack.enter_context(patch.object(target, name, value))
        yield engine
    engine.dispose()


def store(db, minutes, observed_at, close=100.5):
    intraday_data._store_bars(
        db, {symbol: {opened_at: intraday_data._parse_bar(bar(opened_at, close))[1] for opened_at in minutes}
             for symbol in SYMBOLS},
        provider="alpaca_iex", feed_class="iex", observed_at=observed_at, verify_entitlement=True)
    db.commit()


def test_reverifying_names_rows_by_primary_key(engine):
    first, second = MONDAY_OPEN + 70 * MINUTE, MONDAY_OPEN + 80 * MINUTE
    minutes = [MONDAY_OPEN + index * MINUTE for index in range(60)]
    updates = []
    with Session(engine) as db:
        store(db, minutes, first)
        event.listen(engine, "before_cursor_execute", lambda c, cur, statement, *rest:
                     updates.append(statement) if statement.startswith("UPDATE") else None)
        store(db, minutes[30:], second)
        rows = db.query(IntradayBar).all()
        assert len(rows) == 60 * len(SYMBOLS)
        for row in rows:
            verified = second if intraday_data._aware_utc(row.opened_at) >= minutes[30] else first
            assert intraday_data._aware_utc(row.last_verified_at) == verified
            # Re-reading an unchanged bar never moves when it became known.
            assert intraday_data._aware_utc(row.ingested_at) == first
    assert len(updates) == 1
    condition = updates[0].split("WHERE", 1)[1]
    assert "intraday_bars.id IN" in condition
    assert "opened_at" not in condition


def test_reverifying_splits_a_very_large_window(engine, monkeypatch):
    monkeypatch.setattr(intraday_data, "BAR_UPDATE_CHUNK", 100)
    minutes = [MONDAY_OPEN + index * MINUTE for index in range(30)]
    later = MONDAY_OPEN + 80 * MINUTE
    with Session(engine) as db:
        store(db, minutes, MONDAY_OPEN + 70 * MINUTE)
        store(db, minutes, later)
        assert {intraday_data._aware_utc(row.last_verified_at) for row in db.query(IntradayBar)} == {later}


def _scheduled_run(engine, single_reads):
    def multi(symbols, start, end):
        count = int((end - start) / MINUTE)
        return {symbol: ([bar(start + index * MINUTE) for index in range(count)], 0, False) for symbol in symbols}

    real = intraday_data.feed_status

    def status(db, symbol, **kwargs):
        if kwargs.get("_inputs") is None:
            single_reads.append(symbol)
        return real(db, symbol, **kwargs)

    with patch.object(intraday_data, "_fetch_bars_multi", side_effect=multi), \
            patch.object(intraday_data, "_fetch_bars", side_effect=lambda s, a, b: (multi([s], a, b)[s])), \
            patch.object(intraday_data, "_feed_only_symbols", return_value=[]), \
            patch.object(intraday_data, "_book_only_symbols", return_value=[]), \
            patch.object(intraday_data, "feed_status", side_effect=status), \
            patch.object(type(settings), "research_alpaca_credentials", lambda self: ("key", "secret")), \
            Session(engine) as db:
        return intraday_data.collect_scheduled_intraday(db, None, now=NOW)


def test_the_readiness_check_reads_every_symbol_at_once(engine):
    single_reads = []
    result = _scheduled_run(engine, single_reads)
    assert single_reads == []
    assert result["ready"] is True, result["reason"]
    assert [row["symbol"] for row in result["results"]] == SYMBOLS


def test_a_failed_batched_read_falls_back_to_one_symbol_at_a_time(engine):
    single_reads = []
    with patch.object(intraday_data, "feed_statuses", side_effect=RuntimeError("connection reset")):
        result = _scheduled_run(engine, single_reads)
    assert single_reads == SYMBOLS
    assert result["ready"] is True
