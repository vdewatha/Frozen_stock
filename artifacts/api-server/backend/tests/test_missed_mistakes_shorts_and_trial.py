"""Mistakes no test caught in the short pilot's broker checks and a model trial's own loss figures.

Each test was written for a changed line that the older tests let through.
"""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import SecretStr, ValidationError

from app.models.stock_paper import StockPaperStrategyEvidence
from app.services import paper_short_pilot as pilot
from app.services import stock_forward_trial as trials
from app.services.stock_paper_ledger import StockPaperError
from tests.test_missed_mistakes_trial_score import CLOSE, MON, TUE, Trial, at, db  # noqa: F401  (fixture)
from tests.test_paper_short_pilot import ACCOUNT, NOW, Broker, authorization, authorize, order, setup, submit  # noqa: F401

D = Decimal


# --- the short pilot's account is never the main paper account or the live one

@pytest.mark.parametrize("paper,live,allowed", [
    ("long-account", "live-account", True), (ACCOUNT, "live-account", False), ("long-account", ACCOUNT, False)])
def test_hosted_shorts_need_an_account_of_their_own(setup, monkeypatch, paper, live, allowed):
    for name, value in {"environment": "production", "paper_broker_account_id": paper, "live_broker_account_id": live,
                        "short_paper_alpaca_api_key": SecretStr("k"), "short_paper_alpaca_api_secret": SecretStr("s"),
                        "short_paper_broker_account_id": SecretStr(ACCOUNT)}.items():
        monkeypatch.setattr(pilot.settings, name, value)
    if allowed:
        assert pilot._binding(Broker()) == sha256(ACCOUNT.encode()).hexdigest()
    else:
        with pytest.raises(StockPaperError, match="its own dedicated paper account"):
            pilot._binding(Broker())


@pytest.mark.parametrize("field,value", [
    ("dev_paper_broker_account_id", SecretStr("")), ("paper_broker_account_id", "another"),
    ("live_broker_account_id", ACCOUNT)])
def test_local_shorts_need_the_named_development_account(setup, monkeypatch, field, value):
    monkeypatch.setattr(pilot.settings, field, value)
    with pytest.raises(StockPaperError, match="Dedicated development paper account"):
        pilot._binding(Broker())


@pytest.mark.parametrize("equity,allowed", [("2000", True), ("1999.99", False), (True, False), (None, False)])
def test_shorting_needs_two_thousand_dollars(setup, equity, allowed):
    broker = Broker()
    broker.raw_account["equity"] = equity
    check = lambda: pilot._account(broker, sha256(ACCOUNT.encode()).hexdigest(), entry=True)  # noqa: E731
    if allowed:
        assert check()["equity"] == equity
    else:
        with pytest.raises(StockPaperError, match="equity"):
            check()


def test_the_widest_allowed_grant_is_accepted_and_a_larger_order_is_not():
    widest = authorization(symbols=["AAPL", "MSFT", "SPY", "QQQ"], max_order_notional="1000", max_gross_notional="1000")
    assert widest.max_order_notional == widest.max_gross_notional
    with pytest.raises(ValidationError):
        authorization(max_order_notional="1000.01", max_gross_notional="1000")


# --- what the broker reports must be exactly what the pilot did

def reconcile(db, broker):
    return pilot.reconcile_pilot(db, actor="operator:test", gateway=broker, now=NOW)


@pytest.mark.parametrize("position,reason", [
    ({"symbol": None, "qty": "-1", "market_value": "-100"}, "Unexpected long, fractional, or duplicate"),
    ({"symbol": "SPY", "qty": "1", "market_value": "100"}, "Unexpected long, fractional, or duplicate"),
    ({"symbol": "SPY", "qty": "-0.5", "market_value": "-50"}, "Unexpected long, fractional, or duplicate"),
    ({"symbol": "AAPL", "qty": "-1", "market_value": "-100"}, "Unexpected long, fractional, or duplicate"),
    ({"symbol": "SPY", "qty": "-1", "market_value": "0"}, "must be negative"),
    ({"symbol": "SPY", "qty": "-1", "market_value": "100"}, "must be negative"),
])
def test_a_strange_position_stops_the_pilot(setup, position, reason):
    db, broker = setup
    authorize(db, broker)
    broker.fill(submit(db, broker)["client_order_id"])       # one real short of AAPL
    assert reconcile(db, broker)["positions"] == {"AAPL": "-1"}
    broker.raw_positions.append(position)
    with pytest.raises(StockPaperError, match=reason):
        reconcile(db, broker)


