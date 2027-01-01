"""The alert about an automatic pause says what happened, in words a person can use."""
import re
from pathlib import Path

import pytest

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
def test_an_account_that_could_not_be_read_says_what_alpaca_answered(sqlite_db, halt, meaning):  # noqa: F811
    account = _seed_account(sqlite_db)
    account.broker, account.halt_reason = active_paper_broker_name(), halt
    sqlite_db.commit()
    text = explain_pause(sqlite_db, START + "health.broker, health.reconciliation")
    assert text.startswith("Paper trading paused itself: the paper account could not be checked against Alpaca (")
    assert meaning in text and text.count("could not be checked") == 1
    assert text.endswith("[health.broker, health.reconciliation]")


def test_a_loss_limit_does_not_quote_an_old_account_problem(sqlite_db):  # noqa: F811
    account = _seed_account(sqlite_db)
    account.broker, account.halt_reason = active_paper_broker_name(), "something from before"
    sqlite_db.commit()
    text = explain_pause(sqlite_db, START + "risk.daily_loss, execution.fill_divergence")
    assert "the daily loss limit was reached; orders were filled at much worse prices" in text
    assert "from before" not in text


def test_another_reason_stays_as_it_is(sqlite_db):  # noqa: F811
    assert explain_pause(sqlite_db, "Operator pressed Pause") == "Operator pressed Pause"
    assert explain_pause(sqlite_db, START + "risk.something_new") == START + "risk.something_new"


def test_every_check_that_can_pause_trading_has_words():
    source = Path(stock_monitoring.__file__).read_text()
    keys = set(re.findall(r'"((?:health|risk|data|execution)\.[a-z_]+)"', source))
    assert keys <= set(pause_words.CHECKS), keys - set(pause_words.CHECKS)
