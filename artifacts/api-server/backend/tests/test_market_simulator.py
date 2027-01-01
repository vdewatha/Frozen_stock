"""The market simulator's own contract: no look-ahead, repeatable, conserved, calendar-correct, isolated.

Prices are synthetic. The runs go through the real signal cycle, ledger and
reconciliation on a throwaway SQLite file.
"""
from __future__ import annotations

import datetime as datetime_module
import socket
import time
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from app.services.exchange_sessions import session_bounds
from app.services.market_simulator import evidence, isolation, record
from app.services.market_simulator.asof import AsOfStore, LookAheadError
from app.services.market_simulator.branches import AS_LIVE, BRANCHES, decline_entry
from app.services.market_simulator.broker import ExecutionAssumptions, SimBroker
from app.services.market_simulator.clock import ET, ClockError, SimClock, cycle_times, frozen_time, sessions_between
from app.services.market_simulator.database import SimDatabase
from app.services.market_simulator.dataset import Dataset, split_adjusted
from app.services.market_simulator.engine import SimulationConfig, check_accounting, replay
from app.services.market_simulator.isolation import isolated

UTC = timezone.utc
SYMBOLS = ("SPY", "AAPL", "MSFT", "KO", "XLE")
FIRST, LAST = date(2024, 3, 4), date(2024, 3, 13)  # spans the change to daylight saving on 10 March
PERFECT = ExecutionAssumptions(0, 0, 0, 0, 0, 0, 0, 0, 1, 1)


def make_dataset(symbols=SYMBOLS, start=date(2023, 1, 3), end=date(2024, 3, 28), seed=3, vix=24.0) -> Dataset:
    """A slow rise with sharp four-day dips every few weeks, so the live rules have something to buy."""
    days = sessions_between(start, end)
    rng = np.random.default_rng(seed)
    daily = {}
    for number, symbol in enumerate(symbols):
        moves = 0.0012 + rng.normal(0, 0.006, len(days))
        for index in range(len(days)):
            if symbol != "SPY" and (index + 3 * number) % 23 in (0, 1, 2, 3, 4):
                moves[index] = -0.022 + rng.normal(0, 0.002)
        close = 80 * (1 + number / 4) * np.exp(np.cumsum(moves))
        opened = close * np.exp(rng.normal(0, 0.003, len(days)))
        frame = pd.DataFrame({
            "open": opened, "high": np.maximum(opened, close) * (1 + rng.uniform(0, 0.008, len(days))),
            "low": np.minimum(opened, close) * (1 - rng.uniform(0, 0.008, len(days))), "close": close,
            "volume": 5e6, "factor": 1.0}, index=pd.Index(days))
        daily[symbol] = frame
    return Dataset("synthetic", daily, pd.Series(vix, index=days), synthetic=True)


def make_config(**changes) -> SimulationConfig:
    base = SimulationConfig(name="test", start=FIRST, end=LAST, symbols=SYMBOLS, seed=7,
                            minutes_after_open=(6, 16, 31, 361))
    return replace(base, **changes)


@pytest.fixture(scope="module")
def dataset():
    return make_dataset()


@pytest.fixture(scope="module")
def base_run(dataset):
    return replay(make_config(), dataset)


def buys(result):
    return [row for row in result.orders if row["side"] == "buy"]


# ------------------------------------------------------------- the whole loop


def test_the_live_rules_trade_in_simulated_time(base_run):
    assert base_run.counters["halts"] == []
    assert base_run.counters["cycles"] == 4 * len(sessions_between(FIRST, LAST))
    assert buys(base_run) and base_run.fills
    assert {row["strategy"] for row in base_run.decisions if row["status"] == "submitted"} <= {
        row["strategy"] for row in base_run.lineup}
    # Live entry gates spoke for themselves: no entries in the first 15 minutes.
    early = [row for row in base_run.decisions if row["reason_code"] == "time_of_day"]
    assert early and all(row["status"] == "skipped" for row in early)


def test_same_seed_and_inputs_give_identical_output(dataset, base_run):
    again = replay(make_config(), dataset)
    assert record.output_sha256(again) == record.output_sha256(base_run)