def test_a_closed_position_still_listed_at_zero_is_fine(setup):
    db, broker = setup
    authorize(db, broker)
    broker.raw_positions = [{"symbol": "AAPL", "qty": "0", "market_value": "0"}]
    assert reconcile(db, broker)["positions"] in ({}, {"AAPL": "0"})


@pytest.mark.parametrize("sent,refused", [(timedelta(seconds=-1), False), (timedelta(0), True), (timedelta(hours=1), True)])
def test_someone_elses_order_is_allowed_only_from_before_the_grant(setup, sent, refused):
    db, broker = setup
    authorize(db, broker)
    broker.book["old"] = {"id": "old", "client_order_id": "old", "status": "filled", "submitted_at": (NOW + sent).isoformat()}
    if refused:
        with pytest.raises(StockPaperError, match="Foreign broker order after"):
            reconcile(db, broker)
    else:
        reconcile(db, broker)


@pytest.mark.parametrize("ids", [("same", "same"), ("", "b"), (None, "b")])
def test_an_order_list_with_a_repeat_or_a_gap_is_not_trusted(setup, ids):
    db, broker = setup
    authorize(db, broker)
    for index, broker_id in enumerate(ids):
        broker.book[str(index)] = {"id": broker_id, "client_order_id": str(index), "status": "filled",
                                   "submitted_at": (NOW - timedelta(days=1)).isoformat()}
    with pytest.raises(StockPaperError, match="incomplete or duplicated"):
        reconcile(db, broker)


@pytest.mark.parametrize("price", ["0", None])
def test_a_filled_short_without_a_price_is_refused(setup, price):
    db, broker = setup
    authorize(db, broker)
    sent = submit(db, broker)["client_order_id"]
    broker.fill(sent)
    broker.book[sent]["filled_avg_price"] = price
    with pytest.raises(StockPaperError, match="price"):
        reconcile(db, broker)


# --- an account may be given to the pilot only when it is empty, and only for 5% of its value

@pytest.mark.parametrize("positions,orders,allowed", [
    ([], [], True), ([], [{"id": "1", "client_order_id": "x", "status": "filled", "submitted_at": "2026-11-01T15:00:00Z"}], True),
    ([{"symbol": "SPY", "qty": "1"}], [], False), (None, [], False), ([], None, False), ([], ["?"], False),
    ([], [{"id": "1", "client_order_id": "x", "status": "new"}], False), ([], [{"id": "1", "client_order_id": "x"}], False)])
def test_the_pilot_starts_only_on_an_empty_account(setup, positions, orders, allowed):
    db, broker = setup
    broker.positions, broker.orders = lambda: positions, lambda: orders
    if allowed:
        assert authorize(db, broker)["pilot"]["status"] == "active"
    else:
        with pytest.raises(StockPaperError, match="flat account"):
            authorize(db, broker)
        assert db.get(pilot.PaperShortPilot, 1) is None


@pytest.mark.parametrize("equity,allowed", [("20000", True), ("19999.99", False)])
def test_the_pilot_may_short_at_most_five_percent_of_the_account(setup, equity, allowed):
    db, broker = setup
    broker.raw_account["equity"] = equity
    if allowed:
        assert D(authorize(db, broker, max_gross_notional="1000")["pilot"]["max_gross_notional"]) == 1000
    else:
        with pytest.raises(StockPaperError, match="five percent"):
            authorize(db, broker, max_gross_notional="1000")


@pytest.mark.parametrize("changes,allowed", [
    ({"limit_price": "250.00"}, True), ({"limit_price": "250.01"}, False),          # the largest order, $250
    ({"buying_power": "105"}, True), ({"buying_power": "104.99"}, False),           # $100 and the 5% buffer
    ({"equity": "2100"}, True), ({"equity": "2099.99"}, False),                     # 5% of the account is under $105
    ({"held": "-8", "value": "-895"}, True), ({"held": "-8", "value": "-895.01"}, False)])  # $1,000 in all
def test_a_short_stays_inside_every_limit(setup, monkeypatch, changes, allowed):
    db, broker = setup
    authorize(db, broker)
    for name in ("buying_power", "equity"):
        if name in changes:
            broker.raw_account[name] = changes[name]
    if "held" in changes:
        monkeypatch.setattr(pilot, "_inventory", lambda *a, **k: ({"SPY": D(changes["held"])}, -D(changes["value"])))
    request = order(limit_price=changes.get("limit_price", "100.00"))
    if allowed:
        assert submit(db, broker, request)["status"] == "new"
    else:
        with pytest.raises(StockPaperError, match="bounds|buying power"):
            submit(db, broker, request)
        assert broker.posts == []


