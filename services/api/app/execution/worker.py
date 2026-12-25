"""The execution worker (ADR 0010 §13, plan amendment A3): its own process, and the only
one that runs execution jobs.

    python -m app.execution.worker run    # schedule and run one execution cycle a minute
    python -m app.execution.worker once   # one cycle now, without the queue
    python -m app.execution.worker pnl    # paper PnL attributed per strategy version

It claims only the ``execution.cycle`` job kind, and the general worker (``app.cli
worker``) has no handler for it. This module imports nothing that calls a model:
``tests/execution/test_worker.py`` checks its import closure in a fresh interpreter. When
exchange keys exist, this process alone receives them; the API and the general worker
never do.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import socket
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import accounts
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.core.safety import TradingMode
from app.db.session import create_engine
from app.execution.accounting import BASIS, VersionPnl, pnl_by_version
from app.execution.cycle import KIND, CycleReport, Desk, ExecutionCycle, minute_key
from app.execution.executor import Executor
from app.execution.notify import Notifier, notifier_from
from app.execution.paper import PaperVenue
from app.execution.watchdog import watch
from app.jobs import queue
from app.jobs.worker import Handler, Worker

LEASE: Final = timedelta(minutes=5)
PNL_COLUMNS: Final = (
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
)
log = get_logger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.execution.worker", description="paper execution worker"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="schedule and run one execution cycle a minute")
    sub.add_parser("once", help="run one execution cycle now")
    pnl = sub.add_parser("pnl", help="paper PnL attributed per strategy version")
    pnl.add_argument("--json", action="store_true", help="one JSON object per line")
    return parser


async def cycle_for(engine: AsyncEngine, notifier: Notifier | None) -> ExecutionCycle:
    """One desk per registered account, inert ones included: nothing trades there, and an
    order that turned up all the same would be found."""
    async with engine.connect() as conn:
        registered = await accounts.registered(conn)
    desks = []
    for account in registered:
        venue = PaperVenue(engine, account.account_id)
        desks.append(Desk(Executor(engine, venue, mode=TradingMode.PAPER), venue))
    return ExecutionCycle(desks, notifier=notifier)


def handlers(notifier: Notifier | None) -> dict[str, Handler]:
    async def run_cycle(engine: AsyncEngine, _: Mapping[str, Any]) -> None:
        await (await cycle_for(engine, notifier)).run()

    return {KIND: run_cycle}


async def schedule(engine: AsyncEngine, now: datetime | None = None) -> bool:
    """Enqueue this minute's cycle, once. A failed cycle is not retried: the next one
    redoes everything it would have done."""
    async with engine.begin() as conn:
        return await queue.enqueue(
            conn, kind=KIND, key=minute_key(now or datetime.now(UTC)), payload={}, max_attempts=1
        )


def pnl_row(p: VersionPnl) -> dict[str, Any]:
    def s(v: Any) -> str | None:
        return None if v is None else format(v, "f")

    return {
        "basis": p.basis,
        "account_id": p.account_id,
        "accounting_model": p.accounting_model,
        "venue_profile": p.venue_profile,
        "version_id": p.version_id,
        "instrument": p.instrument,
        "bought": s(p.bought),
        "sold": s(p.sold),
        "open_quantity": s(p.open_quantity),
        "average_cost": s(p.average_cost),
        "fees": s(p.fees),
        "realised": s(p.realised),
        "unrealised": s(p.unrealised),
        "net": s(p.net),
    }


def pnl_table(rows: Sequence[VersionPnl]) -> str:
    head = f"Paper PnL per strategy version. Basis: {BASIS}. Not live results."
    if not rows:
        return f"{head}\nNo paper fills yet."
    data = []
    for p in rows:
        row = pnl_row(p)
        data.append(["n/a" if row[c] is None else str(row[c]) for c in PNL_COLUMNS])
    widths = [max(len(c), *(len(r[i]) for r in data)) for i, c in enumerate(PNL_COLUMNS)]
    lines = [head, "  ".join(c.ljust(w) for c, w in zip(PNL_COLUMNS, widths, strict=True))]
    lines += ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in data]
    return "\n".join(lines)


def _report(report: CycleReport) -> str:
    return json.dumps({"basis": BASIS} | vars(report), sort_keys=True, default=str)


async def _run(args: argparse.Namespace, settings: Settings) -> int:
    engine = create_engine(settings)
    try:
        if args.command == "pnl":
            async with engine.connect() as conn:
                rows = await pnl_by_version(conn)
            if args.json:
                for p in rows:
                    print(json.dumps(pnl_row(p), sort_keys=True))
            else:
                print(pnl_table(rows))
            return 0
        notifier = notifier_from(settings)
        if args.command == "once":
            print(_report(await (await cycle_for(engine, notifier)).run()))
            return 0
        worker = Worker(
            engine,
            handlers(notifier),
            worker_id=f"execution:{socket.gethostname()}:{id(engine)}",
            lease=LEASE,
        )
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        log.info("execution_worker_started", notifier=notifier is not None)

        async def tick() -> None:
            await schedule(engine)

        # Beside the loop, which a pass that hangs would hold up.
        watchdog = asyncio.create_task(watch(engine, notifier))
        try:
            await worker.run_forever(stop, idle_sleep=2.0, tick=tick, tick_every=60.0)
        finally:
            watchdog.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
        return 0
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    if settings.trading_mode is not TradingMode.PAPER:
        # Fail closed: M7 executes on paper only, whatever else the mode allows.
        print(
            f"TRADING_MODE is {settings.trading_mode.value}: "
            "the execution worker runs only in paper mode",
            file=sys.stderr,
        )
        return 2
    return asyncio.run(_run(args, settings))


if __name__ == "__main__":
    sys.exit(main())
