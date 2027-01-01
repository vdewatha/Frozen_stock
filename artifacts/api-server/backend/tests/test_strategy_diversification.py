"""Strategy diversification audit: what the recorded signals say about how independent the strategies are."""
import inspect
from datetime import date, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from app.core.security import required_role
from app.db.base import Base
from app.models import MarketPrice, ResearchLabReport, Strategy, StrategySignal
from app.services import strategy_diversification as audit
from app.services.exchange_sessions import is_nyse_session

FIRST = date(2026, 3, 2)
DAYS = [FIRST + timedelta(days=i) for i in range(200) if is_nyse_session(FIRST + timedelta(days=i))][:110]
NOW = datetime(DAYS[-1].year, DAYS[-1].month, DAYS[-1].day, 22, 0)
TECH, OTHER = ["AAPL", "MSFT", "NVDA", "AMD"], ["JPM", "XOM", "KO", "UNH"]


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        audit._CACHE.clear()
        yield session


def add_prices(db, symbols, seed=7):
    rng = np.random.default_rng(seed)
    for symbol in symbols:
        price = 100.0
        for day in DAYS:
            open_ = price * (1 + rng.normal(0, 0.004))
            price = open_ * (1 + rng.normal(0.0003, 0.012))
            db.add(MarketPrice(symbol=symbol, price_date=day, open=Decimal(str(round(open_, 4))),
                               high=Decimal(str(round(max(open_, price) * 1.002, 4))),
                               low=Decimal(str(round(min(open_, price) * 0.998, 4))),
                               close=Decimal(str(round(price, 4))), adjusted_close=Decimal(str(round(price, 4))),
                               volume=1_000_000, source="test"))


def add_strategy(db, name, plan, features=None, repeats=1):
    """``plan(day_index, symbol)`` says whether the strategy says BUY on that stock-day."""
    strategy = Strategy(name=name, strategy_type=name.split()[0].lower(), parameters={}, current_status="shadow")
    db.add(strategy)
    db.flush()
    for index, day in enumerate(DAYS):
        for symbol in TECH + OTHER:
            action = "BUY" if plan(index, symbol) else "HOLD"
            for repeat in range(repeats):
                # a later cycle the same day says HOLD: the day still counts as a BUY day
                db.add(StrategySignal(strategy_id=strategy.id, symbol=symbol, action=action if repeat == 0 else "HOLD",
                                      signal_time=datetime(day.year, day.month, day.day, 14 + repeat, 35),
                                      features={**(features or {}), "source": "test", "research_only": True}))
    return strategy


def market(db):
    add_prices(db, TECH + OTHER + ["SPY"])
    add_strategy(db, "Dip one", lambda i, s: s in TECH and i % 4 == 0, {"rsi_14": 1, "sma_200": 1}, repeats=3)
    add_strategy(db, "Dip two", lambda i, s: s in TECH and i % 4 == 0, {"rsi_14": 1, "sma_200": 1})
    add_strategy(db, "Breakout", lambda i, s: s in OTHER and i % 4 == 2, {"channel_high": 1})
    add_strategy(db, "Quiet", lambda i, s: s == "KO" and i == 10, {"ibs": 1})
    db.commit()


def test_identical_strategies_are_duplicates_and_a_different_one_is_not(db):
    market(db)
    view = audit.build(db, now=NOW, days=120)
    assert view["status"] == "ok" and view["research_only"] is True
    pair = {(p["a"], p["b"]): p for p in view["pairs"]}
    twins = pair[("Dip one", "Dip two")]
    assert twins["verdict"] == "duplicates"
    assert twins["buy_overlap"] == 1.0 and twins["a_buys_also_b"] == 1.0 and twins["same_day_entries"] == 1.0
    assert twins["return_correlation"] == 1.0 and twins["shared_indicators"] == 1.0 and twins["sector_similarity"] == 1.0
    other = pair[("Breakout", "Dip one")]
    assert other["verdict"] != "duplicates" and other["buy_overlap"] == 0.0
    assert other["sector_similarity"] == 0.0 and other["shared_indicators"] == 0.0
    assert [p["a"] + "/" + p["b"] for p in view["duplicates"]] == ["Dip one/Dip two"]


