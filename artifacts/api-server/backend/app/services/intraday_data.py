"""Fail-closed Tradier production completed one-minute bar ingestion."""
from __future__ import annotations

import json
import math
import time
from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from sqlalchemy import func, insert as sa_insert, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.config import settings
from app.models import Asset, CorporateAction, IntradayBar, IntradayNoTradeInterval
from app.services.audit import write_audit_log
from app.services.market_data_audit import compact_payload
from app.services.exchange_sessions import is_nyse_session, nyse_holidays, session_bounds
from app.services.trading_universe import RESEARCH_CORE_SYMBOLS, intraday_symbols

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
# Frozen research universe (forward trials, scalp/online research, live
# pilot). The intraday execution feed covers ``intraday_symbols()``: this core
# plus ``settings.paper_execution_symbols``.
ALLOWED_SYMBOLS = RESEARCH_CORE_SYMBOLS
# Symbols per multi-symbol Alpaca bars request. 50 symbols x 60 one-minute bars
# = 3,000 bars, well inside one 10,000-bar page.
MULTI_SYMBOL_CHUNK = 50
# Symbols in a row whose own request must fail, after the multi-symbol request
# failed, before a run stops asking the provider (see ingest_intraday).
PROVIDER_DOWN_AFTER_FAILURES = 3


def _provider_outage(exc: Exception) -> bool:
    from requests.exceptions import ConnectionError as NetworkError, Timeout

    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    return isinstance(exc, (TimeoutError, ConnectionError, NetworkError, Timeout)) or (
        isinstance(exc, RuntimeError) and str(exc).startswith(("502 ", "503 ", "504 "))
    )


# Repair slices of finished sessions the provider already answered with nothing
# new, kept until the next open: {(symbol, start, end): expiry}.
# In this process only; after a restart each slice is asked for once more.
_FUTILE_REPAIR_WINDOWS: dict[tuple[str, datetime, datetime], datetime] = {}
# Answered slices one symbol may step over in one run while looking for a slice not asked for yet.
FUTILE_REPAIR_SKIP_LIMIT = 32
ENTITLEMENT_VERIFICATION_MAX_AGE = timedelta(minutes=5)
BAR_CADENCE = timedelta(minutes=1)
LATE_TRADE_ALLOWANCE = timedelta(seconds=60)
INTRADAY_BACKFILL_WINDOW = timedelta(minutes=60)
# Partial-venue feeds publish a minute bar only when that venue traded. Only
# these feed classes may resolve a bar-less minute as a verified no-trade
# minute; consolidated (SIP/Tradier) gaps always stay missing.
NO_TRADE_VERIFIABLE_FEEDS = frozenset({"iex"})
# A bar-less minute is only accepted after an authenticated re-query made at
# least this long after the minute closed (beyond the late-trade allowance).
NO_TRADE_CONFIRMATION_DELAY = timedelta(minutes=2)
# A finished session's longer quiet runs are judged only this long after the
# close, when late prints have arrived and the provider's answer is final.
QUIET_RUN_CONFIRMATION_DELAY = timedelta(minutes=15)
# A symbol that, outside its long gaps, printed in at least this share of the
# minutes does not plausibly go quiet for longer than the short-run limit: that
# stays missing. Long gaps are left out of the share because they may be hours
# not downloaded yet, which would make a busy symbol look like a quiet one.
QUIET_RUN_BUSY_SHARE = 0.90
QUIET_RUN_REASON = "quiet_while_feed_live"


MARKET_DATA_PROVIDER = settings.active_market_data_provider.strip().lower()
MARKET_DATA_FEED_CLASS = "iex" if MARKET_DATA_PROVIDER == "alpaca_iex" else "sip"
MARKET_DATA_EXECUTION_ELIGIBLE = (
    MARKET_DATA_PROVIDER == "tradier"
    or (
        MARKET_DATA_PROVIDER in {"alpaca_iex", "alpaca_sip"}
        and settings.active_paper_broker == "alpaca_paper"
        and not settings.allow_live_trading
    )
)
TRADIER_PRODUCTION_MARKET_DATA_URL = "https://api.tradier.com/v1"


class TradierProviderError(RuntimeError):
    """A provider failure with a safe operator-visible classification."""

    def __init__(self, message: str, failure_class: str):
        super().__init__(message)
        self.failure_class = failure_class


def _previous_session(day: date) -> date:
    candidate = day - timedelta(days=1)
    while not is_nyse_session(candidate):
        candidate -= timedelta(days=1)
    return candidate


def _completed_session_bounds(observed_at: datetime):
    """Return the most recent completed NYSE session during closed hours.

    Historical repair is allowed overnight and on weekends, but never while a
    regular session is open. This keeps the repair lane useful without letting
    a maintenance pass stand in for the current-session execution preflight.
    """
    local_now = _aware_utc(observed_at).astimezone(NY)
    today_bounds = session_bounds(local_now.date())
    if today_bounds and _aware_utc(observed_at) >= today_bounds[1]:
        return today_bounds
    return session_bounds(_previous_session(local_now.date()))


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        # SQLite drops offsets even for timezone=True columns; persisted values are UTC.
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


# Deep in closed hours the previous session cannot change, yet the import ran
# every minute around the clock only to keep the five-minute entitlement proof
# fresh: 769 runs of about 87 s on 2026-11-13, a third of all job time. From
# two hours after a close until one hour before the next open it now runs once
# every eight minutes, and the proof may be correspondingly older. Thirty-five
# minutes still spans two failed runs, as five minutes did at the old pace.
# The stricter limit returns a quarter of an hour after the full pace does.
CLOSED_HOURS_AFTER_CLOSE = timedelta(hours=2)
CLOSED_HOURS_BEFORE_OPEN = timedelta(hours=1)
CLOSED_HOURS_IMPORT_GAP = timedelta(minutes=8)
CLOSED_HOURS_VERIFICATION_MAX_AGE = timedelta(minutes=35)
CLOSED_HOURS_VERIFICATION_GRACE = timedelta(minutes=15)


def deep_closed_hours(now: datetime) -> bool:
    """No session open, the last close over two hours ago, the next open over an hour away."""
    observed_at = _aware_utc(now)
    bounds = session_bounds(observed_at.astimezone(NY).date())
    if bounds is not None and bounds[0] <= observed_at < bounds[1] + CLOSED_HOURS_AFTER_CLOSE:
        return False
    return next_regular_session_open(observed_at) - observed_at >= CLOSED_HOURS_BEFORE_OPEN


def entitlement_max_age(now: datetime) -> timedelta:
    """How old the newest authenticated provider answer may be at ``now``."""
    observed_at = _aware_utc(now)
    if deep_closed_hours(observed_at) or deep_closed_hours(observed_at - CLOSED_HOURS_VERIFICATION_GRACE):
        return CLOSED_HOURS_VERIFICATION_MAX_AGE
    return ENTITLEMENT_VERIFICATION_MAX_AGE


def closed_hours_import_wait(now: datetime, last_run: dict | None) -> float | None:
    """Seconds the scheduled import should still wait, or None when a run is due.

    Only deep in closed hours, and only after a run that finished (``complete``
    or ``incomplete``): a failed run, an unknown one, or no record at all (Redis
    unavailable) keeps the every-minute pace.
    """
    observed_at = _aware_utc(now)
    if not deep_closed_hours(observed_at):
        return None
    if not last_run or last_run.get("status") not in {"complete", "incomplete"}:
        return None
    try:
        finished_at = _aware_utc(datetime.fromisoformat(str(last_run.get("finished_at"))))
    except ValueError:
        return None
    since = observed_at - finished_at
    if since < timedelta(0) or since >= CLOSED_HOURS_IMPORT_GAP:
        return None
    return (CLOSED_HOURS_IMPORT_GAP - since).total_seconds()


def next_regular_session_open(now: datetime) -> datetime:
    """Return the next NYSE regular-session open after the observed time.

    The current day's open is eligible when the market has not opened yet.
    Otherwise, advance through weekends and full-day holidays until a session
    is found. The returned timestamp is timezone-aware UTC.
    """
    observed_at = _aware_utc(now)
    candidate = observed_at.astimezone(NY).date()
    bounds = session_bounds(candidate)
    if bounds is not None and observed_at < bounds[0]:
        return bounds[0]

    candidate += timedelta(days=1)
    while True:
        bounds = session_bounds(candidate)
        if bounds is not None:
            return bounds[0]
        candidate += timedelta(days=1)


def next_regular_session_gap(now: datetime, next_open: datetime) -> str | None:
    """Describe a non-session-day gap between the check and the next open."""
    start = _aware_utc(now).astimezone(NY).date()
    end = _aware_utc(next_open).astimezone(NY).date()
    if end <= start:
        return None

    gap_days = [start + timedelta(days=offset) for offset in range((end - start).days)]
    includes_weekend = any(day.weekday() >= 5 for day in gap_days)
    includes_holiday = any(
        day.weekday() < 5 and day in nyse_holidays(day.year) for day in gap_days
    )
    if includes_weekend and includes_holiday:
        return "weekend and NYSE holiday"
    if includes_weekend:
        return "weekend"
    if includes_holiday:
        return "NYSE holiday"
    return None


def _symbol(symbol: str) -> str:
    value = symbol.strip().upper()
    if value not in intraday_symbols():
        raise ValueError(
            "Intraday symbol must be in the configured paper execution universe "
            "or the AAPL, MSFT, QQQ, SPY research core"
        )
    return value


def _parse_bar(raw: dict) -> tuple[datetime, dict]:
    if all(key in raw for key in ("t", "o", "h", "l", "c", "v")):
        raw = {
            "time": raw["t"],
            "open": raw["o"],
            "high": raw["h"],
            "low": raw["l"],
            "close": raw["c"],
            "volume": raw["v"],
        }
    required = ("open", "high", "low", "close", "volume")
    if any(key not in raw or isinstance(raw[key], bool) for key in required):
        raise ValueError("Incomplete Tradier timesales bar")
    try:
        timestamp = raw.get("time") or raw.get("timestamp")
        if timestamp is None:
            raise ValueError("missing timestamp")
        if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
            opened_at = datetime.fromtimestamp(
                float(timestamp) / (1000 if float(timestamp) > 10_000_000_000 else 1),
                tz=UTC,
            )
        else:
            opened_at = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        numbers = [float(raw[key]) for key in required]
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid Tradier bar values") from exc
    if opened_at.tzinfo is None:
        opened_at = opened_at.replace(tzinfo=NY)
    if not all(math.isfinite(value) for value in numbers):
        raise ValueError("Non-finite Tradier bar")
    open_price, high, low, close, volume = numbers
    if min(open_price, high, low, close) <= 0 or volume < 0 or not volume.is_integer():
        raise ValueError("Invalid OHLCV")
    if high < max(open_price, close, low) or low > min(open_price, close, high):
        raise ValueError("Invalid OHLC bounds")
    return opened_at.astimezone(UTC), {
        "open": Decimal(str(raw["open"])),
        "high": Decimal(str(raw["high"])),
        "low": Decimal(str(raw["low"])),
        "close": Decimal(str(raw["close"])),
        "volume": int(volume),
    }