def test_the_seed_and_the_dataset_id_matter(dataset, base_run):
    unlucky = ExecutionAssumptions(reject_probability=0.5, partial_fill_probability=0.5)
    one = replay(make_config(execution=unlucky, end=date(2024, 3, 7)), dataset)
    two = replay(make_config(execution=unlucky, end=date(2024, 3, 7), seed=8), dataset)
    assert record.output_sha256(one) != record.output_sha256(two)
    changed = make_dataset()
    changed.daily["KO"].iloc[5, 0] += 0.01
    assert changed.dataset_id != dataset.dataset_id == make_dataset().dataset_id


def test_remembering_daily_reads_changes_nothing(dataset, base_run):
    end = date(2024, 3, 6)
    slow = replay(make_config(reuse_daily_reads=False, end=end), dataset)
    assert slow.decisions == [row for row in base_run.decisions if row["session"] <= end.isoformat()]


# ----------------------------------------------------------------- look-ahead


@pytest.mark.parametrize("cut", [date(2024, 3, 8), date(2024, 3, 11)])
def test_changing_the_future_cannot_change_an_earlier_decision(dataset, base_run, cut):
    """The trap: prices, volumes and VIX after ``cut`` become nonsense; everything up to its open stays."""
    trap = make_dataset()
    for frame in trap.daily.values():
        later = frame.index > cut
        frame.loc[later, ["open", "high", "low", "close"]] *= 7
        frame.loc[later, "volume"] *= 50
        frame.loc[later, "factor"] *= 0.5
        # The cut day itself: only the open was knowable during the session.
        row = frame.loc[cut]
        frame.loc[cut, ["high", "low", "close", "volume"]] = [
            row.open * 1.4, row.open * 0.6, row.open * 1.3, 1e9]
    trap.vix[trap.vix.index >= cut] = 80.0
    assert trap.dataset_id != dataset.dataset_id
    poisoned = replay(make_config(), trap)

    def until_close(result):
        return [row for row in result.decisions if row["session"] <= cut.isoformat()]

    assert until_close(base_run) and until_close(poisoned) == until_close(base_run)
    before = [row for row in base_run.fills if row["transaction_time"][:10] < cut.isoformat()]
    assert [row for row in poisoned.fills if row["transaction_time"][:10] < cut.isoformat()] == before
    # The trap is live: later decisions do differ.
    assert poisoned.decisions != base_run.decisions


def test_reads_past_the_clock_raise(dataset):
    opened, closed = session_bounds(date(2024, 3, 8))
    clock = SimClock(opened + timedelta(minutes=16))
    store = AsOfStore(dataset, clock)
    now = clock.now
    assert store.daily_history("KO", now).index[-1] == date(2024, 3, 7)
    assert store.price("KO", now) == pytest.approx(dataset.daily["KO"].at[date(2024, 3, 8), "open"])
    assert store.vix_history(now).index[-1] == date(2024, 3, 7)
    assert store.completed_bars("KO", opened, now) == []
    for read in (lambda: store.price("KO", closed), lambda: store.daily_history("KO", closed),
                 lambda: store.daily_bar("KO", date(2024, 3, 8), now), lambda: store.vix_history(closed),
                 lambda: store.session_open("KO", date(2024, 3, 11), now),
                 lambda: store.minute_prices("KO", opened, closed, now)):
        with pytest.raises(LookAheadError):
            read()


def test_five_minute_bars_show_only_their_open_until_they_end():
    data = make_dataset(symbols=("SPY",))
    opened = session_bounds(date(2024, 3, 8))[0]
    bars = pd.DataFrame({"open": [100.0, 101.0], "high": [109.0, 109.0], "low": [90.0, 90.0], "close": [105.0, 106.0],
                         "volume": [1.0, 1.0]}, index=pd.DatetimeIndex([opened, opened + timedelta(minutes=5)]))
    data = replace(data, intraday={"SPY": bars})
    clock = SimClock(opened + timedelta(minutes=7))
    store = AsOfStore(data, clock)
    assert store.price("SPY", opened + timedelta(minutes=3)) == 100.0
    assert store.price("SPY", clock.now) == 101.0
    assert [bar.close for bar in store.completed_bars("SPY", opened - timedelta(minutes=1), clock.now)] == [105.0]


