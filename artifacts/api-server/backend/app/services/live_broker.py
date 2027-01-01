"""Fail-closed adapter, ledger, and reconciliation boundary for live Alpaca.

The live client has its own endpoint and credential accessor.  No function in
this module imports or calls the paper client, and no request accepts a broker
or mode selector from a caller.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
import hashlib
import json
import logging
import re
import time
from typing import Any, NamedTuple, Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    CorporateAction,
    IntradayBar,
    LiveBrokerAccount,
    LiveBrokerAccountSnapshot,
    LiveBrokerActivity,
    LiveBrokerFill,
    LiveBrokerLedgerEvent,
    LiveBrokerOrder,
    LiveBrokerPosition,
    RiskRule,
    StrategySignal,
    StockModelRegistry,
)
from app.services.audit import write_audit_log
from app.services.intraday_data import feed_status
from app.services.live_safety import live_order_decision
from app.services.live_pilot import pilot_order_decision
from app.services.price_ticks import broker_limit_price, price_tick
from app.services.risk import DEFAULT_RISK_RULES
from app.services.intraday_data import session_bounds

logger = logging.getLogger(__name__)

LIVE_ALPACA_URL = "https://api.alpaca.markets"
LIVE_BROKER = "alpaca_live"
UTC = timezone.utc
MAX_REFERENCE_PRICE_DEVIATION = Decimal("0.02")
MAX_ACCOUNT_AGE = timedelta(minutes=5)
MAX_QUOTE_AGE = timedelta(minutes=5)
NONTERMINAL = frozenset({"new", "accepted", "pending_new", "partially_filled", "pending_cancel", "pending_replace", "open", "held", "stopped", "calculated", "reserved", "submitting", "unknown"})
TERMINAL = frozenset({"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced"})
UNCERTAIN_SUBMISSION_REASON = "Live order submission outcome is uncertain; broker lookup and reconciliation are required"
FLATTEN_SOURCE = "live_recovery_flatten"
# The smallest quantity the ledger and an order hold.
QUANTITY_STEP = Decimal("0.00000001")
# A flatten sell goes out only this soon after the broker said the shares are there.
MAX_HOLDINGS_AGE_SECONDS = 5.0
# Seconds between the readings of one reconciliation while cash or shares do not add up.
RECONCILE_PAUSES = (0.5, 1.0, 2.0, 3.0, 4.0)
# A reading that starts later than this is the last one, however slow the broker is.
RECONCILE_LIMIT_SECONDS = 20.0
# Until the next reading, ordinary orders wait. An emergency flatten does not:
# it asks the broker for the shares before each sell.
READING_AGAIN = "Live broker cash or positions do not add up yet; the account is being read again"
# A request normally ends after 20 seconds; until then an order may still be on its way.
SUBMISSION_IN_FLIGHT = timedelta(seconds=30)
ALLOWED_ORDER_TYPES = frozenset({"market", "limit"})
ALLOWED_TIFS = frozenset({"day"})
ACTIVITY_PAGE_SIZE = 100
# A request ends after 20 seconds. Long after that the broker either has the
# order or never will; should it still turn up, the account halts.
UNRECEIVED_ORDER_MIN_AGE = timedelta(minutes=15)
ALLOWED_ACTIVITIES = frozenset({
    "FILL", "FEE", "DIV", "DIVNRA", "CSD", "CSW", "JNL", "JNLC", "JNLS",
    "ACATC", "ACATS", "TRANS", "MISC", "NC", "PTC", "REORG", "SSO", "SUB",
    "TAF", "TAX", "ROC", "MA", "SPIN",
    # Documented cash entries: the net amount is their whole effect.
    "INT", "INTNRA", "INTTW", "CGD", "CIL", "CSR", "DIVCGL", "DIVCGS", "DIVFEE",
    "DIVFT", "DIVROC", "DIVTW", "DIVTXEX", "DIVWH", "PTR", "WH",
})
# SPLIT is the current code and SSP the former one. The activity does not state
# the resulting quantity, so two people confirm it.
SPLIT_ACTIVITIES = frozenset({"SPLIT", "SSP"})

POSITION_MISMATCH = "Live broker position quantity does not reconcile for"
CASH_CHANGED = "Live broker cash changed without a reported fill or activity"
CASH_MISMATCH = "Live broker cash does not reconcile to reported fills and activities"
COMMISSION_INCOMPLETE = "Live broker cash does not reconcile to a fill without a reported commission"
PRIOR_RESIDUAL = "Prior unexplained live accounting residual remains unresolved"
REVIEW_REQUIRED = "Explicit live accounting review is required before exposure can resume"
EARLIER_DIFFERENCE = "Earlier live accounting differences are not fully explained by the reported fees"
RECONCILED = "Live broker truth reconciled"
RECONCILIATION_FAILED = "Live broker reconciliation failed:"
# Halt reasons that add no difference of their own to a missing commission.
FEE_ONLY_REASONS = (COMMISSION_INCOMPLETE, PRIOR_RESIDUAL, REVIEW_REQUIRED, EARLIER_DIFFERENCE, RECONCILED)


class LiveBrokerError(RuntimeError):
    pass


class LiveBrokerUnavailable(LiveBrokerError):
    """A live request without a usable answer; on its own it proves nothing about an order."""

    def __init__(self, message: str, *, status_code: int | None = None, broker_code: int | None = None,
                 broker_message: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.broker_code = broker_code
        # Never written to the ledger, a log or a response.
        self.broker_message = broker_message


class LiveOrderRefused(LiveBrokerUnavailable):
    """The broker answered the order submission itself: this order was not accepted."""


# A client order id the broker already holds probably gets HTTP 422 as well
# (Alpaca does not document it). That order exists, so it is not a refusal: of
# the 400 and 422 answers only these codes count.
KNOWN_REFUSAL_CODES = frozenset({
    42210000,  # a value the broker does not accept, such as a limit price off the tick
})
EXISTING_ORDER_WORDS = re.compile(r"client.?order.?id|duplicate|already|unique", re.IGNORECASE)


def _definite_refusal(error: LiveBrokerUnavailable) -> bool:
    """Whether the answer to an order submission proves that no order exists.

    When in doubt it does not: an order wrongly called refused could be sent
    twice, one wrongly called unknown only stays blocked.
    """
    if EXISTING_ORDER_WORDS.search(error.broker_message or ""):
        return False
    if error.status_code == 401:
        return True
    # Without the broker's own code and message the answer may come from a proxy.
    if error.broker_code is None or not error.broker_message:
        return False
    if error.status_code in {403, 404}:
        return True
    return error.status_code in {400, 422} and error.broker_code in KNOWN_REFUSAL_CODES


class LiveBrokerGateway(Protocol):
    def account(self) -> dict: ...
    def positions(self) -> list[dict]: ...
    def orders(self) -> list[dict]: ...
    def activities(self) -> list[dict]: ...
    def market_data_entitlement(self) -> dict: ...
    def submit_order(self, payload: dict) -> dict: ...
    def cancel_order(self, broker_order_id: str) -> None: ...
    def order_by_client_id(self, client_order_id: str) -> dict | None: ...


class AlpacaLiveClient:
    """Server-only live Alpaca client with no paper fallback."""

    base_url = LIVE_ALPACA_URL

    def _headers(self) -> dict[str, str]:
        key, secret = settings.live_broker_credentials()
        if not key or not secret:
            raise LiveBrokerUnavailable("Explicit live broker credentials are not configured")
        return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "Accept": "application/json"}

    def _request_response(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> tuple[Any, dict[str, str]]:
        try:
            with httpx.Client(base_url=self.base_url, timeout=20.0, headers=self._headers()) as client:
                response = client.request(method, path, params=params, json=payload)
            if response.status_code >= 400:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                body = body if isinstance(body, dict) else {}
                code = body.get("code")
                code = code if isinstance(code, int) and not isinstance(code, bool) else None
                raise LiveBrokerUnavailable(
                    f"Live Alpaca request failed with HTTP {response.status_code}"
                    + (f" (broker code {code})" if code is not None else ""),
                    status_code=response.status_code, broker_code=code,
                    broker_message=str(body.get("message") or "") or None,
                )
            if method == "DELETE" and response.status_code == 204:
                # Alpaca's documented answer to an accepted cancellation has no body.
                return None, dict(response.headers)
            return response.json(), dict(response.headers)
        except LiveBrokerUnavailable:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise LiveBrokerUnavailable("Live Alpaca broker is unavailable or returned invalid data") from exc

    def _request(self, method: str, path: str, *, params: dict | None = None, payload: dict | None = None) -> Any:
        return self._request_response(method, path, params=params, payload=payload)[0]

    def account(self) -> dict:
        result = self._request("GET", "/v2/account")
        if not isinstance(result, dict):
            raise LiveBrokerUnavailable("Live Alpaca account response is invalid")
        return result

    def positions(self) -> list[dict]:
        result = self._request("GET", "/v2/positions")
        if not isinstance(result, list):
            raise LiveBrokerUnavailable("Live Alpaca positions response is invalid")
        return result

    def orders(self) -> list[dict]:
        from app.services.alpaca_order_history import collect_orders
        return collect_orders(self._request, LiveBrokerUnavailable)

    def activities(self) -> list[dict]:
        """The whole activity history, newest first.

        Alpaca sends no next-page token: the cursor is the id of the last
        activity of the page before, and a page that is not full is the last.
        """
        rows, seen, token = [], {}, None
        for _ in range(100):
            params = {"direction": "desc", "page_size": str(ACTIVITY_PAGE_SIZE)}
            if token:
                params["page_token"] = token
            page = self._request("GET", "/v2/account/activities", params=params)
            if not isinstance(page, list) or len(page) > ACTIVITY_PAGE_SIZE:
                raise LiveBrokerUnavailable("Live Alpaca activity response is invalid")
            known = len(seen)
            for row in page:
                ident = str(row.get("id") or "").strip() if isinstance(row, dict) else ""
                if not ident:
                    raise LiveBrokerUnavailable("Live Alpaca activity lacks an identifier")
                if ident not in seen:
                    seen[ident] = row
                    rows.append(row)
                elif seen[ident] != row:
                    raise LiveBrokerUnavailable("Live Alpaca activity history contains conflicting duplicates")
            if len(page) < ACTIVITY_PAGE_SIZE:
                return rows
            if len(seen) == known:
                raise LiveBrokerUnavailable("Live Alpaca activity pagination cursor did not advance")
            token = ident
        raise LiveBrokerUnavailable("Live Alpaca activity pagination exceeded safe page limit")

    def market_data_entitlement(self) -> dict:
        """Probe read-only market-data access without submitting an order."""
        key, secret = settings.live_broker_credentials()
        if not key or not secret:
            raise LiveBrokerUnavailable("Explicit live broker credentials are not configured")
        try:
            with httpx.Client(
                base_url=settings.alpaca_data_url,
                timeout=20.0,
                headers={
                    "APCA-API-KEY-ID": key,
                    "APCA-API-SECRET-KEY": secret,
                    "Accept": "application/json",
                },
            ) as client:
                response = client.get(
                    "/v2/stocks/snapshots",
                    params={"symbols": "SPY", "feed": settings.alpaca_feed},
                )
            if response.status_code >= 400:
                raise LiveBrokerUnavailable(
                    f"Live market-data entitlement probe failed with HTTP {response.status_code}"
                )
            result = response.json()
            if not isinstance(result, dict) or not result:
                raise LiveBrokerUnavailable("Live market-data entitlement response is empty or invalid")
            return {
                "status": "authorized",
                "feed": settings.alpaca_feed,
                "symbols": sorted(str(symbol) for symbol in result),
            }
        except LiveBrokerUnavailable:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise LiveBrokerUnavailable("Live market-data entitlement probe was unavailable") from exc

    def submit_order(self, payload: dict) -> dict:
        try:
            result = self._request("POST", "/v2/orders", payload=payload)
        except LiveBrokerUnavailable as exc:
            if _definite_refusal(exc):
                raise LiveOrderRefused(str(exc), status_code=exc.status_code, broker_code=exc.broker_code) from exc
            raise
        if not isinstance(result, dict):
            raise LiveBrokerUnavailable("Live Alpaca submission response is invalid")
        return result

    def cancel_order(self, broker_order_id: str) -> None:
        try:
            self._request("DELETE", f"/v2/orders/{broker_order_id}")
        except LiveBrokerUnavailable as exc:
            if exc.status_code != 404:
                raise

    def order_by_client_id(self, client_order_id: str) -> dict | None:
        """The broker's order, or None only when the broker says it has none."""
        try:
            result = self._request("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_order_id})
        except LiveBrokerUnavailable as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(result, dict) or not result.get("id"):
            raise LiveBrokerUnavailable("Live Alpaca order response is invalid")
        return result


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _timestamp(value: Any, fallback: datetime) -> datetime:
    if value is None:
        return _utc(fallback)
    try:
        return _utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError) as exc:
        raise LiveBrokerError("Live broker supplied an invalid timestamp") from exc


