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

from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.db.session import create_engine
from app.jobs import queue
from app.jobs.worker import Worker
from app.market_data import repository as repo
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
from app.market_data.quality import gap_report, record_gap_report
from app.market_data.snapshots import create_snapshot, get_snapshot, load_snapshot_candles
from app.market_data.types import Interval, floor_to_interval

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

    symbols = [s.symbol for s in DEFAULT_INSTRUMENTS]
    intervals = [i.value for i in Interval]

    quality = sub.add_parser("quality-report", help="record a gap report for a stored range")
    quality.add_argument("--symbol", required=True, choices=symbols)
    quality.add_argument("--interval", required=True, choices=intervals)
    quality.add_argument("--start", type=_parse_time, default=HISTORY_START)
    quality.add_argument("--end", type=_parse_time, default=None)

    snap = sub.add_parser("snapshot", help="create or verify a reproducible dataset snapshot")
    snap_sub = snap.add_subparsers(dest="snapshot_command", required=True)
    create = snap_sub.add_parser("create")
    create.add_argument("--name", required=True)
    create.add_argument("--symbol", required=True, choices=symbols)
    create.add_argument("--interval", required=True, choices=intervals)
    create.add_argument("--start", type=_parse_time, required=True)
    create.add_argument("--end", type=_parse_time, required=True)
    create.add_argument("--as-of", type=_parse_time, default=None)
    verify = snap_sub.add_parser("verify")
    verify.add_argument("--name", required=True)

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

        if args.command == "quality-report":
            interval = Interval(args.interval)
            end = args.end or floor_to_interval(datetime.now().astimezone(), interval)
            async with engine.begin() as conn:
                iid = await _instrument_id(conn, args.symbol)
                report = await gap_report(conn, iid, interval, args.start, end)
                report_id = await record_gap_report(conn, iid, report)
            print(
                json.dumps(
                    {
                        "report_id": report_id,
                        "expected": report.expected,
                        "present": report.present,
                        "missing": report.missing,
                        "missing_runs": len(report.missing_runs),
                        "largest_runs": [
                            [s.isoformat(), e.isoformat()]
                            for s, e in sorted(
                                report.missing_runs, key=lambda r: r[1] - r[0], reverse=True
                            )[:5]
                        ],
                    }
                )
            )
            return 0

        if args.command == "snapshot" and args.snapshot_command == "create":
            async with engine.begin() as conn:
                snapshot = await create_snapshot(
                    conn,
                    name=args.name,
                    instrument_id=await _instrument_id(conn, args.symbol),
                    interval=Interval(args.interval),
                    start=args.start,
                    end=args.end,
                    as_of=args.as_of,
                )
            print(
                json.dumps(
                    {
                        "name": snapshot.name,
                        "as_of": snapshot.as_of.isoformat(),
                        "rows": snapshot.row_count,
                        "sha256": snapshot.content_sha256,
                    }
                )
            )
            return 0

        if args.command == "snapshot" and args.snapshot_command == "verify":
            async with engine.connect() as conn:
                found = await get_snapshot(conn, args.name)
                if found is None:
                    print(json.dumps({"name": args.name, "ok": False, "error": "not found"}))
                    return 1
                await load_snapshot_candles(conn, found)  # raises on mismatch
            print(json.dumps({"name": args.name, "ok": True, "sha256": found.content_sha256}))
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


async def _instrument_id(conn: AsyncConnection, symbol: str) -> int:
    iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=symbol)
    if iid is None:
        raise SystemExit(f"instrument {symbol} unknown: run sync-instruments and the worker")
    return iid


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(build_parser().parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
