"""Batched signal generation for the scheduled stock-paper cycle.

The cycle used to call ``create_stock_paper_signal`` once per
(symbol, strategy) pair.  Every call re-resolved the strategy row, reloaded the
same trusted daily frame and intraday observation (``feed_status`` alone scans
the whole session's bars), re-fitted the predictive model and committed.  With
8 strategies that is 8x the data loads, model fits and commits per symbol.

This module computes the same signals in one pass:

* each strategy row is resolved once per cycle (not once per symbol),
* each symbol's trusted daily frame and execution observation are loaded once
  and shared by every strategy (O(symbols) loads, not O(symbols x strategies)),
* strategy outputs are memoized on a content fingerprint of the daily frame,
  so a deterministic strategy (incl. the seeded model fit) is recomputed only
  when the frame actually changes (normally twice a day after daily import).
  A signal that read anything else, such as the VIX, is computed every cycle,
* every ``StrategySignal`` row and its ledger event are persisted with one
  flush and one commit.

Persisted rows, ``features`` payloads, ledger events and the returned signal
dicts are produced by the same helpers ``_create_stock_paper_signal`` uses, so
signal semantics are unchanged.  Governance is untouched: this never reserves
or dispatches; the autotrader still routes every BUY/SELL through
``reserve_stock_paper_order`` and ``dispatch_reserved_order``.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Iterable

import pandas as pd
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.services import sector_ranking
from app.services import stock_paper_ledger as ledger
from app.services.forward_gate_readings import FEATURE_KEY as GATE_READINGS_KEY, GateReadingContext
from app.services.earnings_history import SURPRISE_COLUMN
from app.services.strategies.market_hedge import MarketHedgeStrategy
from app.services.strategies.rules import uses_feature, uses_news, uses_sector
from app.services.strategies.sector_reversal import SectorReversalStrategy
from app.services.strategy_execution_policy import (
    daily_bar_execution, gate_daily_bar_entry, needs_every_minute, refuse_unbelievable_prices, symbol_scope_for,
)

logger = logging.getLogger(__name__)
UTC = timezone.utc
_CACHE_MAX_ENTRIES = 4096
_cache: "OrderedDict[tuple, Any]" = OrderedDict()
_cache_lock = threading.Lock()


def clear_signal_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _frame_fingerprint(prices: Any) -> str | None:
    """Content hash of the daily frame; None when it cannot be fingerprinted."""
    if not isinstance(prices, pd.DataFrame):
        return None
    try:
        hashed = pd.util.hash_pandas_object(prices, index=True).to_numpy()
    except Exception:
        return None
    digest = hashlib.blake2b(hashed.tobytes(), digest_size=16)
    digest.update(",".join(map(str, prices.columns)).encode())
    return digest.hexdigest()


def _read_outside_data(strategy_type: str, parameters: dict | None, generated: Any) -> bool:
    """Whether the signal used data the daily frame does not hold: VIX, SPY, a sector ETF, news or earnings.

    Such a reading can fail, or arrive late, while the frame stays the same all day.
    """
    if strategy_type == MarketHedgeStrategy.slug or "vix_gate" in (getattr(generated, "features", None) or {}):
        return True
    rule = (parameters or {}).get("rule")
    if rule is None:
        return strategy_type == SectorReversalStrategy.slug
    return uses_sector(rule) or uses_news(rule) or uses_feature(rule, SURPRISE_COLUMN)


def _generate(strategy_type: str, parameters: dict | None, symbol: str, prices: Any,
              fingerprint: str | None, stats: dict) -> Any:
    factory = ledger.get_strategy
    key = None
    if fingerprint is not None:
        try:
            params_key = json.dumps(parameters or {}, sort_keys=True, default=str)
        except (TypeError, ValueError):
            params_key = None
        if params_key is not None:
            # The factory identity keeps test doubles from sharing entries
            # with the real registry.
            key = (id(factory), strategy_type, params_key, symbol, fingerprint)
    if key is not None:
        with _cache_lock:
            cached = _cache.get(key)
            if cached is not None:
                _cache.move_to_end(key)
        if cached is not None:
            stats["strategy_cache_hits"] += 1
            return copy.deepcopy(cached)
    generated = factory(strategy_type, parameters).generate_signal(symbol, prices)
    stats["strategy_computes"] += 1
    if key is not None and not _read_outside_data(strategy_type, parameters, generated):
        with _cache_lock:
            _cache[key] = copy.deepcopy(generated)
            while len(_cache) > _CACHE_MAX_ENTRIES:
                _cache.popitem(last=False)
    return generated


# ``db.info`` key under which the autotrader asks for the cycle's trusted daily
# frames, so its exit checks do not read the same histories again.
CYCLE_FRAMES = "stock_paper_cycle_frames"


def _cycle_frames(db: Session) -> dict | None:
    info = getattr(db, "info", None)
    frames = info.get(CYCLE_FRAMES) if isinstance(info, dict) else None
    return frames if isinstance(frames, dict) else None


def _prefetch_inputs(db: Session, symbols: list[str]) -> dict[str, Any]:
    """Each symbol's ``_load_signal_inputs`` result, or the exception it raised.

    The loads are read-only and latency-bound (about seven queries per
    symbol). In production each query is a network round trip, so 45
    sequential loads took ~70 s of every cycle, and still ~10 s on six
    connections. With ``paper_signal_load_workers`` > 1 and a file/server
    database every symbol is read together (``_load_signal_inputs_many``);
    if that fails they are loaded one by one on separate sessions in a small
    thread pool. Results are identical.
    """
    def load(session: Session, symbol: str) -> Any:
        try:
            return ledger._load_signal_inputs(session, symbol)
        except Exception as exc:  # recorded per symbol by the caller
            session.rollback()
            return exc

    workers = int(getattr(settings, "paper_signal_load_workers", 1) or 1)
    bind = db.get_bind() if hasattr(db, "get_bind") else None
    in_memory = bind is None or (bind.dialect.name == "sqlite" and bind.url.database in (None, "", ":memory:"))
    if workers <= 1 or len(symbols) <= 1 or in_memory:
        return {symbol: load(db, symbol) for symbol in symbols}
    factory = sessionmaker(bind=bind, autoflush=False)
    frames = _cycle_frames(db)
    try:
        with factory() as session:
            together = ledger._load_signal_inputs_many(session, symbols, frames)
        return {symbol: together[symbol] for symbol in symbols}
    except Exception as exc:  # one bad read must not cost every symbol its signal
        logger.warning("batched signal load failed (%s); loading symbol by symbol", exc.__class__.__name__)
        if frames is not None:
            frames.clear()

    def load_isolated(symbol: str) -> Any:
        with factory() as session:
            return load(session, symbol)

    with ThreadPoolExecutor(max_workers=min(workers, len(symbols)), thread_name_prefix="signal-load") as pool:
        return dict(zip(symbols, pool.map(load_isolated, symbols)))


_SIGNAL_COLUMNS = ("strategy_id", "symbol", "signal_time", "action", "probability_up", "probability_down",
                   "confidence", "reason", "features")


def _insert_signals(db: Session, rows: list) -> None:
    """Insert signal rows and their ledger events in batched statements.

    The ORM unit of work issued one INSERT per signal and one per event
    (~600 round trips, ~30 s a cycle in production). Core executemany with
    ``RETURNING`` batches them. Returned rows are checked against the inputs
    and carry the database-rounded numerics the outcomes report; on any
    mismatch the batch is rolled back and the per-row ORM path is used.
    """
    from sqlalchemy import insert

    from app.models import StrategySignal
    from app.models.stock_paper import StockPaperLedgerEvent

    returned = (StrategySignal.id, StrategySignal.symbol, StrategySignal.strategy_id,
                StrategySignal.confidence, StrategySignal.probability_up, StrategySignal.probability_down)
    # Ordered RETURNING batches on PostgreSQL (sentinel) but degrades to
    # row-at-a-time on SQLite, where plain RETURNING is already one statement.
    ordered = db.get_bind().dialect.name == "postgresql"
    statement = insert(StrategySignal).returning(*returned, sort_by_parameter_order=ordered)
    values = [{column: getattr(row, column) for column in _SIGNAL_COLUMNS} for row in rows]
    with db.begin_nested():
        result = db.execute(statement, values).all()
        if len(result) != len(rows) or any(
            (item.symbol, item.strategy_id) != (row.symbol, row.strategy_id) for item, row in zip(result, rows)
        ):
            raise _BatchMismatch()
        for row, item in zip(rows, result):
            row.id, row.confidence = item.id, item.confidence
            row.probability_up, row.probability_down = item.probability_up, item.probability_down
        db.execute(insert(StockPaperLedgerEvent), [ledger._signal_generated_event(db, row) for row in rows])


class _BatchMismatch(Exception):
    """Returned signal rows did not line up with the inputs."""


def _persist_signals(db: Session, rows: list) -> None:
    try:
        _insert_signals(db, rows)
    except _BatchMismatch:
        logger.warning("batched signal insert did not line up; using the per-row path")
        db.add_all(rows)
        db.flush()
        for signal in rows:
            ledger._record_signal_generated(db, signal)


def _is_research_only(strategy: Any) -> bool:
    # Test doubles and older rows may omit the status field; the existing
    # cycle contract treated those rows as active.
    return getattr(strategy, "current_status", "paper_trading_active") != "paper_trading_active"


def _spy_loader(db: Session):
    """Lazily load SPY's trusted daily frame once per cycle (None on failure)."""
    cache: dict[str, Any] = {}

    def load():
        if "SPY" not in cache:
            try:
                cache["SPY"] = ledger.trusted_history(db, "SPY", require_active=False)[0]
            except Exception as exc:  # regime features become missing, never fatal
                logger.info("meta-label: SPY history unavailable: %s", exc)
                cache["SPY"] = None
        return cache["SPY"]

    return load