def test_a_later_dividend_is_invisible_until_it_happens():
    data = make_dataset(symbols=("KO",))
    frame, ex_day = data.daily["KO"], date(2024, 3, 11)
    frame.loc[frame.index < ex_day, "factor"] = 0.98
    before = AsOfStore(data, SimClock(session_bounds(ex_day)[0]))
    history = before.daily_history("KO", session_bounds(ex_day)[0])
    assert np.allclose(history["adjusted_close"], history["close"], rtol=1e-12)
    later = session_bounds(date(2024, 3, 12))[0]
    history = AsOfStore(data, SimClock(later)).daily_history("KO", later)
    assert history["adjusted_close"].iloc[0] == pytest.approx(0.98 * history["close"].iloc[0])
    assert history["adjusted_close"].iloc[-1] == history["close"].iloc[-1]


def test_splits_are_separated_from_dividends():
    raw = pd.Series([200.0, 202.0, 101.0, 100.0])  # a 1% dividend, then a two-for-one split
    adjusted = pd.DataFrame({name: [99.0, 101.0, 101.0, 100.0] for name in ("open", "high", "low", "close")})
    adjusted["volume"] = 1.0
    out = split_adjusted(adjusted, raw)
    assert out["close"].tolist() == pytest.approx([100.0, 101.0, 101.0, 100.0])
    assert out["factor"].tolist() == pytest.approx([0.99, 1.0, 1.0, 1.0])


# ------------------------------------------------------- broker and accounting


def flat_market(day=date(2024, 3, 8), **bar) -> Dataset:
    days = sessions_between(date(2024, 2, 1), date(2024, 3, 28))
    frame = pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 5e6, "factor": 1.0},
                         index=pd.Index(days))
    for name, value in bar.items():
        frame.loc[day, name] = value
    return Dataset("flat", {"KO": frame}, pd.Series(15.0, index=days), synthetic=True)


def make_broker(data=None, minutes=20, **assumptions):
    clock = SimClock(session_bounds(date(2024, 3, 8))[0] + timedelta(minutes=minutes))
    store = AsOfStore(data or flat_market(), clock)
    return SimBroker(store, clock, cash=Decimal("100000"), seed=1, assumptions=replace(PERFECT, **assumptions)), clock


def entry(client="a", qty="10", limit="100.00", **extra) -> dict:
    return {"symbol": "KO", "qty": qty, "side": "buy", "type": "limit", "time_in_force": "gtc",
            "client_order_id": client, "limit_price": limit, **extra}


def bracket(stop="95.00", target="104.00") -> dict:
    return {"order_class": "bracket", "stop_loss": {"stop_price": stop}, "take_profit": {"limit_price": target}}


def close_day(broker, clock):
    clock.advance_to(session_bounds(clock.now.date())[1] + timedelta(minutes=15))
    broker.advance()
    broker.end_session()


def test_accounting_is_conserved_under_rejects_delays_and_partial_fills(dataset):
    rough = ExecutionAssumptions(half_spread_bps=5, slippage_bps=5, fee_bps=3, delay_probability=0.4,
                                 reject_probability=0.5, partial_fill_probability=1.0, resting_fill_probability=0.7)
    config = make_config(execution=rough, settings={"paper_exploration_risk_fraction": 0.02})
    result = replay(config, dataset)  # every close already checks ledger == broker == fills
    assert result.counters["halts"] == [] and result.rejections
    parts = pd.Series([row["order_id"] for row in result.fills]).value_counts()
    assert parts.max() > 1  # at least one order filled in pieces
    cash = config.starting_cash - sum(
        (1 if row["side"] == "buy" else -1) * Decimal(row["qty"]) * Decimal(row["price"]) + Decimal(row["commission"])
        for row in result.fills)
    assert cash == Decimal(result.final["cash"])


def test_a_reject_changes_nothing_and_is_a_clear_refusal():
    from app.services.stock_paper_ledger import DEFINITE_REJECT_STATUSES, StockPaperUnavailable

    broker, _clock = make_broker(reject_probability=1.0)
    with pytest.raises(StockPaperUnavailable) as caught:
        broker.submit_order(entry())
    assert caught.value.status_code in DEFINITE_REJECT_STATUSES
    assert broker.orders() == [] and broker.cash == Decimal("100000") and len(broker.rejections) == 1


