# Hosted research runtime

The published app is a Reserved VM deployment, and its gateway runs the paper
workers and beat. The direct research loops inside the API are off there. When
one is turned on, it is a daemon thread in the API: its Redis lease prevents
duplicate polls, but it cannot keep an instance alive.

## Safe deployment shape

Use the existing published deployment for the UI and API, and run
`artifacts/api-server/backend/scripts/run_hosted_research.py` as a separate
Replit Reserved VM background worker. Configure the worker with the same
production database and Redis URL, the read-only Alpaca data credentials, and:

```text
ENVIRONMENT=production
PAPER_HOSTED_RESEARCH_WORKER=true
ALLOW_LIVE_TRADING=false
IEX_RESEARCH_ENABLED=true
ACTIVE_MARKET_DATA_PROVIDER=alpaca_iex
ACTIVE_PAPER_BROKER=alpaca_paper
```

The worker starts one IEX collector and one leased scalp-research loop per
configured symbol. It stores only authenticated Alpaca IEX observations,
advances online research after a real observation, and never imports an order
task. If a persistent worker is not available, a Scheduled deployment can
invoke the IEX-only command once per minute during market hours; each
invocation is idempotent and lease-coordinated.

This does not authorize paper or live execution. It only makes multi-symbol
research collection durable enough to measure. Execution remains separately
gated by the existing paper controls, risk checks, and operator authorization.

The published configuration uses a private Redis sidecar when no `REDIS_URL`
is supplied. That sidecar is
per-instance and is not a substitute for the shared Redis URL required by a
durable Reserved VM; it prevents duplicate threads within one instance but
does not promise 24/7 uptime or cross-instance deduplication.
