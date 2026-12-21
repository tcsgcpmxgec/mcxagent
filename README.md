# MCX Agent

**MCX crude-oil market-data, research, and paper-trading platform** for
CRUDEOIL and CRUDEOILM futures. The strategy engine combines momentum,
M1–M2 term structure (curve), and volatility-aware position sizing.

> **Risk notice:** This repository is software for research and paper trading.
> It is not investment advice, does not promise returns, and is not production
> brokerage software. The broker adapter contains a live-order code path;
> keep `TRADING_MODE=PAPER` and do not enable live orders until you have
> independently reviewed the code, broker permissions, and all risk controls.

## Strategy overview

The CMV engine in `cmv/` is deterministic. LLMs are not on the entry, sizing,
or exit decision path. Gemini is used only for optional market summaries.

| Component | Implementation |
|---|---|
| Momentum | 15-minute trend, moving-average alignment, breakout, and daily bias |
| Curve | Relative M1–M2 spread methods: z-score, carry, or carry momentum |
| Risk and exits | ATR-based sizing, initial/trailing stops, daily loss limit, position cap, kill switch |
| Contract rollover | Expiry-aware M1/M2 selection using the broker instruments dump |
| Research | Backtests call the same CMV decision functions as the live paper runner |

Defaults are documented in `cmv/config.py` and can be overridden with
`CMV_*` environment variables. Risk controls are in `core/risk_limits.py`.

## Architecture

- **FastAPI** API and dashboard (`main.py`, `templates/`)
- **Kite Connect** market data and session handling (`data_feed.py`, `core/kite_session.py`)
- **CMV engine** and live loop (`cmv/`, `engine_runner.py`)
- **Redis** paper ledger and tick buffer (`services/redis_client.py`)
- **Google Cloud Storage** decision journal and historical data (optional GCP deployment)
- **Firestore / BigQuery** telemetry (optional GCP deployment)
- **Telegram** alerts and operator webhook (optional; webhook secret is mandatory)

## Requirements

- Python 3.11
- Redis 5.x
- A Kite Connect account and API credentials for live market data
- Google Cloud project and Application Default Credentials for GCS, Secret Manager,
  Firestore, or BigQuery features

## Local setup

1. Create a virtual environment and install dependencies:

   ```bash
   python3.11 -m venv .venv
   source .venv/bin/activate
   python -m pip install --upgrade pip
   pip install -r requirements.txt
   ```

2. Start Redis and configure the application environment. At minimum, set
   `REDIS_HOST`, `REDIS_PORT`, `BROKER_API_KEY`, `BROKER_API_SECRET`,
   and `BROKER_ACCESS_TOKEN`. For Google Cloud features also set
   `GCP_PROJECT_ID` and authenticate with Application Default Credentials.
   Store secrets in a secret manager for deployed environments; do not commit
   real values to `.env` or source control.

3. Start the API:

   ```bash
   export APP_ENV=development
   export TRADING_MODE=PAPER
   export REQUIRE_REDIS=true
   export REDIS_HOST=127.0.0.1
   export REDIS_PORT=6379
   uvicorn main:app --host 127.0.0.1 --port 8080
   ```

   Dashboard: `http://127.0.0.1:8080/`
   Liveness: `http://127.0.0.1:8080/healthz`

Do not expose the dashboard or API directly to the public internet without
adding authentication, TLS, rate limiting, and a deployment-specific access
policy. State-changing admin endpoints require `X-Admin-Key`. Configure a
high-entropy `ADMIN_API_KEY` before exposing them.

## Docker

Build the production image:

```bash
docker build -t mcxagent:local .
```

Run it with a reachable Redis server and secret values injected at runtime:

```bash
docker run --rm -p 8080:8080 \
  -e APP_ENV=production \
  -e TRADING_MODE=PAPER \
  -e REQUIRE_REDIS=true \
  -e REDIS_HOST=host.docker.internal \
  -e REDIS_PORT=6379 \
  -e ADMIN_API_KEY \
  -e BROKER_API_KEY \
  -e BROKER_API_SECRET \
  -e BROKER_ACCESS_TOKEN \
  -e GCP_PROJECT_ID \
  mcxagent:local
```

On Linux, configure the appropriate host gateway or use a private Docker
network instead of assuming `host.docker.internal` is available.

## Google Cloud Run

The repository includes `Dockerfile` and `cloudbuild.yaml` for a Cloud Build
pipeline. Review and customize the substitutions before using it:

- `_REGION`, `_SERVICE_NAME`, and `_AR_REPO`
- `_HISTORY_BUCKET` and the Cloud Storage permissions
- Runtime service account and least-privilege IAM roles
- Private network / VPC access to Redis and `REDIS_HOST`
- Secret Manager secret names and `TELEGRAM_WEBHOOK_SECRET`

The engine currently runs as an in-process background task. Keep Cloud Run
at **one instance** until the engine is moved behind a distributed leader
lease or a dedicated worker service. The deployment must set
`TRADING_MODE=PAPER`, `REQUIRE_REDIS=true`, and configure a durable Redis
service. The application intentionally fails startup when required Redis
is unavailable rather than silently losing ledger state.

The deploy script can create cloud resources and change IAM policy. Read it
before executing, and use a dedicated runtime service account with only the
permissions the selected features need. Do not run deployment scripts with
broad project-owner credentials.

## Backtesting and tests

Example backtest invocation (replace the data files, contract expiries, and
GCS options with your own verified dataset):

```bash
python -m research.cmv_backtest \
  --m1 path/to/M1.parquet \
  --m2 path/to/M2.parquet \
  --m1-expiry YYYY-MM-DD \
  --m2-expiry YYYY-MM-DD \
  --out cmv_backtest.json
```

Run the unit and integration tests:

```bash
python -m unittest discover -s tests -t . -v
```

## Security

- Never commit API keys, access tokens, admin keys, webhook secrets, service
  account keys, or production datasets.
- Configure `TELEGRAM_WEBHOOK_SECRET` before registering a Telegram webhook.
  Requests are rejected if the secret is absent or does not match.
- Use `ADMIN_API_KEY` for state-changing admin endpoints.
- Production deployments should set `REQUIRE_REDIS=true`; memory fallback is
  only intended for tests and local development.
- Keep `TRADING_MODE=PAPER`. Live trading is not enabled by the supplied
  Cloud Build deployment configuration.
- Rotate any credential that may have appeared in Git history, logs, or chat.

See [SECURITY.md](SECURITY.md) for vulnerability reporting guidance.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Please include tests for strategy,
risk-control, and execution changes. Never use guessed or synthetic prices as
market data in production paths.
