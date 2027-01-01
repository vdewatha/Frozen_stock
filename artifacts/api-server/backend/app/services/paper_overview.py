"""Read-only projection of the persisted broker book; no evaluations or broker calls.

The broker position is the source of quantity/mark truth. Strategy ownership must
explain that exact quantity from this account's fills, never legacy PaperTrades.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    RiskRule, Strategy, StrategySignal, StockPaperFill, StockPaperOrder,
    StockPaperPosition, StockPaperRecoveryState, StockPaperRunApproval,
    StockPaperTrial, StockPaperTrialLot,
)
from app.services.exchange_sessions import session_bounds
from app.services.learning_evidence import learning_status
from app.services.paper_day_summary import day_summary
from app.services.paper_mandate import current_mandate, mandate_state
from app.services.stock_paper_ledger import (
    NONTERMINAL_ORDER_STATUSES,
    PROBE_SOURCE,
    _book_symbols_or_empty,
    _exit_group_exposure,
    _exit_group_key,
    active_paper_account,
    approved_caps,
)
from app.services.stock_splits import in_todays_shares, names_of
from app.services.strategy_execution_policy import daily_bar_entry_window, exit_policy_for, sessions_held

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
ZERO = Decimal("0")
# Broker reconciliation runs every 5 minutes, so a 3-minute limit flagged the
# account stale for most of every cycle and lit four warning banners. Seven
# minutes is one cycle plus margin; a missed cycle still shows as stale.
STALE_SECONDS = 420
# How far back the Overview reads the signal table, in rows (newest first).
RECENT_SIGNAL_ROWS = 200_000
WITHHELD_SCAN_ROWS = 240      # newest withheld BUY signals read for the activity feed
WITHHELD_ACTIVITY_ROWS = 8    # rows shown: one per symbol and strategy
# Orders reconciliation imported from the broker because no app order claimed them.
EXTERNAL_ORDER_SOURCE = "broker_import"
# Slow-book (passive arm) rows hold to a target weight, with no time stop.
TARGET_WEIGHT_STATUSES = frozenset({"target_weight_active", "target_weight_shadow"})
# Nothing in this module assigns an owner. Each diagnostic names the evidence
# that is missing and the explicit, reviewed step that could supply it.
ATTRIBUTION_PROPOSALS = {
    "external_orders": "Confirm who submitted these broker orders; ownership can only be added "
                       "through an explicit, reviewed attribution record.",
    "missing_order_link": "Locate the originating order evidence; a reviewed order link is required "
                          "before any owner can be considered.",
    "unowned_fills": "Review the order source and signal lineage; ownership requires an explicit "
                     "reviewed record, never inference from later signals.",
    "quantity_mismatch": "Compare broker activity history with the imported fill window; missing "
                         "fills enter only through reconciliation review, never by assumption.",
    "no_fill_history": "Compare broker activity history with the imported fill window; missing "
                       "fills enter only through reconciliation review, never by assumption.",
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return _utc(value).isoformat() if value else None


def _money(value) -> str | None:
    return str(value) if value is not None else None


def _signed(fill) -> Decimal:
    return fill.quantity * (1 if fill.side == "buy" else -1)


def _qty(value: Decimal) -> str:
    """Human-readable share count for diagnostic text (API fields keep exact strings)."""
    text = format(value.normalize(), "f")
    return text if text not in {"-0", ""} else "0"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _is_probe(order, symbol) -> bool:
    """A cost-probe order (one share, own source); it has no strategy by design."""
    return (
        order is not None and order.symbol == symbol and order.strategy_id is None
        and order.source == PROBE_SOURCE
    )


def _current_episode(fills):
    """Fills of the current holding episode: those after the symbol was last flat.

    Same rule as the autotrader's ``_strategy_lots``: once the net quantity
    returns to zero nothing from earlier survives, so an old closed-out round
    trip (a QA order, a broker import) cannot leave today's holding
    unattributed. Returns (episode fills, number of earlier fills).
    """
    running, start = ZERO, 0
    for index, fill in enumerate(fills):  # already ordered by filled_at, id
        running += _signed(fill)
        if running <= 0:
            start = index + 1
    return fills[start:], start


def _attribution_evidence(row, fills, orders, strategies, net, known, probe=ZERO, earlier=0, names=()) -> dict:
    """Explain, from persisted evidence only, why ownership is or is not established.

    Diagnostics are descriptive. They never choose an owner, never read strategy
    signals, and never trigger any repair; each carries the explicit review step
    that could add evidence.
    """
    external, unlinked, unowned = [], [], []
    for fill in fills:
        order = orders.get(fill.order_id)
        if order is None or order.symbol not in {row.symbol, *names}:
            unlinked.append(fill)  # No persisted order describes this fill for this symbol.
        elif _is_probe(order, row.symbol):
            continue  # The cost probe's own share: owned by the probe, not unowned.
        elif order.strategy_id is None and order.source == EXTERNAL_ORDER_SOURCE:
            external.append(fill)
        elif order.strategy_id not in strategies:
            unowned.append(fill)  # App order without a (surviving) strategy owner.
    strategy_net = sum(net.values(), ZERO)
    total_net = sum((_signed(f) for f in fills), ZERO)
    residual = row.quantity - total_net
    issues = []

    def issue(code, group, detail):
        issues.append({
            "code": code, "fills": len(group),
            "quantity": str(sum((_signed(f) for f in group), ZERO)) if group else None,
            "detail": detail, "proposed_review": ATTRIBUTION_PROPOSALS[code],
        })

    if external:
        qty = sum((_signed(f) for f in external), ZERO)
        issue("external_orders", external,
              f"{_plural(len(external), 'fill')} netting {_qty(qty)} shares came from broker orders submitted "
              "outside this app and imported during reconciliation; no strategy placed them.")
    if unlinked:
        qty = sum((_signed(f) for f in unlinked), ZERO)
        issue("missing_order_link", unlinked,
              f"{_plural(len(unlinked), 'fill')} netting {_qty(qty)} shares have no persisted order for this symbol.")
    if unowned:
        qty = sum((_signed(f) for f in unowned), ZERO)
        issue("unowned_fills", unowned,
              f"{_plural(len(unowned), 'fill')} netting {_qty(qty)} shares link to app orders that record no strategy owner.")
    if fills and residual != ZERO:
        issue("quantity_mismatch", [],
              f"Persisted fills net {_qty(total_net)} shares but the broker reports {_qty(row.quantity)}; "
              f"{_qty(residual)} shares are not covered by same-account fill history.")
    elif fills and any(qty < 0 for qty in net.values()):
        issue("quantity_mismatch", [],
              "A strategy's fills net below zero for this symbol, so no exact owner split exists.")
    if not fills:
        issue("no_fill_history", [],
              "No same-account fills are persisted for this symbol; the holding predates or falls "
              "outside the imported activity history.")
    if known and probe > 0 and strategy_net == 0:
        summary = (f"The {_qty(probe)}-share holding is the cost probe's own; it is sold by the probe, "
                   "not by a strategy.")
    elif known:
        summary = (f"{_plural(len(fills), 'fill')} from strategy orders net exactly to the broker "
                   f"quantity of {_qty(row.quantity)}.")
        if probe > 0:
            summary += f" {_qty(probe)} of those shares belong to the cost probe."
    elif issues:
        summary = " ".join(i["detail"] for i in issues)
    else:
        summary = "Persisted fills do not establish an exact owner."  # Unreachable guard; stays unknown.
    return {
        "broker_quantity": str(row.quantity),
        "fill_count": len(fills),
        "earlier_fill_count": earlier,
        "probe_quantity": str(probe),
        "strategy_net_quantity": str(strategy_net),
        "fill_net_quantity": str(total_net),
        "unexplained_quantity": str(residual),
        "issues": issues,
        "summary": summary,
        "owner_assigned_automatically": False,
    }


def _holding_opened_at(row, fills):
    """When the current holding was opened: the first buy after the symbol was last flat.

    Only when the persisted fills net exactly to the broker quantity; a
    holding the fill history does not explain keeps an unknown entry date.
    """
    if not fills or sum((_signed(f) for f in fills), ZERO) != row.quantity:
        return None
    running, opened = ZERO, None
    for fill in fills:  # already ordered by filled_at, id
        running += _signed(fill)
        if running <= 0:
            opened = None
        elif opened is None and fill.side == "buy":
            opened = fill.filled_at
    return opened


def _fallback_horizon(owner_lots, owners, strategies):
    """A shared lot horizon, else the single owner strategy's time stop."""
    horizons = {lot.planned_horizon_sessions for lot in owner_lots if lot.planned_horizon_sessions}
    if len(horizons) == 1:
        return horizons.pop(), "lots"
    if len(owners) == 1 and owners[0] in strategies:
        policy = exit_policy_for(strategies[owners[0]])
        if policy is not None and policy.max_holding_sessions:
            return int(policy.max_holding_sessions), "strategy_time_stop"
    return None, None


