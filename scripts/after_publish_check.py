#!/usr/bin/env python3
"""Say in plain words whether a publish went well. Run it in the Replit Shell right after pressing Publish:

    python3 scripts/after_publish_check.py [commit]

It only reads the two addresses that need no sign-in (/api/startup and /api/heartbeat), every 20 seconds for at
most 15 minutes. Without a commit it expects the newest main this folder holds, the one a publish from here builds.
Exit code: 0 all well, 2 the new version runs but trading is paused, 1 anything else.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github" / "scripts"))
import uptime_check  # noqa: E402

GOOD, PAUSED, BAD = 0, 2, 1
STARTUP = {
    "migrating": "It is preparing the database.",
    "starting": "It is starting.",
    "queue_recovering": "It is putting unfinished work back in order.",
    "redis_unavailable": "Its work queue is not answering yet.",
    "auth_missing": "The sign-in settings are missing in Replit, so nobody can sign in.",
    "failed": "The start failed.",
}
ASK = "Open Replit, Publishing, Logs, and show the last lines to Claude. Do not publish again yet."


def expected_commit() -> str | None:
    """What ``write_build_info.py`` stamps on a build made from this folder."""
    for args in (("merge-base", "HEAD", "origin/main"), ("rev-parse", "HEAD")):
        done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
        if done.returncode == 0 and done.stdout.strip():
            return done.stdout.strip()
    return None


def same_commit(live: str | None, wanted: str | None) -> bool:
    live, wanted = (live or "").lower(), (wanted or "").lower()
    return not wanted or (min(len(live), len(wanted)) >= 7 and (live.startswith(wanted) or wanted.startswith(live)))


def running_minutes(boot_at: str | None) -> int | None:
    try:
        started = datetime.fromisoformat(str(boot_at).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None
    return int((datetime.now(timezone.utc) - started).total_seconds() // 60)


def look(wanted: str | None) -> tuple[int, str, str]:
    """(result, what is going on, what to do if it stays like this)."""
    _code, startup, error = uptime_check.fetch("/api/startup")
    if startup is None:
        return BAD, f"No answer from the app yet ({error or 'not the app that answered'}).", ASK
    status = str(startup.get("status"))
    live = startup.get("build_commit")
    if not same_commit(live, wanted):
        return BAD, f"The version that answers is {str(live or 'unknown')[:8]}, not {wanted[:8]}.", (
            "The new version is not live. In Replit, look whether publishing finished or was refused. "
            "It is refused between 09:25 and 16:05 New York time on market days.")
    if status != "ready":
        return BAD, STARTUP.get(status, f"It says '{status}'."), ASK
    code, beat, error = uptime_check.fetch("/api/heartbeat")
    if beat is None or "tradable" not in beat:
        return BAD, f"It runs, but its health page gives no usable answer ({error or code}).", ASK
    if beat.get("problems"):
        return BAD, "It runs, but the background work is not all going yet: " + ", ".join(beat["problems"]) + ".", ASK
    if beat["tradable"] is not True:
        return PAUSED, "It runs, but trading is paused.", (
            "A pause just after publishing is normal and ends by itself within about 20 minutes. If it is still there "
            "after 40 minutes: Risk & Safety, Recovery, Resume paper recovery, and read its answer.")
    minutes = running_minutes(startup.get("boot_at"))
    since = "at an unknown time" if minutes is None else f"{minutes} minutes ago" if minutes < 120 else f"{minutes // 60} hours ago"
    older = ("" if minutes is None or minutes < 30 else
             "If you published after that, this is still the old one: run this again in ten minutes. ")
    return GOOD, f"All well. Version {str(live or 'unknown')[:8]} runs, started {since}, and is not halted.", (
        f"{older}Kill Switch and Pause Strategies cannot be seen from here; the Overview shows them. Nothing to do.")


def watch(wanted: str | None, *, minutes: float = 15, every: float = 20, say=print, sleep=time.sleep,
          clock=time.monotonic) -> int:
    began, last = clock(), None
    while True:
        result, text, advice = look(wanted)
        passed = clock() - began
        if text != last:
            say(f"{int(passed // 60):02d}:{int(passed % 60):02d}  {text}")
            last = text
        if result == GOOD or passed + every > minutes * 60:
            say(f"\n{advice}")
            return result
        sleep(every)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("commit", nargs="?", help="the version that should be live")
    parser.add_argument("--url", default=uptime_check.APP_URL)
    parser.add_argument("--minutes", type=float, default=15)
    args = parser.parse_args()
    uptime_check.APP_URL = args.url.rstrip("/")
    wanted = args.commit or expected_commit()
    print(f"Looking at {uptime_check.APP_URL} for version {(wanted or 'any')[:8]}. This can take {args.minutes:g} minutes; "
          "Control-C stops it and changes nothing.", flush=True)
    try:
        return watch(wanted, minutes=args.minutes, say=lambda line: print(line, flush=True))
    except KeyboardInterrupt:
        return BAD


if __name__ == "__main__":
    sys.exit(main())
