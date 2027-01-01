"""The crisis scenarios' own contract: fixed rules, invented prices, a broker that misbehaves as scripted, marks that can fail.

No scenario that exposes a known app fault is asserted here: fixing the app
must not break these tests. The findings are in ``reports/crisis-scenarios-20261230.md``.
"""
from __future__ import annotations

import copy
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.config import settings
from app.services.market_simulator import crisis
from app.services.market_simulator.asof import AsOfStore
from app.services.market_simulator.broker import ExecutionAssumptions
from app.services.market_simulator.clock import SimClock
from app.services.market_simulator.crisis_breaks import BREAKS
from app.services.market_simulator.crisis_broker import BrokerFaults, CrisisBroker
from app.services.market_simulator.crisis_market import FaultyView, after_event, at, make_market
from app.services.market_simulator.engine import SimulationError
from app.services.stock_paper_ledger import StockPaperUnavailable

RULES = crisis.load_rules()
SHOCK = date.fromisoformat(RULES["calendar"]["shock_session"])
PERFECT = ExecutionAssumptions(0, 0, 0, 0, 0, 0, 0, 0, 1, 1)


@pytest.fixture(scope="module")
def slide():
    return make_market(RULES["scenarios"]["crash_10"], 1, RULES)


def _broker(dataset, clock="10:00", **faults):
    now = SimClock(at(SHOCK, clock))
    return CrisisBroker(AsOfStore(dataset, now), now, cash=Decimal("100000"), seed=1, assumptions=PERFECT,
                        faults=BrokerFaults(**faults))


def _move(broker, clock):
    broker.clock.advance_to(at(SHOCK, clock))
    broker.advance()


def _entry(broker, symbol="AAPL", qty="10", stop=0.95):
    price = broker.store.price(symbol, broker.clock.now)
    return broker.submit_order({
        "client_order_id": f"entry-{symbol}", "symbol": symbol, "side": "buy", "qty": qty, "type": "limit",
        "limit_price": f"{price * 1.05:.2f}", "time_in_force": "gtc", "order_class": "oto",
        "stop_loss": {"stop_price": f"{price * stop:.2f}"}})


# ------------------------------------------------------------------ the list


def test_the_scenario_list_is_fixed(monkeypatch, tmp_path):
    changed = tmp_path / "rules.json"
    changed.write_bytes(crisis.RULES_FILE.read_bytes().replace(b'"unprotected_minutes": 15', b'"unprotected_minutes": 60'))
    monkeypatch.setattr(crisis, "RULES_FILE", changed)
    with pytest.raises(SimulationError, match="changed after it was fixed"):
        crisis.load_rules()


def test_every_mark_is_defined_and_has_a_break_that_must_trip_it():
    used = {mark for spec in RULES["scenarios"].values() for mark in [*RULES["always"], *spec.get("marks", ())]}
    assert used == set(RULES["marks"])
    assert {item.mark for item in BREAKS.values()} == used
    assert all(item.scenario in RULES["scenarios"] for item in BREAKS.values())


# ---------------------------------------------------------------- the market


def test_prices_come_from_the_seed_alone_and_the_crash_is_the_scripted_size(slide):
    again = make_market(RULES["scenarios"]["crash_10"], 1, RULES)
    other = make_market(RULES["scenarios"]["crash_10"], 2, RULES)
    assert slide.synthetic
    for symbol, frame in slide.daily.items():
        assert frame.equals(again.daily[symbol]) and not frame.equals(other.daily[symbol])
    day = slide.daily["SPY"].loc[SHOCK]
    assert day["close"] / day["open"] - 1 == pytest.approx(-0.10, abs=0.02)
    bars = slide.intraday["SPY"]
    bars = bars[[stamp.date() == SHOCK for stamp in bars.index]]
    assert (len(bars), bars["close"].iloc[-1], bars["low"].min()) == (78, day["close"], day["low"])


@pytest.mark.parametrize("fault, wrong", [
    ({"kind": "print", "factor": 0.7, "times": ["10:55"]}, 0.7),
    ({"kind": "split", "factor": 0.5}, 0.5),
    ({"kind": "stale", "from": "10:30", "to": "16:00"}, None),
    ({"kind": "missing", "from": "10:30", "to": "11:30"}, None),
])
def test_a_feed_fault_reaches_only_its_symbols_and_never_the_broker(slide, fault, wrong):
    clock = SimClock(at(SHOCK, "11:10"))
    store = AsOfStore(slide, clock)
    view = FaultyView(store, fault, ("AAPL",), SHOCK)
    window = at(SHOCK, "10:56"), at(SHOCK, "10:58"), clock.now
    true, told = store.minute_prices("AAPL", *window), view.minute_prices("AAPL", *window)
    assert true and view.minute_prices("MSFT", *window) == store.minute_prices("MSFT", *window)
    if fault["kind"] == "missing":
        assert told == []
    elif fault["kind"] == "stale":
        assert {price for _minute, price in told} == {store.price("AAPL", at(SHOCK, "10:30"))}
    else:
        assert [price for _minute, price in told] == pytest.approx([price * wrong for _minute, price in true])


