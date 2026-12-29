from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy.orm import Session

from app.models import Strategy, StrategyBacktest, StrategyExperiment
from app.services.audit import write_audit_log, write_audit_logs
from app.services.backtest_statistics import deflated_sharpe_ratio
from app.services.learning import propose_parameter_experiments, same_effective_parameters
from app.services.trusted_data import UntrustedMarketData, trusted_history

# Probability that the selected candidate's true Sharpe beats the best Sharpe
# expected from luck across all candidates tried on the same validation data.
MIN_VALIDATION_DEFLATED_SHARPE = 0.95
BENCHMARK_SYMBOL = "SPY"
# The decision ``_decision`` gives a candidate that passed every gate; the
# others are "rejected" and "needs_more_data".  Readers that count passed
# experiments (the research lab briefing) use this, not a guess at the word.
PASSING_DECISIONS = frozenset({"promoted"})
# Names how a run was backtested.  It is part of the run key, so rows written
# by an older method never stand in for a run under the current one.
RUN_KEY_METHOD = "strategy-exits+market-gate/1"


def experiment_run_key(strategy_slug: str, baseline_parameters: dict, candidate_parameters: dict, *,
                       promotion_validation: bool = False) -> str:
    """Hash of what an experiment compares: the strategy, its baseline and candidate parameters, the method."""
    payload = {"method": RUN_KEY_METHOD, "strategy": strategy_slug, "baseline": baseline_parameters,
               "candidate": candidate_parameters, "promotion_validation": bool(promotion_validation)}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _last_bar_date(prices) -> Optional[date]:
    import pandas as pd

    try:
        stamp = pd.to_datetime(prices["date"].iloc[-1], errors="coerce", utc=True)
    except Exception:
        return None
    return None if pd.isna(stamp) else stamp.date()


def known_run_keys(db: Session, *, strategy_id: int, symbol: str, last_bar: date) -> set[str]:
    """Run keys already stored for this strategy and symbol on bars ending ``last_bar``.

    A row for bars ending on a date cannot be older than that date, so only
    the strategy's rows since the day before are read (the
    ``strategy_id, created_at`` index), not the table.
    """
    since = datetime.combine(last_bar, datetime.min.time()) - timedelta(days=1)
    rows = db.query(StrategyExperiment.paper_result_summary).filter(
        StrategyExperiment.strategy_id == strategy_id,
        StrategyExperiment.created_at >= since,
        StrategyExperiment.paper_result_summary["symbol"].as_string() == symbol,
    ).all()
    keys: set[str] = set()
    for (summary,) in rows:
        run_key = (summary or {}).get("run_key") or {}
        if run_key.get("last_bar") == last_bar.isoformat() and run_key.get("parameter_hash"):
            keys.add(run_key["parameter_hash"])
    return keys


def _exits(config) -> dict:
    """The exits a backtest ran with, for the stored row; ``take_profit_pct`` is None when there was no target."""
    from app.services.backtester import NO_TAKE_PROFIT_PCT

    return {"stop_loss_pct": config.stop_loss_pct,
            "take_profit_pct": None if config.take_profit_pct >= NO_TAKE_PROFIT_PCT else config.take_profit_pct,
            "max_holding_days": config.max_holding_days}


def _decimal(value: float) -> Decimal:
    return Decimal(str(round(float(value), 6)))


def _backtest_row(strategy_id: int, symbol: str, parameters: dict, result: dict) -> StrategyBacktest:
    equity_curve = result.get("equity_curve") or []
    test_start = equity_curve[0]["date"] if equity_curve else None
    test_end = equity_curve[-1]["date"] if equity_curve else None
    return StrategyBacktest(
        strategy_id=strategy_id,
        symbol=symbol,
        test_start=datetime.strptime(test_start, "%Y-%m-%d").date() if test_start else None,
        test_end=datetime.strptime(test_end, "%Y-%m-%d").date() if test_end else None,
        parameters=parameters,
        total_return=_decimal(result["total_return"]),
        annualized_return=_decimal(result["annualized_return"]),
        sharpe_ratio=_decimal(result["sharpe_ratio"]),
        sortino_ratio=_decimal(result["sortino_ratio"]),
        max_drawdown=_decimal(result["max_drawdown"]),
        win_rate=_decimal(result["win_rate"]),
        profit_factor=_decimal(result["profit_factor"]),
        number_of_trades=int(result["number_of_trades"]),
        score=_decimal(result["score"]),
    )


