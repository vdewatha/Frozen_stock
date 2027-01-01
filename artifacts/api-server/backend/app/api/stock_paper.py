from __future__ import annotations

from typing import Literal
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, Field

from app.db.session import get_db
from app.schemas.trading import StockPaperAccountTransitionRequest, StockPaperInitializeRequest
from app.schemas.trading import PaperTradingSignalRequest, StockPaperAccountingReviewRequest, StockPaperCloseRequest, StockPaperHaltRequest, StockPaperOrderRequest, StockPaperReduceRequest, StockPaperRecoveryRequest, StockPaperRollbackRequest, StockPaperSettleHoldingRequest, StockPaperSplitAcceptRequest, StockPaperRevalidationRequest, StockPaperResearchVenueActivationRequest, StockPaperVenueActivationRequest, StockPaperVenueQualificationRequest
from app.services.paper_venue_qualification import authorize_paper_venue_activation, paper_venue_qualification_status, record_paper_venue_qualification
from app.services.paper_research_venue import authorize as authorize_research_venue, record_qualification as create_research_venue_qualification, status as research_venue_status
from app.services.paper_transport_recovery import review as review_paper_transport_recovery
from app.services.paper_trade_scorecard import build_scorecard, operations_summary, scorecard_history
from app.services.stock_paper_ledger import (
    StockPaperError,
    StockPaperUnavailable,
    active_paper_broker_name,
    create_stock_paper_signal,
    dispatch_reserved_order,
    halt_stock_paper_account,
    initialize_stock_paper_account,
    reconcile_stock_paper_account,
    release_refused_manual_exit,
    reserve_full_close,
    reserve_position_reduction,
    reserve_stock_paper_order,
    resume_stock_paper_account,
    stock_paper_status,
    active_paper_account,
    transition_stock_paper_account,
)
from app.services.holding_settlements import settle_holding
from app.services.stock_splits import accept_split
from app.services.stock_recovery import acknowledge_stock_paper_accounting_review, cancel_open_stock_orders, recovery_evidence, recovery_status, rollback_to_last_known_good
from app.services.stock_training_jobs import StockTrainingError
from app.services.paper_short_simulation import ShortSimulationConfig, simulate_short_history
from app.services import paper_short_pilot
from app.tasks.jobs import paper_trading_signal_job

router = APIRouter(prefix="/stock-paper", tags=["stock-paper"])


def _short_pilot_action(action, db: Session, http_request: Request, **kwargs):
    try:
        return action(db, actor=getattr(http_request.state, "actor", "unknown"), **kwargs)
    except StockPaperUnavailable as exc:
        db.rollback()
        raise HTTPException(status_code=503, detail="Development paper broker unavailable") from exc
    except (StockPaperError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/short-pilot")
def short_pilot_status(db: Session = Depends(get_db)):
    return paper_short_pilot.pilot_status(db)


@router.post("/short-pilot/authorize")
def authorize_short_pilot(payload: paper_short_pilot.PilotAuthorization, request: Request, db: Session = Depends(get_db)):
    return _short_pilot_action(paper_short_pilot.authorize_pilot, db, request, request=payload)


@router.post("/short-pilot/orders")
def submit_short_pilot_order(payload: paper_short_pilot.PilotOrderRequest, request: Request, db: Session = Depends(get_db)):
    return _short_pilot_action(paper_short_pilot.submit_pilot_order, db, request, request=payload)


@router.post("/short-pilot/reconcile")
def reconcile_short_pilot(request: Request, db: Session = Depends(get_db)):
    return _short_pilot_action(paper_short_pilot.reconcile_pilot, db, request)


class ShortPilotPauseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=10, max_length=500)


@router.post("/short-pilot/pause")
def pause_short_pilot(payload: ShortPilotPauseRequest, request: Request, db: Session = Depends(get_db)):
    return _short_pilot_action(paper_short_pilot.pause_pilot, db, request, reason=payload.reason)


