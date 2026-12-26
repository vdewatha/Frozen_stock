from __future__ import annotations

import json
import time
import re
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from urllib.request import Request, urlopen
from urllib.parse import quote as urlquote, urlencode
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf
from sqlalchemy import and_, case, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Asset, MarketPrice


def _clean_symbol(symbol: str) -> str:
    return symbol.strip().upper()


def _provider_symbol(symbol: str) -> str:
    symbol = _clean_symbol(symbol)
    if not re.fullmatch(r"\^?[A-Z0-9][A-Z0-9.=-]{0,23}", symbol):
        raise ValueError("Invalid Yahoo provider symbol")
    return symbol


# A US-listed share or fund (SPY, BRK-B, BRK.B). Indices (^VIX), currencies
# (EURUSD=X), futures (ES=F) and crypto (BTC-USD) trade on other clocks.
_US_LISTED_SYMBOL = re.compile(r"[A-Z]{1,5}(?:[.-][A-Z])?")
_NEW_YORK = ZoneInfo("America/New_York")
# The regular session ends at 16:00 New York time (13:00 on half days); half
# an hour later the closing prints are in and the day's bar is finished.
US_DAILY_BAR_READY = dt_time(16, 30)


def _first_unfinished_day(clock: datetime, symbol: str | None) -> pd.Timestamp:
    """Midnight UTC of the first calendar day whose daily bar is not finished.

    For a US-listed symbol today's bar is finished once it is 16:30 in New
    York, so the 17:15 import stores it and the evening jobs read today's
    close.  Before that, and for every other symbol, a bar is finished only
    once its UTC day is over.
    """
    utc_day = pd.Timestamp(clock).tz_convert("UTC").normalize()
    if symbol is None or not _US_LISTED_SYMBOL.fullmatch(symbol):
        return utc_day
    local = clock.astimezone(_NEW_YORK)
    ready_through = local.date() if local.time() >= US_DAILY_BAR_READY else local.date() - timedelta(days=1)
    return pd.Timestamp(ready_through + timedelta(days=1), tz="UTC")


def _validated_provider_frame(
    frame: pd.DataFrame, *, as_of: datetime | None = None, symbol: str | None = None,
) -> pd.DataFrame:
    """Reject incomplete OHLCV rows; adjusted close alone may use raw close.

    Missing adjusted close means no adjustment information is available, not
    an invented OHLC observation. Corporate-action normalization remains separate.
    Unfinished daily bars are withheld: see ``_first_unfinished_day``. This is
    a wall-clock rule, not an exchange-session calendar.
    """
    required = ["date", "open", "high", "low", "close", "volume"]
    if frame.empty or not set(required).issubset(frame.columns) or frame.columns.duplicated().any():
        return pd.DataFrame()
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"], utc=True, errors="coerce")
    clock = as_of if as_of is not None else datetime.now(timezone.utc)
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError("Provider validation clock must be timezone aware")
    cutoff = _first_unfinished_day(clock, symbol)
    for column in required[1:]:
        # Boolean fields are not market observations.
        frame[column] = frame[column].map(lambda value: np.nan if isinstance(value, bool) else value)
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    values = frame[required[1:]]
    valid = frame["date"].notna() & np.isfinite(values).all(axis=1)
    valid &= frame["date"] < cutoff
    valid &= (values[["open", "high", "low", "close"]] > 0).all(axis=1) & (values.volume >= 0) & (values.volume % 1 == 0)
    valid &= values.high >= values[["open", "close", "low"]].max(axis=1)
    valid &= values.low <= values[["open", "close", "high"]].min(axis=1)
    frame = frame.loc[valid].copy()
    if frame.empty:
        return pd.DataFrame()
    if "adjusted_close" not in frame:
        frame["adjusted_close"] = frame["close"]
    else:
        adjusted = pd.to_numeric(frame["adjusted_close"], errors="coerce")
        frame["adjusted_close"] = adjusted.where(np.isfinite(adjusted) & (adjusted > 0), frame["close"])
    frame["date"] = frame["date"].dt.date
    if frame["date"].duplicated().any() or not frame["date"].is_monotonic_increasing:
        return pd.DataFrame()
    return frame[["date", "open", "high", "low", "close", "adjusted_close", "volume"]]


