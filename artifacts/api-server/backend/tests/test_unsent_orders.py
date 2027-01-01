"""Orders the broker never heard of, and an import that a database error used to stop.

A BUY refused at the last step stayed reserved: it held its cash and a
position slot, and blocked that strategy's later BUYs of the symbol. A cost
probe's refused sell kept its key, so every retry at a new price was refused
too and the share was never sold.
"""
from __future__ import annotations

import tempfile
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import Asset, IntradayBar, RiskRule
from app.models.stock_paper import StockPaperFill, StockPaperOrder, StockPaperPosition
from app.services import cost_probes, intraday_data
from app.services import stock_paper_autotrader as autotrader
from app.services import stock_paper_ledger as ledger
from app.services.entry_protections import SELL_RETRY_LIMIT
from tests.test_intraday_import_batch import MEASURED, iex, single, window  # noqa: F401  (fixture)
from tests.test_paper_exploration import session_window_around
from tests.test_reentry_keys import BASE, NOW, _entry, _key, book  # noqa: F401  (fixture)
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)
from tests.test_stock_paper_autotrader import signal_source
from tests.test_stock_paper_ledger import FakeAlpaca

UTC = timezone.utc


@pytest.fixture()
def account_db():
    now = datetime.now(UTC)
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        engine = create_engine("sqlite:///" + str(Path(tmp) / "unsent.sqlite"))
        Base.metadata.create_all(engine)
        for item in (patch.object(settings, "active_paper_broker", "alpaca_paper"),
                     patch.object(settings, "paper_broker_account_id", ""),
                     patch("app.services.stock_paper_ledger.session_bounds", return_value=session_window_around(now)),
                     patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}),
                     patch("app.services.stock_paper_ledger._validate_reference_price"),
                     patch("app.services.stock_learning_cycle.evaluate_launch_admission_prerequisites",
                           return_value={"all": {"status": "pass"}})):
            stack.enter_context(item)
        with Session(engine) as session:
            ledger.initialize_stock_paper_account(session, FakeAlpaca())
            session.add(RiskRule(name="unsent", value={"max_open_positions": 10}))
            session.commit()
            yield session, ledger.active_paper_account(session), now
        engine.dispose()


def _order(session, account, now, **values):
    row = StockPaperOrder(**{
        "account_id": account.id, "client_order_id": f"sp-{values.get('symbol', 'SPY')}-{len(session.query(StockPaperOrder).all())}",
        "symbol": "SPY", "side": "buy", "quantity": Decimal("1"), "limit_price": Decimal("90"), "order_type": "limit",
        "status": "reserved", "reserved_cash": Decimal("90"), "source": autotrader.SCHEDULED_SOURCE,
        "created_at": now - timedelta(minutes=10), **values})
    session.add(row)
    session.commit()
    return row


# ------------------------------------------------------------ the trading cycle

def _cycle(session, dispatch):
    from app.models import Strategy

    if not session.query(Strategy).count():  # equity high enough for a whole share
        session.add(Strategy(name="ma", strategy_type="moving_average_crossover", is_active=True,
                             current_status="paper_trading_active", parameters={}))
        ledger.active_paper_account(session).equity = Decimal("100000")
        session.add(Asset(symbol="AAPL", name="AAPL", asset_type="stock", is_active=True))
        session.commit()

    def reserve(db_, **kwargs):
        return _order(db_, ledger.active_paper_account(db_), datetime.now(UTC), symbol=kwargs["symbol"],
                      created_at=datetime.now(UTC), client_order_id=kwargs["idempotency_key"],
                      strategy_id=session.query(Strategy).one().id)

    with patch.object(settings, "paper_execution_symbols", ["AAPL"]), \
         patch.object(autotrader, "_is_regular_session", return_value=True), \
         patch.object(autotrader, "_entry_refusal", return_value=(None, {})), \
         patch.object(autotrader, "_tag_signal"), \
         patch.object(autotrader, "reserve_stock_paper_order", side_effect=reserve), \
         patch.object(autotrader, "dispatch_reserved_order", side_effect=dispatch), \
         signal_source(False, return_value={"signal_id": None, "signal_action": "BUY", "reference_price": "100"}):
        return autotrader.run_stock_paper_signal_cycle(session)