@router.post("/short-pilot/orders/{client_id}/cancel")
def cancel_short_pilot_order(client_id: str, request: Request, db: Session = Depends(get_db)):
    if not re.fullmatch(r"dps-[0-9a-f]{48}", client_id):
        raise HTTPException(status_code=422, detail="Invalid pilot client order ID")
    return _short_pilot_action(paper_short_pilot.cancel_pilot_order, db, request, client_id=client_id)


class ShortSimulationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[A-Z][A-Z0-9.\-]{0,14}$")
    source: Literal["yfinance", "yahoo_chart", "alpaca_iex_daily"] = "alpaca_iex_daily"
    limit: int = Field(default=1000, ge=5, le=5000)
    config: ShortSimulationConfig = Field(default_factory=ShortSimulationConfig)


@router.post("/short-simulation")
def short_simulation(payload: ShortSimulationRequest, db: Session = Depends(get_db)) -> dict:
    """Replay a separate short candidate on stored data; never submit orders."""
    from app.services.market_data import get_price_history
    frame, _ = get_price_history(db, payload.symbol, limit=payload.limit,
                                 auto_seed=False, source_filter=payload.source)
    try:
        return simulate_short_history(frame, symbol=payload.symbol, source=payload.source,
                                      config=payload.config)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

def _attribute(db: Session, request: Request) -> None:
    db.info["stock_paper_actor"] = getattr(request.state, "actor", "unknown")
    db.info["stock_paper_authorization"] = {
        "actor": getattr(request.state, "actor", "unknown"),
        "role": getattr(request.state, "auth_role", "unknown"),
        "request_id": getattr(request.state, "request_id", None),
        "auth_method": (getattr(request.state, "auth_evidence", {}) or {}).get("method", "unknown"),
    }


@router.get("/status")
def status(request: Request, db: Session = Depends(get_db)) -> dict:
    result = stock_paper_status(db)
    account = result.get("account")
    if account and getattr(request.state, "auth_role", "viewer") not in {"operator", "admin"}:
        # Every new sign-up is a viewer; only the people who run the account need its number.
        account["account_id"] = "••••" + str(account.get("account_id") or "")[-4:]
    return result


@router.get("/overview")
def overview(db: Session = Depends(get_db)) -> dict:
    from app.services.paper_overview import paper_overview
    return paper_overview(db)


@router.get("/scorecard")
def scorecard(days: int = Query(30, ge=1, le=3650), db: Session = Depends(get_db)) -> dict:
    """Read-only scorecard of closed bot round trips (no snapshot is written)."""
    from app.core.response_cache import cached_read

    # 15-30s per call on the hosted database (bootstrap intervals, benchmark).
    return cached_read(f"stock-paper/scorecard:{days}", 120, lambda: build_scorecard(db, days=days) | {
        "history": scorecard_history(db, limit=30),
        "operations_today": operations_summary(db),
    })


@router.get("/weekly-report")
def weekly_report(db: Session = Depends(get_db)) -> dict:
    """Latest stored weekly report, plus a live preview of the current week."""
    from app.services.weekly_report import build_weekly_report, latest_weekly_report

    from app.core.response_cache import cached_read

    # The live preview took ~30s on the hosted database.
    return cached_read("stock-paper/weekly-report", 300, lambda: {"latest": latest_weekly_report(db), "preview": build_weekly_report(db)})


@router.get("/learning-scoreboard")
def learning_scoreboard(db: Session = Depends(get_db)) -> dict:
    """Is the bot learning from its paper trades, and is it improving? (read-only)"""
    from app.services.learning_scoreboard import build_learning_scoreboard

    return build_learning_scoreboard(db)


@router.get("/learning-outlook")
def learning_outlook_view(db: Session = Depends(get_db)) -> dict:
    """Per learning question: the evidence so far, what it needs and the month it has that much at this pace (read-only)."""
    from app.core.response_cache import cached_read
    from app.services.learning_outlook import learning_outlook

    return cached_read("stock-paper/learning-outlook", 900, lambda: learning_outlook(db))


