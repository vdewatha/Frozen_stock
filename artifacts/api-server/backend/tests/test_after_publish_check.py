"""scripts/after_publish_check.py, asked against a small local server."""
import importlib.util
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location("after_publish_check", ROOT / "scripts" / "after_publish_check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

NEW, OLD = "b60d4697" + "0" * 32, "2ff37dc" + "1" * 33
WELL = {"ok": True, "problems": [], "tradable": True}


def startup(status="ready", commit=NEW):
    return (200 if status == "ready" else 503,
            {"status": status, "build_commit": commit, "boot_at": "2027-01-02T15:00:00Z", "paper_only": True})


@pytest.fixture
def app(monkeypatch):
    """A server that gives the next answer of each list and then keeps giving the last one."""
    answers, asked = {"/api/startup": [startup()], "/api/heartbeat": [(200, WELL)]}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            asked.append((self.path, dict(self.headers)))
            rows = answers[self.path]
            code, body = rows.pop(0) if len(rows) > 1 else rows[0]
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(check.uptime_check, "APP_URL", f"http://127.0.0.1:{server.server_port}")
    answers["asked"] = asked
    yield answers
    server.shutdown()
    server.server_close()


def run(wanted=NEW, minutes=15):
    now, said = [0.0], []
    result = check.watch(wanted, minutes=minutes, say=said.append, clock=lambda: now[0],
                         sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    return result, "\n".join(said), now[0]


def test_a_publish_that_goes_well_is_followed_to_the_end(app):
    app["/api/startup"] = [startup(commit=OLD), (502, b"<html>starting</html>"), startup("migrating"), startup("starting"), startup()]
    app["/api/heartbeat"] = [(503, {"ok": False, "problems": ["no_worker_heartbeat"], "tradable": None}), (200, WELL)]
    result, text, took = run()
    assert result == check.GOOD and took == 100
    for part in ("is 2ff37dc1, not b60d4697", "No answer from the app yet", "preparing the database", "It is starting",
                 "no_worker_heartbeat", "All well. Version b60d4697"):
        assert part in text
    assert text.endswith("Nothing to do.")


@pytest.mark.parametrize("answers,result,part", [
    ({"/api/startup": [startup(commit=OLD)]}, check.BAD, "The new version is not live"),
    ({"/api/startup": [startup("failed")]}, check.BAD, "show the last lines to Claude"),
    ({"/api/startup": [(503, {"status": "something new", "build_commit": NEW})]}, check.BAD, "It says 'something new'"),
    ({"/api/heartbeat": [(503, {"problems": ["database:OperationalError"], "tradable": None})]}, check.BAD, "database:OperationalError"),
    ({"/api/heartbeat": [(401, {"detail": "no"})]}, check.BAD, "no usable answer"),
    ({"/api/heartbeat": [(200, {**WELL, "tradable": False})]}, check.PAUSED, "after 40 minutes"),
    ({"/api/heartbeat": [(200, {**WELL, "tradable": None})]}, check.PAUSED, "trading is paused"),
])
def test_what_does_not_come_right_is_named_after_a_quarter_of_an_hour(app, answers, result, part):
    app.update(answers)
    got, text, took = run()
    assert got == result and part in text and 14 * 60 < took <= 15 * 60
    assert text.count("\n") == 2   # the same answer is said once, then what to do


def test_an_app_that_does_not_answer_is_not_well(monkeypatch):
    monkeypatch.setattr(check.uptime_check, "APP_URL", "http://127.0.0.1:9")
    result, text, _took = run(minutes=1)
    assert result == check.BAD and "No answer" in text


def test_it_only_reads_the_two_open_addresses_and_sends_nothing_of_the_owner(app):
    run()
    assert {path for path, _headers in app["asked"]} == {"/api/startup", "/api/heartbeat"}
    assert not any(name.lower() in {"authorization", "cookie", "x-api-key"} for _path, headers in app["asked"] for name in headers)


def test_the_expected_version_is_the_one_a_build_here_would_carry():
    stamp = importlib.util.spec_from_file_location(
        "write_build_info", ROOT / "artifacts" / "api-server" / "backend" / "scripts" / "write_build_info.py")
    module = importlib.util.module_from_spec(stamp)
    stamp.loader.exec_module(module)
    wanted = check.expected_commit()
    head = module._git(ROOT, "rev-parse", "HEAD")
    assert wanted == (module._git(ROOT, "merge-base", "HEAD", "origin/main") or head)
    assert check.same_commit("B60D469", NEW) and not check.same_commit(None, NEW) and not check.same_commit("b60", NEW)
    assert check.same_commit(None, None)


@pytest.mark.parametrize("minutes,part,warned", [(4, "started 4 minutes ago", False), (300, "started 5 hours ago", True),
                                                 (None, "started at an unknown time", False)])
def test_a_version_that_was_already_running_is_not_taken_for_the_new_publish(app, minutes, part, warned):
    """After changing only a secret the commit stays the same, so the old app looked like a finished publish."""
    boot = None if minutes is None else (datetime.now(timezone.utc) - timedelta(minutes=minutes, seconds=5)).isoformat()
    app["/api/startup"] = [(200, {**startup()[1], "boot_at": boot})]
    result, text, _took = run()
    assert result == check.GOOD and part in text
    assert ("still the old one" in text) is warned
    assert "can trade" not in text and "Kill Switch and Pause Strategies cannot be seen from here" in text
