"""Drives the live signal cycle through historical sessions.

One step, at each simulated decision time:

1. the clock moves; 2. the broker plays the market since the last step;
3. newly published data is written; 4. the live reconciliation runs;
5. the live signal cycle runs and may submit orders.

After the close the broker resolves the rest of the day, day orders expire and
the ledger reconciles once more.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Mapping, Sequence

from . import evidence
from .asof import DAILY_PUBLICATION_LAG, AsOfStore, session_bounds
from .branches import AS_LIVE, Branch
from .broker import ExecutionAssumptions, SimBroker
from .clock import SimClock, cycle_times, frozen_time, sessions_between
from .database import SimDatabase
from .dataset import Dataset
from .feed import MarketFeed
from .isolation import isolated, preload_services
from .record import assert_window_allowed, code_commit

# Decision times in minutes after the open: one for exits before entries are
# allowed, one when they open, then later chances for orders that did not fill.
DEFAULT_MINUTES = (6, 16, 21, 31, 61, 121, 241, 301, 361)
# The live reconciliation must be at most eight minutes old, so one runs before each cycle.


class SimulationError(RuntimeError):
    """The replay broke one of its own rules; its output must not be used."""


@dataclass(frozen=True)
class SimulationConfig:
    name: str
    start: date
    end: date
    symbols: tuple[str, ...]
    seed: int = 20261226
    starting_cash: Decimal = Decimal("100000")
    minutes_after_open: tuple[int, ...] = DEFAULT_MINUTES
    execution: ExecutionAssumptions = ExecutionAssumptions()
    outages: tuple[evidence.Outage, ...] = ()
    settings: Mapping[str, Any] = field(default_factory=dict)
    # ``(time, settings)`` pairs, applied in order: the values paper ran with from that moment.
    dated_settings: tuple[tuple[datetime, Mapping[str, Any]], ...] = ()
    # Decisions and fills are kept; equity, profit and marks are not computed
    # into the output. Required for any window in protected data.
    decisions_only: bool = False
    # Speed only; a test holds the output identical either way.
    reuse_daily_reads: bool = True

    def as_dict(self) -> dict:
        return {
            "name": self.name, "start": self.start.isoformat(), "end": self.end.isoformat(),
            "symbols": list(self.symbols), "seed": self.seed, "starting_cash": str(self.starting_cash),
            "minutes_after_open": list(self.minutes_after_open), "execution": self.execution.as_dict(),
            "outages": [item.as_dict() for item in self.outages], "settings": dict(self.settings),
            "dated_settings": [{"from": since.isoformat(), **values} for since, values in self.dated_settings],
            "decisions_only": self.decisions_only,
        }


@dataclass
class Checkpoint:
    """Everything needed to continue a run from just before one decision."""

    at: datetime
    clock_now: datetime
    database: SimDatabase
    broker: SimBroker
    feed_state: dict
    decisions: list[dict]
    equity: list[dict]
    counters: dict

    def close(self) -> None:
        self.database.close()


@dataclass
class ReplayResult:
    config: SimulationConfig
    branch: Branch
    decisions: list[dict]
    fills: list[dict]
    orders: list[dict]
    rejections: list[dict]
    equity: list[dict]
    counters: dict
    lineup: list[dict]
    final: dict
    checkpoint: Checkpoint | None = None


_KEPT = ("symbol", "strategy", "signal_action", "gated_action", "status", "reason_code", "reason", "mode",
         "reference_price", "order_status", "order_id")


def _decision_rows(result: Mapping, now: datetime) -> list[dict]:
    """The cycle's outcomes that mean something: a wish to trade, a refusal or a failure."""
    rows = []
    for item in result.get("results") or []:
        wants = item.get("signal_action") in {"BUY", "SELL"} or item.get("gated_action") == "BUY"
        if not wants and item.get("status") not in {"blocked", "failed", "submitted", "deferred"}:
            continue
        row = {"at": now.isoformat(), "session": now.date().isoformat()}
        row.update({key: item.get(key) for key in _KEPT})
        if isinstance(item.get("exit_policy"), Mapping):
            row["exit_reason"] = item["exit_policy"].get("reason")
        rows.append(row)
    return rows


def check_accounting(broker: SimBroker, starting_cash: Decimal) -> None:
    """Cash and shares must equal the start plus the fills, exactly."""
    cash, held = Decimal(starting_cash), {}
    for row in broker.activity:
        qty, price, sign = Decimal(row["qty"]), Decimal(row["price"]), 1 if row["side"] == "buy" else -1
        cash -= sign * qty * price + Decimal(row["commission"])
        held[row["symbol"]] = held.get(row["symbol"], Decimal("0")) + sign * qty
    held = {symbol: qty for symbol, qty in held.items() if qty}
    if cash != broker.cash or held != broker.holdings:
        raise SimulationError(f"Accounting broke: cash {broker.cash} vs {cash}, holdings {broker.holdings} vs {held}")
    if broker.cash < 0 or any(qty < 0 for qty in held.values()):
        raise SimulationError("The simulated account went negative")