def test_groups_and_the_effective_number_reflect_the_duplicate(db):
    market(db)
    view = audit.build(db, now=NOW, days=120)
    groups = [g["members"] for g in view["clusters"]]
    assert ["Dip one", "Dip two"] in groups and ["Breakout"] in groups
    independent = view["independent"]
    assert independent["strategies_compared"] == 3 and independent["strategies_recorded"] == 4
    assert independent["groups"] == 2
    # two identical strategies and one unrelated: about two bets, never three
    assert 1.0 <= independent["effective"] < 2.5
    assert independent["effective_low"] <= independent["effective"] <= independent["effective_high"] + 1e-9
    names = view["matrix"]["names"]
    grid = view["matrix"]["similarity"]
    assert names == ["Breakout", "Dip one", "Dip two"]
    assert grid[1][2] == grid[2][1] == 1.0 and all(grid[i][i] == 1.0 for i in range(3))


def test_several_cycles_a_day_are_one_stock_day_and_few_buys_are_listed_not_compared(db):
    market(db)
    view = audit.build(db, now=NOW, days=120)
    rows = {r["name"]: r for r in view["strategies"]}
    assert rows["Dip one"]["buy_stock_days"] == rows["Dip two"]["buy_stock_days"] == 4 * len(range(0, len(DAYS), 4))
    assert rows["Dip one"]["recorded_stock_days"] == len(DAYS) * 8
    assert rows["Quiet"]["compared"] is False and rows["Quiet"]["buy_stock_days"] == 1
    assert "Quiet" not in view["matrix"]["names"]
    assert rows["Dip one"]["indicators"] == ["rsi_14", "sma_200"]
    assert rows["Dip one"]["sectors"][0] == {"sector": "Technology", "share": 1.0}
    assert rows["Breakout"]["market_correlation"] is not None


def test_the_hypothetical_trade_is_next_open_to_the_fifth_close_less_costs(db):
    add_prices(db, ["SPY", "AAPL"])
    add_strategy(db, "One trade", lambda i, s: s == "AAPL" and i == 20)
    db.commit()
    view = audit.build(db, now=NOW, days=120)
    prices = {day: (float(o), float(c)) for day, o, c in db.execute(
        select(MarketPrice.price_date, MarketPrice.open, MarketPrice.close).where(MarketPrice.symbol == "AAPL"))}
    expected = prices[DAYS[25]][1] / prices[DAYS[21]][0] - 1 - 0.0025
    row = view["strategies"][0]
    assert row["scored_trades"] == 1 and row["mean_net_bps"] == round(10000 * expected, 1)


def test_contributions_split_the_window_in_date_order(db):
    market(db)
    view = audit.build(db, now=NOW, days=120)
    rows = {r["name"]: r for r in view["contributions"]}
    assert set(rows) == {"Dip one", "Dip two", "Breakout"}
    for row in rows.values():
        assert row["verdict"] in {"adds in both halves", "subtracts in both halves", "mixed"}
        assert row["first_half_bps_a_day"] is not None and row["second_half_bps_a_day"] is not None
    # identical strategies contribute identically
    assert rows["Dip one"]["first_half_bps_a_day"] == rows["Dip two"]["first_half_bps_a_day"]


def test_nothing_is_written_and_the_database_is_asked_a_handful_of_times(db):
    market(db)
    before = {table.name: db.execute(select(func.count()).select_from(table)).scalar() for table in Base.metadata.sorted_tables}
    status = {s.name: s.current_status for s in db.execute(select(Strategy)).scalars()}
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    audit.build(db, now=NOW, days=120)
    assert len(statements) <= 5
    assert not [s for s in statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
    assert not db.new and not db.dirty
    after = {table.name: db.execute(select(func.count()).select_from(table)).scalar() for table in Base.metadata.sorted_tables}
    assert before == after
    assert status == {s.name: s.current_status for s in db.execute(select(Strategy)).scalars()}
    source = inspect.getsource(audit)
    for word in ("db.add", "db.commit", "db.delete", "db.flush", "current_status =", "is_active ="):
        assert word not in source


def test_empty_database_and_failures_give_a_plain_answer(db, monkeypatch):
    assert audit.build(db, now=NOW)["status"] == "no strategies"
    db.add(Strategy(name="Lonely", strategy_type="x", parameters={}))
    db.commit()
    assert audit.build(db, now=NOW)["status"] == "no signals"

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(audit, "build", broken)
    view = audit.diversification_view(db)
    assert view["status"] == "unavailable" and "RuntimeError" in view["reason"] and view["pairs"] == []


def test_the_view_is_cached_and_open_to_viewers(db):
    market(db)
    first = audit.diversification_view(db, days=120)
    assert audit.diversification_view(db, days=120) is first
    assert required_role("GET", "/stock-paper/strategy-diversification") == "viewer"


def test_every_window_comes_from_one_read_of_the_signals_and_matches_its_own_build(db):
    market(db)
    statements = []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: statements.append(args[2]))
    windows = audit.build_windows(db, now=NOW)
    assert set(windows) == {"60", "120", "250"}
    assert len([s for s in statements if "GROUP BY strategy_signals.strategy_id, strategy_signals.symbol" in s]) == 1
    for days in (60, 120):
        assert windows[str(days)] == audit.build(db, now=NOW, days=days)
    assert windows["60"]["window"] != windows["120"]["window"]