def _decimal(value: Any, field: str, *, nonnegative: bool = True) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise LiveBrokerError(f"Live broker supplied invalid {field}") from exc
    if not result.is_finite() or (nonnegative and result < 0):
        raise LiveBrokerError(f"Live broker supplied invalid {field}")
    return result


def _event(db: Session, account: LiveBrokerAccount | None, event_type: str, status: str, reason: str, payload: dict | None = None) -> None:
    db.add(LiveBrokerLedgerEvent(
        account_id=account.id if account else None,
        event_type=event_type, status=status, reason=reason,
        actor=str(db.info.get("live_broker_actor", "system")), payload=payload or {},
    ))


def _halt(account: LiveBrokerAccount, reason: str) -> None:
    account.status = "halted"
    account.halt_reason = reason
    account.reconciliation_required = True
    account.halted_at = datetime.now(UTC)


def _plain(value: Decimal) -> str:
    """One spelling per amount: 2, 2.0 and 2.00000000 are the same evidence."""
    return format(value.normalize() if value else Decimal("0"), "f")


def _accounting_digest(db: Session, account: LiveBrokerAccount) -> str:
    """Hash what an accounting review confirms.

    Equity, buying power, prices and market values are left out. They move with
    the market, and a halted account is still reconciled every minute, so they
    would make every review stale before it could be submitted.
    """
    evidence = {
        "account": {
            "broker_account_id": account.broker_account_id,
            "currency": account.currency,
            "cash": _plain(_decimal((account.raw_payload or {}).get("cash", account.cash), "cash")),
        },
        "positions": {
            symbol: _plain(quantity) for symbol, quantity in _reported_quantities(db, account).items()
        },
        # The local state too: an uncertain submission is in no broker payload.
        "orders": [
            [row.client_order_id, row.broker_order_id, row.status, row.uncertain_submission, row.raw_payload or {}]
            for row in db.query(LiveBrokerOrder)
            .filter_by(account_id=account.id)
            .order_by(LiveBrokerOrder.client_order_id)
            .all()
        ],
        "fills": [
            row.raw_payload or {}
            for row in db.query(LiveBrokerFill)
            .filter_by(account_id=account.id)
            .order_by(LiveBrokerFill.broker_activity_id)
            .all()
        ],
        "activities": [
            row.raw_payload or {}
            for row in db.query(LiveBrokerActivity)
            .filter_by(account_id=account.id)
            .order_by(LiveBrokerActivity.broker_activity_id)
            .all()
        ],
    }
    return hashlib.sha256(
        json.dumps(evidence, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _account_values(raw: dict, observed: datetime) -> dict:
    if str(raw.get("currency", "")).upper() != "USD" or str(raw.get("status", "")).upper() != "ACTIVE":
        raise LiveBrokerError("Live Alpaca account must be ACTIVE and report USD")
    permission_fields = ("trading_blocked", "account_blocked", "trade_suspended_by_user")
    if any(field not in raw for field in permission_fields):
        raise LiveBrokerError("Live Alpaca account permissions are incomplete")
    if any(bool(raw.get(field)) for field in permission_fields):
        raise LiveBrokerError("Live Alpaca account permissions do not allow trading")
    account_id = str(raw.get("id") or "").strip()
    if not account_id:
        raise LiveBrokerError("Live Alpaca account identifier is missing")
    return {
        "broker_account_id": account_id, "currency": "USD",
        "cash": _decimal(raw.get("cash"), "cash"),
        "buying_power": _decimal(raw.get("buying_power"), "buying_power"),
        "equity": _decimal(raw.get("equity"), "equity"),
        "source_timestamp": observed, "raw_payload": raw,
    }


def _position_values(raw: dict, observed: datetime) -> dict:
    symbol = str(raw.get("symbol") or "").strip().upper()
    quantity = _decimal(raw.get("qty"), "position quantity", nonnegative=False)
    if not symbol or quantity < 0:
        raise LiveBrokerError("Live broker reported an invalid or short position")
    return {
        "symbol": symbol, "quantity": quantity,
        "current_price": _decimal(raw.get("current_price"), "current price") if raw.get("current_price") is not None else None,
        "market_value": _decimal(raw.get("market_value"), "market value", nonnegative=False) if raw.get("market_value") is not None else None,
        "observed_at": _timestamp(raw.get("updated_at"), observed), "raw_payload": raw,
    }


def _upsert_positions(db: Session, account: LiveBrokerAccount, rows: list[dict], observed: datetime) -> None:
    parsed = [_position_values(row, observed) for row in rows]
    incoming = {row["symbol"]: row for row in parsed}
    prior = {row.symbol: row for row in db.query(LiveBrokerPosition).filter_by(account_id=account.id).all()}
    for symbol, values in incoming.items():
        row = prior.get(symbol)
        if row is None:
            db.add(LiveBrokerPosition(account_id=account.id, **values))
        else:
            for key, value in values.items():
                setattr(row, key, value)
    for symbol, row in prior.items():
        if symbol not in incoming:
            db.delete(row)
    # The caller reads the positions back to compare them with the fills.
    # SessionLocal does not autoflush, so an unflushed sold position still
    # appears held and a new one is missing.
    db.flush()


def _upsert_orders(db: Session, account: LiveBrokerAccount, rows: list[dict]) -> list[str]:
    review_orders: list[str] = []
    for raw in rows:
        broker_id = str(raw.get("id") or "").strip()
        symbol = str(raw.get("symbol") or "").strip().upper()
        side = str(raw.get("side") or "").lower()
        order_type = str(raw.get("type") or "").lower()
        tif = str(raw.get("time_in_force") or "").lower()
        quantity = _decimal(raw.get("qty") or raw.get("filled_qty"), "order quantity")
        status = str(raw.get("status") or "unknown").lower()
        if not broker_id or not symbol or side not in {"buy", "sell"} or order_type not in ALLOWED_ORDER_TYPES or tif not in ALLOWED_TIFS:
            raise LiveBrokerError("Live broker order has incomplete or unsupported immutable fields")
        if status not in NONTERMINAL | TERMINAL:
            status = "unknown"
        client_id = str(raw.get("client_order_id") or f"broker-{broker_id}")[:64]
        row = db.query(LiveBrokerOrder).filter_by(broker_order_id=broker_id).one_or_none()
        if row is None:
            row = db.query(LiveBrokerOrder).filter_by(client_order_id=client_id).one_or_none()
        limit = _decimal(raw["limit_price"], "limit price") if raw.get("limit_price") is not None else None
        if row is None:
            row = LiveBrokerOrder(
                account_id=account.id, account_snapshot_id=None,
                model_run_id=None, signal_id=None, risk_decision_id="broker-import",
                risk_decision={"status": "unknown", "source": "broker_import"},
                actor="broker_import", idempotency_key=f"broker-import:{broker_id}",
                client_order_id=client_id, broker_order_id=broker_id, symbol=symbol,
                side=side, quantity=quantity, order_type=order_type, time_in_force=tif,
                reference_price=limit or Decimal("0"), reference_observed_at=datetime.now(UTC),
                limit_price=limit, reserved_cash=Decimal("0"), status=status,
                source="broker_import", raw_payload=raw,
            )
            # External orders cannot satisfy lineage FKs. Keep them as explicit
            # broker activity evidence and halt before any further exposure.
            db.add(row)
            db.flush()
            if (not raw.get("client_order_id") or not client_id.startswith("lb-")) and status in NONTERMINAL:
                review_orders.append(broker_id)
            continue
        immutable = (row.symbol, row.side, row.quantity, row.order_type, row.time_in_force, row.limit_price)
        if immutable != (symbol, side, quantity, order_type, tif, limit):
            raise LiveBrokerError("Live broker order immutable fields changed")
        row.broker_order_id, row.status, row.raw_payload = broker_id, status, raw
        row.uncertain_submission = False
        if row.source == "broker_import" and status in NONTERMINAL:
            review_orders.append(broker_id)
        if status == "unknown":
            review_orders.append(broker_id)
    # Fills are linked by broker order id, which an own order may have only
    # received above (its submission outcome was uncertain).
    db.flush()
    return review_orders


def _upsert_activities(
    db: Session,
    account: LiveBrokerAccount,
    rows: list[dict],
    observed: datetime,
) -> tuple[set[str], list[str], set[str]]:
    fill_ids: set[str] = set()
    unsupported: list[str] = []
    enriched_fill_ids: set[str] = set()
    for raw in rows:
        activity_id = str(raw.get("id") or "").strip()
        activity_type = str(raw.get("activity_type") or "FILL").upper()
        if not activity_id:
            raise LiveBrokerError("Live broker activity is missing an identifier")
        if activity_type not in ALLOWED_ACTIVITIES | SPLIT_ACTIVITIES:
            unsupported.append(activity_type)
        activity = db.query(LiveBrokerActivity).filter_by(broker_activity_id=activity_id).one_or_none()
        if activity is None:
            activity = LiveBrokerActivity(
                account_id=account.id, broker_activity_id=activity_id,
                activity_type=activity_type, occurred_at=_timestamp(raw.get("transaction_time") or raw.get("created_at"), observed),
                raw_payload=raw,
            )
            db.add(activity)
        else:
            old = dict(activity.raw_payload or {})
            new = dict(raw)
            old_fee, new_fee = old.pop("commission", None), new.pop("commission", None)
            enrichment = old_fee is None and new_fee is not None and old == new
            if (activity.activity_type, activity.raw_payload) != (activity_type, raw) and not enrichment:
                raise LiveBrokerError("Live broker activity immutable fields changed")
            if enrichment:
                activity.raw_payload = raw
                if activity_type == "FILL":
                    enriched_fill_ids.add(activity_id)
            activity.occurred_at = _timestamp(raw.get("transaction_time") or raw.get("created_at"), activity.occurred_at)
        if activity_type != "FILL":
            continue
        fill_ids.add(activity_id)
        existing = db.query(LiveBrokerFill).filter_by(broker_activity_id=activity_id).one_or_none()
        order_id = str(raw.get("order_id") or "").strip() or None
        side = str(raw.get("side") or "").lower()
        if side not in {"buy", "sell"}:
            raise LiveBrokerError("Live broker fill has unsupported side")
        quantity, price = _decimal(raw.get("qty"), "fill quantity"), _decimal(raw.get("price"), "fill price")
        fee = _decimal(raw["commission"], "commission") if raw.get("commission") is not None else None
        broker_order = db.query(LiveBrokerOrder).filter_by(broker_order_id=order_id).one_or_none() if order_id else None
        if existing:
            immutable = (existing.broker_order_id, existing.symbol, existing.side, existing.quantity, existing.price, _utc(existing.filled_at))
            candidate = (order_id, str(raw.get("symbol") or "").upper(), side, quantity, price, _timestamp(raw.get("transaction_time"), observed))
            old = dict(existing.raw_payload or {})
            new = dict(raw)
            old.pop("commission", None)
            new.pop("commission", None)
            if immutable != candidate or old != new:
                raise LiveBrokerError("Live broker fill immutable fields changed")
            if existing.fee is None and fee is not None:
                existing.fee, existing.raw_payload = fee, raw
                enriched_fill_ids.add(activity_id)
            continue
        db.add(LiveBrokerFill(
            account_id=account.id, order_id=broker_order.id if broker_order else None,
            broker_activity_id=activity_id, broker_order_id=order_id,
            symbol=str(raw.get("symbol") or "").upper(), side=side, quantity=quantity,
            price=price, fee=fee, filled_at=_timestamp(raw.get("transaction_time"), observed), raw_payload=raw,
        ))
    # The caller checks every stored fill, including the ones added here, for a
    # missing fee and for an external order.
    db.flush()
    return fill_ids, unsupported, enriched_fill_ids


def _reported_quantities(db: Session, account: LiveBrokerAccount) -> dict[str, Decimal]:
    """Stored positions with the quantity the broker reported.

    The column keeps eight decimals and the broker reports up to nine, so the
    column alone would show a difference where nothing changed.
    """
    return {
        row.symbol: _decimal((row.raw_payload or {}).get("qty", row.quantity), "position quantity")
        for row in db.query(LiveBrokerPosition).filter_by(account_id=account.id).all()
    }


def _reported_cash(account: LiveBrokerAccount) -> Decimal:
    """Cash as the broker reported it; the column keeps eight decimals."""
    return _decimal((account.raw_payload or {}).get("cash", account.cash), "cash", nonnegative=False)


def _reported_cash_effect(rows: list[dict]) -> tuple[Decimal, list[str]]:
    """Cash the activities account for before commissions, and those with an unreadable amount.

    A fill moves quantity times price. Every other activity moves its net
    amount; one without an amount (a journal of shares) explains no cash.
    """
    total, unreadable = Decimal("0"), []
    for row in rows:
        if str(row.get("activity_type") or "FILL").upper() == "FILL":
            amount = _decimal(row.get("qty"), "fill quantity") * _decimal(row.get("price"), "fill price")
            total += -amount if str(row.get("side") or "").lower() == "buy" else amount
        elif row.get("net_amount") is not None:
            try:
                total += _decimal(row["net_amount"], "net amount", nonnegative=False)
            except LiveBrokerError:
                unreadable.append(str(row.get("id")))
    return total, unreadable


def _unexplained_cash(payload: dict, fees: dict[str, Decimal | None]) -> Decimal:
    """What is left of a recorded cash residual after the known commissions of its own fills."""
    own = sum((fees.get(str(value)) or Decimal("0") for value in payload.get("activity_ids", [])), Decimal("0"))
    return Decimal(str(payload.get("cash_residual", "0"))) + own


def _late_commissions(
    db: Session, account: LiveBrokerAccount, enriched_fill_ids: set[str], fees: dict[str, Decimal | None],
) -> tuple[Decimal, bool]:
    """Late commissions that need cash of this run, and whether one contradicts its own residual.

    A commission belongs to the residual recorded with its fill, reviewed or
    not. Only without such a residual can it explain a cash change of this run,
    so that no commission is used twice.
    """
    recorded = [
        event.payload for event in db.query(LiveBrokerLedgerEvent).filter_by(
            account_id=account.id, event_type="reconcile", status="halted")
        if enriched_fill_ids.intersection((event.payload or {}).get("activity_ids", []))
    ] if enriched_fill_ids else []
    settled = {str(value) for payload in recorded for value in payload["activity_ids"]}
    due_now = sum((fees[value] or Decimal("0") for value in enriched_fill_ids - settled), Decimal("0"))
    return due_now, any(_unexplained_cash(payload, fees) for payload in recorded)


def _only_missing_fees(reason: str) -> bool:
    """Whether a halt reason names nothing but missing commissions and their residual."""
    if reason.startswith(RECONCILIATION_FAILED):
        return True  # that run was rolled back and compared nothing
    for known in FEE_ONLY_REASONS:
        reason = reason.replace(known, "")
    return not reason.strip("; ")


def _open_difference(db: Session, account: LiveBrokerAccount, fees: dict[str, Decimal | None]) -> bool:
    """Whether a run since the last clear state or review found more than missing fees.

    Each cash residual must equal the fees of its own fills, so that the fee of
    one fill cannot clear the residual of another.
    """
    events = db.query(LiveBrokerLedgerEvent).filter(
        LiveBrokerLedgerEvent.account_id == account.id,
        LiveBrokerLedgerEvent.event_type.in_(("reconcile", "accounting_review")),
    ).order_by(LiveBrokerLedgerEvent.id.desc())
    for event in events:
        if event.status != "halted":
            return False
        if not _only_missing_fees(event.reason):
            return True
        if _unexplained_cash(event.payload or {}, fees):
            return True
    return False


def _accepted_ids(db: Session, account: LiveBrokerAccount, field: str) -> set[str]:
    """Activity ids that completed reviews accepted for good.

    A review names each of them in its ledger event, so the acceptance and its
    evidence are one record, and nothing else can add to it.
    """
    return {
        str(accepted["activity_id"])
        for event in db.query(LiveBrokerLedgerEvent).filter_by(
            account_id=account.id, event_type="accounting_review", status="complete")
        for accepted in (event.payload or {}).get(field, [])
    }


def _split_evidence(db: Session, account: LiveBrokerAccount) -> list[dict[str, str | None]]:
    """The stock splits no completed review has accepted yet."""
    accepted = _accepted_ids(db, account, "accepted_activities")
    rows = db.query(LiveBrokerActivity).filter(
        LiveBrokerActivity.account_id == account.id,
        LiveBrokerActivity.activity_type.in_(SPLIT_ACTIVITIES),
    ).order_by(LiveBrokerActivity.broker_activity_id).all()

    def reported(row: LiveBrokerActivity, field: str) -> str | None:
        value = (row.raw_payload or {}).get(field)
        return None if value is None else str(value)

    return [
        {
            "activity_id": row.broker_activity_id,
            "activity_type": row.activity_type,
            "activity_sub_type": reported(row, "activity_sub_type"),
            "symbol": reported(row, "symbol"),
            "quantity": reported(row, "qty"),
            "date": reported(row, "date"),
            "description": reported(row, "description"),
        }
        for row in rows if row.broker_activity_id not in accepted
    ]


def _unaccepted_external_fills(
    db: Session, account: LiveBrokerAccount, fills: list[LiveBrokerFill],
) -> list[LiveBrokerFill]:
    """Fills of orders this app did not send, except those a completed review accepted."""
    accepted = _accepted_ids(db, account, "accepted_external_fills")
    return [
        fill for fill in fills
        if fill.broker_activity_id not in accepted
        and (
            fill.order_id is None
            or (
                (linked := db.get(LiveBrokerOrder, fill.order_id)) is not None
                and linked.source == "broker_import"
            )
        )
    ]


def _external_fill_evidence(db: Session, account: LiveBrokerAccount) -> list[dict[str, str | None]]:
    """The external fills a review completed now would accept."""
    fills = db.query(LiveBrokerFill).filter_by(account_id=account.id).order_by(LiveBrokerFill.broker_activity_id).all()
    return [
        {
            "activity_id": fill.broker_activity_id,
            "broker_order_id": fill.broker_order_id,
            "symbol": fill.symbol,
            "side": fill.side,
            "quantity": str(fill.quantity),
            "price": str(fill.price),
            "filled_at": fill.filled_at.isoformat(),
        }
        for fill in _unaccepted_external_fills(db, account, fills)
    ]


def _latest_reconciliation(db: Session, account: LiveBrokerAccount) -> LiveBrokerLedgerEvent | None:
    return db.query(LiveBrokerLedgerEvent).filter_by(
        account_id=account.id, event_type="reconcile",
    ).order_by(LiveBrokerLedgerEvent.id.desc()).first()


def _review_blockers(db: Session, account: LiveBrokerAccount) -> list[str]:
    """Why a review cannot settle the current halt.

    A review confirms the evidence of the latest reconciliation. It cannot
    confirm a run that failed, a halt raised after that run, or a condition the
    next run would find again.
    """
    latest = _latest_reconciliation(db, account)
    current = account.halt_reason or RECONCILED
    if latest is not None and (latest.reason.startswith(RECONCILIATION_FAILED) or latest.reason != current):
        blockers = [current]
    elif latest is None or "review_blockers" not in (latest.payload or {}):
        blockers = ["Reconcile the live account before the accounting review"]
    else:
        blockers = list(latest.payload["review_blockers"])
    # A later reading found something else, and is not booked yet.
    if db.query(LiveBrokerLedgerEvent.id).filter(
        LiveBrokerLedgerEvent.account_id == account.id, LiveBrokerLedgerEvent.event_type == "reading_dropped",
        LiveBrokerLedgerEvent.id > (latest.id if latest else 0),
    ).first():
        blockers.append(READING_AGAIN)
    # The order itself decides: its outcome can be lost after that run.
    uncertain = db.query(LiveBrokerOrder.client_order_id).filter(
        LiveBrokerOrder.account_id == account.id,
        LiveBrokerOrder.uncertain_submission.is_(True) | LiveBrokerOrder.status.in_(("unknown", "submitting")),
    ).order_by(LiveBrokerOrder.client_order_id).all()
    if uncertain:
        blockers.append("Live orders with an unknown outcome: " + ", ".join(row.client_order_id for row in uncertain))
    return blockers


def _locked_account(db: Session, account_id: int) -> LiveBrokerAccount | None:
    """The account as it is now, and nobody else's until the commit.

    A halt is written only where it changes the row. Set on values read before
    another reconciliation cleared the account, the same halt would be lost.

    Every writer takes the account first, or two of them could wait for each
    other: before an order, a position, a ledger event (its foreign key needs
    the account) and the audit log. After an audit entry, commit before you
    take the account.
    """
    return db.query(LiveBrokerAccount).filter_by(id=account_id).populate_existing().with_for_update().one_or_none()


def _locked_order(db: Session, order_id: int) -> tuple[LiveBrokerOrder, LiveBrokerAccount]:
    """The order as committed, held together with its account, which is taken first."""
    account_id = db.query(LiveBrokerOrder.account_id).filter_by(id=order_id).scalar()
    if account_id is None:
        raise LiveBrokerError("Live order does not exist")
    account = _locked_account(db, account_id)
    return db.query(LiveBrokerOrder).filter_by(id=order_id).populate_existing().with_for_update().one(), account


def _turned_up_after_all(db: Session, account: LiveBrokerAccount, broker_client_ids: set[str]) -> list[str]:
    """Orders two people declared never received that the broker reports for the first time."""
    declared = {
        str(event.payload["client_order_id"])
        for event in db.query(LiveBrokerLedgerEvent).filter_by(account_id=account.id, event_type="order_not_received")
    }
    if not declared & broker_client_ids:
        return []
    return [row.client_order_id for row in db.query(LiveBrokerOrder).filter(
        LiveBrokerOrder.account_id == account.id,
        LiveBrokerOrder.client_order_id.in_(declared & broker_client_ids),
        LiveBrokerOrder.broker_order_id.is_(None),
    ).order_by(LiveBrokerOrder.client_order_id)]


def reconcile_live_broker_account(db: Session, gateway: LiveBrokerGateway | None = None) -> dict:
    """Bring the ledger in line with the broker, or halt the account.

    Cash, positions, orders and activities are separate requests. A fill that
    lands between them shows in some answers only, and that is no accounting
    difference. So a reading that does not add up is dropped whole and taken
    again; what is still there in the last one halts the account. No lock is
    held in between, so an emergency flatten goes on meanwhile. Ordinary orders
    are refused until a reading is booked.
    """
    gateway = gateway or AlpacaLiveClient()
    started, dropped = time.monotonic(), []
    for pause in (*RECONCILE_PAUSES, None):
        last = pause is None or time.monotonic() - started > RECONCILE_LIMIT_SECONDS
        result = _reconcile_reading(db, gateway, dropped=dropped, last=last)
        if result is not None:
            return result
        time.sleep(pause)


def _reconcile_reading(db: Session, gateway: LiveBrokerGateway, *, dropped: list[dict], last: bool) -> dict | None:
    """One reading, booked and judged.

    None: it did not add up. Nothing of it was kept but ``READING_AGAIN`` on
    the account, and what did not add up is appended to ``dropped``.
    """
    account = db.query(LiveBrokerAccount).filter_by(broker=LIVE_BROKER).populate_existing().with_for_update().one_or_none()
    observed = datetime.now(UTC)
    prior_cash = _reported_cash(account) if account else None
    prior_unexplained = bool(account.unexplained_residual) if account else False
    prior_review_required = bool(account.accounting_review_required) if account else False
    prior_positions = _reported_quantities(db, account) if account else {}
    prior_activity_ids = {
        row.broker_activity_id
        for row in db.query(LiveBrokerActivity.broker_activity_id).filter_by(account_id=account.id).all()
    } if account else set()
    prior_reconciled = account.last_reconciled_at if account else None
    # Dropping a reading returns to this point and keeps the lock taken above,
    # so no waiting order gets in before the account is marked.
    account_id = account.id if account else None
    savepoint = db.begin_nested()
    try:
        raw_account, positions, orders, activities = gateway.account(), gateway.positions(), gateway.orders(), gateway.activities()
        entitlement_probe = getattr(gateway, "market_data_entitlement", None)
        if not callable(entitlement_probe):
            raise LiveBrokerUnavailable("Live market-data entitlement verification is unavailable")
        market_data_entitlement = entitlement_probe()
        if (
            not isinstance(market_data_entitlement, dict)
            or market_data_entitlement.get("status") != "authorized"
            or not market_data_entitlement.get("feed")
        ):
            raise LiveBrokerUnavailable("Live market-data entitlement is not authorized")
        unresolved: list[str] = []
        in_flight: list[str] = []
        known_client_ids = {str(row.get("client_order_id") or "") for row in orders}
        inflight = db.query(LiveBrokerOrder).filter(
            LiveBrokerOrder.status.in_(NONTERMINAL),
            LiveBrokerOrder.source != "broker_import",
        ).all()
        for pending in inflight:
            if pending.client_order_id in known_client_ids:
                continue
            # The attempt is saved before the request, so this sell never left:
            # its flatten is about to send it, or ended before it could. Taking
            # it for a lost order would halt the account in the middle of the
            # flatten. The next flatten of the symbol releases a leftover.
            if (pending.source == FLATTEN_SOURCE and pending.status == "reserved"
                    and pending.submission_attempted_at is None):
                continue
            resolved = gateway.order_by_client_id(pending.client_order_id)
            if resolved:
                orders.append(resolved)
                known_client_ids.add(pending.client_order_id)
            elif (pending.status == "submitting" and pending.submission_attempted_at is not None
                    and abs(datetime.now(UTC) - _utc(pending.submission_attempted_at)) < SUBMISSION_IN_FLIGHT):
                # Its request may not have reached the broker yet. Should the
                # order be lost, the next reconciliation finds it older.
                in_flight.append(pending.client_order_id)
            else:
                unresolved.append(pending.client_order_id)
        values = _account_values(raw_account, observed)
        if account is None:
            account = LiveBrokerAccount(
                broker=LIVE_BROKER, environment=settings.live_environment_name,
                status="uninitialized", reconciliation_required=True, unexplained_residual=False,
                **values,
            )
            db.add(account)
            db.flush()
        elif settings.live_broker_account_id.strip() and values["broker_account_id"] != settings.live_broker_account_id.strip():
            _halt(account, "Live broker account does not match the configured production binding")
            raise LiveBrokerError("Live broker account does not match the configured production binding")
        elif values["broker_account_id"] != account.broker_account_id:
            raise LiveBrokerError("Live broker account identifier changed")
        for key, value in values.items():
            setattr(account, key, value)
        _upsert_positions(db, account, positions, observed)
        turned_up = _turned_up_after_all(db, account, known_client_ids)
        external = _upsert_orders(db, account, orders)
        fill_ids, unsupported, enriched_fill_ids = _upsert_activities(db, account, activities, observed)
        db.add(LiveBrokerAccountSnapshot(
            account_id=account.id, cash=account.cash, buying_power=account.buying_power,
            equity=account.equity, observed_at=observed, source=LIVE_BROKER, raw_payload=raw_account,
        ))
        # The next run finds these again, so a review cannot settle them;
        # review_blockers records them for it.
        issues: list[str] = []
        if external:
            issues.append("External nonterminal live broker orders require manual review")
        if unresolved:
            issues.append("Durable live orders were not found during reconciliation: " + ", ".join(sorted(unresolved)))
        if unsupported:
            issues.append("Unsupported live broker activities require manual review: " + ", ".join(sorted(set(unsupported))))
        fills = db.query(LiveBrokerFill).filter_by(account_id=account.id).all()
        review_blockers = list(issues)
        if turned_up:
            issues.append("Live orders declared never received exist at the broker: " + ", ".join(turned_up))
        external_fills = _unaccepted_external_fills(db, account, fills)
        if external_fills:
            issues.append("External live fills require manual review before further exposure")
        if splits := _split_evidence(db, account):
            issues.append("Stock splits require a review: " + ", ".join(str(row["activity_id"]) for row in splits))
        new_activity_rows = [
            row for row in activities
            if str(row.get("id") or "") not in prior_activity_ids
        ]
        new_fill_rows = [
            row for row in new_activity_rows
            if str(row.get("activity_type") or "FILL").upper() == "FILL"
        ]
        residual_payload: dict[str, str | list[str] | dict[str, str]] = {}
        # Alpaca reports no commission on a fill; fees arrive as activities of
        # their own. A missing commission is therefore no reason to halt, and is
        # never booked as zero: the cash equation shows whether anything is missing.
        fees = {fill.broker_activity_id: fill.fee for fill in fills}
        if prior_cash is not None:
            effect, unreadable = _reported_cash_effect(new_activity_rows)
            due_now, contradicted = _late_commissions(db, account, enriched_fill_ids, fees)
            cash = {
                "activity_ids": [str(row.get("id")) for row in new_fill_rows],
                "cash_residual": str(_reported_cash(account) - prior_cash - effect + due_now),
            }
            if unreadable:
                issues.append("Live broker activity amount is unreadable: " + ", ".join(sorted(unreadable)))
            if _unexplained_cash(cash, fees):
                residual_payload.update(cash)
                if any(fees[value] is None for value in cash["activity_ids"]):
                    issues.append(COMMISSION_INCOMPLETE)
                else:
                    issues.append(CASH_MISMATCH if new_activity_rows or enriched_fill_ids else CASH_CHANGED)
            if contradicted:
                issues.append(EARLIER_DIFFERENCE)
        # Only reported fills explain a changed quantity, whatever else was or
        # was not reported. Splits, transfers and other share movements halt for
        # review, and so do holdings found by the first import: there is no
        # earlier state that could confirm them.
        unexplained_quantity = _reported_quantities(db, account)
        for symbol, quantity in prior_positions.items():
            unexplained_quantity[symbol] = unexplained_quantity.get(symbol, Decimal("0")) - quantity
        for row in new_fill_rows:
            symbol = str(row.get("symbol") or "").upper()
            quantity = _decimal(row.get("qty"), "fill quantity")
            bought = quantity if str(row.get("side") or "").lower() == "buy" else -quantity
            unexplained_quantity[symbol] = unexplained_quantity.get(symbol, Decimal("0")) - bought
        unexplained_quantity = {symbol: value for symbol, value in sorted(unexplained_quantity.items()) if value}
        first_import = " (first import, no earlier reconciliation)" if prior_reconciled is None else ""
        issues.extend(f"{POSITION_MISMATCH} {symbol}{first_import}" for symbol in unexplained_quantity)
        if unexplained_quantity:
            residual_payload["quantity_residual"] = {
                symbol: str(value) for symbol, value in unexplained_quantity.items()
            }
        # The first import has no earlier state, so reading again changes nothing.
        if residual_payload and prior_reconciled is not None and not last:
            dropped.append({"issues": issues, **residual_payload})
            savepoint.rollback()
            if account.status == "reconciled":
                account.halt_reason = READING_AGAIN
            else:  # the halt says more and blocks as well, until a review; this refuses the review
                _event(db, account, "reading_dropped", "pending", READING_AGAIN, dropped[-1])
            db.commit()
            return None
        if prior_unexplained and not enriched_fill_ids:
            issues.append(PRIOR_RESIDUAL)
        if prior_review_required and not enriched_fill_ids:
            issues.append(REVIEW_REQUIRED)

        # The only automatic clearing path is an exact late commission. A repeated
        # balance snapshot is deliberately not enough, and a commission explains
        # only the cash recorded with its own fill: any other difference found
        # since the last clear state or review stays open until it is reviewed.
        residual_resolved = (
            prior_unexplained and bool(enriched_fill_ids) and not issues
            and not _open_difference(db, account, fees)
        )
        if (prior_unexplained or prior_review_required) and not residual_resolved and not issues:
            issues.append(EARLIER_DIFFERENCE)
        account.last_reconciled_at = observed
        account.status = "halted" if issues else "reconciled"
        account.reconciliation_required = bool(issues)
        account.unexplained_residual = False if residual_resolved else (prior_unexplained or bool(issues))
        account.accounting_review_required = False if residual_resolved else (prior_review_required or bool(issues))
        if account.unexplained_residual or account.accounting_review_required:
            account.status = "halted"
            account.reconciliation_required = True
        account.halt_reason = "; ".join(issues) if issues else None
        _event(db, account, "reconcile", "halted" if account.status == "halted" else "reconciled",
               account.halt_reason or RECONCILED, {
            "orders": len(orders),
            "activities": len(activities),
            "market_data_entitlement": {
                "status": market_data_entitlement.get("status"),
                "feed": market_data_entitlement.get("feed"),
            },
            "prior_reconciled_at": prior_reconciled.isoformat() if prior_reconciled else None,
            "review_blockers": review_blockers,
            "orders_not_found": sorted(unresolved),
            "orders_in_flight": sorted(in_flight),
            "dropped_readings": dropped,
            "fills_without_commission": sum(value is None for value in fees.values()),
            **residual_payload,
        })
        db.commit()
        return live_broker_status(db)
    except Exception as exc:
        # The lock is kept here too, unless the database itself failed.
        if account_id is not None and savepoint.is_active and not isinstance(exc, SQLAlchemyError):
            savepoint.rollback()
        else:
            db.rollback()
        refreshed = _locked_account(db, account_id) if account_id is not None else None
        if refreshed is not None:
            _halt(refreshed, f"{RECONCILIATION_FAILED} {exc}")
            _event(db, refreshed, "reconcile", "halted", refreshed.halt_reason or "reconciliation failed",
                   {"dropped_readings": dropped} if dropped else None)
            db.commit()
        raise LiveBrokerError(str(exc)) from exc


def _require_second_person(actor: str, secondary_actor: str | None, action: str) -> None:
    if secondary_actor is None or secondary_actor.casefold() == actor.casefold():
        raise LiveBrokerError(f"{action} requires a second, distinct approver")


def review_live_accounting_residual(
    db: Session,
    *,
    actor: str,
    reason: str,
    evidence_digest: str,
    secondary_actor: str | None = None,
) -> dict:
    """Clear a live residual only after an attributable operator review.

    The review is refused while it could not settle the halt. The external fills
    and stock splits it covers do not halt the account again, so accepting them
    takes two people.
    """
    actor, reason, evidence_digest = actor.strip(), reason.strip(), evidence_digest.strip().lower()
    secondary_actor = (secondary_actor or "").strip() or None
    if not actor or len(reason) < 3:
        raise LiveBrokerError("Live accounting review requires an explicit actor and reason")
    account = db.query(LiveBrokerAccount).filter_by(broker=LIVE_BROKER).with_for_update().one_or_none()
    if not account:
        raise LiveBrokerError("Live broker account is not initialized")
    if not account.unexplained_residual and not account.accounting_review_required:
        raise LiveBrokerError("No unresolved live accounting residual requires review")
    current_digest = _accounting_digest(db, account)
    refusals = ["Live accounting review evidence is stale"] if evidence_digest != current_digest else []
    if blockers := _review_blockers(db, account):
        refusals.append("Live accounting review cannot settle this halt: " + "; ".join(blockers))
    if refusals:
        raise LiveBrokerError("; ".join(refusals))
    accepted_fills = _external_fill_evidence(db, account)
    accepted_splits = _split_evidence(db, account)
    if accepted_fills or accepted_splits:
        _require_second_person(actor, secondary_actor, "Accepting external live fills or stock splits")
    now = datetime.now(UTC)
    account.accounting_review_required = False
    account.accounting_reviewed_at = now
    account.accounting_reviewed_by = actor
    account.accounting_review_reason = reason
    account.accounting_review_digest = current_digest
    account.unexplained_residual = False
    account.reconciliation_required = False
    account.status = "reconciled"
    account.halt_reason = None
    evidence = {
        "actor": actor,
        "secondary_actor": secondary_actor,
        "evidence_digest": current_digest,
        "accepted_external_fills": accepted_fills,
        "accepted_activities": accepted_splits,
    }
    _event(db, account, "accounting_review", "complete", reason, {**evidence, "reviewed_at": now.isoformat()})
    write_audit_log(
        db,
        event_type="live_broker",
        entity_type="live_account",
        entity_id=account.id,
        action="accounting_review",
        status="complete",
        message=reason,
        payload=evidence,
    )
    db.commit()
    return live_broker_status(db)


def _fresh_market_data(db: Session, symbol: str, reference_price: Decimal) -> dict:
    now = datetime.now(UTC)
    try:
        market = feed_status(db, symbol, now=now)
    except Exception as exc:
        raise LiveBrokerError("Live order blocked because approved current market data is unavailable") from exc
    if market.get("status") != "ready":
        raise LiveBrokerError(f"Live order blocked by stale or unavailable market data: {market.get('status')}")
    from app.services.intraday_data import MARKET_DATA_PROVIDER, MARKET_DATA_FEED_CLASS
    latest = db.query(IntradayBar).filter_by(
        symbol=symbol, timeframe="1m", provider=MARKET_DATA_PROVIDER,
        feed_class=MARKET_DATA_FEED_CLASS,
    ).order_by(IntradayBar.opened_at.desc()).first()
    configured_slippage = DEFAULT_RISK_RULES["max_live_slippage"]
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    if rule and isinstance(rule.value, dict):
        configured_slippage = rule.value.get("max_live_slippage", configured_slippage)
    max_slippage = Decimal(str(configured_slippage))
    deviation = (
        abs(reference_price - latest.close) / latest.close
        if latest is not None and latest.close > 0
        else Decimal("Infinity")
    )
    if latest is None or latest.close <= 0 or deviation > max_slippage:
        raise LiveBrokerError("Live order reference price is stale or outside the allowed deviation")
    bounds = session_bounds(now.astimezone(ZoneInfo("America/New_York")).date())
    if bounds is None or not (bounds[0] <= now < bounds[1]):
        raise LiveBrokerError("Live order is blocked outside the regular market session")
    provider_quote_time = market.get("exchange_timestamp")
    quote_time = _timestamp(provider_quote_time, latest.exchange_timestamp or latest.opened_at)
    quote_age = now - quote_time
    if provider_quote_time is not None and (quote_age < timedelta(0) or quote_age > MAX_QUOTE_AGE):
        raise LiveBrokerError("Live order is blocked because the latest approved quote is stale")
    return {
        "status": "pass",
        "symbol": symbol,
        "bar_time": latest.opened_at.isoformat(),
        "exchange_timestamp": _utc(quote_time).isoformat(),
        "quote_age_seconds": round(quote_age.total_seconds(), 3),
        "close": str(latest.close),
        "max_slippage": str(max_slippage),
    }


def _live_risk_gate(
    db: Session,
    account: LiveBrokerAccount,
    symbol: str,
    side: str,
    quantity: Decimal,
    reference_price: Decimal,
    *,
    recovery: bool = False,
) -> dict:
    rule = db.query(RiskRule).filter(RiskRule.is_active.is_(True)).order_by(RiskRule.id).first()
    values = DEFAULT_RISK_RULES | ((rule.value if rule else {}) or {})
    if bool(values.get("kill_switch_enabled", False)) and not recovery:
        raise LiveBrokerError("Live order blocked by the risk kill switch")
    pending = db.query(LiveBrokerOrder).filter(
        LiveBrokerOrder.account_id == account.id,
        LiveBrokerOrder.status.in_(NONTERMINAL),
    ).all()
    max_orders = int(values.get("max_live_open_orders", values.get("max_open_positions", 10)))
    if not recovery and len(pending) >= max_orders:
        raise LiveBrokerError("Live order count limit reached")
    notional = quantity * reference_price
    reserved_cash = sum((row.reserved_cash for row in pending if row.side == "buy"), Decimal("0"))
    available_buying_power = account.buying_power - reserved_cash
    if side == "buy" and notional > available_buying_power:
        raise LiveBrokerError("Live buy exceeds current buying power after pending reservations")
    position = db.query(LiveBrokerPosition).filter_by(account_id=account.id, symbol=symbol).one_or_none()
    if side == "sell" and (position is None or quantity > position.quantity):
        raise LiveBrokerError("Live sell exceeds reconciled long inventory")
    # The position is only as new as the last reconciliation. The flatten makes
    # this check itself, before it reserves anything.
    if side == "sell" and not recovery and (earlier := _earlier_sell(db, account, position)):
        raise LiveBrokerError(f"Live sell could sell the same shares twice: {earlier[1]}")
    positions = db.query(LiveBrokerPosition).filter_by(account_id=account.id).all()
    gross_exposure = sum((abs(row.market_value or Decimal("0")) for row in positions), Decimal("0"))
    pending_exposure = sum((row.quantity * (row.limit_price or row.reference_price) for row in pending if row.side == "buy"), Decimal("0"))
    if account.equity <= 0:
        raise LiveBrokerError("Live leverage cannot be evaluated without positive reconciled equity")
    risk_metrics = (account.raw_payload or {}).get("risk_metrics") if isinstance(account.raw_payload, dict) else None
    if not isinstance(risk_metrics, dict) and not recovery:
        raise LiveBrokerError("Live risk metrics evidence is unavailable")
    risk_metrics = risk_metrics or {}

    def metric(name: str) -> Decimal:
        value = risk_metrics.get(name)
        if value is None:
            raise LiveBrokerError(f"Live {name.replace('_', ' ')} evidence is unavailable")
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise LiveBrokerError(f"Live {name.replace('_', ' ')} evidence is invalid") from exc
        if not parsed.is_finite() or parsed < 0:
            raise LiveBrokerError(f"Live {name.replace('_', ' ')} evidence is invalid")
        return parsed

    max_total = Decimal(str(values.get("max_total_exposure", "1.0")))
    projected_exposure = gross_exposure + pending_exposure + (notional if side == "buy" else Decimal("0"))
    if not recovery and side == "buy" and projected_exposure > account.equity * max_total:
        raise LiveBrokerError("Live order exceeds the configured total exposure limit")
    max_exposure = Decimal(str(values.get("max_symbol_exposure", "0.10")))
    symbol_pending = sum(
        (row.quantity * (row.limit_price or row.reference_price)
         for row in pending if row.side == "buy" and row.symbol == symbol),
        Decimal("0"),
    )
    if not recovery and side == "buy" and (position.market_value if position else Decimal("0")) + symbol_pending + notional > account.equity * max_exposure:
        raise LiveBrokerError("Live buy exceeds the configured symbol exposure limit")
    leverage = projected_exposure / account.equity
    max_leverage = Decimal(str(values.get("max_live_leverage", max_total)))
    if not recovery and leverage > max_leverage:
        raise LiveBrokerError("Live leverage limit exceeded")
    if not recovery:
        daily_drawdown = metric("daily_drawdown")
        strategy_drawdown = metric("strategy_drawdown")
        daily_turnover = metric("daily_turnover")
        average_daily_volume = metric("average_daily_volume")
        if daily_drawdown > Decimal(str(values["max_daily_drawdown"])):
            raise LiveBrokerError("Live daily drawdown limit exceeded")
        if strategy_drawdown > Decimal(str(values["max_strategy_drawdown"])):
            raise LiveBrokerError("Live strategy drawdown limit exceeded")
        projected_turnover = daily_turnover + (notional / account.equity if side == "buy" else Decimal("0"))
        if projected_turnover > Decimal(str(values.get("max_live_turnover", "0.50"))):
            raise LiveBrokerError("Live turnover limit exceeded")
        liquidity_fraction = quantity / average_daily_volume
        if liquidity_fraction > Decimal(str(values.get("max_order_liquidity_fraction", "0.10"))):
            raise LiveBrokerError("Live order exceeds the configured liquidity participation limit")
    else:
        daily_drawdown = strategy_drawdown = daily_turnover = Decimal("0")
        average_daily_volume = Decimal("0")
        projected_turnover = Decimal("0")
        liquidity_fraction = Decimal("0")
    return {
        "status": "pass",
        "rule_id": rule.id if rule else None,
        "kill_switch_enabled": False,
        "leverage": str(leverage),
        "available_buying_power": str(available_buying_power),
        "pending_order_count": len(pending),
        "gross_exposure": str(gross_exposure),
        "max_total_exposure": str(max_total),
        "max_symbol_exposure": str(max_exposure),
        "daily_drawdown": str(daily_drawdown),
        "strategy_drawdown": str(strategy_drawdown),
        "daily_turnover": str(daily_turnover),
        "projected_turnover": str(projected_turnover),
        "average_daily_volume": str(average_daily_volume),
        "liquidity_fraction": str(liquidity_fraction),
    }


def _model_is_eligible(model: StockModelRegistry) -> bool:
    metadata = model.training_metadata if isinstance(model.training_metadata, dict) else {}
    if model.lifecycle_state in {"demoted", "retired"}:
        return False
    if metadata.get("live_eligible") is False:
        return False
    # Research artifacts explicitly carry this false marker.  Empty metadata
    # is retained as a compatibility path for already-bound legacy evidence;
    # it is still subject to the immutable live-safety lineage gate.
    if metadata and metadata.get("eligible_for_trading") is False and model.lifecycle_state not in {"paper_canary", "champion"}:
        return False
    return True


def _order_shape(order: LiveBrokerOrder) -> tuple:
    return (order.model_run_id, order.signal_id, order.risk_decision_id, order.actor, order.symbol, order.side,
            order.quantity, order.order_type, order.time_in_force, order.reference_price, order.limit_price)


def reserve_live_order(
    db: Session,
    *,
    symbol: str,
    side: str,
    quantity: Decimal,
    reference_price: Decimal,
    order_type: str,
    time_in_force: str,
    limit_price: Decimal | None,
    idempotency_key: str,
    model_run_id: str,
    signal_id: int,
    risk_decision_id: str,
    actor: str,
    request_id: str | None = None,
) -> LiveBrokerOrder:
    symbol, side, order_type, time_in_force = symbol.strip().upper(), side.strip().lower(), order_type.strip().lower(), time_in_force.strip().lower()
    if side not in {"buy", "sell"} or order_type not in ALLOWED_ORDER_TYPES or time_in_force not in ALLOWED_TIFS:
        raise LiveBrokerError("Live broker accepts only long buy/sell market or limit day orders")
    if order_type == "limit" and (limit_price is None or limit_price <= 0):
        raise LiveBrokerError("Live limit orders require a positive limit price")
    if not risk_decision_id.strip():
        raise LiveBrokerError("Live order requires a durable risk decision identifier")
    existing = db.query(LiveBrokerOrder).filter_by(idempotency_key=idempotency_key).one_or_none()
    if existing:
        candidate = (model_run_id, signal_id, risk_decision_id, actor, symbol, side, quantity, order_type, time_in_force, reference_price, limit_price)
        if _order_shape(existing) != candidate:
            raise LiveBrokerError("Idempotency key was reused with changed immutable order fields")
        return existing
    # Not rounded here: the caller chose this limit, and a buy rounded to a
    # valid tick could go out above it.
    if limit_price is not None and limit_price % price_tick(limit_price) != 0:
        raise LiveBrokerError("Live limit price allows at most two decimals at or above $1 and four below")
    safety = live_order_decision(db)
    if not safety.get("live_orders_allowed"):
        raise LiveBrokerError(safety.get("reason", "Live order execution is blocked by the live safety contract"))
    # The complete live safety result always contains pilot_launch.  Keeping
    # the explicit shape check preserves older isolated unit callers that mock
    # only the pre-pilot safety contract; production evaluations can never
    # omit this gate.
    if "pilot_launch" in safety.get("gates", {}):
        pilot = pilot_order_decision(
            db,
            symbol=symbol,
            side=side,
            quantity=quantity,
            reference_price=reference_price,
            order_type=order_type,
            time_in_force=time_in_force,
        )
        if not pilot.get("allowed"):
            raise LiveBrokerError(pilot.get("reason", "Live order is outside the controlled pilot"))
    account = db.query(LiveBrokerAccount).filter_by(broker=LIVE_BROKER).populate_existing().with_for_update().one_or_none()
    if not account or account.status != "reconciled" or account.reconciliation_required or account.unexplained_residual:
        raise LiveBrokerError("Live broker account must be reconciled and clear before reservation")
    if account.halt_reason == READING_AGAIN:
        raise LiveBrokerError(READING_AGAIN)
    if not account.source_timestamp or _utc(account.source_timestamp) < datetime.now(UTC) - MAX_ACCOUNT_AGE:
        raise LiveBrokerError("Live broker account snapshot is stale")
    model = db.get(StockModelRegistry, model_run_id)
    signal = db.get(StrategySignal, signal_id)
    if not model or not signal or signal.symbol.upper() != symbol:
        raise LiveBrokerError("Live order requires an existing model version and matching strategy signal")
    if not _model_is_eligible(model):
        raise LiveBrokerError("Live order requires an eligible, non-demoted model version")
    if str(signal.action or "").upper() != side.upper():
        raise LiveBrokerError("Live order side does not match the persisted strategy signal")
    data_gate = _fresh_market_data(db, symbol, reference_price)
    risk_gate = _live_risk_gate(db, account, symbol, side, quantity, reference_price)
    snapshot = db.query(LiveBrokerAccountSnapshot).filter_by(account_id=account.id).order_by(LiveBrokerAccountSnapshot.observed_at.desc()).first()
    if not snapshot:
        raise LiveBrokerError("Live order requires an account snapshot from reconciliation")
    reserved_cash = quantity * (limit_price or reference_price) if side == "buy" else Decimal("0")
    client_order_id = "lb-" + hashlib.sha256(f"{LIVE_BROKER}:{idempotency_key}".encode()).hexdigest()[:45]
    order = LiveBrokerOrder(
        account_id=account.id, account_snapshot_id=snapshot.id, model_run_id=model_run_id, signal_id=signal_id,
        risk_decision_id=risk_decision_id.strip(),
        risk_decision={"status": "pass", "evaluated_at": datetime.now(UTC).isoformat(), "safety": safety, "data": data_gate, "risk": risk_gate},
        actor=actor, request_id=request_id, idempotency_key=idempotency_key, client_order_id=client_order_id,
        symbol=symbol, side=side, quantity=quantity, order_type=order_type, time_in_force=time_in_force,
        reference_price=reference_price, reference_observed_at=datetime.now(UTC), limit_price=limit_price,
        reserved_cash=reserved_cash, status="reserved", source="live_control_room",
    )
    db.add(order)
    db.flush()
    _event(db, account, "order_reservation", "reserved", "Live order intent durably reserved before broker submission", {
        "order_id": order.id, "client_order_id": client_order_id, "model_run_id": model_run_id, "signal_id": signal_id,
        "risk_decision_id": risk_decision_id, "actor": actor, "request_id": request_id,
    })
    write_audit_log(db, event_type="live_broker", entity_type="live_order", entity_id=order.id, action="reserve", status="reserved",
                    message="Live order intent reserved before dispatch", payload={"client_order_id": client_order_id, "actor": actor, "request_id": request_id})
    db.commit()
    return db.get(LiveBrokerOrder, order.id)


class _Holdings(NamedTuple):
    """The broker's positions, and when it answered."""
    rows: list[dict]
    answered_at: float


def dispatch_live_order(
    db: Session, order_id: int, gateway: LiveBrokerGateway | None = None, *, holdings: _Holdings | None = None,
) -> LiveBrokerOrder:
    if holdings is None:
        source, status = db.query(LiveBrokerOrder.source, LiveBrokerOrder.status).filter_by(id=order_id).one()
        if source == FLATTEN_SOURCE and status == "reserved":
            gateway = gateway or AlpacaLiveClient()
            db.commit()  # no lock during the request, see _flatten_position
            holdings = _broker_holdings(gateway)
    # Another request may cancel or send the order during the wait for the lock,
    # and a session keeps the values it already has unless told otherwise.
    order, account = _locked_order(db, order_id)
    if order.status != "reserved":
        db.commit()
        return order
    safety = live_order_decision(db)
    recovery_order = order.source == FLATTEN_SOURCE and order.side == "sell"
    recovery_mode = safety.get("mode") == "emergency-stop"
    # One order without an answer halts the account. That must not strand the
    # other positions of an emergency flatten: each has its own shares, and
    # flatten_live_positions never repeats the uncertain sell itself.
    only_uncertain_order = (
        recovery_order and recovery_mode
        and account.status == "halted" and account.halt_reason == UNCERTAIN_SUBMISSION_REASON
    )
    if (
        (not safety.get("live_orders_allowed") and not (recovery_order and recovery_mode))
        or ((account.status != "reconciled" or account.reconciliation_required) and not only_uncertain_order)
        or account.unexplained_residual
    ):
        raise LiveBrokerError("Live order dispatch is no longer authorized by the live safety contract")
    if not recovery_order and account.halt_reason == READING_AGAIN:
        raise LiveBrokerError(READING_AGAIN)
    if not recovery_order and "pilot_launch" in safety.get("gates", {}):
        pilot = pilot_order_decision(
            db,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            reference_price=order.reference_price,
            order_type=order.order_type,
            time_in_force=order.time_in_force,
        )
        if not pilot.get("allowed"):
            raise LiveBrokerError(pilot.get("reason", "Live order is outside the controlled pilot"))
    if not account.source_timestamp or _utc(account.source_timestamp) < datetime.now(UTC) - MAX_ACCOUNT_AGE:
        raise LiveBrokerError("Live broker account snapshot became stale before dispatch")
    model = db.get(StockModelRegistry, order.model_run_id) if order.model_run_id else None
    signal = db.get(StrategySignal, order.signal_id) if order.signal_id else None
    if not recovery_order:
        if not model or not signal:
            raise LiveBrokerError("Live order lineage is incomplete at dispatch")
        if not _model_is_eligible(model):
            raise LiveBrokerError("Live order model is no longer eligible at dispatch")
        if str(signal.action or "").upper() != order.side.upper():
            raise LiveBrokerError("Live order signal side changed or no longer matches")
    data_gate = _fresh_market_data(db, order.symbol, order.reference_price)
    risk_gate = _live_risk_gate(
        db, account, order.symbol, order.side, order.quantity, order.reference_price,
        recovery=recovery_order,
    )
    if order.source == FLATTEN_SOURCE:
        # Last, because the locks and the checks above can take a while.
        _confirm_holdings(gateway or AlpacaLiveClient(), holdings, order.symbol, order.quantity)
    order.risk_decision = {**(order.risk_decision or {}), "dispatch_evaluated_at": datetime.now(UTC).isoformat(), "dispatch_data": data_gate, "dispatch_risk": risk_gate}
    order.status, order.submission_attempted_at = "submitting", datetime.now(UTC)
    db.commit()
    gateway = gateway or AlpacaLiveClient()
    payload = {"symbol": order.symbol, "qty": str(order.quantity), "side": order.side, "type": order.order_type,
               "time_in_force": order.time_in_force, "client_order_id": order.client_order_id}
    if order.limit_price is not None:
        # Exactly the stored price, without the column's trailing zeros
        # ("656.33", not "656.33000000"): reconciliation halts on any other.
        payload["limit_price"] = format(order.limit_price.normalize(), "f")
    try:
        raw = gateway.submit_order(payload)
        broker_id = str(raw.get("id") or "").strip()
        status = str(raw.get("status") or "").lower()
        if not broker_id or status not in NONTERMINAL | TERMINAL or status == "unknown":
            raise LiveBrokerUnavailable("Live broker returned an unknown order status or no identifier")
        account = _locked_account(db, order.account_id)
        order = db.get(LiveBrokerOrder, order_id, populate_existing=True)
        order.submitted_at = datetime.now(UTC)
        if order.status == "submitting":  # else a reconciliation has booked a newer state
            order.broker_order_id, order.status, order.raw_payload = broker_id, status, raw
        _event(db, account, "order_submission", status, "Live broker reported one order submission", {"order_id": order.id, "broker_order_id": broker_id})
        write_audit_log(db, event_type="live_broker", entity_type="live_order", entity_id=order.id, action="submit", status=status,
                        message="Live broker reported order submission", payload={"broker_order_id": broker_id, "request_id": order.request_id})
        db.commit()
    except LiveOrderRefused as exc:
        db.rollback()
        account = _locked_account(db, order.account_id)
        order = db.get(LiveBrokerOrder, order_id, populate_existing=True)
        # When it was answered: a sell after this one waits for a newer reading.
        order.submitted_at = datetime.now(UTC)
        if order.status == "submitting":
            order.status, order.reserved_cash, order.uncertain_submission = "rejected", Decimal("0"), False
            message = "Live broker refused the order; nothing was accepted"
        else:
            # A reconciliation found the refused order at the broker. Its state
            # stays, and the account halts: the two answers contradict each other.
            message = f"Live broker refused an order it also reports as {order.status}"
            _halt(account, UNCERTAIN_SUBMISSION_REASON)
        refusal = {"http_status": exc.status_code, "broker_code": exc.broker_code}
        _event(db, account, "order_submission", order.status, message, {
            "order_id": order.id, "client_order_id": order.client_order_id, **refusal})
        write_audit_log(db, event_type="live_broker", entity_type="live_order", entity_id=order.id, action="submit", status=order.status,
                        message=message, payload={"request_id": order.request_id, **refusal})
        db.commit()
    except Exception as exc:
        db.rollback()
        account = _locked_account(db, order.account_id)
        order = db.get(LiveBrokerOrder, order_id, populate_existing=True)
        if order.status != "submitting":
            # A reconciliation found the order at the broker meanwhile.
            db.rollback()
            return order
        order.status, order.uncertain_submission = "unknown", True
        _halt(account, UNCERTAIN_SUBMISSION_REASON)
        _event(db, account, "order_submission", "unknown", account.halt_reason, {"order_id": order.id, "error_class": type(exc).__name__})
        write_audit_log(db, event_type="live_broker", entity_type="live_order", entity_id=order.id, action="submit", status="unknown",
                        message=account.halt_reason, payload={"request_id": order.request_id, "error_class": type(exc).__name__})
        db.commit()
    return db.get(LiveBrokerOrder, order_id)


def _release_unsent_flatten(db: Session, order_id: int, reason: str) -> None:
    """Cancel a flatten reservation the broker never saw.

    Left reserved, it would be missing at the broker in the next reconciliation
    (which halts the account), and could be sent later at an old price.
    Dispatch takes the same locks, so an order is either released here or sent
    there, never both.
    """
    order, account = _locked_order(db, order_id)
    if order.status == "reserved" and order.submission_attempted_at is None:
        order.status = "canceled"
        _event(db, account, "order_reservation", "released", reason,
               {"order_id": order.id, "client_order_id": order.client_order_id})
    db.commit()


def _earlier_sell(db: Session, account: LiveBrokerAccount, position: LiveBrokerPosition) -> tuple[LiveBrokerOrder, str] | None:
    """An earlier sell after which selling this position now could sell the same shares twice."""
    sells = db.query(LiveBrokerOrder).filter_by(
        account_id=account.id, symbol=position.symbol, side="sell",
    ).order_by(LiveBrokerOrder.id.desc()).all()
    # A reservation of the ordinary order path was never sent. Dispatch makes this
    # check again for ordinary sells, and emergency-stop does not dispatch them.
    sells = [row for row in sells if row.submission_attempted_at or row.broker_order_id or row.source == FLATTEN_SOURCE]
    for order in sells:
        if order.status in NONTERMINAL:
            return order, f"sell order #{order.id} for {format(order.quantity.normalize(), 'f')} is not confirmed closed at the broker ({order.status})"
    for order in sells:
        if order.submission_attempted_at is None:
            continue
        # A rejected sell counts too: only the broker's own list proves that nothing was sold.
        sent_at = max(_utc(value) for value in (order.submission_attempted_at, order.submitted_at) if value)
        if account.source_timestamp is None or sent_at >= _utc(account.source_timestamp):
            return order, f"positions were not read again since sell order #{order.id} ({order.status}); reconcile first"
        # Positions are read before orders, so an order can show a fill the
        # position does not. The fill is then missing from the ledger as well.
        reported = _decimal((order.raw_payload or {}).get("filled_qty") or 0, "filled quantity")
        booked = sum((row.quantity for row in db.query(LiveBrokerFill).filter_by(
            account_id=account.id, broker_order_id=order.broker_order_id).all()), Decimal("0"))
        if reported > booked:
            return order, f"the ledger does not hold every fill of sell order #{order.id} yet; reconcile first"
    return None


def _broker_holdings(gateway: LiveBrokerGateway) -> _Holdings:
    """The broker's positions, asked for twice when the first request fails quickly."""
    error: Exception | None = None
    for last in (False, True):
        asked_at = time.monotonic()
        try:
            rows = gateway.positions()
            if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                return _Holdings(rows, time.monotonic())
        except Exception as exc:
            error = exc
        # A request that timed out is not repeated: the other positions wait.
        if last or time.monotonic() - asked_at > 5:
            break
        time.sleep(0.5)
    raise LiveBrokerError("what the broker holds now could not be read; nothing was sent") from error


def _position_symbol(row: dict) -> str:
    return str(row.get("symbol") or "").strip().upper()


def _require_broker_holds(holdings: _Holdings, symbol: str, quantity: Decimal) -> None:
    """Refuse a flatten sell of more shares than the broker says are free to sell now.

    The ledger knows only its own sells. Since its last reconciliation the
    shares may have been sold outside it, and selling them again would open a
    short position. Another deployment can still sell between this answer and
    the order; only an account that may not go short rules that out.
    """
    raw = next((row for row in holdings.rows if _position_symbol(row) == symbol), {})
    try:
        held = _decimal(raw.get("qty") or 0, "position quantity", nonnegative=False)
        if str(raw.get("side") or "long").lower() != "long":
            held = -abs(held)
        # Without the shares that open sell orders already hold.
        free = held if raw.get("qty_available") is None else min(
            held, _decimal(raw["qty_available"], "available quantity", nonnegative=False))
    except LiveBrokerError as exc:
        raise LiveBrokerError("what the broker holds now could not be read; nothing was sent") from exc
    if free < quantity:
        raise LiveBrokerError(
            f"the broker has {format(free.normalize(), 'f')} shares free to sell, "
            f"the ledger {format(quantity.normalize(), 'f')}; reconcile first")


def _confirm_holdings(gateway: LiveBrokerGateway, holdings: _Holdings, symbol: str, quantity: Decimal) -> _Holdings:
    """``_require_broker_holds`` on a current answer, which is returned.

    An answer that is too old, or that shows too few shares, may have been
    overtaken while this waited for the account. The broker is then asked once
    more, with the account locked. Slow checks must not keep an emergency sell
    from going out.
    """
    if time.monotonic() - holdings.answered_at <= MAX_HOLDINGS_AGE_SECONDS:
        try:
            _require_broker_holds(holdings, symbol, quantity)
            return holdings
        except LiveBrokerError:
            pass
    holdings = _broker_holdings(gateway)
    _require_broker_holds(holdings, symbol, quantity)
    return holdings


def _sellable_quantity(position: LiveBrokerPosition) -> Decimal:
    """The position in the eight decimals an order has, never rounded up.

    The broker reports up to nine and the column rounds to the nearest, so the
    column can show more than is held.
    """
    reported = _decimal((position.raw_payload or {}).get("qty", position.quantity), "position quantity")
    return min(position.quantity, reported).quantize(QUANTITY_STEP, rounding=ROUND_DOWN)


def _reported_filled(order: LiveBrokerOrder) -> Decimal:
    return _decimal((order.raw_payload or {}).get("filled_qty") or 0, "filled quantity")


def _bought(order: LiveBrokerOrder, unreadable: str) -> Decimal:
    try:
        return _reported_filled(order)
    except LiveBrokerError:
        return Decimal(unreadable)


def _open_buys(db: Session, account_id: int) -> list[LiveBrokerOrder]:
    """Buys the broker may still fill. A reserved one was never sent, and emergency-stop sends none."""
    return db.query(LiveBrokerOrder).filter(
        LiveBrokerOrder.account_id == account_id, LiveBrokerOrder.side == "buy",
        LiveBrokerOrder.status.in_(NONTERMINAL), LiveBrokerOrder.status != "reserved",
    ).order_by(LiveBrokerOrder.id).populate_existing().all()


def _left_after_flatten(
    db: Session, account_id: int, holdings: _Holdings | None, buys_before: dict[int, Decimal] | None, positions: list[dict],
) -> list[dict]:
    """What a flatten did not sell because the ledger did not hold it.

    ``holdings`` is what the broker held when the flatten started. A reading
    after the sells could still show shares that were just sold.
    ``buys_before`` are the buys open then, with what had filled of them.
    """
    unread = {"order_id": None, "symbol": None,
              "error": "what the broker holds could not be read, so shares the ledger does not know may remain"}
    left = []
    offered = {row["symbol"]: Decimal(row["quantity"] or 0) for row in positions}
    try:
        held_before = {_position_symbol(row): _decimal(row.get("qty"), "position quantity", nonnegative=False)
                       for row in holdings.rows} if holdings else None
    except LiveBrokerError:
        held_before = None
    if held_before is None:
        left.append(unread)
    for symbol, held in sorted((held_before or {}).items()):
        surplus = held - offered.get(symbol, Decimal("0"))
        if held < 0:
            left.append({"order_id": None, "symbol": symbol, "error": "the broker holds a short position; it was not touched"})
        elif surplus >= QUANTITY_STEP:
            left.append({"order_id": None, "symbol": symbol,
                         "error": f"the broker held {format(surplus.normalize(), 'f')} more shares than the ledger; "
                                  "reconcile, then flatten again"})
    if buys_before is None:
        left.append({"order_id": None, "symbol": None,
                     "error": "the open buys could not be read at the start, so one may have added shares"})
    still_open = _open_buys(db, account_id)
    for order in still_open:
        left.append({"order_id": order.id, "symbol": order.symbol,
                     "error": f"buy order #{order.id} is not confirmed closed at the broker ({order.status}) "
                              "and can still add shares; cancel it, reconcile, then flatten again"})
    for order_id in sorted(set(buys_before or {}) - {order.id for order in still_open}):
        order = db.get(LiveBrokerOrder, order_id, populate_existing=True)
        if _bought(order, "Infinity") > buys_before[order_id]:
            left.append({"order_id": order.id, "symbol": order.symbol,
                         "error": f"buy order #{order.id} filled during the flatten; reconcile, then flatten again"})
    return left


def _reserve_flatten(db: Session, account: LiveBrokerAccount, position: LiveBrokerPosition, *, actor: str, reason: str) -> LiveBrokerOrder:
    """Reserve one new sell of the whole position. The caller holds the account row.

    Every attempt gets its own random id, saved before the order is sent. It
    used to be counted from the earlier sells in this ledger. A ledger that
    misses one (rebuilt, or a second one on the same broker account) counted to
    an id the broker already knew: the sell was refused, and the next
    reconciliation booked the earlier order's fill as this one's.
    """
    if position.current_price is None or position.current_price <= 0:
        raise LiveBrokerError("no current broker price")
    limit_price = broker_limit_price("sell", position.current_price)
    quantity = _sellable_quantity(position)
    if limit_price <= 0:
        raise LiveBrokerError("the current broker price is below the smallest price an order can have")
    attempt_id = uuid4().hex
    order = LiveBrokerOrder(
        account_id=account.id,
        model_run_id=None,
        signal_id=None,
        risk_decision_id=f"recovery:{attempt_id[:24]}",
        risk_decision={"status": "recovery", "actor": actor, "reason": reason},
        actor=actor,
        idempotency_key=f"live-recovery-flatten:{attempt_id}",
        client_order_id=f"lb-{attempt_id}",
        symbol=position.symbol,
        side="sell",
        quantity=quantity,
        order_type="limit",
        time_in_force="day",
        reference_price=position.current_price,
        reference_observed_at=datetime.now(UTC),
        limit_price=limit_price,
        reserved_cash=Decimal("0"),
        status="reserved",
        source=FLATTEN_SOURCE,
    )
    db.add(order)
    db.flush()
    _event(db, account, "order_reservation", "reserved", "Live flatten sell reserved before broker submission", {
        "order_id": order.id, "client_order_id": order.client_order_id, "symbol": order.symbol,
        "quantity": str(order.quantity), "actor": actor,
    })
    return order


def _flatten_outcome(order: LiveBrokerOrder, quantity: Decimal) -> str:
    """What one sell order did for a position of ``quantity``."""
    if order.status in {"reserved", "submitting", "unknown"}:
        return "unknown"
    if order.status in NONTERMINAL:
        return "submitted" if order.quantity >= quantity else "not_sold"
    if order.status == "filled":
        return "sold" if order.quantity >= quantity else "partly_sold"
    try:
        filled = _reported_filled(order)
    except LiveBrokerError:
        return "unknown"
    return "partly_sold" if filled > 0 else "not_sold"


def _flatten_position(
    db: Session, account_id: int, symbol: str, *, actor: str, reason: str, gateway: LiveBrokerGateway,
    holdings: _Holdings | None = None,
) -> dict | None:
    """Reserve and send one sell. A failure is this position's own result, never an exception."""
    order_id, quantity, why = None, None, None
    try:
        if holdings is None:
            # Before the reservation, and without a lock. While it is reserved,
            # another flatten would release the sell and start over; and a
            # reconciliation waiting for the account would get it exactly
            # while the sell is on its way.
            db.commit()
            holdings = _broker_holdings(gateway)
        account = db.query(LiveBrokerAccount).filter_by(id=account_id).populate_existing().with_for_update().one()
        position = db.query(LiveBrokerPosition).filter_by(
            account_id=account_id, symbol=symbol).populate_existing().with_for_update().one_or_none()
        quantity = _sellable_quantity(position) if position is not None else Decimal("0")
        if quantity <= 0:
            db.commit()
            return None
        earlier = _earlier_sell(db, account, position)
        if earlier:
            order_id, why = earlier[0].id, earlier[1]
            db.commit()
        else:
            holdings = _confirm_holdings(gateway, holdings, symbol, quantity)
            order_id = _reserve_flatten(db, account, position, actor=actor, reason=reason).id
            db.commit()
            try:
                dispatch_live_order(db, order_id, gateway=gateway, holdings=holdings)
            except Exception as exc:
                db.rollback()
                why = _flatten_error(symbol, exc)
                _release_unsent_flatten(db, order_id, f"Flatten sell was not sent: {why}")
    except Exception as exc:  # the other positions must still be sold
        db.rollback()
        why = why or _flatten_error(symbol, exc)
    # Without proof of the order's state the outcome is unknown, never "not sold".
    outcome, status = ("unknown" if order_id is not None else "not_sold"), None
    try:
        order = db.get(LiveBrokerOrder, order_id, populate_existing=True) if order_id is not None else None
        if order is not None:
            outcome, status = _flatten_outcome(order, quantity), order.status
            if why is None and status == "canceled" and order.submission_attempted_at is None:
                why = "another flatten released this sell before it was sent, and sells the position itself"
    except Exception as exc:
        db.rollback()
        why = why or _flatten_error(symbol, exc)
    if why is None and outcome == "unknown":
        why = "the broker did not confirm the order"
    elif why is None and outcome in {"not_sold", "partly_sold"}:
        why = f"the broker order ended as {status}"
    return {
        "symbol": symbol,
        "quantity": str(quantity) if quantity is not None else None,
        "outcome": outcome,
        "order_id": order_id,
        "order_status": status,
        "reason": why,
    }


def _flatten_error(symbol: str, exc: Exception) -> str:
    if isinstance(exc, LiveBrokerError):
        return str(exc)
    logger.error("live flatten of %s failed", symbol, exc_info=exc)
    return f"unexpected error ({type(exc).__name__})"


def flatten_live_positions(
    db: Session,
    *,
    actor: str,
    reason: str,
    gateway: LiveBrokerGateway | None = None,
) -> dict:
    """Enter emergency-stop, then sell each live position on its own.

    ``positions`` holds one result per position: ``sold``, ``partly_sold``,
    ``submitted`` (open at the broker), ``unknown`` (never repeated until a
    reconciliation shows its end) or ``not_sold``, with the reason.
    ``dispatched_order_ids`` are the sells the broker reported filled.
    The status is ``flattened`` only when every sell filled, the broker held
    nothing the ledger lacks, and no buy was or is open; ``failures`` names the rest.
    """
    actor, reason = actor.strip(), reason.strip()
    if not actor or len(reason) < 3:
        raise LiveBrokerError("Live flatten requires an explicit actor and reason")
    from app.services.live_safety import ensure_live_safety_state, transition_live_safety

    safety_state = ensure_live_safety_state(db)
    if safety_state.mode in {"canary-live", "approved-live"}:
        transition_live_safety(
            db,
            target_mode="emergency-stop",
            actor=actor,
            reason=reason,
            evidence={"action": "flatten_live_positions"},
        )
        # The stop stands on its own, also if nothing can be sold below. And it
        # wrote an audit entry, whose lock must not be held while the account is
        # awaited: the answer to an order takes them the other way round.
        db.commit()
    elif safety_state.mode != "emergency-stop":
        raise LiveBrokerError("Live flatten requires canary-live, approved-live, or emergency-stop mode")
    account = db.query(LiveBrokerAccount).filter_by(broker=LIVE_BROKER).with_for_update().one_or_none()
    if not account or account.status != "reconciled" or account.reconciliation_required or account.unexplained_residual:
        raise LiveBrokerError("Live account must be reconciled before an emergency flatten")
    account_id = account.id
    symbols = [row.symbol for row in db.query(LiveBrokerPosition.symbol).filter(
        LiveBrokerPosition.account_id == account_id,
        LiveBrokerPosition.quantity > 0,
    ).order_by(LiveBrokerPosition.symbol).all()]
    _event(db, account, "flatten", "started", reason, {"actor": actor, "symbols": symbols})
    db.commit()
    gateway = gateway or AlpacaLiveClient()
    # Every symbol: one that is no longer held is not visited below, and its
    # leftover would block ordinary sells once it is bought again.
    for (leftover,) in db.query(LiveBrokerOrder.id).filter_by(
        account_id=account_id, source=FLATTEN_SOURCE, status="reserved").all():
        try:
            _release_unsent_flatten(db, leftover, "Unsent flatten sell released by a new flatten")
        except Exception:  # it blocks only its own symbol; the others must still be sold
            db.rollback()
            logger.exception("unsent live flatten sell %s was not released", leftover)
    buys_before: dict[int, Decimal] | None = None
    try:
        buys_before = {order.id: _bought(order, "0") for order in _open_buys(db, account_id)}
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("the open live buys could not be read before the flatten")
    try:
        holdings = _broker_holdings(gateway)
    except LiveBrokerError:
        holdings = None  # each sell asks again for itself
    results = [_flatten_position(db, account_id, symbol, actor=actor, reason=reason, gateway=gateway,
                                 holdings=holdings if index == 0 else None)
               for index, symbol in enumerate(symbols)]
    positions = [row for row in results if row]
    try:
        left = _left_after_flatten(db, account_id, holdings, buys_before, positions)
    except Exception:  # the sells went out; their results must still be told
        db.rollback()
        logger.exception("what a live flatten left could not be read")
        left = [{"order_id": None, "symbol": None, "error": "what is left could not be checked; reconcile, then look again"}]
    complete = not left and all(row["outcome"] == "sold" for row in positions)
    _event(db, db.get(LiveBrokerAccount, account_id), "flatten", "complete" if complete else "incomplete", reason,
           {"actor": actor, "positions": positions, "left": left})
    db.commit()
    return {
        "mode": "live",
        "status": "flattened" if complete else "halted",
        "actor": actor,
        "reason": reason,
        "positions": positions,
        "reserved_order_ids": [row["order_id"] for row in positions if row["order_id"] is not None],
        "dispatched_order_ids": [row["order_id"] for row in positions if row["outcome"] == "sold"],
        "unresolved_order_ids": [row["order_id"] for row in positions if row["outcome"] in {"submitted", "unknown"}],
        "failures": [
            {"order_id": row["order_id"], "symbol": row["symbol"], "error": row["reason"]}
            for row in positions if row["outcome"] in {"not_sold", "partly_sold"}
        ] + left,
    }


def cancel_live_order(db: Session, order_id: int, *, actor: str, reason: str, gateway: LiveBrokerGateway | None = None) -> LiveBrokerOrder:
    if len(reason.strip()) < 3:
        raise LiveBrokerError("Live cancellation requires a non-empty reason")
    order, account = _locked_order(db, order_id)
    if order.status in TERMINAL:
        return order
    if order.status == "pending_cancel":
        # The first cancellation request is still in flight at the broker.
        # Repeating it cannot improve certainty and may create provider races.
        return order
    if order.status in {"submitting", "unknown"} or order.uncertain_submission:
        raise LiveBrokerError("Uncertain live submission requires broker reconciliation before cancellation")
    if not order.broker_order_id:
        order.status = "canceled"
        db.commit()
        return order
    order.status = "pending_cancel"
    _event(db, account, "order_cancel", "pending", reason, {"order_id": order.id, "actor": actor})
    db.commit()
    try:
        (gateway or AlpacaLiveClient()).cancel_order(order.broker_order_id)
    except Exception as exc:
        db.expire_all()
        account = _locked_account(db, account.id)
        _halt(account, "Live cancellation outcome is uncertain; reconciliation is required")
        _event(db, account, "order_cancel", "unknown", account.halt_reason, {"order_id": order.id, "error_class": type(exc).__name__})
        write_audit_log(
            db, event_type="live_broker", entity_type="live_order", entity_id=order.id,
            action="cancel", status="unknown", message=account.halt_reason,
            payload={"actor": actor, "request_id": order.request_id, "error_class": type(exc).__name__},
        )
        db.commit()
        raise LiveBrokerError(account.halt_reason) from exc
    db.expire_all()
    account = _locked_account(db, account.id)
    order = db.get(LiveBrokerOrder, order_id)
    _event(db, account, "order_cancel", "requested", reason, {"order_id": order.id, "actor": actor})
    write_audit_log(
        db, event_type="live_broker", entity_type="live_order", entity_id=order.id,
        action="cancel", status="requested", message=reason,
        payload={"actor": actor, "request_id": order.request_id},
    )
    db.commit()
    return order


def settle_unreceived_live_order(
    db: Session,
    order_id: int,
    *,
    actor: str,
    secondary_actor: str | None,
    reason: str,
    gateway: LiveBrokerGateway | None = None,
) -> LiveBrokerOrder:
    """Close an order whose submission got no answer and that the broker never received.

    Two people decide it, and only on the broker's evidence: a successful
    reconciliation well after the attempt missed the order, and now both the
    complete order list and the lookup by client order id do not have it. An
    error is no evidence. The halt stays until its own review, and an order
    that turns up later halts the account again.
    """
    actor, reason, secondary_actor = actor.strip(), reason.strip(), (secondary_actor or "").strip() or None
    if not actor or len(reason) < 3:
        raise LiveBrokerError("Settling a live order requires an explicit actor and reason")
    _require_second_person(actor, secondary_actor, "Declaring a live order never received")
    order, account = _locked_order(db, order_id)
    if (
        order.status not in {"unknown", "submitting"} or order.broker_order_id
        or order.source == "broker_import" or order.submission_attempted_at is None
    ):
        raise LiveBrokerError("Only a submitted live order without an answer can be declared never received")
    latest = _latest_reconciliation(db, account)
    if latest is None or order.client_order_id not in (latest.payload or {}).get("orders_not_found", []):
        raise LiveBrokerError("The latest reconciliation did not succeed or did not miss this live order")
    attempted_at, reconciled_at = _utc(order.submission_attempted_at), _utc(account.last_reconciled_at)
    if reconciled_at < attempted_at + UNRECEIVED_ORDER_MIN_AGE:
        minutes = int(UNRECEIVED_ORDER_MIN_AGE.total_seconds() // 60)
        raise LiveBrokerError(
            f"The live order may still arrive; a reconciliation at least {minutes} minutes after the attempt must miss it")
    gateway = gateway or AlpacaLiveClient()
    try:
        exists = gateway.order_by_client_id(order.client_order_id) is not None or any(
            str(row.get("client_order_id") or "") == order.client_order_id for row in gateway.orders())
    except Exception as exc:
        raise LiveBrokerError("The broker did not confirm that it has no such live order") from exc
    if exists:
        raise LiveBrokerError("The broker has this order; reconcile the live account instead")
    evidence = {
        "actor": actor,
        "secondary_actor": secondary_actor,
        "order_id": order.id,
        "client_order_id": order.client_order_id,
        "previous_status": order.status,
        "submission_attempted_at": attempted_at.isoformat(),
        "last_reconciled_at": reconciled_at.isoformat(),
    }
    # The status of an order the broker did not take, so that no caller needs to
    # know another one. The ledger event says how it was established.
    order.status, order.uncertain_submission, order.reserved_cash = "rejected", False, Decimal("0")
    _event(db, account, "order_not_received", "complete", reason, evidence)
    write_audit_log(
        db, event_type="live_broker", entity_type="live_order", entity_id=order.id,
        action="not_received", status="complete", message=reason, payload=evidence,
    )
    db.commit()
    return db.get(LiveBrokerOrder, order_id)


def live_broker_status(db: Session) -> dict:
    account = db.query(LiveBrokerAccount).filter_by(broker=LIVE_BROKER).one_or_none()
    base = {"mode": "live", "broker": LIVE_BROKER, "live_trading_enabled": False, "orders_allowed": False, "account": None, "orders": [], "positions": [], "fills": [], "activities": []}
    if not account:
        return base | {"status": "uninitialized", "reason": "Live broker reconciliation has not imported an account"}
    safety = live_order_decision(db)
    review_required = account.accounting_review_required or account.unexplained_residual
    review_blockers = _review_blockers(db, account) if review_required else []
    money = lambda value: str(value) if value is not None else None
    return base | {
        "status": account.status, "live_trading_enabled": bool(safety.get("live_orders_allowed")),
        "orders_allowed": bool(safety.get("live_orders_allowed")) and account.status == "reconciled"
        and not account.reconciliation_required and account.halt_reason != READING_AGAIN,
        "reason": account.halt_reason or safety.get("reason"), "safety": safety,
        "account": {"broker": account.broker, "account_id": account.broker_account_id, "environment": account.environment,
                    "cash": money(account.cash), "buying_power": money(account.buying_power), "equity": money(account.equity),
                    "status": account.status, "reconciliation_required": account.reconciliation_required,
                    "unexplained_residual": account.unexplained_residual,
                    "accounting_review_required": account.accounting_review_required,
                    # What a review has to confirm now; the digest of the last
                    # completed review is accounting_review_digest. It is not
                    # offered while a review could not settle the halt.
                    "accounting_review_evidence_digest": (
                        _accounting_digest(db, account) if review_required and not review_blockers else None
                    ),
                    "accounting_review_blockers": review_blockers,
                    # Accepting these takes a second approver.
                    "accounting_review_external_fills": (
                        _external_fill_evidence(db, account) if review_required else []
                    ),
                    "accounting_review_activities": _split_evidence(db, account) if review_required else [],
                    "accounting_reviewed_at": account.accounting_reviewed_at.isoformat() if account.accounting_reviewed_at else None,
                    "accounting_reviewed_by": account.accounting_reviewed_by,
                    "accounting_review_digest": account.accounting_review_digest,
                    "last_reconciled_at": account.last_reconciled_at.isoformat() if account.last_reconciled_at else None},
        "positions": [{"symbol": row.symbol, "quantity": money(row.quantity), "current_price": money(row.current_price), "market_value": money(row.market_value)} for row in db.query(LiveBrokerPosition).filter_by(account_id=account.id).order_by(LiveBrokerPosition.symbol).all()],
        "orders": [{"id": row.id, "client_order_id": row.client_order_id, "broker_order_id": row.broker_order_id, "symbol": row.symbol, "side": row.side,
                    "quantity": money(row.quantity), "status": row.status, "model_run_id": row.model_run_id, "signal_id": row.signal_id,
                    "risk_decision_id": row.risk_decision_id, "actor": row.actor, "idempotency_key": row.idempotency_key, "uncertain_submission": row.uncertain_submission}
                   for row in db.query(LiveBrokerOrder).filter_by(account_id=account.id).order_by(LiveBrokerOrder.created_at.desc()).limit(200).all()],
        "fills": [{"broker_activity_id": row.broker_activity_id, "broker_order_id": row.broker_order_id, "symbol": row.symbol, "side": row.side,
                   "quantity": money(row.quantity), "price": money(row.price), "fee": money(row.fee), "filled_at": row.filled_at.isoformat()} for row in db.query(LiveBrokerFill).filter_by(account_id=account.id).order_by(LiveBrokerFill.filled_at.desc()).limit(200).all()],
        "activities": [{"broker_activity_id": row.broker_activity_id, "activity_type": row.activity_type, "occurred_at": row.occurred_at.isoformat()} for row in db.query(LiveBrokerActivity).filter_by(account_id=account.id).order_by(LiveBrokerActivity.occurred_at.desc()).limit(200).all()],
    }
