"""Making and storing decisions (ADR 0008 §4).

``make_decision`` decides the newest closed bar for one strategy version, instrument and
mode, and stores the answer under its decision key. The first stored answer is the
answer: asking again for the same bar returns it unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import audit
from app.contracts.intents import (
    EvidenceRef,
    Mode,
    NoTrade,
    SnapshotRef,
    StrategyRef,
    TradeIntent,
    parse_decision,
)
from app.decisions.engine import (
    DEFAULT_POLICY,
    ENGINE_VERSION,
    Context,
    DecisionPolicy,
    decide,
    no_trade,
)
from app.market_data import repository as repo
from app.market_data.market_snapshots import SnapshotRefusal, capture_market_snapshot
from app.market_data.types import Interval, ensure_utc, floor_to_interval
from app.quant.backtest import CostModel
from app.research import registry
from app.research.lifecycle import State

# Paper decisions only for versions the lifecycle has let into paper trading, and not
# yet live. Research decisions may be asked for any version.
PAPER_STATES: Final = frozenset(
    {State.PAPER_TRADING, State.ELIGIBLE_FOR_REVIEW, State.APPROVED_FOR_LIVE}
)
MAX_EVIDENCE: Final = 10
SYSTEM_ACTOR: Final = "decision-engine"


class CorruptDecisionError(RuntimeError):
    """A stored decision no longer matches its hash. Never expected; fail closed."""


@dataclass(frozen=True, slots=True)
class StoredDecision:
    id: int
    version_id: int
    decision: TradeIntent | NoTrade
    engine_version: str
    policy_version: str
    created_at: datetime
    created: bool  # False when the bar already had an answer


def newest_closed_bar(now: datetime, interval: Interval) -> datetime:
    return floor_to_interval(ensure_utc(now), interval) - interval.delta


def _stored(row: Any, *, created: bool) -> StoredDecision:
    decision = parse_decision(row.body)
    if decision.content_hash() != row.content_sha256:
        raise CorruptDecisionError(f"trade decision {row.id} does not match its hash")
    return StoredDecision(
        id=row.id,
        version_id=row.version_id,
        decision=decision,
        engine_version=row.engine_version,
        policy_version=row.policy_version,
        created_at=row.created_at,
        created=created,
    )


async def get_by_key(conn: AsyncConnection, key: str) -> StoredDecision | None:
    row = (
        await conn.execute(
            text("SELECT * FROM trade_decisions WHERE decision_key = :k"), {"k": key}
        )
    ).one_or_none()
    return None if row is None else _stored(row, created=False)


async def get_by_id(conn: AsyncConnection, decision_id: int) -> StoredDecision | None:
    row = (
        await conn.execute(
            text("SELECT * FROM trade_decisions WHERE id = :id"), {"id": decision_id}
        )
    ).one_or_none()
    return None if row is None else _stored(row, created=False)


async def list_decisions(
    conn: AsyncConnection,
    strategy_id: int,
    version_number: int | None = None,
    *,
    mode: Mode | None = None,
    limit: int = 100,
) -> list[StoredDecision]:
    """Newest first."""
    rows = await conn.execute(
        text(
            """
            SELECT d.* FROM trade_decisions d
            JOIN strategy_versions v ON v.id = d.version_id
            WHERE v.strategy_id = :s
              AND (CAST(:n AS integer) IS NULL OR v.number = :n)
              AND (CAST(:m AS text) IS NULL OR d.mode = :m)
            ORDER BY d.bar_open_time DESC, d.id DESC
            LIMIT :limit
            """
        ),
        {"s": strategy_id, "n": version_number, "m": mode, "limit": limit},
    )
    return [_stored(r, created=False) for r in rows]


async def _evidence(conn: AsyncConnection, version_id: int) -> list[EvidenceRef]:
    ids = await conn.execute(
        text(
            "SELECT id FROM backtest_runs WHERE version_id = :v AND status = 'succeeded' "
            "ORDER BY id DESC LIMIT :n"
        ),
        {"v": version_id, "n": MAX_EVIDENCE},
    )
    return [EvidenceRef(kind="backtest_run", id=i) for i in ids.scalars()]


async def _record(
    conn: AsyncConnection,
    version_id: int,
    decision: TradeIntent | NoTrade,
    *,
    policy: DecisionPolicy,
) -> StoredDecision:
    action = decision.action if isinstance(decision, TradeIntent) else None
    reason = decision.reason if isinstance(decision, NoTrade) else None
    snapshot = decision.market_snapshot
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO trade_decisions (decision_key, version_id, mode, kind, action,
                    reason, instrument, timeframe, bar_open_time, decided_at,
                    market_snapshot_id, contract_version, engine_version, policy_version,
                    content_sha256, body)
                VALUES (:key, :vid, :mode, :kind, :action, :reason, :instrument, :tf, :bar,
                    :at, :snap, :cv, :ev, :pv, :sha, CAST(:body AS jsonb))
                ON CONFLICT (decision_key) DO NOTHING
                RETURNING *
                """
            ),
            {
                "key": decision.decision_key,
                "vid": version_id,
                "mode": decision.mode,
                "kind": decision.kind,
                "action": action,
                "reason": reason,
                "instrument": decision.instrument,
                "tf": decision.timeframe,
                "bar": decision.bar_open_time,
                "at": decision.decided_at,
                "snap": None if snapshot is None else snapshot.snapshot_id,
                "cv": decision.contract_version,
                "ev": ENGINE_VERSION,
                "pv": policy.version,
                "sha": decision.content_hash(),
                "body": decision.canonical_json(),
            },
        )
    ).one_or_none()
    if row is None:  # another worker answered this bar first: its answer stands
        existing = await get_by_key(conn, decision.decision_key)
        if existing is None:  # pragma: no cover - the conflict means it exists
            raise RuntimeError("decision key conflict without a stored decision")
        return existing
    if isinstance(decision, TradeIntent):
        await audit(
            conn,
            actor=SYSTEM_ACTOR,
            action="decision.trade_intent",
            payload={
                "decision_id": row.id,
                "decision_key": decision.decision_key,
                "mode": decision.mode,
                "action": decision.action,
                "strategy_id": decision.strategy.strategy_id,
                "version_number": decision.strategy.version_number,
                "instrument": decision.instrument,
                "bar_open_time": decision.bar_open_time.isoformat(),
            },
        )
    return _stored(row, created=True)


