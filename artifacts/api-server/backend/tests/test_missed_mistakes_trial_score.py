"""One small forward trial scored from its own fills and prices, every figure worked out by hand.

A deliberate mistake in ``evaluate_trial`` went unnoticed in 79 places on
2026-12-31.  The trial here runs two sessions (Monday 30 November and Tuesday
1 December 2026) on two stocks:

* AAA: bought 10 at 100 on Monday, sold 4 at 105 and 6 at 110 on Tuesday: +80, fees 3, net +77.
* BBB: bought 10 at 50 on Monday, sold 10 at 49 two hours later: -10, fees 1, net -11.
* Buy and hold: AAA 100 to 110 (+10%), BBB 50 to 51 (+2%): 6% on average.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

import app.models  # noqa: F401  register all tables
from app.db.base import Base
from app.models import (IntradayBar, RiskRule, StockDatasetSnapshot, StockModelRegistry, StockPaperModelBinding, StockPaperTrial,
                        StockPaperTrialDecision)
from app.models.stock_paper import StockPaperAccount, StockPaperFill, StockPaperOrder, StockPaperTrialLot
from app.services import stock_forward_trial as trials

D, UTC = Decimal, timezone.utc
MON, TUE = date(2026, 11, 30), date(2026, 12, 1)
POLICY = {**trials.POLICY, "regular_sessions": 2, "minimum_closed_trades": 2, "minimum_decision_coverage": "0.75"}
LINEAGE = {"model_run_id": "run", "model_hash": "model", "snapshot_id": "snap", "dataset_sha256": "data",
           "cutoff_date": "2026-11-01", "universe": ["AAA", "BBB"], "cost_assumptions": {}, "binding_hash": "bind",
           "policy_sha256": "policy"}


def at(day: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=UTC)


START, CLOSE = at(MON, 14), at(TUE, 21)  # 09:00 ET on Monday; the bell on Tuesday


class Trial:
    """The trial above; each argument changes one thing about it."""

    def __init__(self, db, *, policy=None, fee="1", cost_known=True, aaa_last="110", bbb_exit="49", status="running",
                 aaa_exits=(("4", "105", 15), ("6", "110", 16)), decisions=4):
        self.db, self.number = db, 0
        db.add_all([
            StockDatasetSnapshot(snapshot_id="snap", dataset_sha256="data", cutoff_date=date(2026, 11, 1),
                                 universe=["AAA", "BBB"], provider="x", feature_config_id="f", horizon_days=5,
                                 artifact_path="a", artifact_sha256="a", metadata_json={}),
            StockModelRegistry(run_id="run", snapshot_id="snap", manifest_sha256="model", artifact_path="a", training_metadata={}),
            StockPaperModelBinding(id=1, model_run_id="run", snapshot_id="snap", binding_sha256="bind", purpose="p",
                                   paper_only=True, live_authorized=False, bound_by="t", reason="t"),
            StockPaperAccount(id=1, broker_account_id="paper", cash=D(100000), buying_power=D(100000), equity=D(99000),
                              status="reconciled", raw_payload={}),
            StockPaperTrial(id="trial", binding_id=1, status=status, actor="t", policy={**POLICY, **(policy or {})},
                            lineage=LINEAGE, baseline_equity=D(100000), baseline_at=START, started_at=START,
                            peak_equity=D(100000))])
        db.flush()
        self.account = db.get(StockPaperAccount, 1)
        self.trial = db.get(StockPaperTrial, "trial")
        for symbol, first, middle, last in (("AAA", "100", "90", aaa_last), ("BBB", "50", "50", "51")):
            self.bar(symbol, at(MON, 14, 30), first)
            self.bar(symbol, at(MON, 20, 59), middle)
            self.bar(symbol, at(TUE, 14, 30), middle)
            self.bar(symbol, at(TUE, 20, 59), last)
            # None of these may be read: the days around the window, another feed and another bar size.
            for moment in (at(MON - timedelta(days=3), 15), at(TUE + timedelta(days=1), 0), at(TUE + timedelta(days=1), 15)):
                self.bar(symbol, moment, "1")
            for moment in (at(MON, 14, 29), at(TUE, 21)):
                self.bar(symbol, moment, "1", provider="other")
                self.bar(symbol, moment, "1", timeframe="5m")
        self.slots = []
        for index, (symbol, day) in enumerate([("AAA", MON), ("BBB", MON), ("AAA", TUE), ("BBB", TUE)][:decisions]):
            self.slots.append(self.decision(symbol, day))
        self.fee, self.cost_known = fee, cost_known
        self.aaa = self.lot("AAA", self.slots[0], [("10", "100", at(MON, 15))],
                            [(q, p, at(TUE, hour)) for q, p, hour in aaa_exits])
        self.fee = "0.5"
        self.bbb = self.lot("BBB", self.slots[1], [("10", "50", at(MON, 15))], [("10", bbb_exit, at(MON, 17))])
        db.commit()

    def bar(self, symbol, opened, close, *, provider=trials.MARKET_DATA_PROVIDER, timeframe="1m"):
        self.db.add(IntradayBar(symbol=symbol, timeframe=timeframe, opened_at=opened, open=D(close), high=D(close),
                                low=D(close), close=D(close), volume=1, provider=provider, exchange_timestamp=opened))

    def decision(self, symbol, day, *, action="buy", reason=None, minute=59, lineage=None, made=None):
        opened, made = at(day, 20, minute), made or at(day, 21, 5)
        facts = {"bar_provider": "x", "bar_exchange_timestamp": opened.isoformat(), "feed_status": "ready",
                 "feed_checked_at": made.isoformat(), "feature_timestamp": at(day, 0).isoformat(),
                 "observation_timestamp": made.isoformat()}
        row = StockPaperTrialDecision(trial_id="trial", symbol=symbol, bar_timestamp=opened, decision_timestamp=made,
                                      action=action, qualifying=action == "buy", rejection_reason=reason,
                                      lineage={**LINEAGE, **facts, **(lineage or {})})
        self.db.add(row)
        self.db.flush()
        return row

    def order(self, symbol, side, fills, lot_id=None):
        self.number += 1
        row = StockPaperOrder(account_id=1, client_order_id=f"o{self.number}", symbol=symbol, side=side, status="filled",
                              quantity=sum(D(q) for q, _, _ in fills) or D(1), source="trial", trial_lot_id=lot_id)
        self.db.add(row)
        self.db.flush()
        for index, (quantity, price, moment) in enumerate(fills):
            self.db.add(StockPaperFill(
                account_id=1, order_id=row.id, broker_activity_id=f"f{self.number}-{index}", symbol=symbol, side=side,
                quantity=D(quantity), price=D(price), filled_at=moment, raw_payload={},
                fee=D(self.fee) if self.fee is not None else None, cost_known=self.cost_known))
        return row

    def lot(self, symbol, decision, entries, exits):
        entry = self.order(symbol, "buy", entries)
        row = StockPaperTrialLot(trial_id="trial", symbol=symbol, entry_decision_id=decision.id, entry_order_id=entry.id,
                                 quantity=entry.quantity, entry_session=MON.isoformat(), stop_fraction=D("0.02"))
        self.db.add(row)
        self.db.flush()
        decision.order_id = entry.id
        if exits:
            row.exit_order_id = self.order(symbol, "sell", exits, row.id).id
        self.db.flush()
        return row

    def score(self, now=CLOSE):
        with patch.object(trials, "_now", return_value=now), \
             patch.object(trials, "active_paper_account", return_value=self.account):
            metric = trials.evaluate_trial(self.db, "trial")
        self.db.commit()
        return metric.classification, metric.payload


def _restore_utc(row, _context, _attributes=None):
    """SQLite drops the time zone when it reads a date back; PostgreSQL, which runs the app, does not."""
    for name, value in list(row.__dict__.items()):
        if isinstance(value, datetime) and value.tzinfo is None:
            set_committed_value(row, name, value.replace(tzinfo=UTC))


@pytest.fixture()
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    event.listen(Base, "load", _restore_utc, propagate=True)
    event.listen(Base, "refresh", _restore_utc, propagate=True)
    try:
        with Session(engine) as session:
            yield session
    finally:
        event.remove(Base, "load", _restore_utc)
        event.remove(Base, "refresh", _restore_utc)
    engine.dispose()


def number(value):
    return None if value is None else D(value)


def test_every_figure_of_a_winning_trial(db):
    trial = Trial(db)
    # Two decisions that were never sent: they end with the window.
    trial.slots[2].order_id = trial.slots[3].order_id = None
    db.commit()
    classification, payload = trial.score()
    assert (payload["closed_trades"], payload["winning_trades"], number(payload["win_rate"])) == (2, 1, D("0.5"))
    assert number(payload["gross_pnl"]) == 70 and number(payload["provisional_gross_pnl"]) == 70
    assert payload["gross_pnl_provisional"] is False and payload["costs_known"] is True
    assert number(payload["net_pnl"]) == 66 and number(payload["expectancy"]) == 33
    assert number(payload["benchmark_buy_hold"]) == D("0.06")
    # 1,000 held 25 of 48 hours and 500 held 2 of 48 hours, at 6%.
    matched = D(1000) * D("0.06") * 25 / 48 + D(500) * D("0.06") * 2 / 48
    assert abs(number(payload["benchmark_matched_pnl"]) - matched) < D("1e-15")
    assert abs(number(payload["net_pnl_over_benchmark"]) - (66 - matched)) < D("1e-15")
    # Monday's close: 10 AAA marked at 90 and BBB sold at a loss of 10, so 110 under water.
    assert number(payload["max_drawdown"]) == D("0.0011")
    assert number(payload["account_drawdown"]) == D("0.01")  # 99,000 against a 100,000 peak
    assert (payload["elapsed_regular_sessions"], payload["evidenced_sessions"], payload["expected_observations"]) == (2, 2, 4)
    assert number(payload["decision_coverage"]) == 1 and number(payload["verified_decision_coverage"]) == 1
    # The two unsent BUYs are ended by the window; the two that were sent are left alone.
    assert [slot.rejection_reason for slot in trial.slots] == [None, None, "trial_window_complete", "trial_window_complete"]
    assert classification == payload["classification"] == "passing"
    assert trial.trial.status == "completed" and trial.trial.stopped_at is not None


@pytest.fixture()
def sent(db):
    """The trial with all four BUYs sent (Tuesday's two never filled), so its slots stay covered."""
    def build(**changes):
        trial = Trial(db, **changes)
        for slot in trial.slots[2:]:
            slot.order_id = trial.order(slot.symbol, "buy", []).id
        db.commit()
        return trial
    return build


@pytest.mark.parametrize("changes,expected", [
    ({}, "passing"),
    ({"policy": {"minimum_closed_trades": 3}}, "insufficient"),
    ({"policy": {"regular_sessions": 3}}, "accumulating"),
    ({"policy": {"minimum_decision_coverage": "1"}}, "passing"),              # exactly on the limit
    ({"policy": {"minimum_decision_coverage": "1.01"}}, "insufficient"),
    ({"cost_known": False}, "insufficient"),
    ({"fee": None}, "insufficient"),
    ({"bbb_exit": "40"}, "failing"),                                          # net -24
    ({"aaa_exits": (("4", "103", 15), ("6", "104", 16))}, "failing"),         # net +22: a profit below buy-and-hold's 31.88
    ({"aaa_last": "0"}, "failing"),                                           # no usable last price, so no benchmark
])
def test_the_verdict_follows_the_rules(sent, changes, expected):
    classification, payload = sent(**changes).score()
    assert classification == payload["classification"] == expected, payload


def test_unknown_costs_are_never_reported_as_profit(sent):
    _, payload = sent(fee=None).score()
    assert payload["costs_known"] is False and payload["closed_trades"] == 2 and number(payload["gross_pnl"]) == 70
    assert [payload[key] for key in ("net_pnl", "expectancy", "win_rate", "net_pnl_over_benchmark")] == [None] * 4


def test_a_half_sold_position_is_not_a_closed_trade(sent):
    trial = sent(aaa_exits=(("9", "110", 15),))
    classification, payload = trial.score()
    assert payload["closed_trades"] == 1 and number(payload["gross_pnl"]) == -10
    assert number(payload["provisional_gross_pnl"]) == 80  # nine sold at +10 each, and BBB's -10
    assert classification == "insufficient" and trial.trial.status == "stopped"
    # What is left is marked to be sold; the closed position is not touched.
    assert (trial.aaa.exit_reason, trial.bbb.exit_reason) == ("trial_window_complete", None)
    assert trial.aaa.exit_decided_at is not None and trial.aaa.exited_quantity == 9 and trial.bbb.exit_status == "closed"


@pytest.mark.parametrize("status,ended", [("running", "accumulating"), ("paused", "accumulating"), ("stopped", "insufficient")])
def test_one_second_before_the_last_bell_the_window_is_still_open(sent, status, ended):
    trial = sent(status=status)
    classification, payload = trial.score(CLOSE - timedelta(seconds=1))
    assert classification == ended and payload["elapsed_regular_sessions"] == 1 and trial.trial.status == status
    assert number(payload["benchmark_buy_hold"]) == D("-0.05")  # Monday alone: AAA 100 to 90, BBB flat


def _slot(evidence, day=0, symbol=0):
    return evidence["sessions"][day]["symbols"][symbol]


@pytest.mark.parametrize("change,status,reason,health", [
    ({}, "verified", None, "verified"),
    ({"lineage": {"feed_status": "late"}}, "unknown", "historical_feed_health_unavailable", "unknown"),
    ({"lineage": {"feed_checked_at": None}}, "unknown", "historical_feed_health_unavailable", "unknown"),
    ({"lineage": {"bar_provider": None}}, "unknown", "historical_bar_provenance_unavailable", "unknown"),
    ({"lineage": {"bar_exchange_timestamp": None}}, "unknown", "historical_bar_provenance_unavailable", "unknown"),
    ({"lineage": {"feature_timestamp": None}}, "unknown", "historical_feature_timestamp_unavailable", "unknown"),
    ({"lineage": {"model_run_id": "another"}}, "missing", "decision_lineage_mismatch", "unknown"),
    ({"lineage": {"observation_timestamp": (START - timedelta(seconds=1)).isoformat()}}, "missing",
     "observation_precedes_trial_handoff", "unknown"),
    ({"lineage": {"observation_timestamp": START.isoformat()}}, "verified", None, "verified"),
    ({"made": START - timedelta(seconds=1)}, "missing", "decision_precedes_trial_handoff", "unknown"),
    ({"made": START, "lineage": {"feature_timestamp": at(MON, 0).isoformat()}}, "verified", None, "verified"),
    ({"made": at(TUE, 21, 5), "lineage": {"feature_timestamp": at(TUE, 21, 5).isoformat()}}, "unknown",
     "feature_timestamp_not_before_decision", "rejected"),
])
def test_what_counts_as_evidence_for_one_stock_on_one_day(db, change, status, reason, health):
    trial = Trial(db)
    db.delete(trial.slots[3])
    db.flush()
    trial.decision("BBB", TUE, **change)
    db.commit()
    slot = _slot(trials.build_trial_session_evidence(db, trial.trial, as_of=CLOSE), 1, 1)
    assert (slot["status"], slot["missing_reason"], slot["historical_feed_health"]["status"]) == (status, reason, health)
    assert slot["verified_decisions"] == (1 if status == "verified" else 0)


def test_the_totals_of_the_evidence(db):
    trial = Trial(db, decisions=2)
    trial.decision("AAA", TUE, action="reject", reason="model_signal_not_qualifying")
    trial.decision("BBB", TUE, action="reject", reason="stale_decision_expired")
    trial.decision("AAA", MON, minute=30)             # an earlier decision for a slot that already has one
    trial.decision("CCC", MON)                        # not one of the trial's stocks
    trial.decision("AAA", TUE + timedelta(days=1))    # after the window
    db.commit()
    evidence = trials.build_trial_session_evidence(db, trial.trial, as_of=CLOSE)
    assert evidence["window"]["complete"] is True and evidence["window"]["session_dates"] == ["2026-11-30", "2026-12-01"]
    assert evidence["aggregates"] == {
        "expected_decisions": 4, "observed_decisions": 3, "verified_decisions": 2, "missing_decisions": 1,
        "rejected_decisions": 2, "duplicate_exclusions": 1, "unknown_historical_feed_health": 0,
        "decision_coverage": "0.75", "verified_decision_coverage": "0.5"}
    first = _slot(evidence)
    assert first["duplicate_exclusions"] == 1 and first["decision"]["id"] == trial.slots[0].id
    assert first["decision"]["source_ids"]["model_run_id"] == "run" and first["decision"]["source_ids"]["snapshot_id"] == "snap"
    assert first["execution"]["status"] == "linked" and first["execution"]["costs_known"] is True
    assert _slot(evidence, 1, 0)["rejected_reason"] == "model_signal_not_qualifying"
    assert _slot(evidence, 1, 0)["execution"] == {"status": "not_applicable"}
    assert _slot(evidence, 1, 1)["rejected_reason"] == "stale_decision_expired"
    before = trials.build_trial_session_evidence(db, trial.trial, as_of=CLOSE - timedelta(seconds=1))
    assert before["window"]["complete"] is False and before["aggregates"]["expected_decisions"] == 2


def test_money_still_in_use_counts_only_what_is_left(db):
    trial = Trial(db, aaa_exits=(("4", "105", 15),))
    with patch.object(trials, "active_paper_account", return_value=trial.account):
        assert trials._trial_allocated_notional(db, trial.trial) == 600  # six left at 100; BBB is sold


@pytest.mark.parametrize("bbb_exit,wins", [("51", 2), ("50", 1), ("49", 1)])
def test_a_flat_trade_is_not_a_win(sent, bbb_exit, wins):
    _, payload = sent(bbb_exit=bbb_exit).score()
    assert payload["winning_trades"] == wins and number(payload["win_rate"]) == D(wins) / 2


@pytest.mark.parametrize("known,fee,expected", [(True, "2", True), (True, None, False), (False, "2", False)])
def test_a_lot_knows_its_costs_only_when_every_fee_is_known(db, known, fee, expected):
    trial = Trial(db)
    entry = db.query(StockPaperFill).filter_by(order_id=trial.aaa.entry_order_id).one()
    entry.cost_known, entry.fee = known, None if fee is None else D(fee)
    db.flush()
    (outcome,) = trials._lot_outcomes(db, [trial.aaa])
    assert outcome["costs_known"] is expected and outcome["closed"] is True and outcome["outcome"] == 80
    assert outcome["net_outcome"] == (80 - 2 - 2 if expected else None)


# How a trial sizes and sends its orders.  Wednesday 2 December, 15:00 UTC (10:00 ET):
# Tuesday's BUY of AAA is due, and the last price is 50.
WED = date(2026, 12, 2)
NOW = at(WED, 15)


class Desk:
    """A trial with one BUY waiting; what it would send is recorded instead of sent."""

    def __init__(self, db, *, equity="100000", peak=None, status="running", held=(), allocated="0", limits=None,
                 decided=TUE, sessions=3, exit_reason=None, price="50"):
        self.trial = Trial(db, status=status, policy={"regular_sessions": sessions}, decisions=2,
                           aaa_exits=(("4", "105", 15),))
        self.db, self.sent, self.allocated, self.limits = db, [], D(allocated), limits or {}
        self.account, row = self.trial.account, self.trial.trial
        self.account.equity, row.peak_equity = D(equity), D(peak or equity)
        self.waiting = self.trial.decision("AAA", decided)
        self.trial.bar("AAA", at(WED, 14, 30), "70")
        self.trial.bar("AAA", at(WED, 14, 59), price)            # the 15:00 minute, at 1, is not finished yet
        self.trial.bar("AAA", at(WED, 14, 59, 30), "1", provider="other")
        if exit_reason:
            self.trial.aaa.exit_reason, self.trial.aaa.exit_order_id = exit_reason, None
        self.positions = [SimpleNamespace(symbol=s, market_value=D(v) if v else None) for s, v in held]
        db.commit()

    def reserve(self, _db, *, symbol, side, quantity, reference_price, idempotency_key, source, **_):
        self.sent.append((side, symbol, quantity, reference_price, idempotency_key))
        order = self.trial.order(symbol, side, [])
        order.status, order.quantity = "reserved", quantity
        self.db.flush()
        return order

    def run(self, now=NOW):
        query = self.db.query

        def positions(model, *rest):
            if model is not trials.StockPaperPosition:
                return query(model, *rest)
            return SimpleNamespace(filter_by=lambda **_: SimpleNamespace(all=lambda: self.positions))

        with patch.object(trials, "_now", return_value=now), \
             patch.object(trials, "active_paper_account", return_value=self.account), \
             patch.object(trials, "_halt_trial_for_accounting", return_value=None), \
             patch.object(trials, "feed_status", return_value={"status": "ready"}), \
             patch.object(trials, "validate_trial_artifact", return_value={}), \
             patch.object(trials, "_evidence_allows_trade", return_value=(True, None)), \
             patch.object(trials, "_trial_allocated_notional", return_value=self.allocated), \
             patch.object(trials, "_trial_approved_limits", return_value=self.limits), \
             patch.object(trials, "reserve_stock_paper_order", side_effect=self.reserve), \
             patch.object(trials, "dispatch_reserved_order"), \
             patch.object(self.db, "query", side_effect=positions):
            return trials.execute_pending_decisions(self.db, "trial")


BIG = {"equity": "1000000"}  # large enough that only the dollar limits bind


@pytest.mark.parametrize("setup,shares", [
    (BIG, 50),                                                             # $2,500 an order
    ({**BIG, "limits": {"max_order_notional": "1000"}}, 20),
    ({**BIG, "limits": {"max_symbol_notional": "1500"}}, 30),
    ({**BIG, "held": [("AAA", "1000"), ("BBB", "500"), ("CCC", None)]}, 30),  # $1,500 left of the stock's $2,500
    ({**BIG, "allocated": "8000"}, 40),                                    # $2,000 left of the trial's $10,000
    ({**BIG, "limits": {"max_aggregate_notional": "5000"}, "allocated": "4500"}, 10),
    ({**BIG, "price": "33"}, D("75.75757575")),                            # rounded down, never up
    ({"equity": "100000"}, 20),                                            # 1% of equity, the ledger's own limit
    ({"equity": "20000"}, 4),
    ({"equity": "100000", "held": [("BBB", "9500")]}, 10),                 # $500 left of 10% of equity
])
def test_an_order_is_held_to_the_tightest_limit(db, setup, shares):
    desk = Desk(db, **setup)
    result = desk.run()
    assert result["executed"] == 1 and result["paper_only"] is True, result
    assert desk.sent == [("buy", "AAA", D(shares), D(setup.get("price", "50")), f"trial:trial:entry:{desk.waiting.id}")]


@pytest.mark.parametrize("limit,shares", [("0.005", 10), ("0.0001", D("0.2")), ("0.05", 20), (None, 20)])
def test_an_order_keeps_to_the_risk_per_trade_the_owner_set(db, limit, shares):
    # The order ledger refuses a buy over the saved limit, so a trial that sized by
    # the built-in 1% would have every buy refused.  A looser setting adds nothing.
    db.add(RiskRule(name="owner", value={} if limit is None else {"max_risk_per_trade": limit}))
    desk = Desk(db)
    desk.run()
    assert [row[2] for row in desk.sent] == [D(shares)]


@pytest.mark.parametrize("deadline,late", [(NOW, True), (NOW + timedelta(seconds=1), False)])
def test_nothing_is_bought_from_the_approved_deadline_on(db, deadline, late):
    desk = Desk(db)
    with patch.object(trials, "_trial_approved_bounds", return_value=(START, deadline)):
        result = desk.run()
    assert bool(desk.sent) is not late
    assert (result["status"], desk.waiting.rejection_reason) == (
        ("stopped", "paper_session_expired") if late else ("running", None))


@pytest.mark.parametrize("setup,reason", [
    ({"held": [("BBB", "10000")]}, "position_size_zero"),
    ({"held": [("AAA", "2500")]}, "position_size_zero"),
    ({"allocated": "10000"}, "position_size_zero"),
    ({"decided": MON - timedelta(days=3)}, "stale_decision_expired"),
    ({"sessions": 1}, "decision_outside_trial_window"),
])
def test_a_buy_that_may_not_be_sent_is_refused_with_its_reason(db, setup, reason):
    desk = Desk(db, **setup)
    assert desk.run()["executed"] == 0 and desk.sent == []
    assert (desk.waiting.action, desk.waiting.qualifying, desk.waiting.rejection_reason) == ("reject", False, reason)


@pytest.mark.parametrize("now,sends", [
    (at(WED, 14, 30), False),                      # the opening bell: no finished price yet
    (at(WED, 14, 29, 59), False), (at(WED, 20, 59, 59), True), (at(WED, 21), False)])
def test_orders_go_out_only_during_the_session(db, now, sends):
    desk = Desk(db)
    desk.run(now)
    assert bool(desk.sent) is sends and desk.waiting.action == "buy"


@pytest.mark.parametrize("equity,stopped", [("98000", True), ("98000.01", False)])
def test_two_percent_below_the_peak_stops_buying_and_sells_what_is_held(db, equity, stopped):
    desk = Desk(db, equity=equity, peak="100000")
    db.autoflush = False  # as the app opens it: the sale must not wait for the next round
    result = desk.run()
    assert [row[:3] for row in desk.sent] == ([("sell", "AAA", D(6))] if stopped else [("buy", "AAA", desk.sent[0][2])])
    assert (result["status"], desk.trial.trial.pause_reason) == (("paused", "drawdown_limit_2_percent") if stopped else ("running", None))


def test_the_slow_book_does_not_use_up_the_trials_room(db):
    # The slow book keeps idle cash in VOO and SGOV, so the account is nearly always full.
    desk = Desk(db, held=[("VOO", "20000"), ("SGOV", "70000"), ("BBB", "9500")])
    desk.run()
    assert [row[2] for row in desk.sent] == [D(10)], desk.waiting.rejection_reason  # $500 left of 10%, past BBB


def test_a_new_peak_is_remembered(db):
    desk = Desk(db, equity="101000", peak="100000")
    desk.run()
    assert desk.trial.trial.peak_equity == 101000


@pytest.mark.parametrize("status", ["running", "paused", "stopped"])
def test_only_what_is_left_is_sold_even_when_the_trial_has_stopped(db, status):
    desk = Desk(db, status=status, exit_reason="horizon")
    desk.run()
    sells = [row for row in desk.sent if row[0] == "sell"]
    # Four of the ten were sold in one earlier order, so this is the second try, for six.
    assert sells == [("sell", "AAA", D(6), D(50), f"trial-exit:{desk.trial.aaa.id}:attempt-2")]
    assert [row[0] for row in desk.sent].count("buy") == (1 if status == "running" else 0)
    desk.sent.clear()
    desk.run()
    assert [row for row in desk.sent if row[0] == "sell"] == []  # the first is still on its way
