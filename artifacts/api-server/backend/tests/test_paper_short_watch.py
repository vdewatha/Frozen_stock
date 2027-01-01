"""An open short that nobody checks must be covered again, or reach a person."""
from datetime import timedelta
from decimal import Decimal

import pytest

from test_paper_short_automation import OPEN, automated, bar, cycle, signal  # noqa: F401  (fixture)
from test_paper_short_pilot import setup  # noqa: F401  (fixture)
from app.models import Notification, NotificationDelivery
from app.models.paper_short_pilot import PaperShortOrder
from app.services import paper_short_automation as auto, paper_short_pilot as pilot
from app.services.notifications import trading_blocking_critical_filter
from app.services.paper_short_watch import check_short_watch

ENTRY = OPEN + timedelta(minutes=1)


@pytest.fixture
def held(automated, monkeypatch):  # noqa: F811
    """Two AAPL shares sold short at 100, and no reason to cover."""
    db, broker = automated
    opened = cycle(db, broker, ENTRY)
    broker.fill(opened["order"]["client_order_id"])
    monkeypatch.setattr(auto, "daily_signal", lambda *a, **kw: signal(enter=False))
    return db, broker


def watch(db, now):
    result = check_short_watch(db, now=now)
    db.commit()
    return result["status"]


def alerts(db):
    return [(row.status, row.severity) for row in db.query(Notification).filter_by(source="paper_short_watch")]


def test_a_watched_short_raises_nothing(held):
    db, broker = held
    assert watch(db, ENTRY + timedelta(minutes=1)) == "clear"  # just opened: no exit check has been due
    cycle(db, broker, ENTRY + timedelta(minutes=14))
    assert watch(db, ENTRY + timedelta(minutes=15)) == "clear"
    assert alerts(db) == []


def test_a_dead_worker_is_reported_once_and_the_alert_closes_when_it_is_back(held):
    db, broker = held
    cycle(db, broker, ENTRY + timedelta(minutes=2))
    assert watch(db, ENTRY + timedelta(minutes=11)) == "clear"
    for minute in (13, 18, 23):
        assert watch(db, ENTRY + timedelta(minutes=minute)) == "unwatched"
    assert alerts(db) == [("open", "critical")]
    message = db.query(Notification).filter_by(source="paper_short_watch").one().message
    assert "AAPL (2 shares)" in message and "The worker has not run." in message
    # The short pilot has its own account: the main one goes on trading.
    assert db.query(Notification).filter(trading_blocking_critical_filter()).count() == 0
    cycle(db, broker, ENTRY + timedelta(minutes=24))
    assert watch(db, ENTRY + timedelta(minutes=25)) == "clear"
    assert alerts(db) == [("resolved", "critical")]


def test_a_worker_that_runs_but_is_refused_is_reported_with_the_reason(held):
    db, broker = held
    broker.raw_account["account_blocked"] = True
    for minute in range(1, 15):
        assert cycle(db, broker, ENTRY + timedelta(minutes=minute))["status"] == "blocked"
    assert watch(db, ENTRY + timedelta(minutes=15)) == "unwatched"
    assert "Broker trading is blocked" in db.query(Notification).filter_by(source="paper_short_watch").one().message


def test_a_worker_that_died_before_it_saw_the_fill_is_reported(held):
    db, _ = held
    assert db.query(PaperShortOrder).one().filled_quantity == 0
    assert watch(db, ENTRY + timedelta(minutes=12)) == "unwatched"


def test_an_entry_the_broker_never_confirmed_counts_as_an_open_short(automated):  # noqa: F811
    db, broker = automated
    broker.failure = TimeoutError()
    cycle(db, broker, ENTRY)
    for minute in range(1, 12):
        cycle(db, broker, ENTRY + timedelta(minutes=minute))
    assert watch(db, ENTRY + timedelta(minutes=12)) == "unwatched"


