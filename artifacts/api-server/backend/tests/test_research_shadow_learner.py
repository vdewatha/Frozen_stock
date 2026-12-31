"""The shadow book's weekly learner: learns only from finished, unprotected results; freezes first; reaches nothing else."""
import ast
import inspect
import pathlib
import time
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
from app.models import (ResearchShadowCandidate, ResearchShadowFit, ResearchShadowPick, ResearchShadowSession,
                        StockDatasetSnapshot, StockHoldoutReservation)
from app.services import research_shadow_book as book
from app.services import research_shadow_learner as learner
from app.services.research_shadow_universe import BENCHMARK, BUILT_IN
from tests.test_research_shadow_book import DAYS, START, Market, after_close, counts, sessions_from

UTC = timezone.utc
STOCKS = [f"S{n:03d}" for n in range(100)]
BEGIN = date(2025, 6, 2)  # early enough that every made-up session has its later sessions in the test calendar


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(book, "read_memory", lambda: None)
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 10 ** 6)  # the test process is not a task process
    with Session(engine) as session:
        yield session
    engine.dispose()


def record(db, days, *, finished_by=None, edge=0.0, seed=1, stocks=STOCKS):
    """Book sessions with made-up features; ``edge`` ties the return to the one-week return."""
    rng = np.random.default_rng(seed)
    for day in days:
        later = [d for d in DAYS if d > day][:5]
        done = finished_by is None or later[-1] <= finished_by
        rows = []
        for symbol in stocks:
            features = {name: float(rng.normal()) for name in learner.FEATURES if name != "buy_signals"}
            net = float(edge * features["ret_5"] + rng.normal(0, 0.02))
            rows.append(ResearchShadowCandidate(
                session=day, symbol=symbol, eligible=True, close=50.0, score=0.5, rank=1, bucket=None, features=features,
                signals={}, buy_signals=int(rng.integers(0, 3)), pending=not done,
                outcomes={"5": {"exit": later[-1].isoformat(), "gross": net + .0025, "net": net, "worst": -.01, "spy": 0.004}} if done else {}))
        for row in rows[:10]:
            row.bucket = "top"
        db.add_all(rows)
        db.add(ResearchShadowSession(
            session=day, phase="forward", rank_version="rank-v1", frozen_at=after_close(day), prediction_sha256=book._digest(rows),
            candidates=len(rows), eligible=len(rows), conditions={},
            summary={"integrity": "ok", "horizons": {"5": {"top": 0.0, "all": 0.0}}} if done else {}))
    db.commit()


def finish(db, day, net):
    """The five-session results of ``day`` come in: ``net(symbol)`` for each stock."""
    leave = [d for d in DAYS if d > day][4]
    for row in db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == day)):
        value = net(row.symbol)
        row.outcomes = {"5": None if value is None else {"exit": leave.isoformat(), "gross": value, "net": value, "worst": 0., "spy": .004}}
        row.pending = False
    db.get(ResearchShadowSession, day).summary = {"integrity": "ok", "horizons": {"5": {"top": 0.0, "all": 0.0}}}
    db.commit()


def run(db, day):
    return learner.run_learner(db, day, after_close(day), book.Guard())


def reserve(db, symbols, first, last):
    db.execute(text("PRAGMA foreign_keys=OFF")) if db.bind.dialect.name == "sqlite" else None
    db.add(StockHoldoutReservation(universe_key="k", universe=symbols, horizon_days=5, snapshot_id=uuid4().hex,
                                   period_start=datetime(first.year, first.month, first.day, tzinfo=UTC),
                                   period_end=datetime(last.year, last.month, last.day, tzinfo=UTC)))
    db.commit()


