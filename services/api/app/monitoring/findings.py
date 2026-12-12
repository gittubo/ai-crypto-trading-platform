"""Monitoring findings (ADR 0011 §7, slice E).

When the monitor holds a version, it records what it found: the conditions reached, with
their measured values and thresholds, in the same transaction as the hold. The finding is
append-only and is written by the system monitor alone. It then queues a research job,
which opens a hypothesis and a research task for the owner (``app.research.tasks``). The
monitor never imports the research layer: the job queue is the only link, so a model or a
research failure can never stop a hold.
"""

from __future__ import annotations

import json
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, PrincipalKind
from app.jobs import queue
from app.monitoring.health import Breach, VersionHealth

# The research layer handles this kind; ``app.research.tasks.KIND_FINDING`` must match.
KIND_FINDING: Final = "research.monitoring_finding"


def breach_rows(found: list[Breach]) -> list[dict[str, str]]:
    return [
        {
            "condition": b.condition,
            "measured": b.measured,
            "threshold": b.threshold,
            "detail": b.detail,
        }
        for b in found
    ]


async def record_finding(
    conn: AsyncConnection,
    principal: Principal,
    *,
    hold_id: int,
    health: VersionHealth,
    found: list[Breach],
) -> int:
    """Record what the monitor found when it made hold ``hold_id``, and queue the research
    job. Runs in the hold's transaction, so both are kept or neither is."""
    if principal.kind is not PrincipalKind.SYSTEM:
        raise PermissionError("only the system monitor records a finding")
    if not found:
        raise ValueError("a finding needs at least one breached condition")
    finding_id = (
        await conn.execute(
            text(
                """
                INSERT INTO monitoring_findings (strategy_id, version_id, hold_id, condition,
                    breaches, basis, measured_since, created_by)
                VALUES (:s, :v, :h, :c, CAST(:b AS jsonb), :basis, :since, :p)
                RETURNING id
                """
            ),
            {
                "s": health.strategy_id,
                "v": health.version_id,
                "h": hold_id,
                "c": found[0].condition,
                "b": json.dumps(breach_rows(found)),
                "basis": health.basis[:100],
                "since": health.measured_since,
                "p": principal.id,
            },
        )
    ).scalar_one()
    await queue.enqueue(
        conn,
        kind=KIND_FINDING,
        key=f"{KIND_FINDING}:{finding_id}",
        payload={"finding_id": finding_id},
    )
    return int(finding_id)
