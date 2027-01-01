"""Invented prices for the crisis scenarios, and faults in the price feed.

Nothing here is read from a file: every price comes from the seed. Quiet days
have one daily bar per symbol. The shock session and the one after it also have
five-minute bars, so stops, delays and outages play out inside the day.

A feed fault changes only what the app is told. The simulated broker keeps
trading at the true price.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from .asof import AsOfStore, session_bounds
from .clock import ET, UTC, sessions_between
from .dataset import Dataset
from .feed import MarketFeed

SLOW_BOOK_SYMBOL = "VOO"  # held in fractions by the slow book, never traded by the slot rules
BARS = 78
SLIDE = (12, 54)  # 10:30 to 14:00, in five-minute bars
FLASH = (18, 20, 26)  # 11:00 start, 11:10 bottom, 11:40 back


def at(day: date, clock: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), tzinfo=ET).astimezone(UTC)


def _daily_moves(rng, days: list[date], number: int, shock: int, quiet: bool) -> np.ndarray:
    """A slow rise with sharp dips, and one dip just before the shock so that positions are open."""
    moves = 0.0012 + rng.normal(0, 0.006, len(days))
    if not quiet:
        for index in range(len(days)):
            if (index + 3 * number) % 23 < 5:
                moves[index] = -0.022 + rng.normal(0, 0.002)
        start = shock - 5 - number % 3
        moves[start - 6:start] = 0.004 + rng.normal(0, 0.003, 6)
        moves[start:shock - 1] = -0.021 + rng.normal(0, 0.002, shock - 1 - start)
        moves[shock - 1] = 0.004 + rng.normal(0, 0.003)
    return moves


def _path(rng, spec: dict, beta: float, day_offset: int) -> tuple[float, np.ndarray]:
    """The overnight move and the log moves of the day's 78 bars."""
    shape, size = spec["shape"], float(spec.get("size", 0))
    noise = 0.0007 * (size if shape == "volatility" else 1)
    moves, gap = rng.normal(0, noise, BARS), rng.normal(0, 0.002)
    if day_offset:
        return gap, moves
    drop = np.log(1 + size * beta) if shape in {"slide", "gap", "flash"} else 0.0
    if shape == "slide":
        moves[SLIDE[0]:SLIDE[1]] += drop / (SLIDE[1] - SLIDE[0])
    elif shape == "gap":
        gap += drop
    elif shape == "flash":
        start, bottom, back = FLASH
        moves[start:bottom] += drop / (bottom - start)
        moves[bottom:back] -= drop / (back - bottom)
    return gap, moves


def make_market(spec: dict, seed: int, rules: dict) -> Dataset:
    calendar = {key: date.fromisoformat(value) for key, value in rules["calendar"].items()}
    last = calendar["bear_last_session"] if spec["shape"] == "bear" else calendar["last_session"]
    days = sessions_between(calendar["history_from"], last)
    shock = days.index(calendar["shock_session"])
    daily, intraday = {}, {}
    common = np.random.default_rng([seed, 999])
    shared = [_path(common, spec, 1.0, offset) for offset in (0, 1)]
    for number, symbol in enumerate([*rules["symbols"], SLOW_BOOK_SYMBOL]):
        rng = np.random.default_rng([seed, number])
        index_like = symbol in {"SPY", SLOW_BOOK_SYMBOL}
        beta = 1.0 if index_like else float(rng.uniform(0.8, 1.2))
        moves = _daily_moves(rng, days, number, shock, index_like)
        overnight = rng.normal(0, 0.003, len(days))
        spread = rng.uniform(0, 0.008, (2, len(days)))
        if spec["shape"] == "bear":
            count = len(days) - shock
            moves[shock:] = moves[shock:] * 1.5 + np.log(1 + spec["size"] * beta) / count - 1.5 * moves[shock:].mean()
        if spec["shape"] == "volatility":
            moves[shock:] = rng.normal(0, 0.006 * spec["size"], len(days) - shock)
            spread[:, shock:] *= spec["size"]
        close = np.empty(len(days))
        rows, bars = [], []
        previous = 60 * (1 + number / 4)
        for index, day in enumerate(days):
            if index in (shock, shock + 1):
                offset = index - shock
                gap, steps = shared[offset] if spec.get("same_path") else _path(rng, spec, beta, offset)
                if spec["shape"] == "bear":
                    steps = steps + moves[index] / BARS
                edges = np.round(previous * np.exp(gap + np.concatenate([[0.0], np.cumsum(steps)])), 4)
                wiggle = np.abs(rng.normal(0, 0.0004, (2, BARS)))
                high = np.maximum(edges[:-1], edges[1:]) * (1 + wiggle[0])
                low = np.minimum(edges[:-1], edges[1:]) * (1 - wiggle[1])
                opened, closed = session_bounds(day)
                count = int((closed - opened) / timedelta(minutes=5))  # 78, or 42 on a half day
                edges, high, low = edges[:count + 1], high[:count], low[:count]
                bars.append(pd.DataFrame(
                    {"open": edges[:-1], "high": high, "low": low, "close": edges[1:], "volume": 5e6 / BARS},
                    index=pd.DatetimeIndex([opened + timedelta(minutes=5 * step) for step in range(count)])))
                rows.append((edges[0], high.max(), low.min(), edges[-1]))
            else:
                end = previous * np.exp(moves[index])
                start = end * np.exp(overnight[index])
                rows.append((start, max(start, end) * (1 + spread[0][index]), min(start, end) * (1 - spread[1][index]), end))
            previous = close[index] = rows[-1][3]
        frame = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.Index(days))
        frame["volume"], frame["factor"] = 5e6, 1.0
        daily[symbol], intraday[symbol] = frame, pd.concat(bars)
    vix = pd.Series(24.0, index=days)  # calm enough, and the live VIX gates let their rules buy
    if spec["shape"] == "volatility":
        vix.iloc[shock:] = 65.0
    elif spec.get("size", 0) < 0:
        vix.iloc[shock:] = 24.0 + 200 * abs(float(spec["size"]))
    return Dataset("crisis scenario (invented prices)", daily, vix, intraday=intraday, synthetic=True)


