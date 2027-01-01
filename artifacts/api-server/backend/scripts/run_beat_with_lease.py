"""Run exactly one Celery beat process while advertising a short Redis lease."""
from __future__ import annotations

import os
import secrets
import signal
import subprocess
import sys
import time

import redis

from app.tasks.celery_app import celery_app


LEASE_KEY = "celery:beat:lease:primary"
LEASE_SECONDS = 15
# Version the bootstrap markers so a deployment carrying a scheduler fix can
# perform one fresh research refresh even when an older deployment left its
# deduplication keys in Redis.
STARTUP_REFRESH_KEY = "trading:startup-refresh:market-data:v3"
STARTUP_REFRESH_TTL_SECONDS = 20 * 60 * 60
STARTUP_FEATURE_REFRESH_KEY = "trading:startup-refresh:features:v4"
STARTUP_FEATURE_REFRESH_TTL_SECONDS = 6 * 60 * 60
STARTUP_REALIZATION_KEY = "trading:startup-refresh:realization:v2"
STARTUP_REALIZATION_TTL_SECONDS = 6 * 60 * 60
STARTUP_DELAYED_SIP_KEY = "trading:startup-refresh:delayed-sip:v1"
STARTUP_DELAYED_SIP_TTL_SECONDS = 6 * 60 * 60
STARTUP_LEARNING_RECOVERY_KEY = "trading:startup-recovery:strategy-learning"
STARTUP_LEARNING_RECOVERY_TTL_SECONDS = 15 * 60