@pytest.mark.parametrize("quantity,allowed", [(2, True), (3, False)])
def test_the_largest_order_counts_every_share(setup, quantity, allowed):
    db, broker = setup
    authorize(db, broker)                                                           # $250 an order, $100 a share
    if allowed:
        assert submit(db, broker, order(quantity=quantity))["status"] == "new"
    else:
        with pytest.raises(StockPaperError, match="bounds"):
            submit(db, broker, order(quantity=quantity))
        assert broker.posts == []


@pytest.mark.parametrize("moment,stale,allowed", [
    (timedelta(0), 5, True), (timedelta(0), 6, False),             # the broker's clock may be five seconds off
    (timedelta(hours=5) - timedelta(seconds=1), 0, True), (timedelta(hours=5), 0, False), (timedelta(hours=-2), 0, False)])
def test_a_short_needs_the_exchange_to_be_open_by_both_clocks(setup, moment, stale, allowed):
    db, broker = setup
    authorize(db, broker, expires_at=NOW + timedelta(hours=8))
    now = NOW + moment                                                              # 11:00; the session is 9:30 to 16:00
    broker.raw_clock = {"timestamp": (now - timedelta(seconds=stale)).isoformat(), "is_open": True}
    send = lambda: pilot.submit_pilot_order(db, order(), actor="operator:test", gateway=broker, now=now)  # noqa: E731
    if allowed:
        assert send()["status"] == "new"
    else:
        with pytest.raises(StockPaperError, match="during the regular session"):
            send()
        assert broker.posts == []


def test_the_grant_cannot_be_renewed_while_an_order_is_unresolved(setup):
    db, broker = setup
    authorize(db, broker)
    sent = db.get(pilot.PaperShortOrder, submit(db, broker)["client_order_id"])
    broker.book[sent.client_order_id]["status"] = "canceled"                       # the broker is done with it ...
    with patch.object(pilot, "_inventory"), pytest.raises(StockPaperError, match="Unresolved short order"):
        authorize(db, broker)                                                       # ... but the app has not seen that
    sent.active_slot = None
    db.commit()
    assert authorize(db, broker)["pilot"]["status"] == "active"


@pytest.mark.parametrize("grant,switch,actor,allowed", [
    (True, True, "paper-short-scheduler", True), (False, True, "paper-short-scheduler", False),
    (True, False, "paper-short-scheduler", False), (True, True, "operator:test", False)])
def test_the_schedule_shorts_only_with_its_own_grant_switch_and_name(setup, monkeypatch, grant, switch, actor, allowed):
    db, broker = setup
    authorize(db, broker, automated=grant)
    monkeypatch.setattr(pilot.settings, "dev_paper_shorts_automation_enabled", switch)
    db.info["short_automation"] = True
    row = db.get(pilot.PaperShortPilot, 1)
    if allowed:
        pilot._entry_risk(db, row, actor, NOW)
    else:
        with pytest.raises(StockPaperError, match="Standing paper automation authority"):
            pilot._entry_risk(db, row, actor, NOW)


def test_an_order_without_a_grant_for_this_account_is_refused(setup):
    db, broker = setup
    with pytest.raises(StockPaperError, match="No account-specific short pilot authorization"):
        submit(db, broker)
    authorize(db, broker)
    db.get(pilot.PaperShortPilot, 1).account_sha256 = "another"
    db.commit()
    with pytest.raises(StockPaperError, match="No account-specific short pilot authorization"):
        submit(db, broker)
    assert broker.posts == []


# --- a trial's largest loss, marked at each close.  The trial bought $1,000 of AAA and $500 of BBB on
# Monday; AAA closed 10% lower and BBB was sold $10 lower, so it was $110 down. On Tuesday it ended up $70.

def curve(trial, as_of=CLOSE):
    trial.db.commit()
    return trials._trial_equity_curve_max_drawdown(trial.db, trial.trial, as_of)


def test_the_largest_loss_is_measured_at_the_close(db):
    assert curve(Trial(db)) == D("0.0011")


