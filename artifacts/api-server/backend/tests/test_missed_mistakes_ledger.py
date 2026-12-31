"""Order-ledger checks that deliberate mistakes slipped past (12-31 run).

What a part-filled bracket has already promised to sell, the cost probe's
dollar cap, releasing an order that may be at the broker, part sells, and
noticing shares that changed without a fill.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models.stock_paper import StockPaperOrder, StockPaperPosition
from app.services import cost_probes, stock_paper_ledger as ledger
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

NOW = datetime(2026, 10, 27, 16, 0, tzinfo=timezone.utc)


def _order(db, account, key, **values):
    row = StockPaperOrder(**{"account_id": account.id, "client_order_id": key, "symbol": "SPY", "side": "buy",
                             "quantity": Decimal("10"), "limit_price": Decimal("100"), "status": "reserved",
                             "source": "manual", **values})
    db.add(row)
    db.commit()
    return row


def _position(db, account, quantity="10"):
    row = StockPaperPosition(account_id=account.id, symbol="SPY", quantity=Decimal(quantity), current_price=Decimal("100"),
                             market_value=Decimal(quantity) * 100, observed_at=NOW, raw_payload={})
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("status,filled,committed", [
    ("accepted", None, 0), ("partially_filled", "4", 4), ("partially_filled", None, 0),
    ("partially_filled", "unreadable", 10), ("filled", None, 10),
])
def test_a_bracket_promises_only_the_shares_it_has_bought(sqlite_db, status, filled, committed):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    entry = _order(db, account, "entry", status=status, raw_payload={"filled_qty": filled} if filled else {})
    for leg in ("stop_loss", "take_profit"):  # two legs, one set of shares
        _order(db, account, leg, side="sell", status="accepted", leg_role=leg, parent_order_id=entry.id)
    assert ledger._committed_sell_quantity(db, account.id, "SPY") == committed


def test_a_cost_probe_may_reach_its_dollar_cap_but_not_pass_it(sqlite_db):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    with patch.object(settings, "cost_probe_per_week", 5), patch.object(settings, "cost_probe_quantity", 2), \
            patch.object(settings, "cost_probe_max_notional", 1000.0), \
            patch.object(cost_probes, "probe_symbols", return_value=["SPY"]):
        ledger._validate_probe_buy(db, account, "SPY", Decimal("2"), Decimal("500"))
        with pytest.raises(ledger.StockPaperError, match="notional cap"):
            ledger._validate_probe_buy(db, account, "SPY", Decimal("2"), Decimal("500.01"))


@pytest.mark.parametrize("sent", [{"submission_attempted_at": NOW}, {"broker_order_id": "b-1"}, {"status": "accepted"}])
def test_an_order_that_may_be_at_the_broker_is_never_released(sqlite_db, sent):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    row = _order(db, account, "sent", reserved_cash=Decimal("1000"), **sent)
    before = row.status
    with pytest.raises(ledger.StockPaperError, match="Only an unsubmitted"):
        ledger.release_unsubmitted_reservation(db, row.id, "test")
    assert (row.status, row.reserved_cash) == (before, 1000)


def test_an_order_that_was_never_sent_gives_its_cash_back(sqlite_db):  # noqa: F811
    db = sqlite_db
    row = _order(db, _seed_account(db), "kept", reserved_cash=Decimal("1000"))
    ledger.release_unsubmitted_reservation(db, row.id, "test")
    assert (row.status, row.reserved_cash) == ("cancelled", 0)


def test_a_part_sell_asks_for_that_part_and_nothing_smaller_than_a_share_unit(sqlite_db):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    position = _position(db, account)
    with patch.object(ledger, "active_paper_account", return_value=account), \
            patch.object(ledger, "reserve_stock_paper_order") as reserve:
        ledger.reserve_position_reduction(db, "spy", Decimal("0.25"), "k")
        assert reserve.call_args.kwargs["quantity"] == Decimal("2.5") and reserve.call_args.kwargs["side"] == "sell"
        position.quantity = Decimal("0.00000001")
        with pytest.raises(ledger.StockPaperError, match="rounds to zero"):
            ledger.reserve_position_reduction(db, "SPY", Decimal("0.5"), "k2")
        assert reserve.call_count == 1


@pytest.mark.parametrize("held,reported,expected", [
    ("10", "10", []), ("10", "9", ["SPY"]), ("10", None, ["SPY"]), (None, "10", ["SPY"]),
])
def test_shares_that_changed_without_a_fill_are_noticed(sqlite_db, held, reported, expected):  # noqa: F811
    db = sqlite_db
    account = _seed_account(db)
    if held:
        _position(db, account, held)
    rows = [{"symbol": "SPY", "qty": reported, "market_value": "900", "unrealized_pl": "-12.5"}] if reported else []
    assert ledger._sync_positions(db, account, rows, NOW, detect_drift=True) == expected
    db.commit()
    stored = db.query(StockPaperPosition).one_or_none()
    assert (stored.quantity, stored.unrealized_pl) == (Decimal(reported), Decimal("-12.5")) if reported else stored is None
