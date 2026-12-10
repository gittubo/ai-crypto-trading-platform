# ADR 0001: Modular monolith, repository layout and Milestone 0 stack

- Status: Accepted (Redis/worker-framework deferral superseded by ADR 0003 D3)
- Date: 2026-12-10

## Context

The repository was empty at the start of Milestone 0: no code, no commits. The blueprint
(`docs/PRODUCT_BLUEPRINT.md` §8) and `CLAUDE.md` §10 prescribe a modular monolith with a
Next.js frontend, a Python/FastAPI backend and PostgreSQL. They also say: choose the
smallest reliable set for the current milestone, and do not create empty folders for
future ideas.

## Decision

**Layout.** One repository, three top-level code areas:

| Path | Contents |
|---|---|
| `services/api/` | FastAPI app (`app/`), Alembic migrations, tests |
| `apps/web/` | Next.js + TypeScript status page |
| `infra/docker/` | Dockerfiles; `docker-compose.yml` at the root |

`packages/contracts` and `packages/strategy-spec` (blueprint §8.3) are **not** created yet.
They will be added when something consumes them: the strategy DSL in M3, and shared
trade-intent/event schemas in M5.

**Backend module layout.** In M0 `app/` holds only cross-cutting code:

- `app/core/`: config, logging, safety policy
- `app/db/`: engine, ORM base, cross-cutting tables (`audit_events`)
- `app/api/`: HTTP routers

Each later milestone adds its own domain package (`app/market_data`, `app/knowledge`,
`app/research`, `app/quant`, `app/strategies`, `app/risk`, `app/execution`,
`app/portfolio`, `app/performance`) with these rules:

1. A domain exposes a small public interface (`service.py` and schemas). Other domains import
   only that, never internals or another domain's ORM models.
2. `risk` and `execution` depend on nothing in `research`, `knowledge` or the model layer.
   The LLM layer gets no import path to order placement (enforced by an import-linter
   contract once those packages exist).
3. Exchange-specific code lives only inside `execution/adapters/*` and
   `market_data/providers/*`.

**Stack choices and reasons.**

| Choice | Reason |
|---|---|
| Python 3.12, `uv` with a committed `uv.lock` | Reproducible installs; fast; one tool for venv and lock |
| FastAPI + Pydantic v2 + pydantic-settings | As specified; typed request/response and config validation |
| SQLAlchemy 2 (async) + psycopg 3 | One driver for both async runtime queries and sync Alembic migrations |
| Alembic | Versioned, reversible migrations (CLAUDE.md §3) |
| structlog, JSON to stdout | Machine-parseable logs with request IDs; a redaction processor masks secrets |
| ruff, mypy `--strict`, pytest | Fast lint, strict typing on money/risk code later, one test runner |
| Next.js 16 (App Router), server-rendered | The browser never calls the API or an exchange directly |

**Deliberately deferred** (each has a named milestone):

- Redis: nothing needs caching or locks yet; add it with the first background jobs (M1).
- Worker framework (Arq, Dramatiq or Celery): decide in M1, based on the market-data
  ingestion design. Jobs must be durable in Postgres, not only in Redis.
- Authentication: there are no sensitive endpoints in M0 (health only). Required before any
  account, strategy or trading endpoint exists (M2 at the latest).
- Metrics/tracing (Prometheus/OpenTelemetry): logs plus health checks are enough for M0.
  Add a `/metrics` endpoint with the first long-running worker.
- TimescaleDB and pgvector: add when data volume (M1) or retrieval (M2) needs them.

## Consequences

- One deployable backend; domain boundaries are enforced by convention and, from M3, by
  import-linter contracts in CI.
- Splitting out a separate service later (most likely `execution`/`risk`, for isolation of
  credentials) means moving a package behind a network interface, not rewriting it.
