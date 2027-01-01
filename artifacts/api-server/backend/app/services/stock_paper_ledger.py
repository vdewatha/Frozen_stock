"""Paper-account import, reconciliation, and safe order lifecycle.

Dispatch is explicitly operator-triggered after a durable reservation; it commits
before one POST and turns an ambiguous outcome into a halt rather than a retry.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN
import hashlib
import json
import logging
import math
import re
import time
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    CorporateAction, IntradayBar, RiskRule, Strategy, StrategySignal,
    StockLearningCycle, StockPaperRunApproval, StockPaperTrial,
    StockPaperRecoveryState,
)
from app.models.stock_paper import (
    StockPaperAccount, StockPaperBrokerActivity, StockPaperEquitySnapshot,
    StockPaperFill, StockPaperLedgerEvent, StockPaperOrder, StockPaperPosition, StockPaperStrategyEvidence,
    StockPaperTrialLot,
)
from app.services.intraday_data import MARKET_DATA_PROVIDER, feed_status, session_bounds
from app.services.price_ticks import broker_limit_price, price_tick as _price_tick
from app.services.risk import DEFAULT_RISK_RULES, PortfolioState, StrategyState, approve_trade
from app.services.strategies.registry import get_strategy
from app.services.trusted_data import (
    UntrustedMarketData, trusted_history, trusted_intraday_observation, trusted_signal_inputs,
)
from app.services.forward_gate_readings import FEATURE_KEY as GATE_READINGS_KEY, gate_readings
from app.services import alpaca_activity_v2

logger = logging.getLogger(__name__)
ALPACA_PAPER_URL = "https://paper-api.alpaca.markets"
TRADIER_SANDBOX_URL = "https://sandbox.tradier.com/v1"
LEGACY_BROKER = "alpaca_paper"
BROKER = LEGACY_BROKER
UTC = timezone.utc
UNKNOWN_COSTS_REASON = "Broker-reported commissions/spread/slippage are incomplete; costs are unknown."
ACCOUNTING_RESIDUAL_REVIEW_REASON = "Prior unexplained cash or position residual requires manual accounting review"
PROBE_HALT = "Paper integration probe reserved; broker reconciliation and recovery review required"
RECONCILIATION_OVERLAP = timedelta(minutes=10)
# Alpaca's by-client-id lookup can lag a just-sent order; after this grace an
# explicit "no such order" for an entry that never got a broker id is final.
UNSUBMITTED_ORDER_GRACE = timedelta(minutes=5)
ORDER_NEVER_ARRIVED = "order_resolution"  # ledger event: closed as "rejected", but the broker never received it
# The broker could not be read. The next reconciliation that matches in full clears it.
PROVIDER_UNAVAILABLE_REASON = "Alpaca paper broker is unavailable or returned invalid data"
# Halts that only mean "an order outcome was uncertain"; a reconciliation that
# accounts for every order clears them.
UNCERTAIN_ORDER_HALT_REASONS = frozenset({
    "Order submission outcome is uncertain; read-only broker lookup/reconciliation required",
    "Nonterminal client order has no broker lookup result",
})
# Halts for a stored broker activity that came back changed. Every pass fetches
# the full activity history and compares it with the stored rows, so a pass
# that ends clean proves the broker serves the original record again. After
# ``CHANGED_EVIDENCE_CLEAN_PASSES`` in a row the halt is answered. Nothing
# cleared it before: one odd reply stopped the account until someone pressed
# Resume (2026-12-26).
ACTIVITY_CHANGED_REASON = "Broker activity immutable fields changed; refusing corrupted evidence"
FILL_CHANGED_REASON = "Broker fill immutable fields changed; refusing corrupted evidence"
CHANGED_EVIDENCE_HALT_REASONS = frozenset({
    ACTIVITY_CHANGED_REASON, FILL_CHANGED_REASON, alpaca_activity_v2.MISSING_ACTIVITY_REASON,
})
CHANGED_EVIDENCE_CLEAN_PASSES = 2
NONTERMINAL_ORDER_STATUSES = frozenset({"new", "accepted", "pending_new", "partially_filled", "pending_cancel", "pending_replace", "open", "held", "stopped", "calculated", "reserved", "submitting", "unknown"})
# Alpaca's rare words for an order that is still alive. It may be cancelled, and
# can fill, until it is filled, cancelled, expired or rejected.
RARE_LIVE_STATUSES = frozenset({"accepted_for_bidding", "suspended"})


def ledger_status(raw: dict, missing: str = "unknown") -> str:
    """The broker's order status in the words this app knows. ``raw_payload`` keeps the original.

    A live stop that read as ended was not cancelled by "Cancel and flatten",
    so the broker refused the sale of the shares it holds. ``done_for_day`` ends
    an order for one day; any other order goes on at the next session.
    """
    status = str(raw.get("status") or missing)
    another_day = status == "done_for_day" and str(raw.get("time_in_force") or "day").lower() != "day"
    if not another_day and status not in RARE_LIVE_STATUSES:
        return status
    try:
        filled = Decimal(str(raw.get("filled_qty") or 0))
    except InvalidOperation:
        filled = Decimal("0")
    return "partially_filled" if filled > 0 else "accepted"


# "recovery_flatten" is not here on purpose: only stock_recovery creates those
# sells, and a paused account and a late price feed let them through. An order
# reserved in any other way may not claim to be one.
ALLOWED_ORDER_SOURCES = frozenset({
    "manual_control_room", "manual_close", "manual_reduce",
    "broker_import", "scheduled_paper_signal", "paper_exploration", "target_weight_book", "cost_probe",
})
# A person's Close and Reduce buttons. The app picks their price, and a stop that
# rests on the same shares makes way for them when they are sent.
MANUAL_EXIT_SOURCES = frozenset({"manual_close", "manual_reduce"})
STOP_MADE_WAY = "stop_made_way"  # the ledger event
# How long a sale waits for the broker to confirm that the stop is cancelled.
STOP_CANCEL_CHECKS, STOP_CANCEL_PAUSE_SECONDS = 5, 1.0
# Cost probes (cost_probes.py): one-share paper round trips that keep the cost
# cells filling. Their own source and client-order-id prefix keep them out of
# trade attribution, the loss diagnosis and every scoreboard.
PROBE_SOURCE = "cost_probe"
PROBE_CLIENT_PREFIX = "sp-probe-"
# Autonomous sources that must pass the scheduled launch admission gates.
AUTONOMOUS_ORDER_SOURCES = frozenset({"scheduled_paper_signal", "paper_exploration", "target_weight_book"})
EXPLORATION_SOURCE = "paper_exploration"
# Netted rebalance orders of the slow book (``target_weight_book``): bound to a
# sleeve row instead of a signal, for the book's own symbols only, and the only
# orders the governed target-weight risk exemption applies to.
TARGET_WEIGHT_SOURCE = "target_weight_book"
EXPLORATION_STRATEGY_STATUSES = frozenset({"paper_trading_candidate", "research"})
MAX_REFERENCE_PRICE_DEVIATION = Decimal("0.02")
# Broker-side exits.  Alpaca rejects bracket/OTO/OCO orders on fractional
# quantities ("fractional orders must be simple orders"), and allows only
# ``day``/``gtc`` for advanced classes.  Entries that carry exits are therefore
# whole-share ``gtc`` orders so the stop-loss and take-profit legs keep working
# at the broker overnight and while this app is slow, restarting or paused.
ENTRY_EXIT_ORDER_CLASSES = frozenset({"bracket", "oto"})
BROKER_EXIT_ORDER_CLASSES = frozenset({"bracket", "oto", "oco"})
EXIT_LEG_ROLES = frozenset({"take_profit", "stop_loss"})
EXIT_ENTRY_TIME_IN_FORCE = "gtc"
STALE_ENTRY_STATUSES = frozenset({"new", "accepted", "pending_new", "partially_filled"})
# Reconciliation runs every five minutes and stamps the snapshot when it
# starts.  At five minutes the limit equalled the interval, so every order
# path was refused as "snapshot is stale" from the moment a pass was due
# until it finished (40-85 s on the hosted database).  Eight minutes covers
# one interval plus a slow pass; two missed passes still refuse.
MAX_BROKER_SNAPSHOT_AGE = timedelta(minutes=8)
TRADIER_PAPER_EVIDENCE = {
    "complete": False,
    "status": "incomplete",
    "orders_scope": "current_session",
    "transaction_history_scope": "unavailable_in_sandbox",
    "costs_scope": "unknown_without_complete_activity_history",
    "restart_recovery": "not_provable_from_sandbox_history",
}


class StockPaperError(RuntimeError):
    pass


class BrokerEvidenceChanged(StockPaperError):
    """A stored broker activity came back different; ``activity_id`` names it."""

    def __init__(self, message: str, *, activity_id: str):
        super().__init__(message)
        self.activity_id = activity_id


class StockPaperUnavailable(StockPaperError):
    def __init__(self, message: str, *, status_code: int | None = None, names_client_order_id: bool = False,
                 needs_a_person: bool = False):
        super().__init__(message)
        self.status_code = status_code
        # Not a passing fault of the broker: it says something about the setup or the records.
        self.needs_a_person = needs_a_person
        # The broker's error is about the client order id itself.
        self.names_client_order_id = names_client_order_id


def _broker_busy(exc: Exception) -> bool:
    """The broker was busy, down, or sent something that is not the answer (no status code here).

    A refusal such as 401 or 403 is none of these.
    """
    if not isinstance(exc, StockPaperUnavailable) or exc.needs_a_person:
        return False
    return exc.status_code is None or exc.status_code == 429 or exc.status_code >= 500


# Session-scoped reuse of launch-admission gates within one signal cycle.
LAUNCH_GATES_CACHE_ENABLED = "launch_gates_cache_enabled"
LAUNCH_GATES_CACHE = "launch_gates_cache"
LAUNCH_GATES_REUSE = timedelta(seconds=30)

# A 4xx answer to the order POST itself means the broker did not accept the
# order (e.g. 422 wash-trade or invalid bracket). Timeouts, 429 and 5xx stay
# uncertain: the order may have been accepted.
DEFINITE_REJECT_STATUSES = frozenset({400, 401, 403, 404, 422})
# Except when the answer is about the client order id: an id already in use is,
# as far as we know, a 422 too, and then an order with that id exists. Alpaca
# does not document its exact words, so any mention of the id counts. The
# outcome stays uncertain and reconciliation looks the order up.
CLIENT_ORDER_ID_WORDS = re.compile(r"client.?order.?id", re.IGNORECASE)


class _BrokerRejected(Exception):
    def __init__(self, cause: StockPaperUnavailable):
        super().__init__(str(cause))
        self.cause = cause


class AlpacaPaperGateway(Protocol):
    def account(self) -> dict: ...
    def positions(self) -> list[dict]: ...
    def orders(self, after: datetime | None = None) -> list[dict]: ...
    def fills(self, after: datetime | None = None) -> list[dict]: ...
    def submit_order(self, payload: dict) -> dict: ...
    def cancel_order(self, broker_order_id: str) -> None: ...
    def order_by_client_id(self, client_order_id: str) -> dict | None: ...


class AlpacaPaperClient:
    """Server-only Alpaca client. The trading base URL is deliberately immutable."""

    base_url = ALPACA_PAPER_URL
    supports_bracket_orders = True
    # Set only inside ``one_connection``: the client that block's requests share.
    _kept_clients: list[httpx.Client] | None = None

    def _headers(self) -> dict[str, str]:
        if settings.paper_account_belongs_to_published_app:
            raise StockPaperUnavailable(
                "This workspace has no paper account of its own, and the shared keys belong to the published "
                "app. Set DEV_PAPER_ALPACA_API_KEY, DEV_PAPER_ALPACA_API_SECRET and DEV_PAPER_BROKER_ACCOUNT_ID."
            )
        key, secret = settings.paper_broker_credentials()
        if not key or not secret:
            raise StockPaperUnavailable("Alpaca paper credentials are not configured", needs_a_person=True)
        return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "Accept": "application/json"}

    @contextmanager
    def one_connection(self):
        """Send the requests made inside the block over one kept-alive connection.

        A request normally opens its own connection, which costs a TCP and TLS
        handshake each time. A reconciliation makes several in a row (account,
        positions, order pages, activity pages, lookups), so it shares one.
        The client is opened by the first request, not here, so a missing
        credential still fails where the request is made. Nothing is retried.
        """
        if self._kept_clients is not None:
            yield  # already inside a block: keep using its connection
            return
        self._kept_clients = []
        try:
            yield
        finally:
            kept, self._kept_clients = self._kept_clients, None
            for client in kept:
                client.close()

    def _send(self, method: str, path: str, *, params: dict | None, payload: dict | None) -> httpx.Response:
        if self._kept_clients is None:
            with httpx.Client(base_url=self.base_url, timeout=20.0, headers=self._headers()) as client:
                return client.request(method, path, params=params, json=payload)
        if not self._kept_clients:
            self._kept_clients.append(httpx.Client(base_url=self.base_url, timeout=20.0, headers=self._headers()))
        return self._kept_clients[0].request(method, path, params=params, json=payload)

    def _request_response(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> tuple[Any, dict[str, str]]:
        try:
            response = self._send(method, path, params=params, payload=payload)
            if response.status_code >= 400:
                # Broker bodies stay redacted; Alpaca's numeric error code
                # (e.g. 40310000 for a wash trade) is enough to diagnose.
                try:
                    body = response.json()
                except ValueError:
                    body = None
                body = body if isinstance(body, dict) else {}
                code = body.get("code")
                raise StockPaperUnavailable(
                    f"Alpaca paper request failed with HTTP {response.status_code}"
                    + (f" (broker code {code})" if isinstance(code, int) and not isinstance(code, bool) else ""),
                    status_code=response.status_code,
                    names_client_order_id=bool(CLIENT_ORDER_ID_WORDS.search(str(body.get("message") or ""))),
                )
            if method == "DELETE" and response.status_code == 204:
                return None, dict(response.headers)
            return response.json(), dict(response.headers)
        except StockPaperUnavailable:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise StockPaperUnavailable(PROVIDER_UNAVAILABLE_REASON) from exc

    def _request(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> Any:
        return self._request_response(method, path, params=params, payload=payload)[0]

    def account(self) -> dict:
        result = self._request("GET", "/v2/account")
        if not isinstance(result, dict) or not result.get("id"):
            raise StockPaperUnavailable("Alpaca paper account response is invalid")
        return result

    def positions(self) -> list[dict]:
        result = self._request("GET", "/v2/positions")
        if not isinstance(result, list):
            raise StockPaperUnavailable("Alpaca paper positions response is invalid")
        return result

    def position(self, symbol: str) -> dict | None:
        """One holding; None only when the broker says that it holds none (HTTP 404)."""
        try:
            result = self._request("GET", f"/v2/positions/{symbol.strip().upper()}")
        except StockPaperUnavailable as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(result, dict) or str(result.get("symbol") or "").upper() != symbol.strip().upper():
            raise StockPaperUnavailable("Alpaca paper position response is invalid")
        return result

    def _activity_pages(self, params: dict[str, str]) -> list[dict]:
        """Backfill activities with Alpaca's last-activity-ID cursor.

        Account activities do not return a continuation token.  When a full
        page is returned, the ID of its last activity is sent as the next
        ``page_token``.  This is intentionally separate from order paging:
        orders are a bare list and use their documented ``until`` timestamp
        cursor instead.
        """
        rows, seen, token = [], {}, None
        for _ in range(100):  # explicit bounded failure rather than silently truncating evidence
            page_params = dict(params)
            if token:
                page_params["page_token"] = token
            result, _headers = self._request_response(
                "GET", "/v2/account/activities", params=page_params
            )
            if isinstance(result, dict):
                keys = [key for key in ("activities", "data") if key in result]
                if len(keys) != 1:
                    raise StockPaperUnavailable("Alpaca paper activity response envelope is invalid")
                page = result[keys[0]]
            else:
                page = result
            if not isinstance(page, list):
                raise StockPaperUnavailable("Alpaca paper paginated response is invalid")
            page_ids = []
            new_ids = []
            for row in page:
                if not isinstance(row, dict):
                    raise StockPaperUnavailable("Alpaca paper activity page contains an invalid record")
                ident = str(row.get("id") or "")
                if not ident:
                    raise StockPaperUnavailable("Alpaca paper activity lacks an identifier")
                page_ids.append(ident)
                if ident in seen and seen[ident] != row:
                    raise StockPaperUnavailable("Alpaca paper activity history contains conflicting duplicate evidence",
                                                needs_a_person=True)
                if ident not in seen:
                    rows.append(row)
                    seen[ident] = row
                    new_ids.append(ident)
            declared_size = int(params.get("page_size") or 0)
            if len(page) < declared_size:
                return rows
            if not page_ids:
                raise StockPaperUnavailable(
                    "Alpaca activity page is full but has no continuation cursor"
                )
            next_token = page_ids[-1]
            if next_token == token:
                raise StockPaperUnavailable(
                    "Alpaca paper activity pagination cursor did not advance"
                )
            if not new_ids:
                raise StockPaperUnavailable(
                    "Alpaca paper activity page repeated without new evidence"
                )
            token = next_token
        raise StockPaperUnavailable("Alpaca paper pagination exceeded safe page limit")

    def _activity_sse(self) -> list[dict]:
        """Replay bounded paper-account Activity SSE evidence.

        The stream is used to enrich the legacy activity rows with the newer
        structured cash-impact fields. Missing commissions remain missing; this
        method never infers or manufactures a fee.
        """
        params = {
            "since": "1970-01-01T00:00:00Z",
            "until": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        try:
            with httpx.stream(
                "GET",
                f"{self.base_url}/v2beta1/events/activities",
                params=params,
                headers=self._headers() | {"Accept": "text/event-stream"},
                timeout=30.0,
            ) as response:
                if response.status_code >= 400:
                    raise StockPaperUnavailable(
                        f"Alpaca paper activity stream failed with HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                rows: list[dict] = []
                data_lines: list[str] = []
                for line in response.iter_lines():
                    if line == "":
                        if data_lines:
                            try:
                                event = json.loads("\n".join(data_lines))
                            except (TypeError, ValueError) as exc:
                                raise StockPaperUnavailable(
                                    "Alpaca paper activity stream returned invalid JSON"
                                ) from exc
                            if isinstance(event, dict):
                                rows.append(event)
                            data_lines = []
                        continue
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:
                    event = json.loads("\n".join(data_lines))
                    if isinstance(event, dict):
                        rows.append(event)
                return rows
        except StockPaperUnavailable:
            raise
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise StockPaperUnavailable(
                "Alpaca paper activity stream is unavailable or invalid"
            ) from exc

    @staticmethod
    def _sse_activity_to_legacy(row: dict) -> dict | None:
        """Map Activity SSE events to the ledger's immutable activity shape."""
        ref_id = str(row.get("ref_id") or "").strip()
        if not ref_id:
            raise StockPaperUnavailable("Alpaca activity stream event lacks ref_id")
        details = row.get("details") if isinstance(row.get("details"), dict) else {}
        activity_type = str(row.get("activity_type") or "").upper()
        effective_date = row.get("settle_date") or str(row.get("at") or "")[:10]
        common = {
            "id": ref_id,
            "activity_source": "alpaca_activity_sse",
            "activity_event_id": row.get("event_id"),
            "net_amount": row.get("net_amount"),
        }
        if activity_type == "TRD":
            return {
                **common,
                "activity_type": "FILL",
                "symbol": details.get("symbol"),
                "side": details.get("side"),
                "qty": row.get("qty"),
                "price": row.get("price"),
                "order_id": details.get("order_id"),
                "transaction_time": row.get("executed_at") or row.get("at"),
                "commission": details.get("commission"),
            }
        if activity_type in alpaca_activity_v2.CASH_TYPES:
            return {
                **common,
                "activity_type": activity_type,
                "activity_sub_type": row.get("activity_subtype"),
                "date": effective_date,
            }
        # Preserve unsupported activity types so the existing ledger can fail
        # closed and request accounting review instead of dropping cash events.
        return {
            **common,
            "activity_type": activity_type,
            "activity_sub_type": row.get("activity_subtype"),
            "date": effective_date,
        }

    def _activity_history(self) -> list[dict]:
        """Merge SSE fields into REST rows without changing stable IDs."""
        legacy = self._activity_pages({"direction": "desc", "page_size": "100"})
        if not settings.alpaca_activity_sse_enabled:
            return legacy
        try:
            stream_rows = [self._sse_activity_to_legacy(row) for row in self._activity_sse()]
        except StockPaperUnavailable:
            # REST remains the compatibility evidence path; the caller still
            # fails closed on missing cost fields and no authority is granted.
            return legacy
        stream_rows = [row for row in stream_rows if row is not None]
        by_ref = {
            str(row.get("id") or "").split("::")[-1]: index
            for index, row in enumerate(legacy)
            if row.get("id")
        }
        merged = list(legacy)
        for row in stream_rows:
            ref = str(row.get("id") or "")
            index = by_ref.get(ref)
            if index is None:
                # REST remains the complete, stable activity journal. The SSE
                # replay is enrichment only; unmatched events must not become
                # duplicate cash transactions with a second identifier.
                continue
            stable = merged[index].get("id")
            existing = dict(merged[index])
            # Activity SSE is intentionally sparse. Preserve the REST row's
            # immutable trade fields and add only newer evidence fields; a
            # sparse replay must never look like a broker-side mutation.
            for key in ("activity_source", "activity_event_id", "net_amount"):
                if row.get(key) is not None:
                    existing[key] = row[key]
            if row.get("commission") is not None and existing.get("commission") is None:
                existing["commission"] = row["commission"]
            existing["id"] = stable
            merged[index] = existing
        return merged

    def orders(self, after: datetime | None = None) -> list[dict]:
        from app.services.alpaca_order_history import collect_orders
        return collect_orders(self._request, StockPaperUnavailable,
                              after=_utc(after - RECONCILIATION_OVERLAP).isoformat() if after else None)

    def fills(self, after: datetime | None = None) -> list[dict]:
        # Fetch all reported account activities for the audit trail.  Fill rows
        # are extracted below; non-fill activity remains durable evidence rather
        # than being silently discarded.
        # Activities are fully backfilled each reconciliation. This prevents a
        # delayed broker activity from being lost behind a short lookback window.
        return self._activity_history()

    def submit_order(self, payload: dict) -> dict:
        # Kept out of all routes; callers must use dispatch_reserved_order.
        return self._request("POST", "/v2/orders", payload=payload)

    def cancel_order(self, broker_order_id: str) -> None:
        try:
            self._request("DELETE", f"/v2/orders/{broker_order_id}")
        except StockPaperUnavailable as exc:
            if exc.status_code == 404:
                return
            raise

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        try:
            result = self._request("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        except StockPaperUnavailable as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(result, dict) or not result.get("id"):
            raise StockPaperUnavailable("Alpaca paper order response is invalid")
        return result

    def asset(self, symbol: str) -> dict | None:
        """Read-only asset record (``tradable``, ``fractionable``); None when the broker does not list it."""
        try:
            result = self._request("GET", f"/v2/assets/{symbol.strip().upper()}")
        except StockPaperUnavailable as exc:
            if exc.status_code == 404:
                return None
            raise
        return result if isinstance(result, dict) else None


class TradierPaperClient:
    """Read/write adapter for the Tradier *sandbox* paper account.

    Tradier's sandbox order endpoint is deliberately the only trading endpoint
    this client can address.  The sandbox order list is current-session-only and
    Tradier does not expose a complete historical activity cursor, so the
    adapter marks every snapshot as incomplete.  The ledger consequently halts
    rather than treating a partial broker view as accounting truth.
    """

    evidence_complete = False
    # The sandbox adapter maps only simple order fields; an advanced order
    # class would be silently downgraded to an entry without exits.
    supports_bracket_orders = False

    def __init__(self) -> None:
        configured = str(getattr(settings, "tradier_sandbox_url", "") or TRADIER_SANDBOX_URL).rstrip("/")
        if configured != TRADIER_SANDBOX_URL:
            raise StockPaperUnavailable("Tradier paper broker URL must be the immutable sandbox endpoint")
        self.base_url = TRADIER_SANDBOX_URL
        self.account_id = str(getattr(settings, "tradier_account_id", "") or "").strip()
        if not self.account_id:
            raise StockPaperUnavailable("Tradier sandbox account ID is not configured")

    def _token(self) -> str:
        value = getattr(settings, "tradier_api_key", "")
        return value.get_secret_value() if hasattr(value, "get_secret_value") else str(value or "")

    def _headers(self) -> dict[str, str]:
        token = self._token()
        if not token:
            raise StockPaperUnavailable("Tradier sandbox credentials are not configured")
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def _request_response(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        form: dict | None = None,
    ) -> tuple[Any, dict[str, str]]:
        try:
            with httpx.Client(base_url=self.base_url, timeout=20.0, headers=self._headers()) as client:
                response = client.request(method, path, params=params, data=form)
            if response.status_code >= 400:
                raise StockPaperUnavailable(
                    f"Tradier sandbox request failed with HTTP {response.status_code}"
                )
            return response.json(), dict(response.headers)
        except StockPaperUnavailable:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise StockPaperUnavailable(
                "Tradier sandbox broker is unavailable or returned invalid data"
            ) from exc

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        form: dict | None = None,
    ) -> Any:
        return self._request_response(method, path, params=params, form=form)[0]

    @staticmethod
    def _one_or_many(value: Any) -> list[dict]:
        if value is None:
            return []
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list) and all(isinstance(row, dict) for row in value):
            return value
        raise StockPaperUnavailable("Tradier sandbox returned an invalid collection")

    def account(self) -> dict:
        response = self._request("GET", f"/accounts/{self.account_id}/balances")
        balances = response.get("balances") if isinstance(response, dict) else None
        if not isinstance(balances, dict):
            raise StockPaperUnavailable("Tradier sandbox balances response is invalid")
        reported_id = str(balances.get("account_number") or self.account_id).strip()
        if reported_id != self.account_id:
            raise StockPaperUnavailable("Tradier sandbox account identifier changed")
        cash = balances.get("cash") if isinstance(balances.get("cash"), dict) else {}
        margin = balances.get("margin") if isinstance(balances.get("margin"), dict) else {}
        equity = balances.get("total_equity")
        if equity is None:
            equity = balances.get("equity")
        buying_power = margin.get("stock_buying_power")
        if buying_power is None:
            buying_power = balances.get("buying_power")
        return {
            "id": reported_id,
            "currency": "USD",
            "status": "ACTIVE",
            "cash": balances.get("total_cash", cash.get("total_cash", cash.get("cash_available", balances.get("cash_available")))),
            "buying_power": buying_power,
            "equity": equity,
            "last_equity": equity,
            "updated_at": balances.get("updated_at"),
            "tradier_raw": response,
        }

    def positions(self) -> list[dict]:
        response = self._request("GET", f"/accounts/{self.account_id}/positions")
        container = response.get("positions") if isinstance(response, dict) else None
        rows = self._one_or_many(container.get("position") if isinstance(container, dict) else None)
        normalized = []
        for row in rows:
            symbol = str(row.get("symbol") or "").strip().upper()
            quantity = row.get("quantity")
            if not symbol or quantity is None:
                raise StockPaperUnavailable("Tradier sandbox position is missing immutable fields")
            qty = Decimal(str(quantity))
            cost_basis = row.get("cost_basis")
            average = None
            if cost_basis is not None and qty:
                average = str(Decimal(str(cost_basis)) / qty)
            normalized.append({
                "symbol": symbol,
                "qty": str(quantity),
                "avg_entry_price": average,
                "cost_basis": cost_basis,
                "updated_at": row.get("date_acquired"),
                "tradier_raw": row,
            })
        return normalized

    @staticmethod
    def _normalize_order(row: dict) -> dict:
        broker_id = str(row.get("id") or "").strip()
        if not broker_id:
            raise StockPaperUnavailable("Tradier sandbox order is missing an identifier")
        order = {
            "id": broker_id,
            "client_order_id": str(row.get("tag") or row.get("client_order_id") or f"broker-{broker_id}")[:64],
            "symbol": str(row.get("symbol") or "").strip().upper(),
            "side": str(row.get("side") or "").lower(),
            "qty": row.get("quantity") if row.get("quantity") is not None else row.get("qty"),
            "filled_qty": row.get("exec_quantity"),
            "type": str(row.get("type") or "").lower(),
            "time_in_force": str(row.get("duration") or row.get("time_in_force") or "").lower(),
            "limit_price": row.get("price") if row.get("price") is not None else row.get("limit_price"),
            "status": str(row.get("status") or "").lower(),
            "created_at": row.get("create_date") or row.get("created_at"),
            "updated_at": row.get("transaction_date") or row.get("updated_at"),
            "tradier_raw": row,
        }
        if order["status"] == "ok":
            order["status"] = "accepted"
        return order

    def orders(self, after: datetime | None = None) -> list[dict]:
        response = self._request("GET", f"/accounts/{self.account_id}/orders")
        container = response.get("orders") if isinstance(response, dict) else None
        rows = self._one_or_many(container.get("order") if isinstance(container, dict) else None)
        # The normalized current-session rows are useful for read-only lookup,
        # but are never sufficient for ledger reconciliation.
        return [self._normalize_order(row) for row in rows]

    def order_details(self, broker_order_id: str) -> dict:
        response = self._request("GET", f"/accounts/{self.account_id}/orders/{broker_order_id}")
        raw = response.get("order") if isinstance(response, dict) else None
        if not isinstance(raw, dict):
            raise StockPaperUnavailable("Tradier sandbox order detail response is invalid")
        normalized = self._normalize_order(raw)
        executions = raw.get("exec") or raw.get("executions") or []
        normalized["executions"] = self._one_or_many(executions)
        return normalized

    def fills(self, after: datetime | None = None) -> list[dict]:
        # Tradier has no complete historical account-activity pagination.  We
        # import only explicit execution rows, never exec_quantity/avg_fill_price
        # summaries, and the incomplete-evidence marker still halts snapshots.
        fills = []
        for order in self.orders(after):
            if order.get("status") not in {"filled", "partially_filled"}:
                continue
            detailed = self.order_details(order["id"])
            for index, execution in enumerate(detailed.get("executions", [])):
                if not isinstance(execution, dict):
                    raise StockPaperUnavailable("Tradier sandbox execution row is invalid")
                quantity = execution.get("quantity")
                price = execution.get("price")
                if quantity is None or price is None:
                    raise StockPaperUnavailable("Tradier sandbox execution lacks quantity or price")
                execution_id = str(
                    execution.get("id")
                    or f"{order['id']}:{execution.get('execution_date') or execution.get('date') or index}"
                )
                fills.append({
                    "id": execution_id,
                    "activity_type": "FILL",
                    "order_id": order["id"],
                    "symbol": order["symbol"],
                    "side": order["side"],
                    "qty": quantity,
                    "price": price,
                    "commission": execution.get("commission"),
                    "transaction_time": execution.get("execution_date") or execution.get("date"),
                    "tradier_raw": execution,
                })
        return fills

    def submit_order(self, payload: dict) -> dict:
        allowed = {"symbol", "side", "type", "quantity", "duration", "price", "stop", "tag"}
        form = {}
        for key, value in payload.items():
            if key == "qty":
                key = "quantity"
            if key == "time_in_force":
                key = "duration"
            if key == "limit_price":
                key = "price"
            if key == "client_order_id":
                key = "tag"
            if key in allowed and value is not None:
                form[key] = str(value)
        response = self._request("POST", f"/accounts/{self.account_id}/orders", form=form)
        raw = response.get("order") if isinstance(response, dict) else None
        if not isinstance(raw, dict):
            raise StockPaperUnavailable("Tradier sandbox order submission response is invalid")
        order_id = str(raw.get("id") or "").strip()
        if not order_id:
            raise StockPaperUnavailable("Tradier sandbox accepted an order without an identifier")
        return {
            "id": order_id,
            "status": "accepted" if str(raw.get("status") or "ok").lower() == "ok" else str(raw.get("status")).lower(),
            "client_order_id": form.get("tag"),
            "tradier_raw": response,
        }

    def cancel_order(self, broker_order_id: str) -> None:
        response = self._request("DELETE", f"/accounts/{self.account_id}/orders/{broker_order_id}")
        raw = response.get("order") if isinstance(response, dict) else None
        if isinstance(raw, dict) and str(raw.get("status") or "").lower() not in {"ok", "pending_cancel"}:
            raise StockPaperUnavailable("Tradier sandbox did not acknowledge order cancellation")

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        for row in self.orders():
            if row.get("client_order_id") == client_order_id:
                return row
        return None


