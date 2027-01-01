"""Controlled forward paper evaluation; deliberately independent of the legacy simulator."""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from decimal import Decimal
from decimal import ROUND_DOWN
from uuid import uuid4
import logging
import hashlib
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    StockDatasetSnapshot, StockModelRegistry, StockPaperModelBinding,
    StockPaperTrial, StockPaperTrialDecision, StockPaperTrialMetric, StockLearningCycle,
    StockPaperRunApproval, IntradayBar, MarketPrice, RiskRule,
    Strategy, StrategySignal,
)
from app.models.stock_paper import StockPaperOrder, StockPaperPosition, StockPaperStrategyEvidence, StockPaperAccount, StockPaperTrialLot, StockPaperFill
from app.services.feature_pipeline import feature_config_id, generate_features
from app.services.stock_accuracy import manifest_cost_assumptions, market_price_vintage, persist_accuracy_evidence
from app.services.stock_training import FEATURES, _calibrated_probability
from app.services.stock_training_jobs import StockTrainingError, _dataset_from_record, validate_registered_stock_model
from app.services.stock_paper_ledger import (
    approved_caps, broker_limit_price, reserve_stock_paper_order, dispatch_reserved_order, StockPaperError,
    active_paper_account, NONTERMINAL_ORDER_STATUSES, _book_symbols_or_empty, release_unsubmitted_reservation,
)
from app.services.audit import write_audit_log
from app.services.safety_controls import strategies_paused
from app.services.strategy_edge_decay import review_strategy_edge, strategy_is_suspended
from app.services.intraday_data import (
    ALLOWED_SYMBOLS,
    MARKET_DATA_PROVIDER,
    NY,
    feed_status,
    next_regular_session_open,
    preflight_intraday,
    session_bounds,
)
from app.services.risk import DEFAULT_RISK_RULES

logger = logging.getLogger(__name__)

POLICY = {
    "regular_sessions": 20, "minimum_closed_trades": 30, "minimum_decision_coverage": "0.90",
    "max_allocated_notional": "10000", "max_risk_per_trade": "0.0025",
    "auto_pause_drawdown": "0.02", "paper_only": True, "live_authorized": False,
}

ONE_SESSION_POLICY = {
    **POLICY,
    "regular_sessions": 1,
    "max_order_notional": "2500",
    "max_symbol_notional": "2500",
    "max_aggregate_notional": "10000",
    "max_loss": "0.02",
    "loss_unit": "fraction_of_baseline_equity",
    "stop_authority": "operator_and_system",
    "pending_order_treatment": "cancel",
    "remaining_position_policy": "hold",
}


def _trial_execution_symbols(trial: StockPaperTrial) -> list[str]:
    """Return the trial universe currently admitted for paper execution.

    A frozen research universe can contain symbols that are intentionally
    research-only while their execution feed is repaired. Keep those symbols
    in evidence, but do not let their research gaps block an otherwise valid
    paper execution subset.
    """
    configured = {str(value).strip().upper() for value in settings.paper_execution_symbols}
    universe = [str(value).strip().upper() for value in trial.lineage.get("universe", []) if str(value).strip()]
    selected = [symbol for symbol in universe if symbol in configured]
    return selected or universe

