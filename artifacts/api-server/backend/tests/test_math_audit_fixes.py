"""Edge cases of the last math-audit fixes (M8 to M25; reports/math-verification-20261226.md).

``test_math_audit_findings.py`` holds the case that proved each bug.  These
tests hold what a fix must not break, and the cases next to the reported one.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401
from app.db.base import Base
from app.models import AuditLog, MarketPrice, StockPaperTrialOutcome
from app.services import market_data, market_gauges, stock_accuracy
from app.services import target_weight_book as twb
from app.services.drift_statistics import nearest_rank_percentile, standardized_mean_shift
from tests import test_target_weight_book as book
from tests.test_math_audit_findings import LATER, accuracy, bar, walk  # noqa: F401 (accuracy is a fixture)

UTC = timezone.utc


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


# --------------------------------------------------------------------- M8

@pytest.mark.parametrize("ratio", [0.01, 0.1, 4, 50])
def test_backtest_trades_are_the_same_at_any_price_level(ratio):
    from app.services.backtester import BacktestConfig, run_backtest

    bars = walk(500, 12, drift=0.0008, vol=0.015)
    prices = ["open", "high", "low", "close"]
    other = bars.assign(**{c: bars[c] * ratio for c in prices}, volume=bars.volume / ratio)
    base, scaled = (run_backtest("X", "rsi2_pullback", frame, BacktestConfig()) for frame in (bars, other))
    assert [t["entry_date"] for t in base["trades"]] == [t["entry_date"] for t in scaled["trades"]] != []
    assert [t["profit_loss"] for t in scaled["trades"]] == pytest.approx([t["profit_loss"] for t in base["trades"]],
                                                                         rel=1e-6, abs=0.02)


# --------------------------------------------------------------------- M9

def test_the_holdout_cannot_reach_the_discovery_section_of_a_run():
    from app.services import strategy_discovery as sd

    library = [c for c in sd.candidate_library(["SPY", "QQQ"]) if c["family"] == "down_streak"][:2]
    frames = {name: walk(2600, seed, start="2014-01-02") for name, seed in (("SPY", 21), ("QQQ", 22))}
    start = sd.last_bar(frames) - pd.DateOffset(years=sd.HOLDOUT_YEARS)
    changed = {}
    for name, frame in frames.items():
        # From 30 days in: a discovery trade may still be open when the holdout starts.
        lift = np.cumprod(np.where(pd.to_datetime(frame.date) >= start + pd.Timedelta(days=30), 1.003, 1.0))
        changed[name] = frame.assign(**{c: frame[c] * lift for c in ("open", "high", "low", "close")})
    before, after = ({row["id"]: row for row in sd.run_discovery(f, list(f), library=library)["candidates"]}
                     for f in (frames, changed))
    for key, row in before.items():
        assert row["discovery"] == after[key]["discovery"]
        assert row["discovery"]["net"]["trades"] > 20
        assert row["holdout"] != after[key]["holdout"]


def test_a_symbol_listed_inside_the_holdout_has_no_drift_to_compare_with():
    from app.services import strategy_discovery as sd

    close, dates = pd.Series([100.0, 101.0]), np.array(["2026-01-05", "2026-01-06"], dtype="datetime64[ns]")
    assert np.isnan(sd.discovery_drift(close, dates, pd.Timestamp("2025-01-01")))


# ----------------------------------------------------------------- M10, M14

def test_a_pending_label_is_reported_but_not_stored(accuracy):
    early = datetime(2025, 1, 2, 23, tzinfo=UTC)
    outcome = stock_accuracy.resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=early)[0]
    assert (outcome.label_status, outcome.reason) == ("unknown", "label_data_incomplete")
    accuracy.db.commit()
    assert accuracy.db.query(StockPaperTrialOutcome).count() == 0


def test_an_unknown_row_stored_by_the_old_rule_is_kept_and_no_longer_blocks_the_label(accuracy):
    old = StockPaperTrialOutcome(trial_id=accuracy.trial.id, decision_id=accuracy.decision.id, symbol="SPY",
                                 label_status="unknown", reason="label_data_incomplete", label_lineage={"old": True})
    accuracy.db.add(old)
    accuracy.price(3, 101)
    accuracy.price(4, 102)
    evidence = stock_accuracy.build_accuracy_evidence(accuracy.db, accuracy.trial, as_of=LATER)
    accuracy.db.commit()
    assert evidence["window"]["sample_count"] == 1 and evidence["data_health"]["status"] == "verified"
    row = accuracy.db.query(StockPaperTrialOutcome).one()
    assert (row.id, row.label_status, row.label_lineage) == (old.id, "unknown", {"old": True})


def other_provider(accuracy, day, close, adjusted=None):
    accuracy.db.add(MarketPrice(symbol="SPY", price_date=date(2025, 1, day), close=Decimal(close),
                                adjusted_close=Decimal(adjusted or close), source="alpaca_sip_daily",
                                imported_at=datetime(2025, 1, day, 22, tzinfo=UTC)))
    accuracy.db.flush()


def test_a_label_never_takes_its_two_ends_from_different_providers(accuracy):
    accuracy.price(3, 101)                       # the feature provider stops here
    other_provider(accuracy, 3, "50")
    other_provider(accuracy, 4, "55")
    pending = stock_accuracy.resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert (pending.label_status, pending.realized_return) == ("unknown", None)
    other_provider(accuracy, 2, "44")            # now the other provider has the whole span
    outcome = stock_accuracy.resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert outcome.label_lineage["label_provider"] == "alpaca_sip_daily"
    assert float(outcome.realized_return) == pytest.approx(55 / 44 - 1)


def test_the_feature_provider_labels_its_own_decisions(accuracy):
    for day, close in ((2, "44"), (3, "50"), (4, "55")):
        other_provider(accuracy, day, close)
    accuracy.price(3, 101)
    accuracy.price(4, 102)
    outcome = stock_accuracy.resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert outcome.label_lineage["label_provider"] == "yfinance"
    assert float(outcome.realized_return) == pytest.approx(0.02)


# --------------------------------------------------------------------- M11

def import_bar(session, close, day=2):
    market_data.upsert_prices(session, "SPY", pd.DataFrame([{
        "date": date(2025, 1, day), "open": 100.0, "high": 100.0, "low": 100.0, "close": close,
        "adjusted_close": close, "volume": 100}]), "yfinance")


def check_import_times(session):
    seen = datetime(2025, 1, 2, 20)
    import_bar(session, 100.0)
    session.query(MarketPrice).update({"imported_at": seen})
    session.commit()
    import_bar(session, 100.0)
    session.expire_all()
    assert session.query(MarketPrice).one().imported_at == seen
    import_bar(session, 100.5)
    session.expire_all()
    row = session.query(MarketPrice).one()
    assert row.close == Decimal("100.5") and row.imported_at > seen


def test_only_a_changed_price_moves_its_import_time(db):
    check_import_times(db)


@pytest.mark.postgres
def test_only_a_changed_price_moves_its_import_time_on_postgresql(postgres_schema):
    with Session(postgres_schema.engine) as session:
        check_import_times(session)


def test_a_changed_price_still_withdraws_the_decision(accuracy):
    accuracy.db.commit()
    import_bar(accuracy.db, 100.5)
    outcome = stock_accuracy.resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert outcome.label_status != "resolved" and outcome.realized_return is None


def test_a_vintage_does_not_depend_on_whether_the_row_was_reloaded(accuracy):
    before = stock_accuracy.market_price_vintage([accuracy.feature])
    accuracy.db.commit()
    accuracy.db.expire_all()
    assert stock_accuracy.market_price_vintage([accuracy.feature]) == before


# --------------------------------------------------------------------- M12

@pytest.mark.parametrize("manifest, expected", [
    ({"fee_rate_per_side": 0.0001, "slippage_rate_per_side": 0.0005}, Decimal("0.0006")),
    ({"fee_rate_per_side": 0.0, "slippage_rate_per_side": 0.0}, Decimal("0")),
    ({"fee_rate_per_side": 0.0001}, None),       # half a cost is not a known cost
    ({}, None),
    ({"cost_assumptions": {"commission_rate": "0.001"}, "fee_rate_per_side": 0.5}, Decimal("0.001")),
])
def test_costs_are_known_only_when_the_manifest_has_both(manifest, expected):
    lineage = {"cost_assumptions": stock_accuracy.manifest_cost_assumptions(manifest)}
    assert stock_accuracy._cost_rate(SimpleNamespace(lineage=lineage)) == expected


# ----------------------------------------------------------------- M13, M18

def decisions(features):
    return [SimpleNamespace(lineage={"features": row} if row is not None else {"feature_hash": "x"})
            for row in features]


def test_steady_features_are_not_drift():
    rng = np.random.default_rng(1)
    rows = decisions([{f"f{i}": float(rng.normal()) for i in range(10)} for _ in range(60)])
    result = stock_accuracy._drift(rows, [0.55] * 60)
    assert result["status"] == "stable" and result["score"] < 1 and len(result["feature_shifts"]) == 10


def test_drift_is_unknown_when_only_a_hash_was_recorded():
    result = stock_accuracy._drift(decisions([None] * 60), [0.55] * 60)
    assert (result["status"], result["reason"]) == ("unknown", "feature_values_not_recorded")
    assert stock_accuracy._drift(decisions([None] * 60), [0.4] * 30 + [0.7] * 30)["status"] == "degraded"


def test_a_varying_baseline_is_still_measured_in_its_own_deviations():
    rng = np.random.default_rng(2)
    old, new = rng.normal(5, 1, 90), rng.normal(9, 4, 30)
    assert standardized_mean_shift(old, new) == pytest.approx(abs(new.mean() - old.mean()) / old.std())


@pytest.mark.parametrize("recent, breach", [
    ([4.8] + [5.0] * 29, False),        # one stray reading
    ([5.0] * 30, False),
    ([4.0] * 30, True),                 # the whole window moved
    ([4.0 + 0.01 * i for i in range(30)], True),
])
def test_a_constant_baseline_flags_a_moved_window_but_not_a_stray_reading(recent, breach):
    assert (standardized_mean_shift([5.0] * 90, recent) >= 3) is breach


def test_a_flag_that_was_never_set_may_be_set_once():
    assert standardized_mean_shift([0.0] * 90, [1.0] + [0.0] * 29) < 1
    assert standardized_mean_shift([0.0] * 90, [1.0] * 30) > 3


# --------------------------------------------------------------------- M16

def test_breadth_history_ignores_rows_a_member_did_not_trade():
    days = pd.bdate_range("2024-01-01", periods=320)
    rng = np.random.default_rng(3)
    names = [f"S{i}" for i in range(110)]
    frames = {name: pd.DataFrame({"date": days, "close": 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 320)))})
              for name in names}
    membership = SimpleNamespace(tickers=lambda since=None: names, mask=lambda ticker, index: np.ones(len(index), bool))
    clean = market_gauges.breadth_history(membership, loader=frames.get, start="2024-01-01").set_index("date")["pct"]
    saturday = days[250] + pd.Timedelta(days=5 - days[250].dayofweek)
    frames["S0"] = pd.concat([frames["S0"], pd.DataFrame({"date": [saturday], "close": [100.0]})]).sort_values("date")
    dirty = market_gauges.breadth_history(membership, loader=frames.get, start="2024-01-01").set_index("date")["pct"]
    assert clean.notna().sum() == 121                      # sessions 200 to 320
    after = [day.strftime("%Y-%m-%d") for day in days[251:]]
    assert (dirty[after] - clean[after]).abs().max() <= 1.0  # only S0 can differ, one name in 110


def test_a_name_with_too_little_history_has_no_average():
    closes = pd.DataFrame({"OLD": np.arange(1.0, 251), "NEW": [np.nan] * 60 + list(np.arange(1.0, 191))},
                          index=pd.bdate_range("2025-01-01", periods=250))
    assert market_gauges.breadth_from_closes(closes) | {"as_of": None} == {
        "priced": 1, "above": 1, "pct": 100.0, "as_of": None}


# --------------------------------------------------------------------- M19

def test_the_percentile_matches_the_textbook_nearest_rank_at_every_size():
    rng = np.random.default_rng(4)
    for count in range(1, 200):
        values = rng.normal(size=count).tolist()
        ranked = sorted(values)
        expected = next(v for i, v in enumerate(ranked, 1) if 100 * i >= 95 * count)
        assert nearest_rank_percentile(values, 95) == expected
    with pytest.raises(ValueError):
        nearest_rank_percentile([], 95)


# --------------------------------------------------------------------- M20

def test_no_prediction_is_made_when_the_latest_bar_cannot_be_scored():
    from app.services.probabilistic_model import predict_probabilities

    bars = walk(300, 3)
    bars.loc[279, "volume"] = 0          # 20 sessions back: the latest volume change divides by zero
    out = predict_probabilities("X", bars, "test", include_walk_forward=False, forest_estimators=5)
    assert out["predictions"] == [] and "prediction_date" not in out
    assert "latest bar" in out["warnings"][0]


def test_filling_rsi_changes_no_defined_feature():
    from app.services.feature_pipeline import DEFAULT_FEATURES, generate_features
    from app.services.probabilistic_model import FEATURE_COLUMNS, build_feature_frame

    bars = walk(300, 5)
    expected = generate_features(bars, DEFAULT_FEATURES)[FEATURE_COLUMNS]
    actual = build_feature_frame(bars)[FEATURE_COLUMNS]
    pd.testing.assert_frame_equal(actual.where(expected.notna()), expected)
    assert actual["rsi_14"].iloc[:13].isna().all()       # too little history stays undefined


# --------------------------------------------------------------------- M23

def test_a_trim_takes_the_same_share_of_every_open_trade(monkeypatch):
    from app.services import portfolio_allocation as pa

    calls = []
    monkeypatch.setattr(pa, "reduce_paper_trade", lambda db, trade, share, reason: calls.append((trade, share)) or {})
    row = {"recommendation": "trim", "symbol": "A", "strategy": "s", "reason": "r", "current_exposure_pct": 0.03,
           "target_exposure_pct": 0.015, "paper_trade_id": 9, "paper_trade_ids": [7, 8, 9]}
    action, skipped = pa._allocation_executor_action(None, row, dry_run=False, add_allowed=True, blocked_checks=[])
    assert skipped is None and calls == [(7, 0.5), (8, 0.5), (9, 0.5)] and len(action["results"]) == 3


# ----------------------------------------------------------------- M24, M25

EX, RATE = date(2026, 11, 13), Decimal("0.35")
YAHOO, ALPACA = "yfinance", "alpaca_sip_daily"


@pytest.fixture
def sgov(db):
    """The passive arm holds 100 SGOV; $0.35 a share goes ex on 13 November."""
    account, arm = book._account(db), book._arm(db)
    book._fill(db, account, "SGOV", "buy", "100", "100.40", datetime(2026, 11, 3, 15, 35, tzinfo=UTC), strategy_id=arm.id)
    book._rebalance_row(db, cycle="2026-11", tranche=1, executed_on="2026-11-03", sleeves={str(arm.id): {"SGOV": "100"}})

    def price(day, close, source=YAHOO, imported=None):
        bar(db, "SGOV", date(2026, 11, day), close, close, source)
        db.flush()
        row = db.query(MarketPrice).order_by(MarketPrice.id.desc()).first()
        row.imported_at = imported or datetime(2026, 11, day, 23)
        db.commit()

    def run(day, paid):
        through = date(2026, 11, day)
        twb.accrue_distributions(db, account, through, fetcher=lambda _: [(EX, RATE)] if paid else [])
        twb.record_daily_pnl(db, account, through)
        db.commit()

    def rows():
        return [row.payload for row in twb._rows(db, twb.PNL_ACTION)]

    return SimpleNamespace(db=db, account=account, arm=arm, price=price, run=run, rows=rows)


def test_a_late_dividend_is_booked_once_and_leaves_the_first_row_alone(sgov):
    for day, close in ((12, "100.50"), (13, "100.16"), (16, "100.17"), (17, "100.18")):
        sgov.price(day, close)
    sgov.run(13, paid=False)
    first = sgov.rows()[-1]
    sgov.run(16, paid=True)
    sgov.run(17, paid=True)
    rows = {row["session"]: row for row in sgov.rows()}
    assert rows["2026-11-13"] == first
    assert [len(rows[f"2026-11-{day}"]["late_distributions"]) for day in (13, 16, 17)] == [0, 1, 0]
    assert sum(row["book"]["distributions"] for row in rows.values()) == pytest.approx(35.0)
    late = rows["2026-11-16"]
    assert late["sleeves"][str(sgov.arm.id)]["distributions"] == pytest.approx(35.0)
    assert late["book"]["return"] == pytest.approx(late["replay"]["return"])    # tracking error is unchanged


def test_a_dividend_on_time_is_not_late(sgov):
    for day, close in ((12, "100.50"), (13, "100.16"), (16, "100.17")):
        sgov.price(day, close)
    sgov.run(13, paid=True)
    sgov.run(16, paid=True)
    assert all(row["late_distributions"] == [] for row in sgov.rows())
    assert sum(row["book"]["distributions"] for row in sgov.rows()) == pytest.approx(35.0)


def test_a_late_dividend_of_a_position_sold_since_is_still_booked(sgov):
    for day, close in ((12, "100.50"), (13, "100.16"), (16, "100.17")):
        sgov.price(day, close)
    sgov.run(13, paid=False)
    book._fill(sgov.db, sgov.account, "SGOV", "sell", "100", "100.16", datetime(2026, 11, 13, 22, tzinfo=UTC),
               strategy_id=sgov.arm.id)
    book._rebalance_row(sgov.db, cycle="2026-11", tranche=1, executed_on="2026-11-13", sleeves={str(sgov.arm.id): {}})
    sgov.run(16, paid=True)
    assert sgov.rows()[-1]["session"] == "2026-11-16"
    assert sgov.rows()[-1]["book"]["pnl"] == pytest.approx(35.0)


def test_a_dividend_found_weeks_later_stays_out_of_todays_return(sgov):
    day = date(2026, 11, 12)
    while day <= date(2026, 11, 30):
        sgov.price(day.day, "100.50")
        day += timedelta(days=1)
    sgov.run(13, paid=False)
    sgov.run(23, paid=False)
    sgov.run(30, paid=True)
    assert sgov.rows()[-1]["session"] == "2026-11-30" and sgov.rows()[-1]["late_distributions"] == []


def pnl(sgov, day=13):
    return twb.daily_pnl(sgov.db, sgov.account, date(2026, 11, day))["passive_arm"]["pnl"]


@pytest.mark.parametrize("before, after", [
    # what each provider shows for the same $1 gain: 100.50 + 0.01 - 0.35 = 100.16
    (("100.50", YAHOO, None), ("100.16", YAHOO)),
    (("100.15", ALPACA, datetime(2026, 11, 13, 23)), ("100.16", ALPACA)),    # adjusted since the ex-date
    (("100.50", ALPACA, datetime(2026, 11, 12, 23)), ("100.16", ALPACA)),    # not adjusted yet
    (("100.50", YAHOO, None), ("100.16", ALPACA)),                           # Yahoo went missing on the day
    (("100.15", ALPACA, datetime(2026, 11, 13, 23)), ("100.16", YAHOO)),
])
def test_the_dividend_is_counted_once_from_any_mix_of_providers(sgov, before, after):
    sgov.price(12, before[0], before[1], before[2])
    sgov.price(13, *after)
    twb.accrue_distributions(sgov.db, sgov.account, EX, fetcher=lambda _: [(EX, RATE)])
    assert pnl(sgov) == pytest.approx(1.0, abs=1e-6)


def test_unadjusted_closes_are_preferred_when_both_providers_answer(sgov):
    for day, raw, adjusted in ((12, "100.50", "100.15"), (13, "100.16", "100.16")):
        sgov.price(day, raw, YAHOO)
        sgov.price(day, adjusted, ALPACA, datetime(2026, 11, 13, 23))
    twb.accrue_distributions(sgov.db, sgov.account, EX, fetcher=lambda _: [(EX, RATE)])
    assert pnl(sgov) == pytest.approx(1.0, abs=1e-6)


def test_a_late_dividend_already_in_the_recorded_prices_is_not_added(sgov):
    adjusted = datetime(2026, 11, 13, 23)
    for day, close in ((12, "100.15"), (13, "100.16"), (16, "100.17")):
        sgov.price(day, close, ALPACA, max(adjusted, datetime(2026, 11, day, 23)))
    sgov.run(13, paid=False)
    sgov.run(16, paid=True)
    assert sum(row["book"]["pnl"] for row in sgov.rows()) == pytest.approx(2.0, abs=1e-6)
    assert sgov.db.query(AuditLog).filter(AuditLog.action == twb.DISTRIBUTION_ACTION).count() == 1
