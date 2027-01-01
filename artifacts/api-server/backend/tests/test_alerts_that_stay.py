"""Alerts that never closed, warned once and never again, or were never sent."""
from datetime import timedelta
from decimal import Decimal
from email import message_from_bytes
from email.policy import default
from typing import ClassVar
from unittest.mock import patch

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.config import settings
from app.models import Notification, NotificationDelivery, StockPaperRecoveryEvent
from app.models.stock_paper import StockPaperAccount, StockPaperOrder
from app.services import alert_delivery
from app.services import auto_revalidation as auto
from app.services.notifications import (
    acknowledge_notification,
    create_notification,
    trading_blocking_critical_filter,
)
from app.services.stock_paper_ledger import (
    alert_repeated_order_rejects,
    reconcile_stock_paper_account,
)
from tests.test_auto_revalidation import NOW, _pause, _real_gates, _run, db  # noqa: F401
from tests.test_stock_paper_ledger import FakeAlpaca


def _blocking(session):
    session.expire_all()
    return session.scalars(select(Notification).where(trading_blocking_critical_filter())).all()


def test_a_second_pause_loop_warns_again(db):  # noqa: F811
    _pause(db)
    for index in range(settings.paper_auto_revalidation_max_per_day):
        db.add(StockPaperRecoveryEvent(action="resume", status="revalidated", actor=auto.AUTO_REVALIDATION_ACTOR,
                                       reason="earlier", event_sha256=f"{index:064d}", payload={}))
    db.commit()
    assert _run(db)[0]["status"] == "budget_exhausted"
    warned = db.query(Notification).filter_by(category=auto.BUDGET_CATEGORY)
    assert [row.status for row in warned] == ["open"]
    # A day later the budget is free again and the bot re-arms: that loop is over.
    db.query(StockPaperRecoveryEvent).filter_by(actor=auto.AUTO_REVALIDATION_ACTOR).update(
        {"created_at": NOW - timedelta(days=2)})
    db.commit()
    reconcile_stock_paper_account(db, FakeAlpaca())
    assert _real_gates(db)["status"] == "resumed"
    _real_gates(db)
    db.expire_all()
    assert [row.status for row in warned] == ["resolved"]  # so the next loop can warn


def _reject(session, count, *, at):
    account = session.query(StockPaperAccount).one()
    for index in range(count):
        session.add(StockPaperOrder(
            account_id=account.id, client_order_id=f"r-{at.timestamp()}-{index}", symbol="SPY", side="buy",
            quantity=Decimal(1), order_type="limit", time_in_force="day", limit_price=Decimal(1),
            reserved_cash=Decimal(0), status="rejected", source="scheduled_paper", created_at=at, updated_at=at))
    session.commit()
    return account


def test_repeated_rejects_warn_again_after_a_quiet_day(db):  # noqa: F811
    account = _reject(db, 3, at=NOW - timedelta(hours=1))
    assert alert_repeated_order_rejects(db, account, NOW)["alerted"] is True
    notes = db.query(Notification).filter_by(source="stock_paper_order_rejects").order_by(Notification.id)
    acknowledge_notification(db, notes.one().id)
    assert alert_repeated_order_rejects(db, account, NOW)["alerted"] is False  # acknowledged is not a new alert
    later = NOW + timedelta(days=3)
    assert alert_repeated_order_rejects(db, account, later) is None
    db.commit()
    assert notes.one().status == "resolved"
    _reject(db, 3, at=later)
    assert alert_repeated_order_rejects(db, account, later)["alerted"] is True
    assert [row.status for row in notes] == ["resolved", "open"]


@pytest.fixture
def webhook():
    with patch.object(settings, "alert_webhook_url", SecretStr("https://alerts.example.test/hook")):
        yield


def test_an_alert_that_turns_critical_is_sent(db, webhook):  # noqa: F811
    queue = lambda severity, minute: alert_delivery.queue_external_alert(
        db, severity=severity, title="Feed", message="x", dedupe_key="k", now=NOW + timedelta(minutes=minute))
    assert len(queue("warning", 0)) == 1
    assert queue("warning", 1) == []
    assert [row.severity for row in queue("critical", 2)] == ["critical"]
    assert queue("critical", 3) == [] and queue("warning", 4) == []