def active_paper_broker_name() -> str:
    name = str(getattr(settings, "active_paper_broker", "") or LEGACY_BROKER).strip()
    if name not in {LEGACY_BROKER, "tradier_sandbox"}:
        raise StockPaperError(f"Unsupported active paper broker: {name}")
    return name


def active_paper_account(db: Session, *, for_update: bool = False) -> StockPaperAccount | None:
    query = db.query(StockPaperAccount).filter_by(broker=active_paper_broker_name(), archived_at=None)
    return query.with_for_update().one_or_none() if for_update else query.one_or_none()


def active_paper_gateway() -> AlpacaPaperGateway:
    return TradierPaperClient() if active_paper_broker_name() == "tradier_sandbox" else AlpacaPaperClient()


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _timestamp(value: Any, *, fallback: datetime) -> datetime:
    if value is None:
        return fallback
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return _utc(parsed)
    except (TypeError, ValueError) as exc:
        raise StockPaperError("Broker supplied an invalid timestamp") from exc


def _approved_trial_context(
    db: Session, order: StockPaperOrder, *, trial_id: str | None = None,
) -> tuple[StockPaperTrial, StockPaperRunApproval] | None:
    """Resolve the immutable approval fence for a cycle-owned paper order."""
    resolved_trial_id = trial_id or order.trial_id
    if not resolved_trial_id and order.trial_lot_id:
        lot = db.get(StockPaperTrialLot, order.trial_lot_id)
        resolved_trial_id = lot.trial_id if lot else None
    if not resolved_trial_id:
        return None
    trial = db.get(StockPaperTrial, resolved_trial_id)
    if not trial or not trial.source_cycle_id:
        raise StockPaperError("Cycle-owned paper order has no governed trial")
    cycle = db.get(StockLearningCycle, trial.source_cycle_id)
    approval = db.scalar(
        select(StockPaperRunApproval)
        .where(StockPaperRunApproval.cycle_id == trial.source_cycle_id)
        .order_by(StockPaperRunApproval.created_at.desc(), StockPaperRunApproval.id.desc())
    )
    if not cycle or not approval:
        if trial.policy.get("regular_sessions") != 1:
            return None
        raise StockPaperError("Paper order requires a current immutable run approval")
    expected = (cycle.evidence or {}).get("paper_run_bounds")
    if not isinstance(expected, dict):
        raise StockPaperError("Paper run bounds are not configured")
    if (
        approval.approval_sha256 != _approval_digest({
            "cycle_id": cycle.cycle_id,
            **expected,
            "approving_actors": sorted(str(actor) for actor in approval.approving_actors),
            "paper_only": True,
            "live_authorized": False,
        })
        or approval.duration_sessions != trial.policy.get("regular_sessions")
        or approval.environment != "paper"
        or approval.paper_only is not True
        or approval.live_authorized is not False
    ):
        raise StockPaperError("Paper order approval no longer matches current run bounds")
    return trial, approval


def _approval_digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def approved_caps(limits: dict) -> dict:
    """An approval's dollar caps. A longer trial's approval names only the total it may hold."""
    return {
        "max_order_notional": limits.get("max_order_notional", "2500"),
        "max_symbol_notional": limits.get("max_symbol_notional", "2500"),
        "max_aggregate_notional": limits.get("max_aggregate_notional", limits.get("max_allocated_notional", "10000")),
    }


def _trial_entry_window(
    trial: StockPaperTrial, approval: StockPaperRunApproval, now: datetime,
) -> tuple[bool, str | None]:
    if approval.duration_sessions == 1:
        return _approved_entry_window(approval, now)
    # Approved for a number of sessions, not between two times. The trial
    # counts them and stops itself, so it may buy only while it is running.
    running = trial.status == "running" and trial.started_at is not None
    return running, None if running else "The approved paper trial is not running"


def _approved_entry_window(
    approval: StockPaperRunApproval, now: datetime,
) -> tuple[bool, str | None]:
    schedule = approval.schedule or {}
    try:
        start = _utc(datetime.fromisoformat(str(schedule["start_at"])))
        end = _utc(datetime.fromisoformat(str(schedule["end_at"])))
    except (KeyError, TypeError, ValueError):
        return False, "Paper approval has invalid durable session boundaries"
    if now < start:
        return False, "Paper run session has not started"
    if now >= end:
        return False, "Paper run session has expired"
    return True, None


def _decimal(value: Any, field: str, *, nonnegative: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise StockPaperError(f"Broker supplied invalid {field}") from exc
    if not result.is_finite() or (nonnegative and result < 0):
        raise StockPaperError(f"Broker supplied invalid {field}")
    return result


def _event(db: Session, account: StockPaperAccount | None, event_type: str, status: str, reason: str | None, payload: dict | None = None) -> None:
    db.add(StockPaperLedgerEvent(account_id=account.id if account else None, event_type=event_type, status=status, reason=reason,
           actor=str(db.info.get("stock_paper_actor", "system")), payload=payload))


def _event_once(
    db: Session,
    account: StockPaperAccount | None,
    event_type: str,
    status: str,
    reason: str | None,
    payload: dict | None = None,
) -> None:
    """Do not append the same reconciliation notice for repeated broker evidence."""
    query = db.query(StockPaperLedgerEvent).filter(
        StockPaperLedgerEvent.account_id == (account.id if account else None),
        StockPaperLedgerEvent.event_type == event_type,
        StockPaperLedgerEvent.status == status,
        StockPaperLedgerEvent.reason == reason,
    )
    if any((row.payload or {}) == (payload or {}) for row in query.all()):
        return
    _event(db, account, event_type, status, reason, payload)


def _block_reserved_order(
    db: Session,
    account: StockPaperAccount,
    order: StockPaperOrder,
    reason: str,
    *,
    bound_name: str | None = None,
    approved_bound: Decimal | None = None,
    observed_exposure: Decimal | None = None,
) -> None:
    """Persist a safe pre-submit denial before returning the dispatch error."""
    payload = {
        "order_id": order.id,
        "client_order_id": order.client_order_id,
        "trial_id": order.trial_id,
    }
    if bound_name is not None:
        payload["approved_bound"] = {
            "name": bound_name,
            "value": str(approved_bound),
        }
        payload["observed_exposure"] = str(observed_exposure)
    _event(db, account, "order_dispatch", "blocked", reason, payload)
    db.commit()
    raise StockPaperError(reason)


def _activity_classification(raw: dict) -> str:
    """Classify provider activity without treating it as strategy performance."""
    activity_type = str(raw.get("activity_type") or "FILL").upper()
    if activity_type == "FILL":
        return "fill"
    if activity_type in {"DIV", "DIVNRA"}:
        return "dividend"
    if activity_type in {"SPLIT", "REORG", "ROC", "SPIN"}:
        return "corporate_action"
    if activity_type in {"FEE", "TAF", "TAX"}:
        return "fee"
    if activity_type in {"TRANS", "ACATC", "ACATS", "CSD", "CSW", "DEPOSIT", "WITHDRAWAL"}:
        return "transfer_or_cash_movement"
    if activity_type in {"JNL", "JNLC", "JNLS", "MISC", "NC", "PTC", "MA", "SUB", "SSO"}:
        return "broker_adjustment"
    return "unsupported"


def build_exit_plan(reference_price: Decimal, *, stop_loss_pct: Any, take_profit_pct: Any) -> dict | None:
    """Return broker-side exit prices for a long entry, or None when disabled.

    The stop is rounded down and the take-profit up to a valid price tick, and
    both are kept at least one tick away from the entry limit, which is
    Alpaca's base price for bracket/OTO validation on limit entries.
    """
    try:
        stop_pct = Decimal(str(stop_loss_pct or 0))
        take_pct = Decimal(str(take_profit_pct or 0))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise StockPaperError("Broker-side exit percentages are invalid") from exc
    if not stop_pct.is_finite() or not take_pct.is_finite() or stop_pct < 0 or take_pct < 0 or stop_pct >= 1:
        raise StockPaperError("Broker-side exit percentages are invalid")
    if stop_pct == 0 and take_pct == 0:
        return None
    if reference_price <= 0:
        raise StockPaperError("Broker-side exits require a positive entry price")
    tick = _price_tick(reference_price)
    plan: dict = {
        "order_class": "bracket" if stop_pct > 0 and take_pct > 0 else "oto",
        "stop_price": None,
        "take_profit_price": None,
    }
    if stop_pct > 0:
        stop = (reference_price * (1 - stop_pct)).quantize(tick, rounding=ROUND_DOWN)
        stop = min(stop, (reference_price - tick).quantize(tick, rounding=ROUND_DOWN))
        if stop <= 0:
            raise StockPaperError("Broker-side stop-loss price rounds to zero")
        plan["stop_price"] = stop
    if take_pct > 0:
        take = (reference_price * (1 + take_pct)).quantize(tick, rounding=ROUND_CEILING)
        plan["take_profit_price"] = max(take, (reference_price + tick).quantize(tick, rounding=ROUND_CEILING))
    return plan


def _is_exit_leg(order: Any) -> bool:
    return bool(getattr(order, "leg_role", None))


def is_oco_exit_root(order: Any) -> bool:
    """An OCO placed on an existing position: its take-profit limit is the root.

    Unlike a bracket entry, the root is itself an exit (``leg_role`` set, no
    parent) and its stop-loss child is on the same side.
    """
    return bool(
        getattr(order, "order_class", None) == "oco"
        and getattr(order, "leg_role", None)
        and getattr(order, "parent_order_id", None) is None
    )


def reread_together(db: Session, rows: list) -> None:
    """Read rows a commit has expired with one query; left alone, each is read again by itself at its first use."""
    expired: dict[type, list] = {}
    for row in rows:
        state = inspect(row, raiseerr=False)
        if state is not None and getattr(state, "expired", False):
            expired.setdefault(type(row), []).append(state.identity[0])
    for model, ids in expired.items():
        db.query(model).filter(model.id.in_(ids)).all()


def _exit_group_key(order: StockPaperOrder) -> int | None:
    """Identify the broker OCO group an order belongs to (entry id or OCO id)."""
    if order.leg_role:
        return order.parent_order_id or order.id
    if (order.order_class or "simple") in BROKER_EXIT_ORDER_CLASSES:
        return order.id
    return None


def _exit_group_exposure(db: Session, parent_id: int, legs: list[StockPaperOrder]) -> Decimal:
    """Inventory a live OCO leg group can sell: counted once, not once per leg.

    Bracket/OTO legs only activate after the entry fills completely, so an
    unfilled entry's held legs commit no inventory yet and a partially filled
    entry commits at most what has filled.
    """
    widest = max((leg.quantity for leg in legs), default=Decimal("0"))
    parent = db.get(StockPaperOrder, parent_id)
    if parent is None or parent.side != "buy":
        return widest
    if parent.status == "filled":
        return widest
    if parent.status == "partially_filled":
        try:
            filled = Decimal(str((parent.raw_payload or {}).get("filled_qty") or 0))
        except (InvalidOperation, ValueError, TypeError):
            filled = widest
        return min(widest, max(filled, Decimal("0")))
    return Decimal("0")


def _committed_sell_quantity(db: Session, account_id: int, symbol: str, *, exclude_ids=()) -> Decimal:
    """Nonterminal sell quantity, counting each bracket leg group once."""
    excluded = set(exclude_ids or ())
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id,
        StockPaperOrder.symbol == symbol,
        StockPaperOrder.side == "sell",
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).all()
    total = Decimal("0")
    groups: dict[int, list[StockPaperOrder]] = {}
    for row in rows:
        if row.id in excluded:
            continue
        if row.leg_role:
            groups.setdefault(row.parent_order_id or row.id, []).append(row)
        else:
            total += row.quantity
    for parent_id, legs in groups.items():
        total += _exit_group_exposure(db, parent_id, legs)
    return total


def live_exit_orders(db: Session, account_id: int, symbol: str | None = None,
                     *, strategy_ids: set[int] | None = None) -> list[StockPaperOrder]:
    """Nonterminal broker-side exit legs and their still-open bracket entries."""
    query = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account_id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    )
    if symbol is not None:
        query = query.filter(StockPaperOrder.symbol == symbol)
    rows = [row for row in query.all() if _exit_group_key(row) is not None]
    if strategy_ids is not None:
        rows = [row for row in rows if row.strategy_id in strategy_ids]
    return rows


def time_to_the_close(now: datetime) -> timedelta:
    """How long an order can still be sent today; zero outside the regular session."""
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    return bounds[1] - now if bounds is not None and bounds[0] <= now < bounds[1] else timedelta(0)


def regular_session_open(now: datetime) -> bool:
    """Whether an order can be sent now: outside the regular session every one is refused."""
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    return bounds is not None and bounds[0] <= now < bounds[1]


def broker_stop_coverage(db: Session, account_id: int, symbol: str, *, without_groups=()) -> Decimal:
    """Position quantity currently protected by a live broker stop-loss leg (``without_groups``: leave these out)."""
    groups: dict[int, list[StockPaperOrder]] = {}
    for row in live_exit_orders(db, account_id, symbol):
        if row.leg_role == "stop_loss":
            groups.setdefault(row.parent_order_id or row.id, []).append(row)
    return sum((_exit_group_exposure(db, key, legs) for key, legs in groups.items() if key not in without_groups), Decimal("0"))


def exit_cancel_targets(orders: list[StockPaperOrder]) -> list[StockPaperOrder]:
    """Choose one broker cancel per OCO group; simple orders are all targets.

    Alpaca cancels the remaining open legs of a group when any leg is
    cancelled, and a second DELETE on an already-cancelled sibling is
    rejected.  An open entry is cancelled itself (taking its held legs with
    it); after the entry is terminal the active (non-held) leg is cancelled.
    """
    by_id = {row.id: row for row in orders}
    targets: list[StockPaperOrder] = []
    seen: set[int] = set()
    for row in orders:
        if not row.broker_order_id:
            continue
        key = _exit_group_key(row)
        if key is None:
            targets.append(row)
            continue
        if key in seen:
            continue
        seen.add(key)
        members = [item for item in orders if item.broker_order_id and _exit_group_key(item) == key]
        parent = by_id.get(key)
        if parent is not None and not parent.leg_role and parent.broker_order_id:
            targets.append(parent)
            continue
        legs = [item for item in members if item.leg_role]
        active = [item for item in legs if item.status != "held"] or legs
        if active:
            targets.append(active[0])
    return targets


def _exit_leg_row(db: Session, parent: StockPaperOrder, raw: dict) -> StockPaperOrder | None:
    """Create or adopt the ledger row for one broker child leg of ``parent``."""
    broker_order_id = str(raw.get("id") or "").strip()
    order_type = str(raw.get("type") or "").lower()
    role = "take_profit" if order_type == "limit" else "stop_loss" if order_type in {"stop", "stop_limit"} else None
    side = str(raw.get("side") or "").lower()
    symbol = str(raw.get("symbol") or parent.symbol).strip().upper()
    # A bracket/OTO leg closes the entry (opposite side); an OCO child is the
    # same-side sibling of its take-profit root.
    expected_side = parent.side if is_oco_exit_root(parent) else ("sell" if parent.side == "buy" else "buy")
    if not broker_order_id or role is None or symbol != parent.symbol or side != expected_side:
        return None
    if is_oco_exit_root(parent) and broker_order_id == parent.broker_order_id:
        return None
    quantity = _decimal(raw.get("qty") or parent.quantity, "leg quantity")
    if quantity <= 0:
        return None
    limit_price = _decimal(raw["limit_price"], "leg limit price") if raw.get("limit_price") is not None else None
    stop_price = _decimal(raw["stop_price"], "leg stop price") if raw.get("stop_price") is not None else None
    client_order_id = str(raw.get("client_order_id") or f"broker-{broker_order_id}")[:64]
    row = db.query(StockPaperOrder).filter(StockPaperOrder.broker_order_id == broker_order_id).one_or_none()
    if row is None:
        row = db.query(StockPaperOrder).filter(StockPaperOrder.client_order_id == client_order_id).one_or_none()
    if row is not None:
        if row.account_id != parent.account_id:
            raise StockPaperError("Broker exit leg belongs to another ledger account")
        if row.parent_order_id not in (None, parent.id) or (row.source != "broker_import" and row.parent_order_id is None):
            raise StockPaperError("Broker exit leg is already linked to a different order")
    else:
        row = StockPaperOrder(
            account_id=parent.account_id, client_order_id=client_order_id, broker_order_id=broker_order_id,
            symbol=symbol, side=side, quantity=quantity, order_type=order_type,
            time_in_force=str(raw.get("time_in_force") or parent.time_in_force).lower(),
            limit_price=limit_price, reserved_cash=Decimal("0"), status=ledger_status(raw, "held"),
            raw_payload=raw,
        )
        db.add(row)
    # Adopt: the leg is part of the strategy lot the entry opened.  signal_id
    # stays on the entry only (it is unique per order).
    row.source = parent.source
    if parent.strategy_id is not None or row.strategy_id is None:
        row.strategy_id = parent.strategy_id
    row.trial_id = parent.trial_id
    row.evidence_id = parent.evidence_id
    row.order_class = parent.order_class or "bracket"
    row.parent_order_id = parent.id
    row.leg_role = role
    row.stop_price = stop_price
    return row


def _record_exit_legs(db: Session, parent: StockPaperOrder, legs: Any) -> list[StockPaperOrder]:
    if not isinstance(legs, list):
        return []
    recorded = []
    for raw in legs:
        if isinstance(raw, dict):
            row = _exit_leg_row(db, parent, raw)
            if row is not None:
                recorded.append(row)
    return recorded


def cancel_broker_exit_orders(db: Session, orders: list[StockPaperOrder],
                              gateway: AlpacaPaperGateway | None = None) -> dict:
    """Cancel live exit groups at the broker and report confirmed state.

    Used before an app-side exit replaces broker-side legs.  It never submits
    an order.  Each group gets at most one DELETE (none while a cancel is
    already pending), then every member is re-read by client order id; the
    caller may sell only when nothing is left live and no leg filled.
    """
    gateway = gateway or active_paper_gateway()
    reread_together(db, orders)
    live = [row for row in orders if row.status in NONTERMINAL_ORDER_STATUSES and row.broker_order_id]
    pending_groups = {_exit_group_key(row) for row in live if row.status == "pending_cancel"}
    targets = [row for row in exit_cancel_targets(live) if _exit_group_key(row) not in pending_groups]
    account = db.get(StockPaperAccount, live[0].account_id) if live else None
    target_ids = [row.id for row in targets]
    for row in targets:
        gateway.cancel_order(row.broker_order_id)
        row.status = "pending_cancel"
    if targets:
        _event(db, account, "exit_leg_cancel", "requested",
               "App-side exit is replacing broker-side exit legs",
               {"order_ids": target_ids,
                "broker_order_ids": [row.broker_order_id for row in targets]})
        db.commit()
        reread_together(db, live)
    still_live: list[int] = []
    leg_filled = False
    for row in live:
        resolved = gateway.order_by_client_id(row.client_order_id)
        if resolved and str(resolved.get("id") or "") == row.broker_order_id:
            row.status = ledger_status(resolved, row.status)
            row.raw_payload = resolved
            if row.leg_role:
                try:
                    if Decimal(str(resolved.get("filled_qty") or 0)) > 0:
                        leg_filled = True
                except (InvalidOperation, ValueError, TypeError):
                    leg_filled = True
        if row.status in NONTERMINAL_ORDER_STATUSES:
            still_live.append(row.id)
        if row.leg_role and row.status in {"filled", "partially_filled"}:
            leg_filled = True
    db.commit()
    return {"cancelled_order_ids": target_ids, "still_live_order_ids": still_live,
            "leg_filled": leg_filled, "clear": not still_live and not leg_filled}


def _cancel_each(gateway: AlpacaPaperGateway, rows: list[StockPaperOrder], what: str) -> tuple[list[int], bool]:
    """Ask the broker to cancel each order; the ids it accepted, and whether it answered every time.

    A refusal concerns one order, so the others still go, and reconciliation
    settles it. No answer at all concerns them all: each would wait 20 seconds
    for nothing and hold up the sells of this cycle. The next cycle tries again.
    """
    cancelled = []
    for row in rows:
        try:
            gateway.cancel_order(row.broker_order_id)
        except Exception as exc:  # never block the cycle
            logger.warning("%s cancel failed for order %s: %s", what, row.id, exc)
            if isinstance(exc, StockPaperUnavailable) and exc.status_code is None:
                return cancelled, False
            continue
        row.status = "pending_cancel"
        cancelled.append(row.id)
    return cancelled, True


def cancel_stale_exit_entries(db: Session, account: StockPaperAccount, now: datetime,
                              gateway: AlpacaPaperGateway | None = None) -> list[int]:
    """Cancel GTC bracket entries left open from an earlier session.

    The previous simple entries were DAY orders.  Bracket entries are GTC so
    their exit legs survive overnight; an entry that did not fill in its own
    session is cancelled here (Alpaca cancels its held legs with it) instead
    of filling later on a stale signal.  Filled shares of a partially filled
    entry stay protected by the app-side protective stop if the legs go too.
    Same-session entries left unfilled too long are then cancelled by
    :func:`cancel_aged_open_entries`; the returned ids cover both sweeps.
    """
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is None:
        return []
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.side == "buy",
        StockPaperOrder.status.in_(STALE_ENTRY_STATUSES),
        StockPaperOrder.order_class.in_(ENTRY_EXIT_ORDER_CLASSES),
    ).all()
    stale = [
        row for row in rows
        if row.broker_order_id and row.submitted_at is not None and _utc(row.submitted_at) < bounds[0]
    ]
    if not stale:
        return cancel_aged_open_entries(db, account, now, gateway)
    gateway = gateway or active_paper_gateway()
    cancelled, answered = _cancel_each(gateway, stale, "earlier-session entry")
    if cancelled:
        _event(db, account, "stale_exit_entry_cancel", "requested",
               "Unfilled GTC bracket entry from an earlier session was cancelled", {"order_ids": cancelled})
        db.commit()
    return cancelled + (cancel_aged_open_entries(db, account, now, gateway) if answered else [])


