"""Operator CLI: ``python -m app.cli <command>``.

M1 exposes no HTTP endpoints for ingestion (they would need authentication first, see
ADR 0003); operators use this CLI. Settings validation runs first, so a live trading mode
refuses to start here exactly as it does for the API.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import signal
import socket
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import service as auth
from app.auth.service import AuthKeys, Scope
from app.contracts.intents import json_schema_text as decision_schema_text
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.db.session import create_engine
from app.decisions.jobs import DecisionScheduler
from app.explanations.service import DecisionExplainer
from app.jobs import queue
from app.jobs.worker import Worker
from app.knowledge.blobs import LocalBlobStore
from app.knowledge.claims import ClaimExtractor
from app.knowledge.embeddings import Embedder, build_embedder
from app.knowledge.llm import llm_from_settings
from app.knowledge.pipeline import (
    KnowledgePipeline,
    enqueue_extraction,
    enqueue_missing_embeddings,
    retry_failed_extractions,
)
from app.knowledge.transcribe import build_transcriber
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
from app.research.backtests import Backtester
from app.research.drafting import SpecDrafter
from app.research.tasks import FindingResearcher
from app.risk import kill_switch
from app.strategies.spec import json_schema_text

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
    extract_cmd = sub.add_parser(
        "knowledge-extract", help="enqueue text extraction for sources not yet extracted"
    )
    extract_cmd.add_argument(
        "--retry-failed",
        action="store_true",
        help="also queue failed sources again (e.g. after enabling transcription)",
    )
    sub.add_parser(
        "knowledge-embed", help="enqueue embedding for chunks without a current-model vector"
    )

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

    owner = sub.add_parser("create-owner", help="create the single owner account (password+TOTP)")
    owner.add_argument("--username", required=True)
    mfa = sub.add_parser("reset-owner-mfa", help="issue a new TOTP secret, end all sessions")
    mfa.add_argument("--username", required=True)
    token = sub.add_parser("create-agent-token", help="issue a scoped, expiring agent token")
    token.add_argument("--agent", required=True, help="agent principal name")
    token.add_argument("--scope", action="append", required=True, choices=[s.value for s in Scope])
    token.add_argument("--days", type=int, default=30)
    revoke = sub.add_parser("revoke-agent-token")
    revoke.add_argument("--prefix", required=True, help="the tpa_xxxxxxxx prefix")

    sub.add_parser("jobs", help="show job counts by kind and status")
    kill = sub.add_parser(
        "kill-switch",
        help="show or engage the kill switch (release needs the owner, re-authenticated)",
    )
    kill_sub = kill.add_subparsers(dest="kill_command", required=True)
    kill_sub.add_parser("status")
    kill_engage = kill_sub.add_parser("engage", help="stop all new orders; positions stay open")
    kill_engage.add_argument("--reason", required=True)
    sub.add_parser("contract-check", help="verify the live provider contract (read-only)")
    sub.add_parser("strategy-schema", help="print the StrategySpec v1 JSON Schema")
    sub.add_parser("decision-schema", help="print the trade decision v1 JSON Schema")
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

        if args.command in ("create-owner", "reset-owner-mfa"):
            keys = _auth_keys(settings)
            async with engine.begin() as conn:
                if args.command == "create-owner":
                    _, uri = await auth.create_owner(
                        conn, keys, name=args.username, password=_read_new_password()
                    )
                else:
                    uri = await auth.reset_owner_mfa(conn, keys, name=args.username)
            print(
                "Add this to your authenticator app now. It is shown once and contains "
                "the TOTP secret: do not paste it into chats, tickets or logs.",
                file=sys.stderr,
            )
            print(uri)
            return 0

        if args.command == "create-agent-token":
            async with engine.begin() as conn:
                token = await auth.create_agent_token(
                    conn,
                    agent_name=args.agent,
                    scopes=frozenset(Scope(s) for s in args.scope),
                    ttl=timedelta(days=args.days),
                    now=datetime.now(UTC),
                )
            print("Shown once. Store it in the agent's secret store.", file=sys.stderr)
            print(token)
            return 0

        if args.command == "revoke-agent-token":
            async with engine.begin() as conn:
                revoked = await auth.revoke_agent_token(conn, args.prefix, now=datetime.now(UTC))
            print(json.dumps({"revoked": revoked}))
            return 0 if revoked else 1

        if args.command == "knowledge-extract":
            async with engine.begin() as conn:
                ids = (
                    await conn.execute(
                        text("SELECT id FROM knowledge_sources WHERE status = 'uploaded'")
                    )
                ).scalars()
                enqueued = [i for i in ids if await enqueue_extraction(conn, i)]
                retried = await retry_failed_extractions(conn) if args.retry_failed else 0
            print(json.dumps({"enqueued": len(enqueued), "retried": retried}))
            return 0

        if args.command == "knowledge-embed":
            embedder = _embedder(settings)
            if embedder is None:
                raise SystemExit("EMBEDDING_PROVIDER is 'none': nothing to embed")
            async with engine.begin() as conn:
                count = await enqueue_missing_embeddings(conn, embedder.model_id)
            print(json.dumps({"enqueued": count, "model": embedder.model_id}))
            return 0

        if args.command == "kill-switch":
            # Talks to the database directly, so it works while the API is down (A4).
            async with engine.begin() as conn:
                if args.kill_command == "engage":
                    principal = await kill_switch.cli_principal(conn)
                    await kill_switch.engage(conn, principal, reason=args.reason, via="cli")
                state = await kill_switch.current_state(conn)
            last = state.last
            print(
                json.dumps(
                    {
                        "engaged": state.engaged,
                        "last": None
                        if last is None
                        else {**last.__dict__, "created_at": last.created_at.isoformat()},
                    },
                    indent=2,
                )
            )
            return 0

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
                knowledge = KnowledgePipeline(
                    LocalBlobStore(settings.blob_storage_dir),
                    _embedder(settings),
                    build_transcriber(
                        settings.transcription_provider.value,
                        settings.whisper_model,
                        settings.model_cache_dir,
                        cpu_threads=settings.transcription_cpu_threads,
                    ),
                )
                decisions = DecisionScheduler(provider=PROVIDER, settle_delay=client.settle_delay)
                handlers = {
                    **ingestor.handlers(),
                    **knowledge.handlers(),
                    **Backtester().handlers(),
                    **decisions.handlers(),
                    **FindingResearcher().handlers(),
                }
                llm = llm_from_settings(settings)
                if llm is not None:  # AI runs stay queued until a model is configured
                    handlers |= ClaimExtractor(
                        llm, max_input_chars=settings.llm_max_input_chars_per_run
                    ).handlers()
                    handlers |= SpecDrafter(llm).handlers()
                    handlers |= DecisionExplainer(llm).handlers()
                worker = Worker(
                    engine,
                    handlers,
                    worker_id=f"{socket.gethostname()}:{id(engine)}",
                )
                stop = asyncio.Event()
                loop = asyncio.get_running_loop()
                for sig in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(sig, stop.set)
                log.info("worker_started", trading_mode=settings.trading_mode.value)

                async def tick() -> None:
                    await ingestor.schedule_due(engine)
                    await decisions.schedule_due(engine)

                await worker.run_forever(stop, tick=None if args.no_schedule else tick)
            return 0
    finally:
        await engine.dispose()
    raise AssertionError(f"unhandled command {args.command}")  # pragma: no cover


def _embedder(settings: Settings) -> Embedder | None:
    return build_embedder(
        settings.embedding_provider.value, settings.embedding_model, settings.model_cache_dir
    )


def _auth_keys(settings: Settings) -> AuthKeys:
    if settings.app_secret_key is None:
        raise SystemExit("APP_SECRET_KEY is not set: refusing to create credentials")
    return AuthKeys(settings.app_secret_key.get_secret_value())


def _read_new_password() -> str:
    if sys.stdin.isatty():
        first = getpass.getpass("New owner password: ")
        if getpass.getpass("Repeat password: ") != first:
            raise SystemExit("passwords do not match")
    else:  # scripted use: one line on stdin, never a command-line argument
        first = sys.stdin.readline().rstrip("\n")
    try:
        auth.check_password_policy(first)
    except auth.PasswordPolicyError as exc:
        raise SystemExit(str(exc)) from exc
    return first


async def _instrument_id(conn: AsyncConnection, symbol: str) -> int:
    iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=symbol)
    if iid is None:
        raise SystemExit(f"instrument {symbol} unknown: run sync-instruments and the worker")
    return iid


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "strategy-schema":
        # Pure output: needs neither settings nor a database.
        sys.stdout.write(json_schema_text())
        return 0
    if args.command == "decision-schema":
        sys.stdout.write(decision_schema_text())
        return 0
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
