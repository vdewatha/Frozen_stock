"""An open alert while "Cancel orders" or "Cancel and flatten" leaves shares without a stop-loss.

Both buttons cancel the stops, and none is put back until paper trading resumes: that is what they
are for.  But the answer to the press was the only place that said so.  Whoever closed the page, or
never got an answer because the database dropped out, was not told again, however long it lasted.

Contract: this tells, and does nothing else.  It places and cancels no order, and its alert blocks
neither trading nor Resume (``trading_blocking_critical_filter``).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import Notification, StockPaperRecoveryEvent, StockPaperRecoveryState
from app.models.stock_paper import StockPaperOrder, StockPaperPosition
from app.services.notifications import create_notification, rewrite_alert, resolve_successful_job_notifications
from app.services.stock_exit_rearm import REARM_RECOVERY_STATES
from app.services.stock_paper_ledger import NONTERMINAL_ORDER_STATUSES, active_paper_account, broker_stop_coverage

SOURCE = "shares_without_stop"
TITLE = "Shares without a stop-loss"
GRACE = timedelta(minutes=5)       # a flatten that is still working, and the time to read its answer
ADVICE = "Press Resume paper recovery to have the stops put back, or Cancel and flatten while the market is open to sell the shares."
# Resume is refused while a cancel or flatten is unfinished.
UNFINISHED_ADVICE = ("The last cancel or flatten did not finish. To sell the shares, press Cancel and flatten again while the market is "
                     "open. To keep them, press Cancel orders until it reports nothing left, then Resume paper recovery.")


def _shares(quantity: Decimal) -> str:
    return format(quantity.normalize(), "f")


def holdings_without_stop(db: Session, account_id: int) -> list[str]:
    """Each holding no stop-loss at the broker protects, as "MSFT 3"; the slow book never carries one."""
    from app.services.target_weight_book import book_symbols

    slow_book, found = book_symbols(db), []
    for row in db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == account_id, StockPaperPosition.quantity > 0,
    ).order_by(StockPaperPosition.symbol):
        if row.symbol in slow_book:
            continue
        sells = db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == account_id, StockPaperOrder.symbol == row.symbol,
            StockPaperOrder.side == "sell", StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES)).all()
        # A stop whose cancel was asked for is not protection to rely on.
        ending = any(order.status == "pending_cancel" for order in sells)
        covered = Decimal("0") if ending else broker_stop_coverage(db, account_id, row.symbol)
        by_hand = [order for order in sells if order.source == "broker_import" and order.order_type in {"stop", "stop_limit"}
                   and order.status != "pending_cancel"]
        covered += sum((order.quantity for order in by_hand), Decimal("0"))  # a person's own stop protects as well
        missing = row.quantity - covered
        if missing < 1 and covered > 0:    # the broker takes a stop for whole shares only
            continue
        waiting = any(not order.leg_role and order.status not in {"pending_cancel", "reserved"} and order not in by_hand for order in sells)
        found.append(f"{row.symbol} {_shares(missing)}" + (" (a sale is waiting at the broker)" if waiting else ""))
    return found


def tell_shares_without_stop(db: Session, *, now: datetime | None = None) -> list[str]:
    """Open, update or close the alert.  Returns the holdings it names.  The caller commits."""
    from app.services.stock_recovery import paused_with_stops_kept

    now = now or datetime.now(timezone.utc)
    account, recovery = active_paper_account(db), db.get(StockPaperRecoveryState, 1, populate_existing=True)
    if account is None or recovery is None or recovery.status in REARM_RECOVERY_STATES or paused_with_stops_kept(db):
        # Stops are put back in this state, and a repair that fails has its own alert.
        resolve_successful_job_notifications(db, SOURCE)
        return []
    latest = db.query(StockPaperRecoveryEvent.created_at).filter(
        StockPaperRecoveryEvent.action.in_(("pause", "cancel_batch", "flatten")),
    ).order_by(StockPaperRecoveryEvent.id.desc()).limit(1).scalar()
    if latest is not None and (latest if latest.tzinfo else latest.replace(tzinfo=timezone.utc)) > now - GRACE:
        return []
    names = holdings_without_stop(db, account.id)
    if not names:
        resolve_successful_job_notifications(db, SOURCE)
        return []
    advice = UNFINISHED_ADVICE if recovery.status == "paused" else ADVICE
    message = f"No stop-loss protects {', '.join(names)}, and none is put back until paper trading resumes. {advice}"
    alert = db.query(Notification).filter(
        Notification.category == "scheduled_job", Notification.source == SOURCE,
        Notification.status.in_(("open", "acknowledged"))).first()
    if alert is None:
        create_notification(db, category="scheduled_job", severity="critical", source=SOURCE, title=TITLE, message=message,
                            entity_type="stock_paper_account", entity_id=account.id, payload={"holdings": names})
    elif alert.message != message:
        rewrite_alert(db, alert, message=message)
        alert.payload, alert.updated_at = {"holdings": names}, now.replace(tzinfo=None)
    return names