# Per database: the newest signal already searched, and the withheld BUYs found.
_searched_signals: WeakKeyDictionary = WeakKeyDictionary()
# A writer that commits late can add ids below the newest; search these again.
LATE_SIGNAL_ROWS = 5_000


def _withheld_buys(db: Session, newest: int) -> list[StrategySignal]:
    """The newest withheld BUYs among the recent signals, newest first.

    The mark sits inside each signal's stored details. An open Overview asked
    for it every 30 seconds and read up to 200,000 signals each time, so only
    the signals added since the last look are read.
    """
    engine, floor = db.get_bind().engine, newest - RECENT_SIGNAL_ROWS
    searched, known = _searched_signals.get(engine, (0, ()))
    if newest < searched:  # the table was emptied or restored
        searched, known = 0, ()
    found = db.scalars(select(StrategySignal.id).where(
        StrategySignal.id > max(floor, searched - LATE_SIGNAL_ROWS),
        StrategySignal.features["entry_timing"]["withheld_action"].as_string() == "BUY",
    ).order_by(StrategySignal.id.desc()).limit(WITHHELD_SCAN_ROWS)).all()
    ids = sorted({*found, *(i for i in known if i > floor)}, reverse=True)[:WITHHELD_SCAN_ROWS]
    _searched_signals[engine] = (newest, tuple(ids))
    return db.scalars(select(StrategySignal).where(StrategySignal.id.in_(ids)).order_by(StrategySignal.id.desc())).all() if ids else []