def test_a_delayed_order_waits_and_a_partial_fill_completes_later():
    broker, clock = make_broker(delay_probability=1.0, delay_seconds=180.0)
    broker.submit_order(entry())
    clock.advance_to(clock.now + timedelta(minutes=2))
    broker.advance()
    assert broker.fills() == []
    clock.advance_to(clock.now + timedelta(minutes=2))
    broker.advance()
    assert len(broker.fills()) == 1 and broker.holdings == {"KO": Decimal("10")}

    broker, clock = make_broker(partial_fill_probability=1.0)
    broker.submit_order(entry(**bracket()))
    clock.advance_to(clock.now + timedelta(minutes=1))
    broker.advance()
    held = broker.holdings["KO"]
    assert 0 < held < 10 and broker.orders()[0]["status"] == "partially_filled"
    close_day(broker, clock)
    assert broker.holdings == {"KO": Decimal("10")}
    check_accounting(broker, Decimal("100000"))


def test_a_bar_that_touches_stop_and_target_takes_the_stop():
    next_day = date(2024, 3, 11)
    broker, clock = make_broker(flat_market(next_day, high=110.0, low=90.0))
    broker.submit_order(entry(**bracket()))
    close_day(broker, clock)
    assert broker.holdings == {"KO": Decimal("10")}
    clock.advance_to(session_bounds(next_day)[0] + timedelta(minutes=30))
    close_day(broker, clock)
    assert broker.holdings == {} and broker.fills()[-1]["price"] == "95.00"
    entry_row, *legs = broker.orders()
    assert [leg["status"] for leg in legs] == ["canceled", "filled"]
    # Like Alpaca with nested=false: the list never says which stop belongs to which order; one order asked by name does.
    assert all(row["legs"] is None for row in (entry_row, *legs))
    asked = broker.order_by_client_id(entry_row["client_order_id"])
    assert [leg["id"] for leg in asked["legs"]] == [leg["id"] for leg in legs]
    check_accounting(broker, Decimal("100000"))


def test_a_gap_through_the_stop_fills_at_the_open_not_at_the_stop():
    next_day = date(2024, 3, 11)
    broker, clock = make_broker(flat_market(next_day, open=88.0, high=89.0, low=87.0, close=88.0))
    broker.submit_order(entry(**bracket()))
    close_day(broker, clock)
    clock.advance_to(session_bounds(next_day)[0] + timedelta(minutes=4))
    broker.advance()
    assert broker.fills()[-1]["price"] == "88.00"


def test_on_the_entry_day_only_the_stop_counts():
    broker, clock = make_broker(flat_market(high=120.0, low=99.5))
    broker.submit_order(entry(**bracket()))
    close_day(broker, clock)
    assert broker.holdings == {"KO": Decimal("10")}  # the high may have come before the entry


def test_the_broker_refuses_shorts_overdrafts_and_oversold_shares():
    from app.services.stock_paper_ledger import StockPaperUnavailable

    broker, clock = make_broker()
    with pytest.raises(StockPaperUnavailable):
        broker.submit_order(entry(qty="1001"))
    with pytest.raises(StockPaperUnavailable):
        broker.submit_order({**entry(), "side": "sell"})
    broker.submit_order(entry(**bracket()))
    clock.advance_to(clock.now + timedelta(minutes=1))
    broker.advance()
    with pytest.raises(StockPaperUnavailable):  # the live legs already hold the shares
        broker.submit_order({**entry("b"), "side": "sell"})
    broker.cancel_order(broker.orders()[1]["id"])
    broker.submit_order({**entry("c"), "side": "sell"})


@pytest.mark.parametrize("value", [-1, float("nan"), 1.2])
def test_nonsense_execution_assumptions_are_refused(value):
    with pytest.raises(ValueError):
        ExecutionAssumptions(reject_probability=value)


# ------------------------------------------------------------------- calendar


def test_half_days_holidays_and_daylight_saving():
    offsets = (4, 16, 209, 210, 361)
    half = cycle_times(date(2024, 11, 29), offsets)  # the day after Thanksgiving closes at 13:00
    assert [moment.astimezone(ET).strftime("%H:%M") for moment in half] == ["09:34", "09:46", "12:59"]
    assert cycle_times(date(2024, 11, 28), offsets) == []  # Thanksgiving
    assert cycle_times(date(2024, 3, 9), offsets) == []  # Saturday
    assert sessions_between(date(2024, 3, 28), date(2024, 4, 1)) == [date(2024, 3, 28), date(2024, 4, 1)]  # Good Friday
    winter, summer = cycle_times(date(2024, 3, 8), (0,))[0], cycle_times(date(2024, 3, 11), (0,))[0]
    assert (winter.hour, summer.hour) == (14, 13)
    assert winter.astimezone(ET).hour == summer.astimezone(ET).hour == 9


