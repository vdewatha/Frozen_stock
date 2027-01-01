"""The price checks in front of every order, with nothing replaced (1 January deliberate-mistake run).

Most tests put a stand-in in place of ``feed_status`` or ``trusted_history``;
these call the real ones, one wrong value at a time.
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models.stock_paper  # noqa: F401  registers the paper tables
from app.core.config import settings
from app.db.base import Base
from app.models import IntradayBar, IntradayNoTradeInterval
from app.services import intraday_data, trusted_data
from app.services.trusted_data import TooFewObservations, UntrustedMarketData, validate_history, validate_intraday_readiness

UTC = timezone.utc


def _history(rows=60):
    today = datetime.now(UTC).date()
    days = [today - timedelta(days=n) for n in range(rows)][::-1]
    return pd.DataFrame({"date": [d.isoformat() for d in days], "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
                         "volume": 1000, "source": "yfinance"})


# ------------------------------------------------------------ daily bars

def test_a_plain_history_passes_and_one_day_less_is_too_short():
    validate_history(_history(60))
    with pytest.raises(TooFewObservations):
        validate_history(_history(59))


@pytest.mark.parametrize("row", [0, 30, 59])
@pytest.mark.parametrize("change", [
    {"open": 0.0, "low": 0.0},                              # a price of zero, with sound bounds
    {"open": -1.0, "high": -1.0, "low": -1.0, "close": -1.0},
    {"volume": -1},
    {"high": 10.2},                                         # below the close
    {"low": 10.2},                                          # above the open
    {"high": 8.0},
    {"close": float("nan")}, {"volume": float("inf")},
])
def test_one_bad_value_in_one_day_refuses_the_history(row, change):
    prices = _history().astype({"volume": float})
    for column, value in change.items():
        prices.loc[row, column] = value
    with pytest.raises(UntrustedMarketData) as told:
        validate_history(prices)
    assert "finite" in str(told.value) or "high/low" in str(told.value)


def test_a_day_without_trades_and_a_day_at_one_price_are_sound():
    prices = _history()
    prices.loc[5, "volume"] = 0
    prices.loc[6, ["open", "high", "low", "close"]] = 10.0
    validate_history(prices)


@pytest.mark.parametrize("value", [0.0, -5.0, float("nan"), float("inf")])
def test_an_adjusted_close_that_makes_no_sense_refuses_the_history(value):
    prices = _history().assign(adjusted_close=5.25)
    sound = trusted_data._validated_and_adjusted(prices, 60)
    assert sound["close"].iloc[-1] == pytest.approx(5.25) and sound["open"].iloc[-1] == pytest.approx(5.0)
    prices.loc[10, "adjusted_close"] = value
    with pytest.raises(UntrustedMarketData, match="adjustment factors"):
        trusted_data._validated_and_adjusted(prices, 60)


@pytest.mark.parametrize("source", [None, "yfinance"])
def test_reading_a_history_never_fills_it_with_made_up_prices(source):
    with patch.object(trusted_data, "get_price_history", return_value=(_history(), "yfinance")) as read:
        trusted_data.trusted_history(None, "SPY", require_active=False, provider_source=source)
    assert read.call_args.kwargs["auto_seed"] is False


# ----------------------------------------------------- what a refusal says, and gaps

def test_a_refusal_passes_on_the_feeds_own_reason():
    for reason, said in (("No bars are persisted", "No bars are persisted"), (None, "Intraday feed is not ready.")):
        with pytest.raises(UntrustedMarketData, match=said):
            validate_intraday_readiness(None, "SPY", status={"status": "unavailable", "unavailable_reason": reason})


def test_a_gap_earlier_in_the_session_is_refused_unless_the_caller_allows_it(monkeypatch):
    gap = {"status": "incomplete", "execution_status": "ready", "unavailable_reason": "Missing minutes"}
    with pytest.raises(UntrustedMarketData):
        validate_intraday_readiness(None, "SPY", status=gap)
    assert validate_intraday_readiness(None, "SPY", status=gap, allow_session_gaps=True) is gap
    late = gap | {"execution_status": "stale"}
    with pytest.raises(UntrustedMarketData):
        validate_intraday_readiness(None, "SPY", status=late, allow_session_gaps=True)
    # Many symbols at once: the same rule, and the strict one unless asked otherwise.
    monkeypatch.setattr(trusted_data, "get_price_histories", lambda *_: {"SPY": (_history(), "yfinance")})
    monkeypatch.setattr(trusted_data, "feed_statuses", lambda *_, **__: {"SPY": gap})
    assert isinstance(trusted_data.trusted_signal_inputs(None, ["SPY"])["SPY"], UntrustedMarketData)


# ------------------------------------------------------- one bar from the provider

def _raw(**change):
    return {"t": "2026-10-27T14:00:00Z", "o": 100, "h": 101, "l": 99, "c": 100.5, "v": 1000} | change


def test_a_sound_bar_is_read_as_it_is():
    opened, values = intraday_data._parse_bar(_raw())
    assert opened == datetime(2026, 10, 27, 14, 0, tzinfo=UTC)
    assert {k: float(v) for k, v in values.items()} == {"open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 1000}
    intraday_data._parse_bar(_raw(v=0))                       # a minute without trades
    intraday_data._parse_bar(_raw(o=100, h=100, l=100, c=100))  # one price all minute


@pytest.mark.parametrize("change", [
    {"o": 0, "l": 0}, {"l": -1}, {"v": -1}, {"v": 10.5}, {"v": float("inf")}, {"c": float("nan")},
    {"h": 100.2},                                             # below the close
    {"l": 100.2},                                             # above the open
    {"o": True}, {"v": None}, {"t": None}, {"t": "soon"},
])
def test_a_bar_with_one_impossible_value_is_refused(change):
    with pytest.raises(ValueError):
        intraday_data._parse_bar(_raw(**change))


def test_a_bar_without_a_price_is_refused():
    whole = {"time": "2026-10-27T14:00:00Z", "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 10}
    intraday_data._parse_bar(whole)
    for name in ("open", "high", "low", "close", "volume"):
        with pytest.raises(ValueError, match="Incomplete"):
            intraday_data._parse_bar({k: v for k, v in whole.items() if k != name})


def test_times_in_seconds_milliseconds_and_new_york_mean_the_same_minute():
    moment = datetime(2026, 10, 27, 14, 0, tzinfo=UTC)
    for given in (moment.timestamp(), moment.timestamp() * 1000, "2026-10-27T14:00:00Z", "2026-10-27T10:00:00"):
        assert intraday_data._parse_bar(_raw(t=given))[0] == moment


# ------------------------------------------- is the provider down, or only this request wrong

class _Answer(Exception):
    def __init__(self, status=None, response=None):
        super().__init__("x")
        if status is not None:
            self.status_code = status
        if response is not None:
            self.response = SimpleNamespace(status_code=response)


@pytest.mark.parametrize("error,down", [
    (_Answer(429), True), (_Answer(500), True), (_Answer(503), True), (_Answer(599), True),
    (_Answer(600), False), (_Answer(499), False), (_Answer(403), False), (_Answer(404), False),
    (_Answer(response=503), True), (_Answer(response=422), False),
    (TimeoutError(), True), (ConnectionError(), True), (RuntimeError("503 Service Unavailable"), True),
    (RuntimeError("403 Forbidden"), False), (ValueError("503 in a wrong place"), False), (KeyError("bars"), False),
])
def test_only_an_answer_that_means_down_counts_as_an_outage(error, down):
    """Taken for an outage, one bad symbol stops the import for all; not taken for one, a dead feed costs minutes."""
    assert intraday_data._provider_outage(error) is down


# --------------------------------------------------- is the feed good enough to trade on

OPEN = datetime(2026, 10, 27, 13, 30, tzinfo=UTC)
CLOSE = datetime(2026, 10, 27, 20, 0, tzinfo=UTC)


@pytest.fixture()
def feed(monkeypatch):
    """An IEX feed on SQLite; ``feed(first, last)`` stores every minute between, ``feed.at(now)`` reads both readers."""
    monkeypatch.setattr(settings, "active_market_data_provider", "alpaca_iex")
    monkeypatch.setattr(settings, "intraday_publication_lag_seconds", 60)
    monkeypatch.setattr(intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex")
    monkeypatch.setattr(intraday_data, "MARKET_DATA_FEED_CLASS", "iex")
    for name in ("paper_alpaca_api_key", "paper_alpaca_api_secret"):
        monkeypatch.setattr(settings, name, type(getattr(settings, name))("x"))
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        yield _Feed(db)
    engine.dispose()


class _Feed:
    def __init__(self, db):
        self.db = db

    def __call__(self, first, last, skip=()):
        minutes = [first + timedelta(minutes=n) for n in range(int((last - first).total_seconds() // 60) + 1)]
        rows = [{"t": m.isoformat(), "o": 100, "h": 101, "l": 99, "c": 100, "v": 10} for m in minutes if m not in skip]
        intraday_data.upsert_intraday_bars(self.db, "SPY", rows, ingested_at=last + timedelta(minutes=5),
                                           provider="alpaca_iex", feed_class="iex", verify_entitlement=True)

    def verified(self, at):
        self.db.query(IntradayBar).update({IntradayBar.last_verified_at: at})
        self.db.commit()

    def quiet(self, minute):
        needed = {"symbol": "SPY", "timeframe": "1m", "provider": "alpaca_iex", "feed_class": "iex", "opened_at": minute}
        for column in IntradayNoTradeInterval.__table__.columns:
            if column.name in needed or column.nullable or column.default is not None or column.primary_key or column.server_default is not None:
                continue
            kind = column.type.python_type
            needed[column.name] = minute if kind is datetime else {} if kind is dict else "x" if kind is str else 1
        self.db.add(IntradayNoTradeInterval(**needed))
        self.db.commit()

    def at(self, now, verify=True):
        if verify:
            self.verified(now)
        one = intraday_data.feed_status(self.db, "SPY", now=now)
        many = intraday_data.feed_statuses(self.db, ["SPY"], now=now)["SPY"]
        assert one == many  # the reader for one stock and the reader for all never disagree
        return one


def test_a_feed_is_ready_from_the_newest_published_minute_and_late_one_minute_before_it(feed):
    """At 10:30:00 with a minute of publication lag the newest bar due is 10:26, and 10:27 may be there early."""
    now = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
    feed(OPEN, now - timedelta(minutes=5))
    late = feed.at(now)
    assert (late["status"], late["execution_status"]) == ("incomplete", "stale")
    for minutes in (4, 3, 2):
        newest = now - timedelta(minutes=minutes)
        feed(newest, newest)
        read = feed.at(now)
        due = datetime.fromisoformat(read["expected_latest_open"])
        if newest >= due:
            assert (read["status"], read["execution_status"]) == ("ready", "ready")
    assert due == now - timedelta(minutes=3)
    unfinished = now - timedelta(minutes=1)  # a minute that cannot be complete yet
    feed(unfinished, unfinished)
    assert (feed.at(now)["status"], feed.at(now)["execution_status"]) == ("stale", "stale")


def test_behind_an_older_gap_the_newest_due_bar_still_says_whether_an_order_can_be_priced(feed):
    now, hole = datetime(2026, 10, 27, 14, 30, tzinfo=UTC), datetime(2026, 10, 27, 14, 0, tzinfo=UTC)
    feed(OPEN, now - timedelta(minutes=4), skip={hole})
    assert (feed.at(now)["status"], feed.at(now)["execution_status"]) == ("incomplete", "stale")
    feed(now - timedelta(minutes=3), now - timedelta(minutes=3))
    assert (feed.at(now)["status"], feed.at(now)["execution_status"]) == ("incomplete", "ready")


def test_the_very_first_bar_of_the_day_is_enough_while_no_other_is_due(feed):
    feed(OPEN, OPEN)
    read = feed.at(OPEN + timedelta(minutes=3))
    assert read["status"] == "ready" and read["exchange_timestamp"] == OPEN


def test_the_answer_of_the_provider_may_be_five_minutes_old_and_never_from_the_future(feed):
    now = datetime(2026, 10, 27, 14, 30, tzinfo=UTC)
    feed(OPEN, now - timedelta(minutes=2))
    for age, state in ((0, "verified"), (300, "verified"), (301, "unverified"), (-1, "unverified")):
        feed.verified(now - timedelta(seconds=age))
        read = feed.at(now, verify=False)
        assert read["entitlement_state"] == state and (read["status"] == "ready") is (state == "verified"), age


def test_the_first_minute_counts_as_a_bar_as_a_quiet_minute_and_as_a_gap(feed):
    now = datetime(2026, 10, 27, 14, 0, tzinfo=UTC)
    feed(OPEN, now - timedelta(minutes=2), skip={OPEN})
    assert feed.at(now)["missing_intervals"] == [OPEN.isoformat()]
    feed.quiet(OPEN)
    quiet = feed.at(now)
    assert quiet["status"] == "ready" and quiet["verified_no_trade_intervals"] == [OPEN.isoformat()]
    # A quiet minute the provider has not normally published yet is not listed.
    feed.quiet(datetime.fromisoformat(quiet["expected_latest_open"]) + timedelta(minutes=1))
    assert feed.at(now)["verified_no_trade_intervals"] == [OPEN.isoformat()]


def test_the_session_is_judged_as_open_until_a_minute_after_the_close(feed):
    feed(OPEN, CLOSE - timedelta(minutes=3))  # the newest bar due while the session still counts as open
    for seconds, state in ((0, ("ready", "ready")), (59, ("ready", "ready")), (60, ("incomplete", "market_closed"))):
        read = feed.at(CLOSE + timedelta(seconds=seconds))
        assert (read["status"], read["execution_status"]) == state, seconds
    feed(CLOSE - timedelta(minutes=2), CLOSE - timedelta(minutes=1))
    for later in (timedelta(seconds=60), timedelta(hours=5)):
        assert feed.at(CLOSE + later)["status"] == "market_closed"
    # Before the next open it is still yesterday that counts; at the open itself, today, with nothing due yet.
    tomorrow = OPEN + timedelta(days=1)
    assert feed.at(tomorrow - timedelta(seconds=1))["status"] == "market_closed"
    assert feed.at(tomorrow)["execution_status"] == "unavailable"


def test_a_bar_after_the_close_is_not_part_of_the_session(feed):
    feed(OPEN, CLOSE - timedelta(minutes=2))
    feed(CLOSE, CLOSE)
    read = feed.at(CLOSE + timedelta(minutes=10))
    assert read["status"] == "incomplete" and read["exchange_timestamp"] == CLOSE - timedelta(minutes=2)


def test_the_last_finished_session_is_todays_from_the_close_on():
    for now, day in ((CLOSE - timedelta(seconds=1), 26), (CLOSE, 27), (CLOSE + timedelta(hours=3), 27)):
        assert intraday_data._completed_session_bounds(now)[1].day == day


def test_which_settings_let_a_feed_price_orders():
    """Read once when the module loads, so each case needs a fresh load: in a process of its own."""
    code = """
import importlib
from app.core.config import settings
from app.services import intraday_data
for provider, broker, live in (("tradier", "simulated", False), ("alpaca_iex", "alpaca_paper", False), ("alpaca_sip", "alpaca_paper", False),
                               ("alpaca_iex", "alpaca_paper", True), ("alpaca_iex", "simulated", False), ("yahoo", "alpaca_paper", False)):
    for name, value in (("active_market_data_provider", provider), ("active_paper_broker", broker), ("allow_live_trading", live)):
        object.__setattr__(settings, name, value)
    print(int(importlib.reload(intraday_data).MARKET_DATA_EXECUTION_ELIGIBLE), end="")
"""
    ran = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert ran.stdout == "111000", ran.stderr[-500:]
