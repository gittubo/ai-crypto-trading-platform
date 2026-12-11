# AI Crypto Trading Platform

Personal-first crypto **research and paper-trading** platform. See
[`docs/PRODUCT_BLUEPRINT.md`](docs/PRODUCT_BLUEPRINT.md) for scope and
[`CLAUDE.md`](CLAUDE.md) for engineering and safety rules.

**Current state: Milestone 1 (market data).** Public BTC-USD and ETH-USD candles from
Coinbase Exchange are ingested, validated and stored immutably. There is no strategy code
and no trading connectivity. See [`docs/IMPLEMENTATION_PLAN.md`](docs/IMPLEMENTATION_PLAN.md).

## Safety

Live trading is **impossible in this build**. Setting `TRADING_MODE=live_assisted` or
`live_autonomous` makes the API refuse to start. The switch is a code constant, not
configuration (see [ADR 0002](docs/ADR/0002-live-trading-safety-baseline.md)). There are no
exchange credential settings, and no endpoint can change state. The market-data client is
read-only and unauthenticated; it has no order or credential methods (a test pins this).

## Layout

```
services/api/   FastAPI backend (app/, migrations/, tests/)
apps/web/       Next.js status page
infra/docker/   Dockerfiles (docker-compose.yml is at the repo root)
scripts/        Database backup and restore
docs/           Blueprint, ADRs, implementation plan, runbooks
```

## Run locally with Docker

Requires Docker with Compose v2.

```bash
cp .env.example .env
```

Edit `.env` and set your own `POSTGRES_PASSWORD`. Then start the stack:

```bash
docker compose up --build
```

- API: http://127.0.0.1:8000/health/ready (OpenAPI docs at `/docs` outside production)
- Web: http://127.0.0.1:3000

Compose runs `alembic upgrade head` in a one-shot `migrate` service before starting the API
and the market-data `worker`. All ports bind to 127.0.0.1 only.

The `execution` service is the paper execution worker
([ADR 0010 §13](docs/ADR/0010-paper-execution.md)): once a minute it matches, reconciles,
accounts and places paper orders for approved risk checks. It runs on paper only and gets no
model keys. Paper PnL per strategy version, labelled simulated:

```bash
docker compose run --rm execution python -m app.execution.worker pnl
```

## Market data

Operated through a CLI; see the [market-data runbook](docs/runbooks/market-data.md) and
[ADR 0004](docs/ADR/0004-market-data-ingestion.md).

```bash
cd services/api
uv run --env-file ../../.env python -m app.cli contract-check
uv run --env-file ../../.env python -m app.cli sync-instruments
uv run --env-file ../../.env python -m app.cli backfill
uv run --env-file ../../.env python -m app.cli worker
```

Other commands: `jobs`, `quality-report`, `snapshot create|verify`. Backups:
[backup and restore runbook](docs/runbooks/backup-restore.md).

## Run the backend without Docker

Requires Python 3.12, [uv](https://docs.astral.sh/uv/) and a PostgreSQL 16 database.

```bash
cd services/api
uv sync
uv run --env-file ../../.env alembic upgrade head
uv run --env-file ../../.env uvicorn app.main:create_app --factory --reload
```

## Run the frontend without Docker

```bash
cd apps/web
npm install
API_BASE_URL=http://127.0.0.1:8000 npm run dev
```

## Checks

The same checks run in CI (`.github/workflows/ci.yml`).

```bash
cd services/api
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Database integration tests run only when `TEST_DATABASE_URL` points at a **disposable**
database. They migrate it down to empty and back up.

```bash
TEST_DATABASE_URL=postgresql+psycopg://trading_test:trading_test@127.0.0.1:5432/trading_test uv run pytest
```

Frontend checks:

```bash
cd apps/web && npm run lint && npm run typecheck && npm run build
```

## Health endpoints

| Endpoint | Meaning | Touches dependencies |
|---|---|---|
| `GET /health/live` | Process is up. Use for restarts. | No |
| `GET /health/ready` | Can serve work. Returns 503 if the database is unavailable. | Yes |

Both report `trading_mode`, `live_trading_supported` and `live_trading_permitted`.