def test_it_waits_for_sixty_finished_sessions_then_learns_a_planted_pattern(db):
    days = sessions_from(BEGIN, 67)
    record(db, days[:64], finished_by=days[63], edge=0.01)
    assert run(db, days[63]) == {"status": "completed", "fit": {"status": "waiting", "sessions": 59, "needed": 60},
                                 "picks": {"status": "waiting"}, "results": {"waiting": 0, "scored": 0, "integrity_failed": 0, "incomplete": 0}}
    finish(db, days[59], lambda symbol: 0.0)
    record(db, [days[64]], finished_by=days[63], seed=5)
    result = run(db, days[64])
    assert result["fit"]["status"] == "fitted" and result["fit"]["sessions"] == 60 and result["picks"] == {"status": "recorded", "stocks": 100, "top": 10}
    model = db.scalar(select(ResearchShadowFit))
    strongest = max(model.weights, key=lambda name: abs(model.weights[name]))
    assert strongest == "ret_5" and model.weights["ret_5"] > 5 * max(abs(v) for k, v in model.weights.items() if k != "ret_5")
    entry = db.scalar(select(ResearchShadowPick))
    feature = {r.symbol: r.features["ret_5"] for r in db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == days[64]))}
    top = [feature[s] for s, _, bucket in entry.picks if bucket == "top"]
    assert np.mean(top) > 1.2 and [bucket for *_, bucket in entry.picks].count("bottom") == 10  # it buys what it learned


def test_the_weights_match_a_separate_calculation(db):
    days = sessions_from(BEGIN, 66)
    record(db, days[:61], edge=0.01)
    assert run(db, days[65])["fit"]["status"] == "fitted"
    import pandas as pd
    left, right = np.zeros((8, 8)), np.zeros(8)
    for day in days[:61]:
        rows = db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == day)).all()
        frame = pd.DataFrame([{**r.features, "buy_signals": r.buy_signals, "net": r.outcomes["5"]["net"]} for r in rows])
        ranks = (frame.rank() - 0.5) / len(frame) - 0.5
        x = ranks[learner.FEATURES].to_numpy()
        left, right = left + x.T @ x / len(frame), right + x.T @ ranks["net"].to_numpy() / len(frame)
    expected = np.linalg.solve(left + 5 * np.eye(8), right)
    weights = db.scalar(select(ResearchShadowFit)).weights
    assert [weights[name] for name in learner.FEATURES] == pytest.approx(expected, abs=1e-7)


def test_it_refits_every_fifth_session_and_keeps_every_fit(db):
    days = sessions_from(BEGIN, 80)
    record(db, days, finished_by=days[79])
    states = []
    for day in days[65:77]:
        # What the database looked like that evening: later results were not in yet.
        for row in db.scalars(select(ResearchShadowSession).where(ResearchShadowSession.session >= days[days.index(day) - 4])):
            row.summary = {}
        db.commit()
        states.append(run(db, day)["fit"]["status"])
        for row in db.scalars(select(ResearchShadowSession)):
            row.summary = {"integrity": "ok", "horizons": {"5": {"top": 0.0, "all": 0.0}}}
        db.commit()
    assert states == ["fitted", *["current"] * 4, "fitted", *["current"] * 4, "fitted", "current"]
    fits = db.scalars(select(ResearchShadowFit).order_by(ResearchShadowFit.id)).all()
    assert [f.through_session for f in fits] == [days[65], days[70], days[75]] and [f.sessions for f in fits] == [61, 66, 71]


def test_a_result_from_after_the_fit_stops_the_fit(db):
    days = sessions_from(BEGIN, 70)
    record(db, days[:62])
    with pytest.raises(ValueError, match="after the fit"):
        learner.fit(db, days[62], after_close(days[62]), book.Guard())
    assert db.scalar(select(func.count()).select_from(ResearchShadowFit)) == 0


def test_a_stock_inside_a_reserved_holdout_is_never_learned_from(db):
    days = sessions_from(BEGIN, 80)
    record(db, days[:70])
    reserve(db, ["S001", "S002"], days[10], days[20])
    result = run(db, days[75])
    # Sessions 5 to 9 are left out too: their holding period runs into the reserved dates.
    assert result["fit"]["protected_rows_left_out"] == 2 * 16 and result["fit"]["stock_sessions"] == 7000 - 32
    first = db.scalar(select(ResearchShadowFit)).weights
    for symbol in ("S001", "S002"):  # whatever happened there cannot move the model
        for row in db.scalars(select(ResearchShadowCandidate).where(
                ResearchShadowCandidate.symbol == symbol, ResearchShadowCandidate.session.between(days[10], days[20]))):
            row.outcomes = {"5": {**row.outcomes["5"], "net": 9.0}}
    db.execute(text("DELETE FROM research_shadow_picks"))
    db.execute(text("DELETE FROM research_shadow_fits"))
    db.commit()
    run(db, days[75])
    assert db.scalar(select(ResearchShadowFit)).weights == first
    assert db.scalar(select(func.count()).select_from(StockHoldoutReservation)) == 1