def cancel_aged_open_exits(db: Session, account: StockPaperAccount, now: datetime,
                           gateway: AlpacaPaperGateway | None = None,
                           max_open_minutes: int | None = None) -> list[int]:
    """Cancel same-session app-side SELL exits not completely filled after N minutes.

    Signal, policy and protective-stop exits are limit orders at the cycle's
    price; once the price trades below the limit they rest unfilled until the
    close, never reduce the position, and as in-flight orders block every
    resume path (2026-11-05: one AAPL sell held a paused bot for hours). The
    next cycle re-issues the exit at the current price under a numbered
    idempotency key. The rest of a partially filled sell is cancelled the same
    way: it has no stop-loss while it waits, and only the shares still held are
    sold again. A person's sale is cancelled too if a stop made way for it: the
    stop comes back only once that sale is gone. Broker exit legs and other
    manual or recovery orders are never touched; a refused cancel is left for
    reconciliation. ``settings.paper_stale_exit_cancel_minutes`` = 0 disables.
    """
    minutes = settings.paper_stale_exit_cancel_minutes if max_open_minutes is None else max_open_minutes
    if not minutes:
        return []
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is None:
        return []
    cutoff = now - timedelta(minutes=minutes)
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.side == "sell",
        StockPaperOrder.status.in_(STALE_ENTRY_STATUSES),
        StockPaperOrder.leg_role.is_(None),
        StockPaperOrder.parent_order_id.is_(None),
    ).all()
    without_stop = {(event.payload or {}).get("order_id") for event in db.query(StockPaperLedgerEvent).filter(
        StockPaperLedgerEvent.account_id == account.id, StockPaperLedgerEvent.event_type == STOP_MADE_WAY,
    )} if any(row.source in MANUAL_EXIT_SOURCES for row in rows) else set()
    aged = [
        row for row in rows
        if row.broker_order_id and (row.source in AUTONOMOUS_ORDER_SOURCES or row.id in without_stop)
        and row.submitted_at is not None and bounds[0] <= _utc(row.submitted_at) <= cutoff
    ]
    if not aged:
        return []
    gateway = gateway or active_paper_gateway()
    cancelled, _ = _cancel_each(gateway, aged, "stale exit")
    if cancelled:
        _event(db, account, "stale_open_exit_cancel", "requested",
               f"Exit sell not completely filled after {minutes} minutes was cancelled for re-issue",
               {"order_ids": cancelled})
        db.commit()
    return cancelled


# Entry orders with no fill yet; partially filled entries are left alone (the
# filled shares need their legs / the protective stop, not a cancel race).
UNFILLED_ENTRY_STATUSES = frozenset({"new", "accepted", "pending_new"})
# A GTC entry still unfilled this close to the bell would rest overnight and
# could fill at the next open, before the first cycle's prior-session sweep.
CLOSING_ENTRY_SWEEP = timedelta(minutes=5)


def cancel_aged_open_entries(db: Session, account: StockPaperAccount, now: datetime,
                             gateway: AlpacaPaperGateway | None = None,
                             max_open_minutes: int | None = None) -> list[int]:
    """Cancel same-session BUY entries still unfilled after N minutes.

    A limit entry resting for hours can fill on a signal the strategy no
    longer holds (DAY orders otherwise live until the close, GTC bracket
    entries until the next cycle's prior-session sweep).  Only autonomous
    entries with no fill are cancelled; sells and exit legs are never touched.
    The per-session idempotency key prevents a same-session re-entry.  A
    cancel the broker refuses is logged and left for reconciliation.
    ``settings.paper_stale_entry_cancel_minutes`` = 0 disables this.
    In the last ``CLOSING_ENTRY_SWEEP`` before the close every such GTC entry
    is cancelled whatever its age, so none is live overnight.
    """
    minutes = settings.paper_stale_entry_cancel_minutes if max_open_minutes is None else max_open_minutes
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is None:
        return []
    closing = now >= bounds[1] - CLOSING_ENTRY_SWEEP
    if not minutes and not closing:
        return []
    cutoff = now - timedelta(minutes=minutes)
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.side == "buy",
        StockPaperOrder.status.in_(UNFILLED_ENTRY_STATUSES),
    ).all()
    aged = [
        row for row in rows
        if row.side == "buy" and row.status in UNFILLED_ENTRY_STATUSES and row.broker_order_id
        and row.source in AUTONOMOUS_ORDER_SOURCES and row.parent_order_id is None
        and row.submitted_at is not None and bounds[0] <= _utc(row.submitted_at)
        and ((minutes and _utc(row.submitted_at) <= cutoff)
             or (closing and row.order_class in ENTRY_EXIT_ORDER_CLASSES))
    ]
    if not aged:
        return []
    gateway = gateway or active_paper_gateway()
    cancelled, _ = _cancel_each(gateway, aged, "stale entry")
    if cancelled:
        _event(db, account, "stale_open_entry_cancel", "requested",
               "Unfilled entry was cancelled before the close, so it cannot fill at the next open" if closing
               else f"Unfilled entry still open after {minutes} minutes was cancelled", {"order_ids": cancelled})
        db.commit()
    return cancelled


RESTRICTION_FLAGS = ("account_blocked", "trading_blocked", "trade_suspended_by_user")


def account_restriction(raw: dict | None) -> str | None:
    """What Alpaca itself says stops this account from trading. Such an account still reads as ACTIVE."""
    flags = [name for name in RESTRICTION_FLAGS if (raw or {}).get(name) is True]
    return (f"Alpaca reports that this account may not trade ({', '.join(flags)}). "
            "That is lifted at Alpaca, not in this app.") if flags else None


def alert_repeated_order_rejects(db: Session, account: StockPaperAccount, now: datetime) -> dict | None:
    """Raise one warning notification when broker rejects repeat.

    Counts orders the broker reported as ``rejected`` (reconciled status) in
    the last 24 hours.  At ``settings.paper_order_reject_alert_count`` or more
    (0 disables) an open warning notification is created unless one from the
    same source is already open; below it, that one is closed.  Severity is ``warning`` on purpose: critical
    notifications gate readiness, and an alert must never block an exit.
    """
    from app.models import Notification
    from app.services.notifications import create_notification

    threshold = settings.paper_order_reject_alert_count
    if not threshold:
        return None
    since = now - timedelta(hours=24)
    rows = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.status == "rejected",
    ).all()
    rejected = [row for row in rows if row.status == "rejected"
                and _utc(getattr(row, "updated_at", None) or getattr(row, "created_at", None) or now) >= since]
    source = "stock_paper_order_rejects"
    already_open = db.query(Notification).filter(
        Notification.source == source, Notification.status != "resolved",
    ).first()
    if len(rejected) < threshold:
        if already_open is not None:
            # The 24 hours it speaks of are over. Left open it was the last
            # reject warning ever raised.
            stamp = datetime.utcnow()
            already_open.status, already_open.resolved_at, already_open.updated_at = "resolved", stamp, stamp
            db.commit()
        return None
    out = {"rejected_orders_24h": len(rejected), "threshold": threshold,
           "order_ids": sorted(row.id for row in rejected), "alerted": already_open is None}
    if already_open is None:
        create_notification(
            db, category="execution", severity="warning", source=source,
            title="Repeated paper order rejects",
            message=(f"The paper broker rejected {len(rejected)} orders in the last 24 hours "
                     f"(alert threshold {threshold}); "
                     + (account_restriction(account.raw_payload) or "review order payloads and risk sizing.")),
            entity_type="stock_paper_account", entity_id=account.id, payload=out, commit=True,
        )
    return out


def _halt(account: StockPaperAccount, reason: str, *, reconciliation_required: bool = True) -> None:
    account.status = "halted"
    account.halt_reason = reason
    account.reconciliation_required = reconciliation_required
    account.halted_at = datetime.now(UTC)


def _mark_accounting_review_required(db: Session, account: StockPaperAccount) -> bool:
    """Ask for an operator's accounting review, for a caller that holds the account; False when the row was busy.

    A pause holds the recovery row while it waits for that account, so waiting
    for the row here let PostgreSQL kill the pause. A reconciliation can go on
    without the mark: the unexplained residual it puts on the account blocks
    every order and every resume by itself, and the next reconciliation marks
    the row for as long as it lasts.
    """
    state = _recovery_row_without_waiting(db)
    if state is RECOVERY_ROW_BUSY:
        _event(db, account, "reconcile", "review_flag_deferred",
               "Another process held the recovery state; the next reconciliation asks for the accounting review")
        return False
    if state is None:
        state = StockPaperRecoveryState(id=1, status="armed", flatten_policy="none", updated_by="stock_reconciler")
        db.add(state)
    state.accounting_review_required = True
    state.accounting_reviewed_at = None
    state.accounting_reviewed_by = None
    state.accounting_review_reason = None
    state.accounting_review_digest = None
    state.updated_by = "stock_reconciler"
    return True


def _account_values(raw: dict, observed: datetime) -> dict:
    if not isinstance(raw, dict) or str(raw.get("currency", "")).upper() != "USD":
        raise StockPaperError("Paper broker account must report USD")
    if str(raw.get("status", "")).upper() != "ACTIVE":
        raise StockPaperError("Paper broker account is not ACTIVE")
    account_id = str(raw.get("id") or "").strip()
    if not account_id:
        raise StockPaperError("Paper broker account identifier is missing")
    return {
        "broker_account_id": account_id,
        "currency": "USD",
        "cash": _decimal(raw.get("cash"), "cash"),
        "buying_power": _decimal(raw.get("buying_power"), "buying_power"),
        "equity": _decimal(raw.get("equity"), "equity"),
        "last_equity": _decimal(raw.get("last_equity"), "last_equity"),
        # This is when the app observed broker truth, not an account creation time.
        "source_timestamp": observed,
        "raw_payload": raw,
    }


def _position_values(raw: dict, observed: datetime) -> dict:
    symbol = str(raw.get("symbol") or "").strip().upper()
    if not symbol:
        raise StockPaperError("Broker position is missing a symbol")
    quantity = _decimal(raw.get("qty"), "position quantity", nonnegative=False)
    if quantity < 0:
        raise StockPaperError(f"Short position reported for {symbol}; shorts are not permitted")
    return {
        "symbol": symbol, "quantity": quantity,
        "average_entry_price": _decimal(raw.get("avg_entry_price"), "average entry price") if raw.get("avg_entry_price") is not None else None,
        "current_price": _decimal(raw.get("current_price"), "current price") if raw.get("current_price") is not None else None,
        "market_value": _decimal(raw.get("market_value"), "market value") if raw.get("market_value") is not None else None,
        "cost_basis": _decimal(raw.get("cost_basis"), "cost basis") if raw.get("cost_basis") is not None else None,
        "unrealized_pl": _decimal(raw.get("unrealized_pl"), "unrealized P/L", nonnegative=False) if raw.get("unrealized_pl") is not None else None,
        "observed_at": _timestamp(raw.get("updated_at"), fallback=observed), "raw_payload": raw,
    }


# A reading takes several requests. At the open nine orders can fill one after
# another, so it is repeated as patiently as for the live account.
_SNAPSHOT_READINGS = 6
_SNAPSHOT_LAST_START = timedelta(seconds=20)
# Alpaca's clock and ours may differ by a second.
_SNAPSHOT_CLOCK_SLACK = timedelta(seconds=1)


def _snapshot(gateway: AlpacaPaperGateway, after: datetime | None = None) -> tuple[dict, list[dict], list[dict], list[dict], datetime]:
    """Cash, positions, orders and activities, read again when something filled meanwhile.

    They are asked for one after another. A fill between two requests is in the
    later answers and not in the earlier ones, which looks like missing cash.
    The last reading is used whatever it shows, so a real gap halts as before.
    """
    started = None
    for _ in range(_SNAPSHOT_READINGS):
        snapshot = _one_snapshot(gateway, after)
        observed = snapshot[-1]
        started = started or observed
        if observed - started >= _SNAPSHOT_LAST_START or not _filled_since(snapshot, observed - _SNAPSHOT_CLOCK_SLACK):
            break
    return snapshot


def _filled_since(snapshot: tuple, since: datetime) -> bool:
    _account, _positions, orders, activities, _observed = snapshot
    stamps = [row.get("transaction_time") for row in activities if isinstance(row, dict)]
    stamps += [row.get("filled_at") or row.get("updated_at") for row in orders
               if isinstance(row, dict) and str(row.get("filled_qty") or "0") != "0"]
    for stamp in stamps:
        try:
            if stamp and _utc(datetime.fromisoformat(str(stamp))) >= since:
                return True
        except ValueError:
            continue  # the ordinary checks judge a malformed row
    return False


def _one_snapshot(gateway: AlpacaPaperGateway, after: datetime | None = None) -> tuple[dict, list[dict], list[dict], list[dict], datetime]:
    observed = datetime.now(UTC)
    # Alpaca's `after` filter is based on submission time rather than
    # a terminal-state watermark. A prior order can fill or cancel days later,
    # so reconciliation imports the bounded, fail-closed complete order history.
    account, positions, orders, fills = gateway.account(), gateway.positions(), gateway.orders(None), gateway.fills(None)
    if getattr(gateway, "evidence_complete", True) is not True:
        raise StockPaperUnavailable(
            "Tradier sandbox order/activity evidence is current-session-only; "
            "complete historical reconciliation is unavailable"
        )
    if not all(isinstance(value, list) for value in (positions, orders, fills)):
        raise StockPaperError("Broker returned an invalid collection")
    return account, positions, orders, fills, observed


def _activity_timestamp(raw: dict, fallback: datetime) -> datetime:
    """Use broker-provided activity time before the reconciliation observation time."""
    value = raw.get("transaction_time") or raw.get("created_at")
    if value is None and raw.get("date"):
        # Alpaca cash activities expose an effective date rather than an
        # execution timestamp. Preserve that evidence instead of assigning the
        # activity the reconciliation observation time.
        value = f"{raw['date']}T00:00:00+00:00"
    return _timestamp(value, fallback=fallback)


def _exit_leg_parents(db: Session, account: StockPaperAccount, rows: list[dict],
                      leg_hints: dict[str, str] | None = None) -> dict[str, StockPaperOrder]:
    """Map broker child-leg ids to the ledger entry that owns them.

    Evidence is a parent row's nested ``legs`` (submit responses and
    client-id lookups) or an explicit hint gathered during reconciliation.
    Only app-owned parents are eligible; legs of an externally submitted
    bracket stay broker imports and keep failing closed.
    """
    parent_by_leg: dict[str, str] = dict(leg_hints or {})
    client_by_broker: dict[str, str] = {}
    for raw in rows:
        if raw.get("id") and raw.get("client_order_id"):
            client_by_broker[str(raw["id"])] = str(raw["client_order_id"])
        for leg in raw.get("legs") or []:
            if isinstance(leg, dict) and leg.get("id"):
                parent_by_leg[str(leg["id"])] = str(raw.get("id") or "")
    result: dict[str, StockPaperOrder] = {}
    parents = _rows_by(db, StockPaperOrder.broker_order_id, parent_by_leg.values())
    for leg_id, parent_broker_id in parent_by_leg.items():
        if not parent_broker_id:
            continue
        parent = parents.get(parent_broker_id)
        if parent is None and parent_broker_id in client_by_broker:
            # An uncertain submission learns its broker id in this same batch.
            parent = db.query(StockPaperOrder).filter(
                StockPaperOrder.client_order_id == client_by_broker[parent_broker_id]
            ).one_or_none()
            if parent is not None and parent.broker_order_id not in (None, parent_broker_id):
                parent = None
        if (
            parent is not None and parent.account_id == account.id and parent.source != "broker_import"
            and (not parent.leg_role or is_oco_exit_root(parent))
        ):
            result[leg_id] = parent
    return result


# Reconciliation imports the complete broker history every run; one lookup
# per order and per activity made it ~5 queries per traded order (~800 for
# 150 orders, 40-230 s at production's ~200 ms per query, all under the
# account row lock that every order reservation waits for). Rows are fetched
# in bulk instead; the per-row checks below are unchanged.
_BULK_LOOKUP_CHUNK = 500


def _rows_by(db: Session, column, values) -> dict:
    """Map ``column`` value -> row for every row whose value is in ``values``."""
    keys = sorted({value for value in values if value})
    found: dict = {}
    entity = column.class_
    for start in range(0, len(keys), _BULK_LOOKUP_CHUNK):
        for row in db.query(entity).filter(column.in_(keys[start:start + _BULK_LOOKUP_CHUNK])).all():
            found[getattr(row, column.key)] = row
    return found


def _upsert_orders(db: Session, account: StockPaperAccount, rows: list[dict],
                   leg_hints: dict[str, str] | None = None) -> None:
    leg_parents = _exit_leg_parents(db, account, rows, leg_hints)
    by_broker_id = _rows_by(db, StockPaperOrder.broker_order_id, (str(raw.get("id") or "").strip() for raw in rows))
    by_client_id = _rows_by(db, StockPaperOrder.client_order_id, (
        str(raw.get("client_order_id") or f"broker-{str(raw.get('id') or '').strip()}")[:64] for raw in rows
    ))
    for raw in rows:
        broker_order_id = str(raw.get("id") or "").strip()
        if not broker_order_id:
            raise StockPaperError("Broker order is missing an identifier")
        side = str(raw.get("side") or "").lower()
        if side not in {"buy", "sell"}:
            raise StockPaperError("Broker order has unsupported side")
        symbol = str(raw.get("symbol") or "").strip().upper()
        quantity = _decimal(raw.get("qty") or raw.get("filled_qty"), "order quantity")
        order_type = str(raw.get("type") or "").lower()
        tif = str(raw.get("time_in_force") or "").lower()
        if not symbol or order_type not in {"market", "limit", "stop", "stop_limit", "trailing_stop"} or not tif:
            raise StockPaperError("Broker order has incomplete immutable fields")
        limit_price = _decimal(raw["limit_price"], "limit price") if raw.get("limit_price") is not None else None
        imported_client_id = str(raw.get("client_order_id") or f"broker-{broker_order_id}")[:64]
        order = by_broker_id.get(broker_order_id)
        if order is None:
            order = by_client_id.get(imported_client_id)
        if order is not None and order.account_id != account.id:
            raise StockPaperError("Broker order belongs to another ledger account")
        parent = leg_parents.get(broker_order_id)
        if parent is None and raw.get("replaces") and (order is None or order.source == "broker_import"):
            # A replaced (PATCHed) leg is a new broker order that still
            # belongs to the original entry's OCO group.
            replaced = db.query(StockPaperOrder).filter(
                StockPaperOrder.broker_order_id == str(raw["replaces"])
            ).one_or_none()
            if replaced is not None and replaced.leg_role and replaced.parent_order_id:
                parent = db.get(StockPaperOrder, replaced.parent_order_id)
        if parent is not None and (order is None or order.source == "broker_import" or order.parent_order_id == parent.id):
            adopted = _exit_leg_row(db, parent, raw)
            if adopted is not None:
                order = adopted
        if order is not None and order.leg_role:
            # Exit legs: quantity follows the broker (the stop is reduced
            # after a partial take-profit fill), and so do both prices: Alpaca
            # adjusts a resting limit for a dividend or a split. The order stays
            # in the history, so refusing the new price halted the account for
            # good. The rest stays immutable.
            immutable = (order.symbol, order.side, order.order_type, order.time_in_force, order.limit_price is None)
            if immutable != (symbol, side, order_type, tif, limit_price is None):
                raise StockPaperError("Broker exit leg immutable fields changed; refusing corrupted evidence")
            if order.limit_price != limit_price:
                _event(db, account, "exit_leg_repriced", "recorded", f"The broker changed the limit of a resting {symbol} exit",
                       {"order_id": order.id, "broker_order_id": broker_order_id, "symbol": symbol,
                        "before": str(order.limit_price), "after": str(limit_price)})
                order.limit_price = limit_price
            order.broker_order_id = broker_order_id
            order.quantity = quantity
            if order.strategy_id is None and order.parent_order_id:
                # A leg recorded without attribution still belongs to the lot
                # its entry opened.
                owner = db.get(StockPaperOrder, order.parent_order_id)
                if owner is not None and owner.account_id == account.id and owner.strategy_id is not None:
                    order.strategy_id = owner.strategy_id
            order.status = ledger_status(raw)
            order.uncertain_submission = False
            if raw.get("stop_price") is not None:
                order.stop_price = _decimal(raw["stop_price"], "stop price")
            order.raw_payload = raw
            by_broker_id[broker_order_id] = order
            continue
        if order is None:
            order = StockPaperOrder(account_id=account.id, client_order_id=imported_client_id, broker_order_id=broker_order_id,
                                    symbol=symbol, side=side, quantity=quantity, order_type=order_type, time_in_force=tif,
                                    limit_price=limit_price,
                                    stop_price=_decimal(raw["stop_price"], "stop price") if raw.get("stop_price") is not None else None,
                                    order_class=str(raw.get("order_class") or "simple").lower()[:16] or "simple",
                                    reserved_cash=Decimal("0"), status=ledger_status(raw), source="broker_import")
            db.add(order)
        else:
            # A market order has no broker limit price. Cost probes are market
            # orders that keep their decision price in limit_price for the
            # cost calibration, so the first probe (2026-11-10) halted the
            # account as "corrupted evidence". Compare the limit only where the
            # broker holds one.
            local_limit = None if order.order_type == "market" else order.limit_price
            immutable = (order.symbol, order.side, order.quantity, order.order_type, order.time_in_force, local_limit)
            if immutable != (symbol, side, quantity, order_type, tif, limit_price):
                raise StockPaperError("Broker order immutable fields changed; refusing corrupted evidence")
            order.broker_order_id = broker_order_id
            order.status = ledger_status(raw)
            order.uncertain_submission = False
            order.raw_payload = raw
        order.raw_payload = raw
        by_broker_id[broker_order_id] = order
        by_client_id.setdefault(order.client_order_id, order)
    # SessionLocal disables autoflush; fills must see orders imported in this batch.
    db.flush()


# What the activity event stream adds to a row of the REST journal.
STREAM_LABELS = ("activity_source", "activity_event_id", "net_amount", "commission")
STREAM_SOURCE = "alpaca_activity_sse"


def _same_activity(first: dict, second: dict) -> bool:
    """The same broker activity, whether or not either copy carries the stream's labels.

    ``net_amount`` is only a label on a fill. On a cash activity it is the
    amount itself, so both copies must give the same number.
    """
    def fields(row: dict) -> dict:
        return {key: value for key, value in row.items() if key not in STREAM_LABELS}

    if fields(first) != fields(second):
        return False
    if str(first.get("activity_type") or "FILL").upper() == "FILL":
        return True
    try:
        return alpaca_activity_v2.amount(first.get("net_amount")) == alpaca_activity_v2.amount(second.get("net_amount"))
    except ValueError:
        return False


def _with_stored_stream_labels(db: Session, rows: list[dict]) -> list[dict]:
    """Put back the stream's labels on activities that were stored with them.

    When one read of the event stream fails, the journal comes from REST alone.
    The same activities then lacked their labels, which looked like changed
    evidence and halted the account. A row that differs in anything else is
    returned as the broker sent it, so it still halts.
    """
    bare = [row for row in rows if row.get("activity_source") != STREAM_SOURCE and row.get("id")]
    stored = _rows_by(db, StockPaperBrokerActivity.broker_activity_id, [str(row["id"]).strip() for row in bare])
    labels: dict[str, dict] = {}
    for row in bare:
        activity = stored.get(str(row["id"]).strip())
        payload = (activity.raw_payload if activity is not None else None) or {}
        if payload.get("activity_source") != STREAM_SOURCE or not _same_activity(payload, row):
            continue
        if row.get("commission") is not None and row["commission"] != payload.get("commission"):
            continue
        labels[row["id"]] = {key: payload[key] for key in STREAM_LABELS if key in payload}
    return [{**row, **labels[row["id"]]} if row.get("id") in labels else row for row in rows]


def _upsert_fills(db: Session, account: StockPaperAccount, rows: list[dict], observed: datetime) -> set[str]:
    enriched_activity_ids: set[str] = set()
    activity_ids = [str(raw.get("id") or "").strip() for raw in rows]
    activities = _rows_by(db, StockPaperBrokerActivity.broker_activity_id, activity_ids)
    existing_fills = _rows_by(db, StockPaperFill.broker_activity_id, activity_ids)
    fill_orders = _rows_by(db, StockPaperOrder.broker_order_id, (str(raw.get("order_id") or "").strip() for raw in rows))
    for raw in rows:
        activity_id = str(raw.get("id") or "").strip()
        if not activity_id:
            raise StockPaperError("Broker activity is missing an identifier")
        activity = activities.get(activity_id)
        normalized = None
        if account.activity_contract == alpaca_activity_v2.VERSION:
            try:
                normalized = alpaca_activity_v2.normalize(raw)
            except ValueError as exc:
                raise StockPaperError(str(exc)) from exc
        if activity is not None and activity.account_id != account.id:
            raise StockPaperError("Broker activity belongs to another ledger account")
        if not activity:
            activity = StockPaperBrokerActivity(account_id=account.id, broker_activity_id=activity_id,
                activity_type=str(raw.get("activity_type") or "FILL"), occurred_at=_activity_timestamp(raw, observed), raw_payload=raw)
            db.add(activity)
            activities[activity_id] = activity
        else:
            activity_type = str(raw.get("activity_type") or "FILL")
            previous_payload = dict(activity.raw_payload or {})
            incoming_payload = dict(raw)
            previous_commission = previous_payload.pop("commission", None)
            incoming_commission = incoming_payload.pop("commission", None)
            enrichment_keys = {"activity_source", "activity_event_id", "net_amount"}
            for key in enrichment_keys:
                previous_payload.pop(key, None)
                incoming_payload.pop(key, None)
            commission_enrichment = (
                activity_type.upper() == "FILL"
                and previous_commission is None
                and incoming_commission is not None
                and previous_payload == incoming_payload
            )
            sse_enrichment = (
                str(raw.get("activity_source") or "") == STREAM_SOURCE
                and _same_activity(activity.raw_payload or {}, raw)
            )
            if (activity.activity_type, activity.raw_payload) != (activity_type, raw) and not (
                commission_enrichment or sse_enrichment
            ):
                raise BrokerEvidenceChanged(ACTIVITY_CHANGED_REASON, activity_id=activity_id)
            if commission_enrichment or sse_enrichment:
                activity.raw_payload = raw
            # occurred_at is derived metadata. Correct an old observation-time
            # fallback once the broker supplies a stable created_at value, while
            # keeping the immutable payload comparison fail-closed.
            activity.occurred_at = _activity_timestamp(raw, activity.occurred_at)
        if normalized is not None:
            activity.normalized_payload = normalized
            activity.occurred_at = (
                datetime.fromisoformat(normalized["execution_at"]) if normalized["execution_at"] else None
            )
        if str(raw.get("activity_type") or "FILL").upper() != "FILL":
            continue
        order_id = str(raw.get("order_id") or "").strip() or None
        order = fill_orders.get(order_id) if order_id else None
        side = str(raw.get("side") or "").lower()
        if side not in {"buy", "sell"}:
            raise StockPaperError("Broker fill has unsupported side")
        if order is not None:
            if order.account_id != account.id:
                raise StockPaperError("Broker fill references another ledger account's order")
            if (order.symbol, order.side) != (str(raw.get("symbol") or "").strip().upper(), side):
                raise StockPaperError("Broker fill does not match its order symbol or side")
        existing_fill = existing_fills.get(activity_id)
        if existing_fill:
            if existing_fill.account_id != account.id:
                raise StockPaperError("Broker fill belongs to another ledger account")
            if existing_fill.order_id is not None and (order is None or existing_fill.order_id != order.id):
                raise StockPaperError("Existing broker fill order link conflicts with broker evidence")
            candidate = (
                str(raw.get("order_id") or "").strip() or None, str(raw.get("symbol") or "").strip().upper(),
                str(raw.get("side") or "").lower(), _decimal(raw.get("qty"), "fill quantity"),
                _decimal(raw.get("price"), "fill price"),
                _decimal(raw["commission"], "commission") if raw.get("commission") is not None else None,
                _activity_timestamp(raw, fallback=observed),
            )
            existing_payload = dict(existing_fill.raw_payload or {})
            candidate_payload = dict(raw)
            existing_commission = existing_payload.pop("commission", None)
            candidate_commission = candidate_payload.pop("commission", None)
            enrichment_keys = {"activity_source", "activity_event_id", "net_amount"}
            for key in enrichment_keys:
                existing_payload.pop(key, None)
                candidate_payload.pop(key, None)
            immutable_match = (
                existing_fill.broker_order_id, existing_fill.symbol, existing_fill.side, existing_fill.quantity,
                existing_fill.price, _utc(existing_fill.filled_at)
            ) == (
                candidate[0], candidate[1], candidate[2], candidate[3], candidate[4], candidate[6]
            )
            is_cost_enrichment = (
                existing_fill.fee is None
                and candidate[5] is not None
                and immutable_match
                and existing_commission is None
                and existing_payload == candidate_payload
            )
            is_sse_enrichment = (
                str(raw.get("activity_source") or "") == "alpaca_activity_sse"
                and immutable_match
                and existing_payload == candidate_payload
            )
            if is_cost_enrichment or is_sse_enrichment:
                # SSE enrichment adds broker evidence only. It cannot change
                # the economic identity of an already persisted fill.
                if is_cost_enrichment:
                    existing_fill.fee = candidate[5]
                    existing_fill.cost_known = True
                existing_fill.raw_payload = raw
                if is_cost_enrichment:
                    enriched_activity_ids.add(activity_id)
            elif (existing_fill.broker_order_id, existing_fill.symbol, existing_fill.side, existing_fill.quantity,
                    existing_fill.price, existing_fill.fee, _utc(existing_fill.filled_at)) != candidate:
                raise BrokerEvidenceChanged(FILL_CHANGED_REASON, activity_id=activity_id)
            if existing_fill.order_id is None and order is not None:
                existing_fill.order_id = order.id
                _event(db, account, "fill_order_link_recovered", "recorded",
                       "Matched unchanged fill evidence to its imported broker order",
                       {"fill_id": existing_fill.id, "order_id": order.id,
                        "broker_activity_id": activity_id, "broker_order_id": order_id})
            continue
        fee = _decimal(raw["commission"], "commission") if raw.get("commission") is not None else None
        fill = StockPaperFill(account_id=account.id, order_id=order.id if order else None, broker_activity_id=activity_id,
            broker_order_id=order_id, symbol=str(raw.get("symbol") or "").upper(), side=side,
            quantity=_decimal(raw.get("qty"), "fill quantity"), price=_decimal(raw.get("price"), "fill price"),
            fee=fee, cost_known=fee is not None, filled_at=_activity_timestamp(raw, fallback=observed), raw_payload=raw)
        db.add(fill)
        existing_fills[activity_id] = fill
    return enriched_activity_ids


