"""Point-in-time evidence for scheduled research and the paper Overview."""
from datetime import date, datetime, timedelta, timezone
from statistics import fmean, pstdev
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select

from app.models import (
    MarketPrice, StockLearningCycle, StockModelRegistry, StockPaperBindingState,
    StockPaperFill, StockPaperOrder, StockPaperModelBinding, StockTrainingJob,
)
from app.services.exchange_sessions import is_nyse_session
from app.services.stock_dataset import VERIFIED_EQUITY_PROVIDERS

NY = ZoneInfo("America/New_York")


def prior_session(day: date) -> date:
    day -= timedelta(days=1)
    while not is_nyse_session(day):
        day -= timedelta(days=1)
    return day


def calendar_history(db, symbols, cutoff, preferred):
    """Pick one complete source. Never splice providers or silently omit a symbol."""
    rows = db.execute(select(
        MarketPrice.source, MarketPrice.symbol, func.count(), func.max(MarketPrice.price_date)
    ).where(
        MarketPrice.symbol.in_(symbols), MarketPrice.source.in_(VERIFIED_EQUITY_PROVIDERS),
        MarketPrice.price_date.between(cutoff - timedelta(days=1200), cutoff),
    ).group_by(MarketPrice.source, MarketPrice.symbol))
    coverage = {}
    for provider, symbol, count, last in rows:
        coverage.setdefault(provider, {})[symbol] = {"bars": count, "through": last.isoformat()}
    for provider in sorted(coverage, key=lambda p: (p != preferred, p)):
        data = coverage[provider]
        if all(s in data and data[s]["bars"] >= 756 and data[s]["through"] == cutoff.isoformat()
               for s in symbols):
            return provider, coverage
    return None, coverage


def ledger_evidence(db, account, now):
    """Whether the paper ledger can back research, and how many fills lack a broker-reported fee.

    ``broker_reports_fill_fees`` is False for Alpaca paper: its fill records
    carry no commission field and the paper simulation charges no regulatory
    fees (reports/alpaca-paper-cost-evidence-audit-20261007.md), so there
    ``missing_fees`` equals every fill and cannot fall.

    Two separate answers come back:

    * ``verified``: all-in costs are known (a fee on every fill).  Only this
      lets realized net P/L be reported; gross is never substituted for net.
    * ``paper_eligible``: a scheduled model may be admitted to *paper*
      trading.  True when ``verified``, or when the reconciliation is fresh
      and clean and the explicit Alpaca paper commission policy is ready
      (``alpaca_paper_cost_contract.execution_policy_status``: policy
      switched on, exact cash and inventory match, no residual, venue
      activation present).  That is the same policy the paper-order and
      promotion ledger gates already use.  It never claims costs are known
      and grants nothing for live trading.
    """
    if account is None:
        return {"research_ready": False, "missing_fees": None, "verified": False,
                "paper_eligible": False, "paper_cost_policy_ready": False,
                "broker_reports_fill_fees": None}
    missing = db.scalar(select(func.count()).select_from(StockPaperFill).where(
        StockPaperFill.account_id == account.id,
        or_(StockPaperFill.fee.is_(None), StockPaperFill.cost_known.is_(False)),
    ))
    stamp = account.last_reconciled_at
    if stamp and not stamp.tzinfo:
        stamp = stamp.replace(tzinfo=timezone.utc)
    ready = bool(account.status == "reconciled" and not account.reconciliation_required
                 and not account.unexplained_residual and not account.halt_reason
                 and stamp and timedelta(0) <= now - stamp <= timedelta(minutes=15))
    verified = bool(ready and account.accounting_verified and account.costs_known and missing == 0)
    policy = bool(ready and not verified and _paper_cost_policy_ready(db, account))
    return {"account_id": account.id, "research_ready": ready, "missing_fees": missing,
            "broker_reports_fill_fees": account.broker != "alpaca_paper",
            "verified": verified, "paper_cost_policy_ready": policy,
            "paper_eligible": verified or policy}


def _paper_cost_policy_ready(db, account):
    """The explicit paper commission policy is ready for this exact account. Fails closed."""
    from app.services.broker import stock_paper_broker_status
    from app.services.stock_paper_ledger import active_paper_account

    try:
        active = active_paper_account(db)
        if active is None or active.id != account.id or account.broker != "alpaca_paper":
            return False
        return stock_paper_broker_status(db).get("paper_execution", {}).get("ready") is True
    except Exception:
        return False


def market_context(db, provider, cutoff, symbol="SPY"):
    prices = list(db.scalars(select(MarketPrice.adjusted_close).where(
        MarketPrice.symbol == symbol, MarketPrice.source == provider, MarketPrice.price_date <= cutoff,
    ).order_by(MarketPrice.price_date.desc()).limit(757)))
    if len(prices) < 756 or any(p is None or p <= 0 for p in prices):
        return None
    prices = list(map(float, reversed(prices)))
    moves = [b / a - 1 for a, b in zip(prices, prices[1:])]
    return {"symbol": symbol, "through": cutoff.isoformat(),
            "recent_return_pct": 100 * (prices[-1] / prices[-64] - 1),
            "recent_daily_vol_pct": 100 * pstdev(moves[-63:]),
            "prior_daily_vol_pct": 100 * pstdev(moves[:-63])}