def _sharpe_inputs(result: dict) -> tuple[float, int, float, float]:
    stats = result.get("statistics") or {}
    return (
        float(stats.get("sharpe_per_period", 0.0)),
        int(stats.get("observations", 0)),
        float(stats.get("skewness", 0.0)),
        float(stats.get("kurtosis", 3.0)),
    )


def multiple_testing_summary(selected: dict, all_results: list[dict]) -> dict:
    """Deflated Sharpe of ``selected`` given every trial run on the same data."""
    sharpe, observations, skewness, kurtosis = _sharpe_inputs(selected)
    trial_sharpes = [_sharpe_inputs(result)[0] for result in all_results]
    return deflated_sharpe_ratio(
        sharpe, observations, trials=len(all_results), trial_sharpes=trial_sharpes,
        skewness=skewness, kurtosis=kurtosis,
    )


def _comparison_metrics(result: dict) -> dict:
    return {
        "total_return": result["total_return"],
        "max_drawdown": result["max_drawdown"],
        "win_rate": result["win_rate"],
        "profit_factor": result["profit_factor"],
        "number_of_trades": result["number_of_trades"],
        "excess_return": result.get("excess_return"),
        "beats_baselines": result.get("beats_baselines"),
        "sharpe_ci": ((result.get("statistics") or {}).get("bootstrap") or {}).get("sharpe_ci"),
    }


def _benchmark_prices(db: Session, symbol: str):
    if symbol == BENCHMARK_SYMBOL:
        return None
    try:
        prices, _source = trusted_history(db, BENCHMARK_SYMBOL, 420, minimum=100)
    except UntrustedMarketData:
        return None
    return prices


def _decision(
    old_result: dict,
    new_result: dict,
    *,
    validation_old: dict | None = None,
    validation_new: dict | None = None,
    validation_deflated_sharpe: float | None = None,
    validation_trials: int | None = None,
) -> tuple[str, str]:
    delta_score = new_result["score"] - old_result["score"]
    if new_result["rejected"]:
        return "rejected", "; ".join(new_result["rejection_reasons"])
    if new_result["number_of_trades"] < max(10, int(old_result["number_of_trades"] * 0.6)):
        return "needs_more_data", "Candidate has too few trades relative to the current parameter set."
    if new_result["max_drawdown"] > old_result["max_drawdown"] + 0.02:
        return "rejected", "Candidate improved score at the cost of materially higher drawdown."
    if delta_score >= 0.03:
        if validation_old is None or validation_new is None:
            return "needs_more_data", (
                "In-sample score improved, but an untouched out-of-sample validation run "
                "is required before promotion."
            )
        validation_delta = validation_new["score"] - validation_old["score"]
        if validation_new["rejected"]:
            return "rejected", "Candidate failed the untouched out-of-sample validation run."
        if validation_delta < 0.03:
            return "needs_more_data", (
                f"Out-of-sample score delta {validation_delta:.3f} is below the promotion threshold."
            )
        # Several candidates are validated on the same tail and the best one
        # is applied, so the tail is itself a selection. Require the
        # candidate's Sharpe to survive deflation for the number of trials.
        if validation_deflated_sharpe is None or validation_deflated_sharpe < MIN_VALIDATION_DEFLATED_SHARPE:
            shown = "unavailable" if validation_deflated_sharpe is None else f"{validation_deflated_sharpe:.3f}"
            return "needs_more_data", (
                f"Out-of-sample deflated Sharpe ratio {shown} across {validation_trials or 'unknown'} "
                f"trials is below {MIN_VALIDATION_DEFLATED_SHARPE:.2f}; the improvement may be selection luck."
            )
        return "promoted", (
            f"Out-of-sample score improved by {validation_delta:.3f} after an in-sample "
            "improvement without breaching drawdown controls."
        )
    return "needs_more_data", f"Candidate score delta {delta_score:.3f} is below the promotion threshold."


