"""When can each learning question be answered?  (Learning > Scoreboard, read-only.)

Every learning part waits for a fixed amount of evidence, and for most of
them that takes months or years.  Without a date, "collecting" reads like a
failure.  One row per question: what is counted, how much there is, how much
it needs, and the month in which it has that much at the pace so far.

The date says when there is enough to judge.  It is not a promise of an
answer: with enough evidence the result can still be "no difference beyond
chance".  No rule, threshold or sample size lives here; each is read from the
part that owns it.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.services.decision_evidence import sequential_verdict
from app.services.exchange_sessions import is_nyse_session

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
UNDECIDED = "no difference beyond chance so far; judged again as more comes in"
MIN_COUNT = 3             # below this, or within MIN_DAYS of the start, a pace is a guess
MIN_DAYS = 14
OUT_OF_REACH_YEARS = 10
CANDIDATE_NAMES = {
    1: "Experiment 1: buy a fall of 5% in a week", 2: "Experiment 2: buy a fall of 8% in a week",
    3: "Experiment 3: weekly fall while the market is above its 50-day average",
    4: "Experiment 4: calm stock, short dip, fearful market", 5: "Experiment 5: four days down in a fearful market",
    6: "Experiment 6: close near the day's low in a fearful market",
}


def _day(value: Any) -> Optional[date]:
    if value is None or isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(NY).date()
    text = str(value)
    return date.fromisoformat(text) if len(text) == 10 else _day(datetime.fromisoformat(text))


def sessions_ahead(today: date, count: int) -> date:
    """The date of the ``count``-th exchange session after ``today``."""
    day = today
    while count > 0:
        day += timedelta(days=1)
        count -= is_nyse_session(day)
    return day


def row(part: str, question: str, *, have: float, needed: int, unit: str, since: Any, today: date,
        on: Optional[date] = None, latest: Optional[date] = None, answer: Optional[str] = None,
        note: Optional[str] = None) -> dict:
    """One line of the table.

    ``on``: a date the part's own calendar gives, instead of the pace so far.
    ``latest``: a date on which the part judges whatever it has by then.
    ``answer``: the part has judged, in its words.
    """
    start = _day(since)
    days = (today - start).days if start else 0
    state, when = "no_pace", None
    if answer:
        state = "answered"
    elif have >= needed:
        state = "enough"
    elif on is not None:
        state, when = "date", on
    elif not have:
        state = "nothing_yet"
    elif have >= MIN_COUNT and days >= MIN_DAYS:
        ahead = (needed - have) / have * days
        if ahead > OUT_OF_REACH_YEARS * 365:
            state = "out_of_reach"
        else:
            state, when = "date", today + timedelta(days=round(ahead))
    if latest is not None and state not in ("answered", "enough") and (when is None or latest < when):
        state, when = "date", latest
    return {"part": part, "question": question, "have": round(have, 1), "needed": needed, "unit": unit,
            "since": start.isoformat() if start else None, "state": state,
            "earliest": when.isoformat() if when else None, "answer": answer, "note": note}


def _judged(part: str, question: str, test: Mapping, *, have: float, answer: str, **options) -> dict:
    """A row whose part judges by the sequential test: an answer, or enough evidence without one."""
    made = row(part, question, have=have, answer=answer if test["verdict"] in ("adds_value", "loses_value") else None, **options)
    return made | {"note": UNDECIDED} if made["state"] == "enough" else made


def _experiments(db: Session, now: datetime, today: date) -> list[dict]:
    from app.services import forward_experiments as fe

    out = []
    closed = fe.closures(db)
    loader = fe._frame_cache(db, None)
    for registration in fe.registrations(db):
        number = int(registration["candidate"])
        closure = closed.get(str(registration["sweep_id"]))
        sample = fe.candidate_trades(db, registration, now=now, loader=loader, closure=closure)
        trades = sample["trades"]
        needed = int((registration.get("sample") or {}).get("verdict_sample") or fe.VERDICT_SAMPLE.get(number, 800))
        latest = None
        if number == 6 and trades:  # its terms: the sample, or two years after the first trade
            latest = date.fromisoformat(trades[0]["decision_date"]) + timedelta(days=365 * fe.CANDIDATE6_YEARS)
        out.append(row("Frozen experiments", CANDIDATE_NAMES.get(number, f"Experiment {number}"), have=len(trades),
                       needed=needed, unit="trades", since=registration.get("registered_at"), today=today, latest=latest,
                       answer=f"closed: {fe._kind_text(closure.get('reason_kind'))}" if closure else None))
    return out


def _restrictions(db: Session, now: datetime, today: date) -> list[dict]:
    from app.services import gate_cost as gc

    report = gc.latest_gate_costs(db) or {}
    first: dict[str, str] = {}
    for item in report.get("evidence_days") or []:
        for day in item["days"][:1]:
            first[item["gate"]] = min(day[0], first.get(item["gate"], day[0]))
    verdicts = {gc.COSTLY: "adds_value", gc.EARNING: "loses_value"}
    return [_judged("Entry restrictions", f"Does \"{item['gate'].replace('_', ' ')}\" cost more than it saves?",
                    {"verdict": verdicts.get(item["verdict"])}, have=float(item.get("days_worth") or 0),
                    needed=int(report["min_days"]), unit="separate days", since=first.get(item["gate"]), today=today,
                    answer=f"{item['verdict']}: {item['evidence']}")
            for item in report.get("gates") or []]


def _choices(db: Session, now: datetime, today: date) -> list[dict]:
    from app.services.decision_review import decision_review_view

    view = decision_review_view(db, now=now)
    readings = [("Did we buy the right stock?", view.get("selection")), ("Did we sell at the right moment?", view["timing"])]
    return [_judged("Trade review", question, reading["test"], have=float(reading["test"]["effective_sessions"]),
                    needed=int(reading["test"]["minimum_sessions"]), unit="separate days", since=reading["first_session"],
                    today=today, answer=reading["answer"])
            for question, reading in readings if reading]


def _shadow_book(db: Session, now: datetime, today: date) -> list[dict]:
    from app.services import research_shadow_book as book

    view = book.shadow_book_view(db, now=now)
    primary, learner = view["primary"], view["learner"]
    horizon = primary["horizon"]
    out = []
    if view["enabled"]:
        reading = next(item for item in view["evaluation"]["horizons"] if item["horizon"] == horizon)
        # One separate result every ``horizon`` sessions, and the last one is known only when it has run.
        out.append(_calendar_row("Research shadow book", "Do its picks beat the other stocks on its list?",
                                 reading["comparisons"].get(primary["comparison"]), view["sessions"]["first_forward"],
                                 today, horizon, 0))
    if learner["enabled"]:
        learned = learner["learned_from"]
        wait = max(learned["needed"] - learned["completed_sessions"], 0) if not learner["fits"] else 0
        note = None
        if wait:
            note = (f"Its first model needs {learned['needed']} finished sessions ({learned['completed_sessions']} so far): "
                    f"about {sessions_ahead(today, wait).strftime('%B %Y')}.")
        out.append(_calendar_row("Weekly learner", "Do the trained picks beat random ones?",
                                 learner["evaluation"]["comparisons"]["random"], learner["record"]["first_session"],
                                 today, learner["recipe"]["horizon"], wait) | {"note": note})
    return out


def _calendar_row(part: str, question: str, reading: Optional[Mapping], since: Any, today: date, horizon: int, wait: int) -> dict:
    test = reading["test"] if reading else sequential_verdict([])  # nothing scored yet
    have, needed = float(test["effective_count"]), int(test["minimum_trades"])
    ahead = wait + max(int(-(-(needed - have) // 1)), 0) * horizon + (horizon if not have else 0)
    answer = "yes, beyond chance" if test["verdict"] == "adds_value" else "no: they did worse, beyond chance"
    return _judged(part, question, test, have=have, needed=needed, unit="separate weeks" if horizon == 5 else "separate periods",
               since=since, today=today, on=sessions_ahead(today, ahead), answer=answer)


def _changes(db: Session, now: datetime, today: date) -> list[dict]:
    from app.services.learning_trace import learning_trace

    return [row("Adopted changes", f"{str(chain['strategy_type'] or 'all strategies').replace('_', ' ')}: {chain['change']['description'] or 'change'}",
                have=chain["forward"]["trades_after"], needed=chain["forward"]["trades_needed"], unit="trades",
                since=chain["change"]["adopted_at"], today=today)
            for chain in learning_trace(db)["chains"]
            if chain["outcome"] == "watching" and chain["change"] and chain["forward"] and chain["forward"]["trades_needed"]]


def _model(db: Session, now: datetime, today: date) -> list[dict]:
    from app.services.training_forecast import training_forecast

    lane = training_forecast(db, now=now).get("qualified")
    if not lane:
        return []
    runs = lane["runs"]
    when = today if lane["eligible_now"] else date.fromisoformat(runs[0]["run_session"]) if runs else None
    return [row("Price model", "When can the next model that may trade on paper be trained?", have=0, needed=1,
                unit="training run", since=None, today=today, on=when) | ({"state": "out_of_reach"} if when is None else {})]


PARTS: tuple[tuple[str, Callable], ...] = (
    ("Trade review", _choices), ("Entry restrictions", _restrictions), ("Research shadow book", _shadow_book),
    ("Adopted changes", _changes), ("Frozen experiments", _experiments), ("Price model", _model),
)


def learning_outlook(db: Session, *, now: Optional[datetime] = None) -> dict:
    """``GET /stock-paper/learning-outlook``.  A part that cannot be read is named; the others still show."""
    now = now or datetime.now(UTC)
    today = now.astimezone(NY).date()
    rows, unread = [], []
    for name, read in PARTS:
        try:
            rows += read(db, now, today)
        except Exception as error:
            db.rollback()
            unread.append({"part": name, "error": error.__class__.__name__})
    return {"generated_at": now.isoformat(), "rows": rows, "unread": unread, "paper_only": True}
