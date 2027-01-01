"""Upcoming earnings dates for the paper entry blackout.

Earnings gaps are how mean-reversion and momentum lots jump past their stop,
so new paper BUYs are skipped when a report falls inside the hold window.
Dates come from yfinance and are cached per process. Funds have no earnings
(an empty, known answer). A provider failure is "unknown" and does not block:
a data outage must not stop paper trading, and the result records it.  The
provider also hides failures behind an empty answer, so an empty answer for a
company counts as one.  Dates already known outlast a failed refresh.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date, datetime, timedelta, timezone
import logging
import threading
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.services.exchange_sessions import is_nyse_session
from app.services.trading_universe import ETF_SYMBOLS

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
FRESH_FOR = timedelta(hours=12)
RETRY_AFTER = timedelta(minutes=30)
FETCH_TIMEOUT_SECONDS = 10

FUNDS = ETF_SYMBOLS | {"VOO", "SGOV"}

_cache: dict[str, tuple[datetime, list[date] | None]] = {}  # symbol -> (when to ask again, dates)
_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="earnings")


def _fetch(symbol: str) -> list[date]:
    import yfinance as yf

    calendar = yf.Ticker(symbol).calendar
    values = calendar.get("Earnings Date") if isinstance(calendar, dict) else None
    dates = set()
    for value in values or []:
        if isinstance(value, datetime):
            dates.add(value.date())
        elif isinstance(value, date):
            dates.add(value)
    return sorted(dates)


def upcoming_earnings(symbol: str, now: datetime, fetch=None) -> list[date] | None:
    """Known earnings dates (``[]`` for funds), or ``None`` when unavailable."""
    symbol = symbol.upper()
    with _lock:
        cached = _cache.get(symbol)
    if cached is not None:
        ask_again_at, dates = cached
        if now < ask_again_at:
            return dates
    try:
        dates = _pool.submit(fetch or _fetch, symbol).result(timeout=FETCH_TIMEOUT_SECONDS)
    except FutureTimeout:
        logger.info("earnings calendar timed out for %s", symbol)
        dates = None
    except Exception as exc:  # provider errors must not stop the cycle
        logger.info("earnings calendar unavailable for %s: %s", symbol, exc.__class__.__name__)
        dates = None
    if not dates and symbol not in FUNDS:
        # Every company reports: an empty answer is a failed lookup, not "none".
        today = now.astimezone(ET).date()
        known = [day for day in (cached[1] if cached is not None else None) or [] if day >= today]
        dates, ask_again_at = known or None, now + RETRY_AFTER
    else:
        ask_again_at = now + (FRESH_FOR if dates is not None else RETRY_AFTER)
    with _lock:
        _cache[symbol] = (ask_again_at, dates)
    return dates


def _session_horizon(today: date, sessions: int) -> date:
    day, counted = today, 0
    while counted < sessions:
        day += timedelta(days=1)
        if is_nyse_session(day):
            counted += 1
    return day


def strategy_blackout_sessions(parameters: dict | None) -> int | None:
    """A strategy row's own ``earnings_blackout_sessions`` (0 = off), or None to use the account-wide setting.

    The experiment engine sets this per strategy when the ``missed_earnings``
    lesson repeats and the pre-registered backtest supports a change.
    """
    value = (parameters or {}).get("earnings_blackout_sessions")
    if value is None:
        return None
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return None


def dates_in_window(dates, now: datetime, sessions: int) -> list[date]:
    """The report dates from today (included) through ``sessions`` sessions ahead."""
    if sessions <= 0:
        return []
    today = now.astimezone(ET).date()
    horizon = _session_horizon(today, sessions)
    return sorted(day for day in dates if today <= day <= horizon)


def earnings_blackout(symbol: str, now: datetime, sessions: int | None = None, fetch=None) -> dict | None:
    """Skip result for a BUY when earnings fall within ``sessions`` sessions, else ``None``.

    Today counts (a report before the open or after the close both gap the
    lot). ``0`` disables the blackout.
    """
    sessions = settings.paper_earnings_blackout_sessions if sessions is None else sessions
    if sessions <= 0:
        return None
    dates = upcoming_earnings(symbol, now, fetch=fetch)
    if dates is None:
        return None
    upcoming = dates_in_window(dates, now, sessions)
    if not upcoming:
        return None
    return {
        "status": "skipped",
        "reason": f"earnings on {upcoming[0].isoformat()} fall within the {sessions}-session hold window",
        "earnings_date": upcoming[0].isoformat(),
    }


def earnings_known(symbol: str) -> bool:
    with _lock:
        cached = _cache.get(symbol.upper())
    return cached is not None and cached[1] is not None


def tell_about_unknown_earnings(db, symbols: list[str], now: datetime, fetch=None) -> dict:
    """A warning while the next report is unknown for most companies: their BUYs are then not held back before it.

    One company without a date is common.  Most of them means that the only
    source stopped answering, and nothing else said so.
    """
    from app.services.notifications import keep_one_warning

    companies = sorted({symbol.upper() for symbol in symbols} - FUNDS)
    known = unknown = 0
    for symbol in companies if settings.paper_earnings_blackout_sessions > 0 else ():
        if upcoming_earnings(symbol, now, fetch=fetch) is None:
            unknown += 1
        else:
            known += 1
        if 2 * max(known, unknown) > len(companies):
            break  # most of them decide it: a dead source is not asked for every company
    missing = 2 * unknown > len(companies)
    keep_one_warning(db, "earnings_dates_missing", "Earnings dates are missing", (
        "The date of the next earnings report is unknown for most stocks. Until it is known, new BUYs are not held back "
        "before a report, so a stock can be bought just before its results. Stops and sales work as usual. The dates are "
        "looked up every day, and this warning closes once they are there. If it stays open for a few days, the source "
        "(Yahoo) has probably changed.") if missing else None)
    return {"known": known, "unknown": unknown, "companies": len(companies), "warned": missing}


def clear_cache() -> None:
    with _lock:
        _cache.clear()