@router.get("/learning-experiments")
def learning_experiments(db: Session = Depends(get_db)) -> dict:
    """What the bot tested, what it changed, and whether each change is working (read-only)."""
    from app.services.experiment_engine import experiment_ledger

    return experiment_ledger(db)


@router.get("/forward-experiments")
def forward_experiments(db: Session = Depends(get_db)) -> dict:
    """The six frozen forward experiments: registrations, the live review per candidate, the recorded reviews (read-only)."""
    from app.services.forward_experiments import forward_experiments_view

    return forward_experiments_view(db)


@router.post("/forward-experiments/review")
def record_forward_experiments_review(request: Request, db: Session = Depends(get_db)) -> dict:
    """Append a review record now (the scheduled job records one when the schedule calls for it)."""
    from app.services.forward_experiments import record_review

    _attribute(db, request)
    result = record_review(db, reason=f"operator:{getattr(request.state, 'actor', 'unknown')}", force=True)
    db.commit()
    return {**result, "paper_only": True, "live_authorized": False}


@router.get("/hypothesis-register")
def hypothesis_register_view(db: Session = Depends(get_db)) -> dict:
    """Every hypothesis tested so far: the data, the verdict, why, the next decision and whether it can place a paper order (read-only)."""
    from app.services.hypothesis_register import hypothesis_register

    return hypothesis_register(db)


@router.get("/learning-trace")
def learning_trace_view(db: Session = Depends(get_db)) -> dict:
    """Every experiment followed from its lesson to its change, forward verdict and outcome, with its cost (read-only)."""
    from app.services.learning_trace import learning_trace

    return learning_trace(db)


@router.get("/experiment-admissions")
def experiment_admissions(db: Session = Depends(get_db)) -> dict:
    """The admission rule for new experiments, its budget and every recorded decision with its numbers (read-only)."""
    from app.services.experiment_admission import admission_view

    return admission_view(db)


class ForwardExperimentCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=10, max_length=500)
    reason_kind: Literal["operator_closure", "verdict_failed"] = "operator_closure"
    confirm_candidate: int = Field(ge=1)


@router.post("/forward-experiments/{candidate}/close")
def close_forward_experiment(candidate: int, payload: ForwardExperimentCloseRequest, request: Request,
                             db: Session = Depends(get_db)) -> dict:
    """Close one frozen forward experiment for a stated reason (permanent; the frozen terms are not edited).

    A rule-row candidate takes no new entries from then on and its open lots
    keep their exits; a tag-and-compare candidate closes its sample only.
    """
    from app.services.forward_experiments import ForwardExperimentError, close_candidate_by_number

    if payload.confirm_candidate != candidate:
        raise HTTPException(status_code=422, detail="confirm_candidate must repeat the candidate number")
    _attribute(db, request)
    try:
        result = close_candidate_by_number(db, candidate, reason=payload.reason, reason_kind=payload.reason_kind,
                                           actor=f"operator:{getattr(request.state, 'actor', 'unknown')}")
    except ForwardExperimentError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    return {**result, "paper_only": True, "live_authorized": False}


@router.get("/gate-costs")
def gate_costs(db: Session = Depends(get_db)) -> dict:
    """What each entry gate cost: the trades it stopped, scored under the tested exits (read-only)."""
    from app.services.gate_cost import gate_costs_view

    return gate_costs_view(db)


@router.get("/loss-alternatives")
def loss_alternatives(db: Session = Depends(get_db)) -> dict:
    """Each losing trade next to the BUYs withheld the session it was opened, and how those did (read-only)."""
    from app.services.loss_alternatives import loss_alternatives_view

    return loss_alternatives_view(db)


@router.get("/decision-review")
def decision_review(db: Session = Depends(get_db)) -> dict:
    """Taken trades against the withheld ones, exit timing and each gate's blocked trades (read-only)."""
    from app.services.decision_review import decision_review_view

    return decision_review_view(db)


