"""After-close research shadow book: import, freeze, score, protect the server, touch nothing else."""
import ast
import inspect
import math
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import required_role
from app.db.base import Base
from app.models import ResearchShadowBar, ResearchShadowCandidate, ResearchShadowRun, ResearchShadowSession
from app.services import research_shadow_book as book
from app.services.exchange_sessions import is_nyse_session
from app.services.research_shadow_universe import BENCHMARK, BUILT_IN, SECTORS, universe

NY = ZoneInfo("America/New_York")
FIRST = date(2024, 5, 1)
DAYS = [FIRST + timedelta(days=i) for i in range(720) if is_nyse_session(FIRST + timedelta(days=i))]
START = date(2026, 1, 5)
RESEARCH_TABLES = {"research_shadow_bars", "research_shadow_candidates", "research_shadow_sessions", "research_shadow_runs",
                   "research_shadow_fits", "research_shadow_picks"}


def after_close(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 18, 30, tzinfo=NY)


def sessions_from(day: date, count: int) -> list[date]:
    return [d for d in DAYS if d >= day][:count]


class Market:
    """A deterministic market: one random walk a symbol, served the way the provider serves it."""

    def __init__(self, symbols):
        self.calls, self.fail, self.missing, self.scale, self.paths = [], set(), {}, {}, {}
        for index, symbol in enumerate(symbols):
            rng = np.random.default_rng(index + 7)
            close = (20 + 3 * (index % 40)) * np.exp(np.cumsum(rng.normal(0.0003, 0.012 + 0.0004 * (index % 30), len(DAYS))))
            self.paths[symbol] = close

    def __call__(self, symbols, start, end_at, *, client=None):
        self.calls.append((tuple(symbols), start))
        if self.fail & set(symbols):
            raise ConnectionError("provider unavailable")
        last, out = end_at.astimezone(NY).date(), {}
        for symbol in symbols:
            path, scale = self.paths[symbol], self.scale.get(symbol, 1.0)
            out[symbol] = [(day, c * .998 * scale, c * 1.012 * scale, c * .985 * scale, c * scale, 4_000_000.0)
                           for day, c in zip(DAYS, path)
                           if start <= day <= last and day not in self.missing.get(symbol, ())]
        return out


@pytest.fixture
def db(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    market = Market([*BUILT_IN, BENCHMARK])
    monkeypatch.setattr(book, "fetch_daily_bars", market)
    monkeypatch.setattr(book, "read_memory", lambda: None)
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 10 ** 6)  # the test process is not a task process
    with Session(engine) as session:
        session.market = market
        yield session
    engine.dispose()


def counts(db) -> dict:
    return {table: db.execute(text(f'SELECT count(*) FROM "{table}"')).scalar()
            for table in Base.metadata.tables if table not in RESEARCH_TABLES}


def test_first_run_imports_a_history_and_freezes_every_stock_of_the_list(db):
    before = counts(db)
    result = book.run_shadow_book(db, now=after_close(START))
    assert result["status"] == "completed" and result["session"] == START.isoformat()
    assert result["bars"]["first_import"] == 101 and result["bars"]["requests"] == 5  # 101 symbols, 25 a batch
    assert result["frozen"] == [{"session": START.isoformat(), "phase": "forward", "candidates": 100, "eligible": 100}]
    rows = db.scalars(select(ResearchShadowCandidate)).all()
    assert len(rows) == 100 and {row.symbol for row in rows} == set(BUILT_IN)
    assert sorted(row.rank for row in rows) == list(range(1, 101))
    assert sum(row.bucket == "top" for row in rows) == 10 and sum(row.bucket == "bottom" for row in rows) == 10
    best = min(rows, key=lambda row: row.rank)
    assert best.bucket == "top" and best.score == max(row.score for row in rows)
    assert set(best.signals) == set(book.STRATEGIES) and all(value[0] in {"BUY", "SELL", "HOLD"} for value in best.signals.values())
    assert {"ret_5", "momentum_126", "volatility_20", "dollar_volume_20", "ibs"} <= set(best.features)
    record = db.get(ResearchShadowSession, START)
    assert record.prediction_sha256 == book._digest(rows) and record.conditions["market"]["breadth_above_sma_50"] is not None
    assert all(row.outcomes == {} and row.entry_price is None and row.pending for row in rows)  # nothing known yet
    assert counts(db) == before  # no order, signal, price or any other row anywhere else


