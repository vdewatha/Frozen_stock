"""Beat goes on when its schedule file cannot be written."""
import shelve

import pytest

from app.tasks.beat_schedule import DiskTolerantScheduler
from app.tasks.celery_app import celery_app

FULL = OSError(28, "No space left on device")


def _scheduler(tmp_path):
    return DiskTolerantScheduler(app=celery_app, schedule_filename=str(tmp_path / "schedule"), lazy=False)


def _refuse(*_args, **_kwargs):
    raise FULL


@pytest.mark.parametrize("step", ["opening the file", "the first write"])
def test_a_disk_that_is_full_at_the_start_does_not_stop_the_scheduler(tmp_path, monkeypatch, caplog, step):
    if step == "opening the file":
        monkeypatch.setattr(shelve, "open", _refuse)
    else:
        monkeypatch.setattr(shelve.Shelf, "__setitem__", _refuse)
    scheduler = _scheduler(tmp_path)
    assert set(celery_app.conf.beat_schedule) <= set(scheduler.schedule)
    assert "scheduled jobs go on without it" in caplog.text
    scheduler.close()


@pytest.mark.parametrize("step", ["writing an entry", "flushing the file"])
def test_a_disk_that_fills_while_it_runs_keeps_the_last_run_times(tmp_path, monkeypatch, caplog, step):
    scheduler = _scheduler(tmp_path)
    name = "stock-paper-broker-reconciliation"
    name = name if name in scheduler.schedule else next(iter(celery_app.conf.beat_schedule))
    scheduler.reserve(scheduler.schedule[name])  # one run
    last = scheduler.schedule[name].last_run_at
    if step == "writing an entry":
        monkeypatch.setattr(shelve.Shelf, "__setitem__", _refuse)
    else:
        def sync(self):  # the entries were handed over, then the file could not be saved
            self.cache = {}
            raise FULL
        monkeypatch.setattr(shelve.Shelf, "sync", sync)
    scheduler._do_sync()
    assert scheduler.schedule[name].total_run_count == 1
    assert scheduler.schedule[name].last_run_at == last
    scheduler.reserve(scheduler.schedule[name])
    scheduler._do_sync()
    assert scheduler.schedule[name].total_run_count == 2
    assert caplog.text.count("cannot be used") == 1


def test_with_room_the_times_are_still_kept_in_the_file(tmp_path):
    first = _scheduler(tmp_path)
    name = next(iter(celery_app.conf.beat_schedule))
    first.reserve(first.schedule[name])
    first.close()
    second = _scheduler(tmp_path)
    assert second.schedule[name].total_run_count == 1
    second.close()
