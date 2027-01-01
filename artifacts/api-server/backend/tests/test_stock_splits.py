"""Stock splits: known in time, no false sale, and a person can settle the new share count. Fake brokers only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.models  # noqa: F401  register all tables
from app.core.config import settings
from app.db.base import Base
from app.models import CorporateAction, Notification, RiskRule, Strategy
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition
from app.services import paper_trade_scorecard as scorecard, stock_paper_ledger as ledger, stock_splits
from app.services.alpaca_activity_v2 import VERSION, normalize
from app.services.entry_protections import load_entry_protections
from app.services.intraday_data import upsert_corporate_actions
from app.services.stock_exit_rearm import rearm_broker_exits
from app.services.stock_paper_autotrader import _protective_stop, _strategy_lots
from app.services.stock_paper_performance import observed_paper_performance
from app.services.stock_paper_ledger import (
    EXPLORATION_SOURCE, StockPaperError, initialize_stock_paper_account, reconcile_stock_paper_account,
)

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
NOW = datetime.now(UTC)
TODAY = NOW.astimezone(ET).date()
BOUGHT = datetime.combine(TODAY - timedelta(days=5), datetime.min.time(), tzinfo=ET) + timedelta(hours=11)


class Broker:
    """A whole paper account: one holding of SPY bought at 100, with its resting stop."""

    supports_bracket_orders = True

    def __init__(self):
        self.cash, self.qty, self.average, self.price = Decimal("10000"), Decimal("0"), Decimal("100"), Decimal("101")
        self.activities, self.order_rows, self.sent, self.cancelled = [], {}, [], []

    def account(self):
        equity = str(self.cash + self.qty * self.price)
        return {"id": "paper", "currency": "USD", "status": "ACTIVE", "cash": str(self.cash), "equity": equity,
                "buying_power": str(self.cash), "last_equity": equity}

    def positions(self):
        return [{"symbol": "SPY", "qty": str(self.qty), "qty_available": str(self.qty), "side": "long",
                 "avg_entry_price": str(self.average), "current_price": str(self.price),
                 "market_value": str(self.qty * self.price)}] if self.qty else []

    def orders(self, after=None):
        return [dict(row) for row in self.order_rows.values()]

    def fills(self, after=None):
        return [dict(row) for row in self.activities]

    def order_by_client_id(self, client_id):
        return next((dict(row) for row in self.order_rows.values() if row["client_order_id"] == client_id), None)

    def submit_order(self, payload):
        self.sent.append(payload)
        row = {**payload, "id": f"sent-{len(self.sent)}", "status": "new", "filled_qty": "0", "submitted_at": NOW.isoformat()}
        row.setdefault("order_class", "simple")
        if "take_profit" in payload:
            row["limit_price"] = payload["take_profit"]["limit_price"]
        self.order_rows[row["id"]] = row
        return dict(row)

    def cancel_order(self, broker_order_id):
        self.cancelled.append(broker_order_id)
        self.order_rows[broker_order_id]["status"] = "canceled"

    def trade(self, side, qty, price, at, name):
        qty, price = Decimal(qty), Decimal(price)
        sign = 1 if side == "buy" else -1
        self.cash -= sign * qty * price
        self.qty += sign * qty
        self.activities.append({"id": f"fill-{name}", "activity_type": "FILL", "transaction_time": at.astimezone(UTC).isoformat(),
                                "symbol": "SPY", "side": side, "qty": str(qty), "price": str(price), "order_id": name})
        self.order_rows[name] = {"id": name, "client_order_id": f"client-{name}", "symbol": "SPY", "side": side, "qty": str(qty),
                                 "filled_qty": str(qty), "filled_avg_price": str(price), "type": "limit", "limit_price": str(price),
                                 "time_in_force": "day", "status": "filled", "submitted_at": at.astimezone(UTC).isoformat(),
                                 "filled_at": at.astimezone(UTC).isoformat()}

    def split(self, new, old, *, applied, reported=False):
        factor = Decimal(new) / Decimal(old)
        self.price /= factor
        if applied:
            before, self.qty, self.average = self.qty, self.qty * factor, self.average / factor
            if reported:
                day = {"activity_type": "SPLIT", "symbol": "SPY", "date": TODAY.isoformat()}
                self.activities += [day | {"id": "split-out", "qty": str(-before)}, day | {"id": "split-in", "qty": str(self.qty)}]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "active_paper_broker", "alpaca_paper")
    monkeypatch.setattr(settings, "paper_broker_account_id", "")
    monkeypatch.setattr(settings, "paper_exit_rearm_enabled", True)
    monkeypatch.setattr(settings, "paper_exit_rearm_while_halted", True)
    engine = create_engine("sqlite:///" + str(tmp_path / "splits.sqlite"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        broker = Broker()
        initialize_stock_paper_account(db, broker, activity_contract=VERSION)
        strategy = Strategy(name="Breakout", strategy_type="breakout", parameters={})
        db.add_all([strategy, RiskRule(name="risk", value={"position_stop_loss_pct": 0.03, "position_take_profit_pct": 0.03})])
        db.commit()
        broker.trade("buy", "10", "100", BOUGHT, "entry")
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
        entry = db.query(StockPaperOrder).one()
        entry.strategy_id, entry.source = strategy.id, EXPLORATION_SOURCE  # as if the app had sent it
        db.commit()
        yield db, broker
    engine.dispose()


def listed(db, day=TODAY, new=2, old=1, symbol="SPY"):
    kind = "forward_split" if new > old else "reverse_split"
    upsert_corporate_actions(db, symbol, [{"type": kind, "symbol": symbol, "ex_date": day.isoformat(), "new_rate": new, "old_rate": old}])


def account(db):
    return db.query(StockPaperAccount).one()


def halted(db, broker):
    result = reconcile_stock_paper_account(db, broker)
    assert result["status"] == "halted" and account(db).unexplained_residual
    return result


def accept(db, broker, shares="20", **more):
    return stock_splits.accept_split(db, symbol="SPY", broker_shares=Decimal(shares), actor="owner", reason="Two for one split", gateway=broker, **more)


# ------------------------------------------------------------------ the list

def _answers(*pages):
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        page = pages[len(seen) - 1]
        return httpx.Response(page, json={}) if isinstance(page, int) else httpx.Response(200, json=page)

    return httpx.Client(base_url="https://data.test", transport=httpx.MockTransport(handler)), seen


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setattr(type(settings), "research_alpaca_credentials", lambda self: ("test", "test"))


def test_coming_splits_are_stored_from_every_page_and_the_owner_is_told_once(desk, keys):
    db, _broker = desk
    coming = TODAY + timedelta(days=9)
    row = {"id": "a", "symbol": "SPY", "cusip": "1", "old_rate": 1, "new_rate": 2, "ex_date": coming.isoformat(), "process_date": coming.isoformat()}
    other = {**row, "id": "b", "symbol": "QQQ", "old_rate": 50, "new_rate": 1}
    pages = ({"corporate_actions": {"forward_splits": [row]}, "next_page_token": "two"},
             {"corporate_actions": {"reverse_splits": [other]}, "next_page_token": None})
    client, seen = _answers(*pages)
    assert stock_splits.refresh_share_changes(db, ["QQQ"], client=client) == {"status": "complete", "symbols": 2, "listed": 2, "added": 2}
    assert seen[0]["symbols"] == "QQQ,SPY" and "dividend" not in seen[0]["types"].replace("stock_dividend", "")
    assert seen[1]["page_token"] == "two"
    assert stock_splits.refresh_share_changes(db, ["QQQ"], client=_answers(*pages)[0])["added"] == 0
    notices = db.query(Notification).filter_by(category="stock_split").all()
    assert [notice.title for notice in notices] == [f"SPY splits 2 for 1 on {coming.isoformat()}"]  # only the one held
    assert notices[0].severity == "warning"  # a critical one would stop trading


def test_a_failed_read_keeps_what_was_stored_and_fails_nothing_else(desk, keys):
    db, _broker = desk
    listed(db, TODAY + timedelta(days=3))
    for bad in (503, {"message": "no"}):
        assert stock_splits.refresh_share_changes(db, ["SPY"], client=_answers(bad)[0])["status"] == "unavailable"
    assert db.query(CorporateAction).count() == 1


def test_a_corrected_ratio_replaces_the_first_one(desk):
    db, _broker = desk
    listed(db, new=3, old=1)
    listed(db, new=3, old=2)
    assert stock_splits.known_splits(db, ["SPY"], TODAY, TODAY)["SPY"][0][1] == Decimal("1.5")


# ------------------------------------------------- dividends and listed events

@pytest.mark.parametrize("kind,day", [("cash_dividend", 0), ("cash_dividend", 5), ("forward_split", 5), ("forward_split", 0)])
def test_a_listed_event_alone_does_not_halt_the_account(desk, kind, day):
    db, broker = desk
    upsert_corporate_actions(db, "SPY", [{"type": kind, "ex_date": (TODAY + timedelta(days=day)).isoformat(), "cash": "1.5",
                                          "new_rate": 2, "old_rate": 1}])
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


def test_a_resting_exit_the_broker_repriced_for_a_dividend_does_not_halt(desk):
    db, broker = desk
    _rearm(db, broker, NOW)
    resting = broker.order_rows["sent-1"]
    assert resting["limit_price"] == "103.00"
    resting["limit_price"] = "102.25"
    for _ in range(2):
        assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    order = db.query(StockPaperOrder).filter_by(broker_order_id="sent-1").one()
    assert order.limit_price == Decimal("102.25")
    change = db.query(StockPaperLedgerEvent).filter_by(event_type="exit_leg_repriced").one().payload
    assert (change["before"], change["after"]) == ("103.00000000", "102.25")
    resting["side"] = "buy"  # anything else that changes still halts
    assert reconcile_stock_paper_account(db, broker)["status"] == "halted"


# ------------------------------------------------------- around the split's open

def _evening_before(day):
    last = day - timedelta(days=1)
    while stock_splits.session_bounds(last) is None:
        last -= timedelta(days=1)
    return stock_splits.session_bounds(last)[1] + timedelta(hours=2)


def _next_day():
    return stock_splits._next_session(TODAY)


def _rearm(db, broker, now):
    account(db).source_timestamp = now
    db.commit()
    return next(row for row in rearm_broker_exits(db, broker, now=now)["results"] if row["symbol"] == "SPY")


def test_the_old_stop_is_pulled_before_the_open_and_returns_at_half_the_price(desk):
    db, broker = desk
    day = _next_day()
    _rearm(db, broker, NOW)
    assert broker.sent[-1]["stop_loss"]["stop_price"] == "97.00"
    listed(db, day)
    pulled = _rearm(db, broker, _evening_before(day))
    assert broker.cancelled == ["sent-1"] and "splits on" in pulled["reason"]
    reconcile_stock_paper_account(db, broker)
    _rearm(db, broker, _evening_before(day) + timedelta(hours=1))
    assert len(broker.sent) == 1  # not put back while the market is closed

    broker.split(2, 1, applied=False)
    opened = stock_splits.session_bounds(day)[0] + timedelta(minutes=2)
    reconcile_stock_paper_account(db, broker)
    row = _rearm(db, broker, opened)
    assert row["split_adjusted_entry"] == "50" and broker.sent[-1]["stop_loss"]["stop_price"] == "48.50"
    notice = db.query(Notification).filter_by(category="stock_split").one()
    assert "did not apply the split of SPY" in notice.title and "not real" in notice.message


def test_a_split_that_did_not_happen_keeps_the_ordinary_stop(desk):
    db, broker = desk
    day = _next_day()
    listed(db, day)
    _rearm(db, broker, stock_splits.session_bounds(day)[0] + timedelta(minutes=2))
    assert broker.sent[-1]["stop_loss"]["stop_price"] == "97.00"


@pytest.mark.parametrize("new,old", [(2, 1), (1, 10)])
def test_the_apps_own_stop_follows_an_ignored_split(desk, monkeypatch, new, old):
    db, broker = desk
    broker.split(new, old, applied=False)
    reconcile_stock_paper_account(db, broker)
    tried = []
    monkeypatch.setattr("app.services.stock_paper_autotrader.reserve_stock_paper_order",
                        lambda *args, **values: tried.append(values) or (_ for _ in ()).throw(StockPaperError("stop here")))
    rules = {"position_stop_loss_pct": 0.03}
    stop = lambda price: _protective_stop(db, account(db), "SPY", price, rules, "today")  # noqa: E731
    if new > old:
        assert stop(broker.price)["status"] == "blocked"  # not listed: what happened before
    tried.clear()
    listed(db, new=new, old=old)
    assert stop(broker.price) is None and not tried
    fair = Decimal(100) * old / new
    db.query(StockPaperPosition).one().current_price = fair * Decimal("0.96")
    assert stop(fair * Decimal("0.96"))["status"] == "blocked" and len(tried) == 1  # a real 4% fall still sells


@pytest.mark.parametrize("days,blocked", [(0, True), (1, True), (3, False)])
def test_no_buys_around_a_split(desk, days, blocked):
    db, _broker = desk
    day = TODAY
    for _ in range(days):
        day = stock_splits._next_session(day)
    listed(db, day, symbol="QQQ")
    reason = stock_splits.buy_block(db, account(db).id, "QQQ", NOW)
    assert bool(reason) is blocked


def test_no_more_is_bought_while_the_broker_leaves_a_split_holding_unchanged(desk):
    db, _broker = desk
    listed(db, TODAY - timedelta(days=4))
    assert "left the shares held unchanged" in stock_splits.buy_block(db, account(db).id, "SPY", NOW)


# --------------------------------------------------------- a person settles it

@pytest.mark.parametrize("reported", [False, True])
def test_the_new_share_count_waits_for_a_person_and_is_then_settled(desk, reported):
    db, broker = desk
    listed(db)
    broker.split(2, 1, applied=True, reported=reported)
    halted(db, broker)
    halted(db, broker)  # does not clear by itself
    waiting = stock_splits.split_review(db, account(db))[0]
    assert (waiting["expected_shares"], waiting["broker_shares"], waiting["explained"]) == ("10", "20", True)
    status = accept(db, broker)
    assert status["account_status"] == "reconciled" and status["split_review"] == [] and not status["accounting_review_required"]
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    record = db.query(StockPaperLedgerEvent).filter_by(event_type="split_accepted").one().payload
    assert record["actor"] == "owner" and record["reason"] == "Two for one split" and record["ratio_from"] == "alpaca_list"
    assert record["activity_ids"] == (["split-out", "split-in"] if reported else [])
    fill = db.query(StockPaperFill).one()
    assert (fill.quantity, fill.price) == (10, 100)  # the broker's record is never altered
    with pytest.raises(StockPaperError, match="nothing is waiting"):
        accept(db, broker)


def test_an_activity_posted_after_the_acceptance_changes_nothing(desk):
    db, broker = desk
    listed(db)
    broker.split(2, 1, applied=True)
    halted(db, broker)
    accept(db, broker)
    broker.activities.append({"id": "late", "activity_type": "SPLIT", "symbol": "SPY", "qty": "10", "date": TODAY.isoformat()})
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


@pytest.mark.parametrize("what", ["wrong_ratio", "count_moved", "cash", "no_list", "future_day"])
def test_what_a_split_does_not_explain_is_refused(desk, what):
    db, broker = desk
    if what != "no_list":
        listed(db)
    broker.split(2, 1, applied=True)
    shares, more, message = "20", {}, ""
    if what == "wrong_ratio":
        broker.qty = Decimal("21")
        shares, message = "21", "10 shares would become 20, not 21"
    elif what == "count_moved":
        shares, message = "30", "now shows 20 shares"
    elif what == "cash":
        broker.cash -= 5
        message = "cash does not match either"
    elif what == "no_list":
        message = "enter the ratio and the day"
    else:
        more, message = {"new_shares": Decimal(2), "old_shares": Decimal(1), "ex_date": TODAY + timedelta(days=1)}, "cannot be in the future"
    halted(db, broker)
    with pytest.raises(StockPaperError, match=message):
        accept(db, broker, shares, **more)
    assert account(db).status == "halted" and not db.query(StockPaperLedgerEvent).filter_by(event_type="split_accepted").count()


def test_a_person_can_enter_the_ratio_of_a_split_the_list_does_not_have(desk):
    db, broker = desk
    broker.split(3, 2, applied=True)
    halted(db, broker)
    status = accept(db, broker, "15", new_shares=Decimal(3), old_shares=Decimal(2), ex_date=TODAY)
    assert status["account_status"] == "reconciled"
    assert db.query(StockPaperLedgerEvent).filter_by(event_type="split_accepted").one().payload["ratio_from"] == "person"


def test_a_reverse_split_rounded_down_to_whole_shares_is_named_as_such(desk):
    db, broker = desk
    listed(db, new=1, old=3)
    broker.split(1, 3, applied=True)
    broker.qty = Decimal("3")
    halted(db, broker)
    assert accept(db, broker, "3")["account_status"] == "reconciled"
    assert db.query(StockPaperLedgerEvent).filter_by(event_type="split_accepted").one().payload["part_share_lost"] == "0.333333333"


def test_a_sale_after_the_split_and_before_the_acceptance_is_counted_once(desk):
    db, broker = desk
    listed(db)
    broker.split(2, 1, applied=True)
    broker.trade("sell", "4", "50", NOW, "sale")
    halted(db, broker)
    assert accept(db, broker, "16")["account_status"] == "reconciled"
    from app.services.paper_trade_scorecard import reconstruct_round_trips

    lot, = reconstruct_round_trips(db, account(db).id)["lots"]
    assert (lot.quantity, lot.remaining, lot.entry_price) == (20, 16, 50)


def test_lots_profit_and_stops_use_the_new_shares_after_the_acceptance(desk):
    db, broker = desk
    listed(db)
    broker.split(2, 1, applied=True)
    halted(db, broker)
    accept(db, broker)
    types = {row.id: row.strategy_type for row in db.query(Strategy).all()}
    assert _strategy_lots(db, account(db).id, "SPY", types)["holdings"] == {"breakout": 20}
    _rearm(db, broker, stock_splits.session_bounds(_next_day())[0] + timedelta(minutes=30))  # trading at the new price
    assert broker.sent[-1]["qty"] == "20" and broker.sent[-1]["stop_loss"]["stop_price"] == "48.50"
    broker.trade("sell", "20", "51", NOW, "exit")
    for row in broker.order_rows.values():
        if row["status"] == "new":
            row["status"] = "canceled"
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    from app.services.paper_trade_scorecard import reconstruct_round_trips

    rebuilt = reconstruct_round_trips(db, account(db).id)
    lot, = rebuilt["lots"]
    assert lot.closed and not rebuilt["unmatched_exits"]
    assert sum(item["quantity"] * item["price"] for item in lot.exits) - lot.cost == 20  # 20 x 51 - 10 x 100


def test_rounding_leaves_no_crumb_and_closed_trades_keep_their_numbers(desk):
    db, _broker = desk
    day = lambda n: datetime.combine(TODAY - timedelta(days=n), datetime.min.time(), tzinfo=UTC)  # noqa: E731
    fill = lambda side, qty, price, n: StockPaperFill(symbol="SPY", side=side, quantity=Decimal(qty), price=Decimal(price), filled_at=day(n))  # noqa: E731
    fills = [fill("buy", "5", "90", 30), fill("sell", "5", "95", 29), fill("buy", "1", "100", 9), fill("buy", "1", "100", 8),
             fill("buy", "1", "100", 7), fill("sell", "1", "99", 6)]
    db.add(StockPaperLedgerEvent(account_id=account(db).id, event_type="split_accepted", status="recorded", payload={
        "symbol": "SPY", "shares_before": "2", "shares_after": "0.666666667", "effective_at": day(1).isoformat(), "ex_date": "2020-01-01"}))
    db.commit()
    out = stock_splits.in_todays_shares(db, account(db).id, fills)
    assert out[:2] == fills[:2]
    assert sum(row.quantity if row.side == "buy" else -row.quantity for row in out[2:]) == Decimal("0.666666667")
    assert sum(row.quantity * row.price for row in out[2:5]).quantize(Decimal("0.0001")) == 300


def test_the_endpoint_is_for_admins():
    from app.core.security import required_role

    assert required_role("POST", "/stock-paper/recovery/accept-split") == "admin"


def test_a_stock_dividend_adds_its_rate_to_the_shares_held(desk):
    db, broker = desk
    upsert_corporate_actions(db, "SPY", [{"type": "stock_dividend", "symbol": "SPY", "ex_date": TODAY.isoformat(), "rate": 0.05}])
    assert [row[1] for row in stock_splits.known_splits(db, ["SPY"], TODAY, TODAY)["SPY"]] == [Decimal("1.05")]
    broker.split("1.05", "1", applied=True)
    halted(db, broker)
    assert accept(db, broker, "10.5")["account_status"] == "reconciled"


def test_cash_for_a_part_share_does_not_keep_the_split_from_being_accepted(desk):
    db, broker = desk
    listed(db, new=1, old=3)
    broker.split("1", "3", applied=True)
    part, broker.qty = broker.qty - 3, Decimal("3")
    paid = (part * broker.price).quantize(Decimal("0.01"))
    broker.cash += paid
    broker.activities.append({"id": "part-share", "activity_type": "CIL", "date": TODAY.isoformat(), "symbol": "SPY", "net_amount": str(paid)})
    halted(db, broker)
    assert accept(db, broker, "3")["account_status"] == "reconciled"


def test_every_cash_record_alpaca_lists_is_counted_and_an_unknown_one_still_is_not():
    for kind in ("CIL", "CGD", "DIVCGL", "DIVCGS", "DIVROC", "DIVFEE", "DIVFT", "DIVTW", "DIVTXEX", "DIVWH", "WH", "INTNRA", "INTTW"):
        assert normalize({"id": "a", "activity_type": kind, "date": "2027-01-04", "net_amount": "-1.25"})["gross_cash_delta"] == "-1.25"
    with pytest.raises(ValueError):
        normalize({"id": "a", "activity_type": "OPASN", "date": "2027-01-04", "net_amount": "0"})


# ------------------------------------------- what else reads the old trades

def _accepted(db, broker, new=2, old=1):
    listed(db, new=new, old=old)
    broker.split(new, old, applied=True)
    halted(db, broker)
    accept(db, broker, shares=str(int(broker.qty)))
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


def _sold_all(db, broker, price):
    broker.trade("sell", broker.qty, price, NOW - timedelta(seconds=5), "out")
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"
    db.query(StockPaperOrder).filter_by(broker_order_id="out").one().strategy_id = db.query(Strategy).one().id
    db.commit()


def second_press(monkeypatch, press):
    """``press`` again by somebody else, whose own account check came before the first was recorded and who gets the lock right after."""
    real, calls, answer = ledger.reconcile_stock_paper_account, [], []

    def check(db, gateway=None):
        calls.append(1)
        if len(calls) == 2:  # the first press is recorded and about to check again
            try:
                press()
                answer.append("accepted")
            except StockPaperError as exc:
                answer.append(str(exc))
        elif len(calls) == 3:
            return None
        return real(db, gateway)

    monkeypatch.setattr(ledger, "reconcile_stock_paper_account", check)
    press()
    monkeypatch.setattr(ledger, "reconcile_stock_paper_account", real)
    return answer[0]


@pytest.mark.parametrize("typed", [{}, {"new_shares": Decimal(2), "old_shares": Decimal(1), "ex_date": TODAY}], ids=["listed", "typed"])
def test_two_people_accepting_a_split_at_once_record_it_once(desk, monkeypatch, typed):
    db, broker = desk
    if not typed:
        listed(db)
    broker.split(2, 1, applied=True)
    halted(db, broker)
    assert "nothing is waiting" in second_press(monkeypatch, lambda: accept(db, broker, **typed))
    assert db.query(StockPaperLedgerEvent).filter_by(event_type=stock_splits.ACCEPTED).count() == 1
    assert reconcile_stock_paper_account(db, broker)["status"] == "reconciled"


def test_an_accepted_split_leaves_the_owner_of_the_shares_known(desk):
    """Counted in old shares, the owner was unknown, and that refuses every buy of a proven strategy."""
    db, broker = desk
    _accepted(db, broker)
    held = db.query(StockPaperPosition).all()
    assert ledger._strategy_owned_position_counts(db, account(db), held) == {str(db.query(Strategy).one().id): 1}


@pytest.mark.parametrize("new, old", [(2, 1), (1, 5)])
def test_a_split_is_neither_a_loss_nor_an_open_learning_trade_afterwards(desk, new, old):
    db, broker = desk
    _accepted(db, broker, new, old)
    assert ledger._open_exploration_lots(db, account(db)) == 1
    _sold_all(db, broker, broker.price)  # bought at 100, sold at the same as 101
    strategy = db.query(Strategy).one()
    seen = load_entry_protections(db, account(db), now=datetime.now(UTC), rules={}, type_by_id={strategy.id: strategy.strategy_type})
    assert [round(float(trade.net_pnl), 2) for trade in seen.trades] == [10]
    assert ledger._open_exploration_lots(db, account(db)) == 0


def test_the_planned_stop_follows_the_split(desk):
    db, broker = desk
    entry = db.query(StockPaperOrder).one()
    entry.stop_price, entry.take_profit_price = Decimal("97"), Decimal("103")
    db.commit()
    _accepted(db, broker)
    strategies = {row.id: row for row in db.query(Strategy)}
    (lot,) = scorecard.reconstruct_round_trips(db, account(db).id)["lots"]
    row = scorecard._open_row(lot, strategies, {})
    assert (row["entry_price"], row["stop_price"], row["take_profit_price"]) == (50, 48.5, 51.5)
    _sold_all(db, broker, "50.50")
    (lot,) = scorecard.reconstruct_round_trips(db, account(db).id)["lots"]
    trade = scorecard._trade_row(lot, strategies, scorecard._EquityCurve([]), None)
    assert trade["stop_fraction"] == pytest.approx(0.03) and trade["stop_price"] == 48.5


def test_the_observed_gain_is_still_shown_after_a_split(desk):
    db, broker = desk
    assert observed_paper_performance(db, account(db))["status"] == "provisional"
    _accepted(db, broker)
    assert observed_paper_performance(db, account(db))["status"] == "provisional"


def test_an_owner_who_sold_everything_keeps_no_crumb_after_an_uneven_split(desk):
    """Rounded one by one, 0.000000001 share stayed with a strategy that held nothing, and it still counted as an owner."""
    db, broker = desk
    other = Strategy(name="Other", strategy_type="rsi", parameters={})
    db.add(other)
    db.commit()
    first = db.query(Strategy).filter_by(name="Breakout").one().id
    for name, side, qty, owner in (("more", "buy", "2", first), ("theirs", "buy", "12", other.id),
                                   ("part", "sell", "7", other.id),
                                   ("out1", "sell", "7.2", first), ("out2", "sell", "4.8", first)):
        broker.trade(side, qty, "100", BOUGHT + timedelta(minutes=len(broker.activities)), name)
        reconcile_stock_paper_account(db, broker)
        db.query(StockPaperOrder).filter_by(broker_order_id=name).one().strategy_id = owner
        db.commit()
    listed(db, new=1, old=3)
    broker.split(1, 3, applied=True)
    broker.qty = broker.qty.quantize(Decimal("0.000000001"))  # 1.666666667
    halted(db, broker)
    accept(db, broker, shares=str(broker.qty))
    held = db.query(StockPaperPosition).all()
    assert ledger._strategy_owned_position_counts(db, account(db), held) == {str(other.id): 1}
