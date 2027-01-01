"""Comparing the account with Alpaca: what must stop trading, and what must not (12-31 deliberate-mistake run)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent, StockPaperOrder
from app.services import stock_paper_ledger as ledger_service
from app.services.stock_paper_ledger import reconcile_stock_paper_account
from tests.test_alpaca_activity_ledger import initialize, ledger  # noqa: F401
from tests.test_false_halts import _own, fill, holding, order

D = Decimal


@pytest.fixture()
def book(ledger):  # noqa: F811
    """A compared account with 1,000 in cash and nothing else."""
    db, broker = ledger
    initialize(db, broker)
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    return SimpleNamespace(db=db, broker=broker, compare=lambda: reconcile_stock_paper_account(db, broker)["status"],
                           account=lambda: db.query(StockPaperAccount).one())


def test_an_open_order_alpaca_no_longer_knows_stops_trading(book):
    _own(book.db, book.broker, order("gone", "5", "0", None, status="new"))
    assert book.compare() == "reconciled"
    book.broker.order_rows.clear()  # neither in the history nor when asked for by name
    assert book.compare() == "halted"
    event = book.db.query(StockPaperLedgerEvent).filter_by(event_type="reconcile", status="halted").one()
    assert event.payload == {"unresolved_client_order_ids": ["client-gone"]}


def test_an_order_still_in_alpacas_list_is_enough_when_asking_for_it_fails(book):
    """Two rows with one name make the app ask; no answer is no problem while the order itself is listed."""
    _own(book.db, book.broker, order("here", "5", "0", None, status="new"))
    assert book.compare() == "reconciled"
    with patch.object(ledger_service, "_history_already_answers", return_value=False):
        assert book.compare() == "reconciled"


@pytest.mark.parametrize("configured,status", [("", "reconciled"), ("  ", "reconciled"), ("same", "reconciled"), ("another-account", "halted")])
def test_only_the_configured_alpaca_account_is_ever_compared(book, configured, status):
    with patch.object(settings, "paper_broker_account_id", book.account().broker_account_id if configured == "same" else configured):
        assert book.compare() == status
    if status == "halted":
        assert "configured account" in book.account().halt_reason
