"""The reason a resume is refused is read by a person, so the time in it is New York's."""
from datetime import datetime, timezone
from types import SimpleNamespace

from app.services.stock_recovery import _cooldown_text


def test_the_cooldown_ends_at_a_new_york_time_rounded_up_to_the_minute():
    until = datetime(2027, 1, 4, 20, 16, 55, tzinfo=timezone.utc)
    assert _cooldown_text(SimpleNamespace(cooldown_until=until)) == "Recovery cooldown remains active until 15:17 ET on 4 January"
    exact = datetime(2027, 7, 1, 0, 30, tzinfo=timezone.utc)
    assert _cooldown_text(SimpleNamespace(cooldown_until=exact)) == "Recovery cooldown remains active until 20:30 ET on 30 June"