def _request(path: str, params: dict, attempts: int = 3) -> dict:
    configured_url = settings.tradier_market_data_url.rstrip("/")
    if configured_url != TRADIER_PRODUCTION_MARKET_DATA_URL:
        raise RuntimeError(
            "Tradier trusted market data must use the immutable production endpoint"
        )
    api_key = settings.tradier_market_data_api_key.get_secret_value()
    if not api_key:
        raise RuntimeError("Tradier production market-data credentials are not configured in workspace secrets")
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            request = Request(
                f"{TRADIER_PRODUCTION_MARKET_DATA_URL}{path}?{urlencode(params)}",
                headers=headers,
            )
            with urlopen(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as exc:
            if exc.code == 401:
                raise TradierProviderError(
                    "Tradier market-data authentication denied",
                    "authentication",
                ) from exc
            if exc.code == 403:
                raise TradierProviderError(
                    "Tradier market-data entitlement denied",
                    "entitlement",
                ) from exc
            last_error = exc
            if exc.code != 429 and exc.code < 500:
                break
        except Exception as exc:
            last_error = exc
        if attempt < attempts - 1:
            time.sleep(min(2**attempt, 4))
    raise RuntimeError(f"Tradier market-data request unavailable after {attempts} attempts: {last_error}") from last_error


def _fetch_alpaca_iex_bars(symbol: str, start: datetime, end: datetime) -> list[dict]:
    """Fetch bounded free IEX observations for the paper-only provider mode."""
    from app.services.alpaca_research_data import fetch_iex_bars

    return fetch_iex_bars([symbol], start, end).get(symbol, [])


def _fetch_alpaca_sip_bars(symbol: str, start: datetime, end: datetime) -> list[dict]:
    """Fetch authenticated consolidated SIP observations for paper operation."""
    from app.services.alpaca_research_data import fetch_sip_bars

    return fetch_sip_bars([symbol], start, end).get(symbol, [])


BAR_WRITER_LOCK_NAMESPACE = 724191033


def _serialize_bar_writers(db: Session, symbols, provider: str) -> None:
    """One writer at a time per symbol and provider, until this transaction ends (PostgreSQL only).

    An upsert reads the stored minutes, updates the ones it found and then
    inserts the rest.  Two collectors of the same symbol with overlapping
    windows each see a different set of stored minutes, so one could hold a
    row the other's insert needs while waiting for a minute the other had
    just inserted, and PostgreSQL killed one of them (seen in the PostgreSQL
    CI job on 2026-11-16).  No ordering of rows fixes two statements that
    cross; taking this lock before the read does, and it means each writer
    reads what the previous one committed.

    ``symbols`` is one symbol or several.  Several are locked with one
    statement, in sorted order, so two writers of overlapping symbol sets
    queue instead of deadlocking, and the scheduled import pays one round
    trip for its whole universe instead of one a symbol.
    """
    if db.bind is None or db.bind.dialect.name != "postgresql":
        return
    keys = sorted({f"{provider}:{symbol}" for symbol in ([symbols] if isinstance(symbols, str) else symbols)})
    if not keys:
        return
    db.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, hashtext(key)) "
             "FROM (SELECT unnest(CAST(:keys AS text[])) AS key ORDER BY 1) AS ordered"),
        {"namespace": BAR_WRITER_LOCK_NAMESPACE, "keys": keys},
    )


def _resolve_bar_provenance(provider: str | None, feed_class: str | None) -> tuple[str, str]:
    # Resolve provenance at call time so a configured provider change cannot
    # leave persisted bars tagged with the provider active at import time.
    provider = provider or settings.active_market_data_provider.strip().lower()
    feed_class = feed_class or ("iex" if provider == "alpaca_iex" else "sip")
    if (provider, feed_class) not in {
        ("tradier", "sip"), ("alpaca_iex", "iex"), ("alpaca_sip", "sip"),
        ("alpaca_delayed_sip", "sip_delayed"),
    }:
        raise ValueError("Unsupported intraday provenance")
    return provider, feed_class


def _prepare_bars(bars: list[dict], *, observed_at: datetime, provider: str) -> dict:
    """Parse and filter one symbol's provider bars: completed regular-session minutes only, deduplicated."""
    parsed: list[tuple[datetime, dict]] = []
    for raw in bars:
        opened_at, values = _parse_bar(raw)
        if provider == "alpaca_delayed_sip" and opened_at + BAR_CADENCE + timedelta(minutes=16) > observed_at:
            raise ValueError("Delayed SIP bar is newer than the research cutoff")
        bounds = session_bounds(opened_at.astimezone(NY).date())
        if bounds is None or not (bounds[0] <= opened_at < bounds[1]):
            continue
        # Tradier may update a bar after the half-minute mark. Persist only after the
        # complete minute plus the selected 60-second late-trade allowance.
        if opened_at + BAR_CADENCE + LATE_TRADE_ALLOWANCE > observed_at:
            continue
        parsed.append((opened_at, values))
    timestamps = [timestamp for timestamp, _ in parsed]
    return {
        "bars": {timestamp: values for timestamp, values in parsed},
        "duplicate_bars": len(timestamps) - len(set(timestamps)),
        "out_of_order": timestamps != sorted(timestamps),
    }


BAR_INSERT_CHUNK = 2000  # 13 columns a row stays far below PostgreSQL's 65,535 bind parameters
BAR_UPDATE_CHUNK = 10_000  # one bind parameter a row


def _store_bars(
    db: Session,
    bars_by_symbol: dict[str, dict[datetime, dict]],
    *,
    provider: str,
    feed_class: str,
    observed_at: datetime,
    verify_entitlement: bool,
) -> None:
    """Persist prepared bars of one or many symbols with a fixed number of statements; never commits.

    One read of the stored rows, one update re-verifying the unchanged ones,
    one insert of the new ones (and one update per corrected bar, which is
    rare).  The caller holds the writer lock (``_serialize_bar_writers``).
    """
    wanted = {(symbol, opened_at) for symbol, bars in bars_by_symbol.items() for opened_at in bars}
    if not wanted:
        return
    symbols = sorted({symbol for symbol, _ in wanted})
    minutes = sorted({opened_at for _, opened_at in wanted})
    existing_rows = (
        db.query(IntradayBar)
        .filter(
            IntradayBar.symbol.in_(symbols),
            IntradayBar.timeframe == "1m",
            IntradayBar.provider == provider,
            IntradayBar.opened_at.in_(minutes),
        )
        .all()
    )
    existing = {
        (row.symbol, _aware_utc(row.opened_at)): row
        for row in existing_rows
        if (row.symbol, _aware_utc(row.opened_at)) in wanted
    }
    new_rows: list[dict] = []
    # Unchanged re-fetched bars only need fresh entitlement evidence. Refresh
    # them with one statement: the newest-window poll re-reads an hour of bars
    # per symbol every minute, and row-by-row updates cost ~2,600 round trips
    # a minute across the paper universe.
    reverified: list[int] = []
    for symbol in symbols:
        for opened_at, values in sorted(bars_by_symbol[symbol].items()):
            provenance = {
                **values,
                "provider": provider,
                "feed_class": feed_class,
                "exchange_timestamp": opened_at,
                "ingested_at": observed_at,
            }
            if verify_entitlement:
                # Only a successful authenticated provider request may refresh
                # entitlement evidence. Fixtures and direct imports cannot do so.
                provenance["last_verified_at"] = observed_at
            row = existing.get((symbol, opened_at))
            if row:
                # Re-fetching identical research data must not erase when it became
                # known. Corrections retain the new observation time, never the old one.
                if (provider in {"alpaca_iex", "alpaca_sip", "alpaca_delayed_sip"}
                        and row.feed_class == feed_class
                        and all(getattr(row, key) == value for key, value in values.items())
                        and row.exchange_timestamp is not None
                        and _aware_utc(row.exchange_timestamp) == opened_at):
                    if verify_entitlement:
                        reverified.append(row.id)
                        set_committed_value(row, "last_verified_at", observed_at)
                    continue
                for key, value in provenance.items():
                    setattr(row, key, value)
            else:
                new_rows.append({"symbol": symbol, "timeframe": "1m", "opened_at": opened_at, **provenance})
    # Addressed by the primary keys just read (the writer lock keeps those rows
    # in place). ``(symbol, opened_at) IN (pairs)`` made PostgreSQL plan one OR
    # branch a pair, so the cost grew with the square of the window: 0.9 s for
    # 500 pairs, 8.5 s for 2,000, most of every in-session import.
    for offset in range(0, len(reverified), BAR_UPDATE_CHUNK):
        db.query(IntradayBar).filter(
            IntradayBar.id.in_(reverified[offset:offset + BAR_UPDATE_CHUNK])
        ).update({"last_verified_at": observed_at}, synchronize_session=False)
    if not new_rows:
        return
    # Two scheduled collectors can legitimately fetch the same completed
    # minute at the same time.  The pre-query above avoids normal updates,
    # but it cannot prevent a race between separate PostgreSQL sessions.
    # Let the database enforce the unique key atomically so a duplicate
    # observation remains a successful idempotent ingestion.
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        columns = ("symbol", "timeframe", "opened_at", "open", "high", "low", "close", "volume", "provider",
                   "feed_class", "exchange_timestamp", "ingested_at", "last_verified_at")
        for offset in range(0, len(new_rows), BAR_INSERT_CHUNK):
            chunk = [{column: row.get(column) for column in columns}
                     for row in new_rows[offset:offset + BAR_INSERT_CHUNK]]
            statement = pg_insert(IntradayBar).values(chunk)
            excluded = statement.excluded
            statement = statement.on_conflict_do_update(
                constraint="uq_intraday_bar_provider",
                set_={
                    "open": excluded.open,
                    "high": excluded.high,
                    "low": excluded.low,
                    "close": excluded.close,
                    "volume": excluded.volume,
                    "feed_class": excluded.feed_class,
                    "exchange_timestamp": excluded.exchange_timestamp,
                    # A non-verifying import must never erase evidence from a
                    # prior authenticated provider request.
                    "last_verified_at": func.coalesce(
                        excluded.last_verified_at, IntradayBar.last_verified_at
                    ),
                },
            )
            db.execute(statement)
    else:
        # One multi-row statement here too (SQLite has one writer, so no conflict handling is needed).
        db.execute(sa_insert(IntradayBar), new_rows)


def upsert_intraday_bars(
    db: Session,
    symbol: str,
    bars: list[dict],
    *,
    ingested_at: datetime | None = None,
    provider: str | None = None,
    feed_class: str | None = None,
    verify_entitlement: bool = False,
    persisted_minutes: list[datetime] | None = None,
) -> dict:
    """Store completed regular-session bars idempotently.

    ``persisted_minutes``, when given, receives the opening minute of every
    bar stored under the resolved provider, so a caller can update its own
    view of the stored minutes without querying again.
    """
    symbol = _symbol(symbol)
    prepared: dict[str, dict] = {}
    saved = upsert_intraday_bars_many(
        db, {symbol: bars}, ingested_at=ingested_at, provider=provider, feed_class=feed_class,
        verify_entitlement=verify_entitlement, prepared=prepared,
    )
    provider, _ = _resolve_bar_provenance(provider, feed_class)
    if persisted_minutes is not None and provider == MARKET_DATA_PROVIDER:
        persisted_minutes.extend(sorted(prepared[symbol]["bars"]))
    return saved[symbol]


def upsert_intraday_bars_many(
    db: Session,
    bars_by_symbol: dict[str, list[dict]],
    *,
    ingested_at: datetime | None = None,
    provider: str | None = None,
    feed_class: str | None = None,
    verify_entitlement: bool = False,
    prepared: dict[str, dict] | None = None,
) -> dict[str, dict]:
    """``upsert_intraday_bars`` for several symbols in one transaction: all of them are stored, or none.

    ``prepared``, when given, receives each symbol's parsed bars.
    """
    provider, feed_class = _resolve_bar_provenance(provider, feed_class)
    observed_at = _aware_utc(ingested_at or datetime.now(UTC))
    parsed = {
        _symbol(symbol): _prepare_bars(bars, observed_at=observed_at, provider=provider)
        for symbol, bars in bars_by_symbol.items()
    }
    _serialize_bar_writers(db, list(parsed), provider)
    _store_bars(db, {symbol: item["bars"] for symbol, item in parsed.items()}, provider=provider,
                feed_class=feed_class, observed_at=observed_at, verify_entitlement=verify_entitlement)
    db.commit()
    if prepared is not None:
        prepared.update(parsed)
    return {
        symbol: {
            "rows_imported": len(item["bars"]),
            "duplicate_bars": item["duplicate_bars"],
            "out_of_order": item["out_of_order"],
        }
        for symbol, item in parsed.items()
    }


class _MinuteIndex:
    """One symbol's stored minutes (bars and verified no-trade markers) for a
    single ingest pass, so gap scans need no further queries.

    The owner adds every minute it persists afterwards; anything outside
    ``[start, end)`` falls back to the database.
    """

    def __init__(self, db: Session, symbol: str, start: datetime, end: datetime):
        self.start, self.end = start, end
        rows = (
            db.query(IntradayBar.opened_at)
            .filter(
                IntradayBar.symbol == symbol,
                IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.opened_at >= start,
                IntradayBar.opened_at < end,
            )
            .all()
        )
        self.present = {_aware_utc(item.opened_at) for item in rows}
        self.present |= _verified_no_trade_minutes(db, symbol, start, end)

    @classmethod
    def load_many(cls, db: Session, symbols: list[str], start: datetime, end: datetime) -> dict[str, "_MinuteIndex"]:
        """Every symbol's index from two queries (bars, verified no-trade minutes) instead of two a symbol."""
        present: dict[str, set[datetime]] = {symbol: set() for symbol in symbols}
        if symbols:
            for symbol, opened_at in (
                db.query(IntradayBar.symbol, IntradayBar.opened_at)
                .filter(
                    IntradayBar.symbol.in_(symbols),
                    IntradayBar.timeframe == "1m",
                    IntradayBar.provider == MARKET_DATA_PROVIDER,
                    IntradayBar.opened_at >= start,
                    IntradayBar.opened_at < end,
                )
                .all()
            ):
                present[symbol].add(_aware_utc(opened_at))
            for symbol, minutes in _verified_no_trade_minutes_many(db, symbols, start, end).items():
                present[symbol] |= minutes
        out = {}
        for symbol, minutes in present.items():
            index = cls.__new__(cls)
            index.start, index.end, index.present = start, end, minutes
            out[symbol] = index
        return out

    def covers(self, start: datetime, end: datetime) -> bool:
        return self.start <= start and end <= self.end

    def add(self, minutes) -> None:
        self.present.update(_aware_utc(minute) for minute in minutes)