@router.get("/research-shadow")
def research_shadow(db: Session = Depends(get_db)) -> dict:
    """The after-close research shadow book: wider list, frozen picks, scored outcomes (read-only, research only)."""
    from app.services.research_shadow_book import shadow_book_view

    return shadow_book_view(db)


@router.get("/strategy-diversification")
def strategy_diversification(days: int = 120, db: Session = Depends(get_db)) -> dict:
    """How far the strategies duplicate each other, from their recorded signals (read-only, research only)."""
    from app.services.strategy_diversification import diversification_view

    return diversification_view(db, days=days)


@router.get("/trade-lifecycle")
def trade_lifecycle(db: Session = Depends(get_db)) -> dict:
    """Every paper position after its entry, and under exit rules fixed in advance (read-only, research only)."""
    from app.services.trade_lifecycle import lifecycle_view

    return lifecycle_view(db)


@router.get("/market-similarity")
def market_similarity(db: Session = Depends(get_db)) -> dict:
    """Past sessions that looked like today and what followed, checked against the plain average (research only)."""
    from app.services.market_similarity import similarity_view

    return similarity_view(db)


@router.get("/accounting-reconstruction")
def accounting_reconstruction(db: Session = Depends(get_db)) -> dict:
    """The account rebuilt from broker activities, set against the app's own records (read-only)."""
    from app.services.accounting_reconstruction import reconstruction_view

    return reconstruction_view(db)


@router.get("/morning-briefing")
def morning_briefing(db: Session = Depends(get_db)) -> dict:
    """The briefing the overnight research cycle wrote (research only)."""
    from app.services.research_lab import briefing_view

    return briefing_view(db)


@router.post("/morning-briefing/regenerate")
def regenerate_morning_briefing(request: Request, db: Session = Depends(get_db)) -> dict:
    """Ask the research worker to run the overnight cycle again for the latest session (research only).

    Refused during the regular session and within ten minutes of the last run.  The request is written to the
    audit log, and the run is kept in the report's list of attempts under the name of whoever asked.
    """
    from app.services.audit import write_audit_log
    from app.services.research_lab import regeneration_refusal
    from app.tasks.jobs import research_lab_job

    _attribute(db, request)
    actor = str(getattr(request.state, "actor", "unknown"))
    refusal = regeneration_refusal(db)
    if refusal is None:
        task = research_lab_job.delay(requested_by=actor)
    write_audit_log(db, event_type="research_lab", action="regenerate", status="refused" if refusal else "queued",
                    message=refusal or "Overnight research cycle queued again on request.", entity_type="research_lab_report",
                    payload={"requested_by": actor, "task_id": None if refusal else str(task.id)})
    db.commit()
    return {"status": "refused", "reason": refusal} if refusal else {"status": "queued", "requested_by": actor, "research_only": True}


@router.get("/setup-shadow")
def setup_shadow(db: Session = Depends(get_db)) -> dict:
    """Every candidate gate value's forward record from the live BUY decisions (read-only)."""
    from app.services.setup_shadow import setup_shadow_view

    return setup_shadow_view(db)


@router.get("/exploration-budget")
def exploration_budget(db: Session = Depends(get_db)) -> dict:
    """Where the learning-sized lots go: the evidence map, today's budget, what was taken and skipped (read-only)."""
    from app.services.exploration_budget import exploration_budget_view

    return exploration_budget_view(db)


@router.get("/signal-autopsy")
def signal_autopsy(db: Session = Depends(get_db)) -> dict:
    """Per strategy, the entry features of its losses against its wins and the scope candidates they yield (read-only)."""
    from app.services.signal_autopsy import signal_autopsy_view

    return signal_autopsy_view(db)


@router.get("/cost-calibration")
def cost_calibration(db: Session = Depends(get_db)) -> dict:
    """Realised paper fill costs against the replay cost model, and the multipliers in force (read-only)."""
    from app.services.paper_cost_calibration import calibration_view

    return calibration_view(db)


