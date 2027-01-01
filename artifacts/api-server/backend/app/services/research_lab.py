"""The overnight research cycle and the morning briefing it leaves behind.

After the close, on the research worker, one cycle reads what the day added and writes one row:

1. the hypothetical trades and predictions that matured (research shadow book);
2. how the strategies are behaving against their own past, and how far they duplicate each other;
3. every paper position after its entry;
4. the market against comparable past sessions, with the check of whether that comparison forecasts;
5. the account rebuilt from the broker's records, and what is still unresolved;
6. the experiments the experiment engine recorded and what the research memory now holds.

The briefing is that row, set against the previous one so that "what changed" is a subtraction and
not a recollection.

Contract.  The cycle writes to one table, ``research_lab_reports``, and nothing else.  It starts no
experiment of its own: experiments stay with the experiment engine, which registers each one before
it is run and passes it through admission.  It reaches no broker, places no order, changes no
strategy, holdout, model or setting, and promotes nothing.  It stops itself on the research shadow
book's memory and time limits, and a step that fails is recorded and skipped.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (ResearchLabReport, ResearchShadowCandidate, ResearchShadowRun, StockPaperAccount, StockPaperPosition,
                        StrategyExperiment)

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
VERSION = "lab-v1"
RECENT_LOSSES = 5
MAX_ATTEMPTS = 3
MANUAL_GAP = timedelta(minutes=10)      # between a cycle and a regeneration a person asks for                      # tries one session's cycle gets when a step fails or a limit stops it
WRITTEN = ("completed", "partial")    # a cycle that wrote a briefing: every step read, or some steps failed
HALT_WORDS = {"recovery": "recovery is not armed", "accounting_review": "an accounting review is required",
              "account": "the account is not reconciled", "account_reconciliation": "a reconciliation is required",
              "account_residual": "an unexplained cash difference is open"}
SCOPE = ("Written after the close by the overnight research cycle, from records the app already holds. Research only: "
         "it starts no experiment, places no order and changes no strategy. Each figure links to the screen it comes from.")
UNCERTAIN = (
    "Counts of hypothetical trades are not independent samples: stocks move together and holding periods overlap.",
    "Comparable past sessions describe the past; the walk-forward check on the screen says whether they forecast.",
    "Strategy comparisons use one common hypothetical trade, not each strategy's own exits.",
    "Positions followed after entry are the strategies' own trades: cost probes and the slow book (VOO, SGOV) are not counted.",
)


def _session(now: datetime) -> Any:
    from app.services.research_shadow_book import last_completed_session

    return last_completed_session(now)


def _step(name: str, work: Callable[[], dict], failures: list, guard) -> Optional[dict]:
    """One step of the cycle: its result, or None with the failure recorded.  A limit reached stops the cycle."""
    from app.services.research_shadow_book import Suspended

    try:
        guard.check()
        return work()
    except Suspended:
        raise
    except Exception as error:  # one failed reading must not cost the others
        failures.append({"step": name, "error": error.__class__.__name__})
        return None


def _evidence(db: Session) -> dict:
    total = db.execute(select(func.count()).select_from(ResearchShadowCandidate)).scalar() or 0
    waiting = db.execute(select(func.count()).select_from(ResearchShadowCandidate)
                         .where(ResearchShadowCandidate.pending.is_(True))).scalar() or 0
    eligible = db.execute(select(func.count()).select_from(ResearchShadowCandidate)
                          .where(ResearchShadowCandidate.eligible.is_(True))).scalar() or 0
    run = db.execute(select(ResearchShadowRun).order_by(ResearchShadowRun.id.desc()).limit(1)).scalar_one_or_none()
    return {"recorded": total, "eligible": eligible, "fully_scored": eligible - waiting, "waiting": waiting,
            "last_run": None if run is None else {"session": run.session.isoformat(), "status": run.status, "stage": run.stage}}


def _experiments(db: Session, since: datetime) -> dict:
    rows = db.execute(select(StrategyExperiment.experiment_name, StrategyExperiment.decision)
                      .where(StrategyExperiment.created_at >= since.replace(tzinfo=None))).all()
    decisions: dict[str, int] = {}
    from app.services.experiments import PASSING_DECISIONS

    for _name, decision in rows:
        decisions[decision or "undecided"] = decisions.get(decision or "undecided", 0) + 1
    total = db.execute(select(func.count()).select_from(StrategyExperiment)).scalar() or 0
    memory: dict[str, Any] = {"records": None}
    try:
        from app.services import research_memory

        entries = research_memory.load_register()["entries"]
        by_status: dict[str, int] = {}
        for entry in entries:
            by_status[entry.get("status", "unknown")] = by_status.get(entry.get("status", "unknown"), 0) + 1
        memory = {"records": len(entries), "by_status": by_status, "closed_families": len(research_memory.closed_families())}
    except Exception as error:  # the register is a file read: report, do not fail the step
        memory = {"records": None, "error": error.__class__.__name__}
    return {"since": since.isoformat(), "completed": len(rows), "decisions": decisions, "total": total,
            # The decisions that passed every gate, as the experiment runner names them. The count used to look
            # for "adopt", a word no decision in this table contains, so it was 0 whatever happened.
            "adopted": sum(count for decision, count in decisions.items() if decision.lower() in PASSING_DECISIONS),
            "names": [name for name, _ in rows][:10], "memory": memory}


def _account(db: Session) -> dict:
    account = db.execute(select(StockPaperAccount).where(StockPaperAccount.archived_at.is_(None))
                         .order_by(StockPaperAccount.id.desc()).limit(1)).scalar_one_or_none()
    if account is None:
        return {"present": False}
    held = sorted(((float(value), symbol) for value, symbol in db.execute(
        select(StockPaperPosition.market_value, StockPaperPosition.symbol)
        .where(StockPaperPosition.account_id == account.id, StockPaperPosition.quantity > 0)).all() if value is not None), reverse=True)
    values = [value for value, _ in held]
    invested = sum(values)
    # What stops trading, by the rule the trading cycle and the heartbeat apply: not by a past halt's date.
    from app.models import StockPaperRecoveryState
    from app.services.heartbeat import _halt_sources

    return {"present": True, "status": account.status, "halted": account.status == "halted", "halt_reason": account.halt_reason,
            "halt_sources": _halt_sources(db.get(StockPaperRecoveryState, 1), account),
            "reconciliation_required": bool(account.reconciliation_required), "positions": len(values),
            "largest_symbol": held[0][1] if held else None,
            "largest_share": round(values[0] / invested, 4) if invested > 0 else None,
            "invested_share": round(invested / float(account.equity), 4) if account.equity and float(account.equity) > 0 else None}


def _pct(value: Optional[float], digits: int = 1) -> str:
    return "n/a" if value is None else f"{value * 100:+.{digits}f}%"


def compose(detail: dict, previous: Optional[dict]) -> dict:
    """The briefing from one cycle's readings; ``previous`` is the last cycle's facts, for what changed."""
    market, strategies, positions = detail.get("market"), detail.get("strategies"), detail.get("positions")
    books, evidence, experiments, account = detail.get("accounts"), detail.get("evidence") or {}, detail.get("experiments") or {}, \
        detail.get("account") or {}
    before = previous or {}
    items: list[dict] = []
    sections: dict[str, list[str]] = {key: [] for key in ("changed", "learned", "wrong", "unusual", "investigate", "uncertain", "operations")}
    facts: dict[str, Any] = {}

    def item(key: str, label: str, value: str, state: str = "ok", detail_text: str = "", screen: str = "") -> None:
        items.append({"key": key, "label": label, "value": value, "state": state, "detail": detail_text, "screen": screen})

    # the market
    today = (market or {}).get("today") if market and market.get("status") == "ok" else None
    if today:
        numbers, scaled = today["numbers"], today["against_own_history"]
        rising = (numbers.get("trend") or 0) > 0
        mood = "elevated volatility" if (scaled.get("volatility") or 0) > 0.5 else "calm" if (scaled.get("volatility") or 0) < -0.5 else "usual volatility"
        item("regime", "Market regime", f"{'Rising' if rising else 'Falling'}, {mood}", "ok" if rising else "watch",
             f"SPY {_pct(numbers.get('trend'))} against its 200-day average", "research/similar-markets")
        breadth = numbers.get("breadth")
        facts["breadth"] = breadth
        if breadth is None:
            item("breadth", "Market breadth", "Not measured", "unknown", "", "research/similar-markets")
        else:
            earlier = before.get("breadth")
            move = None if earlier is None else breadth - earlier
            word = "Steady" if move is None or abs(move) < 0.05 else "Improving" if move > 0 else "Weakening"
            item("breadth", "Market breadth", word, "watch" if word == "Weakening" else "ok",
                 f"{breadth:.0%} of the list above its 50-day average", "research/similar-markets")
        nearest = (today["outlook"].get("20") or {}).get("nearest") or {}
        facts["episodes"] = nearest.get("separate_episodes")
        item("similar", "Similar historical periods", f"{nearest.get('separate_episodes', 0)} separate episodes", "ok",
             f"SPY's usual range over the next 20 sessions after them: {_pct(nearest.get('low'))} to {_pct(nearest.get('high'))}",
             "research/similar-markets")
        passed = [row for row in market["validation"] if row["verdict"] == "better than the plain average"]
        facts["similarity_passes"] = len(passed)
        sections["learned"].append("Comparable past sessions still do not forecast better than the plain average." if not passed else
                                   f"{len(passed)} similarity method(s) beat the plain average in the walk-forward check.")
    else:
        item("regime", "Market regime", "Not available", "unknown", (market or {}).get("status") or "the market step did not run",
             "research/similar-markets")
        item("breadth", "Market breadth", "Not available", "unknown", "", "research/similar-markets")
        item("similar", "Similar historical periods", "Not available", "unknown", "", "research/similar-markets")

    # the account
    if account.get("present"):
        share = account.get("largest_share")
        level = ("No positions" if not account.get("positions") else "Not measured" if share is None
                 else "High" if share >= 0.5 else "Moderate" if share >= 0.25 else "Low")
        item("concentration", "Portfolio concentration", level, "watch" if level == "High" else "ok",
             "" if share is None else f"largest holding{' ' + account['largest_symbol'] if account.get('largest_symbol') else ''} is {share:.0%} of what is invested, "
                                      f"across {account['positions']} positions", "portfolio/ledger")
        halted = account.get("halted") or account.get("status") in {"halted", "uninitialized"}
        blocks = [HALT_WORDS.get(source, source) for source in account.get("halt_sources") or []]
        if halted:
            item("readiness", "Trading readiness", "Halted", "problem", account.get("halt_reason") or f"account status: {account.get('status')}",
                 "risk/readiness")
            sections["operations"].append(f"The paper account is halted: {account.get('halt_reason') or account.get('status')}.")
        elif blocks:
            item("readiness", "Trading readiness", "Not ready", "problem", "; ".join(blocks), "risk/readiness")
            sections["operations"].append(f"Trading is held: {'; '.join(blocks)}.")
        else:
            item("readiness", "Trading readiness", "Ready", "ok", f"account status: {account.get('status')}", "risk/readiness")
    else:
        item("readiness", "Trading readiness", "No account", "unknown", "", "risk/readiness")

    # the strategies
    if strategies and strategies.get("status") == "ok":
        independent = strategies["independent"]
        facts["effective"], facts["groups"] = independent["effective"], independent["groups"]
        item("independent", "Independent strategy exposure",
             "Not measurable yet" if independent["effective"] is None else f"about {independent['effective']:.1f} of {independent['strategies_compared']} strategies",
             "watch" if independent["effective"] is not None and independent["strategies_compared"] >= 4
             and independent["effective"] < independent["strategies_compared"] / 2 else "ok",
             f"{independent['groups']} groups by behaviour", "research/independence")
        slipping = [row for row in strategies.get("contributions") or []
                    if (row.get("first_half_bps_a_day") or 0) > 0 and (row.get("second_half_bps_a_day") or 0) < 0]
        facts["deteriorating"] = len(slipping)
        item("deterioration", "Strategies showing deterioration", str(len(slipping)), "watch" if slipping else "ok",
             ", ".join(row["name"] for row in slipping[:4]), "research/independence")
        for row in slipping[:5]:
            sections["unusual"].append(f"{row['name']}: added {row['first_half_bps_a_day']:+.1f} bps a day to the equal mix in the earlier half "
                                       f"of the window and {row['second_half_bps_a_day']:+.1f} in the later half. A change of sign, not a tested break.")
        duplicates = strategies.get("duplicates") or []
        facts["duplicates"] = len(duplicates)
        if duplicates:
            sections["learned"].append(f"{len(duplicates)} pair(s) of strategies largely duplicate each other, e.g. {duplicates[0]['a']} and {duplicates[0]['b']}.")
        complements = strategies.get("complements") or []
        if complements:
            sections["investigate"].append(f"{complements[0]['a']} and {complements[0]['b']} rarely fire together and their results are unrelated.")
    else:
        item("independent", "Independent strategy exposure", "Not available", "unknown", "", "research/independence")
        item("deterioration", "Strategies showing deterioration", "Not available", "unknown", "", "research/independence")

    # what matured
    scored = evidence.get("fully_scored")
    facts["scored"], facts["recorded"] = scored, evidence.get("recorded")
    matured = None if scored is None else scored - (before.get("scored") or 0) if previous else scored
    item("matured", "Predictions matured overnight", "n/a" if matured is None else f"{matured:,}", "ok",
         f"{evidence.get('waiting', 0):,} hypothetical trades still waiting for their outcome", "research/shadow-book")
    completed = experiments.get("completed", 0)
    facts["experiments_total"] = experiments.get("total")
    item("experiments", "New research experiments completed", f"{completed:,} parameter trial{'' if completed == 1 else 's'}", "ok",
         ", ".join(f"{count:,} {decision}" for decision, count in (experiments.get("decisions") or {}).items()), "research/experiments")
    discoveries = (facts.get("similarity_passes") or 0) + (experiments.get("adopted") or 0)
    item("discoveries", "Statistically supported discoveries", str(discoveries), "ok",
         "experiments adopted by rule, plus similarity methods that beat the plain average", "research/register")
    memory = experiments.get("memory") or {}
    if memory.get("records"):
        sections["learned"].append(f"The research memory holds {memory['records']} records; {memory.get('closed_families', 0)} families are closed.")
    if completed:
        sections["learned"].append(f"The nightly parameter search recorded {completed:,} trial(s) since the last cycle: " +
                                   ", ".join(f"{count:,} {decision}" for decision, count in experiments["decisions"].items()) + ".")

    # the books
    if books and books.get("status") == "ok":
        unresolved = books["summary"]["unresolved"]
        facts["unresolved"] = unresolved
        item("accounting", "Unresolved accounting discrepancies", str(unresolved), "problem" if unresolved else "ok",
             f"first on {books['summary']['first_unresolved_date']}" if unresolved else f"{books['summary']['explained']} explained",
             "portfolio/rebuild")
        for entry in [d for d in books["discrepancies"] if d["status"] == "unresolved"][:3]:
            sections["investigate"].append(f"Accounting, from {entry['first_date'] or 'an unknown date'}: {entry['what']}")
    else:
        item("accounting", "Unresolved accounting discrepancies", "Not available", "unknown", "", "portfolio/rebuild")

    # positions after entry
    if positions and positions.get("status") == "ok":
        facts["closed"] = positions["counts"]["closed"]
        losses = [row for row in positions["positions"] if row["status"] == "closed" and row["path"] and row["path"]["result"] < 0][:RECENT_LOSSES]
        for row in losses:
            path = row["path"]
            why = (f"it was up {_pct(path['best'])} first and gave it back" if path["best"] >= 0.01
                   else f"it never rose more than {_pct(path['best'])}")
            sections["wrong"].append(f"{row['symbol']} ({row['strategy']}, closed {row['exit_session']}, {row['exit_reason'] or 'exit not recorded'}) "
                                     f"lost {_pct(-path['result']).lstrip('+')}; {why}.")
        strong = [rule for rule in positions["policies"] if rule["t"] is not None and rule["t"] >= 2]
        for rule in strong[:2]:
            sections["investigate"].append(f"Exit rule \"{rule['label']}\" did {_pct(rule['difference'], 2)} better than the real exits on "
                                           f"{rule['positions']} positions (t {rule['t']}); seven rules were compared, so treat it as a lead.")

    # data and operations
    problems = []
    if positions and positions.get("status") == "ok" and positions["counts"]["without_bars"]:
        problems.append(f"{positions['counts']['without_bars']} position(s) without stored daily bars")
    if books and books.get("status") == "ok" and books["period"]["activities_unread"]:
        problems.append(f"{books['period']['activities_unread']} broker activity record(s) unreadable")
    if market and market.get("numbers_left_out"):
        problems.append(f"{len(market['numbers_left_out'])} market number(s) without stored data")
    last_run = evidence.get("last_run")
    if last_run and last_run["status"] not in {"completed", "skipped", "disabled"}:
        problems.append(f"the shadow book run for {last_run['session']} ended {last_run['status']}")
    item("data", "Data integrity", "Healthy" if not problems else "Check", "ok" if not problems else "watch", "; ".join(problems), "system/health")
    sections["operations"].extend(f"Data: {problem}." for problem in problems)
    for failure in detail.get("failures") or []:
        sections["operations"].append(f"The cycle's {failure['step']} step failed ({failure['error']}) and was skipped.")

    # what changed since the last cycle
    if previous:
        def changed(key: str, label: str, form: Callable[[Any], str]) -> None:
            old, new = before.get(key), facts.get(key)
            if old is not None and new is not None and old != new:
                sections["changed"].append(f"{label}: {form(old)} → {form(new)}.")

        changed("effective", "Independent strategies", lambda v: f"{v:.1f}")
        changed("deteriorating", "Strategies showing deterioration", str)
        changed("duplicates", "Duplicate strategy pairs", str)
        changed("unresolved", "Unresolved accounting differences", str)
        changed("closed", "Closed paper positions", str)
        changed("episodes", "Similar historical episodes", str)
        changed("experiments_total", "Experiments on record", str)
        if matured:
            sections["changed"].append(f"{matured:,} more hypothetical trades have their full outcome.")
        if not sections["changed"]:
            sections["changed"].append("Nothing the cycle measures changed since the last one.")
    else:
        sections["changed"].append("This is the first cycle: there is nothing earlier to compare with.")
    sections["uncertain"].extend(UNCERTAIN)
    for key in ("learned", "wrong", "unusual", "investigate", "operations"):
        if not sections[key]:
            sections[key].append({"learned": "Nothing new was established.", "wrong": ("None of the strategies' closed positions on record lost money." if positions and positions.get("status") == "ok"
                                            else "The positions could not be read, so losses are not listed."),
                                  "unusual": "No strategy stands out against its own past.", "investigate": "Nothing stands out for a closer look.",
                                  "operations": "No operational problem found by the cycle."}[key])
    return {"version": VERSION, "items": items, "sections": sections, "facts": facts}


def regeneration_refusal(db: Session, *, now: Optional[datetime] = None) -> Optional[str]:
    """Why a person may not start the cycle right now, or None.

    The cycle reads the whole record (minutes on the hosted database), so it stays out of the regular session,
    and one run must finish before the next is asked for.
    """
    from app.services.exchange_sessions import session_bounds

    now = now or datetime.now(UTC)
    if not settings.research_lab_enabled:
        return "The overnight research cycle is switched off."
    bounds = session_bounds(now.astimezone(NY).date())
    if bounds and bounds[0] <= now < bounds[1]:
        return f"The cycle runs outside the regular session. It can be started after {bounds[1].astimezone(NY):%H:%M} ET."
    last = db.execute(select(ResearchLabReport).order_by(ResearchLabReport.session.desc()).limit(1)).scalar_one_or_none()
    tries = _attempts(last)
    if tries:
        at = datetime.fromisoformat(tries[-1]["at"])
        at = at if at.tzinfo else at.replace(tzinfo=UTC)
        if now - at < MANUAL_GAP:
            return f"A cycle ran {int((now - at).total_seconds() // 60)} minutes ago. Wait {int(MANUAL_GAP.total_seconds() // 60)} minutes between runs."
    return None


def run_cycle(db: Session, *, now: Optional[datetime] = None, requested_by: Optional[str] = None) -> dict:
    """One overnight cycle.  Writes one ``research_lab_reports`` row for the session and nothing else.

    ``requested_by`` names the person who asked for a regeneration: that run is made even when the session's
    report is complete or has used its automatic tries, and it is kept in the same list of attempts.
    """
    from app.services import (accounting_reconstruction, market_similarity, strategy_diversification, trade_lifecycle)
    from app.services.research_shadow_book import Guard, Suspended

    now = now or datetime.now(UTC)
    if not settings.research_lab_enabled:
        return {"status": "disabled"}
    session = _session(now)
    existing = db.execute(select(ResearchLabReport).where(ResearchLabReport.session == session)).scalar_one_or_none()
    attempts = _attempts(existing)
    if requested_by is None and existing is not None and _state(existing) == "completed":
        return {"status": "skipped", "session": session.isoformat(), "reason": "already written for this session"}
    if requested_by is None and sum(1 for attempt in attempts if attempt.get("by", "schedule") == "schedule") >= MAX_ATTEMPTS:
        return {"status": "skipped", "session": session.isoformat(),
                "reason": f"{_state(existing)} after {len(attempts)} attempts: not tried again for this session"}
    previous = db.execute(select(ResearchLabReport).where(ResearchLabReport.status.in_(WRITTEN), ResearchLabReport.session < session)
                          .order_by(ResearchLabReport.session.desc()).limit(1)).scalar_one_or_none()
    since = previous.finished_at if previous is not None and previous.finished_at else now - timedelta(days=1)
    since = since if since.tzinfo else since.replace(tzinfo=UTC)
    guard, failures, detail, status, stage = Guard(), [], {}, "completed", "start"
    # Finished days of signals, kept so that the next cycle reads only the days after them. A retry keeps the first try's.
    signal_days: list = list(((existing.detail or {}).get("signal_days") if existing is not None else None) or [])
    steps: list[tuple[str, Callable[[], dict]]] = [
        ("evidence", lambda: _evidence(db)), ("account", lambda: _account(db)),
        ("strategies", lambda: strategy_diversification.build_windows(db, now=now, keep=signal_days)),
        ("positions", lambda: trade_lifecycle.build(db, now=now)),
        ("market", lambda: market_similarity.build(db, now=now)),
        ("accounts", lambda: accounting_reconstruction.build(db, now=now)),
        ("experiments", lambda: _experiments(db, since)),
    ]
    try:
        for name, work in steps:
            stage = name
            detail[name] = _step(name, work, failures, guard)
            db.rollback()                     # a read step leaves no transaction open on the hosted database
    except Suspended as stop:
        status, detail["suspended"] = "suspended", str(stop)
    detail["failures"] = failures
    if failures and status == "completed":
        status = "partial"                # written, with readings missing: the session is tried again, up to MAX_ATTEMPTS
    # The strategy comparison is too slow for a page on the full record, so every window is kept for its screen.
    windows = detail.get("strategies") or {}
    detail["strategies"] = windows.get(str(strategy_diversification.DEFAULT_DAYS))
    try:
        views = {"strategy_diversification": json.loads(json.dumps(windows, default=float))} if windows else {}
    except (TypeError, ValueError):       # an unreadable number must not cost the briefing
        views = {}
    briefing = compose(detail, (previous.briefing or {}).get("facts") if previous is not None else None) if status in WRITTEN else None
    attempts = attempts + [{"at": now.isoformat(), "status": status, "failed": [failure["step"] for failure in failures],
                            "suspended": detail.get("suspended"), "seconds": guard.resources()["seconds"],
                            "by": requested_by or "schedule"}]
    kept = {"failures": failures, "suspended": detail.get("suspended"), "resources": guard.resources(),
            "steps": {name: ("ok" if detail.get(name) is not None else "missing") for name, _ in steps}, "views": views,
            "attempts": attempts, "signal_days": signal_days}
    row = existing or ResearchLabReport(session=session, started_at=now)
    if briefing is None and existing is not None and existing.briefing:
        # A retry stopped by a limit must not cost the briefing an earlier attempt wrote: only the attempt is added.
        row.detail = {**(existing.detail or {}), "attempts": attempts, "signal_days": signal_days}
    else:
        row.started_at, row.finished_at, row.status, row.stage, row.briefing, row.detail = now, datetime.now(UTC), status, stage, briefing, kept
    db.add(row)
    db.commit()
    return {"status": status, "session": session.isoformat(), "stage": stage, "failures": len(failures), "attempt": len(attempts),
            **guard.resources()}


def _state(row: ResearchLabReport) -> str:
    """The row's status.  Rows written before "partial" existed said "completed" with their failed steps listed."""
    return "partial" if row.status == "completed" and (row.detail or {}).get("failures") else row.status


