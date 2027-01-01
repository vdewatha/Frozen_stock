"""Setting up alerts on a phone: what is typed by hand, and the test message."""
import json
import smtplib
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings, settings
from app.core.security import required_role
from app.models import NotificationDelivery
from app.services import alert_delivery
from tests.test_auto_revalidation import db  # noqa: F401


@pytest.mark.parametrize("typed,read", [
    ("me@example.com", ["me@example.com"]),
    (" me@example.com ", ["me@example.com"]),
    ("me@example.com, you@example.com", ["me@example.com", "you@example.com"]),
    ('["me@example.com", "you@example.com"]', ["me@example.com", "you@example.com"]),
    ("", []),
    ("123", ["123"]),  # no address, but no reason not to start either
    ("null", []),
])
def test_an_address_typed_in_plain_words_does_not_stop_the_app(monkeypatch, typed, read):
    monkeypatch.setenv("ALERT_EMAIL_TO", typed)
    assert Settings(_env_file=None).alert_email_to == read


def test_a_slip_in_another_alert_setting_does_not_stop_the_app_either(monkeypatch):
    for name, value in {"ALERT_EMAIL_SMTP_PORT": "", "ALERT_MIN_SEVERITY": "Critical ", "ALERT_TELEGRAM_BOT_TOKEN": " 12:ab\n",
                        "ALERT_TELEGRAM_CHAT_ID": " 99 "}.items():
        monkeypatch.setenv(name, value)
    read = Settings(_env_file=None)
    assert (read.alert_email_smtp_port, read.alert_min_severity, read.alert_telegram_chat_id) == (587, "critical", "99")
    assert read.alert_telegram_bot_token.get_secret_value() == "12:ab"
    monkeypatch.setenv("ALERT_EMAIL_SMTP_PORT", "465")
    monkeypatch.setenv("ALERT_MIN_SEVERITY", "High")
    read = Settings(_env_file=None)
    assert (read.alert_email_smtp_port, read.alert_min_severity) == (465, "warning")


def test_a_pasted_space_or_line_end_is_not_part_of_a_setting(monkeypatch):
    """The broker library refuses such a key, and the app then said that Alpaca was unavailable."""
    for name, value in {"PAPER_ALPACA_API_KEY": "PK1\n", "PAPER_ALPACA_API_SECRET": " s\u00a0", "PAPER_BROKER_ACCOUNT_ID": "a1 ",
                        "PAPER_WORKERS_ENABLED": "true ", "PAPER_EXECUTION_SYMBOLS": ' ["SPY", "QQQ"]\n'}.items():
        monkeypatch.setenv(name, value)
    read = Settings(_env_file=None)
    assert read.paper_broker_credentials() == ("PK1", "s")
    assert (read.paper_broker_account_id, read.paper_workers_enabled, read.paper_execution_symbols) == ("a1", True, ["QQQ", "SPY"])


@pytest.fixture
def telegram(monkeypatch):
    """A stand-in for api.telegram.org that knows one bot and one chat."""
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            code = 401 if "/bot12:good/" not in self.path else 400 if body["chat_id"] != "99" else 200
            got.append(body) if code == 200 else None
            self.send_response(code)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real = httpx.post
    monkeypatch.setattr(alert_delivery.httpx, "post", lambda url, **kwargs: real(
        url.replace("https://api.telegram.org", f"http://127.0.0.1:{server.server_port}"), **kwargs))
    monkeypatch.setattr(settings, "alert_telegram_bot_token", SecretStr("12:good"))
    monkeypatch.setattr(settings, "alert_telegram_chat_id", "99")
    yield got
    server.shutdown()
    server.server_close()


def test_the_test_message_arrives_once(db, telegram):  # noqa: F811
    assert alert_delivery.send_test_alert(db) == {"results": [{"channel": "telegram", "sent": True, "problem": None}], "missing": []}
    alert_delivery.deliver_pending_alerts(db)   # the job of the next minute
    assert [row["text"].split("\n")[0] for row in telegram] == ["[INFO] Test message from your paper trading app"]
    assert [(row.kind, row.status) for row in db.query(NotificationDelivery)] == [("test", "sent")]


@pytest.mark.parametrize("token,chat,problem", [
    ("12:bad", "99", "does not know this bot token"), ("12:good", "98", "pressed Start"),
])
def test_a_wrong_token_or_chat_id_is_named(db, telegram, monkeypatch, token, chat, problem):  # noqa: F811
    monkeypatch.setattr(settings, "alert_telegram_bot_token", SecretStr(token))
    monkeypatch.setattr(settings, "alert_telegram_chat_id", chat)
    answer = alert_delivery.send_test_alert(db)["results"][0]
    assert not answer["sent"] and problem in answer["problem"] and token not in answer["problem"]
    row = db.query(NotificationDelivery).one()
    assert (row.status, row.last_error) == ("failed", answer["problem"])


@pytest.mark.parametrize("exc,problem", [
    (smtplib.SMTPAuthenticationError(535, b"no"), "app password"),
    (smtplib.SMTPRecipientsRefused({}), "address"),
    (OSError("name or service not known"), "could not be reached"),
    (httpx.UnsupportedProtocol("x"), "https://"),
    (ValueError("secret 12:good"), "ValueError"),
])
def test_what_went_wrong_is_said_without_the_secret(exc, problem):
    said = alert_delivery.plain_problem("email", exc)
    assert problem in said and "12:good" not in said


def test_a_half_filled_channel_says_what_it_needs(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "alert_telegram_bot_token", SecretStr("12:good"))
    monkeypatch.setattr(settings, "alert_email_from", "me@example.com")
    expected = ["Telegram still needs ALERT_TELEGRAM_CHAT_ID.", "Email still needs ALERT_EMAIL_SMTP_HOST and ALERT_EMAIL_TO."]
    assert alert_delivery.send_test_alert(db) == {"results": [], "missing": expected}
    assert alert_delivery.alert_delivery_status(db)["missing"] == expected


def test_only_the_owner_may_send_one():
    assert required_role("POST", "/notifications/test-delivery") == "admin"