def test_the_next_cycle_reads_only_the_days_that_are_new(db):
    """Every night read every signal of 385 days again, 40 GB after a year, for answers that cannot change."""
    market(db)
    reads, started = [], []
    event.listen(db.get_bind(), "before_cursor_execute", lambda *args: reads.append((args[2], args[3])))

    def since():
        (only,) = [params for sql, params in reads if "GROUP BY strategy_signals.strategy_id, strategy_signals.symbol" in sql]
        return str(only[-1])[:10]

    def cycle(day):
        at, kept = datetime(day.year, day.month, day.day, 22), []
        reads.clear()
        windows = audit.build_windows(db, now=at, keep=kept)
        started.append(since())
        db.add(ResearchLabReport(session=day, started_at=at, status="completed", stage="experiments", detail={"signal_days": kept}))
        db.commit()
        for days in (60, 120):       # the same answer as reading everything
            assert windows[str(days)] == audit.build(db, now=at, days=days)
        return kept

    first = cycle(DAYS[-4])
    assert first[0]["last"] == (DAYS[-4] - timedelta(days=1)).isoformat()      # the day of the cycle is not finished
    assert DAYS[-5].isoformat() in first[0]["days"] and DAYS[-4].isoformat() not in first[0]["days"]
    for day in DAYS[-3:]:
        cycle(day)
        assert started[-1] == max(d for d in DAYS if d < day).isoformat()      # from the last day not kept yet
    # A cycle that was missed is caught up, and a signal removed after its day was kept still counts.
    db.query(ResearchLabReport).filter(ResearchLabReport.session == DAYS[-2]).delete()
    db.query(StrategySignal).filter(StrategySignal.signal_time < datetime(DAYS[60].year, DAYS[60].month, DAYS[60].day)).delete()
    db.commit()
    at = datetime.combine(DAYS[-1], datetime.min.time()) + timedelta(hours=23)
    again = audit.build_windows(db, now=at)
    assert again["120"]["window"]["sessions"] == len(DAYS)


def test_the_screen_serves_the_overnight_reading_and_waits_rather_than_read_the_full_record(db, monkeypatch):
    """On production one window took 160 s to calculate inside a page request."""
    market(db)
    monkeypatch.setattr(audit, "LIVE_SIGNALS", 10)

    def must_not_run(*args, **kwargs):
        raise AssertionError("the page must not read the full signal record")

    monkeypatch.setattr(audit, "build", must_not_run)
    waiting = audit.diversification_view(db, days=60)
    assert waiting["status"] == "waiting" and "overnight" in waiting["reason"] and waiting["matrix"] is None
    kept = {"status": "ok", "independent": {"effective": 2.4}, "matrix": {"names": []}, "window": {"days": 60}}
    for day, status, views in ((8, "completed", {"60": kept}), (9, "completed", {}), (10, "suspended", {"60": {"status": "ok"}})):
        db.add(ResearchLabReport(session=date(2026, 12, day), started_at=NOW, finished_at=NOW, status=status, stage="experiments",
                                 briefing={}, detail={"views": {"strategy_diversification": views}}))
    db.commit()
    view = audit.diversification_view(db, days=60)                 # the latest completed cycle that kept one
    assert view["status"] == "ok" and view["independent"] == {"effective": 2.4}
    assert view["calculated_by"] == "overnight research cycle"
    assert audit.diversification_view(db, days=60) is view         # and it is cached
    assert audit.diversification_view(db, days=250)["status"] == "waiting"