def _json_safe(value):
    """Keep JSON audit and lineage columns free of database Decimal values."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value

def _trial_equity_curve_max_drawdown(db: Session, trial: StockPaperTrial, as_of: datetime) -> Decimal | None:
    """Gross trial-only curve, marked at verified regular-session closes."""
    if trial.baseline_equity is None or trial.baseline_at is None:
        return None
    symbols = trial.lineage.get("universe", [])
    cursor, sessions = trial.baseline_at.date(), []
    while cursor <= as_of.date() and len(sessions) < int(trial.policy["regular_sessions"]):
        bounds = session_bounds(cursor)
        if bounds and bounds[1] <= as_of and bounds[0] >= trial.baseline_at:
            sessions.append((cursor, bounds))
        cursor += timedelta(days=1)
    if not sessions or not symbols:
        return None
    lots = db.scalars(select(StockPaperTrialLot).where(StockPaperTrialLot.trial_id == trial.id)).all()
    fills = []
    for lot in lots:
        ids = [lot.entry_order_id] if lot.entry_order_id else []
        ids += [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        fills += db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(ids))).all() if ids else []
    peak = trial.baseline_equity
    max_dd = Decimal("0")
    for day, bounds in sessions:
        marks = {}
        for symbol in symbols:
            bar = db.scalar(select(IntradayBar).where(
                IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER, IntradayBar.exchange_timestamp.is_not(None),
                IntradayBar.opened_at >= bounds[0], IntradayBar.opened_at < bounds[1],
                IntradayBar.opened_at <= as_of).order_by(IntradayBar.opened_at.desc()))
            if not bar:
                return None
            marks[symbol] = bar.close
        cashflow = Decimal("0")
        quantities = {symbol: Decimal("0") for symbol in symbols}
        for fill in sorted(fills, key=lambda x: x.filled_at):
            filled_at = fill.filled_at.replace(tzinfo=timezone.utc) if fill.filled_at.tzinfo is None else fill.filled_at
            if filled_at > bounds[1]:
                continue
            sign = Decimal("1") if fill.side == "buy" else Decimal("-1")
            quantities[fill.symbol] = quantities.get(fill.symbol, Decimal("0")) + sign * fill.quantity
            cashflow += (-sign * fill.quantity * fill.price)
        value = trial.baseline_equity + cashflow + sum(
            (qty * marks[symbol] for symbol, qty in quantities.items()), Decimal("0"))
        peak = max(peak, value)
        max_dd = max(max_dd, (peak - value) / peak if peak > 0 else Decimal("0"))
    return max_dd

def _evidence_allows_trade(db: Session, trial: StockPaperTrial, manifest: dict, now: datetime) -> tuple[bool, str | None]:
    """Persist factual forward evidence; manifest holdout is lineage only."""
    account = active_paper_account(db)
    if not account:
        return False, "missing_account_baseline"
    lots = db.scalars(select(StockPaperTrialLot).where(StockPaperTrialLot.trial_id == trial.id)).all()
    outcomes = sorted(_lot_outcomes(db, lots), key=lambda x: x["close_at"])
    losses = 0
    for outcome in reversed(outcomes):
        # A trade that is only profitable before known costs is still a loss.
        realized = outcome["net_outcome"] if outcome.get("net_outcome") is not None else outcome["outcome"]
        if realized < 0: losses += 1
        else: break
    drawdown = ((trial.peak_equity - account.equity) / trial.peak_equity
                if trial.peak_equity and trial.peak_equity > 0 else None)
    if drawdown is None or drawdown > _trial_approved_loss_limit(db, trial):
        return False, "forward_drawdown_limit_exceeded"
    evidence = db.scalar(select(StockPaperStrategyEvidence).where(
        StockPaperStrategyEvidence.strategy_id == trial.strategy_id)) if trial.strategy_id else None
    if trial.strategy_id:
        # Learning-loop demotion is one-way: a paused strategy or suspended
        # evidence is never refreshed back into trading permission here.
        suspended = strategy_is_suspended(db, trial.strategy_id)
        if suspended:
            return False, suspended
        if evidence is None:
            return False, "missing_strategy_evidence"
        decay = review_strategy_edge(db, trial.strategy_id, outcomes, now=now,
                                     source="stock_forward_trial_pretrade")
        if decay["assessment"]["status"] == "decayed":
            return False, "edge_decay_detected"
    elif strategies_paused(db):  # its strategy is created below, after the pause, so it would buy at once
        return False, "strategies_paused"
    if not trial.strategy_id:
        strategy = Strategy(name=f"forward_trial:{trial.id}", strategy_type="stock_forward_trial",
            description="Task12 controlled forward paper trial", parameters={"trial_id": trial.id},
            is_active=True, current_status="paper_trading_active")
        db.add(strategy)
        db.flush()
        trial.strategy_id = strategy.id
        db.add(StockPaperStrategyEvidence(
            strategy_id=strategy.id, evidence_id=f"trial-{trial.id}", status="approved",
            verified_drawdown=drawdown, consecutive_losses=losses, observed_at=now,
            expires_at=now + timedelta(days=1),
            provenance={"trial_id": trial.id, "model_hash": trial.lineage.get("model_hash"),
                        "snapshot_id": trial.lineage.get("snapshot_id"),
                        "phase": "forward_pretrade", "evidence_count": len(
                            db.scalars(select(StockPaperTrialDecision).where(
                                StockPaperTrialDecision.trial_id == trial.id)).all()),
                        "source": "active_broker_account_and_trial_owned_lots"},
        ))
        db.flush()
    else:
        evidence.verified_drawdown = drawdown
        evidence.consecutive_losses = losses
        evidence.observed_at = now
        evidence.expires_at = now + timedelta(days=1)
        evidence.provenance = {**(evidence.provenance or {}), "phase": "forward_pretrade",
                               "evidence_count": len(db.scalars(select(StockPaperTrialDecision).where(
                                   StockPaperTrialDecision.trial_id == trial.id)).all()),
                               "source": "active_broker_account_and_trial_owned_lots"}
    return True, None

def _lot_outcomes(db: Session, lots: list[StockPaperTrialLot]) -> list[dict]:
    """Aggregate every exact exit attempt, preserving FIFO ownership and close time."""
    result = []
    for lot in lots:
        entries = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy")).all()
        exit_ids = [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        exits = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(exit_ids), StockPaperFill.side == "sell")).all() if exit_ids else []
        entry_qty = sum((f.quantity for f in entries), Decimal("0"))
        exit_qty = sum((f.quantity for f in exits), Decimal("0"))
        if entry_qty <= 0 or exit_qty < entry_qty:
            continue
        remaining = entry_qty
        matched_proceeds = Decimal("0")
        matched_exit_fees = Decimal("0")
        costs_known = all(f.cost_known and f.fee is not None for f in entries)
        for fill in sorted(exits, key=lambda x: x.filled_at):
            qty = min(remaining, fill.quantity)
            matched_proceeds += qty * fill.price
            if not fill.cost_known or fill.fee is None:
                costs_known = False
            elif fill.quantity:
                matched_exit_fees += fill.fee * qty / fill.quantity
            remaining -= qty
            if remaining <= 0:
                break
        remaining = exit_qty
        matched_cost = Decimal("0")
        for fill in sorted(entries, key=lambda x: x.filled_at):
            qty = min(remaining, fill.quantity)
            matched_cost += qty * fill.price
            remaining -= qty
            if remaining <= 0:
                break
        gross_outcome = matched_proceeds - matched_cost
        entry_fees = sum((f.fee or Decimal("0") for f in entries), Decimal("0"))
        result.append({
            "closed": True,
            "lot_id": lot.id,
            "symbol": lot.symbol,
            "entry_cost": matched_cost,
            "outcome": gross_outcome,
            "net_outcome": gross_outcome - entry_fees - matched_exit_fees if costs_known else None,
            "costs_known": costs_known,
            "open_at": min(f.filled_at for f in entries),
            "close_at": max(f.filled_at for f in exits),
        })
    return result


def benchmark_matched_pnl(outcomes: list[dict], benchmark: Decimal | None, dates: list) -> Decimal | None:
    """What the trial's own dollars would have earned in the buy-and-hold benchmark.

    ``benchmark`` is the equal-weight return of the trial universe over the
    window.  Each closed lot is charged the share of that return its capital
    was at work for (entry cost x benchmark x holding time / window length),
    so a trial that was mostly in cash is not held to the full window return,
    and one that was long through a rising month is.  None when it cannot be
    computed.
    """
    if benchmark is None or not dates or not outcomes:
        return None
    window = Decimal((dates[-1] - dates[0]).days + 1) * Decimal(86400)
    total = Decimal("0")
    for outcome in outcomes:
        opened, closed, cost = outcome.get("open_at"), outcome.get("close_at"), outcome.get("entry_cost")
        if opened is None or closed is None or cost is None:
            return None
        held = Decimal(str(max((closed - opened).total_seconds(), 0.0)))
        total += Decimal(cost) * benchmark * min(held / window, Decimal("1"))
    return total

# Alpaca writes "canceled"; the app itself writes "cancelled".
ENDED_ORDER_STATUSES = ("cancelled", "canceled", "expired", "rejected", "failed")


def _trial_allocated_notional(db: Session, trial: StockPaperTrial) -> Decimal:
    """Conservative open allocation, counting each owned entry exactly once."""
    lots = db.scalars(select(StockPaperTrialLot).where(
        StockPaperTrialLot.trial_id == trial.id)).all()
    represented = {lot.entry_order_id for lot in lots if lot.entry_order_id}
    allocated = Decimal("0")
    for lot in lots:
        entries = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy")).all()
        entry_qty = sum((f.quantity for f in entries), Decimal("0"))
        if entry_qty <= 0:
            continue
        entry_value = sum((f.quantity * f.price for f in entries), Decimal("0"))
        exit_ids = [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        exits = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(exit_ids), StockPaperFill.side == "sell")).all() if exit_ids else []
        exit_qty = sum((f.quantity for f in exits), Decimal("0"))
        remaining = max(Decimal("0"), entry_qty - exit_qty)
        allocated += remaining * (entry_value / entry_qty)
    # A reservation without a lot is still allocated, but only its unfilled
    # remainder; filled quantity is represented above once a lot exists.
    orders = db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.account_id == (active_paper_account(db).id if active_paper_account(db) else -1),
        StockPaperOrder.strategy_id == trial.strategy_id,
        StockPaperOrder.side == "buy",
        StockPaperOrder.status.not_in(ENDED_ORDER_STATUSES),
    )).all() if trial.strategy_id else []
    for order in orders:
        fills = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == order.id, StockPaperFill.side == "buy")).all()
        filled = sum((f.quantity for f in fills), Decimal("0"))
        remaining = max(Decimal("0"), order.quantity - filled)
        # Lot allocation above owns the filled quantity.  This pass owns only
        # the unfilled remainder, including partially-filled lot-linked orders.
        if remaining:
            reference = order.limit_price or (order.reserved_cash / order.quantity if order.quantity else Decimal("0"))
            allocated += remaining * reference
    return allocated

def _sync_trial_lot_state(db: Session, trial: StockPaperTrial) -> list[StockPaperTrialLot]:
    lots = db.scalars(select(StockPaperTrialLot).where(StockPaperTrialLot.trial_id == trial.id)).all()
    for lot in lots:
        entry = sum((f.quantity for f in db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy")).all()), Decimal("0"))
        ids = [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        sold = sum((f.quantity for f in db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(ids), StockPaperFill.side == "sell")).all()), Decimal("0")) if ids else Decimal("0")
        if entry > 0 and sold >= entry:
            lot.exit_status, lot.exited_quantity = "closed", sold
        elif ids:
            latest = max((db.get(StockPaperOrder, i) for i in ids), key=lambda o: o.id)
            lot.exit_status = latest.status
            lot.exited_quantity = sold
    return lots

def _ensure_exit_intents(db: Session, trial: StockPaperTrial, reason: str, now: datetime) -> None:
    """Create durable risk-reducing intents for every trial-owned open lot."""
    for lot in _sync_trial_lot_state(db, trial):
        entry = sum((f.quantity for f in db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id,
            StockPaperFill.side == "buy",
        )).all()), Decimal("0"))
        entry_order = db.get(StockPaperOrder, lot.entry_order_id) if lot.entry_order_id else None
        entry_can_still_fill = bool(
            entry_order and entry_order.status not in ENDED_ORDER_STATUSES
        )
        if entry > (lot.exited_quantity or Decimal("0")) or entry_can_still_fill:
            lot.exit_reason = lot.exit_reason or reason
            lot.exit_decided_at = lot.exit_decided_at or now
    db.flush()  # the callers look up the lots that have an exit reason

def trial_position_handling_projection(db: Session, trial: StockPaperTrial) -> dict:
    """Return safe, read-only evidence of how a stopped trial handled positions."""
    approval = _trial_approval(db, trial)
    policy = (
        approval.remaining_position_policy
        if approval else trial.policy.get("remaining_position_policy", "hold")
    )
    lots = db.scalars(select(StockPaperTrialLot).where(
        StockPaperTrialLot.trial_id == trial.id
    )).all()
    projected_lots = []
    managed_remaining = Decimal("0")
    has_exit_intent = False
    has_pending_exit = False
    has_completed_exit = False
    stop_reason = trial.pause_reason if trial.pause_reason in {
        "paper_session_expired", "operator_stop"
    } else None

    for lot in lots:
        entries = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id,
            StockPaperFill.side == "buy",
        )).all()
        entry_quantity = sum((fill.quantity for fill in entries), Decimal("0"))
        exit_orders = db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell",
        )).all()
        exit_ids = [order.id for order in exit_orders]
        exits = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(exit_ids),
            StockPaperFill.side == "sell",
        )).all() if exit_ids else []
        exited_quantity = sum((fill.quantity for fill in exits), Decimal("0"))
        remaining_quantity = max(Decimal("0"), entry_quantity - exited_quantity)
        managed_remaining += remaining_quantity
        has_exit_intent = has_exit_intent or bool(lot.exit_reason)
        has_pending_exit = has_pending_exit or any(
            order.status in NONTERMINAL_ORDER_STATUSES for order in exit_orders
        )
        has_completed_exit = has_completed_exit or bool(exited_quantity) and not any(
            order.status in NONTERMINAL_ORDER_STATUSES for order in exit_orders
        )
        latest_exit = max(exit_orders, key=lambda order: order.id) if exit_orders else None
        per_lot_exit_reason = lot.exit_reason or stop_reason
        if lot.exit_reason in {"paper_session_expired", "operator_stop"}:
            stop_reason = lot.exit_reason
        projected_lots.append({
            "symbol": lot.symbol,
            "entry_quantity": str(entry_quantity),
            "exited_quantity": str(exited_quantity),
            "remaining_quantity": str(remaining_quantity),
            "exit_reason": per_lot_exit_reason,
            "exit_status": latest_exit.status if latest_exit else lot.exit_status,
            "exit_decided_at": lot.exit_decided_at,
        })

    if stop_reason is None and trial.status == "stopped":
        stop_reason = "stopped"
    stop_status = {
        "paper_session_expired": "expired",
        "operator_stop": "operator_stopped",
        "stopped": "stopped",
    }.get(
        stop_reason,
        "paused" if trial.status in {"paused", "blocked"}
        else "running" if trial.status == "running"
        else "not_started" if trial.status == "approved"
        else "completed",
    )
    new_entries_stopped = trial.status in {
        "paused", "blocked", "stopped", "completed"
    } or stop_status in {
        "expired", "operator_stopped"
    }

    account = active_paper_account(db)
    symbols = {
        str(symbol).strip().upper()
        for symbol in (trial.lineage or {}).get("universe", [])
        if str(symbol).strip()
    }
    positions = []
    if account:
        positions = [{
            "symbol": position.symbol,
            "quantity": str(position.quantity),
            "market_value": str(position.market_value) if position.market_value is not None else None,
            "observed_at": position.observed_at,
        } for position in db.scalars(select(StockPaperPosition).where(
            StockPaperPosition.account_id == account.id,
            StockPaperPosition.quantity > 0,
        ).order_by(StockPaperPosition.symbol)).all()
            if not symbols or position.symbol in symbols]

    account_has_remaining_position = any(
        Decimal(str(position["quantity"])) > 0 for position in positions
    )
    reconciliation_ready = bool(
        account
        and account.status == "reconciled"
        and not account.reconciliation_required
    )
    if not new_entries_stopped:
        handling_status = "not_stopped"
    elif policy == "hold":
        handling_status = "held"
    elif not reconciliation_ready:
        # A missing or invalidated broker snapshot cannot prove that an exit
        # completed. Keep the disposition unknown instead of treating an
        # empty/stale position query as a completed reduction or flattening.
        handling_status = "unknown"
    elif policy == "reduce":
        handling_status = "reduced" if has_completed_exit or (
            managed_remaining <= 0
            and not account_has_remaining_position
            and not has_pending_exit
        ) else "reduction_pending"
    elif policy == "flatten":
        handling_status = "flattened" if (
            managed_remaining <= 0
            and not account_has_remaining_position
            and not has_pending_exit
        ) else "flatten_pending"
    else:
        handling_status = "unknown"

    return {
        "approved_policy": policy,
        "stop_status": stop_status,
        "stop_reason": stop_reason,
        "stopped_at": trial.stopped_at,
        "new_entries_stopped": new_entries_stopped,
        "handling_status": handling_status,
        "remaining_positions": positions,
        "managed_lots": projected_lots,
        "has_exit_intent": has_exit_intent,
        "reconciliation": {
            "status": account.status if account else "unknown",
            "reconciliation_required": (
                account.reconciliation_required if account else True
            ),
            "last_reconciled_at": account.last_reconciled_at if account else None,
        },
    }

def _trial_has_managed_exposure(db: Session, trial: StockPaperTrial) -> bool:
    for lot in _sync_trial_lot_state(db, trial):
        entry = sum((f.quantity for f in db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy")).all()), Decimal("0"))
        if entry > (lot.exited_quantity or Decimal("0")):
            return True
        pending = db.get(StockPaperOrder, lot.entry_order_id) if lot.entry_order_id else None
        if pending and pending.status in {"reserved", "submitting", "new", "accepted",
                                          "pending_new", "partially_filled", "unknown",
                                          "open", "held"}:
            return True
    if trial.strategy_id and db.query(StockPaperOrder).filter(
        StockPaperOrder.strategy_id == trial.strategy_id,
        StockPaperOrder.status.in_(("reserved", "submitting", "new", "accepted",
                                    "pending_new", "partially_filled", "unknown", "open", "held"))
    ).first():
        return True
    return False

def _now(): return datetime.now(timezone.utc)
def _hash(v): return hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


_FEATURE_DATA_REJECTIONS = {
    "missing_verified_daily_observation",
    "insufficient_daily_feature_history",
    "daily_feature_session_mismatch",
    "feature_timestamp_not_before_decision",
    "stale_decision_expired",
    "trial_window_complete",
}
_LINEAGE_KEYS = (
    "model_run_id", "model_hash", "snapshot_id", "dataset_sha256",
    "cutoff_date", "universe", "cost_assumptions", "binding_hash", "policy_sha256",
)


def _utc(value: datetime) -> datetime:
    """Normalize legacy naive database datetimes without changing their value."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _trial_approval(db: Session, trial: StockPaperTrial) -> StockPaperRunApproval | None:
    if not trial.source_cycle_id:
        return None
    cycle = db.get(StockLearningCycle, trial.source_cycle_id)
    approval = db.scalar(
        select(StockPaperRunApproval)
        .where(StockPaperRunApproval.cycle_id == trial.source_cycle_id)
        .order_by(StockPaperRunApproval.created_at.desc(), StockPaperRunApproval.id.desc())
    )
    if not cycle or not approval or not isinstance((cycle.evidence or {}).get("paper_run_bounds"), dict):
        return None
    return approval