def _session_missing(
    db: Session,
    symbol: str,
    start: datetime,
    end: datetime,
    *,
    cap: int = 400,
    index: _MinuteIndex | None = None,
) -> list[str]:
    if index is not None and index.covers(start, end):
        existing = index.present
    else:
        existing = _bar_minutes(db, symbol, start, end) | _verified_no_trade_minutes(db, symbol, start, end)
    return _missing_minutes(existing, start, end, cap=cap)


def _bar_minutes(db: Session, symbol: str, start: datetime, end: datetime) -> set[datetime]:
    """Opening minutes of the bars stored for ``symbol`` in ``[start, end)``."""
    rows = (
        db.query(IntradayBar.opened_at)
        .filter(
            IntradayBar.symbol == symbol,
            IntradayBar.timeframe == "1m",
            IntradayBar.provider == MARKET_DATA_PROVIDER,
            IntradayBar.opened_at >= start,
            IntradayBar.opened_at < end,
        )
        .all()
    )
    return {_aware_utc(item.opened_at) for item in rows}


def _missing_minutes(existing: set[datetime], start: datetime, end: datetime, *, cap: int = 400) -> list[str]:
    missing: list[str] = []
    cursor = start
    while cursor < end and len(missing) < cap:
        if cursor not in existing:
            missing.append(cursor.isoformat())
        cursor += BAR_CADENCE
    return missing


def _verified_no_trade_minutes(
    db: Session,
    symbol: str,
    start: datetime,
    end: datetime,
) -> set[datetime]:
    """Return provider-verified no-trade minutes for the configured feed.

    These minutes are excluded from gap accounting only; they are never bars
    and never reach research, training or execution price readers.
    """
    return _verified_no_trade_minutes_many(db, [symbol], start, end).get(symbol, set())


def _verified_no_trade_minutes_many(
    db: Session,
    symbols: list[str],
    start: datetime,
    end: datetime,
) -> dict[str, set[datetime]]:
    """``_verified_no_trade_minutes`` for several symbols with one query."""
    out: dict[str, set[datetime]] = {symbol: set() for symbol in symbols}
    if MARKET_DATA_FEED_CLASS not in NO_TRADE_VERIFIABLE_FEEDS or not symbols:
        return out
    rows = (
        db.query(IntradayNoTradeInterval.symbol, IntradayNoTradeInterval.opened_at)
        .filter(
            IntradayNoTradeInterval.symbol.in_(symbols),
            IntradayNoTradeInterval.timeframe == "1m",
            IntradayNoTradeInterval.provider == MARKET_DATA_PROVIDER,
            IntradayNoTradeInterval.feed_class == MARKET_DATA_FEED_CLASS,
            IntradayNoTradeInterval.opened_at >= start,
            IntradayNoTradeInterval.opened_at < end,
        )
        .all()
    )
    for symbol, opened_at in rows:
        out.setdefault(symbol, set()).add(_aware_utc(opened_at))
    return out


def record_verified_no_trade_minutes(
    db: Session,
    symbol: str,
    query_start: datetime,
    query_end: datetime,
    *,
    observed_at: datetime,
    provider: str,
    feed_class: str,
) -> list[str]:
    """Mark closed minutes a successful provider query returned without a bar.

    Call only after an authenticated provider request for ``[query_start,
    query_end)`` succeeded and its bars were persisted. A minute is marked
    only when all of these hold, so a genuine outage stays fail-closed:

    * the feed is a partial-venue feed (IEX) and matches the configured one;
    * the minute closed at least ``NO_TRADE_CONFIRMATION_DELAY`` before the
      query, so late prints had time to arrive;
    * authenticated real bars exist on both sides of the bar-less run within
      the same regular session (the feed was live before and after); and
    * the bar-less run is no longer than
      ``settings.intraday_no_trade_max_run_minutes``.

    While the session runs, its open and close edges, the newest minutes of the
    feed and any longer run remain missing. Once it is over,
    ``_confirmed_quiet_minutes`` judges those by what other symbols printed.
    """
    window = _no_trade_window(query_start, query_end, provider=provider, feed_class=feed_class)
    if window is None:
        return []
    created = _record_no_trade_many(
        db, [_symbol(symbol)], window, query_start=query_start, query_end=query_end,
        observed_at=observed_at, provider=provider, feed_class=feed_class,
    )
    db.commit()
    return created.get(_symbol(symbol), [])


def _no_trade_window(
    query_start: datetime, query_end: datetime, *, provider: str, feed_class: str
) -> tuple[datetime, datetime, datetime, datetime] | None:
    """``(session_open, session_close, start, end)`` a no-trade check covers, or None when none may be marked."""
    max_run = settings.intraday_no_trade_max_run_minutes
    if (
        max_run <= 0
        or feed_class not in NO_TRADE_VERIFIABLE_FEEDS
        or provider != MARKET_DATA_PROVIDER
        or feed_class != MARKET_DATA_FEED_CLASS
    ):
        return None
    query_start, query_end = _aware_utc(query_start), _aware_utc(query_end)
    bounds = session_bounds(query_start.astimezone(NY).date())
    if bounds is None:
        return None
    session_open, session_close = bounds
    start, end = max(query_start, session_open), min(query_end, session_close)
    if end <= start:
        return None
    return session_open, session_close, start, end


def _record_no_trade_many(
    db: Session,
    symbols: list[str],
    window: tuple[datetime, datetime, datetime, datetime],
    *,
    query_start: datetime,
    query_end: datetime,
    observed_at: datetime,
    provider: str,
    feed_class: str,
) -> dict[str, list[str]]:
    """The no-trade check for several symbols sharing one window: two reads and one insert; never commits."""
    session_open, session_close, start, end = window
    observed_at, query_start, query_end = _aware_utc(observed_at), _aware_utc(query_start), _aware_utc(query_end)
    max_run = settings.intraday_no_trade_max_run_minutes
    span = BAR_CADENCE * (max_run + 1)
    all_bars: dict[str, set[datetime]] = {symbol: set() for symbol in symbols}
    verified_bars: dict[str, set[datetime]] = {symbol: set() for symbol in symbols}
    for symbol, opened_at, last_verified_at in (
        db.query(IntradayBar.symbol, IntradayBar.opened_at, IntradayBar.last_verified_at)
        .filter(
            IntradayBar.symbol.in_(symbols),
            IntradayBar.timeframe == "1m",
            IntradayBar.provider == provider,
            IntradayBar.feed_class == feed_class,
            IntradayBar.opened_at >= max(session_open, start - span),
            IntradayBar.opened_at < min(session_close, end + span),
        )
        .all()
    ):
        all_bars[symbol].add(_aware_utc(opened_at))
        if last_verified_at is not None:
            verified_bars[symbol].add(_aware_utc(opened_at))
    markers = (
        db.query(IntradayNoTradeInterval)
        .filter(
            IntradayNoTradeInterval.symbol.in_(symbols),
            IntradayNoTradeInterval.timeframe == "1m",
            IntradayNoTradeInterval.provider == provider,
            IntradayNoTradeInterval.opened_at >= start,
            IntradayNoTradeInterval.opened_at < end,
        )
        .all()
    )
    marked: dict[str, set[datetime]] = {symbol: set() for symbol in symbols}
    for marker in markers:
        opened_at = _aware_utc(marker.opened_at)
        if opened_at in all_bars.get(marker.symbol, set()):
            # A late real bar always supersedes a no-trade marker.
            db.delete(marker)
        else:
            marked.setdefault(marker.symbol, set()).add(opened_at)

    confirmed_before = observed_at - NO_TRADE_CONFIRMATION_DELAY
    created: dict[str, list[str]] = {symbol: [] for symbol in symbols}
    pending: list[dict] = []
    unexplained: dict[str, list[datetime]] = {symbol: [] for symbol in symbols}
    for symbol in symbols:
        bars, verified, already = all_bars[symbol], verified_bars[symbol], marked[symbol]
        cursor = start
        while cursor < end:
            if cursor in bars or cursor in already or cursor + BAR_CADENCE > confirmed_before:
                cursor += BAR_CADENCE
                continue
            previous_bar = cursor - BAR_CADENCE
            while previous_bar >= session_open and previous_bar not in bars and cursor - previous_bar <= span:
                previous_bar -= BAR_CADENCE
            next_bar = cursor + BAR_CADENCE
            while next_bar < session_close and next_bar not in bars and next_bar - cursor <= span:
                next_bar += BAR_CADENCE
            run_minutes = int((next_bar - previous_bar) / BAR_CADENCE) - 1
            if (
                previous_bar in verified
                and next_bar in verified
                and 1 <= run_minutes <= max_run
            ):
                pending.append(
                    {
                        "symbol": symbol,
                        "timeframe": "1m",
                        "opened_at": cursor,
                        "provider": provider,
                        "feed_class": feed_class,
                        "reason": "provider_returned_no_bar",
                        "verified_at": observed_at,
                        "query_start": query_start,
                        "query_end": query_end,
                        "previous_bar_at": previous_bar,
                        "next_bar_at": next_bar,
                        "run_minutes": run_minutes,
                    }
                )
                created[symbol].append(cursor.isoformat())
            else:
                unexplained[symbol].append(cursor)
            cursor += BAR_CADENCE
    for symbol, quiet in _confirmed_quiet_minutes(
        db, {symbol: minutes for symbol, minutes in unexplained.items() if minutes}, window,
        observed_at=observed_at, provider=provider, feed_class=feed_class,
    ).items():
        for minute, previous_bar, next_bar, run_minutes in quiet:
            pending.append(
                {
                    "symbol": symbol,
                    "timeframe": "1m",
                    "opened_at": minute,
                    "provider": provider,
                    "feed_class": feed_class,
                    "reason": QUIET_RUN_REASON,
                    "verified_at": observed_at,
                    "query_start": query_start,
                    "query_end": query_end,
                    "previous_bar_at": previous_bar,
                    "next_bar_at": next_bar,
                    "run_minutes": run_minutes,
                }
            )
            created[symbol].append(minute.isoformat())
        created[symbol].sort()
    if pending:
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            # Concurrent collectors may verify the same minute; the first
            # durable verification wins and the rest are idempotent no-ops.
            # In chunks, like the bars: 12 columns a row pass PostgreSQL's
            # 65,535 bind parameters at 5,462 quiet minutes, which one
            # catch-up window reaches from about 300 symbols. The whole batch
            # then failed and was stored again symbol by symbol.
            for offset in range(0, len(pending), BAR_INSERT_CHUNK):
                db.execute(
                    pg_insert(IntradayNoTradeInterval)
                    .values(pending[offset:offset + BAR_INSERT_CHUNK])
                    .on_conflict_do_nothing(constraint="uq_intraday_no_trade_provider")
                )
        else:
            db.add_all(IntradayNoTradeInterval(**values) for values in pending)
    return created


def _quiet_runs_pending(session_close: datetime, observed_at: datetime) -> bool:
    """Whether a session's longer quiet runs are still to be judged, too soon after its close."""
    return settings.intraday_no_trade_min_live_symbols > 0 and not _quiet_runs_judged(session_close, observed_at)


def _quiet_runs_judged(session_close: datetime, observed_at: datetime) -> bool:
    """Whether a session ended long enough ago for its longer quiet runs to be judged."""
    return observed_at >= _aware_utc(session_close) + QUIET_RUN_CONFIRMATION_DELAY


