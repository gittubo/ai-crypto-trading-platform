"""The execution worker process (ADR 0010 §13, plan amendment A3)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.execution.accounting import VersionPnl
from app.execution.cycle import KIND
from app.execution.worker import handlers, main, pnl_row, pnl_table, schedule
from app.jobs import queue
from app.jobs.worker import Worker
from tests.conftest import UNREACHABLE_DATABASE_URL
from tests.execution.test_accounting import db
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT

API_ROOT = Path(__file__).resolve().parents[2]

# What the execution process must never load: model clients, the code that calls them,
# the local-model libraries, and the other entry points.
FORBIDDEN = (
    "anthropic",
    "openai",
    "fastembed",
    "faster_whisper",
    "app.knowledge",
    "app.research",
    "app.decisions",
    "app.explanations",
    "app.cli",
    "app.main",
    "app.api",
)

PROBE = "import json, sys, app.execution.worker; print(json.dumps(sorted(sys.modules)))"


def test_the_worker_imports_no_model_client() -> None:
    """Checked in a fresh interpreter, so nothing another test imported can hide a path."""
    out = subprocess.run(  # noqa: S603 - a constant argv, run by this interpreter
        [sys.executable, "-c", PROBE], cwd=API_ROOT, capture_output=True, text=True, check=True
    )
    loaded = json.loads(out.stdout)
    assert "app.execution.cycle" in loaded  # the probe saw the worker's own closure
    found = [m for m in loaded if any(m == f or m.startswith(f + ".") for f in FORBIDDEN)]
    assert found == []


def test_the_worker_refuses_any_mode_but_paper(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", UNREACHABLE_DATABASE_URL)
    monkeypatch.setenv("TRADING_MODE", "research")
    assert main(["pnl"]) == 2  # before any connection is attempted
    assert "only in paper mode" in capsys.readouterr().err


def pnl(**over: Any) -> VersionPnl:
    values: dict[str, Any] = {
        "account_id": "legacy",
        "accounting_model": "legacy",
        "version_id": 7,
        "instrument": "BTC-USD",
        "bought": Decimal("2"),
        "sold": Decimal("1"),
        "venue_profile": "legacy_paper",
        "open_quantity": Decimal("1"),
        "average_cost": Decimal("100"),
        "fees": Decimal("0.5"),
        "realised": Decimal("3"),
        "unrealised": Decimal("4"),
    }
    return VersionPnl(**(values | over))


def test_the_pnl_report_is_labelled_as_simulated() -> None:
    table = pnl_table([pnl(), pnl(version_id=8, unrealised=None)])
    head, columns, first, second = table.splitlines()
    assert "simulated (paper)" in head and "Not live" in head
    assert columns.split() == [
        "account_id",
        "accounting_model",
        "venue_profile",
        "version_id",
        "instrument",
        "open_quantity",
        "fees",
        "realised",
        "unrealised",
        "net",
    ]
    assert first.split() == [
        "legacy",
        "legacy",
        "legacy_paper",
        "7",
        "BTC-USD",
        "1",
        "0.5",
        "3",
        "4",
        "6.5",
    ]
    assert second.split()[-2:] == ["n/a", "n/a"]  # no mark: no guessed figure
    assert pnl_row(pnl())["basis"] == "simulated (paper)"
    assert "No paper fills yet." in pnl_table([])


def with_engine[T](env: REnv, go: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    async def wrapper() -> T:
        engine = create_async_engine(env.url)
        try:
            return await go(engine)
        finally:
            await engine.dispose()

    return asyncio.run(wrapper())


@db
def test_one_cycle_is_scheduled_per_minute(ready: REnv) -> None:
    async def go(engine: AsyncEngine) -> list[bool]:
        at = CHECK_AT.replace(second=5)
        return [
            await schedule(engine, at),
            await schedule(engine, at + timedelta(seconds=40)),
            await schedule(engine, at + timedelta(minutes=1)),
        ]

    assert with_engine(ready, go) == [True, False, True]
    rows = ready.sql("SELECT kind, max_attempts FROM jobs ORDER BY id").all()
    assert [(r.kind, r.max_attempts) for r in rows] == [(KIND, 1), (KIND, 1)]


@db
def test_the_worker_claims_only_the_execution_cycle(ready: REnv) -> None:
    async def go(engine: AsyncEngine) -> list[bool]:
        async with engine.begin() as conn:
            await queue.enqueue(conn, kind="ingest.poll", key="other", payload={})
        await schedule(engine, CHECK_AT)
        worker = Worker(engine, handlers(None), worker_id="test")
        return [await worker.run_once(), await worker.run_once()]

    assert with_engine(ready, go) == [True, False]
    rows = ready.sql("SELECT kind, status FROM jobs ORDER BY id").all()
    assert [(r.kind, r.status) for r in rows] == [("ingest.poll", "queued"), (KIND, "succeeded")]