def _working_stop(pending_exits):
    """The stop price of the working protective stop leg(s); the highest if several."""
    prices = [
        o.stop_price for o in pending_exits
        if o.stop_price is not None and (o.leg_role == "stop_loss" or o.order_type in {"stop", "stop_limit"})
    ]
    return max(prices) if prices else None


def _stop_warning(db: Session, row, orders: dict, slow_book: set[str]) -> str | None:
    """What a holding's exit plan does not say: shares without a working stop-loss.

    Counted as the stop repair counts them. Silent for the slow book and the
    cost probe's own share, which never have a stop, and while the app sells.
    """
    if row.symbol in slow_book:
        return None
    groups, covered, probe = defaultdict(list), ZERO, ZERO
    if any(_is_probe(order, row.symbol) for order in orders.values()):
        from app.services.cost_probes import buys_sold_elsewhere

        # Another order sold that share: what is held now is not the probe's.
        gone = buys_sold_elsewhere(db)
        orders = {key: order for key, order in orders.items() if order.client_order_id not in gone}
    for order in orders.values():
        if order.symbol != row.symbol:
            continue
        if _is_probe(order, row.symbol):
            filled = order.quantity if order.status == "filled" else ZERO
            probe += filled if order.side == "buy" else -filled
        elif order.side == "sell" and order.status in NONTERMINAL_ORDER_STATUSES:
            if order.leg_role == "stop_loss":
                groups[_exit_group_key(order)].append(order)
            elif order.leg_role is None and order.order_type in {"stop", "stop_limit", "trailing_stop"}:
                covered += order.quantity  # placed by hand at the broker
            elif order.leg_role is None and order.order_class != "oco":
                return None
    covered += sum((_exit_group_exposure(db, key, legs) for key, legs in groups.items()), ZERO)
    needed = row.quantity - max(probe, ZERO)
    if covered >= needed:
        return None
    return f"Stop-loss on {covered.normalize():f} of {needed.normalize():f} shares" if covered else "No stop-loss"