def test_a_whole_list_under_protection_means_no_model(db):
    days = sessions_from(BEGIN, 80)
    record(db, days[:70])
    reserve(db, STOCKS, days[0], days[40])
    assert run(db, days[75])["fit"]["status"] == "waiting"
    assert db.scalar(select(func.count()).select_from(ResearchShadowFit)) == 0


def test_picks_are_frozen_before_the_open_once_and_never_filled_in_later(db):
    days = sessions_from(BEGIN, 72)
    record(db, days[:68], finished_by=days[66])
    run(db, days[67])
    entry = db.scalar(select(ResearchShadowPick))
    kept = (entry.prediction_sha256, entry.frozen_at, list(entry.picks))
    assert learner.pick(db, days[67], after_close(days[68])) == {"status": "already recorded"}
    record(db, [days[68]], finished_by=days[60], seed=9)
    opened = datetime(days[69].year, days[69].month, days[69].day, 9, 30, tzinfo=book.NY)
    assert learner.pick(db, days[68], opened)["status"] == "skipped"
    db.get(ResearchShadowSession, days[68]).phase = "historical"
    db.commit()
    assert learner.pick(db, days[68], after_close(days[68]))["status"] == "skipped"
    db.expire_all()
    entry = db.scalars(select(ResearchShadowPick)).one()
    assert (entry.prediction_sha256, entry.frozen_at, list(entry.picks)) == kept


def test_picks_are_compared_with_random_the_formula_signals_and_spy(db):
    days = sessions_from(BEGIN, 75)
    record(db, days[:68], finished_by=days[66])
    run(db, days[67])
    entry = db.scalar(select(ResearchShadowPick))
    order = [symbol for symbol, *_ in entry.picks]
    value = {symbol: (100 - place) / 10000 for place, symbol in enumerate(order)}  # the model was exactly right
    assert learner.score(db, book.Guard()) == {"waiting": 1, "scored": 0, "integrity_failed": 0, "incomplete": 0}
    finish(db, days[67], value.get)
    assert learner.score(db, book.Guard())["scored"] == 1
    done = db.scalar(select(ResearchShadowPick)).summary
    signalled = [r.symbol for r in db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == days[67])) if r.buy_signals]
    assert done["top"] == pytest.approx(np.mean([value[s] for s in order[:10]]), abs=1e-6) and done["beat_random"] == 1.0
    assert done["bottom"] == pytest.approx(np.mean([value[s] for s in order[-10:]]), abs=1e-6)
    assert done["all"] == pytest.approx(np.mean(list(value.values())), abs=1e-6)
    assert done["formula"] == pytest.approx(np.mean([value[s] for s in STOCKS[:10]]), abs=1e-6)
    assert done["signalled"] == pytest.approx(np.mean([value[s] for s in signalled]), abs=1e-6)
    assert done["spy"] == pytest.approx(0.004 - 0.0025) and (done["top_count"], done["scored"]) == (10, 100)
    assert learner.score(db, book.Guard())["waiting"] == 0  # scored once
    view = learner.learner_view(db, db.scalars(select(ResearchShadowSession)).all())
    table = view["evaluation"]["comparisons"]
    assert set(table) == {"random", "fixed_formula", "buy_signals", "spy"}
    assert [name for name, row in table.items() if row["role"] == "the test"] == ["random"] == [n for n, r in table.items() if "test" in r]
    assert table["random"]["test"]["verdict"] == "collecting" and table["random"]["gap_pct"] == pytest.approx(100 * (done["top"] - done["all"]), abs=1e-3)
    assert view["record"]["sessions"] == 1 and view["latest_picks"]["top"] == order[:10]