def _confirmed_quiet_minutes(
    db: Session,
    unexplained: dict[str, list[datetime]],
    window: tuple[datetime, datetime, datetime, datetime],
    *,
    observed_at: datetime,
    provider: str,
    feed_class: str,
) -> dict[str, list[tuple[datetime, datetime, datetime, int]]]:
    """Bar-less minutes of a finished session that the rest of the feed explains.

    The short-run limit tells a quiet stock from an outage by length alone, so
    a thinly traded name stayed "incomplete" for good: on 2026-12-30, 14 of 50
    symbols (SGOV with one run of 155 minutes) had such gaps, no query could
    ever fill them, and in every one of those minutes at least 28 other
    symbols had printed. Here the evidence is the feed itself. The caller has
    just asked the provider again; a minute counts as quiet only when

    * the session ended ``QUIET_RUN_CONFIRMATION_DELAY`` ago or more;
    * at least ``intraday_no_trade_min_live_symbols`` other symbols have a
      verified bar in that same minute; and
    * the run is within the short-run limit, or the symbol is a thinly traded
      one: outside its long gaps it printed in under ``QUIET_RUN_BUSY_SHARE``
      of the minutes (a busy stock that goes silent still looks like lost data).

    Returns ``{symbol: [(minute, bar before, bar after, run length)]}``. At a
    session edge there is no bar on one side, and the open or the close stands
    in for it. Two reads for all symbols together, none while a session runs.
    """
    session_open, session_close, start, end = window
    needed = settings.intraday_no_trade_min_live_symbols
    if not unexplained or needed <= 0 or not _quiet_runs_judged(session_close, observed_at):
        return {}
    live = {
        _aware_utc(opened_at): count
        for opened_at, count in (
            db.query(IntradayBar.opened_at, func.count(func.distinct(IntradayBar.symbol)))
            .filter(
                IntradayBar.timeframe == "1m",
                IntradayBar.provider == provider,
                IntradayBar.feed_class == feed_class,
                IntradayBar.last_verified_at.is_not(None),
                IntradayBar.opened_at >= start,
                IntradayBar.opened_at < end,
            )
            .group_by(IntradayBar.opened_at)
            .all()
        )
    }
    candidates = {
        symbol: kept for symbol, minutes in unexplained.items()
        if (kept := [minute for minute in minutes if live.get(minute, 0) >= needed])
    }
    if not candidates:
        return {}
    printed: dict[str, set[datetime]] = {symbol: set() for symbol in candidates}
    for symbol, opened_at in (
        db.query(IntradayBar.symbol, IntradayBar.opened_at)
        .filter(
            IntradayBar.symbol.in_(list(candidates)),
            IntradayBar.timeframe == "1m",
            IntradayBar.provider == provider,
            IntradayBar.feed_class == feed_class,
            IntradayBar.last_verified_at.is_not(None),
            IntradayBar.opened_at >= session_open,
            IntradayBar.opened_at < session_close,
        )
        .all()
    ):
        printed[symbol].add(_aware_utc(opened_at))
    max_run = settings.intraday_no_trade_max_run_minutes
    out: dict[str, list[tuple[datetime, datetime, datetime, int]]] = {}
    for symbol, minutes in candidates.items():
        bars = sorted(printed[symbol])
        if not bars:
            continue  # nothing says this symbol was served at all that session
        edges = [session_open - BAR_CADENCE, *bars, session_close]
        gaps = [int((later - earlier) / BAR_CADENCE) - 1 for earlier, later in zip(edges, edges[1:])]
        outside_long_gaps = len(bars) + sum(gap for gap in gaps if gap <= max_run)
        busy = len(bars) / outside_long_gaps >= QUIET_RUN_BUSY_SHARE
        for minute in minutes:
            position = bisect_left(bars, minute)
            before = bars[position - 1] if position else None
            after = bars[position] if position < len(bars) else None
            run_start = before + BAR_CADENCE if before is not None else session_open
            run_end = after if after is not None else session_close
            run_minutes = int((run_end - run_start) / BAR_CADENCE)
            if busy and run_minutes > max_run:
                continue
            out.setdefault(symbol, []).append(
                (minute, before or session_open, after or session_close, run_minutes))
    return out


def _bounded_missing_window(
    db: Session,
    symbol: str,
    start: datetime,
    end: datetime,
    *,
    index: _MinuteIndex | None = None,
) -> tuple[datetime, datetime] | None:
    """Return the next missing slice without turning one poll into a full replay."""
    missing = _session_missing(db, symbol, start, end, cap=1, index=index)
    if not missing:
        return None
    window_start = datetime.fromisoformat(missing[0])
    return window_start, min(end, window_start + INTRADAY_BACKFILL_WINDOW)


def _next_missing_window(
    db: Session,
    symbol: str,
    ranges: list[tuple[datetime, datetime]],
    processed: list[tuple[datetime, datetime]],
    *,
    index: _MinuteIndex | None = None,
) -> tuple[datetime, datetime] | None:
    """Find the next unresolved slice across current and prior sessions.

    A cycle may already have polled the newest slice. Advance past each
    processed slice so a multi-window current-session gap is repaired before
    falling back to an older session.
    """
    for range_start, range_end in ranges:
        cursor = range_start
        while cursor < range_end:
            window = _bounded_missing_window(db, symbol, cursor, range_end, index=index)
            if window is None:
                break
            if window not in processed:
                return window
            cursor = window[1]
    return None


def _repair_metadata(
    missing: list[str],
    ranges: list[tuple[datetime, datetime]],
) -> tuple[dict[str, str] | None, str | None]:
    """Describe the next bounded repair slice without changing readiness semantics."""
    if not missing:
        return None, None

    oldest = missing[0]
    oldest_at = datetime.fromisoformat(oldest)
    matching_range = next(
        ((start, end) for start, end in ranges if start <= oldest_at < end),
        None,
    )
    if matching_range is None:
        return None, oldest

    _, range_end = matching_range
    deferred_end = min(range_end, oldest_at + INTRADAY_BACKFILL_WINDOW)
    return {"start": oldest, "end": deferred_end.isoformat()}, oldest


def upsert_corporate_actions(db: Session, symbol: str, actions: list[dict]) -> int:
    """Persist complete split/dividend actions; raw intraday bars remain unadjusted."""
    symbol = _symbol(symbol)
    count = 0
    for raw in actions:
        action_type = str(raw.get("type") or "").lower()
        if action_type not in {"cash_dividend", "stock_dividend", "forward_split", "reverse_split"}:
            continue
        ex_date_value = raw.get("ex_date") or raw.get("ex_date_type")
        if not ex_date_value:
            continue
        ex_date = date.fromisoformat(str(ex_date_value)[:10])
        value_raw = (
            raw.get("cash")
            or raw.get("rate")
            or raw.get("new_rate")
            or raw.get("old_rate")
            or 0
        )
        value = Decimal(str(value_raw))
        if value <= 0:
            continue
        existing = (
            db.query(CorporateAction)
            .filter_by(symbol=symbol, action_type=action_type, ex_date=ex_date, value=value)
            .one_or_none()
        )
        if not existing:
            db.add(
                CorporateAction(
                    symbol=symbol,
                    action_type=action_type,
                    ex_date=ex_date,
                    value=value,
                    provider=MARKET_DATA_PROVIDER,
                    raw_payload=raw,
                )
            )
            count += 1
    db.commit()
    return count


def ingest_corporate_actions(db: Session, symbols: list[str] | None = None) -> dict:
    # Daily import passes every active asset; a watchlist asset outside the
    # intraday universe is skipped rather than failing the whole import.
    universe = intraday_symbols()
    selected = [
        value.strip().upper() for value in (symbols or sorted(ALLOWED_SYMBOLS))
        if value.strip().upper() in universe
    ]
    results = [
        {
            "symbol": symbol,
            "status": "unavailable",
            "failure_class": "configuration",
            "unavailable_reason": (
                "Tradier market-data integration does not provide a corporate-actions "
                "endpoint; adjustment-dependent readiness remains blocked"
            ),
        }
        for symbol in selected
    ]
    return {
        "provider": MARKET_DATA_PROVIDER,
        "adjustment_policy": "intraday_raw; daily_adjusted_close_for_training",
        "results": results,
    }


def _fetch_bars(
    symbol: str, start: datetime, end: datetime, *, max_pages: int = 4
) -> tuple[list[dict], int, bool]:
    if end <= start or end - start > INTRADAY_BACKFILL_WINDOW:
        raise ValueError("Market-data request exceeds the bounded one-hour window")
    configured_provider = settings.active_market_data_provider.strip().lower()
    if configured_provider == "alpaca_iex":
        page = _fetch_alpaca_iex_bars(symbol, start, end)
        timestamps = [item.get("t") for item in page]
        return page, len(timestamps) - len(set(timestamps)), timestamps != sorted(timestamps)
    if configured_provider == "alpaca_sip":
        page = _fetch_alpaca_sip_bars(symbol, start, end)
        timestamps = [item.get("t") for item in page]
        return page, len(timestamps) - len(set(timestamps)), timestamps != sorted(timestamps)
    if configured_provider != "tradier":
        raise RuntimeError("Configured market-data provider is not supported")
    params = {
        "symbol": symbol,
        "interval": "1min",
        "start": start.astimezone(NY).strftime("%Y-%m-%d %H:%M"),
        "end": end.astimezone(NY).strftime("%Y-%m-%d %H:%M"),
        "session_filter": "open",
    }
    payload = _request("/markets/timesales", params)
    series = payload.get("series") or {}
    page = series.get("data") or []
    if isinstance(page, dict):
        page = [page]
    if not isinstance(page, list):
        raise ValueError("Tradier timesales response is invalid")
    timestamps = [item.get("time") or item.get("timestamp") for item in page]
    return page, len(timestamps) - len(set(timestamps)), timestamps != sorted(timestamps)


def _fetch_bars_multi(
    symbols: list[str], start: datetime, end: datetime
) -> dict[str, tuple[list[dict], int, bool]]:
    """Fetch one window for many symbols with multi-symbol Alpaca requests.

    One HTTP request covers up to ``MULTI_SYMBOL_CHUNK`` symbols, so the
    newest window for a 50-symbol universe costs one request instead of 50.
    Tradier has no multi-symbol timesales endpoint; it returns ``{}`` and the
    caller falls back to per-symbol requests.
    """
    if end <= start or end - start > INTRADAY_BACKFILL_WINDOW:
        raise ValueError("Market-data request exceeds the bounded one-hour window")
    configured_provider = settings.active_market_data_provider.strip().lower()
    if configured_provider not in {"alpaca_iex", "alpaca_sip"}:
        return {}
    from app.services.alpaca_research_data import fetch_iex_bars, fetch_sip_bars

    fetch = fetch_iex_bars if configured_provider == "alpaca_iex" else fetch_sip_bars
    fetched: dict[str, tuple[list[dict], int, bool]] = {}
    for offset in range(0, len(symbols), MULTI_SYMBOL_CHUNK):
        chunk = symbols[offset:offset + MULTI_SYMBOL_CHUNK]
        pages = fetch(chunk, start, end)
        for symbol in chunk:
            page = pages.get(symbol, [])
            timestamps = [item.get("t") for item in page]
            fetched[symbol] = (
                page, len(timestamps) - len(set(timestamps)), timestamps != sorted(timestamps)
            )
    return fetched


def _futile_repair_windows(observed_at: datetime) -> dict[tuple[str, datetime, datetime], datetime]:
    """The answered repair slices still valid at ``observed_at``; each open forgets the ones before it."""
    for key in [key for key, expiry in _FUTILE_REPAIR_WINDOWS.items() if expiry <= observed_at]:
        del _FUTILE_REPAIR_WINDOWS[key]
    return _FUTILE_REPAIR_WINDOWS


def _session_is_over(window_end: datetime, observed_at: datetime) -> bool:
    """Whether a repair slice belongs to a session whose bars can no longer change.

    While the market is open that is any earlier session; today's own gaps are
    asked for again on every run, because a late bar can still arrive.
    """
    bounds = session_bounds(observed_at.astimezone(NY).date())
    return bounds is None or not bounds[0] <= observed_at < bounds[1] or window_end <= bounds[0]


def _latest_completed_window(observed_at: datetime) -> tuple[datetime, datetime] | None:
    """The newest completed slice every symbol polls in this cycle."""
    today_bounds = session_bounds(observed_at.astimezone(NY).date())
    if not today_bounds or observed_at < today_bounds[0]:
        return None
    completed_through = min(
        today_bounds[1],
        (observed_at - BAR_CADENCE - LATE_TRADE_ALLOWANCE).replace(second=0, microsecond=0)
        + BAR_CADENCE,
    )
    if completed_through <= today_bounds[0]:
        return None
    return max(today_bounds[0], completed_through - INTRADAY_BACKFILL_WINDOW), completed_through


