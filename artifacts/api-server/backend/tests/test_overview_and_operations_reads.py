"""Two reads cost the same however many symbols or signals there are, with the same answer."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import Asset, Strategy, StrategySignal
from app.services import live_operations, paper_overview

NOW = datetime(2026, 12, 15, 16, 0, tzinfo=timezone.utc)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.statements = []
        event.listen(engine, "before_cursor_execute", lambda _c, _cur, sql, *_a: session.statements.append(sql))
        yield session
    engine.dispose()


def test_the_data_feed_panel_does_not_ask_symbol_by_symbol(db):
    symbols = sorted(settings.paper_execution_symbols)[:12]
    assert len(symbols) == 12
    db.add_all([Asset(symbol=symbol, asset_type="stock", is_active=True) for symbol in symbols])
    db.commit()
    db.statements.clear()

    panel = live_operations._data_feed(db, NOW)

    assert sorted(panel["details"]["symbols"]) == symbols
    assert len(db.statements) <= 6  # was 1 + 3 a symbol
    alone = live_operations.feed_status(db, symbols[0])
    shown = panel["details"]["symbols"][symbols[0]]
    assert shown["reason"] == alone["unavailable_reason"] and shown["feed_class"] == alone["feed_class"]


def test_a_symbol_outside_the_feed_still_reports_its_own_failure(db):
    db.add_all([Asset(symbol="SPY", asset_type="stock", is_active=True), Asset(symbol="NOTINFEED", asset_type="stock", is_active=True)])
    db.commit()
    panel = live_operations._data_feed(db, NOW)
    assert panel["details"]["symbols"]["NOTINFEED"]["status"] == "unknown"
    assert panel["details"]["symbols"]["NOTINFEED"]["reason"].startswith("Feed check failed")


def test_each_strategy_shows_its_newest_recent_signal(db, monkeypatch):
    rows = [Strategy(name=name, strategy_type=name, parameters={}, current_status="paper_trading_active") for name in ("old", "busy", "tied", "silent")]
    db.add_all(rows)
    db.flush()
    old, busy, tied, _silent = rows
    start = datetime(2026, 12, 15, 10, 0)

    def signal(strategy, minute, symbol):
        db.add(StrategySignal(strategy_id=strategy.id, symbol=symbol, action="HOLD", signal_time=start + timedelta(minutes=minute), features={}))
        db.flush()

    signal(old, 0, "AAA")
    for minute in range(1, 6):
        signal(busy, minute, f"B{minute}")
    signal(tied, 6, "T1")
    signal(tied, 6, "T2")  # same moment: the later row wins
    db.commit()

    def shown():
        db.statements.clear()
        return {row["name"]: (row["last_signal"] or {}).get("symbol") for row in paper_overview.paper_overview(db)["strategies"]}

    assert shown() == {"old": "AAA", "busy": "B5", "tied": "T2", "silent": None}
    assert not any("row_number" in sql for sql in db.statements)
    monkeypatch.setattr(paper_overview, "RECENT_SIGNAL_ROWS", 3)
    assert shown() == {"old": None, "busy": "B5", "tied": "T2", "silent": None}