def _remove_unmatched_sse_cash_duplicates(
    db: Session, account: StockPaperAccount, broker_activity_ids: set[str]
) -> int:
    """Remove only cash rows created by the superseded SSE merge behavior.

    The REST activity journal is the complete durable source. Earlier builds
    could persist an SSE-only fee or journal row under a second identifier,
    which made the frozen-baseline replay count cash twice. Fill rows are
    intentionally excluded because they are immutable ledger evidence.
    """
    removed = 0
    rows = db.query(StockPaperBrokerActivity).filter_by(account_id=account.id).all()
    for row in rows:
        raw = row.raw_payload or {}
        if (
            row.activity_type.upper() != "FILL"
            and raw.get("activity_source") == "alpaca_activity_sse"
            and row.broker_activity_id not in broker_activity_ids
        ):
            db.delete(row)
            removed += 1
    if removed:
        _event(
            db,
            account,
            "sse_duplicate_cleanup",
            "recorded",
            "Removed unmatched SSE cash rows superseded by the complete REST activity journal",
            {"removed_count": removed},
        )
    return removed


def _sync_positions(db: Session, account: StockPaperAccount, broker_rows: list[dict], observed: datetime, *, detect_drift: bool) -> list[str]:
    parsed = [_position_values(row, observed) for row in broker_rows]
    incoming = {row["symbol"]: row for row in parsed}
    prior = {row.symbol: row for row in db.query(StockPaperPosition).filter_by(account_id=account.id).all()}
    drift = []
    if detect_drift:
        for symbol in sorted(set(prior) | set(incoming)):
            before, after = prior.get(symbol), incoming.get(symbol)
            if before is None or after is None or before.quantity != after["quantity"]:
                drift.append(symbol)
    for symbol, values in incoming.items():
        row = prior.get(symbol)
        if row is None:
            db.add(StockPaperPosition(account_id=account.id, **values))
        else:
            for key, value in values.items():
                setattr(row, key, value)
    for symbol, row in prior.items():
        if symbol not in incoming:
            db.delete(row)
    gross = sum((item["market_value"] or Decimal("0")) for item in parsed)
    if account.equity > 0 and gross > account.equity:
        drift.append("LEVERAGE")
    return drift


def _record_snapshot(db: Session, account: StockPaperAccount, observed: datetime) -> None:
    # Each reconciliation is a distinct observation even if the broker account
    # payload has not changed; never use account-created/updated timestamps here.
    db.add(StockPaperEquitySnapshot(account_id=account.id, cash=account.cash, equity=account.equity, last_equity=account.last_equity,
           buying_power=account.buying_power, observed_at=observed, source=account.broker, raw_payload=account.raw_payload))


def _equation_failure(raw_activities: list[dict], previous_cash: Decimal, current_cash: Decimal,
                      previous_positions: dict[str, Decimal], current_positions: list[dict],
                      since: datetime | None, allowed_late_activity_ids: set[str] | None = None) -> str | None:
    """Verify cash/inventory deltas only for fully reported, supported activity."""
    supported_cash = alpaca_activity_v2.CASH_TYPES
    unsupported = sorted({str(row.get("activity_type") or "FILL").upper() for row in raw_activities
                          if (str(row.get("activity_type") or "FILL").upper() != "FILL"
                              and str(row.get("activity_type") or "FILL").upper() not in supported_cash)})
    if unsupported:
        return f"Unsupported broker cash/position activities require review: {', '.join(unsupported)}"
    new_rows = []
    allowed_late_activity_ids = allowed_late_activity_ids or set()
    for row in raw_activities:
        if not (row.get("transaction_time") or row.get("created_at") or row.get("date")):
            return "Broker activity lacks a stable broker timestamp"
        activity_type = str(row.get("activity_type") or "FILL").upper()
        filled_at = _activity_timestamp(row, fallback=datetime.now(UTC))
        # Cash activities use settlement/effective dates, which are not
        # execution watermarks. Only broker fills can be late relative to the
        # previous execution reconciliation point.
        if (activity_type == "FILL" and since and filled_at <= _utc(since)
                and str(row.get("id") or "") not in allowed_late_activity_ids):
            return "Late broker fill predates the reconciliation watermark; full accounting reconstruction is required"
        new_rows.append(row)
    if not new_rows:
        if previous_cash != current_cash:
            return "Broker cash changed without a supported reported activity"
        current = {row["symbol"]: row["quantity"] for row in current_positions}
        if current != previous_positions:
            return "Broker positions changed without a supported reported activity"
        return None
    costs_unknown = any(row.get("commission") is None for row in new_rows)
    cash_delta = Decimal("0")
    qty_delta: dict[str, Decimal] = {}
    for row in new_rows:
        activity_type = str(row.get("activity_type") or "FILL").upper()
        if activity_type in supported_cash:
            try:
                cash_delta += _decimal(row.get("net_amount"), "cash activity amount", nonnegative=False)
            except StockPaperError:
                return "Broker cash activity lacks a valid net amount"
            continue
        qty, price = _decimal(row.get("qty"), "fill quantity"), _decimal(row.get("price"), "fill price")
        fee = _decimal(row.get("commission"), "commission") if row.get("commission") is not None else Decimal("0")
        side, symbol = str(row.get("side") or "").lower(), str(row.get("symbol") or "").upper()
        if side not in {"buy", "sell"} or not symbol:
            return "Broker fill has incomplete equation fields"
        sign = Decimal("1") if side == "buy" else Decimal("-1")
        cash_delta += (-sign * qty * price) - fee
        qty_delta[symbol] = qty_delta.get(symbol, Decimal("0")) + sign * qty
    current = {row["symbol"]: row["quantity"] for row in current_positions}
    for symbol in set(previous_positions) | set(current) | set(qty_delta):
        if current.get(symbol, Decimal("0")) - previous_positions.get(symbol, Decimal("0")) != qty_delta.get(symbol, Decimal("0")):
            return f"Broker position quantity does not reconcile for {symbol}"
    if costs_unknown:
        # This residual is deliberately not labeled as a fee or treated as
        # zero: the broker did not provide the cost evidence needed to do either.
        if previous_cash + cash_delta != current_cash:
            return "Broker cash has an unverified residual because fill commissions are incomplete"
        return None
    if previous_cash + cash_delta != current_cash:
        return "Broker cash does not reconcile to reported fills"
    return None


def _enriched_fill_resolves_residual(
    db: Session,
    account: StockPaperAccount,
    enriched_activity_ids: set[str],
    prior_cash: Decimal,
    current_cash: Decimal,
    prior_positions: dict[str, Decimal],
    current_positions: list[dict],
) -> bool:
    """Accept only a late fee correction that matches the recorded residual."""
    if not enriched_activity_ids or prior_cash != current_cash:
        return False
    current_quantities = {row["symbol"]: row["quantity"] for row in current_positions}
    if current_quantities != prior_positions:
        return False
    prior_residual = None
    prior_ids: set[str] = set()
    for event in (
        db.query(StockPaperLedgerEvent)
        .filter_by(account_id=account.id, event_type="reconcile", status="halted")
        .order_by(StockPaperLedgerEvent.id.desc())
        .all()
    ):
        payload = event.payload or {}
        candidate_ids = {str(value) for value in payload.get("activity_ids", [])}
        if payload.get("cash_residual") is not None and candidate_ids:
            prior_residual = Decimal(str(payload["cash_residual"]))
            prior_ids = candidate_ids
            break
    if prior_residual is None or prior_ids != enriched_activity_ids:
        return False
    fees = sum(
        (fill.fee or Decimal("0") for fill in db.query(StockPaperFill).filter(
            StockPaperFill.account_id == account.id,
            StockPaperFill.broker_activity_id.in_(enriched_activity_ids),
        ).all()),
        Decimal("0"),
    )
    return prior_residual + fees == Decimal("0")


def _strategy_owned_position_counts(db: Session, account: StockPaperAccount,
                                    positions: list[StockPaperPosition]) -> dict[str, int]:
    """Count physical long positions from net, attributable stock-paper fills."""
    current = {row.symbol: row.quantity for row in positions if row.quantity > 0}
    if not current:
        return {}
    from app.services.stock_splits import fills_in_todays_shares

    fills = fills_in_todays_shares(db, account.id)
    order_ids = {row.order_id for row in fills if row.order_id is not None}
    orders = {
        row.id: row for row in db.query(StockPaperOrder).filter(StockPaperOrder.id.in_(order_ids)).all()
    } if order_ids else {}
    quantities: dict[tuple[int, str], Decimal] = {}
    unknown_symbols: set[str] = set()
    for fill in fills:
        if fill.symbol not in current:
            continue
        order = orders.get(fill.order_id)
        if not order or order.strategy_id is None:
            unknown_symbols.add(fill.symbol)
            continue
        sign = Decimal("1") if fill.side == "buy" else Decimal("-1")
        key = (order.strategy_id, fill.symbol)
        quantities[key] = quantities.get(key, Decimal("0")) + sign * fill.quantity
    for symbol, quantity in current.items():
        owned = sum((net for (_, candidate) , net in quantities.items() if candidate == symbol), Decimal("0"))
        if symbol in unknown_symbols or owned != quantity:
            raise StockPaperError(
                f"Current {symbol} position has unknown strategy attribution; new buys are blocked"
            )
    counts: dict[str, int] = {}
    for (strategy_id, _), quantity in quantities.items():
        if quantity > 0:
            key = str(strategy_id)
            counts[key] = counts.get(key, 0) + 1
    return counts


# A daily-bar strategy's order may use a minute feed that is late but still
# recent: sparse IEX symbols such as DIA often print minutes apart, which kept
# RSI(2)/IBS entries blocked although their decision uses completed daily bars.
DAILY_BAR_MAX_MINUTE_BAR_AGE = timedelta(minutes=20)


def _late_feed_acceptable_for_daily_bar_order(
    db: Session, market: dict, signal_id: int | None, now: datetime,
) -> bool:
    """True when only lateness keeps the feed from ready and the order's
    strategy decides on completed daily bars."""
    if market.get("execution_status") != "stale" or market.get("status") not in {"stale", "incomplete"}:
        return False
    latest = market.get("exchange_timestamp")
    if not isinstance(latest, datetime) or signal_id is None:
        return False
    bar_close = _utc(latest) + timedelta(minutes=1)
    if bar_close > now or now - bar_close > DAILY_BAR_MAX_MINUTE_BAR_AGE:
        return False
    signal = db.get(StrategySignal, signal_id)
    strategy = db.get(Strategy, signal.strategy_id) if signal is not None else None
    from app.services.strategy_execution_policy import daily_bar_execution

    return strategy is not None and daily_bar_execution(strategy)


# The slow book trades SGOV, a T-bill ETF that prints on IEX only every 20+
# minutes, so its feed is almost never "ready" (gaps that long are never
# verified as no-trade) and the passive arm never bought anything. Book orders
# are limit orders collared around the reference (target_weight_limit_collar_bps),
# so an older reference can cost a fill, never a price beyond the collar.
BOOK_MAX_MINUTE_BAR_AGE = timedelta(minutes=60)


def _late_feed_acceptable_for_book_order(market: dict, now: datetime, symbol: str | None = None) -> bool:
    """True when only lateness or gaps keep the feed from ready and the newest
    real bar is from this session and at most ``BOOK_MAX_MINUTE_BAR_AGE`` old.

    The passive arm's T-bill ETF needs only the same-session bar: its price
    barely moves and it can go over an hour without an IEX print
    (``target_weight_book.tbill_symbol``)."""
    if market.get("execution_status") != "stale" or market.get("status") not in {"stale", "incomplete"}:
        return False
    latest = market.get("exchange_timestamp")
    if not isinstance(latest, datetime):
        return False
    bar_close = _utc(latest) + timedelta(minutes=1)
    if bar_close > now:
        return False
    if now - bar_close > BOOK_MAX_MINUTE_BAR_AGE:
        from app.services.target_weight_book import tbill_symbol

        if symbol is None or not tbill_symbol(symbol):
            return False
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    return bounds is not None and _utc(latest) >= bounds[0]


# How old the broker's own price of a holding may be when an exit is priced
# from it. Reconciliation refreshes it every five minutes.
EXIT_BROKER_MARK_MAX_AGE = timedelta(minutes=15)


def exit_mark_refusal(observed_at: datetime | None, now: datetime) -> str | None:
    """Why the broker's price of a holding may not price an exit now; None when it may.

    A price read before today's open is refused during the session. The first
    cycle runs at the open, before any minute bar, and priced its exits from
    the previous close: when the stock opened lower that limit could not fill,
    and the sale waited ten minutes with its stop already cancelled. The price
    is read again every minute, so this costs the sale one minute.
    """
    if observed_at is None or not timedelta(0) <= now - _utc(observed_at) <= EXIT_BROKER_MARK_MAX_AGE:
        return "stale"
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is not None and _utc(observed_at) < _utc(bounds[0]) <= now:
        return "from before the open"
    return None


def _sell_exits_exposure(side: str, source: str) -> bool:
    """True for a sell that only gets out of a holding, so the launch checks and the kill switch let it through."""
    return side == "sell" and source != TARGET_WEIGHT_SOURCE


def _broker_mark_prices_exit(db: Session, account: StockPaperAccount, source: str, side: str, symbol: str,
                             price: Decimal, now: datetime) -> bool:
    """True when a sell of a holding may rely on the broker's price instead of the minute feed.

    The cycle already priced such an exit from the broker's mark when a stock
    had no fresh minute bar, and the reservation then refused it because of
    that same late feed. Entries always need the feed.
    """
    if side != "sell" or source == TARGET_WEIGHT_SOURCE:
        return False
    # A recovery flatten has already cancelled the stops: refusing it for a
    # late feed would leave the holding with neither a stop nor a sale.
    if source not in AUTONOMOUS_ORDER_SOURCES and source != "recovery_flatten":
        return False
    position = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol=symbol).one_or_none()
    if position is None or not position.quantity or position.quantity <= 0 or not position.observed_at:
        return False
    mark = position.current_price
    if mark is None or mark <= 0:
        return False
    refusal = exit_mark_refusal(position.observed_at, now)
    # A recovery flatten has no stop left to wait behind, so any recent price will do.
    if refusal == "stale" or (refusal and source != "recovery_flatten"):
        return False
    return abs(price - mark) / mark <= MAX_REFERENCE_PRICE_DEVIATION


def _require_order_market_data(db: Session, account: StockPaperAccount, *, source: str, side: str, symbol: str,
                               price: Decimal, signal_id: int | None, now: datetime, label: str) -> None:
    """Refuse an order without a fresh, agreeing price: the minute feed, or the broker's mark for an exit."""
    try:
        market = feed_status(db, symbol, now=now)
    except ValueError as exc:
        if _broker_mark_prices_exit(db, account, source, side, symbol, price, now):
            return
        raise StockPaperError(f"{label} has no approved fresh market-data symbol") from exc
    if market.get("execution_status", market["status"]) != "ready" and not (
        source in AUTONOMOUS_ORDER_SOURCES
        and _late_feed_acceptable_for_daily_bar_order(db, market, signal_id, now)
    ) and not (
        source == TARGET_WEIGHT_SOURCE and _late_feed_acceptable_for_book_order(market, now, symbol)
    ):
        if _broker_mark_prices_exit(db, account, source, side, symbol, price, now):
            return
        raise StockPaperError(
            f"{label} blocked by stale/unavailable market data: "
            f"{market.get('execution_status', market['status'])}"
        )
    _validate_reference_price(db, symbol, price)


def _validate_reference_price(db: Session, symbol: str, price: Decimal) -> None:
    latest = (
        db.query(IntradayBar)
        .filter_by(
            symbol=symbol,
            timeframe="1m",
            provider=MARKET_DATA_PROVIDER,
        )
        .order_by(IntradayBar.opened_at.desc())
        .first()
    )
    if latest is None or latest.close <= 0:
        raise StockPaperError("Stock paper order has no persisted reference bar")
    deviation = abs(price - latest.close) / latest.close
    if deviation > MAX_REFERENCE_PRICE_DEVIATION:
        raise StockPaperError("Order reference price exceeds allowed deviation from the current completed bar")


def _v2_snapshot_key(snapshot: tuple) -> str:
    raw_account, positions, orders, activities, observed = snapshot
    values = _account_values(raw_account, observed)
    parsed = [_position_values(row, observed) for row in positions]
    if len({row["symbol"] for row in parsed}) != len(parsed):
        raise StockPaperError("Duplicate broker positions require review")
    try:
        journal = alpaca_activity_v2.replay(activities)
    except ValueError as exc:
        raise StockPaperError(str(exc)) from exc
    return json.dumps({"id": values["broker_account_id"], "currency": values["currency"],
                       "cash": str(values["cash"]),
                       "positions": {row["symbol"]: str(row["quantity"]) for row in parsed},
                       "orders": sorted(orders, key=lambda row: str(row.get("id", ""))),
                       "journal": journal["journal_sha256"]}, sort_keys=True)


def _upgrade_legacy_snapshot(
    db: Session,
    account: StockPaperAccount,
    gateway: AlpacaPaperGateway,
    first: tuple,
) -> tuple[tuple, bool]:
    """Upgrade a legacy Alpaca ledger only after a stable, valid v2 snapshot.

    Older deployments may have initialized the same paper account with the
    legacy contract.  Reinitializing would discard durable evidence, so the
    upgrade is performed in place and only when two broker snapshots produce
    the same v2 journal and account state.  A failed validation leaves the
    legacy account untouched and lets the existing fail-closed path continue.
    """
    if (
        account.broker != "alpaca_paper"
        or account.activity_contract != "legacy-v1"
        or account.unexplained_residual
        or account.accounting_verified
        or account.costs_known
    ):
        return first, False
    try:
        first_key = _v2_snapshot_key(first)
    except StockPaperError:
        return first, False
    second = _snapshot(gateway, account.last_reconciled_at)
    try:
        if first_key != _v2_snapshot_key(second):
            return first, False
        raw_account, raw_positions, _, raw_activities, observed = second
        values = _account_values(raw_account, observed)
        persisted_positions = {
            row.symbol: row.quantity
            for row in db.query(StockPaperPosition).filter_by(account_id=account.id).all()
            if row.quantity
        }
        observed_positions = {
            row["symbol"]: row["quantity"]
            for row in (_position_values(raw, observed) for raw in raw_positions)
            if row["quantity"]
        }
        if values["cash"] != account.cash or persisted_positions != observed_positions:
            return first, False
        baseline = alpaca_activity_v2.observed_baseline(
            raw_activities,
            values["cash"],
            {row["symbol"]: row["quantity"] for row in [_position_values(raw, observed) for raw in raw_positions]},
            observed.isoformat(),
        )
    except (StockPaperError, ValueError):
        return first, False
    account.activity_contract = alpaca_activity_v2.VERSION
    account.activity_baseline = baseline
    _event(
        db,
        account,
        "activity_contract_upgrade",
        "recorded",
        "Legacy Alpaca activity ledger upgraded after a stable v2 baseline capture",
        {"from": "legacy-v1", "to": alpaca_activity_v2.VERSION, "journal_sha256": baseline["journal_sha256"]},
    )
    return second, True


def initialize_stock_paper_account(db: Session, gateway: AlpacaPaperGateway | None = None,
                                 *, activity_contract: str = "legacy-v1") -> dict:
    """Explicitly import the observed sandbox account once; never reset it."""
    broker_name = active_paper_broker_name()
    if db.query(StockPaperAccount).filter_by(broker=broker_name, archived_at=None).one_or_none():
        raise StockPaperError("Stock paper account is already initialized; use reconciliation and never reset it")
    if activity_contract not in {"legacy-v1", alpaca_activity_v2.VERSION}:
        raise StockPaperError("Unsupported activity reconciliation contract")
    is_v2 = activity_contract == alpaca_activity_v2.VERSION
    if is_v2 and broker_name != "alpaca_paper":
        raise StockPaperError("Alpaca activity contract requires the Alpaca paper provider")
    gateway = gateway or active_paper_gateway()
    raw_account, raw_positions, raw_orders, raw_fills, observed = _snapshot(gateway)
    from app.models.paper_short_pilot import PaperShortPilot
    short_pilot = db.get(PaperShortPilot, 1)
    if short_pilot and short_pilot.account_sha256 == hashlib.sha256(str(raw_account.get("id", "")).encode()).hexdigest():
        raise StockPaperError("Account is owned by the isolated short pilot; long-only initialization is blocked")
    if is_v2:
        first_key = _v2_snapshot_key((raw_account, raw_positions, raw_orders, raw_fills, observed))
        second = _snapshot(gateway)
        if first_key != _v2_snapshot_key(second):
            raise StockPaperError("Broker state changed during baseline capture; retry when stable")
        raw_account, raw_positions, raw_orders, raw_fills, observed = second
    values = _account_values(raw_account, observed)
    configured_id = str(getattr(settings, "paper_broker_account_id", "") or "").strip()
    if broker_name == "alpaca_paper" and configured_id and values["broker_account_id"] != configured_id:
        raise StockPaperError("Paper broker account does not match the configured account binding")
    baseline = None
    if is_v2:
        try:
            baseline = alpaca_activity_v2.observed_baseline(
                raw_fills, values["cash"],
                {row["symbol"]: row["quantity"] for row in [_position_values(raw, observed) for raw in raw_positions]},
                observed.isoformat(),
            )
        except ValueError as exc:
            raise StockPaperError(str(exc)) from exc
    account = StockPaperAccount(broker=broker_name, status="reconciled", costs_known=False, accounting_verified=False, reconciliation_required=False,
                                activity_contract=activity_contract, activity_baseline=baseline,
                                last_reconciled_at=observed, **values)
    db.add(account)
    db.flush()
    _sync_positions(db, account, raw_positions, observed, detect_drift=False)
    _upsert_orders(db, account, raw_orders)
    _upsert_fills(db, account, raw_fills, observed)
    _record_snapshot(db, account, observed)
    review_activity_types = sorted({
        str(row.get("activity_type") or "FILL").upper()
        for row in raw_fills
        if not is_v2 and str(row.get("activity_type") or "FILL").upper() != "FILL"
    })
    external_outstanding = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.source == "broker_import",
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).count()
    if external_outstanding or review_activity_types:
        reasons = []
        if external_outstanding:
            reasons.append("Externally submitted nonterminal broker order requires manual review")
        if review_activity_types:
            reasons.append(
                "Initial broker activity requires accounting review: "
                + ", ".join(review_activity_types)
            )
            account.unexplained_residual = True
            _mark_accounting_review_required(db, account)
        _halt(account, "; ".join(reasons))
        _event(
            db,
            account,
            "initialize",
            "halted",
            account.halt_reason,
            {
                "external_outstanding_orders": external_outstanding,
                "activity_types": review_activity_types,
                "activity_classifications": {
                    activity_type: _activity_classification({"activity_type": activity_type})
                    for activity_type in review_activity_types
                },
            },
        )
    else:
        _event(db, account, "initialize", "reconciled", UNKNOWN_COSTS_REASON,
               {"shorting_capability_ignored": True, "leverage_capability_ignored": True})
    db.commit()
    return stock_paper_status(db)