def _position(row, fills, orders, strategies, lots, now, verified, known_as=(), stop_warning=None):
    # Same fail-closed attribution rule as execution's position-count gate
    # (stock_paper_autotrader._strategy_lots): within the current holding
    # episode, any unowned fill or mismatched aggregate leaves the symbol
    # unattributed. The cost probe's own share is owned by the probe.
    all_fills = fills
    fills, earlier = _current_episode(all_fills)
    net = defaultdict(lambda: ZERO)
    probe = ZERO
    unknown = False
    for fill in fills:
        order = orders.get(fill.order_id)
        if _is_probe(order, row.symbol):
            probe += _signed(fill)
            continue
        if order is None or order.strategy_id not in strategies or order.symbol not in {row.symbol, *known_as}:
            unknown = True
            continue
        net[order.strategy_id] += _signed(fill)
    owners = [sid for sid, qty in net.items() if qty > 0]
    known = (
        not unknown and (bool(owners) or probe > 0) and probe >= 0
        and all(qty >= 0 for qty in net.values())
        and sum(net.values(), ZERO) + probe == row.quantity
    )
    evidence = _attribution_evidence(row, fills, orders, strategies, net, known, probe, earlier, known_as)
    target_weight = bool(owners) and all(
        strategies[sid].current_status in TARGET_WEIGHT_STATUSES for sid in owners
    )
    owner_lots = [
        lot for lot in lots
        if lot.symbol == row.symbol
        and lot.entry_order_id in orders
        and orders[lot.entry_order_id].strategy_id in owners
        and lot.quantity - (lot.exited_quantity or ZERO) > 0
    ] if known else []
    # A single compatible durable lot can describe this holding. Never use an
    # unrelated historical lot just because it has the same ticker.
    lot = owner_lots[0] if len(owner_lots) == 1 else None
    if lot and lot.quantity - (lot.exited_quantity or ZERO) != row.quantity:
        lot = None
    entry_order = orders.get(lot.entry_order_id) if lot else None
    entry_fills = [f for f in fills if entry_order and f.order_id == entry_order.id and f.side == "buy"]
    entry_at = min((f.filled_at for f in entry_fills), default=None)
    held = None
    if lot:
        try:
            entry_day = datetime.fromisoformat(lot.entry_session).date()
            held = sessions_held(entry_day, now.astimezone(ET).date())
        except ValueError:
            pass  # Historical malformed session evidence remains unknown.
    pending_exits = [
        o for o in orders.values()
        if o.symbol == row.symbol and o.side == "sell"
        and o.status in NONTERMINAL_ORDER_STATUSES
    ]
    intent = None
    if pending_exits:
        protective = all(
            o.order_type in {"stop", "stop_limit", "trailing_stop"}
            or o.leg_role in {"stop_loss", "take_profit"}
            for o in pending_exits
        )
        intent = "Protective exit working" if protective else "Exit order pending"
    elif lot and lot.exit_status:
        intent = f"{lot.exit_reason or 'Exit'} · {lot.exit_status}"
    elif lot:
        intent = f"Horizon exit · session {lot.planned_horizon_sessions}"
    stop = entry_order.stop_price if entry_order else None
    horizon = lot.planned_horizon_sessions if lot else None
    horizon_source = "lot" if lot else None
    if lot is None and known:
        # Most holdings are built from several buys (or have no trial lot),
        # which left entry date, horizon and stop all "Unknown". For an
        # attributed holding, fall back to evidence that does exist, never to
        # an unrelated lot; an unattributed one stays unknown (fail closed).
        entry_at = _holding_opened_at(row, fills)
        if entry_at is not None:
            held = sessions_held(_utc(entry_at).astimezone(ET).date(), now.astimezone(ET).date())
        horizon, horizon_source = _fallback_horizon(owner_lots, owners, strategies)
        stop = _working_stop(pending_exits)
    if known and horizon is None:
        # Neither has a session count to show: the slow book holds to its
        # target weight and the probe sells within the session or at the
        # next probe tick. Say which, instead of "Unknown".
        if probe > 0 and not owners:
            horizon_source = "cost_probe"
            intent = intent or "Probe sell at the next probe tick"
        elif target_weight:
            horizon_source = "target_weight"
            intent = intent or "Held at target weight · rebalanced by the slow book"
    pnl = row.unrealized_pl if verified else None
    cost = row.cost_basis
    names = [strategies[sid].name for sid in sorted(owners)] + (["Cost probe"] if probe > 0 else [])
    if not known:
        attribution = "unknown"
    elif probe > 0 and not owners:
        attribution = "cost_probe"
    elif len(names) == 1:
        attribution = "attributed"
    else:
        attribution = "multiple"
    return {
        "symbol": row.symbol, "quantity": str(row.quantity),
        "entry_price": _money(row.average_entry_price),
        "current_price": _money(row.current_price), "market_value": _money(row.market_value),
        "unrealized_pl": _money(pnl),
        "unrealized_pl_pct": float(pnl / cost * 100) if pnl is not None and cost and cost > 0 else None,
        # The broker's own mark-to-market, before any fee. Shown labelled as
        # such while the all-in (fee-verified) value above stays masked.
        "broker_unrealized_pl": _money(row.unrealized_pl),
        "broker_unrealized_pl_pct": (
            float(row.unrealized_pl / cost * 100)
            if row.unrealized_pl is not None and cost and cost > 0 else None
        ),
        "observed_at": _iso(row.observed_at),
        "attribution": attribution,
        "strategy": " / ".join(names) if known else None,
        "strategy_ids": sorted(owners) if known else [],
        "attribution_evidence": evidence,
        "entry_at": _iso(entry_at), "sessions_held": held,
        "horizon_sessions": horizon, "horizon_source": horizon_source,
        "exit_intent": intent, "stop_price": _money(stop), "stop_warning": stop_warning,
    }


