"""The safety monitor's own alarms, each at the exact edge of its limit (12-31 deliberate-mistake run).

Until now every test of the monitor replaced its loss, exposure, turnover and
account checks with a stand-in, so a check that had stopped noticing would have
passed.  These use a real database.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models import (
    ModelPrediction,
    Notification,
    RiskRule,
    StockMonitoringBreach,
    StockPaperRecoveryEvent,
    StockPaperRecoveryState,
)
from app.models.stock_paper import (
    StockPaperAccount,
    StockPaperEquitySnapshot,
    StockPaperFill,
    StockPaperOrder,
    StockPaperPosition,
)
from app.services import stock_monitoring as monitor
from app.services.target_weight_book import SOURCE as SLOW_BOOK
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401  (fixture)

D = Decimal
NOON = datetime(2026, 10, 27, 16, 0, tzinfo=UTC)  # a Tuesday, 12:00 in New York
MIDNIGHT = NOON.replace(hour=4)


@pytest.fixture()
def desk(sqlite_db):  # noqa: F811
    """A reconciled account worth 10,000, seen one minute ago; VOO and SGOV are the slow book."""
    db = sqlite_db
    account = _seed_account(db, equity="10000", last_equity="10000")
    account.reconciliation_required, account.last_reconciled_at = False, NOON - timedelta(minutes=1)
    other = StockPaperAccount(broker_account_id="someone-else", cash=D("1"), buying_power=D("1"), equity=D("1"), last_equity=D("1"),
                              status="reconciled", raw_payload={})
    db.add(other)
    db.commit()
    with patch.object(monitor, "active_paper_account", return_value=account), \
            patch("app.services.target_weight_book.book_symbols", return_value=frozenset({"VOO", "SGOV"})):
        yield SimpleNamespace(db=db, account=account, other=other, n=0)


def _holds(desk, symbol, value, account=None, quantity="1"):
    desk.db.add(StockPaperPosition(account_id=(account or desk.account).id, symbol=symbol, quantity=D(quantity), market_value=D(value),
                                   observed_at=NOON, raw_payload={}))


def _fill(desk, symbol, price, *, quantity="1", side="buy", source="manual_control_room", at=NOON, limit=None, account=None, order_type="limit"):
    desk.n += 1
    owner = (account or desk.account).id
    order = StockPaperOrder(account_id=owner, client_order_id=f"c{desk.n}", symbol=symbol, side=side, quantity=D(quantity), status="filled",
                            source=source, limit_price=limit and D(limit), order_type=order_type)
    desk.db.add(order)
    desk.db.flush()
    desk.db.add(StockPaperFill(account_id=owner, order_id=order.id, broker_activity_id=f"a{desk.n}", symbol=symbol, side=side,
                               quantity=D(quantity), price=D(price), filled_at=at, raw_payload={}))


def _worth(desk, equity, at, account=None):
    desk.db.add(StockPaperEquitySnapshot(account_id=(account or desk.account).id, cash=D("0"), equity=D(equity), buying_power=D("0"),
                                         observed_at=at, raw_payload={}))


def _risk(desk, key, now=NOON):
    desk.db.commit()
    return {check["key"]: check for check in monitor._stock_risk_metrics(desk.db, now)}[key]


# ---------------------------------------------------------------- what the account holds

@pytest.mark.parametrize("value,status", [("849", "clear"), ("850", "warning"), ("999", "warning"), ("1000", "breach")])
def test_one_stock_may_not_grow_beyond_its_share(desk, value, status):
    _holds(desk, "AAA", value)
    _holds(desk, "BBB", "10")
    _holds(desk, "VOO", "5000")  # the slow book is held to its own targets
    _holds(desk, "SOLD", "9000", quantity="0")
    _holds(desk, "ELSE", "9000", account=desk.other)
    check = _risk(desk, "risk.concentration")
    assert (check["status"], check["value"]["concentration"], check["action_scope"]) == (status, int(value) / 10000, "safety")


@pytest.mark.parametrize("slot,slow,status", [
    ("100", "9800", "clear"), ("100", "9900", "breach"), ("8499", "1000", "clear"), ("8500", "1000", "warning"), ("9000", "1000", "breach")])
def test_everything_held_together_stays_within_the_account(desk, slot, slow, status):
    """Warned on the share of the slot strategies; stopped on everything held."""
    _holds(desk, "AAA", slot)
    _holds(desk, "VOO", slow)
    assert _risk(desk, "risk.exposure")["status"] == status


@pytest.mark.parametrize("value,status", [("8499", "clear"), ("8500", "warning"), ("10000", "breach")])
def test_without_a_slow_book_all_holdings_count_for_the_warning(desk, value, status):
    _holds(desk, "VOO", value)
    with patch("app.services.target_weight_book.book_symbols", return_value=frozenset()):
        assert _risk(desk, "risk.exposure")["status"] == status


def test_an_account_worth_nothing_has_no_measurable_risk(desk):
    desk.account.equity = D("0")
    _holds(desk, "AAA", "100")
    desk.db.commit()
    assert {check["status"] for check in monitor._stock_risk_metrics(desk.db, NOON)} == {"unknown"}


# ---------------------------------------------------------------- what happened today

@pytest.mark.parametrize("equity,status", [("9746", "clear"), ("9745", "warning"), ("9701", "warning"), ("9700", "breach"), ("11000", "clear")])
def test_the_loss_since_midnight_is_noticed(desk, equity, status):
    _worth(desk, "20000", MIDNIGHT - timedelta(seconds=1))  # yesterday
    _worth(desk, "15000", MIDNIGHT, account=desk.other)
    _worth(desk, "9900", NOON - timedelta(hours=1))
    _worth(desk, "10000", MIDNIGHT)  # the day starts here
    desk.account.equity = D(equity)
    assert _risk(desk, "risk.daily_loss")["status"] == status


def test_without_a_reading_today_the_loss_is_unknown_not_fine(desk):
    _worth(desk, "20000", MIDNIGHT - timedelta(seconds=1))
    assert _risk(desk, "risk.daily_loss")["status"] == "unknown"


@pytest.mark.parametrize("value,status", [("2499", "clear"), ("2500", "warning"), ("4999", "warning"), ("5000", "breach")])
def test_a_day_of_much_trading_is_noticed(desk, value, status):
    half = D(value) / 2
    _fill(desk, "AAA", half)
    _fill(desk, "AAA", half / 2, quantity="2", side="sell", at=NOON - timedelta(days=1))
    _fill(desk, "AAA", "9000", at=NOON - timedelta(days=1, seconds=1))
    _fill(desk, "VOO", "9000", source=SLOW_BOOK)
    _fill(desk, "AAA", "9000", account=desk.other)
    assert _risk(desk, "risk.turnover")["status"] == status


@pytest.mark.parametrize("swing,status", [("0.049", "clear"), ("0.051", "warning"), ("0.099", "warning"), ("0.101", "breach")])
def test_a_jumpy_account_is_noticed(desk, swing, status):
    """The account moves up and down by the same share, so the spread of its moves is that share."""
    worth, minute = D("10000"), 0
    _worth(desk, worth, MIDNIGHT)
    for minute in range(1, 7):
        worth *= 1 + D(swing) * (1 if minute % 2 else -1)
        _worth(desk, worth, MIDNIGHT + timedelta(minutes=minute))
    assert _risk(desk, "risk.volatility")["status"] == status


def test_too_few_readings_say_nothing_about_swings(desk):
    for minute in range(5):
        _worth(desk, 10000 * (1 + minute % 2), MIDNIGHT + timedelta(minutes=minute))
    assert _risk(desk, "risk.volatility")["status"] == "unknown"
    _worth(desk, 20000, MIDNIGHT + timedelta(minutes=5))
    assert _risk(desk, "risk.volatility")["status"] == "breach"


def test_the_owners_own_limits_are_used(desk):
    desk.db.add_all([RiskRule(name="old", is_active=False, value={"max_symbol_exposure": 0.9}),
                     RiskRule(name="now", is_active=True, value={"max_symbol_exposure": 0.02, "max_daily_drawdown": 0.01, "max_total_exposure": 0.05})])
    _holds(desk, "AAA", "200")
    _holds(desk, "VOO", "300")
    _worth(desk, "10000", MIDNIGHT)
    desk.account.equity = D("9900")
    assert [_risk(desk, f"risk.{name}")["status"] for name in ("concentration", "daily_loss", "exposure")] == ["breach"] * 3


def test_a_missing_account_is_unknown(desk):
    with patch.object(monitor, "active_paper_account", return_value=None):
        assert [check["status"] for check in monitor._stock_risk_metrics(desk.db, NOON) + monitor._broker_reconciliation_health(desk.db, NOON)] == ["unknown"] * 2


# ---------------------------------------------------------------- prices paid

@pytest.mark.parametrize("side,price,status", [
    ("buy", "100.49", "clear"), ("buy", "100.5", "warning"), ("buy", "101", "breach"), ("buy", "90", "clear"),
    ("sell", "99.51", "clear"), ("sell", "99.5", "warning"), ("sell", "99", "breach"), ("sell", "110", "clear")])
def test_a_price_worse_than_asked_for_is_noticed(desk, side, price, status):
    for _ in range(2):  # one bad fill in a quiet week is not a pattern, two are
        _fill(desk, "AAA", price, side=side, limit="100", at=NOON - timedelta(days=7))
    _fill(desk, "AAA", "200", limit="100", at=NOON - timedelta(days=7, seconds=1))
    _fill(desk, "AAA", "50", side="sell")  # a stop has no asking price
    desk.db.commit()
    check = monitor._execution_divergence(desk.db, NOON)
    assert (check["status"], check["action_scope"]) == (status, "safety")


# ---------------------------------------------------------------- the account itself

@pytest.mark.parametrize("change,broker,reconciliation", [
    ({}, "clear", "clear"),
    ({"last_reconciled_at": NOON - timedelta(minutes=10)}, "clear", "clear"),
    ({"last_reconciled_at": NOON - timedelta(minutes=10, seconds=1)}, "clear", "breach"),
    ({"last_reconciled_at": None}, "clear", "breach"),
    ({"reconciliation_required": True}, "clear", "breach"),
    ({"status": "halted"}, "breach", "breach"),
])
def test_an_account_that_is_halted_or_not_compared_is_noticed(desk, change, broker, reconciliation):
    for field, value in change.items():
        setattr(desk.account, field, value)
    desk.db.commit()
    checks = monitor._broker_reconciliation_health(desk.db, NOON)
    assert [(check["status"], check["action_scope"]) for check in checks] == [(broker, "safety"), (reconciliation, "safety")]


@pytest.mark.parametrize("health,status", [
    ({"healthy": True}, "clear"), ({"healthy": False}, "breach"), ({"healthy": True, "recent_unresolved_failures": ["job"]}, "breach")])
def test_missing_workers_are_noticed(desk, health, status):
    with patch("app.services.readiness._scheduler_health", return_value={"worker_count": 1, "beat_count": 1, **health}):
        assert monitor._worker_scheduler_health(desk.db)[0]["status"] == status


# ---------------------------------------------------------------- the clock

@pytest.mark.parametrize("hour,minute,grace,closed", [
    (12, 59, False, True), (13, 0, False, False), (13, 29, False, False), (13, 30, True, False), (13, 39, True, False),
    (13, 40, False, False), (19, 59, False, False), (20, 0, False, True)])
def test_the_monitor_knows_when_the_market_is_open(hour, minute, grace, closed, monkeypatch):
    monkeypatch.setattr(settings, "paper_monitor_open_feed_grace_minutes", 10)  # the tests' own settings switch it off
    at = NOON.replace(hour=hour, minute=minute)
    assert (monitor._in_open_feed_grace(at), monitor._market_closed_for_monitoring(at)) == (grace, closed)
    saturday = at + timedelta(days=4)
    assert (monitor._in_open_feed_grace(saturday), monitor._market_closed_for_monitoring(saturday)) == (False, True)


# ---------------------------------------------------------------- from an alarm to a pause

LOSS = monitor._check("risk.daily_loss", "risk", "daily_loss", "breach", "loss", action_scope="safety")


def _seen(desk, check, at, floor=None):
    state = monitor._persist_breach(desk.db, check, at, floor)
    desk.db.commit()
    return state["status"], state["consecutive_count"]


@pytest.mark.parametrize("gap,expected", [(20, ("persistent", 2)), (21, ("observed", 1))])
def test_two_alarms_within_twenty_minutes_count_as_lasting(desk, gap, expected):
    assert _seen(desk, LOSS, NOON) == ("observed", 1)
    row = desk.db.query(StockMonitoringBreach).one()
    assert row.severity == "warning"
    assert _seen(desk, LOSS, NOON + timedelta(minutes=gap)) == expected
    assert row.severity == ("critical" if expected[0] == "persistent" else "warning")
    first = NOON if expected[0] == "persistent" else NOON + timedelta(minutes=gap)
    assert row.first_observed_at.replace(tzinfo=UTC) == first


@pytest.mark.parametrize("floor,expected", [(-1, ("persistent", 2)), (0, ("observed", 1)), (1, ("observed", 1))])
def test_an_alarm_from_before_the_owners_check_does_not_count(desk, floor, expected):
    _seen(desk, LOSS, NOON)
    assert _seen(desk, LOSS, NOON + timedelta(minutes=5), NOON + timedelta(minutes=floor)) == expected


@pytest.mark.parametrize("between,status", [("clear", "cleared"), ("unknown", "unknown"), ("warning", "cleared")])
def test_a_quiet_reading_in_between_starts_the_count_again(desk, between, status):
    _seen(desk, LOSS, NOON)
    assert _seen(desk, {**LOSS, "status": between}, NOON + timedelta(minutes=1)) == (status, 0)
    assert _seen(desk, LOSS, NOON + timedelta(minutes=2)) == ("observed", 1)


@pytest.fixture()
def run(desk):
    """The whole monitor with one chosen set of checks; the clock is ``run.now``."""
    db = desk.db
    state = SimpleNamespace(now=NOON, db=db, checks=[LOSS])
    db.add(RiskRule(name="now", is_active=True, value={"kill_switch_enabled": False}))
    db.add(StockPaperRecoveryState(id=1, status="armed", flatten_policy="none", updated_by="test"))
    db.commit()
    quiet = monitor._check("x", "x", "x", "clear", "x")

    def go(minutes=0):
        state.now += timedelta(minutes=minutes)
        return monitor.run_stock_monitoring(db)

    state.go = go
    with patch.object(monitor, "_now", side_effect=lambda: state.now), patch.object(monitor, "_distribution_drift", return_value=[]), \
            patch.object(monitor, "_performance_drift", return_value={**quiet, "key": "model.performance"}), \
            patch.object(monitor, "_freshness_and_provenance", return_value={**quiet, "key": "data"}), \
            patch.object(monitor, "_execution_divergence", return_value={**quiet, "key": "execution"}), \
            patch.object(monitor, "_stock_risk_metrics", side_effect=lambda *_: state.checks), \
            patch.object(monitor, "_broker_reconciliation_health", return_value=[]), patch.object(monitor, "_worker_scheduler_health", return_value=[]), \
            patch.object(monitor.vm_memory, "read_memory", return_value=None), patch.object(monitor.vm_memory, "memory_check", return_value=None), \
            patch.object(monitor, "boot_identity", return_value=None), patch.object(monitor, "_restart_warmup_action", return_value=None):
        yield state


def _paused(run):
    run.db.expire_all()
    return run.db.get(StockPaperRecoveryState, 1).status == "cooldown"


def test_a_lasting_loss_pauses_trading_once_and_says_why(run):
    assert run.go()["actions"] == [] and not _paused(run)
    action, = run.go(5)["actions"]
    event = run.db.query(StockPaperRecoveryEvent).filter_by(action="pause", actor="stock_monitor").one()
    assert (action["action"], action["reasons"], action["recovery_event_id"]) == ("pause_stock_path", ["risk.daily_loss"], event.id)
    assert _paused(run) and run.db.query(RiskRule).one().value["kill_switch_enabled"] is True
    alert, = run.db.query(Notification).filter_by(source="stock_monitoring").all()
    assert (alert.severity, alert.title, alert.status) == ("critical", "Stock paper trading paused", "open") and "risk.daily_loss" in alert.message
    again, = run.go(5)["actions"]
    assert again["deduplicated"] is True and again["recovery_event_id"] == event.id
    assert run.db.query(StockPaperRecoveryEvent).filter_by(action="pause", actor="stock_monitor").count() == 1


@pytest.mark.parametrize("scope,status", [("model", "breach"), ("none", "breach"), ("safety", "warning"), ("safety", "unknown"), ("safety", "clear")])
def test_only_a_lasting_breach_of_a_safety_check_pauses(run, scope, status):
    run.checks = [{**LOSS, "action_scope": scope, "status": status}]
    for _ in range(3):
        result = run.go(5)
    assert result["actions"] == [] and not _paused(run)
    assert result["status"] == {"unknown": "warning"}.get(status, status)


@pytest.mark.parametrize("key,night", [("health.broker", True), ("health.reconciliation", True), ("data.freshness_provenance", True), ("risk.daily_loss", False)])
def test_at_night_only_a_late_feed_or_account_may_wait(run, key, night, monkeypatch):
    monkeypatch.setattr(settings, "paper_monitor_offhours_deferral_enabled", True)
    run.checks = [{**LOSS, "key": key}]
    run.now = NOON.replace(hour=7)  # 03:00 in New York
    run.go()
    action, = run.go(5)["actions"]
    assert action["action"] == ("offhours_deferral" if night else "pause_stock_path") and _paused(run) is not night
    if night:
        run.now = NOON.replace(hour=12, minute=55)
        run.go()
        assert not _paused(run)
        assert run.go(5)["actions"][0]["action"] == "pause_stock_path" and _paused(run)  # 30 minutes before the open


def test_waiting_at_night_can_be_switched_off(run):
    run.checks = [{**LOSS, "key": "health.broker"}]
    run.now = NOON.replace(hour=7)
    with patch.object(settings, "paper_monitor_offhours_deferral_enabled", False):
        run.go()
        run.go(5)
    assert _paused(run)


def test_an_old_pause_alert_is_reused_while_it_is_open(run):
    run.db.add(Notification(category="stock_monitoring", severity="warning", source="stock_monitoring", entity_type="stock_paper", status="open",
                            title="old", message="old"))
    run.db.commit()
    run.go()
    run.go(5)
    alert, = run.db.query(Notification).filter_by(source="stock_monitoring").all()
    assert (alert.severity, alert.title) == ("critical", "Stock paper trading paused")


# ---------------------------------------------------------------- the model's forecasts

def _forecasts(desk, recent, before, *, feature=(0.0, 0.0), days_before=10, stocks=10):
    """The newest three sessions average ``recent``, the ``days_before`` before them ``before``; even older ones must not count."""
    from datetime import date

    groups = [(3, recent, feature[0]), (days_before, before, feature[1]), (4 if days_before == 10 else 0, 0.99, 99.0)]
    day = 0
    for count, mean, level in groups:
        for _ in range(count):
            for stock in range(stocks):
                swing = 1 if stock % 2 else -1  # the feature moves one up, one down around its level
                desk.db.add(ModelPrediction(symbol=f"S{stock}", prediction_date=date(2026, 10, 27) - timedelta(days=day), horizon_days=5,
                                            probability_up=D(str(mean)), probability_down=1 - D(str(mean)), expected_return=D("0"), source="t",
                                            features={"deep": {"x": level + swing}, "macro_context": {"y": level * 50}, "note": "text", "flag": True},
                                            created_at=datetime(2026, 10, 27, 12) - timedelta(days=day)))
            day += 1
    desk.db.commit()
    return {check["key"]: check for check in monitor._distribution_drift(desk.db)}


@pytest.mark.parametrize("recent,status", [("0.5990", "clear"), ("0.6010", "warning"), ("0.6990", "warning"), ("0.7001", "breach"), ("0.2999", "breach")])
def test_forecasts_that_lean_another_way_are_noticed(desk, recent, status):
    check = _forecasts(desk, recent, "0.5000")["model.prediction_distribution"]
    assert (check["status"], check["action_scope"], check["details"]["evidence"]) == (status, "model", {"key": "2026-10-27"})
    assert check["value"]["absolute_mean_shift"] == pytest.approx(abs(float(recent) - 0.5))


@pytest.mark.parametrize("level,status", [(1.9, "clear"), (2.1, "warning"), (2.9, "warning"), (3.1, "breach"), (-3.1, "breach")])
def test_inputs_far_from_their_usual_range_are_noticed(desk, level, status):
    check = _forecasts(desk, "0.5", "0.5", feature=(level, 0.0))["model.input_features"]
    assert check["status"] == status and list(check["value"]["features"]) == ["deep.x"]


@pytest.mark.parametrize("days_before,stocks,known", [(5, 4, True), (4, 4, False), (5, 3, False)])
def test_too_few_forecasts_say_nothing(desk, days_before, stocks, known):
    checks = _forecasts(desk, "0.9", "0.1", feature=(9.0, 0.0), days_before=days_before, stocks=stocks)
    assert {check["status"] for check in checks.values()} == ({"breach"} if known else {"unknown"})


# ---------------------------------------------------------------- prices arriving

@pytest.mark.parametrize("change,bad", [
    ({}, False), ({"execution_status": "market_closed"}, False), ({"execution_status": "stale"}, True), ({"entitlement_state": "unverified"}, True),
    ({"exchange_timestamp": None}, True), ({"execution_status": None, "status": "stale"}, True)])
def test_a_stock_is_ready_only_with_a_fresh_trusted_price(desk, change, bad):
    from app.models import Asset

    good = {"status": "ready", "execution_status": "ready", "entitlement_state": "verified", "exchange_timestamp": NOON}
    names = [f"S{k}" for k in range(10)]
    desk.db.add_all([Asset(symbol=name, asset_type="stock", is_active=True) for name in names])
    desk.db.commit()
    for broken, status in ((1, "warning"), (10, "breach")):
        feed = {name: good | (change if k < broken else {}) for k, name in enumerate(names)}
        with patch.object(settings, "paper_execution_symbols", names), patch.object(monitor, "feed_statuses", return_value=feed), \
                patch.object(monitor, "feed_status", side_effect=AssertionError("asked twice")), \
                patch("app.services.trading_universe.never_ingested_symbols", return_value=[]):
            check = monitor._freshness_and_provenance(desk.db, NOON)
        assert check["status"] == (status if bad else "clear"), check
        assert check["value"]["failed_symbols"] == (names[:broken] if bad else []) and check["action_scope"] == "safety"


# ---------------------------------------------------------------- a model that got worse

def test_a_lasting_model_breach_demotes_the_model_in_use_and_never_pauses(run):
    from app.models import (
        AuditLog,
        StockModelLifecycleState,
        StockPaperBindingState,
        StockPaperModelBinding,
    )

    run.checks = [{**LOSS, "key": "model.x", "action_scope": "model"}]
    found = {StockPaperBindingState: SimpleNamespace(active_binding_id=3), StockPaperModelBinding: SimpleNamespace(model_run_id=8),
             StockModelLifecycleState: SimpleNamespace(lifecycle_state="champion")}
    real = run.db.get

    def get(model, key, **options):
        return found[model] if model in found else real(model, key, **options)

    with patch.object(run.db, "get", side_effect=get), patch.object(monitor, "transition_stock_model_lifecycle") as demote:
        assert run.go()["actions"] == []
        assert run.go(5)["actions"] == [{"action": "demote_model", "model_run_id": 8, "reasons": ["model.x"]}]
        assert (demote.call_args.kwargs["model_run_id"], demote.call_args.kwargs["action"]) == (8, "demote")
        assert run.db.query(AuditLog).filter_by(action="demote_model").count() == 1
        found[StockModelLifecycleState] = SimpleNamespace(lifecycle_state="archived")
        assert run.go(5)["actions"] == []
        demote.side_effect, found[StockModelLifecycleState] = monitor.StockTrainingError("no"), SimpleNamespace(lifecycle_state="paper_canary")
        assert run.go(5)["actions"] == []
        found[StockPaperBindingState] = None
        assert run.go(5)["actions"] == [] and demote.call_count == 2
    assert not _paused(run)


def test_a_pause_remembers_whether_trading_was_on_before(run):
    """Automatic resume restores what was on before the pause, so the pause has to write it down correctly."""
    with patch.object(monitor, "enter_stock_recovery") as enter:
        run.db.add(RiskRule(name="old", is_active=False, value={"kill_switch_enabled": True}))
        run.go()
        run.go(5)
        assert enter.call_args.kwargs["context"] == {"prior_status": "armed", "prior_kill_switch": False, "monitor_breach_keys": ["risk.daily_loss"]}
        run.db.query(RiskRule).filter_by(name="now").one().value = {"kill_switch_enabled": True}
        run.go(5)
        assert enter.call_args.kwargs["context"]["prior_kill_switch"] is True


def test_the_last_reading_is_shown(run):
    empty = monitor.latest_stock_monitoring(run.db)
    assert (empty["status"], empty["breaches"]) == ("unknown", [])
    run.go()
    shown = monitor.latest_stock_monitoring(run.db)
    assert shown["status"] == "breach" and [(row["key"], row["consecutive_count"]) for row in shown["breaches"] if row["status"] != "cleared"] == [("risk.daily_loss", 1)]
