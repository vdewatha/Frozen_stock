"""Buyouts, renames and spin-offs: a person says what became of a holding, and the account adds up again. Fake brokers only."""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.models import MarketPrice, Strategy
from app.models.stock_paper import StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition
from app.services import holding_settlements, stock_paper_ledger as ledger, stock_splits
from app.services.paper_overview import paper_overview
from app.services.paper_trade_scorecard import reconstruct_round_trips
from app.services.stock_exit_rearm import rearm_broker_exits
from app.services.stock_paper_autotrader import _strategy_lots
from app.services.stock_paper_ledger import StockPaperError, reconcile_stock_paper_account
from app.services.stock_recovery import recovery_status
from app.services.stock_paper_performance import observed_paper_performance
from test_stock_splits import BOUGHT, NOW, TODAY, account, desk, halted, second_press  # noqa: F401


class After:
    """What the broker shows once SPY is gone: cash, stocks by name and its own records."""

    def __init__(self, broker):
        self.broker, self.held = broker, {}
        broker.positions = lambda: [
            {"symbol": name, "qty": str(shares), "qty_available": str(shares), "side": "long", "avg_entry_price": str(cost),
             "current_price": str(cost), "market_value": str(shares * cost)} for name, (shares, cost) in self.held.items()]

    def gone(self):
        self.held.pop("SPY", None)
        self.broker.qty = Decimal("0")

    def holds(self, name, shares, cost):
        self.held[name] = (Decimal(shares), Decimal(cost))

    def pays(self, amount, kind=None, name="SPY"):
        self.broker.cash += Decimal(amount)
        if kind:
            self.broker.activities.append({"id": f"{kind}-{name}", "activity_type": kind, "symbol": name, "date": TODAY.isoformat(),
                                           "net_amount": amount})


@pytest.fixture
def after(desk):  # noqa: F811
    return After(desk[1])


def settle(db, broker, outcome="paid", cash="0", **more):
    more = {"effective_date": TODAY, "symbol": "SPY", **more}
    return holding_settlements.settle_holding(db, outcome=outcome, cash_received=Decimal(cash), actor="owner", reason="Company was bought",
                                              gateway=broker, **more)


def types(db):
    return {row.id: row.strategy_type for row in db.query(Strategy)}


def settled(db, broker):
    assert account(db).unexplained_residual is False
    return reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


@pytest.mark.parametrize("kind", ["MA", "REO", "VOF", None], ids=["a merger", "a reorganisation", "a tender", "without any record"])
def test_a_buyout_for_cash_waits_for_a_person_and_then_ends_the_trade_at_its_price(desk, after, kind):  # noqa: F811
    db, broker = desk
    after.gone()
    after.pays("1250.00", kind)
    halted(db, broker)
    review = recovery_status(db)["settlement_review"]
    assert review == {"gone": [{"symbol": "SPY", "shares": "10", "cash_reported": "1250.00" if kind else "0.00"}], "appeared": [],
                      "cash_unexplained": "0" if kind else review["cash_unexplained"]}
    assert Decimal(review["cash_unexplained"]) == (0 if kind else 1250)
    assert recovery_status(db)["split_review"] == []  # never offered as a split
    halted(db, broker)  # it stays, until a person says so
    settle(db, broker, cash="1250")
    assert settled(db, broker)
    lot = reconstruct_round_trips(db, account(db).id)["lots"][0]
    assert lot.closed and sum(item["quantity"] * item["price"] for item in lot.exits) - lot.cost == 250
    assert _strategy_lots(db, account(db).id, "SPY", types(db))["holdings"] == {"breakout": Decimal("0")}
    record = db.query(StockPaperLedgerEvent).filter_by(event_type="holding_settled").one().payload
    assert (record["actor"], record["reason"], record["cash_received"]) == ("owner", "Company was bought", "1250.00")
    assert db.query(StockPaperFill).count() == 1  # the recorded trades are as they were


def test_a_late_record_of_a_payment_already_settled_halts_again(desk, after):  # noqa: F811
    db, broker = desk
    after.gone()
    after.pays("1250.00")
    halted(db, broker)
    settle(db, broker, cash="1250")
    after.pays("0", None)
    broker.activities.append({"id": "late", "activity_type": "MA", "symbol": "SPY", "date": TODAY.isoformat(), "net_amount": "1250.00"})
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"  # never counted twice in silence


