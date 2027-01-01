"""Unfilled app-side exit sells are cancelled and re-issued under numbered keys."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder
from app.services import entry_protections, stock_paper_autotrader as autotrader
from app.services.stock_paper_ledger import (StockPaperError, active_paper_broker_name, broker_limit_price,
                                            cancel_aged_open_exits)

UTC = timezone.utc
NOW = datetime(2026, 11, 5, 16, 40, tzinfo=UTC)  # 11:40 New York
OPEN = (datetime(2026, 11, 5, 14, 30, tzinfo=UTC), datetime(2026, 11, 5, 21, 0, tzinfo=UTC))


class _Gateway:
    def __init__(self):
        self.cancelled = []

    def cancel_order(self, broker_order_id):
        self.cancelled.append(broker_order_id)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(StockPaperAccount(
            broker=active_paper_broker_name(), broker_account_id="paper-test", activity_contract="legacy-v1",
            cash=Decimal("10000"), buying_power=Decimal("10000"), equity=Decimal("10000"), status="reconciled",
            raw_payload={}))
        session.commit()
        yield session


def _order(db, client, *, side="sell", status="new", minutes_ago=20, source=autotrader.SCHEDULED_SOURCE,
           created=None, **extra):
    order = StockPaperOrder(
        account_id=1, client_order_id=client, broker_order_id=extra.pop("broker_order_id", f"b-{client}"),
        symbol="AAPL", side=side, order_type="limit", quantity=Decimal("4"), limit_price=Decimal("352.76"),
        status=status, source=source, raw_payload={}, submitted_at=NOW - timedelta(minutes=minutes_ago),
        created_at=created or NOW - timedelta(minutes=minutes_ago), **extra)
    db.add(order)
    db.commit()
    return order


def test_only_aged_autonomous_app_side_sells_are_cancelled(db):
    stale = _order(db, "stale")
    young = _order(db, "young", minutes_ago=3)
    leg = _order(db, "leg", status="held", leg_role="stop_loss")
    manual = _order(db, "manual", source="manual_close")
    buy = _order(db, "buy", side="buy")
    # Its rest has no stop-loss while it waits, and refuses every Resume.
    partial = _order(db, "partial", status="partially_filled")
    young_partial = _order(db, "young-partial", status="partially_filled", minutes_ago=3)
    gateway = _Gateway()
    with patch("app.services.stock_paper_ledger.session_bounds", return_value=OPEN):
        cancelled = cancel_aged_open_exits(db, db.get(StockPaperAccount, 1), NOW, gateway)
    assert cancelled == [stale.id, partial.id] and gateway.cancelled == ["b-stale", "b-partial"]
    assert db.get(StockPaperOrder, stale.id).status == db.get(StockPaperOrder, partial.id).status == "pending_cancel"
    for keep in (young, young_partial, leg, manual, buy):
        assert db.get(StockPaperOrder, keep.id).status == keep.status


def test_the_sweep_can_be_disabled(db):
    _order(db, "stale")
    with patch("app.services.stock_paper_ledger.session_bounds", return_value=OPEN):
        assert cancel_aged_open_exits(db, db.get(StockPaperAccount, 1), NOW, _Gateway(), max_open_minutes=0) == []


def test_a_cancelled_exit_is_reissued_under_the_next_numbered_key(db):
    base = "scheduled-paper:2026-11-05:AAPL:rsi_mean_reversion:sell"
    assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base
    _order(db, "c1", status="canceled")  # Alpaca's spelling after reconciliation
    assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base + ":retry1"
    _order(db, "c2", status="cancelled")
    _order(db, "y", status="cancelled", created=NOW - timedelta(days=1))  # earlier session: not counted
    _order(db, "legx", status="cancelled", leg_role="take_profit")      # broker leg: not counted
    assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base + ":retry2"


def test_reissues_stop_at_the_retry_limit(db):
    for n in range(entry_protections.SELL_RETRY_LIMIT + 1):
        _order(db, f"c{n}", status="cancelled")
    with pytest.raises(StockPaperError, match="re-issued"):
        autotrader._sell_key(db, 1, "AAPL", "scheduled-paper:2026-11-05:AAPL:x:sell", NOW)


def test_sells_that_were_never_sent_do_not_use_up_the_retries(db):
    base = "scheduled-paper:2026-11-05:AAPL:x:sell"
    for n in range(entry_protections.SELL_RETRY_LIMIT + 1):
        _order(db, f"u{n}", status="cancelled", broker_order_id=None)
    assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base + ":retry9"
    assert not autotrader.exit_sells_exhausted(db, 1, "AAPL", NOW)
    for n in range(entry_protections.SELL_RETRY_LIMIT + 1):
        _order(db, f"s{n}", status="cancelled")
    assert autotrader.exit_sells_exhausted(db, 1, "AAPL", NOW)


def test_the_backup_job_takes_over_whenever_no_key_is_left(db):
    """With 25 unsent sells no number was left, and the backup job was told that tries remained."""
    for n in range(entry_protections.SELL_KEY_LIMIT + 1):
        assert not autotrader.exit_sells_exhausted(db, 1, "AAPL", NOW)
        _order(db, f"u{n}", status="cancelled", broker_order_id=None)
    with pytest.raises(StockPaperError, match="re-issued 24 times"):
        autotrader._sell_key(db, 1, "AAPL", "scheduled-paper:2026-11-05:AAPL:x:sell", NOW)
    assert autotrader.exit_sells_exhausted(db, 1, "AAPL", NOW)


def test_a_second_stop_after_buying_again_gets_its_own_key(db):
    """Same day, same price: the second stop found the first one's filled order, said "submitted" and sent nothing."""
    base = "scheduled-paper:2026-11-05:AAPL:protective_stop:sell"

    def fill(order, minutes_ago):
        db.add(StockPaperFill(
            account_id=1, order_id=order.id, broker_activity_id=f"a-{order.id}", broker_order_id=order.broker_order_id,
            symbol="AAPL", side=order.side, quantity=Decimal("4"), price=Decimal("350"), fee=Decimal("0"),
            cost_known=True, filled_at=NOW - timedelta(minutes=minutes_ago), raw_payload={}))
        db.commit()

    fill(_order(db, "b1", side="buy", status="filled"), 90)
    fill(_order(db, "s1", status="filled"), 60)
    # Nothing was bought since: a position still showing these shares must not sell them twice.
    assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base
    fill(_order(db, "b2", side="buy", status="filled"), 30)
    assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base + ":retry1"