async def make_decision(
    conn: AsyncConnection,
    *,
    strategy_id: int,
    version_number: int,
    instrument: str,
    mode: Mode,
    now: datetime,
    settle_delay: timedelta,
    provider: str,
    costs: CostModel | None = None,
    policy: DecisionPolicy = DEFAULT_POLICY,
) -> StoredDecision:
    """Decide the newest closed bar at ``now`` and store the answer.

    Raises ``registry.NotFoundError`` for an unknown version and ``CorruptVersionError``
    for one that no longer matches its hash. Every other obstacle is a stored no-trade
    with its reason.
    """
    now = ensure_utc(now)
    version = await registry.get_version(conn, strategy_id, version_number)
    spec = version.spec
    interval = Interval(spec.market.timeframe)
    ctx = Context(
        strategy=StrategyRef(
            strategy_id=strategy_id, version_number=version_number, spec_hash=version.spec_hash
        ),
        spec=spec,
        instrument=instrument,
        mode=mode,
        bar_open_time=newest_closed_bar(now, interval),
        decided_at=now,
    )
    existing = await get_by_key(conn, ctx.key)
    if existing is not None:
        return existing
    decision = await _decide(
        conn,
        ctx,
        version_id=version.id,
        state=version.state,
        settle_delay=settle_delay,
        provider=provider,
        costs=costs or CostModel(),
        policy=policy,
    )
    return await _record(conn, version.id, decision, policy=policy)


async def _decide(
    conn: AsyncConnection,
    ctx: Context,
    *,
    version_id: int,
    state: State,
    settle_delay: timedelta,
    provider: str,
    costs: CostModel,
    policy: DecisionPolicy,
) -> TradeIntent | NoTrade:
    spec = ctx.spec
    if ctx.instrument not in spec.market.instruments:
        return no_trade(
            ctx,
            "outside_strategy_scope",
            f"{ctx.instrument} is not one of the spec's instruments "
            f"({', '.join(spec.market.instruments)})",
        )
    if not spec.is_executable:
        return no_trade(
            ctx,
            "strategy_not_eligible",
            f"the spec has {len(spec.open_questions)} open questions and cannot be run",
        )
    if ctx.mode == "paper" and state not in PAPER_STATES:
        return no_trade(
            ctx,
            "strategy_not_eligible",
            f"the version is in {state}; paper decisions need paper_trading, "
            "eligible_for_review or approved_for_live",
        )
    iid = await repo.get_instrument_id(conn, provider=provider, symbol=ctx.instrument)
    if iid is None:
        return no_trade(ctx, "stale_data", f"no {ctx.instrument} market data is ingested")
    captured = await capture_market_snapshot(
        conn,
        instrument_id=iid,
        interval=Interval(spec.market.timeframe),
        bar_open_time=ctx.bar_open_time,
        bar_count=spec.warmup_bars + 1,
        now=ctx.decided_at,
        settle_delay=settle_delay,
    )
    if isinstance(captured, SnapshotRefusal):
        return no_trade(ctx, captured.reason, captured.detail)
    snap = captured.snapshot
    return decide(
        ctx,
        candles=captured.candles,
        snapshot=SnapshotRef(snapshot_id=snap.id, content_sha256=snap.content_sha256),
        costs=costs,
        evidence=await _evidence(conn, version_id),
        policy=policy,
    )
