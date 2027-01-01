"""Mistakes in the simulated crypto account that no test noticed (30 December overnight run).

Each limit is tried alone and exactly at its edge, so a check that is dropped,
turned round or joined to its neighbour with "and" shows up.
"""
import unittest
from decimal import Decimal

from sqlalchemy.orm import Session

import test_freqtrade_execution as provider
import test_paper_execution as ledger
from app.models.execution import PaperExecutionAccount, PaperExternalFill, PaperOrderIntent, PaperTrialApproval
from app.services.freqtrade_dispatch import dispatch_intent
from app.services.paper_execution import (
    PaperExecutionError, abandon_unsubmitted, apply_fill, approve_trial, audit_account, create_account,
    execution_transaction, mark_submitting, reconcile, record_submission, set_kill_switch,
)
from app.services.paper_protective_exits import reconcile_provider_exits


class LedgerLimits(unittest.TestCase):
    setUp, tearDown = ledger.PaperExecutionTests.setUp, ledger.PaperExecutionTests.tearDown
    decision, reserve = ledger.PaperExecutionTests.decision, ledger.PaperExecutionTests.reserve
    submitted = ledger.PaperExecutionTests.submitted

    def refused(self, words, act):
        """``act`` is refused for this reason and leaves the account as it was."""
        with self.assertRaisesRegex(PaperExecutionError, words):
            with Session(self.engine) as db, execution_transaction(db):
                act(db)

    def bought(self, quantity="2"):
        """Own ``quantity`` at 100 with a fee of 1, and a fresh decision 2 to act on."""
        with Session(self.engine) as db, execution_transaction(db):
            ident = self.reserve(db, quantity=quantity).id
            mark_submitting(db, ident)
            record_submission(db, ident, provider_order_id="remote1")
            apply_fill(db, ident, provider_fill_id="f1", quantity=quantity, price="100", fee="1")
            reconcile(db, ident, final_status="filled")

    def test_a_new_account_starts_with_trading_off_and_needs_real_money(self):
        with Session(self.engine) as db, execution_transaction(db):
            db.query(PaperTrialApproval).delete()
            db.query(PaperExecutionAccount).delete()
        self.refused("", lambda db: create_account(db, "0"))
        with Session(self.engine) as db, execution_transaction(db):
            self.assertTrue(create_account(db, "1000").kill_switch)

    def test_an_order_may_use_all_of_a_limit_but_not_more(self):
        with Session(self.engine) as db, execution_transaction(db):
            approval = db.get(PaperTrialApproval, self.approval_id)
            self.assertEqual((approval.max_notional, approval.max_exposure), (500, 500))
            order = self.reserve(db, quantity="5")          # exactly the approved 500
            self.assertEqual(order.reserved_cash, Decimal("505"))
            abandon_unsubmitted(db, order.id)
            db.add(self.decision(2, "buy"))
        with Session(self.engine) as db, execution_transaction(db):
            edge = self.reserve(db, decision_id=2, client_order_id="edge", quantity="1", limit_price="101")
            self.assertEqual(edge.limit_price, 101)         # exactly 1% from the reference
        self.refused("outstanding", lambda db: self.reserve(db, client_order_id="x", decision_id=3))

    def test_what_is_already_held_counts_towards_the_exposure_limit(self):
        self.bought("4")
        with Session(self.engine) as db, execution_transaction(db):
            db.add(self.decision(2, "buy"))
        self.refused("total exposure", lambda db: self.reserve(
            db, decision_id=2, client_order_id="more", quantity="1.01"))
        with Session(self.engine) as db, execution_transaction(db):
            self.reserve(db, decision_id=2, client_order_id="more", quantity="1")  # exactly 500 held

    def test_zero_is_not_a_quantity_or_a_price(self):
        for bad in ({"quantity": "0"}, {"limit_price": "0"}):
            with self.subTest(bad):
                self.refused("", lambda db: self.reserve(db, **bad))

    def test_one_decision_is_used_once_even_after_its_order_was_dropped(self):
        with Session(self.engine) as db, execution_transaction(db):
            abandon_unsubmitted(db, self.reserve(db).id)
        self.refused("already reserved", lambda db: self.reserve(db, client_order_id="again"))

    def test_the_reserve_is_rounded_up_and_all_the_cash_may_be_used(self):
        with Session(self.engine) as db, execution_transaction(db):
            account = db.get(PaperExecutionAccount, 1)
            order = self.reserve(db, quantity="0.33333333", limit_price="99.99999999")
            exact = Decimal("0.33333333") * Decimal("99.99999999") * Decimal("1.01")
            self.assertGreaterEqual(order.reserved_cash, exact)
            self.assertLess(order.reserved_cash - exact, Decimal("0.00000001"))
            abandon_unsubmitted(db, order.id)
            account.starting_cash = account.cash = Decimal("101")
            db.add(self.decision(2, "buy"))
        with Session(self.engine) as db, execution_transaction(db):
            self.assertEqual(self.reserve(db, decision_id=2, client_order_id="all", quantity="1").reserved_cash, 101)
            state = audit_account(db)
            self.assertEqual((Decimal(state["cash"]), Decimal(state["available_cash"])), (101, 0))
            self.assertIs(state["eligible_for_qualification"], False)

    def test_an_order_is_sent_only_while_trading_is_on_and_it_is_still_waiting(self):
        with Session(self.engine) as db, execution_transaction(db):
            ident = self.reserve(db).id
            set_kill_switch(db, True)
        self.refused("cannot be submitted", lambda db: mark_submitting(db, ident))
        with Session(self.engine) as db, execution_transaction(db):
            set_kill_switch(db, False)
            mark_submitting(db, ident)
        self.refused("cannot be submitted", lambda db: mark_submitting(db, ident))  # never twice

    def test_an_order_with_any_sign_of_being_sent_is_not_dropped(self):
        for field in ({"provider_order_id": "remote"}, {"provider_context": {"tag": "t"}}):
            with self.subTest(field):
                with Session(self.engine) as db, execution_transaction(db):
                    row = db.query(PaperOrderIntent).first() or self.reserve(db)
                    row.provider_order_id, row.provider_context = field.get("provider_order_id"), field.get("provider_context")
                    ident = row.id
                self.refused("never-submitted", lambda db: abandon_unsubmitted(db, ident))

    def test_the_brokers_order_id_never_changes(self):
        ident = self.submitted()
        with Session(self.engine) as db, execution_transaction(db):
            db.get(PaperOrderIntent, ident).status = "unknown"
        self.refused("immutable", lambda db: record_submission(db, ident, provider_order_id="other"))
        with Session(self.engine) as db, execution_transaction(db):
            self.assertEqual(record_submission(db, ident, provider_order_id="remote1").status, "submitted")

    def test_each_rule_for_a_buy_fill_stands_alone(self):
        ident = self.submitted()  # 2 at a limit of 100, 202 held back
        fill = dict(provider_fill_id="f1", quantity="1", price="100", fee="1")
        for words, changes in (("exceeds limit", {"price": "100.01"}), ("fees exceed", {"fee": "1.01"}),
                               ("exceeds reserved order", {"quantity": "2.01"}), ("", {"quantity": "0"}),
                               ("", {"price": "0"}), ("fill id", {"provider_fill_id": ""})):
            with self.subTest(changes):
                self.refused(words, lambda db: apply_fill(db, ident, **fill | changes))
        with Session(self.engine) as db, execution_transaction(db):
            apply_fill(db, ident, **fill)
        self.refused("exceeds reserved order",  # the two together are more than was ordered
                     lambda db: apply_fill(db, ident, **fill | {"provider_fill_id": "f2", "quantity": "1.5"}))
        with Session(self.engine) as db, execution_transaction(db):
            apply_fill(db, ident, **fill | {"provider_fill_id": "f2"})  # uses the reserve to the last cent
            account = db.get(PaperExecutionAccount, 1)
            self.assertEqual((account.cash, account.reserved_cash, account.quantity), (798, 0, 2))

    def test_a_fill_may_spend_the_last_of_the_cash_but_not_more_than_was_held_back(self):
        ident = self.submitted()
        with Session(self.engine) as db, execution_transaction(db):
            account, row = db.get(PaperExecutionAccount, 1), db.get(PaperOrderIntent, ident)
            row.reserved_cash = account.reserved_cash = Decimal("100.5")
        fill = dict(provider_fill_id="f1", quantity="1", price="100")
        self.refused("reserved cash", lambda db: apply_fill(db, ident, **fill, fee="1"))
        with Session(self.engine) as db, execution_transaction(db):
            account = db.get(PaperExecutionAccount, 1)
            account.starting_cash = account.cash = Decimal("100.4")
        self.refused("reserved cash", lambda db: apply_fill(db, ident, **fill, fee=".5"))
        with Session(self.engine) as db, execution_transaction(db):
            apply_fill(db, ident, **fill, fee=".4")
            self.assertEqual(db.get(PaperExecutionAccount, 1).cash, 0)

    def test_a_sale_keeps_its_price_floor_and_its_share_count(self):
        self.bought()
        with Session(self.engine) as db, execution_transaction(db):
            db.add(self.decision(2, "sell"))
            db.flush()
            sale = self.reserve(db, decision_id=2, side="sell", client_order_id="sale").id
            state = audit_account(db)
            self.assertEqual((Decimal(state["quantity"]), Decimal(state["available_quantity"])), (2, 0))
            mark_submitting(db, sale)
            record_submission(db, sale, provider_order_id="remote2")
        fill = dict(provider_fill_id="s1", quantity="2", price="100", fee="1")
        self.refused("exceeds limit", lambda db: apply_fill(db, sale, **fill | {"price": "99.99"}))
        with Session(self.engine) as db, execution_transaction(db):
            account, row = db.get(PaperExecutionAccount, 1), db.get(PaperOrderIntent, sale)
            row.reserved_quantity = account.reserved_quantity = Decimal(1)
        self.refused("reserved inventory", lambda db: apply_fill(db, sale, **fill))
        with Session(self.engine) as db, execution_transaction(db):
            account, row = db.get(PaperExecutionAccount, 1), db.get(PaperOrderIntent, sale)
            row.reserved_quantity = account.reserved_quantity = Decimal(2)
        with Session(self.engine) as db, execution_transaction(db):
            apply_fill(db, sale, **fill)
            reconcile(db, sale, final_status="filled")
            self.assertEqual(Decimal(audit_account(db)["cash"]), 998)  # both fees came off

    def test_an_approval_needs_a_person_and_limits_in_range(self):
        base = dict(binding_id=1, actor="operator:test", max_notional="500", max_exposure="500", fee_rate="0.01")
        for changes in ({"actor": ""}, {"actor": None}, {"actor": "x" * 129}, {"max_notional": "0"},
                        {"max_notional": "0", "max_exposure": "0"}, {"max_notional": "501"}, {"fee_rate": "0.051"}):
            with self.subTest(changes):
                self.refused("", lambda db: approve_trial(db, **base | changes))
        with Session(self.engine) as db, execution_transaction(db):
            row = approve_trial(db, **base | {"actor": "x" * 128, "fee_rate": "0.05"})
            self.assertTrue(row.nonqualifying)
            row.nonqualifying = False
            ident = row.id
        self.refused("nonqualifying", lambda db: self.reserve(db, approval_id=ident))