def test_the_list_spans_every_sector_and_is_capped_by_the_setting(monkeypatch):
    assert len(BUILT_IN) == len(set(BUILT_IN)) == 100 and len(SECTORS) == 11 and BENCHMARK not in BUILT_IN
    monkeypatch.setattr(settings, "research_shadow_extra_symbols", ["zzz", "AAPL", "bad symbol", "SPY"])
    monkeypatch.setattr(settings, "research_shadow_universe_size", 500)
    assert universe() == [*BUILT_IN, "ZZZ"]
    monkeypatch.setattr(settings, "research_shadow_universe_size", 40)
    assert universe() == list(BUILT_IN[:40])


def test_outcomes_are_net_of_costs_from_the_next_open_and_picks_never_change(db):
    days = sessions_from(START, 23)
    book.run_shadow_book(db, now=after_close(days[0]))
    frozen = {row.symbol: (row.rank, row.score, row.bucket, dict(row.signals))
              for row in db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == days[0]))}
    digest = db.get(ResearchShadowSession, days[0]).prediction_sha256
    for day in days[1:]:
        assert book.run_shadow_book(db, now=after_close(day))["status"] == "completed"
    db.expire_all()
    rows = db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.session == days[0])).all()
    assert {row.symbol: (row.rank, row.score, row.bucket, dict(row.signals)) for row in rows} == frozen
    assert db.get(ResearchShadowSession, days[0]).prediction_sha256 == digest == book._digest(rows)
    row = next(row for row in rows if row.symbol == "AAPL")
    assert not row.pending and set(row.outcomes) == {"1", "3", "5", "10", "20"} and row.entry_session == days[1]
    path = dict(zip(DAYS, db.market.paths["AAPL"]))
    spy = dict(zip(DAYS, db.market.paths[BENCHMARK]))
    entry = path[days[1]] * .998
    assert row.entry_price == pytest.approx(entry)
    for horizon in (1, 5, 20):
        out, leave = row.outcomes[str(horizon)], days[horizon]  # the entry session is the first held session
        assert out["exit"] == leave.isoformat()
        assert out["gross"] == pytest.approx(path[leave] / entry - 1, abs=1e-6)
        assert out["net"] == pytest.approx(out["gross"] - 0.0025, abs=1e-6)
        assert out["worst"] == pytest.approx(min(path[d] for d in days[1:horizon + 1]) * .985 / entry - 1, abs=1e-6)
        assert out["spy"] == pytest.approx(spy[leave] / (spy[days[1]] * .998) - 1, abs=1e-6)
    summary = db.get(ResearchShadowSession, days[0]).summary
    five = summary["horizons"]["5"]
    assert summary["integrity"] == "ok" and five["scored"] == 100 and five["top_count"] == 10
    assert five["all"] == pytest.approx(sum(r.outcomes["5"]["net"] for r in rows) / 100, abs=1e-6)
    assert five["top"] == pytest.approx(sum(r.outcomes["5"]["net"] for r in rows if r.bucket == "top") / 10, abs=1e-6)
    assert five["spy"] == pytest.approx(row.outcomes["5"]["spy"] - 0.0025, abs=1e-6)
    # The newest session has no outcome yet; one frozen twenty sessions ago has all five.
    assert db.get(ResearchShadowSession, days[-1]).summary == {}

    view = book.shadow_book_view(db, now=after_close(days[-1]))
    assert view["sessions"] == {"forward": 23, "historical": 0, "forward_scored": 22, "integrity_failed": 0,
                                "first_forward": days[0], "missed": 0}
    table = {row["horizon"]: row for row in view["evaluation"]["horizons"]}
    assert table[1]["sessions"] == 22 and table[20]["sessions"] == 3
    # Holding periods that overlap are one piece of evidence: 18 five-session results are 4 separate ones.
    assert table[5]["sessions"] == 18 and table[5]["independent_sessions"] == 4
    roles = {(h, name): c["role"] for h, r in table.items() for name, c in r["comparisons"].items()}
    assert [key for key, role in roles.items() if role == "the test"] == [(5, "top_vs_all")] and len(roles) == 15
    assert "test" in table[5]["comparisons"]["top_vs_all"] and "test" not in table[5]["comparisons"]["top_vs_spy"]
    assert table[5]["comparisons"]["top_vs_all"]["test"]["verdict"] == "collecting"
    assert view["coverage"]["symbols_with_bars"] == 100 and view["coverage"]["not_current_count"] == 0
    assert len(view["latest_picks"]["rows"]) == 20 and view["runs"][0]["status"] == "completed"


