# Frozen_stock

A paper-trading stock bot with a control room: it trades an Alpaca paper account by rule, records why every order was sent or withheld, and tests its own rules. No real money moves unless the owner turns live trading on.

## Run & Operate

- `pnpm --filter @workspace/api-server run dev` — run the API, workers and Redis together on `PORT` (8080 on Replit)
- `bash scripts/run_local_app.sh` — run the whole app on your own machine for testing: API on :8080, dashboard on http://127.0.0.1:18936 (`/api` proxied), its own SQLite database, paper only, Celery workers off unless `LOCAL_WORKERS=true`; role keys are generated into `.local-app.env` (gitignored), where `DEV_PAPER_ALPACA_*` keys can be added to bind a paper account
- `pnpm run typecheck` — full typecheck across all packages
- `pnpm run build` — typecheck + build all packages
- `pnpm --filter @workspace/api-spec run codegen` — regenerate API hooks and Zod schemas from the OpenAPI spec
- `cd artifacts/api-server/backend && PYTHONPATH=. python3.11 -m alembic upgrade head` — apply database schema changes. Alembic owns the schema. **Never run `pnpm --filter @workspace/db run push` (or `push-force`)**: `lib/db` holds no tables, so the push compares an empty schema with the real database and offers to drop every table.
- Before publishing a change that adds a migration, run the Alembic command above in the workspace Shell first; publishing compares the development database with production.
- Required env: `DATABASE_URL` — Postgres connection string
- `PAPER_DIRECT_MONITOR_LOOP=true` means the stock monitor runs as a supervised process (`scripts/run_stock_monitor_loop.py`, every `PAPER_MONITOR_INTERVAL_SECONDS`), not as the `stock-monitoring-job` beat task. Locally the stack launcher (`run_local_stack.sh`) starts and restarts it; in production the Node gateway supervises it. With the flag off, Celery beat owns monitoring and no loop starts. `PAPER_WORKERS_ENABLED=false` skips it along with the workers.

## Stack

- pnpm workspaces, Node.js 24, TypeScript 5.9
- Backend: Python 3.11, FastAPI, SQLAlchemy, Alembic (`artifacts/api-server/backend`)
- Jobs: Celery workers and beat, Redis
- DB: PostgreSQL (SQLite for the local launcher and most tests)
- Gateway: a Node server (`artifacts/api-server/src`) that starts and supervises the Python API, the workers and the monitor loop
- Control room: React + Vite (`artifacts/strategy-control-room`)
- Broker and data: Alpaca paper account, free IEX and delayed consolidated bars, Yahoo daily history

## Where things live

- `artifacts/api-server/backend/app/models` — database tables; `artifacts/api-server/backend/alembic/versions` — migrations (the schema's source of truth)
- `artifacts/api-server/backend/app/api` — HTTP routes; `app/core/security.py` — which role each route needs
- `artifacts/api-server/backend/app/services` — trading, ledger, risk, learning and report logic
- `artifacts/api-server/backend/app/tasks/celery_app.py` — the job schedule (New York time); `app/tasks/jobs.py` — the jobs
- `artifacts/api-server/backend/tests` — backend tests (`python -m pytest`)
- `artifacts/strategy-control-room/src` — the control room screens
- `.replit` — deployment build and run commands and production settings
- `lib/db` — unused template package with an empty schema; see the warning under Run & Operate

## Architecture decisions

- One database per paper broker account. The workspace (development) and the published deployment each bind their own Alpaca paper account; neither reconciles an account whose orders the other places. Secrets are shared between environments, so development binds its account through `DEV_PAPER_ALPACA_API_KEY` / `DEV_PAPER_ALPACA_API_SECRET` / `DEV_PAPER_BROKER_ACCOUNT_ID` (read only when `ENVIRONMENT=local`, all three required together); without them the workspace refuses every broker call, because the shared keys belong to the published app; production keeps `PAPER_ALPACA_API_KEY` / `PAPER_ALPACA_API_SECRET` / `PAPER_BROKER_ACCOUNT_ID`. The legacy `ALPACA_API_KEY` / `ALPACA_API_SECRET` pair is market-data only and never places or reconciles orders.
- Switching a database to a different paper account goes through `POST /stock-paper/account-transition` (admin). It archives the old ledger with an audit event and never resets it; a fully broker-imported book may be handed off, but any open order or position that this database reserved itself blocks the transition.

## Product

- Overview: profit after costs against holding the index, positions, recent orders and why orders were withheld
- Paper trading by rule on a fixed symbol list plus symbols admitted from news, with risk limits, a kill switch and automatic pause and resume
- A passive index book traded alongside the rule strategies
- Learning: every loss diagnosed, rule changes tested before they are adopted, weekly reports

## User preferences

- Paper only. Turning on real-money trading is the owner's decision alone.
- No paid data.
- Commit messages and pull request descriptions carry no "Co-Authored-By" or "Generated with" lines.

## Gotchas

- Never run the Drizzle `push` scripts in `lib/db` (see Run & Operate).
- Publishing during market hours restarts the bot mid-session; the build step refuses it unless the market-hours override is set. Publish after 4:05 PM New York time.
- Production Redis keeps nothing across a restart; jobs missed during one are re-queued by the catch-up job.
- The hosted database answers in about 0.1 s a query, so a per-symbol query loop is slow; batch reads.

## Pointers

- See the `pnpm-workspace` skill for workspace structure, TypeScript setup, and package details