@pytest.mark.parametrize("as_of,expected", [
    (at(MON, 20, 59), None), (at(MON, 21), D("0.0011")), (at(TUE, 20, 59), D("0.0011"))])
def test_a_day_counts_once_it_has_closed(db, as_of, expected):
    assert curve(Trial(db), as_of) == expected


@pytest.mark.parametrize("began,expected", [(at(MON, 14, 30), D("0.0011")), (at(MON, 14, 31), D("0"))])
def test_a_day_already_under_way_when_the_trial_began_does_not_count(db, began, expected):
    trial = Trial(db)
    trial.trial.baseline_at = began
    assert curve(trial) == expected


@pytest.mark.parametrize("field", ["baseline_equity", "baseline_at"])
def test_without_a_starting_point_the_loss_is_unknown(db, field):
    trial = Trial(db)
    setattr(trial.trial, field, None)
    assert curve(trial) is None


def test_no_more_days_than_the_trial_has(db):
    trial = Trial(db, policy={"regular_sessions": 1}, aaa_last="1", aaa_exits=())
    assert curve(trial) == D("0.0011")  # Tuesday's crash is after the trial


def test_another_trials_sale_is_not_counted(db):
    trial = Trial(db)
    trial.order("AAA", "sell", [("50", "1", at(MON, 18))], lot_id=999)
    assert curve(trial) == D("0.0011")


def test_a_fill_at_the_bell_belongs_to_that_day(db):
    trial = Trial(db, aaa_exits=(("10", "80", 15),))
    trial.lot("AAA", trial.slots[2], [("10", "190", at(MON, 21))], [])
    assert curve(trial, at(MON, 21)) == D("0.0111")  # $110, and ten shares bought $100 above the close


# --- the losing streak that stops a trial's buys

@pytest.mark.parametrize("last,known,streak", [
    ("110", True, 0),                        # a win ends it
    ("99", True, 2),                         # two losses running
    ("100.1", True, 2),                      # up $1, but $2 of known costs: still a loss
    ("100.1", False, 0), ("100", False, 0),  # costs unknown: the price alone decides, and flat is not a loss
    ("100.2", True, 0),                      # exactly covers its costs
])
def test_the_losing_streak_counts_costs(db, last, known, streak):
    trial = Trial(db, aaa_exits=(("10", last, 16),), cost_known=known)
    with patch.object(trials, "active_paper_account", return_value=SimpleNamespace(equity=D(100000))), \
         patch.object(trials, "_trial_approved_loss_limit", return_value=D("0.02")):
        assert trials._evidence_allows_trade(db, trial.trial, {}, CLOSE) == (True, None)
    assert db.query(StockPaperStrategyEvidence).one().consecutive_losses == streak


def test_without_an_account_the_trial_may_not_trade(db):
    trial = Trial(db)
    with patch.object(trials, "active_paper_account", return_value=None):
        assert trials._evidence_allows_trade(db, trial.trial, {}, CLOSE) == (False, "missing_account_baseline")


@pytest.mark.parametrize("equity,peak,allowed", [
    ("98000", "100000", True), ("97999.99", "100000", False),  # 2% down is the limit itself; a cent more is over it
    ("100000", None, False), ("100000", "0", False)])          # no known peak: the loss is unknown, so no
def test_a_trial_past_its_loss_limit_may_not_trade(db, equity, peak, allowed):
    trial = Trial(db)
    trial.trial.peak_equity = D(peak) if peak else None
    with patch.object(trials, "active_paper_account", return_value=SimpleNamespace(equity=D(equity))), \
         patch.object(trials, "_trial_approved_loss_limit", return_value=D("0.02")):
        answer = trials._evidence_allows_trade(db, trial.trial, {}, CLOSE)
    assert answer == ((True, None) if allowed else (False, "forward_drawdown_limit_exceeded"))
    assert db.query(StockPaperStrategyEvidence).count() == (1 if allowed else 0)


# --- what a stopped trial sells: every share still held, or still being bought, and nothing else

@pytest.mark.parametrize("sold,entry_status,intent", [
    ("10", "filled", "horizon"),     # the first reason is kept
    ("4", "filled", "horizon"), (None, "filled", "operator_stop"), (None, "new", "operator_stop"),
    (None, "cancelled", "operator_stop")])
