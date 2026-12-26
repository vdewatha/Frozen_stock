"""The as-of boundary: the only way simulator code reads a price.

Every read names the moment it is for. A read later than the simulated clock,
or of a value not yet published at that moment, raises ``LookAheadError``.
The live code never sees this object: it reads the throwaway database, and
``MarketFeed`` (``feed.py``) only writes what this store will hand out.

Publication times
    daily bar, VIX close   15 minutes after that session's close
    session open price     at the open
    five-minute bar        its open at the start, the rest at its end
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache

import numpy as np
import pandas as pd

from app.services import exchange_sessions

from .clock import ET, UTC, SimClock
from .dataset import Dataset

DAILY_PUBLICATION_LAG = timedelta(minutes=15)
BAR = timedelta(minutes=5)


@lru_cache(maxsize=4096)
def session_bounds(day: date) -> tuple[datetime, datetime] | None:
    return exchange_sessions.session_bounds(day)


class LookAheadError(RuntimeError):
    """A decision asked for data that did not exist yet."""


@dataclass(frozen=True)
class Bar:
    """One completed stretch of trading. ``coarse`` marks a whole day of unknown path."""

    start: datetime
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    coarse: bool = False


class AsOfStore:
    def __init__(self, dataset: Dataset, clock: SimClock):
        self._data = dataset
        self._clock = clock
        self._dates = {symbol: np.array(frame.index) for symbol, frame in dataset.daily.items()}
        self._starts = {symbol: frame.index.to_pydatetime() for symbol, frame in dataset.intraday.items()}
        self._bars = {symbol: frame.to_numpy() for symbol, frame in dataset.intraday.items()}
        self.reads = 0

    @property
    def symbols(self) -> list[str]:
        return self._data.symbols

    def _check(self, as_of: datetime) -> datetime:
        self.reads += 1
        as_of = as_of.astimezone(UTC)
        if as_of > self._clock.now:
            raise LookAheadError(f"Read as of {as_of.isoformat()} while the clock is at {self._clock.now.isoformat()}")
        return as_of

    @staticmethod
    def _published(day: date) -> datetime:
        bounds = session_bounds(day)
        # VIX has values on some days without a stock session (Thanksgiving).
        closed = bounds[1] if bounds else datetime.combine(day, time(16), tzinfo=ET)
        return closed + DAILY_PUBLICATION_LAG

    def _completed_count(self, dates: np.ndarray, as_of: datetime) -> int:
        """How many leading daily rows were published by ``as_of``."""
        count = int(np.searchsorted(dates, as_of.date(), side="right"))
        while count and self._published(dates[count - 1]) > as_of:
            count -= 1
        return count

    def daily_history(self, symbol: str, as_of: datetime, limit: int | None = None) -> pd.DataFrame:
        """Completed daily bars with ``adjusted_close`` as a vendor would have shown it at ``as_of``.

        The extraction-time factor holds every dividend up to the extraction.
        Dividing by the factor of the newest published bar removes the ones
        that had not happened yet.
        """
        as_of = self._check(as_of)
        if symbol not in self._data.daily:
            raise KeyError(symbol)
        count = self._completed_count(self._dates[symbol], as_of)
        frame = self._data.daily[symbol].iloc[max(0, count - limit) if limit else 0:count].copy()
        if len(frame):
            frame["adjusted_close"] = frame["close"] * frame["factor"] / frame["factor"].iloc[-1]
        return frame.drop(columns="factor")

    def daily_bar(self, symbol: str, day: date, as_of: datetime) -> pd.Series:
        as_of = self._check(as_of)
        if self._published(day) > as_of:
            raise LookAheadError(f"The {day} daily bar of {symbol} is not published at {as_of.isoformat()}")
        return self._data.daily[symbol].loc[day]

    def vix_history(self, as_of: datetime) -> pd.Series:
        as_of = self._check(as_of)
        return self._data.vix.iloc[:self._completed_count(np.array(self._data.vix.index), as_of)]

    def session_open(self, symbol: str, day: date, as_of: datetime) -> float | None:
        """The opening price, or ``None`` when the symbol did not trade that day."""
        as_of = self._check(as_of)
        bounds = session_bounds(day)
        if bounds is None or as_of < bounds[0]:
            raise LookAheadError(f"The {day} open of {symbol} is not known at {as_of.isoformat()}")
        bar = self._intraday_index(symbol, bounds[0], side="left")
        if bar is not None and self._starts[symbol][bar] == bounds[0]:
            return float(self._bars[symbol][bar][0])
        frame = self._data.daily.get(symbol)
        return float(frame.at[day, "open"]) if frame is not None and day in frame.index else None

    def _intraday_index(self, symbol: str, moment: datetime, side: str) -> int | None:
        starts = self._starts.get(symbol)
        if starts is None:
            return None
        index = int(np.searchsorted(starts, moment, side=side)) - (1 if side == "right" else 0)
        return index if 0 <= index < len(starts) else None

    def has_path(self, symbol: str, day: date) -> bool:
        """Whether the day has five-minute bars. Says nothing about prices."""
        bounds = session_bounds(day)
        index = self._intraday_index(symbol, bounds[0], side="left") if bounds else None
        return index is not None and self._starts[symbol][index] < bounds[1]

    def price(self, symbol: str, as_of: datetime) -> float | None:
        """The last price known at ``as_of``.

        Inside a five-minute bar that is the bar's open. On a day with only a
        daily bar it is the session open until the bar is published: moving it
        towards the close would leak the close.
        """
        as_of = self._check(as_of)
        day = as_of.date()
        bounds = session_bounds(day)
        if bounds is not None and as_of >= bounds[0]:
            if self.has_path(symbol, day):
                index = self._intraday_index(symbol, as_of, side="right")
                if index is not None and self._starts[symbol][index] >= bounds[0]:
                    row = self._bars[symbol][index]
                    return float(row[0] if as_of < self._starts[symbol][index] + BAR else row[3])
            if self.has_path(symbol, day) or as_of < self._published(day):
                opened = self.session_open(symbol, day, as_of)
                if opened is not None:
                    return opened
        if symbol not in self._data.daily:
            return None
        count = self._completed_count(self._dates[symbol], as_of)
        return float(self._data.daily[symbol]["close"].iloc[count - 1]) if count else None

    def minute_prices(self, symbol: str, start: datetime, end: datetime, as_of: datetime) -> list[tuple[datetime, float]]:
        """Minute starts in ``[start, end)`` with the price known in that minute."""
        as_of = self._check(as_of)
        if end > as_of:
            raise LookAheadError(f"Minutes to {end.isoformat()} are not complete at {as_of.isoformat()}")
        day = start.date()
        rows: list[tuple[datetime, float]] = []
        minute, flat = start, None if self.has_path(symbol, day) else self.session_open(symbol, day, as_of)
        if not self.has_path(symbol, day) and flat is None:
            return []
        while minute < end:
            price = flat if flat is not None else self.price(symbol, minute)
            if price is not None:
                rows.append((minute, price))
            minute += timedelta(minutes=1)
        return rows

    def completed_bars(self, symbol: str, after: datetime, as_of: datetime) -> list[Bar]:
        """Bars that finished in ``(after, as_of]``, oldest first. Used only to resolve resting orders."""
        as_of = self._check(as_of)
        day = as_of.date()
        bounds = session_bounds(day)
        if bounds is None:
            return []
        if self.has_path(symbol, day):
            starts, values = self._starts[symbol], self._bars[symbol]
            low = int(np.searchsorted(starts, max(after - BAR, bounds[0] - BAR), side="right"))
            high = int(np.searchsorted(starts, min(as_of, bounds[1]) - BAR, side="right"))
            return [Bar(starts[i], starts[i] + BAR, *(float(v) for v in values[i][:5]))
                    for i in range(low, high) if starts[i] >= bounds[0]]
        # The day's range is known once the daily bar is published.
        if after < self._published(day) <= as_of and symbol in self._data.daily and day in self._data.daily[symbol].index:
            row = self._data.daily[symbol].loc[day]
            return [Bar(bounds[0], bounds[1], float(row.open), float(row.high), float(row.low), float(row.close),
                        float(row.volume), coarse=True)]
        return []

    def usual_volume(self, symbol: str, as_of: datetime, sessions: int = 20) -> float:
        """Average daily volume over the last published sessions."""
        history = self.daily_history(symbol, as_of, limit=sessions)
        return float(history["volume"].mean()) if len(history) else 0.0