def ranked_once(db):
    """One ranked session whose results are still to come: its day and its picks, best first."""
    days = sessions_from(BEGIN, 75)
    record(db, days[:68], finished_by=days[66])
    run(db, days[67])
    return days[67], [symbol for symbol, *_ in db.scalar(select(ResearchShadowPick)).picks]


def test_a_session_with_one_of_ten_results_is_not_evidence(db):
    day, order = ranked_once(db)
    lost = set(order[1:10])
    finish(db, day, lambda symbol: None if symbol in lost else 0.05 if symbol == order[0] else 0.0)
    assert learner.score(db, book.Guard()) == {"waiting": 1, "scored": 0, "integrity_failed": 0, "incomplete": 1}
    done = db.scalar(select(ResearchShadowPick)).summary
    assert done["top"] is None and done["beat_random"] is None and (done["top_count"], done["top_picked"]) == (1, 10)
    view = learner.learner_view(db, db.scalars(select(ResearchShadowSession)).all())
    assert view["evaluation"]["sessions"] == view["evaluation"]["independent_sessions"] == 0
    assert view["record"]["incomplete"] == 1 and view["record"]["integrity_failed"] == 0
    assert view["evaluation"]["comparisons"]["random"]["gap_pct"] is None
    assert learner.score(db, book.Guard())["waiting"] == 0  # settled: those results will not come


@pytest.mark.parametrize("lost, counts_as_evidence", [
    (slice(0, 1), True),     # nine of the ten picks: enough
    (slice(0, 2), False),    # eight of the ten picks
    (slice(10, 20), True),   # every pick, ninety of the hundred stocks
    (slice(10, 21), False),  # every pick, but the list it is compared with has a hole
])
def test_nine_tenths_of_the_picks_and_of_the_list_must_have_a_result(db, lost, counts_as_evidence):
    day, order = ranked_once(db)
    gone = set(order[lost])
    finish(db, day, lambda symbol: None if symbol in gone else 0.01)
    assert learner.score(db, book.Guard())["scored"] == int(counts_as_evidence)
    view = learner.learner_view(db, db.scalars(select(ResearchShadowSession)).all())
    assert (view["evaluation"]["sessions"], view["record"]["incomplete"]) == ((1, 0) if counts_as_evidence else (0, 1))


def test_a_comparison_with_too_few_results_is_left_out_on_its_own(db):
    day, order = ranked_once(db)
    formula = {r.symbol for r in db.scalars(select(ResearchShadowCandidate).where(
        ResearchShadowCandidate.session == day, ResearchShadowCandidate.bucket == "top"))}
    gone = set(sorted(formula - set(order[:10]))[:2])
    finish(db, day, lambda symbol: None if symbol in gone else 0.01)
    assert learner.score(db, book.Guard())["scored"] == 1
    done = db.scalar(select(ResearchShadowPick)).summary
    assert done["formula"] is None and done["top"] == done["all"] == pytest.approx(0.01)


def missed(db, now):
    records = db.scalars(select(ResearchShadowSession).order_by(ResearchShadowSession.session)).all()
    return learner.learner_view(db, records, now=now)["record"]["missed"]


def test_three_missed_sessions_in_a_row_are_three_missed_sessions(db):
    days = sessions_from(BEGIN, 75)
    record(db, days[:68], finished_by=days[66])
    run(db, days[67])
    assert missed(db, after_close(days[67])) == 0
    # The server was down for three evenings: the book has no record of them either.
    before_open = datetime(days[71].year, days[71].month, days[71].day, 9, 29, tzinfo=book.NY)
    assert [missed(db, after_close(day)) for day in days[68:71]] == [0, 1, 2] and missed(db, before_open) == 2
    assert missed(db, before_open + timedelta(minutes=1)) == 3  # the open that closes the third one
    record(db, [days[71]], finished_by=days[60], seed=4)
    run(db, days[71])
    assert missed(db, after_close(days[71])) == 3  # still there once it ranks again


