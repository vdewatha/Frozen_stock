"""A fill that lands while the broker is being read is not missing cash, and missing cash still is."""
from datetime import timedelta

import pytest

from app.models import StockPaperRecoveryState
from app.services.stock_paper_ledger import reconcile_stock_paper_account
from tests.test_alpaca_activity_ledger import initialize, ledger  # noqa: F401
from tests.test_false_halts import _own, fill, holding, order

READS = ("account", "positions", "orders", "fills")


class Moving:
    """Passes every request on, and lets the next planned fill happen after the named one."""

    def __init__(self, broker, plan):
        self.broker, self.plan, self.asked = broker, list(plan), []

    def __getattr__(self, name):
        value = getattr(self.broker, name)
        if name not in READS:
            return value

        def request(*args, **kwargs):
            answer = value(*args, **kwargs)
            answer = list(answer) if isinstance(answer, list) else dict(answer)
            self.asked.append(name)
            if self.plan and self.plan[0][0] == name:
                self.plan.pop(0)[1]()
            return answer
        return request


@pytest.fixture
def waiting(ledger):  # noqa: F811
    """An order for nine shares at 100 that nothing has filled yet."""
    db, broker = ledger
    initialize(db, broker)
    _own(db, broker, order("new", "9", "0", None, status="new"))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    return db, broker


def fills(broker, total, cash=None, posted=True):
    def happen():
        broker.order_rows[-1] = order("new", "9", str(total), "100", minutes_ago=0)
        if posted:
            broker.rows.append(fill("new", total, "1", "100"))
        holding(broker, str(total), cash or str(1000 - 100 * total))
    return happen


@pytest.mark.parametrize("posted", [True, False])  # the activity of a fill can also come later
@pytest.mark.parametrize("request_name", READS[:3])
def test_a_fill_between_two_requests_does_not_halt(waiting, request_name, posted):
    db, broker = waiting
    moving = Moving(broker, [(request_name, fills(broker, 1, posted=posted))])
    assert reconcile_stock_paper_account(db, moving)["status"] == "reconciled"
    state = db.get(StockPaperRecoveryState, 1)
    assert state is None or not state.accounting_review_required


def test_a_second_fill_during_the_second_reading_does_not_halt(waiting):
    db, broker = waiting
    moving = Moving(broker, [("account", fills(broker, 1)), ("positions", lambda: None), ("account", fills(broker, 2))])
    assert reconcile_stock_paper_account(db, moving)["status"] == "reconciled"


def test_a_missing_cent_next_to_a_fill_still_halts(waiting):
    db, broker = waiting
    moving = Moving(broker, [("account", fills(broker, 1, cash="899.99"))])
    assert reconcile_stock_paper_account(db, moving)["status"] == "halted"


def test_it_stops_reading_while_fills_keep_coming(waiting):
    db, broker = waiting
    moving = Moving(broker, [("account", fills(broker, number)) for number in range(1, 9)])
    assert reconcile_stock_paper_account(db, moving)["status"] == "halted"  # the last reading is judged as before
    assert moving.asked.count("account") == 6


def test_a_slow_reading_is_not_repeated_for_long(waiting, monkeypatch):
    db, broker = waiting
    monkeypatch.setattr("app.services.stock_paper_ledger._SNAPSHOT_LAST_START", timedelta(0))
    moving = Moving(broker, [("fills", fills(broker, 1))])
    assert reconcile_stock_paper_account(db, moving)["status"] == "reconciled"
    assert moving.asked == list(READS)


def test_a_quiet_account_is_read_once(waiting):
    db, broker = waiting
    moving = Moving(broker, [])
    assert reconcile_stock_paper_account(db, moving)["status"] == "reconciled"
    assert moving.asked == list(READS)