def transition_stock_paper_account(db: Session, *, reason: str, abandon_holdings: bool = False) -> dict:
    """Archive an old local ledger before initializing a different broker account.

    This preserves the old account's audit rows. A ledger with no open
    inventory always qualifies. A ledger whose open positions and nonterminal
    orders are exclusively broker-imported (never reserved by this database)
    may be handed off to the deployment that owns them. Any open inventory that
    traces to a locally reserved order, or to a fill without an order link,
    still refuses the transition, unless a person sets ``abandon_holdings``: an
    account that was deleted at the broker can never be sold empty. The old
    account's halt state is never reset; archiving it is the only way it stops
    being active.
    """
    if not reason.strip():
        raise StockPaperError("An account transition reason is required")
    old = active_paper_account(db, for_update=True)
    if old is None:
        raise StockPaperError("Stock paper account is not initialized")
    open_positions = sorted(row.symbol for row in db.query(StockPaperPosition).filter(
        StockPaperPosition.account_id == old.id, StockPaperPosition.quantity > 0
    ).all())
    open_orders = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == old.id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).all()
    if not abandon_holdings and any(order.source != "broker_import" for order in open_orders):
        raise StockPaperError("Account transition refused: a nonterminal order was reserved by this local ledger")
    if open_positions and not abandon_holdings:
        local_orders = db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == old.id,
            StockPaperOrder.symbol.in_(open_positions),
            StockPaperOrder.source != "broker_import",
        ).count()
        if local_orders:
            raise StockPaperError("Account transition refused: an open position traces to a locally reserved order")
        unlinked_fills = db.query(StockPaperFill).filter(
            StockPaperFill.account_id == old.id,
            StockPaperFill.symbol.in_(open_positions),
            StockPaperFill.order_id.is_(None),
        ).count()
        if unlinked_fills:
            raise StockPaperError("Account transition refused: an open position has fills without an order link")
    handoff = bool(open_positions or open_orders)
    gateway = active_paper_gateway()
    raw_account, raw_positions, raw_orders, raw_fills, observed = _snapshot(gateway)
    values = _account_values(raw_account, observed)
    configured_id = str(getattr(settings, "paper_broker_account_id", "") or "").strip()
    if configured_id and values["broker_account_id"] != configured_id:
        raise StockPaperError("Current broker account does not match the configured account binding")
    if values["broker_account_id"] == old.broker_account_id:
        raise StockPaperError("The broker account is already the active local account")
    old.archived_at = observed
    old.archive_reason = reason.strip()
    _event(db, old, "account_transition", "archived", reason.strip(), {
        "old_account_id_sha256": hashlib.sha256(old.broker_account_id.encode()).hexdigest(),
        "new_account_id_sha256": hashlib.sha256(values["broker_account_id"].encode()).hexdigest(),
        "new_snapshot_observed_at": observed.isoformat(),
        "handed_off_to_other_deployment": handoff and not abandon_holdings,
        "holdings_abandoned": handoff and abandon_holdings,
        "imported_open_order_count": len(open_orders),
        "imported_open_position_count": len(open_positions),
        "imported_open_position_symbols": open_positions,
        "old_account_status": old.status,
        "old_account_halt_reason": old.halt_reason,
    })
    db.flush()
    return initialize_stock_paper_account(db, gateway=gateway, activity_contract=alpaca_activity_v2.VERSION)


def _never_reached_broker(order: StockPaperOrder, observed: datetime) -> bool:
    """An uncertain Alpaca entry with no broker id that Alpaca still doesn't know."""
    if active_paper_broker_name() != LEGACY_BROKER:
        return False  # only Alpaca's lookup distinguishes "not found" from failure
    attempted = order.submission_attempted_at or order.created_at
    return bool(
        _unanswered_submission(order)
        and attempted is not None
        and _utc(observed) - _utc(attempted) >= UNSUBMITTED_ORDER_GRACE
    )


def _unanswered_submission(order: StockPaperOrder) -> bool:
    """A dispatch whose POST got no answer the ledger recorded.

    ``unknown`` with ``uncertain_submission`` is the POST that raised in this
    process.  ``submitting`` is the POST that never returned at all: the
    status is committed just before the POST, so a worker killed in between
    (the memory guard, a publish) left the row there, nothing ever moved it,
    and the account halted on every reconciliation until an operator
    cancelled it.

    Inside the grace either one still halts the account (the POST may yet
    land, so nothing else is sent); past it, the order is released.
    """
    if order.broker_order_id or order.submitted_at is not None:
        return False
    return bool((order.status == "unknown" and order.uncertain_submission) or order.status == "submitting")


# Alpaca can move cash and positions for a fill before it posts the FILL to
# the account activity feed: on 2026-11-09 a QQQ take-profit filled at 10:15:36
# ET and its activity appeared about 25 minutes later. In between every
# reconcile saw cash +$674.69 and one QQQ share gone with no activity to
# explain it, halted the account and pushed recovery to an operator. A gap is
# held, not halted, only while it is exactly the broker-reported fills of
# recent orders whose activities have not been posted yet.
LATE_ACTIVITY_GRACE = timedelta(minutes=90)
LATE_ACTIVITY_MAX_ORDERS = 10


def _previous_report(db: Session, account: StockPaperAccount) -> dict:
    """The last check's report: what it recorded is carried along by the next one."""
    row = db.query(StockPaperLedgerEvent).filter_by(
        account_id=account.id, event_type="activity_reconciliation",
    ).order_by(StockPaperLedgerEvent.id.desc()).first()
    return (row.payload or {}) if row else {}


def _late_activity_explanation(
    baseline: dict | None,
    raw_fills: list[dict],
    raw_orders: list[dict],
    cash: Decimal,
    positions: dict[str, Decimal],
    previously_seen_ids: set[str],
    observed: datetime,
    *,
    currency: str,
    broker: str,
    settled: dict | None = None,
) -> dict | None:
    """The pending fills that make the frozen-baseline replay match exactly, or ``None``.

    Uses only broker evidence: each order's own ``filled_qty``,
    ``filled_avg_price`` and ``filled_at`` against the FILL activities already
    posted for it. Returns ``None`` (so the caller halts as before) unless every
    pending fill is recent and the replay with them matches cash and inventory
    to the cent and share. The broker's rounding of each order to the cent is
    allowed for as in the ordinary replay (``alpaca_cash_precision.diagnose``).
    """
    if not isinstance(baseline, dict):
        return None
    posted: dict[str, tuple[Decimal, Decimal]] = {}
    for row in raw_fills:
        if str(row.get("activity_type") or "FILL").upper() != "FILL" or not row.get("order_id"):
            continue
        try:
            qty, price = Decimal(str(row["qty"])), Decimal(str(row["price"]))
        except (KeyError, InvalidOperation, ValueError, TypeError):
            return None
        held_qty, held_value = posted.get(str(row["order_id"]), (Decimal("0"), Decimal("0")))
        posted[str(row["order_id"])] = (held_qty + qty, held_value + qty * price)
    pending: list[dict] = []
    for order in raw_orders:
        # Alpaca leaves ``filled_at`` empty until an order fills completely.
        stamp = (order.get("filled_at") or order.get("updated_at")) if isinstance(order, dict) else None
        if not stamp:
            continue
        try:
            filled_qty = Decimal(str(order.get("filled_qty") or "0"))
            filled_at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except (InvalidOperation, ValueError, TypeError):
            continue
        if filled_qty <= 0 or filled_at.tzinfo is None:
            continue
        order_id = str(order.get("id") or "")
        posted_qty, posted_value = posted.get(order_id, (Decimal("0"), Decimal("0")))
        missing = filled_qty - posted_qty
        if not order_id or missing <= 0:
            continue
        age = observed - filled_at.astimezone(UTC)
        if age > LATE_ACTIVITY_GRACE or age < -timedelta(minutes=5):
            return None
        try:
            average = Decimal(str(order["filled_avg_price"]))
        except (KeyError, InvalidOperation, ValueError, TypeError):
            return None
        side, symbol = str(order.get("side") or "").lower(), str(order.get("symbol") or "").upper()
        if side not in {"buy", "sell"} or not symbol:
            return None
        price = average
        if posted_qty != 0:
            price = ((average * filled_qty - posted_value) / missing).quantize(Decimal("1e-10"))
            if price <= 0:
                return None
        pending.append({
            "id": f"pending-activity:{order_id}", "activity_type": "FILL",
            "transaction_time": filled_at.astimezone(UTC).isoformat(), "symbol": symbol,
            "side": side, "qty": str(missing), "price": str(price), "order_id": order_id,
        })
    if not pending or len(pending) > LATE_ACTIVITY_MAX_ORDERS:
        return None
    rows = list(raw_fills) + pending
    try:
        report = alpaca_activity_v2.reconcile_baseline(
            baseline, rows, cash, positions, previously_seen_ids=previously_seen_ids,
        )
    except (ValueError, InvalidOperation, TypeError):
        return None
    if report.get("status") != "matched":
        from app.services.alpaca_cash_precision import diagnose

        if not settings.alpaca_paper_cent_rounding_explained or diagnose(
            baseline, rows, raw_orders, cash, positions, currency=currency, broker=broker, allow_unfinished=True,
            allow_ambiguous=True, settled=settled,
        )["status"] != "consistent":
            return None
    return {
        "pending_fills": [
            {key: row[key] for key in ("order_id", "symbol", "side", "qty", "price", "transaction_time")}
            for row in pending
        ],
        "grace_minutes": int(LATE_ACTIVITY_GRACE.total_seconds() // 60),
    }


def _history_by_client_id(raw_orders: list[dict]) -> dict[str, dict | None]:
    """Fetched order rows by client id; ``None`` where two rows claim the same id."""
    rows: dict[str, dict | None] = {}
    for row in raw_orders:
        client_id = str(row.get("client_order_id") or "")
        if client_id:
            rows[client_id] = None if client_id in rows else row
    return rows


def _linked_leg_roles(db: Session, account: StockPaperAccount, orders: list[StockPaperOrder],
                      known_broker_ids: set[str]) -> dict[int, set[str]]:
    """Exit roles already linked to each entry or OCO root, counting only legs the history shows."""
    parent_ids = [order.id for order in orders if not order.leg_role or is_oco_exit_root(order)]
    roles: dict[int, set[str]] = {}
    if not parent_ids:
        return roles
    for parent_id, role, broker_order_id in (
        db.query(StockPaperOrder.parent_order_id, StockPaperOrder.leg_role, StockPaperOrder.broker_order_id)
        .filter(StockPaperOrder.account_id == account.id, StockPaperOrder.parent_order_id.in_(parent_ids))
        .all()
    ):
        if role and broker_order_id and broker_order_id in known_broker_ids:
            roles.setdefault(parent_id, set()).add(role)
    return roles


def _history_already_answers(order: StockPaperOrder, history: dict[str, dict | None],
                             linked_leg_roles: dict[int, set[str]]) -> bool:
    """A client-id lookup of ``order`` would add nothing to the fetched history.

    The lookup returns the order and, for a bracket entry or an OCO root, its
    child legs. It is redundant only when the history holds this exact broker
    order (same client id and the broker id the ledger already recorded) and
    every leg the lookup could attach is already linked and in the history.
    Anything else is asked: an uncertain submission, an order with no broker
    id yet, an order the history does not show, an entry whose exits are not
    all linked, and any order class not listed here.
    """
    row = history.get(order.client_order_id)
    if (row is None or not order.broker_order_id or order.uncertain_submission
            or str(row.get("id") or "") != order.broker_order_id):
        return False
    if order.leg_role and not is_oco_exit_root(order):
        return True  # a child leg has no legs of its own
    roles = linked_leg_roles.get(order.id, set())
    if is_oco_exit_root(order):
        return "stop_loss" in roles
    if order.order_class == "simple":
        return True
    if order.order_class == "bracket":
        return {"take_profit", "stop_loss"} <= roles
    return False


RECOVERY_ROW_BUSY = object()
# How long reconciliation may queue for the recovery row while it holds the
# account.  It must stay below PostgreSQL's deadlock_timeout (1 s by default):
# a pause that holds the row is waiting for the account, and the deadlock
# check that would kill one of the two runs once this wait has lasted that long.
RECOVERY_ROW_WAIT_MS = 500
RECOVERY_ROW_DEFERRED_REASON = ("The recovery state is held by another process (a pause or resume in flight); this "
                                "reconciliation left the halt in place and the next one decides")


def _changed_evidence_answered(db: Session, account: StockPaperAccount, stored_ids: set[str],
                               snapshot_ids: set[str]) -> bool:
    """True when this clean pass completes the proof that a changed-evidence halt is over.

    The caller has just compared the broker's history with every stored row
    and found no difference. That only answers the halt if the disputed
    record was in the history: its id is on the halt's event. A halt over
    missing records, or from before ids were recorded, needs every stored
    activity present instead.
    """
    if account.status != "halted" or account.halt_reason not in CHANGED_EVIDENCE_HALT_REASONS:
        return False
    halted = db.query(StockPaperLedgerEvent).filter_by(
        account_id=account.id, event_type="reconcile", status="unavailable", reason=account.halt_reason,
    ).order_by(StockPaperLedgerEvent.id.desc()).first()
    if halted is None:
        return False
    disputed = str((halted.payload or {}).get("broker_activity_id") or "")
    if not ({disputed} if disputed else stored_ids) <= snapshot_ids:
        return False
    earlier = db.query(StockPaperLedgerEvent).filter(
        StockPaperLedgerEvent.account_id == account.id, StockPaperLedgerEvent.event_type == "reconcile",
        StockPaperLedgerEvent.status == "reconciled", StockPaperLedgerEvent.id > halted.id,
    ).count()
    return earlier + 1 >= CHANGED_EVIDENCE_CLEAN_PASSES


def _alert_changed_evidence(db: Session, account: StockPaperAccount) -> None:
    """Name the halt to the operator once; ``_close_changed_evidence_alert`` closes it."""
    from app.models import Notification
    from app.services.notifications import ACCOUNT_HALT_CATEGORY, create_notification

    if db.query(Notification).filter(Notification.category == ACCOUNT_HALT_CATEGORY,
                                     Notification.status != "resolved").first() is not None:
        return
    create_notification(
        db, category=ACCOUNT_HALT_CATEGORY, severity="critical", source="stock_paper_reconciliation",
        title="Paper account halted: a broker record changed or is missing",
        message=(f"{account.halt_reason}. No order is sent while the account is halted. The halt clears by itself after "
                 f"{CHANGED_EVIDENCE_CLEAN_PASSES} clean reconciliations; if it stays, review the account and resume it."),
        entity_type="stock_paper", entity_id=account.id,
    )


def _close_changed_evidence_alert(db: Session) -> None:
    from app.models import Notification
    from app.services.notifications import ACCOUNT_HALT_CATEGORY

    now = datetime.utcnow()
    for row in db.query(Notification).filter(Notification.category == ACCOUNT_HALT_CATEGORY,
                                             Notification.status != "resolved").all():
        row.status, row.resolved_at, row.updated_at = "resolved", now, now


def _recovery_row_without_waiting(db: Session):
    """The recovery row, locked, for a write made while this transaction holds the account; or ``RECOVERY_ROW_BUSY``.

    Lock order.  Every pause (monitor, watchdog, operator) and every resume
    locks the recovery row and then the account.  Reconciliation holds the
    account for the whole broker sync and writes the recovery row at its end,
    the opposite order.  If it waited for a row held by a pause that is itself
    waiting for the account, PostgreSQL broke the cycle by killing one of
    them: on 2026-11-16 a test showed the monitor's pause dropped and trading
    restored.  So reconciliation never waits for such a holder.  It queues for
    ``RECOVERY_ROW_WAIT_MS`` at most: a holder that is not waiting for the
    account (a heartbeat write, a resume check that gives way) is gone in
    milliseconds, and queueing, unlike polling, cannot be starved by a stream
    of them.  Past that it reports the row busy, and the caller leaves its
    recovery decision to the next reconciliation.

    Reading the row under its lock also means the decision is made on the
    current state, not on one read before a pause that has since committed.
    """
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    if db.get_bind().dialect.name != "postgresql":
        return db.get(StockPaperRecoveryState, 1)
    statement = (select(StockPaperRecoveryState).where(StockPaperRecoveryState.id == 1)
                 .with_for_update().execution_options(populate_existing=True))
    previous = db.execute(text("SELECT current_setting('lock_timeout')")).scalar_one()
    try:
        with db.begin_nested():
            db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": f"{RECOVERY_ROW_WAIT_MS}ms"})
            row = db.execute(statement).scalar_one_or_none()
    except DBAPIError as exc:  # the savepoint's rollback also undid the timeout it set
        orig = getattr(exc, "orig", None)
        if getattr(orig, "sqlstate", None) != "55P03" and type(orig).__name__ != "LockNotAvailable":
            raise
        return RECOVERY_ROW_BUSY
    db.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": previous})
    return row


def _account_then_order(db: Session, account_id: int, order_id: int) -> tuple[StockPaperAccount, StockPaperOrder]:
    """After a broker reply: lock the account row, then the order row, and read both fresh.

    Lock order.  Dispatch holds nothing during the POST, so a reconciliation
    can take the account then and import the very order being posted.  Writing
    the order row first and the ledger event second (its foreign key needs the
    account row) crossed that reconciliation, and PostgreSQL killed one of the
    two: on 2026-11-16 a test showed an accepted order filed as ``unknown``
    and the account halted.  Taking the account first means dispatch simply
    waits for the reconciliation to finish.
    """
    account = db.execute(select(StockPaperAccount).where(StockPaperAccount.id == account_id)
                         .with_for_update().execution_options(populate_existing=True)).scalar_one()
    order = db.execute(select(StockPaperOrder).where(StockPaperOrder.id == order_id)
                       .with_for_update().execution_options(populate_existing=True)).scalar_one()
    return account, order


def _order_account_id(db: Session, order_id: int) -> int:
    return db.execute(select(StockPaperOrder.account_id).where(StockPaperOrder.id == order_id)).scalar_one()


def reconcile_stock_paper_account(db: Session, gateway: AlpacaPaperGateway | None = None) -> dict:
    """Reconcile the broker account and preserve the automatic-recovery contract.

    When automatic recovery runs, its exact response mapping is nested under
    ``automatic_recovery``. API callers can therefore use the same ``status``
    and optional ``reason`` fields as callers of
    ``attempt_automatic_stock_recovery``.
    """
    account = active_paper_account(db, for_update=True)
    if account is None:
        raise StockPaperError("Stock paper account is not initialized")
    gateway = gateway or active_paper_gateway()
    # The account row stays locked until this returns, and every order
    # reservation waits on it: share one broker connection for the whole pass.
    with gateway.one_connection() if isinstance(gateway, AlpacaPaperClient) else nullcontext():
        return _reconcile_locked_account(db, account, gateway)


def _replay_with_cash_policy(account: StockPaperAccount, baseline: dict | None, raw_fills: list[dict], raw_orders: list[dict],
                             positions: dict[str, Decimal], prior_activity_ids: set[str], settled: dict) -> dict:
    """Replay the broker's activities from ``baseline`` and apply the account's cent policy. Writes nothing."""
    from app.services.alpaca_cash_precision import diagnose
    from app.services.paper_cash_policy import reconcile_with_policy

    report = alpaca_activity_v2.reconcile_baseline(
        baseline, raw_fills, account.cash, positions, previously_seen_ids=prior_activity_ids)
    report["cash_precision_diagnostic"] = diagnose(
        baseline, raw_fills, raw_orders, account.cash, positions,
        currency=account.currency, broker=account.broker, allow_unfinished=True, allow_ambiguous=True, settled=settled)
    return reconcile_with_policy(report, report["cash_precision_diagnostic"], account.cash_policy,
                                 broker=account.broker, currency=account.currency)


def _reconcile_locked_account(db: Session, account: StockPaperAccount, gateway: AlpacaPaperGateway) -> dict:
    automatic_recovery = None
    try:
        prior_cash = account.cash
        prior_positions = {row.symbol: row.quantity for row in db.query(StockPaperPosition).filter_by(account_id=account.id).all()}
        prior_accounting_verified = account.accounting_verified
        previous_reconciled_at = account.last_reconciled_at
        raw_account, raw_positions, raw_orders, raw_fills, observed = _snapshot(gateway, account.last_reconciled_at)
        rest_activity_ids = {str(row.get("id") or "") for row in raw_fills if row.get("id")}
        removed_sse_duplicates = _remove_unmatched_sse_cash_duplicates(db, account, rest_activity_ids)
        if removed_sse_duplicates:
            # This is a durable repair of rows created by an older adapter
            # bug. Commit it separately so a later broker/accounting halt does
            # not restore duplicate cash evidence on the next restart.
            db.commit()
            account = active_paper_account(db, for_update=True)
            if account is None:
                raise StockPaperError("Stock paper account disappeared during SSE duplicate cleanup")
        prior_activity_ids = {
            row.broker_activity_id for row in db.query(StockPaperBrokerActivity.broker_activity_id)
            .filter_by(account_id=account.id).all()
        }
        snapshot, upgraded = _upgrade_legacy_snapshot(
            db, account, gateway, (raw_account, raw_positions, raw_orders, raw_fills, observed)
        )
        if upgraded:
            raw_account, raw_positions, raw_orders, raw_fills, observed = snapshot
        raw_fills = _with_stored_stream_labels(db, raw_fills)
        # Full history catches old order transitions. A client-owned
        # nonterminal order the history cannot fully answer for is looked up by
        # its immutable client id: the fail-closed evidence path. Looking up
        # every open order on every pass cost one broker request each inside
        # the account lock (2026-11-13: 11,752 lookups for 28 orders), nearly
        # all of them for exit legs the history had just returned.
        nonterminal = db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == account.id,
            StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
            StockPaperOrder.source != "broker_import",
        ).all()
        known_broker_ids = {str(row.get("id") or "") for row in raw_orders}
        history = _history_by_client_id(raw_orders)
        linked_leg_roles = _linked_leg_roles(db, account, nonterminal, known_broker_ids)
        unresolved_nonterminal: list[str] = []
        leg_hints: dict[str, str] = {}
        for order in nonterminal:
            if order.status == "reserved" and order.submission_attempted_at is None and not order.broker_order_id:
                # Local reservations cannot exist at the broker before dispatch.
                continue
            if _history_already_answers(order, history, linked_leg_roles):
                continue
            resolved = gateway.order_by_client_id(order.client_order_id)
            if resolved and (not order.leg_role or is_oco_exit_root(order)):
                # A bracket entry (or an OCO exit root) looked up by client id
                # carries its child legs; an uncertain submission recovers its
                # exits here.
                for leg in resolved.get("legs") or []:
                    leg_id = str(leg.get("id") or "") if isinstance(leg, dict) else ""
                    if not leg_id:
                        continue
                    leg_hints[leg_id] = str(resolved.get("id") or "")
                    if leg_id not in known_broker_ids:
                        raw_orders.append(leg)
                        known_broker_ids.add(leg_id)
            if resolved and str(resolved.get("id") or "") not in known_broker_ids:
                raw_orders.append(resolved)
                known_broker_ids.add(str(resolved.get("id") or ""))
            elif not resolved and (not order.broker_order_id or order.broker_order_id not in known_broker_ids):
                if _never_reached_broker(order, observed):
                    # The POST failed before Alpaca returned an id and Alpaca
                    # still has no order with this client id: it was never
                    # placed. Close it so it cannot halt the account forever;
                    # if it ever appears, the client-id import adopts it.
                    order.status, order.uncertain_submission = "rejected", False
                    order.reserved_cash = Decimal("0")
                    _event(db, account, ORDER_NEVER_ARRIVED, "rejected",
                           "Uncertain submission never reached the broker",
                           {"client_order_id": order.client_order_id, "order_id": order.id})
                    continue
                unresolved_nonterminal.append(order.client_order_id)
        values = _account_values(raw_account, observed)
        configured_id = (
            getattr(settings, "tradier_account_id", "")
            if active_paper_broker_name() == "tradier_sandbox"
            else getattr(settings, "paper_broker_account_id", "")
        )
        configured_id = str(configured_id or "").strip()
        if configured_id and values["broker_account_id"] != configured_id:
            raise StockPaperError("Paper broker account does not match the configured account binding")
        if values["broker_account_id"] != account.broker_account_id:
            raise StockPaperError("Broker account identifier changed; refusing to merge accounts")
        for key, value in values.items():
            setattr(account, key, value)
        _upsert_orders(db, account, raw_orders, leg_hints)
        enriched_activity_ids = _upsert_fills(db, account, raw_fills, observed)
        position_values = [_position_values(row, observed) for row in raw_positions]
        new_activities = [
            row for row in raw_fills
            if str(row.get("id") or "") not in prior_activity_ids
            or str(row.get("id") or "") in enriched_activity_ids
        ]
        is_v2 = account.activity_contract == alpaca_activity_v2.VERSION
        adapter_repair_resolved = False
        v2_replay_matched = False
        late_activity = None
        residual_resolved = _enriched_fill_resolves_residual(
            db,
            account,
            enriched_activity_ids,
            prior_cash,
            account.cash,
            prior_positions,
            position_values,
        )
        equation_error = None if residual_resolved else _equation_failure(
            new_activities,
            prior_cash,
            account.cash,
            prior_positions,
            position_values,
            previous_reconciled_at,
            enriched_activity_ids,
        )
        if is_v2:
            if len({row["symbol"] for row in position_values}) != len(position_values):
                raise StockPaperError("Duplicate broker positions require review")
            try:
                from app.services.paper_fee_debit import LISTED_KEY, hold_for_fee_debit, listed_lately, waits_for_fee_debit
                from app.services.stock_splits import baseline_with_accepted
                baseline = baseline_with_accepted(db, account)
                broker_shares = {row["symbol"]: row["quantity"] for row in position_values}
                previous = _previous_report(db, account)
                # How earlier matched checks found the broker had rounded each such order.
                settled = previous.get("settled_roundings") or {}
                report = _replay_with_cash_policy(
                    account, baseline, raw_fills, raw_orders, broker_shares, prior_activity_ids, settled)
                if report.get("position_differences"):
                    # Whether cash would match if only the share counts differed: then a
                    # person may accept a split (``stock_splits.accept_split``).
                    as_expected = broker_shares | {
                        symbol: Decimal(row["expected"]) for symbol, row in report["position_differences"].items()}
                    report["cash_matches_apart_from_shares"] = _replay_with_cash_policy(
                        account, baseline, raw_fills, raw_orders, as_expected, prior_activity_ids, settled)["status"] == "matched"
                # An order still open can take up half a cent, and a listed fee that
                # is not charged yet leaves a cent too many. Either would make this
                # choice a guess: it is recorded at the next check without one.
                precision = report["cash_precision_diagnostic"]
                fees_listed = listed_lately(previous, raw_fills, prior_activity_ids, observed)
                if fees_listed:
                    report[LISTED_KEY] = fees_listed
                if precision["status"] == "consistent" and not precision.get("unfinished_orders") and not fees_listed \
                        and not waits_for_fee_debit(db, account, observed):
                    settled = settled | precision.get("ambiguous_rounding", {})
                if settled:  # carried along by every check, also one that does not match
                    report["settled_roundings"] = settled
                report = hold_for_fee_debit(db, account, report, raw_fills, prior_activity_ids, observed)
                from app.services.paper_cost_sensitivity import evaluate
                report["modeled_cost_sensitivity"] = evaluate(
                    baseline, raw_fills,
                    {row["symbol"]: row["quantity"] for row in position_values},
                    currency=account.currency,
                )
                cleanup_was_recorded = bool(
                    removed_sse_duplicates
                    or db.query(StockPaperLedgerEvent).filter_by(
                        account_id=account.id,
                        event_type="sse_duplicate_cleanup",
                        status="recorded",
                    ).first()
                )
                adapter_repair_resolved = bool(
                    cleanup_was_recorded and report.get("status") == "matched"
                )
                # Exact means no rounding: cent-level residuals that the
                # explicit cent policy rounds to "matched" keep their dedicated
                # review flow. A residual the cent diagnostic explains under
                # the account's own policy (cash_rounding_explained) is the
                # broker's per-order settlement rounding, not a discrepancy,
                # so it clears a residual halt like an exact replay does.
                try:
                    exact_cash = (
                        Decimal(str(report.get("unrounded_cash_residual", report.get("cash_residual")))) == 0
                        and Decimal(str(report.get("cash_rounding_adjustment") or "0")) == 0
                    )
                except (InvalidOperation, ValueError, TypeError):
                    exact_cash = False
                # A remainder that only an unfinished order's rounding explains
                # keeps trading going but never clears an existing halt.
                guessed = Decimal(str(report["cash_precision_diagnostic"].get("unfinished_rounding") or "0"))
                rounding_explained = report.get("cash_rounding_explained") is True and guessed == 0
                v2_replay_matched = bool(
                    report.get("status") == "matched"
                    and report.get("cash_equation_matches") is True
                    and report.get("inventory_equation_matches") is True
                    and (exact_cash or rounding_explained)
                )
            except ValueError as exc:
                if str(exc) == alpaca_activity_v2.MISSING_ACTIVITY_REASON:
                    # No id: every stored activity must be back before the halt can clear.
                    raise BrokerEvidenceChanged(str(exc), activity_id=None) from exc
                raise StockPaperError(str(exc)) from exc
            _event(db, account, "activity_reconciliation", report["status"],
                   "Observed-baseline reconciliation is not cost or trading qualification", report)
            if report["status"] != "matched":
                late_activity = _late_activity_explanation(
                    baseline, raw_fills, raw_orders, account.cash,
                    {row["symbol"]: row["quantity"] for row in position_values},
                    prior_activity_ids, observed, currency=account.currency, broker=account.broker, settled=settled,
                )
                if late_activity is not None:
                    report["late_activity"] = late_activity
                    _event(db, account, "activity_pending", "deferred",
                           "Broker-reported fills explain the gap exactly; waiting for their activities to post",
                           late_activity)
            equation_error = None if report["status"] == "matched" or late_activity is not None else "Broker cash or inventory does not reconcile to the frozen activity baseline"
        # A quantity delta backed by imported fills is explained, not drift.
        drift = _sync_positions(db, account, raw_positions, observed, detect_drift=False)
        outstanding = db.query(StockPaperOrder).filter(
            StockPaperOrder.account_id == account.id,
            StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
        ).all()
        external_outstanding = [row.broker_order_id for row in outstanding if row.source == "broker_import"]
        # Recorded with the accounting evidence only. A dividend is explained by its
        # own cash activity, and a split the broker applies shows as shares that do
        # not match, which halts above. A listed event alone is no discrepancy.
        actions = db.query(CorporateAction).filter(
            CorporateAction.action_type.in_(("forward_split", "reverse_split", "stock_dividend")),
            CorporateAction.ex_date >= _utc(account.last_reconciled_at or observed).date(),
            CorporateAction.ex_date <= _utc(observed).date(),
            CorporateAction.symbol.in_([str(row.get("symbol", "")).upper() for row in raw_positions]),
        ).count()
        automatic_review_candidate = bool(
            not is_v2
            and account.unexplained_residual
            and enriched_activity_ids
            and equation_error is None
            and not unresolved_nonterminal
            and not external_outstanding
            and not outstanding
            and not actions
            and not drift
            and all(
                str(row.get("activity_type") or "FILL").upper() == "FILL"
                and (row.get("transaction_time") or row.get("created_at"))
                for row in raw_fills
            )
            and all(fill.fee is not None and fill.cost_known for fill in db.query(StockPaperFill).filter_by(account_id=account.id).all())
        )
        account.last_reconciled_at = observed
        fills_complete = all(
            fill.fee is not None and fill.cost_known
            for fill in db.query(StockPaperFill).filter_by(account_id=account.id).all()
        )
        accounting_evidence_complete = bool(
            late_activity is None
            and not is_v2
            and prior_accounting_verified
            and fills_complete
            and equation_error is None
            and not unresolved_nonterminal
            and not external_outstanding
            and not actions
            and not drift
        )
        # Preserve a qualifying accounting proof only while fresh broker
        # evidence remains fully supported. Initial imports and ordinary
        # reconciliations stay non-qualifying until that proof exists.
        account.costs_known = accounting_evidence_complete
        account.accounting_verified = accounting_evidence_complete
        if any(str(row.get("activity_type") or "FILL").upper() == "FILL" and row.get("commission") is None for row in new_activities):
            _event(db, account, "accounting_residual", "costs_unknown",
                   "Reported fill commissions are incomplete; P/L remains unavailable",
                   {"activity_ids": [str(row.get("id")) for row in new_activities if row.get("commission") is None]})
        if equation_error:
            # A later identical snapshot cannot explain an already-observed
            # cash/inventory discrepancy. Persist that fact instead of letting
            # a second reconcile silently establish the discrepant value as a
            # new baseline.
            account.unexplained_residual = True
            _mark_accounting_review_required(db, account)
            _halt(account, equation_error)
            residual_payload = {"activity_ids": [str(row.get("id")) for row in new_activities]}
            activity_types = sorted({
                str(row.get("activity_type") or "FILL").upper()
                for row in new_activities
            })
            if activity_types:
                residual_payload["activity_types"] = activity_types
            fill_activities = [
                row for row in new_activities
                if str(row.get("activity_type") or "FILL").upper() == "FILL"
            ]
            if fill_activities:
                cash_delta_without_fee = Decimal("0")
                for row in fill_activities:
                    sign = Decimal("1") if str(row.get("side") or "").lower() == "buy" else Decimal("-1")
                    cash_delta_without_fee += -sign * _decimal(row.get("qty"), "fill quantity") * _decimal(row.get("price"), "fill price")
                residual_payload["cash_residual"] = str(account.cash - (prior_cash + cash_delta_without_fee))
            _event_once(db, account, "reconcile", "halted", equation_error, residual_payload)
        elif unresolved_nonterminal:
            _halt(account, "Nonterminal client order has no broker lookup result")
            _event(db, account, "reconcile", "halted", account.halt_reason, {"unresolved_client_order_ids": unresolved_nonterminal})
        elif external_outstanding:
            _halt(account, "Externally submitted nonterminal broker order requires manual review")
            _event(db, account, "reconcile", "halted", account.halt_reason,
                   {"external_broker_order_ids": external_outstanding, "outstanding_order_count": len(outstanding)})
        elif drift:
            _halt(account, "Broker position drift detected; reconciliation review is required")
            _event(db, account, "reconcile", "drift", account.halt_reason, {"symbols": drift})
        elif account.unexplained_residual:
            supported_cash_activity_ids = [
                str(row.get("id"))
                for row in raw_fills
                if str(row.get("activity_type") or "FILL").upper() in alpaca_activity_v2.CASH_TYPES
            ]
            legacy_cash_halt_resolved = (
                account.activity_contract == "legacy-v1"
                and (
                    (account.halt_reason or "").startswith("Unsupported broker cash/position activities require review:")
                    or account.halt_reason == ACCOUNTING_RESIDUAL_REVIEW_REASON
                )
                and bool(supported_cash_activity_ids)
            )
            if adapter_repair_resolved:
                account.unexplained_residual = False
                account.reconciliation_required = False
                account.status = "reconciled"
                account.halt_reason = None
                _event(
                    db,
                    account,
                    "accounting_residual_reclassified",
                    "resolved",
                    "Stale residual resolved after exact v2 replay following SSE duplicate cleanup",
                    {"removed_sse_duplicates": removed_sse_duplicates},
                )
            elif v2_replay_matched and account.halt_reason in {
                ACCOUNTING_RESIDUAL_REVIEW_REASON,
                "Broker cash or inventory does not reconcile to the frozen activity baseline",
            }:
                # The full activity journal now replays exactly from the frozen
                # baseline (cash and inventory) with every order accounted for:
                # the earlier mismatch was a transient view, e.g. a FEE activity
                # posted after the positions it belongs to (2026-10-31). The
                # owner chose to clear on an exact replay rather than keep the
                # account halted until manual review. Costs stay unverified;
                # this only lets paper trading continue.
                account.unexplained_residual = False
                account.reconciliation_required = False
                account.status = "reconciled"
                account.halt_reason = None
                if rounding_explained:
                    how = "the broker's per-order cent rounding (cash_rounding_explained)"
                    resolution = ("Residual resolved: the v2 activity replay from the frozen baseline matches "
                                  "once the broker's per-order cent rounding is applied; all-in costs remain unverified.")
                    message = "Residual resolved by the v2 activity replay with the broker's per-order cent rounding explained"
                else:
                    how = "an exact v2 activity replay"
                    resolution = ("Residual resolved by an exact v2 activity replay from the frozen baseline "
                                  "(late broker activity); all-in costs remain unverified.")
                    message = "Stale residual resolved by an exact v2 activity replay from the frozen baseline"
                # The review flag was raised by this same residual. Broker
                # evidence has now replayed it (exactly, or up to the broker's
                # own cent settlement), so it no longer needs a human; without
                # this, an otherwise-explained pause (for example the monitor's
                # broker/reconciliation breach) stayed operator-only until
                # someone pressed Resume.
                review_cleared = False
                recovery_state = _recovery_row_without_waiting(db)
                if recovery_state is RECOVERY_ROW_BUSY:
                    # Never wait for the recovery row while holding the account.
                    # The review flag stays up for an operator: failing closed.
                    recovery_state = None
                    _event(db, account, "reconcile", "review_flag_left",
                           "Residual resolved, but the recovery state was held by another process; the accounting "
                           "review flag was left for an operator")
                if recovery_state is not None and recovery_state.accounting_review_required:
                    recovery_state.accounting_review_required = False
                    recovery_state.accounting_reviewed_at = datetime.now(UTC)
                    recovery_state.accounting_reviewed_by = "stock_reconciler"
                    recovery_state.accounting_review_reason = resolution
                    recovery_state.updated_by = "stock_reconciler"
                    review_cleared = True
                _event(
                    db,
                    account,
                    "accounting_residual_reclassified",
                    "resolved",
                    message,
                    {"activity_count": len(raw_fills), "accounting_review_cleared": review_cleared,
                     "resolved_by": how,
                     "cash_rounding_adjustment": str(report.get("cash_rounding_adjustment") or "0")},
                )
            elif legacy_cash_halt_resolved:
                # Older deployments halted on supported cash activity because
                # the legacy equation only understood fills. The exact cash
                # equation above is the proof for this narrow reclassification;
                # it does not verify costs or enable paper execution.
                account.unexplained_residual = False
                account.reconciliation_required = False
                account.status = "reconciled"
                account.halt_reason = None
                _event(
                    db,
                    account,
                    "accounting_residual_reclassified",
                    "resolved",
                    "Legacy cash-activity halt resolved by exact broker cash reconciliation",
                    {"activity_ids": supported_cash_activity_ids},
                )
            else:
                _halt(account, ACCOUNTING_RESIDUAL_REVIEW_REASON)
                _mark_accounting_review_required(db, account)
                prior_halt = db.query(StockPaperLedgerEvent).filter_by(
                    account_id=account.id,
                    event_type="reconcile",
                    status="halted",
                ).first()
                if new_activities or prior_halt is None:
                    _event_once(
                        db,
                        account,
                        "reconcile",
                        "halted",
                        ACCOUNTING_RESIDUAL_REVIEW_REASON,
                    )
        else:
            watchdog_halt = (
                account.status == "halted"
                and (account.halt_reason or "").startswith("Independent watchdog:")
            )
            transient_provider_halt = (
                account.status == "halted"
                and (
                    account.halt_reason == PROVIDER_UNAVAILABLE_REASON
                    # Every order is accounted for in this snapshot, so an
                    # uncertain-order halt has been answered.
                    or account.halt_reason in UNCERTAIN_ORDER_HALT_REASONS
                )
            )
            if _changed_evidence_answered(db, account, prior_activity_ids,
                                          {str(row.get("id") or "") for row in raw_fills}):
                transient_provider_halt = True  # answered by the same proof: a fully matched snapshot
            account.reconciliation_required = False
            # Clearing either halt reads and may write the recovery row, which
            # a pause or resume in flight holds while it waits for this account.
            # Reconciliation never waits for it (_recovery_row_without_waiting):
            # when it is busy the halt stays and the next reconciliation decides.
            recovery_state = None
            if watchdog_halt or transient_provider_halt:
                recovery_state = _recovery_row_without_waiting(db)
            recovery_busy = recovery_state is RECOVERY_ROW_BUSY
            if recovery_busy:
                watchdog_halt = transient_provider_halt = False
                _event(db, account, "reconcile", "recovery_deferred", RECOVERY_ROW_DEFERRED_REASON)
            # A fully matched Alpaca activity snapshot is sufficient to clear
            # only the exact transient-provider halt. Accounting, cost, and
            # recovery gates remain independent and continue to fail closed.
            if account.status != "halted" or watchdog_halt or transient_provider_halt:
                account.status, account.halt_reason = "reconciled", None
            restored = False
            if watchdog_halt:
                from app.services.stock_recovery import restore_after_transient_heartbeat_pause

                restored = restore_after_transient_heartbeat_pause(db, account)
            if (watchdog_halt or transient_provider_halt) and not restored:
                if recovery_state and recovery_state.status in {"cooldown", "paused"}:
                    recovery_state.status = "revalidation_required"
                    recovery_state.updated_by = "stock_reconciler"
                    recovery_state.pause_reason = (
                        "Transient broker halt cleared by fresh broker reconciliation; "
                        "complete accounting and operator revalidation remain required"
                    )
                _event(
                    db,
                    account,
                    "provider_reconciliation",
                    "revalidation_required",
                    "Transient provider halt cleared by fresh broker reconciliation; accounting gates remain active",
                )
            _event(db, account, "reconcile", "reconciled", UNKNOWN_COSTS_REASON)
        if account.status == "reconciled":
            _close_changed_evidence_alert(db)
        _record_snapshot(db, account, observed)
        db.commit()
        recovery_state = db.get(StockPaperRecoveryState, 1)
        if (
            account.unexplained_residual
            or automatic_review_candidate
            or (
                recovery_state is not None
                and recovery_state.accounting_reviewed_by == "stock_recovery_automation"
            )
        ):
            from app.services.stock_recovery import attempt_automatic_stock_recovery
            automatic_recovery = attempt_automatic_stock_recovery(
                db,
                candidate=automatic_review_candidate,
                evidence={
                    "enriched_activity_ids": sorted(enriched_activity_ids),
                    "observed_at": observed.isoformat(),
                },
            )
    except (StockPaperError, StockPaperUnavailable) as exc:
        db.rollback()
        account = active_paper_account(db, for_update=True)
        if account is None:
            raise StockPaperError("Stock paper account is not initialized")
        reason, changed = str(exc), isinstance(exc, BrokerEvidenceChanged)
        payload = {"broker_activity_id": exc.activity_id} if changed else None
        if account.broker == LEGACY_BROKER and _broker_busy(exc):
            # Busy, down or not an answer says no more about the account than a
            # timeout does, so it is the same halt and the same clean
            # reconciliation ends it.
            reason, payload = PROVIDER_UNAVAILABLE_REASON, {"http_status": exc.status_code, "error": str(exc)}
        _halt(account, reason)
        _event(db, account, "reconcile", "unavailable", reason, payload)
        db.commit()
        if changed:
            try:
                _alert_changed_evidence(db, account)
            except Exception as alert_error:  # the halt is committed; an alert must not undo or hide it
                db.rollback()
                logger.warning("account halt alert unavailable: %s", alert_error.__class__.__name__)
    result = stock_paper_status(db)
    if automatic_recovery is not None:
        # Keep the service response intact; callers depend on parity with the
        # direct automatic-recovery entry point.
        result["automatic_recovery"] = automatic_recovery
    return result