@pytest.mark.parametrize("error,status", [(ledger.StockPaperError("feed went stale"), "blocked"),
                                          (RuntimeError("connection lost"), "failed")])
def test_a_buy_refused_at_the_last_step_gives_its_cash_back_and_can_be_tried_again(account_db, error, status):
    session, _, _ = account_db
    first = _cycle(session, error)
    assert [row["status"] for row in first["results"]] == [status], [row.get("reason") for row in first["results"]]
    order = session.query(StockPaperOrder).one()
    assert order.status == "cancelled" and order.reserved_cash == 0

    second = _cycle(session, lambda db_, order_id: SimpleNamespace(id=order_id, status="accepted"))
    assert [row["status"] for row in second["results"]] == ["submitted"], second["results"]
    keys = [row.client_order_id for row in session.query(StockPaperOrder).order_by(StockPaperOrder.id)]
    assert keys[1] == f"{keys[0]}:retry1"


def test_a_buy_that_may_have_reached_the_broker_is_never_released(account_db):
    session, _, _ = account_db

    def attempted(db_, order_id):
        row = db_.get(StockPaperOrder, order_id)
        row.status, row.submission_attempted_at = "submitting", datetime.now(UTC)
        db_.commit()
        raise ledger.StockPaperError("no answer")

    _cycle(session, attempted)
    order = session.query(StockPaperOrder).one()
    assert order.status == "submitting" and order.reserved_cash == Decimal("90")


def test_the_sweep_releases_only_old_buys_of_the_cycle_that_were_never_sent(account_db):
    session, account, now = account_db
    old = _order(session, account, now)
    kept = [_order(session, account, now, symbol="AAA", created_at=now - timedelta(minutes=2)),
            _order(session, account, now, symbol="BBB", side="sell"),
            _order(session, account, now, symbol="CCC", source="manual_close"),
            _order(session, account, now, symbol="DDD", broker_order_id="b-1"),
            _order(session, account, now, symbol="EEE", submission_attempted_at=now)]
    assert autotrader.release_abandoned_buys(session, account, now) == [old.id]
    assert old.status == "cancelled" and old.reserved_cash == 0
    assert {row.status for row in kept} == {"reserved"}


def test_a_close_that_was_prepared_and_forgotten_no_longer_blocks_every_later_sale(account_db):
    """The press that sends it is gone after a reload, and nothing else ever sent or dropped it."""
    from app.api.stock_paper import dispatch_order
    from fastapi import Request

    session, account, now = account_db
    session.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"), current_price=Decimal("90"),
                                   average_entry_price=Decimal("90"), observed_at=now, raw_payload={}))
    forgotten = _order(session, account, now, side="sell", source="manual_close", reserved_cash=Decimal("0"),
                       created_at=now - timedelta(minutes=11))
    fresh = _order(session, account, now, symbol="AAA", source="manual_control_room", created_at=now - timedelta(minutes=9))
    with pytest.raises(ledger.StockPaperError, match="short position"):
        ledger.reserve_full_close(session, "SPY", "close-again-0001")

    result = _cycle(session, lambda *a, **k: None)
    assert result["dropped_operator_orders"] == [forgotten.id]
    assert (forgotten.status, fresh.status) == ("cancelled", "reserved")
    assert ledger.reserve_full_close(session, "SPY", "close-again-0002").status == "reserved"
    request = Request({"type": "http", "headers": [], "state": {}})
    assert dispatch_order(forgotten.id, request, session)["action"] == "dropped"


def test_a_buy_the_broker_never_saw_is_not_counted_as_an_entry(book, monkeypatch):  # noqa: F811
    session, account, strategy, orders = book
    monkeypatch.setattr(settings, "paper_max_entries_per_symbol_per_day", 1)
    for number in range(SELL_RETRY_LIMIT):
        assert _key(session, account, strategy) == (f"{BASE}:retry{number}" if number else BASE)
        row = _entry(orders, strategy, "cancelled", NOW - timedelta(minutes=30))
        row.submission_attempted_at = row.broker_order_id = None
        session.flush()
    with pytest.raises(autotrader.EntryRetryBlocked, match="before they reached the broker"):
        _key(session, account, strategy)


