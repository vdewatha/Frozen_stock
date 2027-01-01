"""The process dies at each kind of step of a trade, and comes back to the same trades.

One simulated week is played twice: undisturbed, and with a process that dies the
first time it reaches each kind of durable step. A durable step is a database
commit, or a broker order whose answer was never read. What was not committed is
lost, the broker carries on, and the jobs run again five minutes or more later.
"""
from __future__ import annotations

import copy
import os
import sys
from collections import Counter

import pytest
from sqlalchemy import event

from app.services.market_simulator import crisis, evidence
from app.services.market_simulator.crisis_market import make_market

RULES = copy.deepcopy(crisis.load_rules())
RULES["scenarios"]["killed"] = {"text": "a 10% slide, and the resting stops vanish", "shape": "slide", "size": -0.1,
                                "drop_stops": "11:00"}
RULES["calendar"] |= {"shock_session": "2023-03-14", "last_session": "2023-03-15"}


class Killed(BaseException):
    """Nothing in the app catches this, as nothing catches a kill."""


def _caller() -> str:
    frame = sys._getframe(2)
    while frame is not None:
        path = frame.f_code.co_filename.replace(os.sep, "/")
        if "/app/services/" in path and "/market_simulator/" not in path:
            return f"{os.path.basename(path)[:-3]}.{frame.f_code.co_name}"
        frame = frame.f_back
    return "the job itself"


def _play(monkeypatch, *, kill: bool):
    dead, deaths = [False], []

    class Run(crisis.CrisisRun):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.job, self.morning_owed = "", False
            event.listen(self.database.engine, "before_cursor_execute", lambda *_a: self._alive())
            session_class = self.database.sessions.class_
            real_commit = session_class.commit

            def commit(session):
                self._alive()
                real_commit(session)
                self._reached("commit")

            session_class.commit = commit
            for name in ("submit_order", "cancel_order", "account", "positions", "orders", "fills", "order_by_client_id"):
                setattr(self.broker, name, self._call(name, getattr(self.broker, name)))

        def minutes(self, day):
            if day in self.watched:
                return super().minutes(day)
            return tuple(range(1, 75, 5)) + (121, 241, 361)  # every five minutes while the day's buys are made

        def _alive(self):
            if dead[0]:
                raise Killed

        def _call(self, name, real):
            def call(*args, **kwargs):
                self._alive()
                answer = real(*args, **kwargs)
                if name in ("submit_order", "cancel_order"):
                    self._reached(f"{name} {args[0]['side']}" if isinstance(args[0], dict) else name)
                return answer
            return call

        def _reached(self, what):
            label = f"{self.job}: {what} in {_caller()}"
            if kill and self.job and label not in deaths:
                deaths.append(label)
                dead[0] = True
                raise Killed

        def _job(self, db, name, work):
            self.job = name
            try:
                return super()._job(db, name, work)
            finally:
                self.job = ""
                self._alive()  # a handler that swallowed the kill does not bring the process back

        def step(self, moment, first):
            first, self.morning_owed = first or self.morning_owed, False
            try:
                super().step(moment, first)
            except Killed:
                self.morning_owed = first  # the day's prices are still to be loaded, by the next process
                dead[0] = False
                evidence.clear_live_caches()  # what the process kept in memory

        def close_session(self, day):
            nonlocal kill
            was, kill = kill, False  # the day's book-keeping after the close is not a trade
            try:
                super().close_session(day)
            finally:
                kill = was

    monkeypatch.setattr(crisis, "CrisisRun", Run)
    spec = RULES["scenarios"]["killed"]
    run = crisis._one(RULES, "killed", 1, make_market(spec, 1, RULES))
    return run, deaths


def _entries(run) -> Counter:
    return Counter((order.submitted_at.date().isoformat(), order.symbol, str(order.qty))
                   for order in run.broker.order_book.values() if order.side == "buy")


@pytest.mark.timeout(900)   # two simulated weeks: 160 s on GitHub, over its usual 300 on a slow day
def test_dying_once_at_every_kind_of_step_loses_and_doubles_nothing(monkeypatch):
    with monkeypatch.context() as patch:
        undisturbed, _ = _play(patch, kill=False)
    with monkeypatch.context() as patch:
        killed, deaths = _play(patch, kill=True)

    for needed in ("reserve_stock_paper_order", "submit_order buy in stock_paper_ledger.dispatch_reserved_order",
                   "commit in stock_paper_ledger.dispatch_reserved_order", "submit_order sell in stock_exit_rearm",
                   "commit in stock_exit_rearm", "_reconcile_locked_account"):
        assert any(needed in label for label in deaths), (needed, deaths)
    assert _entries(killed) == _entries(undisturbed) and _entries(killed)
    result = crisis.judge(killed)
    assert [mark for mark, answer in result["marks"].items() if answer == "fail"] == [], result["violations"][:5]