def results(lost=(), *, listed=100):
    """A ranked session whose results are all in, except the stocks in ``lost``: number 0 made 5%, the rest nothing."""
    rows = [ResearchShadowCandidate(symbol=f"S{n:03d}", eligible=True, signals={}, buy_signals=int(n in (3, 50)),
                                    bucket="top" if n < listed // 10 else "bottom" if n >= listed - listed // 10 else None,
                                    outcomes={"5": None if n in lost else {"net": .05 if n == 0 else 0., "worst": -.01, "spy": .004}})
            for n in range(listed)]
    return book._summarise(rows)["horizons"]["5"]


def test_one_result_out_of_ten_picks_is_not_a_scored_session():
    five = results(range(1, 10))
    assert (five["complete"], five["top"], five["top_worst"], five["top_count"]) == (False, None, None, 1)
    record = ResearchShadowSession(session=START, summary={"integrity": "ok", "horizons": {"5": five}})
    row = next(r for r in book._evaluation([record])["horizons"] if r["horizon"] == 5)
    assert (row["sessions"], row["incomplete_sessions"], row["comparisons"]) == (0, 1, {})


@pytest.mark.parametrize("lost, complete", [((), True), ([9], True), ([8, 9], False), (range(20, 30), True), (range(20, 31), False)])
def test_nine_tenths_of_the_picks_and_of_the_list_must_have_a_result(lost, complete):
    five = results(lost)
    assert five["complete"] is complete and (five["top"] is not None) is complete


def test_a_side_with_too_few_results_is_left_out_on_its_own():
    five = results([98, 99, 50])  # two of the bottom ten, one of the two stocks with a signal
    assert five["complete"] and five["top"] == .005 and five["bottom"] is None and five["signalled"] is None
    assert five["signalled_count"] == 1


def test_sessions_recorded_late_or_never_are_missed(db):
    days = sessions_from(START, 12)
    book.run_shadow_book(db, now=after_close(days[0]))
    missed = lambda day: book.shadow_book_view(db, now=after_close(day))["sessions"]["missed"]
    assert [missed(day) for day in days[:5]] == [0, 0, 1, 2, 3]
    book.run_shadow_book(db, now=after_close(days[4]))  # three sessions are filled in late, one is on time
    assert db.get(ResearchShadowSession, days[3]).phase == "historical" and missed(days[4]) == 3
    assert book.shadow_book_view(db, now=after_close(days[0]))["sessions"]["missed"] == 0


def test_later_runs_fetch_only_new_sessions_and_a_repeat_fetches_nothing(db):
    days = sessions_from(START, 2)
    book.run_shadow_book(db, now=after_close(days[0]))
    bars = db.scalar(select(func.count()).select_from(ResearchShadowBar))
    db.market.calls.clear()
    again = book.run_shadow_book(db, now=after_close(days[0]))
    assert again["status"] == "completed" and db.market.calls == [] and again["bars"]["already_current"] == 101
    assert again["frozen"] == []  # the session is frozen once
    second = book.run_shadow_book(db, now=after_close(days[1]))
    assert all(start == days[0] - timedelta(days=10) for _, start in db.market.calls)
    assert second["bars"]["bars_added"] == 101 == db.scalar(select(func.count()).select_from(ResearchShadowBar)) - bars


