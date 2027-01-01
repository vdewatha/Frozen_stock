"""Alpaca writes "canceled" and the app itself "cancelled": an order ended either way must be over for both."""
from datetime import timedelta
from unittest.mock import patch

import pytest

from app.models.stock_paper import StockPaperOrder
from app.services import stock_forward_trial as trials
from tests.test_entry_protections import sqlite_db  # noqa: F401  (fixture)
from tests.test_missed_mistakes_cost_probes import TUESDAY, _bar, _run, desk  # noqa: F401  (fixture)
from tests.test_missed_mistakes_trial_score import CLOSE, Trial, db  # noqa: F401  (fixture)


@pytest.mark.parametrize("status", ["canceled", "cancelled", "expired", "rejected"])
def test_a_cost_test_whose_buy_ended_unfilled_does_not_stop_the_next_ones(desk, status):  # noqa: F811
    db, _account = desk
    assert _run(db, TUESDAY)["status"] == "buy_submitted"
    db.query(StockPaperOrder).one().status = status
    tomorrow = TUESDAY + timedelta(days=1)
    _bar(db, "90", tomorrow - timedelta(minutes=1))
    db.commit()
    assert _run(db, tomorrow)["status"] == "buy_submitted"


@pytest.mark.parametrize("status,allocated", [("new", 300), ("unknown", 300), ("canceled", 0), ("cancelled", 0), ("expired", 0), ("rejected", 0)])
def test_only_an_order_that_can_still_buy_uses_up_a_trials_budget(db, status, allocated):  # noqa: F811
    trial = Trial(db, aaa_exits=(("10", "110", 16),))  # both of its stocks are sold again
    trial.trial.strategy_id = 1
    order = trial.order("AAA", "buy", [])
    order.strategy_id, order.status, order.quantity, order.limit_price = 1, status, 3, 100
    db.flush()
    with patch.object(trials, "active_paper_account", return_value=trial.account):
        assert trials._trial_allocated_notional(db, trial.trial) == allocated


@pytest.mark.parametrize("status,intent", [("new", "operator_stop"), ("canceled", None), ("cancelled", None), ("expired", None)])
def test_a_buy_that_ended_unfilled_leaves_a_stopped_trial_nothing_to_sell(db, status, intent):  # noqa: F811
    trial = Trial(db, aaa_exits=())
    for fill in db.query(trials.StockPaperFill).filter_by(order_id=trial.aaa.entry_order_id):
        db.delete(fill)
    db.get(StockPaperOrder, trial.aaa.entry_order_id).status = status
    trials._ensure_exit_intents(db, trial.trial, "operator_stop", CLOSE)
    assert trial.aaa.exit_reason == intent