def test_the_digest_lists_an_acknowledged_alert_that_still_blocks_buys(db):  # noqa: F811
    note = create_notification(db, category="broker", severity="critical", source="broker_safety",
                               title="Broker incident", message="needs a person")
    db.commit()
    acknowledge_notification(db, note.id)
    assert len(_blocking(db)) == 1
    alert_delivery.queue_daily_digest(db, now=NOW)
    digest = db.scalar(select(NotificationDelivery).where(NotificationDelivery.kind == "digest"))
    assert "Broker incident" in digest.message and "No open critical items" not in digest.message


class FakeSmtp:
    """What smtplib.SMTP and SMTP_SSL are asked to do."""
    calls: ClassVar[list] = []

    def __init__(self, host, port, timeout):
        self.calls.append(("connect", type(self).__name__, host, port))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.calls.append(("quit",))

    def starttls(self):
        self.calls.append(("starttls",))

    def login(self, user, password):
        self.calls.append(("login", user, password))

    def send_message(self, message):
        self.calls.append(("send", message_from_bytes(message.as_bytes(), policy=default)))


class FakeSmtpSsl(FakeSmtp):
    pass


@pytest.mark.parametrize("port, steps", [(587, ["connect", "starttls", "login", "send", "quit"]),
                                         (465, ["connect", "login", "send", "quit"])])
def test_an_email_is_sent_encrypted_with_everything_in_it(db, port, steps):  # noqa: F811
    FakeSmtp.calls = []
    configured = {"alert_email_smtp_host": "smtp.example.test", "alert_email_smtp_port": port,
                  "alert_email_from": "bot@example.test", "alert_email_to": ["a@example.test", "b@example.test"],
                  "alert_email_smtp_username": "bot", "alert_email_smtp_password": SecretStr("pw")}
    with patch.multiple(settings, **configured), patch("smtplib.SMTP", FakeSmtp), patch("smtplib.SMTP_SSL", FakeSmtpSsl):
        # A title from an exception or a case name can hold a line break, which a mail header may not.
        alert_delivery.queue_external_alert(db, severity="critical", title="Paused\nby the monitor", message="– reason é",
                                            dedupe_key="mail", now=NOW)
        result = alert_delivery.deliver_pending_alerts(db, now=NOW)
    assert (result["sent"], result["failed"], result["retrying"]) == (1, 0, 0)
    assert [call[0] for call in FakeSmtp.calls] == steps
    assert FakeSmtp.calls[0][1] == ("FakeSmtpSsl" if port == 465 else "FakeSmtp")
    mail = next(call[1] for call in FakeSmtp.calls if call[0] == "send")
    assert mail["Subject"] == "[CRITICAL] Paused by the monitor"
    assert mail["To"] == "a@example.test, b@example.test" and mail["From"] == "bot@example.test"
    assert "– reason é" in mail.get_content()


def test_a_mail_server_that_refuses_is_retried_without_leaking_the_password(db):  # noqa: F811
    class Refusing(FakeSmtp):
        def login(self, user, password):
            raise RuntimeError(f"bad login {user} {password}")

    with patch.multiple(settings, alert_email_smtp_host="h", alert_email_from="f@example.test", alert_email_to=["t@example.test"],
                        alert_email_smtp_username="u", alert_email_smtp_password=SecretStr("hunter2")), \
         patch("smtplib.SMTP", Refusing):
        [row] = alert_delivery.queue_external_alert(db, severity="critical", title="t", message="m", dedupe_key="m", now=NOW)
        assert alert_delivery.deliver_pending_alerts(db, now=NOW)["retrying"] == 1
    assert row.status == "pending" and row.last_error == "RuntimeError"


def _away_for(session, hours, *, arrived, refuse, start=NOW):
    """Run the delivery job every minute, as the schedule does, with a service that may be away."""
    def send(row):
        if refuse():
            raise ConnectionError("away")
        arrived.append((row.title, row.suppressed_count))

    for minute in range(int(hours * 60)):
        alert_delivery.deliver_pending_alerts(session, now=start + timedelta(minutes=minute), senders={"webhook": send})
    return start + timedelta(hours=hours)