def _store_newest_window(
    db: Session,
    symbols: list[str],
    prefetched: dict[str, tuple[list[dict], int, bool]],
    window: tuple[datetime, datetime],
    *,
    observed_at: datetime,
    timed,
) -> dict[str, tuple[dict, list[datetime], list[str]]]:
    """Store the newest window of every prefetched symbol in one transaction.

    The scheduled import polls this window for the whole universe every
    minute.  Storing it symbol by symbol cost about 13 round trips a symbol
    (lock, read, update, insert, commit, then the no-trade reads, insert and
    commit): on the hosted database, where a round trip is about 0.1 s, a
    47-symbol run took 84-102 s (2026-11-16), longer than the minute it is
    scheduled for, so every other run was skipped and the feed aged towards
    the point where every symbol fails readiness.  Here the same work is one
    lock statement, one read, one update, one insert, two no-trade reads,
    one no-trade insert and one commit for all symbols together.

    Returns ``{symbol: (persisted, stored minutes, newly verified no-trade
    minutes)}`` in the shape the per-symbol path produces.  A symbol whose
    bars cannot be parsed is left out, so the per-symbol path reports it as
    before; any database failure rolls back and returns ``{}``, so the whole
    run falls back to the per-symbol path rather than losing the minute.
    """
    provider, feed_class = _resolve_bar_provenance(None, None)
    prepared: dict[str, dict] = {}
    for symbol in symbols:
        if symbol not in prefetched:
            continue
        try:
            prepared[symbol] = _prepare_bars(prefetched[symbol][0], observed_at=observed_at, provider=provider)
        except Exception:
            continue  # the per-symbol path raises the same error and reports this symbol
    if not prepared:
        return {}
    window_start, window_end = window
    try:
        timed("store", lambda: (
            _serialize_bar_writers(db, list(prepared), provider),
            _store_bars(db, {symbol: item["bars"] for symbol, item in prepared.items()}, provider=provider,
                        feed_class=feed_class, observed_at=observed_at, verify_entitlement=True),
        ))
        no_trade_window = _no_trade_window(window_start, window_end, provider=provider, feed_class=feed_class)
        verified = {}
        if no_trade_window is not None:
            verified = timed("no_trade", _record_no_trade_many, db, sorted(prepared), no_trade_window,
                             query_start=window_start, query_end=window_end, observed_at=observed_at,
                             provider=provider, feed_class=feed_class)
        timed("store", db.commit)
    except Exception as exc:
        db.rollback()
        print(f"intraday import: batched store failed ({exc.__class__.__name__}); storing symbol by symbol",
              flush=True)
        return {}
    out = {}
    for symbol, item in prepared.items():
        stored = sorted(item["bars"]) if provider == MARKET_DATA_PROVIDER else []
        persisted = {"rows_imported": len(item["bars"]), "duplicate_bars": item["duplicate_bars"],
                     "out_of_order": item["out_of_order"]}
        out[symbol] = (persisted, stored, verified.get(symbol, []))
    return out


def _latest_bars(db: Session, symbols: list[str], since: datetime) -> dict[str, IntradayBar | None]:
    """Each symbol's newest stored bar: one bounded query, then one query per symbol it did not answer."""
    out: dict[str, IntradayBar | None] = {}
    if symbols:
        newest = (
            db.query(IntradayBar.symbol, func.max(IntradayBar.opened_at).label("opened_at"))
            .filter(
                IntradayBar.symbol.in_(symbols),
                IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.opened_at >= since,
            )
            .group_by(IntradayBar.symbol)
            .subquery()
        )
        for row in (
            db.query(IntradayBar)
            .join(newest, (IntradayBar.symbol == newest.c.symbol) & (IntradayBar.opened_at == newest.c.opened_at))
            .filter(IntradayBar.timeframe == "1m", IntradayBar.provider == MARKET_DATA_PROVIDER)
            .all()
        ):
            out[row.symbol] = row
    for symbol in symbols:
        if symbol not in out:  # nothing in the last two sessions: look further back, as before
            out[symbol] = (
                db.query(IntradayBar)
                .filter_by(symbol=symbol, timeframe="1m", provider=MARKET_DATA_PROVIDER)
                .order_by(IntradayBar.opened_at.desc())
                .first()
            )
    return out


def ingest_intraday(
    db: Session,
    symbols: list[str] | None = None,
    *,
    now: datetime | None = None,
    repair_sessions: int = 1,
    skip_answered_repairs: bool = False,
    backfill_time_budget_seconds: float | None = None,
) -> dict:
    if not 1 <= repair_sessions <= 10:
        raise ValueError("repair_sessions must be between 1 and 10")
    universe = intraday_symbols()
    selected = symbols or [
        asset.symbol for asset in db.query(Asset).filter(Asset.is_active.is_(True)).all()
        if asset.symbol in universe
    ]
    selected = [_symbol(value) for value in selected]
    observed_at = _aware_utc(now or datetime.now(UTC))
    local_now = observed_at.astimezone(NY)
    results = []
    # Rate-limit design: the newest completed window (needed by every symbol
    # every minute) is fetched for all symbols with multi-symbol requests;
    # repair/backfill windows are per symbol and share one bounded budget.
    latest_window = _latest_completed_window(observed_at)
    # Outside today's session the newest bars belong to the previous session,
    # and feed_status judges entitlement by that session's newest stored bar.
    # Re-read its final hour for every symbol each cycle, ahead of any repair
    # slice: a symbol with an unrepairable gap (IEX no-trade runs) otherwise
    # re-fetched only the gap, its newest bar aged out of the entitlement
    # window at midnight, and 10 of 45 symbols tipped the broad-outage check
    # into an hourly pause/auto-resume loop until the open (2026-11-12).
    verify_window = None
    if latest_window is None:
        previous_bounds = session_bounds(_previous_session(local_now.date()))
        assert previous_bounds is not None
        verify_window = (previous_bounds[1] - INTRADAY_BACKFILL_WINDOW, previous_bounds[1])
        latest_window = verify_window
    prefetched: dict[str, tuple[list[dict], int, bool]] = {}
    prefetch_rate_limited: Exception | None = None
    # A provider that is down fails the multi-symbol request and then every
    # per-symbol request the same way. On 2026-12-12, after Alpaca answered
    # 503, each of 51 symbols spent about 3 s in retries: twelve runs in a row
    # took 160 s (fetch 155.3 s), outlived the job's Redis lease and ended in
    # a data-freshness pause. After the multi-symbol request fails and
    # ``PROVIDER_DOWN_AFTER_FAILURES`` symbols in a row fail too, the rest of
    # the run reuses that failure without asking again.
    prefetch_failed = False
    # With the market closed a session's bars no longer change, yet a symbol
    # whose gap the feed cannot fill (IEX minutes without a trade, in runs too
    # long to mark as no-trade) had the same slice fetched and stored again on
    # every run: 11 of 48 symbols on 2026-12-21, about 17 s of each 26 s run,
    # some 220 runs a night. With ``skip_answered_repairs`` a slice that came
    # back with nothing new is not asked for again until the next open, and
    # the symbol's next unanswered slice is tried instead (before, only its
    # first gap was ever retried). Missing minutes are reported as before.
    # While the market is open the same holds for the previous session only:
    # those requests used up the run's 8 s repair allowance every minute.
    futile = _futile_repair_windows(observed_at) if skip_answered_repairs else None
    consecutive_fetch_failures = 0
    provider_down: Exception | None = None
    # Where a run spends its time: on the hosted database a run took 80-95 s,
    # longer than the minute it is scheduled for, and nothing said why.
    run_started = time.monotonic()
    spent: dict[str, float] = {}

    def timed(phase: str, call, *args, **kwargs):
        started = time.monotonic()
        try:
            return call(*args, **kwargs)
        finally:
            spent[phase] = spent.get(phase, 0.0) + time.monotonic() - started
    if latest_window and len(selected) > 1:
        try:
            prefetched = timed("prefetch", _fetch_bars_multi, selected, *latest_window)
        except Exception as exc:
            # Fall back to bounded per-symbol requests so one bad symbol cannot
            # fail the whole universe -- except on HTTP 429, where per-symbol
            # retries would only deepen the rate-limit hole.
            prefetched = {}
            prefetch_failed = _provider_outage(exc)
            if getattr(exc, "status_code", None) == 429:
                prefetch_rate_limited = exc
    backfill_budget = settings.intraday_backfill_request_budget
    backfill_deadline = time.monotonic() + (
        settings.intraday_backfill_time_budget_seconds
        if backfill_time_budget_seconds is None else backfill_time_budget_seconds
    )
    # Rotate which symbols are first in line for the shared backfill budget so
    # a long repair queue cannot starve the same tail symbols every minute.
    rotation = (observed_at.minute % len(selected)) if selected else 0
    processing_order = selected[rotation:] + selected[:rotation]
    # Every gap scan of a symbol stays between the oldest repaired session and
    # the end of today, so one load per symbol answers all of them.
    index_day = local_now.date()
    for _ in range(repair_sessions):
        index_day = _previous_session(index_day)
    index_start = session_bounds(index_day)[0]
    index_end = observed_at + timedelta(days=1)
    try:
        indexes = timed("index", _MinuteIndex.load_many, db, processing_order, index_start, index_end)
    except Exception:
        db.rollback()
        indexes = {}  # each symbol loads its own below, as before
    batched: dict[str, tuple[dict, list[datetime], list[str]]] = {}
    if latest_window is not None and prefetched:
        batched = _store_newest_window(db, processing_order, prefetched, latest_window,
                                       observed_at=observed_at, timed=timed)
    pending_latest: list[tuple[str, dict]] = []
    for symbol in processing_order:
        try:
            index = indexes.get(symbol) or timed("index", _MinuteIndex, db, symbol, index_start, index_end)
            windows: list[tuple[datetime, datetime]] = []
            target_ranges: list[tuple[datetime, datetime]] = []
            today_bounds = session_bounds(local_now.date())
            if today_bounds and observed_at >= today_bounds[0]:
                completed_through = min(
                    today_bounds[1],
                    (observed_at - BAR_CADENCE - LATE_TRADE_ALLOWANCE).replace(
                        second=0, microsecond=0
                    ) + BAR_CADENCE,
                )
                if completed_through > today_bounds[0]:
                    target_ranges.append((today_bounds[0], completed_through))
                    latest_start = max(
                        today_bounds[0],
                        completed_through - INTRADAY_BACKFILL_WINDOW,
                    )
                    # Always poll the newest completed slice so a historical
                    # repair cannot make the live feed stale.
                    windows.append((latest_start, completed_through))
                    if latest_start > today_bounds[0]:
                        backfill_window = _bounded_missing_window(
                            db, symbol, today_bounds[0], latest_start, index=index
                        )
                        if backfill_window:
                            windows.append(backfill_window)
            if verify_window is not None:
                windows.append(verify_window)
            repair_day = local_now.date()
            repair_bounds = None
            for _ in range(repair_sessions):
                repair_day = _previous_session(repair_day)
                repair_bounds = session_bounds(repair_day)
                assert repair_bounds is not None
                if _session_missing(db, symbol, repair_bounds[0], repair_bounds[1], index=index):
                    target_ranges.append(repair_bounds)
                    backfill_window = _bounded_missing_window(
                        db, symbol, repair_bounds[0], repair_bounds[1], index=index
                    )
                    if backfill_window and backfill_window not in windows:
                        windows.append(backfill_window)
            assert repair_bounds is not None
            if not windows:
                # Continuously verify the configured credentials and SIP
                # entitlement even when the latest session is already complete.
                windows.append((repair_bounds[1] - BAR_CADENCE, repair_bounds[1]))

            saved = {"rows_imported": 0, "duplicate_bars": 0, "out_of_order": False}
            provider_duplicates = 0
            provider_out_of_order = False
            missing: list[str] = []
            verified_no_trade: list[str] = []
            processed_windows: list[tuple[datetime, datetime]] = []
            max_windows = 1 + settings.intraday_backfill_chunks_per_cycle
            for window_index in range(max_windows):
                if window_index >= len(windows):
                    break
                window_start, window_end = windows[window_index]
                if futile is not None and window_index > 0:
                    stepped_over = 0
                    while (symbol, window_start, window_end) in futile and stepped_over < FUTILE_REPAIR_SKIP_LIMIT:
                        stepped_over += 1
                        missing.extend(_session_missing(db, symbol, window_start, window_end, index=index))
                        processed_windows.append((window_start, window_end))
                        replacement = _next_missing_window(
                            db, symbol, target_ranges, processed_windows + windows, index=index
                        )
                        if replacement is None:
                            break
                        windows[window_index] = replacement
                        window_start, window_end = replacement
                    if (symbol, window_start, window_end) in futile:
                        # Other queued windows (e.g. yesterday) are deliberately
                        # excluded from replacement. Still give them their turn.
                        continue
                from_batch = (
                    batched.get(symbol)
                    if window_index == 0 and (window_start, window_end) == latest_window
                    else None
                )
                if from_batch is not None:
                    rows, duplicates, out_of_order = prefetched[symbol]
                elif window_index == 0 and (window_start, window_end) == latest_window and (
                    symbol in prefetched or prefetch_rate_limited is not None
                ):
                    if prefetch_rate_limited is not None:
                        raise prefetch_rate_limited
                    rows, duplicates, out_of_order = prefetched[symbol]
                else:
                    if window_index > 0:
                        if backfill_budget <= 0 or time.monotonic() >= backfill_deadline:
                            # Request or time budget spent: remaining gaps stay
                            # reported as missing and are repaired on a later
                            # cycle, so the live minute is never held back.
                            break
                        backfill_budget -= 1
                    if provider_down is not None:
                        raise provider_down
                    try:
                        rows, duplicates, out_of_order = timed(
                            "fetch", _fetch_bars, symbol, window_start, window_end
                        )
                    except Exception as fetch_error:
                        consecutive_fetch_failures = consecutive_fetch_failures + 1 if _provider_outage(fetch_error) else 0
                        if prefetch_failed and consecutive_fetch_failures >= PROVIDER_DOWN_AFTER_FAILURES:
                            provider_down = fetch_error
                        raise
                    consecutive_fetch_failures = 0
                if from_batch is not None:
                    persisted, stored, newly_verified = from_batch
                    index.add(stored)
                else:
                    stored = []
                    persisted = timed(
                        "store", upsert_intraday_bars,
                        db, symbol, rows, ingested_at=observed_at, verify_entitlement=True,
                        persisted_minutes=stored,
                    )
                    new_bars = sum(1 for minute in stored if _aware_utc(minute) not in index.present)
                    index.add(stored)
                    # The authenticated request above succeeded (failures raise),
                    # so bar-less closed minutes in this window are provider
                    # answers, not transport gaps. Only short, bracketed runs on a
                    # partial-venue feed are recorded; outages stay missing.
                    configured_provider = settings.active_market_data_provider.strip().lower()
                    newly_verified = timed(
                        "no_trade", record_verified_no_trade_minutes,
                        db,
                        symbol,
                        window_start,
                        window_end,
                        observed_at=observed_at,
                        provider=configured_provider,
                        feed_class="iex" if configured_provider == "alpaca_iex" else "sip",
                    )
                    # An unfilled slice is not given up on before its longer
                    # quiet runs could be judged (``_confirmed_quiet_minutes``).
                    if (futile is not None and window_index > 0 and not new_bars and not newly_verified
                            and _session_is_over(window_end, observed_at)
                            and not _quiet_runs_pending(session_bounds(window_start.astimezone(NY).date())[1], observed_at)):
                        futile[(symbol, window_start, window_end)] = next_regular_session_open(observed_at)
                index.add(datetime.fromisoformat(minute) for minute in newly_verified)
                verified_no_trade.extend(newly_verified)
                saved["rows_imported"] += persisted["rows_imported"]
                saved["duplicate_bars"] += persisted["duplicate_bars"]
                saved["out_of_order"] = saved["out_of_order"] or persisted["out_of_order"]
                provider_duplicates += duplicates
                provider_out_of_order = provider_out_of_order or out_of_order
                missing.extend(_session_missing(db, symbol, window_start, window_end, index=index))
                processed_windows.append((window_start, window_end))
                if window_index + 1 < max_windows:
                    next_window = _next_missing_window(
                        db, symbol, target_ranges, processed_windows, index=index
                    )
                    if next_window and next_window not in windows:
                        # Put a newly discovered current-session slice ahead
                        # of any older queued repair slice.
                        windows.insert(window_index + 1, next_window)
            for target_start, target_end in target_ranges:
                missing.extend(_session_missing(db, symbol, target_start, target_end, index=index))
            missing = sorted(set(missing))
            deferred_window, oldest_unresolved_interval = _repair_metadata(
                missing,
                target_ranges + windows,
            )
            result = {
                    "symbol": symbol,
                    "status": "incomplete" if missing else "complete",
                    "rows_imported": saved["rows_imported"],
                    "provider": MARKET_DATA_PROVIDER,
                    "feed_class": MARKET_DATA_FEED_CLASS,
                    "data_mode": "real-time",
                    # Filled below from one query for every symbol.
                    "exchange_timestamp": None,
                    "ingestion_timestamp": observed_at.isoformat(),
                    "latency_seconds": None,
                    "missing_intervals": missing,
                    "deferred_window": deferred_window,
                    "oldest_unresolved_interval": oldest_unresolved_interval,
                    "verified_no_trade_intervals": sorted(set(verified_no_trade)),
                    "duplicate_bars": provider_duplicates + saved["duplicate_bars"],
                    "out_of_order": provider_out_of_order or saved["out_of_order"],
                    "failure_class": "incomplete_data" if missing else None,
                    "unavailable_reason": "Missing completed regular-session intervals" if missing else None,
            }
            results.append(result)
            pending_latest.append((symbol, result))
        except Exception as exc:
            # A database error leaves the transaction unusable on PostgreSQL:
            # without this, every later symbol failed as well and the run
            # blamed the data provider. Finished symbols are already committed.
            db.rollback()
            failure_class, reason = _provider_failure(exc)
            print(f"intraday import: {symbol} failed ({failure_class}, {exc.__class__.__name__})", flush=True)
            results.append(
                {
                    "symbol": symbol,
                    "status": "unavailable",
                    "failure_class": failure_class,
                    "missing_intervals": [],
                    "deferred_window": None,
                    "oldest_unresolved_interval": None,
                    "unavailable_reason": reason,
                }
            )
    if pending_latest:
        latest_by_symbol = timed("latest", _latest_bars, db, [symbol for symbol, _ in pending_latest], index_start)
        for symbol, result in pending_latest:
            latest = latest_by_symbol.get(symbol)
            if latest is not None:
                result["exchange_timestamp"] = _aware_utc(latest.exchange_timestamp).isoformat()
                result["latency_seconds"] = (observed_at - (_aware_utc(latest.opened_at) + BAR_CADENCE)).total_seconds()
    position = {symbol: index for index, symbol in enumerate(selected)}
    results.sort(key=lambda row: position.get(row["symbol"], len(position)))
    total = time.monotonic() - run_started
    phases = ", ".join(f"{phase} {seconds:.1f}s" for phase, seconds in sorted(spent.items(), key=lambda item: -item[1]))
    print(
        f"intraday import: {total:.1f}s for {len(selected)} symbols; {phases or 'no timed work'}, "
        f"other {max(0.0, total - sum(spent.values())):.1f}s",
        flush=True,
    )
    return {
        "provider": MARKET_DATA_PROVIDER,
        "feed_class": MARKET_DATA_FEED_CLASS,
        "data_mode": "real-time",
        "cadence": "1m",
        "session": "regular",
        "adjustment_policy": "intraday_raw; daily_adjusted_close_for_training",
        "multi_symbol_prefetch": len(prefetched),
        "backfill_requests_remaining": backfill_budget,
        "results": results,
    }


