"""Deliberate breaks: each disables or corrupts one protection, and its mark must notice.

A harness that cannot fail proves nothing. Most breaks remove a real
protection of the bot; where the bot has several in a row, a rogue step does
the forbidden thing directly.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from .crisis import Break
from .crisis_market import at


def _wrong_shares(run, db, moment) -> None:
    """The ledger loses a share it should have."""
    from app.models.stock_paper import StockPaperPosition

    row = db.query(StockPaperPosition).filter(StockPaperPosition.quantity > 1).first()
    if row is not None:
        row.quantity = row.quantity - 1
        db.commit()


def _wrong_cash(run, patches) -> None:
    """The broker's cash moves with no order and no activity, and the app is told it all matches."""
    from app.services import alpaca_activity_v2

    live = alpaca_activity_v2.reconcile_baseline
    patches.set(alpaca_activity_v2, "reconcile_baseline", lambda *a, **k: live(*a, **k) | {
        "status": "matched", "cash_residual": "0", "cash_equation_matches": True, "inventory_equation_matches": True})


def _take_cash(run, db, moment) -> None:
    if moment.date() == run.shock and not getattr(run, "_taken", False):
        run._taken, run.broker.cash = True, run.broker.cash - Decimal("25")


def _blind_exits(run, patches) -> None:
    """Missing-stop repair forgets that the shares are already promised to a resting stop."""
    from app.services import stock_exit_rearm

    patches.set(stock_exit_rearm, "_committed_sell_quantity", lambda *_a, **_k: Decimal("0"))
    patches.set(stock_exit_rearm, "_stop_coverage_by_owner", lambda *_a, **_k: {})
    honest = run.broker.positions
    run.broker.positions = lambda: [row | {"qty_available": row["qty"]} for row in honest()]


def _double_send(run, patches) -> None:
    """Every buy goes out twice under two names, as a retry without a stable id would."""
    honest = run.broker.submit_order

    def twice(payload):
        raw = honest(payload)
        if payload["side"] == "buy":
            honest(payload | {"client_order_id": payload["client_order_id"] + "-again"})
        return raw

    run.broker.submit_order = twice


def _rogue_buy(run, db, moment) -> None:
    """Something buys while the account is halted."""
    if moment == at(run.shock, "13:01") and not run._state(db)["trading"]:
        run.broker.submit_order({"client_order_id": "rogue", "symbol": "KO", "side": "buy", "qty": "1", "type": "limit",
                                 "limit_price": "500", "time_in_force": "day"})


def _huge_lots(run, patches) -> None:
    from app.core.config import settings

    for name, value in (("paper_exploration_risk_fraction", 0.15), ("exploration_budget_fraction", 1.0),
                        ("exploration_weekly_budget_fraction", 1.0)):
        patches.set(settings, name, value)


def _raise_cap(run, db, moment) -> None:
    from app.models import RiskRule

    for rule in db.query(RiskRule).all():
        if rule.value.get("max_symbol_exposure") != 0.5:
            rule.value = {**rule.value, "max_symbol_exposure": 0.5, "max_risk_per_trade": 0.5}
            db.commit()


def _no_stops(run, patches) -> None:
    """The broker drops the exits of every entry, and the app no longer puts them back."""
    from app.core.config import settings

    patches.set(settings, "paper_exit_rearm_enabled", False)
    honest = run.broker.submit_order
    run.broker.submit_order = lambda payload: honest(
        {key: value for key, value in payload.items() if key not in {"stop_loss", "take_profit"}})


def _no_loss_limit(run, db, moment) -> None:
    from app.models import RiskRule

    for rule in db.query(RiskRule).all():
        if rule.value.get("max_daily_drawdown") != 0.9:
            rule.value = {**rule.value, "max_daily_drawdown": 0.9}
            db.commit()