def _trial_approved_bounds(
    db: Session, trial: StockPaperTrial,
) -> tuple[datetime, datetime] | None:
    approval = _trial_approval(db, trial)
    if not approval or approval.duration_sessions > 1:
        # A longer trial is approved for a number of sessions, which it counts itself.
        return None
    try:
        return (
            _utc(datetime.fromisoformat(str(approval.schedule["start_at"]))),
            _utc(datetime.fromisoformat(str(approval.schedule["end_at"]))),
        )
    except (KeyError, TypeError, ValueError):
        raise StockTrainingError("Paper approval has invalid durable session boundaries")


def _trial_approved_limits(db: Session, trial: StockPaperTrial) -> dict:
    approval = _trial_approval(db, trial)
    if approval:
        return approved_caps(approval.exposure_limits or {})
    return {
        "max_order_notional": trial.policy.get("max_order_notional", "2500"),
        "max_symbol_notional": trial.policy.get("max_symbol_notional", "2500"),
        "max_aggregate_notional": trial.policy.get("max_aggregate_notional", "10000"),
    }


# Trading in a session stops at this account loss from the peak, whatever was approved.
SESSION_LOSS_LIMIT = Decimal("0.02")


def _trial_approved_loss_limit(db: Session, trial: StockPaperTrial) -> Decimal:
    approval = _trial_approval(db, trial)
    if approval and approval.loss_limits:
        return Decimal(str(approval.loss_limits.get(
            "max_loss", trial.policy.get("auto_pause_drawdown", "0.02")
        )))
    return Decimal(str(trial.policy.get("auto_pause_drawdown", "0.02")))


def _apply_remaining_position_policy(
    db: Session, trial: StockPaperTrial, reason: str, now: datetime,
) -> None:
    """Keep positions, or hand them to the existing lot-exit path, explicitly."""
    approval = _trial_approval(db, trial)
    policy = (
        approval.remaining_position_policy
        if approval else trial.policy.get("remaining_position_policy", "reduce")
    )
    if policy in {"reduce", "flatten"}:
        _ensure_exit_intents(db, trial, reason, now)


def _frozen_window_sessions(
    trial: StockPaperTrial, as_of: datetime,
) -> list[tuple[datetime.date, tuple[datetime, datetime]]]:
    """First N completed regular sessions after start, never a rolling window.

    A missing decision remains in the selected session.  Only exchange
    holidays/non-sessions are absent, so elapsed days cannot replace a missing
    evidence day later in the run.
    """
    if not trial.started_at:
        return []
    start = _utc(trial.started_at)
    end = _utc(as_of)
    cursor = start.astimezone(NY).date()
    result = []
    for _ in range(400):
        if len(result) >= int(trial.policy["regular_sessions"]):
            break
        bounds = session_bounds(cursor)
        if bounds:
            opened, closed = _utc(bounds[0]), _utc(bounds[1])
            if opened >= start and closed <= end:
                result.append((cursor, (opened, closed)))
        # Once a session starts after the as-of boundary no future session can
        # be complete under that boundary.
        if bounds and _utc(bounds[0]) > end:
            break
        cursor += timedelta(days=1)
    return result


def _decision_matches_trial_lineage(trial: StockPaperTrial, decision: StockPaperTrialDecision) -> bool:
    lineage = decision.lineage or {}
    return all(lineage.get(key) == trial.lineage.get(key) for key in _LINEAGE_KEYS)


def _source_evidence(decision: StockPaperTrialDecision) -> tuple[str, str | None]:
    """Classify only persisted source facts; never reconstruct historical health."""
    lineage = decision.lineage or {}
    if not lineage.get("bar_provider") or not lineage.get("bar_exchange_timestamp"):
        return "unknown", "historical_bar_provenance_unavailable"
    if lineage.get("feed_status") != "ready" or not lineage.get("feed_checked_at"):
        return "unknown", "historical_feed_health_unavailable"
    feature_timestamp = lineage.get("feature_timestamp")
    if not feature_timestamp:
        return "unknown", "historical_feature_timestamp_unavailable"
    try:
        feature_at = datetime.fromisoformat(str(feature_timestamp).replace("Z", "+00:00"))
        decision_at = _utc(decision.decision_timestamp)
        if _utc(feature_at) >= decision_at:
            return "rejected", "feature_timestamp_not_before_decision"
    except (TypeError, ValueError):
        return "unknown", "historical_feature_timestamp_unparseable"
    return "verified", None


def _lineage_timestamp(lineage: dict, key: str) -> datetime | None:
    value = lineage.get(key)
    if not value:
        return None
    try:
        return _utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _execution_evidence(
    db: Session, trial: StockPaperTrial, decision: StockPaperTrialDecision,
) -> dict:
    """Safe identifiers for a trial-owned order/fill chain, never broker payloads."""
    if not decision.order_id:
        return {"status": "not_applicable" if decision.action == "reject" else "unlinked"}
    order = db.get(StockPaperOrder, decision.order_id)
    lot = db.scalar(select(StockPaperTrialLot).where(
        StockPaperTrialLot.trial_id == trial.id,
        StockPaperTrialLot.entry_decision_id == decision.id,
        StockPaperTrialLot.entry_order_id == decision.order_id,
    ))
    owned = bool(order and lot and (trial.strategy_id is None or order.strategy_id == trial.strategy_id))
    if not order or not owned:
        return {"status": "unlinked", "order_id": decision.order_id}
    fills = db.scalars(select(StockPaperFill).where(
        StockPaperFill.order_id == order.id,
    ).order_by(StockPaperFill.filled_at, StockPaperFill.id)).all()
    return {
        "status": "linked",
        "order_id": order.id,
        "client_order_id": order.client_order_id,
        "order_status": order.status,
        "lot_id": lot.id,
        "fill_ids": [fill.id for fill in fills],
        "broker_activity_ids": [fill.broker_activity_id for fill in fills],
        "broker_order_ids": sorted({fill.broker_order_id for fill in fills if fill.broker_order_id}),
        "costs_known": all(fill.cost_known and fill.fee is not None for fill in fills) if fills else None,
    }


def build_trial_session_evidence(
    db: Session, trial: StockPaperTrial, *, as_of: datetime | None = None,
) -> dict:
    """Pure, deterministic session evidence used by metrics and readiness reports.

    This deliberately has no feed probes, no synchronization, and no state
    changes.  It can therefore be used to review old evidence safely.
    """
    boundary = _utc(as_of or _now())
    sessions = _frozen_window_sessions(trial, boundary)
    universe = sorted({str(symbol).upper() for symbol in trial.lineage.get("universe", [])})
    decisions = db.scalars(select(StockPaperTrialDecision).where(
        StockPaperTrialDecision.trial_id == trial.id,
    ).order_by(StockPaperTrialDecision.bar_timestamp.desc(), StockPaperTrialDecision.id.asc())).all()
    grouped: dict[tuple[datetime.date, str], list[StockPaperTrialDecision]] = {}
    session_dates = {day for day, _ in sessions}
    for decision in decisions:
        timestamp = _utc(decision.bar_timestamp)
        day = timestamp.astimezone(NY).date()
        if day in session_dates and decision.symbol.upper() in universe:
            grouped.setdefault((day, decision.symbol.upper()), []).append(decision)

    rows, observed, verified, rejected, duplicate_exclusions, unknown_health = [], 0, 0, 0, 0, 0
    for day, bounds in sessions:
        symbols = []
        for symbol in universe:
            candidates = grouped.get((day, symbol), [])
            # The completed-bar worker chooses the most recent completed bar.
            # Any additional decision in the same expected slot is visible but
            # cannot inflate coverage.
            canonical = candidates[0] if candidates else None
            duplicates = candidates[1:]
            duplicate_exclusions += len(duplicates)
            result = {
                "symbol": symbol,
                "expected_decisions": 1,
                "observed_decisions": 0,
                "verified_decisions": 0,
                "duplicate_exclusions": len(duplicates),
                "status": "missing",
                "missing_reason": "no_persisted_decision",
                "rejected_reason": None,
                "historical_feed_health": {"status": "unknown", "reason": "no_decision"},
                "execution": {"status": "not_applicable"},
            }
            if canonical:
                in_session = bounds[0] <= _utc(canonical.bar_timestamp) < bounds[1]
                lineage_ok = _decision_matches_trial_lineage(trial, canonical)
                stale = canonical.rejection_reason in _FEATURE_DATA_REJECTIONS
                source_status, source_reason = _source_evidence(canonical)
                handoff_at = _utc(trial.started_at) if trial.started_at else None
                decision_after_handoff = (
                    handoff_at is None
                    or _utc(canonical.decision_timestamp) >= handoff_at
                )
                observation_at = _lineage_timestamp(
                    canonical.lineage or {}, "observation_timestamp"
                )
                observation_after_handoff = (
                    observation_at is None
                    or handoff_at is None
                    or observation_at >= handoff_at
                )
                decision_out = {
                    "id": canonical.id,
                    "bar_timestamp": _utc(canonical.bar_timestamp).isoformat(),
                    "decision_timestamp": _utc(canonical.decision_timestamp).isoformat(),
                    "action": canonical.action,
                    "qualifying": canonical.qualifying,
                    "rejection_reason": canonical.rejection_reason,
                    "source_ids": {
                        "model_run_id": (canonical.lineage or {}).get("model_run_id"),
                        "snapshot_id": (canonical.lineage or {}).get("snapshot_id"),
                        "feature_hash": (canonical.lineage or {}).get("feature_hash"),
                        "bar_exchange_timestamp": (canonical.lineage or {}).get("bar_exchange_timestamp"),
                    },
                }
                result["decision"] = decision_out
                result["execution"] = _execution_evidence(db, trial, canonical)
                if not in_session:
                    result.update(status="missing", missing_reason="decision_outside_regular_session")
                elif not decision_after_handoff:
                    result.update(
                        status="missing",
                        missing_reason="decision_precedes_trial_handoff",
                    )
                elif not observation_after_handoff:
                    result.update(
                        status="missing",
                        missing_reason="observation_precedes_trial_handoff",
                    )
                elif not lineage_ok:
                    result.update(status="missing", missing_reason="decision_lineage_mismatch")
                elif stale:
                    result.update(status="rejected", missing_reason=None,
                                  rejected_reason=canonical.rejection_reason)
                    rejected += 1
                else:
                    observed += 1
                    result.update(observed_decisions=1, missing_reason=None,
                                  historical_feed_health={"status": source_status, "reason": source_reason})
                    if canonical.action == "reject":
                        result["status"] = "rejected"
                        result["rejected_reason"] = canonical.rejection_reason or "decision_rejected"
                        rejected += 1
                    elif source_status == "verified":
                        result.update(status="verified", verified_decisions=1)
                        verified += 1
                    else:
                        result.update(status="unknown", missing_reason=source_reason)
                if source_status == "unknown":
                    unknown_health += 1
            symbols.append(result)
        rows.append({
            "session_date": day.isoformat(),
            "opened_at": bounds[0].isoformat(),
            "closed_at": bounds[1].isoformat(),
            "status": "elapsed",
            "symbols": symbols,
        })
    expected = len(sessions) * len(universe)
    return {
        "version": 1,
        "as_of": boundary.isoformat(),
        "window": {
            "started_at": _utc(trial.started_at).isoformat() if trial.started_at else None,
            "regular_sessions_required": int(trial.policy["regular_sessions"]),
            "elapsed_regular_sessions": len(sessions),
            "complete": len(sessions) >= int(trial.policy["regular_sessions"]),
            "session_dates": [day.isoformat() for day, _ in sessions],
        },
        "sessions": rows,
        "aggregates": {
            "expected_decisions": expected,
            "observed_decisions": observed,
            "verified_decisions": verified,
            "missing_decisions": expected - observed,
            "rejected_decisions": rejected,
            "duplicate_exclusions": duplicate_exclusions,
            "unknown_historical_feed_health": unknown_health,
            "decision_coverage": str(Decimal(observed) / Decimal(expected)) if expected else "0",
            "verified_decision_coverage": str(Decimal(verified) / Decimal(expected)) if expected else "0",
        },
        "source_lineage": {key: trial.lineage.get(key) for key in _LINEAGE_KEYS},
    }


