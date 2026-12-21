# Maintainer notes

This file contains repository-level development guidance. Do not put personal
information, production project identifiers, credentials, or private incident
notes here.

## Project summary

MCX Agent is a Python FastAPI application for MCX crude futures market data,
research, and paper trading. The CMV strategy is implemented in `cmv/`.
`engine_runner.py` runs the strategy loop; `main.py` exposes the API and
dashboard. Kite Connect supplies market data. Redis persists the paper ledger.
Google Cloud services are optional deployment integrations.

## Non-negotiable development rules

- Keep `TRADING_MODE=PAPER` in development, tests, CI, and example deployment
  configuration.
- Never introduce synthetic, stale, or cached prices into production decision
  paths. Missing or stale broker data must fail closed.
- Do not put credentials, tokens, personal account data, or production resource
  identifiers in source files, tests, fixtures, logs, or documentation.
- Do not alter strategy parameters or risk rules without tests and a documented
  backtest comparison.
- Do not deploy or promote a change to production automatically from a pull
  request. Production deployments require an explicit maintainer action.
- Keep a single active engine worker. Multiple application instances can each
  start an engine loop; horizontal scaling requires a distributed leader lease
  or a separately deployed worker with singleton coordination.

## Development

Install dependencies with `pip install -r requirements.txt`.

Run the full test suite:

```bash
python -m unittest discover -s tests -t . -v
```

Build the container:

```bash
docker build -t mcxagent:local .
```

Before changing dependencies, use automated dependency updates and run the
full unit suite plus a container build. Before changing strategy logic, run
backtests on verified market data and preserve the report with the change.

## Deployment safety

Production requires a durable Redis instance, a private network connection
where applicable, Secret Manager configuration, least-privilege service
accounts, a unique deployment environment, and a configured Telegram webhook
secret when Telegram is enabled. Never silently fall back to an in-memory
ledger in production. Do not enable live brokerage execution as part of a
routine code upgrade.
