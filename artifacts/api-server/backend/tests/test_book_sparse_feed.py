"""2026-11-10: the passive arm never bought VOO/SGOV.

SGOV prints on IEX only every 20+ minutes, so its feed was "incomplete"
(gaps that long are never verified as no-trade) and the book's 15-minute price
rule found no price: no tranche was ever planned, and the ledger would have
refused the orders anyway. Book orders are collared limits, so a same-session
bar up to an hour old is now accepted for them only.
"""
from datetime import datetime, timedelta, timezone

from app.services import stock_paper_ledger as ledger
from app.services import target_weight_book as twb
from tests.test_target_weight_book import REBALANCE_NOW, _bar, db  # noqa: F401  (fixture)

NOW = datetime(2026, 11, 10, 16, 30, tzinfo=timezone.utc)  # 11:30 ET


def market(latest, status="incomplete", execution_status="stale"):
    return {"status": status, "execution_status": execution_status, "exchange_timestamp": latest}


def test_sparse_feed_within_an_hour_is_acceptable_for_book_orders():
    assert ledger._late_feed_acceptable_for_book_order(market(NOW - timedelta(minutes=40)), NOW)
    assert ledger._late_feed_acceptable_for_book_order(market(NOW - timedelta(minutes=10), status="stale"), NOW)


def test_book_allowance_has_limits():
    assert not ledger._late_feed_acceptable_for_book_order(market(NOW - timedelta(minutes=75)), NOW)
    # Yesterday's last bar is never today's reference.
    assert not ledger._late_feed_acceptable_for_book_order(market(NOW - timedelta(hours=20)), NOW)
    # Outage-class states stay blocked.
    assert not ledger._late_feed_acceptable_for_book_order(
        market(NOW - timedelta(minutes=5), status="unavailable", execution_status="unavailable"), NOW)
    assert not ledger._late_feed_acceptable_for_book_order(market(None), NOW)
    # A bar stamped in the future is not trusted.
    assert not ledger._late_feed_acceptable_for_book_order(market(NOW + timedelta(minutes=5)), NOW)


def test_book_prices_from_a_bar_under_an_hour_old(db):  # noqa: F811
    _bar(db, "SGOV", "100.55", at=REBALANCE_NOW - timedelta(minutes=38))
    assert twb.latest_price(db, "SGOV", now=REBALANCE_NOW) is not None
    _bar(db, "VOO", "600", at=REBALANCE_NOW - timedelta(minutes=75))
    assert twb.latest_price(db, "VOO", now=REBALANCE_NOW) is None


def test_only_the_book_gets_the_allowance():
    source = (ledger.__file__)
    text = open(source).read()
    # One shared check, asked when an order is reserved, again when it is sent, and
    # of a rebalance's buys before its sells go out.
    assert text.count("source == TARGET_WEIGHT_SOURCE and _late_feed_acceptable_for_book_order") == 1
    assert text.count("_late_feed_acceptable_for_book_order(") == 2  # its definition and that one use
    assert text.count("    _require_order_market_data(db, account, source=") == 3
    assert text.count("_require_order_market_data(db, account, source=TARGET_WEIGHT_SOURCE, side=\"buy\"") == 1


# 2026-12-08, 12-09, 12-15: "no fresh reference price for SGOV" on the hourly
# rebalance runs. SGOV can go over an hour without an IEX print; its price
# moves about a cent a day, so any bar of today's session prices it.

def test_tbill_etf_prices_from_any_bar_of_todays_session(db):  # noqa: F811
    _bar(db, "SGOV", "100.55", at=REBALANCE_NOW - timedelta(minutes=58))
    later = REBALANCE_NOW + timedelta(hours=3)          # 13:30 ET, bar is ~4 h old
    assert float(twb.latest_price(db, "SGOV", now=later)) == 100.55
    # The equity leg keeps the one-hour rule.
    _bar(db, "VOO", "600", at=REBALANCE_NOW - timedelta(minutes=58))
    assert twb.latest_price(db, "VOO", now=later) is None


def test_tbill_etf_never_prices_from_an_earlier_session(db):  # noqa: F811
    _bar(db, "SGOV", "100.55", at=REBALANCE_NOW - timedelta(hours=20))
    assert twb.latest_price(db, "SGOV", now=REBALANCE_NOW) is None
    # A day with no session has no price either.
    saturday = datetime(2026, 11, 14, 15, 30, tzinfo=timezone.utc)
    assert twb.latest_price(db, "SGOV", now=saturday) is None


def test_ledger_admits_tbill_order_on_an_older_same_session_bar():
    old = NOW - timedelta(minutes=100)                   # 09:50 ET bar at 11:30 ET
    assert ledger._late_feed_acceptable_for_book_order(market(old), NOW, "SGOV")
    assert not ledger._late_feed_acceptable_for_book_order(market(old), NOW, "VOO")
    assert not ledger._late_feed_acceptable_for_book_order(market(old), NOW)
    # Still never yesterday's bar, a future bar, or an outage-class state.
    assert not ledger._late_feed_acceptable_for_book_order(market(NOW - timedelta(hours=20)), NOW, "SGOV")
    assert not ledger._late_feed_acceptable_for_book_order(market(NOW + timedelta(minutes=5)), NOW, "SGOV")
    assert not ledger._late_feed_acceptable_for_book_order(
        market(old, status="unavailable", execution_status="unavailable"), NOW, "SGOV")
