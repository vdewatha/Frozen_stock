# Operational hardening runbook

## Required checks

Run the deployment probe after migrations and before enabling unattended paper
promotion:

```bash
PYTHONPATH=. python3.11 scripts/verify_operational_hardening.py
```

The probe checks PostgreSQL advisory-lock support, the Redis scheduler lease,
worker lease expiry, the tamper-evident audit chain, backup tooling, and the
live-trading guard. A `breach` fails the command. An `unknown` requires
operator review and must not be treated as healthy.

## Incident procedure

1. Stop new paper entries with the paper kill switch. It keeps the stop-losses
   at the broker. Halt account keeps them
   too. Kill Switch, Halt account and Cancel orders each stay in
   force until an operator lifts them; no automatic resume does, whatever
   system pause comes before or after. Cancel orders also cancels every
   stop-loss, and none is put back until paper trading resumes.
2. Do not retry uncertain broker submissions.
3. Preserve the deployment/configuration digest and audit-chain report.
4. Reconcile Alpaca account, positions, fills, and in-flight orders.
5. Run the backup/restore probe against a disposable restore target.
6. If model state is implicated, cancel/flatten through the recovery endpoint
   and roll back to the recorded last-known-good binding.
   Cancel and flatten cancels every order first, protective stops included,
   then sells each position on its own. Read its result: it lists what was
   sold, what is only waiting at the broker, and what was not sold and has no
   stop. Outside the regular session it can sell nothing, but the stops are
   still cancelled. Pressing it again replaces open sells and retries the rest.
7. Revalidate monitoring, broker, feed, worker, and scheduler evidence.
8. Wait for the recovery cooldown, then resume only with operator approval.
   Explained technical halts (stale heartbeat, transient broker error that
   reconciles clean, repaired feed gap, drawdown pause after the window
   resets) resume automatically once cooldown, reconciliation, accounting,
   in-flight-order and monitoring gates are clear; see
   `autonomous-paper-soak.md`. Every other halt still needs this step.
   Resume paper recovery also turns the kill switch off, whoever turned it on.
   Resume beside Pause Strategies is separate: it puts back the strategies
   that Pause stopped, each at the status it had, and starts no other.
9. If the incident calls the standing paper mandate into question, revoke it
   (`POST /api/stock/learning-cycles/paper-mandate/{id}/revoke`). Pending
   minted approvals are withdrawn and scheduled handoffs defer again.
10. Confirm the incident alert reached the external channel (notification
    center, "External alerts"). An `unconfigured` or `failed` row means the
    alert was only visible in the app.

## Backup and restore proof

Set `DATABASE_URL` to the source database and provide a disposable
`RESTORE_DATABASE_URL` with `RESTORE_TARGET_DISPOSABLE=true`:

```bash
RESTORE_TARGET_DISPOSABLE=true \
  python3.11 scripts/verify_postgres_backup_restore.py
```

The script does not print either database URL. The restore target must be
disposable because `pg_restore --clean` replaces objects in that database.
It refuses to restore over the source or to write over an existing backup file,
and says so when it made a backup but restored nothing. `--from-backup FILE`
checks a backup that already exists. What to do when the database is really
lost: `database-recovery.md`.

## Chaos scenarios

- Kill the Celery worker: the independent watchdog must continue to heartbeat
  and pause the paper path when monitoring/reconciliation evidence becomes
  stale.
- Kill the scheduler: the Redis lease expires; a replacement beat may acquire
  it, while a second live scheduler is rejected.
- Drop broker connectivity during cancellation or submission: the account
  remains halted and the order remains pending/unknown until reconciliation.
- Restart the API and worker: restart reconciliation must import broker truth
  before any resume decision.
- Corrupt an audit row in a disposable database: the audit-chain check must
  report `breach`; production audit rows are append-only at the database layer.