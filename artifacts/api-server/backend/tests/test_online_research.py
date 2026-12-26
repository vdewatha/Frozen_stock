from datetime import datetime, timedelta, timezone
from copy import deepcopy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.models import IntradayBar, OnlineResearchForecast
from app.services.online_research import advance_online_research, online_research_status

START = datetime(2026, 9, 28, 14, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def add_bar(db, minute, close=100, provider="alpaca_iex", feed="iex", ingest=None):
    at = START + timedelta(minutes=minute)
    db.add(IntradayBar(symbol="SPY", timeframe="1m", opened_at=at,
                       open=close, high=close, low=close, close=close, volume=100,
                       provider=provider, feed_class=feed, exchange_timestamp=at,
                       ingested_at=ingest or at + timedelta(minutes=2)))
    db.flush()


def seed(db):
    for minute in range(6):
        add_bar(db, minute, 100 + minute/10)


def run(db, minute):
    result = advance_online_research(db, now=START + timedelta(minutes=minute))
    db.commit()
    return result


def test_prediction_precedes_outcome_and_replay_is_idempotent(db):
    seed(db)
    run(db, 7)
    run(db, 7)
    row = db.query(OnlineResearchForecast).one()
    assert row.status == "pending"
    assert row.issued_at < row.target_at
    frozen = dict(row.prediction)
    assert frozen["training_examples"] == 0
    add_bar(db, 15, 101)
    run(db, 16)
    assert row.status == "pending"
    run(db, 17)
    assert row.status == "scored"
    assert row.outcome["label"] == 1
    assert row.outcome["model"]["brier"] == 0.25
    add_bar(db, 16, 101)
    for minute in range(17, 22):
        add_bar(db, minute, 101)
    run(db, 23)
    rows = db.query(OnlineResearchForecast).order_by(OnlineResearchForecast.id).all()
    assert len(rows) == 2
    assert rows[0].prediction == frozen
    assert rows[1].prediction["training_examples"] == 1
    assert rows[1].prediction["probability_up"] != 0.5
    run(db, 23)
    assert db.query(OnlineResearchForecast).count() == 2
    assert online_research_status(db)["execution_eligible"] is False


@pytest.mark.parametrize("minute", [6, 9, 400])
def test_no_forecasts_from_unfinished_stale_or_closed_session(db, minute):
    seed(db)
    run(db, minute)
    assert db.query(OnlineResearchForecast).count() == 0


def test_missing_target_expires_never_uses_nearest_bar_or_late_backfill(db):
    seed(db)
    run(db, 7)
    add_bar(db, 16, 110)
    run(db, 31)
    row = db.query(OnlineResearchForecast).one()
    assert row.status == "expired"
    add_bar(db, 15, 101)
    run(db, 32)
    assert row.status == "expired"
    assert row.outcome is None


def test_backfill_after_deadline_cannot_score_pending(db):
    seed(db)
    run(db, 7)
    add_bar(db, 15, 101, ingest=START + timedelta(minutes=32))
    run(db, 32)
    assert db.query(OnlineResearchForecast).one().status == "expired"


def test_feed_isolation_and_missing_minutes(db):
    for minute in range(6):
        add_bar(db, minute, provider="tradier", feed="sip")
    run(db, 7)
    assert db.query(OnlineResearchForecast).count() == 0
    for minute in (0, 1, 2, 4, 5, 6):
        add_bar(db, minute)
    run(db, 8)
    assert db.query(OnlineResearchForecast).count() == 0


def test_future_ingestion_rejected(db):
    seed(db)
    db.query(IntradayBar).update({"ingested_at": START + timedelta(minutes=20)})
    run(db, 7)
    assert db.query(OnlineResearchForecast).count() == 0


def test_naive_clock_rejected(db):
    with pytest.raises(ValueError):
        advance_online_research(db, now=START.replace(tzinfo=None))


@pytest.mark.parametrize("bad", [None, [], {},
    {"source_close": "bad"}, {"probability_up": 2},
    {"baseline_up": True}, {"features": [1, 2]}])
def test_invalid_pending_forecast_does_not_block_valid_scoring(db, bad):
    seed(db)
    run(db, 7)
    broken = db.query(OnlineResearchForecast).one()
    valid_prediction = deepcopy(broken.prediction)
    valid = OnlineResearchForecast(symbol="AAPL", version=broken.version,
        source_at=broken.source_at, issued_at=broken.issued_at,
        target_at=broken.target_at, status="pending", prediction=valid_prediction)
    db.add(valid)
    broken.prediction = ({**valid_prediction, **bad} if isinstance(bad, dict) and bad else bad)
    frozen = deepcopy(broken.prediction)
    add_bar(db, 15, 101)
    bar = db.query(IntradayBar).filter_by(symbol="SPY", opened_at=START+timedelta(minutes=15)).one()
    db.add(IntradayBar(symbol="AAPL", timeframe="1m", opened_at=bar.opened_at,
        open=101, high=101, low=101, close=101, volume=100,
        provider="alpaca_iex", feed_class="iex", exchange_timestamp=bar.opened_at,
        ingested_at=bar.ingested_at))
    run(db, 17)
    assert broken.status == "invalid"
    assert broken.prediction == frozen
    assert broken.outcome is None
    assert valid.status == "scored"
    run(db, 18)
    report = online_research_status(db)
    spy = next(item for item in report["symbols"] if item["symbol"] == "SPY")
    assert spy["invalid_forecasts"] == 1
    assert spy["scored"] == 0
    assert spy["metric_window"] == 0


@pytest.mark.parametrize("observed", ["2026-09-28T14:30:00+00:00", "2026-09-28T13:50:00", "invalid"])
def test_training_never_uses_future_or_unverifiable_outcomes(db, observed):
    seed(db)
    db.add(OnlineResearchForecast(symbol="SPY", version="iex-sgd-v1",
        source_at=START-timedelta(minutes=30), issued_at=START-timedelta(minutes=28),
        target_at=START-timedelta(minutes=20), status="scored",
        prediction={"features": [1, 1, 1]}, outcome={"label": 1, "observed_at": observed}))
    db.commit()
    run(db, 7)
    forecast = db.query(OnlineResearchForecast).filter_by(status="pending").one()
    assert forecast.prediction["training_examples"] == 0
    assert forecast.prediction["probability_up"] == 0.5


def test_source_bar_cannot_be_ingested_before_it_finishes(db):
    seed(db)
    bar = db.query(IntradayBar).order_by(IntradayBar.opened_at.desc()).first()
    bar.ingested_at = bar.opened_at + timedelta(seconds=30)
    run(db, 7)
    assert db.query(OnlineResearchForecast).count() == 0


def test_invalid_target_expires_instead_of_remaining_pending_forever(db):
    seed(db)
    run(db, 7)
    add_bar(db, 15, close=0)
    run(db, 31)
    row = db.query(OnlineResearchForecast).one()
    assert row.status == "expired" and row.outcome is None


def test_status_compares_against_neutral_probability_baseline(db):
    seed(db)
    run(db, 7)
    add_bar(db, 15, 101)
    run(db, 17)
    status = next(row for row in online_research_status(db)["symbols"] if row["symbol"] == "SPY")
    assert status["neutral_brier"] == 0.25
    assert status["beats_neutral_baseline"] is False


@pytest.mark.parametrize("damage", ["label", "features", "probability", "loss", "missing_loss", "close"])
def test_invalid_scored_evidence_is_not_reported_or_used_for_training(db, damage):
    seed(db)
    run(db, 7)
    add_bar(db, 15, 101)
    run(db, 17)
    row = db.query(OnlineResearchForecast).one()
    prediction, outcome = deepcopy(row.prediction), deepcopy(row.outcome)
    if damage == "label":
        outcome["label"] = 0
    elif damage == "features":
        prediction["features"] = [1, 2]
    elif damage == "probability":
        prediction["probability_up"] = 2
    elif damage == "loss":
        outcome["model"]["brier"] = 0
    elif damage == "missing_loss":
        outcome.pop("model")
    else:
        outcome["close"] = -1
    row.prediction, row.outcome = prediction, outcome
    db.commit()
    status = next(r for r in online_research_status(db)["symbols"] if r["symbol"] == "SPY")
    assert status["brier"] is None
    assert status["metric_window"] == 0
    assert status["invalid_scored_observations"] == 1
    assert status["strategy_comparison"]["paired_observations"] == 0
    for minute in range(16, 22):
        add_bar(db, minute, 101)
    run(db, 23)
    forecast = db.query(OnlineResearchForecast).filter_by(status="pending").one()
    assert forecast.prediction["training_examples"] == 0
    assert forecast.prediction["probability_up"] == .5
    assert row.outcome == outcome


def _scored_history(db, count):
    """``count`` verified scored forecasts with a real shadow observation, one every two minutes before START."""
    from types import SimpleNamespace

    from app.services import online_research as online

    for index in range(count):
        source = START - timedelta(days=3) + timedelta(minutes=2 * index)
        issued, target = source + timedelta(minutes=2, seconds=5), source + timedelta(minutes=10)
        observed = target + timedelta(minutes=2)
        features, close = [0.01 * (index % 7), -0.02 * (index % 5), 0.03 * (index % 3)], 100 + (index % 9 - 4) / 10
        label, comparators = int(close > 100), online._comparators(features, 0.51, 0.5)
        prediction = {"features": features, "source_close": 100.0, "probability_up": 0.51, "baseline_up": 0.5,
                      "comparators": comparators, "shadow": online.shadow.plan(issued, target, comparators["probabilities"])}
        entry_at = datetime.fromisoformat(prediction["shadow"]["entry_at"])
        entry = SimpleNamespace(opened_at=entry_at, open=100.0, ingested_at=entry_at + timedelta(minutes=2))
        db.add(OnlineResearchForecast(
            symbol="SPY", version=online.VERSION, source_at=source, issued_at=issued, target_at=target,
            status="scored", prediction=prediction, outcome={
                "label": label, "close": close, "observed_at": observed.isoformat(),
                "model": online._loss(0.51, label), "baseline": online._loss(0.5, label),
                "comparators": online._comparison_scores(prediction, label),
                "shadow": online.shadow.observe(prediction["shadow"], entry, close, now=observed)}))
    db.commit()


def test_one_training_pass_gives_the_model_of_one_call_an_example(db):
    import numpy as np
    from sklearn.linear_model import SGDClassifier

    from app.services import online_research as online
    from app.services import online_return_challenger as returns

    _scored_history(db, 120)
    seed(db)
    run(db, 7)
    row = db.query(OnlineResearchForecast).filter_by(status="pending").one()
    history = db.query(OnlineResearchForecast).filter_by(status="scored").order_by(OnlineResearchForecast.id).all()
    stepwise = SGDClassifier(loss="log_loss", learning_rate="constant", eta0=0.01, random_state=42, shuffle=False)
    for past in history:
        stepwise.partial_fit([past.prediction["features"]], [past.outcome["label"]], classes=np.array([0, 1]))
    features = row.prediction["features"]
    assert row.prediction["training_examples"] == 120
    assert row.prediction["probability_up"] == pytest.approx(
        float(stepwise.predict_proba([features])[0, 1]), abs=1e-12)
    issued = START + timedelta(minutes=7)
    assert row.prediction["return_challenger"] == returns.predict(history, features, symbol="SPY", now=issued)
    assert row.prediction["return_challenger"]["training_examples"] == 120
    assert online._EVIDENCE[db.get_bind()]["SPY"]


def test_a_scored_forecast_is_read_from_the_database_once(db):
    from sqlalchemy import event

    _scored_history(db, 40)
    seed(db)
    loaded = []
    event.listen(OnlineResearchForecast, "load", lambda target, _context: loaded.append(target.id))
    run(db, 7)
    assert len(loaded) == 40
    db.expunge_all()
    loaded.clear()
    add_bar(db, 6, 100.7)
    run(db, 8)
    assert len(loaded) == 1  # only the pending forecast issued a minute ago
    newest = db.query(OnlineResearchForecast).order_by(OnlineResearchForecast.id.desc()).first()
    assert newest.prediction["training_examples"] == 40


def test_a_rolled_back_score_is_not_remembered(db):
    """The outcome a rolled-back run computed must not train the model after the row is scored again."""
    from app.services import online_research as online

    seed(db)
    run(db, 7)
    for minute in range(8, 16):
        add_bar(db, minute, 101)
    db.commit()
    first = START + timedelta(minutes=17)
    advance_online_research(db, now=first)
    db.rollback()
    remembered = online._EVIDENCE.get(db.get_bind(), {}).get("SPY", {})
    assert not remembered
    assert db.query(OnlineResearchForecast).one().status == "pending"
    run(db, 18)
    scored = db.query(OnlineResearchForecast).filter_by(status="scored").one()
    assert datetime.fromisoformat(scored.outcome["observed_at"]) == START + timedelta(minutes=18)