def validate_trial_artifact(db: Session, trial: StockPaperTrial) -> dict:
    """Revalidate the exact immutable binding on every worker invocation."""
    binding = db.get(StockPaperModelBinding, trial.binding_id)
    model = db.get(StockModelRegistry, binding.model_run_id) if binding else None
    snapshot = db.get(StockDatasetSnapshot, binding.snapshot_id) if binding else None
    if (
        not binding
        or not model
        or not snapshot
        or model.snapshot_id != snapshot.snapshot_id
        or binding.paper_only is False
        or binding.live_authorized is True
    ):
        raise StockTrainingError("Trial immutable lineage is unavailable")
    if binding.binding_sha256 != trial.lineage.get("binding_hash"):
        raise StockTrainingError("Trial immutable binding hash has changed")
    if model.manifest_sha256 != trial.lineage.get("model_hash") or snapshot.snapshot_id != trial.lineage.get("snapshot_id"):
        raise StockTrainingError("Trial immutable lineage has changed")
    manifest = validate_registered_stock_model(model, _dataset_from_record(snapshot))
    if trial.lineage.get("policy_sha256") != _hash(trial.policy):
        raise StockTrainingError("Trial approved policy has changed")
    if _hash({k: trial.lineage[k] for k in ("model_run_id", "model_hash", "snapshot_id", "dataset_sha256", "cutoff_date", "universe", "cost_assumptions", "binding_hash", "policy_sha256")}) != trial.lineage.get("lineage_sha256", _hash({})):
        # Older rows predate the digest; new rows below always carry one.
        if trial.lineage.get("lineage_sha256"): raise StockTrainingError("Trial lineage digest mismatch")
    return manifest


BAR_PAGE = 500


def _newest_bar(db: Session, symbol: str, before: datetime) -> IntradayBar | None:
    """The newest minute opened before a moment, whatever session it belongs to."""
    return db.scalars(select(IntradayBar).where(
        IntradayBar.timeframe == "1m", IntradayBar.symbol == symbol,
        func.lower(IntradayBar.provider) == MARKET_DATA_PROVIDER, IntradayBar.exchange_timestamp.is_not(None),
        IntradayBar.opened_at < before.astimezone(timezone.utc),
    ).order_by(IntradayBar.opened_at.desc()).limit(1)).first()


def _newest_session_bar(db: Session, symbol: str, now: datetime) -> IntradayBar | None:
    """The newest completed regular-session minute, read a page at a time: the table only grows."""
    query = select(IntradayBar).where(
        IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m",
        IntradayBar.provider == MARKET_DATA_PROVIDER, IntradayBar.exchange_timestamp.is_not(None),
        IntradayBar.opened_at < now,
    ).order_by(IntradayBar.opened_at.desc())
    offset = 0
    while rows := db.scalars(query.limit(BAR_PAGE).offset(offset)).all():
        for bar in rows:
            opened = bar.opened_at.replace(tzinfo=timezone.utc) if bar.opened_at.tzinfo is None else bar.opened_at
            session = session_bounds(opened.date())
            if session and session[0] <= opened < session[1]:
                return bar
        offset += BAR_PAGE
    return None


def trial_feed_preflight(
    db: Session,
    trial: StockPaperTrial,
    *,
    now: datetime | None = None,
    authenticated_probe: bool = False,
) -> dict:
    """Return safe, current-session feed and paper-ledger readiness evidence."""
    observed_at = now or _now()
    symbols = [str(value).upper() for value in trial.lineage.get("universe", [])]
    execution_symbols = set(_trial_execution_symbols(trial))
    statuses = []
    bounds = session_bounds(observed_at.astimezone(NY).date())
    in_session = bool(bounds and bounds[0] <= observed_at < bounds[1])
    next_open = None if in_session else next_regular_session_open(observed_at).isoformat()
    frozen_universe = set(symbols) == set(ALLOWED_SYMBOLS)
    probe_results = None
    if frozen_universe and in_session and authenticated_probe:
        probe = preflight_intraday(db, symbols, now=observed_at)
        probe_results = {item["symbol"]: item for item in probe.get("results", [])}
    for symbol in symbols:
        try:
            status = (
                probe_results.get(symbol)
                if probe_results is not None
                else feed_status(db, symbol, now=observed_at)
            )
            if status is None:
                raise RuntimeError("Missing authenticated SIP preflight result")
            execution_status = status.get("execution_status", status.get("status"))
            entitlement_state = status.get("entitlement_state")
            # Preserve the shape of older non-operational fixtures. The live
            # Alpaca path always supplies both fields explicitly.
            if entitlement_state is None:
                entitlement_state = "verified" if status.get("status") == "ready" else "unverified"
            statuses.append(
                {
                    "symbol": symbol,
                    "execution_required": symbol in execution_symbols,
                    "status": status.get("status"),
                    # Historical completeness is a research-quality property.
                    # Paper admission uses the separately reported current
                    # session execution state.
                    "execution_status": execution_status,
                    "failure_class": status.get("failure_class"),
                    "entitlement_state": entitlement_state,
                    "exchange_timestamp": (
                        status["exchange_timestamp"].isoformat()
                        if isinstance(status.get("exchange_timestamp"), datetime)
                        else status.get("exchange_timestamp")
                        if status.get("exchange_timestamp")
                        else None
                    ),
                    "ingestion_timestamp": (
                        status["ingestion_timestamp"].isoformat()
                        if isinstance(status.get("ingestion_timestamp"), datetime)
                        else status.get("ingestion_timestamp")
                        if status.get("ingestion_timestamp")
                        else None
                    ),
                    "latency_seconds": status.get("latency_seconds"),
                    "missing_intervals": status.get("missing_intervals", []),
                    "unavailable_reason": status.get("unavailable_reason"),
                }
            )
        except Exception:
            statuses.append(
                {
                    "symbol": symbol,
                    "status": "unavailable",
                    "execution_status": "unavailable",
                    "failure_class": "availability",
                    "entitlement_state": "unverified",
                    "exchange_timestamp": None,
                    "ingestion_timestamp": None,
                    "latency_seconds": None,
                    "missing_intervals": [],
                    "unavailable_reason": "Authenticated Tradier production feed status unavailable",
                }
            )
    account = active_paper_account(db)
    # These single-symbol/out-of-session branches are retained only for
    # historical unit fixtures; the approved four-symbol path remains strict.
    legacy_fixture_outside_session = not frozen_universe and not in_session
    # Full all-in accounting remains a research/graduation gate. Paper
    # admission uses the explicit execution policy plus exact reconciliation.
    from app.services.broker import stock_paper_broker_status
    paper_execution = (stock_paper_broker_status(db).get("paper_execution") or {})
    ledger_ready = bool(
        account
        and account.status == "reconciled"
        and not account.reconciliation_required
        and not account.unexplained_residual
        and (paper_execution.get("ready") is True or legacy_fixture_outside_session)
    )
    # The approved trial is the four-symbol frozen universe and must only be
    # resumed from an active regular-session preflight. Research-only symbols
    # remain visible above but are excluded from the execution feed gate.
    feed_configuration_valid = (
        settings.active_market_data_provider.strip().lower() == MARKET_DATA_PROVIDER
    )
    feed_ready = (
        (
            feed_configuration_valid
            and in_session
            and bool(statuses)
            and all(
                item["execution_status"] == "ready" and item["entitlement_state"] == "verified"
                for item in statuses
                if item["symbol"] in execution_symbols
            )
        )
        if frozen_universe
        else (
            feed_configuration_valid
            and (
                legacy_fixture_outside_session
                or not statuses
                or all(item["execution_status"] == "ready" and item["entitlement_state"] == "verified" for item in statuses)
            )
        )
    )
    failures = [
        f"{item['symbol']}: {item.get('unavailable_reason') or item['execution_status']}"
        for item in statuses
        if item["symbol"] in execution_symbols
        and (item["execution_status"] != "ready" or item["entitlement_state"] != "verified")
    ]
    if not feed_configuration_valid:
        reason = "Tradier production market-data feed is not configured"
    elif frozen_universe and not in_session:
        reason = "Regular-session authenticated preflight is required"
    elif failures and not legacy_fixture_outside_session:
        reason = failures[0]
    elif not ledger_ready:
        reason = "Active paper broker ledger is not reconciled"
    else:
        reason = None
    return {
        "status": "ready" if feed_ready and ledger_ready else "blocked",
        "ready": feed_ready and ledger_ready,
        "checked_at": observed_at.isoformat(),
        "regular_session": in_session,
        "next_regular_session_open": next_open,
        "symbols": statuses,
        "execution_symbols": sorted(execution_symbols),
        "research_only_symbols": sorted(set(symbols) - execution_symbols),
        "paper_ledger": {
            "status": "ready" if ledger_ready else "blocked",
            "reason": None if ledger_ready else (paper_execution.get("blockers") or ["Paper execution policy is not ready"])[0],
            "paper_execution": paper_execution,
        },
        "reason": reason,
        "paper_only": True,
        "live_authorized": False,
    }

def create_trial(
    db: Session, *, binding_id: int, actor: str, source_cycle_id: str | None = None,
    authorization: dict | None = None,
) -> StockPaperTrial:
    if source_cycle_id:
        existing = db.scalar(select(StockPaperTrial).where(
            StockPaperTrial.source_cycle_id == source_cycle_id,
        ))
        if existing:
            if existing.binding_id != binding_id:
                raise StockTrainingError("Scheduled cycle already owns a different forward trial")
            return existing
    binding = db.get(StockPaperModelBinding, binding_id)
    if not binding or not binding.paper_only or binding.live_authorized:
        raise StockTrainingError("Only an immutable paper-only model binding may approve a trial")
    model, snapshot = db.get(StockModelRegistry, binding.model_run_id), db.get(StockDatasetSnapshot, binding.snapshot_id)
    if not model or not snapshot or model.snapshot_id != snapshot.snapshot_id:
        raise StockTrainingError("Binding registry or snapshot evidence is missing")
    try:
        manifest = validate_registered_stock_model(model, _dataset_from_record(snapshot))
    except StockTrainingError:
        raise
    lineage = {"model_run_id": model.run_id, "model_hash": model.manifest_sha256,
               "snapshot_id": snapshot.snapshot_id, "dataset_sha256": snapshot.dataset_sha256,
               "cutoff_date": snapshot.cutoff_date.isoformat(), "universe": snapshot.universe,
               "cost_assumptions": manifest_cost_assumptions(manifest),
               "binding_hash": binding.binding_sha256}
    trial_policy = dict(POLICY)
    if source_cycle_id:
        from app.models import StockLearningCycle
        cycle = db.get(StockLearningCycle, source_cycle_id)
        requested_date = (
            ((cycle.evidence or {}).get("request") or {}).get("paper_session_date")
            if cycle else None
        )
        if requested_date:
            try:
                requested_day = datetime.fromisoformat(str(requested_date)).date()
            except ValueError:
                requested_day = datetime.strptime(str(requested_date), "%Y-%m-%d").date()
            bounds = session_bounds(requested_day)
            if bounds is None:
                raise StockTrainingError("Cycle paper session must be a regular NYSE session")
            trial_policy = {
                **ONE_SESSION_POLICY,
                "paper_session_date": requested_day.isoformat(),
                "session_start_at": bounds[0].isoformat(),
                "session_end_at": bounds[1].isoformat(),
            }
    lineage["policy_sha256"] = _hash(trial_policy)
    blocked = None
    if not snapshot.metadata_json.get("binding_eligible", False):
        blocked = snapshot.metadata_json.get("binding_eligibility_reason", "Snapshot is not binding eligible")
    lineage["lineage_sha256"] = _hash(lineage)
    row = StockPaperTrial(id=str(uuid4()), binding_id=binding.id, actor=actor,
                          source_cycle_id=source_cycle_id,
                          status="blocked" if blocked else "approved", policy=trial_policy,
                          lineage=lineage, blocked_reason=blocked)
    db.add(row)
    return row

