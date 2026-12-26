"""Recovery "Cancel and flatten", end to end against a fake paper broker.

Nothing here reaches a broker. ``FakeBroker`` keeps its own cash, positions,
orders and fills, so every reconciliation in the path runs for real.
"""
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import RiskRule, StockPaperRecoveryEvent, StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperLedgerEvent, StockPaperOrder
from app.services.stock_paper_ledger import (
    NONTERMINAL_ORDER_STATUSES,
    StockPaperError,
    StockPaperUnavailable,
    dispatch_reserved_order,
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
)
from app.services.stock_recovery import cancel_open_stock_orders

LIVE = {"new", "accepted", "partially_filled", "held", "pending_cancel"}


class FakeBroker:
    """A small stateful Alpaca paper account."""

    def __init__(self, holdings):
        self.cash = Decimal("10000")
        self.holdings = {symbol: [Decimal(qty), price] for symbol, (qty, price) in holdings.items()}
        self.book = {}
        self.activity = []
        self.payloads = []
        self.cancelled = []
        # symbol -> "fill" (default), "rest", "reject", "lost" (never arrived),
        # "landed" (accepted, but the reply was lost) or a partial quantity.
        self.on_submit = {}
        self.cancel_refused = set()
        self.cancel_is_slow = False
        self.offline = False

    # --- what the gateway protocol needs ---------------------------------
    def account(self):
        if self.offline:
            raise StockPaperUnavailable("Alpaca paper broker is unavailable or returned invalid data")
        return {"id": "paper-account", "currency": "USD", "status": "ACTIVE", "cash": str(self.cash),
                "buying_power": "20000", "equity": "20000", "last_equity": "20000",
                "updated_at": datetime.now(timezone.utc).isoformat()}

    def positions(self):
        return [{"symbol": symbol, "qty": str(qty), "avg_entry_price": "100",
                 "market_value": str(qty * Decimal(price or "100")), "current_price": price}
                for symbol, (qty, price) in self.holdings.items() if qty]

    def orders(self, after=None):
        return [dict(row) for row in self.book.values()]

    def fills(self, after=None):
        return list(self.activity)

    def order_by_client_id(self, client_order_id):
        return next((dict(row) for row in self.book.values() if row["client_order_id"] == client_order_id), None)

    def cancel_order(self, broker_order_id):
        if broker_order_id in self.cancel_refused:
            raise StockPaperUnavailable("Alpaca paper request failed with HTTP 422", status_code=422)
        self.cancelled.append(broker_order_id)
        self.book[broker_order_id]["status"] = "pending_cancel" if self.cancel_is_slow else "canceled"

    def submit_order(self, payload):
        self.payloads.append(payload)
        symbol = payload["symbol"]
        behaviour = self.on_submit.get(symbol, "fill")
        if behaviour == "reject":
            raise StockPaperUnavailable("Alpaca paper request failed with HTTP 422", status_code=422)
        if behaviour == "lost":
            raise StockPaperUnavailable("timed out")
        row = self.add_order(f"broker-{len(self.payloads)}", payload["client_order_id"], symbol, payload["qty"],
                             limit_price=payload["limit_price"])
        if behaviour == "fill":
            self.fill(row["id"], payload["qty"])
        elif behaviour not in {"rest", "landed"}:
            self.fill(row["id"], behaviour)
        if behaviour == "landed":
            raise StockPaperUnavailable("timed out")
        return {"id": row["id"], "client_order_id": row["client_order_id"], "status": "accepted", "filled_qty": "0"}

    # --- what tests drive -------------------------------------------------
    def add_order(self, broker_id, client_id, symbol, qty, *, limit_price="100", side="sell", kind="limit"):
        self.book[broker_id] = {
            "id": broker_id, "client_order_id": client_id, "symbol": symbol, "side": side, "qty": str(qty),
            "filled_qty": "0", "type": kind, "time_in_force": "day" if kind == "limit" else "gtc",
            "limit_price": limit_price if kind == "limit" else None,
            "stop_price": "95" if kind == "stop" else None, "status": "accepted", "order_class": "simple",
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        return self.book[broker_id]

    def fill(self, broker_id, qty):
        row, qty = self.book[broker_id], Decimal(qty)
        price = Decimal(row["limit_price"] or row["stop_price"])
        filled = Decimal(row["filled_qty"]) + qty
        row["filled_qty"] = str(filled)
        row["status"] = "filled" if filled == Decimal(row["qty"]) else "partially_filled"
        sign = 1 if row["side"] == "sell" else -1
        self.holdings[row["symbol"]][0] -= sign * qty
        self.cash += sign * qty * price
        self.activity.append({
            "id": f"fill-{len(self.activity)}", "activity_type": "FILL", "order_id": broker_id,
            "symbol": row["symbol"], "side": row["side"], "qty": str(qty), "price": str(price), "commission": "0",
            "transaction_time": datetime.now(timezone.utc).isoformat()})

    def sold(self, symbol):
        return sum((Decimal(row["qty"]) for row in self.activity if row["symbol"] == symbol and row["side"] == "sell"),
                   Decimal("0"))

    def sent(self, symbol):
        return [Decimal(row["qty"]) for row in self.payloads if row["symbol"] == symbol]


class RecoveryFlattenTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        now = datetime.now(timezone.utc)
        for item in (
            patch.object(settings, "active_paper_broker", "alpaca_paper"),
            patch.object(settings, "paper_broker_account_id", ""),
            patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "ready"}),
            patch("app.services.stock_paper_ledger._validate_reference_price"),
        ):
            self.stack.enter_context(item)
        self.session = self.stack.enter_context(patch(
            "app.services.stock_paper_ledger.session_bounds",
            return_value=(now - timedelta(hours=1), now + timedelta(hours=1))))
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite:///" + str(Path(self.tmp.name) / "flatten.sqlite"))
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()
        self.tmp.cleanup()
        self.stack.close()

    def account(self, holdings):
        broker = FakeBroker(holdings)
        initialize_stock_paper_account(self.db, broker)
        self.db.add(RiskRule(name="paper", value={"max_open_positions": 10}))
        self.db.commit()
        return broker

    def protect(self, broker, symbol, qty):
        """A protective stop resting at the broker and in the ledger."""
        broker_id = f"stop-{symbol}"
        broker.add_order(broker_id, f"sp-stop-{symbol}", symbol, qty, kind="stop")
        self.db.add(StockPaperOrder(
            account_id=self.db.query(StockPaperAccount).one().id, client_order_id=f"sp-stop-{symbol}",
            broker_order_id=broker_id, symbol=symbol, side="sell", quantity=Decimal(qty), order_type="stop",
            time_in_force="gtc", stop_price=Decimal("95"), reserved_cash=Decimal("0"), status="accepted",
            source="scheduled_paper_signal", leg_role="stop_loss"))
        self.db.commit()
        return broker_id

    def flatten(self, broker):
        return cancel_open_stock_orders(self.db, actor="operator-test", flatten_policy="positions", gateway=broker)

    def outcomes(self, result):
        return {row["symbol"]: row["outcome"] for row in result["positions"]}

    def sells(self, symbol):
        return self.db.query(StockPaperOrder).filter_by(symbol=symbol, source="recovery_flatten").order_by(
            StockPaperOrder.id).all()

    # --- the crash --------------------------------------------------------
    def test_position_is_sold_while_the_account_is_halted_and_the_kill_switch_is_on(self):
        broker = self.account({"SPY": ("2", "100")})
        stop = self.protect(broker, "SPY", "2")
        result = self.flatten(broker)
        self.assertEqual(broker.cancelled, [stop])
        self.assertEqual(broker.sold("SPY"), Decimal("2"))
        self.assertEqual(result["status"], "revalidation_required")
        self.assertEqual(result["failures"], [])
        self.assertEqual(self.outcomes(result), {"SPY": "sold"})
        self.assertIn("Sold: SPY 2", result["summary"])
        order = self.sells("SPY")[0]
        self.assertEqual(result["flattened_order_ids"], [order.id])
        # The pause this action took is still in force: nothing resumed.
        self.assertEqual(self.db.query(StockPaperAccount).one().status, "halted")
        self.assertTrue(self.db.query(RiskRule).one().value["kill_switch_enabled"])
        self.assertEqual(self.db.query(StockPaperRecoveryState).one().status, "revalidation_required")
        event = self.db.query(StockPaperLedgerEvent).filter_by(event_type="recovery_flatten_reservation").one()
        self.assertEqual(event.payload["order_id"], order.id)
        self.assertEqual(self.db.query(StockPaperRecoveryEvent).filter_by(action="flatten").one().status, "complete")

    def test_account_without_positions_says_so(self):
        broker = self.account({})
        result = self.flatten(broker)
        self.assertEqual((result["status"], result["positions"], broker.payloads), ("revalidation_required", [], []))
        self.assertIn("No open positions", result["summary"])

    def test_sub_penny_price_does_not_halt_the_next_reconciliation(self):
        # The broker holds the rounded limit; a ledger row with the raw price
        # reads as "immutable fields changed" and halts the account.
        broker = self.account({"SPY": ("2", "100.335")})
        broker.on_submit["SPY"] = "rest"
        self.flatten(broker)
        self.assertEqual(self.sells("SPY")[0].limit_price, Decimal("100.33"))
        reconcile_stock_paper_account(self.db, broker)
        account = self.db.query(StockPaperAccount).one()
        self.assertFalse(account.reconciliation_required, account.halt_reason)

    # --- one failing position never stops the others ------------------------
    def assert_only_msft_fails(self, broker, result, outcome):
        self.assertEqual(self.outcomes(result), {"AAPL": "sold", "MSFT": outcome, "SPY": "sold"})
        self.assertEqual((broker.sold("AAPL"), broker.sold("SPY")), (Decimal("1"), Decimal("2")))
        self.assertEqual(broker.sold("MSFT"), Decimal("0"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual([row["symbol"] for row in result["failures"]], ["MSFT"])
        self.assertIn("MSFT 3", result["summary"])
        self.assertEqual(self.db.query(StockPaperRecoveryState).one().status, "paused")
        self.assertEqual(self.db.query(StockPaperRecoveryEvent).filter_by(action="flatten").one().status, "incomplete")

    def three(self):
        return self.account({"AAPL": ("1", "100"), "MSFT": ("3", "100"), "SPY": ("2", "100")})

    def test_position_without_a_price_is_reported_and_the_others_are_sold(self):
        broker = self.account({"AAPL": ("1", "100"), "MSFT": ("3", None), "SPY": ("2", "100")})
        self.protect(broker, "MSFT", "3")
        result = self.flatten(broker)
        self.assert_only_msft_fails(broker, result, "not_sold")
        self.assertIn("NOT sold: MSFT 3 (no current broker price)", result["summary"])
        self.assertIn("No stop at the broker protects: MSFT", result["summary"])
        self.assertEqual(self.sells("MSFT"), [])

    def test_rejected_sell_is_not_reported_as_flattened(self):
        broker = self.three()
        broker.on_submit["MSFT"] = "reject"
        result = self.flatten(broker)
        self.assert_only_msft_fails(broker, result, "not_sold")
        self.assertNotIn(self.sells("MSFT")[0].id, result["flattened_order_ids"])

    def test_lost_reply_for_one_position_does_not_block_the_next(self):
        broker = self.three()
        broker.on_submit["MSFT"] = "lost"
        result = self.flatten(broker)
        self.assert_only_msft_fails(broker, result, "unknown")
        self.assertEqual(self.sells("MSFT")[0].status, "unknown")

    def test_accepted_order_whose_reply_was_lost_is_found_at_the_broker(self):
        broker = self.three()
        broker.on_submit["MSFT"] = "landed"
        result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"AAPL": "sold", "MSFT": "submitted", "SPY": "sold"})

    def test_unexpected_error_for_one_position_does_not_stop_the_others(self):
        broker = self.three()

        def flaky(db, order_id, gateway=None):
            if db.get(StockPaperOrder, order_id).symbol == "MSFT":
                raise RuntimeError("boom")
            return dispatch_reserved_order(db, order_id, gateway)

        with patch("app.services.stock_recovery.dispatch_reserved_order", side_effect=flaky):
            result = self.flatten(broker)
        self.assert_only_msft_fails(broker, result, "not_sold")
        self.assertEqual(self.sells("MSFT")[0].status, "cancelled")

    def test_stop_the_broker_will_not_cancel_blocks_only_its_own_symbol(self):
        broker = self.three()
        broker.cancel_refused.add(self.protect(broker, "MSFT", "3"))
        self.protect(broker, "SPY", "2")
        result = self.flatten(broker)
        self.assert_only_msft_fails(broker, result, "not_sold")
        self.assertEqual(broker.sent("MSFT"), [])
        self.assertNotIn("No stop at the broker protects", result["summary"])
        self.assertTrue(self.db.query(StockPaperAccount).one().reconciliation_required)

    def test_stop_that_filled_before_the_cancel_leaves_nothing_to_sell(self):
        broker = self.three()
        stop = self.protect(broker, "MSFT", "3")
        broker.cancel_refused.add(stop)
        broker.fill(stop, "3")
        result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"AAPL": "sold", "SPY": "sold"})
        self.assertEqual(result["status"], "revalidation_required")

    def test_a_buy_the_broker_will_not_cancel_is_reported_although_nothing_is_held(self):
        broker = self.account({"SPY": ("2", "100")})
        broker.holdings["QQQ"] = [Decimal("0"), "100"]
        broker.add_order("buy-qqq", "sp-buy-qqq", "QQQ", "1", side="buy")
        self.db.add(StockPaperOrder(
            account_id=self.db.query(StockPaperAccount).one().id, client_order_id="sp-buy-qqq",
            broker_order_id="buy-qqq", symbol="QQQ", side="buy", quantity=Decimal("1"), order_type="limit",
            time_in_force="day", limit_price=Decimal("100"), reserved_cash=Decimal("100"), status="accepted",
            source="scheduled_paper_signal"))
        self.db.commit()
        broker.cancel_refused.add("buy-qqq")
        result = self.flatten(broker)
        self.assertEqual((self.outcomes(result), result["status"]), ({"SPY": "sold"}, "failed"))
        self.assertRegex(result["summary"], r"Not confirmed cancelled at the broker: #\d+ buy QQQ")

    # --- refused before the broker sees anything ---------------------------
    def test_outside_the_session_nothing_is_sold_and_no_reservation_is_left(self):
        broker = self.three()
        self.protect(broker, "SPY", "2")
        self.session.return_value = None
        result = self.flatten(broker)
        self.assertEqual(set(self.outcomes(result).values()), {"not_sold"})
        self.assertEqual((result["status"], result["flattened_order_ids"], broker.payloads), ("failed", [], []))
        self.assertIn("outside the regular market session", result["summary"])
        # A leftover reservation could be dispatched later and blocks resume.
        live = self.db.query(StockPaperOrder).filter(StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES)).count()
        self.assertEqual(live, 0)
        # The same button works once the market is open.
        now = datetime.now(timezone.utc)
        self.session.return_value = (now - timedelta(hours=1), now + timedelta(hours=1))
        self.assertEqual(set(self.outcomes(self.flatten(broker)).values()), {"sold"})

    def test_failed_reconciliation_sells_nothing_and_says_why(self):
        broker = self.three()
        broker.offline = True
        result = self.flatten(broker)
        self.assertEqual(set(self.outcomes(result).values()), {"not_sold"})
        self.assertEqual(broker.payloads, [])
        self.assertIn("unavailable", result["summary"])

    def test_an_empty_ledger_is_not_called_flat_when_the_broker_could_not_be_read(self):
        broker = self.account({})
        broker.offline = True
        result = self.flatten(broker)
        self.assertEqual(result["status"], "failed")
        self.assertIn("could not be confirmed", result["summary"])
        self.assertNotIn("No open positions", result["summary"])

    def test_unexplained_residual_still_blocks_every_sell(self):
        broker = self.three()
        self.db.query(StockPaperAccount).one().unexplained_residual = True
        self.db.commit()
        result = self.flatten(broker)
        self.assertEqual(set(self.outcomes(result).values()), {"not_sold"})
        self.assertEqual(broker.payloads, [])

    def test_uncertain_order_halt_still_blocks_every_other_kind_of_order(self):
        broker = self.three()
        broker.on_submit["MSFT"] = "lost"
        self.flatten(broker)
        account = self.db.query(StockPaperAccount).one()
        order = StockPaperOrder(
            account_id=account.id, client_order_id="sp-manual", symbol="SPY", side="sell", quantity=Decimal("1"),
            order_type="limit", time_in_force="day", limit_price=Decimal("100"), reserved_cash=Decimal("0"),
            status="reserved", source="manual_close")
        self.db.add(order)
        self.db.commit()
        with self.assertRaisesRegex(StockPaperError, "reconciled"):
            dispatch_reserved_order(self.db, order.id, broker)

    # --- clicking again ----------------------------------------------------
    def test_second_click_replaces_an_unfilled_sell(self):
        broker = self.account({"SPY": ("2", "100")})
        broker.on_submit["SPY"] = "rest"
        first = self.flatten(broker)
        self.assertEqual(self.outcomes(first), {"SPY": "submitted"})
        self.assertIn("not filled yet: SPY 2", first["summary"])
        broker.on_submit["SPY"] = "fill"
        broker.holdings["SPY"][1] = "99"
        second = self.flatten(broker)
        self.assertEqual(self.outcomes(second), {"SPY": "sold"})
        self.assertEqual(broker.sold("SPY"), Decimal("2"))
        self.assertEqual([row.limit_price for row in self.sells("SPY")], [Decimal("100"), Decimal("99")])

    def test_click_after_everything_was_sold_sells_nothing_more(self):
        broker = self.account({"SPY": ("2", "100")})
        self.flatten(broker)
        again = self.flatten(broker)
        self.assertEqual((again["positions"], len(broker.payloads)), ([], 1))

    def test_same_quantity_bought_again_later_is_sold_again(self):
        broker = self.account({"SPY": ("2", "100")})
        self.flatten(broker)
        reconcile_stock_paper_account(self.db, broker)
        broker.add_order("rebuy", "manual-rebuy", "SPY", "2", side="buy")
        broker.fill("rebuy", "2")
        self.assertEqual(self.outcomes(self.flatten(broker)), {"SPY": "sold"})
        self.assertEqual(broker.sent("SPY"), [Decimal("2"), Decimal("2")])

    def test_partial_fill_is_reported_and_the_next_click_sells_only_the_rest(self):
        broker = self.account({"SPY": ("5", "100")})
        broker.on_submit["SPY"] = "2"
        first = self.flatten(broker)
        self.assertEqual(self.outcomes(first), {"SPY": "partly_sold"})
        self.assertIn("SPY 2 of 5", first["summary"])
        broker.on_submit["SPY"] = "fill"
        second = self.flatten(broker)
        self.assertEqual(self.outcomes(second), {"SPY": "sold"})
        self.assertEqual(broker.sent("SPY"), [Decimal("5"), Decimal("3")])
        self.assertEqual(broker.sold("SPY"), Decimal("5"))

    def test_position_reduced_between_clicks_sells_the_new_size(self):
        broker = self.account({"SPY": ("5", "100")})
        broker.on_submit["SPY"] = "reject"
        self.flatten(broker)
        stop = self.protect(broker, "SPY", "1")
        broker.fill(stop, "1")
        broker.on_submit["SPY"] = "fill"
        self.assertEqual(self.outcomes(self.flatten(broker)), {"SPY": "sold"})
        self.assertEqual(broker.sent("SPY"), [Decimal("5"), Decimal("4")])

    def test_second_click_never_doubles_a_sell_whose_outcome_is_unknown(self):
        broker = self.account({"AAPL": ("1", "100"), "MSFT": ("3", "100")})
        broker.on_submit["MSFT"] = "lost"
        broker.on_submit["AAPL"] = "reject"
        self.flatten(broker)
        broker.on_submit.clear()
        second = self.flatten(broker)
        self.assertEqual(self.outcomes(second), {"AAPL": "sold", "MSFT": "not_sold"})
        self.assertEqual(broker.sent("MSFT"), [Decimal("3")])
        self.assertIn("could sell the same shares twice", second["summary"])
        # Past the grace the broker has had time to list it and has not.
        self.sells("MSFT")[0].submission_attempted_at = datetime.now(timezone.utc) - timedelta(minutes=6)
        self.db.commit()
        self.assertEqual(self.outcomes(self.flatten(broker)), {"MSFT": "sold"})

    def test_slow_cancel_waits_for_the_broker_before_selling(self):
        broker = self.account({"AAPL": ("1", "100"), "SPY": ("2", "100")})
        stop = self.protect(broker, "SPY", "2")
        broker.cancel_is_slow = True
        first = self.flatten(broker)
        self.assertEqual(self.outcomes(first), {"AAPL": "sold", "SPY": "not_sold"})
        self.assertEqual(broker.sent("SPY"), [])
        broker.cancel_is_slow = False
        broker.book[stop]["status"] = "canceled"
        self.assertEqual(self.outcomes(self.flatten(broker)), {"SPY": "sold"})

    def test_route_returns_what_was_and_was_not_sold(self):
        import json
        from types import SimpleNamespace

        from app.api import stock_paper as api

        broker = self.account({"MSFT": ("3", None), "SPY": ("2", "100")})
        request = SimpleNamespace(state=SimpleNamespace(actor="operator"), headers={})
        with patch("app.services.stock_recovery.active_paper_gateway", return_value=broker), \
                patch.object(api, "_attribute"):
            response = api.cancel_recovery(SimpleNamespace(flatten_policy="positions"), request, db=self.db)
        action = json.loads(json.dumps(response["action_result"]))
        self.assertEqual(self.outcomes(action), {"MSFT": "not_sold", "SPY": "sold"})
        self.assertEqual(response["pause_reason"], "Recovery flattening did not complete for every position")


if __name__ == "__main__":
    unittest.main()
