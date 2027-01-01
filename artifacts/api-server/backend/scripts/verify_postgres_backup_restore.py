"""Verify a PostgreSQL custom-format backup and optional disposable restore.

Without ``--from-backup`` a fresh backup of DATABASE_URL is made (kept only when
``--backup`` names a file). With it, an existing backup file is checked instead
and DATABASE_URL is not needed.

The restore target must be explicitly marked disposable. This script never
prints database URLs or credentials.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit

# What the guide in docs/database-recovery.md asks the reader to look at.
SUMMARY = """
select 'schema version ' || version_num from alembic_version;
select 'no paper account' where not exists (select 1 from stock_paper_accounts where archived_at is null);
select 'paper account: ' || status || ', last checked with the broker '
       || coalesce(to_char(last_reconciled_at at time zone 'UTC', 'YYYY-MM-DD HH24:MI "UTC"'), 'never')
  from stock_paper_accounts where archived_at is null;
select 'orders ' || count(*) || ', newest ' || coalesce(to_char(max(created_at), 'YYYY-MM-DD HH24:MI'), 'none') from stock_paper_orders;
select 'fills ' || count(*) from stock_paper_fills;
select 'open positions ' || count(*) from stock_paper_positions where quantity <> 0;
"""


def _run(command: list[str], url: str) -> str:
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode:
        output = (result.stdout.replace(url, "[database]") if url else result.stdout)[-1000:].strip()
        raise RuntimeError(f"{command[0]} failed with exit code {result.returncode}: {output}")
    return result.stdout


def _libpq(url: str | None) -> str:
    """The app's own form of the address names a Python driver, which pg_dump does not know."""
    return (url or "").replace("postgresql+psycopg://", "postgresql://", 1)


def _same_database(first: str, second: str) -> bool:
    def place(url: str):
        parts = urlsplit(url)
        # A pooled address ("-pooler") reaches the same database as the direct one.
        host = (parts.hostname or "").replace("-pooler.", ".").replace("127.0.0.1", "localhost")
        return host, parts.port or 5432, unquote(parts.path)

    return place(first) == place(second)


def main() -> int:
    parser = argparse.ArgumentParser()
    files = parser.add_mutually_exclusive_group()
    files.add_argument("--backup", type=Path, default=None, help="write the new backup here and keep it")
    files.add_argument("--from-backup", type=Path, default=None, help="check this existing backup instead of making one")
    args = parser.parse_args()
    source = _libpq(os.environ.get("DATABASE_URL"))
    restore = _libpq(os.environ.get("RESTORE_DATABASE_URL"))
    if not source and not args.from_backup:
        raise SystemExit("DATABASE_URL is required")
    if restore and os.environ.get("RESTORE_TARGET_DISPOSABLE") != "true":
        raise SystemExit("RESTORE_TARGET_DISPOSABLE=true is required for a restore target")
    if restore and source and _same_database(source, restore):
        raise SystemExit("RESTORE_DATABASE_URL is the source database; a restore would replace it")
    if args.backup and args.backup.exists():
        raise SystemExit(f"{args.backup} already exists; choose a new name, or check it with --from-backup")
    if args.from_backup and not args.from_backup.is_file():
        raise SystemExit(f"{args.from_backup} is not a file")
    with tempfile.TemporaryDirectory(prefix="stock-backup-") as temp_dir:
        backup = args.from_backup or args.backup or Path(temp_dir) / "database.dump"
        if not args.from_backup:
            _run([
                "pg_dump", "--format=custom", "--no-owner", "--no-privileges",
                "--file", str(backup), source,
            ], source)
        _run(["pg_restore", "--list", str(backup)], source)
        if restore:
            _run([
                "pg_restore", "--clean", "--if-exists", "--no-owner",
                "--no-privileges", "--exit-on-error", "--dbname", restore, str(backup),
            ], restore)
            print(_run(["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-c", SUMMARY, restore], restore).strip())
            print("Backup restored into the disposable database. Check the lines above.")
        else:
            print("Backup can be listed. It was NOT restored: set RESTORE_DATABASE_URL to prove that it can be.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