def _provider_failure(exc: Exception) -> tuple[str, str]:
    """Classify provider failures without returning provider or credential details."""
    if isinstance(exc, SQLAlchemyError):
        return "database", "The app's own database could not store or read this symbol's bars"
    provider = settings.active_market_data_provider.strip().lower()
    provider_label = {
        "tradier": "Tradier production",
        "alpaca_iex": "Alpaca IEX",
        "alpaca_sip": "Alpaca SIP",
    }.get(provider, "Configured market-data")
    classified = getattr(exc, "failure_class", None)
    if classified == "authentication":
        return "authentication", f"{provider_label} market-data authentication denied"
    if classified == "entitlement":
        return "entitlement", f"{provider_label} market-data entitlement denied"
    message = str(exc).lower()
    if "credentials" in message or "not configured" in message:
        return "configuration", f"{provider_label} market-data credentials are not configured in workspace secrets"
    if "authentication" in message:
        return "authentication", f"{provider_label} market-data authentication denied"
    if "entitlement" in message:
        return "entitlement", f"Authenticated {provider_label} market-data entitlement is unavailable"
    if "tradier market-data provider" in message:
        return "configuration", f"{provider_label} market-data provider is not configured"
    if "invalid tradier" in message or "incomplete" in message or "pagination" in message:
        return "data_quality", f"{provider_label} returned invalid or incomplete bar data"
    return "availability", f"{provider_label} market-data service is unavailable"


PREFLIGHT_AUDIT_DETAIL_KEYS = (
    "symbol",
    "status",
    "execution_status",
    "failure_class",
    "unavailable_reason",
    "historical_repair_status",
    "rows_imported",
)


def _preflight_row_needs_attention(row: dict) -> bool:
    if row.get("status") not in {"ready", "complete"}:
        return True
    repair = row.get("historical_repair_status")
    return repair is not None and repair != "complete"


def _record_preflight_audit(db: Session, result: dict, *, action: str = "sip_preflight") -> dict:
    """Persist only redacted feed evidence; broker credentials never enter the payload."""
    safe_results = []
    for item in result.get("results", []):
        safe_results.append(
            {
                key: item.get(key)
                for key in (
                    "symbol",
                    "status",
                    "execution_status",
                    "failure_class",
                    "entitlement_state",
                    "exchange_timestamp",
                    "ingestion_timestamp",
                    "checked_at",
                    "latency_seconds",
                    "missing_intervals",
                    "deferred_window",
                    "oldest_unresolved_interval",
                    "historical_repair_status",
                    "historical_missing_intervals",
                    "historical_deferred_window",
                    "historical_oldest_unresolved_interval",
                    "historical_repair_warning",
                    "rows_imported",
                    "unavailable_reason",
                )
                if key in item
            }
        )
    payload = {
        key: result.get(key)
        for key in (
            "provider",
            "feed_class",
            "data_mode",
            "cadence",
            "session",
            "adjustment_policy",
            "checked_at",
            "symbols",
            "status",
            "ready",
            "failure_class",
            "reason",
            "next_regular_session_open",
            "next_regular_session_gap",
            "collection_scope",
            "execution_eligible",
        )
        if key in result
    }
    payload["results"] = safe_results
    # The audit row keeps a compact summary (counts, non-ready symbols and a
    # digest of the full redacted result); the caller still gets the full
    # per-symbol result.
    payload = compact_payload(
        payload,
        needs_attention=_preflight_row_needs_attention,
        detail_keys=PREFLIGHT_AUDIT_DETAIL_KEYS,
    )
    write_audit_log(
        db,
        event_type="market_data",
        action=action,
        status=result.get("status", "blocked"),
        message=result.get("reason") or "Authenticated Tradier production market-data preflight completed",
        entity_type="intraday_feed",
        payload=payload,
    )
    return result


def collect_scheduled_intraday(db: Session, symbols: list[str] | None = None, *, now: datetime | None = None) -> dict:
    """Repair trusted intraday history during closed hours without readiness."""
    observed = _aware_utc(now or datetime.now(UTC))
    bounds = session_bounds(observed.astimezone(NY).date())
    regular_session_open = bool(bounds and bounds[0] <= observed < bounds[1])
    post_close = not regular_session_open and _completed_session_bounds(observed) is not None
    configured_provider = settings.active_market_data_provider.strip().lower()
    configured = configured_provider == MARKET_DATA_PROVIDER and bool(
        settings.tradier_market_data_api_key.get_secret_value()
        if configured_provider == "tradier"
        else settings.research_alpaca_credentials()[0]
    )
    if not post_close or not configured:
        return preflight_intraday(db, symbols, now=observed)
    # Historical maintenance also feeds the independent scalp-research lane;
    # it must not silently omit symbols that are research-only for execution.
    selected = [_symbol(value) for value in (symbols or sorted(intraday_symbols()))]
    result = ingest_intraday(db, selected, now=observed, skip_answered_repairs=True)
    complete = bool(result["results"]) and all(row["status"] == "complete" for row in result["results"])
    return _record_preflight_audit(db, {
        **result, "checked_at": observed.isoformat(), "symbols": selected,
        "status": "complete" if complete else "incomplete", "ready": False,
        "execution_eligible": False, "collection_scope": "post_close_repair",
        "reason": "Post-close data repair only; regular-session preflight is required for trading",
        "next_regular_session_open": next_regular_session_open(observed).isoformat(),
    }, action="sip_post_close_collection")