def test_a_half_day_publishes_its_bar_after_the_early_close():
    data = make_dataset(symbols=("KO",), start=date(2024, 6, 3), end=date(2024, 12, 6))
    day, early = date(2024, 11, 29), datetime(2024, 11, 29, 13, 20, tzinfo=ET)
    assert AsOfStore(data, SimClock(early)).daily_history("KO", early).index[-1] == day
    noon = datetime(2024, 11, 29, 12, 0, tzinfo=ET)
    assert AsOfStore(data, SimClock(noon)).daily_history("KO", noon).index[-1] == date(2024, 11, 27)
    result = replay(make_config(start=date(2024, 11, 27), end=date(2024, 12, 2), symbols=("KO",)), data)
    assert result.counters["halts"] == []
    assert {row["session"] for row in result.equity} == {"2024-11-27", "2024-11-29", "2024-12-02"}
    assert result.counters["cycles"] == 4 + 3 + 4


def test_vix_values_on_a_stock_holiday_do_not_break_the_boundary():
    data = make_dataset(symbols=("KO",), start=date(2024, 6, 3), end=date(2024, 12, 6))
    data = replace(data, vix=pd.Series([20.0, 21.0, 22.0], index=[
        date(2024, 11, 27), date(2024, 11, 28), date(2024, 11, 29)]))
    now = session_bounds(date(2024, 11, 29))[0]
    assert AsOfStore(data, SimClock(now)).vix_history(now).tolist() == [20.0, 21.0]


# ---------------------------------------------------------------------- clock


def test_live_code_reads_the_simulated_clock_and_gets_it_back():
    from app.services import stock_paper_autotrader, stock_paper_ledger

    clock = SimClock(datetime(2019, 7, 3, 14, 0, tzinfo=UTC))
    real = stock_paper_ledger.datetime
    with frozen_time(clock):
        assert stock_paper_ledger.datetime.now(UTC) == clock.now
        assert stock_paper_autotrader.time.time() == clock.now.timestamp()
        from datetime import date as local_date, datetime as local_datetime

        assert local_datetime.utcnow() == datetime(2019, 7, 3, 14, 0) and local_date.today() == date(2019, 7, 3)
        assert isinstance(clock.now, local_datetime) and type(local_datetime(2020, 1, 1)) is real
        clock.advance_to(clock.now + timedelta(hours=1))
        assert stock_paper_ledger.datetime.now(UTC).hour == 15
        with pytest.raises(ClockError):
            clock.advance_to(clock.now - timedelta(seconds=1))
    assert stock_paper_ledger.datetime is real is datetime_module.datetime
    assert stock_paper_autotrader.time is time
    with pytest.raises(ClockError):
        SimClock(datetime(2019, 7, 3))


def test_database_timestamps_are_simulated():
    from app.models import AuditLog
    from app.services.audit import write_audit_log

    clock = SimClock(datetime(2019, 7, 3, 14, 0, tzinfo=UTC))
    database = SimDatabase(clock)
    try:
        with isolated(database), frozen_time(clock), database.sessions() as db:
            write_audit_log(db, event_type="t", entity_type="t", action="t", status="t", message="t")
            db.commit()
            assert db.query(AuditLog).one().created_at.replace(tzinfo=UTC) == clock.now
    finally:
        database.close()
    assert not database.path.exists()


# ------------------------------------------------------------------ isolation


