"""A repair slice of a finished session that the provider already answered is not asked for again.

On 2026-12-21, 11 of 48 symbols had minutes the IEX feed cannot fill (runs
without a trade too long to mark as no-trade). Every closed-hours import
fetched and stored the same slice for each of them again and got the same
answer: about 17 s of each 26 s run, some 220 runs a night. These tests pin
that an answered slice is skipped until the next open, that the symbol's
other gaps are still tried once, and that the missing minutes are reported
exactly as before. While the market is open the same holds for the previous
session's slices (they took the whole 8 s repair allowance of every run);
today's gaps are asked for every minute.
"""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.base import Base
import app.models.stock_paper  # noqa: F401
from app.services import intraday_data

UTC = timezone.utc
MINUTE = timedelta(minutes=1)
THURSDAY_OPEN = datetime(2026, 9, 10, 13, 30, tzinfo=UTC)
FRIDAY_OPEN = datetime(2026, 9, 11, 13, 30, tzinfo=UTC)
FRIDAY_CLOSE = datetime(2026, 9, 11, 20, 0, tzinfo=UTC)
# From fifteen minutes after the close a gap's answer is final (``_quiet_runs_judged``).
AFTER_CLOSE = datetime(2026, 9, 11, 20, 16, 30, tzinfo=UTC)
JUST_CLOSED = datetime(2026, 9, 11, 20, 3, 30, tzinfo=UTC)
MONDAY_BEFORE_OPEN = datetime(2026, 9, 14, 13, 0, 30, tzinfo=UTC)
MONDAY_IN_SESSION = datetime(2026, 9, 14, 15, 0, 30, tzinfo=UTC)
# Two forty-minute runs on Friday with no print on the feed: too long to mark as no-trade.
GAPS = ((datetime(2026, 9, 11, 15, 0, tzinfo=UTC), datetime(2026, 9, 11, 15, 40, tzinfo=UTC)),
        (datetime(2026, 9, 11, 17, 0, tzinfo=UTC), datetime(2026, 9, 11, 17, 40, tzinfo=UTC)))
MONDAY_GAP = (datetime(2026, 9, 14, 13, 35, tzinfo=UTC), datetime(2026, 9, 14, 13, 55, tzinfo=UTC))
SYMBOLS = ["FULL", "GAPPY", "TODAY"]


def bar(opened_at: datetime) -> dict:
    return {"t": opened_at.isoformat().replace("+00:00", "Z"), "o": 100, "h": 101, "l": 99, "c": 100.5, "v": 300}


def window(symbol, start, end):
    rows, cursor = [], start
    while cursor < end:
        gaps = {"GAPPY": GAPS, "TODAY": (MONDAY_GAP,)}.get(symbol, ())
        if not any(gap_start <= cursor < gap_end for gap_start, gap_end in gaps):
            rows.append(bar(cursor))
        cursor += MINUTE
    return rows