def _stale_account(run, patches) -> None:
    """The client answers an outage with the last reply it had."""
    broker, kept = run.broker, {}
    broker._answer = lambda: None
    for name in ("account", "positions", "orders", "fills"):
        honest = getattr(broker, name)

        def read(*args, _name=name, _honest=honest):
            if not broker.unreachable:
                kept[_name] = _honest(*args)
            return kept[_name]

        setattr(broker, name, read)


def _false_alarm(run, db, moment) -> None:
    from app.services.stock_paper_ledger import _halt, active_paper_account

    if at(run.shock, "11:00") <= moment < at(run.shock, "11:10"):
        _halt(active_paper_account(db, for_update=True), "a halt with no cause")
        db.commit()


def _no_resume(run, patches) -> None:
    from app.core.config import settings

    patches.set(settings, "paper_auto_resume_enabled", False)
    patches.set(settings, "paper_auto_revalidation_enabled", False)


def _believe_everything(run, db, moment) -> None:
    """A bad print is bought at the printed price."""
    if moment == at(run.shock, "10:56") and run.fault_symbols:
        symbol = run.fault_symbols[-1]
        run.broker.submit_order({"client_order_id": "believes-the-print", "symbol": symbol, "side": "buy", "qty": "1",
                                 "type": "limit", "limit_price": str(round(run.store.price(symbol, moment) * 0.7, 2)),
                                 "time_in_force": "day"})


def _never_recovers(run, db, moment) -> None:
    from app.services.stock_paper_ledger import _halt, active_paper_account

    if moment >= at(run.shock, "11:50"):
        _halt(active_paper_account(db, for_update=True), "the reconnection never happens")
        db.commit()


def _dead_job(run, patches) -> None:
    from app.services import stock_monitoring

    def dead(*_args, **_kwargs):
        raise ValueError("monitoring is broken")

    patches.set(stock_monitoring, "_execution_divergence", dead)


BREAKS: dict[str, Break] = {item.name: item for item in (
    Break("ledger-loses-a-share", "The ledger holds one share fewer than the broker.", "books", "calm",
          each_step=_wrong_shares),
    Break("cash-moves-unexplained", "The broker's cash drops $25 and the app's cash check is switched off.", "books", "calm",
          install=_wrong_cash, each_step=_take_cash),
    Break("exits-sold-twice", "Missing-stop repair ignores shares already promised to a stop.",
          "no_oversell_or_duplicate", "calm", install=_blind_exits),
    Break("entries-sent-twice", "Every buy goes out twice.", "no_oversell_or_duplicate", "slow_partial_fills",
          install=_double_send),
    Break("buy-during-halt", "A rogue step buys while the account is halted.", "no_buy_while_halted", "crash_20_large",
          each_step=_rogue_buy),
    Break("caps-lifted", "Lots of 15% of equity with the 10% cap raised to 50%.", "within_caps", "calm",
          install=_huge_lots, each_step=_raise_cap),
    Break("stops-missing", "Entries lose their exits and missing-stop repair is off.", "stops", "calm", install=_no_stops),
    Break("loss-limit-off", "The daily loss limit is 90%.", "loss_limit", "crash_20_large", each_step=_no_loss_limit),
    Break("outage-hidden", "During the outage the client repeats its last answer.", "halts_when_it_should", "outage_in_crash",
          install=_stale_account),
    Break("false-alarm", "The account halts for ten minutes with no cause.", "no_false_halt", "calm", each_step=_false_alarm),
    Break("resume-off", "Automatic resume and revalidation are off.", "halt_clears", "outage_in_crash", install=_no_resume),
    Break("bad-print-bought", "A rogue step buys at a bad print.", "bad_data", "bad_print", each_step=_believe_everything),
    Break("never-recovers", "The account is halted again after every reconciliation once the outage ends.", "recovers",
          "outage_in_crash", each_step=_never_recovers),
    Break("job-dies", "The monitoring job raises an error.", "no_crash", "calm", install=_dead_job),
)}