def test_the_simulator_cannot_reach_a_broker_the_network_or_the_app_database():
    import httpx

    from app.core.config import settings
    from app.db import session as app_session
    from app.services import stock_paper_ledger as ledger

    clock = SimClock(datetime(2024, 3, 8, 15, 0, tzinfo=UTC))
    database = SimDatabase(clock)
    keys = {name: getattr(settings, name) for name in ("alpaca_api_secret", "paper_alpaca_api_key")}
    bind, connect = app_session.SessionLocal.kw["bind"], socket.socket.connect
    try:
        with isolated(database):
            for client in (ledger.AlpacaPaperClient, ledger.TradierPaperClient, ledger.active_paper_gateway):
                with pytest.raises(isolation.BrokerBlocked):
                    client()
            with pytest.raises(isolation.BrokerBlocked):
                ledger.AlpacaPaperClient._request_response(object(), "GET", "/v2/account")
            for reach in (lambda: socket.create_connection(("127.0.0.1", 9)),
                          lambda: socket.getaddrinfo("example.com", 443),
                          lambda: socket.socket().connect(("127.0.0.1", 9)),
                          lambda: httpx.get("http://127.0.0.1:9/")):
                with pytest.raises(isolation.NetworkBlocked):
                    reach()
            with pytest.raises(isolation.DatabaseBlocked):
                app_session.engine.connect()
            with app_session.SessionLocal() as db:
                assert db.get_bind() is database.engine
            assert settings.alpaca_api_secret.get_secret_value() == ""
            assert settings.live_alpaca_api_key.get_secret_value() == ""
            assert settings.paper_broker_credentials()[0] == isolation.FAKE_FEED_KEY
    finally:
        database.close()
    # Everything is put back.
    assert socket.socket.connect is connect and app_session.SessionLocal.kw["bind"] is bind
    assert {name: getattr(settings, name) for name in keys} == keys
    with app_session.engine.connect():
        pass


def test_a_replay_runs_inside_the_walls(dataset, monkeypatch):
    """No live module opens a socket or the app database during a replay, even one that swallows errors."""
    attempts = []
    monkeypatch.setattr(isolation, "_blocked_broker", lambda *a, **k: attempts.append("broker"))
    monkeypatch.setattr(isolation, "_blocked_database", lambda *a, **k: attempts.append("database"))
    monkeypatch.setattr(isolation, "_blocked_network", lambda *a, **k: attempts.append("network"))
    replay(make_config(end=date(2024, 3, 5)), dataset)
    assert attempts == []


def test_live_trading_settings_are_refused(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "allow_live_trading", True)
    clock = SimClock(datetime(2024, 3, 8, 15, 0, tzinfo=UTC))
    database = SimDatabase(clock)
    try:
        with pytest.raises(isolation.IsolationError), isolated(database):
            pass
    finally:
        database.close()


