from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.api.live_pilot import _secondary
from app.core.security import SECONDARY_AUTHORIZATION_HEADER
from app.db.session import get_db
from app.schemas.trading import (
    LiveAccountingReviewRequest,
    LiveBrokerCancelRequest,
    LiveBrokerOrderRequest,
    LiveFlattenRequest,
    LiveOrderNotReceivedRequest,
)
from app.services.live_broker import (
    LiveBrokerError,
    cancel_live_order,
    dispatch_live_order,
    flatten_live_positions,
    live_broker_status,
    reconcile_live_broker_account,
    reserve_live_order,
    review_live_accounting_residual,
    settle_unreceived_live_order,
)

router = APIRouter(prefix="/live-broker", tags=["live-broker"])


def _attribute(db: Session, request: Request) -> None:
    db.info["live_broker_actor"] = getattr(request.state, "actor", "unknown")
    db.info["live_broker_authorization"] = {
        "actor": getattr(request.state, "actor", "unknown"),
        "role": getattr(request.state, "auth_role", "unknown"),
        "request_id": getattr(request.state, "request_id", None),
        "auth_method": (getattr(request.state, "auth_evidence", {}) or {}).get("method", "unknown"),
    }


def _order_response(order) -> dict:
    return {
        "id": order.id,
        "client_order_id": order.client_order_id,
        "broker_order_id": order.broker_order_id,
        "symbol": order.symbol,
        "side": order.side,
        "quantity": str(order.quantity),
        "order_type": order.order_type,
        "time_in_force": order.time_in_force,
        "reference_price": str(order.reference_price),
        "limit_price": str(order.limit_price) if order.limit_price is not None else None,
        "model_run_id": order.model_run_id,
        "signal_id": order.signal_id,
        "risk_decision_id": order.risk_decision_id,
        "account_snapshot_id": order.account_snapshot_id,
        "actor": order.actor,
        "idempotency_key": order.idempotency_key,
        "status": order.status,
        "uncertain_submission": order.uncertain_submission,
    }


@router.get("/status")
def status(db: Session = Depends(get_db)) -> dict:
    return live_broker_status(db)


@router.post("/reconcile")
def reconcile(request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return reconcile_live_broker_account(db)
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/accounting-review")
def accounting_review(
    payload: LiveAccountingReviewRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    _attribute(db, request)
    # Most reviews need no second person; one that is named is always verified.
    secondary_actor = None
    if payload.secondary_approval_actor or request.headers.get(SECONDARY_AUTHORIZATION_HEADER):
        secondary_actor = _secondary(request, payload.secondary_approval_actor, "admin")
    try:
        return review_live_accounting_residual(
            db,
            actor=str(getattr(request.state, "actor", "unknown")),
            secondary_actor=secondary_actor,
            reason=payload.reason,
            evidence_digest=payload.evidence_digest,
        )
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/flatten")
def flatten(payload: LiveFlattenRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return flatten_live_positions(
            db,
            actor=str(getattr(request.state, "actor", "unknown")),
            reason=payload.reason,
        )
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders")
def reserve_order(payload: LiveBrokerOrderRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = reserve_live_order(
            db,
            symbol=payload.symbol,
            side=payload.side,
            quantity=payload.quantity,
            reference_price=payload.reference_price,
            order_type=payload.order_type,
            time_in_force=payload.time_in_force,
            limit_price=payload.limit_price,
            idempotency_key=payload.idempotency_key,
            model_run_id=payload.model_run_id,
            signal_id=payload.signal_id,
            risk_decision_id=payload.risk_decision_id,
            actor=str(getattr(request.state, "actor", "unknown")),
            request_id=getattr(request.state, "request_id", None),
        )
        return {"mode": "live", "action": "reserved", "order": _order_response(order)}
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/dispatch")
def dispatch_order(order_id: int, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = dispatch_live_order(db, order_id)
        action = "halted_uncertain" if order.uncertain_submission else "rejected" if order.status == "rejected" else "submitted"
        return {"mode": "live", "action": action, "order": _order_response(order)}
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/cancel")
def cancel_order(order_id: int, payload: LiveBrokerCancelRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = cancel_live_order(
            db, order_id, actor=str(getattr(request.state, "actor", "unknown")),
            reason=payload.reason,
        )
        return {"mode": "live", "action": "cancel_requested", "order": _order_response(order)}
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/not-received")
def order_not_received(
    order_id: int, payload: LiveOrderNotReceivedRequest, request: Request, db: Session = Depends(get_db),
) -> dict:
    _attribute(db, request)
    try:
        order = settle_unreceived_live_order(
            db, order_id, actor=str(getattr(request.state, "actor", "unknown")),
            secondary_actor=_secondary(request, payload.secondary_approval_actor, "admin"),
            reason=payload.reason,
        )
        return {"mode": "live", "action": "declared_not_received", "order": _order_response(order)}
    except LiveBrokerError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