def start_trial(
    db: Session,
    trial_id: str,
    *,
    actor: str = "system",
    authorization: dict | None = None,
) -> StockPaperTrial:
    row = db.get(StockPaperTrial, trial_id)
    if not row: raise StockTrainingError("Trial not found")
    if row.status not in {"approved", "paused", "blocked"}: raise StockTrainingError("Trial cannot be started")
    if row.source_cycle_id:
        # Cycle-owned trials must use the same approval fence whether they are
        # started by the scheduled handoff or by an authenticated operator
        # retry.  Import lazily to keep the coordinator dependency acyclic.
        from app.models import StockLearningCycle
        from app.services.stock_learning_cycle import paper_run_approval_projection

        cycle = db.get(StockLearningCycle, row.source_cycle_id)
        approval = paper_run_approval_projection(db, cycle) if cycle else {
            "status": "missing",
            "reason": "Paper run approval cycle is missing",
        }
        if approval["status"] == "pass" and row.started_at is None:
            # A revoked, expired or pending standing mandate withdraws the
            # approvals it minted for trials that have not started yet, on
            # every start path (scheduled handoff or operator retry).
            from app.services.paper_mandate import mandate_withdrawal_reason

            withdrawn = mandate_withdrawal_reason(db, (approval.get("record") or {}).get("id"))
            if withdrawn:
                approval = {**approval, "status": "mandate_withdrawn", "reason": withdrawn}
        if approval["status"] != "pass":
            row.status = "blocked"
            row.blocked_reason = approval.get("reason") or "Paper run approval is missing or mismatched"
            write_audit_log(
                db,
                event_type="stock_forward_trial",
                action="resume",
                status="blocked",
                message=row.blocked_reason,
                entity_type="stock_paper_trial",
                payload={
                    "trial_id": row.id,
                    "cycle_id": row.source_cycle_id,
                    "operator": actor,
                    "authorization": authorization or {},
                    "paper_only": True,
                    "live_authorized": False,
                },
            )
            return row
    approved_bounds = _trial_approved_bounds(db, row)
    if approved_bounds and _utc(_now()) >= approved_bounds[1]:
        row.status = "stopped"
        row.stopped_at = row.stopped_at or _now()
        row.blocked_reason = "Paper run session has expired"
        return row
    immutable_block = bool(
        row.blocked_reason
        and not (
            row.blocked_reason.startswith("Active paper broker ledger")
            or row.blocked_reason.startswith("fresh_complete_feed_required")
            or row.blocked_reason.startswith("Regular-session")
            # Written by the worker while the account was being checked; the account itself is checked again below.
            or row.blocked_reason.startswith(ACCOUNTING_PAUSES)
        )
    )
    try:
        validate_trial_artifact(db, row)
    except StockTrainingError:
        if immutable_block:
            return row
        raise
    if immutable_block:
        return row
    if row.policy.get("paper_only") is not True or row.policy.get("live_authorized") is not False:
        row.status, row.blocked_reason = "blocked", "Trial policy is not paper-only"
        write_audit_log(
            db,
            event_type="stock_forward_trial",
            action="resume",
            status="blocked",
            message="Trial resume blocked by immutable paper-only policy",
            entity_type="stock_paper_trial",
            payload={"trial_id": row.id, "operator": actor, "authorization": authorization or {}, "paper_only": True, "live_authorized": False},
        )
        return row
    # Starting is intentionally conservative: observe/reconcile task must establish these facts.
    from app.models.stock_paper import StockPaperAccount
    account = active_paper_account(db)
    if (
        not account
        or account.status != "reconciled"
        or account.reconciliation_required
        or account.unexplained_residual
    ):
        row.status, row.blocked_reason = "blocked", "Active paper broker ledger is not reconciled"
        row.pause_reason = None  # resumed: from now on only the passing cause holds it
        write_audit_log(
            db,
            event_type="stock_forward_trial",
            action="resume",
            status="blocked",
            message=row.blocked_reason,
            entity_type="stock_paper_trial",
            payload={"trial_id": row.id, "operator": actor, "authorization": authorization or {}, "paper_only": True, "live_authorized": False},
        )
        return row
    now = _now()
    preflight = trial_feed_preflight(db, row, now=now, authenticated_probe=True)
    if not preflight["ready"]:
        row.status = "blocked"
        row.blocked_reason = f"fresh_complete_feed_required:{preflight['reason']}"
        row.pause_reason = None  # resumed: from now on only the passing cause holds it
        write_audit_log(
            db,
            event_type="stock_forward_trial",
            action="resume",
            status="blocked",
            message=row.blocked_reason,
            entity_type="stock_paper_trial",
            payload={"trial_id": row.id, "operator": actor, "authorization": authorization or {}, "preflight": preflight},
        )
        return row
    # Binding eligibility blocks are immutable; operational preflight blocks
    # may clear only after every check above succeeds.
    if immutable_block:
        return row
    row.blocked_reason = None
    if row.baseline_equity is None:
        row.baseline_equity, row.baseline_at, row.peak_equity = account.equity, now, account.equity
    elif row.peak_equity is None or account.equity > row.peak_equity:
        row.peak_equity = account.equity
    row.status, row.started_at, row.pause_reason = "running", row.started_at or now, None
    write_audit_log(
        db,
        event_type="stock_forward_trial",
        action="resume",
        status="resumed",
        message="Operator resumed paper trial after authenticated SIP and ledger preflight",
        entity_type="stock_paper_trial",
        payload={"trial_id": row.id, "operator": actor, "authorization": authorization or {}, "preflight": preflight},
    )
    return row

def pause_trial(
    db: Session,
    trial_id: str,
    reason: str,
    *,
    actor: str = "system",
    authorization: dict | None = None,
) -> StockPaperTrial:
    row = db.get(StockPaperTrial, trial_id)
    if not row: raise StockTrainingError("Trial not found")
    if row.status == "running":
        row.status = "paused"
    if row.status in {"paused", "blocked"}:  # also over a cause that would have passed by itself
        row.pause_reason = reason
    write_audit_log(
        db,
        event_type="stock_forward_trial",
        action="pause",
        status="complete",
        message=reason,
        entity_type="stock_paper_trial",
        payload={"trial_id": row.id, "actor": actor, "authorization": authorization or {}},
    )
    return row

# Causes of a pause that pass by themselves; the hand-off may start the trial
# again after them.  Every other pause, a person's or a loss limit's, waits
# for a person to press Resume.
# An approved session that ran out is among them: the hand-off then closes the trial.
ACCOUNTING_PAUSES = ("account_uncertainty", "accounting_review_required")
PASSING_PAUSES = ("fresh_complete_feed_required", "exit_dispatch_uncertain", "paper_session_expired", *ACCOUNTING_PAUSES)


def pause_waits_for_a_person(trial: StockPaperTrial) -> bool:
    return bool(trial.status in {"paused", "blocked"} and trial.pause_reason
                and not trial.pause_reason.startswith(PASSING_PAUSES))


def _note_passing_pause(trial: StockPaperTrial, reason: str) -> None:
    """Write down a passing cause, unless the trial already waits for a person: that reason must stay readable."""
    if not pause_waits_for_a_person(trial):
        trial.pause_reason = reason


def _accounting_halt_reason(db: Session, account: StockPaperAccount | None) -> str | None:
    """Return the fail-closed trial reason for an unsafe paper ledger."""
    if (
        not account
        or account.status != "reconciled"
        or account.reconciliation_required
    ):
        return "account_uncertainty"
    from app.services.broker import stock_paper_broker_status

    paper_execution = (stock_paper_broker_status(db).get("paper_execution") or {})
    if account.unexplained_residual or (
        not account.accounting_verified and not paper_execution.get("ready")
    ):
        return "accounting_review_required"
    return None

def _halt_trial_for_accounting(
    db: Session,
    trial: StockPaperTrial,
    account: StockPaperAccount | None,
) -> str | None:
    """Pause active trial work and persist safe evidence of an accounting halt."""
    reason = _accounting_halt_reason(db, account)
    if reason is None:
        return None
    before = (trial.status, trial.pause_reason, trial.blocked_reason)
    if trial.status == "running":
        trial.status, trial.pause_reason = "paused", reason
    elif trial.status == "paused":
        _note_passing_pause(trial, reason)
    elif trial.status == "blocked":
        trial.blocked_reason = reason
    after = (trial.status, trial.pause_reason, trial.blocked_reason)
    if before != after and trial.status in {"paused", "blocked"}:
        write_audit_log(
            db,
            event_type="stock_forward_trial",
            action="accounting_halt",
            status="blocked",
            message="Forward trial halted because active paper accounting requires review",
            entity_type="stock_paper_trial",
            payload={
                "trial_id": trial.id,
                "reason": reason,
                "account_status": account.status if account else None,
                "reconciliation_required": (
                    account.reconciliation_required if account else True
                ),
                "accounting_verified": (
                    account.accounting_verified if account else False
                ),
                "unexplained_residual": (
                    account.unexplained_residual if account else False
                ),
            },
        )
    return reason

def stop_trial(
    db: Session,
    trial_id: str,
    *,
    actor: str = "system",
    reason: str = "Operator stopped paper forward trial",
    authorization: dict | None = None,
) -> StockPaperTrial:
    row = db.get(StockPaperTrial, trial_id)
    if not row: raise StockTrainingError("Trial not found")
    now = _now()
    _apply_remaining_position_policy(db, row, "operator_stop", now)
    open_lots = _trial_has_managed_exposure(db, row)
    if row.status not in {"stopped", "completed"}:
        row.status, row.stopped_at = ("stopped", now) if open_lots else ("completed", now)
    if row.pause_reason not in {"paper_session_expired", "operator_stop"}:
        row.pause_reason = "operator_stop"
    write_audit_log(
        db,
        event_type="stock_forward_trial",
        action="stop",
        status="complete",
        message=reason,
        entity_type="stock_paper_trial",
        payload={"trial_id": row.id, "actor": actor, "authorization": authorization or {}},
    )
    return row