class _Run:
    """The state of one replay between steps."""

    def __init__(self, config: SimulationConfig, dataset: Dataset, branch: Branch, resume: Checkpoint | None,
                 events: Sequence[Mapping]):
        self.config, self.branch, self.events = config, branch, events
        execution = branch.execution(config.execution) if branch.execution else config.execution
        sessions = sessions_between(config.start, config.end)
        if not sessions:
            raise SimulationError(f"No NYSE session between {config.start} and {config.end}")
        self.sessions = sessions
        first_open = session_bounds(sessions[0])[0]
        self.clock = SimClock(resume.clock_now if resume else first_open - timedelta(minutes=30))
        self.store = AsOfStore(dataset, self.clock)
        self.feed = self.make_feed()
        if resume is None:
            self.database = SimDatabase(self.clock)
            self.broker = self.make_broker(execution)
            self.decisions, self.equity = [], []
            self.counters = {"cycles": 0, "skipped_cycles": 0, "halts": [], "signals": 0}
        else:
            self.database = SimDatabase(self.clock, copy_from=resume.database)
            self.broker = resume.broker.clone(self.store, self.clock, assumptions=execution)
            self.feed.restore(resume.feed_state)
            self.decisions, self.equity = [dict(r) for r in resume.decisions], [dict(r) for r in resume.equity]
            self.counters = {**resume.counters, "halts": list(resume.counters["halts"])}
        self.resumed_at = resume.at if resume else None
        self.daily_memo = evidence.DailyHistoryMemo()

    # What a special-purpose run replaces (``crisis.py``).

    def make_feed(self) -> MarketFeed:
        return MarketFeed(self.store, self.config.symbols)

    def make_broker(self, execution: ExecutionAssumptions) -> SimBroker:
        return SimBroker(self.store, self.clock, cash=self.config.starting_cash, seed=self.config.seed,
                         assumptions=execution)

    def minutes(self, day: date) -> tuple[int, ...]:
        return self.config.minutes_after_open

    def install(self, patches) -> None:
        """Extra patches for the length of the run."""

    @contextmanager
    def session(self):
        with self.database.sessions() as db:
            yield db

    def setup(self) -> None:
        from app.services.seed import seed_defaults
        from app.services.stock_paper_ledger import initialize_stock_paper_account

        with self.session() as db:
            self.feed.ensure_assets(db)
            seed_defaults(db)
            db.commit()
            evidence.record_calendar(db, self.events, self.clock.now)
            self.feed.load_daily(db, self.clock.now)
            initialize_stock_paper_account(db, self.broker)
            db.commit()

    def lineup(self) -> list[dict]:
        from app.models import Strategy

        with self.session() as db:
            return [{"id": row.id, "strategy": row.strategy_type, "status": row.current_status,
                     "active": bool(row.is_active)} for row in db.query(Strategy).order_by(Strategy.id).all()]

    def _reconcile(self, db) -> None:
        from app.services.stock_paper_ledger import reconcile_stock_paper_account

        try:
            state = reconcile_stock_paper_account(db, self.broker)
        except Exception as exc:
            db.rollback()
            state = {"status": "error", "reason": f"{exc.__class__.__name__}: {exc}"}
        if state.get("status") not in {"reconciled", "ok"}:
            self.counters["halts"].append({"at": self.clock.now.isoformat(), "status": state.get("status"),
                                           "reason": state.get("reason") or state.get("halt_reason")})

    def step(self, moment: datetime, first: bool) -> None:
        self.clock.advance_to(moment)
        self.broker.advance()
        with self.session() as db:
            if first:
                self.feed.drop_minutes(db)
                self.feed.load_daily(db, moment)
                self.daily_memo.forget()
            evidence.pin_session_inputs(self.store, moment)
            self.feed.load_minutes(db, moment)
            self._work(db, moment)

    def _work(self, db, moment: datetime) -> None:
        """The app's own jobs at one decision time."""
        self._reconcile(db)
        self._cycle(db, moment)

    def _cycle(self, db, moment: datetime) -> None:
        from app.services.stock_paper_autotrader import run_stock_paper_signal_cycle

        result = run_stock_paper_signal_cycle(db)
        self.counters["cycles"] += 1
        self.counters["signals"] += int(result.get("signal_count") or 0)
        if result.get("status") == "skipped":
            self.counters["skipped_cycles"] += 1
            self.decisions.append({"at": moment.isoformat(), "session": moment.date().isoformat(), "symbol": None,
                                   "strategy": None, "status": "cycle_skipped", "reason": result.get("reason")})
        self.decisions += _decision_rows(result, moment)

    def close_session(self, day: date) -> None:
        self.clock.advance_to(session_bounds(day)[1] + DAILY_PUBLICATION_LAG)
        self.broker.advance()
        self.broker.end_session()
        with self.session() as db:
            self._reconcile(db)
            self._check_ledger(db)
        check_accounting(self.broker, self.config.starting_cash)
        if not self.config.decisions_only:
            self.equity.append({"session": day.isoformat(), "equity": str(self.broker.last_equity),
                                "cash": str(self.broker.cash), "positions": len(self.broker.holdings)})

    def _check_ledger(self, db) -> None:
        from app.models.stock_paper import StockPaperPosition

        ledger = {row.symbol: Decimal(row.quantity) for row in db.query(StockPaperPosition).all() if row.quantity}
        if not self.counters["halts"] and ledger != self.broker.holdings:
            raise SimulationError(f"Ledger positions {ledger} differ from the broker's {self.broker.holdings}")

    def checkpoint(self, at: datetime) -> Checkpoint:
        clock = SimClock(self.clock.now)
        return Checkpoint(at=at, clock_now=self.clock.now, database=SimDatabase(clock, copy_from=self.database),
                          broker=self.broker.clone(self.store, clock), feed_state=self.feed.state(),
                          decisions=[dict(row) for row in self.decisions], equity=[dict(row) for row in self.equity],
                          counters={**self.counters, "halts": list(self.counters["halts"])})


