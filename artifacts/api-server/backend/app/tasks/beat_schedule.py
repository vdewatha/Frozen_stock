"""The Celery beat scheduler, going on without its schedule file when the disk refuses it.

Beat keeps the last run time of each entry in a small file. With the disk full
it could not open that file, stopped, and every restart stopped the same way:
no account check, no stop repair and no exits, for want of a few kilobytes.
The file only saves those times across a restart of beat itself, so losing it
costs at most one late run; the times then live in memory until the next start.
"""
from __future__ import annotations

from celery.beat import PersistentScheduler
from celery.utils.log import get_logger

logger = get_logger(__name__)


class _MemoryStore(dict):
    """The schedule file's interface, without a file."""

    def sync(self) -> None:
        pass

    def close(self) -> None:
        pass


class DiskTolerantScheduler(PersistentScheduler):
    _memory: _MemoryStore | None = None

    def _use_memory(self, exc: Exception) -> None:
        logger.error("The schedule file %s cannot be used (%r); scheduled jobs go on without it",
                     self.schedule_filename, exc)
        self._store = self._memory = _MemoryStore()

    def _open_schedule(self):
        return super()._open_schedule() if self._memory is None else self._memory

    def setup_schedule(self):
        try:
            super().setup_schedule()
        except Exception as exc:  # it already tried a new file in place of a damaged one
            self._use_memory(exc)
            super().setup_schedule()

    def sync(self):
        kept = dict(getattr(self._store, "cache", None) or {})
        try:
            super().sync()
        except Exception as exc:
            # A half-written file is not read again: what was in memory goes on.
            self._use_memory(exc)
            self._store.update(kept)
