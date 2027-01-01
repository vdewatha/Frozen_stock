"""Counts the learning side rests on: one position a stock, a pause, part-filled buys, an old probe share, a late price."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from app.models import AuditLog, Strategy
from app.models.stock_paper import StockPaperFill, StockPaperOrder
from app.services import cost_probes, defensive_sleeve, exploration_budget as budget, forward_experiments as fx
from app.services.audit import write_audit_log
from app.services.entry_protections import load_exploration_date_caps
from app.services.safety_controls import pause_all_strategies, resume_candidate_strategies
from tests.test_defensive_sleeve import closes, db as _sleeve_db, fetcher_for  # noqa: F401
from tests.test_forward_experiments import _frame, _ibs, _signal
from tests.test_loss_feedback_loop import db  # noqa: F401  (fixture)
from tests.test_entry_protections import sqlite_db  # noqa: F401  (fixture)
from tests.test_missed_mistakes_cost_probes import TUESDAY, _bar, _fill, desk  # noqa: F401  (fixture)

UTC = timezone.utc
NOW = datetime(2026, 12, 20, 22, tzinfo=UTC)
SINCE = datetime(2026, 6, 1, tzinfo=UTC)

sleeve_db = _sleeve_db


def _shadow(db, strategy, frame):  # noqa: F811
    return fx._split_meta(fx.shadow_signal_trades(db, strategy, since=SINCE, now=NOW, loader=lambda *_a, **_k: frame))


def _registration(strategy):
    return {"strategy_id": strategy.id, "registered_at": SINCE.isoformat(), "tag_reading": None}


# ------------------------------------------------- the frozen forward experiment

def test_a_signal_that_lasts_is_one_position_until_it_is_sold(db):  # noqa: F811
    """The frozen terms: one position per symbol. Flat prices and no exit signal: every trade lasts ten sessions."""
    strategy, prices = _ibs(db), _frame(rows=100, start="2026-07-01")
    bars = list(prices["date"])
    for i in (10, 11, 12, 20, 21):  # entries on bars 11, 12, 13, 21 and 22; the first is sold on bar 20 or 21
        _signal(db, strategy, "AAA", bars[i])
    _signal(db, strategy, "BBB", bars[11])  # another stock is another position
    db.commit()
    trades, meta = _shadow(db, strategy, prices)
    by_symbol = {s: [t for t in trades if t["symbol"] == s] for s in ("AAA", "BBB")}
    assert [len(by_symbol[s]) for s in ("AAA", "BBB")] == [2, 1]
    first, second = by_symbol["AAA"]
    assert first["decision_date"] == bars[10] and second["entry_date"] > first["exit_date"]
    assert meta["decisions"] == 6 and meta["while_held"] == 3 and meta["open"] == 0


def test_a_trade_still_open_keeps_the_stock_until_it_is_sold(db):  # noqa: F811
    strategy, prices = _ibs(db), _frame(rows=40, start="2026-07-01")
    for bar in list(prices["date"])[-4:]:  # the last one has no entry bar yet
        _signal(db, strategy, "AAA", bar)
    db.commit()
    trades, meta = _shadow(db, strategy, prices)
    assert trades == [] and (meta["open"], meta["while_held"]) == (2, 2)


def test_a_decision_on_a_day_without_a_stored_bar_holds_nothing(db):  # noqa: F811
    strategy, prices = _ibs(db), _frame(rows=100, start="2026-07-01")
    bars = list(prices["date"])
    gap = prices[prices["date"] != bars[10]].reset_index(drop=True)
    _signal(db, strategy, "AAA", bars[10])
    _signal(db, strategy, "AAA", bars[11])
    db.commit()
    trades, meta = _shadow(db, strategy, gap)
    assert [t["decision_date"] for t in trades] == [bars[11]] and meta["open"] == 1


@pytest.mark.parametrize("how", ["all", "one"])
def test_a_pause_does_not_empty_the_review_of_a_shadow_row(db, how):  # noqa: F811
    strategy, prices = _ibs(db), _frame(rows=100, start="2026-07-01")
    _signal(db, strategy, "AAA", prices["date"][10])
    db.commit()

    def sample(closure=None):
        out = fx.candidate_trades(db, _registration(strategy), now=NOW, loader=lambda *_a, **_k: prices, closure=closure)
        return out["sample_source"], len(out["trades"]), out["row_status"]

    assert sample() == ("shadow_signals_scored", 1, "shadow")
    if how == "all":
        pause_all_strategies(db, "test")
    else:
        strategy.current_status = "paused"
        write_audit_log(db, event_type="strategy_governance", entity_type="strategy", entity_id=strategy.id, action="pause",
                        status="complete", message="t", payload={"old_status": "shadow", "new_status": "paused"})
        write_audit_log(db, event_type="strategy_governance", entity_type="strategy", entity_id=strategy.id, action="hold",
                        status="complete", message="t", payload={"old_status": "paused", "new_status": "paused"})
        db.commit()
    assert strategy.current_status == "paused"
    assert sample() == ("shadow_signals_scored", 1, "paused")
    if how == "all":
        resume_candidate_strategies(db, "test")
        assert sample() == ("shadow_signals_scored", 1, "shadow")


def test_a_paused_trading_row_is_still_read_from_its_round_trips(db):  # noqa: F811
    strategy = Strategy(name="T", strategy_type="rule_x", current_status="paper_trading_candidate", parameters={})
    db.add(strategy)
    db.commit()
    pause_all_strategies(db, "test")
    assert fx.candidate_trades(db, _registration(strategy), now=NOW)["sample_source"] == "closed_round_trips"


def test_a_closed_shadow_experiment_keeps_its_sample_after_its_row_is_retired(db):  # noqa: F811
    strategy, prices = _ibs(db), _frame(rows=100, start="2026-07-01")
    _signal(db, strategy, "AAA", prices["date"][10])
    db.commit()
    registration = _registration(strategy) | {"sweep_id": "test:closed-shadow", "candidate": 9}
    fx.close_candidate(db, registration, reason_kind="stop_rule", reasons=["t -2.40 <= -2"], now=NOW)
    strategy.current_status = "retired"
    db.commit()
    closure = fx.closures(db)[str(registration["sweep_id"])]
    out = fx.candidate_trades(db, registration, now=NOW, loader=lambda *_a, **_k: prices, closure=closure)
    assert (closure["row_status_at_closure"], out["sample_source"], len(out["trades"])) == ("shadow", "shadow_signals_scored", 1)


# ------------------------------------------------------- part-filled learning buys

def _buy(db, account, number, status, filled):  # noqa: F811
    strategy = db.query(Strategy).filter_by(strategy_type="rule_x").one_or_none()
    if strategy is None:
        strategy = Strategy(name="T", strategy_type="rule_x", current_status="paper_trading_candidate", parameters={})
        db.add(strategy)
        db.flush()
    order = StockPaperOrder(account_id=account.id, client_order_id=f"e{number}", symbol="SPY", side="buy",
                            quantity=Decimal(6), limit_price=Decimal(90), status=status, reserved_cash=Decimal(0),
                            source=budget.EXPLORATION_SOURCE, created_at=TUESDAY, strategy_id=strategy.id)
    db.add(order)
    db.flush()
    for part, quantity in enumerate(filled):
        db.add(StockPaperFill(account_id=account.id, order_id=order.id, broker_activity_id=f"z{number}-{part}", symbol="SPY",
                              side="buy", quantity=Decimal(quantity), price=Decimal(90), filled_at=TUESDAY, raw_payload={}))
    db.commit()


@pytest.mark.parametrize("status", ["canceled", "expired"])
def test_what_a_cancelled_buy_bought_first_counts_everywhere(desk, status):  # noqa: F811
    db, account = desk
    _buy(db, account, 1, status, [])  # bought nothing: counts nowhere

    def counts():
        caps = load_exploration_date_caps(db, account, now=TUESDAY, type_by_id={s.id: s.strategy_type for s in db.query(Strategy)},
                                          sector_of=lambda s: s, per_strategy=3, per_sector=3)
        assert caps.load_error is None
        return (budget.spent_today(db, account, TUESDAY), budget.spent_this_week(db, account, TUESDAY),
                budget.in_flight_by_strategy(db, account, TUESDAY), caps.by_strategy)

    assert counts() == (0, 0, {}, {})
    _buy(db, account, 2, status, [2, 3])
    assert counts() == (450, 450, {"rule_x": 1}, {"rule_x": 1})
    _buy(db, account, 3, "filled", [6])
    assert counts() == (990, 990, {"rule_x": 2}, {"rule_x": 2})


# ------------------------------------------------------------ an old probe share

def test_a_probe_share_is_sold_after_an_outage_of_three_weeks(desk):  # noqa: F811
    db, account = desk
    assert cost_probes.run_probe_cycle(db, now=TUESDAY)["status"] == "buy_submitted"
    _fill(db, account, db.query(StockPaperOrder).one(), "90", TUESDAY)
    later = TUESDAY + timedelta(days=21)
    _bar(db, "90", later - timedelta(minutes=1))
    db.commit()
    assert cost_probes.open_probe_symbols(db) == {"SPY"}
    assert cost_probes.run_probe_cycle(db, now=later)["status"] == "sell_submitted"
    _fill(db, account, db.query(StockPaperOrder).filter_by(side="sell").one(), "91", later)
    assert cost_probes.run_probe_cycle(db, now=later + timedelta(minutes=5))["recorded"] == 1
    assert cost_probes.open_probe_symbols(db) == set() and len(cost_probes.probe_round_trips(db)) == 1


# -------------------------------------------------- a late price in the defensive shadow

def test_two_days_of_the_shadow_are_compared_with_two_days_of_the_book(sleeve_db):  # noqa: F811
    db, frame = sleeve_db, closes()
    defensive_sleeve.admit_shadow(db)
    defensive_sleeve.run_shadow(db, now=datetime(2026, 11, 9, 23, tzinfo=UTC), fetcher=fetcher_for(frame))
    for day, value in (("2026-11-10", 0.001), ("2026-11-11", 0.01), ("2026-11-12", 0.02)):
        write_audit_log(db, event_type="target_weight_book", entity_type="target_weight_book", action="sleeve_daily_pnl",
                        status="recorded", message="book", payload={"session": day, "passive_arm": {"return": value}})
    late = frame.copy()
    late.loc[pd.Timestamp("2026-11-11"), "GLD"] = np.nan
    for day, prices in ((10, frame), (11, late), (12, late)):
        defensive_sleeve.run_shadow(db, now=datetime(2026, 11, day, 23, tzinfo=UTC), fetcher=fetcher_for(prices))
    rows = [r.payload for r in db.query(AuditLog).filter_by(
        event_type=defensive_sleeve.PNL_EVENT, action=defensive_sleeve.PNL_ACTION).order_by(AuditLog.id)]
    assert [(r["previous_session"], r["session"]) for r in rows] == [("2026-11-09", "2026-11-10"), ("2026-11-10", "2026-11-12")]
    assert rows[0]["passive_return"] == pytest.approx(0.001)
    assert rows[1]["passive_return"] == pytest.approx(1.01 * 1.02 - 1) and rows[1]["passive_source"] == "target_weight_book"


def test_a_book_day_that_is_missing_falls_back_to_the_closes(sleeve_db):  # noqa: F811
    write_audit_log(sleeve_db, event_type="target_weight_book", entity_type="target_weight_book", action="sleeve_daily_pnl",
                    status="recorded", message="book", payload={"session": "2026-11-12", "passive_arm": {"return": 0.02}})
    read = defensive_sleeve._book_passive_return
    assert read(sleeve_db, date(2026, 11, 12), date(2026, 11, 11)) == pytest.approx(0.02)
    assert read(sleeve_db, date(2026, 11, 12), date(2026, 11, 10)) is None


def test_over_a_weekend_the_book_needs_no_day_in_between(sleeve_db):  # noqa: F811
    write_audit_log(sleeve_db, event_type="target_weight_book", entity_type="target_weight_book", action="sleeve_daily_pnl",
                    status="recorded", message="book", payload={"session": "2026-11-16", "passive_arm": {"return": 0.03}})
    assert defensive_sleeve._book_passive_return(sleeve_db, date(2026, 11, 16), date(2026, 11, 13)) == pytest.approx(0.03)
