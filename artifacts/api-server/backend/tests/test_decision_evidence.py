"""Sequential evaluation and attribution over stored holdout predictions."""
import gzip
import hashlib
import random
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import StockDatasetSnapshot, StockModelPredictionFile, StockModelRegistry
from app.services import decision_evidence as evidence
from app.services.decision_evidence import MIN_TRADES, build_evidence, decision_evidence, sequential_verdict
from app.services.stock_training import _strategy_metrics


def test_sequential_test_rarely_declares_an_edge_that_is_not_there():
    """Read after every trade, a fixed 5% test errs far more often; this one must not."""
    rng = random.Random(7)
    false_alarms = naive = 0
    for _ in range(400):
        values, called, naive_called = [], False, False
        for _ in range(400):
            values.append(rng.gauss(0, 0.02))
            if len(values) < MIN_TRADES or len(values) % 5:
                continue
            verdict = sequential_verdict(values)
            called = called or verdict["verdict"] in {"adds_value", "loses_value"}
            mean, spread = sum(values) / len(values), pd.Series(values).std()
            naive_called = naive_called or abs(mean) / (spread / len(values) ** 0.5) >= 1.96
        false_alarms += called
        naive += naive_called
    assert false_alarms / 400 <= 0.06
    assert naive / 400 > 0.20


def _streaky(rng, correlation, length, drift=0.0):
    """Returns whose neighbours are correlated, with no edge unless ``drift`` is set."""
    values, last = [], 0.0
    for _ in range(length):
        last = correlation * last + rng.gauss(0, 0.02)
        values.append(last + drift)
    return values


@pytest.mark.parametrize("correlation", [0.2, 0.4, 0.6])
def test_streaky_results_do_not_produce_false_verdicts(correlation):
    """Uncorrected, correlated no-edge trades give a false verdict 10-55% of the time."""
    rng = random.Random(11)
    false_alarms = uncorrected = 0
    for _ in range(300):
        values = _streaky(rng, correlation, 400)
        called = raw = False
        for size in range(MIN_TRADES, 401, 5):
            part = values[:size]
            called = called or sequential_verdict(part)["verdict"] in {"adds_value", "loses_value"}
            mean, spread = sum(part) / size, pd.Series(part).std()
            ratio = (MIN_TRADES / (MIN_TRADES + size)) ** 0.5 * 2.718281828 ** min(
                (mean / spread) ** 2 * size * size / (2 * (MIN_TRADES + size)), 700)
            raw = raw or ratio >= 20
        false_alarms += called
        uncorrected += raw
    assert false_alarms / 300 <= 0.06
    assert uncorrected / 300 > 0.07


def test_streaky_results_count_as_fewer_trades_and_alternating_ones_do_not_count_as_more():
    rng = random.Random(5)
    streaky = sequential_verdict(_streaky(rng, 0.5, 400))
    assert streaky["serial_correlation"] > 0.3 and streaky["effective_count"] < 200
    alternating = sequential_verdict([0.01 if i % 2 else -0.012 for i in range(100)])
    assert alternating["serial_correlation"] < -0.9 and alternating["effective_count"] == 100
    # 40 trades in long streaks are worth fewer than the 30 a verdict needs.
    short = sequential_verdict(_streaky(rng, 0.6, 40, drift=0.05))
    assert short["effective_count"] < MIN_TRADES and short["verdict"] == "collecting"
    # A real edge is still found through the same correlation.
    assert sequential_verdict(_streaky(rng, 0.3, 400, drift=0.01))["verdict"] == "adds_value"


def test_sequential_test_finds_a_real_edge_and_reports_a_range():
    rng = random.Random(3)
    values = [rng.gauss(0.01, 0.02) for _ in range(200)]
    verdict = sequential_verdict(values)
    assert verdict["verdict"] == "adds_value" and verdict["evidence_ratio"] >= 20
    assert verdict["low_pct"] > 0 and verdict["low_pct"] < 1.0 < verdict["high_pct"]
    assert sequential_verdict([-v for v in values])["verdict"] == "loses_value"
    assert sequential_verdict(values[:10])["verdict"] == "collecting"
    assert sequential_verdict([])["verdict"] == "none"


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        evidence._CACHE.clear()
        yield session