def _price_row_to_dict(row: MarketPrice) -> dict:
    return {
        "date": str(row.price_date),
        "open": float(row.open or 0),
        "high": float(row.high or 0),
        "low": float(row.low or 0),
        "close": float(row.close or 0),
        "adjusted_close": float(row.adjusted_close or row.close or 0),
        "volume": int(row.volume or 0),
        "source": row.source or "unknown",
    }


def fetch_yfinance_prices(symbol: str, period: str = "5y") -> pd.DataFrame:
    symbol = _provider_symbol(symbol)
    try:
        frame = yf.download(symbol, period=period, auto_adjust=False, progress=False, threads=False)
    except Exception:
        return pd.DataFrame()
    if frame.empty:
        return pd.DataFrame()
    if isinstance(frame.columns, pd.MultiIndex):
        if frame.columns.nlevels != 2 or set(frame.columns.get_level_values(1)) != {symbol}:
            return pd.DataFrame()
        frame.columns = frame.columns.get_level_values(0)
    frame = frame.reset_index()
    frame.columns = [str(column).lower().replace(" ", "_") for column in frame.columns]
    rename = {"adj_close": "adjusted_close"}
    frame = frame.rename(columns=rename)
    return _validated_provider_frame(frame, symbol=symbol)


def _period_to_days(period: str) -> int:
    normalized = (period or "5y").strip().lower()
    if normalized.endswith("y") and normalized[:-1].isdigit():
        return max(1, int(normalized[:-1]) * 365)
    if normalized.endswith("mo") and normalized[:-2].isdigit():
        return max(1, int(normalized[:-2]) * 31)
    if normalized.endswith("d") and normalized[:-1].isdigit():
        return max(1, int(normalized[:-1]))
    return 365 * 2


def _coverage_days(frame: pd.DataFrame) -> int:
    if frame.empty or "date" not in frame:
        return 0
    dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
    if dates.empty:
        return 0
    return max(0, int((dates.max() - dates.min()).days))


def _needs_longer_history(frame: pd.DataFrame, period: str) -> bool:
    requested_days = _period_to_days(period)
    # Allow a small amount of provider/session variation while rejecting a
    # nominally successful response that covers only a much shorter window.
    return not frame.empty and _coverage_days(frame) < int(requested_days * 0.75)


def fetch_yahoo_chart_prices(symbol: str, period: str = "5y") -> pd.DataFrame:
    symbol = _provider_symbol(symbol)
    period2 = int(time.time())
    period1 = period2 - (_period_to_days(period) * 24 * 60 * 60)
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urlquote(symbol, safe='')}"
        f"?period1={period1}&period2={period2}&interval=1d&events=history&includeAdjustedClose=true"
    )
    request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except Exception:
        return pd.DataFrame()

    try:
        chart = payload["chart"]
        if chart.get("error"):
            return pd.DataFrame()
        results = chart["result"]
        if not isinstance(results, list) or len(results) != 1:
            return pd.DataFrame()
        result = results[0]
        meta = result["meta"]
        if meta.get("symbol") != symbol or meta.get("dataGranularity") != "1d":
            return pd.DataFrame()
        timestamps = result["timestamp"]
        quotes = result["indicators"]["quote"]
        if not isinstance(timestamps, list) or not timestamps or len(quotes) != 1:
            return pd.DataFrame()
        quote = quotes[0]
        if any(not isinstance(quote.get(key), list) or len(quote[key]) != len(timestamps) for key in ("open", "high", "low", "close", "volume")):
            return pd.DataFrame()
        adjusted = ((result["indicators"].get("adjclose") or [{}])[0]).get("adjclose") or []
        if not isinstance(adjusted, list):
            return pd.DataFrame()
    except (KeyError, TypeError, AttributeError, IndexError):
        return pd.DataFrame()

    def value_at(values: list, index: int, default=None):
        return values[index] if index < len(values) else default

    open_values = quote.get("open") or []
    high_values = quote.get("high") or []
    low_values = quote.get("low") or []
    close_values = quote.get("close") or []
    volume_values = quote.get("volume") or []
    rows = []
    for index, timestamp in enumerate(timestamps):
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or not np.isfinite(timestamp):
            continue
        try:
            candle_date = datetime.fromtimestamp(timestamp, timezone.utc).date()
        except (ValueError, OverflowError, OSError):
            continue
        close = value_at(close_values, index)
        rows.append(
            {
                "date": candle_date,
                "open": value_at(open_values, index),
                "high": value_at(high_values, index),
                "low": value_at(low_values, index),
                "close": close,
                "adjusted_close": adjusted[index] if index < len(adjusted) and adjusted[index] is not None else close,
                "volume": value_at(volume_values, index),
            }
        )
    return _validated_provider_frame(pd.DataFrame(rows), symbol=symbol)