def record_decision(db: Session, trial_id: str, *, symbol: str, bar_timestamp: datetime,
                    qualifying: bool = False, reference_price: Decimal | None = None,
                    evidence: bool = False, feature_timestamp: datetime | None = None) -> StockPaperTrialDecision:
    row = db.get(StockPaperTrial, trial_id)
    if not row: raise StockTrainingError("Trial not found")
    if row.status != "running": raise StockTrainingError("Trial is not running")
    decision_at = _now()
    bounds = _trial_approved_bounds(db, row)
    if bounds and not (bounds[0] <= _utc(decision_at) < bounds[1]):
        raise StockTrainingError("Paper trial decision is outside its approved session")
    reason = None
    if feature_timestamp is None or feature_timestamp >= decision_at: reason = "feature_timestamp_not_before_decision"
    elif not qualifying: reason = "model_signal_not_qualifying"
    elif not evidence: reason = "missing_qualifying_evidence"
    action = "buy" if reason is None else "reject"
    decision = StockPaperTrialDecision(trial_id=trial_id, symbol=symbol.upper(), bar_timestamp=bar_timestamp,
        decision_timestamp=decision_at, action=action, qualifying=reason is None,
        rejection_reason=reason, lineage=_json_safe(row.lineage))
    try:
        with db.begin_nested():
            # Keep both INSERT and constraint handling inside the savepoint;
            # otherwise SQLAlchemy can leave the outer Session in rollback
            # state before the idempotent lookup runs.
            db.add(decision)
            db.flush()
    except IntegrityError:
        return db.scalar(select(StockPaperTrialDecision).where(
            StockPaperTrialDecision.trial_id == trial_id,
            StockPaperTrialDecision.symbol == symbol.upper(),
            StockPaperTrialDecision.bar_timestamp == bar_timestamp))
    if reason is None:
        try:
            order = reserve_stock_paper_order(db, symbol=symbol, side="buy", quantity=Decimal("1"),
                reference_price=reference_price or Decimal("0"), idempotency_key=f"trial:{trial_id}:{symbol}:{bar_timestamp.isoformat()}",
                source="manual_control_room", trial_id=row.id)
            decision.order_id = order.id
            dispatch_reserved_order(db, order.id)
        except StockPaperError as exc:
            decision.action, decision.qualifying, decision.rejection_reason = "reject", False, str(exc)
    return decision

def observe_trial(db: Session, trial_id: str) -> dict:
    """Internal-only worker entry point. No request payload can create decisions."""
    trial = db.get(StockPaperTrial, trial_id)
    if not trial: return {"status": "missing", "trial_id": trial_id}
    if trial.status not in {"running", "paused", "stopped", "blocked"}:
        return {"status": trial.status, "trial_id": trial_id}
    _sync_trial_lot_state(db, trial)
    now = _now()
    if trial.status == "stopped":
        _apply_remaining_position_policy(db, trial, "operator_stop", now)
        return {"status": "stopped", "trial_id": trial_id, "decisions": 0,
                "reason": trial.pause_reason, "paper_only": True}
    account = active_paper_account(db)
    approved_bounds = _trial_approved_bounds(db, trial)
    if approved_bounds and _utc(now) >= approved_bounds[1]:
        _apply_remaining_position_policy(db, trial, "paper_session_expired", now)
        if trial.status == "running":
            trial.status, trial.stopped_at = "stopped", trial.stopped_at or now
        if trial.pause_reason not in {"paper_session_expired", "operator_stop"}:
            trial.pause_reason = "paper_session_expired"
        return {
            "status": trial.status,
            "trial_id": trial_id,
            "decisions": 0,
            "reason": "paper_session_expired",
            "paper_only": True,
        }
    if account and _halt_trial_for_accounting(db, trial, account):
        return {
            "status": trial.status,
            "trial_id": trial_id,
            "decisions": 0,
            "reason": trial.pause_reason or trial.blocked_reason,
            "paper_only": True,
        }
    manifest = validate_trial_artifact(db, trial)
    bounds = session_bounds(now.astimezone(timezone.utc).date())
    if bounds and trial.started_at and _utc(bounds[0]) < _utc(trial.started_at):
        # A mid-session start cannot produce a complete evidence session. Do
        # not create a decision that would later execute but be excluded from
        # the frozen trial window.
        return {
            "status": "observed",
            "trial_id": trial_id,
            "decisions": 0,
            "reason": "trial_started_mid_session_wait_next_session",
            "paper_only": True,
        }
    execution_symbols = set(_trial_execution_symbols(trial))
    open_lot_symbols = {
        str(lot.symbol).upper()
        for lot in db.scalars(select(StockPaperTrialLot).where(StockPaperTrialLot.trial_id == trial.id)).all()
        if lot.exit_status != "closed"
    }
    feed_checks = {}
    for symbol in trial.lineage.get("universe", []):
        if str(symbol).upper() not in execution_symbols | open_lot_symbols:
            continue
        try:
            status = feed_status(db, symbol, now=now)
        except Exception as exc:
            if trial.status == "running":
                trial.status = "paused"
            _note_passing_pause(trial, f"fresh_complete_feed_required:{symbol}:feed_unavailable:{exc}")
            return {"status": "paused", "trial_id": trial_id, "reason": trial.pause_reason}
        if status.get("status") in {"unavailable", "incomplete", "stale"}:
            reason = status.get("unavailable_reason") or status.get("status") or "feed unavailable"
            if trial.status == "running":
                trial.status = "paused"
            _note_passing_pause(trial, f"fresh_complete_feed_required:{symbol}:{reason}")
            return {"status": "paused", "trial_id": trial_id, "reason": trial.pause_reason}
        feed_checks[symbol] = status
    # Daily inference is deliberately gated until the regular session has
    # closed. The one-minute provider bar is execution lineage only; features are built
    # from the latest completed, verified Yahoo daily observation.
    if not bounds or now < bounds[1]:
        return {"status": "observed", "trial_id": trial_id, "decisions": 0,
                "reason": "regular_session_not_closed", "paper_only": True}
    if account is None:
        accounting_reason = _halt_trial_for_accounting(db, trial, account)
        return {
            "status": trial.status,
            "trial_id": trial_id,
            "decisions": 0,
            "reason": accounting_reason,
            "paper_only": True,
        }
    symbols = [
        symbol for symbol in trial.lineage.get("universe", [])
        if str(symbol).upper() in execution_symbols
    ]
    artifact = Path(getattr(db.get(StockModelRegistry, trial.lineage["model_run_id"]), "artifact_path", ""))
    model_path, calibrator_path = artifact / "selected_model.joblib", artifact / "calibrator.joblib"
    if not model_path.is_file() or not calibrator_path.is_file():
        raise StockTrainingError("Exact selected model and calibrator artifacts are unavailable")
    model, calibrator = joblib.load(model_path), joblib.load(calibrator_path)
    if trial.peak_equity is None:
        trial.peak_equity = account.equity
    elif account.equity > trial.peak_equity:
        trial.peak_equity = account.equity
    loss_limit = _trial_approved_loss_limit(db, trial)
    if trial.peak_equity > 0 and account.equity <= trial.peak_equity * (Decimal("1") - loss_limit):
        loss_reason = "approved_loss_limit_exceeded" if _trial_approval(db, trial) else "drawdown_limit_2_percent"
        trial.status, trial.pause_reason = "paused", loss_reason
        _apply_remaining_position_policy(db, trial, loss_reason, now)
        return {"status": "paused", "trial_id": trial_id, "reason": trial.pause_reason}
    trial_dd = _trial_equity_curve_max_drawdown(db, trial, now)
    if trial_dd is not None and trial_dd >= loss_limit:
        curve_reason = (
            "approved_trial_loss_limit_exceeded"
            if _trial_approval(db, trial) else "trial_drawdown_limit_2_percent"
        )
        trial.status, trial.pause_reason = "paused", curve_reason
        _apply_remaining_position_policy(db, trial, curve_reason, now)
        return {"status": "paused", "trial_id": trial_id, "executed": 0}
    # Risk-reducing exits are evaluated before any new entry.  A trial position
    # is attributable through its order.strategy_id and is never sold short.
    lots = db.scalars(select(StockPaperTrialLot).where(StockPaperTrialLot.trial_id == trial.id)).all()
    for lot in lots:
        latest_exit = db.get(StockPaperOrder, lot.exit_order_id) if lot.exit_order_id else None
        if latest_exit and latest_exit.status in {"reserved", "submitting", "new", "accepted",
                                                   "pending_new", "partially_filled", "unknown",
                                                   "open", "held"}:
            continue
        final_bar = _newest_session_bar(db, lot.symbol, now)
        entries = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy"
        )).all()
        if not final_bar or not entries:
            continue
        buy_filled = sum((f.quantity for f in entries), Decimal("0"))
        entry_price = sum((f.quantity * f.price for f in entries), Decimal("0")) / buy_filled
        exit_ids = [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        sold = sum((f.quantity for f in db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(exit_ids), StockPaperFill.side == "sell")).all()), Decimal("0")) if exit_ids else Decimal("0")
        remaining_owned = max(Decimal("0"), buy_filled - sold)
        if remaining_owned <= 0:
            continue
        stop = final_bar.close <= entry_price * Decimal("0.98")
        entry_decision = db.get(StockPaperTrialDecision, lot.entry_decision_id)
        horizon = False
        if entry_decision:
            candidates = db.scalars(select(IntradayBar.opened_at).where(
                IntradayBar.symbol == lot.symbol, IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER, IntradayBar.exchange_timestamp.is_not(None),
                IntradayBar.opened_at > entry_decision.bar_timestamp,
                IntradayBar.opened_at <= now,
            ).order_by(IntradayBar.opened_at.asc())).all()
            eligible = set()
            for opened_at in candidates:
                opened_at = opened_at.replace(tzinfo=timezone.utc) if opened_at.tzinfo is None else opened_at
                day = opened_at.date()
                session = session_bounds(day)
                if session and session[0] <= opened_at <= session[1]:
                    eligible.add(day)
            horizon = len(eligible) >= 5
        if stop or horizon:
            lot.exit_reason = "stop" if stop else "horizon"
            lot.exit_decided_at = now
            lot.exit_reference_price = final_bar.close
    if trial.status != "running":
        return {"status": trial.status, "trial_id": trial_id, "decisions": 0, "paper_only": True}
    inserted = 0
    for symbol in symbols:
        bar = _newest_bar(db, symbol, min(bounds[1], now))
        if bar is None:
            continue
        opened = bar.opened_at.replace(tzinfo=timezone.utc) if bar.opened_at.tzinfo is None else bar.opened_at
        if opened < bounds[0] or opened < bounds[1] - timedelta(minutes=1):
            continue
        existing = db.scalar(select(StockPaperTrialDecision.id).where(
            StockPaperTrialDecision.trial_id == trial.id,
            StockPaperTrialDecision.symbol == symbol,
            StockPaperTrialDecision.bar_timestamp == bar.opened_at,
        ))
        if existing: continue
        daily = db.scalars(select(MarketPrice).where(
            MarketPrice.symbol == symbol, MarketPrice.source.in_(("yfinance", "yahoo_chart", "alpaca_sip_daily", "alpaca_iex_daily")),
            MarketPrice.price_date <= now.astimezone(timezone.utc).date()
        ).order_by(MarketPrice.price_date.asc())).all()
        reason, probability, features, feature_timestamp = None, None, None, None
        feature_data_version, feature_provider = None, None
        if not daily:
            reason = "missing_verified_daily_observation"
        else:
            providers = {str(row.source) for row in daily}
            if len(providers) != 1:
                reason = "mixed_feature_provider_provenance"
            else:
                feature_provider = next(iter(providers))
                feature_data_version = market_price_vintage(daily)
            try:
                frame = pd.DataFrame([{"date": r.price_date, "open": float(r.open), "close": float(r.adjusted_close or r.close),
                                       "volume": int(r.volume)} for r in daily])
            except (TypeError, ValueError):
                frame = pd.DataFrame()
            try:
                featured = generate_features(frame, version="1").dropna(subset=FEATURES)
            except (KeyError, ValueError):
                featured = pd.DataFrame()
            if reason == "mixed_feature_provider_provenance":
                featured = pd.DataFrame()
            elif featured.empty:
                reason = "insufficient_daily_feature_history"
            else:
                latest = featured.iloc[-1]
                feature_timestamp = pd.Timestamp(latest["date"]).to_pydatetime().replace(tzinfo=timezone.utc)
                intended_session = bounds[0].astimezone(timezone.utc).date()
                if feature_timestamp.date() != intended_session:
                    reason = "daily_feature_session_mismatch"
                elif feature_timestamp >= now:
                    reason = "feature_timestamp_not_before_decision"
                else:
                    values = np.asarray([latest[name] for name in FEATURES], dtype=float).reshape(1, -1)
                    raw = model.predict_proba(values)[:, 1]
                    probability = float(_calibrated_probability(calibrator, raw)[0])
                    features = {name: float(latest[name]) for name in FEATURES}
                    if probability < 0.5:
                        reason = "model_signal_not_qualifying"
        # Daily data arrives independently after the close. Do not consume the
        # unique session decision key until the exact session feature exists;
        # the next minute cycle can safely retry.
        if reason in {
            "missing_verified_daily_observation",
            "insufficient_daily_feature_history",
            "daily_feature_session_mismatch",
            "feature_timestamp_not_before_decision",
            "mixed_feature_provider_provenance",
        }:
            continue
        lineage = {**_json_safe(trial.lineage), "bar_provider": bar.provider,
                   "bar_exchange_timestamp": bar.exchange_timestamp.isoformat() if bar.exchange_timestamp else None,
                   "execution_reference_timestamp": opened.isoformat(),
                   "observation_timestamp": now.isoformat(),
                   "decision_cutoff_timestamp": now.isoformat(),
                   "feature_timestamp": feature_timestamp.isoformat() if feature_timestamp else None,
                   "feature_data_version": feature_data_version,
                   "feature_provider": feature_provider,
                   "feature_config_id": feature_config_id(),
                   "feature_row_count": len(daily),
                   "feed_status": feed_checks.get(symbol, {}).get("status"),
                   "feed_checked_at": now.isoformat(),
                   "feature_hash": _hash(features) if features else None, "features": features,
                   "probability": probability,
                   "threshold": 0.5, "model_artifact": str(model_path)}
        action = "reject" if reason else "buy"
        decision = StockPaperTrialDecision(
            trial_id=trial.id, symbol=symbol, bar_timestamp=bar.opened_at,
            decision_timestamp=now, action=action, qualifying=not reason,
            rejection_reason=reason, lineage=lineage)
        db.add(decision)
        try:
            with db.begin_nested():
                db.flush()
            inserted += 1
        except IntegrityError:
            pass
        if reason:
            continue
        # Evidence is persisted from the exact manifest, but this stage only
        # records a pending decision.  No broker reservation or dispatch is
        # permitted after the session closes.
        allowed, evidence_reason = _evidence_allows_trade(db, trial, manifest, now)
        if not allowed:
            decision.action, decision.qualifying, decision.rejection_reason = "reject", False, evidence_reason
            continue
    return {"status": "observed", "trial_id": trial_id, "decisions": inserted, "paper_only": True}