def add_model(db, run_id, start, days, created, pick="CCC"):
    returns = {"AAA": -0.01, "BBB": 0.00, "CCC": 0.02}
    dates = pd.bdate_range(start, periods=days, tz="UTC")
    rows = pd.DataFrame([
        {"date": day, "symbol": symbol, "target": int(value > 0), "net_return": value + (0.001 if i % 2 else -0.001),
         "probability": 0.9 if symbol == pick else 0.2, "baseline": 0.55}
        for i, day in enumerate(dates) for symbol, value in returns.items()])
    full = rows.copy()
    full["label_end"] = full.groupby("symbol").date.shift(-2)
    scored = full.dropna(subset=["label_end"])
    stored = scored.drop(columns="label_end")
    features = stored[["date", "symbol"]].copy()
    features["rsi_14"] = [float(i % 7) for i in range(len(features))]
    if db.get(StockDatasetSnapshot, "snap") is None:
        from datetime import date
        db.add(StockDatasetSnapshot(
            snapshot_id="snap", dataset_sha256="0" * 64, cutoff_date=date(2026, 6, 1), universe=["AAA", "BBB", "CCC"],
            provider="test", feature_config_id="test", horizon_days=1, artifact_path="/nowhere",
            artifact_sha256="0" * 64, metadata_json={}))
        db.flush()
    manifest = {"run_id": run_id, "horizon_days": 1, "final_holdout_metrics": {
        "cost_aware_nonoverlapping_returns": _strategy_metrics(scored, scored.probability.to_numpy())}}
    db.add(StockModelRegistry(run_id=run_id, snapshot_id="snap", manifest_sha256=hashlib.sha256(run_id.encode()).hexdigest(),
                              artifact_path="/nowhere", training_metadata=manifest, created_at=created))
    db.flush()
    for name, frame in (("final_holdout_predictions.csv", stored), ("final_holdout_features.csv", features)):
        raw = frame.to_csv(index=False).encode()
        db.add(StockModelPredictionFile(run_id=run_id, name=name, sha256=hashlib.sha256(raw).hexdigest(),
                                        row_count=len(frame), content_gzip=gzip.compress(raw)))
    db.flush()
    return stored


def test_each_day_is_counted_once_from_the_first_model_that_held_it_out(db):
    first = add_model(db, "a" * 64, "2026-01-05", 60, datetime(2026, 4, 1, tzinfo=timezone.utc))
    # The second model's holdout repeats most of the first one's days and adds 20 new ones.
    second = add_model(db, "b" * 64, "2026-02-02", 60, datetime(2026, 5, 1, tzinfo=timezone.utc), pick="AAA")
    result = build_evidence(db)
    assert result["status"] == "ok" and result["models"] == 2
    new_days = second.loc[second.date > first.date.max()].date.nunique()
    assert result["attribution"]["trades"] == result["sequential"]["count"]
    # One position at a time, free again two sessions after entry: a trade every third day.
    assert new_days == 20
    assert result["sequential"]["count"] == pytest.approx(first.date.nunique() / 3 + new_days / 3, abs=1)
    split = result["attribution"]["split"]
    assert split["net_pct"] == pytest.approx(split["market_pct"] + split["selection_pct"])
    assert result["sequential"]["models_with_trades"] == 2 and result["sequential"]["models_ahead"] == 1
    # The first model picked the best stock, the second the worst: the halves disagree.
    assert result["sequential"]["first_half_pct"] > 0
    assert {row["symbol"] for row in result["attribution"]["best_symbols"]} == {"CCC", "AAA"}
    assert result["attribution"]["signals"][0]["signal"] == "rsi_14"
    assert result["attribution"]["signals_known_for"] == result["attribution"]["trades"]
    losses = result["attribution"]["losses"]
    assert losses["trades"] == losses["pick_trailed_universe"] > 0


def test_no_stored_predictions_is_reported_not_raised(db):
    result = decision_evidence(db)
    assert result["status"] == "unavailable" and "next training run" in result["reason"]
    assert result["sequential"]["verdict"] == "none" and result["attribution"] == {"trades": 0}


def test_overlapping_results_are_worth_fewer_when_the_reader_says_how_long_they_overlap():
    """Each figure averages the next 20 daily moves, so neighbours up to 20 apart share some of them."""
    rng = np.random.default_rng(5)
    moves = rng.normal(0, 0.01, 420)
    values = [float(moves[i:i + 20].mean() + noise) for i, noise in enumerate(rng.normal(0, 0.004, 400))]
    plain, aware = sequential_verdict(values), sequential_verdict(values, overlap=20)
    assert plain == sequential_verdict(values, overlap=0) == sequential_verdict(values, overlap=5)
    assert aware["effective_count"] < 0.8 * plain["effective_count"]
    independent = [float(value) for value in rng.normal(0, 0.01, 400)]
    assert sequential_verdict(independent, overlap=20)["effective_count"] > 200
    assert sequential_verdict(values[:3], overlap=20)["verdict"] == "collecting"