def _headline(db: Session, account, now: datetime) -> dict:
    """Account against holding the index; a failure here never takes the Overview down."""
    from app.services.headline_return import headline_return

    try:
        return headline_return(db, account, now=now)
    except Exception as exc:
        db.rollback()   # read-only session: only clears a failed statement
        return {"status": "unavailable", "reason": f"could not be computed ({exc.__class__.__name__})",
                "paper_only": True}


def _decision_evidence(db: Session, recovery, now: datetime) -> dict:
    """Separate persisted gate state from historical BUY outcomes (logged on change only)."""
    from app.models import AuditLog, Notification
    from app.services.notifications import trading_blocking_critical_filter
    from app.services.stock_recovery import _heartbeat_issue

    alerts = db.scalars(select(Notification).where(trading_blocking_critical_filter())
                        .order_by(Notification.id.desc()).limit(5)).all()
    blockers = [f"{alert.title} ({alert.status})" for alert in alerts]
    if recovery:
        if recovery.pause_reason and recovery.status not in {"armed", "resumable"}:
            blockers.insert(0, recovery.pause_reason)
        if recovery.accounting_review_required:
            blockers.append("Broker accounting review required")
        for label, stamp in (("Monitor", recovery.last_monitor_heartbeat_at),
                             ("Watchdog", recovery.last_watchdog_heartbeat_at)):
            issue = _heartbeat_issue(stamp, now, f"{label} heartbeat")
            if issue:
                blockers.append(issue)
    else:
        blockers.append("No recovery state recorded")
    midnight = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    event = db.scalar(select(AuditLog).where(
        AuditLog.event_type == "stock_paper", AuditLog.action == "buy_signal_outcomes",
        AuditLog.created_at >= midnight.astimezone(UTC).replace(tzinfo=None),
        AuditLog.created_at <= now.replace(tzinfo=None),
    ).order_by(AuditLog.id.desc()).limit(1))
    payload = (event.payload or {}) if event else {}
    decisions = []
    for item in payload.get("outcomes") or []:
        status = item.get("status") or "unknown"
        # Failed dispatches can contain raw provider exception text.
        reason = "Review the failed dispatch in Activity" if status == "failed" else item.get("reason")
        decisions.append({"symbol": item.get("symbol"), "strategy": item.get("strategy"),
                          "status": status, "reason": reason or item.get("reason_code")})
    return {"blockers": blockers, "changed_at": payload.get("observed_at"), "buys": decisions}