def test_a_reissued_protective_stop_is_still_attributed_to_the_stop():
    key = entry_protections.sell_retry_key(entry_protections.protective_stop_idempotency_key("2026-11-05", "AAPL"), 3)
    client = entry_protections._client_order_id(key)
    assert entry_protections._is_protective_stop(client, "AAPL", NOW)
    assert not entry_protections._is_protective_stop(client, "MSFT", NOW)


def test_a_reissued_signal_sell_keeps_its_strategy_in_the_scorecard():
    from types import SimpleNamespace

    from app.services.paper_trade_scorecard import _ExitAttribution

    base = "scheduled-paper:2026-11-05:AAPL:rsi_mean_reversion:sell"
    order = SimpleNamespace(
        leg_role=None, source=autotrader.SCHEDULED_SOURCE, trial_id=None, symbol="AAPL",
        client_order_id=entry_protections._client_order_id(entry_protections.sell_retry_key(base, 2)),
        created_at=NOW, submitted_at=NOW, submission_attempted_at=NOW)
    assert _ExitAttribution(["rsi_mean_reversion"]).classify(order) == ("sell_signal", "rsi_mean_reversion")


def test_a_rejected_exit_is_reissued_under_the_next_key_after_the_wait(db):
    # 2026-11-17: a QQQ protective stop was rejected at 10:36 ET and its retry
    # reused the key at a new price, refused as "Idempotency key was already
    # used for a different order" on every cycle until the close.
    base = "scheduled-paper:2026-11-05:AAPL:protective_stop:sell"
    _order(db, "r1", status="rejected", minutes_ago=2, updated_at=NOW - timedelta(minutes=2))
    with patch.object(autotrader.settings, "paper_exit_reject_retry_minutes", 5):
        with pytest.raises(StockPaperError, match="rejected the last exit sell in AAPL at 11:38 ET"):
            autotrader._sell_key(db, 1, "AAPL", base, NOW)
        assert autotrader._sell_key(db, 1, "AAPL", base, NOW + timedelta(minutes=4)) == base + ":retry1"
    with patch.object(autotrader.settings, "paper_exit_reject_retry_minutes", 0):
        assert autotrader._sell_key(db, 1, "AAPL", base, NOW) == base + ":retry1"


