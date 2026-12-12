"""Storing and loading the owner's monitoring policy (ADR 0011 §4).

The same rules as the risk policy (ADR 0009 §2): publishing appends a new version, only the
owner may do it (checked here and by a database trigger), and the caller names the version
it replaces. Loading fails closed: a policy that does not parse or match its hash is never
used, and no older version is used in its place.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, audit
from app.monitoring.policy import CONTRACT_VERSION, MonitoringPolicy

Environment = Literal["paper"]
Unavailable = Literal["no_policy", "invalid_policy", "database_unavailable"]
MAX_RATIONALE: Final = 2000
LIST_LIMIT: Final = 200


class MonitoringUnavailableError(Exception):
    """No verified monitoring policy can be used."""

    def __init__(self, reason: Unavailable, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason: Unavailable = reason
        self.detail = detail


class MonitoringPolicyConflictError(Exception):
    """The publish named a version that is no longer the newest, or changed nothing."""


@dataclass(frozen=True)
class StoredMonitoringPolicy:
    id: int
    environment: str
    version: int
    content_sha256: str
    policy: MonitoringPolicy | None  # None: no longer parses or matches its hash
    rationale: str
    created_by: str
    created_at: datetime

    @property
    def verified(self) -> bool:
        return self.policy is not None


_SELECT = """
    SELECT m.id, m.environment, m.version, m.contract_version, m.body, m.content_sha256,
           m.rationale, p.name AS created_by, m.created_at
    FROM monitoring_policies m JOIN principals p ON p.id = m.created_by
    WHERE m.environment = :env
"""


def _verified(row: Any) -> MonitoringPolicy | None:
    try:
        policy = MonitoringPolicy.model_validate(row.body)
    except ValidationError:
        return None
    if (
        policy.content_hash() != row.content_sha256
        or policy.environment != row.environment
        or policy.contract_version != row.contract_version
    ):
        return None
    return policy


def _stored(row: Any) -> StoredMonitoringPolicy:
    return StoredMonitoringPolicy(
        id=row.id,
        environment=row.environment,
        version=row.version,
        content_sha256=row.content_sha256,
        policy=_verified(row),
        rationale=row.rationale,
        created_by=row.created_by,
        created_at=row.created_at,
    )


async def list_policies(
    conn: AsyncConnection, environment: Environment
) -> list[StoredMonitoringPolicy]:
    """Newest first, each marked verified or not."""
    rows = await conn.execute(
        text(_SELECT + " ORDER BY m.version DESC LIMIT :limit"),
        {"env": environment, "limit": LIST_LIMIT},
    )
    return [_stored(r) for r in rows]


async def active_policy(conn: AsyncConnection, environment: Environment) -> StoredMonitoringPolicy:
    """The newest version, verified, or ``MonitoringUnavailableError``."""
    row = (
        await conn.execute(text(_SELECT + " ORDER BY m.version DESC LIMIT 1"), {"env": environment})
    ).one_or_none()
    if row is None:
        raise MonitoringUnavailableError(
            "no_policy", f"the owner has published no {environment} monitoring policy"
        )
    stored = _stored(row)
    if not stored.verified:
        raise MonitoringUnavailableError(
            "invalid_policy",
            f"{environment} monitoring policy version {stored.version} fails its contract "
            "or hash check",
        )
    return stored


async def load_active_policy(
    engine: AsyncEngine, environment: Environment
) -> StoredMonitoringPolicy:
    """``active_policy`` on its own connection; a database failure is reported as
    ``MonitoringUnavailableError``."""
    try:
        async with engine.connect() as conn:
            return await active_policy(conn, environment)
    except (DBAPIError, OSError) as exc:
        raise MonitoringUnavailableError("database_unavailable", type(exc).__name__) from exc


async def publish_policy(
    conn: AsyncConnection,
    principal: Principal,
    policy: MonitoringPolicy,
    *,
    rationale: str,
    expected_version: int | None,
) -> StoredMonitoringPolicy:
    """Append ``policy`` as the next version. The API has already re-authenticated the
    owner; the owner check here and in the database is the backstop."""
    if not principal.is_owner:
        raise PermissionError("only the owner may publish a monitoring policy")
    rationale = rationale.strip()
    if not 1 <= len(rationale) <= MAX_RATIONALE:
        raise ValueError(f"a rationale of 1 to {MAX_RATIONALE} characters is required")
    if policy.contract_version != CONTRACT_VERSION:
        raise ValueError(
            f"new policies use contract {CONTRACT_VERSION}; contract "
            f"{policy.contract_version} only loads"
        )
    environment = policy.environment
    # The same lock the trigger takes, so the version check below cannot race.
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"monitoring_policies:{environment}"},
    )
    current = (
        await conn.execute(
            text(
                "SELECT version, content_sha256 FROM monitoring_policies "
                "WHERE environment = :env ORDER BY version DESC LIMIT 1"
            ),
            {"env": environment},
        )
    ).one_or_none()
    newest = current.version if current else None
    if newest != expected_version:
        raise MonitoringPolicyConflictError(
            f"expected version {expected_version} is not the newest ({newest}); reload first"
        )
    sha = policy.content_hash()
    if current is not None and current.content_sha256 == sha:
        raise MonitoringPolicyConflictError(f"identical to version {newest}: nothing to publish")
    version = (newest or 0) + 1
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO monitoring_policies (environment, version, contract_version, body,
                                                 content_sha256, rationale, created_by)
                VALUES (:env, :version, :cv, CAST(:body AS jsonb), :sha, :rationale, :by)
                RETURNING id
                """
            ),
            {
                "env": environment,
                "version": version,
                "cv": policy.contract_version,
                "body": policy.canonical_json(),
                "sha": sha,
                "rationale": rationale,
                "by": principal.id,
            },
        )
    ).one()
    await audit(
        conn,
        actor=principal.name,
        action="monitoring.policy_published",
        payload={
            "environment": environment,
            "version": version,
            "replaces": newest,
            "content_sha256": sha,
            "rationale": rationale,
        },
    )
    stored = (
        await conn.execute(text(_SELECT + " AND m.id = :id"), {"env": environment, "id": row.id})
    ).one()
    return _stored(stored)
