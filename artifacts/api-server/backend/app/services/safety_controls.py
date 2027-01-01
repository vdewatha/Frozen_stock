from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models import AuditLog, RiskRule, Strategy
from app.services.audit import lock_audit_chain, write_audit_log
from app.services.risk import DEFAULT_RISK_RULES
from app.services.risk_settings import lock_active_risk_rule


def _active_risk_rule(db: Session) -> RiskRule:
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    if not rule:
        rule = RiskRule(name="default_paper_risk", value=DEFAULT_RISK_RULES, is_active=True)
        db.add(rule)
        db.flush()
    return rule


def _set_kill_switch(
    db: Session,
    enabled: bool,
    reason: str,
    *,
    actor: str = "system",
    authorization: dict | None = None,
) -> dict:
    rule = lock_active_risk_rule(db) or _active_risk_rule(db)
    old_value = rule.value or {}
    new_value = DEFAULT_RISK_RULES | old_value | {"kill_switch_enabled": enabled, "paper_only": True}
    rule.value = new_value
    status = "enabled" if enabled else "disabled"
    write_audit_log(
        db,
        event_type="safety_control",
        entity_type="risk_rule",
        entity_id=rule.id,
        action="set_kill_switch",
        status=status,
        message=reason,
        payload={"old_value": old_value, "new_value": new_value, "actor": actor, "authorization": authorization or {}},
    )
    db.commit()
    return {
        "action": "set_kill_switch",
        "status": status,
        "message": reason,
        "kill_switch_enabled": enabled,
        "paused_strategies": 0,
        "affected_strategy_ids": [],
        "risk_rule": {"id": rule.id, "name": rule.name, "value": rule.value, "is_active": rule.is_active},
    }


def enable_kill_switch(db: Session, reason: str = "Manual kill switch from control room.", *, actor: str = "system", authorization: dict | None = None) -> dict:
    return _set_kill_switch(db, True, reason, actor=actor, authorization=authorization)


def disable_kill_switch(db: Session, reason: str = "Manual kill switch reset from control room.", *, actor: str = "system", authorization: dict | None = None) -> dict:
    return _set_kill_switch(db, False, reason, actor=actor, authorization=authorization)


def pause_all_strategies(db: Session, reason: str = "Manual pause from control room.", *, actor: str = "system", authorization: dict | None = None) -> dict:
    db.flush()
    lock_audit_chain(db)  # a Resume running now finishes first, so the statuses recorded here are the ones it left
    strategies = db.query(Strategy).order_by(Strategy.name).populate_existing().all()
    affected_ids: list[int] = []
    old_statuses = {}
    for strategy in strategies:
        old_statuses[strategy.id] = strategy.current_status
        if strategy.current_status != "paused":
            affected_ids.append(strategy.id)
            strategy.current_status = "paused"
            strategy.updated_at = datetime.utcnow()

    write_audit_log(
        db,
        event_type="safety_control",
        entity_type="strategy",
        entity_id=None,
        action="pause_all_strategies",
        status="complete",
        message=reason,
        payload={"affected_strategy_ids": affected_ids, "old_statuses": old_statuses, "actor": actor, "authorization": authorization or {}},
    )
    db.commit()
    return {
        "action": "pause_all_strategies",
        "status": "complete",
        "message": reason,
        "kill_switch_enabled": bool((_active_risk_rule(db).value or {}).get("kill_switch_enabled", False)),
        "paused_strategies": len(affected_ids),
        "affected_strategy_ids": affected_ids,
        "risk_rule": None,
    }


# Decisions that pause one strategy for its own reason.
OWN_PAUSE_EVENTS = ("strategy_governance", "strategy_reactivation", "strategy_edge_decay")


def _statuses_before_pause(db: Session) -> dict[int, str]:
    """What each strategy was when "Pause Strategies" stopped it, from the audit rows since the last Resume.

    Only the rows a Pause changed itself count: a second Pause finds them
    already paused, and the automatic pause leaves the slow book's sleeves
    alone.  A strategy that governance paused or a review rejected since then
    was already paused, so only its own audit row says that it must stay so.
    """
    last_resume = db.query(AuditLog.id).filter(
        AuditLog.event_type == "safety_control", AuditLog.action == "resume_candidate_strategies",
    ).order_by(AuditLog.id.desc()).limit(1).scalar() or 0
    before: dict[int, str] = {}
    for event_type, strategy_id, payload in db.query(AuditLog.event_type, AuditLog.entity_id, AuditLog.payload).filter(
        AuditLog.id > last_resume,
        or_(
            and_(AuditLog.event_type == "safety_control", AuditLog.action == "pause_all_strategies"),
            and_(AuditLog.event_type.in_(OWN_PAUSE_EVENTS), AuditLog.action.in_(("pause", "reject")),
                 AuditLog.entity_type == "strategy"),
        ),
    ).order_by(AuditLog.id).all():
        if event_type != "safety_control":
            before.pop(strategy_id, None)
            continue
        statuses = (payload or {}).get("old_statuses") or {}
        for strategy_id in (payload or {}).get("affected_strategy_ids") or []:
            status = statuses.get(str(strategy_id))  # JSON object keys come back as text
            if status:
                before[strategy_id] = status
    return before


def strategies_paused(db: Session) -> bool:
    """Whether "Pause Strategies" is in force: the newest of Pause and Resume in the audit log is a Pause."""
    return db.query(AuditLog.action).filter(
        AuditLog.event_type == "safety_control",
        AuditLog.action.in_(("pause_all_strategies", "resume_candidate_strategies")),
    ).order_by(AuditLog.id.desc()).limit(1).scalar() == "pause_all_strategies"


def resume_candidate_strategies(db: Session, reason: str = "Manual resume from control room.", *, actor: str = "system", authorization: dict | None = None) -> dict:
    """Put back what "Pause Strategies" stopped, each strategy at the status it had.

    Every paused row used to become a trading candidate, so one Pause and
    Resume put retired, shadow and individually paused strategies into
    trading.  A strategy that was paused on its own stays paused: this undoes
    a Pause and nothing else.
    """
    db.flush()
    lock_audit_chain(db)
    before = _statuses_before_pause(db)
    affected_ids: list[int] = []
    left_paused: list[int] = []
    for strategy in db.query(Strategy).filter(Strategy.current_status == "paused").order_by(Strategy.name).populate_existing().all():
        if strategy.id not in before:
            left_paused.append(strategy.id)
            continue
        strategy.current_status = before[strategy.id]
        strategy.updated_at = datetime.utcnow()
        affected_ids.append(strategy.id)
    if left_paused:
        reason = f"{reason} {len(left_paused)} left paused: they were not stopped by Pause Strategies."
    write_audit_log(
        db,
        event_type="safety_control",
        entity_type="strategy",
        entity_id=None,
        action="resume_candidate_strategies",
        status="complete",
        message=reason,
        payload={"affected_strategy_ids": affected_ids, "restored_statuses": {i: before[i] for i in affected_ids},
                 "left_paused_strategy_ids": left_paused, "actor": actor, "authorization": authorization or {}},
    )
    db.commit()
    return {
        "action": "resume_candidate_strategies",
        "status": "complete",
        "message": reason,
        "kill_switch_enabled": bool((_active_risk_rule(db).value or {}).get("kill_switch_enabled", False)),
        "paused_strategies": len(affected_ids),
        "affected_strategy_ids": affected_ids,
        "risk_rule": None,
    }