def _startup_refresh_enabled() -> bool:
    """Keep deployment bootstrap responsive unless an operator opts in."""
    return os.environ.get("PAPER_STARTUP_REFRESH", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _queue_startup_refresh(client: redis.Redis) -> None:
    """Queue one immediate import and a dependent research refresh.

    Beat's 24-hour interval would otherwise wait until its next scheduled
    firing, leaving a newly promoted deployment with stale but otherwise valid
    historical data. The feature task is delayed until the import has had time
    to commit. Redis markers prevent multiple beat leaders from queueing
    duplicate work during a restart race.
    """
    market_refresh_queued = client.set(
        STARTUP_REFRESH_KEY, "queued", nx=True, ex=STARTUP_REFRESH_TTL_SECONDS
    )
    try:
        if market_refresh_queued:
            celery_app.send_task(
                "app.tasks.jobs.daily_market_data_import",
                queue="market_data",
                expires=15 * 60,
            )
        if client.set(
            STARTUP_FEATURE_REFRESH_KEY,
            "queued",
            nx=True,
            ex=STARTUP_FEATURE_REFRESH_TTL_SECONDS,
        ):
            celery_app.send_task(
                "app.tasks.jobs.daily_feature_generation",
                queue="market_data",
                countdown=5 * 60,
                expires=15 * 60,
            )
        if client.set(
            STARTUP_REALIZATION_KEY,
            "queued",
            nx=True,
            ex=STARTUP_REALIZATION_TTL_SECONDS,
        ):
            celery_app.send_task(
                "app.tasks.jobs.model_realization_scoring_job",
                queue="learning",
                countdown=7 * 60,
                expires=20 * 60,
            )
        if client.set(
            STARTUP_DELAYED_SIP_KEY,
            "queued",
            nx=True,
            ex=STARTUP_DELAYED_SIP_TTL_SECONDS,
        ):
            celery_app.send_task(
                "app.tasks.jobs.delayed_sip_collection_job",
                queue="research_market_data",
                expires=4 * 60,
            )
        print("Queued startup research refresh stages.", flush=True)
    except Exception as exc:
        # Startup research is opportunistic. A transient broker/import
        # failure must not prevent the beat process from starting and
        # publishing its lease; the regular schedule can retry later.
        try:
            client.delete(STARTUP_REFRESH_KEY)
            client.delete(STARTUP_FEATURE_REFRESH_KEY)
            client.delete(STARTUP_REALIZATION_KEY)
            client.delete(STARTUP_DELAYED_SIP_KEY)
        except redis.RedisError:
            pass
        print(
            f"Skipped incomplete startup research refresh: {exc.__class__.__name__}.",
            file=sys.stderr,
            flush=True,
        )


def _startup_refresh_due(client: redis.Redis) -> bool:
    """A restart re-runs the import (and its full learning batch) only when the import missed its slot."""
    try:
        from app.tasks.catchup import startup_refresh_due_from_store

        return startup_refresh_due_from_store(client, celery_app.conf.beat_schedule)
    except Exception as exc:
        print(f"Startup refresh check unavailable ({exc.__class__.__name__}); refreshing.", flush=True)
        return True


def _queue_startup_learning_recovery(client: redis.Redis) -> None:
    """Give aged paper-learning failures one bounded recovery attempt at boot.

    Beat's periodic entry remains the primary mechanism. This boot probe is a
    small, deduplicated fallback for deployments where a persisted beat
    schedule starts after the first minute boundary.
    """
    try:
        should_queue = client.set(
            STARTUP_LEARNING_RECOVERY_KEY,
            "queued",
            nx=True,
            ex=STARTUP_LEARNING_RECOVERY_TTL_SECONDS,
        )
    except redis.RedisError as exc:
        # The beat lease remains authoritative. A transient Redis restart must
        # not take down the scheduler merely because this optional probe could
        # not establish its deduplication marker.
        print(f"Skipped startup learning recovery: {exc.__class__.__name__}.", flush=True)
        return
    if not should_queue:
        return
    try:
        celery_app.send_task(
            "app.tasks.jobs.retry_failed_strategy_learning_scopes_job",
            queue="learning",
            expires=15 * 60,
        )
        print("Queued startup learning recovery check.", flush=True)
    except Exception:
        try:
            client.delete(STARTUP_LEARNING_RECOVERY_KEY)
        except redis.RedisError:
            pass
        print("Skipped startup learning recovery: queue unavailable.", flush=True)


def _queue_missed_job_catchup(client: redis.Redis) -> None:
    """Queue daily/weekly report jobs whose scheduled run was missed while down."""
    if os.environ.get("PAPER_BEAT_CATCHUP", "true").strip().lower() == "false":
        print("Skipped missed-job catch-up (PAPER_BEAT_CATCHUP=false).", flush=True)
        return
    try:
        from app.tasks.catchup import queue_missed_jobs_from_store

        queued = queue_missed_jobs_from_store(client, celery_app.conf.beat_schedule, celery_app.send_task)
    except Exception as exc:
        print(f"Skipped missed-job catch-up: {exc.__class__.__name__}.", flush=True)
        return
    if queued:
        names = ", ".join(item["entry"] for item in queued)
        print(f"Queued {len(queued)} missed scheduled jobs: {names}.", flush=True)
    else:
        print("No missed scheduled jobs to catch up.", flush=True)


def _acquire_lease(client: redis.Redis, owner: str) -> None:
    """Wait through deployment overlap instead of abandoning the scheduler."""
    while True:
        try:
            if client.set(LEASE_KEY, owner, nx=True, ex=LEASE_SECONDS):
                return
            print("Another Celery beat scheduler holds the lease; waiting.", flush=True)
        except redis.RedisError as exc:
            print(
                f"Celery beat lease coordination unavailable; retrying: {exc.__class__.__name__}.",
                file=sys.stderr,
                flush=True,
            )
        time.sleep(2)


def _stop_child(child: subprocess.Popen) -> None:
    """Stop beat without allowing shutdown cleanup to kill the wrapper."""
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            # The wrapper must remain alive so its next loop can reacquire the
            # lease after a transient broker or scheduler failure.
            pass


def main() -> int:
    client = redis.Redis.from_url(os.environ["REDIS_URL"], socket_connect_timeout=2, socket_timeout=2)
    owner = secrets.token_hex(16)
    _acquire_lease(client, owner)

    if _startup_refresh_enabled():
        if _startup_refresh_due(client):
            _queue_startup_refresh(client)
        else:
            print("Skipped startup research refresh: the daily import already ran since its last slot.", flush=True)
    else:
        print("Skipped startup market-data refresh; scheduled jobs remain enabled.", flush=True)
    _queue_startup_learning_recovery(client)
    _queue_missed_job_catchup(client)

    schedule_file = os.environ.get(
        "CELERY_BEAT_SCHEDULE_FILE",
        f"/tmp/frozen-stock-celerybeat-{owner}",
    )

    def spawn_beat() -> subprocess.Popen:
        return subprocess.Popen(
            [
                sys.executable,
                "-m",
                "celery",
                "-A",
                "app.tasks.celery_app:celery_app",
                "beat",
                "--loglevel=INFO",
                "--scheduler=app.tasks.beat_schedule:DiskTolerantScheduler",
                f"--schedule={schedule_file}",
            ]
        )

    child = spawn_beat()
    stopping = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True
        if child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    refresh = client.register_script(
        """
        if redis.call('get', KEYS[1]) == ARGV[1] then
          return redis.call('expire', KEYS[1], ARGV[2])
        end
        return 0
        """
    )
    release = client.register_script(
        """
        if redis.call('get', KEYS[1]) == ARGV[1] then
          return redis.call('del', KEYS[1])
        end
        return 0
        """
    )

    try:
        while not stopping:
            while child.poll() is None and not stopping:
                time.sleep(LEASE_SECONDS / 3)
                try:
                    refreshed = refresh(keys=[LEASE_KEY], args=[owner, LEASE_SECONDS])
                except redis.RedisError as exc:
                    _stop_child(child)
                    print(
                        f"Celery beat lease coordination is unavailable; retrying: {exc.__class__.__name__}.",
                        file=sys.stderr,
                        flush=True,
                    )
                    time.sleep(2)
                    _acquire_lease(client, owner)
                    child = spawn_beat()
                    continue
                if not refreshed:
                    child.terminate()
                    print("Celery beat lease was lost.", file=sys.stderr, flush=True)
                    return 1
            if stopping:
                break
            print(
                f"Celery beat exited with code {child.returncode}; restarting.",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(2)
            # Beat may have exited while the wrapper was sleeping. Recheck
            # ownership immediately before respawn so a replacement leader
            # cannot end up with two schedulers.
            try:
                if not refresh(keys=[LEASE_KEY], args=[owner, LEASE_SECONDS]):
                    print(
                        "Celery beat lease was lost before restart.",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 1
            except redis.RedisError as exc:
                print(
                    f"Celery beat lease coordination is unavailable before restart: {exc.__class__.__name__}.",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            child = spawn_beat()
        return 0
    finally:
        # Do not release leadership until the old scheduler has stopped.
        _stop_child(child)
        try:
            release(keys=[LEASE_KEY], args=[owner])
        except redis.RedisError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