def test_sessions_the_book_recorded_but_the_learner_did_not_rank_are_missed(db):
    days = sessions_from(BEGIN, 75)
    record(db, days[:71], finished_by=days[66])
    run(db, days[67])
    assert missed(db, after_close(days[71])) == 3


def test_a_model_that_never_ranked_anything_still_reports_what_it_missed(db):
    days = sessions_from(BEGIN, 75)
    record(db, days[:68], finished_by=days[66])
    assert learner.fit(db, days[67], after_close(days[67]), book.Guard())["status"] == "fitted"
    assert missed(db, after_close(days[70])) == 3


def test_evenings_the_book_never_recorded_are_reported_while_it_is_still_collecting(db):
    days = sessions_from(BEGIN, 30)
    record(db, [*days[:10], *days[13:20]])
    records = db.scalars(select(ResearchShadowSession).order_by(ResearchShadowSession.session)).all()
    progress = learner.learner_view(db, records, now=after_close(days[19]))["learned_from"]
    assert (progress["completed_sessions"], progress["not_recorded"]) == (17, 3)
    assert learner.learner_view(db, records, now=after_close(days[22]))["learned_from"]["not_recorded"] == 5
    assert learner.learner_view(db, [], now=after_close(days[22]))["learned_from"]["not_recorded"] == 0


def test_missed_sessions_stop_counting_when_the_record_is_full(db, monkeypatch):
    days = sessions_from(BEGIN, 75)
    record(db, days[:70], finished_by=days[66])
    for day in (days[67], days[69]):
        run(db, day)
    monkeypatch.setitem(learner.RECIPE, "judged_sessions", 2)
    assert missed(db, after_close(days[74])) == 1


def test_a_random_pick_beats_half_of_random_picks():
    rng = np.random.default_rng(3)
    shares = []
    for n in range(300):
        nets = list(rng.normal(0, .03, 100))
        shares.append(learner._random_share(START + timedelta(days=n), nets, 10, float(np.mean(nets[:10]))))
    assert np.mean(shares) == pytest.approx(0.5, abs=0.05) and learner._random_share(START, [0.01] * 40, 4, 0.01) == 0.5


def test_altered_picks_or_an_altered_book_never_count(db):
    days = sessions_from(BEGIN, 75)
    record(db, days[:69], finished_by=days[66])
    run(db, days[67])
    run(db, days[68])
    first, second = db.scalars(select(ResearchShadowPick).order_by(ResearchShadowPick.session)).all()
    first.picks = [[first.picks[0][0], 9.9, "top"], *first.picks[1:]]
    db.commit()
    for day in (days[67], days[68]):
        finish(db, day, lambda symbol: 0.01)
    db.get(ResearchShadowSession, days[68]).summary = {"integrity": "failed", "horizons": {}}
    db.commit()
    assert learner.score(db, book.Guard()) == {"waiting": 2, "scored": 0, "integrity_failed": 2, "incomplete": 0}
    view = learner.learner_view(db, [])
    assert view["evaluation"]["sessions"] == 0 and view["record"]["integrity_failed"] == 2


def test_overlapping_sessions_are_one_piece_of_evidence_and_the_record_is_capped(db, monkeypatch):
    days = sessions_from(BEGIN, 90)
    db.add(ResearchShadowFit(id=1, recipe_version="learner-v1", recipe_sha256=learner.RECIPE_SHA256, fitted_at=after_close(days[0]),
                             through_session=days[0], first_session=days[0], last_session=days[0], sessions=60, stock_sessions=1,
                             protected_left_out=0, weights={}, data_sha256="x"))
    for index, day in enumerate(days):
        for recipe in (learner.RECIPE_SHA256, "another recipe"):
            gap = .001 if recipe == learner.RECIPE_SHA256 else .5
            db.add(ResearchShadowPick(recipe_sha256=recipe, session=day, fit_id=1, frozen_at=after_close(day), picks=[], prediction_sha256="d",
                                      summary={"integrity": "ok", "top": gap, "all": 0., "formula": 0., "signalled": None, "spy": 0., "bottom": 0., "beat_random": .5}))
    db.commit()
    view = learner.learner_view(db, [])
    assert view["evaluation"]["sessions"] == 90 and view["evaluation"]["independent_sessions"] == 18
    assert view["evaluation"]["comparisons"]["random"]["gap_pct"] == 0.1  # the other recipe is never mixed in
    assert view["evaluation"]["comparisons"]["buy_signals"]["gap_pct"] is None
    monkeypatch.setitem(learner.RECIPE, "judged_sessions", 40)
    assert learner.learner_view(db, [])["evaluation"]["sessions"] == 40


