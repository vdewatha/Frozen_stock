"""Loads the throwaway database with what was known at each simulated moment.

This is the only writer of prices. It replaces the live importers; the live
readers (``trusted_history``, ``feed_status``) then run unchanged.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable, Mapping

from app.models import Asset, IntradayBar, MarketPrice

from .asof import AsOfStore, session_bounds
from .clock import UTC

DAILY_SOURCE = "yfinance"  # one of the live reader's trusted sources
HISTORY_ROWS = 420
MINUTE = timedelta(minutes=1)


class MarketFeed:
    def __init__(self, store: AsOfStore, symbols: Iterable[str]):
        self.store = store
        self.symbols = [symbol for symbol in symbols if symbol in set(store.symbols)]
        self._last_daily: dict[str, date] = {}
        self._adjustment: dict[str, float] = {}
        self._next_minute: dict[str, datetime] = {}

    def state(self) -> dict:
        return {"daily": dict(self._last_daily), "adjustment": dict(self._adjustment), "minute": dict(self._next_minute)}

    def restore(self, state: Mapping) -> None:
        self._last_daily, self._adjustment = dict(state["daily"]), dict(state["adjustment"])
        self._next_minute = dict(state["minute"])

    def ensure_assets(self, db) -> None:
        known = {row.symbol for row in db.query(Asset).all()}
        db.add_all(Asset(symbol=symbol, name=symbol, sector="Replay") for symbol in self.symbols if symbol not in known)
        db.commit()

    def load_daily(self, db, now: datetime) -> None:
        """Bring daily history up to ``now``; re-base older rows after a dividend."""
        for symbol in self.symbols:
            history = self.store.daily_history(symbol, now, limit=HISTORY_ROWS)
            if history.empty:
                continue
            last, first_adjustment = self._last_daily.get(symbol), None
            if last is not None and last in history.index:
                # The newest stored row was written with adjusted == close, so
                # any other ratio now means a dividend went ex since.
                first_adjustment = float(history.at[last, "adjusted_close"] / history.at[last, "close"])
            if last is not None and first_adjustment is not None and abs(first_adjustment - 1) < 1e-9:
                fresh = history[history.index > last]
            else:
                db.query(MarketPrice).filter(MarketPrice.symbol == symbol).delete()
                fresh = history
            if not fresh.empty:
                db.bulk_insert_mappings(MarketPrice, [{
                    "symbol": symbol, "price_date": day, "open": round(row.open, 6), "high": round(row.high, 6),
                    "low": round(row.low, 6), "close": round(row.close, 6),
                    "adjusted_close": round(row.adjusted_close, 6), "volume": int(row.volume), "source": DAILY_SOURCE,
                } for day, row in zip(fresh.index, fresh.itertuples())])
            self._last_daily[symbol] = history.index[-1]
        db.commit()

    def load_minutes(self, db, now: datetime, feed_gaps: Mapping[str, tuple] = {}) -> None:
        """Store this session's completed minute bars, verified at ``now``.

        ``feed_gaps`` maps a symbol to minute offsets from the open that never
        arrived; the live feed check then sees the same hole paper saw.
        """
        from app.services import intraday_data

        bounds = session_bounds(now.astimezone(UTC).date())
        if bounds is None or now < bounds[0]:
            return
        # The live feed treats a minute as final only after the late-trade allowance.
        settled = (now - MINUTE - intraday_data.LATE_TRADE_ALLOWANCE).replace(second=0, microsecond=0) + MINUTE
        end = min(settled, bounds[1])
        rows = []
        for symbol in self.symbols:
            start = self._next_minute.get(symbol)
            if start is None or start < bounds[0]:
                start = bounds[0]
            gaps = {bounds[0] + timedelta(minutes=int(offset)) for offset in feed_gaps.get(symbol, ())}
            for minute, price in self.store.minute_prices(symbol, start, end, now):
                if minute in gaps:
                    continue
                price = round(price, 6)
                rows.append({"symbol": symbol, "timeframe": "1m", "opened_at": minute, "open": price, "high": price,
                             "low": price, "close": price, "volume": 1, "provider": intraday_data.MARKET_DATA_PROVIDER,
                             "feed_class": intraday_data.MARKET_DATA_FEED_CLASS, "exchange_timestamp": minute + MINUTE,
                             "ingested_at": minute + MINUTE, "last_verified_at": now})
            self._next_minute[symbol] = end
        if rows:
            db.bulk_insert_mappings(IntradayBar, rows)
        db.query(IntradayBar).filter(IntradayBar.opened_at >= bounds[0]).update(
            {IntradayBar.last_verified_at: now}, synchronize_session=False)
        db.commit()

    def drop_minutes(self, db) -> None:
        """Forget finished sessions' minutes. The live feed check reads the current session only."""
        db.query(IntradayBar).delete()
        db.commit()
        self._next_minute.clear()
