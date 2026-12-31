"""An event stream that cannot be read is not a changed broker record (crisis fault 3).

The live client adds the stream's labels to the REST activity rows and, when
the stream fails, returns the REST rows alone.  Every record already stored
with labels then looked altered, and one failed read halted the account.
"""
from copy import deepcopy

import pytest

from app.models.stock_paper import StockPaperAccount, StockPaperBrokerActivity, StockPaperFill
from app.services.stock_paper_ledger import ACTIVITY_CHANGED_REASON, reconcile_stock_paper_account
from tests.test_alpaca_activity_ledger import cash_event, fill_event, initialize, ledger, report, set_position  # noqa: F401

FEE = {"id": "fee", "activity_type": "FEE", "date": "2026-01-02", "net_amount": "-0.02"}


def labelled(row, **changes):
    return {**row, "activity_source": "alpaca_activity_sse", "activity_event_id": f"event-{row['id']}",
            "net_amount": row.get("net_amount", "-200"), **changes}


def start(db, broker, *rows, cash="800"):
    from datetime import datetime, timezone

    initialize(db, broker)
    set_position(broker)
    broker.cash = cash
    now = datetime.now(timezone.utc).isoformat()
    rows = [{**row, "transaction_time": now} if row["activity_type"] == "FILL" else row for row in rows]
    broker.rows += rows
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    return rows


def stored(db, activity_id):
    db.expire_all()
    return db.query(StockPaperBrokerActivity).filter_by(broker_activity_id=activity_id).one().raw_payload


@pytest.mark.parametrize("commission", [None, "0.01"])
def test_the_stored_labels_survive_a_read_without_the_stream(ledger, commission):  # noqa: F811
    db, broker = ledger
    extra = {"commission": commission} if commission else {}
    cash = "799.99" if commission else "800"
    full = start(db, broker, labelled(fill_event(), **extra), cash=cash)
    before = report(db)
    plain = {k: v for k, v in full[0].items() if k in fill_event()}
    served = broker.rows
    broker.rows = [cash_event(), plain]
    for _ in range(2):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        assert stored(db, "fill") == full[0]
        assert db.query(StockPaperFill).one().raw_payload == full[0]
        # The same journal, cash and costs as with the stream.
        assert {k: report(db)[k] for k in ("journal_sha256", "cash_residual", "status")} == {
            k: before[k] for k in ("journal_sha256", "cash_residual", "status")}
    broker.rows = served
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert db.query(StockPaperAccount).one().unexplained_residual is False


@pytest.mark.parametrize("change", [{"price": "101"}, {"qty": "3"}, {"side": "sell"}, {"order_id": "other"},
                                    {"transaction_time": "2026-01-03T15:00:00Z"}, {"commission": "0.02"},
                                    {"note": "new field"}])
def test_a_real_change_seen_without_the_stream_still_halts(ledger, change):  # noqa: F811
    db, broker = ledger
    full = start(db, broker, labelled(fill_event(), commission="0.01"), cash="799.99")
    plain = {k: v for k, v in full[0].items() if k in fill_event()}
    broker.rows = [cash_event(), {**plain, **change}]
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted"
    assert db.query(StockPaperAccount).one().halt_reason == ACTIVITY_CHANGED_REASON
    assert stored(db, "fill") == full[0]


@pytest.mark.parametrize("first,then", [(FEE, labelled(FEE)), (labelled(FEE), FEE),
                                        (FEE, labelled(FEE, net_amount="-0.0200"))])
def test_a_cash_record_may_gain_or_lose_the_labels_only(ledger, first, then):  # noqa: F811
    db, broker = ledger
    start(db, broker, labelled(fill_event()), first, cash="799.98")
    broker.rows[-1] = deepcopy(then)
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    assert stored(db, "fee")["activity_source"] == "alpaca_activity_sse"


@pytest.mark.parametrize("first,then", [(FEE, labelled(FEE, net_amount="-0.03")),
                                        (labelled(FEE), {**FEE, "net_amount": "-0.03"}),
                                        (labelled(FEE), {**FEE, "date": "2026-01-03"}),
                                        (labelled(FEE), {k: v for k, v in FEE.items() if k != "net_amount"})])
def test_a_cash_record_with_another_amount_or_date_still_halts(ledger, first, then):  # noqa: F811
    db, broker = ledger
    start(db, broker, labelled(fill_event()), first, cash="799.98")
    broker.rows[-1] = deepcopy(then)
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"
    assert stored(db, "fee") == first