# ---------------------------------------------------------------- the broker


def test_a_resting_stop_works_through_an_outage(slide):
    broker = _broker(slide, outage=(at(SHOCK, "10:45"), at(SHOCK, "13:00")))
    _entry(broker)
    _move(broker, "10:20")
    assert broker.holdings == {"AAPL": Decimal("10")} and broker.protected("AAPL") == 10
    _move(broker, "12:55")
    for ask in (broker.account, broker.positions, broker.orders, broker.fills):
        with pytest.raises(StockPaperUnavailable):
            ask()
    assert broker.holdings == {}  # sold by the stop while nobody could ask
    _move(broker, "13:00")
    assert [row["side"] for row in broker.fills()] == ["buy", "sell"]


def test_a_lost_reply_leaves_either_a_live_order_or_none(slide):
    broker = _broker(slide, lost_replies=(at(SHOCK, "09:30"), at(SHOCK, "16:00")))
    kinds = set()
    for number in range(12):
        name = f"order-{number}"
        try:
            broker.submit_order({"client_order_id": name, "symbol": "KO", "side": "buy", "qty": "1", "type": "limit",
                                 "limit_price": "1", "time_in_force": "day"})
            kinds.add("answered")
        except StockPaperUnavailable:
            kinds.add(broker.lost[-1]["what"])
            assert (broker.order_by_client_id(name) is None) == (broker.lost[-1]["what"] == "never arrived")
    assert kinds == {"answered", "accepted", "never arrived"}


def test_cancelling_a_part_filled_entry_drops_its_held_stop_and_an_oco_replaces_it(slide):
    broker = _broker(slide, largest_part=Decimal("0.4"))
    entry = _entry(broker)
    _move(broker, "10:05")
    order = broker.order_book[entry["id"]]
    held = broker.holdings["AAPL"]
    assert (order.status, 0 < held < 10, broker.protected("AAPL")) == ("partially_filled", True, 0)
    broker.cancel_order(order.id)
    assert {broker.order_book[leg].status for leg in order.legs} == {"canceled"}
    price = broker.store.price("AAPL", broker.clock.now)
    broker.submit_order({"client_order_id": "again", "symbol": "AAPL", "side": "sell", "qty": str(held), "type": "limit",
                         "time_in_force": "gtc", "order_class": "oco", "take_profit": {"limit_price": f"{price * 1.2:.2f}"},
                         "stop_loss": {"stop_price": f"{price * 0.97:.2f}"}})
    assert broker.protected("AAPL") == held
    assert broker.positions()[0]["qty_available"] == "0"  # one share count for the pair
    _move(broker, "13:55")
    assert broker.holdings == {}
    assert broker.drop_stops() == 0


def test_a_cancelled_order_can_still_fill_until_the_cancellation_ends(slide):
    """Alpaca answers a cancel with "pending_cancel" first; the order is still working then."""
    broker = _broker(slide, cancel_delay=timedelta(minutes=6))
    stopped = _entry(broker)
    _move(broker, "10:20")
    stop = broker.order_by_client_id(stopped["client_order_id"])["legs"][0]
    _move(broker, "10:55")
    broker.cancel_order(stop["id"])
    assert broker.order_book[stop["id"]].status == "pending_cancel" and broker.protected("AAPL") == 10
    with pytest.raises(StockPaperUnavailable, match="not cancelable"):
        broker.cancel_order(stop["id"])
    low = broker.store.price("AAPL", broker.clock.now)
    broker.order_book[stop["id"]].stop_price = f"{low * 1.01:.2f}"  # the price is through it before the cancel ends
    _move(broker, "11:00")
    assert broker.filled_while_ending == 1 and not broker.holdings
    assert broker.order_book[stop["id"]].status == "filled"

    broker = _broker(slide, cancel_delay=timedelta(minutes=6))
    _entry(broker)
    _move(broker, "10:20")
    broker.cancel_order(stop["id"])
    _move(broker, "10:25")
    assert broker.protected("AAPL") == 10
    _move(broker, "10:27")
    assert broker.protected("AAPL") == 0 and broker.holdings == {"AAPL": Decimal("10")}


def test_an_order_against_an_open_one_is_refused(slide):
    """Alpaca: "potential wash trade detected". A purchase beside a resting stop never reaches the market."""
    broker = _broker(slide)
    _entry(broker)
    _move(broker, "10:20")
    with pytest.raises(StockPaperUnavailable, match="opposite side order exists"):
        broker.submit_order({"client_order_id": "more", "symbol": "AAPL", "side": "buy", "qty": "1", "type": "limit",
                             "limit_price": "1", "time_in_force": "day"})
    assert broker.holdings == {"AAPL": Decimal("10")} and broker.protected("AAPL") == 10