def _attempts(row: Optional[ResearchLabReport]) -> list[dict]:
    """Every try at the row's session, oldest first.  A row from before attempts were kept counts as one."""
    if row is None:
        return []
    kept = list((row.detail or {}).get("attempts") or [])
    return kept or [{"at": row.started_at.isoformat(), "status": _state(row),
                     "failed": [failure["step"] for failure in (row.detail or {}).get("failures") or []],
                     "suspended": (row.detail or {}).get("suspended"), "seconds": ((row.detail or {}).get("resources") or {}).get("seconds")}]


def readiness_now(db: Session) -> dict:
    """Whether the paper account may trade at this moment; the briefing's own reading is from when it was written."""
    account = _account(db)
    base = {"checked_at": datetime.now(UTC).isoformat()}
    if not account["present"]:
        return {**base, "value": "No account", "tradable": False, "reason": None}
    if account["halted"]:
        return {**base, "value": "Halted", "tradable": False, "reason": account["halt_reason"]}
    blocks = "; ".join(HALT_WORDS.get(source, source) for source in account["halt_sources"])
    return {**base, "value": "Not ready" if blocks else "Ready", "tradable": not blocks, "reason": blocks or None}


def briefing_view(db: Session) -> dict:
    """``GET /stock-paper/morning-briefing``: the latest cycle that wrote a briefing, as written, and how the latest cycle went."""
    row = db.execute(select(ResearchLabReport).where(ResearchLabReport.status.in_(WRITTEN))
                     .order_by(ResearchLabReport.session.desc()).limit(1)).scalar_one_or_none()
    last = db.execute(select(ResearchLabReport).order_by(ResearchLabReport.session.desc()).limit(1)).scalar_one_or_none()
    base = {"scope": SCOPE, "research_only": True, "enabled": bool(settings.research_lab_enabled), "readiness_now": readiness_now(db),
            "last_cycle": None if last is None else {
                "session": last.session.isoformat(), "status": _state(last), "stage": last.stage,
                "reason": (last.detail or {}).get("suspended"),
                "failed_steps": [failure["step"] for failure in (last.detail or {}).get("failures") or []],
                "attempts": sum(1 for attempt in _attempts(last) if attempt.get("by", "schedule") == "schedule"),
                "max_attempts": MAX_ATTEMPTS, "attempt_log": _attempts(last)}}
    if row is None:
        return {**base, "status": "none yet", "items": [], "sections": {}}
    finished = row.finished_at if row.finished_at.tzinfo else row.finished_at.replace(tzinfo=UTC)
    age = (datetime.now(UTC) - finished).total_seconds() / 3600
    return {**base, "status": "ok", "session": row.session.isoformat(), "written_at": finished.isoformat(),
            "stale": bool(math.isfinite(age) and age > 96), "items": row.briefing["items"], "sections": row.briefing["sections"],
            "resources": (row.detail or {}).get("resources"), "steps": (row.detail or {}).get("steps")}