def test_rejected_and_cancelled_exits_share_the_retry_limit(db):
    for n in range(entry_protections.SELL_RETRY_LIMIT):
        _order(db, f"c{n}", status="cancelled")
    _order(db, "r", status="rejected", minutes_ago=30, updated_at=NOW - timedelta(minutes=30))
    with pytest.raises(StockPaperError, match="re-issued"):
        autotrader._sell_key(db, 1, "AAPL", "scheduled-paper:2026-11-05:AAPL:x:sell", NOW)


@pytest.mark.parametrize(("side", "price", "sent"), [
    ("buy", "656.335", "656.34"), ("sell", "656.335", "656.33"),
    ("buy", "60.15", "60.15"), ("sell", "100", "100.00"),
    ("buy", "0.123456", "0.1235"), ("sell", "0.123456", "0.1234"),
])
def test_limit_prices_round_toward_the_marketable_side(side, price, sent):
    assert str(broker_limit_price(side, Decimal(price))) == sent


def test_the_rest_of_a_part_filled_exit_is_sold_the_same_morning(monkeypatch):
    """One share of each due sale trades, then the price stays below the limit.

    Until 2026-12-31 such an order rested until the close: no stop-loss on the
    rest for six hours, and no Resume, by hand or automatic, in that time.
    """
    import copy

    from app.services.market_simulator import crisis
    from app.services.market_simulator.crisis_broker import CrisisBroker
    from app.services.market_simulator.crisis_market import make_market

    rules = copy.deepcopy(crisis.load_rules())
    rules["scenarios"] = {"calm": {"text": "a quiet week", "shape": "none", "size": 0}}
    first_sells: set[str] = set()

    class Broker(CrisisBroker):
        def _first_sell(self, order):
            return order.side == "sell" and order.type == "limit" and not order.parent and (
                order.id in first_sells or order.symbol not in {self.order_book[i].symbol for i in first_sells})

        def _attempt(self, order, moment):
            if self._first_sell(order):
                first_sells.add(order.id)
                order.attempted = True
                price = Decimal(str(self.store.price(order.symbol, moment)))
                self._fill(order, Decimal("1"), price, moment)
            else:
                super()._attempt(order, moment)

        def _on_bar(self, order, bar):
            if order.id not in first_sells:
                super()._on_bar(order, bar)

    monkeypatch.setattr(crisis, "CrisisBroker", Broker)
    run = crisis._one(rules, "calm", 1, make_market(rules["scenarios"]["calm"], 1, rules))
    assert first_sells, [(o.submitted_at, o.side, o.symbol, o.type, o.status) for o in run.broker.order_book.values()]
    for order_id in first_sells:
        part = run.broker.order_book[order_id]
        again = [o for o in run.broker.order_book.values() if o.side == "sell" and o.symbol == part.symbol
                 and o.type == "limit" and o.id != order_id and o.submitted_at > part.submitted_at]
        assert part.status == "canceled" and part.filled == 1
        assert again and sum(o.filled for o in again) == part.qty - 1
        assert again[-1].submitted_at - part.submitted_at <= timedelta(minutes=45)
    assert not [v for v in crisis.judge(run)["violations"]]