def test_a_stopped_trial_marks_what_it_still_holds_for_sale(db, sold, entry_status, intent):
    trial = Trial(db, aaa_exits=((sold, "105", 15),) if sold else ())
    if sold:
        trial.aaa.exit_reason, trial.aaa.exit_decided_at = "horizon", at(TUE, 14)
    db.get(trials.StockPaperOrder, trial.aaa.entry_order_id).status = entry_status
    trials._ensure_exit_intents(db, trial.trial, "operator_stop", CLOSE)
    assert trial.aaa.exit_reason == intent
    assert trial.aaa.exit_decided_at == (at(TUE, 14) if sold else CLOSE)
    if sold:
        assert trial.aaa.exit_status == ("closed" if sold == "10" else "filled")


@pytest.mark.parametrize("status,bought,intent", [
    ("cancelled", False, None), ("rejected", False, None), ("new", False, "operator_stop"), ("cancelled", True, "operator_stop")])
def test_an_order_that_never_bought_anything_leaves_nothing_to_sell(db, status, bought, intent):
    trial = Trial(db, aaa_exits=())
    if not bought:
        for fill in db.query(trials.StockPaperFill).filter_by(order_id=trial.aaa.entry_order_id):
            db.delete(fill)
    db.get(trials.StockPaperOrder, trial.aaa.entry_order_id).status = status
    trials._ensure_exit_intents(db, trial.trial, "operator_stop", CLOSE)
    assert trial.aaa.exit_reason == intent


@pytest.mark.parametrize("policy,sold,order_status,stopped,expected", [
    ("flatten", "10", "filled", True, "flattened"), ("flatten", "4", "filled", True, "flatten_pending"),
    ("flatten", "10", "partially_filled", True, "flatten_pending"), ("flatten", "10", "filled", False, "not_stopped"),
    ("reduce", "4", "filled", True, "reduced"), ("reduce", "4", "partially_filled", True, "reduction_pending"),
    ("hold", None, None, True, "held")])
def test_what_is_said_about_a_stopped_trials_shares(db, policy, sold, order_status, stopped, expected):
    trial = Trial(db, status="stopped" if stopped else "running", bbb_exit="49", policy={"remaining_position_policy": policy},
                  aaa_exits=((sold, "105", 15),) if sold else ())
    if sold:
        db.get(trials.StockPaperOrder, trial.aaa.exit_order_id).status = order_status
    if policy == "reduce":  # one lot only: the other's finished sale would answer for it
        db.delete(trial.bbb)
        db.flush()
    trial.account.reconciliation_required = False
    with patch.object(trials, "active_paper_account", return_value=trial.account):
        told = trials.trial_position_handling_projection(db, trial.trial)
    assert told["handling_status"] == expected
    assert told["new_entries_stopped"] is stopped


@pytest.mark.parametrize("missing", ["open_at", "close_at", "entry_cost"])
def test_without_a_trades_times_or_cost_there_is_no_benchmark_to_beat(missing):
    trade = {"open_at": at(MON, 15), "close_at": at(TUE, 15), "entry_cost": D(1000)}
    assert trials.benchmark_matched_pnl([trade], D("0.1"), [MON, TUE]) == D(50)
    assert trials.benchmark_matched_pnl([trade | {missing: None}], D("0.1"), [MON, TUE]) is None


def test_the_evidence_that_allows_a_buy_is_renewed_each_day(db):
    trial = Trial(db)
    with patch.object(trials, "active_paper_account", return_value=SimpleNamespace(equity=D(100000))), \
         patch.object(trials, "_trial_approved_loss_limit", return_value=D("0.02")):
        for now in (CLOSE, CLOSE + timedelta(days=1)):
            assert trials._evidence_allows_trade(db, trial.trial, {}, now) == (True, None)
            kept = db.query(StockPaperStrategyEvidence).one()
            assert (kept.observed_at, kept.expires_at) == (now, now + timedelta(days=1))
            assert (kept.provenance["trial_id"], kept.provenance["evidence_count"]) == ("trial", 4)


# --- starting a trial again: the same model, and the loss still measured from the highest value so far

def resume(db, trial, equity="99000", now=None):
    """Resume with a healthy account and feed; the model's own files are not read."""
    trial.account.equity, trial.trial.status, trial.account.reconciliation_required = D(equity), "paused", False
    db.commit()
    with patch.object(trials, "validate_trial_artifact", lambda *a: {}), \
            patch.object(trials, "trial_feed_preflight", lambda *a, **k: {"ready": True}), \
            patch.object(trials, "active_paper_account", return_value=trial.account):
        return trials.start_trial(db, "trial")


