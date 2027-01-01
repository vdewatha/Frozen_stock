"""Small faults found while looking for larger ones, each with the run that showed it."""
import pytest
from fastapi import HTTPException

from app.api.routes import check_risk
from app.models import StockPaperRecoveryEvent
from app.services.stock_recovery import _event, recovery_status
from tests.test_operator_stops_hold import db  # noqa: F401  the fixture


@pytest.mark.parametrize("field", ["symbol", "strategy", "action"])
def test_the_risk_check_refuses_a_list_where_text_belongs(field):
    """It answered "Internal Server Error"."""
    with pytest.raises(HTTPException) as refused:
        check_risk({"symbol": "SPY", "strategy": "rsi2", "action": "BUY", "confidence": 0.9} | {field: ["SPY"]})
    assert refused.value.status_code == 422


def test_the_last_flatten_can_be_read_back_after_an_hour_of_heartbeats(db):  # noqa: F811
    """The panel looks there for a lost answer; two heartbeats a minute had pushed it out after twelve minutes."""
    _event(db, action="flatten", status="complete", actor="user_op", reason="Sold: SPY 2.", payload={"positions": []})
    for _ in range(120):
        _event(db, action="watchdog_heartbeat", status="clear", actor="stock_watchdog", reason="Independent watchdog evaluation")
    db.commit()
    assert db.query(StockPaperRecoveryEvent).count() >= 121
    assert [row["reason"] for row in recovery_status(db)["events"] if row["action"] == "flatten"] == ["Sold: SPY 2."]