# The free Alpaca plan serves consolidated (SIP) bars only for queries that
# end at least 15 minutes ago; one minute of margin.
SIP_DAILY_DELAY_MINUTES = 16


def fetch_alpaca_iex_daily_prices(symbol: str, period: str = "5y") -> pd.DataFrame:
    """Fetch real daily research bars when Yahoo is unavailable.

    This is a read-only Alpaca market-data request using the paper-scoped
    research credentials. IEX daily bars are valid historical observations
    for research, but they do not satisfy the separate consolidated intraday
    execution gate. IEX carries about 3% of US volume, so its daily open,
    high, low and close are a sample of the tape: ``import_market_prices``
    tries the delayed consolidated bars (``fetch_alpaca_sip_daily_prices``)
    first and keeps this only as the last resort.
    """
    return _fetch_alpaca_daily_prices(symbol, period, feed="iex")


def fetch_alpaca_sip_daily_prices(symbol: str, period: str = "5y") -> pd.DataFrame:
    """Consolidated (SIP) daily bars from Alpaca's free plan, 15-minute delayed.

    Same read-only request and validation as the IEX fallback, with
    ``feed=sip`` and the query end held ``SIP_DAILY_DELAY_MINUTES`` behind now
    (the plan rejects anything more recent).  These are the same tape the
    yfinance history and the broker's stop elections use.
    """
    return _fetch_alpaca_daily_prices(symbol, period, feed="sip")


def _fetch_alpaca_daily_prices(symbol: str, period: str, *, feed: str) -> pd.DataFrame:
    if feed not in {"iex", "sip"}:
        raise ValueError("Unsupported Alpaca daily feed")
    symbol = _provider_symbol(symbol)
    key, secret = settings.research_alpaca_credentials()
    if not key or not secret:
        return pd.DataFrame()
    end = datetime.now(timezone.utc)
    if feed == "sip":
        end = (end - timedelta(minutes=SIP_DAILY_DELAY_MINUTES)).replace(second=0, microsecond=0)
    start = end - pd.Timedelta(days=_period_to_days(period) + 10).to_pytimedelta()
    bars: list[dict] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(10):
        query = {
            "symbols": symbol,
            "timeframe": "1Day",
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": end.isoformat().replace("+00:00", "Z"),
            "adjustment": "all",
            "feed": feed,
            "limit": "1000",
        }
        if page_token:
            query["page_token"] = page_token
        params = urlencode(query)
        request = Request(
            f"https://data.alpaca.markets/v2/stocks/bars?{params}",
            headers={
                "APCA-API-KEY-ID": key,
                "APCA-API-SECRET-KEY": secret,
                "Accept": "application/json",
            },
        )
        try:
            with urlopen(request, timeout=20) as response:
                payload = json.load(response)
        except Exception:
            return pd.DataFrame()
        if not isinstance(payload, dict) or not isinstance(payload.get("bars"), dict):
            return pd.DataFrame()
        page_bars = payload["bars"].get(symbol)
        if not isinstance(page_bars, list) or any(not isinstance(item, dict) for item in page_bars):
            return pd.DataFrame()
        bars.extend(page_bars)
        page_token = payload.get("next_page_token")
        if page_token is None or page_token == "":
            break
        if not isinstance(page_token, str) or page_token in seen_tokens:
            return pd.DataFrame()
        seen_tokens.add(page_token)
    else:
        # Reaching the bound with another page pending is not complete history.
        return pd.DataFrame()
    if not bars:
        return pd.DataFrame()
    rows = []
    for bar in bars:
        if not isinstance(bar, dict) or not isinstance(bar.get("t"), str):
            return pd.DataFrame()
        try:
            stamp = datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return pd.DataFrame()
        rows.append({
            "date": stamp.astimezone(timezone.utc).date(),
            "open": bar.get("o"),
            "high": bar.get("h"),
            "low": bar.get("l"),
            "close": bar.get("c"),
            "adjusted_close": bar.get("c"),
            "volume": bar.get("v"),
        })
    return _validated_provider_frame(pd.DataFrame(rows), as_of=end, symbol=symbol)