def test_a_second_short_without_a_check_gets_its_own_message(held):
    db, _ = held
    assert watch(db, ENTRY + timedelta(minutes=12)) == "unwatched"
    first = db.query(PaperShortOrder).one()
    db.add(PaperShortOrder(**{column.name: getattr(first, column.name) for column in PaperShortOrder.__table__.columns
                              if column.name not in {"id", "client_order_id", "broker_order_id", "active_slot", "symbol"}},
                           client_order_id="second", symbol="MSFT", active_slot=None))
    db.query(PaperShortOrder).filter_by(symbol="MSFT").one().filled_quantity = 2
    db.commit()
    for minute in (13, 18):
        assert watch(db, ENTRY + timedelta(minutes=minute)) == "unwatched"
    assert alerts(db) == [("resolved", "critical"), ("open", "critical")]
    message = db.query(Notification).filter_by(source="paper_short_watch", status="open").one().message
    assert "AAPL (2 shares), MSFT (2 shares)" in message
    sent = [row.message for row in db.query(NotificationDelivery)]
    assert len(sent) == 2 and "MSFT" in sent[1]  # not held back as a repeat of the first


def test_outside_the_session_and_without_a_short_nothing_is_raised(held):
    db, broker = held
    cycle(db, broker, ENTRY + timedelta(minutes=2))
    assert watch(db, OPEN.replace(hour=22)) == "not_due"
    assert watch(db, (OPEN + timedelta(days=1)).replace(hour=14, minute=39)) == "not_due"  # nine minutes after the open
    db.query(PaperShortOrder).delete()
    assert watch(db, ENTRY + timedelta(hours=1)) == "clear"
    assert alerts(db) == []


def test_covers_that_were_refused_do_not_end_up_refusing_every_later_cover(held, monkeypatch):
    """Each refused cover leaves a row. Looking them all up took the preflight past its limit for good."""
    db, broker = held
    clock = [0.0]
    lookups = []
    monkeypatch.setattr(pilot, "monotonic", lambda: clock[0])
    lookup = type(broker).order_by_client_id

    def slow_lookup(client_id):
        clock[0] += 0.15
        lookups.append(client_id)
        return lookup(broker, client_id)

    monkeypatch.setattr(broker, "order_by_client_id", slow_lookup)
    ready = pilot.feed_status
    monkeypatch.setattr(pilot, "feed_status", lambda *a, **kw: {"status": "stale", "execution_status": "stale"})
    now = ENTRY
    for _ in range(40):  # two hours without a price feed, one attempt every three minutes
        now += timedelta(minutes=3)
        bar(db, now, price=104)
        assert cycle(db, broker, now)["action"] == "exit_evaluation_blocked"
    monkeypatch.setattr(pilot, "feed_status", ready)
    now += timedelta(minutes=3)
    bar(db, now, price=104)
    result = cycle(db, broker, now)
    assert (result["action"], result.get("reason")) == ("cover_short", "stop_loss"), result
    assert Decimal(broker.posts[-1]["qty"]) == 2 and broker.posts[-1]["side"] == "buy"
    assert lookups == []


def test_a_cover_on_its_way_counts_and_a_covered_short_needs_no_watching(held):
    db, broker = held
    now = ENTRY + timedelta(minutes=14)
    bar(db, now, price=104)
    sent = cycle(db, broker, now)
    assert sent["action"] == "cover_short"
    assert watch(db, now + timedelta(minutes=5)) == "clear"  # sent, not filled: the worker is at it
    assert watch(db, now + timedelta(minutes=11)) == "unwatched"
    broker.fill(sent["order"]["client_order_id"], price="104")
    cycle(db, broker, now + timedelta(minutes=12))
    assert watch(db, now + timedelta(minutes=60)) == "clear"  # nothing is short any more
    assert alerts(db) == [("resolved", "critical")]