@router.get("/yardstick")
def yardstick(db: Session = Depends(get_db)) -> dict:
    """How verdicts are measured: cost bracket, measured costs, trials per family, dividends, probes, sleeves (read-only)."""
    from app.services.yardstick import yardstick_view

    return yardstick_view(db)


@router.get("/engine-audit")
def engine_audit(db: Session = Depends(get_db)) -> dict:
    """Expected vs realised per adopted change, the engine's hit rate and the calibration factor in force (read-only)."""
    from app.services.engine_audit import engine_audit_view

    return engine_audit_view(db)


@router.get("/self-healing")
def self_healing(db: Session = Depends(get_db)) -> dict:
    """What the bot fixes on its own, what it did lately and what it leaves to a person (read-only)."""
    from app.services.self_healing import self_healing_summary

    return self_healing_summary(db)


@router.get("/target-weight-book")
def target_weight_book(db: Session = Depends(get_db)) -> dict:
    """The slow book: targets, holdings, tranche schedule, turnover and pass-rule cycles (read-only),
    plus ``defensive_sleeve``: the step 3 decision, the zero-capital Design A shadow and its re-decision trigger."""
    from app.services.defensive_sleeve import view as defensive_view
    from app.services.target_weight_book import book_view

    result = book_view(db)
    try:
        result["defensive_sleeve"] = defensive_view(db)
    except Exception as exc:  # the book's view never fails on the shadow
        db.rollback()
        result["defensive_sleeve"] = {"status": "unavailable", "error": exc.__class__.__name__}
    return result


class TargetWeightExemptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool
    reason: str = Field(min_length=10, max_length=500)


@router.post("/target-weight-book/resume")
def resume_target_weight_book(payload: StockPaperRevalidationRequest, request: Request,
                              db: Session = Depends(get_db)) -> dict:
    """Resume the paused slow book after a fix; the three-cycle pass clock restarts."""
    from app.services.target_weight_book import (
        engine_state, passive_arm_row, resume_engine, stopped_with_all_strategies,
    )

    if not engine_state(db)["paused"]:
        raise HTTPException(status_code=409, detail="The target-weight engine is not paused")
    if stopped_with_all_strategies(db, passive_arm_row(db)):
        # The engine's resume puts the book back to work, whoever stopped it.
        raise HTTPException(status_code=409, detail=(
            "Pause Strategies is on, and this would end it for the slow book. End that first "
            "(Risk & Safety, the Resume beside Pause Strategies), then resume the slow book."))
    result = resume_engine(db, reason=payload.reason, actor=getattr(request.state, "actor", "unknown"))
    db.commit()
    return result


@router.post("/target-weight-book/exemption")
def set_target_weight_exemption(payload: TargetWeightExemptionRequest, request: Request,
                                db: Session = Depends(get_db)) -> dict:
    """Grant or revoke the governed exemption of target-weight orders from the 1% and 10% caps."""
    from app.services.target_weight_book import set_exemption

    result = set_exemption(db, active=payload.active, reason=payload.reason,
                           actor=getattr(request.state, "actor", "unknown"))
    db.commit()
    return result


@router.get("/venue-qualification")
def venue_qualification_status(db: Session = Depends(get_db)) -> dict:
    return paper_venue_qualification_status(db, active_paper_broker_name())