def test_worthless_shares_end_as_a_full_loss(desk, after):  # noqa: F811
    db, broker = desk
    after.gone()
    halted(db, broker)
    settle(db, broker, cash="0")
    assert settled(db, broker)
    lot = reconstruct_round_trips(db, account(db).id)["lots"][0]
    assert lot.closed and sum(item["quantity"] * item["price"] for item in lot.exits) == 0


@pytest.mark.parametrize("ratio,shares,cash", [(None, "10", "0"), (("1", "4"), "2", "60.00"), (("3", "2"), "15", "0")])
def test_a_renamed_or_exchanged_holding_goes_on_under_its_new_name(desk, after, ratio, shares, cash):  # noqa: F811
    db, broker = desk
    after.gone()
    cost = (Decimal("1000") - Decimal(cash)) / Decimal(shares)
    after.holds("NEW", shares, cost)
    after.pays(cash, "NC")
    halted(db, broker)
    assert recovery_status(db)["settlement_review"]["appeared"] == [{"symbol": "NEW", "shares": shares}]
    more = {"new_shares": Decimal(ratio[0]), "old_shares": Decimal(ratio[1])} if ratio else {}
    settle(db, broker, "became", cash, into_symbol="new", into_shares=Decimal(shares), **more)
    assert settled(db, broker)
    lots = _strategy_lots(db, account(db).id, "NEW", types(db))
    assert lots["holdings"] == {"breakout": Decimal(shares)} and lots["attributed"]
    lot = reconstruct_round_trips(db, account(db).id)["lots"][0]
    assert (lot.symbol, lot.remaining, lot.cost) == ("NEW", Decimal(shares), 1000 - Decimal(cash))
    shown = paper_overview(db)["positions"][0]
    assert (shown["symbol"], shown["attribution"]) == ("NEW", "attributed")
    account(db).status = "reconciled"
    rearm_broker_exits(db, broker)
    stop = [row for row in broker.sent if row["symbol"] == "NEW"]
    assert stop and Decimal(stop[0]["qty"]) == Decimal(shares)  # protected again, under the new name
    order = db.query(StockPaperOrder).filter_by(symbol="NEW").first()
    assert order.strategy_id == db.query(Strategy).one().id


def test_a_renamed_holding_that_then_splits_keeps_its_owner_and_cost(desk, after):  # noqa: F811
    db, broker = desk
    after.gone()
    after.holds("NEW", "10", "100")
    halted(db, broker)
    settle(db, broker, "became", into_symbol="NEW", into_shares=Decimal("10"), effective_date=TODAY - timedelta(days=2))
    after.holds("NEW", "20", "50")
    halted(db, broker)
    stock_splits.accept_split(db, symbol="NEW", broker_shares=Decimal("20"), actor="owner", reason="Two for one", gateway=broker,
                              new_shares=Decimal("2"), old_shares=Decimal("1"), ex_date=TODAY)
    assert settled(db, broker)
    lot = reconstruct_round_trips(db, account(db).id)["lots"][0]
    assert (lot.symbol, lot.remaining, lot.cost) == ("NEW", 20, 1000)


def test_a_spin_off_is_added_beside_the_holding(desk, after):  # noqa: F811
    db, broker = desk
    after.holds("SPY", "10", "90")
    after.holds("CHILD", "2", "50")
    halted(db, broker)
    review = recovery_status(db)["settlement_review"]
    assert review["gone"] == [] and review["appeared"] == [{"symbol": "CHILD", "shares": "2"}]
    settle(db, broker, "received", into_symbol="CHILD", into_shares=Decimal("2"), new_shares=Decimal("1"), old_shares=Decimal("5"))
    assert settled(db, broker)
    assert {row.symbol: row.quantity for row in db.query(StockPaperPosition)} == {"SPY": 10, "CHILD": 2}
    assert _strategy_lots(db, account(db).id, "SPY", types(db))["holdings"] == {"breakout": Decimal("10")}
    account(db).status = "reconciled"
    rearm_broker_exits(db, broker)
    assert {row["symbol"]: Decimal(row["qty"]) for row in broker.sent} == {"SPY": 10, "CHILD": 2}  # both have a stop


