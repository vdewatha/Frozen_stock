"""Daily-bar strategies (RSI(2), IBS) may open positions only early in the session.

The backtester fills their entries at the next session's open, so paper BUYs
are restricted to [open + start, open + end).  Every test uses fakes; nothing
reaches a broker.
"""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import Strategy, StrategySignal
from app.services import stock_paper_signal_batch as batch
from app.services.strategies.base import StrategySignalResult
from app.services.reason_codes import reason_code
from app.services.strategy_execution_policy import daily_bar_entry_window, gate_daily_bar_entry
from tests.test_stock_paper_signal_batch import _DataDouble

UTC = timezone.utc
# Thursday 2026-10-29: regular session 09:30-16:00 ET = 13:30-20:00 UTC.
OPEN = datetime(2026, 10, 29, 13, 30, tzinfo=UTC)
RSI2_PARAMS = {"symbol_scope": ["SPY", "QQQ", "IWM", "DIA"]}


@pytest.fixture(autouse=True)
def _default_window():
    """Pin the code default (5-45 min) so these tests ignore the deployed setting."""
    with patch.object(settings, "paper_daily_bar_entry_window_start_minutes", 5), \
         patch.object(settings, "paper_daily_bar_entry_window_end_minutes", 45):
        yield


def _buy(reason="always buy"):
    return StrategySignalResult(action="BUY", probability_up=0.7, probability_down=0.3,
                                confidence=0.8, reason=reason, features={"rsi": 3.0})


# ----------------------------------------------------------------- window

def test_window_defaults_to_open_plus_5_to_45_minutes():
    from app.core.config import Settings

    fields = Settings.model_fields
    assert fields["paper_daily_bar_entry_window_start_minutes"].default == 5
    assert fields["paper_daily_bar_entry_window_end_minutes"].default == 45
    assert daily_bar_entry_window(OPEN + timedelta(hours=3)) == (
        OPEN + timedelta(minutes=5), OPEN + timedelta(minutes=45))


# The deployed setting widens the window to open + 375 min (15:45 ET).
@pytest.mark.parametrize("minutes,action", [
    (4, "HOLD"), (5, "BUY"), (120, "BUY"), (300, "BUY"), (374, "BUY"), (375, "HOLD"), (385, "HOLD"),
])
def test_full_session_window_allows_entries_until_1545(minutes, action):
    with patch.object(settings, "paper_daily_bar_entry_window_end_minutes", 375):
        gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=minutes))
    assert gated.action == action
    timing = gated.features["entry_timing"]
    assert timing["window_end"].startswith("2026-10-29T15:45")
    assert timing["window_minutes_after_open"] == [5, 375]
    assert timing["in_window"] is (action == "BUY")


def test_full_session_window_is_clamped_to_an_early_close():
    with patch.object(settings, "paper_daily_bar_entry_window_end_minutes", 375):
        _start, end = daily_bar_entry_window(datetime(2026, 11, 27, 15, 0, tzinfo=UTC))
        late = gate_daily_bar_entry(_buy(), datetime(2026, 11, 27, 17, 59, tzinfo=UTC))
    assert end == datetime(2026, 11, 27, 18, 0, tzinfo=UTC)  # 13:00 ET close
    assert late.action == "BUY"


def test_no_window_on_a_holiday():
    assert daily_bar_entry_window(datetime(2026, 11, 26, 15, 0, tzinfo=UTC)) is None  # Thanksgiving


def test_window_is_clamped_to_an_early_close():
    # Day after Thanksgiving closes at 13:00 ET (18:00 UTC).
    early = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)
    with patch.object(settings, "paper_daily_bar_entry_window_end_minutes", 300):
        start, end = daily_bar_entry_window(early)
    assert start == datetime(2026, 11, 27, 14, 35, tzinfo=UTC)
    assert end == datetime(2026, 11, 27, 18, 0, tzinfo=UTC)


def test_empty_configured_window_disables_entries():
    with patch.object(settings, "paper_daily_bar_entry_window_start_minutes", 30), \
         patch.object(settings, "paper_daily_bar_entry_window_end_minutes", 30):
        assert daily_bar_entry_window(OPEN + timedelta(minutes=30)) is None
        gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=30))
    assert gated.action == "HOLD"
    assert gated.features["entry_timing"]["withheld_action"] == "BUY"


# ------------------------------------------------------------------- gate

def test_buy_inside_window_is_kept_and_records_timing():
    gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=20))
    assert gated.action == "BUY"
    assert gated.confidence == 0.8
    timing = gated.features["entry_timing"]
    assert timing["in_window"] is True
    assert timing["backtest_execution_model"] == "next_open_no_lookahead"
    assert timing["window_start"].startswith("2026-10-29T09:35")
    assert timing["window_end"].startswith("2026-10-29T10:15")
    assert timing["evaluated_at"].startswith("2026-10-29T09:50")
    assert "withheld_action" not in timing
    assert gated.features["rsi"] == 3.0