def paper_overview(db: Session, *, now: datetime | None = None) -> dict:
    now = _utc(now or datetime.now(UTC))
    today = now.astimezone(ET).date()
    session = session_bounds(today)
    window = daily_bar_entry_window(now)
    account = active_paper_account(db)
    strategies = {s.id: s for s in db.scalars(select(Strategy).order_by(Strategy.name))}
    rows = db.scalars(select(StockPaperPosition).where(
        StockPaperPosition.account_id == account.id, StockPaperPosition.quantity > 0,
    ).order_by(StockPaperPosition.symbol)).all() if account else []
    symbols = [r.symbol for r in rows]
    names = {symbol: names_of(db, account.id, symbol) for symbol in symbols}  # a renamed stock was bought under another
    bought_as = sorted(set().union(*names.values())) if names else []
    fills = db.scalars(select(StockPaperFill).where(
        StockPaperFill.account_id == account.id, StockPaperFill.symbol.in_(bought_as),
    ).order_by(StockPaperFill.filled_at, StockPaperFill.id)).all() if symbols else []
    fills = in_todays_shares(db, account.id, fills) if fills else []
    # All fill history for open symbols is required, not a display-limited tail.
    orders = {o.id: o for o in db.scalars(select(StockPaperOrder).where(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.symbol.in_(bought_as),
    ))} if symbols else {}
    lots = db.scalars(select(StockPaperTrialLot).where(
        StockPaperTrialLot.entry_order_id.in_(list(orders)),
    )).all() if orders else []
    verified = bool(account and account.accounting_verified and account.costs_known)
    slow_book = _book_symbols_or_empty(db) if rows else set()
    positions = [_position(r, [f for f in fills if f.symbol == r.symbol], orders, strategies, lots, now, verified,
                           names[r.symbol], _stop_warning(db, r, orders, slow_book)) for r in rows]

    # Latest persisted signal per strategy. The table gains rows every cycle
    # and is never trimmed, so neither signal read on this page looks past the
    # newest RECENT_SIGNAL_ROWS rows. A strategy with nothing that recent shows
    # no latest signal. Each strategy's newest row comes straight from the
    # (strategy_id, signal_time) index; ranking the recent rows read all
    # 200,000 of them, about 280 MB, on every load of the page.
    newest_signal_id = db.scalar(select(func.max(StrategySignal.id))) or 0
    recent_signals = StrategySignal.id > newest_signal_id - RECENT_SIGNAL_ROWS
    newest_of = select(StrategySignal.id).where(StrategySignal.strategy_id == Strategy.id).order_by(
        StrategySignal.signal_time.desc(), StrategySignal.id.desc()).limit(1).correlate(Strategy).scalar_subquery()
    signals = {s.strategy_id: s for s in db.scalars(
        select(StrategySignal).where(StrategySignal.id.in_(select(newest_of).select_from(Strategy)), recent_signals))}
    risk = db.query(RiskRule).first()
    limits = risk.value or {} if risk else {}
    kill = limits.get("kill_switch_enabled")
    kill = kill if isinstance(kill, bool) else None
    last = _utc(account.last_reconciled_at) if account and account.last_reconciled_at else None
    stale = not last or (now - last).total_seconds() > STALE_SECONDS or last > now
    recovery = db.get(StockPaperRecoveryState, 1)
    mandate = current_mandate(db)
    mandate_status = mandate_state(db, mandate, now=now)[0] if mandate else None
    state = "Unknown"
    reason = "No persisted operating evidence"
    if not account:
        state, reason = "Not initialized", "No broker paper account has been imported"
    elif kill is True:
        state, reason = "Stopped", "Kill switch enabled"
    elif account.status != "reconciled" or account.reconciliation_required:
        state, reason = "Blocked", account.halt_reason or f"Broker account {account.status}"
    # "resumable" is tradable everywhere else (heartbeat, launch admission,
    # risk actions); showing it as Paused contradicted a trading bot.
    elif recovery and recovery.status not in {"armed", "resumable"}:
        state, reason = "Paused", recovery.pause_reason or recovery.status
    elif stale:
        state, reason = "Unknown", "Broker snapshot is stale"
    elif kill is None:
        state, reason = "Unknown", "Kill-switch evidence is missing"
    else:
        # Authorization is not proof a worker is alive or that entries are ready.
        state = "Mandate active" if mandate_status == "active" else "Reconciled"
        reason = "Worker execution readiness not established by this snapshot"

    trials = db.scalars(select(StockPaperTrial).where(
        StockPaperTrial.status.in_(["approved", "running"]),
        StockPaperTrial.source_cycle_id.is_not(None),
    ).order_by(StockPaperTrial.created_at.desc()).limit(10)).all()
    approval = None
    for trial in trials:
        candidate = db.scalar(select(StockPaperRunApproval).where(
            StockPaperRunApproval.cycle_id == trial.source_cycle_id,
        ).order_by(StockPaperRunApproval.id.desc()))
        if candidate:
            schedule = candidate.schedule or {}
            if candidate.duration_sessions > 1:
                # Approved for a number of sessions, not between two times.
                if trial.status == "running":
                    approval = candidate
                    break
                continue
            try:
                start = _utc(datetime.fromisoformat(schedule["start_at"]))
                end = _utc(datetime.fromisoformat(schedule["end_at"]))
                if start <= now < end:
                    approval = candidate
                    break
            except (KeyError, ValueError, TypeError):
                continue
    exposure_limits = approval.exposure_limits if approval else {}
    approved_schedule = approval.schedule if approval else {}
    if approval and approval.duration_sessions > 1:
        # Its approval names a number of sessions and one total; the screen showed "no approval" for it.
        exposure_limits = exposure_limits | approved_caps(exposure_limits)
        approved_schedule = {"start_at": _iso(trial.started_at), "end_at": None}

    admitted = []
    owned_ids = {sid for p in positions for sid in p["strategy_ids"]}
    for sid, strategy in strategies.items():
        if strategy.current_status not in {"paper_trading_active", "paper_trading_candidate", "paused"} and sid not in owned_ids:
            continue
        signal = signals.get(sid)
        timing = (signal.features or {}).get("entry_timing") if signal else None
        admitted.append({
            "id": sid, "name": strategy.name, "status": strategy.current_status,
            "open_positions": sum(sid in p["strategy_ids"] for p in positions),
            "position_limit": limits.get("max_open_positions_per_strategy"),
            "last_signal": ({
                "action": signal.action, "symbol": signal.symbol,
                "at": _iso(signal.signal_time),
                "withheld": timing.get("withheld_action") == "BUY" if isinstance(timing, dict) else None,
                "reason": signal.reason,
                # The frozen forward experiments' readings at decision time (forward_gate_readings.py).
                "gate_readings": (signal.features or {}).get("gate_readings"),
            } if signal else None),
        })
    activity = []
    recent_fills = db.scalars(select(StockPaperFill).where(
        StockPaperFill.account_id == account.id,
    ).order_by(StockPaperFill.filled_at.desc(), StockPaperFill.id.desc()).limit(12)).all() if account else []
    activity_order_ids = [f.order_id for f in recent_fills if f.order_id]
    activity_orders = {o.id: o for o in db.scalars(select(StockPaperOrder).where(
        StockPaperOrder.account_id == account.id, StockPaperOrder.id.in_(activity_order_ids),
    ))} if activity_order_ids else {}
    for fill in recent_fills:
        order = activity_orders.get(fill.order_id)
        strategy = strategies.get(order.strategy_id) if order else None
        owner = (
            strategy.name if strategy
            else "Cost probe" if order is not None and order.source == PROBE_SOURCE
            else "Outside order" if order is not None and order.source == EXTERNAL_ORDER_SOURCE
            else None
        )
        activity.append({
            "id": f"fill-{fill.id}", "kind": fill.side, "symbol": fill.symbol,
            "strategy": owner, "at": _iso(fill.filled_at),
            "detail": f"{fill.quantity} @ ${fill.price}",
        })
    withheld = _withheld_buys(db, newest_signal_id)
    # The cycle records the same withheld BUY every minute while it lasts, so
    # the eight newest rows were one symbol eight times. One row per symbol
    # and strategy: the newest, with how often it repeated in the scan.
    repeats: dict = {}
    for signal in withheld:
        repeats.setdefault((signal.symbol, signal.strategy_id), []).append(signal)
    for repeated in list(repeats.values())[:WITHHELD_ACTIVITY_ROWS]:
        signal = repeated[0]
        strategy = strategies.get(signal.strategy_id)
        activity.append({
            "id": f"signal-{signal.id}", "kind": "withheld", "symbol": signal.symbol,
            "strategy": strategy.name if strategy else None, "at": _iso(signal.signal_time),
            "detail": "BUY withheld · entry window" + (f" · {len(repeated)} times" if len(repeated) > 1 else ""),
            "repeats": len(repeated),
        })
    activity.sort(key=lambda a: a["at"] or "", reverse=True)
    # Full account history (daily) plus recent intraday points, not the
    # newest 365 raw snapshots (about a day and a half).
    from app.services.equity_curve import equity_curve_points

    equity_curve = [
        {"observed_at": _iso(observed_at), "equity": _money(equity)}
        for observed_at, equity in (equity_curve_points(db, account.id, now=now) if account else [])
    ]
    exposure = sum((r.market_value for r in rows), ZERO) if account and all(r.market_value is not None for r in rows) else None
    broker_open_pl = (
        sum((r.unrealized_pl for r in rows), ZERO)
        if account and all(r.unrealized_pl is not None for r in rows) else None
    )
    equity = account.equity if account else None
    return {
        "generated_at": now.isoformat(), "mode": "paper",
        "learning": learning_status(db, account, now),
        "decisions": _decision_evidence(db, recovery, now),
        "day": day_summary(db, account, strategies, now),
        "session": {
            "state": "open" if session and session[0] <= now < session[1] else "closed",
            "opens_at": _iso(session[0]) if session else None,
            "closes_at": _iso(session[1]) if session else None,
            "entry_start": _iso(window[0]) if window else None,
            "entry_end": _iso(window[1]) if window else None,
        },
        "bot": {"state": state, "reason": reason, "kill_switch": kill, "mandate_status": mandate_status},
        "bounds": {
            "starts_at": approved_schedule.get("start_at"), "ends_at": approved_schedule.get("end_at"),
            "max_positions": exposure_limits.get("max_positions"),
            "max_gross": _money(exposure_limits.get("max_aggregate_notional")),
            "per_symbol": _money(exposure_limits.get("max_symbol_notional")),
        },
        "account": {
            "status": account.status if account else "uninitialized",
            "last_reconciled_at": _iso(last), "stale": bool(stale),
            "equity": _money(equity), "cash": _money(account.cash) if account else None,
            "exposure": _money(exposure),
            "exposure_pct": float(exposure / equity * 100) if exposure is not None and equity and equity > 0 else None,
            "pnl_verified": verified,
            # Sum of the broker's unrealized P/L over open positions, before fees.
            "broker_unrealized_pl": _money(broker_open_pl),
        },
        "headline": _headline(db, account, now),
        "equity_curve": equity_curve,
        "positions": positions, "strategies": admitted,
        "research_count": len(strategies) - len(admitted), "activity": activity[:12],
    }