def replay(config: SimulationConfig, dataset: Dataset, *, branch: Branch = AS_LIVE, events: Sequence[Mapping] = (),
           checkpoint_at: datetime | None = None, resume: Checkpoint | None = None, progress=None,
           run_type: type["_Run"] = _Run) -> ReplayResult:
    """Run ``config`` over ``dataset`` and return every decision, order and fill.

    ``checkpoint_at`` saves the state just before the first decision at or
    after that time. ``resume`` continues from such a state, normally under
    another ``branch``.
    """
    from app.core.config import settings as app_settings

    assert_window_allowed(config, dataset)
    code_commit()
    preload_services()
    run = run_type(config, dataset, branch, resume, events)
    checkpoint = None
    previous_level = logging.getLogger("app").level
    logging.getLogger("app").setLevel(logging.CRITICAL)
    try:
        with isolated(run.database, config.settings) as patches, frozen_time(run.clock):
            for name in {name for _since, values in config.dated_settings for name in values}:
                patches.set(app_settings, name, getattr(app_settings, name))  # so that it is put back
            evidence.clear_live_caches()
            evidence.install(patches, lambda: run.broker, config.outages)
            if config.reuse_daily_reads:
                run.daily_memo.install(patches)
            if branch.install is not None:
                branch.install(patches, config.seed)
            run.install(patches)
            if resume is None:
                run.setup()
            lineup = run.lineup()
            for index, day in enumerate(run.sessions):
                closes = session_bounds(day)[1] + DAILY_PUBLICATION_LAG
                if closes <= run.clock.now:
                    continue
                for position, moment in enumerate(cycle_times(day, run.minutes(day))):
                    if run.resumed_at is not None and moment < run.resumed_at:
                        continue
                    for since, values in config.dated_settings:
                        if since <= moment:
                            for name, value in values.items():
                                setattr(app_settings, name, value)
                    if checkpoint_at is not None and checkpoint is None and moment >= checkpoint_at:
                        checkpoint = run.checkpoint(moment)
                    run.step(moment, first=position == 0)
                run.close_session(day)
                if progress is not None:
                    progress(index + 1, len(run.sessions), day)
            final = {"open_positions": len(run.broker.holdings), "open_orders": sum(
                order.status in {"new", "partially_filled"} for order in run.broker.order_book.values())}
            if not config.decisions_only:
                final |= {"cash": str(run.broker.cash), "equity": str(run.broker.last_equity)}
        return ReplayResult(config=config, branch=branch, decisions=run.decisions, fills=run.broker.fills(),
                            orders=run.broker.orders(), rejections=list(run.broker.rejections), equity=run.equity,
                            counters=run.counters, lineup=lineup, final=final, checkpoint=checkpoint)
    finally:
        evidence.clear_live_caches()
        logging.getLogger("app").setLevel(previous_level)
        run.database.close()