def test_a_stopped_import_resumes_from_its_last_batch(db, monkeypatch):
    checks = {"n": 0}

    def pressure(self):
        checks["n"] += 1
        if checks["n"] == 3:
            raise book.Suspended("server memory at 85%, limit 80%")

    monkeypatch.setattr(book.Guard, "check", pressure)
    stopped = book.run_shadow_book(db, now=after_close(START))
    assert stopped["status"] == "suspended" and stopped["stage"] == "bars" and "85%" in stopped["reason"]
    assert db.scalar(select(func.count(func.distinct(ResearchShadowBar.symbol)))) == 50  # two batches were kept
    assert db.scalar(select(func.count()).select_from(ResearchShadowSession)) == 0
    db.market.calls.clear()
    monkeypatch.setattr(book.Guard, "check", lambda self: None)
    done = book.run_shadow_book(db, now=after_close(START))
    assert done["status"] == "completed" and done["bars"]["already_current"] == 50 and len(db.market.calls) == 3
    assert db.get(ResearchShadowSession, START).eligible == 100
    assert [run.status for run in db.scalars(select(ResearchShadowRun).order_by(ResearchShadowRun.id))] == ["suspended", "completed"]


@pytest.mark.parametrize("reading,rss,expected", [
    ({"used_fraction": 0.86}, 100.0, "server memory at 86%"),
    ({"used_fraction": 0.50}, 900.0, "run memory at 900 MB"),
    (None, 100.0, None),
])
def test_the_guard_stops_on_server_or_run_memory(monkeypatch, reading, rss, expected):
    monkeypatch.setattr(book, "read_memory", lambda: reading)
    monkeypatch.setattr(book, "_rss_mb", lambda: rss)
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 700)
    guard = book.Guard()
    if expected is None:
        guard.check()
    else:
        with pytest.raises(book.Suspended, match=expected):
            guard.check()


def test_rejected_stocks_are_recorded_with_the_reason(db):
    market = db.market
    market.paths["AAL"] = market.paths["AAL"] / market.paths["AAL"][-1] * 2.0          # a $2 stock
    market.missing["RIG"] = {START}                                                          # no bar today
    market.missing["CLF"] = set(DAYS[:-150])                                                 # listed five months ago
    market.missing["PINS"] = set(sessions_from(START - timedelta(days=90), 6))               # a week of holes
    market.fail = {"JPM"}                                                                    # its batch of 25 never arrives
    result = book.run_shadow_book(db, now=after_close(START))
    assert result["status"] == "completed" and result["bars"]["errors"] == [{"symbols": 25, "error": "ConnectionError"}]
    reason = {row.symbol: row.reject_reason for row in db.scalars(select(ResearchShadowCandidate))}
    assert reason["RIG"] == reason["JPM"] == "no bar for the session"
    assert sum(why == "no bar for the session" for why in reason.values()) == 26
    assert reason["CLF"] == "under a year of history" and reason["PINS"] == "gaps in the last year"
    assert reason["AAL"].startswith("price under")
    lost = [symbol for symbol, why in reason.items() if why]
    record = db.get(ResearchShadowSession, START)
    assert record.candidates == 100 and record.eligible == 100 - len(lost)
    assert sum(record.conditions["rejections"].values()) == len(lost)
    rejected = db.scalars(select(ResearchShadowCandidate).where(ResearchShadowCandidate.eligible.is_(False))).all()
    assert all(row.rank is None and row.bucket is None and not row.pending for row in rejected)
    coverage = book.shadow_book_view(db)["coverage"]
    behind = sorted(s for s in lost if reason[s] == "no bar for the session")
    assert coverage["not_current_count"] == 26 and coverage["not_current"] == behind[:25]
    assert coverage["symbols_with_bars"] == 75


