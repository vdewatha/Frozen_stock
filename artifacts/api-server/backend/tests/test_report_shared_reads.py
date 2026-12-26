"""The scorecard and the IEX status page read many rows with few statements and report the same numbers.

At production's round-trip time (2026-12-26) the scorecard took 15 s for 30
days and 31 s for 60, one bar query a losing trade; the IEX status page moved
18 MB of forecasts, half of them twice.
"""
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import IntradayBar, OnlineResearchForecast
from app.services import online_research, trade_mistakes

UTC = timezone.utc
START = datetime(2026, 9, 14, 13, 30, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _statements(db, work):
    seen = []
    listener = lambda conn, cursor, statement, *rest: seen.append(statement)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        result = work()
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return result, len(seen)


def _bars(db, symbol, count, seed, timeframe="1m"):
    rng = np.random.default_rng(seed)
    for index in range(count):
        price = 100 + float(rng.normal(0, 2))
        at = START + index * MINUTE
        db.add(IntradayBar(symbol=symbol, timeframe=timeframe, opened_at=at, open=price, high=round(price + 1, 4),
                           low=round(price - 1, 4), close=round(price, 4), volume=1, provider="alpaca_iex",
                           feed_class="iex", exchange_timestamp=at, ingested_at=at))


def _reference(db, symbol, start, end):
    bars = [(bar.opened_at.replace(tzinfo=UTC), float(bar.high), float(bar.low), float(bar.close))
            for bar in db.query(IntradayBar).filter_by(symbol=symbol, timeframe="1m")]
    held = [bar for bar in bars if start <= bar[0] <= end]
    after = [bar[3] for bar in bars if end < bar[0] <= end + timedelta(hours=24)]
    return (max((bar[1] for bar in held), default=None), min((bar[2] for bar in held), default=None),
            max(after, default=None))


def test_extremes_of_many_holds_equal_each_hold_read_alone(db, monkeypatch):
    monkeypatch.setattr(trade_mistakes, "EXTREMES_CHUNK", 7)
    _bars(db, "AAA", 120, 1)
    _bars(db, "BBB", 40, 2)
    db.add(IntradayBar(symbol="AAA", timeframe="5m", opened_at=START, open=1, high=9999, low=1, close=9999, volume=1,
                       provider="alpaca_iex", feed_class="iex", exchange_timestamp=START, ingested_at=START))
    db.commit()
    rng, windows = np.random.default_rng(5), [("AAA", START, START), ("AAA", START + 119 * MINUTE, START + 119 * MINUTE),
                                              ("NONE", START, START + MINUTE), ("BBB", START - 9 * MINUTE, START - MINUTE)]
    for _ in range(20):
        first, length = int(rng.integers(0, 110)), int(rng.integers(0, 60))
        windows.append((("AAA", "BBB")[length % 2], START + first * MINUTE, START + (first + length) * MINUTE))
    found, statements = _statements(db, lambda: trade_mistakes.hold_extremes(db, windows))
    assert statements == 4  # 24 holds, seven a statement
    assert found == [_reference(db, *window) for window in windows]
    assert trade_mistakes.hold_extremes(db, []) == []


def test_round_trips_classified_together_equal_one_at_a_time(db):
    _bars(db, "AAA", 200, 3)
    db.commit()
    trips = [{"symbol": symbol, "entered_at": (START + first * MINUTE).isoformat(),
              "exited_at": (START + (first + 30) * MINUTE).isoformat(), "entry_price": entry, "exit_price": entry * 0.97,
              "quantity": 2, "fees": 0.1, "stop_fraction": 0.03, "exit_reason": reason}
             for first, entry in ((0, 100.0), (40, 103.0), (90, 98.5))
             for symbol in ("AAA", "NOBARS") for reason in ("protective_stop", "max_holding_period")]
    together, statements = _statements(db, lambda: trade_mistakes.classify_round_trips(db, trips))
    assert statements == 1
    assert together == [trade_mistakes.classify_round_trip(db, trip) for trip in trips]
    assert len({str(item) for item in together}) > 2  # the cases do differ


def test_the_newest_scored_forecasts_are_found_behind_a_run_of_unscored_ones(db, monkeypatch):
    monkeypatch.setattr(online_research, "WINDOW", 6)
    monkeypatch.setattr(online_research, "_known_outcome", lambda row, now: True)
    monkeypatch.setattr(online_research, "_comparison_scores", lambda *args: None)
    monkeypatch.setattr(online_research.shadow, "summarize", lambda rows: None)
    seen = {}
    monkeypatch.setattr(online_research.returns, "summarize", lambda rows, symbol, now: seen.update(
        {symbol: [row.issued_at.minute for row in rows]}) or {})
    cohort = {}
    monkeypatch.setattr(online_research.return_cohort, "report", lambda rows, symbol, now: cohort.update(
        {symbol: [row.issued_at.minute for row in rows]}) or {})
    # AAPL's newest six hold three scored; MSFT has fewer than a window.
    for symbol, states in (("AAPL", "ssssspsepisp"), ("MSFT", "sps")):
        for minute, state in enumerate(states):
            at = datetime(2026, 9, 14, 15, minute, tzinfo=UTC)
            db.add(OnlineResearchForecast(
                symbol=symbol, version=online_research.VERSION, source_at=at, issued_at=at, target_at=at + 10 * MINUTE,
                status={"s": "scored", "p": "pending", "e": "expired", "i": "invalid"}[state], prediction={},
                outcome={"model": {"brier": 0.2}, "baseline": {"brier": 0.25}, "label": 1}))
    db.commit()
    status, statements = _statements(db, lambda: online_research.online_research_status(db))
    assert seen["AAPL"] == [10, 6, 4, 3, 2, 1] and cohort["AAPL"] == [11, 10, 9, 8, 7, 6]
    assert seen["MSFT"] == [2, 0] and cohort["MSFT"] == [2, 1, 0]
    rows = {row["symbol"]: row for row in status["symbols"]}
    assert [rows["AAPL"][key] for key in ("scored", "pending", "expired", "invalid_forecasts")] == [7, 3, 1, 1]
    assert rows["QQQ"]["scored"] == 0 and rows["QQQ"]["latest_prediction_at"] is None
    assert statements == 6  # the counts, one a symbol, and AAPL's older scored rows