# ------------------------------------------------------------ cost probes

@pytest.fixture()
def probe_db(account_db):
    session, account, now = account_db
    with ExitStack() as stack:
        for item in (patch.object(settings, "cost_probe_per_week", 5),
                     patch.object(settings, "paper_exit_reject_retry_minutes", 5),
                     patch.object(cost_probes, "START_WINDOW", (datetime.min.time(), datetime.max.time())),
                     patch.object(cost_probes, "planned_weekdays", return_value=[0]),
                     # Time enough before the close to sell the share again the same day.
                     patch("app.services.intraday_data.session_bounds", return_value=(now - timedelta(hours=1), now + timedelta(hours=3))),
                     patch.object(cost_probes, "probe_symbols", return_value=["SPY"]),
                     patch.object(cost_probes, "_latest_close", side_effect=lambda *_: prices["close"])):
            stack.enter_context(item)
        yield session, account, now


prices = {"close": Decimal("90")}


def _bought(session, account, now):
    """A probe whose buy filled an hour ago."""
    day = now.date().isoformat()
    buy_key, sell_key = cost_probes.probe_key(day, "SPY", "buy"), cost_probes.probe_key(day, "SPY", "sell")
    buy = _order(session, account, now, status="filled", source=ledger.PROBE_SOURCE, reserved_cash=Decimal("0"),
                 client_order_id=cost_probes.probe_client_order_id(buy_key), broker_order_id="b-buy")
    session.add_all([
        StockPaperFill(account_id=account.id, order_id=buy.id, broker_activity_id="f-buy", raw_payload={}, symbol="SPY", side="buy",
                       quantity=Decimal("1"), price=Decimal("90"), filled_at=now - timedelta(hours=1)),
        StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"), average_entry_price=Decimal("90"),
                           current_price=Decimal("90"), observed_at=now, raw_payload={})])
    cost_probes._audit(session, cost_probes.ACTION_BUY, {
        "buy_key": buy_key, "sell_key": sell_key, "buy_order_id": buy.id, "symbol": "SPY", "session": day,
        "started_at": (now - timedelta(hours=1)).isoformat()}, "probe")
    session.commit()
    return buy


def _sells(session):
    return session.query(StockPaperOrder).filter_by(side="sell").order_by(StockPaperOrder.id).all()


def test_a_refused_probe_sell_is_released_and_tried_again_at_the_new_price(probe_db):
    session, account, now = probe_db
    _bought(session, account, now)
    prices["close"] = Decimal("90")
    with patch.object(ledger, "dispatch_reserved_order", side_effect=ledger.StockPaperError("feed went stale")):
        assert cost_probes.run_probe_cycle(session, now=now)["status"] == "blocked"
    assert [row.status for row in _sells(session)] == ["cancelled"]
    prices["close"] = Decimal("91")
    with patch.object(ledger, "dispatch_reserved_order", side_effect=lambda db_, oid: session.get(StockPaperOrder, oid)):
        assert cost_probes.run_probe_cycle(session, now=now)["status"] == "sell_submitted"
    first, second = _sells(session)
    assert second.limit_price == Decimal("91") and second.client_order_id != first.client_order_id


def test_a_probe_sell_left_reserved_by_a_crash_is_replaced_not_reused(probe_db):
    session, account, now = probe_db
    _bought(session, account, now)
    key = cost_probes.probe_key(now.date().isoformat(), "SPY", "sell")
    _order(session, account, now, side="sell", source=ledger.PROBE_SOURCE, reserved_cash=Decimal("0"),
           client_order_id=cost_probes.probe_client_order_id(key))
    prices["close"] = Decimal("91")
    with patch.object(ledger, "dispatch_reserved_order", side_effect=lambda db_, oid: session.get(StockPaperOrder, oid)):
        assert cost_probes.run_probe_cycle(session, now=now)["status"] == "sell_submitted"
    assert [row.status for row in _sells(session)] == ["cancelled", "reserved"]