def test_the_recipe_is_pinned():
    """Changing a rule after the first fit needs a new version, so this must fail when one changes."""
    assert (learner.RECIPE["version"], learner.RECIPE_SHA256) == ("learner-v1", "ab4524b903b8dad9e24229253494d04922488541e0feae7a5676e52009bc73a9")


def test_it_runs_inside_the_evening_run_and_writes_only_its_own_tables(db, monkeypatch):
    monkeypatch.setattr(book, "fetch_daily_bars", Market([*BUILT_IN, BENCHMARK]))
    monkeypatch.setitem(learner.RECIPE, "minimum_sessions", 4)
    before, results = counts(db), []
    for day in sessions_from(START, 16):
        results.append(book.run_shadow_book(db, now=after_close(day)))
    assert all(r["status"] == "completed" and r["learner"]["status"] == "completed" for r in results)
    states = [r["learner"]["fit"]["status"] for r in results]
    # Session 4's five sessions end on session 9: from then on a model exists and every evening is ranked.
    assert states[:8] == ["waiting"] * 8 and states[8] == "fitted" and states.count("fitted") == 2
    assert [r["learner"]["picks"]["status"] for r in results] == ["waiting"] * 8 + ["recorded"] * 8
    assert sum(r["learner"]["results"]["scored"] for r in results) == 3
    assert counts(db) == before
    for entry in db.scalars(select(ResearchShadowPick).where(ResearchShadowPick.scored_at.is_not(None))):
        assert entry.summary["all"] == pytest.approx(db.get(ResearchShadowSession, entry.session).summary["horizons"]["5"]["all"], abs=1e-6)
        assert entry.summary["formula"] == pytest.approx(db.get(ResearchShadowSession, entry.session).summary["horizons"]["5"]["top"], abs=1e-6)
    view = book.shadow_book_view(db, now=after_close(sessions_from(START, 16)[-1]))["learner"]
    assert view["record"]["sessions"] == 8 and view["record"]["missed"] == 0 and view["fits"] == 2 and len(view["latest_picks"]["top"]) == 10


def test_a_failing_learner_leaves_the_book_intact_and_a_switch_turns_it_off(db, monkeypatch):
    monkeypatch.setattr(book, "fetch_daily_bars", Market([*BUILT_IN, BENCHMARK]))

    def broken(*args, **kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(learner, "fit", broken)
    result = book.run_shadow_book(db, now=after_close(START))
    assert result["status"] == "completed" and result["learner"] == {"status": "failed", "reason": "RuntimeError"}
    assert db.get(ResearchShadowSession, START).eligible == 100
    monkeypatch.setattr(settings, "research_shadow_learner_enabled", False)
    assert learner.run_learner(db, START, after_close(START), book.Guard()) == {"status": "disabled"}


def test_nothing_that_trades_or_qualifies_models_can_read_it():
    allowed = {"app.core.config", "app.models", "app.services.exchange_sessions", "app.services.research_shadow_book",
               "app.services.decision_evidence"}
    tree = ast.parse(inspect.getsource(learner))
    used = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("app.")}
    assert used <= allowed, used - allowed
    models = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "app.models" for alias in node.names}
    assert models == {"ResearchShadowCandidate", "ResearchShadowFit", "ResearchShadowPick", "ResearchShadowSession", "StockHoldoutReservation"}
    added = {node.func.id for call in ast.walk(tree) if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "add"
             for node in call.args if isinstance(node, ast.Call)}
    assert added <= {"ResearchShadowPick"}  # the fit is added by name; no reservation is ever created
    root = pathlib.Path(learner.__file__).resolve().parents[1]
    names = ("research_shadow_learner", "ResearchShadowFit", "ResearchShadowPick", "research_shadow_picks", "research_shadow_fits")
    readers = {str(path.relative_to(root)) for path in root.rglob("*.py") if any(name in path.read_text() for name in names)}
    assert readers == {"services/research_shadow_learner.py", "services/research_shadow_book.py", "models/models.py",
                       "models/__init__.py", "core/config.py"}


