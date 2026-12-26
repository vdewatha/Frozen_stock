"""The simulated clock, and the patch that makes live code read it.

Live services call ``datetime.now(UTC)``, ``date.today()`` and ``time.time()``
directly. ``frozen_time`` swaps those three names (in the ``datetime`` module
and in every loaded ``app`` module) for stand-ins that read a ``SimClock``.
Constructors still return ordinary ``datetime`` objects, so nothing simulated
leaks into the database or into third-party libraries.
"""
from __future__ import annotations

import datetime as datetime_module
import sys
import time as time_module
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from types import ModuleType
from typing import Iterator
from zoneinfo import ZoneInfo

from app.services.exchange_sessions import is_nyse_session, session_bounds

UTC = timezone.utc
ET = ZoneInfo("America/New_York")
_REAL_DATETIME, _REAL_DATE = datetime, date


class ClockError(RuntimeError):
    """The simulated clock was asked to run backwards or without a time zone."""


class SimClock:
    """A UTC clock that only moves when the engine moves it, and never backwards."""

    def __init__(self, start: datetime):
        self._now = self._utc(start)

    @staticmethod
    def _utc(value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ClockError("Simulated times need a time zone")
        return value.astimezone(UTC)

    @property
    def now(self) -> datetime:
        return self._now

    def advance_to(self, value: datetime) -> datetime:
        value = self._utc(value)
        if value < self._now:
            raise ClockError(f"Clock cannot run backwards: {self._now.isoformat()} -> {value.isoformat()}")
        self._now = value
        return value


def sessions_between(start: date, end: date) -> list[date]:
    """NYSE sessions from ``start`` to ``end`` inclusive, from the app's own calendar."""
    out, day = [], start
    while day <= end:
        if is_nyse_session(day):
            out.append(day)
        day += timedelta(days=1)
    return out


def cycle_times(day: date, minutes_after_open: tuple[int, ...]) -> list[datetime]:
    """The day's decision times in UTC.

    Offsets count from the actual open, so daylight saving is handled by the
    calendar. Offsets at or past the close are dropped, which is what shortens
    a half day.
    """
    bounds = session_bounds(day)
    if bounds is None:
        return []
    opened, closed = bounds
    times = (opened + timedelta(minutes=minute) for minute in sorted(set(minutes_after_open)))
    return [moment for moment in times if opened <= moment < closed]


def _fakes(clock: SimClock) -> dict:
    class _DateMeta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, _REAL_DATE)

        def __subclasscheck__(cls, other):
            return issubclass(other, _REAL_DATE)

    class SimDate(date, metaclass=_DateMeta):
        def __new__(cls, *args, **kwargs):
            return _REAL_DATE(*args, **kwargs)

        @classmethod
        def today(cls):
            return clock.now.replace(tzinfo=None).date()

        fromisoformat = _REAL_DATE.fromisoformat
        fromtimestamp = _REAL_DATE.fromtimestamp
        fromordinal = _REAL_DATE.fromordinal

    class _DateTimeMeta(type):
        def __instancecheck__(cls, value):
            return isinstance(value, _REAL_DATETIME)

        def __subclasscheck__(cls, other):
            return issubclass(other, _REAL_DATETIME)

    class SimDateTime(datetime, metaclass=_DateTimeMeta):
        def __new__(cls, *args, **kwargs):
            return _REAL_DATETIME(*args, **kwargs)

        @classmethod
        def now(cls, tz=None):
            # The host is treated as a UTC machine, as production is.
            return clock.now.astimezone(tz) if tz is not None else clock.now.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return clock.now.replace(tzinfo=None)

        @classmethod
        def today(cls):
            return clock.now.replace(tzinfo=None)

        fromisoformat = _REAL_DATETIME.fromisoformat
        fromtimestamp = _REAL_DATETIME.fromtimestamp
        utcfromtimestamp = _REAL_DATETIME.utcfromtimestamp
        fromordinal = _REAL_DATETIME.fromordinal
        strptime = _REAL_DATETIME.strptime
        combine = _REAL_DATETIME.combine

    class SimTime(ModuleType):
        """The ``time`` module with every clock reading simulated (so timings are 0 and repeatable)."""

        def __getattr__(self, name):
            return getattr(time_module, name)

    sim_time = SimTime("time")
    for name in ("time", "monotonic", "perf_counter"):
        setattr(sim_time, name, lambda: clock.now.timestamp())
    return {"datetime": SimDateTime, "date": SimDate, "time": sim_time}


@contextmanager
def frozen_time(clock: SimClock) -> Iterator[SimClock]:
    """Make the loaded application code read ``clock`` until the block ends."""
    fakes = _fakes(clock)
    swaps = {id(_REAL_DATETIME): fakes["datetime"], id(_REAL_DATE): fakes["date"], id(time_module): fakes["time"]}
    originals = {id(fakes["datetime"]): _REAL_DATETIME, id(fakes["date"]): _REAL_DATE, id(fakes["time"]): time_module}

    def replace(mapping: dict) -> None:
        for name, module in list(sys.modules.items()):
            if module is None or not (name == "app" or name.startswith("app.")):
                continue
            if name.startswith("app.services.market_simulator"):
                continue  # the simulator itself keeps the real types
            for attribute, value in list(vars(module).items()):
                if id(value) in mapping:
                    setattr(module, attribute, mapping[id(value)])

    replace(swaps)
    # A function-local ``from datetime import datetime`` reads the module.
    datetime_module.datetime, datetime_module.date = fakes["datetime"], fakes["date"]
    try:
        yield clock
    finally:
        datetime_module.datetime, datetime_module.date = _REAL_DATETIME, _REAL_DATE
        # Also restores modules first imported while the clock was frozen.
        replace(originals)
