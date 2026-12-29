"""Market similarity: comparable past sessions from numbers known at the time, checked against the plain average."""
import inspect
from datetime import date, datetime, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.core.security import required_role
from app.db.base import Base
from app.models import MarketPrice, Strategy, StrategySignal
from app.services import market_similarity as sim
from app.services.exchange_sessions import is_nyse_session
from app.services.sector_relative import SECTOR_ETFS

FIRST = date(2021, 1, 4)
DAYS = [FIRST + timedelta(days=i) for i in range(1500) if is_nyse_session(FIRST + timedelta(days=i))][:1000]
STOCKS = ["AAPL", "MSFT", "NVDA", "JPM", "XOM", "KO", "UNH", "HD", "PG", "V", "MA", "AMZN"]


def market_closes(days=len(DAYS), seed=3) -> tuple[pd.DataFrame, pd.Series]:
    rng = np.random.default_rng(seed)
    common = rng.normal(0.0004, 0.009, days)
    data = {"SPY": 400 * np.cumprod(1 + common)}
    for symbol in list(SECTOR_ETFS) + STOCKS:
        data[symbol] = 100 * np.cumprod(1 + common + rng.normal(0, 0.008, days))
    volume = pd.Series(50_000_000 * (1 + 0.2 * rng.random(days)), index=DAYS[:days])
    return pd.DataFrame(data, index=DAYS[:days]), volume


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        sim._CACHE.clear()
        yield session


def store(db, closes: pd.DataFrame, volume: pd.Series):
    for symbol in closes.columns:
        for day, close in closes[symbol].items():
            db.add(MarketPrice(symbol=symbol, price_date=day, open=Decimal(str(round(close, 4))), high=Decimal(str(round(close, 4))),
                               low=Decimal(str(round(close, 4))), close=Decimal(str(round(close, 4))),
                               adjusted_close=Decimal(str(round(close, 4))),
                               volume=int(volume[day]) if symbol == "SPY" else 1_000_000, source="test"))
    db.commit()


def test_each_number_uses_only_that_session_and_earlier_ones():
    closes, volume = market_closes()
    whole = sim.scale(sim.describe(closes, volume))
    cut = 800
    shorter = sim.scale(sim.describe(closes.iloc[:cut], volume.iloc[:cut]))
    # dropping every later session changes nothing about the sessions that remain
    pd.testing.assert_frame_equal(whole.iloc[:cut], shorter)
    changed = closes.copy()
    changed.iloc[cut:] *= 1.5
    pd.testing.assert_frame_equal(sim.scale(sim.describe(changed, volume)).iloc[:cut], shorter)


def test_episodes_are_kept_at_least_twenty_sessions_apart():
    assert sim.episodes(np.array([100, 105, 119, 120, 81, 80, 300])) == [100, 120, 80, 300]
    assert sim.episodes(np.array([10, 40, 70, 100]), limit=2) == [10, 40]


def test_the_view_describes_today_and_checks_every_method_against_the_plain_average(db):
    closes, volume = market_closes()
    store(db, closes, volume)
    view = sim.build(db)
    assert view["status"] == "ok" and view["research_only"] is True
    assert set(view["numbers_used"]) == set(sim.FEATURES)
    today = view["today"]
    assert today["session"] == str(DAYS[-1]) and len(today["stands_out"]) == 3
    twenty = today["outlook"]["20"]
    assert twenty["nearest"]["sessions"] == sim.NEAREST
    assert 2 <= twenty["nearest"]["separate_episodes"] < sim.NEAREST
    assert 2 <= len(view["episodes"]) <= sim.MAX_EPISODES
    assert twenty["all"]["sessions"] > twenty["groups"]["sessions"] > 0
    assert twenty["all"]["low"] <= twenty["all"]["median"] <= twenty["all"]["high"]
    rows = {(row["method"], row["horizon"]): row for row in view["validation"]}
    assert set(rows) == {(m, h) for m in sim.METHODS for h in sim.HORIZONS}
    for row in rows.values():
        assert row["verdict"] in {"too few forecasts", "better than the plain average", "worse than the plain average",
                                  "no better than the plain average"}
    # a random walk has nothing to find: no method may claim to beat the plain average
    assert not [row for row in rows.values() if row["verdict"] == "better than the plain average"]
    assert rows[("nearest", 5)]["forecasts"] > rows[("nearest", 20)]["forecasts"] > 0
    assert 0 <= rows[("nearest", 5)]["below_low_estimate_share"] <= 1
    sessions = [date.fromisoformat(row["session"]) for row in view["episodes"]]
    place = {day: i for i, day in enumerate(DAYS)}
    assert all(abs(place[a] - place[b]) >= sim.APART for i, a in enumerate(sessions) for b in sessions[i + 1:])
    # every comparable session's 20-session outcome was known at today's close
    assert all(place[day] + 20 <= place[DAYS[-1]] for day in sessions)
    assert view["episodes"][0]["after"]["20"] is not None and view["sectors_after"]
    assert view["strategies"] == {"episodes_with_signals": 0, "rows": []}


