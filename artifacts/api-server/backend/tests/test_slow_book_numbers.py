"""The slow book's sizes, figures and verdicts where deliberate mistakes went unnoticed (1 January)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models import AuditLog, MarketPrice, Strategy
from app.models.stock_paper import StockPaperEquitySnapshot, StockPaperPosition
from app.services import target_weight_book as twb
from app.services.audit import write_audit_log
from tests.test_target_weight_book import (REBALANCE_NOW, Gateway, Recorder, _account, _arm, _bar, _complete_cycle,  # noqa: F401
                                           _fill, _pnl_row, _rebalance_row, db)

UTC = timezone.utc
OPEN, CLOSE = datetime(2026, 11, 10, 14, 30, tzinfo=UTC), datetime(2026, 11, 10, 21, 0, tzinfo=UTC)


def _sleeve(session, name, fraction, weights, status=twb.SLEEVE_ACTIVE):
    row = Strategy(name=name, strategy_type=f"test_{name}", is_active=True, current_status=status,
                   parameters={"sleeve_cadence": "monthly", "capital_fraction": fraction, "target_weights": weights})
    session.add(row)
    session.commit()
    return row


def _held(session, account, symbol, quantity, price):
    session.add(StockPaperPosition(account_id=account.id, symbol=symbol, quantity=D(quantity), current_price=D(price),
                                   market_value=D(quantity) * D(price), observed_at=REBALANCE_NOW, raw_payload={}))
    session.commit()


# ---------------------------------------------------------------- who gets how much

def _shares(session):
    active, shadow = twb.sleeve_allocations(session)
    return {row["id"]: row["share"] for row in active}, [row["id"] for row in shadow]


def test_only_running_sleeves_get_money_and_the_passive_arm_gets_the_rest(db):  # noqa: F811
    arm = _arm(db)
    gold = _sleeve(db, "gold", 0.3, {"GLD": 1})
    off = [_sleeve(db, "paused", 0.2, {"TLT": 1}, status="paused"), _sleeve(db, "nothing", 0, {"TLT": 1}),
           _sleeve(db, "empty", 0.2, {}), _sleeve(db, "index", 0.2, {"SPY": 1})]
    assert _shares(db) == ({gold.id: D("0.3"), arm.id: D("0.7")}, [row.id for row in off])
    rest = _sleeve(db, "rest", 0.7, {"TLT": 1})                  # together exactly everything: allowed
    over = _sleeve(db, "over", 0.1, {"TLT": 1})                  # more than everything: refused
    assert _shares(db) == ({gold.id: D("0.3"), rest.id: D("0.7"), arm.id: D("0")}, [row.id for row in (*off, over)])
    arm.current_status = "paused"
    db.commit()
    assert arm.id not in _shares(db)[0]


def test_a_sleeves_weights_add_up_to_one_without_index_funds_or_negative_ones(db):  # noqa: F811
    row = _sleeve(db, "mix", 0.3, {"gld": 3, "TLT": 1, "SPY": 4, "IEF": -2, "": 1, "SHY": 0})
    assert twb.sleeve_weights(row) == {"GLD": D("0.75"), "TLT": D("0.25")}
    assert twb.book_symbols(db) == {"VOO", "SGOV", "GLD", "TLT"}


@pytest.mark.parametrize("buffer, exposure, ceiling", [(0.02, 1.0, "98000"), (0.02, 0.5, "50000"), (0.0, 1.0, "100000")])
def test_the_book_keeps_the_cash_buffer_and_the_exposure_limit(db, buffer, exposure, ceiling):  # noqa: F811
    account = _account(db)
    _held(db, account, "VOO", "10", "490")        # the book's own holding is not taken off its money
    _held(db, account, "AAPL", "20", "200")
    with patch.object(settings, "target_weight_cash_buffer", buffer), \
            patch.object(twb, "_active_rules", lambda _db: {"max_total_exposure": exposure}):
        plan = twb.capital_plan(db, account, {"VOO", "SGOV"}, {"VOO": D("500")})
        unpriced = twb.capital_plan(db, account, {"VOO", "SGOV"}, {})
    assert (plan["ceiling"], plan["book_value"], plan["slot_value"]) == (D(ceiling), D("5000"), D("4000"))
    assert plan["book_capital"] == D(ceiling) - 4000 - 10000     # other holdings, and the reserve for the other strategies
    assert unpriced["book_value"] == D("4900")


def test_a_tranche_gets_no_more_than_the_other_tranches_leave(db):  # noqa: F811
    account = _account(db)
    arm = _arm(db)
    _bar(db, "VOO", "500")
    _bar(db, "SGOV", "100")
    _rebalance_row(db, cycle="2026-11", tranche=1, executed_on="2026-11-03", sleeves={str(arm.id): {"SGOV": "800"}})
    _rebalance_row(db, cycle="2026-10", tranche=2, executed_on="2026-10-13", sleeves={str(arm.id): {"SGOV": "50"}})
    _held(db, account, "SGOV", "850", "100")
    twb.run_rebalance(db, now=REBALANCE_NOW, executor=Recorder(), gateway=Gateway())
    plan = twb.tranche_rows(db)[-1].payload
    # $90,000 for the book, $80,000 in tranche 1: $10,000 is left, less than a quarter. Its own old $5,000 is not "other".
    assert (D(plan["other_tranches_value"]), D(plan["tranche_capital"])) == (D("80000"), D("10000"))
    assert plan["funding"] is False                              # it held something before
    assert plan["paper_only"] is True


# ---------------------------------------------------------------- when it may trade

@pytest.mark.parametrize("now, runs", [
    (OPEN + twb.OPEN_BUFFER - timedelta(seconds=1), False), (OPEN + twb.OPEN_BUFFER, True),
    (CLOSE - twb.CLOSE_BUFFER, True), (CLOSE - twb.CLOSE_BUFFER + timedelta(seconds=1), False),
    (OPEN, False), (CLOSE, False), (CLOSE + timedelta(minutes=1), False)])
def test_it_trades_only_clear_of_the_open_and_the_close(db, now, runs):  # noqa: F811
    _account(db)
    _arm(db)
    _bar(db, "VOO", "500", at=now)
    _bar(db, "SGOV", "100", at=now)
    recorder = Recorder()
    result = twb.run_rebalance(db, now=now, executor=recorder, gateway=Gateway())
    assert bool(recorder.calls) is runs, result
    assert runs or "outside the rebalance window" in result["reason"]
    assert (result["paper_only"], result["live_trading"]) == (True, False)


@pytest.mark.parametrize("change", [{"is_active": False}, {"current_status": "paused"}])
def test_a_passive_arm_that_is_switched_off_holds(db, change):  # noqa: F811
    _account(db)
    arm = _arm(db)
    for name, value in change.items():
        setattr(arm, name, value)
    db.commit()
    recorder = Recorder()
    result = twb.run_rebalance(db, now=REBALANCE_NOW, executor=recorder, gateway=Gateway())
    assert (result["status"], recorder.calls) == ("skipped", []) and "holding" in result["reason"]


@pytest.mark.parametrize("status, after", [("paused", twb.SLEEVE_ACTIVE), ("paper_trading_candidate", twb.SLEEVE_ACTIVE),
                                           ("retired", "retired")])
def test_resume_switches_a_paused_book_back_on_but_not_a_retired_one(db, status, after):  # noqa: F811
    _account(db)
    arm = _arm(db, status=status)
    twb.pause_engine(db, reasons=["weights"])
    twb.resume_engine(db, reason="checked")
    db.commit()
    assert (arm.current_status, twb.engine_state(db)["paused"]) == (after, False)


def test_a_buy_that_did_not_go_out_leaves_its_cash_to_the_next_one(db):  # noqa: F811
    _account(db, cash="6000", equity="100000")
    _arm(db)
    _bar(db, "VOO", "500")
    _bar(db, "SGOV", "100")
    sent = []

    def first_one_is_refused(**order):
        sent.append(order)
        return {"order_id": len(sent), "order_status": "rejected" if len(sent) == 1 else "accepted"}

    result = twb.run_rebalance(db, now=REBALANCE_NOW, executor=first_one_is_refused, gateway=Gateway())
    assert [row["status"] for row in result["orders"]] == ["blocked", "submitted"]
    first, second = (row["quantity"] * row["limit"] for row in sent)
    assert first > D("5900") and second > D("4000"), sent


def test_a_price_of_zero_is_no_price(db):  # noqa: F811
    _bar(db, "VOO", "0")
    assert twb.latest_price(db, "VOO", now=REBALANCE_NOW) is None


# ---------------------------------------------------------------- the figures

def _close(session, symbol, day, price, source="yfinance", imported=None):
    session.add(MarketPrice(symbol=symbol, price_date=day, close=D(price), source=source,
                            **({"imported_at": imported} if imported else {})))
    session.commit()


def test_one_days_profit_of_two_sleeves_by_hand(db):  # noqa: F811
    """Two sleeves share VOO 3 : 1. Held 40, sold 8 in two parts; the plan said 40 -> 30 at $500."""
    account = _account(db)
    arm = _arm(db)
    other = _sleeve(db, "other", 0.25, {"VOO": 1})
    a, b = str(arm.id), str(other.id)
    day, before = date(2026, 11, 10), date(2026, 11, 9)
    _rebalance_row(db, cycle="2026-11", tranche=1, executed_on="2026-11-03", sleeves={a: {"VOO": "20"}, b: {"VOO": "20"}})
    _rebalance_row(db, cycle="2026-11", tranche=1, executed_on="2026-11-10", sleeves={a: {"VOO": "22.5"}, b: {"VOO": "7.5"}},
                   prices={"VOO": "500"})
    _start, end = twb._session_window(day)
    _fill(db, account, "VOO", "buy", "40", "480", datetime(2026, 11, 3, 15, 35, tzinfo=UTC))
    _fill(db, account, "VOO", "sell", "5", "501", datetime(2026, 11, 10, 15, 35, tzinfo=UTC))
    _fill(db, account, "VOO", "sell", "3", "502", datetime(2026, 11, 10, 15, 36, tzinfo=UTC))
    _fill(db, account, "VOO", "buy", "1", "510", end)            # already the next session
    _close(db, "VOO", before, "490")
    _close(db, "VOO", day, "510")
    pnl = twb.daily_pnl(db, account, day)
    row = pnl["symbols"]["VOO"]
    assert (D(row["shares_previous"]), D(row["shares"]), row["fills"]) == (D("40"), D("32"), 2)
    earned = D("40") * 20 - D("5") * 9 - D("3") * 8              # 731: what was sold missed the rest of the rise
    base = D("40") * 490 - (D("5") * 501 + D("3") * 502) / 2     # 17,594.5: money at work, half of the day's sales
    assert D(row["pnl"]) == earned and D(row["net_flow"]) == D("-4011")
    assert pnl["book"] == {"pnl": float(earned), "distributions": 0.0, "value": 16320.0,
                           "return": pytest.approx(float(earned / base), abs=1e-8)}
    replayed = D("40") * 20 - D("10") * 10                       # the plan: ten shares sold at the decision price
    assert pnl["replay"] == {"pnl": float(replayed), "value": 15300.0,
                             "return": pytest.approx(float(replayed / (D("40") * 490 - D("10") * 500 / 2)), abs=1e-8)}
    for sleeve, share in ((a, D("0.75")), (b, D("0.25"))):
        assert pnl["sleeves"][sleeve]["pnl"] == float(earned * share)
        assert pnl["sleeves"][sleeve]["value"] == float(16320 * share)
        assert pnl["sleeves"][sleeve]["return"] == pytest.approx(float(earned / base), abs=1e-8)
    assert pnl["passive_arm"]["pnl"] == float(earned * D("0.75"))


def test_a_day_without_yesterdays_close_is_booked_only_if_nothing_was_held(db):  # noqa: F811
    account = _account(db)
    arm = _arm(db)
    day = date(2026, 11, 10)
    _rebalance_row(db, cycle="2026-11", tranche=2, executed_on="2026-11-10", sleeves={str(arm.id): {"VOO": "10"}},
                   prices={"VOO": "500"})
    _fill(db, account, "VOO", "buy", "10", "501", datetime(2026, 11, 10, 15, 35, tzinfo=UTC))
    _close(db, "VOO", day, "505")
    assert twb.daily_pnl(db, account, day)["book"]["pnl"] == 40.0         # bought today: yesterday's close is not needed
    _fill(db, account, "VOO", "buy", "1", "480", datetime(2026, 11, 3, 15, 35, tzinfo=UTC))
    assert twb.daily_pnl(db, account, day) is None                       # held overnight: it is


def test_both_closes_come_from_one_source_and_the_newest_wins(db):  # noqa: F811
    day, before = date(2026, 11, 10), date(2026, 11, 9)
    _close(db, "VOO", day, "510", source="stooq")                        # only one of the two days
    _close(db, "VOO", before, "490")
    _close(db, "VOO", day, "509")
    assert twb.session_closes(db, "VOO", day, before)[:2] == (D("509"), D("490"))
    _close(db, "VOO", before, "491", source="other")
    _close(db, "VOO", day, "508", source="other")                        # a complete, newer source
    assert twb.session_closes(db, "VOO", day, before)[:2] == (D("508"), D("491"))
    assert twb.daily_close(db, "VOO", before) == D("491") and twb.daily_close(db, "SGOV", day) is None


def test_the_check_after_a_tranche_records_the_weights_it_judged(db):  # noqa: F811
    account = _account(db)
    arm = _arm(db)
    _rebalance_row(db, cycle="2026-11", tranche=2, executed_on="2026-11-10", sleeves={str(arm.id): {"VOO": "40"}})
    _fill(db, account, "VOO", "buy", "38", "500", datetime(2026, 11, 10, 15, 35, tzinfo=UTC))
    _close(db, "VOO", date(2026, 11, 10), "500")
    with patch.object(settings, "target_weight_weight_tolerance", 0.01):
        twb.record_tranche_checks(db, account, date(2026, 11, 10))
    check = db.query(AuditLog).filter_by(event_type=twb.EVENT, action=twb.CHECK_ACTION).one().payload
    assert check["holdings"]["VOO"] == {"target_shares": "40", "actual_shares": "38", "target_weight": 0.2,
                                        "actual_weight": 0.19, "gap": -0.01}
    assert check["passed"] is True                                       # exactly at the limit still passes


# ---------------------------------------------------------------- the three-month test

def test_the_months_turnover_by_hand(db):  # noqa: F811
    account = _account(db)
    at = datetime(2026, 12, 8, 15, 35, tzinfo=UTC)
    for quantity, when in (("100", at), ("60", at + timedelta(days=7)), ("500", at - timedelta(days=30)),
                           ("500", datetime(2027, 1, 1, 5, tzinfo=UTC))):            # midnight New York: January
        _fill(db, account, "SGOV", "buy", quantity, "100", when)
    _rebalance_row(db, cycle="2026-12", tranche=2, executed_on="2026-12-08", sleeves={}, funding=True, capital="10000")
    _rebalance_row(db, cycle="2026-12", tranche=3, executed_on="2026-12-15", sleeves={}, funding=False, capital="6000")
    _rebalance_row(db, cycle="2026-11", tranche=2, executed_on="2026-11-10", sleeves={}, funding=True, capital="7000")
    for equity, when in ((40000, at - timedelta(days=20)), (90000, at), (110000, at + timedelta(days=1))):
        db.add(StockPaperEquitySnapshot(account_id=account.id, observed_at=when, equity=D(equity), cash=D(0),
                                        buying_power=D(0), raw_payload={}))
    db.commit()
    # $16,000 traded, $10,000 of it the first purchase; half counts; on an average of $100,000.
    assert twb._month_turnover(db, account, "2026-12", twb.tranche_rows(db)) == {
        "one_sided": 0.08, "one_sided_ex_funding": 0.03, "annualized_ex_funding": 0.36, "funding_notional": 10000.0}


def _month(session, arm, *, tranches=4, paper=0.001, replay=0.001):
    _complete_cycle(session, arm)
    if tranches < 4:
        for row in twb.tranche_rows(session)[tranches:]:
            session.delete(row)
    _pnl_row(session, "2026-11-30", paper, replay)
    session.commit()


def _verdict(session, account):
    return twb.evaluate_cycle(session, account, "2026-11", now=datetime(2026, 12, 1, tzinfo=UTC))


def test_a_month_with_a_missing_tranche_passes_but_does_not_count(db):  # noqa: F811
    account = _account(db)
    _month(db, _arm(db), tranches=3)
    verdict = _verdict(db, account)
    assert (verdict["passed"], verdict["complete"], verdict["counts_toward_clock"], verdict["clock_cycles_passed"]) == (True, False, False, 0)


def test_a_failed_month_does_not_count(db):  # noqa: F811
    account = _account(db)
    _month(db, _arm(db), paper=0.01)
    verdict = _verdict(db, account)
    assert (verdict["passed"], verdict["complete"], verdict["counts_toward_clock"], verdict["clock_cycles_passed"]) == (False, True, False, 0)
    assert "paper return 1.0000% vs same-weights replay 0.1000% (+90.0 bps" in verdict["reasons"][0]
    assert (verdict["tracking"]["paper_return"], verdict["tracking"]["replay_return"]) == (0.01, 0.001)


def test_only_months_that_counted_move_the_clock(db):  # noqa: F811
    account = _account(db)
    _month(db, _arm(db))
    for counted, passed in ((True, True), (False, True), (True, False)):
        write_audit_log(db, event_type=twb.EVENT, entity_type="target_weight_book", action=twb.VERDICT_ACTION, status="x",
                        message="earlier", payload={"cycle": "2026-08", "counts_toward_clock": counted, "passed": passed})
    db.commit()
    assert _verdict(db, account)["clock_cycles_passed"] == 2             # the one that counted, and this one


def test_a_day_with_one_figure_missing_is_not_skipped(db):  # noqa: F811
    account = _account(db)
    _month(db, _arm(db))
    _pnl_row(db, "2026-11-27", None, 0.01)                               # the plan earned 1%, the book nothing
    _pnl_row(db, "2026-11-25", None, None)
    db.commit()
    tracking = _verdict(db, account)["tracking"]
    assert tracking["days"] == 2 and tracking["difference_bps"] == pytest.approx(-100.1, abs=0.01)