@pytest.mark.parametrize("minutes", [0, 4, 45, 120, 385])
def test_buy_before_or_after_window_is_withheld(minutes):
    gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=minutes))
    assert gated.action == "HOLD"
    assert gated.confidence < 0.55
    assert gated.features["entry_timing"]["in_window"] is False
    assert gated.features["entry_timing"]["withheld_action"] == "BUY"
    assert gated.features["rsi"] == 3.0
    assert "BUY withheld" in gated.reason


@pytest.mark.parametrize("action", ["HOLD", "SELL"])
def test_non_buy_signals_are_never_changed(action):
    signal = StrategySignalResult(action=action, probability_up=0.4, probability_down=0.6,
                                  confidence=0.7, reason="x", features={})
    gated = gate_daily_bar_entry(signal, OPEN + timedelta(hours=4))
    assert gated.action == action and gated.confidence == 0.7
    assert gated.features["entry_timing"]["in_window"] is False


# ------------------------------------------------------------------ batch

class _AlwaysBuy:
    def __init__(self, *_args, **_kwargs):
        pass

    def generate_signal(self, symbol, data):
        return _buy()


def _run_batch(now):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    batch.clear_signal_cache()
    data = _DataDouble(["SPY"])
    try:
        with Session(engine) as db:
            db.add(Strategy(name="RSI(2) Pullback", strategy_type="rsi2_pullback", parameters=dict(RSI2_PARAMS),
                            is_active=True, current_status="paper_trading_candidate"))
            db.add(Strategy(name="IBS", strategy_type="ibs_mean_reversion", parameters=dict(RSI2_PARAMS),
                            is_active=True, current_status="paper_trading_candidate"))
            db.add(Strategy(name="MA", strategy_type="moving_average_crossover", parameters={},
                            is_active=True, current_status="paper_trading_candidate"))
            db.commit()
            stack = [*data.patches(), patch("app.services.stock_paper_ledger.get_strategy", _AlwaysBuy)]
            for item in stack:
                item.start()
            try:
                outcomes, _stats = batch.generate_cycle_signals(
                    db, ["SPY"], db.query(Strategy).order_by(Strategy.id).all(), now=now)
            finally:
                for item in stack:
                    item.stop()
            features = {
                row.strategy_id: row.features for row in db.query(StrategySignal).all()
            }
            ids = {row.strategy_type: row.id for row in db.query(Strategy).all()}
        return outcomes, {slug: features[ids[slug]] for slug in ids}
    finally:
        batch.clear_signal_cache()
        engine.dispose()


def test_batch_allows_daily_bar_buys_inside_window():
    outcomes, features = _run_batch(OPEN + timedelta(minutes=10))
    assert outcomes[("SPY", "rsi2_pullback")]["signal_action"] == "BUY"
    assert outcomes[("SPY", "ibs_mean_reversion")]["signal_action"] == "BUY"
    assert features["rsi2_pullback"]["entry_timing"]["in_window"] is True
    assert features["rsi2_pullback"]["entry_timing"]["signal_bar"] is not None


@pytest.mark.parametrize("minutes", [2, 60])
def test_batch_withholds_daily_bar_buys_outside_window_only(minutes):
    outcomes, features = _run_batch(OPEN + timedelta(minutes=minutes))
    assert outcomes[("SPY", "rsi2_pullback")]["signal_action"] == "HOLD"
    assert outcomes[("SPY", "ibs_mean_reversion")]["signal_action"] == "HOLD"
    assert features["rsi2_pullback"]["entry_timing"]["withheld_action"] == "BUY"
    # Other strategies are unaffected and carry no entry-timing record.
    assert outcomes[("SPY", "moving_average_crossover")]["signal_action"] == "BUY"
    assert "entry_timing" not in features["moving_average_crossover"]


def test_withheld_buy_does_not_poison_the_signal_cache():
    _run_batch(OPEN + timedelta(minutes=60))
    outcomes, _features = _run_batch(OPEN + timedelta(minutes=10))
    assert outcomes[("SPY", "rsi2_pullback")]["signal_action"] == "BUY"


# ---------------------------------------------------------- stale signal bar

def _bars(last_day):
    import pandas as pd

    return pd.DataFrame({"date": pd.to_datetime([last_day], utc=True), "close": [100.0]})


def test_a_buy_on_the_previous_sessions_bar_is_allowed():
    # Thursday 2026-10-29: the previous session is Wednesday 2026-10-28.
    gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=20), _bars("2026-10-28"))
    assert gated.action == "BUY" and "stale_signal_bar" not in gated.features["entry_timing"]


