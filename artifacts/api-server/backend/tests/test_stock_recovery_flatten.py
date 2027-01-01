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
from app.models import RiskRule, StockMonitoringSnapshot, StockPaperRecoveryEvent, StockPaperRecoveryState
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition
from app.services import stock_recovery
from app.services.stock_monitoring import _stock_risk_metrics
from app.services.stock_paper_ledger import (
    NONTERMINAL_ORDER_STATUSES,
    StockPaperError,
    StockPaperUnavailable,
    dispatch_reserved_order,
    initialize_stock_paper_account,
    ledger_status,
    reconcile_stock_paper_account,
)
from app.services.stock_recovery import (
    _broker_holdings,
    _flatten_position,
    _flatten_positions,
    _fresh_monitoring_is_clear,
    _reconcile_after_cancel,
    _unanswered_buys,
    cancel_open_stock_orders,
    resume_stock_paper_after_revalidation,
)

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
        self.single_offline = False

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

    def position(self, symbol):
        if self.single_offline:
            raise StockPaperUnavailable("Alpaca paper request failed with HTTP 503", status_code=503)
        return next((row for row in FakeBroker.positions(self) if row["symbol"] == symbol), None)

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

    def test_a_stop_in_a_rare_but_live_state_is_cancelled_before_the_sale(self):
        """Alpaca: an order may be cancelled until it is filled, cancelled or expired. These states read as ended."""
        for state in ("suspended", "accepted_for_bidding", "done_for_day"):
            with self.subTest(state=state):
                self.tearDown()
                self.setUp()
                broker = self.account_v2({"SPY": ("2", "100")})
                stop = self.protect(broker, "SPY", "2")
                broker.book[stop]["status"] = state
                reconcile_stock_paper_account(self.db, gateway=broker)
                sell = broker.submit_order

                def refuse_committed_shares(payload):
                    if broker.book[stop]["status"] != "canceled":
                        raise StockPaperUnavailable("insufficient qty available for order", status_code=403)
                    return sell(payload)

                broker.submit_order = refuse_committed_shares
                result = self.flatten(broker)
                self.assertEqual(broker.cancelled, [stop])
                self.assertEqual(self.outcomes(result), {"SPY": "sold"}, result)

    def test_an_order_for_one_day_that_is_done_for_the_day_has_ended(self):
        broker = self.account_v2({"SPY": ("2", "100")})
        row = broker.add_order("sell-1", "by-app", "SPY", "1")
        row["status"] = "done_for_day"
        reconcile_stock_paper_account(self.db, gateway=broker)
        order = self.db.query(StockPaperOrder).filter_by(broker_order_id="sell-1").one()
        self.assertNotIn(order.status, NONTERMINAL_ORDER_STATUSES)

    def test_an_order_that_sold_a_part_before_it_rested_for_the_day_says_so(self):
        for filled, status in (("0", "accepted"), ("1", "partially_filled"), (None, "accepted"), ("?", "accepted")):
            row = {"status": "done_for_day", "time_in_force": "gtc", "filled_qty": filled}
            self.assertEqual(ledger_status(row), status, filled)

    # --- Cancel orders alone: which positions it left without a stop -------
    def cancel(self, broker):
        return cancel_open_stock_orders(self.db, actor="operator-test", gateway=broker)

    def test_cancel_orders_names_the_positions_it_left_without_a_stop(self):
        broker = self.account({"SPY": ("2", "100"), "QQQ": ("3", "100")})
        stop = self.protect(broker, "SPY", "2")
        result = self.cancel(broker)
        self.assertEqual((broker.cancelled, broker.payloads), ([stop], []))  # what it does is unchanged
        self.assertEqual(result["status"], "revalidation_required")
        self.assertEqual(result["positions_without_stop"], ["QQQ", "SPY"])
        self.assertTrue(result["summary"].startswith("NO stop-loss now: QQQ 3, SPY 2. Cancel orders cancels stop-losses too"))

    def test_a_cancel_the_broker_refused_or_has_not_finished_is_not_reported_as_done(self):
        for fault in ("refused", "slow"):
            with self.subTest(fault):
                self.tearDown()
                self.setUp()
                broker = self.account({"SPY": ("2", "100")})
                stop = self.protect(broker, "SPY", "2")
                broker.cancel_is_slow, broker.cancel_refused = fault == "slow", {stop} if fault == "refused" else set()
                result = self.cancel(broker)
                self.assertEqual(result["positions_without_stop"], ["SPY"])
                self.assertNotIn("NO stop-loss now", result["summary"])
                self.assertIn("has not confirmed cancelling the stop-loss, so do not rely on it: SPY 2.", result["summary"])

    def test_slow_book_holdings_are_left_out_because_they_never_carry_a_stop(self):
        broker = self.account({"VOO": ("2", "100")})
        with patch("app.services.target_weight_book.book_symbols", return_value=frozenset({"VOO"})):
            result = self.cancel(broker)
        self.assertEqual(result["positions_without_stop"], [])
        self.assertNotIn("NO stop-loss", result["summary"])

    # --- an order somebody placed at the broker by hand ----------------------
    def with_outside_order(self):
        """SPY and QQQ held with a stop each, one own buy waiting, and a QQQ sell placed on Alpaca's site."""
        broker = self.account({"SPY": ("2", "100"), "QQQ": ("3", "100")})
        self.protect(broker, "SPY", "2")
        self.protect(broker, "QQQ", "3")
        broker.holdings["AAPL"] = [Decimal("0"), "100"]
        broker.add_order("own-buy", "sp-own-buy", "AAPL", "1", side="buy")
        self.db.add(StockPaperOrder(
            account_id=self.db.query(StockPaperAccount).one().id, client_order_id="sp-own-buy", broker_order_id="own-buy",
            symbol="AAPL", side="buy", quantity=Decimal("1"), order_type="limit", time_in_force="day",
            limit_price=Decimal("100"), reserved_cash=Decimal("100"), status="accepted", source="paper_exploration"))
        self.db.commit()
        broker.add_order("by-hand", "typed-on-alpaca", "QQQ", "3", limit_price="130")
        reconcile_stock_paper_account(self.db, broker)
        self.assertIn("Externally submitted", self.db.query(StockPaperAccount).one().halt_reason)
        return broker

    def assert_paused_by_the_operator(self):
        self.db.expire_all()
        self.assertEqual(self.db.query(StockPaperRecoveryEvent).filter_by(action="pause", actor="operator-test").count(), 1)
        self.assertEqual(self.db.query(StockPaperAccount).one().status, "halted")
        self.assertTrue(self.db.query(RiskRule).one().value["kill_switch_enabled"])

    def test_cancel_orders_works_beside_an_outside_order_and_names_it(self):
        broker = self.with_outside_order()
        result = self.cancel(broker)
        self.assertEqual(set(broker.cancelled), {"stop-SPY", "stop-QQQ", "own-buy"})  # never "by-hand"
        self.assertEqual(broker.book["by-hand"]["status"], "accepted")
        self.assert_paused_by_the_operator()
        self.assertIn("Still open, because it was placed outside this app: sell 3 QQQ. Cancel it at Alpaca", result["summary"])
        self.assertIn("NO stop-loss now: QQQ 3, SPY 2.", result["summary"])

    def test_flatten_pauses_and_keeps_every_stop_while_an_outside_order_is_open(self):
        broker = self.with_outside_order()
        result = self.flatten(broker)
        self.assertEqual((broker.cancelled, broker.payloads), (["own-buy"], []))
        self.assert_paused_by_the_operator()
        buy = self.db.query(StockPaperOrder).filter_by(client_order_id="sp-own-buy").one()
        self.assertEqual((buy.status, result["cancelled_order_ids"]), ("pending_cancel", [buy.id]))
        self.assertIn("Waiting buys cancelled: 1.", result["summary"])
        self.assertEqual((result["status"], result["positions"]), ("failed", []))
        self.assertIn("Trading is paused, but NO position was sold", result["summary"])
        self.assertIn("sell 3 QQQ", result["summary"])
        # Once it is cancelled at Alpaca the next press sells, without waiting for a reconciliation first.
        broker.book["by-hand"]["status"] = "canceled"
        result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"QQQ": "sold", "SPY": "sold"})
        self.assertEqual((broker.sold("QQQ"), broker.sold("SPY")), (Decimal("3"), Decimal("2")))

    def test_flatten_after_cancel_orders_says_that_no_stop_is_left(self):
        broker = self.with_outside_order()
        self.cancel(broker)
        result = self.flatten(broker)
        self.assertIn("NO stop-loss protects: QQQ 3, SPY 2.", result["summary"])
        self.assertNotIn("left in place", result["summary"])

    def test_an_outside_order_the_ledger_has_not_seen_yet_does_not_cost_the_stops(self):
        """It was found only after every stop was cancelled, when nothing could be sold either."""
        broker = self.account({"SPY": ("2", "100"), "QQQ": ("3", "100")})
        self.protect(broker, "SPY", "2")
        broker.add_order("by-hand", "typed-on-alpaca", "SPY", "2", limit_price="130")
        result = self.flatten(broker)
        self.assertEqual((broker.cancelled, broker.payloads), ([], []))
        self.assertIn("NO stop-loss protects: QQQ 3. Stop-losses are left in place.", result["summary"])

    def test_stops_and_open_sells_stay_when_the_first_look_shows_that_nothing_can_be_sold(self):
        """Every stop was cancelled first, and then nothing was sold."""
        def reads_down(broker):
            broker.offline = True

        def money_missing(broker):
            broker.cash -= 5

        for fault in (reads_down, money_missing):
            with self.subTest(fault=fault.__name__):
                self.tearDown()
                self.setUp()
                broker = self.account_v2({"SPY": ("2", "100"), "QQQ": ("3", "100")})
                self.protect(broker, "SPY", "2")
                fault(broker)
                result = self.flatten(broker)
                self.assertEqual((broker.cancelled, broker.payloads, result["status"]), ([], [], "failed"))
                self.assertIn("No stop at the broker protects: QQQ.", result["summary"])
                self.assertIn("Stop-losses left in place: SPY.", result["summary"])
                self.assert_paused_by_the_operator()

    def test_one_failed_read_does_not_stop_a_flatten(self):
        broker = self.account({"SPY": ("2", "100")})
        self.protect(broker, "SPY", "2")
        real, reads = broker.orders, []

        def orders(*args, **kwargs):
            reads.append(1)
            if len(reads) == 1:
                raise StockPaperUnavailable("busy")
            return real(*args, **kwargs)

        with patch.object(broker, "orders", orders):
            result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"SPY": "sold"})
        self.assert_paused()  # the second read must not have lifted the pause

    def test_a_stop_counts_only_for_the_shares_it_can_sell(self):
        broker = self.account({"SPY": ("10", "100"), "QQQ": ("3", "100"), "DIA": ("2", "100"), "IWM": ("4", "100")})
        self.protect(broker, "SPY", "2")
        broker.add_order("hand-buy", "typed-1", "QQQ", "3", side="buy", kind="stop")
        stop = broker.add_order("hand-stop", "typed-2", "DIA", "2", kind="stop")
        broker.add_order("hand-stop-2", "typed-3", "IWM", "1", kind="stop")
        self.assertIn("NO stop-loss protects: IWM 3 of 4, QQQ 3, SPY 8 of 10. Only a stop placed by hand protects: DIA 2, IWM 1.",
                      self.flatten(broker)["summary"])
        stop["status"] = "pending_cancel"
        self.assertIn("NO stop-loss protects: DIA 2, IWM 3 of 4, QQQ 3, SPY 8 of 10.", self.flatten(broker)["summary"])

    def test_a_stop_that_is_being_cancelled_is_not_called_left_in_place(self):
        broker = self.account({"SPY": ("2", "100"), "QQQ": ("3", "100")})
        broker.book[self.protect(broker, "SPY", "2")]["status"] = "pending_cancel"
        broker.add_order("sell-1", "sp-sell", "QQQ", "3")
        self.db.add(StockPaperOrder(
            account_id=self.db.query(StockPaperAccount).one().id, client_order_id="sp-sell", broker_order_id="sell-1",
            symbol="QQQ", side="sell", quantity=Decimal("3"), order_type="limit", time_in_force="day",
            limit_price=Decimal("100"), reserved_cash=Decimal("0"), status="accepted", source="scheduled_paper_signal"))
        self.db.commit()
        self.session.return_value = None
        summary = self.flatten(broker)["summary"]
        self.assertNotIn("Stop-losses left in place", summary)
        self.assertIn("Open sells left in place: QQQ.", summary)

    def test_a_stop_over_part_of_the_shares_is_not_called_left_in_place_for_all_of_them(self):
        broker = self.account({"SPY": ("10", "100"), "QQQ": ("3", "100")})
        self.protect(broker, "SPY", "2")
        self.protect(broker, "QQQ", "3")
        self.session.return_value = None  # the market is closed
        self.assertIn("Stop-losses left in place: QQQ, SPY (for 2 of 10 shares; NO stop-loss protects the rest).",
                      self.flatten(broker)["summary"])

    def test_a_waiting_buy_the_broker_will_not_cancel_is_named_beside_the_outside_order(self):
        broker = self.with_outside_order()
        broker.cancel_refused.add("own-buy")
        result = self.flatten(broker)
        self.assertIn("Waiting buys the broker did not cancel: #", result["summary"])
        buy = self.db.query(StockPaperOrder).filter_by(client_order_id="sp-own-buy").one()
        self.assertEqual((buy.status, result["cancelled_order_ids"]), ("accepted", []))  # still waiting, and said so
        self.assertEqual(len(result["failures"]), 2)
        self.assert_paused_by_the_operator()

    def test_resume_after_an_unfinished_flatten_says_what_to_press(self):
        broker = self.three()
        broker.on_submit["MSFT"] = "reject"
        self.flatten(broker)
        with self.assertRaisesRegex(StockPaperError, "Press Cancel and flatten again to sell the rest, or Cancel orders"):
            resume_stock_paper_after_revalidation(self.db, actor="admin", reason="test")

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

    def test_flattening_the_slow_book_does_not_refuse_resume_for_a_day(self):
        broker = self.account({"VOO": ("40", "100"), "SGOV": ("60", "100"), "SPY": ("2", "100")})
        self.assertEqual(set(self.outcomes(self.flatten(broker)).values()), {"sold"})
        reconcile_stock_paper_account(self.db, broker)

        def turnover():
            now = datetime.now(timezone.utc)
            check = next(row for row in _stock_risk_metrics(self.db, now) if row["key"] == "risk.turnover")
            self.db.add(StockMonitoringSnapshot(
                monitor_key="stock_continuous_monitor", generated_at=now, status=check["status"], source="test",
                checks=[check], actions=[]))
            self.db.commit()
            return check, _fresh_monitoring_is_clear(self.db, now)[0]

        check, may_resume = turnover()
        self.assertEqual((check["status"], check["value"], may_resume), ("clear", {"turnover": 0.01}, True))
        # Heavy trading in any other symbol is still a breach that refuses Resume.
        self.db.query(StockPaperFill).filter_by(symbol="SPY").one().quantity = Decimal("120")
        self.db.commit()
        check, may_resume = turnover()
        self.assertEqual((check["status"], may_resume), ("breach", False))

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
        live = self.db.query(StockPaperOrder).filter(StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES)).all()
        # Only the stop is left: cancelled, SPY would open the next day without one.
        self.assertEqual(([row.order_type for row in live], broker.cancelled), (["stop"], []))
        self.assertIn("Stop-losses left in place: SPY.", result["summary"])
        self.assertIn("SPY 2 (nothing can be sold outside the regular market session", result["summary"])
        # The same button works once the market is open.
        now = datetime.now(timezone.utc)
        self.session.return_value = (now - timedelta(hours=1), now + timedelta(hours=1))
        self.assertEqual(set(self.outcomes(self.flatten(broker)).values()), {"sold"})

    def test_the_exits_of_a_buy_that_is_cancelled_are_not_called_kept(self):
        """After the close only stops of a holding stay. A waiting buy goes, and its own exits with it."""
        broker = self.account({"SPY": ("2", "100")})
        self.protect(broker, "SPY", "2")
        account = self.db.query(StockPaperAccount).one()
        broker.holdings["AAPL"] = [Decimal("0"), "100"]
        rows = {}
        for name, side, kind, role in (("entry", "buy", "limit", None), ("exit", "sell", "stop", "stop_loss")):
            broker.add_order(name, f"sp-{name}", "AAPL", "1", side=side, kind=kind)
            rows[name] = StockPaperOrder(
                account_id=account.id, client_order_id=f"sp-{name}", broker_order_id=name, symbol="AAPL", side=side,
                quantity=Decimal("1"), order_type=kind, time_in_force="gtc", reserved_cash=Decimal("0"), status="accepted",
                limit_price=Decimal("100"), source="paper_exploration", order_class="bracket", leg_role=role,
                parent_order_id=rows["entry"].id if rows else None)
            self.db.add(rows[name])
            self.db.commit()
        self.session.return_value = None
        result = self.flatten(broker)
        self.assertEqual(broker.cancelled, ["entry"])  # Alpaca ends its exits with it
        self.db.refresh(rows["exit"])
        self.assertEqual(rows["exit"].status, "pending_cancel")
        self.assertIn("Stop-losses left in place: SPY.", result["summary"])

    def test_missing_cash_asks_for_an_accounting_review(self):
        for contract in (self.account, self.account_v2):
            with self.subTest(contract=contract.__name__):
                self.tearDown()
                self.setUp()
                broker = contract({"SPY": ("2", "100")})
                broker.cash -= 5
                for look in ("first", "later"):
                    reconcile_stock_paper_account(self.db, broker)
                    self.assertTrue(self.db.query(StockPaperAccount).one().unexplained_residual)
                    state = self.db.get(StockPaperRecoveryState, 1)
                    self.assertTrue(state.accounting_review_required, look)
                    state.accounting_review_required = False  # another process held the row last time
                    self.db.commit()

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

    def test_a_flatten_that_the_close_would_cut_off_keeps_the_stops(self):
        """Pressed at 15:59:50 it cancelled every stop, and then the closed market refused every sell."""
        for left, sold in ((timedelta(seconds=20), False), (timedelta(minutes=2), True)):
            with self.subTest(left=left):
                self.tearDown()
                self.setUp()
                broker = self.account_v2({"AAPL": ("2", "100"), "SPY": ("2", "100")})
                stops = [self.protect(broker, symbol, "2") for symbol in ("AAPL", "SPY")]
                now = datetime.now(timezone.utc)
                self.session.return_value = (now - timedelta(hours=6), now + left)
                result = self.flatten(broker)
                self.assertEqual(self.outcomes(result), dict.fromkeys(("AAPL", "SPY"), "sold" if sold else "not_sold"), result)
                self.assertEqual(broker.cancelled, stops if sold else [])
                if not sold:
                    self.assertEqual(broker.payloads, [])
                    self.assertIn("AAPL 2 (the market closes too soon to replace its stop with a sale", result["summary"])
                    self.assertIn("Stop-losses left in place: AAPL, SPY.", result["summary"])
                    self.assertNotIn("No stop at the broker protects", result["summary"])

    def test_the_more_is_held_the_earlier_a_flatten_is_too_late(self):
        """30 seconds and 6 more for each holding: one minute is enough for two, not for ten."""
        for holdings, sold in ((2, True), (10, False)):
            with self.subTest(holdings=holdings):
                self.tearDown()
                self.setUp()
                symbols = [f"S{n}" for n in range(holdings)]
                broker = self.account_v2(dict.fromkeys(symbols, ("2", "100")))
                stops = [self.protect(broker, symbol, "2") for symbol in symbols]
                now = datetime.now(timezone.utc)
                self.session.return_value = (now - timedelta(hours=6), now + timedelta(minutes=1))
                self.flatten(broker)
                self.assertEqual(broker.cancelled, stops if sold else [])

    def test_just_before_the_close_a_holding_without_a_stop_is_still_sold(self):
        broker = self.account_v2({"AAPL": ("2", "100"), "SPY": ("2", "100")})
        self.protect(broker, "SPY", "2")
        now = datetime.now(timezone.utc)
        self.session.return_value = (now - timedelta(hours=6), now + timedelta(seconds=20))
        self.assertEqual(self.outcomes(self.flatten(broker)), {"AAPL": "sold", "SPY": "not_sold"})
        self.assertEqual(broker.cancelled, [])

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

    def test_a_sell_that_ended_after_a_part_is_a_failure_and_one_still_open_is_not(self):
        for ended in (False, True):
            with self.subTest(ended=ended):
                self.tearDown()
                self.setUp()
                broker = self.account({"SPY": ("3", "100")})
                broker.on_submit["SPY"] = "1"
                send = broker.submit_order

                def submit(payload):
                    answer = send(payload)
                    if ended:
                        broker.book[answer["id"]]["status"] = "canceled"
                    return answer

                broker.submit_order = submit
                result = self.flatten(broker)
                self.assertEqual(self.outcomes(result), {"SPY": "partly_sold"})
                self.assertEqual([row["symbol"] for row in result["failures"]], ["SPY"] if ended else [])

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

    # --- a fill between the positions read and the orders read ---------------
    def race(self, broker, broker_id, qty, *, activity_posts, after_cancel=True):
        """Fill ``broker_id`` just before the next orders read, when the positions were already read."""
        real_orders, real_cancel = broker.orders, broker.cancel_order
        armed = {"on": not after_cancel}

        def cancel(order_id):
            real_cancel(order_id)
            armed["on"] = True

        def orders(after=None):
            if armed["on"]:
                armed["on"] = False
                broker.fill(broker_id, qty)
                if broker.book[broker_id]["status"] != "filled":
                    broker.book[broker_id]["status"] = "canceled"
                if not activity_posts:
                    broker.late = broker.activity.pop() | {"id": "late-fill"}
            return real_orders(after)

        broker.cancel_order, broker.orders = cancel, orders
        broker.cancel_is_slow = True

    def account_v2(self, holdings):
        broker = FakeBroker(holdings)
        initialize_stock_paper_account(self.db, broker, activity_contract="alpaca-activities-v2")
        self.db.add(RiskRule(name="paper", value={"max_open_positions": 10}))
        self.db.commit()
        return broker

    def assert_paused(self, reason="Recovery cancellation requested by operator-test"):
        account = self.db.query(StockPaperAccount).one()
        self.assertEqual((account.status, account.halt_reason), ("halted", reason))
        self.assertTrue(self.db.query(RiskRule).one().value["kill_switch_enabled"])

    def test_a_stop_that_fills_during_the_reconciliation_is_not_sold_again(self):
        for contract in (self.account, self.account_v2):
            with self.subTest(contract=contract.__name__):
                self.tearDown()
                self.setUp()
                broker = contract({"AAPL": ("1", "100"), "SPY": ("2", "100")})
                self.race(broker, self.protect(broker, "SPY", "2"), "2", activity_posts=False)
                result = self.flatten(broker)
                self.assertEqual(broker.sent("SPY"), [])
                self.assertEqual(broker.holdings["SPY"][0], Decimal("0"))
                self.assertEqual(self.outcomes(result), {"AAPL": "sold", "SPY": "already_closed"})
                self.assertIn("an earlier stop or sell filled first: SPY 2", result["summary"])
                self.assertNotIn("No stop at the broker protects", result["summary"])
                self.assertEqual((result["status"], result["failures"]), ("revalidation_required", []))

    def test_a_holding_missing_from_the_brokers_list_is_not_called_sold(self):
        """A short list looked like a sale: "no longer held", no failure, and the shares were still there."""
        for asked_again, outcome, left in (("answers", "sold", "0"), ("fails", "not_sold", "2")):
            with self.subTest(asked_again=asked_again):
                self.tearDown()
                self.setUp()
                broker = self.account_v2({"AAPL": ("1", "100"), "SPY": ("2", "100")})
                broker.single_offline = asked_again == "fails"
                flatten_one = stock_recovery._flatten_position

                def with_a_short_list(*args):
                    broker.positions = lambda: [row for row in FakeBroker.positions(broker) if row["symbol"] != "SPY"]
                    return flatten_one(*args)

                with patch.object(stock_recovery, "_flatten_position", with_a_short_list):
                    result = self.flatten(broker)
                self.assertEqual(self.outcomes(result), {"AAPL": "sold", "SPY": outcome}, result)
                self.assertEqual(broker.holdings["SPY"][0], Decimal(left))
                self.assertEqual([row["symbol"] for row in result["failures"]], [] if left == "0" else ["SPY"])

    def test_a_holding_already_missing_from_the_list_at_the_click_is_named(self):
        """The reconciliation inside the flatten set it to zero, and the answer did not mention it."""
        for asked_again, words in (("holds it", "SPY 2 (the broker's list of holdings leaves it out, but asked"),
                                   ("fails", "SPY 2 (the broker's list of holdings leaves it out, and asking"),
                                   ("gone", None)):
            with self.subTest(asked_again=asked_again):
                self.tearDown()
                self.setUp()
                broker = self.account_v2({"AAPL": ("1", "100"), "SPY": ("2", "100")})
                self.protect(broker, "SPY", "2")
                broker.single_offline = asked_again == "fails"
                broker.positions = lambda: [row for row in FakeBroker.positions(broker) if row["symbol"] != "SPY"]
                if asked_again == "gone":
                    broker.position = lambda symbol: None
                for press in ("first", "second"):
                    result = self.flatten(broker)
                    self.assertEqual(self.outcomes(result), {"AAPL": "not_sold"} | ({"SPY": "not_sold"} if words else {}), press)
                    self.assertEqual(broker.sent("SPY"), [])
                    if words:
                        self.assertIn(words, result["summary"])
                        self.assertEqual(broker.cancelled, [])  # nothing could be sold, so SPY keeps its stop
                        self.assertIn("No stop at the broker protects: AAPL.", result["summary"])
                        self.assertEqual([row["symbol"] for row in result["failures"]], ["AAPL", "SPY"])

    def test_shares_the_app_bought_itself_are_named_when_the_list_leaves_them_out(self):
        """What should be held is the opening position plus every fill since, buys and sells."""
        broker = self.account_v2({"AAPL": ("1", "100"), "SPY": ("2", "100")})
        account = self.db.query(StockPaperAccount).one()
        account.unexplained_residual = True
        for position in self.db.query(StockPaperPosition):
            position.quantity = Decimal("0")
        for n, (symbol, side, quantity) in enumerate((("SPY", "buy", "3"), ("AAPL", "sell", "1"), ("QQQ", "buy", "4"))):
            self.db.add(StockPaperFill(account_id=account.id, broker_activity_id=f"since-{n}", symbol=symbol, side=side,
                                       quantity=Decimal(quantity), price=Decimal("100"), filled_at=datetime.now(timezone.utc),
                                       raw_payload={}))
        self.db.commit()
        broker.single_offline = True  # so only the app's own count can say how many
        rows = stock_recovery._vanished_holdings(self.db, account.id, broker, skip=set())
        self.assertEqual({row["symbol"]: (row["quantity"], row["sent"]) for row in rows},
                         {"QQQ": (Decimal("4"), False), "SPY": (Decimal("5"), False)})

    def test_only_what_a_partly_filled_stop_left_is_sold(self):
        broker = self.account_v2({"SPY": ("5", "100")})
        self.race(broker, self.protect(broker, "SPY", "5"), "2", activity_posts=False)
        result = self.flatten(broker)
        self.assertEqual((broker.sent("SPY"), broker.holdings["SPY"][0]), ([Decimal("3")], Decimal("0")))
        self.assertIn("Sold: SPY 3", result["summary"])
        broker.activity.append(broker.late)
        reconcile_stock_paper_account(self.db, broker)
        self.assertFalse(self.db.query(StockPaperAccount).one().unexplained_residual)

    def test_the_first_clicks_sell_filling_during_the_second_click_is_not_sold_again(self):
        broker = self.account_v2({"SPY": ("2", "100")})
        broker.on_submit["SPY"] = "rest"
        self.flatten(broker)
        broker.on_submit.clear()
        self.race(broker, next(iter(broker.book)), "2", activity_posts=False)
        self.assertEqual(self.outcomes(self.flatten(broker)), {"SPY": "already_closed"})
        self.assertEqual(len(broker.payloads), 1)

    def test_a_fill_that_leaves_a_difference_does_not_block_the_other_positions(self):
        broker = self.account_v2({"AAPL": ("1", "100"), "SPY": ("2", "100")})
        self.race(broker, self.protect(broker, "SPY", "2"), "2", activity_posts=True)
        result = self.flatten(broker)
        self.assertEqual((self.outcomes(result), result["status"]), ({"AAPL": "sold"}, "revalidation_required"))
        self.assertEqual((broker.sent("SPY"), broker.sold("AAPL")), ([], Decimal("1")))
        # The second reconciliation lifted the halt; the pause must be back.
        self.assert_paused()

    def test_a_real_difference_still_blocks_after_the_second_reconciliation(self):
        broker = self.account_v2({"SPY": ("2", "100")})
        broker.cash -= 50   # money no broker activity explains
        result = self.flatten(broker)
        self.assertEqual((self.outcomes(result), broker.payloads), ({"SPY": "not_sold"}, []))
        self.assertTrue(self.db.query(StockPaperAccount).one().unexplained_residual)

    def test_shares_bought_during_the_reconciliation_are_reported(self):
        broker = self.account({"SPY": ("2", "100")})
        broker.holdings["QQQ"] = [Decimal("0"), "100"]
        self.protect(broker, "SPY", "2")
        real = broker.orders

        def orders(after=None):
            if broker.cancelled:  # the reconciliation after the cancels; the one before only looks for outside orders
                broker.holdings["QQQ"][0], broker.holdings["SPY"][0] = Decimal("1"), Decimal("3")
            return real(after)

        broker.orders = orders
        result = self.flatten(broker)
        self.assertEqual(broker.sent("SPY"), [Decimal("2")])
        self.assertIn("Bought while this ran and NOT sold: QQQ 1, SPY 1", result["summary"])
        self.assertEqual(result["status"], "failed")

    def buy_in_flight(self, symbol="QQQ"):
        """A buy whose POST is on its way at the click."""
        row = StockPaperOrder(
            account_id=self.db.query(StockPaperAccount).one().id, client_order_id="sp-buy-late", symbol=symbol,
            side="buy", quantity=Decimal("1"), order_type="limit", time_in_force="day", limit_price=Decimal("100"),
            reserved_cash=Decimal("100"), status="submitting", submission_attempted_at=datetime.now(timezone.utc),
            source="scheduled_paper_signal")
        self.db.add(row)
        self.db.commit()
        return row.id

    def answered_during_the_sells(self, broker, order_id, status):
        """The broker takes that buy while the first sell is sent, and the worker records its answer."""
        real = broker.submit_order

        def submit(payload):
            broker.submit_order = real
            with Session(self.engine) as worker:
                buy = worker.get(StockPaperOrder, order_id)
                broker.holdings.setdefault(buy.symbol, [Decimal("0"), "100"])
                broker.add_order("broker-buy", buy.client_order_id, buy.symbol, "1", side="buy")
                if status == "filled":
                    broker.fill("broker-buy", "1")
                buy.broker_order_id, buy.status = "broker-buy", status
                worker.commit()
            return real(payload)

        broker.submit_order = submit

    def test_a_buy_answered_while_the_sells_run_is_reported_as_open(self):
        for symbol in ("QQQ", "SPY"):    # not held, and held and just sold
            with self.subTest(symbol=symbol):
                self.tearDown()
                self.setUp()
                broker = self.account({"SPY": ("2", "100")})
                buy = self.buy_in_flight(symbol)
                self.answered_during_the_sells(broker, buy, "accepted")
                result = self.flatten(broker)
                self.assertEqual(broker.sold("SPY"), Decimal("2"))
                self.assertIn(f"Not confirmed cancelled at the broker: #{buy} buy {symbol} accepted", result["summary"])
                self.assertNotIn("A buy may still reach the broker", result["summary"])
                self.assertEqual((result["status"], len(result["failures"])), ("failed", 1))
                self.assertEqual(self.db.query(StockPaperRecoveryState).one().status, "paused")

    def test_a_buy_filled_while_the_sells_run_is_reported_as_held(self):
        for symbol in ("QQQ", "SPY"):
            with self.subTest(symbol=symbol):
                self.tearDown()
                self.setUp()
                broker = self.account({"SPY": ("2", "100")})
                self.answered_during_the_sells(broker, self.buy_in_flight(symbol), "filled")
                result = self.flatten(broker)
                self.assertEqual(broker.holdings[symbol][0], Decimal("1"))
                self.assertIn(f"Bought while this ran and NOT sold: {symbol} 1.", result["summary"])
                self.assertEqual((result["status"], len(result["failures"])), ("failed", 1))

    def holdings_checks(self, broker, before_sell=None, after_sells=None):
        """Run a hook just before the check at the only position's sell, and before the one after the sells."""
        hooks = iter((before_sell, after_sells))

        def check(gateway):
            hook = next(hooks)
            if hook:
                hook()
            return _broker_holdings(gateway)

        return patch("app.services.stock_recovery._broker_holdings", side_effect=check)

    def test_shares_bought_just_before_a_positions_own_sell_are_reported(self):
        broker = self.account({"SPY": ("2", "100")})
        with self.holdings_checks(broker, before_sell=lambda: broker.holdings.update(SPY=[Decimal("3"), "100"])):
            result = self.flatten(broker)
        self.assertEqual((broker.sent("SPY"), broker.holdings["SPY"][0]), ([Decimal("2")], Decimal("1")))
        self.assertIn("Bought while this ran and NOT sold: SPY 1.", result["summary"])
        self.assertEqual(result["status"], "failed")

    def test_holdings_that_cannot_be_read_after_the_sells_are_not_called_complete(self):
        def fail():
            raise StockPaperUnavailable("timed out")

        broker = self.account({"SPY": ("2", "100")})
        with self.holdings_checks(broker, before_sell=lambda: broker.holdings.update(SPY=[Decimal("3"), "100"]),
                                  after_sells=fail):
            result = self.flatten(broker)
        self.assertEqual((self.outcomes(result), result["status"]), ({"SPY": "sold"}, "failed"))
        self.assertIn("What the broker holds now could not be read (timed out)", result["summary"])
        self.assertIn("NOT sold: SPY 1.", result["summary"])     # known from the check at the sell

    def test_a_late_buy_that_the_positions_own_sell_covered_is_not_reported_as_held(self):
        broker = self.account({"AAPL": ("1", "100"), "SPY": ("2", "100")})
        self.answered_during_the_sells(broker, self.buy_in_flight("SPY"), "accepted")

        def before_sell(db, account_id, symbol, gateway):
            if symbol == "SPY":     # it fills, and a reconciliation adds it to the ledger
                broker.fill("broker-buy", "1")
                with Session(self.engine) as worker:
                    reconcile_stock_paper_account(worker, gateway=broker)
            return _flatten_position(db, account_id, symbol, gateway)

        with patch("app.services.stock_recovery._flatten_position", side_effect=before_sell):
            result = self.flatten(broker)
        self.assertEqual((broker.sent("SPY"), broker.holdings["SPY"][0]), ([Decimal("3")], Decimal("0")))
        self.assertEqual((result["summary"], result["status"]), ("Sold: AAPL 1, SPY 3.", "revalidation_required"))

    def test_a_recorded_fill_is_reported_although_the_holdings_lag(self):
        broker = self.account({"SPY": ("2", "100")})
        self.answered_during_the_sells(broker, self.buy_in_flight("QQQ"), "filled")
        with self.holdings_checks(broker, after_sells=lambda: broker.holdings.pop("QQQ")):
            result = self.flatten(broker)
        self.assertIn("Bought while this ran and NOT sold: QQQ 1.", result["summary"])
        self.assertEqual(result["status"], "failed")

    def test_the_first_sell_sees_what_was_confirmed_just_before_it(self):
        broker = self.account({"SPY": ("2", "100")})
        stop = self.protect(broker, "SPY", "2")
        broker.cancel_is_slow = True

        def confirmed(db, account_id, gateway):
            broker.book[stop]["status"] = "canceled"
            with Session(self.engine) as worker:
                reconcile_stock_paper_account(worker, gateway=broker)
            return _flatten_positions(db, account_id, gateway)

        with patch("app.services.stock_recovery._flatten_positions", side_effect=confirmed):
            result = self.flatten(broker)
        self.assertEqual((self.outcomes(result), result["status"]), ({"SPY": "sold"}, "revalidation_required"))

    def test_holdings_are_checked_when_the_account_became_readable_during_the_sells(self):
        broker = self.account({"SPY": ("2", "100")})

        def difference_until_the_sells(value, real):
            def step(db, account_id, gateway):
                if value:
                    real(db, account_id, gateway)
                with Session(self.engine) as worker:
                    worker.query(StockPaperAccount).one().unexplained_residual = value
                    worker.commit()
                if not value:
                    out = real(db, account_id, gateway)
                    broker.holdings["QQQ"] = [Decimal("5"), "100"]
                    return out
            return step

        with patch("app.services.stock_recovery._reconcile_after_cancel",
                   side_effect=difference_until_the_sells(True, _reconcile_after_cancel)), \
                patch("app.services.stock_recovery._flatten_positions",
                      side_effect=difference_until_the_sells(False, _flatten_positions)):
            result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"SPY": "sold"})
        self.assertIn("NOT sold: QQQ 5.", result["summary"])

    def test_shares_added_to_a_position_after_its_own_sell_are_reported(self):
        broker = self.account({"SPY": ("2", "100")})
        broker.on_submit["SPY"] = "rest"
        with self.holdings_checks(broker, after_sells=lambda: broker.holdings.update(SPY=[Decimal("3"), "100"])):
            result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"SPY": "submitted"})
        self.assertIn("Bought while this ran and NOT sold: SPY 1.", result["summary"])

    def test_a_buy_answered_between_the_two_checks_is_reported_once(self):
        broker = self.account({"SPY": ("2", "100")})
        buy = self.buy_in_flight()
        checks = []

        def unanswered(db, account_id, now):
            rows = _unanswered_buys(db, account_id, now)
            checks.append(1)
            if len(checks) == 3:     # before the sells, at SPY's own, and after them: the answer lands right behind that
                broker.holdings["QQQ"] = [Decimal("0"), "100"]
                broker.add_order("broker-buy", "sp-buy-late", "QQQ", "1", side="buy")
                rows[0].broker_order_id, rows[0].status = "broker-buy", "accepted"
                db.commit()
            return rows

        with patch("app.services.stock_recovery._unanswered_buys", side_effect=unanswered):
            result = self.flatten(broker)
        self.assertIn(f"Not confirmed cancelled at the broker: #{buy} buy QQQ accepted", result["summary"])
        self.assertNotIn("A buy may still reach the broker", result["summary"])

    def test_holdings_that_lag_the_sells_are_not_called_a_buy(self):
        broker = self.account({"SPY": ("2", "100")})
        with self.holdings_checks(broker, after_sells=lambda: broker.holdings.update(SPY=[Decimal("2"), "100"])):
            result = self.flatten(broker)
        self.assertEqual((result["summary"], result["status"]), ("Sold: SPY 2.", "revalidation_required"))

    def test_a_short_or_unreadable_holding_at_the_broker_is_never_sold(self):
        held = {"AAPL": Decimal("1"), "MSFT": Decimal("-3"), "SPY": Decimal("2")}
        broker = self.three()
        with patch("app.services.stock_recovery._broker_holdings", return_value=held):
            result = self.flatten(broker)
        self.assert_only_msft_fails(broker, result, "not_sold")
        self.assertIn("MSFT 3 (the broker reports 3 shares sold short", result["summary"])
        self.assertEqual(broker.sent("MSFT"), [])

        with patch("app.services.stock_recovery._broker_holdings", side_effect=StockPaperUnavailable("timed out")):
            result = self.flatten(broker)
        self.assertEqual(self.outcomes(result), {"MSFT": "not_sold"})
        self.assertIn("MSFT 3 (timed out)", result["summary"])
        self.assertEqual(broker.sent("MSFT"), [])

    def test_no_positions_and_unreadable_holdings_are_not_called_flat(self):
        broker = self.account({})
        with patch("app.services.stock_recovery._broker_holdings", side_effect=StockPaperUnavailable("timed out")):
            result = self.flatten(broker)
        self.assertEqual(result["status"], "failed")
        self.assertIn("could not be confirmed: timed out", result["summary"])

    # --- reported honestly --------------------------------------------------
    def test_a_buy_without_an_answer_is_reported_next_to_what_was_sold(self):
        broker = self.account({"SPY": ("2", "100")})
        buy = StockPaperOrder(
            account_id=self.db.query(StockPaperAccount).one().id, client_order_id="sp-buy-lost", symbol="QQQ",
            side="buy", quantity=Decimal("1"), order_type="limit", time_in_force="gtc", limit_price=Decimal("100"),
            reserved_cash=Decimal("100"), status="unknown", uncertain_submission=True,
            submission_attempted_at=datetime.now(timezone.utc) - timedelta(seconds=20), source="scheduled_paper_signal")
        self.db.add(buy)
        self.db.commit()
        for _click in range(2):    # the second click no longer finds it among the open orders
            result = self.flatten(broker)
            self.assertIn(f"A buy may still reach the broker: #{buy.id} QQQ 1", result["summary"])
            self.assertEqual((result["status"], result["failures"][0]["order_id"]), ("failed", buy.id))
        self.assertEqual(broker.sold("SPY"), Decimal("2"))
        buy.submission_attempted_at = datetime.now(timezone.utc) - timedelta(minutes=6)
        self.db.commit()
        self.assertEqual(self.flatten(broker)["status"], "revalidation_required")

    def test_sells_that_only_rest_at_the_broker_are_not_called_complete(self):
        broker = self.account({"SPY": ("2", "100")})
        broker.on_submit["SPY"] = "rest"
        result = self.flatten(broker)
        self.assertEqual((result["status"], result["failures"]), ("reconciliation_required", []))
        self.assertEqual(self.db.query(StockPaperRecoveryEvent).filter_by(action="flatten").one().status, "submitted")
        self.assertIn("not filled yet", self.db.query(StockPaperRecoveryState).one().pause_reason)

    def test_an_unexpected_reconciliation_error_is_reported_and_sells_nothing(self):
        broker = self.account({"SPY": ("2", "100")})
        self.protect(broker, "SPY", "2")
        with patch("app.services.stock_recovery.reconcile_stock_paper_account", side_effect=KeyError("x")):
            result = self.flatten(broker)
        self.assertEqual((self.outcomes(result), broker.payloads), ({"SPY": "not_sold"}, []))
        self.assertIn("failed unexpectedly (KeyError)", result["summary"])
        self.assertEqual(broker.cancelled, [])  # nothing could be sold, so the stop stays
        self.assertNotIn("No stop at the broker protects", result["summary"])

    def test_an_unexpected_cancel_error_does_not_stop_the_other_cancels(self):
        broker = self.account({"AAPL": ("1", "100"), "SPY": ("2", "100")})
        first, second = self.protect(broker, "AAPL", "1"), self.protect(broker, "SPY", "2")
        real = broker.cancel_order

        def cancel(broker_id):
            if broker_id == first:
                raise ValueError("boom")
            real(broker_id)

        broker.cancel_order = cancel
        result = self.flatten(broker)
        self.assertEqual(broker.cancelled, [second])
        self.assertEqual(self.outcomes(result), {"AAPL": "not_sold", "SPY": "sold"})

    # --- what may and may not be sold ----------------------------------------
    def test_a_late_minute_feed_does_not_leave_a_position_without_stop_and_sale(self):
        broker = self.account({"SPY": ("2", "100")})
        self.protect(broker, "SPY", "2")
        with patch("app.services.stock_paper_ledger.feed_status", return_value={"status": "stale"}):
            self.assertEqual(self.outcomes(self.flatten(broker)), {"SPY": "sold"})

    def test_a_late_minute_feed_still_blocks_an_old_broker_price_and_other_manual_sells(self):
        from app.services.stock_paper_ledger import _broker_mark_prices_exit

        self.account({"SPY": ("2", "100")})
        account, now = self.db.query(StockPaperAccount).one(), datetime.now(timezone.utc)

        def allowed(source="recovery_flatten", side="sell", price="100", at=now):
            return _broker_mark_prices_exit(self.db, account, source, side, "SPY", Decimal(price), at)

        self.assertTrue(allowed())
        self.assertFalse(allowed(at=now + timedelta(minutes=16)))
        self.assertFalse(allowed(price="90"))
        self.assertFalse(allowed(side="buy"))
        self.assertFalse(allowed(source="manual_close"))
        # A price from before the open will do for a recovery sale, which has no stop left, and for no other.
        opened = (now + timedelta(minutes=1), now + timedelta(hours=6))
        with patch("app.services.stock_paper_ledger.session_bounds", return_value=opened):
            self.assertTrue(allowed(at=now + timedelta(minutes=2)))
            self.assertFalse(allowed(source="paper_exploration", at=now + timedelta(minutes=2)))
        opened = (now - timedelta(minutes=1), now + timedelta(hours=6))
        with patch("app.services.stock_paper_ledger.session_bounds", return_value=opened):
            self.assertTrue(allowed(source="paper_exploration", at=now + timedelta(minutes=2)))

    def test_no_other_order_can_claim_to_be_a_recovery_sell(self):
        from app.services.stock_paper_ledger import reserve_stock_paper_order

        self.account({"SPY": ("2", "100")})

        def reserve(source):
            return reserve_stock_paper_order(self.db, symbol="SPY", side="sell", quantity=Decimal("1"),
                                             reference_price=Decimal("100"), idempotency_key=f"key-{source}", source=source)

        with self.assertRaisesRegex(StockPaperError, "not an approved execution source"):
            reserve("recovery_flatten")
        self.db.rollback()
        self.assertEqual(reserve("manual_close").status, "reserved")

    def test_a_recovery_sell_is_refused_under_any_other_halt(self):
        broker = self.account({"SPY": ("2", "100")})
        account = self.db.query(StockPaperAccount).one()
        account.status, account.reconciliation_required = "halted", True
        account.halt_reason = "Corporate action requires manual accounting review"
        order = StockPaperOrder(
            account_id=account.id, client_order_id="sp-flat", symbol="SPY", side="sell", quantity=Decimal("2"),
            order_type="limit", time_in_force="day", limit_price=Decimal("100"), reserved_cash=Decimal("0"),
            status="reserved", source="recovery_flatten")
        self.db.add(order)
        self.db.commit()
        with self.assertRaisesRegex(StockPaperError, "reconciled"):
            dispatch_reserved_order(self.db, order.id, broker)
        self.assertEqual(broker.payloads, [])

    def test_a_failed_flatten_with_an_open_order_stays_paused(self):
        broker = self.account({"SPY": ("2", "100")})
        self.protect(broker, "SPY", "2")
        broker.cancel_is_slow = True
        result = self.flatten(broker)
        state = self.db.query(StockPaperRecoveryState).one()
        self.assertEqual((result["status"], state.status), ("failed", "paused"))
        self.assertEqual(state.pause_reason, "Recovery flattening did not complete for every position")

    def test_a_ledger_that_misses_an_earlier_sell_does_not_reuse_its_order_id(self):
        # The broker would refuse the id, and the lookup by id would then
        # report the earlier order's fill as this one's.
        ids = set()
        for _ledger in range(2):
            self.tearDown()
            self.setUp()
            broker = self.account({"SPY": ("2", "100")})
            self.assertEqual(self.outcomes(self.flatten(broker)), {"SPY": "sold"})
            ids.add(broker.payloads[0]["client_order_id"])
        self.assertEqual(len(ids), 2)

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
