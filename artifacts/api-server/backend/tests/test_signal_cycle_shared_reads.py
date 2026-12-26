"""The decision cycle's shared reads decide exactly what the one-symbol-at-a-time reads decide.

Measured on 2026-12-26 with production's round-trip time: a 48-symbol cycle
took 37 s, most of it single-row reads (742 round trips). These tests compare
the shared reads with the functions they replace, on the same stored rows.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import IntradayBar, MarketPrice, Strategy
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperPosition
from app.services import intraday_data, stock_paper_autotrader as autotrader, stock_paper_ledger as ledger, trusted_data
from app.services.stock_paper_signal_batch import CYCLE_FRAMES

UTC = timezone.utc
MINUTE = timedelta(minutes=1)
OPEN = datetime(2026, 9, 14, 13, 30, tzinfo=UTC)
NOW = datetime(2026, 9, 14, 15, 0, 30, tzinfo=UTC)
CLOSED = datetime(2026, 9, 14, 22, 0, 0, tzinfo=UTC)
READY = ["READY1", "READY2", "TWOSRC"]
SYMBOLS = [*READY, "GAP", "OLDBAR", "UNVERIFIED", "NOBARS", "SHORT", "STALE", "BADPRICE", "NOHISTORY", "OUTSIDE"]


class _At(datetime):
    """The validators' clock, held at the test's instant."""

    instant = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


def _prices(symbol, days, *, last=date(2026, 9, 11), source="yahoo_chart", seed=0, broken=False):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, days)))
    for index in range(days):
        price = Decimal(str(round(float(close[index]), 4)))
        yield MarketPrice(symbol=symbol, price_date=last - timedelta(days=days - 1 - index), open=price,
                          high=price / 2 if broken and index == days - 1 else price + 1, low=price - 1, close=price,
                          adjusted_close=price * Decimal("0.99"), volume=1000 + index, source=source)


def _bars(symbol, start, end, verified, skip=()):
    cursor, index = start, 0
    while cursor < end:
        if cursor not in skip:
            yield IntradayBar(symbol=symbol, timeframe="1m", opened_at=cursor, open=100, high=101, low=99,
                              close=Decimal("100") + Decimal(index) / 100, volume=10, provider="alpaca_iex",
                              feed_class="iex", exchange_timestamp=cursor, ingested_at=cursor + 2 * MINUTE,
                              last_verified_at=verified)
        cursor, index = cursor + MINUTE, index + 1


@pytest.fixture()
def db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'cycle.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    monkeypatch.setattr(settings, "active_market_data_provider", "alpaca_iex")
    for module in (intraday_data, trusted_data):
        monkeypatch.setattr(module, "MARKET_DATA_PROVIDER", "alpaca_iex")
        monkeypatch.setattr(module, "MARKET_DATA_FEED_CLASS", "iex")
    monkeypatch.setattr(trusted_data, "datetime", _At)
    monkeypatch.setattr(type(settings), "research_alpaca_credentials", lambda self: ("key", "secret"))
    monkeypatch.setattr(intraday_data, "intraday_symbols", lambda: frozenset(SYMBOLS) - {"OUTSIDE"})
    with Session(engine) as session:
        for seed, symbol in enumerate(SYMBOLS):
            if symbol == "NOHISTORY":
                continue
            days = 30 if symbol == "SHORT" else 300
            last = date(2026, 8, 1) if symbol == "STALE" else date(2026, 9, 11)
            session.add_all(_prices(symbol, days, last=last, seed=seed, broken=symbol == "BADPRICE"))
        # A second provider with more, but older, rows: the fresher one is chosen.
        session.add_all(_prices("TWOSRC", 320, last=date(2026, 9, 1), source="yfinance", seed=99))
        for symbol in SYMBOLS:
            if symbol == "NOBARS":
                continue
            end = OPEN + (60 if symbol == "OLDBAR" else 89) * MINUTE
            verified = NOW - (timedelta(hours=3) if symbol == "UNVERIFIED" else MINUTE)
            skip = {OPEN + index * MINUTE for index in range(20, 40)} if symbol == "GAP" else ()
            session.add_all(_bars(symbol, OPEN, end, verified, skip))
        session.commit()
        yield session
    engine.dispose()


def _one_by_one(db, symbol, gaps):
    try:
        return (*trusted_data.trusted_history(db, symbol, require_active=False),
                trusted_data.trusted_intraday_observation(db, symbol, allow_session_gaps=gaps))
    except trusted_data.UntrustedMarketData as exc:
        return exc


@pytest.mark.parametrize("instant", [NOW, NOW + 20 * MINUTE, CLOSED], ids=["in-session", "feed-gone-stale", "closed"])
@pytest.mark.parametrize("gaps", [False, True], ids=["every-minute", "gaps-allowed"])
def test_shared_reads_decide_what_the_single_symbol_reads_decide(db, monkeypatch, instant, gaps):
    monkeypatch.setattr(_At, "instant", instant)
    frames = {}
    together = trusted_data.trusted_signal_inputs(db, SYMBOLS, frames=frames, allow_session_gaps=gaps)
    assert set(together) == set(SYMBOLS)
    for symbol in SYMBOLS:
        alone, shared = _one_by_one(db, symbol, gaps), together[symbol]
        if isinstance(alone, Exception):
            assert isinstance(shared, trusted_data.UntrustedMarketData) and str(shared) == str(alone), symbol
        else:
            pd.testing.assert_frame_equal(shared[0], alone[0])
            assert shared[1:] == alone[1:], symbol
            pd.testing.assert_frame_equal(frames[symbol], alone[0])
    if instant == NOW:
        usable = [symbol for symbol in SYMBOLS if not isinstance(together[symbol], Exception)]
        assert usable == READY + (["GAP"] if gaps else [])
        assert not gaps or together["GAP"][2]["session_gap"]
        assert not any("session_gap" in together[symbol][2] for symbol in READY)
        # A symbol whose minute feed is not ready still has its daily frame, for its exits.
        assert "GAP" in frames and "STALE" not in frames


def test_the_ledger_gives_the_same_inputs_and_errors(db):
    together = ledger._load_signal_inputs_many(db, SYMBOLS)
    for symbol in SYMBOLS:
        try:
            alone = ledger._load_signal_inputs(db, symbol)
        except ledger.StockPaperError as exc:
            assert type(together[symbol]) is type(exc) and str(together[symbol]) == str(exc), symbol
        else:
            pd.testing.assert_frame_equal(together[symbol][0], alone[0])
            assert together[symbol][1:] == alone[1:]


def _statements(db, work):
    seen = []
    listener = lambda conn, cursor, statement, *rest: seen.append(statement)  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        work()
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    return len(seen)


def test_the_number_of_reads_does_not_depend_on_the_number_of_symbols(db):
    few = _statements(db, lambda: trusted_data.trusted_signal_inputs(db, READY[:1]))
    many = _statements(db, lambda: trusted_data.trusted_signal_inputs(db, READY))
    assert few == many <= 8


def test_strategies_resolve_together_as_they_do_one_by_one(db):
    for name, kind, status, active in (
        ("a", "ensemble", "retired", True), ("b", "ensemble", "shadow", True), ("c", "ensemble", "research", True),
        ("d", "macd_momentum", "paper_trading_active", False), ("e", "macd_momentum", "paper_trading_active", True),
        ("f", "trend_pullback", "paused", True),
    ):
        db.add(Strategy(name=name, strategy_type=kind, parameters={}, is_active=active, current_status=status))
    db.commit()
    wanted = [(kind, scope) for kind in ("ensemble", "macd_momentum", "trend_pullback", "unknown")
              for scope in (ledger.ACTIVE_SIGNAL_STATUSES, ledger.RESEARCH_SIGNAL_STATUSES)]
    for (kind, scope), row in zip(wanted, ledger._resolve_signal_strategies(db, wanted)):
        try:
            assert row is ledger._resolve_signal_strategy(db, kind, scope)
        except ledger.StockPaperError as exc:
            assert isinstance(row, ledger.StockPaperError) and str(row) == str(exc)


def test_a_commit_does_not_make_the_cycle_read_fills_and_orders_again(db):
    db.add(StockPaperAccount(id=1, broker="alpaca_paper", broker_account_id="t", cash=1, buying_power=1, equity=1,
                             status="reconciled", raw_payload={}))
    strategy = Strategy(name="r", strategy_type="ensemble", parameters={}, is_active=True, current_status="shadow")
    db.add(strategy)
    db.flush()
    for index, (side, minute) in enumerate((("buy", 1), ("sell", 2), ("buy", 3), ("buy", 4))):
        order = StockPaperOrder(account_id=1, client_order_id=f"c{index}", symbol="READY1", side=side, quantity=2,
                                status="filled", source="scheduled", strategy_id=strategy.id)
        db.add(order)
        db.flush()
        db.add(StockPaperFill(account_id=1, order_id=order.id, broker_activity_id=f"a{index}", symbol="READY1",
                              side=side, quantity=2, price=100, filled_at=OPEN + minute * MINUTE, raw_payload={}))
    db.add(StockPaperPosition(account_id=1, symbol="READY1", quantity=4, observed_at=NOW, raw_payload={}))
    db.commit()
    types = {strategy.id: "ensemble"}
    alone = autotrader._strategy_lots(db, 1, "READY1", types)
    db.info[autotrader.CYCLE_READS] = {}
    autotrader._cycle_reads(db, 1)
    db.commit()  # what persisting the cycle's signals does
    shared = {}
    assert _statements(db, lambda: shared.update(autotrader._strategy_lots(db, 1, "READY1", types))) == 0
    assert shared["holdings"] == alone["holdings"] == {"ensemble": Decimal("4")}
    assert shared["opened_at"]["ensemble"].replace(tzinfo=None) == (OPEN + 3 * MINUTE).replace(tzinfo=None)
    assert {key: shared[key] for key in ("attributed", "buyers", "owner_ids")} == {
        key: alone[key] for key in ("attributed", "buyers", "owner_ids")}


def test_exit_checks_reuse_the_cycles_daily_frame(db):
    fresh = autotrader._daily_frame(db, "READY1")
    db.info[CYCLE_FRAMES] = frames = {}
    trusted_data.trusted_signal_inputs(db, ["READY1"], frames=frames)
    with patch.object(autotrader, "trusted_history", side_effect=AssertionError("read again")):
        reused = autotrader._daily_frame(db, "READY1")
    pd.testing.assert_frame_equal(reused, fresh)
    reused.loc[:, "close"] = 0  # a caller's own copy
    pd.testing.assert_frame_equal(autotrader._daily_frame(db, "READY1"), fresh)
    assert not autotrader._daily_frame(db, "READY2").empty  # not loaded this cycle: read as before