def after_event(dataset: Dataset, spec: dict, symbols: tuple[str, ...], day: date) -> Dataset:
    """The same market with a trading halt or a corporate action in ``symbols`` on ``day``."""
    halt, action = spec.get("stock_halt"), spec.get("corporate")
    daily, intraday = dict(dataset.daily), dict(dataset.intraday)
    for symbol in symbols:
        frame, bars = daily[symbol].copy(), intraday[symbol].copy()
        prices, since = ["open", "high", "low", "close"], np.array([row >= day for row in frame.index])
        opened = session_bounds(day)[0]
        if halt:
            start, end = at(day, halt["from"]), at(day, halt["to"]) if halt["to"] else bars.index[-1] + timedelta(days=1)
            bars = bars[(bars.index < start) | (bars.index >= end)]
            bars.loc[bars.index >= end, prices] *= 1 + halt.get("reopens", 0)
            today = bars[(bars.index >= opened) & (bars.index < opened + timedelta(hours=7))]
            later = np.array([row > day for row in frame.index])
            frame.loc[later, prices] *= 1 + halt.get("reopens", 0)
            frame.loc[day, prices] = (today["open"].iloc[0], today["high"].max(), today["low"].min(), today["close"].iloc[-1])
            if not halt["to"]:
                frame = frame[~later]
        elif action["kind"] == "split_not_applied":  # vendors restate all of history on the day
            frame.loc[since, prices] /= 2
            bars.loc[bars.index >= opened, prices] /= 2
        else:
            frame.loc[since, prices] *= 1 - action["size"]
            frame.loc[~since, "factor"] *= 1 - action["size"]
            bars.loc[bars.index >= opened, prices] *= 1 - action["size"]
        daily[symbol], intraday[symbol] = frame, bars
    return Dataset(dataset.name, daily, dataset.vix, intraday=intraday, synthetic=True)


class FaultyView:
    """What the vendor sends. Everything not named here passes through unchanged."""

    def __init__(self, store: AsOfStore, fault: dict | None, symbols: tuple[str, ...], day: date):
        self._store, self._fault, self._symbols, self._day = store, fault or {}, frozenset(symbols), day

    def __getattr__(self, name):
        return getattr(self._store, name)

    def _covers(self, symbol: str) -> bool:
        return bool(self._fault) and symbol in self._symbols

    def minute_prices(self, symbol, start, end, as_of):
        rows = self._store.minute_prices(symbol, start, end, as_of)
        kind = self._fault.get("kind")
        if not rows or not self._covers(symbol) or start.date() < self._day:
            return rows
        if kind == "split":
            return [(minute, price * self._fault["factor"]) for minute, price in rows]
        if start.date() != self._day:
            return rows
        if kind == "missing":
            first, last = at(self._day, self._fault["from"]), at(self._day, self._fault["to"])
            return [(minute, price) for minute, price in rows if not first <= minute < last]
        if kind == "stale":
            first = at(self._day, self._fault["from"])
            frozen = self._store.price(symbol, min(first, as_of))
            return [(minute, frozen if minute >= first else price) for minute, price in rows]
        if kind == "print":
            wrong = {at(self._day, clock) + timedelta(minutes=minute)
                     for clock in self._fault["times"] for minute in range(5)}
            return [(minute, price * self._fault["factor"] if minute in wrong else price) for minute, price in rows]
        return rows

    def daily_history(self, symbol, as_of, limit=None):
        frame = self._store.daily_history(symbol, as_of, limit)
        if not self._covers(symbol) or as_of.astimezone(ET).date() < self._day:
            return frame
        if self._fault["kind"] == "missing_daily":
            earlier = [day for day in frame.index if day < self._day]
            return frame.drop(index=earlier[-2:])
        if self._fault["kind"] == "restated_split":
            earlier = np.array([day < self._day for day in frame.index])
            columns = ["open", "high", "low", "close", "adjusted_close"]
            frame.loc[earlier, columns] = frame.loc[earlier, columns] / 2
        if self._fault["kind"] == "split":
            since = np.array([day >= self._day for day in frame.index])
            columns = ["open", "high", "low", "close", "adjusted_close"]
            frame.loc[since, columns] = frame.loc[since, columns] * self._fault["factor"]
        return frame


class CrisisFeed(MarketFeed):
    """The simulator's feed reading through the faulty view."""

    def __init__(self, store, symbols, fault, faulty_symbols, day: date):
        super().__init__(store, symbols)
        self.store = FaultyView(store, fault, faulty_symbols, day)
        self._reload = fault is not None and fault["kind"] in {"missing_daily", "restated_split"}

    def load_daily(self, db, now: datetime) -> None:
        if self._reload:
            self._last_daily.clear()  # rows already stored must disappear too
        super().load_daily(db, now)