def test_a_buy_on_an_older_bar_is_withheld_with_the_reason():
    gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=20), _bars("2026-10-26"))
    timing = gated.features["entry_timing"]
    assert gated.action == "HOLD" and timing["withheld_action"] == "BUY"
    assert "2026-10-26" in timing["stale_signal_bar"] and "2026-10-28" in timing["stale_signal_bar"]
    assert "newest daily bar is 2026-10-26" in gated.reason


@pytest.mark.parametrize("lost,withheld", [
    ("2026-10-22", "2026-10-22"), ("2026-10-15", "2026-10-15"), ("2026-10-08", None), (None, None)])
def test_a_buy_is_withheld_when_a_recent_session_has_no_daily_bar(lost, withheld):
    """A lost up day turns three down days into four; only the newest bar was checked."""
    import pandas as pd

    days = [day for day in pd.bdate_range("2026-10-01", "2026-10-28").strftime("%Y-%m-%d") if day != lost]
    bars = pd.DataFrame({"date": pd.to_datetime(days, utc=True), "close": 100.0})
    gated = gate_daily_bar_entry(_buy(), OPEN + timedelta(minutes=20), bars)
    if withheld is None:
        assert gated.action == "BUY" and "missing_daily_bars" not in gated.features["entry_timing"]
    else:
        assert gated.action == "HOLD" and gated.features["entry_timing"]["withheld_action"] == "BUY"
        assert f"no daily bar for {withheld}" in gated.reason


def test_a_holiday_is_not_a_lost_day():
    import pandas as pd

    from app.services.strategy_execution_policy import missing_signal_bars

    days = [day for day in pd.bdate_range("2026-11-16", "2026-12-02").strftime("%Y-%m-%d") if day != "2026-11-26"]
    assert missing_signal_bars(pd.DataFrame({"date": pd.to_datetime(days, utc=True)})) is None
    assert missing_signal_bars(None) is None


def test_the_previous_session_skips_weekends_and_an_unknown_bar_is_not_refused():
    from app.services.strategy_execution_policy import previous_session, stale_signal_bar
    from datetime import date

    monday = datetime(2026, 11, 2, 14, 0, tzinfo=UTC)
    assert previous_session(monday.date()) == date(2026, 10, 30)
    assert stale_signal_bar("2026-10-30", monday) is None
    assert stale_signal_bar("2026-10-29", monday) is not None
    assert stale_signal_bar(None, monday) is None


# ------------------------------------------- prices that cannot all be right

def _closes(*last, steady=30):
    import pandas as pd

    return pd.DataFrame({"close": [100.0] * steady + list(last)})


@pytest.mark.parametrize("last, live, believed", [
    ((), 100, True), ((), 80, True), ((), 79, False), ((), 125, True), ((), 126, False),
    ((70,), 100, False),                      # yesterday's row is wrong: the dip that the rules wait for
    ((50,), 50, False), ((200,), 200, False),  # half of the rows are adjusted for a split
    ((61, 61), 61, True), ((164,), 164, True),  # a very bad and a very good day, still possible
    ((10_000, 100), 100, False), ((), None, True), ((0,), 100, False), ((float("nan"),), 100, False),
])
def test_a_buy_needs_prices_that_fit_each_other_and_the_live_price(last, live, believed):
    from app.services.strategy_execution_policy import refuse_unbelievable_prices

    out = refuse_unbelievable_prices(_buy(), _closes(*last), live)
    assert (out.action == "BUY") is believed
    if not believed:
        assert out.reason.startswith("BUY withheld: price check failed") and out.features["price_check"]["problem"]
        assert reason_code(out.reason) == "price_check"


def test_an_old_jump_and_other_signals_pass_the_price_check():
    from app.services.strategy_execution_policy import refuse_unbelievable_prices

    assert refuse_unbelievable_prices(_buy(), _closes(*[200.0] * 21), 200).action == "BUY"
    sell = _buy()
    sell.action = "SELL"
    assert refuse_unbelievable_prices(sell, _closes(50), 100) is sell


def test_the_cycle_withholds_every_strategys_buy_when_the_live_price_does_not_fit(monkeypatch):
    honest = batch._prefetch_inputs
    monkeypatch.setattr(batch, "_prefetch_inputs", lambda db, symbols: {
        symbol: (prices, source, {**observation, "close": observation["close"] / 2})
        for symbol, (prices, source, observation) in honest(db, symbols).items()})
    outcomes, features = _run_batch(OPEN + timedelta(minutes=10))
    assert {row["signal_action"] for row in outcomes.values()} == {"HOLD"}
    assert all(row["price_check"]["withheld_action"] == "BUY" for row in features.values())