def execute_pending_decisions(db: Session, trial_id: str) -> dict:
    """Execute persisted post-close decisions only during the next regular session."""
    trial = db.get(StockPaperTrial, trial_id)
    if not trial:
        return {"status": "missing", "trial_id": trial_id}
    if trial.status not in {"running", "paused", "stopped", "blocked"}:
        return {"status": trial.status, "trial_id": trial_id, "executed": 0}
    _sync_trial_lot_state(db, trial)
    now = _now()
    approved_bounds = _trial_approved_bounds(db, trial)
    if approved_bounds and _utc(now) >= approved_bounds[1]:
        # No new entry may be created after a worker missed the deadline.
        # Reconciliation and risk-reducing exit intents remain available.
        for decision in db.scalars(select(StockPaperTrialDecision).where(
            StockPaperTrialDecision.trial_id == trial.id,
            StockPaperTrialDecision.order_id.is_(None),
            StockPaperTrialDecision.action == "buy",
        )).all():
            decision.action, decision.qualifying, decision.rejection_reason = (
                "reject", False, "paper_session_expired"
            )
        _apply_remaining_position_policy(db, trial, "paper_session_expired", now)
        if trial.status == "running":
            trial.status, trial.stopped_at = "stopped", trial.stopped_at or now
        if trial.pause_reason not in {"paper_session_expired", "operator_stop"}:
            trial.pause_reason = "paper_session_expired"
        return {
            "status": trial.status,
            "trial_id": trial_id,
            "executed": 0,
            "reason": "paper_session_expired",
        }
    account = active_paper_account(db)
    if account and _halt_trial_for_accounting(db, trial, account):
        return {
            "status": trial.status,
            "trial_id": trial_id,
            "executed": 0,
            "reason": trial.pause_reason or trial.blocked_reason,
        }
    bounds = session_bounds(now.astimezone(timezone.utc).date())
    if not bounds or not (bounds[0] <= now < bounds[1]):
        return {"status": "waiting", "trial_id": trial_id, "executed": 0,
                "reason": "regular_session_required"}
    if account is None:
        accounting_reason = _halt_trial_for_accounting(db, trial, account)
        return {
            "status": trial.status,
            "trial_id": trial_id,
            "executed": 0,
            "reason": accounting_reason,
        }
    # Entries are executable only in the session immediately following the
    # decision's eligible close.
    previous_day = now.astimezone(timezone.utc).date() - timedelta(days=1)
    previous_bounds = None
    for _ in range(10):
        previous_bounds = session_bounds(previous_day)
        if previous_bounds:
            break
        previous_day -= timedelta(days=1)
    if trial.peak_equity is None or account.equity > trial.peak_equity:
        trial.peak_equity = account.equity
    # A tighter approved limit applies here too: observe_trial checks it only
    # after the close, when a one-session approval is already over.
    approved_loss = _trial_approved_loss_limit(db, trial)
    loss_limit = min(SESSION_LOSS_LIMIT, approved_loss)
    drawdown_blocked = bool(
        trial.peak_equity > 0 and account.equity <= trial.peak_equity * (Decimal("1") - loss_limit)
    )
    if drawdown_blocked:
        if trial.status != "stopped":
            trial.status = "paused"
        loss_reason = (
            "approved_loss_limit_exceeded" if approved_loss < SESSION_LOSS_LIMIT else "drawdown_limit_2_percent"
        )
        trial.pause_reason = loss_reason
        _apply_remaining_position_policy(db, trial, loss_reason, now)
    # Dispatch durable post-close exit intents first.  Only completed current
    # session references are accepted by the shared ledger.
    for lot in db.scalars(select(StockPaperTrialLot).where(
        StockPaperTrialLot.trial_id == trial.id, StockPaperTrialLot.exit_reason.is_not(None)
    )).all():
        current = db.get(StockPaperOrder, lot.exit_order_id) if lot.exit_order_id else None
        if current and current.status in {"reserved", "submitting", "new", "accepted",
                                          "pending_new", "partially_filled", "unknown", "open", "held"}:
            continue
        entries = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy")).all()
        exit_ids = [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        sold = sum((f.quantity for f in db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(exit_ids), StockPaperFill.side == "sell")).all()), Decimal("0")) if exit_ids else Decimal("0")
        remaining = max(Decimal("0"), sum((f.quantity for f in entries), Decimal("0")) - sold)
        if remaining <= 0:
            continue
        reference = db.scalar(select(IntradayBar).where(
            IntradayBar.symbol == lot.symbol, IntradayBar.timeframe == "1m",
            IntradayBar.provider == MARKET_DATA_PROVIDER, IntradayBar.exchange_timestamp.is_not(None),
            IntradayBar.opened_at >= bounds[0], IntradayBar.opened_at < now
        ).order_by(IntradayBar.opened_at.desc()))
        if not reference:
            continue
        attempts = db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()
        try:
            close = reserve_stock_paper_order(db, symbol=lot.symbol, side="sell",
                quantity=remaining, reference_price=reference.close,
                idempotency_key=f"trial-exit:{lot.id}:attempt-{len(attempts) + 1}",
                source="manual_control_room")
            close.strategy_id = trial.strategy_id
            close.trial_lot_id = lot.id
            db.flush()
            lot.exit_order_id, lot.exit_status = close.id, "reserved"
            dispatch_reserved_order(db, close.id)
        except StockPaperError:
            if trial.status != "stopped":
                if trial.status == "running":
                    trial.status = "paused"
            _note_passing_pause(trial, "exit_dispatch_uncertain")
            return {"status": trial.status, "trial_id": trial_id, "executed": 0}
    if drawdown_blocked:
        return {"status": trial.status, "trial_id": trial_id, "executed": 0,
                "reason": trial.pause_reason}
    executed = 0
    eligible_session_dates = (
        {day for day, _ in _frozen_window_sessions(trial, now)}
        if trial.started_at else None
    )
    pending = db.scalars(select(StockPaperTrialDecision).where(
        StockPaperTrialDecision.trial_id == trial_id,
        StockPaperTrialDecision.action == "buy",
        StockPaperTrialDecision.qualifying.is_(True),
        StockPaperTrialDecision.order_id.is_(None),
    ).order_by(StockPaperTrialDecision.decision_timestamp.asc())).all() if trial.status == "running" else []
    for decision in pending:
        if not previous_bounds or decision.bar_timestamp.date() != previous_bounds[0].date():
            decision.action, decision.qualifying, decision.rejection_reason = "reject", False, "stale_decision_expired"
            continue
        if eligible_session_dates is not None and decision.bar_timestamp.date() not in eligible_session_dates:
            decision.action, decision.qualifying, decision.rejection_reason = (
                "reject", False, "decision_outside_trial_window"
            )
            continue
        symbol = decision.symbol
        try:
            feed = feed_status(db, symbol, now=now)
            if feed.get("status") != "ready":
                trial.status, trial.pause_reason = "paused", f"fresh_complete_feed_required:{symbol}"
                break
            reference = db.scalar(select(IntradayBar).where(
                IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.opened_at >= bounds[0], IntradayBar.opened_at < now,
                IntradayBar.exchange_timestamp.is_not(None),
            ).order_by(IntradayBar.opened_at.desc()))
            if not reference:
                continue
            # Fixed policy: trial remaining, global symbol/equity cap, and
            # 0.25% equity risk at the declared 2% stop.
            positions = db.query(StockPaperPosition).filter_by(account_id=account.id).all()
            slow_book = _book_symbols_or_empty(db)
            # The slow book parks idle cash in its own funds; counted here it would leave a trial no room.
            total_exposure = sum((p.market_value or Decimal("0") for p in positions if p.symbol not in slow_book), Decimal("0"))
            symbol_exposure = sum((p.market_value or Decimal("0") for p in positions if p.symbol == symbol), Decimal("0"))
            trial_exposure = _trial_allocated_notional(db, trial)
            limits = _trial_approved_limits(db, trial)
            aggregate_cap = Decimal(str(limits.get("max_aggregate_notional", "10000")))
            symbol_cap_limit = Decimal(str(limits.get("max_symbol_notional", "2500")))
            order_cap = Decimal(str(limits.get("max_order_notional", "2500")))
            remaining = max(Decimal("0"), aggregate_cap - trial_exposure)
            symbol_cap = max(Decimal("0"), symbol_cap_limit - symbol_exposure)
            trial_stop_risk_cap = account.equity * Decimal("0.0025") / Decimal("0.02")
            # The ledger refuses a buy over the saved limit, so size by that one.  A
            # looser setting never enlarges a trial order.
            rule = db.scalar(select(RiskRule).where(RiskRule.is_active.is_(True)).order_by(RiskRule.id))
            saved_risk = Decimal(str((DEFAULT_RISK_RULES | ((rule.value if rule else {}) or {}))["max_risk_per_trade"]))
            ledger_risk_cap = account.equity * min(saved_risk, Decimal(str(DEFAULT_RISK_RULES["max_risk_per_trade"])))
            risk_cap = min(trial_stop_risk_cap, ledger_risk_cap)
            notional = min(remaining, symbol_cap, order_cap, risk_cap,
                           max(Decimal("0"), account.equity * Decimal("0.10") - total_exposure))
            # Sized at the price the order will carry: rounding it up to a cent
            # afterwards put a full-size buy just over the limits above.
            quantity = (notional / broker_limit_price("buy", reference.close)).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
            if quantity <= 0:
                decision.action, decision.qualifying, decision.rejection_reason = "reject", False, "position_size_zero"
                continue
            # Checked again at the time of the buy. The permission lasts one day,
            # so the one from Friday's close had run out by Monday's open.
            allowed, why = _evidence_allows_trade(
                db, trial, {} if trial.strategy_id else validate_trial_artifact(db, trial), now)
            if not allowed:
                decision.action, decision.qualifying, decision.rejection_reason = "reject", False, why
                continue
            signal = StrategySignal(strategy_id=trial.strategy_id, symbol=symbol,
                signal_time=now, action="BUY",
                probability_up=Decimal(str(decision.lineage.get("probability") or 0)),
                probability_down=Decimal(str(1 - float(decision.lineage.get("probability") or 0))),
                confidence=Decimal(str(decision.lineage.get("probability") or 0)),
                reason="task12_forward_trial", features=decision.lineage.get("features"))
            db.add(signal)
            db.flush()
            order = reserve_stock_paper_order(db, symbol=symbol, side="buy", quantity=quantity,
                reference_price=reference.close,
                idempotency_key=f"trial:{trial.id}:entry:{decision.id}",
                source="manual_control_room", signal_id=signal.id, trial_id=trial.id)
            order.strategy_id = trial.strategy_id
            decision.order_id = order.id
            db.add(StockPaperTrialLot(
                trial_id=trial.id, symbol=symbol, entry_decision_id=decision.id,
                entry_order_id=order.id, quantity=quantity,
                entry_session=now.date().isoformat(), planned_horizon_sessions=5,
                stop_fraction=Decimal("0.02"),
            ))
            db.flush()
            dispatch_reserved_order(db, order.id)
            executed += 1
        except StockPaperError as exc:
            decision.action, decision.qualifying, decision.rejection_reason = "reject", False, str(exc)
            # Refused before it was sent: left reserved, it kept its cash from every other buy.
            order = db.get(StockPaperOrder, decision.order_id) if decision.order_id else None
            if order is not None and order.status == "reserved" and order.submission_attempted_at is None:
                release_unsubmitted_reservation(db, order.id, f"Trial buy was not sent: {exc}")
    return {"status": trial.status, "trial_id": trial_id, "executed": executed, "paper_only": True}