def test_fills_post_late_cash_is_in_cents_and_stream_labels_vanish_with_the_stream(slide, monkeypatch):
    monkeypatch.setattr(settings, "alpaca_activity_sse_enabled", True)  # as in production
    broker = _broker(slide, activity_delay=timedelta(minutes=20), stream_down=((at(SHOCK, "10:30"), at(SHOCK, "10:35")),))
    _entry(broker, qty="7")
    _move(broker, "10:10")
    assert broker.unposted() == 1 and broker.fills() == []
    cash = Decimal(broker.account()["cash"])
    assert cash == cash.quantize(Decimal("0.01"))
    _move(broker, "10:28")
    labelled = broker.fills()
    _move(broker, "10:31")
    bare = broker.fills()
    assert [row["id"] for row in labelled] == [row["id"] for row in bare]
    assert set(labelled[0]) > set(bare[0])  # the app's own merge adds the stream's fields


# ------------------------------------------------------------- a whole run


@pytest.fixture
def short_rules(monkeypatch):
    rules = copy.deepcopy(RULES)
    rules["calendar"]["last_session"] = rules["calendar"]["shock_session"]
    monkeypatch.setattr(crisis, "load_rules", lambda: rules)
    return rules


def test_a_halted_stock_trades_nothing_until_it_reopens_lower(slide):
    spec = RULES["scenarios"]["halted_for_an_hour"]
    calm = make_market(spec, 1, RULES)
    broker = _broker(after_event(calm, spec, ("AAPL",), SHOCK), halted=(at(SHOCK, "10:30"), at(SHOCK, "11:30")),
                     halted_symbols=("AAPL",))
    before = broker.store.price("AAPL", broker.clock.now)
    _entry(broker)
    _move(broker, "10:25")
    assert broker.holdings == {"AAPL": Decimal("10")}
    _move(broker, "11:25")
    assert broker.holdings == {"AAPL": Decimal("10")}
    _move(broker, "11:40")
    assert not broker.holdings
    assert Decimal(broker.activity[-1]["price"]) < Decimal(str(before)) * Decimal("0.88")  # the 5% stop cannot fill at 5%


def test_the_paper_broker_pays_a_dividend_and_ignores_a_split(slide):
    broker = _broker(slide)
    _entry(broker)
    _move(broker, "10:30")
    shares, cash, stops = dict(broker.holdings), Decimal(broker.account()["cash"]), len(broker.orders())
    assert broker.corporate_action({"kind": "split_not_applied"}, ("AAPL", "KO"), "2023-03-15") == 1
    assert (broker.holdings, Decimal(broker.account()["cash"]), len(broker.orders())) == (shares, cash, stops)
    price = Decimal(str(broker.store.price("AAPL", broker.clock.now)))
    assert broker.corporate_action({"kind": "dividend", "size": 0.01}, ("AAPL", "KO"), "2023-03-15") == 1
    (paid,) = [row for row in broker._activity_pages({}) if row["activity_type"] == "DIV"]
    assert Decimal(paid["net_amount"]) == (price / 10).quantize(Decimal("0.01")) == Decimal(broker.account()["cash"]) - cash


def test_a_refusing_broker_and_a_wrong_clock(slide):
    broker = _broker(slide, refuses=(at(SHOCK, "10:00"), at(SHOCK, "10:10")), clock_error=timedelta(minutes=10))
    with pytest.raises(StockPaperUnavailable, match="refuses every order"):
        _entry(broker)
    assert broker.refused == 1 and not broker.orders()
    _move(broker, "10:15")
    order = _entry(broker)
    assert order["submitted_at"] == at(SHOCK, "10:25").isoformat()


def test_a_half_day_has_no_prices_after_it_closes():
    spec = RULES["scenarios"]["half_day_crash"]
    rules = {**RULES, "calendar": RULES["calendar"] | spec["calendar"]}
    bars = make_market(spec, 1, rules).intraday["AAPL"]
    day = bars[[stamp.date() == date(2023, 7, 3) for stamp in bars.index]]
    assert len(day) == 42 and day.index[-1] == at(date(2023, 7, 3), "12:55")


def test_an_outage_in_a_crash_halts_and_clears(short_rules):
    result = crisis.run_scenario("outage_in_crash", 1)
    assert result["exercised"] and set(result["marks"].values()) == {"pass"}
    assert [item["causes"] for item in result["halts"]] == [["broker outage"]]
    assert result["described"]["stop_fills_on_shock_day"] > 0


def test_a_bot_that_never_resumes_fails(short_rules):
    result = crisis.run_scenario("outage_in_crash", 1, BREAKS["resume-off"])
    assert {mark for mark, verdict in result["marks"].items() if verdict == "fail"} == {"halt_clears", "recovers"}


def test_a_wrong_price_for_a_holding_sells_nothing(short_rules):
    name = "wrong_price_after_an_outage"
    market = make_market(RULES["scenarios"][name], 1, short_rules)
    run = crisis._one(short_rules, name, 1, market, ("AAPL", "JPM", "MSFT"))
    assert run.notes.counts["below_a_missing_stop"] > 0 and run.notes.counts["stops_put_back"] > 0
    assert run.notes.counts["bare_shares_sold"] == 0
