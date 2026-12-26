"""Real owner death and real Redis lease expiry on a disposable Redis.

Two owner processes are killed with SIGKILL, each in its own Redis database:

* The production-lease owner runs unmodified code. Redis must hold the full
  180 s lease, and the lease must outlive its owner. The test does not wait for
  this lease to run out.
* The short-lease owner differs only in the lease length, which the test
  injects into that process. Redis must expire its lease on schedule, and only
  then can a replacement acquire and release the job.
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from unittest.mock import patch

import pytest
import redis

from app.tasks import jobs

JOB_NAME = "iex_research_collection_job"
KEY = f"trading:scheduled-job:{JOB_NAME}"
# Written out rather than read from jobs, so a changed production lease fails.
PRODUCTION_LEASE_MS = 180_000
# The checks made while this lease is alive take milliseconds. The rest is
# headroom for a stalled CI runner.
SHORT_LEASE_SECONDS = 15
OWNER_PROGRAM = (
    "import os, time; from app.tasks import jobs; "
    "ttl = os.environ.get('IEX_TEST_LOCK_TTL'); "
    "jobs.IEX_JOB_LOCK_TTL_SECONDS = int(ttl) if ttl else jobs.IEX_JOB_LOCK_TTL_SECONDS; "
    f"lock = jobs._acquire_job_lock('{JOB_NAME}'); "
    "assert lock is not None; time.sleep(300)"
)


def _start_owner(client, url, owners, lease_seconds=None):
    """Start an owner process; return it and Redis's TTL once it holds the lease."""
    environment = {**os.environ, "REDIS_URL": url}
    environment.pop("IEX_TEST_LOCK_TTL", None)
    if lease_seconds is not None:
        environment["IEX_TEST_LOCK_TTL"] = str(lease_seconds)
    owner = subprocess.Popen([sys.executable, "-c", OWNER_PROGRAM], env=environment,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    owners.append(owner)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ttl_ms = client.pttl(KEY)
        if ttl_ms != -2:  # -2: no such key
            return owner, ttl_ms
        assert owner.poll() is None, "Lease owner exited before acquiring"
        time.sleep(.05)
    pytest.fail("Lease owner did not acquire")


def _assert_lease_outlives_killed_owner(client, url, owner):
    """SIGKILL the owner; duplicates stay blocked by its own, untouched lease."""
    token = client.get(KEY)
    assert token, "Lease was gone before the owner was killed"
    with patch.object(jobs.settings, "redis_url", url):
        assert jobs._acquire_job_lock(JOB_NAME) is None
        owner.kill()
        assert owner.wait(timeout=10) == -signal.SIGKILL
        assert jobs._acquire_job_lock(JOB_NAME) is None
    assert client.get(KEY) == token


def test_crashed_iex_owner_blocks_duplicates_until_real_lease_expiry(tmp_path):
    executable = shutil.which("redis-server")
    if not executable:
        pytest.skip("Requires disposable redis-server binary")
    with socket.socket() as socket_:
        socket_.bind(("127.0.0.1", 0))
        port = socket_.getsockname()[1]
    production_url = f"redis://127.0.0.1:{port}/0"
    short_url = f"redis://127.0.0.1:{port}/1"
    server = subprocess.Popen([executable, "--bind", "127.0.0.1", "--port", str(port),
        "--save", "", "--appendonly", "no", "--dir", str(tmp_path)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    owners = []
    production = redis.Redis.from_url(production_url, socket_timeout=2)
    short = redis.Redis.from_url(short_url, socket_timeout=2)
    try:
        for _ in range(100):
            try:
                if production.ping():
                    break
            except redis.RedisError:
                time.sleep(.05)
        else:
            pytest.fail("Disposable Redis failed to start")

        # Unmodified acquisition: the production lease, still held after SIGKILL.
        owner, ttl_ms = _start_owner(production, production_url, owners)
        assert PRODUCTION_LEASE_MS - 5_000 < ttl_ms <= PRODUCTION_LEASE_MS
        _assert_lease_outlives_killed_owner(production, production_url, owner)

        # Same acquisition with a short lease, so its expiry can be observed.
        owner, ttl_ms = _start_owner(short, short_url, owners, SHORT_LEASE_SECONDS)
        assert 0 < ttl_ms <= SHORT_LEASE_SECONDS * 1000
        _assert_lease_outlives_killed_owner(short, short_url, owner)

        # Do not delete the lease or change its TTL: Redis alone must expire it,
        # when the remaining time it reports has passed (1 s clock tolerance).
        started = time.monotonic()
        remaining = short.pttl(KEY) / 1000
        assert remaining > 0, "Short lease ended before its expiry could be observed"
        while short.exists(KEY) and time.monotonic() < started + remaining + 10:
            time.sleep(.1)
        assert not short.exists(KEY), "Crashed-owner lease exceeded its expiry budget"
        assert time.monotonic() - started > remaining - 1, "Lease ended before its expiry"
        with patch.object(jobs.settings, "redis_url", short_url):
            replacement = jobs._acquire_job_lock(JOB_NAME)
            assert replacement is not None
            replacement.release()
        assert not short.exists(KEY)
    finally:
        for owner in owners:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=10)
        production.close()
        short.close()
        server.terminate()
        server.wait(timeout=10)
