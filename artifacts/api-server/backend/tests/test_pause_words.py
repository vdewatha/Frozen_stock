"""The alert about an automatic pause says what happened, in words a person can use."""
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.models import Notification
from app.services import pause_words, stock_monitoring
from app.services.pause_words import explain_pause
from app.services.stock_paper_ledger import active_paper_broker_name
from tests.test_entry_protections import _seed_account, sqlite_db  # noqa: F401

START = "Automatic stock-paper pause after persistent monitoring breach: "


@pytest.mark.parametrize("halt, meaning", [
    ("Alpaca paper request failed with HTTP 401", "(Alpaca paper request failed with HTTP 401: Alpaca does not accept the API keys)"),
    ("Alpaca paper request failed with HTTP 503", "HTTP 503: Alpaca itself has a problem)"),
    ("Paper broker account is not ACTIVE", "(Paper broker account is not ACTIVE)"),
])
def test_an_account_that_could_not_be_read_says_what_alpaca_answered(halt, meaning):
    text = explain_pause(START + "health.broker, health.reconciliation", halt)
    assert text.startswith("Paper trading paused itself: the paper account could not be checked against Alpaca (")
    assert meaning in text and text.count("could not be checked") == 1
    assert text.endswith("[health.broker, health.reconciliation]")


def test_a_loss_limit_does_not_quote_an_old_account_problem():
    text = explain_pause(START + "risk.daily_loss, execution.fill_divergence", "something from before")
    assert "the daily loss limit was reached; orders were filled at much worse prices" in text
    assert "from before" not in text


def test_another_reason_stays_as_it_is():
    assert explain_pause("Operator pressed Pause", "x") == "Operator pressed Pause"
    assert explain_pause(START + "risk.something_new", "x") == START + "risk.something_new"


def test_both_alerts_quote_the_problem_from_before_the_pause(sqlite_db, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr("app.services.alert_delivery.queue_external_alert", lambda _db, **row: sent.append(row))
    account = _seed_account(sqlite_db)
    account.broker, account.halt_reason = active_paper_broker_name(), "Alpaca paper request failed with HTTP 401"
    sqlite_db.commit()
    stock_monitoring._pause_stock_path(sqlite_db, ["health.broker"], datetime.now(timezone.utc))
    shown = sqlite_db.query(Notification).filter_by(source="stock_monitoring").one()
    for message in (sent[0]["message"], shown.message):
        assert "HTTP 401: Alpaca does not accept the API keys" in message
    sqlite_db.refresh(account)
    assert account.halt_reason == START + "health.broker"  # what other code reads stays as it was


def test_every_check_that_can_pause_trading_has_words():
    source = Path(stock_monitoring.__file__).read_text()
    keys = set(re.findall(r'"((?:health|risk|data|execution)\.[a-z_]+)"', source))
    assert keys <= set(pause_words.CHECKS), keys - set(pause_words.CHECKS)
