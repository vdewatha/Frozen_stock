"""A refusal must reach the page as a reason, not as "Internal Server Error"."""
from datetime import datetime
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.api import routes, stock_paper
from app.core.error_answers import install_error_answers
from app.db.base import Base
from app.db.session import get_db
from app.models import AuditLog, RiskRule
from app.services.risk_settings import DEFAULT_RISK_RULES


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def client(db):
    app = FastAPI()
    install_error_answers(app)

    @app.middleware("http")
    async def signed_in(request, call_next):
        request.state.actor, request.state.role = "tester", "admin"
        return await call_next(request)

    @app.get("/database")
    def database():
        raise DataError("INSERT secret", {}, Exception("value too long"))

    app.include_router(routes.router)
    app.include_router(stock_paper.router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


def test_a_trading_cycle_that_is_not_ready_says_what_stops_it(client):
    snapshot = {
        "generated_at": datetime(2026, 12, 31, 15), "paper_trading_allowed": False,
        "checks": [{"name": "Kill switch", "status": "blocked"}, {"name": "Feed", "status": "ready"}],
        "paper_trading_unexpected_warnings": ["Redis"],
    }
    with patch("app.services.readiness.readiness_snapshot", return_value=snapshot):
        answer = client.post("/stock-paper/signal-cycle")
    assert answer.status_code == 409
    assert answer.json()["detail"]["message"] == "No trading cycle now. Not ready: Kill switch, Redis."


def test_a_refused_live_order_is_recorded(client, db):
    answer = client.post("/broker/live/orders", json={"symbol": "SPY", "side": "buy", "quantity": 1})
    assert answer.status_code == 200 and answer.json()["status"] == "blocked"
    db.expire_all()
    assert [row.status for row in db.query(AuditLog).filter_by(action="block_live_order")] == ["blocked"]


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", '"\\ud800"'])
def test_a_risk_setting_that_is_no_number_is_refused_and_not_saved(client, db, value):
    db.add(RiskRule(name="paper", value=dict(DEFAULT_RISK_RULES)))
    db.commit()
    answer = client.patch("/risk/settings", content=f'{{"max_risk_per_trade": {value}}}',
                          headers={"content-type": "application/json"})
    assert answer.status_code == 422 and answer.json()["detail"][0]["loc"][-1] == "max_risk_per_trade"
    db.expire_all()
    assert db.query(RiskRule).one().value == DEFAULT_RISK_RULES


def test_a_value_the_database_cannot_hold_is_named_without_the_statement(client):
    answer = client.get("/database")
    assert answer.status_code == 422 and "cannot be stored" in answer.json()["detail"] and "secret" not in answer.text


def test_a_reason_with_half_a_character_is_refused_and_changes_nothing(client, db):
    db.add(RiskRule(name="paper", value=dict(DEFAULT_RISK_RULES)))
    db.commit()
    with patch("app.services.safety_controls.write_audit_log",
               side_effect=UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")):
        answer = client.post("/safety/kill-switch/enable", json={"reason": "x"})
    assert answer.status_code == 422
    db.rollback()
    db.expire_all()
    assert db.query(RiskRule).one().value == DEFAULT_RISK_RULES


def test_a_market_regime_for_an_unknown_stock_says_why(client):
    answer = client.post("/market-regimes/detect", json={"symbol": "NOPE"})
    assert answer.status_code == 409 and "NOPE" in answer.json()["detail"]


def test_sending_an_order_that_does_not_exist_says_so(client):
    answer = client.post("/stock-paper/orders/0/dispatch")
    assert (answer.status_code, answer.json()["detail"]) == (404, "There is no such record.")