def buy_back_in_the_dashboard(broker, when, *, quantity="2", price="104", **changes):
    """A person buys the shares back in Alpaca's own screen: a market order the app never sent."""
    raw = {"id": f"by-hand-{len(broker.book)}", "client_order_id": f"web-{len(broker.book)}", "symbol": "AAPL", "side": "buy",
           "qty": quantity, "type": "market", "limit_price": None, "time_in_force": "day", "order_class": "",
           "status": "filled", "filled_qty": quantity, "filled_avg_price": price,
           "submitted_at": when.isoformat(), **changes}
    broker.book[raw["client_order_id"]] = raw
    left = Decimal("-2") + Decimal(raw["filled_qty"])
    broker.raw_positions = [{"symbol": "AAPL", "qty": str(left), "market_value": str(left * 104)}] if left else []
    return raw


def test_shares_bought_back_by_hand_settle_the_short_and_the_pilot_goes_on(held, monkeypatch):
    db, broker = held
    cycle(db, broker, ENTRY + timedelta(minutes=2))
    assert watch(db, ENTRY + timedelta(minutes=13)) == "unwatched"
    buy_back_in_the_dashboard(broker, ENTRY + timedelta(minutes=14))
    result = cycle(db, broker, ENTRY + timedelta(minutes=15))
    assert (result["status"], result["action"]) == ("observed", "hold"), result
    assert watch(db, ENTRY + timedelta(minutes=15)) == "clear"
    assert alerts(db) == [("resolved", "critical")]
    by_hand = db.query(PaperShortOrder).filter_by(intent="cover_short").one()
    assert (by_hand.actor, by_hand.status, by_hand.filled_quantity) == ("broker-dashboard", "filled", 2)
    assert by_hand.filled_avg_price == 104
    assert len(broker.posts) == 1  # the app sent nothing for it
    monkeypatch.setattr(auto, "daily_signal", lambda *a, **kw: signal(enter=True))
    tomorrow = ENTRY + timedelta(days=1)
    assert cycle(db, broker, tomorrow)["action"] == "open_short"  # it may trade again, from the next day


def test_a_first_try_by_hand_that_bought_nothing_does_not_stop_the_pilot(held):
    db, broker = held
    cycle(db, broker, ENTRY + timedelta(minutes=2))
    buy_back_in_the_dashboard(broker, ENTRY + timedelta(minutes=13), status="canceled", filled_qty="0", filled_avg_price=None)
    buy_back_in_the_dashboard(broker, ENTRY + timedelta(minutes=14))
    assert cycle(db, broker, ENTRY + timedelta(minutes=15))["action"] == "hold"
    assert watch(db, ENTRY + timedelta(minutes=16)) == "clear"


def test_it_also_settles_when_the_worker_had_died_before_it_saw_its_own_fill(held):
    db, broker = held
    buy_back_in_the_dashboard(broker, ENTRY + timedelta(minutes=14))
    broker.book = dict(reversed(broker.book.items()))  # Alpaca lists the newest order first
    assert cycle(db, broker, ENTRY + timedelta(minutes=15))["action"] == "hold"
    assert watch(db, ENTRY + timedelta(minutes=16)) == "clear"


@pytest.mark.parametrize("changes", [
    {"side": "sell"}, {"symbol": "SPY"}, {"quantity": "3"}, {"status": "new", "filled_qty": "0", "filled_avg_price": None},
    {"order_class": "bracket"}, {"filled_qty": "0.5", "status": "canceled"}])
def test_any_other_order_of_someone_else_still_stops_the_pilot(held, changes):
    db, broker = held
    cycle(db, broker, ENTRY + timedelta(minutes=2))
    positions = broker.raw_positions
    buy_back_in_the_dashboard(broker, ENTRY + timedelta(minutes=14), **changes)
    broker.raw_positions = positions
    assert cycle(db, broker, ENTRY + timedelta(minutes=15))["status"] == "blocked"
    assert db.query(PaperShortOrder).count() == 1