PRICE_VALUE_COLUMNS = ("open", "high", "low", "close", "adjusted_close", "volume")


def upsert_prices(db: Session, symbol: str, prices: pd.DataFrame, source: str = "unknown") -> int:
    """Store daily bars, one per symbol, date and provider.

    ``imported_at`` is when the stored values were first seen.  Importing the
    same values again keeps it: point-in-time checks compare it with a decision
    time, and a daily re-import must not make old data look new.  A changed
    value moves it.
    """
    symbol = _clean_symbol(symbol)
    if prices.empty:
        return 0

    asset = db.query(Asset).filter(Asset.symbol == symbol).one_or_none()
    if not asset:
        db.add(Asset(symbol=symbol, name=symbol))
        db.flush()

    rows = [
        {
            "symbol": symbol,
            "price_date": row.date,
            "open": Decimal(str(round(float(row.open), 6))),
            "high": Decimal(str(round(float(row.high), 6))),
            "low": Decimal(str(round(float(row.low), 6))),
            "close": Decimal(str(round(float(row.close), 6))),
            "adjusted_close": Decimal(str(round(float(row.adjusted_close), 6))),
            "volume": int(row.volume),
            "source": source,
            "imported_at": datetime.utcnow(),
        }
        for row in prices.itertuples()
    ]

    if db.bind and db.bind.dialect.name == "postgresql":
        stmt = pg_insert(MarketPrice).values(rows)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_market_prices_symbol_date_source",
            set_={
                "open": stmt.excluded.open,
                "high": stmt.excluded.high,
                "low": stmt.excluded.low,
                "close": stmt.excluded.close,
                "adjusted_close": stmt.excluded.adjusted_close,
                "volume": stmt.excluded.volume,
                "source": stmt.excluded.source,
                "imported_at": case(
                    (and_(*(getattr(MarketPrice, column).is_not_distinct_from(getattr(stmt.excluded, column))
                            for column in PRICE_VALUE_COLUMNS)), MarketPrice.imported_at),
                    else_=func.now(),
                ),
            },
        )
        db.execute(stmt)
    else:
        stored = {
            item.price_date: item
            for item in db.query(MarketPrice.price_date, MarketPrice.imported_at,
                                 *(getattr(MarketPrice, column) for column in PRICE_VALUE_COLUMNS))
            .filter(MarketPrice.symbol == symbol, MarketPrice.source == source,
                    MarketPrice.price_date.in_([row["price_date"] for row in rows]))
            .all()
        }
        for row in rows:
            known = stored.get(row["price_date"])
            if known is not None:
                if known.imported_at and all(getattr(known, column) == row[column] for column in PRICE_VALUE_COLUMNS):
                    row = row | {"imported_at": known.imported_at}
                db.query(MarketPrice).filter(
                    MarketPrice.symbol == symbol,
                    MarketPrice.price_date == row["price_date"],
                    MarketPrice.source == source,
                ).update(row)
            else:
                db.add(MarketPrice(**row))
    db.commit()
    return len(rows)