def preflight_intraday(
    db: Session,
    symbols: list[str] | None = None,
    *,
    now: datetime | None = None,
) -> dict:
    """Run a bounded authenticated intraday ingestion probe and aggregate readiness.

    This deliberately requires an active NYSE regular session. Cached data from a
    prior session, delayed data, and data from another feed cannot make a resume
    preflight pass.
    """
    selected = [_symbol(value) for value in (symbols or settings.paper_execution_symbols)]
    observed_at = _aware_utc(now or datetime.now(UTC))
    bounds = session_bounds(observed_at.astimezone(NY).date())
    regular_session_open = bounds is not None and bounds[0] <= observed_at < bounds[1]
    next_open = None if regular_session_open else next_regular_session_open(observed_at)
    base = {
        "provider": MARKET_DATA_PROVIDER,
        "feed_class": MARKET_DATA_FEED_CLASS,
        "data_mode": "real-time",
        "cadence": "1m",
        "session": "regular",
        "adjustment_policy": "intraday_raw; daily_adjusted_close_for_training",
        "checked_at": observed_at.isoformat(),
        "symbols": selected,
        "next_regular_session_open": next_open.isoformat() if next_open else None,
        "next_regular_session_gap": (
            next_regular_session_gap(observed_at, next_open) if next_open else None
        ),
    }
    configured_provider = settings.active_market_data_provider.strip().lower()
    if configured_provider not in {"tradier", "alpaca_iex", "alpaca_sip"}:
        return _record_preflight_audit(db, {
            **base,
            "status": "blocked",
            "ready": False,
            "failure_class": "configuration",
            "reason": "Configured market-data provider is not supported",
            "results": [
                {
                    "symbol": symbol,
                    "status": "unavailable",
                    "failure_class": "configuration",
                    "unavailable_reason": "Configured market-data provider is not supported",
                    "missing_intervals": [],
                    "deferred_window": None,
                    "oldest_unresolved_interval": None,
                }
                for symbol in selected
            ],
        })
    execution_eligible = (
        configured_provider == "tradier"
        or (
            configured_provider in {"alpaca_iex", "alpaca_sip"}
            and settings.active_paper_broker == "alpaca_paper"
            and not settings.allow_live_trading
        )
    )
    if configured_provider in {"alpaca_iex", "alpaca_sip"} and not execution_eligible:
        return _record_preflight_audit(db, {
            **base,
            "status": "blocked",
            "ready": False,
            "execution_eligible": False,
            "failure_class": "configuration",
            "reason": "Alpaca intraday feeds are restricted to live-disabled Alpaca paper operation",
            "results": [],
        })
    market_data_key = (
        settings.tradier_market_data_api_key.get_secret_value()
        if configured_provider == "tradier"
        else settings.research_alpaca_credentials()[0]
    )
    if not market_data_key:
        return _record_preflight_audit(db, {
            **base,
            "status": "blocked",
            "ready": False,
            "failure_class": "configuration",
            "reason": "Configured market-data credentials are not available in workspace secrets",
            "results": [
                {
                    "symbol": symbol,
                    "status": "unavailable",
                    "failure_class": "configuration",
                    "unavailable_reason": "Configured market-data credentials are not available in workspace secrets",
                    "missing_intervals": [],
                    "deferred_window": None,
                    "oldest_unresolved_interval": None,
                }
                for symbol in selected
            ],
        })
    if not regular_session_open:
        reason = "Regular-session authenticated preflight is required"
        return _record_preflight_audit(db, {
            **base,
            "status": "blocked",
            "ready": False,
            "failure_class": "timing",
            "reason": reason,
            "results": [
                {
                    "symbol": symbol,
                    "status": "out_of_session",
                    "failure_class": "timing",
                    "unavailable_reason": reason,
                    "missing_intervals": [],
                    "deferred_window": None,
                    "oldest_unresolved_interval": None,
                }
                for symbol in selected
            ],
        })

    # The slow book's ETFs (passive arm VOO/SGOV) are not execution symbols,
    # but the book sizes its orders from their newest minute bar. Ingest them
    # in the same batch on the scheduled run; they never enter the readiness
    # check below, so a gap in them cannot block the rest of trading.
    # (2026-11-09: tranche 1 was blocked "no fresh reference price for SGOV,
    # VOO" because only execution symbols were ingested during the session.)
    book_only = _book_only_symbols(selected) if symbols is None else []
    # So are the symbols traded outside the configured list: news-discovered
    # names, exploration-lane names and hedge instruments. The cycle may buy
    # them only on a minute bar under two minutes old, but this run fetched
    # the execution list alone, so their bars came from the half-hourly
    # self-healing repair and they were tradable for a few minutes in thirty.
    # (2026-11-16: NOC, admitted 11:10 ET, was ingested four times all
    # session, each on the half hour; SPY every minute.) Like the book's ETFs
    # they stay out of the readiness check below.
    feed_only = _feed_only_symbols(selected + book_only, observed_at) if symbols is None else []
    ingest_started = time.monotonic()
    ingestion = ingest_intraday(
        db, selected + book_only + feed_only, now=observed_at,
        backfill_time_budget_seconds=settings.intraday_backfill_session_time_budget_seconds,
        # Only the every-minute run; an operator's or a trial's own probe, and
        # the half-hourly self-healing repair, still ask for every gap.
        skip_answered_repairs=symbols is None,
    )
    status_started = time.monotonic()
    ingestion_by_symbol = {item["symbol"]: item for item in ingestion["results"]}
    try:
        # One read for the whole universe: a symbol at a time was three round
        # trips each, about 15 s of every in-session run for 50 symbols.
        statuses = feed_statuses(db, selected, now=observed_at)
    except Exception:
        db.rollback()
        statuses = {}  # each symbol is then asked, and reports its own failure
    results = []
    for symbol in selected:
        imported = ingestion_by_symbol.get(symbol, {})
        try:
            status = statuses.get(symbol) or feed_status(db, symbol, now=observed_at)
            result = {
                **status,
                "exchange_timestamp": (
                    status["exchange_timestamp"].isoformat()
                    if status.get("exchange_timestamp")
                    else None
                ),
                "ingestion_timestamp": (
                    status["ingestion_timestamp"].isoformat()
                    if status.get("ingestion_timestamp")
                    else None
                ),
                "checked_at": (
                    status["checked_at"].isoformat()
                    if status.get("checked_at")
                    else observed_at.isoformat()
                ),
                "rows_imported": imported.get("rows_imported", 0),
            }
            if imported.get("status") == "unavailable":
                result["status"] = imported["status"]
                result["failure_class"] = imported.get("failure_class") or {
                    "incomplete": "incomplete_data",
                    "stale": "stale_data",
                }.get(imported["status"], "availability")
                result["unavailable_reason"] = imported.get(
                    "unavailable_reason"
                ) or "Authenticated Tradier production market-data ingestion did not complete"
                result["missing_intervals"] = imported.get(
                    "missing_intervals",
                    result.get("missing_intervals", []),
                )
                result["deferred_window"] = imported.get(
                    "deferred_window",
                    result.get("deferred_window"),
                )
                result["oldest_unresolved_interval"] = imported.get(
                    "oldest_unresolved_interval",
                    result.get("oldest_unresolved_interval"),
                )
            elif imported.get("status") == "incomplete":
                # Session repair can report an older unresolved gap while the
                # current authenticated session is complete. Keep that fact
                # visible for research and recovery, but do not let it
                # masquerade as a current-session execution failure.
                result["historical_repair_status"] = "incomplete"
                result["historical_missing_intervals"] = imported.get(
                    "missing_intervals", []
                )
                result["historical_deferred_window"] = imported.get(
                    "deferred_window"
                )
                result["historical_oldest_unresolved_interval"] = imported.get(
                    "oldest_unresolved_interval"
                )
                result["historical_repair_warning"] = (
                    "Historical session gaps remain unresolved; current-session "
                    "execution feed is evaluated separately."
                )
                if result["status"] != "ready":
                    result["status"] = imported["status"]
                    result["failure_class"] = imported.get(
                        "failure_class", "incomplete_data"
                    )
                    result["unavailable_reason"] = imported.get(
                        "unavailable_reason"
                    ) or "Authenticated market-data ingestion did not complete"
                    result["missing_intervals"] = imported.get(
                        "missing_intervals", result.get("missing_intervals", [])
                    )
                    result["deferred_window"] = imported.get(
                        "deferred_window", result.get("deferred_window")
                    )
                    result["oldest_unresolved_interval"] = imported.get(
                        "oldest_unresolved_interval",
                        result.get("oldest_unresolved_interval"),
                    )
            if result["status"] != "ready":
                result.setdefault(
                    "failure_class",
                    {
                        "incomplete": "incomplete_data",
                        "stale": "stale_data",
                    }.get(result["status"], "availability"),
                )
        except Exception as exc:
            db.rollback()
            failure_class, reason = _provider_failure(exc)
            result = {
                "symbol": symbol,
                "status": "unavailable",
                "failure_class": failure_class,
                "unavailable_reason": reason,
                "missing_intervals": imported.get("missing_intervals", []),
                "deferred_window": imported.get("deferred_window"),
                "oldest_unresolved_interval": imported.get("oldest_unresolved_interval"),
                "rows_imported": imported.get("rows_imported", 0),
            }
        results.append(result)

    failed = [item for item in results if item.get("status") != "ready"]
    finished = time.monotonic()
    return _record_preflight_audit(db, {
        **base,
        # Where the minute goes (fetch + repair + upserts vs per-symbol status).
        "timing_ms": {"ingest": round((status_started - ingest_started) * 1000),
                      "status": round((finished - status_started) * 1000)},
        "status": "ready" if not failed else "blocked",
        "ready": not failed,
        "failure_class": failed[0].get("failure_class") if failed else None,
        "reason": None if not failed else (
            f"{failed[0]['symbol']}: "
            f"{failed[0].get('unavailable_reason') or failed[0].get('status')}"
        ),
        "results": results,
        "execution_eligible": execution_eligible,
        **({"book_symbols": [
            {"symbol": symbol,
             "status": ingestion_by_symbol.get(symbol, {}).get("status", "missing"),
             "rows_imported": ingestion_by_symbol.get(symbol, {}).get("rows_imported", 0)}
            for symbol in book_only
        ]} if book_only else {}),
        **({"feed_only_symbols": [
            {"symbol": symbol,
             "status": ingestion_by_symbol.get(symbol, {}).get("status", "missing"),
             "rows_imported": ingestion_by_symbol.get(symbol, {}).get("rows_imported", 0)}
            for symbol in feed_only
        ]} if feed_only else {}),
    })


def _book_only_symbols(selected: list[str]) -> list[str]:
    """Slow-book symbols not already in ``selected``; never raises (an empty list on any error)."""
    try:
        from app.services.trading_universe import target_weight_symbols

        chosen = set(selected)
        return sorted(_symbol(value) for value in target_weight_symbols() if _symbol(value) not in chosen)
    except Exception:
        return []


# The in-session run is scheduled every minute and must finish inside it, or
# every symbol falls back to a bar every second minute. News discovery admits
# at most ``news_discovery_max_symbols`` (8 by default, 15 at most); an open
# exploration lane can add dozens. Past this many, the extra symbols take
# turns, a different window each minute, so the execution list keeps its pace.
FEED_ONLY_SYMBOLS_PER_RUN = 15