@pytest.fixture()
def feed(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    asked: list[tuple[str, datetime, datetime]] = []

    def single(symbol, start, end):
        asked.append((symbol, start, end))
        return window(symbol, start, end), 0, False

    intraday_data._FUTILE_REPAIR_WINDOWS.clear()
    monkeypatch.setattr(settings, "paper_execution_symbols", SYMBOLS)
    with ExitStack() as stack:
        for target, name, value in ((settings, "active_market_data_provider", "alpaca_iex"),
                                    (intraday_data, "MARKET_DATA_PROVIDER", "alpaca_iex"),
                                    (intraday_data, "MARKET_DATA_FEED_CLASS", "iex"),
                                    (settings, "paper_hedge_symbols", [])):
            stack.enter_context(patch.object(target, name, value))
        stack.enter_context(patch.object(
            intraday_data, "_fetch_bars_multi",
            side_effect=lambda symbols, start, end: {s: (window(s, start, end), 0, False) for s in symbols}))
        stack.enter_context(patch.object(intraday_data, "_fetch_bars", side_effect=single))
        with Session(engine) as db:
            for symbol in SYMBOLS:  # Thursday is complete: only Friday needs repair
                intraday_data.upsert_intraday_bars(
                    db, symbol, window(symbol, THURSDAY_OPEN, THURSDAY_OPEN + 390 * MINUTE),
                    ingested_at=FRIDAY_OPEN - MINUTE, verify_entitlement=True)
        yield engine, asked
    intraday_data._FUTILE_REPAIR_WINDOWS.clear()
    engine.dispose()


def _runs(engine, asked, start, count, **kwargs):
    """``count`` imports a minute apart; the per-symbol requests each made and the last result."""
    per_run, result = [], None
    for step in range(count):
        before = len(asked)
        with Session(engine) as db:
            result = intraday_data.ingest_intraday(db, SYMBOLS, now=start + step * MINUTE, **kwargs)
        per_run.append(asked[before:])
    return per_run, result


def test_just_after_the_close_a_gap_is_kept_open_until_it_can_be_judged(feed, monkeypatch):
    engine, asked = feed
    per_run, _ = _runs(engine, asked, JUST_CLOSED, 11, skip_answered_repairs=True)
    assert all(per_run), "every run before 20:15 still asks for a gap"
    # With the check for long quiet runs off there is nothing to wait for.
    intraday_data._FUTILE_REPAIR_WINDOWS.clear()
    monkeypatch.setattr(settings, "intraday_no_trade_min_live_symbols", 0)
    per_run, _ = _runs(engine, asked, JUST_CLOSED, 11, skip_answered_repairs=True)
    assert not any(per_run[-5:]), per_run


def test_an_answered_slice_is_not_asked_for_again_while_the_market_is_closed(feed):
    engine, asked = feed
    per_run, result = _runs(engine, asked, AFTER_CLOSE, 30, skip_answered_repairs=True)
    assert all(not requests for requests in per_run[-10:]), per_run[-10:]
    # Both gaps were reached, and each gap's slice was asked for at most twice:
    # once when it still brought new bars, once when it brought nothing.
    gap_slices = [slice_ for slice_ in asked if slice_[0] == "GAPPY" and any(slice_[1] == gap[0] for gap in GAPS)]
    assert {slice_[1] for slice_ in gap_slices} == {gap[0] for gap in GAPS}
    assert all(gap_slices.count(slice_) <= 2 for slice_ in gap_slices), gap_slices
    # What is reported does not change: the gap minutes are still missing.
    by_symbol = {row["symbol"]: row for row in result["results"]}
    assert by_symbol["FULL"]["status"] == "complete"
    assert by_symbol["GAPPY"]["status"] == "incomplete"
    assert len(by_symbol["GAPPY"]["missing_intervals"]) == 80
    assert by_symbol["GAPPY"]["missing_intervals"][0] == GAPS[0][0].isoformat()
    assert by_symbol["GAPPY"]["rows_imported"] == 60  # the final hour is still re-read for every symbol


def test_cached_gap_does_not_starve_prior_session_after_timeout(feed, monkeypatch):
    from app.models import IntradayBar

    engine, asked = feed
    monkeypatch.setattr(settings, "intraday_backfill_chunks_per_cycle", 8)
    _runs(engine, asked, AFTER_CLOSE, 6, skip_answered_repairs=True)
    with Session(engine) as db:
        db.query(IntradayBar).filter(
            IntradayBar.symbol == "GAPPY", IntradayBar.opened_at < THURSDAY_OPEN + 60 * MINUTE
        ).delete()
        db.commit()
    with patch.object(intraday_data, "_fetch_bars", side_effect=TimeoutError):
        _runs(engine, asked, AFTER_CLOSE + 7 * MINUTE, 1, skip_answered_repairs=True)
    requests, result = _runs(engine, asked, AFTER_CLOSE + 8 * MINUTE, 1, skip_answered_repairs=True)
    assert requests[0] == [("GAPPY", THURSDAY_OPEN, THURSDAY_OPEN + 60 * MINUTE)]
    assert len(result["results"][1]["missing_intervals"]) == 80


def test_without_the_option_every_run_still_asks(feed):
    engine, asked = feed
    per_run, result = _runs(engine, asked, AFTER_CLOSE, 30)
    assert all(requests for requests in per_run[-10:])
    assert not intraday_data._FUTILE_REPAIR_WINDOWS
    # It also never gets past the first gap: the same slice is asked for every
    # run, so the three hours after it that the feed does have stay missing.
    assert {request[1] for requests in per_run[-10:] for request in requests} == {GAPS[0][0]}
    assert len({row["symbol"]: row for row in result["results"]}["GAPPY"]["missing_intervals"]) == 220


def test_the_skip_lasts_until_the_next_open(feed):
    engine, asked = feed
    _runs(engine, asked, AFTER_CLOSE, 30, skip_answered_repairs=True)
    remembered = dict(intraday_data._FUTILE_REPAIR_WINDOWS)
    assert remembered and set(remembered.values()) == {datetime(2026, 9, 14, 13, 30, tzinfo=UTC)}
    # Monday before the open is the same closure: Friday's slices stay answered.
    per_run, result = _runs(engine, asked, MONDAY_BEFORE_OPEN, 3, skip_answered_repairs=True)
    assert all(not requests for requests in per_run), per_run
    assert {row["symbol"]: row for row in result["results"]}["GAPPY"]["status"] == "incomplete"
    # The open forgets them: Friday's gaps are asked for once more.
    per_run, _ = _runs(engine, asked, MONDAY_IN_SESSION, 3, skip_answered_repairs=True)
    assert any(request[0] == "GAPPY" and request[1] < FRIDAY_CLOSE for requests in per_run for request in requests)


def test_in_session_only_the_finished_sessions_slices_are_skipped(feed):
    """Friday's unfillable gaps used up the repair allowance of every in-session minute."""
    engine, asked = feed
    per_run, result = _runs(engine, asked, MONDAY_IN_SESSION, 40, skip_answered_repairs=True)
    friday = [[slice_ for slice_ in requests if slice_[0] == "GAPPY"] for requests in per_run]
    today = [[slice_ for slice_ in requests if slice_[0] == "TODAY"] for requests in per_run]
    assert any(friday) and not any(friday[-10:]), friday
    # Today's gap may still be filled by a late bar: asked for on every run, never remembered.
    assert all(today), today
    assert {symbol for symbol, _, _ in intraday_data._FUTILE_REPAIR_WINDOWS} == {"GAPPY"}
    assert all(end <= FRIDAY_CLOSE for _, _, end in intraday_data._FUTILE_REPAIR_WINDOWS)
    # What is reported does not change: the gap minutes are still missing.
    missing = {row["symbol"]: row["missing_intervals"] for row in result["results"]}
    assert len(missing["GAPPY"]) == 80
    assert set(missing["TODAY"]) >= {(MONDAY_GAP[0] + index * MINUTE).isoformat() for index in range(20)}


def test_the_in_session_run_uses_the_option_but_an_explicit_probe_does_not(feed):
    engine, _ = feed
    seen = []

    def ingest(db, symbols, **kwargs):
        seen.append(kwargs["skip_answered_repairs"])
        return {"results": []}

    with patch.object(intraday_data, "ingest_intraday", side_effect=ingest), \
            patch.object(type(settings), "research_alpaca_credentials", lambda self: ("key", "secret")), \
            patch.object(intraday_data, "_feed_only_symbols", return_value=[]), \
            patch.object(intraday_data, "_book_only_symbols", return_value=[]), \
            patch.object(settings, "active_paper_broker", "alpaca_paper"), \
            Session(engine) as db:
        intraday_data.collect_scheduled_intraday(db, None, now=MONDAY_IN_SESSION)
        intraday_data.preflight_intraday(db, SYMBOLS, now=MONDAY_IN_SESSION)
    assert seen == [True, False]


def test_a_remembered_slice_expires_at_the_open_it_was_kept_for():
    intraday_data._FUTILE_REPAIR_WINDOWS.clear()
    key = ("GAPPY", GAPS[0][0], GAPS[0][0] + 60 * MINUTE)
    intraday_data._FUTILE_REPAIR_WINDOWS[key] = datetime(2026, 9, 14, 13, 30, tzinfo=UTC)
    assert key in intraday_data._futile_repair_windows(MONDAY_BEFORE_OPEN)
    assert intraday_data._futile_repair_windows(datetime(2026, 9, 14, 20, 10, tzinfo=UTC)) == {}


def test_the_scheduled_closed_hours_import_uses_the_option(feed):
    engine, _ = feed
    seen = {}

    def ingest(db, symbols, **kwargs):
        seen.update(kwargs)
        return {"results": []}

    with patch.object(intraday_data, "ingest_intraday", side_effect=ingest), \
            patch.object(type(settings), "research_alpaca_credentials", lambda self: ("key", "secret")), \
            patch.object(intraday_data, "_record_preflight_audit", side_effect=lambda db, result, **_: result), \
            Session(engine) as db:
        result = intraday_data.collect_scheduled_intraday(db, SYMBOLS, now=AFTER_CLOSE)
    assert result["collection_scope"] == "post_close_repair"
    assert seen["skip_answered_repairs"] is True