@pytest.mark.parametrize("what,words", [
    ("other cash", "received $1250.00"), ("unlikely cash", "not a likely payment"), ("cash missing", "not a likely payment"),
    ("other count", "added shares of NEW"), ("other ratio", "check the ratio"), ("still held", "no holding is gone"),
    ("nothing wrong", "no holding is gone"), ("other stock", "no added shares"), ("traded later", "still traded on or after"),
    ("future", "cannot be in the future"),
])
def test_what_does_not_explain_everything_is_refused(desk, after, what, words):  # noqa: F811
    db, broker = desk
    args = {"outcome": "paid", "cash": "1250"}
    if what != "nothing wrong":
        after.gone()
    else:
        after.holds("SPY", "10", "100")
    if what in {"other cash", "other count", "other ratio", "other stock", "traded later", "future"}:
        after.pays("1250.00", "MA")
    if what == "other cash":
        args["cash"] = "1300"
    elif what == "unlikely cash":
        db.add(MarketPrice(symbol="SPY", price_date=TODAY - timedelta(days=1), open=20, high=20, low=20, close=20, volume=1, source="test"))
        db.commit()
        after.pays("1250.00")
    elif what == "cash missing":
        after.pays("-200.00")
    elif what in {"other count", "other ratio", "other stock"}:
        after.holds("NEW", "12", "100")
        args |= {"outcome": "became", "into_symbol": "THIRD" if what == "other stock" else "NEW",
                 "into_shares": Decimal("10" if what == "other count" else "12")}
    elif what == "still held":
        after.holds("SPY", "4", "100")
    elif what == "traded later":
        args["effective_date"] = BOUGHT.date()
    elif what == "future":
        args["effective_date"] = TODAY + timedelta(days=2)
    reconcile_stock_paper_account(db, broker)
    with pytest.raises(StockPaperError, match=words.replace("$", r"\$").replace(".", r"\.")):
        settle(db, broker, **args)
    assert db.query(StockPaperLedgerEvent).filter_by(event_type="holding_settled").count() == 0
    assert (account(db).status == "halted") is (what != "nothing wrong")


def test_the_endpoint_is_for_admins():
    from app.core.security import required_role

    assert required_role("POST", "/stock-paper/recovery/settle-holding") == "admin"


@pytest.mark.parametrize("cash", ["1250.00", "0"])
def test_two_people_settling_at_once_record_it_once(desk, after, monkeypatch, cash):  # noqa: F811
    db, broker = desk
    after.gone()
    if cash != "0":
        after.pays(cash, "MA")
    halted(db, broker)
    assert "no holding is gone" in second_press(monkeypatch, lambda: settle(db, broker, cash=cash))
    assert db.query(StockPaperLedgerEvent).filter_by(event_type="holding_settled").count() == 1
    assert settled(db, broker)


def test_a_paid_out_or_renamed_holding_gives_its_learning_place_back(desk, after):  # noqa: F811
    db, broker = desk
    after.gone()
    after.holds("NEW", "10", "100")
    halted(db, broker)
    settle(db, broker, "became", into_symbol="NEW", into_shares=Decimal("10"))
    assert ledger._open_exploration_lots(db, account(db)) == 1
    after.held.clear()
    after.pays("900.00", "MA", name="NEW")
    halted(db, broker)
    settle(db, broker, cash="900", symbol="NEW")
    assert settled(db, broker) and ledger._open_exploration_lots(db, account(db)) == 0
    assert observed_paper_performance(db, account(db))["status"] == "provisional"


def test_shares_bought_before_a_rename_are_sold_first_by_their_own_owner(desk, after):  # noqa: F811
    db, broker = desk
    first = db.query(StockPaperOrder).one()
    first.source = "strategy_signal"  # ten shares of an ordinary strategy, not a learning trade
    other = Strategy(name="Learner", strategy_type="rsi", parameters={})
    db.add(other)
    db.commit()
    after.gone()
    after.holds("NEW", "10", "100")
    halted(db, broker)
    settle(db, broker, "became", into_symbol="NEW", into_shares=Decimal("10"))
    for n, (side, qty, owner, source) in enumerate((("buy", "5", other.id, ledger.EXPLORATION_SOURCE),
                                                    ("sell", "10", first.strategy_id, "strategy_signal"))):
        order = StockPaperOrder(account_id=account(db).id, client_order_id=f"n{n}", symbol="NEW", side=side, quantity=Decimal(qty),
                                status="filled", limit_price=Decimal("100"), strategy_id=owner, source=source, order_type="limit",
                                time_in_force="day", reserved_cash=Decimal("0"), raw_payload={})
        db.add(order)
        db.flush()
        db.add(StockPaperFill(account_id=account(db).id, order_id=order.id, broker_activity_id=f"n{n}", broker_order_id=f"n{n}",
                              symbol="NEW", side=side, quantity=Decimal(qty), price=Decimal("100"), fee=Decimal("0"), cost_known=True,
                              filled_at=NOW + timedelta(minutes=n), raw_payload={}))
    db.commit()
    assert ledger._open_exploration_lots(db, account(db)) == 1  # the learner's five are still held