def test_two_years_of_five_hundred_stocks_fit_in_time_and_memory(db):
    import resource
    import sys
    stocks = [f"L{n:03d}" for n in range(500)]
    days = [d for d in DAYS][:480]
    rng = np.random.default_rng(0)
    for day in days[:470]:
        leave = DAYS[DAYS.index(day) + 5].isoformat()
        values = rng.normal(size=(500, 8))
        db.bulk_insert_mappings(ResearchShadowCandidate, [
            {"session": day, "symbol": s, "eligible": True, "features": {n: float(v[i]) for i, n in enumerate(learner.FEATURES[:-1])},
             "signals": {}, "buy_signals": 0, "pending": False, "outcomes": {"5": {"exit": leave, "net": float(v[7] / 50), "spy": 0.0}}}
            for s, v in zip(stocks, values)])
        db.add(ResearchShadowSession(session=day, phase="forward", rank_version="r", frozen_at=after_close(day), prediction_sha256="x",
                                     candidates=500, eligible=500, conditions={}, summary={"integrity": "ok", "horizons": {"5": {}}}))
    db.commit()
    db.expunge_all()
    peak = lambda: resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 ** 2 if sys.platform == "darwin" else 1024)
    before, started = peak(), time.monotonic()
    assert learner.fit(db, days[479], after_close(days[479]), book.Guard())["stock_sessions"] == 235_000
    seconds, growth = time.monotonic() - started, peak() - before
    print(f"\nload: 235,000 rows fitted in {seconds:.1f} s, memory growth {growth:.0f} MB")
    assert seconds < 60 and growth < 200


@pytest.mark.postgres
def test_the_learner_on_postgresql(monkeypatch):
    url = make_url(settings.database_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("Requires isolated PostgreSQL validation stack")
    schema = "learner_" + uuid4().hex
    owner = create_engine(url)
    with owner.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url.update_query_dict({"options": f"-csearch_path={schema}"}))
    monkeypatch.setattr(book, "read_memory", lambda: None)
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 10 ** 6)
    try:
        Base.metadata.create_all(engine)
        days = sessions_from(BEGIN, 75)
        with Session(engine) as db:
            record(db, days[:68], finished_by=days[67], edge=0.01)
            db.add(StockDatasetSnapshot(**{c.name: _filler(c) for c in StockDatasetSnapshot.__table__.columns
                                           if not c.nullable and c.name != "snapshot_id" and c.default is None and c.server_default is None},
                                        snapshot_id="s" * 32))
            db.flush()
            db.add(StockHoldoutReservation(universe_key="k", universe=["S001"], horizon_days=5, snapshot_id="s" * 32,
                                           period_start=datetime(days[10].year, days[10].month, days[10].day, tzinfo=UTC),
                                           period_end=datetime(days[20].year, days[20].month, days[20].day, tzinfo=UTC)))
            db.commit()
            result = run(db, days[67])
            assert result["fit"]["status"] == "fitted" and result["fit"]["protected_rows_left_out"] == 16
            assert result["picks"]["status"] == "recorded"
            for day in days[63:68]:
                finish(db, day, lambda symbol: 0.01)
            assert run(db, days[72])["results"]["scored"] == 1
            assert book.shadow_book_view(db)["learner"]["evaluation"]["sessions"] == 1
    finally:
        engine.dispose()
        with owner.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        owner.dispose()


def _filler(column):
    kind = column.type.python_type
    return {} if kind in (dict, list) else datetime(2026, 1, 1, tzinfo=UTC) if kind is datetime else date(2026, 1, 1) if kind is date \
        else "x" if kind is str else kind(1)