def halt_stock_paper_account(db: Session, reason: str) -> dict:
    """The operator's Halt: a recovery pause that stays until an operator resumes it.

    It used to mark the account row only.  Reconciliation owns that status and
    clears halts it can explain, so a Halt pressed during a system pause was
    lifted with it, and any broker fault replaced its reason.  The pause is
    entered first: its lock order is the recovery row, then the account.
    """
    from app.services.stock_recovery import enter_operator_pause

    reason = reason.strip()
    if not reason:
        raise StockPaperError("A non-empty halt reason is required")
    if active_paper_account(db) is None:
        raise StockPaperError("Stock paper account is not initialized")
    enter_operator_pause(db, reason=reason, actor=str(db.info.get("stock_paper_actor", "operator")),
                         context={"stops_kept": True})  # missing stop-losses are still put back (stock_exit_rearm)
    _event(db, active_paper_account(db, for_update=True), "manual_halt", "halted", reason)
    db.commit()
    return stock_paper_status(db)


def resume_stock_paper_account(db: Session, *, reason: str) -> dict:
    from app.services.stock_recovery import resume_stock_paper_after_revalidation
    return resume_stock_paper_after_revalidation(
        db,
        actor=str(db.info.get("stock_paper_actor", "operator")),
        reason=reason,
    )


def _refuse_closed_forward_experiment(db: Session, strategy_id: int) -> None:
    """No buy is bound to a row whose frozen forward experiment is closed.

    Read from the close audit row on every reservation and again at dispatch
    (``forward_experiments.entry_block_for``), so the refusal does not depend
    on the row's status or parameters and a failed read refuses the buy.
    """
    from app.services.forward_experiments import entry_block_for

    reason = entry_block_for(db, strategy_id)
    if reason is not None:
        raise StockPaperError(reason[:1].upper() + reason[1:])


def _validate_signal_buy(db: Session, account: StockPaperAccount, symbol: str, signal_id: int | None,
                         quantity: Decimal, reference_price: Decimal, rules: dict, now: datetime) -> tuple[StrategySignal, StockPaperStrategyEvidence]:
    if signal_id is None:
        raise StockPaperError("Buy requires a persisted stock-paper signal_id")
    signal = db.query(StrategySignal).filter_by(id=signal_id).with_for_update().one_or_none()
    if not signal or signal.symbol != symbol or signal.action != "BUY":
        raise StockPaperError("Signal is missing or does not match a BUY for this symbol")
    if not signal.strategy_id or not signal.signal_time or _utc(signal.signal_time) < now - timedelta(minutes=5):
        raise StockPaperError("Signal is stale or has no bound strategy")
    strategy = db.get(Strategy, signal.strategy_id)
    if not strategy or not strategy.is_active or strategy.current_status != "paper_trading_active":
        raise StockPaperError("Signal strategy is not active for paper trading")
    _refuse_closed_forward_experiment(db, strategy.id)
    evidence = db.query(StockPaperStrategyEvidence).filter_by(strategy_id=strategy.id, status="approved").one_or_none()
    if not evidence or _utc(evidence.expires_at) < now:
        raise StockPaperError("Validated non-legacy strategy performance evidence is required for a buy")
    positions = db.query(StockPaperPosition).filter_by(account_id=account.id).all()
    strategy_counts = _strategy_owned_position_counts(db, account, positions)
    pending = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES)
    ).all()
    # A dispatch recheck sees this same reservation as pending; risk evaluates
    # pre-trade state, so exclude the signal-bound order itself.
    pending = [row for row in pending if row.signal_id != signal_id]
    target_book = _book_symbols_or_empty(db)
    exposure = {row.symbol: float((row.market_value or Decimal("0")) / account.equity) for row in positions if account.equity > 0}
    # Only a waiting buy opens a position.  A sell, the resting stop and target
    # of a held lot included, closes one that is already counted above.
    entries = [row for row in pending if row.side == "buy"]
    for row in entries:
        if row.strategy_id:
            strategy_counts[str(row.strategy_id)] = strategy_counts.get(str(row.strategy_id), 0) + 1
    daily_drawdown = float(max(Decimal("0"), (account.last_equity or account.equity) - account.equity) / (account.last_equity or account.equity))
    approved, reason = approve_trade(
        {"symbol": symbol, "strategy": str(strategy.id), "action": signal.action, "confidence": float(signal.confidence or 0)},
        # The slow book's positions and orders are outside the slot system
        # (they still count toward the gross-exposure cap through ``exposure``).
        PortfolioState(daily_drawdown=daily_drawdown,
                       open_positions_count=sum(1 for row in positions if row.symbol not in target_book)
                       + sum(1 for row in entries if row.source != TARGET_WEIGHT_SOURCE),
                       open_positions_by_symbol=exposure, open_positions_by_strategy=strategy_counts,
                       total_equity=float(account.equity), kill_switch_enabled=bool(rules.get("kill_switch_enabled"))),
        StrategyState(status=strategy.current_status, drawdown=float(evidence.verified_drawdown),
                      consecutive_losses=evidence.consecutive_losses),
        rules,
    )
    if not approved:
        raise StockPaperError(f"Deterministic signal risk policy blocked buy: {reason}")
    if account.equity <= 0 or (quantity * reference_price / account.equity) > Decimal(str(rules["max_risk_per_trade"])):
        raise StockPaperError("Risk-per-trade limit exceeded")
    return signal, evidence


def _validate_probe_buy(db: Session, account: StockPaperAccount, symbol: str, quantity: Decimal,
                        reference_price: Decimal, *, order_id: int | None = None) -> None:
    """A cost probe (cost_probes.py): enabled, a rotation symbol, whole shares within the size cap, a flat symbol."""
    from app.services.cost_probes import probe_symbols

    if int(settings.cost_probe_per_week) <= 0:
        raise StockPaperError("Cost probes are disabled")
    if symbol not in probe_symbols():
        raise StockPaperError("Cost probe symbol is not in the probe rotation")
    if quantity != quantity.to_integral_value() or quantity > Decimal(int(settings.cost_probe_quantity)):
        raise StockPaperError("Cost probe must be whole shares within the probe quantity")
    if quantity * reference_price > Decimal(str(settings.cost_probe_max_notional)):
        raise StockPaperError("Cost probe exceeds the probe notional cap")
    position = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol=symbol).one_or_none()
    if position is not None and position.quantity > 0:
        raise StockPaperError("Cost probe needs a symbol with no position")
    others = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.symbol == symbol,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    )
    if order_id is not None:
        others = others.filter(StockPaperOrder.id != order_id)
    if others.count():
        raise StockPaperError("Cost probe needs a symbol with no open order")


def _validate_target_weight_buy(db: Session, account: StockPaperAccount, symbol: str, strategy_id: int | None,
                                quantity: Decimal, reference_price: Decimal, rules: dict, *,
                                exclude_order_id: int | None = None,
                                exposure_changes: dict[str, Decimal] | None = None) -> Strategy:
    """Admit a target-weight rebalance BUY (``TARGET_WEIGHT_SOURCE`` only).

    The order must name an active sleeve row and one of the book's own
    symbols.  ``risk.approve_target_weight_order`` then applies the governed
    exemption from the 1%-per-BUY and 10%-per-symbol caps (only while the
    ``target_weight_risk_exemption`` governance action is in force) and keeps
    the kill switch, daily drawdown and the 100% gross-exposure cap, counting
    every pending buy reservation.  ``exposure_changes`` (value per symbol) is
    for ``target_weight_buy_refusals`` only, which asks before the sells fill.
    """
    from app.services.risk import TARGET_WEIGHT_TAG, approve_target_weight_order
    from app.services.target_weight_book import SLEEVE_ACTIVE, book_symbols, exemption_active, is_sleeve

    if strategy_id is None:
        raise StockPaperError("A target-weight order must name its sleeve")
    strategy = db.get(Strategy, strategy_id)
    if strategy is None or not strategy.is_active or not is_sleeve(strategy) \
            or strategy.current_status != SLEEVE_ACTIVE:
        raise StockPaperError("Target-weight order sleeve is not an active target-weight sleeve")
    if symbol not in book_symbols(db):
        raise StockPaperError("Target-weight orders trade only the book's own symbols")
    if account.equity <= 0:
        raise StockPaperError("Account equity is not positive")
    positions = db.query(StockPaperPosition).filter_by(account_id=account.id).all()
    exposure = {row.symbol: (row.market_value or Decimal("0")) for row in positions}
    for row in db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.side == "buy",
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).all():
        if exclude_order_id is not None and row.id == exclude_order_id:
            continue
        exposure[row.symbol] = exposure.get(row.symbol, Decimal("0")) + (row.reserved_cash or Decimal("0"))
    for changed, value in (exposure_changes or {}).items():
        exposure[changed] = max(Decimal("0"), exposure.get(changed, Decimal("0")) + value)
    daily_drawdown = float(max(Decimal("0"), (account.last_equity or account.equity) - account.equity)
                           / (account.last_equity or account.equity))
    approved, reason = approve_target_weight_order(
        {"symbol": symbol, "action": "BUY", "order_tag": TARGET_WEIGHT_TAG,
         "proposed_exposure": float(quantity * reference_price / account.equity)},
        PortfolioState(daily_drawdown=daily_drawdown,
                       open_positions_by_symbol={key: float(value / account.equity) for key, value in exposure.items()},
                       total_equity=float(account.equity), kill_switch_enabled=bool(rules.get("kill_switch_enabled"))),
        rules, exemption_active=exemption_active(db),
    )
    if not approved:
        raise StockPaperError(f"Target-weight risk policy blocked buy: {reason}")
    return strategy


def target_weight_buy_refusals(db: Session, account: StockPaperAccount, buys: list[dict], *,
                               sells: list[dict] = ()) -> dict[str, str]:
    """Why the ledger would refuse each of a rebalance's buys once its sells have filled (read only).

    Asked before the sells go out: a sale whose buy is then refused leaves the
    book in cash.  These are the checks ``reserve_stock_paper_order`` makes of
    a buy but not of a sell (a split of the bought symbol, its price, sleeve,
    daily drawdown, the governed caps, gross exposure); the launch checks, the
    account and the session stop both sides alike.  It only answers: the
    reservation and the dispatch still check every order themselves.
    ``buys`` and ``sells`` hold ``symbol``, ``quantity``, ``price`` and, for a
    buy, ``strategy_id``.
    """
    from app.services.stock_splits import buy_block

    now = datetime.now(UTC)
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    rules = DEFAULT_RISK_RULES | ((rule.value if rule else {}) or {})
    changes: dict[str, Decimal] = {}
    for sell in sells:
        position = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol=sell["symbol"]).one_or_none()
        if position is not None and position.quantity:
            sold = min(Decimal("1"), sell["quantity"] / position.quantity) * (position.market_value or Decimal("0"))
            changes[sell["symbol"]] = changes.get(sell["symbol"], Decimal("0")) - sold
    refusals: dict[str, str] = {}
    for buy in buys:
        symbol, price = buy["symbol"], broker_limit_price("buy", buy["price"])
        try:
            blocked = buy_block(db, account.id, symbol, now)
            if blocked:
                raise StockPaperError(blocked)
            _require_order_market_data(db, account, source=TARGET_WEIGHT_SOURCE, side="buy", symbol=symbol,
                                       price=price, signal_id=None, now=now, label="Stock paper order")
            _validate_target_weight_buy(db, account, symbol, buy["strategy_id"], buy["quantity"], price, rules,
                                        exposure_changes=changes)
        except StockPaperError as exc:
            refusals[symbol] = str(exc)
            continue
        changes[symbol] = changes.get(symbol, Decimal("0")) + buy["quantity"] * price
    return refusals


def _symbols_held_or_being_bought(db: Session, account_id: int) -> set[str]:
    """Every stock that takes up an open-position slot: shares held, or a buy that may still fill."""
    held = db.query(StockPaperPosition.symbol).filter(
        StockPaperPosition.account_id == account_id, StockPaperPosition.quantity > 0)
    buying = db.query(StockPaperOrder.symbol).filter(
        StockPaperOrder.account_id == account_id, StockPaperOrder.side == "buy",
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES))
    return {row.symbol for row in (*held.all(), *buying.all())}


def _book_symbols_or_empty(db: Session) -> set[str]:
    """The slow book's symbols; they sit outside the slot caps (empty when unreadable)."""
    try:
        from app.services.target_weight_book import book_symbols

        return set(book_symbols(db))
    except Exception as exc:  # never let a book read break the slot path
        logger.info("target-weight book symbols unavailable: %s", exc.__class__.__name__)
        return set()