def test_a_split_restates_the_stored_history(db):
    days = sessions_from(START, 2)
    book.run_shadow_book(db, now=after_close(days[0]))
    db.market.scale["NVDA"] = 0.1  # ten-for-one: every adjusted price of the past changes
    result = book.run_shadow_book(db, now=after_close(days[1]))
    assert result["bars"]["restated"] == 1
    stored = dict(db.execute(select(ResearchShadowBar.session, ResearchShadowBar.close).where(ResearchShadowBar.symbol == "NVDA")).all())
    path = dict(zip(DAYS, db.market.paths["NVDA"]))
    assert len(stored) > 380 and all(close == pytest.approx(path[day] * 0.1) for day, close in stored.items())


def test_a_session_recorded_late_or_altered_never_counts_as_evidence(db):
    days = sessions_from(START, 9)
    late = datetime(days[1].year, days[1].month, days[1].day, 9, 45, tzinfo=NY)  # the next session is already open
    assert book.last_completed_session(late) == days[0]
    assert book.run_shadow_book(db, now=late)["frozen"][0]["phase"] == "historical"
    for day in days[1:]:
        book.run_shadow_book(db, now=after_close(day))
    cheat = db.scalars(select(ResearchShadowCandidate).where(
        ResearchShadowCandidate.session == days[1], ResearchShadowCandidate.bucket.is_(None))).first()
    cheat.bucket, cheat.pending = "top", True
    cheat.outcomes = {key: value for key, value in cheat.outcomes.items() if key != "5"}
    db.commit()
    book.run_shadow_book(db, now=after_close(days[8]))
    assert db.get(ResearchShadowSession, days[1]).summary == {"integrity": "failed", "horizons": {}}
    view = book.shadow_book_view(db)
    assert view["sessions"]["historical"] == 1 and view["sessions"]["integrity_failed"] == 1
    one = next(row for row in view["evaluation"]["horizons"] if row["horizon"] == 1)
    assert one["sessions"] == 6  # eight sessions have a one-session result: one is historical, one failed integrity
    assert next(r for r in view["historical_evaluation"]["horizons"] if r["horizon"] == 1)["sessions"] == 1


def test_missed_days_are_caught_up_but_kept_apart(db):
    days = sessions_from(START, 4)
    book.run_shadow_book(db, now=after_close(days[0]))
    result = book.run_shadow_book(db, now=after_close(days[3]))  # two evenings were missed
    assert [(f["session"], f["phase"]) for f in result["frozen"]] == [
        (days[1].isoformat(), "historical"), (days[2].isoformat(), "historical"), (days[3].isoformat(), "forward")]


def test_no_credentials_or_a_switch_off_does_nothing(db, monkeypatch):
    from app.services.alpaca_research_data import ResearchCredentialsMissing

    def no_key(*args, **kwargs):
        raise ResearchCredentialsMissing("none")

    monkeypatch.setattr(book, "fetch_daily_bars", no_key)
    result = book.run_shadow_book(db, now=after_close(START))
    assert (result["status"], result["reason"]) == ("skipped", "no market-data credentials")
    monkeypatch.setattr(settings, "research_shadow_enabled", False)
    assert book.run_shadow_book(db, now=after_close(START)) == {"status": "disabled"}
    assert db.scalar(select(func.count()).select_from(ResearchShadowRun)) == 1


def test_the_book_cannot_reach_trading_or_training_code():
    forbidden = ("paper_execution", "paper_trading", "stock_paper", "broker", "stock_training", "stock_dataset",
                 "stock_learning", "prediction_store", "market_data", "strategy_execution", "risk")
    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(book))):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    own = {name.rsplit(".", 1)[-1] for name in imported if name.startswith("app.")}
    assert not [name for name in own if any(name.startswith(word) for word in forbidden)], own
    source = inspect.getsource(book)
    assert "MarketPrice" not in source and "StrategySignal" not in source and "Holdout" not in source


def test_wiring_is_research_worker_after_the_close_and_read_only():
    from app.tasks.celery_app import celery_app

    assert celery_app.conf.task_routes["app.tasks.jobs.research_shadow_book_job"] == {"queue": "learning"}
    entry = celery_app.conf.beat_schedule["research-shadow-book"]
    assert entry["task"] == "app.tasks.jobs.research_shadow_book_job"
    assert (entry["schedule"].hour, entry["schedule"].minute) == ({18}, {20})
    assert entry["schedule"].day_of_week == {1, 2, 3, 4, 5}
    assert required_role("GET", "/stock-paper/research-shadow") == "viewer"