def trade_comparison(db, start, end, symbols, costs_verified, account_id):
    """Matched period and universe, latest revisions only. Never substitute gross for net."""
    from app.services.trade_attribution import current_attributions

    def utc(t):
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

    orders = set(db.scalars(select(StockPaperOrder.id).where(
        StockPaperOrder.account_id == account_id, StockPaperOrder.symbol.in_(symbols),
        StockPaperOrder.side == "buy",
    )))
    rows = []
    for row in current_attributions(db, since=start):
        key = row.source_key.removeprefix("round_trip:")
        if (row.paper_only and row.source_key.startswith("round_trip:") and key.isdecimal()
                and int(key) in orders and row.symbol in symbols
                and start <= utc(row.opened_at) <= utc(row.closed_at) < end):
            rows.append(row)
    net = [float(r.net_return) for r in rows if r.costs_known and r.net_return is not None]
    return {"closed": len(rows), "known_costs": len(net),
            "mean_net_pct": 100 * fmean(net) if costs_verified and net and len(net) == len(rows) else None,
            "mean_gross_pct": 100 * fmean(float(r.gross_return) for r in rows) if rows else None}


def stressed_mean_pct(stats, fee, slippage):
    """Reprice the same selected trades, without fitting or scoring again."""
    if not stats["sample_count"] or not (0 <= fee < .5 and 0 <= slippage < .5):
        return None

    def multiplier(rate):
        return (1 - rate) / (1 + rate)

    scale = (multiplier(2 * fee) * multiplier(2 * slippage)
             / (multiplier(fee) * multiplier(slippage)))
    return 100 * ((1 + stats["mean_return"]) * scale - 1)


_DECISIONS: dict[str, dict] = {}


def decisions_for_run(db, run_id):
    """Benchmark and differing-decisions diagnostic for one stored model, read once per process."""
    if not run_id:
        return None
    if run_id not in _DECISIONS:
        from app.services.decision_diagnostic import diagnostic_for_artifact

        model = db.get(StockModelRegistry, run_id)
        if model is None:
            return None
        if len(_DECISIONS) >= 8:
            _DECISIONS.clear()
        _DECISIONS[run_id] = diagnostic_for_artifact(model.artifact_path, model.training_metadata, db)
    return _DECISIONS[run_id]


def evaluation(db, cycle, manifest):
    start = date.fromisoformat(manifest["final_holdout_start"][:10])
    cutoff = date.fromisoformat(cycle.evidence["completed_session"])
    end = cutoff + timedelta(days=1)

    def midnight(day):
        return datetime.combine(day, datetime.min.time(), NY).astimezone(timezone.utc)

    results = trade_comparison(db, midnight(start), midnight(end), cycle.symbols,
                               cycle.evidence["ledger"]["verified"], cycle.evidence["ledger"]["account_id"])
    stats = manifest["final_holdout_metrics"]["cost_aware_nonoverlapping_returns"]
    baseline = manifest["final_holdout_baseline"]["cost_aware_nonoverlapping_returns"]
    return {"from": start.isoformat(), "through": cutoff.isoformat(),
            "stress_mean_pct": stressed_mean_pct(stats, manifest["fee_rate_per_side"], manifest["slippage_rate_per_side"]),
            "model_trades": stats["sample_count"], "baseline_trades": baseline["sample_count"],
            "model_mean_pct": 100 * stats["mean_return"] if stats["sample_count"] else None,
            "baseline_mean_pct": 100 * baseline["mean_return"] if baseline["sample_count"] else None,
            "paper": results, "market": market_context(db, cycle.provider, cutoff) if "SPY" in cycle.symbols else None,
            "decisions": decisions_for_run(db, manifest.get("run_id")),
            "scope": "Diagnostic only. Modeled and realized trades have different entry and exit rules."}


def learning_status(db, account, now):
    latest = db.scalar(select(StockLearningCycle).where(
        StockLearningCycle.trigger == "scheduled",
    ).order_by(StockLearningCycle.created_at.desc(), StockLearningCycle.cycle_id.desc()).limit(1))
    job = db.scalar(select(StockTrainingJob).where(
        StockTrainingJob.status == "succeeded", StockTrainingJob.completed_at.is_not(None),
    ).order_by(StockTrainingJob.completed_at.desc()).limit(1))
    pointer = db.get(StockPaperBindingState, 1)
    bound = db.get(StockPaperModelBinding, pointer.active_binding_id) if pointer and pointer.active_binding_id else None
    model = db.get(StockModelRegistry, bound.model_run_id) if bound else None
    ledger = ledger_evidence(db, account, now)
    comparison = None
    if job:
        cycle = db.scalar(select(StockLearningCycle).where(
            StockLearningCycle.training_job_id == job.id,
        ).order_by(StockLearningCycle.created_at.desc()).limit(1))
        if cycle and (cycle.evidence or {}).get("ledger", {}).get("account_id") == ledger.get("account_id"):
            comparison = cycle.evidence.get("comparison")
            if comparison and (comparison.get("decisions") or {}).get("status") != "ok":
                # Cycles scored before this diagnostic existed: read the stored predictions now.
                comparison = {**comparison, "decisions": decisions_for_run(db, job.result_run_id)}

    def age(t):
        return (now.date() - (t.astimezone(timezone.utc) if t.tzinfo else t).date()).days

    return {
        "status": latest.status if latest else "not started",
        "stage": latest.stage if latest else None,
        "reason": latest.last_reason if latest else None,
        "attempt": ((latest.evidence or {}).get("preflight_at") or latest.created_at.isoformat()) if latest else None,
        "research_only": bool(latest and (latest.evidence or {}).get("research_only")),
        "cutoff": job.request_payload.get("cutoff_at") if job else None,
        "trained_days_ago": age(job.completed_at) if job else None,
        "bound_days_old": age(model.created_at) if model else None,
        "ledger": {k: v for k, v in ledger.items() if k != "account_id"},
        "comparison": comparison,
        "evidence": _evidence(db),
    }


def _evidence(db):
    from app.services.decision_evidence import decision_evidence

    return decision_evidence(db)