def _lane_state(db: Session) -> dict:
    """The exploration lane's latest state (``exploration_universe``); empty when unreadable."""
    try:
        from app.services.exploration_universe import latest_state

        return latest_state(db)
    except Exception as exc:  # an unreadable lane state is a closed lane
        logger.info("exploration lane state unavailable: %s", exc.__class__.__name__)
        return {}


def _lane_book(db: Session, state: dict | None = None) -> set[str]:
    """Symbols whose positions use the exploration lane's slots instead of the core caps."""
    from app.services.exploration_universe import lane_book

    return lane_book(db, state=_lane_state(db) if state is None else state)


def _lane_entry_open(db: Session, symbol: str, now: datetime, state: dict | None = None) -> bool:
    """``symbol`` is a current exploration-lane candidate (setting on, admission not expired)."""
    from app.services.exploration_universe import lane_universe

    admitted, _exits = lane_universe(db, now, state=_lane_state(db) if state is None else state)
    return symbol in admitted


def _open_exploration_lots(db: Session, account: StockPaperAccount, *, exclude_order_id: int | None = None,
                           only_symbols: set[str] | None = None, exclude_symbols: set[str] | None = None) -> int:
    """Count (strategy, symbol) exploration lots that are held or being bought.

    ``only_symbols`` / ``exclude_symbols`` restrict the count to (or away from) a
    set of symbols: the exploration lane's lots have their own limit
    (``exploration_max_open``), apart from the core list's
    ``paper_exploration_max_positions``.

    Exploration buy fills open a lot. Every sell fill of the symbol closes it,
    whatever the sell's source: a sell attributed to the lot's strategy (an
    app-side exit, or a broker exit leg, which inherits the entry's strategy)
    reduces that strategy's lot first, and an unattributed sell (manual close,
    broker import) or any remainder reduces the symbol's exploration lots in
    opening order. A lot stays open until its whole quantity is sold, and when
    the symbol's net filled quantity returns to zero every lot of it closes.
    """
    exploration_orders = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id, StockPaperOrder.source == EXPLORATION_SOURCE
    ).all()
    if not exploration_orders:
        return 0
    open_lots: set[tuple[int | None, str]] = set()
    exploration_buy_ids = {row.id for row in exploration_orders if row.side == "buy"}
    symbols = {row.symbol for row in exploration_orders if row.side == "buy"}
    if exploration_buy_ids:
        from app.services.stock_splits import fills_in_todays_shares

        fills = fills_in_todays_shares(db, account.id, symbols)
        order_ids = {row.order_id for row in fills if row.order_id is not None}
        orders = {
            row.id: row for row in db.query(StockPaperOrder).filter(StockPaperOrder.id.in_(order_ids)).all()
        } if order_ids else {}
        by_symbol: dict[str, list[StockPaperFill]] = {}
        for fill in fills:
            by_symbol.setdefault(fill.symbol, []).append(fill)
        earliest = datetime.min.replace(tzinfo=UTC)
        for symbol, rows in by_symbol.items():
            rows.sort(key=lambda fill: (_utc(fill.filled_at) if fill.filled_at else earliest,
                                        0 if fill.side == "buy" else 1, fill.id or 0))
            # (owner strategy, is exploration) -> open quantity, in opening
            # order. Non-exploration holdings are tracked too so another
            # strategy's sell of its own shares never closes an exploration lot.
            lots: dict[tuple[int | None, bool], Decimal] = {}
            total = Decimal("0")
            for fill in rows:
                order = orders.get(fill.order_id)
                owner = order.strategy_id if order is not None else None
                if fill.side == "buy":
                    total += fill.quantity
                    key = (owner, fill.order_id in exploration_buy_ids)
                    lots[key] = lots.get(key, Decimal("0")) + fill.quantity
                    continue
                total -= fill.quantity
                remaining = fill.quantity
                own = [key for key in lots if owner is not None and key[0] == owner]
                for key in [*own, *(key for key in lots if key not in own)]:
                    if remaining <= 0:
                        break
                    take = min(lots[key], remaining)
                    lots[key] -= take
                    remaining -= take
                lots = {key: quantity for key, quantity in lots.items() if quantity > 0}
                if total <= 0:
                    lots = {}
            open_lots |= {(key[0], symbol) for key in lots if key[1]}
    open_lots |= {
        (row.strategy_id, row.symbol) for row in exploration_orders
        if row.side == "buy" and row.status in NONTERMINAL_ORDER_STATUSES and row.id != exclude_order_id
    }
    if only_symbols is not None:
        open_lots = {lot for lot in open_lots if lot[1] in only_symbols}
    if exclude_symbols:
        open_lots = {lot for lot in open_lots if lot[1] not in exclude_symbols}
    return len(open_lots)


def _exploration_lift(signal: StrategySignal) -> Decimal:
    """The size multiplier recorded on the signal by the exploration budget, clamped to [1, exploration_lift_max]."""
    record = (signal.features or {}).get("exploration") if isinstance(signal.features, dict) else None
    try:
        multiplier = Decimal(str((record or {}).get("multiplier") or 1))
    except (InvalidOperation, TypeError, ValueError):
        multiplier = Decimal("1")
    if not multiplier.is_finite():
        multiplier = Decimal("1")
    return min(max(multiplier, Decimal("1")), Decimal(str(settings.exploration_lift_max)))


def _whole_share_learning_lot(equity: Decimal, quantity: Decimal, reference_price: Decimal, budget: Decimal) -> bool:
    """Whether an over-budget learning lot is the one whole share the cycle rounds a sub-share size up to.

    Bracket exits need whole shares, so the cycle buys one share when the
    sized quantity is at least ``paper_min_share_round_up`` of a share, or
    when the share costs at most ``paper_min_one_share_equity_fraction`` of
    equity.  The budget check used to know neither rule: with a 1% lot, a
    share priced between 1% and 1.5% of equity was rounded up by the cycle
    and refused here on every cycle.
    """
    if quantity != Decimal("1") or reference_price <= 0 or equity <= 0:
        return False
    one_share_cap = equity * Decimal(str(settings.paper_min_one_share_equity_fraction))
    round_up = Decimal(str(settings.paper_min_share_round_up))
    return bool(reference_price <= one_share_cap or (round_up > 0 and budget / reference_price >= round_up))


def _validate_exploration_buy(db: Session, account: StockPaperAccount, symbol: str, signal_id: int | None,
                              quantity: Decimal, reference_price: Decimal, rules: dict,
                              now: datetime, *, dispatching_order_id: int | None = None) -> StrategySignal:
    """Admit a small learning buy from a candidate or research strategy.

    Exploration replaces only the approved-evidence requirement of
    ``_validate_signal_buy`` with a tighter size and lot budget. Market,
    reconciliation, launch, kill-switch, cash and exposure gates in
    ``reserve_stock_paper_order`` still apply, and exploration orders carry no
    evidence id, so they can never count toward promotion.
    """
    if not settings.paper_exploration_enabled:
        raise StockPaperError("Paper exploration is disabled")
    if signal_id is None:
        raise StockPaperError("Exploration buy requires a persisted stock-paper signal_id")
    signal = db.query(StrategySignal).filter_by(id=signal_id).with_for_update().one_or_none()
    if not signal or signal.symbol != symbol or signal.action != "BUY":
        raise StockPaperError("Signal is missing or does not match a BUY for this symbol")
    if not signal.strategy_id or not signal.signal_time or _utc(signal.signal_time) < now - timedelta(minutes=5):
        raise StockPaperError("Signal is stale or has no bound strategy")
    strategy = db.get(Strategy, signal.strategy_id)
    lane_state = _lane_state(db)
    # The exploration lane (exploration_universe.py): any active strategy may
    # take a learning-sized lot on a lane candidate; elsewhere only candidate
    # and research strategies explore.
    lane = _lane_entry_open(db, symbol, now, lane_state)
    allowed = EXPLORATION_STRATEGY_STATUSES | ({"paper_trading_active"} if lane else set())
    if not strategy or not strategy.is_active or strategy.current_status not in allowed:
        raise StockPaperError("Only active candidate or research strategies may explore")
    _refuse_closed_forward_experiment(db, strategy.id)
    confidence = float(signal.confidence or 0)
    if not math.isfinite(confidence) or confidence < float(rules["min_confidence"]):
        raise StockPaperError("Exploration signal confidence is below the minimum threshold")
    budget = account.equity * Decimal(str(settings.paper_exploration_risk_fraction))
    # The exploration budget may lift a learning lot (exploration_budget.py);
    # the ledger admits the lift only when the signal carries that record,
    # and never beyond the configured maximum.
    budget *= _exploration_lift(signal)
    if account.equity <= 0 or (quantity * reference_price > budget * Decimal("1.0001")
                               and not _whole_share_learning_lot(account.equity, quantity, reference_price, budget)):
        raise StockPaperError("Exploration order exceeds the per-trade exploration budget")
    book = _lane_book(db, lane_state)
    if symbol in book:
        if _open_exploration_lots(db, account, exclude_order_id=dispatching_order_id,
                                  only_symbols=book) >= settings.exploration_max_open:
            raise StockPaperError("Exploration lane slots are full")
    elif _open_exploration_lots(db, account, exclude_order_id=dispatching_order_id,
                                exclude_symbols=book) >= settings.paper_exploration_max_positions:
        raise StockPaperError("Exploration lot limit reached")
    return signal


ACTIVE_SIGNAL_STATUSES = frozenset({"paper_trading_active"})
# ``shadow`` rows (reports/slow-book-20261107.md) record every signal but never
# enter.  Until 2026-11-11 this set left them out, so each shadow strategy
# failed signal resolution with "Unknown strategy" on every cycle: no signal
# was recorded, and IBS's frozen forward experiment, scored from shadow
# signals, collected nothing.  Research signals can never create an order.
RESEARCH_SIGNAL_STATUSES = frozenset({"research", "paper_trading_candidate", "shadow"})


def _no_signal_strategy(slug: str, rows: list) -> StockPaperError:
    """Why no row of this type may signal: one that is retired or in shadow is not "unknown"."""
    found = next((row for row in rows if row.strategy_type == slug), None)
    if found is None:
        return StockPaperError(f"Unknown strategy: {slug}")
    return StockPaperError(f"{found.name} makes no signals to trade on: it is {found.current_status.replace('_', ' ')}")


def _resolve_signal_strategy(db: Session, strategy_slug: str, allowed_statuses) -> Strategy:
    """Bind a signal to the oldest active strategy row of this type and scope."""
    # Strategy type is the public registry key.  A historical database can
    # contain more than one row for a type, so choose the oldest currently
    # paper-approved row deterministically instead of binding the signal to a
    # stale historical strategy.
    strategy = (
        db.query(Strategy)
        .filter_by(
            strategy_type=strategy_slug,
            is_active=True,
        )
        .filter(Strategy.current_status.in_(sorted(allowed_statuses)))
        .order_by(Strategy.id)
        .first()
    )
    if not strategy:
        raise _no_signal_strategy(strategy_slug, db.query(Strategy).filter_by(
            strategy_type=strategy_slug, is_active=True).order_by(Strategy.id).limit(1).all())
    return strategy


def _resolve_signal_strategies(db: Session, wanted: list[tuple[str, Any]]) -> list[Any]:
    """``_resolve_signal_strategy`` for several ``(slug, allowed statuses)`` pairs in one query.

    Returns the row, or the ``StockPaperError`` that call raises, in order.
    """
    rows = (
        db.query(Strategy)
        .filter(Strategy.strategy_type.in_(sorted({slug for slug, _ in wanted})), Strategy.is_active.is_(True))
        .order_by(Strategy.id)
        .all()
    ) if wanted else []
    return [
        next((row for row in rows if row.strategy_type == slug and row.current_status in allowed), None)
        or _no_signal_strategy(slug, rows)
        for slug, allowed in wanted
    ]


def _load_signal_inputs(db: Session, symbol: str) -> tuple[Any, str, dict]:
    """Load the trusted daily frame and execution observation for one symbol.

    A minute missing earlier in the session is reported in the observation
    (``session_gap``), not raised: one gap silenced every strategy on the
    symbol for the rest of the day, daily-bar rules included. A strategy that
    needs every minute is refused with ``refuse_session_gap``.
    """
    try:
        prices, source = trusted_history(db, symbol, require_active=False)
        observation = trusted_intraday_observation(db, symbol, allow_session_gaps=True)
    except UntrustedMarketData as exc:
        raise StockPaperError(str(exc)) from exc
    return prices, source, observation


def _load_signal_inputs_many(db: Session, symbols: list[str], frames: dict | None = None) -> dict[str, Any]:
    """``_load_signal_inputs`` for many symbols in shared reads: its result, or the error it raises, by symbol."""
    out: dict[str, Any] = {}
    for symbol, loaded in trusted_signal_inputs(
            db, symbols, frames=frames, allow_session_gaps=True).items():
        if isinstance(loaded, UntrustedMarketData):
            error = StockPaperError(str(loaded))
            error.__cause__ = loaded
            loaded = error
        out[symbol] = loaded
    return out


def refuse_session_gap(observation: dict) -> None:
    """Raise when the session has a gap; for strategies that need every minute (``needs_every_minute``)."""
    gap = observation.get("session_gap") if isinstance(observation, dict) else None
    if gap:
        raise StockPaperError(f"{gap}; paper decisions are blocked.")


def _spy_frame_for_readings(db: Session):
    """SPY's trusted daily frame for the gate readings; None when unavailable (the reading says so)."""
    try:
        return trusted_history(db, "SPY", require_active=False)[0]
    except Exception as exc:  # a reading only
        logger.info("gate readings: SPY history unavailable: %s", exc.__class__.__name__)
        return None


def _signal_feed(source: str, observation: dict, now: datetime) -> dict:
    from app.services.feed_hygiene import signal_feed

    return signal_feed(source, observation, now=now)


def _build_stock_paper_signal(strategy: Strategy, symbol: str, generated: Any, source: str,
                              observation: dict, research_only: bool, now: datetime) -> StrategySignal:
    observation_payload = {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in observation.items()
    }
    return StrategySignal(strategy_id=strategy.id, symbol=symbol, signal_time=now, action=generated.action,
        probability_up=Decimal(str(generated.probability_up)), probability_down=Decimal(str(generated.probability_down)),
        confidence=Decimal(str(generated.confidence)), reason=generated.reason,
        features={
            **generated.features,
            "source": source,
            "execution_observation": observation_payload,
            # Which tape each input came from: consolidated daily bars for the
            # rule, the execution feed's minute close for the decision price.
            "feed": _signal_feed(source, observation, now),
            "stock_paper": True,
            "research_only": research_only,
        })


def _signal_generated_event(db: Session, signal: StrategySignal) -> dict:
    """Column values of the ledger event recorded for a generated signal."""
    info = getattr(db, "info", None)
    actor = str(info.get("stock_paper_actor", "system")) if isinstance(info, dict) else "system"
    return {"account_id": None, "event_type": "signal", "status": "generated", "reason": None, "actor": actor,
            "payload": {"signal_id": signal.id, "symbol": signal.symbol, "strategy_id": signal.strategy_id}}


def _record_signal_generated(db: Session, signal: StrategySignal) -> None:
    db.add(StockPaperLedgerEvent(**_signal_generated_event(db, signal)))


def _stock_paper_signal_result(signal: StrategySignal, strategy_slug: str, observation: dict,
                               research_only: bool) -> dict:
    result = {"mode": "paper", "action": "signal_generated", "signal_id": signal.id, "symbol": signal.symbol,
              "strategy": strategy_slug, "signal_action": signal.action, "confidence": str(signal.confidence),
              "reference_price": str(observation["close"]), "execution_created": False,
              "research_only": research_only}
    gated = (signal.features or {}).get("gated_action")
    if gated and signal.action == "HOLD":
        # A BUY the strategy's own gate (VIX, regime) turned into a HOLD: the
        # cycle records it as a withheld BUY so the gate's cost is measurable.
        result.update({"gated_action": gated, "gate_reason": signal.reason})
    timing = (signal.features or {}).get("entry_timing") or {}
    if timing.get("withheld_action") == "BUY" and not timing.get("in_window", True):
        result["entry_window_missed"] = True
    return result


def _create_stock_paper_signal(
    db: Session,
    symbol: str,
    strategy_slug: str,
    *,
    allowed_statuses: set[str],
    research_only: bool,
) -> dict:
    """Persist a real generated signal without creating a reservation or order.

    The scheduled cycle uses the batched equivalent in
    ``stock_paper_signal_batch``; both share the helpers above so the persisted
    row, features payload and event are identical.
    """
    symbol = symbol.strip().upper()
    strategy = _resolve_signal_strategy(db, strategy_slug, allowed_statuses)
    prices, source, observation = _load_signal_inputs(db, symbol)
    from app.services.strategy_execution_policy import needs_every_minute

    if needs_every_minute(strategy):
        refuse_session_gap(observation)
    generated = get_strategy(strategy_slug, strategy.parameters).generate_signal(symbol, prices)
    # The same gate readings the batched cycle records (forward_gate_readings.py).
    generated.features = {**(generated.features or {}), GATE_READINGS_KEY: gate_readings(prices, _spy_frame_for_readings(db))}
    now = datetime.now(UTC)
    signal = _build_stock_paper_signal(strategy, symbol, generated, source, observation, research_only, now)
    db.add(signal)
    db.flush()
    _record_signal_generated(db, signal)
    db.commit()
    return _stock_paper_signal_result(signal, strategy_slug, observation, research_only)


def create_stock_paper_signal(db: Session, symbol: str, strategy_slug: str) -> dict:
    """Persist an execution-eligible signal; reservation still requires evidence."""
    return _create_stock_paper_signal(
        db, symbol, strategy_slug,
        allowed_statuses=ACTIVE_SIGNAL_STATUSES,
        research_only=False,
    )


def create_stock_paper_research_signal(db: Session, symbol: str, strategy_slug: str) -> dict:
    """Persist a candidate/research observation that can never create an order."""
    return _create_stock_paper_signal(
        db, symbol, strategy_slug,
        allowed_statuses=RESEARCH_SIGNAL_STATUSES,
        research_only=True,
    )


def reserve_stock_paper_order(db: Session, *, symbol: str, side: str, quantity: Decimal, reference_price: Decimal,
                              idempotency_key: str, source: str, signal_id: int | None = None,
                              trial_id: str | None = None, exit_plan: dict | None = None,
                              replacing_exit_order_ids=(), strategy_id: int | None = None) -> StockPaperOrder:
    """Commit a serialized reservation before any broker POST.

    ``exit_plan`` (from :func:`build_exit_plan`) turns an autonomous whole-share
    entry into a GTC bracket/OTO order whose exits live at the broker.
    ``replacing_exit_order_ids`` lets an app-side sell reserve inventory that
    broker exit legs currently hold; dispatch still refuses to submit it until
    those legs are confirmed terminal, so the two can never both sell.
    ``strategy_id`` attributes a sell to the strategy that owns the lot it
    closes (a buy always takes its strategy from its signal). It is
    bookkeeping only and changes no sell-quantity or committed-sell check.
    """
    side, symbol = side.lower(), symbol.strip().upper()
    if isinstance(reference_price, Decimal) and reference_price.is_finite() and reference_price > 0:
        # Store the price the broker will accept, so the row, the reserved
        # cash and the submitted limit all agree (a retry rounds the same way).
        reference_price = broker_limit_price(side, reference_price)
    prefix = PROBE_CLIENT_PREFIX if source == PROBE_SOURCE else "sp-"
    client_order_id = prefix + hashlib.sha256(idempotency_key.encode()).hexdigest()[:45]

    def _existing_reservation() -> StockPaperOrder | None:
        existing = db.query(StockPaperOrder).filter_by(client_order_id=client_order_id).one_or_none()
        if existing and (existing.symbol, existing.side, existing.quantity, existing.limit_price) != (symbol, side, quantity, reference_price):
            raise StockPaperError("Idempotency key was already used for a different order")
        return existing

    existing = _existing_reservation()
    if existing:
        return existing
    now = datetime.now(UTC)
    # The launch checks and the kill switch stop new exposure. A sell here can
    # only reduce a holding (the inventory check below refuses anything more),
    # and holding it back adds risk: one unrelated alert kept three due exits
    # waiting 4 to 9 sessions in December 2026. A sell still needs a
    # reconciled account, an open session, a fresh price and the shares. An
    # operator pause halts the account, so it still stops every order.
    # A slow-book sell is no exit but half of a rebalance: sent while its buys
    # are refused, it leaves the book in cash. It is checked like a buy.
    exits_exposure = _sell_exits_exposure(side, source)
    launch_checked = not exits_exposure and (source in AUTONOMOUS_ORDER_SOURCES or source == PROBE_SOURCE)
    if launch_checked:
        # Scheduled execution is the autonomous path. It must satisfy the
        # same persisted qualification, recovery, notification, audit, feed,
        # and risk evidence used by the launch preflight before reserving an
        # order. Manual and recovery paths retain their separate contracts.
        #
        # Evaluate the gates before taking the account row lock. They read
        # minutes of evidence (feeds, monitoring, audit chain); under the lock
        # they held the account row through every signal pass, the broker
        # reconciliation queued behind it for up to ten minutes, and its stale
        # heartbeat made the watchdog re-pause recovery. Pauses and the kill
        # switch are re-read under the lock below.
        from app.services.stock_learning_cycle import (
            TRADABLE_RECOVERY_STATUSES,
            classify_launch_prerequisites,
            evaluate_launch_admission_prerequisites,
        )

        # A signal cycle reserves dozens of orders; evaluating every gate for
        # each took ~3 s per order and stretched one-minute cycles past three
        # minutes. Inside a cycle (``LAUNCH_GATES_CACHE_ENABLED``) one result
        # is reused briefly; pauses and the kill switch are re-read below.
        info = getattr(db, "info", None)
        caching = isinstance(info, dict) and info.get(LAUNCH_GATES_CACHE_ENABLED) is True
        cached = info.get(LAUNCH_GATES_CACHE) if caching else None
        if cached is not None and timedelta(0) <= now - cached[0] <= LAUNCH_GATES_REUSE:
            launch_gates = cached[1]
        else:
            launch_gates = evaluate_launch_admission_prerequisites(db, now=now)
            if caching:
                info[LAUNCH_GATES_CACHE] = (now, launch_gates)
        if not all(item.get("status") == "pass" for item in launch_gates.values()):
            _status, reason = classify_launch_prerequisites(launch_gates)
            raise StockPaperError(
                f"Scheduled paper execution blocked by launch admission: {reason}"
            )
    account = active_paper_account(db, for_update=True)
    # A concurrent reservation with the same key may have committed while the
    # gates ran; the row lock serializes from here on.
    existing = _existing_reservation()
    if existing:
        return existing
    if (
        not account
        or account.status != "reconciled"
        or account.reconciliation_required
        or account.unexplained_residual
    ):
        raise StockPaperError("Stock paper exposure is blocked until reconciled")
    if launch_checked:
        recovery = db.query(StockPaperRecoveryState).order_by(StockPaperRecoveryState.id).first()
        if recovery is not None and recovery.status not in TRADABLE_RECOVERY_STATUSES:
            raise StockPaperError(
                "Scheduled paper execution blocked by launch admission: "
                f"recovery is {recovery.status}"
            )
    if side not in {"buy", "sell"} or quantity <= 0 or reference_price <= 0:
        raise StockPaperError("Only positive long buy/sell paper orders are permitted")
    if side == "buy":
        from app.services.stock_splits import buy_block

        blocked = buy_block(db, account.id, symbol, now)
        if blocked:
            raise StockPaperError(blocked)
    target_weight = source == TARGET_WEIGHT_SOURCE
    if target_weight and (strategy_id is None or trial_id or signal_id is not None or exit_plan is not None):
        raise StockPaperError("A target-weight order names its sleeve and carries no signal, trial or exit legs")
    if strategy_id is not None:
        if side != "sell" and not target_weight:
            raise StockPaperError("A buy takes its strategy from its signal; explicit attribution is for sells")
        if db.get(Strategy, strategy_id) is None:
            raise StockPaperError("Sell attribution names an unknown strategy")
    approved_context = None
    if trial_id:
        # Resolve the approval before any reservation is committed.  The
        # account row lock serializes competing reservations for this account.
        provisional = StockPaperOrder(
            account_id=account.id if account else -1,
            symbol=symbol,
            side=side,
            quantity=quantity,
            limit_price=reference_price,
            trial_id=trial_id,
        )
        approved_context = _approved_trial_context(db, provisional, trial_id=trial_id)
        if approved_context is None:
            raise StockPaperError("Cycle-owned paper order requires an immutable approval")
        in_window, window_reason = _trial_entry_window(*approved_context, now)
        approval = approved_context[1]
        if side == "buy" and not in_window:
            raise StockPaperError(window_reason or "Paper run session is not active")
    if not account.source_timestamp or _utc(account.source_timestamp) < now - MAX_BROKER_SNAPSHOT_AGE:
        raise StockPaperError("Stock paper account snapshot is stale; reconcile before reserving")
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is None or not (bounds[0] <= now < bounds[1]):
        raise StockPaperError("Stock paper orders are blocked outside the regular market session")
    _require_order_market_data(db, account, source=source, side=side, symbol=symbol, price=reference_price,
                               signal_id=signal_id, now=now, label="Stock paper order")
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    rules = rule.value if rule else {}
    if not exits_exposure and bool(rules.get("kill_switch_enabled", False)):
        raise StockPaperError("Stock paper order blocked by kill switch")
    if side == "sell" and source in AUTONOMOUS_ORDER_SOURCES and rules.get("paper_only", True) is False:
        # The launch checks a sell skips also hold the paper-only rule.
        raise StockPaperError("Stock paper order blocked: the risk rule is not paper-only")
    if source not in ALLOWED_ORDER_SOURCES:
        raise StockPaperError("Stock paper order source is not an approved execution source")
    if exit_plan is not None:
        if side != "buy" or source not in AUTONOMOUS_ORDER_SOURCES or trial_id:
            raise StockPaperError("Broker-side exits attach only to scheduled or exploration entries")
        if exit_plan.get("order_class") not in ENTRY_EXIT_ORDER_CLASSES:
            raise StockPaperError("Unsupported broker-side exit order class")
        if quantity != quantity.to_integral_value():
            raise StockPaperError(
                "Broker-side bracket exits require a whole-share quantity; "
                "Alpaca rejects fractional bracket/OTO orders"
            )
        plan_stop, plan_take = exit_plan.get("stop_price"), exit_plan.get("take_profit_price")
        if plan_stop is None and plan_take is None:
            raise StockPaperError("Broker-side exit plan has no exit leg")
        if (plan_stop is not None and not Decimal("0") < plan_stop < reference_price) or (
            plan_take is not None and plan_take <= reference_price
        ):
            raise StockPaperError("Broker-side exit prices must bracket the entry price")
    signal = evidence = None
    if side == "buy" and target_weight:
        _validate_target_weight_buy(db, account, symbol, strategy_id, quantity, reference_price,
                                    DEFAULT_RISK_RULES | rules)
    elif side == "buy" and source == PROBE_SOURCE:
        _validate_probe_buy(db, account, symbol, quantity, reference_price)
    elif side == "buy" and source == EXPLORATION_SOURCE:
        signal = _validate_exploration_buy(db, account, symbol, signal_id, quantity, reference_price, DEFAULT_RISK_RULES | rules, now)
    elif side == "buy":
        signal, evidence = _validate_signal_buy(db, account, symbol, signal_id, quantity, reference_price, DEFAULT_RISK_RULES | rules, now)
    if side == "sell":
        position = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol=symbol).one_or_none()
        already_reserved = _committed_sell_quantity(
            db, account.id, symbol, exclude_ids=replacing_exit_order_ids,
        )
        if not position or quantity + already_reserved > position.quantity:
            raise StockPaperError("Sell would create a short position")
        reserved_cash = Decimal("0")
    else:
        reserved = db.scalar(select(func.coalesce(func.sum(StockPaperOrder.reserved_cash), 0)).where(
            StockPaperOrder.account_id == account.id, StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES)
        ))
        reserved_cash = quantity * reference_price
        if reserved_cash > account.cash - Decimal(str(reserved)):
            raise StockPaperError("Order would use unavailable cash or leverage")
        current = db.query(StockPaperPosition).filter_by(account_id=account.id, symbol=symbol).one_or_none()
        existing_notional = (current.market_value if current and current.market_value else Decimal("0"))
        pending_symbol_notional = db.scalar(select(func.coalesce(func.sum(StockPaperOrder.reserved_cash), 0)).where(
            StockPaperOrder.account_id == account.id, StockPaperOrder.symbol == symbol,
            StockPaperOrder.side == "buy", StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES)
        ))
        max_symbol_exposure = Decimal(str(rules.get("max_symbol_exposure", "0.10")))
        trial_symbol_cap = (
            Decimal(str(approval.exposure_limits["max_symbol_notional"]))
            if approved_context and "max_symbol_notional" in approval.exposure_limits
            else None
        )
        # A target-weight buy was checked against its symbol cap (or exempted
        # from it by governance) in ``_validate_target_weight_buy``.
        if not target_weight and (
            existing_notional + Decimal(str(pending_symbol_notional)) + reserved_cash
            > (trial_symbol_cap if trial_symbol_cap is not None else account.equity * max_symbol_exposure)
        ):
            raise StockPaperError("Order exceeds the configured symbol risk limit")
        if approved_context:
            limits = approved_caps(approved_context[1].exposure_limits)
            order_cap = Decimal(str(limits["max_order_notional"]))
            aggregate_cap = Decimal(str(limits["max_aggregate_notional"]))
            if reserved_cash > order_cap:
                raise StockPaperError("Order exceeds the approved per-order exposure cap")
            aggregate_pending = db.scalar(select(func.coalesce(func.sum(StockPaperOrder.reserved_cash), 0)).where(
                StockPaperOrder.account_id == account.id,
                StockPaperOrder.side == "buy",
                StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
                StockPaperOrder.trial_id == trial_id,
            ))
            if Decimal(str(aggregate_pending)) + reserved_cash > aggregate_cap:
                raise StockPaperError("Order exceeds the approved aggregate exposure cap")
        # The slow book's holdings sit outside the slot system: they never
        # count toward, or are blocked by, the open-position cap.
        target_book = _book_symbols_or_empty(db)
        held = _symbols_held_or_being_bought(db, account.id) - target_book
        # Exploration-lane positions (exploration_universe.py) have their own
        # slots and never count toward, or are blocked by, the core cap.
        book = _lane_book(db)
        if target_weight:
            pass
        elif symbol in book:
            if source != EXPLORATION_SOURCE:
                raise StockPaperError("Exploration-lane names take learning-sized exploration entries only")
            if symbol not in held and sum(1 for held_symbol in held if held_symbol in book) >= settings.exploration_max_open:
                raise StockPaperError("Exploration lane slots are full")
        elif symbol not in held and sum(1 for held_symbol in held if held_symbol not in book) >= int(
                rules.get("max_open_positions", 1)):
            raise StockPaperError("Order exceeds the configured open-position risk limit")
    order = StockPaperOrder(account_id=account.id, client_order_id=client_order_id, symbol=symbol, side=side, quantity=quantity,
        strategy_id=signal.strategy_id if signal else (strategy_id if side == "sell" or target_weight else None),
        signal_id=signal.id if signal else None,
        trial_id=trial_id,
        evidence_id=evidence.evidence_id if evidence else None,
        # A probe measures the cost of a marketable order; its decision price
        # stays in limit_price, which the cost calibration benchmarks against.
        order_type="market" if source == PROBE_SOURCE else "limit",
        time_in_force=EXIT_ENTRY_TIME_IN_FORCE if exit_plan else "day",
        limit_price=reference_price, reserved_cash=reserved_cash, status="reserved", source=source,
        order_class=exit_plan["order_class"] if exit_plan else "simple",
        stop_price=exit_plan.get("stop_price") if exit_plan else None,
        take_profit_price=exit_plan.get("take_profit_price") if exit_plan else None)
    db.add(order)
    _event(db, account, "order_reservation", "reserved", None, {"client_order_id": client_order_id})
    try:
        db.commit()  # durable reservation intentionally precedes any network submission
    except IntegrityError:
        db.rollback()
        existing = db.query(StockPaperOrder).filter_by(client_order_id=client_order_id).one_or_none()
        if existing and (existing.symbol, existing.side, existing.quantity, existing.limit_price) == (symbol, side, quantity, reference_price):
            return existing
        raise StockPaperError("Concurrent order reservation conflicted; no broker request was made")
    return order


