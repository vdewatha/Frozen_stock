"""The model-performance check reads whole sessions, and a breach is counted once per piece of evidence.

Production, 2026-12-28: the old check compared 30 rows of one session with
the rest of that session and the two before it (hit rate 33% against 58%),
and the monitor counted that one reading 116 times in ten hours.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import ModelPrediction, StockMonitoringBreach
from app.services import model_performance_monitor as monitor
from app.services import stock_monitoring

UTC = timezone.utc
STOCKS = [f"S{n:02d}" for n in range(20)]


def sessions(count: int, end: date = date(2026, 12, 24)) -> list[date]:
    days, day = [], end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def session_rows(day: date, horizon: int, hit_rate: float, *, stocks=STOCKS, realized=True, models="forest,logistic",
                 source="database:yfinance", probability=0.6, start_id=0) -> list[monitor.Prediction]:
    """One session: the first ``hit_rate`` share of the stocks went the way the forecast said."""
    hits = round(hit_rate * len(stocks))
    rows = []
    for index, symbol in enumerate(stocks):
        up = index < hits                                   # probability >= 0.5 says "up"
        rows.append(monitor.Prediction(start_id + index, symbol, day, horizon, source, models, probability, realized,
                                       up if realized else None, (probability - float(up)) ** 2 if realized else None))
    return rows


def history(rates: list[float], horizon: int = 1, **kwargs) -> list[monitor.Prediction]:
    rows = []
    for number, (day, rate) in enumerate(zip(sessions(len(rates)), rates)):
        rows += session_rows(day, horizon, rate, start_id=number * 1000, **kwargs)
    return rows


STEADY = [0.6, 0.55, 0.65, 0.6, 0.5, 0.6, 0.7, 0.55, 0.6, 0.65]     # mean 0.60


def test_one_bad_session_is_not_decay():
    """The production reading: the newest session at 33% after sessions near 58%."""
    reading = monitor.evaluate_horizon(history(STEADY * 4 + [0.35]), 1)
    assert reading["status"] == "clear"
    assert reading["recent"]["sessions"] == 10 and reading["recent"]["periods"] == 10
    assert reading["hit_rate_delta"] > -0.05


def test_a_lasting_fall_is_a_breach_and_the_windows_share_nothing():
    days = sessions(50)
    reading = monitor.evaluate_horizon(history(STEADY * 4 + [0.35, 0.3, 0.4, 0.35, 0.3, 0.4, 0.35, 0.3, 0.35, 0.4]), 1)
    assert reading["status"] == "breach" and reading["tripped"] == ["hit_rate"]
    assert reading["recent"]["hit_rate"] == pytest.approx(0.35) and reading["baseline"]["hit_rate"] == pytest.approx(0.6, abs=0.005)
    assert reading["hit_rate_delta"] == pytest.approx(-0.25, abs=0.005) and reading["hit_rate_noise"] < 0.1
    # every forecast here says 60%, so a 25-point fall in hits moves the Brier score by 0.05: under its limit
    assert reading["brier_degradation"] == pytest.approx(0.05, abs=0.002)
    assert reading["recent"]["first_session"] == days[40].isoformat() and reading["recent"]["last_session"] == days[49].isoformat()
    # one session (the horizon) lies between the windows, so no outcome is on both sides
    assert reading["baseline"]["last_session"] == days[38].isoformat()
    assert reading["baseline"]["sessions"] == 39 and reading["comparable_stocks"] == 20
    assert reading["evidence_through"] == days[49].isoformat()


def test_a_fall_smaller_than_the_limit_is_clear_and_one_between_the_limits_warns():
    assert monitor.evaluate_horizon(history(STEADY * 4 + [0.55] * 10), 1)["status"] == "clear"
    warned = monitor.evaluate_horizon(history(STEADY * 4 + [0.5, 0.45] * 5), 1)
    assert warned["status"] == "warning" and warned["tripped"] == ["hit_rate"]


def test_too_few_sessions_is_unknown_and_says_what_is_needed():
    reading = monitor.evaluate_horizon(history(STEADY * 2), 1)
    assert reading["status"] == "unknown" and "Needs 32 sessions" in reading["reason"] and "20 matured so far" in reading["reason"]
    assert reading["sessions_matured"] == 20 and "recent" not in reading


def test_neighbouring_sessions_of_a_long_horizon_are_one_period():
    """Five-session forecasts made on five neighbouring sessions share their outcome: fifteen sessions are three periods."""
    rates = [0.6] * 40 + [0.35] * 15                         # 55 sessions: 30 baseline, a gap of 5, 15 recent... and 5 spare
    reading = monitor.evaluate_horizon(history(rates, horizon=5), 5)
    assert reading["recent"]["sessions"] == 15 and reading["recent"]["periods"] == 3
    assert reading["baseline"]["periods"] == 7 and reading["degrees_of_freedom"] == 8
    assert reading["status"] == "breach"
    # the same fall, but the periods themselves swing as much: not distinguishable from their own variation
    noisy = [0.3] * 5 + [0.9] * 5 + [0.3] * 5 + [0.9] * 5 + [0.3] * 5 + [0.9] * 5 + [0.6] * 10 + [0.1] * 5 + [0.5] * 5 + [0.7] * 5
    reading = monitor.evaluate_horizon(history(noisy, horizon=5), 5)
    assert reading["hit_rate_delta"] < -0.15 and reading["status"] == "clear"
    assert reading["hit_rate_noise"] > abs(reading["hit_rate_delta"])


def test_only_stocks_predicted_in_both_windows_are_compared():
    rows = history(STEADY * 5)
    newcomers = [f"N{n}" for n in range(30)]
    for number, day in enumerate(sessions(50)[-10:]):          # thirty new stocks, all wrong, in the recent window only
        rows += session_rows(day, 1, 0.0, stocks=newcomers, start_id=900_000 + number * 100)
    reading = monitor.evaluate_horizon(rows, 1)
    assert reading["comparable_stocks"] == 20 and reading["status"] == "clear"
    assert reading["recent"]["predictions"] == 200


def test_a_change_of_models_starts_the_evidence_again():
    days = sessions(50)
    rows = []
    for number, day in enumerate(days):
        rows += session_rows(day, 1, 0.6 if number < 38 else 0.3, start_id=number * 1000,
                             models="forest,logistic" if number < 38 else "boosting,forest,logistic")
    reading = monitor.evaluate_horizon(rows, 1)
    assert reading["status"] == "unknown" and reading["sessions_since_model_change"] == 12
    assert reading["models"] == "boosting,forest,logistic" and "12 matured so far" in reading["reason"]


def test_unmatured_sessions_and_second_sources_are_not_counted():
    days = sessions(51)
    rows = [row for row in history(STEADY * 5 + [0.6]) if row.day != days[50]]
    rows += session_rows(days[50], 1, 0.0, realized=False, start_id=700_000)                 # not matured yet
    rows += session_rows(days[49], 1, 0.0, stocks=STOCKS[:3], source="database:yahoo_chart", start_id=800_000)
    reading = monitor.evaluate_horizon(rows, 1)
    assert reading["evidence_through"] == days[49].isoformat() and reading["sessions_matured"] == 50
    assert reading["recent"]["predictions"] == 200            # the three second-source rows did not add to the session


def test_horizons_are_judged_apart_and_the_evidence_key_names_the_newest_matured_sessions():
    one = history(STEADY * 5, horizon=1)
    five = history([0.6] * 40 + [0.3] * 15, horizon=5)
    twenty = history([0.2] * 30, horizon=20)                  # far too short for a 20-session reading
    reading = monitor.evaluate(one + five + twenty)
    by_horizon = {item["horizon_days"]: item["status"] for item in reading["horizons"]}
    assert by_horizon == {1: "clear", 5: "breach", 20: "unknown"}
    assert reading["status"] == "breach" and reading["worst"]["horizon_days"] == 5
    assert reading["evidence_key"] == f"1d:{sessions(50)[-1].isoformat()}|5d:{sessions(55)[-1].isoformat()}"
    nothing = monitor.evaluate(twenty)
    assert nothing["status"] == "unknown" and nothing["evidence_key"] is None and nothing["worst"] is None


def test_window_sizes():
    assert monitor.window_sizes(1) == {"period_sessions": 1, "recent_periods": 10, "gap_sessions": 1,
                                       "min_baseline_periods": 20, "max_baseline_periods": 40, "sessions_needed": 32}
    assert monitor.window_sizes(5)["sessions_needed"] == 55 and monitor.window_sizes(20)["sessions_needed"] == 220
    assert monitor.t_critical(7) == 2.365 and monitor.t_critical(11) == 2.228 and monitor.t_critical(500) == 2.0


# ------------------------------------------------------------------ the monitor

@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monitor._cache.clear()
    with Session(engine) as session:
        yield session


def store(db, rows) -> None:
    db.add_all([ModelPrediction(
        symbol=row.symbol, prediction_date=row.day, horizon_days=row.horizon, source=row.source,
        probability_up=Decimal(str(row.probability)), probability_down=Decimal(str(1 - row.probability)),
        expected_return=Decimal("0"), probabilities_by_model={name: row.probability for name in row.models.split(",")},
        is_realized=row.realized, realized_up=row.up,
        brier_score=Decimal(str(round(row.brier, 6))) if row.brier is not None else None,
    ) for row in rows])
    db.commit()


def check(status: str, key: str | None, scope: str = "model", name: str = "model.realized_performance") -> dict:
    return {"key": name, "category": "model", "metric": "m", "status": status, "message": "", "value": {},
            "threshold": {}, "details": {"evidence": {"key": key}} if key else {}, "action_scope": scope}


def test_the_check_reads_stored_predictions_and_rereads_only_when_they_change(db, monkeypatch):
    monkeypatch.setattr(monitor, "LOOKBACK_DAYS", 36_500)  # the forecasts below have fixed dates of 2026
    assert stock_monitoring._performance_drift(db)["status"] == "unknown"
    store(db, history(STEADY * 4 + [0.35, 0.3, 0.4, 0.35, 0.3, 0.4, 0.35, 0.3, 0.35, 0.4]))
    result = stock_monitoring._performance_drift(db)
    assert result["status"] == "breach" and result["action_scope"] == "model"
    assert result["value"]["recent_hit_rate"] == pytest.approx(0.35) and result["value"]["baseline_hit_rate"] == pytest.approx(0.6, abs=0.005)
    assert result["value"]["recent_sessions"] == 10 and result["value"]["tripped"] == ["hit_rate"]
    assert result["details"]["evidence"]["key"] == f"1d:{sessions(50)[-1].isoformat()}"
    assert result["details"]["horizons"][0]["recent"]["last_session"] == sessions(50)[-1].isoformat()
    assert "1-session forecasts got worse" in result["message"]
    reads = []
    real = monitor.read_predictions
    monkeypatch.setattr(monitor, "read_predictions", lambda *a, **k: reads.append(1) or real(*a, **k))
    stock_monitoring._performance_drift(db)
    assert reads == []                                        # nothing changed: the stored reading is reused
    store(db, session_rows(sessions(50)[-1] + timedelta(days=4), 1, 0.3, start_id=0))
    assert stock_monitoring._performance_drift(db)["details"]["evidence"]["key"] != result["details"]["evidence"]["key"]
    assert reads == [1]


def test_the_same_evidence_read_again_is_not_a_second_observation(db):
    now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    first = stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-24"), now)
    assert (first["status"], first["consecutive_count"]) == ("observed", 1)
    for minutes in range(5, 600, 5):                          # ten hours of five-minute monitor runs
        again = stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-24"), now + timedelta(minutes=minutes))
    assert (again["status"], again["consecutive_count"]) == ("observed", 1)
    row = db.query(StockMonitoringBreach).one()
    assert row.first_observed_at.replace(tzinfo=UTC) == now and row.last_observed_at.replace(tzinfo=UTC) == now + timedelta(minutes=595)
    # the next session matures a day later and still shows it: that is the second observation
    later = now + timedelta(days=1)
    second = stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-28"), later)
    assert (second["status"], second["consecutive_count"]) == ("persistent", 2)
    assert stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-28"), later + timedelta(minutes=5))["consecutive_count"] == 2
    # a clear reading ends the run; the next breach starts at one
    assert stock_monitoring._persist_breach(db, check("clear", "1d:2026-12-29"), later + timedelta(days=1))["status"] == "cleared"
    restart = stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-30"), later + timedelta(days=2))
    assert (restart["status"], restart["consecutive_count"]) == ("observed", 1)
    # insufficient evidence in between also ends the run
    stock_monitoring._persist_breach(db, check("unknown", None), later + timedelta(days=3))
    assert stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-31"), later + timedelta(days=4))["consecutive_count"] == 1


def test_a_breach_counted_the_old_way_starts_again_at_one(db):
    """The row production holds today: persistent, 116 in a row, no evidence recorded."""
    now = datetime(2026, 12, 29, 2, 20, tzinfo=UTC)
    db.add(StockMonitoringBreach(breach_key="model.realized_performance", category="model", metric="m", status="persistent",
                                 severity="critical", consecutive_count=116, first_observed_at=now - timedelta(hours=10),
                                 last_observed_at=now - timedelta(minutes=5), details={"recent_count": 30}))
    db.commit()
    state = stock_monitoring._persist_breach(db, check("breach", "1d:2026-12-24"), now)
    assert (state["status"], state["consecutive_count"]) == ("observed", 1)


def test_safety_checks_keep_their_immediate_counting(db):
    """Broker, data, risk and infrastructure checks still persist on the second look inside twenty minutes."""
    now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    safety = check("breach", "ignored", scope="safety", name="health.broker")
    assert stock_monitoring._persist_breach(db, safety, now)["status"] == "observed"
    second = stock_monitoring._persist_breach(db, safety, now + timedelta(minutes=5))
    assert (second["status"], second["consecutive_count"]) == ("persistent", 2)
    # a model check that names no evidence is counted by the clock too, as before
    plain = check("breach", None, name="model.other")
    stock_monitoring._persist_breach(db, plain, now)
    assert stock_monitoring._persist_breach(db, plain, now + timedelta(minutes=5))["status"] == "persistent"


def test_the_distribution_checks_name_the_newest_session_as_their_evidence(db):
    store(db, history(STEADY * 2))
    checks = stock_monitoring._distribution_drift(db)
    assert {item["key"] for item in checks} == {"model.prediction_distribution", "model.input_features"}
    assert all(item["details"]["evidence"]["key"] == sessions(20)[-1].isoformat() for item in checks)


def _forecasts(db, days, probability, *, stocks=STOCKS, volatility=lambda index, number: 0.02):
    """Three horizons a stock and session, stored in ticker order as a run stores them."""
    for number, day in enumerate(sessions(days)):
        for index, symbol in enumerate(stocks):
            for horizon in (1, 5, 20):
                value = Decimal(str(round(probability(index, number), 4)))
                db.add(ModelPrediction(symbol=symbol, prediction_date=day, horizon_days=horizon, source="x",
                                       probability_up=value, probability_down=1 - value, expected_return=Decimal(0),
                                       features={"volatility_20": volatility(index, number)}, is_realized=False,
                                       created_at=datetime(day.year, day.month, day.day, 12) + timedelta(seconds=index)))
    db.commit()
    return {item["key"]: item for item in stock_monitoring._distribution_drift(db)}


def test_stocks_that_differ_from_each_other_are_not_a_drift(db):
    """Every session is the same; the last ten tickers were compared with the others and gave two breaches."""
    found = _forecasts(db, 13, lambda index, _day: 0.75 if index >= 10 else 0.45,
                       volatility=lambda index, _day: 0.01 if index >= 10 else 0.03 + 0.0005 * (index % 3))
    assert {item["status"] for item in found.values()} == {"clear"}
    assert found["model.prediction_distribution"]["details"]["recent_count"] == 3 * 60


def test_the_same_stocks_moving_together_are_a_drift(db):
    found = _forecasts(db, 13, lambda _index, day: 0.75 if day >= 10 else 0.5,
                       volatility=lambda index, day: 0.02 + 0.001 * (index % 3) + (0.02 if day >= 10 else 0))
    assert {item["status"] for item in found.values()} == {"breach"}
    assert found["model.prediction_distribution"]["value"]["absolute_mean_shift"] == pytest.approx(0.25)


def test_a_stock_that_just_joined_is_not_a_drift(db):
    _forecasts(db, 13, lambda _index, _day: 0.5, stocks=STOCKS[:12])
    found = _forecasts(db, 2, lambda _index, _day: 0.95, stocks=[f"NEW{n}" for n in range(12)])
    assert found["model.prediction_distribution"]["status"] == "clear"


def test_too_few_sessions_say_unknown(db):
    assert {item["status"] for item in _forecasts(db, 7, lambda *_: 0.5).values()} == {"unknown"}


@pytest.mark.postgres
def test_the_check_and_its_counting_on_postgresql(postgres_schema):
    """The reads and the JSON written by the counting, on the server the app really uses."""
    monitor._cache.clear()
    with Session(postgres_schema.engine) as session:
        store(session, history(STEADY * 4 + [0.35, 0.3, 0.4, 0.35, 0.3, 0.4, 0.35, 0.3, 0.35, 0.4]))
        store(session, history([0.6] * 30, horizon=5))
        result = stock_monitoring._performance_drift(session)
        assert result["status"] == "breach" and result["value"]["horizon_days"] == 1
        assert [item["status"] for item in result["details"]["horizons"]] == ["breach", "unknown"]
        assert {item["status"] for item in stock_monitoring._distribution_drift(session)} <= {"clear", "warning", "breach", "unknown"}
        now = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
        for minutes in (0, 5, 10):
            state = stock_monitoring._persist_breach(session, result, now + timedelta(minutes=minutes))
            session.commit()
        assert (state["status"], state["consecutive_count"]) == ("observed", 1)
        row = session.query(StockMonitoringBreach).one()
        assert row.details["evidence"] == {"key": result["details"]["evidence"]["key"], "counted": result["details"]["evidence"]["key"]}
        newer = dict(result, details=result["details"] | {"evidence": {"key": "1d:2026-12-28"}})
        assert stock_monitoring._persist_breach(session, newer, now + timedelta(days=1))["status"] == "persistent"


def test_thin_early_sessions_and_stuck_predictions_do_not_hide_a_reading():
    """Production: ten scattered sessions of 4-7 stocks before the full list began, and a session stuck at 87% scored."""
    days = sessions(60)
    rows = []
    for number, day in enumerate(days):
        if number < 10:                                      # the thin start: five stocks a session
            rows += session_rows(day, 1, 0.0, stocks=STOCKS[:5], start_id=number * 1000)
        else:
            rows += session_rows(day, 1, STEADY[number % 10], start_id=number * 1000)
    stuck = days[30]                                          # three of its twenty predictions will never be scored
    rows = [row for row in rows if not (row.day == stuck and row.symbol in STOCKS[-3:])]
    rows += session_rows(stuck, 1, 0.0, stocks=STOCKS[-3:], realized=False, start_id=990_000)
    reading = monitor.evaluate_horizon(rows, 1)
    assert reading["status"] == "clear" and reading["comparable_stocks"] == 20
    assert reading["sessions_matured"] == 50 and reading["baseline"]["sessions"] == 39       # the stuck session is read
    assert reading["baseline"]["first_session"] == days[10].isoformat()