def test_the_command_line_import_ignores_a_dotenv_and_the_environment(tmp_path):
    """A ``.env`` and exported keys in reach must not enter the settings."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    (tmp_path / ".env").write_text("ALPACA_API_KEY=from-dotenv\nDATABASE_URL=postgresql://real/db\n")
    code = ("from app.services.market_simulator import isolation; isolation.import_app_without_dotenv();"
            "from app.core.config import settings as s;"
            "print(repr(s.alpaca_api_key.get_secret_value()), s.database_url)")
    environ = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
               "ALPACA_API_SECRET": "exported", "DATABASE_URL": "postgresql://real/db"}
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=environ, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith("'' sqlite:////nonexistent/")


def test_returns_cannot_be_computed_in_protected_data(dataset):
    real = replace(dataset, synthetic=False)
    late = make_config(start=date(2024, 11, 4), end=date(2024, 11, 5))
    with pytest.raises(record.ProtectedWindowError):
        replay(late, real)
    record.assert_window_allowed(replace(late, decisions_only=True), real)


def test_a_decisions_only_record_holds_no_prices_or_outcomes(dataset, tmp_path):
    result = replay(make_config(decisions_only=True, end=date(2024, 3, 6)), dataset)
    manifest = record.write(result, dataset, tmp_path)
    assert result.equity == [] and "equity" not in result.final and "money" not in manifest["summary"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["decisions.csv.gz", "entries.csv.gz", "manifest.json"]
    assert "reference_price" not in pd.read_csv(tmp_path / "decisions.csv.gz").columns
    assert not {"price", "limit_price", "filled_avg_price"} & set(pd.read_csv(tmp_path / "entries.csv.gz").columns)
    assert manifest["label"].startswith("exploratory") and manifest["config"]["seed"] == 7


# ------------------------------------------------------------------- branches


def test_an_unchanged_fork_repeats_the_base_run(dataset, base_run):
    """A fork that changes nothing must land exactly where the base run did."""
    at = session_bounds(date(2024, 3, 8))[0] + timedelta(minutes=16)
    base = replay(make_config(), dataset, checkpoint_at=at)
    assert record.output_sha256(base) == record.output_sha256(base_run)  # taking a checkpoint is free
    try:
        fork = replay(make_config(), dataset, resume=base.checkpoint, branch=AS_LIVE)
        assert record.output_sha256(fork) == record.output_sha256(base)
    finally:
        base.checkpoint.close()


def test_declining_one_entry_changes_only_what_follows(dataset, base_run):
    taken = next(row for row in base_run.decisions if row["status"] == "submitted" and row["signal_action"] == "BUY")
    at = datetime.fromisoformat(taken["at"])
    base = replay(make_config(), dataset, checkpoint_at=at)
    try:
        fork = replay(make_config(), dataset, resume=base.checkpoint,
                      branch=decline_entry(taken["symbol"], at.date(), taken["strategy"]))
    finally:
        base.checkpoint.close()
    earlier = [row for row in base.decisions if row["at"] < taken["at"]]
    assert fork.decisions[:len(earlier)] == earlier
    declined = [row for row in fork.decisions if row["reason_code"] == "branch_declined"]
    assert declined and {row["symbol"] for row in declined} == {taken["symbol"]}
    assert not [row for row in buys(fork) if row["symbol"] == taken["symbol"]
                and row["submitted_at"][:10] == at.date().isoformat()]


def test_an_outage_stops_buys_and_the_old_branch_stops_sells_too(dataset, base_run):
    """Live sells pass a failed launch check since 26 December 2026; the named branch restores the old refusal."""
    assert any(row["status"] == "submitted" and row["signal_action"] == "SELL" for row in base_run.decisions)
    outage = evidence.Outage(session_bounds(date(2024, 3, 6))[0], session_bounds(LAST)[1], "test outage")
    config = make_config(outages=(outage,))
    during = outage.start.isoformat()

    def sent(result, side):
        return [row for row in result.decisions if row["at"] >= during and row["status"] == "submitted"
                and row["signal_action"] == side]

    live = replay(config, dataset)
    before = replay(config, dataset, branch=BRANCHES["exits_wait_for_launch_checks"])
    assert sent(live, "SELL") and sent(live, "BUY") == []
    assert sent(before, "SELL") == sent(before, "BUY") == []
    assert any(row["reason_code"] == "launch_admission" and row["signal_action"] == "SELL" for row in before.decisions)


def test_ties_by_ticker_restores_the_alphabet():
    """Live ties move from session to session; the branch always starts at the front of the alphabet."""
    from app.services import exploration_budget

    entries = [{"symbol": symbol, "strategy_type": "rule", "news": False, "exploring": True, "price": 100.0}
               for symbol in ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")]
    options = {"equity": Decimal("100000"), "budget": Decimal("1000"), "spent": Decimal("0")}

    def firsts():
        ranked = [exploration_budget.rank_entries(entries, [], session=f"2024-03-{day:02d}", **options)
                  for day in range(1, 13)]
        return {min(rows.values(), key=lambda row: row["rank"])["symbol"] for rows in ranked}

    assert len(firsts()) > 2
    patches = isolation.Patches()
    try:
        BRANCHES["ties_by_ticker"].install(patches, 0)
        assert firsts() == {"AAA"}
    finally:
        patches.undo()
    assert len(firsts()) > 2


def test_nothing_in_the_app_imports_the_simulator():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app"
    users = [str(path.relative_to(root)) for path in root.rglob("*.py")
             if "market_simulator" in path.read_text() and "market_simulator" not in path.parts]
    assert users == []


# ----------------------------------------------------------------- comparison


def test_every_difference_gets_one_class():
    from app.services.market_simulator import compare
    from app.services.market_simulator.compare import Outcome

    def of(*gates, entered=False):
        return Outcome(entered, set(gates))

    day, budget = "2026-12-16", "exploration_budget"
    cases = {
        "same_outcome": (of(entered=True), of("time_of_day", entered=True), day),
        "same_outcome_other_gate": (of("sector_cap"), of("market_gate"), day),
        "launch_outage": (of("launch_admission"), of(entered=True), day),
        "earnings_calendar": (of("earnings_blackout"), of(entered=True), day),
        "assumed_execution": (of(entered=True), of("broker_rejected"), day),
        "code_changed": (of(budget), of(entered=True), "2026-11-20"),
        "portfolio_state": (of(budget), of(entered=True), day),
        "timing": (of("time_of_day"), of(entered=True), day),
        "gate_input": (of("market_gate"), of(entered=True), day),
        "recording_began_later": (None, of("vix_gate"), "2026-12-04"),
        "signal_only_simulated": (None, of("sector_cap"), day),
        "signal_only_paper": (of("sector_cap"), None, day),
    }
    recorded = {(when, "rule_a", name): paper for name, (paper, _ours, when) in cases.items() if paper}
    # Another strategy's record shows the symbol was being read that day.
    recorded |= {(when, "shadow_b", name): of("shadow") for name, (paper, _ours, when) in cases.items() if not paper}
    recorded[(day, "rule_a", "elsewhere")] = of("sector_cap")
    simulated = {(when, "rule_a", name): ours for name, (_paper, ours, when) in cases.items() if ours}
    simulated[(day, "rule_a", "symbol_silent_on_paper")] = of("sector_cap")
    out = compare.compare(recorded, simulated, symbols=[*cases, "symbol_silent_on_paper"], strategies=["rule_a"])
    got = {row["symbol"]: row["class"] for row in out["rows"] if row["strategy"] == "rule_a"}
    assert got == {**{name: name for name in cases}, "symbol_silent_on_paper": "symbol_silent_on_paper",
                   "elsewhere": "not_simulated"}
    assert set(got.values()) == set(compare.CLASSES)
    assert sum(out["all"]["classes"].values()) == len(out["rows"])
    assert (out["tradable"]["signals"], out["tradable"]["signals_on_both"]) == (13, 9)


def test_an_order_that_never_filled_is_not_an_entry():
    """Paper's entries are fills, so an accepted order alone must not count as a match."""
    from app.services.market_simulator import compare

    sent = {"session": "2026-12-07", "strategy": "rule_a", "signal_action": "BUY", "status": "submitted",
            "order_status": "new"}
    decisions = [{**sent, "symbol": "AAPL", "at": "t1"}, {**sent, "symbol": "KO", "at": "t1"},
                 {**sent, "symbol": "KO", "at": "t2"}]
    out = compare.simulated_outcomes(decisions, [("AAPL", "t1"), ("KO", "t1")])
    assert [value.label for value in out.values()] == ["withheld: order_unfilled", "entered"]
    paper = compare.Outcome(entered=True)
    assert compare.classify(paper, out[("2026-12-07", "rule_a", "AAPL")], in_scope=True, changed={},
                            session="2026-12-07") == "assumed_execution"


