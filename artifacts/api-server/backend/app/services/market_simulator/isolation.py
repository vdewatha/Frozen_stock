"""Walls between a replay and everything real.

``isolated`` closes four doors while it is active:

* network: every socket connection and name lookup raises;
* brokers: the real paper broker clients cannot be constructed;
* database: the application's configured engine refuses to connect, and the
  shared ``SessionLocal`` factory is pointed at the throwaway database;
* credentials: every secret setting is blanked. The data-feed key is replaced
  by a marker because the live feed check only asks whether one is present.
"""
from __future__ import annotations

import os
import socket
import tempfile
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Iterator, Mapping

FAKE_FEED_KEY = "simulator-has-no-credential"

# Set before ``app.core.config`` is first imported by the command-line run.
# Values mirror the paper block of ``.replit``; no secret is among them.
PRODUCTION_LIKE_ENV = {
    "DATABASE_URL": "sqlite:////nonexistent/market-simulator-has-no-app-database.sqlite",
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "ENVIRONMENT": "local",
    "ALLOW_LIVE_TRADING": "false",
    "ACTIVE_PAPER_BROKER": "alpaca_paper",
    "ACTIVE_MARKET_DATA_PROVIDER": "alpaca_iex",
    "ALPACA_PAPER_ZERO_COMMISSION_CONTRACT": "true",
}
PRODUCTION_LIKE_SETTINGS = {
    "paper_daily_bar_entry_window_end_minutes": 375,
    "paper_entry_open_buffer_minutes": 15,
    "paper_entry_close_buffer_minutes": 10,
    "paper_exploration_enabled": True,
    "paper_exploration_risk_fraction": 0.005,
    "paper_exploration_max_positions": 20,
    "exploration_budget_fraction": 0.025,
    "exploration_weekly_budget_fraction": 0.075,
    "paper_signal_load_workers": 1,
}


class IsolationError(RuntimeError):
    """The replay tried to reach something real."""


class NetworkBlocked(IsolationError):
    pass


class BrokerBlocked(IsolationError):
    pass


class DatabaseBlocked(IsolationError):
    pass


def import_app_without_dotenv() -> None:
    """Import the settings with no ``.env`` in reach.

    ``Settings`` reads ``.env`` from the working directory, so the first
    import happens from an empty folder and with the values above.
    """
    import sys

    if "app.core.config" in sys.modules:
        raise IsolationError("app.core.config is already loaded; call import_app_without_dotenv first")
    before = os.getcwd()
    saved = dict(os.environ)
    with tempfile.TemporaryDirectory(prefix="market-simulator-cwd-") as empty:
        try:
            os.chdir(empty)
            for name in list(os.environ):
                if any(mark in name.upper() for mark in ("KEY", "SECRET", "TOKEN", "PASSWORD", "DATABASE", "REDIS")):
                    os.environ.pop(name)
            os.environ.update(PRODUCTION_LIKE_ENV)
            import app.core.config  # noqa: F401
            import app.db.session  # noqa: F401
        finally:
            os.chdir(before)
            os.environ.clear()
            os.environ.update(saved)


@lru_cache(maxsize=1)
def preload_services() -> int:
    """Import every live service before any clock is replaced.

    A module first imported while the clock is frozen would build its classes
    on the stand-in types. Returns the number of modules.
    """
    import importlib
    import pkgutil

    import app.services

    names = [module.name for module in pkgutil.walk_packages(app.services.__path__, "app.services.")
             if not module.name.startswith("app.services.market_simulator")]
    for name in names:
        importlib.import_module(name)
    return len(names)


def _blocked_network(*_args, **_kwargs):
    raise NetworkBlocked("The market simulator has no network access")


def _blocked_broker(*_args, **_kwargs):
    raise BrokerBlocked("The market simulator cannot build a real broker client")


def _blocked_database(*_args, **_kwargs):
    raise DatabaseBlocked("The market simulator cannot open the application's database")


class Patches:
    """Attribute patches undone in reverse order."""

    def __init__(self) -> None:
        self._undo: list = []

    def set(self, target: Any, name: str, value: Any) -> None:
        # ``__dict__`` first: a class attribute must come back as the raw
        # descriptor, not as the bound value ``getattr`` returns.
        original = vars(target)[name] if name in getattr(target, "__dict__", {}) else getattr(target, name)
        self._undo.append((target, name, original))
        setattr(target, name, value)

    def undo(self) -> None:
        while self._undo:
            target, name, original = self._undo.pop()
            setattr(target, name, original)


@contextmanager
def isolated(database, overrides: Mapping[str, Any] | None = None) -> Iterator[Patches]:
    """Run the enclosed block with every real edge closed."""
    from pydantic import SecretStr
    from sqlalchemy import event

    from app.core.config import settings
    from app.db import session as app_session
    from app.services import stock_paper_ledger as ledger

    if settings.allow_live_trading:
        raise IsolationError("Refusing to start: live trading is allowed in these settings")
    patches = Patches()
    original_bind = app_session.SessionLocal.kw.get("bind")
    app_engine = app_session.engine
    try:
        event.listen(app_engine, "engine_connect", _blocked_database)
        event.listen(app_engine, "do_connect", _blocked_database)
        app_session.SessionLocal.configure(bind=database.engine)

        patches.set(socket.socket, "connect", _blocked_network)
        patches.set(socket.socket, "connect_ex", _blocked_network)
        patches.set(socket.socket, "sendto", _blocked_network)
        patches.set(socket, "create_connection", _blocked_network)
        patches.set(socket, "getaddrinfo", _blocked_network)

        for client in (ledger.AlpacaPaperClient, ledger.TradierPaperClient):
            patches.set(client, "_request_response", _blocked_broker)
            patches.set(client, "__init__", _blocked_broker)

        for name in type(settings).model_fields:
            if isinstance(getattr(settings, name), SecretStr):
                patches.set(settings, name, SecretStr(""))
        for name in ("paper_alpaca_api_key", "paper_alpaca_api_secret", "tradier_market_data_api_key"):
            patches.set(settings, name, SecretStr(FAKE_FEED_KEY))
        patches.set(settings, "paper_broker_account_id", "")
        for name, value in {**PRODUCTION_LIKE_SETTINGS, **dict(overrides or {})}.items():
            patches.set(settings, name, value)
        yield patches
    finally:
        patches.undo()
        app_session.SessionLocal.configure(bind=original_bind)
        event.remove(app_engine, "engine_connect", _blocked_database)
        event.remove(app_engine, "do_connect", _blocked_database)
