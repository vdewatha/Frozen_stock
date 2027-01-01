# If the database is lost

The shares and their stop-losses are at Alpaca, not in the database. They stay
there, and the stops keep working, while the app is down. There is no hurry.

Always prefer a backup, even one a day old, to an empty database. An empty one
loses everything the bot has learned and every approval.

## 1. Check the backup before using it

Restore it into a spare, empty database first, never into the live one:

```bash
RESTORE_DATABASE_URL=<spare database> RESTORE_TARGET_DISPOSABLE=true \
  python3.11 scripts/verify_postgres_backup_restore.py --from-backup <file>
```

It prints the schema version, the last time the account was checked with
Alpaca, and the number of orders, fills and open positions. The command refuses
to restore over `DATABASE_URL`. To make a backup by hand, leave `--from-backup`
out and add `--backup <new file>`.

## 2. Start from the backup

1. Stop the app, so that nothing writes while the database is replaced.
2. Restore. Run `alembic upgrade head` if the backup is older than the code.
3. Start the app. It reads the account, orders and fills from Alpaca before it
   may trade, and adds whatever happened since the backup.

What to expect:

- **Nothing was bought since the backup, or only the slow book bought:** it
  carries on by itself. The slow book counts the shares really held, so it does
  not buy them twice.
- **A stock was bought since the backup:** the app finds the shares but does not
  know the stop-loss that came with them. It stops trading with "Externally
  submitted nonterminal broker order requires manual review" and sends nothing.
  It stays stopped until a person acts. Every position keeps its stop.

To clear it, during market hours: in Alpaca, cancel only the open sell orders
that the app lists as source `broker_import`. At its next check the app puts its
own stop on those shares. Until then, usually a few minutes, they have none.
Trading resumes by itself once the checks are clear, often the next session.
Those shares belong to no strategy afterwards: only their stop or target sells
them, and their result counts for no strategy.

## 3. Start from an empty database

Sell everything at Alpaca first: cancel all orders, then close all positions.
Two approvals (the cent cash policy and the research venue) are only given to an
account that holds nothing.

1. `alembic upgrade head`, then start the app. It creates the standard strategies.
2. Paper account, **Initialize from broker**.
3. `python3.11 scripts/adopt_paper_cash_policy.py --confirm PAPER_CASH_ROUNDING_ONLY --apply`,
   then reconcile the account once more.
4. Record the venue evidence and the research venue again, and have a second
   person authorize each of them.
5. Record a new paper mandate.

If you initialize with positions still open, the app imports them, sells and
buys nothing, and waits as in part 2. It can be cleared in the same way, but the
slow book no longer knows its four weekly parts: on its next rebalance day it
sells about three quarters of its holdings and buys them back over three weeks.

Gone for good: which strategy made each trade, the reasons and lessons, forward
tests and their verdicts, trained models and the used-up test periods, the
research record, approvals, mandates, alerts and the audit log. Alpaca still has
the orders and fills, and they are imported again, without their strategies.
**Do not train a model on the new database as if its test period were unused:
the old one may already have looked at it.**

## How this was checked

On invented prices with a stand-in broker, 31 December 2026: the database was
replaced in the middle of a session by a two-hour-old copy and by an empty one,
with and without the steps above. No order was sent twice, no share lost its
stop except for the moment described, and the books matched Alpaca's again at
the first check. Backup and restore were run on PostgreSQL 17 with a year of
invented history. Not tried: a restore on the hosting service itself, and how
far back its own restore points go.