def test_five_hundred_stocks_stay_inside_the_time_and_memory_limits(monkeypatch):
    """Load run: first import, then three evenings, on five times the starting list."""
    extra = [f"X{n:03d}" for n in range(400)]
    monkeypatch.setattr(settings, "research_shadow_extra_symbols", extra)
    monkeypatch.setattr(settings, "research_shadow_universe_size", 500)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(book, "fetch_daily_bars", Market([*BUILT_IN, *extra, BENCHMARK]))
    monkeypatch.setattr(book, "read_memory", lambda: None)
    monkeypatch.setattr(settings, "research_shadow_max_rss_mb", 10 ** 6)  # the test process is not a task process
    days, timings = sessions_from(START, 4), []
    with Session(engine) as db:
        for day in days:
            started = time.monotonic()
            result = book.run_shadow_book(db, now=after_close(day))
            timings.append(round(time.monotonic() - started, 1))
            assert result["status"] == "completed", result
        assert db.get(ResearchShadowSession, days[-1]).candidates == 500
        growth = max(run.detail["resources"]["rss_growth_mb"] for run in db.scalars(select(ResearchShadowRun)))
        bars = db.scalar(select(func.count()).select_from(ResearchShadowBar))
    engine.dispose()
    print(f"\nload: 500 stocks, {bars} bars, first run {timings[0]} s, evenings {timings[1:]} s, memory growth {growth} MB")
    assert bars > 190_000 and timings[0] < 240 and max(timings[1:]) < 90 and growth < 500


class Pages:
    def __init__(self, pages):
        self.pages, self.requests = list(pages), []

    def get(self, path, data=None):
        self.requests.append((path, dict(data)))
        return self.pages.pop(0)


def test_the_fetch_asks_for_adjusted_daily_bars_and_follows_pages():
    bar = lambda day, close: {"t": f"{day}T05:00:00Z", "o": close - 1, "h": close + 1, "l": close - 2, "c": close, "v": 1000}
    client = Pages([
        {"bars": {"AAPL": [bar("2026-01-02", 200), bar("2026-01-05", 201)]}, "next_page_token": "p2"},
        {"bars": {"MSFT": [bar("2026-01-05", 400)]}, "next_page_token": None},
    ])
    out = book.fetch_daily_bars(["AAPL", "MSFT"], date(2026, 1, 1), after_close(START), client=client)
    assert out == {"AAPL": [(date(2026, 1, 2), 199.0, 201.0, 198.0, 200.0, 1000.0), (date(2026, 1, 5), 200.0, 202.0, 199.0, 201.0, 1000.0)],
                   "MSFT": [(date(2026, 1, 5), 399.0, 401.0, 398.0, 400.0, 1000.0)]}
    first, second = (fields for _, fields in client.requests)
    plain = lambda value: str(getattr(value, "value", value))
    assert (plain(first["timeframe"]), plain(first["adjustment"]), plain(first["feed"])) == ("1Day", "all", "sip")
    assert first["symbols"] == "AAPL,MSFT"
    assert "page_token" not in first and second["page_token"] == "p2"
    assert all(path == "/stocks/bars" for path, _ in client.requests)


@pytest.mark.parametrize("payload", [
    {"bars": {"TSLA": []}, "next_page_token": None},                                               # a symbol nobody asked for
    {"bars": {"AAPL": [{"t": "2026-01-05T05:00:00Z", "o": 0, "h": 1, "l": 1, "c": 1, "v": 1}]}},   # a zero price
    {"bars": {"AAPL": []}, "next_page_token": ""},                                                 # a broken page token
    {"error": "nope"},
])
def test_the_fetch_refuses_a_response_it_cannot_trust(payload):
    with pytest.raises(ValueError):
        book.fetch_daily_bars(["AAPL"], date(2026, 1, 1), after_close(START), client=Pages([payload]))