class ProviderExits(unittest.TestCase):
    setUp, tearDown = provider.DispatchTests.setUp, provider.DispatchTests.tearDown
    decision, reserve = provider.DispatchTests.decision, provider.DispatchTests.reserve
    prepare = provider.DispatchTests.prepare

    def enter(self):
        intent = self.prepare()
        self.order.update(filled=2, cost=200, status="closed", is_open=False)
        dispatch_intent(self.factory, self.client, intent)
        self.exit_order = dict(self.order, order_id="protective", ft_order_side="sell",
                               filled=1, cost=95, safe_price=95, status="open", is_open=True)
        self.trade["orders"].append(self.exit_order)
        return intent

    def read(self):
        return reconcile_provider_exits(self.factory, self.client)["imported_external_fills"]

    def refused(self, words):
        with Session(self.engine) as db:
            before = db.get(PaperExecutionAccount, 1)
            before = (before.cash, before.quantity)
        with self.assertRaisesRegex(PaperExecutionError, words):
            self.read()
        with Session(self.engine) as db:
            after = db.get(PaperExecutionAccount, 1)
            self.assertEqual((after.cash, after.quantity), before)

    def test_each_fault_in_an_exit_report_alone_is_refused(self):
        self.enter()
        good = dict(self.exit_order)
        for words, changes in (("Unsupported", {"pair": "ETH/USD"}), ("Unsupported", {"ft_order_side": "buy"}),
                               ("cost mismatch", {"cost": 0, "safe_price": 0}), ("cost mismatch", {"safe_price": 94}),
                               ("identity", {"order_id": ""}), ("identity", {"order_id": "x" * 101})):
            with self.subTest(changes):
                self.exit_order.update(good | changes)
                self.refused(words)
        self.exit_order.update(good | {"order_id": "x" * 100})
        self.assertEqual(self.read(), 1)

    def test_an_entry_reported_on_another_pair_is_a_revision(self):
        self.enter()
        self.order["pair"] = "ETH/USD"
        self.refused("revised")

    def test_more_sold_for_less_money_is_a_revision(self):
        self.enter()
        self.assertEqual(self.read(), 1)
        self.exit_order.update(filled=1.5, cost=90, safe_price=60)
        self.refused("revised")

    def test_an_exit_that_closes_in_one_go_is_final_at_once(self):
        self.enter()
        self.exit_order.update(filled=2, cost=190, status="closed", is_open=False)
        self.assertEqual((self.read(), self.read()), (1, 0))
        with Session(self.engine) as db:
            row, = db.query(PaperExternalFill).all()
            self.assertEqual((row.reason, row.quantity), ("provider_exit_terminal", 2))

    def test_what_the_model_already_sold_cannot_be_sold_again_by_the_provider(self):
        entry = self.enter()
        self.trade["orders"].remove(self.exit_order)
        with Session(self.engine) as db, execution_transaction(db):
            db.add(self.decision(2, "sell"))
            db.flush()
            sale = self.reserve(db, decision_id=2, side="sell", quantity="1", client_order_id="model-sale")
            mark_submitting(db, sale.id, provider_context={"trade_id": 10, "applied_cost": "100"})
            record_submission(db, sale.id, provider_order_id="10:model-exit")
            apply_fill(db, sale.id, provider_fill_id="m1", quantity="1", price="100", fee="1")
            reconcile(db, sale.id, final_status="filled")
            # Another trade's coin in the same account must not make room for it.
            account = db.get(PaperExecutionAccount, 1)
            self.assertEqual(account.quantity, 1)
            other = PaperExternalFill(entry_intent_id=entry + 1000, provider_order_id="20:x", snapshot_sha256="e" * 64,
                                      quantity=-5, cost=0, fee=0, reason="test holding")
            db.add(other)
            account.quantity += 5
        self.trade["orders"] += [
            dict(self.order, order_id="model-exit", ft_order_side="sell", filled=1, cost=100, safe_price=100),
            dict(self.order, order_id="late", ft_order_side="sell", filled=2, cost=190, safe_price=95)]
        self.refused("exceeds owned inventory")

    def test_a_waiting_order_with_any_provider_identity_is_never_released(self):
        self.enter()
        with Session(self.engine) as db, execution_transaction(db):
            db.add(self.decision(2, "sell"))
            db.flush()
            ident = self.reserve(db, decision_id=2, side="sell", client_order_id="sale").id
        for field in ({"provider_order_id": "10:other"}, {"provider_context": {"trade_id": 99}}):
            with self.subTest(field):
                with Session(self.engine) as db, execution_transaction(db):
                    row = db.get(PaperOrderIntent, ident)
                    row.provider_order_id, row.provider_context = field.get("provider_order_id"), field.get("provider_context")
                self.refused("unexpected provider identity")