def import_market_prices(db: Session, symbol: str, period: str = "5y", *, provider: str = "auto") -> dict:
    symbol = _clean_symbol(symbol)
    attempts: list[dict[str, str | None]] = []
    if provider not in {"auto", "yfinance", "yahoo_chart", "alpaca_sip_daily", "alpaca_iex_daily"}:
        raise ValueError("Unsupported market-data provider")
    explicit_fetchers = {
        "yfinance": fetch_yfinance_prices,
        "yahoo_chart": fetch_yahoo_chart_prices,
        "alpaca_sip_daily": fetch_alpaca_sip_daily_prices,
        "alpaca_iex_daily": fetch_alpaca_iex_daily_prices,
    }
    if provider in explicit_fetchers:
        prices = explicit_fetchers[provider](symbol, period)
        attempts.append({"provider": provider, "status": "ready" if not prices.empty else "unavailable", "reason": None if not prices.empty else "empty_or_invalid_response"})
        source = provider if not prices.empty else "unavailable"
        rows_imported = upsert_prices(db, symbol, prices, source)
        return {
            "symbol": symbol,
            "rows_imported": rows_imported,
            "start_date": prices["date"].min() if not prices.empty else None,
            "end_date": prices["date"].max() if not prices.empty else None,
            "source": source,
            "trusted": source == provider and not prices.empty,
            "synthetic_fallback_used": False,
            "provider_attempts": attempts,
            "unavailable_reason": None if not prices.empty else f"No {provider} market-data history returned",
        }
    prices = fetch_yfinance_prices(symbol, period)
    source = "yfinance"
    yfinance_insufficient = _needs_longer_history(prices, period)
    attempts.append({
        "provider": "yfinance",
        "status": "insufficient_coverage" if yfinance_insufficient else "ready" if not prices.empty else "unavailable",
        "reason": "insufficient_date_coverage" if yfinance_insufficient else None if not prices.empty else "empty_or_invalid_response",
    })
    if prices.empty or yfinance_insufficient:
        chart_prices = fetch_yahoo_chart_prices(symbol, period)
        if not chart_prices.empty and (prices.empty or _coverage_days(chart_prices) > _coverage_days(prices)):
            prices = chart_prices
            source = "yahoo_chart"
        elif prices.empty:
            prices = chart_prices
            source = "yahoo_chart" if not prices.empty else "unavailable"
        elif yfinance_insufficient:
            # Do not silently keep a short response when the requested
            # trusted window could not be obtained from either provider.
            prices = pd.DataFrame()
            source = "unavailable"
        attempts.append({
            "provider": "yahoo_chart",
            "status": "ready" if not chart_prices.empty else "unavailable",
            "reason": None if not chart_prices.empty else "empty_or_invalid_response",
        })
    if prices.empty:
        key, secret = settings.research_alpaca_credentials()
        if key and secret:
            # Consolidated first (same tape as yfinance and the broker's stop
            # elections); the IEX sample only when the delayed SIP is refused.
            for name, fetcher in (("alpaca_sip_daily", fetch_alpaca_sip_daily_prices),
                                  ("alpaca_iex_daily", fetch_alpaca_iex_daily_prices)):
                prices = fetcher(symbol, period)
                source = name if not prices.empty else "unavailable"
                attempts.append({
                    "provider": name,
                    "status": "ready" if not prices.empty else "unavailable",
                    "reason": None if not prices.empty else "empty_or_invalid_response",
                })
                if not prices.empty:
                    break
    rows_imported = upsert_prices(db, symbol, prices, source)
    return {
        "symbol": symbol,
        "rows_imported": rows_imported,
        "start_date": prices["date"].min() if not prices.empty else None,
        "end_date": prices["date"].max() if not prices.empty else None,
        "source": source,
        "trusted": source in {"yfinance", "yahoo_chart", "alpaca_sip_daily", "alpaca_iex_daily"} and not prices.empty,
        "synthetic_fallback_used": False,
        "provider_attempts": attempts,
        "unavailable_reason": None if not prices.empty else "No trusted market-data provider returned a valid history",
    }


def covering_source(db: Session, symbol: str, start: date, end: date) -> str | None:
    """The one provider to measure ``symbol`` with from ``start`` to ``end``.

    Providers adjust for dividends and splits as of their own last import, so
    a return across two of them is wrong by whatever was paid in between.
    Prefers a provider that reaches back to ``start``, then the freshest, then
    the one with the most rows.
    """
    rows = db.query(MarketPrice.source, func.min(MarketPrice.price_date), func.max(MarketPrice.price_date),
                    func.count(MarketPrice.id)).filter(
        MarketPrice.symbol == symbol, MarketPrice.close.isnot(None), MarketPrice.price_date <= end,
    ).group_by(MarketPrice.source).all()
    rows = [row for row in rows if row[2] > start] or rows
    return max(rows, key=lambda row: (row[1] <= start, row[2], row[3], row[0] or ""))[0] if rows else None