def generate_cycle_signals(
    db: Session,
    symbols: Iterable[str],
    strategies: Iterable[Any],
    *,
    meta_label: Any = None,
    now: datetime | None = None,
    parameter_overrides: dict | None = None,
) -> tuple[dict[tuple[str, str], dict | BaseException], dict]:
    """Generate and persist one signal per (symbol, strategy) in one pass.

    Returns ``(outcomes, stats)``.  ``outcomes[(symbol, strategy_type)]`` is
    either the same dict ``create_stock_paper_signal`` /
    ``create_stock_paper_research_signal`` returns, or the exception that call
    would have raised (``StockPaperError`` for untrusted data or an unknown
    strategy; any other exception for a strategy/persistence failure).

    ``meta_label`` (a ``meta_label_shadow.MetaLabelRuntime``) scores every
    BUY; the record is stored in the signal's ``features["meta_label"]`` and
    returned as ``outcome["meta_label"]``.  It never changes the signal.

    Strategies with ``daily_bar_execution`` pass through
    ``gate_daily_bar_entry`` at ``now`` (default: the current time): a BUY
    outside the early-session entry window is persisted as a HOLD, and every
    such signal records ``features["entry_timing"]``.  A BUY whose daily closes
    do not fit each other or the live price is persisted as a HOLD too
    (``refuse_unbelievable_prices``).
    """
    started = time.perf_counter()
    evaluated_at = now or datetime.now(UTC)
    symbols = [str(symbol).strip().upper() for symbol in symbols]
    strategies = list(strategies)
    stats = {
        "symbols": len(symbols),
        "strategies": len(strategies),
        "strategy_resolutions": 0,
        "daily_loads": 0,
        "intraday_loads": 0,
        "strategy_computes": 0,
        "strategy_cache_hits": 0,
        "signals_persisted": 0,
        "commits": 0,
        "out_of_scope_pairs": 0,
    }
    outcomes: dict[tuple[str, str], dict | BaseException] = {}
    meta_records: dict[tuple[str, str], dict] = {}
    load_spy = _spy_loader(db)
    # The frozen forward experiments' gate readings (VIX >= 20 on the decision
    # bar, SPY above its 50-day mean), recorded on every signal; SPY once a
    # cycle, the VIX once per decision bar (forward_gate_readings.py).
    gate_context = GateReadingContext(load_spy)

    # 1. Resolve each strategy's bound row once per cycle.
    bound: list[tuple[str, bool, Any | BaseException]] = []
    scopes: dict[str, frozenset[str] | None] = {}
    daily_bar: dict[str, bool] = {}
    every_minute: dict[str, bool] = {}
    wanted = [(strategy.strategy_type, ledger.RESEARCH_SIGNAL_STATUSES if _is_research_only(strategy)
               else ledger.ACTIVE_SIGNAL_STATUSES) for strategy in strategies]
    try:
        resolved: list[Any] = ledger._resolve_signal_strategies(db, wanted)
    except Exception as exc:  # recorded per pair below
        resolved = [exc] * len(strategies)
    for strategy, row in zip(strategies, resolved):
        strategy_type = strategy.strategy_type
        research_only = _is_research_only(strategy)
        stats["strategy_resolutions"] += 1
        if parameter_overrides and not isinstance(row, BaseException) and strategy_type in parameter_overrides:
            # Governed paper parameter set (loss feedback loop): overlay the
            # applied parameters without editing the strategy row.
            from app.services.parameter_application import overlay

            row = overlay(row, parameter_overrides)
        bound.append((strategy_type, research_only, row))
        # Per-strategy symbol scope (e.g. RSI(2) on SPY/QQQ/IWM/DIA only):
        # out-of-scope pairs get no signal row and no outcome at all.
        scopes[strategy_type] = symbol_scope_for(row if not isinstance(row, BaseException) else strategy)
        daily_bar[strategy_type] = daily_bar_execution(row if not isinstance(row, BaseException) else strategy)
        every_minute[strategy_type] = needs_every_minute(row if not isinstance(row, BaseException) else strategy)
    # Sector-relative ranking (``sector_ranking``): strategies whose row sets
    # ``rank_by = "rel_z_5"`` get their same-day BUYs ranked before persisting.
    ranked_types = {strategy_type for strategy_type, _research_only, row in bound
                    if not isinstance(row, BaseException) and sector_ranking.ranked(getattr(row, "parameters", None))}
    rank_values: dict[str, float | None] = {}
    resolved_at = time.perf_counter()

    # 2. One data load per symbol, every strategy computed on that frame.
    pending: list[tuple[str, str, bool, Any, Any, str, dict]] = []
    inputs = _prefetch_inputs(db, symbols)
    loaded_at = time.perf_counter()
    for symbol in symbols:
        try:
            loaded = inputs[symbol]
            if isinstance(loaded, BaseException):
                raise loaded
            prices, source, observation = loaded
            stats["daily_loads"] += 1
            stats["intraday_loads"] += 1
        except Exception as exc:
            stats["daily_loads"] += 1
            for strategy_type, _research_only, row in bound:
                scope = scopes.get(strategy_type)
                if scope is not None and symbol not in scope:
                    continue
                # The per-pair path resolved the strategy before loading data.
                outcomes[(symbol, strategy_type)] = row if isinstance(row, BaseException) else exc
            continue
        fingerprint = _frame_fingerprint(prices)
        symbol_start = len(pending)
        for strategy_type, research_only, row in bound:
            scope = scopes.get(strategy_type)
            if scope is not None and symbol not in scope:
                stats["out_of_scope_pairs"] += 1
                continue
            if isinstance(row, BaseException):
                outcomes[(symbol, strategy_type)] = row
                continue
            try:
                if every_minute.get(strategy_type, True):
                    ledger.refuse_session_gap(observation)
                generated = _generate(strategy_type, row.parameters, symbol, prices, fingerprint, stats)
                if daily_bar.get(strategy_type):
                    # Entry timing must match the backtester's next-open fill;
                    # ``generated`` is a private copy, so the cache is unchanged.
                    generated = gate_daily_bar_entry(generated, evaluated_at, prices)
                generated = refuse_unbelievable_prices(generated, prices, observation.get("close"))
                if parameter_overrides and type(row).__name__ == "GovernedStrategyView":
                    import copy

                    generated = copy.copy(generated)  # never mutate the memoized output
                    generated.features = {**(generated.features or {}), "parameter_set": {
                        "id": row.parameter_set_id, "version": row.parameter_set_version}}
            except Exception as exc:  # one strategy must not stop the fan-out
                outcomes[(symbol, strategy_type)] = exc
                continue
            # ``generated`` is a private copy (see _generate); the readings
            # never change the action.
            generated.features = {**(generated.features or {}), GATE_READINGS_KEY: gate_context.for_prices(prices)}
            pending.append((symbol, strategy_type, research_only, row, generated, source, observation))
        if meta_label is not None and getattr(meta_label, "active", False):
            buys = [(item[1], item[4]) for item in pending[symbol_start:] if getattr(item[4], "action", None) == "BUY"]
            if buys:
                records = meta_label.evaluate_symbol(symbol, prices, load_spy(), buys)
                for strategy_type, generated in buys:
                    record = records.get(strategy_type)
                    if record is not None:
                        meta_records[(symbol, strategy_type)] = record
                        # ``generated`` is a private copy (see _generate).
                        generated.features = {**(generated.features or {}), "meta_label": record}
        if ranked_types and any(item[1] in ranked_types and getattr(item[4], "action", None) == "BUY"
                                for item in pending[symbol_start:]):
            rank_values[symbol] = sector_ranking.rank_value(symbol, prices)
    rank_records: dict[tuple[str, str], dict] = {}
    if rank_values:
        rank_records = sector_ranking.assign_ranks(
            [(item[0], item[1]) for item in pending if item[1] in ranked_types
             and getattr(item[4], "action", None) == "BUY"], rank_values)
        for item in pending:
            record = rank_records.get((item[0], item[1]))
            if record is not None:  # ``generated`` is a private copy (see _generate)
                item[4].features = {**(item[4].features or {}), sector_ranking.FEATURE_KEY: record}
    computed_at = time.perf_counter()

    # 3. Persist every signal and its ledger event with a single commit.
    if pending:
        now = datetime.now(UTC)
        rows = [
            ledger._build_stock_paper_signal(row, symbol, generated, source, observation, research_only, now)
            for symbol, _strategy_type, research_only, row, generated, source, observation in pending
        ]
        try:
            _persist_signals(db, rows)
            db.commit()
            stats["commits"] += 1
        except Exception as exc:
            db.rollback()
            for symbol, strategy_type, *_rest in pending:
                outcomes[(symbol, strategy_type)] = exc
        else:
            stats["signals_persisted"] = len(rows)
            for signal, (symbol, strategy_type, research_only, _row, _gen, _src, observation) in zip(rows, pending):
                outcome = ledger._stock_paper_signal_result(signal, strategy_type, observation, research_only)
                if (symbol, strategy_type) in meta_records:
                    outcome["meta_label"] = meta_records[(symbol, strategy_type)]
                if (symbol, strategy_type) in rank_records:
                    outcome[sector_ranking.FEATURE_KEY] = rank_records[(symbol, strategy_type)]
                outcomes[(symbol, strategy_type)] = outcome
    finished = time.perf_counter()
    stats["timing_ms"] = {
        "resolve_strategies": round((resolved_at - started) * 1000, 1),
        "load": round((loaded_at - resolved_at) * 1000, 1),
        "load_and_compute": round((computed_at - resolved_at) * 1000, 1),
        "persist": round((finished - computed_at) * 1000, 1),
        "total": round((finished - started) * 1000, 1),
    }
    logger.info(
        "stock paper signal batch: symbols=%s strategies=%s daily_loads=%s intraday_loads=%s "
        "computes=%s cache_hits=%s persisted=%s load_ms=%s persist_ms=%s total_ms=%s",
        stats["symbols"], stats["strategies"], stats["daily_loads"], stats["intraday_loads"],
        stats["strategy_computes"], stats["strategy_cache_hits"], stats["signals_persisted"],
        stats["timing_ms"]["load"], stats["timing_ms"]["persist"], stats["timing_ms"]["total"],
    )
    return outcomes, stats
