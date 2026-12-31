"""The slow book's money rules where deliberate mistakes went unnoticed (12-31).

A sell limit above the market instead of below, cash already promised to open
buys, the cash the book keeps back, two buys sharing one pot of cash, and a
turnover exactly at its cap.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models.stock_paper import StockPaperOrder, StockPaperPosition
from app.services import target_weight_book as twb
from tests.test_target_weight_book import (REBALANCE_NOW, Gateway, Recorder, _account, _arm, _bar, _fill,  # noqa: F401
                                           _rebalance_row, db)


def _open_buy(session, account, symbol, reserved, *, account_id=None, side="buy", status="accepted"):
    session.add(StockPaperOrder(account_id=account_id or account.id, client_order_id=f"o-{symbol}-{side}-{status}-{account_id}",
                                symbol=symbol, side=side, quantity=D("1"), limit_price=D("1"), status=status,
                                reserved_cash=D(reserved), source="scheduled_paper_signal"))
    session.commit()


def test_a_sell_is_priced_just_below_the_market_and_a_buy_just_above():
    with patch.object(settings, "target_weight_limit_collar_bps", 20):
        assert twb.limit_price(D("500"), "buy") == D("501.00")
        assert twb.limit_price(D("500"), "sell") == D("499.00")


def test_cash_promised_to_other_buys_is_not_the_books_to_spend(db):  # noqa: F811
    account = _account(db)
    prices = {"VOO": D("500"), "SGOV": D("100")}
    before = twb.capital_plan(db, account, set(prices), prices)
    _open_buy(db, account, "AAPL", "4000")
    _open_buy(db, account, "VOO", "3000")                    # the book's own buy is part of the book
    _open_buy(db, account, "MSFT", "2000", side="sell")
    _open_buy(db, account, "NVDA", "1000", status="cancelled")
    after = twb.capital_plan(db, account, set(prices), prices)
    assert after["slot_pending_buys"] == D("4000")
    assert before["book_capital"] - after["book_capital"] == D("4000")


@pytest.mark.parametrize("buffer,most", [(0.0, D("3000")), (0.02, D("1000"))])
def test_a_rebalance_never_spends_open_buys_or_the_cash_it_keeps_back(db, buffer, most):  # noqa: F811
    account = _account(db, cash="4000", equity="100000")
    _arm(db)
    _bar(db, "VOO", "500")
    _bar(db, "SGOV", "100")
    _open_buy(db, account, "AAPL", "1000")
    recorder = Recorder()
    with patch.object(settings, "target_weight_cash_buffer", buffer):
        twb.run_rebalance(db, now=REBALANCE_NOW, executor=recorder, gateway=Gateway())
    spent = sum(call["quantity"] * call["limit"] for call in recorder.calls)
    assert most * D("0.99") < spent <= most, recorder.calls


def test_two_buys_checked_before_a_sale_share_the_same_cash(db):  # noqa: F811
    account = _account(db, cash="1000", equity="100000")
    arm = _arm(db)
    for symbol, price in (("VOO", "500"), ("SGOV", "100"), ("OLD", "100")):
        _bar(db, symbol, price)
    db.add(StockPaperPosition(account_id=account.id, symbol="VOO", quantity=D("4"), current_price=D("500"),
                              market_value=D("2000"), observed_at=REBALANCE_NOW, raw_payload={}))
    db.commit()
    _rebalance_row(db, cycle="2026-11", tranche=2, executed_on="2026-11-10", prices={"VOO": "500", "SGOV": "100", "OLD": "100"},
                   sleeves={str(arm.id): {"VOO": "0", "SGOV": "20", "OLD": "20"}})
    seen = {}

    def refusals(_db, _account, buys, *, sells):
        seen.update(buys={row["symbol"]: row["quantity"] * row["price"] for row in buys}, sells=sells)
        return {}

    with patch("app.services.stock_paper_ledger.target_weight_buy_refusals", side_effect=refusals):
        twb.run_rebalance(db, now=REBALANCE_NOW, executor=Recorder(), gateway=Gateway())
    raised = D("1000") + sum(row["quantity"] * row["price"] for row in seen["sells"])
    assert set(seen["buys"]) == {"SGOV", "OLD"}
    assert raised * D("0.99") < sum(seen["buys"].values()) <= raised


def test_turnover_exactly_at_its_cap_is_at_the_cap_and_exactly_at_the_budget_is_not_over_it(db):  # noqa: F811
    account = _account(db)
    with patch.object(settings, "target_weight_turnover_soft", 1.0), patch.object(settings, "target_weight_turnover_hard", 2.0):
        _fill(db, account, "SGOV", "buy", "2000", "100", REBALANCE_NOW - timedelta(days=30))   # 1.0x one-sided
        assert twb.turnover(db, account, REBALANCE_NOW)["state"] == "inside_budget"
        _fill(db, account, "SGOV", "sell", "2000", "100", REBALANCE_NOW - timedelta(days=29))  # 2.0x
        assert twb.turnover(db, account, REBALANCE_NOW)["state"] == "at_hard_cap"


def test_the_benchmark_weights_each_fill_by_what_it_cost(db):  # noqa: F811
    from datetime import datetime, timezone

    from app.models import AuditLog

    account = _account(db)
    _arm(db)
    at = datetime(2026, 11, 10, 15, 35, 20, tzinfo=timezone.utc)
    _fill(db, account, "VOO", "buy", "10", "505", at)        # 100 bps worse than the close, $5,050
    _fill(db, account, "SGOV", "buy", "1", "100", at)        # at the close, $100

    class Bars:
        def bars(self, symbols, start, end, *, feed):
            def row(price):
                return {"opened_at": datetime(2026, 11, 10, 20, 59, tzinfo=timezone.utc), "open": price, "close": price, "vwap": price}
            return {"VOO": [row(500.0)], "SGOV": [row(100.0)]}

    twb.run_daily(db, now=datetime(2026, 11, 10, 22, 45, tzinfo=timezone.utc), dividend_fetcher=lambda _s: [], bars_client=Bars())
    row = db.query(AuditLog).filter_by(event_type=twb.EVENT, action=twb.BENCHMARK_ACTION).one()
    assert row.payload["notional_weighted_close_bps"] == pytest.approx(100 * 5050 / 5150, abs=0.01)