def _feed_only_symbols(already: list[str], observed_at: datetime) -> list[str]:
    """Symbols traded outside the configured execution list that ``already`` lacks.

    News-discovered symbols (admitted or still held), exploration-lane names
    and admitted hedge instruments. Each source is read on its own and never
    raises: one that fails leaves the others. At most
    ``FEED_ONLY_SYMBOLS_PER_RUN`` are returned; beyond that the window moves
    on by that many each minute.
    """
    from app.services import trading_universe

    chosen = set(already)
    extra: set[str] = set()
    for source in (trading_universe.discovered_symbols, trading_universe.exploration_lane_symbols,
                   trading_universe.hedge_symbols):
        try:
            extra.update(_symbol(value) for value in source())
        except Exception:
            continue
    ordered = sorted(extra - chosen)
    if len(ordered) <= FEED_ONLY_SYMBOLS_PER_RUN:
        return ordered
    minute = int(_aware_utc(observed_at).timestamp() // 60)
    start = (minute * FEED_ONLY_SYMBOLS_PER_RUN) % len(ordered)
    return sorted((ordered + ordered)[start:start + FEED_ONLY_SYMBOLS_PER_RUN])


def publication_lag_allowance() -> timedelta:
    """Provider publication lag tolerated beyond the late-trade allowance."""
    try:
        seconds = int(getattr(settings, "intraday_publication_lag_seconds", 0) or 0)
    except (TypeError, ValueError):
        seconds = 0
    return timedelta(seconds=min(max(seconds, 0), 300))


def _feed_window(observed_at: datetime):
    """The session a feed status judges at ``observed_at``.

    Returns ``(market_open, target_bounds, current_end, expected_end,
    publication_lag)``; it depends on the clock only, so it is the same for
    every symbol of one pass.
    """
    local_now = observed_at.astimezone(NY)
    bounds = session_bounds(local_now.date())
    market_open = bounds is not None and bounds[0] <= observed_at < bounds[1] + LATE_TRADE_ALLOWANCE
    after_session = bounds is not None and observed_at >= bounds[1] + LATE_TRADE_ALLOWANCE
    target_day = local_now.date() if market_open or after_session else _previous_session(local_now.date())
    target_bounds = session_bounds(target_day)
    assert target_bounds is not None

    publication_lag = publication_lag_allowance()
    if market_open:
        # ``current_end``: the newest minute that has closed and is past the
        # late-trade allowance. A stored bar at or after it cannot be complete.
        current_end = min(
            target_bounds[1],
            (observed_at - BAR_CADENCE - LATE_TRADE_ALLOWANCE).replace(second=0, microsecond=0)
            + BAR_CADENCE,
        )
        # ``expected_end``: the newest minute the provider has normally
        # published. Readiness and gap accounting use this, so a bar inside its
        # normal publication lag is not reported as missing or stale.
        expected_end = min(
            current_end,
            (observed_at - BAR_CADENCE - LATE_TRADE_ALLOWANCE - publication_lag).replace(second=0, microsecond=0)
            + BAR_CADENCE,
        )
    else:
        current_end = expected_end = target_bounds[1]
    return market_open, target_bounds, current_end, expected_end, publication_lag


def feed_status(db: Session, symbol: str, *, now: datetime | None = None, _inputs: tuple | None = None) -> dict:
    """One symbol's intraday feed state.

    ``_inputs`` is for ``feed_statuses`` only: the newest bar of the judged
    session and the stored bar and no-trade minutes of its expected window,
    already read for every symbol at once.
    """
    symbol = _symbol(symbol)
    observed_at = _aware_utc(now or datetime.now(UTC))
    market_open, target_bounds, current_end, expected_end, publication_lag = _feed_window(observed_at)
    window_started = expected_end > target_bounds[0]
    if _inputs is None:
        latest = (
            db.query(IntradayBar)
            .filter(
                IntradayBar.symbol == symbol,
                IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.feed_class == MARKET_DATA_FEED_CLASS,
                IntradayBar.opened_at >= target_bounds[0],
                IntradayBar.opened_at < target_bounds[1],
            )
            .order_by(IntradayBar.opened_at.desc())
            .first()
        )
        bar_minutes = _bar_minutes(db, symbol, target_bounds[0], expected_end) if window_started else set()
        no_trade_minutes = (
            _verified_no_trade_minutes(db, symbol, target_bounds[0], expected_end) if window_started else set()
        )
    else:
        latest, bar_minutes, no_trade_minutes = _inputs
    missing = (
        _missing_minutes(bar_minutes | no_trade_minutes, target_bounds[0], expected_end)
        if window_started
        else []
    )
    configured_provider = settings.active_market_data_provider.strip().lower()
    configured = bool(
        settings.tradier_market_data_api_key.get_secret_value()
        if configured_provider == "tradier"
        else settings.research_alpaca_credentials()[0]
    )
    # Ingestion time proves only that bytes were stored. Entitlement evidence
    # must come from a successful authenticated provider refresh.
    verification_timestamp = latest.last_verified_at if latest is not None else None
    verification_age = (
        observed_at - _aware_utc(verification_timestamp)
        if verification_timestamp is not None
        else None
    )
    entitlement_verified = bool(
        configured
        and verification_age is not None
        and timedelta(0) <= verification_age <= entitlement_max_age(observed_at)
    )
    base = {
        "symbol": symbol,
        "provider": MARKET_DATA_PROVIDER,
        "feed_class": MARKET_DATA_FEED_CLASS,
        "data_mode": "real-time",
        "timeframe": "1m",
        "session": "regular",
        "execution_eligible": MARKET_DATA_EXECUTION_ELIGIBLE,
        "entitlement_configured": configured,
        "entitlement_state": (
            "verified" if entitlement_verified else "unverified" if configured else "not_configured"
        ),
        "exchange_timestamp": _aware_utc(latest.exchange_timestamp) if latest else None,
        "ingestion_timestamp": _aware_utc(verification_timestamp) if verification_timestamp else None,
        "latency_seconds": (
            _aware_utc(latest.ingested_at) - (_aware_utc(latest.opened_at) + BAR_CADENCE)
        ).total_seconds() if latest else None,
        "missing_intervals": missing,
        "deferred_window": (
            {
                "start": missing[0],
                "end": min(
                    expected_end,
                    datetime.fromisoformat(missing[0]) + INTRADAY_BACKFILL_WINDOW,
                ).isoformat(),
            }
            if missing
            else None
        ),
        "oldest_unresolved_interval": missing[0] if missing else None,
        # Provider-verified no-trade minutes are excluded from missing
        # intervals; they are listed so operators can audit every exclusion.
        "verified_no_trade_intervals": sorted(value.isoformat() for value in no_trade_minutes),
        "checked_at": observed_at,
        "publication_lag_seconds": int(publication_lag.total_seconds()),
        "expected_latest_open": (expected_end - BAR_CADENCE).isoformat() if market_open else None,
        "adjustment_policy": "intraday_raw; daily_adjusted_close_for_training",
    }
    if not configured:
        return {
            **base,
            "status": "unavailable",
            "execution_status": "unavailable",
            "failure_class": "configuration",
            "unavailable_reason": "Configured market-data credentials are not available in workspace secrets",
        }
    if not entitlement_verified:
        return {
            **base,
            "status": "unavailable",
            "execution_status": "unavailable",
            "failure_class": "entitlement",
            "unavailable_reason": "Configured market-data entitlement has not been verified by a recent authenticated ingestion",
        }
    execution_status = "market_closed"
    if market_open:
        # Ready when the newest bar is at or past the newest normally published
        # minute (a bar that arrived early is fine). It must still be a
        # completed minute.
        execution_status = (
            "ready"
            if latest and expected_end - BAR_CADENCE <= _aware_utc(latest.opened_at) < current_end
            else "stale"
        )
    if market_open and latest and _aware_utc(latest.opened_at) >= current_end:
        return {
            **base,
            "status": "stale",
            "execution_status": execution_status,
            "failure_class": "stale_data",
            "unavailable_reason": "Future regular-session observation cannot satisfy the current bar boundary",
        }
    if missing:
        return {
            **base,
            "status": "incomplete",
            "execution_status": execution_status,
            "failure_class": "incomplete_data",
            "unavailable_reason": "Missing completed regular-session intervals",
        }
    if not latest:
        return {
            **base,
            "status": "unavailable",
            "execution_status": "unavailable",
            "failure_class": "availability",
            "unavailable_reason": f"No completed {MARKET_DATA_PROVIDER} bars are persisted",
        }
    if not market_open:
        return {**base, "status": "market_closed", "execution_status": "market_closed", "unavailable_reason": None}
    expected_latest_open = expected_end - BAR_CADENCE
    freshness = (expected_latest_open - _aware_utc(latest.opened_at)).total_seconds()
    if freshness > 0:
        return {
            **base,
            "status": "stale",
            "execution_status": execution_status,
            "failure_class": "stale_data",
            "unavailable_reason": (
                "Latest completed bar is older than the 60-second delay limit plus the "
                f"{int(publication_lag.total_seconds())}-second provider publication allowance"
            ),
        }
    return {**base, "status": "ready", "execution_status": "ready", "unavailable_reason": None}


def feed_statuses(db: Session, symbols: list[str], *, now: datetime | None = None) -> dict[str, dict]:
    """``feed_status`` for many symbols at one instant, in three queries.

    A per-symbol loop reads the database three times a symbol; over the
    execution universe that was 16 s of every readiness build and of every
    monitoring pass on the hosted database. The decision itself is
    ``feed_status``'s: this only reads its inputs for all symbols together.
    Symbols outside the intraday universe are left out, so a caller asks
    ``feed_status`` for those and gets its error as before.
    """
    observed_at = _aware_utc(now or datetime.now(UTC))
    universe = intraday_symbols()
    selected = list(dict.fromkeys(
        value for value in (symbol.strip().upper() for symbol in symbols) if value in universe
    ))
    if not selected:
        return {}
    _market_open, target_bounds, _current_end, expected_end, _lag = _feed_window(observed_at)
    newest = (
        db.query(IntradayBar.symbol.label("symbol"), func.max(IntradayBar.opened_at).label("opened_at"))
        .filter(
            IntradayBar.symbol.in_(selected),
            IntradayBar.timeframe == "1m",
            IntradayBar.provider == MARKET_DATA_PROVIDER,
            IntradayBar.feed_class == MARKET_DATA_FEED_CLASS,
            IntradayBar.opened_at >= target_bounds[0],
            IntradayBar.opened_at < target_bounds[1],
        )
        .group_by(IntradayBar.symbol)
        .subquery()
    )
    latest = {
        row.symbol: row
        for row in db.query(
            IntradayBar.symbol, IntradayBar.opened_at, IntradayBar.exchange_timestamp,
            IntradayBar.ingested_at, IntradayBar.last_verified_at,
        )
        .join(newest, (IntradayBar.symbol == newest.c.symbol) & (IntradayBar.opened_at == newest.c.opened_at))
        .filter(
            IntradayBar.timeframe == "1m",
            IntradayBar.provider == MARKET_DATA_PROVIDER,
            IntradayBar.feed_class == MARKET_DATA_FEED_CLASS,
        )
        .all()
    }
    bar_minutes: dict[str, set[datetime]] = {symbol: set() for symbol in selected}
    no_trade_minutes: dict[str, set[datetime]] = {symbol: set() for symbol in selected}
    if expected_end > target_bounds[0]:
        for symbol, opened_at in (
            db.query(IntradayBar.symbol, IntradayBar.opened_at)
            .filter(
                IntradayBar.symbol.in_(selected),
                IntradayBar.timeframe == "1m",
                IntradayBar.provider == MARKET_DATA_PROVIDER,
                IntradayBar.opened_at >= target_bounds[0],
                IntradayBar.opened_at < expected_end,
            )
            .all()
        ):
            bar_minutes[symbol].add(_aware_utc(opened_at))
        if MARKET_DATA_FEED_CLASS in NO_TRADE_VERIFIABLE_FEEDS:
            for symbol, opened_at in (
                db.query(IntradayNoTradeInterval.symbol, IntradayNoTradeInterval.opened_at)
                .filter(
                    IntradayNoTradeInterval.symbol.in_(selected),
                    IntradayNoTradeInterval.timeframe == "1m",
                    IntradayNoTradeInterval.provider == MARKET_DATA_PROVIDER,
                    IntradayNoTradeInterval.feed_class == MARKET_DATA_FEED_CLASS,
                    IntradayNoTradeInterval.opened_at >= target_bounds[0],
                    IntradayNoTradeInterval.opened_at < expected_end,
                )
                .all()
            ):
                no_trade_minutes[symbol].add(_aware_utc(opened_at))
    return {
        symbol: feed_status(
            db, symbol, now=observed_at,
            _inputs=(latest.get(symbol), bar_minutes[symbol], no_trade_minutes[symbol]),
        )
        for symbol in selected
    }
