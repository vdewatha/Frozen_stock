"""Only operators and admins see the full broker account number."""
from types import SimpleNamespace

import pytest

from app.api import stock_paper


@pytest.mark.parametrize("role,shown", [("viewer", "••••4567"), ("researcher", "••••4567"), (None, "••••4567"),
                                        ("operator", "PA1234567"), ("admin", "PA1234567")])
def test_account_number(monkeypatch, role, shown):
    monkeypatch.setattr(stock_paper, "stock_paper_status", lambda db: {"account": {"account_id": "PA1234567", "cash": 5}})
    request = SimpleNamespace(state=SimpleNamespace(**({"auth_role": role} if role else {})))
    assert stock_paper.status(request, None)["account"] == {"account_id": shown, "cash": 5}


def test_no_account_yet(monkeypatch):
    monkeypatch.setattr(stock_paper, "stock_paper_status", lambda db: {"status": "uninitialized", "account": None})
    assert stock_paper.status(SimpleNamespace(state=SimpleNamespace(auth_role="viewer")), None)["account"] is None