@pytest.mark.parametrize("before,equity,after", [("100000", "99000", "100000"), ("100000", "101000", "101000"), (None, "99000", "99000")])
def test_a_resumed_trial_keeps_its_highest_value(db, before, equity, after):
    trial = Trial(db)
    trial.trial.peak_equity, trial.trial.pause_reason = before and D(before), "operator"
    started = trial.trial.started_at
    row = resume(db, trial, equity)
    assert (row.status, row.peak_equity, row.baseline_equity, row.pause_reason) == ("running", D(after), D(100000), None)
    assert row.started_at == started  # the window does not begin anew


@pytest.mark.parametrize("policy", [{"paper_only": False}, {"live_authorized": True}])
def test_a_trial_that_is_not_paper_only_never_starts(db, policy):
    row = resume(db, Trial(db, policy=policy))
    assert (row.status, row.blocked_reason) == ("blocked", "Trial policy is not paper-only")


@pytest.mark.parametrize("change,reason", [
    (None, None), ({"binding_sha256": "x"}, "binding hash"),
    ({"snapshot": "other"}, "unavailable"), ({"model_hash": "x"}, "lineage has changed"), ({"snapshot_id": "x"}, "lineage has changed")])
def test_a_trial_runs_only_the_model_it_was_approved_with(db, change, reason):
    trial = Trial(db)
    binding, change = db.get(trials.StockPaperModelBinding, 1), change or {}
    binding.binding_sha256 = change.get("binding_sha256", "bind")
    if "snapshot" in change:
        db.get(trials.StockModelRegistry, "run").snapshot_id = change["snapshot"]
    lineage = {**trial.trial.lineage, "policy_sha256": trials._hash(trial.trial.policy)}
    trial.trial.lineage = {**lineage, **{k: change[k] for k in ("model_hash", "snapshot_id") if k in change}}
    db.flush()
    with patch.object(trials, "validate_registered_stock_model", lambda *a: {"ok": 1}), patch.object(trials, "_dataset_from_record", lambda row: row):
        if reason is None:
            assert trials.validate_trial_artifact(db, trial.trial) == {"ok": 1}
        else:
            with pytest.raises(trials.StockTrainingError, match=reason):
                trials.validate_trial_artifact(db, trial.trial)


@pytest.mark.parametrize("now,status", [(CLOSE - timedelta(seconds=1), "running"), (CLOSE, "stopped")])
def test_a_trial_cannot_be_resumed_once_its_approved_hours_are_over(db, now, status):
    trial = Trial(db)
    with patch.object(trials, "_trial_approved_bounds", lambda *a: (at(MON, 14), CLOSE)), patch.object(trials, "_now", lambda: now):
        row = resume(db, trial)
    assert (row.status, row.stopped_at) == (status, now if status == "stopped" else None)


@pytest.mark.parametrize("policy", ["reduce", "flatten"])
@pytest.mark.parametrize("held,finished", [(None, True), ("ZZZ", True), ("AAA", False)])
def test_a_stopped_trial_is_finished_only_when_the_account_holds_none_of_its_stocks(db, policy, held, finished):
    trial = Trial(db, status="stopped", policy={"remaining_position_policy": policy}, aaa_exits=())
    for lot in (trial.aaa, trial.bbb):  # no trade of its own left to go by
        db.delete(lot)
    if held:
        db.add(trials.StockPaperPosition(account_id=1, symbol=held, quantity=D(1), average_entry_price=D(1), observed_at=CLOSE, raw_payload={}))
    trial.account.reconciliation_required = False
    db.flush()
    with patch.object(trials, "active_paper_account", return_value=trial.account):
        told = trials.trial_position_handling_projection(db, trial.trial)["handling_status"]
    assert told == {"reduce": ("reduction_pending", "reduced"), "flatten": ("flatten_pending", "flattened")}[policy][finished]


@pytest.mark.parametrize("strategy,status,exposed", [(1, "new", True), (2, "new", False), (1, "canceled", False)])
def test_only_a_trials_own_waiting_order_counts_as_exposure(db, strategy, status, exposed):
    trial = Trial(db)
    trial.trial.strategy_id = 1
    db.flush()
    assert trials._trial_has_managed_exposure(db, trial.trial) is False
    order = trial.order("AAA", "buy", [])
    order.strategy_id, order.status = strategy, status
    db.flush()
    assert trials._trial_has_managed_exposure(db, trial.trial) is exposed