def run_strategy_experiments(
    db: Session,
    *,
    symbol: str,
    strategy_slug: str,
    max_candidates: int = 3,
    apply_promotions: bool = False,
    governed: bool = False,
    loss_focus: Optional[list] = None,
    current_parameters_override: Optional[dict] = None,
    skip_repeats: bool = False,
) -> dict:
    """Run parameter experiments for one strategy on one symbol.

    ``governed=True`` (with ``apply_promotions``) runs the same promotion
    validation and gates but never edits the strategy row: the best promoted
    candidate is returned as ``promoted_candidate`` so the paper loss feedback
    loop can version it and send it through a governed learning cycle.
    ``loss_focus`` re-orders proposals by the dominant causes of recent
    attributed losses; ``current_parameters_override`` is the effective
    (governed overlay) parameter set used as the baseline.

    Each parameter set is backtested with the exits its strategy trades with
    (``backtester.strategy_backtest_config``) and behind the row's SPY market
    gate, so the comparison is of the strategy as it is traded.  A candidate
    equal to the baseline is never run.

    ``skip_repeats=True`` (the six-hourly research batch) writes nothing for a
    comparison already stored for the same strategy, parameters, symbol and
    last bar date: the result would be the same rows again.  When nothing is
    left to run the result has ``skipped`` set and no baseline.
    """
    from app.services.backtester import BacktestConfig, run_backtest, strategy_backtest_config
    from app.services.learning import rank_proposals_for_losses
    from app.services.market_gate import gate_window

    symbol = symbol.strip().upper()
    strategy = db.query(Strategy).filter(Strategy.strategy_type == strategy_slug).one_or_none()
    if not strategy:
        raise ValueError(f"Unknown strategy: {strategy_slug}")

    # Materialize the small immutable inputs before the CPU-bound work. The
    # ORM instance is intentionally not carried through the long experiment
    # loop; expired attributes can reopen an idle PostgreSQL transaction just
    # before a later backtest insert.
    strategy_id = int(strategy.id)
    strategy_name = strategy.name
    current_parameters = dict(
        current_parameters_override if current_parameters_override is not None else (strategy.parameters or {})
    )

    proposals = propose_parameter_experiments(strategy_slug, current_parameters)
    if loss_focus is not None:
        proposals = rank_proposals_for_losses(proposals, current_parameters, list(loss_focus))
    # A candidate that equals the baseline is the baseline's backtest again.
    proposals = [item for item in proposals
                 if not same_effective_parameters(strategy_slug, item["new_parameters"], current_parameters)]
    proposals = proposals[: max(1, min(max_candidates, 10))]

    def nothing_to_run(reason: str, source: Optional[str] = None) -> dict:
        return {"symbol": symbol, "strategy": strategy_slug, "source": source, "baseline_backtest_id": None,
                "baseline_score": None, "applied_parameters": None, "promoted_candidate": None,
                "governed": governed, "loss_focus": list(loss_focus) if loss_focus is not None else None,
                "experiments": [], "skipped": reason}

    if skip_repeats and not proposals:
        db.commit()
        return nothing_to_run("no proposal differs from the current parameters")

    prices, source = trusted_history(db, symbol, 420, minimum=100)
    # Candidate selection must not inspect the rows reserved for the untouched
    # validation run of the promotion workflow: with a split, the baseline and
    # the candidates are backtested on the training prefix only.
    split_at = max(61, int(len(prices) * 0.8)) if apply_promotions else None
    if split_at is not None and split_at >= len(prices) - 1:
        split_at = None
    last_bar = _last_bar_date(prices)
    run_keys = [experiment_run_key(strategy_slug, current_parameters, item["new_parameters"],
                                   promotion_validation=split_at is not None) for item in proposals]
    known: set[str] = set()
    if skip_repeats and last_bar is not None:
        known = known_run_keys(db, strategy_id=strategy_id, symbol=symbol, last_bar=last_bar)
        if all(key in known for key in run_keys):
            db.commit()
            return nothing_to_run("already tested on bars ending " + last_bar.isoformat(), source)
    benchmark_prices = _benchmark_prices(db, symbol)

    # Loading trusted history starts a database transaction. Backtests are
    # CPU-bound and can run longer than PostgreSQL's idle-in-transaction
    # timeout, so release that connection before computing experiments. The
    # writes below open a fresh transaction and are committed at the end.
    db.commit()

    base_config = BacktestConfig()
    configs: dict[str, BacktestConfig] = {}

    def config_for(parameters: dict) -> BacktestConfig:
        # The exits a strategy trades with can depend on its parameters
        # (``stop_loss_pct``, ``max_holding_sessions``), so each set gets its own.
        key = json.dumps(parameters, sort_keys=True, default=str)
        if key not in configs:
            configs[key] = strategy_backtest_config(strategy_slug, parameters, base_config)
        return configs[key]

    # The SPY bars the market gate reads; only for a parameter set that sets
    # the gate.  No SPY history fails closed, as it does in paper trading.
    if not any(gate_window(item) > 0 for item in [current_parameters, *(p["new_parameters"] for p in proposals)]):
        market_prices = None
    elif symbol == BENCHMARK_SYMBOL:
        market_prices = prices
    else:
        market_prices = benchmark_prices if benchmark_prices is not None else prices.iloc[0:0]

    def backtest(frame, parameters: dict) -> dict:
        return run_backtest(symbol, strategy_slug, frame, config_for(parameters), parameters,
                            benchmark_prices=benchmark_prices, market_prices=market_prices)

    # The validation tail gets its indicator warm-up separately below.
    evaluation_prices = prices if split_at is None else prices.iloc[:split_at].copy()

    old_result = backtest(evaluation_prices, current_parameters)

    experiments = []
    promoted_candidates = []
    validation_old = validation_new = None
    validation_prices = None
    if split_at is not None:
        # Keep a warm-up window for indicators, but score only the untouched
        # tail after the split. This path is used only for the explicit
        # promotion workflow; research fan-out stays fast.
        validation_prices = prices.iloc[max(0, split_at - 60):].copy()
        validation_old = backtest(validation_prices, current_parameters)

    # Run every CPU-bound backtest before persisting so multiple-testing
    # statistics can account for all trials on the same history. No database
    # transaction is open here (committed above).
    candidate_runs = []
    for proposal, run_key in zip(proposals, run_keys):
        new_parameters = proposal["new_parameters"]
        new_result = backtest(evaluation_prices, new_parameters)
        candidate_validation = None
        if validation_prices is not None:
            candidate_validation = backtest(validation_prices, new_parameters)
        candidate_runs.append((proposal | {"run_key": run_key}, new_result, candidate_validation))
    in_sample_trials = [old_result] + [run[1] for run in candidate_runs]
    validation_trials = [run[2] for run in candidate_runs if run[2] is not None]
    # Every candidate above counts as a trial; one already stored for these
    # bars is not stored a second time.
    candidate_runs = [run for run in candidate_runs if run[0]["run_key"] not in known]

    # All results are known: store them together, in one short transaction
    # (a commit and several reads per candidate were most of a cheap scope).
    old_backtest = _backtest_row(strategy_id, symbol, current_parameters, old_result)
    new_backtests = [_backtest_row(strategy_id, symbol, run[0]["new_parameters"], run[1]) for run in candidate_runs]
    db.add_all([old_backtest, *new_backtests])
    db.flush()
    baseline_backtest_id = old_backtest.id
    audits = []
    for (proposal, new_result, validation_new), new_backtest in zip(candidate_runs, new_backtests):
        new_parameters = proposal["new_parameters"]
        in_sample_dsr = multiple_testing_summary(new_result, in_sample_trials)
        validation_dsr = (
            multiple_testing_summary(validation_new, validation_trials) if validation_new is not None else None
        )
        decision, reason = _decision(
            old_result,
            new_result,
            validation_old=validation_old,
            validation_new=validation_new,
            validation_deflated_sharpe=validation_dsr["deflated_sharpe_ratio"] if validation_dsr else None,
            validation_trials=len(validation_trials) or None,
        )
        if not apply_promotions and decision == "promoted":
            # Research fan-out is never promotion-authorized, even if the
            # decision policy is changed or replaced in the future.
            decision = "needs_more_data"
            reason = "Research-only experiment; explicit promotion validation was not requested."
        if decision == "promoted":
            promoted_candidates.append((new_result["score"], new_parameters, proposal["experiment_name"], None))

        summary = {
            "symbol": symbol,
            "source": source,
            "old_backtest_id": baseline_backtest_id,
            "candidate_backtest_id": new_backtest.id,
            "old_score": old_result["score"],
            "new_score": new_result["score"],
            "delta_score": round(new_result["score"] - old_result["score"], 4),
            "old_metrics": _comparison_metrics(old_result),
            "new_metrics": _comparison_metrics(new_result),
            "run_key": {"parameter_hash": proposal["run_key"], "method": RUN_KEY_METHOD,
                        "last_bar": last_bar.isoformat() if last_bar is not None else None},
            "backtest_exits": {"baseline": _exits(config_for(current_parameters)),
                               "candidate": _exits(config_for(new_parameters)),
                               "market_gate_applied": market_prices is not None},
            "multiple_testing": {
                "in_sample": in_sample_dsr,
                "validation": validation_dsr,
                "minimum_validation_deflated_sharpe": MIN_VALIDATION_DEFLATED_SHARPE,
                "note": "Trials share one history; the best in-sample score is expected to be optimistic.",
            },
            "validation": ({
                "period_start": str(validation_prices.iloc[60]["date"]),
                "period_end": str(validation_prices.iloc[-1]["date"]),
                "old_score": validation_old["score"],
                "new_score": validation_new["score"],
                "score_delta": round(validation_new["score"] - validation_old["score"], 4),
                "old_rejected": validation_old["rejected"],
                "new_rejected": validation_new["rejected"],
            } if validation_prices is not None and validation_old is not None and validation_new is not None else {
                "status": "not_run",
                "reason": "Research-only experiment; no promotion validation was requested.",
            }),
            "reason": reason,
        }
        experiment = StrategyExperiment(
            strategy_id=strategy_id,
            experiment_name=proposal["experiment_name"],
            old_parameters=current_parameters,
            new_parameters=new_parameters,
            hypothesis=proposal["hypothesis"],
            backtest_result_id=new_backtest.id,
            paper_result_summary=summary,
            decision=decision,
        )
        experiments.append(experiment)
        audits.append({
            "event_type": "strategy_experiment",
            "entity_type": "strategy_experiment",
            "action": "run_parameter_comparison",
            "status": decision,
            "message": f"{proposal['experiment_name']}: {reason}",
            "payload": summary,
        })
        if decision == "promoted":
            promoted_candidates[-1] = promoted_candidates[-1][:3] + (experiment,)
    db.add_all(experiments)
    db.flush()
    experiment_ids = [experiment.id for experiment in experiments]
    promoted_candidates = [(*row[:3], row[3].id) for row in promoted_candidates]
    if audits:
        write_audit_logs(db, [audit | {"entity_id": experiment.id} for audit, experiment in zip(audits, experiments)])
    db.commit()

    applied_parameters: Optional[dict] = None
    promoted_candidate: Optional[dict] = None
    if apply_promotions and promoted_candidates and governed:
        score, parameters, experiment_name, experiment_id = sorted(
            promoted_candidates, reverse=True, key=lambda row: row[0])[0]
        promoted_candidate = {"score": score, "parameters": parameters, "experiment_name": experiment_name,
                              "experiment_id": experiment_id, "base_parameters": current_parameters}
    elif apply_promotions and promoted_candidates:
        _score, applied_parameters, experiment_name, _experiment_id = sorted(
            promoted_candidates, reverse=True, key=lambda row: row[0])[0]
        strategy = db.get(Strategy, strategy_id)
        # Onto the row, never in place of it: a key the candidate does not
        # carry (a gate, the exits, the symbol scope) stays as it was.
        applied_parameters = dict(strategy.parameters or {}) | dict(applied_parameters)
        strategy.parameters = applied_parameters
        strategy.updated_at = datetime.utcnow()
        write_audit_log(
            db,
            event_type="strategy_experiment",
            entity_type="strategy",
            entity_id=strategy.id,
            action="apply_promoted_parameters",
            status="applied",
            message=f"Applied {experiment_name} parameters to {strategy_name}.",
            payload={"old_parameters": current_parameters, "new_parameters": applied_parameters},
        )

    db.commit()
    return {
        "symbol": symbol,
        "strategy": strategy_slug,
        "source": source,
        "baseline_backtest_id": baseline_backtest_id,
        "baseline_score": old_result["score"],
        "applied_parameters": applied_parameters,
        "promoted_candidate": promoted_candidate,
        "governed": governed,
        "loss_focus": list(loss_focus) if loss_focus is not None else None,
        # The rows just stored, newest first (a search by symbol reads the
        # whole table, which grows by about 1,700 rows a day).
        "experiments": (
            db.query(StrategyExperiment).filter(StrategyExperiment.id.in_(experiment_ids))
            .order_by(StrategyExperiment.id.desc()).all()
        ) if experiment_ids else [],
    }


def list_strategy_experiments(
    db: Session,
    *,
    symbol: Optional[str] = None,
    strategy_slug: Optional[str] = None,
    limit: int = 50,
) -> list[StrategyExperiment]:
    query = db.query(StrategyExperiment).outerjoin(Strategy, StrategyExperiment.strategy_id == Strategy.id)
    if strategy_slug:
        query = query.filter(Strategy.strategy_type == strategy_slug)
    if symbol:
        query = query.filter(StrategyExperiment.paper_result_summary["symbol"].as_string() == symbol.strip().upper())
    return query.order_by(StrategyExperiment.created_at.desc(), StrategyExperiment.id.desc()).limit(min(limit, 200)).all()