@router.post("/venue-qualification")
def record_venue_qualification(payload: StockPaperVenueQualificationRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    account = active_paper_account(db)
    if account is None:
        raise HTTPException(status_code=409, detail="An initialized paper account is required before qualification")
    try:
        row = record_paper_venue_qualification(
            db, provider=payload.provider, account_id=payload.account_id,
            evidence=payload.evidence, reviewer=str(request.state.actor),
        )
        db.commit()
        return {"qualification_id": row.id, "provider": row.provider, "status": row.status,
                "report_sha256": row.report_sha256, "paper_only": True, "live_authorized": False}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/venue-activation")
def authorize_venue_activation(payload: StockPaperVenueActivationRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        row = authorize_paper_venue_activation(
            db, qualification_id=payload.qualification_id, provider=payload.provider,
            authorizer=str(request.state.actor), reason=payload.reason,
        )
        db.commit()
        return {"authorization_id": row.id, "qualification_id": row.qualification_id,
                "provider": row.provider, "authorization_sha256": row.authorization_sha256,
                "paper_only": True, "live_authorized": False}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/research-venue")
def research_venue(db: Session = Depends(get_db)) -> dict:
    return research_venue_status(db, active_paper_account(db))


@router.post("/research-venue/qualification")
def record_research_venue_qualification(request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    account = active_paper_account(db)
    if account is None:
        raise HTTPException(status_code=409, detail="An initialized paper account is required before research qualification")
    try:
        row = create_research_venue_qualification(db, account, reviewer=str(request.state.actor))
        db.commit()
        return {"qualification_id": row.id, "report_sha256": row.report_sha256,
                "paper_only": True, "live_authorized": False, "execution_authorized": False}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/research-venue/activation")
def authorize_research_venue_activation(payload: StockPaperResearchVenueActivationRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        row = authorize_research_venue(
            db, qualification_id=payload.qualification_id,
            authorizer=str(request.state.actor), reason=payload.reason,
        )
        db.commit()
        return {"authorization_id": row.id, "qualification_id": row.qualification_id,
                "paper_only": True, "live_authorized": False, "execution_authorized": False}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/recovery")
def recovery(db: Session = Depends(get_db)) -> dict:
    return recovery_status(db)


@router.get("/recovery/evidence")
def recovery_evidence_export(db: Session = Depends(get_db)) -> dict:
    return recovery_evidence(db)


@router.post("/recovery/transport-review")
def transport_recovery_review(request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        result = review_paper_transport_recovery(
            db, actor=str(getattr(request.state, "actor", "operator")), apply=True,
        )
        db.commit()
        return result
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/cancel")
def cancel_recovery(payload: StockPaperRecoveryRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        result = cancel_open_stock_orders(
            db,
            actor=str(getattr(request.state, "actor", "operator")),
            flatten_policy=payload.flatten_policy,
        )
        return recovery_status(db) | {"action_result": result}
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/rollback")
def rollback_recovery(payload: StockPaperRollbackRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return rollback_to_last_known_good(
            db,
            actor=str(getattr(request.state, "actor", "operator")),
            reason=payload.reason,
        )
    except (StockPaperError, StockTrainingError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/accounting-review")
def accounting_review(payload: StockPaperAccountingReviewRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return acknowledge_stock_paper_accounting_review(
            db,
            actor=str(getattr(request.state, "actor", "operator")),
            reason=payload.reason,
            confirm_residual_review=payload.confirm_residual_review,
        )
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/accept-split")
def accept_stock_split(payload: StockPaperSplitAcceptRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return accept_split(db, actor=str(getattr(request.state, "actor", "operator")), **payload.model_dump())
    except StockPaperError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/recovery/settle-holding")
def settle_stock_holding(payload: StockPaperSettleHoldingRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return settle_holding(db, actor=str(getattr(request.state, "actor", "operator")), **payload.model_dump())
    except StockPaperError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/initialize")
def initialize(request: Request, payload: StockPaperInitializeRequest | None = None, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        if payload is None:
            contract = "alpaca-activities-v2" if active_paper_broker_name() == "alpaca_paper" else None
            return initialize_stock_paper_account(db, **({"activity_contract": contract} if contract else {}))
        if payload.activity_contract is None:
            contract = "alpaca-activities-v2" if active_paper_broker_name() == "alpaca_paper" else None
            return initialize_stock_paper_account(db, **({"activity_contract": contract} if contract else {}))
        return initialize_stock_paper_account(db, activity_contract=payload.activity_contract)
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/account-transition")
def account_transition(payload: StockPaperAccountTransitionRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return transition_stock_paper_account(db, reason=payload.reason, abandon_holdings=payload.abandon_holdings)
    except StockPaperError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/reconcile")
def reconcile(request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return reconcile_stock_paper_account(db)
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/halt")
def halt(payload: StockPaperHaltRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return halt_stock_paper_account(db, payload.reason)
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/resume")
def resume(payload: StockPaperRevalidationRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return resume_stock_paper_account(db, reason=payload.reason)
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/signal-cycle")
def dispatch_signal_cycle(request: Request, db: Session = Depends(get_db)) -> dict:
    """Queue one normal paper signal cycle; never submits an order directly."""
    _attribute(db, request)
    from app.services.readiness import readiness_snapshot

    readiness = readiness_snapshot(db)
    if not readiness["paper_trading_allowed"]:
        stopped_by = [check["name"] for check in readiness["checks"] if check["status"] == "blocked"]
        stopped_by += readiness["paper_trading_unexpected_warnings"]
        raise HTTPException(
            status_code=409,
            detail={
                "message": "No trading cycle now. Not ready: " + ", ".join(stopped_by) + ".",
                "paper_only": True,
                "live_trading": False,
                "readiness": readiness,
            },
        )
    try:
        task = paper_trading_signal_job.apply_async(queue="paper_trading")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Paper signal queue is unavailable") from exc
    return {
        "task_id": task.id,
        "status": "queued",
        "queue": "paper_trading",
        "paper_only": True,
        "live_trading": False,
        "message": "Queued one governed paper signal cycle; no direct order was submitted.",
    }


def _order_response(order) -> dict:
    return {
        "id": order.id, "client_order_id": order.client_order_id,
        "broker_order_id": order.broker_order_id, "symbol": order.symbol,
        "side": order.side, "quantity": str(order.quantity),
        "order_type": order.order_type, "limit_price": str(order.limit_price) if order.limit_price is not None else None,
        "signal_id": order.signal_id, "strategy_id": order.strategy_id, "evidence_id": order.evidence_id,
        "status": order.status, "reserved_cash": str(order.reserved_cash),
        "uncertain_submission": order.uncertain_submission,
    }


@router.post("/orders")
def reserve_order(payload: StockPaperOrderRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = reserve_stock_paper_order(db, symbol=payload.symbol, side=payload.side,
            quantity=payload.quantity, reference_price=payload.reference_price,
            idempotency_key=payload.idempotency_key, source=payload.source, signal_id=payload.signal_id)
        return {"mode": "paper", "action": "reserved", "order": _order_response(order)}
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/signal")
def generate_signal(payload: PaperTradingSignalRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        return create_stock_paper_signal(db, payload.symbol, payload.strategy)
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/{order_id}/dispatch")
def dispatch_order(order_id: int, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = dispatch_reserved_order(db, order_id)
        # Prepared too long ago: dropped unsent, and not to be reported as sent.
        dropped = order.status == "cancelled" and order.submission_attempted_at is None and not order.broker_order_id
        return {"mode": "paper", "action": "dropped" if dropped else "submitted" if order.status != "unknown" else "halted_uncertain",
                "order": _order_response(order)}
    except StockPaperError as exc:
        release_refused_manual_exit(db, order_id, exc)
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/positions/{symbol}/close")
def close_position(symbol: str, payload: StockPaperCloseRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = reserve_full_close(db, symbol, payload.idempotency_key)
        return {"mode": "paper", "action": "reserved_close", "order": _order_response(order)}
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/positions/{symbol}/reduce")
def reduce_position(symbol: str, payload: StockPaperReduceRequest, request: Request, db: Session = Depends(get_db)) -> dict:
    _attribute(db, request)
    try:
        order = reserve_position_reduction(db, symbol, payload.reduce_pct, payload.idempotency_key)
        return {"mode": "paper", "action": "reserved_reduce", "order": _order_response(order)}
    except StockPaperError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