def test_an_open_critical_alert_is_sent_when_the_service_is_back_after_hours(db, webhook):  # noqa: F811
    away, arrived = [True], []
    halt = create_notification(db, severity="critical", category="system", title="Trading halted", message="m",
                               source="test", commit=False)
    create_notification(db, severity="critical", category="system", title="Solved by itself", message="m",
                        source="test", commit=False).status = "resolved"
    create_notification(db, severity="warning", category="system", title="Only a warning", message="m", source="test")
    db.execute(NotificationDelivery.__table__.update().values(next_attempt_at=NOW, created_at=NOW))
    later = _away_for(db, 5, arrived=arrived, refuse=lambda: away[0])
    assert arrived == []
    # The halt is reported again while nothing can be sent: still one message, not one an hour.
    for hour in (2, 4):
        alert_delivery.queue_external_alert(
            db, severity="critical", title=halt.title, message="m", notification_id=halt.id,
            dedupe_key=alert_delivery.notification_dedupe_key(halt), now=NOW + timedelta(hours=hour))
    db.commit()
    away[0] = False
    _away_for(db, 2, arrived=arrived, refuse=lambda: away[0], start=later)
    assert arrived == [("Trading halted", 2)]
    assert {row.title: row.status for row in db.scalars(select(NotificationDelivery))} == {
        "Trading halted": "sent", "Solved by itself": "failed", "Only a warning": "failed"}


def test_an_open_critical_alert_is_tried_every_half_hour_once_the_quick_tries_failed(db, webhook):  # noqa: F811
    tries = []
    create_notification(db, severity="critical", category="system", title="Trading halted", message="m", source="test")
    db.execute(NotificationDelivery.__table__.update().values(next_attempt_at=NOW, created_at=NOW))
    _away_for(db, 5, arrived=[], refuse=lambda: tries.append(1) or True)
    assert settings.alert_max_attempts + 8 <= len(tries) <= settings.alert_max_attempts + 10


def test_many_open_critical_alerts_do_not_hold_up_the_job(db, webhook):  # noqa: F811
    for index in range(20):
        create_notification(db, severity="critical", category="system", title=f"Halt {index}", message="m",
                            source="test", commit=False)
    db.commit()
    db.execute(NotificationDelivery.__table__.update().values(
        next_attempt_at=NOW, attempts=settings.alert_max_attempts))
    db.commit()
    tries = []

    def send(row):
        tries.append(row.title)
        raise ConnectionError("away")

    alert_delivery.deliver_pending_alerts(db, now=NOW, senders={"webhook": send})
    assert tries == ["Halt 0"]  # each try may wait ten seconds
    alert_delivery.deliver_pending_alerts(db, now=NOW + timedelta(minutes=1), senders={"webhook": send})
    assert tries == ["Halt 0", "Halt 1"]


def test_a_second_halt_is_sent_although_the_first_was_resolved_while_the_service_was_away(db, webhook):  # noqa: F811
    """The waiting message belonged to the first halt alone, and was given up once that was resolved."""
    away, arrived = [True], []

    def halt(message):
        return create_notification(db, severity="critical", category="system", title="Trading halted", message=message,
                                   source="test")

    first = halt("one")
    db.execute(NotificationDelivery.__table__.update().values(next_attempt_at=NOW, created_at=NOW))
    later = _away_for(db, 2.1, arrived=arrived, refuse=lambda: away[0])
    first.status = "resolved"
    db.commit()
    halt("two")
    later = _away_for(db, 1, arrived=arrived, refuse=lambda: away[0], start=later)
    away[0] = False
    _away_for(db, 1, arrived=arrived, refuse=lambda: away[0], start=later)
    assert arrived == [("Trading halted", 1)]
    assert db.scalar(select(NotificationDelivery.message)) == "two"


def test_the_unsent_messages_of_one_channel_do_not_keep_a_new_alert_off_another(db, webhook):  # noqa: F811
    sent = []

    def dead(_row):
        raise ConnectionError("away")

    with patch.object(settings, "alert_telegram_bot_token", SecretStr("t")), \
         patch.object(settings, "alert_telegram_chat_id", "1"):
        for index in range(60):
            create_notification(db, severity="critical", category="system", title=f"Old {index}", message="m",
                                source="test", commit=False)
        db.commit()
        db.execute(NotificationDelivery.__table__.update().values(next_attempt_at=NOW, attempts=settings.alert_max_attempts))
        create_notification(db, severity="critical", category="system", title="New halt", message="m", source="test")
        alert_delivery.deliver_pending_alerts(db, senders={"webhook": dead, "telegram": lambda row: sent.append(row.title)})
    assert sent[0] == "New halt"