def get_price_history(
    db: Session,
    symbol: str,
    limit: int = 260,
    auto_seed: bool = True,
    source_filter: str | None = None,
) -> tuple[pd.DataFrame, str]:
    symbol = _clean_symbol(symbol)
    selected_source = source_filter
    if selected_source is None:
        # A provider-keyed table can contain overlapping observations. Default
        # readers must still receive one internally consistent history; choose
        # the freshest trusted provider, then the one with the most coverage.
        candidates = (
            db.query(MarketPrice.source, func.max(MarketPrice.price_date), func.count(MarketPrice.id))
            .filter(MarketPrice.symbol == symbol)
            .group_by(MarketPrice.source)
            .all()
        )
        if candidates:
            selected_source = max(candidates, key=lambda row: (row[1], row[2], row[0] or ""))[0]
    query = db.query(MarketPrice).filter(MarketPrice.symbol == symbol)
    if selected_source:
        query = query.filter(MarketPrice.source == selected_source)
    rows = (
        query
        .order_by(MarketPrice.price_date.desc())
        .limit(limit)
        .all()
    )
    source = "database"
    if not rows and auto_seed:
        import_result = import_market_prices(db, symbol, "5y")
        source = import_result["source"]
        if selected_source is None:
            selected_source = source
        query = db.query(MarketPrice).filter(MarketPrice.symbol == symbol)
        if selected_source:
            query = query.filter(MarketPrice.source == selected_source)
        rows = (
            query
            .order_by(MarketPrice.price_date.desc())
            .limit(limit)
            .all()
        )
    frame, label = _history_frame(list(reversed(rows)))
    return frame, source if frame.empty else label


def _history_frame(rows: list[MarketPrice]) -> tuple[pd.DataFrame, str]:
    """Oldest-first frame and its source label, as ``get_price_history`` reports them."""
    frame = pd.DataFrame([_price_row_to_dict(row) for row in rows])
    source = "database"
    if not frame.empty:
        sources = sorted(set(frame["source"].dropna().tolist())) if "source" in frame else []
        source = f"database:{sources[0]}" if len(sources) == 1 else f"database:mixed({','.join(sources)})" if sources else source
    return frame, source


def get_price_histories(
    db: Session, symbols: list[str], limit: int = 260, *, chunk: int = 25,
) -> dict[str, tuple[pd.DataFrame, str]]:
    """``get_price_history(db, symbol, limit, auto_seed=False)`` for many symbols.

    Two queries per ``chunk`` symbols instead of two per symbol: the hosted
    database answers a query in roughly 0.1 s, so a per-symbol loop over the
    active universe cost the readiness check 17 s. Each symbol gets the same
    provider choice (freshest, then most rows, then name) and the same newest
    ``limit`` rows of that provider. A symbol whose chosen provider has no
    name is read by ``get_price_history`` itself, which does not filter then.
    """
    cleaned = list(dict.fromkeys(_clean_symbol(symbol) for symbol in symbols))
    histories: dict[str, tuple[pd.DataFrame, str]] = {}
    for offset in range(0, len(cleaned), max(1, chunk)):
        batch = cleaned[offset: offset + max(1, chunk)]
        chosen: dict[str, tuple] = {}
        for symbol, source, newest, count in (
            db.query(MarketPrice.symbol, MarketPrice.source, func.max(MarketPrice.price_date), func.count(MarketPrice.id))
            .filter(MarketPrice.symbol.in_(batch))
            .group_by(MarketPrice.symbol, MarketPrice.source)
            .all()
        ):
            key = (newest, count, source or "")
            if symbol not in chosen or key > chosen[symbol][0]:
                chosen[symbol] = (key, source)
        named = {symbol: source for symbol, (_, source) in chosen.items() if source}
        rows_by_symbol: dict[str, list[MarketPrice]] = {symbol: [] for symbol in named}
        if named:
            ranked = (
                db.query(
                    MarketPrice.id.label("id"),
                    func.row_number().over(
                        partition_by=(MarketPrice.symbol, MarketPrice.source),
                        order_by=MarketPrice.price_date.desc(),
                    ).label("position"),
                )
                .filter(MarketPrice.symbol.in_(list(named)))
                .subquery()
            )
            for row in (
                db.query(MarketPrice)
                .join(ranked, MarketPrice.id == ranked.c.id)
                .filter(ranked.c.position <= limit)
                .order_by(MarketPrice.symbol, MarketPrice.price_date)
                .all()
            ):
                if row.source == named.get(row.symbol):
                    rows_by_symbol[row.symbol].append(row)
        for symbol in batch:
            if symbol in named:
                histories[symbol] = _history_frame(rows_by_symbol[symbol])
            elif symbol in chosen:
                histories[symbol] = get_price_history(db, symbol, limit, auto_seed=False)
            else:
                histories[symbol] = _history_frame([])
    return histories


def get_price_points(
    db: Session, symbol: str, limit: int = 260, auto_seed: bool = True,
) -> tuple[list[dict], str]:
    frame, source = get_price_history(db, symbol, limit, auto_seed=auto_seed)
    if frame.empty:
        return [], source
    return frame.to_dict(orient="records"), source
