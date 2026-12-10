"""Operator CLI: ``python -m app.cli <command>``.

M1 exposes no HTTP endpoints for ingestion (they would need authentication first, see
ADR 0003); operators use this CLI. Settings validation runs first, so a live trading mode
refuses to start here exactly as it does for the API.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import socket
import sys
from collections.abc import Sequence
from datetime import datetime

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.db.session import create_engine
from app.jobs import queue
from app.jobs.worker import Worker
from app.market_data.contract import run_contract_check
from app.market_data.ingest import (
    DEFAULT_INSTRUMENTS,
    HISTORY_START,
    KIND_SYNC,
    NATIVE_INTERVALS,
    PROVIDER,
    Ingestor,
    plan_backfill,
)
from app.market_data.providers.coinbase import CoinbaseExchangeClient
from app.market_data.types import Interval

log = get_logger("app.cli")


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset, e.g. ...Z")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    worker = sub.add_parser("worker", help="run the job worker and scheduler")
    worker.add_argument("--no-schedule", action="store_true", help="only run queued jobs")

    sub.add_parser("sync-instruments", help="enqueue a trading-rules sync")

    backfill = sub.add_parser("backfill", help="enqueue historical backfill jobs")
    backfill.add_argument(
        "--symbol", action="append", choices=[s.symbol for s in DEFAULT_INSTRUMENTS]
    )
    backfill.add_argument(
        "--interval", action="append", choices=[i.value for i in NATIVE_INTERVALS]
    )
    backfill.add_argument("--start", type=_parse_time, default=HISTORY_START)
    backfill.add_argument("--end", type=_parse_time, default=None)

    sub.add_parser("jobs", help="show job counts by kind and status")
    sub.add_parser("contract-check", help="verify the live provider contract (read-only)")
    return parser


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)
    engine = create_engine(settings)
    try:
        if args.command == "contract-check":
            async with CoinbaseExchangeClient() as client:
                results = await run_contract_check(client)
            for r in results:
                print(json.dumps({"check": r.name, "ok": r.ok, "detail": r.detail}))
            return 0 if all(r.ok for r in results) else 1

        if args.command == "jobs":
            async with engine.connect() as conn:
                print(json.dumps(await queue.status_counts(conn), indent=2))
            return 0

        if args.command == "sync-instruments":
            async with engine.begin() as conn:
                await queue.enqueue(
                    conn,
                    kind=KIND_SYNC,
                    key=f"sync:{PROVIDER}:manual:{datetime.now().astimezone():%Y%m%dT%H%M%S}",
                    payload={},
                )
            return 0

        if args.command == "backfill":
            total = 0
            for symbol in args.symbol or [s.symbol for s in DEFAULT_INSTRUMENTS]:
                for interval in args.interval or [i.value for i in NATIVE_INTERVALS]:
                    total += await plan_backfill(
                        engine, symbol, Interval(interval), args.start, args.end
                    )
            print(json.dumps({"enqueued": total}))
            return 0

        if args.command == "worker":
            async with CoinbaseExchangeClient() as client:
                ingestor = Ingestor(client)
                worker = Worker(
                    engine, ingestor.handlers(), worker_id=f"{socket.gethostname()}:{id(engine)}"
                )
                stop = asyncio.Event()
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(sig, stop.set)
                log.info("worker_started", trading_mode=settings.trading_mode.value)

                async def tick() -> None:
                    await ingestor.schedule_due(engine)

                await worker.run_forever(stop, tick=None if args.no_schedule else tick)
            return 0
    finally:
        await engine.dispose()
    raise AssertionError(f"unhandled command {args.command}")  # pragma: no cover


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
