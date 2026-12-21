"""Record which commit a deployment build was made from.

The release id used to be a hand-typed PAPER_BUILD_ID in .replit that nobody
updated: on 2026-12-19 the app, republished that afternoon, still reported
"paper-chained-pauses-20261106-v1", so /api/startup could not tell one release
from another. The build command now runs this script, and the gateway reads
the file it writes.

The commit is the newest one this checkout shares with origin/main: a Replit
publish adds its own local "Published your App" commits on top, which exist
nowhere else and would match nothing on GitHub. Where git or origin/main is
missing the id still carries the build time, so a new publish is always
distinguishable from the last one.

Pure standard library; never fails the build.

Usage: python3 write_build_info.py dist/build-info.json
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import subprocess
import sys


def _git(root: str, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.strip()
    return text if done.returncode == 0 and text else None


def build_info(root: str, now: datetime | None = None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    head = _git(root, "rev-parse", "HEAD")
    commit = _git(root, "merge-base", "HEAD", "origin/main") or head
    short = commit[:7] if commit else "nocommit"
    return {
        "build_id": f"{short}-{now.strftime('%Y%m%dT%H%MZ')}",
        "commit": commit,
        "head": head,
        "built_at": now.isoformat(timespec="seconds"),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 0
    try:
        info = build_info(os.path.dirname(os.path.abspath(__file__)))
        os.makedirs(os.path.dirname(os.path.abspath(argv[1])), exist_ok=True)
        with open(argv[1], "w", encoding="utf-8") as handle:
            json.dump(info, handle)
        print(f"[build-info] {info['build_id']}")
    except Exception as exc:  # the release id must never block a publish
        print(f"[build-info] not written: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