def test_a_pattern_that_really_repeats_is_found(db):
    """Calm stretches rise and wild ones fall: the methods must see it, the plain average cannot."""
    rng = np.random.default_rng(11)
    days = len(DAYS)
    moves = np.empty(days)
    calm = True
    for i in range(days):
        if i % 120 == 0:
            calm = not calm
        # calm stretches rise and wild ones fall, each lasting long enough to be recognised
        moves[i] = rng.normal(0.004, 0.004) if calm else rng.normal(-0.004, 0.012)
    data = {"SPY": 400 * np.cumprod(1 + moves)}
    for symbol in list(SECTOR_ETFS) + STOCKS:
        data[symbol] = 100 * np.cumprod(1 + moves + rng.normal(0, 0.004, days))
    closes = pd.DataFrame(data, index=DAYS)
    store(db, closes, pd.Series(50_000_000.0, index=DAYS))
    rows = {(row["method"], row["horizon"]): row for row in sim.build(db)["validation"]}
    assert rows[("nearest", 5)]["skill"] > 0 and rows[("grid", 5)]["skill"] > 0
    assert rows[("nearest", 5)]["verdict"] == "better than the plain average"


def test_short_history_is_said_and_nothing_is_written(db):
    closes, volume = market_closes(days=300)
    store(db, closes, volume)
    assert sim.build(db)["status"] == "not enough history"
    before = db.execute(select(func.count()).select_from(MarketPrice)).scalar()
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    sim.build(db)
    assert len(statements) == 1 and not db.new and not db.dirty
    assert before == db.execute(select(func.count()).select_from(MarketPrice)).scalar()
    source = inspect.getsource(sim)
    for word in ("db.add", "db.commit", "db.delete", "db.flush", "EconomicIndicator"):
        assert word not in source


def test_failure_cache_and_role(db, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(sim, "build", broken)
    view = sim.similarity_view(db)
    assert view["status"] == "unavailable" and "RuntimeError" in view["reason"]
    assert required_role("GET", "/stock-paper/market-similarity") == "viewer"


def test_recorded_buys_on_the_comparable_sessions_are_read_one_session_at_a_time(db):
    """The first production run failed here: comparing date(signal_time) with text is refused by PostgreSQL."""
    closes, _ = market_closes(days=40)
    strategy = Strategy(name="Dip buyer", strategy_type="x", parameters={})
    db.add(strategy)
    db.flush()
    for day, symbol, action, hour in ((DAYS[10], "AAPL", "BUY", 14), (DAYS[10], "AAPL", "BUY", 15), (DAYS[10], "MSFT", "HOLD", 14),
                                      (DAYS[11], "KO", "BUY", 14), (DAYS[20], "KO", "BUY", 23)):
        db.add(StrategySignal(strategy_id=strategy.id, symbol=symbol, action=action,
                              signal_time=datetime(day.year, day.month, day.day, hour, 35)))
    db.commit()
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    found = sim._strategies(db, closes, [str(DAYS[10]), str(DAYS[20])])
    assert not [s for s in statements if "date(" in s.lower()]
    assert found["episodes_with_signals"] == 2
    row = found["rows"][0]
    assert row["name"] == "Dip buyer" and row["buys"] == 2          # AAPL once for the day, KO on the other session
    expected = [closes[symbol].iloc[i + sim.HORIZONS[0]] / closes[symbol].iloc[i] - 1 for symbol, i in (("AAPL", 10), ("KO", 20))]
    assert row["mean"] == pytest.approx(float(np.mean(expected)), abs=1e-4)
    assert sim._strategies(db, closes, []) == {"episodes_with_signals": 0, "rows": []}