def release_unsubmitted_reservation(db: Session, order_id: int, reason: str) -> StockPaperOrder:
    """Cancel a local reservation that never reached the broker."""
    account, order = _account_then_order(db, _order_account_id(db, order_id), order_id)
    if order.status != "reserved" or order.submission_attempted_at is not None or order.broker_order_id:
        raise StockPaperError("Only an unsubmitted local reservation can be released")
    order.status = "cancelled"
    order.reserved_cash = Decimal("0")
    _event(db, account, "order_reservation", "released", reason,
           {"client_order_id": order.client_order_id})
    db.commit()
    return order


def _resting_exit_ids(db: Session, account_id: int, symbol: str) -> set[int]:
    return {row.id for row in live_exit_orders(db, account_id, symbol)}


def _stop_makes_way(db: Session, exit_orders: list[StockPaperOrder], symbol: str, gateway: AlpacaPaperGateway | None) -> None:
    """Cancel the stop that holds the shares of a person's sale, and wait until the broker confirms it."""
    for check in range(STOP_CANCEL_CHECKS):
        if check:
            time.sleep(STOP_CANCEL_PAUSE_SECONDS)
        cancel = cancel_broker_exit_orders(db, exit_orders, gateway)
        if cancel["leg_filled"]:
            raise StockPaperError(f"The stop or target of {symbol} is already selling these shares; no second sale was sent")
        if cancel["clear"]:
            return
    raise StockPaperError(f"The broker has not confirmed yet that the stop of {symbol} is cancelled; nothing was sold. Try again in a minute")


def _dispatch_manual_exit(db: Session, order_id: int, exit_orders: list[StockPaperOrder], symbol: str,
                          gateway: AlpacaPaperGateway | None) -> StockPaperOrder:
    """Send a person's sale of shares that a stop protects.

    Every check has passed before the stop is touched, and all of them run
    again on the sale itself. If the sale is refused after all, its reservation
    is released: left in place, it would keep the stop from coming back.
    """
    try:
        _stop_makes_way(db, exit_orders, symbol, gateway)
        _event(db, active_paper_account(db), STOP_MADE_WAY, "complete", f"The stop of {symbol} made way for a person's sale",
               {"order_id": order_id, "stop_order_ids": [row.id for row in exit_orders]})
        db.commit()
        return dispatch_reserved_order(db, order_id, gateway, stop_is_gone=True)
    except StockPaperError as exc:
        release_refused_manual_exit(db, order_id, exc)
        raise


def release_refused_manual_exit(db: Session, order_id: int, refusal: StockPaperError) -> None:
    """Let go of a Close or Reduce that was refused, so that it can be pressed again at a new price."""
    db.rollback()
    order = db.get(StockPaperOrder, order_id, populate_existing=True)
    if order is not None and order.status == "reserved" and order.source in MANUAL_EXIT_SOURCES:
        release_unsubmitted_reservation(db, order_id, f"A person's sale was not sent: {refusal}")


def reserve_full_close(db: Session, symbol: str, idempotency_key: str) -> StockPaperOrder:
    account = active_paper_account(db)
    position = db.query(StockPaperPosition).filter_by(account_id=account.id if account else None, symbol=symbol.strip().upper()).one_or_none()
    if not position or position.quantity <= 0 or not position.current_price or position.current_price <= 0:
        raise StockPaperError("No reconciled long position with a current broker price is available to close")
    return reserve_stock_paper_order(db, symbol=position.symbol, side="sell", quantity=position.quantity,
                                     reference_price=position.current_price, idempotency_key=idempotency_key, source="manual_close",
                                     replacing_exit_order_ids=_resting_exit_ids(db, account.id, position.symbol))


def reserve_position_reduction(db: Session, symbol: str, reduce_pct: Decimal, idempotency_key: str) -> StockPaperOrder:
    if reduce_pct <= 0 or reduce_pct > 1:
        raise StockPaperError("Reduction percent must be greater than zero and at most one")
    account = active_paper_account(db)
    position = db.query(StockPaperPosition).filter_by(account_id=account.id if account else None, symbol=symbol.strip().upper()).one_or_none()
    if not position or position.quantity <= 0 or not position.current_price or position.current_price <= 0:
        raise StockPaperError("No reconciled long position with a current broker price is available to reduce")
    quantity = (position.quantity * reduce_pct).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
    if quantity <= 0:
        raise StockPaperError("Reduction quantity rounds to zero and is rejected")
    return reserve_stock_paper_order(db, symbol=position.symbol, side="sell", quantity=quantity,
                                     reference_price=position.current_price, idempotency_key=idempotency_key, source="manual_reduce",
                                     replacing_exit_order_ids=_resting_exit_ids(db, account.id, position.symbol))


def dispatch_reserved_order(db: Session, order_id: int, gateway: AlpacaPaperGateway | None = None,
                            *, stop_is_gone: bool = False) -> StockPaperOrder:
    """Exactly-once submission: exceptions become unknown + halt; never retry POST."""
    # The account first, as the emergency buttons lock them.  The other order
    # deadlocked with a Cancel, and PostgreSQL could drop the button's work.
    # Both are read after the wait, so an order cancelled or an account halted
    # meanwhile is seen here and not sent.
    account, order = _account_then_order(db, _order_account_id(db, order_id), order_id)
    if order.status != "reserved":
        return order
    recovery_flatten = order.source == "recovery_flatten" and order.side == "sell"
    # A recovery flatten sells position after position with the stops already
    # cancelled, so one sell without an answer must not keep the rest. The
    # unanswered order still counts as committed in the inventory check below:
    # its own shares cannot be sold twice.
    uncertain_order_only = recovery_flatten and account.halt_reason in UNCERTAIN_ORDER_HALT_REASONS
    if (
        (not recovery_flatten and account.status != "reconciled")
        or (account.reconciliation_required and not uncertain_order_only)
        or account.unexplained_residual
    ):
        raise StockPaperError("Reserved order cannot dispatch until stock paper account is reconciled")
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).populate_existing().first()
    if not _sell_exits_exposure(order.side, order.source) and bool(
            (rule.value if rule else {}).get("kill_switch_enabled", False)):
        raise StockPaperError("Reserved order blocked by kill switch")
    now = datetime.now(UTC)
    approved_context = _approved_trial_context(db, order)
    if approved_context:
        trial, approval = approved_context
        in_window, window_reason = _trial_entry_window(trial, approval, now)
        if order.side == "buy" and not in_window:
            if approval.pending_order_treatment == "cancel":
                order.status = "cancelled"
                order.reserved_cash = Decimal("0")
                db.commit()
                raise StockPaperError(window_reason or "Expired paper entry was cancelled")
            raise StockPaperError(window_reason or "Paper entry is outside the approved session")
        if (
            order.side == "sell"
            and not in_window
            # A longer trial sells each lot on its own plan, the last ones after its final session.
            and approval.duration_sessions == 1
            and approval.remaining_position_policy not in {"reduce", "flatten"}
        ):
            raise StockPaperError("Remaining-position policy does not authorize this sell")
    if not account.source_timestamp or _utc(account.source_timestamp) < now - MAX_BROKER_SNAPSHOT_AGE:
        raise StockPaperError("Reserved order blocked by stale broker account snapshot")
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is None or not (bounds[0] <= now < bounds[1]):
        raise StockPaperError("Reserved order blocked outside the regular market session")
    _require_order_market_data(db, account, source=order.source, side=order.side, symbol=order.symbol,
                               price=order.limit_price, signal_id=order.signal_id, now=now, label="Reserved order")
    if order.source in MANUAL_EXIT_SOURCES and not stop_is_gone:
        exit_orders = live_exit_orders(db, account.id, order.symbol)
        if exit_orders:
            return _dispatch_manual_exit(db, order.id, exit_orders, order.symbol, gateway)
    pending = db.query(StockPaperOrder).filter(
        StockPaperOrder.account_id == account.id,
        StockPaperOrder.id != order.id,
        StockPaperOrder.status.in_(NONTERMINAL_ORDER_STATUSES),
    ).all()
    position = db.query(StockPaperPosition).filter_by(
        account_id=account.id, symbol=order.symbol).populate_existing().one_or_none()
    if order.side == "sell":
        # Live broker exit legs count (once per OCO group): an app-side sell
        # cannot be submitted while a leg could still sell the same shares.
        reserved_quantity = _committed_sell_quantity(db, account.id, order.symbol, exclude_ids={order.id})
        if position is None or order.quantity + reserved_quantity > position.quantity:
            raise StockPaperError("Reserved sell exceeds current inventory or competing reservations")
    if order.side == "buy":
        notional = order.quantity * order.limit_price
        reserved_cash = sum((row.reserved_cash for row in pending if row.side == "buy"), Decimal("0"))
        if notional + reserved_cash > account.cash:
            raise StockPaperError("Reserved buy exceeds current cash; leverage is forbidden")
        symbol_reserved = sum((row.reserved_cash for row in pending if row.side == "buy" and row.symbol == order.symbol), Decimal("0"))
        limit = Decimal(str((DEFAULT_RISK_RULES | (rule.value if rule else {}))["max_symbol_exposure"]))
        if order.source == TARGET_WEIGHT_SOURCE:
            # Re-checked under the target-weight contract (governed exemption
            # from the symbol and per-BUY caps; the gross cap still applies).
            _validate_target_weight_buy(db, account, order.symbol, order.strategy_id, order.quantity,
                                        order.limit_price, DEFAULT_RISK_RULES | (rule.value if rule else {}),
                                        exclude_order_id=order.id)
        elif (position.market_value if position else Decimal("0")) + symbol_reserved + notional > account.equity * limit:
            raise StockPaperError("Reserved buy exceeds current symbol exposure limit")
        elif order.source == PROBE_SOURCE:
            _validate_probe_buy(db, account, order.symbol, order.quantity, order.limit_price, order_id=order.id)
        elif order.source == EXPLORATION_SOURCE:
            # Exploration entries were admitted by the exploration validator
            # (no approved-evidence requirement); re-check that same contract,
            # excluding this reservation from its own lot count.
            _validate_exploration_buy(db, account, order.symbol, order.signal_id, order.quantity, order.limit_price,
                                      DEFAULT_RISK_RULES | (rule.value if rule else {}), now,
                                      dispatching_order_id=order.id)
        else:
            _validate_signal_buy(db, account, order.symbol, order.signal_id, order.quantity, order.limit_price,
                                 DEFAULT_RISK_RULES | (rule.value if rule else {}), now)
        if approved_context:
            limits = approved_caps(approved_context[1].exposure_limits)
            order_cap = Decimal(str(limits["max_order_notional"]))
            symbol_cap = Decimal(str(limits["max_symbol_notional"]))
            aggregate_cap = Decimal(str(limits["max_aggregate_notional"]))
            trial_pending = sum(
                (row.reserved_cash for row in pending
                 if row.side == "buy" and row.trial_id == order.trial_id),
                Decimal("0"),
            )
            trial_symbol_pending = sum(
                (row.reserved_cash for row in pending
                 if row.side == "buy"
                 and row.trial_id == order.trial_id
                 and row.symbol == order.symbol),
                Decimal("0"),
            )
            position_symbol = position.market_value if position and position.market_value else Decimal("0")
            if notional > order_cap:
                _block_reserved_order(
                    db,
                    account,
                    order,
                    "Reserved buy exceeds the approved per-order exposure cap",
                    bound_name="max_order_notional",
                    approved_bound=order_cap,
                    observed_exposure=notional,
                )
            if position_symbol + trial_symbol_pending + notional > symbol_cap:
                _block_reserved_order(
                    db,
                    account,
                    order,
                    "Reserved buy exceeds the approved symbol exposure cap",
                    bound_name="max_symbol_notional",
                    approved_bound=symbol_cap,
                    observed_exposure=position_symbol + trial_symbol_pending + notional,
                )
            # As when the buy was sized: the slow book's own funds are not part of what a trial may hold.
            slow_book = _book_symbols_or_empty(db)
            position_total = sum(
                (row.market_value or Decimal("0")
                 for row in db.query(StockPaperPosition).filter_by(account_id=account.id).all()
                 if row.symbol not in slow_book),
                Decimal("0"),
            )
            if position_total + trial_pending + notional > aggregate_cap:
                _block_reserved_order(
                    db,
                    account,
                    order,
                    "Reserved buy exceeds the approved aggregate exposure cap",
                    bound_name="max_aggregate_notional",
                    approved_bound=aggregate_cap,
                    observed_exposure=position_total + trial_pending + notional,
                )
    elif not recovery_flatten and order.source not in ALLOWED_ORDER_SOURCES:
        raise StockPaperError("Reserved order source is not approved")
    payload = {"symbol": order.symbol, "qty": str(order.quantity), "side": order.side,
               "type": order.order_type, "time_in_force": order.time_in_force,
               "client_order_id": order.client_order_id}
    if order.order_type != "market":
        # A market order carries no limit; the decision price stays on the row.
        # Rows reserved elsewhere (a recovery flatten at the broker's current
        # price) can carry a sub-penny price, so the tick is enforced here too.
        payload["limit_price"] = str(broker_limit_price(order.side, order.limit_price))
    if (order.order_class or "simple") != "simple":
        if order.order_class not in ENTRY_EXIT_ORDER_CLASSES or order.side != "buy":
            raise StockPaperError("Reserved order has an unsupported order class")
        if order.quantity != order.quantity.to_integral_value():
            raise StockPaperError("Broker-side bracket exits require a whole-share quantity")
        gateway = gateway or active_paper_gateway()
        if not getattr(gateway, "supports_bracket_orders", True):
            raise StockPaperError("Active paper broker cannot carry broker-side exits; entry was not submitted")
        payload["order_class"] = order.order_class
        # Send an integral share count ("2", not the ledger's "2.000000000").
        payload["qty"] = str(order.quantity.to_integral_value())
        if order.take_profit_price is not None:
            payload["take_profit"] = {"limit_price": str(order.take_profit_price.quantize(_price_tick(order.take_profit_price)))}
        if order.stop_price is not None:
            payload["stop_loss"] = {"stop_price": str(order.stop_price.quantize(_price_tick(order.stop_price)))}
    account_id = account.id
    order.status, order.submission_attempted_at = "submitting", datetime.now(UTC)
    db.commit()
    try:
        try:
            raw = (gateway or active_paper_gateway()).submit_order(payload)
        except StockPaperUnavailable as exc:
            if exc.status_code in DEFINITE_REJECT_STATUSES and not exc.names_client_order_id:
                raise _BrokerRejected(exc) from exc
            raise
        broker_id = str(raw.get("id") or "").strip()
        if not broker_id:
            raise StockPaperUnavailable("Broker accepted an order without an identifier")
        account, order = _account_then_order(db, account_id, order_id)
        if order.broker_order_id == broker_id:
            # A reconciliation that ran while this waited for the account has
            # already imported the order, with a broker reading at least as new
            # as this reply: keep its status, only record the submission time.
            order.submitted_at = order.submitted_at or datetime.now(UTC)
        else:
            order.broker_order_id, order.status, order.submitted_at, order.raw_payload = broker_id, ledger_status(raw, "accepted"), datetime.now(UTC), raw
        legs = []
        if (order.order_class or "simple") != "simple":
            try:
                legs = _record_exit_legs(db, order, raw.get("legs"))
            except StockPaperError:
                # The entry is accepted; reconciliation imports the legs by
                # client-id lookup.  Never turn an accepted POST into a retry.
                legs = []
        _event(db, account, "order_submission", order.status,
               "Broker reported sandbox order submission", {"client_order_id": order.client_order_id, "broker_order_id": broker_id,
                                                            **({"order_class": order.order_class,
                                                                "exit_leg_broker_order_ids": [leg.broker_order_id for leg in legs]}
                                                               if order.order_class != "simple" else {})})
        db.commit()
    except _BrokerRejected as rejected:
        db.rollback()
        account, order = _account_then_order(db, account_id, order_id)
        order.status, order.reserved_cash, order.uncertain_submission = "rejected", Decimal("0"), False
        logger.info("stock paper order %s rejected by broker: %s", order.client_order_id, rejected.cause)
        _event(db, account, "order_submission", "rejected", "Broker rejected the order; nothing was accepted",
               {"client_order_id": order.client_order_id, "http_status": rejected.cause.status_code,
                "broker_message": str(rejected.cause)[:300]})
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.exception("stock paper order %s submission outcome uncertain: %s", order_id, exc.__class__.__name__)
        account, order = _account_then_order(db, account_id, order_id)
        order.status, order.uncertain_submission = "unknown", True
        _halt(account, "Order submission outcome is uncertain; read-only broker lookup/reconciliation required")
        _event(db, account, "order_submission", "unknown", account.halt_reason, {"client_order_id": order.client_order_id})
        db.commit()
    return db.get(StockPaperOrder, order_id)


def _strategy_drawdown_locks(db: Session, account: StockPaperAccount) -> dict:
    """Active per-strategy drawdown entry locks (read-only status view)."""
    from app.services.entry_protections import load_entry_protections

    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    type_by_id = {row.id: row.strategy_type for row in db.query(Strategy).all()}
    protections = load_entry_protections(db, account, now=datetime.now(UTC),
                                         rules=rule.value if rule else {}, type_by_id=type_by_id)
    if protections.load_error:
        return {"status": "unavailable", "reason": protections.load_error, "locks": []}
    return {"status": "ok", "entries_only": True, "locks": protections.strategy_locks()}


def stock_paper_status(db: Session) -> dict:
    from app.services.stock_paper_performance import observed_paper_performance
    from app.services.paper_research_accounting import assess as assess_research_accounting
    from app.services.paper_research_venue import status as research_venue_status
    from app.services.broker import stock_paper_broker_status

    broker = active_paper_broker_name()
    account = active_paper_account(db)
    base = {
        "mode": "paper",
        "broker": broker,
        "broker_evidence": (
            {"provider": broker, **TRADIER_PAPER_EVIDENCE}
            if broker == "tradier_sandbox"
            else {"provider": broker, "complete": None, "status": "provider_specific"}
        ),
        "legacy_nonqualifying": True,
        "costs_known": False,
        "positions": [],
        "orders": [],
        "fills": [],
        "equity_snapshots": [],
    }
    if not account:
        return base | {"status": "uninitialized", "reason": "Explicit admin initialization has not imported the broker paper account", "account": None}
    money = lambda value: str(value) if value is not None else None
    positions = db.query(StockPaperPosition).filter_by(account_id=account.id).order_by(StockPaperPosition.symbol).all()
    orders = db.query(StockPaperOrder).filter_by(account_id=account.id).order_by(StockPaperOrder.created_at.desc()).limit(200).all()
    fills = db.query(StockPaperFill).filter_by(account_id=account.id).order_by(StockPaperFill.filled_at.desc()).limit(200).all()
    snapshots = db.query(StockPaperEquitySnapshot).filter_by(account_id=account.id).order_by(StockPaperEquitySnapshot.observed_at.desc()).limit(365).all()
    activity_report = db.query(StockPaperLedgerEvent).filter_by(
        account_id=account.id, event_type="activity_reconciliation",
    ).order_by(StockPaperLedgerEvent.id.desc()).first()
    broker_projection = stock_paper_broker_status(db)
    return base | {
        "status": account.status, "reason": account.halt_reason or (UNKNOWN_COSTS_REASON if not account.costs_known else "Reconciled broker paper account"),
        "costs_known": account.costs_known,
        "activity_contract": account.activity_contract,
        "cash_policy": account.cash_policy,
        "observed_performance": observed_paper_performance(db, account),
        "paper_research_accounting": assess_research_accounting(db, account),
        "paper_research_venue": research_venue_status(db, account),
        "paper_execution": broker_projection.get("paper_execution"),
        "strategy_drawdown_locks": _strategy_drawdown_locks(db, account),
        "last_activity_reconciliation": ({"observed_at": activity_report.created_at.isoformat(),
                                           **(activity_report.payload or {})} if activity_report else None),
        "account": {"broker": account.broker, "account_id": account.broker_account_id, "currency": account.currency, "cash": money(account.cash),
            "buying_power": money(account.buying_power), "equity": money(account.equity), "last_equity": money(account.last_equity),
            "initialized_at": account.initialized_at.isoformat(), "last_reconciled_at": account.last_reconciled_at.isoformat() if account.last_reconciled_at else None,
            "source_timestamp": account.source_timestamp.isoformat() if account.source_timestamp else None,
            "reconciliation_required": account.reconciliation_required, "accounting_verified": account.accounting_verified,
            "unexplained_residual": account.unexplained_residual,
            "halt_reason": account.halt_reason},
        "positions": [{"symbol": row.symbol, "quantity": money(row.quantity), "average_entry_price": money(row.average_entry_price), "current_price": money(row.current_price),
                       "market_value": money(row.market_value),
                       "cost_basis": money(row.cost_basis) if account.accounting_verified and account.costs_known else None,
                       "unrealized_pl": money(row.unrealized_pl) if account.accounting_verified and account.costs_known else None,
                       "observed_at": row.observed_at.isoformat()} for row in positions],
        "orders": [{"id": row.id, "client_order_id": row.client_order_id, "broker_order_id": row.broker_order_id, "symbol": row.symbol, "side": row.side, "quantity": money(row.quantity),
                    "order_type": row.order_type, "limit_price": money(row.limit_price), "status": row.status,
                    "order_class": row.order_class, "parent_order_id": row.parent_order_id, "leg_role": row.leg_role,
                    "stop_price": money(row.stop_price), "take_profit_price": money(row.take_profit_price),
                    "reserved_cash": money(row.reserved_cash), "signal_id": row.signal_id,
                    "strategy_id": row.strategy_id, "evidence_id": row.evidence_id,
                    "uncertain_submission": row.uncertain_submission,
                    "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None} for row in orders],
        "fills": [{"broker_activity_id": row.broker_activity_id, "broker_order_id": row.broker_order_id, "symbol": row.symbol, "side": row.side, "quantity": money(row.quantity),
                   "price": money(row.price), "fee": money(row.fee), "cost_known": row.cost_known, "filled_at": row.filled_at.isoformat()} for row in fills],
        "equity_snapshots": [{"cash": money(row.cash), "equity": money(row.equity), "last_equity": money(row.last_equity), "buying_power": money(row.buying_power),
                              "observed_at": row.observed_at.isoformat()} for row in snapshots],
    }