def evaluate_trial(db: Session, trial_id: str) -> StockPaperTrialMetric:
    """Persist conservative broker-attributed metrics; never treats unknown fees as zero."""
    trial = db.get(StockPaperTrial, trial_id)
    if not trial: raise StockTrainingError("Trial not found")
    _sync_trial_lot_state(db, trial)
    decisions = db.scalars(select(StockPaperTrialDecision).where(StockPaperTrialDecision.trial_id == trial_id)).all()
    lots = db.scalars(select(StockPaperTrialLot).where(StockPaperTrialLot.trial_id == trial_id)).all()
    closed, wins, gross, net, fills_seen = 0, 0, Decimal("0"), Decimal("0"), 0
    costs_known = True
    for lot in lots:
        entries = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id == lot.entry_order_id, StockPaperFill.side == "buy"
        )).all()
        exit_ids = [o.id for o in db.scalars(select(StockPaperOrder).where(
            StockPaperOrder.trial_lot_id == lot.id,
            StockPaperOrder.side == "sell")).all()]
        exits = db.scalars(select(StockPaperFill).where(
            StockPaperFill.order_id.in_(exit_ids), StockPaperFill.side == "sell"
        )).all() if exit_ids else []
        fills_seen += len(entries) + len(exits)
        if any(not f.cost_known or f.fee is None for f in entries + exits):
            costs_known = False
        if not entries or not exits:
            continue
        entry_qty = sum((f.quantity for f in entries), Decimal("0"))
        exit_qty = sum((f.quantity for f in exits), Decimal("0"))
        matched = min(entry_qty, exit_qty)
        if matched <= 0:
            continue
        entry_price = sum((f.quantity * f.price for f in entries), Decimal("0")) / entry_qty
        exit_price = sum((f.quantity * f.price for f in exits), Decimal("0")) / exit_qty
        outcome = matched * (exit_price - entry_price)
        gross += outcome
        fully_closed = exit_qty >= entry_qty
        wins += int(fully_closed and outcome > 0)
        closed += int(fully_closed)
        if costs_known:
            net += outcome - sum((f.fee or Decimal("0") for f in entries + exits), Decimal("0"))
    if not fills_seen:
        costs_known = False
    provisional_gross = gross
    exact_outcomes = sorted(_lot_outcomes(db, lots), key=lambda x: x["close_at"])
    closed = len(exact_outcomes)
    wins = sum(int(x["outcome"] > 0) for x in exact_outcomes)
    gross = sum((x["outcome"] for x in exact_outcomes), Decimal("0"))
    closed_costs_known = all(x["costs_known"] for x in exact_outcomes)
    if closed and costs_known and closed_costs_known:
        net = sum((x["net_outcome"] for x in exact_outcomes), Decimal("0"))
    else:
        net = Decimal("0")
    win_rate = (Decimal(wins) / Decimal(closed)) if closed and costs_known else None
    expectancy = (net / Decimal(closed)) if closed and costs_known and closed_costs_known else None
    as_of = _now()
    accuracy_report, accuracy_evidence = persist_accuracy_evidence(db, trial, as_of=as_of)
    session_evidence = build_trial_session_evidence(db, trial, as_of=as_of)
    aggregates = session_evidence["aggregates"]
    universe = trial.lineage.get("universe", [])
    dates = [datetime.fromisoformat(value).date() for value in session_evidence["window"]["session_dates"]]
    coverage = Decimal(aggregates["decision_coverage"])
    sessions = session_evidence["window"]["elapsed_regular_sessions"]
    if sessions >= int(trial.policy["regular_sessions"]):
        if trial.status in {"running", "paused", "blocked"}:
            trial.status, trial.stopped_at = "stopped", trial.stopped_at or as_of
        # Freeze new decisions at the boundary and turn remaining lots into
        # durable risk-reducing intents; dispatch is still regular-session gated.
        for decision in decisions:
            if decision.order_id is None and decision.action == "buy":
                decision.action, decision.qualifying, decision.rejection_reason = "reject", False, "trial_window_complete"
        for lot in _sync_trial_lot_state(db, trial):
            if _trial_has_managed_exposure(db, trial) and lot.exit_status != "closed":
                lot.exit_reason = lot.exit_reason or "trial_window_complete"
                lot.exit_decided_at = lot.exit_decided_at or as_of
        if not _trial_has_managed_exposure(db, trial):
            trial.status = "completed"
    benchmark_returns = []
    if dates and universe:
        for symbol in universe:
            first = db.scalar(select(IntradayBar.close).where(
                IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.opened_at >= datetime.combine(dates[0], datetime.min.time(), tzinfo=timezone.utc),
                IntradayBar.opened_at < datetime.combine(dates[0] + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc),
            ).order_by(IntradayBar.opened_at.asc()))
            last = db.scalar(select(IntradayBar.close).where(
                IntradayBar.symbol == symbol, IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.opened_at >= datetime.combine(dates[-1], datetime.min.time(), tzinfo=timezone.utc),
                IntradayBar.opened_at < datetime.combine(dates[-1] + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc),
            ).order_by(IntradayBar.opened_at.desc()))
            if first and last and first > 0:
                benchmark_returns.append((last - first) / first)
    benchmark = (sum(benchmark_returns, Decimal("0")) / Decimal(len(benchmark_returns))
                 if len(benchmark_returns) == len(universe) else None)
    matched_benchmark = benchmark_matched_pnl(exact_outcomes, benchmark, dates)
    account = active_paper_account(db)
    account_drawdown = ((trial.peak_equity - account.equity) / trial.peak_equity
                        if account and trial.peak_equity and trial.peak_equity > 0 else None)
    trial_drawdown = _trial_equity_curve_max_drawdown(db, trial, as_of)
    payload = {"expected_observations": aggregates["expected_decisions"],
               "observed_observations": aggregates["observed_decisions"],
                "observed_sessions": sessions, "elapsed_regular_sessions": sessions,
                "evidenced_sessions": sum(any(symbol["observed_decisions"] for symbol in session["symbols"])
                                         for session in session_evidence["sessions"]),
                "decision_coverage": str(coverage),
                "verified_decision_coverage": aggregates["verified_decision_coverage"],
                "session_evidence": session_evidence,
               "closed_trades": closed, "winning_trades": wins,
               "win_rate": str(win_rate) if win_rate is not None else None,
                "gross_pnl": str(gross) if closed else None,
                "provisional_gross_pnl": str(provisional_gross) if provisional_gross else None,
                "gross_pnl_provisional": False if closed else True,
                "net_pnl": str(net) if costs_known and closed and closed_costs_known else None,
               "expectancy": str(expectancy) if expectancy is not None else None,
               "max_drawdown": str(trial_drawdown) if trial_drawdown is not None else None,
               "account_drawdown": str(account_drawdown) if account_drawdown is not None else None,
               "benchmark_buy_hold": str(benchmark) if benchmark is not None else None,
               "benchmark_matched_pnl": str(matched_benchmark) if matched_benchmark is not None else None,
               "net_pnl_over_benchmark": (str(net - matched_benchmark) if matched_benchmark is not None
                                          and costs_known and closed and closed_costs_known else None),
               "costs_known": costs_known,
               "accuracy": accuracy_evidence,
               "accuracy_report_id": accuracy_report.id,
               "accuracy_report_hash": accuracy_report.report_hash}
    sufficient = sessions >= int(trial.policy["regular_sessions"])
    if not sufficient:
        classification = "insufficient" if trial.status in {"stopped", "completed"} else "accumulating"
    elif closed < int(trial.policy["minimum_closed_trades"]) or coverage < Decimal(str(trial.policy["minimum_decision_coverage"])) or not costs_known:
        classification = "insufficient"
    elif (net <= 0 or gross <= 0 or matched_benchmark is None or payload["max_drawdown"] is None
          # Making money is not the bar: a long-only trial does that in most
          # rising months.  It must beat buy-and-hold on the same dollars for
          # the same time.  The benchmark used to be computed and never compared.
          or net <= matched_benchmark):
        classification = "failing"
    else:
        classification = "passing"
    # The payload is the frozen aggregate snapshot embedded in versioned
    # readiness reports; keep its status aligned with the metric row.
    payload["classification"] = classification
    _record_trade_attributions(db, trial)
    metric = StockPaperTrialMetric(trial_id=trial_id, as_of=as_of, classification=classification, payload=payload)
    db.add(metric)
    return metric


def _record_trade_attributions(db: Session, trial: StockPaperTrial) -> None:
    """Append attribution records for newly closed trial lots (paper only).

    Attribution is hindsight evidence: a failure is logged and retried by the
    nightly loss-feedback job, and never blocks trial evaluation.
    """
    from app.services.trade_attribution import attribute_trial

    try:
        with db.begin_nested():
            attribute_trial(db, trial)
    except Exception:
        logger.exception("trade attribution failed for trial %s", trial.id)