def test_only_decision_columns_of_the_recorded_files_are_read(tmp_path):
    from app.services.market_simulator import compare

    pd.DataFrame([{"symbol": "KO", "strategy": "rule_a", "session": "2026-12-16", "gate": "sector_cap", "reason": "r",
                   "mode": "m", "observed_at": "x", "return_bps": 99.0}]).to_csv(tmp_path / "withheld.csv.gz")
    pd.DataFrame([{"symbol": "PG", "strategy": "rule_a", "opened": "2026-12-16T15:00", "book": "active",
                   "profit": 99.0}]).to_csv(tmp_path / "trades.csv")
    out = compare.recorded_outcomes(tmp_path, date(2026, 11, 11), date(2026, 12, 24))
    assert {key[2]: value.label for key, value in out.items()} == {"KO": "withheld: sector_cap", "PG": "entered"}
    assert not {"return_bps", "profit"} & set(compare.RECORDED_COLUMNS)


def test_settings_can_follow_their_historical_dates(dataset):
    """A budget of almost nothing from 8 March on must stop entries from that session, not before."""
    from app.core.config import settings

    budget = settings.exploration_budget_fraction
    config = make_config(dated_settings=((session_bounds(date(2024, 3, 8))[0], {"exploration_budget_fraction": 0.000001}),))
    result = replay(config, dataset)
    refused = {row["session"] for row in result.decisions if row["reason_code"] == "exploration_budget"}
    assert refused and min(refused) >= "2024-03-08"
    assert not [row for row in buys(result) if row["submitted_at"] >= "2024-03-08"]
    assert settings.exploration_budget_fraction == budget
