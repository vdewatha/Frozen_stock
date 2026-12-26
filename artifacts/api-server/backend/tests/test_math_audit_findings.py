"""Calculation audit (reports/math-verification-20261226.md): one strict expected failure per confirmed bug.

Each test states what the code's own docstring, comment or label promises,
computes the answer independently, and fails today.  ``strict=True`` turns an
unnoticed fix into a red build, so a fix must delete the marker in the same
commit.  Finding numbers are the ones in the report.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401
import math_reference as ref
from app.db.base import Base
from app.models import MarketPrice, StockPaperAccount, StockPaperEquitySnapshot, Strategy

UTC = timezone.utc


def bug(number: str, reason: str):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"math audit finding {number}: {reason}")


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def walk(count: int, seed: int, *, drift=0.0004, vol=0.012, start="2023-06-01") -> pd.DataFrame:
    steps = np.random.default_rng(seed).normal(drift, vol, count)
    close = 100 * np.cumprod(1 + steps)
    opens = np.r_[100.0, close[:-1]]
    return pd.DataFrame({"date": pd.bdate_range(start, periods=count).strftime("%Y-%m-%d"), "open": opens,
                         "high": np.maximum(opens, close) * 1.005, "low": np.minimum(opens, close) * 0.995,
                         "close": close, "volume": 1e7})


# --------------------------------------------------------------------- M1

@bug("M1", "one cluster gives a rounding-noise t of about 1e15 instead of no t")
def test_a_clustered_t_needs_more_than_one_cluster():
    from app.services.yardstick import clustered_t

    values = np.random.default_rng(0).normal(0, 0.015, 60)
    assert clustered_t(values, ["2027-01"] * 60)["t_stat"] is None


@bug("M1", "the stop rule closes a zero-edge candidate on that noise")
def test_the_forward_stop_rule_does_not_fire_on_one_month_of_noise():
    from app.services import forward_experiments as fx

    fired = 0
    for seed in range(40):
        returns = np.random.default_rng(seed).normal(0, 0.015, 60)
        trades = [{"decision_date": f"2027-01-{1 + i % 28:02d}", "gross_return": float(value), "hold_sessions": 2,
                   "symbol": "SPY"} for i, value in enumerate(returns)]
        fired += fx.stop_rule(fx.bucket_stats(trades, cost_bps=0.0), {"max_drawdown": 0.0})["triggered"]
    assert fired == 0


# --------------------------------------------------------------------- M2

@bug("M2", "the forward sample's daily series starts years before the experiment")
def test_the_forward_daily_series_covers_only_the_forward_sample():
    from app.services import forward_experiments as fx

    names, first = ["XLK", "XLF", "XLE"], 740
    frames = {name: walk(800, seed) for seed, name in enumerate(names)}
    trades = []
    for name in names:
        bars = frames[name]
        for entry in range(first + 2, 795, 6):
            price = float(bars.open[entry])
            trades.append({"symbol": name, "decision_date": bars.date[entry - 1], "entry_date": bars.date[entry],
                           "exit_date": bars.date[entry + 3], "entry_price": price, "exit_price": price * 1.01})
    for trade in trades:
        gross = trade["exit_price"] / trade["entry_price"] - 1
        trade.update(source="round_trip", gross_return=gross, net_return=gross, hold_sessions=3, exit_cause="time")
    block = fx.review_block(trades, frames=frames.get, spy=walk(800, 9), irx=None, acting={"cost_bps": 25.0}, measured={},
                            symbols=names, inputs={}, now=datetime(2026, 7, 1, tzinfo=UTC), index=1, verdict_sample=800)
    assert block["passive"]["passive_sessions"] == block["equal_weight"]["sessions"] <= 800 - first


# --------------------------------------------------------------------- M3

@bug("M3", "a BUY withheld during a session is replayed from the next session's open")
def test_a_withheld_buy_is_replayed_from_the_session_it_would_have_filled_in():
    """The cycle decides on the last completed bar and orders in the same session, as the backtest does."""
    from app.services import gate_cost

    bars = walk(120, 5)
    session = bars.date[100]     # withheld at 10:30 New York on this session: the decision bar is bar 99
    row = SimpleNamespace(created_at=None, payload={
        "observed_at": f"{session}T15:30:00+00:00",
        "outcomes": [{"symbol": "SPY", "strategy": "s", "status": "blocked", "reason_code": "market_gate"}]})
    blocked = gate_cost.blocked_trades([row])[0]
    policy = SimpleNamespace(stop_loss_pct=0.10, take_profit_pct=0.0, max_holding_sessions=5, indicator_exit=False)
    assert gate_cost.score_trade(blocked, bars, policy)["entry_date"] == session


@bug("M4", "the replay looks exits up by strategy name, and a discovered rule is not in that table")
def test_a_discovered_rules_own_exit_is_replayed(db):
    """The exit plan says "indicator exit"; without the signal the trade is held to the stop or the time limit."""
    from app.services import gate_cost
    from app.services.strategies import rules

    bars = walk(300, 6)
    rule = {"entry": [{"f": "down_streak", "op": ">=", "v": 3}], "exit": [{"f": "ret_1", "op": ">", "v": 0}]}
    db.add(Strategy(name="R", strategy_type="rule_0000", current_status="paper_trading_candidate",
                    parameters={"rule": rule, "stop_loss_pct": 0.10, "take_profit_pct": 0.0,
                                "max_holding_sessions": 10, "symbols": ["SPY"]}))
    db.commit()
    up = np.asarray(rules.exit_signals(bars, rule), dtype=bool)
    t = next(i for i in range(150, 200) if up[i + 2] and not up[i + 1])
    scored = gate_cost.score_trades(db, [{"symbol": "SPY", "strategy": "rule_0000", "session": bars.date[t]}],
                                    loader=lambda symbol: bars, opens=lambda symbol, session: None)[0]
    assert scored["exit_plan"]["indicator_exit"] and scored["status"] == "scored"
    assert (scored["barrier"], scored["exit_date"]) == ("indicator", bars.date[t + 3])


# --------------------------------------------------------------------- M5

@bug("M5", "the exit reference is a plain mean over orders; the exit price is weighted by shares")
def test_exit_slippage_is_zero_when_every_fill_is_at_its_reference(db):
    from app.services import trade_attribution
    from tests.test_paper_trade_scorecard import Ledger, at

    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="paper", cash=Decimal("9000"),
                                buying_power=Decimal("9000"), equity=Decimal("10000"), status="reconciled",
                                raw_payload={})
    strategy = Strategy(name="T", strategy_type="trend_a", parameters={}, current_status="paper_trading_active")
    db.add_all([account, strategy])
    db.flush()
    ledger = Ledger(db, account)
    entry = ledger.order(symbol="AAPL", side="buy", quantity=100, strategy=strategy)
    entry.limit_price = Decimal("100")
    ledger.fill(entry, 100, "100", at(14, 1), fee="0")
    for quantity, price, minute in ((90, "100", 10), (10, "90", 20)):
        sell = ledger.order(symbol="AAPL", side="sell", quantity=quantity, strategy=strategy)
        sell.limit_price = Decimal(price)
        ledger.fill(sell, quantity, price, at(15, minute), fee="0")
    db.commit()
    trade_attribution.attribute_round_trips(db, account_id=account.id, earnings_lookup=None, now=datetime(2026, 11, 20, tzinfo=UTC))
    row = trade_attribution.current_attributions(db)[0]
    assert row.detail["slippage"]["exit_bps"] == pytest.approx(0.0, abs=0.01)


# --------------------------------------------------------------------- M6

def index_account(db, start: datetime):
    account = StockPaperAccount(broker="alpaca_paper", broker_account_id="x", cash=Decimal("100000"),
                                buying_power=Decimal("100000"), equity=Decimal("100000"), status="reconciled",
                                reconciliation_required=False, raw_payload={})
    db.add(account)
    db.flush()
    db.add(StockPaperEquitySnapshot(account_id=account.id, cash=Decimal("100000"), equity=Decimal("100000"),
                                    buying_power=Decimal("100000"), observed_at=start, raw_payload={}))
    return account


def bar(db, symbol, day, close, adjusted, source):
    db.add(MarketPrice(symbol=symbol, price_date=day, close=Decimal(str(close)), adjusted_close=Decimal(str(adjusted)),
                       source=source))


def two_vintages(db, symbol):
    """The index never moves and pays 1%.  A second provider last answered before the payment."""
    first, last = date(2026, 9, 11), date(2026, 12, 7)
    bar(db, symbol, first, 100, 99, "yfinance")
    bar(db, symbol, last, 99, 99, "yfinance")
    bar(db, symbol, first, 100, 100, "alpaca_sip_daily")   # stored later, still unadjusted
    db.commit()


@bug("M6", "the two ends of the index return can come from different providers")
def test_the_headline_index_return_uses_one_price_history(db):
    from app.services.headline_return import headline_return

    account = index_account(db, datetime(2026, 9, 11, 15, tzinfo=UTC))
    two_vintages(db, "VOO")
    out = headline_return(db, account, now=datetime(2026, 12, 7, 22, tzinfo=UTC))
    assert out["benchmark"]["return_pct"] == pytest.approx(0.0, abs=1e-6)


@bug("M6", "the same in the scorecard's SPY comparison")
def test_the_scorecard_benchmark_uses_one_price_history(db):
    from app.services.paper_trade_scorecard import benchmark_comparison

    two_vintages(db, "SPY")
    out = benchmark_comparison(db, datetime(2026, 9, 11, 15, tzinfo=UTC), datetime(2026, 12, 7, 22, tzinfo=UTC),
                               bot_pnl=0.0, start_equity=100_000.0)
    assert out["benchmark_return"] == pytest.approx(0.0, abs=1e-6)


# --------------------------------------------------------------------- M7

@bug("M7", "SPY is measured from before the account existed")
def test_the_scorecard_benchmark_starts_no_earlier_than_the_account(db):
    from app.services.paper_trade_scorecard import build_scorecard

    account = index_account(db, datetime(2026, 9, 11, 15, tzinfo=UTC))
    for day, close in ((date(2026, 6, 1), 80), (date(2026, 9, 11), 100), (date(2026, 12, 7), 100)):
        bar(db, "SPY", day, close, close, "yfinance")
    db.commit()
    out = build_scorecard(db, days=365, now=datetime(2026, 12, 7, 22, tzinfo=UTC), account_id=account.id)
    assert out["benchmark"]["benchmark_return"] == pytest.approx(0.0, abs=1e-6)


# --------------------------------------------------------------------- M8

@bug("M8", "a $1-a-share floor makes backtest size and every dollar metric depend on the price level")
def test_a_backtest_does_not_change_when_a_split_rescales_the_prices():
    from app.services.backtester import BacktestConfig, run_backtest

    bars = walk(700, 12, drift=0.0008, vol=0.015)
    split = bars.assign(**{c: bars[c] / 10 for c in ("open", "high", "low", "close")}, volume=bars.volume * 10)
    config = BacktestConfig()
    base, scaled = (run_backtest("X", "rsi2_pullback", frame, config) for frame in (bars, split))
    assert len(base["trades"]) > 3
    assert len(scaled["trades"]) == len(base["trades"])
    assert scaled["total_return"] == pytest.approx(base["total_return"], rel=0.02)


# --------------------------------------------------------------------- M9

@bug("M9", "the drift a discovery check subtracts is averaged over the untouched holdout too")
def test_holdout_prices_do_not_change_a_discovery_check():
    from app.services import strategy_discovery as sd

    candidate = {**next(c for c in sd.candidate_library(["SPY"]) if c["family"] == "down_streak"), "symbols": ["SPY"]}
    bars = walk(2600, 21, start="2014-01-02")
    cut = pd.Timestamp(bars.date.iloc[-1]) - pd.DateOffset(years=sd.HOLDOUT_YEARS)
    late = pd.to_datetime(bars.date) >= cut + pd.Timedelta(days=30)
    changed = bars.copy()
    lift = np.cumprod(np.where(late, 1.002, 1.0))
    for column in ("open", "high", "low", "close"):
        changed[column] = changed[column] * lift
    before, after = (discovery_excess(sd, candidate, frame) for frame in (bars, changed))
    assert before == pytest.approx(after, abs=1e-9)


def discovery_excess(sd, candidate, frame):
    trades = sd.evaluate_candidate(candidate, {"SPY": frame})["trades"]
    start = pd.Timestamp(frame.date.iloc[-1]) - pd.DateOffset(years=sd.HOLDOUT_YEARS)
    window = trades.loc[pd.to_datetime(trades["t0"]) < start]
    assert len(window) > 20
    return float(window["excess"].mean())


# ------------------------------------------- M10 to M15: the model accuracy ledger

@pytest.fixture
def accuracy():
    from tests.test_stock_accuracy import TestPointInTimeAccuracy

    helper = TestPointInTimeAccuracy()
    helper.setup_method()
    with Session(helper.engine) as session:
        trial, decision, feature = helper._trial_and_decision(session)
        yield SimpleNamespace(db=session, trial=trial, decision=decision, feature=feature,
                              price=lambda day, close: helper._price(session, date(2025, 1, day), close,
                                                                     datetime(2025, 1, day, 22, tzinfo=UTC)))
    helper.teardown_method()


LATER = datetime(2027, 1, 6, tzinfo=UTC)


@bug("M10", "a decision looked at before its horizon ends is stored as unknown and never looked at again")
def test_an_unfinished_label_is_resolved_once_its_horizon_passes(accuracy):
    from app.services.stock_accuracy import resolve_trial_outcomes

    resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=datetime(2025, 1, 2, 23, tzinfo=UTC))
    accuracy.price(3, 101)
    accuracy.price(4, 102)
    outcome = resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert outcome.label_status == "resolved"


@bug("M11", "importing the same prices again moves imported_at past the decision")
def test_importing_identical_prices_does_not_invalidate_a_decision(accuracy):
    from app.services.market_data import upsert_prices
    from app.services.stock_accuracy import resolve_trial_outcomes

    accuracy.db.commit()
    upsert_prices(accuracy.db, "SPY", pd.DataFrame([
        {"date": date(2025, 1, day), "open": close, "high": close, "low": close, "close": close,
         "adjusted_close": close, "volume": 100} for day, close in ((2, 100.0), (3, 101.0), (4, 102.0))]), "yfinance")
    outcome = resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert outcome.label_status == "resolved"


@bug("M12", "a trial copies manifest['cost_assumptions'], a key the trainer never writes")
def test_the_trainers_costs_reach_the_accuracy_ledger():
    from collections import defaultdict

    from app.services import stock_training
    from app.services.stock_accuracy import _cost_rate

    dataset = SimpleNamespace(snapshot_id="s", dataset_sha256="d", identity_sha256="i",
                              metadata=defaultdict(lambda: "x"))
    manifest = trainer_manifest(stock_training, dataset, fee_rate=0.0001, slippage_rate=0.0005)
    lineage = {"cost_assumptions": manifest.get("cost_assumptions")}   # stock_forward_trial.approve, verbatim
    assert _cost_rate(SimpleNamespace(lineage=lineage)) == Decimal("0.0006")


def trainer_manifest(module, dataset, **rates):
    import inspect

    build = next(f for _, f in inspect.getmembers(module, inspect.isfunction)
                 if f.__module__ == module.__name__ and "slippage_rate_per_side" in inspect.getsource(f)
                 and "candidate_model_families" in inspect.getsource(f))
    known = {"dataset": dataset, "horizon": 5, "folds": 3, "embargo_days": 5, "seed": 1, **rates}
    return build(**{name: known[name] for name in inspect.signature(build).parameters})


@bug("M13", "dividing by the spread of both halves together caps the score at about 2, and the alarm needs more than 2")
def test_a_total_shift_in_every_feature_is_called_drift():
    from app.services.stock_accuracy import _drift

    rng = np.random.default_rng(0)
    decisions = [SimpleNamespace(lineage={"features": {f"f{i}": float((k >= 50) * 1e6 + rng.normal())
                                                       for i in range(4)}}) for k in range(100)]
    assert _drift(decisions, [0.55] * 100)["status"] == "degraded"


@bug("M14", "two providers' rows for one day are counted as two sessions")
def test_a_two_session_label_spans_two_sessions(accuracy):
    from app.services.stock_accuracy import resolve_trial_outcomes

    for day, close in ((3, 101), (4, 90)):
        accuracy.price(day, close)
        accuracy.db.add(MarketPrice(symbol="SPY", price_date=date(2025, 1, day), close=Decimal(close),
                                    adjusted_close=Decimal(close), source="yahoo_chart",
                                    imported_at=datetime(2025, 1, day, 22, tzinfo=UTC)))
    accuracy.db.flush()
    outcome = resolve_trial_outcomes(accuracy.db, accuracy.trial.id, as_of=LATER)[0]
    assert outcome.label_lineage["label_end_date"] == "2025-01-04"


@bug("M15", "total_return adds the returns that max_drawdown, beside it, compounds")
def test_the_accuracy_reports_total_return_compounds(accuracy):
    from app.models import StockPaperTrialDecision
    from app.services.stock_accuracy import build_accuracy_evidence

    first = accuracy.decision
    fields = {column.key: getattr(first, column.key) for column in first.__table__.columns if column.key != "id"}
    fields["bar_timestamp"] = datetime(2025, 1, 2, 20, 30, tzinfo=UTC)
    accuracy.db.add(StockPaperTrialDecision(**{key: f"{value}-2" if "key" in key and isinstance(value, str) else value
                                               for key, value in fields.items()}))
    accuracy.price(3, 105)
    accuracy.price(4, 110)
    out = build_accuracy_evidence(accuracy.db, accuracy.trial, as_of=LATER)["cost_aware"]
    assert out["sample_count"] == 2
    assert float(out["total_return"]) == pytest.approx(ref.compound([float(out["mean_return"])] * 2))


# ------------------------------------------------- M16 to M20: gauges, labels, monitoring

@bug("M16", "one missing row voids a 200-row average, and an average from before it is used instead")
def test_one_extra_row_in_one_stock_does_not_change_market_breadth():
    from app.services.market_gauges import breadth_from_closes

    count, rng = 320, np.random.default_rng(0)
    path = np.r_[np.zeros(count - 160), np.full(60, -0.006), np.full(100, 0.0032)]
    days = pd.bdate_range("2025-01-01", periods=count)
    closes = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.012, (count, 100)) + path[:, None], 0)), index=days)
    clean = breadth_from_closes(closes)["pct"]
    extra = closes.copy()
    extra.loc[days[-119] + pd.Timedelta(days=5 - days[-119].dayofweek)] = np.nan
    extra = extra.sort_index()
    assert breadth_from_closes(extra)["pct"] == pytest.approx(clean, abs=2.0)


@bug("M17", "labels use a 3%/3%/10-session exit; the technical strategies trade 3%/6%/20 sessions")
def test_meta_labels_follow_each_strategys_paper_exit():
    from app.services import meta_label
    from app.services.strategies.registry import get_strategy
    from app.services.triple_barrier import BarrierConfig

    for slug in ("moving_average_crossover", "macd_momentum", "rsi2_pullback", "ibs_mean_reversion"):
        policy = get_strategy(slug).exit_policy()
        label = meta_label.STRATEGY_BARRIERS.get(slug, BarrierConfig())
        assert label.max_holding_days == policy.max_holding_sessions, slug
        assert (label.stop_loss_pct, label.take_profit_pct) == (policy.stop_loss_pct, policy.take_profit_pct), slug


class Rows:
    """A query that returns fixed rows whatever is asked of it."""

    def __init__(self, rows):
        self.rows = rows

    def query(self, *_):
        return self

    def __getattr__(self, _):
        return lambda *args, **kwargs: self

    def all(self):
        return self.rows


@bug("M18", "a feature that was constant in the baseline has no spread, so any change is millions of deviations")
def test_one_slightly_different_rsi_reading_is_not_a_drift_breach():
    from app.services.stock_monitoring import _distribution_drift

    rows = [SimpleNamespace(probability_up=0.55, features={"rsi_14": value, "x": 0.1})
            for value in [4.8] + [5.0] * 119]
    check = next(item for item in _distribution_drift(Rows(rows)) if "input" in item["key"])
    assert check["status"] == "clear"


@bug("M19", "with ten fills the value reported as the 95th percentile is the ninth, so the worst fill is ignored")
def test_the_95th_percentile_of_ten_fills_is_the_worst_one():
    from app.services.stock_monitoring import _execution_divergence

    rows = [(SimpleNamespace(price=100 * (1 + slip), side="buy"), SimpleNamespace(limit_price=100))
            for slip in [0.0] * 9 + [0.05]]
    out = _execution_divergence(Rows(rows), datetime(2026, 1, 5, tzinfo=UTC))
    assert out["value"]["p95_adverse_slippage"] == pytest.approx(0.05)


@bug("M20", "RSI is undefined after 14 gains in a row, so an older bar is predicted and called the latest")
def test_the_latest_prediction_is_for_the_latest_bar():
    from app.services.probabilistic_model import predict_probabilities

    bars = walk(400, 3)
    bars.loc[385:, "close"] = bars.close.iloc[384] * 1.004 ** np.arange(1, 16)
    bars.loc[385:, "open"] = bars.close.iloc[385:] * 0.999
    bars["high"], bars["low"] = bars[["open", "close"]].max(axis=1) * 1.002, bars[["open", "close"]].min(axis=1) * 0.998
    out = predict_probabilities("X", bars, "test", include_walk_forward=False, forest_estimators=5)
    assert str(out["prediction_date"])[:10] == bars.date.iloc[-1]


# --------------------------------------------- M21 to M27: books, risk views, older code

@pytest.mark.xfail(strict=True, raises=TypeError, reason="math audit finding M21: abs() is applied to a generator")
def test_live_exposure_is_the_sum_of_absolute_positions(db):
    from app.models.live_broker import LiveBrokerAccount
    from app.services.live_operations import _metrics

    db.add(LiveBrokerAccount(broker="alpaca_live", broker_account_id="x", environment="live", cash=Decimal(1),
                             buying_power=Decimal(1), equity=Decimal(1000), status="reconciled", raw_payload={}))
    db.commit()
    view = {"account": None, "orders": [], "fills": [], "positions": [{"market_value": "-500"}, {"market_value": "200"}]}
    assert "0.7" in str(_metrics(db, datetime.now(UTC), view)["exposure"])


def allocation(db, monkeypatch, *, candidates, positions=(), gate=None):
    from app.services import portfolio_allocation as pa

    risk = {"positions": list(positions), "symbol_exposure": [{"key": "A", "exposure_pct": 0.03}],
            "risk_limits": {"max_symbol_exposure": 0.1}, "gross_exposure": 0.03, "paper_equity": 1,
            "open_positions": len(positions), "alerts": []}
    monkeypatch.setattr(pa, "portfolio_risk_snapshot", lambda _: risk)
    monkeypatch.setattr(pa, "memory_replay_evaluation", lambda *a, **k: {"replay_gate": gate or {"allowed": True}})
    monkeypatch.setattr(pa, "get_trade_candidate_snapshot", lambda *a, **k: {"candidates": candidates})
    return pa.allocation_plan(db)


@pytest.mark.xfail(strict=True, raises=UnboundLocalError,
                   reason="math audit finding M22: the plan returns a loop variable that an empty list never sets")
def test_an_allocation_plan_without_candidates_is_empty(db, monkeypatch):
    plan = allocation(db, monkeypatch, candidates=[])
    assert plan["status"] == "empty" and plan["memory_replay_gate"] == {"allowed": True}


@bug("M23", "each open trade overwrites the last instead of adding to it")
def test_current_exposure_adds_up_open_trades(db, monkeypatch):
    from app.models import PaperTrade

    strategy = Strategy(name="n", strategy_type="t", current_status="paper_trading_active", parameters={})
    db.add(strategy)
    db.flush()
    trades = [PaperTrade(strategy_id=strategy.id, symbol="A", side="BUY", status="open", quantity=Decimal(10),
                         entry_price=Decimal(100), entry_time=datetime(2026, 1, 1)) for _ in range(3)]
    db.add_all(trades)
    db.commit()
    candidate = {"symbol": "A", "strategy": "t", "candidate_status": "positive_candidate", "action": "BUY", "score": 1,
                 "probability_up": 0.6, "expected_return": 0.01}
    plan = allocation(db, monkeypatch, candidates=[candidate],
                      positions=[{"paper_trade_id": trade.id, "exposure_pct": 0.01} for trade in trades])
    assert plan["recommendations"][0]["current_exposure_pct"] == pytest.approx(0.03)


@pytest.fixture
def sgov(db):
    """The passive arm holding 100 SGOV through a $0.35 payment on 13 November."""
    from app.services import target_weight_book as twb
    from tests import test_target_weight_book as book

    account, arm = book._account(db), book._arm(db)
    book._fill(db, account, "SGOV", "buy", "100", "100.40", datetime(2026, 11, 3, 15, 35, tzinfo=UTC), strategy_id=arm.id)
    book._rebalance_row(db, cycle="2026-11", tranche=1, executed_on="2026-11-03", sleeves={str(arm.id): {"SGOV": "100"}})

    def price(day, close, source="yfinance"):
        bar(db, "SGOV", date(2026, 11, day), close, close, source)
        db.commit()

    return SimpleNamespace(db=db, account=account, twb=twb, price=price, paid=[(date(2026, 11, 13), Decimal("0.35"))])


@bug("M24", "a session is recorded once, so a dividend published a day late never reaches the book's return")
def test_a_late_dividend_still_counts(sgov):
    for day, close in ((12, "100.50"), (13, "100.16"), (16, "100.17")):
        sgov.price(day, close)
    published: list = []
    for day in (13, 16):
        sgov.twb.accrue_distributions(sgov.db, sgov.account, date(2026, 11, day), fetcher=lambda symbol: list(published))
        sgov.twb.record_daily_pnl(sgov.db, sgov.account, date(2026, 11, day))
        published[:] = sgov.paid
    total = ref.compound([row.payload["passive_arm"]["return"] for row in sgov.twb._rows(sgov.db, sgov.twb.PNL_ACTION)])
    assert total == pytest.approx((100.17 + 0.35) / 100.50 - 1, abs=2e-5)


@bug("M25", "Alpaca's bars already include the dividend, and it is then added again")
def test_a_dividend_is_counted_once_whichever_provider_supplied_the_close(sgov):
    sgov.twb.accrue_distributions(sgov.db, sgov.account, date(2026, 11, 13), fetcher=lambda symbol: list(sgov.paid))
    sgov.price(12, "100.15", "alpaca_sip_daily")     # 100.50 less the payment: adjustment=all
    sgov.price(13, "100.16", "alpaca_sip_daily")
    out = sgov.twb.daily_pnl(sgov.db, sgov.account, date(2026, 11, 13))
    assert out["passive_arm"]["return"] == pytest.approx((100.16 + 0.35) / 100.50 - 1, abs=2e-5)


@bug("M26", "the curve starts after the first return, so a loss from the first day is missed")
def test_the_defensive_rules_drawdown_counts_the_first_day():
    from app.services.defensive_sleeve_rule import stats

    returns = pd.Series([-0.10, 0.05, 0.01], pd.bdate_range("2020-01-01", periods=3))
    assert -stats(returns, returns * 0, "2020-01-01")["max_drawdown"] == pytest.approx(
        ref.max_drawdown_of_returns(list(returns)))


@bug("M27", "the report still states an 80% win-rate gate; goal_assessment dropped it on 2026-11-06")
def test_the_strategy_scorecard_states_the_gate_it_applies():
    from app.services.strategy_scorecard import goal_assessment, render_markdown

    stats = {"trades": 500, "win_rate": 0.45, "expectancy_bps": 20, "expectancy_ci_bps": [5, 35], "profit_factor": 1.5}
    assert goal_assessment(stats, min_trades=100)["meets_goal"]
    assert "win rate >= 80% AND" not in render_markdown({"windows": [], "pooled": [], "errors": []})