def test_a_rejected_probe_sell_waits_and_is_then_sent_again(probe_db):
    session, account, now = probe_db
    _bought(session, account, now)
    key = cost_probes.probe_key(now.date().isoformat(), "SPY", "sell")
    row = _order(session, account, now, side="sell", source=ledger.PROBE_SOURCE, status="rejected",
                 reserved_cash=Decimal("0"), client_order_id=cost_probes.probe_client_order_id(key), broker_order_id="b-s")
    row.updated_at = now - timedelta(minutes=1)
    session.commit()
    assert "waiting to retry" in cost_probes.run_probe_cycle(session, now=now)["reason"]
    row.updated_at = now - timedelta(minutes=6)
    session.commit()
    with patch.object(ledger, "dispatch_reserved_order", side_effect=lambda db_, oid: session.get(StockPaperOrder, oid)):
        assert cost_probes.run_probe_cycle(session, now=now)["status"] == "sell_submitted"
    assert len(_sells(session)) == 2


def test_a_probe_sell_the_broker_holds_is_left_alone(probe_db):
    session, account, now = probe_db
    _bought(session, account, now)
    key = cost_probes.probe_key(now.date().isoformat(), "SPY", "sell")
    _order(session, account, now, side="sell", source=ledger.PROBE_SOURCE, status="accepted",
           reserved_cash=Decimal("0"), client_order_id=cost_probes.probe_client_order_id(key), broker_order_id="b-s")
    assert cost_probes.run_probe_cycle(session, now=now)["status"] == "waiting_for_sell_fill"
    assert [row.status for row in _sells(session)] == ["accepted"]


def test_a_refused_probe_buy_is_released_and_a_crashed_one_is_swept(probe_db):
    session, account, now = probe_db
    prices["close"] = Decimal("90")
    with patch.object(ledger, "dispatch_reserved_order", side_effect=ledger.StockPaperError("kill switch")):
        assert cost_probes.run_probe_cycle(session, now=now)["status"] == "blocked"
    first = session.query(StockPaperOrder).one()
    assert first.status == "cancelled" and first.reserved_cash == 0
    crashed = _order(session, account, now, symbol="QQQ", source=ledger.PROBE_SOURCE)
    prices["close"] = Decimal("91")
    with patch.object(ledger, "dispatch_reserved_order", side_effect=lambda db_, oid: session.get(StockPaperOrder, oid)):
        assert cost_probes.run_probe_cycle(session, now=now)["status"] == "buy_submitted"
    assert crashed.status == "cancelled"
    assert session.query(StockPaperOrder).filter_by(symbol="SPY").count() == 2


# ------------------------------------------------------------ the price import

def test_a_database_error_on_one_symbol_does_not_stop_the_others(iex, monkeypatch, capsys):  # noqa: F811
    """A failed statement leaves the transaction unusable; the symbols after it must still be stored."""
    symbols = ["AAA", "BBB", "CCC"]
    monkeypatch.setattr(settings, "paper_execution_symbols", symbols)
    monkeypatch.setattr(intraday_data, "_store_newest_window", lambda *_a, **_k: {})
    store = intraday_data.upsert_intraday_bars

    def failing(session, symbol, *args, **kwargs):
        if symbol == "BBB":
            session.add(IntradayBar())  # refused by the table, as a real constraint would
            session.flush()
        return store(session, symbol, *args, **kwargs)

    monkeypatch.setattr(intraday_data, "upsert_intraday_bars", failing)
    for minute in range(3):  # the starting symbol rotates by the minute
        with Session(iex) as session:
            result = intraday_data.ingest_intraday(session, symbols, now=MEASURED + timedelta(minutes=minute))
        rows = {row["symbol"]: row for row in result["results"]}
        assert rows["BBB"]["failure_class"] == "database" and "own database" in rows["BBB"]["unavailable_reason"]
        assert {rows["AAA"]["status"], rows["CCC"]["status"]}.isdisjoint({"unavailable"}), rows
    assert "BBB failed (database, IntegrityError)" in capsys.readouterr().out
