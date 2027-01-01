"""No order without a price we can trust (12-31 deliberate-mistake run).

A purchase needs a fresh minute bar that agrees with its price. The three
exceptions: a strategy that decides on daily bars, the slow book, and selling
a holding at the price Alpaca itself shows.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models import IntradayBar, Strategy, StrategySignal
from app.models.stock_paper import StockPaperPosition
from app.services import stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

D = Decimal
NOON = datetime(2026, 10, 27, 16, 0, tzinfo=UTC)
OPEN = NOON.replace(hour=13, minute=30)
SECOND = timedelta(seconds=1)
CYCLE = "scheduled_paper_signal"


@pytest.fixture()
def shop(sqlite_db):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    db.add(IntradayBar(symbol="SPY", timeframe="1m", provider=ledger.MARKET_DATA_PROVIDER, opened_at=NOON - timedelta(minutes=1), open=D("100"),
                       high=D("100"), low=D("100"), close=D("100"), volume=1, exchange_timestamp=NOON))
    db.add_all([Strategy(id=51, name="s", strategy_type="t", parameters={}), StrategySignal(id=61, strategy_id=51, symbol="SPY", action="BUY", signal_time=NOON)])
    held = StockPaperPosition(account_id=account.id, symbol="SPY", quantity=D("5"), current_price=D("100"), market_value=D("500"), observed_at=NOON, raw_payload={})
    db.add(held)
    db.commit()
    shop = SimpleNamespace(db=db, account=account, held=held, feed={"status": "ready", "execution_status": "ready"}, daily=True)

    def ask(source=CYCLE, side="buy", price="100", signal=61, symbol="SPY", now=NOON):
        """None when the order may be sent, otherwise why not."""
        answer = {"side_effect": shop.feed} if isinstance(shop.feed, Exception) else {"return_value": shop.feed}
        with patch.object(ledger, "feed_status", **answer), \
                patch("app.services.strategy_execution_policy.daily_bar_execution", side_effect=lambda row: shop.daily), \
                patch.object(ledger, "session_bounds", return_value=(OPEN, OPEN + timedelta(hours=6.5))):
            try:
                ledger._require_order_market_data(db, account, source=source, side=side, symbol=symbol, price=D(price), signal_id=signal, now=now,
                                                  label="Order")
            except ledger.StockPaperError as exc:
                return str(exc)

    shop.ask = ask
    shop.late = lambda **values: setattr(shop, "feed", {"status": "stale", "execution_status": "stale", "exchange_timestamp": NOON - timedelta(minutes=5)} | values)
    return shop


@pytest.mark.parametrize("price,allowed", [("100", True), ("LIMIT", True), ("-LIMIT", True), ("OVER", False), ("-OVER", False)])
def test_the_price_must_agree_with_the_newest_minute(shop, price, allowed):
    limit = ledger.MAX_REFERENCE_PRICE_DEVIATION
    asked = {"100": D("100"), "LIMIT": 100 * (1 + limit), "-LIMIT": 100 * (1 - limit), "OVER": 100 * (1 + limit) + D("0.01"), "-OVER": 100 * (1 - limit) - D("0.01")}[price]
    assert (shop.ask(price=str(asked)) is None) is allowed


def test_only_the_newest_minute_of_our_own_feed_counts(shop):
    for values in ({"opened_at": NOON - timedelta(minutes=9)}, {"provider": "another"}, {"timeframe": "5m"}, {"symbol": "QQQ"}):
        shop.db.add(IntradayBar(**{"symbol": "SPY", "timeframe": "1m", "provider": ledger.MARKET_DATA_PROVIDER, "opened_at": NOON, "open": D("50"), "high": D("50"),
                                   "low": D("50"), "close": D("50"), "volume": 1, "exchange_timestamp": NOON} | values))
    shop.db.commit()
    assert shop.ask() is None
    assert "no persisted reference bar" in shop.ask(symbol="XOM")


def test_a_purchase_waits_for_a_late_feed(shop):
    shop.late()
    shop.daily = False
    assert "stale/unavailable market data: stale" in shop.ask()
    shop.feed = ValueError("unknown symbol")
    assert "no approved fresh market-data symbol" in shop.ask()
    shop.feed = {"status": "ready"}  # older answers carry one status only
    assert shop.ask() is None


@pytest.mark.parametrize("values,allowed", [
    ({}, True), ({"status": "incomplete"}, True), ({"status": "disabled"}, False), ({"execution_status": "unavailable"}, False),
    ({"exchange_timestamp": None}, False), ({"exchange_timestamp": NOON}, False),  # a minute that has not ended
    ({"exchange_timestamp": NOON - timedelta(minutes=1)}, True),
    ({"exchange_timestamp": NOON - timedelta(minutes=1) - ledger.DAILY_BAR_MAX_MINUTE_BAR_AGE}, True),
    ({"exchange_timestamp": NOON - timedelta(minutes=1) - ledger.DAILY_BAR_MAX_MINUTE_BAR_AGE - SECOND}, False)])
def test_a_strategy_on_daily_bars_may_use_a_slightly_late_minute(shop, values, allowed):
    shop.late(**values)
    assert (shop.ask() is None) is allowed
    assert shop.ask(source="manual") is not None and shop.ask(signal=None) is not None and shop.ask(signal=99) is not None
    shop.daily = False
    assert shop.ask() is not None


@pytest.mark.parametrize("values,stock,bill", [
    ({}, True, True), ({"status": "incomplete"}, True, True), ({"status": "disabled"}, False, False), ({"execution_status": "unavailable"}, False, False),
    ({"exchange_timestamp": None}, False, False), ({"exchange_timestamp": NOON}, False, False), ({"exchange_timestamp": NOON - timedelta(minutes=1)}, True, True),
    ({"exchange_timestamp": NOON - timedelta(minutes=1) - ledger.BOOK_MAX_MINUTE_BAR_AGE}, True, True),
    ({"exchange_timestamp": NOON - timedelta(minutes=1) - ledger.BOOK_MAX_MINUTE_BAR_AGE - SECOND}, False, True),
    ({"exchange_timestamp": OPEN}, False, True), ({"exchange_timestamp": OPEN - SECOND}, False, False)])
def test_the_slow_book_accepts_an_older_minute_of_the_same_session(shop, values, stock, bill):
    shop.late(**values)
    with patch("app.services.target_weight_book.tbill_symbol", side_effect=lambda symbol: symbol == "SPY"):
        assert (shop.ask(source=ledger.TARGET_WEIGHT_SOURCE, signal=None) is None) is bill
    with patch("app.services.target_weight_book.tbill_symbol", return_value=False):
        assert (shop.ask(source=ledger.TARGET_WEIGHT_SOURCE, signal=None) is None) is stock
    with patch.object(ledger, "session_bounds", return_value=None):
        assert ledger._late_feed_acceptable_for_book_order(shop.feed, NOON, "SPY") is False


@pytest.mark.parametrize("feed", ["late", "unknown"])
def test_a_holding_may_be_sold_at_alpacas_own_price(shop, feed):
    shop.daily = False
    shop.late() if feed == "late" else setattr(shop, "feed", ValueError("unknown symbol"))
    for source in (CYCLE, "recovery_flatten"):
        assert shop.ask(source=source, side="sell") is None
    assert shop.ask(side="buy") and shop.ask(source="manual", side="sell")
    assert not ledger._broker_mark_prices_exit(shop.db, shop.account, ledger.TARGET_WEIGHT_SOURCE, "sell", "SPY", D("100"), NOON)
    assert shop.ask(side="sell", symbol="XOM") is not None
    limit, age = ledger.MAX_REFERENCE_PRICE_DEVIATION, ledger.EXIT_BROKER_MARK_MAX_AGE
    assert shop.ask(side="sell", price=str(100 * (1 - limit))) is None and shop.ask(side="sell", price=str(100 * (1 - limit) - D("0.01"))) is not None
    for field, good, bad in (("observed_at", NOON - age, NOON - age - SECOND), ("observed_at", NOON, NOON + SECOND), ("quantity", D("0.5"), D("0")),
                             ("current_price", D("100"), None), ("current_price", D("100"), D("0"))):
        for value, allowed in ((bad, False), (good, True)):
            setattr(shop.held, field, value)
            shop.db.commit()
            assert (shop.ask(side="sell") is None) is allowed, (field, value)


def test_only_the_slow_books_sales_need_the_checks_a_purchase_needs():
    assert ledger._sell_exits_exposure("sell", CYCLE) is True and ledger._sell_exits_exposure("sell", "manual") is True
    assert ledger._sell_exits_exposure("buy", CYCLE) is False and ledger._sell_exits_exposure("sell", ledger.TARGET_WEIGHT_SOURCE) is False
