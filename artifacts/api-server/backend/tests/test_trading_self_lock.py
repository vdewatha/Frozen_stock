"""2026-12-14 outage: one crashed signal cycle stopped every order for three sessions.

Three pieces: the cycle's position snapshot survives reconciliation deleting a
closed position, the cycle's own failure alert closes when the cycle next runs
to its end, and the feed alert no longer fires at every open.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models import IntradayBar, Notification
from app.models.stock_paper import StockPaperAccount, StockPaperPosition
from app.services import operations_health as ops
from app.services import stock_paper_autotrader as autotrader
from app.services.notifications import create_notification, trading_blocking_critical_filter
from app.services.stock_paper_ledger import active_paper_broker_name
from app.tasks import jobs

UTC = timezone.utc
OPEN = datetime(2026, 9, 11, 13, 30, tzinfo=UTC)  # Friday 09:30 ET


@pytest.fixture
def engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return engine


def _account(db):
    row = StockPaperAccount(
        broker=active_paper_broker_name(), broker_account_id="paper", cash=Decimal("1"),
        buying_power=Decimal("1"), equity=Decimal("1"), status="reconciled", raw_payload={},
    )
    db.add(row)
    db.commit()
    return row


def test_cycle_position_snapshot_survives_the_row_being_deleted(engine):
    with Session(engine) as db, Session(engine) as reconciler:
        account = _account(db)
        db.add(StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal("1"),
                                  observed_at=OPEN, raw_payload={}))
        db.commit()
        account_id = account.id
        db.info[autotrader.CYCLE_READS] = {}
        held = autotrader._position(db, account_id, "SPY")
        assert held.quantity == Decimal("1")

        # Reconciliation, in another session, sees the position closed.
        reconciler.query(StockPaperPosition).filter_by(symbol="SPY").delete()
        reconciler.commit()
        db.commit()  # the cycle commits between orders; this used to expire the row

        again = autotrader._position(db, account_id, "SPY")
        assert again.quantity == Decimal("1")  # the cycle's snapshot, not ObjectDeletedError
        assert autotrader._held_outside_cycle(db, account, set(), set()) == {"SPY"}


def _run(engine, result):
    factory = sessionmaker(bind=engine)
    with patch.object(jobs, "SessionLocal", factory):
        return jobs._run_job("paper_trading_signal_job", lambda db: result)


def _open_alert(engine):
    with Session(engine) as db:
        create_notification(
            db, category="scheduled_job", severity="critical", source="paper_trading_signal_job",
            title="Scheduled job failed: paper_trading_signal_job", message="ObjectDeletedError",
            entity_type="job", payload={}, commit=True,
        )


def _blocking(engine) -> int:
    with Session(engine) as db:
        return db.query(Notification).filter(trading_blocking_critical_filter()).count()


def test_cycle_that_ran_with_refused_orders_closes_its_own_failure_alert(engine):
    _open_alert(engine)
    assert _blocking(engine) == 1
    _run(engine, {"status": "partially_complete", "job": "paper_trading_signal_job"})
    assert _blocking(engine) == 0


def test_acknowledged_signal_failure_clears_only_on_recovery(engine):
    from app.services.notifications import acknowledge_notification

    _open_alert(engine)
    with Session(engine) as db:
        acknowledge_notification(db, db.query(Notification).one().id)
    _run(engine, {"status": "skipped"})
    assert _blocking(engine) == 1
    _run(engine, {"status": "partially_complete"})
    assert _blocking(engine) == 0


def test_skipped_cycle_leaves_the_failure_alert_open(engine):
    _open_alert(engine)
    _run(engine, {"status": "skipped", "reason": "regular market session is closed"})
    assert _blocking(engine) == 1


def _bar(db, opened_at):
    db.add(IntradayBar(
        symbol="SPY", timeframe="1m", opened_at=opened_at, open=Decimal("1"), high=Decimal("1"),
        low=Decimal("1"), close=Decimal("1"), volume=1, provider=ops._feed_provider(),
        feed_class="iex", exchange_timestamp=opened_at, ingested_at=opened_at,
    ))
    db.commit()


def test_feed_alert_waits_for_the_limit_after_the_open(engine):
    with Session(engine) as db, patch.object(ops, "latest_intraday_import_run", return_value=None):
        _bar(db, OPEN - timedelta(hours=17, minutes=31))  # yesterday's last bar
        at_open = ops._intraday_feed_condition(db, OPEN, True, OPEN)
        assert at_open["active"] is False
        in_grace = ops._intraday_feed_condition(db, OPEN + timedelta(minutes=5), True, OPEN)
        assert in_grace["active"] is False
        late = ops._intraday_feed_condition(db, OPEN + timedelta(minutes=6), True, OPEN)
        assert late["active"] is True and "min old" in late["message"]


def test_feed_alert_still_fires_mid_session(engine):
    with Session(engine) as db, patch.object(ops, "latest_intraday_import_run", return_value=None):
        now = OPEN + timedelta(hours=2)
        _bar(db, now - timedelta(minutes=10))
        assert ops._intraday_feed_condition(db, now, True, OPEN)["active"] is True
        _bar(db, now - timedelta(minutes=2))
        assert ops._intraday_feed_condition(db, now, True, OPEN)["active"] is False


def _frames():
    import numpy as np
    import pandas as pd

    frames = {}
    for seed, symbol in enumerate(("SPY", "AAPL", "MSFT")):
        rng = np.random.default_rng(seed)
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.015, 900)))
        frames[symbol] = pd.DataFrame({
            "date": pd.bdate_range("2015-01-02", periods=900).strftime("%Y-%m-%d"),
            "open": close * 0.999, "high": close * 1.01, "low": close * 0.99, "close": close,
            "adjusted_close": close, "volume": rng.integers(1_000_000, 5_000_000, 900),
        })
    return frames


def test_lazy_replays_give_the_same_trades_and_keep_one_strategy():
    import pandas as pd

    from app.services import gate_replay
    from app.services import meta_label_primary as primary
    from app.services.experiment_engine import LazyReplays

    frames = _frames()
    eager = {symbol: primary.replay_signals(frame) for symbol, frame in frames.items()}
    lazy = LazyReplays(frames)
    assert set(lazy) == set(frames) and len(lazy) == 3
    for strategy in ("rsi2_pullback", "rsi_mean_reversion", "channel_breakout"):
        want = gate_replay.simulate(strategy, frames, frames["SPY"], {}, eager, calibration=None)
        got = gate_replay.simulate(strategy, frames, frames["SPY"], {}, lazy, calibration=None)
        pd.testing.assert_frame_equal(got, want)
        assert lazy._kept == strategy and set(lazy._signals) <= set(frames)
    assert "sector_reversal" not in lazy["AAPL"]  # still completed on the fly by the replay
    with pytest.raises(KeyError):
        lazy["NOPE"]
