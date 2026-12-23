"""Storing and loading the owner's risk policy (ADR 0009 §2).

Publishing appends a new version: only the owner may do it (checked here, and again by a
database trigger), and the caller must name the version it replaces. Loading fails closed.
Whatever stops the active policy being read and verified raises ``RiskUnavailableError``, and
every caller treats that as "approve nothing" (plan amendment A5).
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
from app.core import accounts
from app.risk.policy import RiskPolicy

Environment = Literal["paper"]
Unavailable = Literal[
    "no_policy",
    "invalid_policy",
    "database_unavailable",
    "no_account",  # the owner has not funded the paper account
    "invalid_account",  # the newest snapshot does not parse or does not add up
    "stale_account",  # positions valued at marks older than max_state_age_seconds
    "allocation_currency",  # a version's allocation or fills are not in the account currency
]
MAX_RATIONALE: Final = 2000
LIST_LIMIT: Final = 200


class RiskUnavailableError(Exception):
    """No verified policy can be used, so nothing may be approved."""

    def __init__(self, reason: Unavailable, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason: Unavailable = reason
        self.detail = detail


class PolicyConflictError(Exception):
    """The publish named a version that is no longer the newest, or changed nothing."""


@dataclass(frozen=True)
class StoredPolicy:
    id: int
    account_id: str
    environment: str
    version: int
    content_sha256: str
    # None when the stored body no longer parses or no longer matches its hash.
    policy: RiskPolicy | None
    rationale: str
    created_by: str
    created_at: datetime

    @property
    def verified(self) -> bool:
        return self.policy is not None


_SELECT = """
    SELECT r.id, r.account_id, r.environment, r.version, r.contract_version, r.body,
           r.content_sha256, r.rationale, p.name AS created_by, r.created_at
    FROM risk_policies r JOIN principals p ON p.id = r.created_by
    WHERE r.account_id = :account AND r.environment = :env
"""


def _verified(row: Any) -> RiskPolicy | None:
    try:
        policy = RiskPolicy.model_validate(row.body)
    except ValidationError:
        return None
    if (
        policy.content_hash() != row.content_sha256
        or policy.environment != row.environment
        or policy.contract_version != row.contract_version
    ):
        return None
    return policy


def _stored(row: Any) -> StoredPolicy:
    return StoredPolicy(
        id=row.id,
        account_id=row.account_id,
        environment=row.environment,
        version=row.version,
        content_sha256=row.content_sha256,
        policy=_verified(row),
        rationale=row.rationale,
        created_by=row.created_by,
        created_at=row.created_at,
    )


async def list_policies(
    conn: AsyncConnection, account_id: str, environment: Environment
) -> list[StoredPolicy]:
    """The account's policies, newest first, each marked verified or not."""
    rows = await conn.execute(
        text(_SELECT + " ORDER BY r.version DESC LIMIT :limit"),
        {"account": account_id, "env": environment, "limit": LIST_LIMIT},
    )
    return [_stored(r) for r in rows]


async def active_policy(
    conn: AsyncConnection, account_id: str, environment: Environment
) -> StoredPolicy:
    """The account's newest version, verified, or ``RiskUnavailableError``. An older version is
    never used in its place: if the newest is broken, nothing is approved until it is fixed."""
    row = (
        await conn.execute(
            text(_SELECT + " ORDER BY r.version DESC LIMIT 1"),
            {"account": account_id, "env": environment},
        )
    ).one_or_none()
    if row is None:
        raise RiskUnavailableError("no_policy", f"the owner has published no {environment} policy")
    stored = _stored(row)
    if not stored.verified:
        raise RiskUnavailableError(
            "invalid_policy",
            f"{environment} policy version {stored.version} fails its contract or hash check",
        )
    return stored


async def load_active_policy(
    engine: AsyncEngine, account_id: str, environment: Environment
) -> StoredPolicy:
    """``active_policy`` on its own connection, with a database failure reported as
    ``RiskUnavailableError`` rather than as an error a caller might treat as something else."""
    try:
        async with engine.connect() as conn:
            return await active_policy(conn, account_id, environment)
    except (DBAPIError, OSError) as exc:
        raise RiskUnavailableError("database_unavailable", type(exc).__name__) from exc


async def publish_policy(
    conn: AsyncConnection,
    principal: Principal,
    policy: RiskPolicy,
    *,
    account_id: str,
    rationale: str,
    expected_version: int | None,
) -> StoredPolicy:
    """Append ``policy`` as the account's next version. The caller has already re-authenticated the
    owner (the API does this); the owner check here and in the database is the backstop."""
    if not principal.is_owner:
        raise PermissionError("only the owner may publish a risk policy")
    rationale = rationale.strip()
    if not 1 <= len(rationale) <= MAX_RATIONALE:
        raise ValueError(f"a rationale of 1 to {MAX_RATIONALE} characters is required")
    environment = policy.environment
    registered = await accounts.quote_currency(conn, account_id)
    if registered is not None and registered != policy.quote_currency:
        raise PolicyConflictError(
            f"the policy is in {policy.quote_currency}, account {account_id} in {registered}"
        )
    # Serialise the account's publishes for this environment: the version check cannot race.
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"risk_policies:{account_id}:{environment}"},
    )
    current = (
        await conn.execute(
            text(
                "SELECT version, content_sha256 FROM risk_policies "
                "WHERE account_id = :account AND environment = :env ORDER BY version DESC LIMIT 1"
            ),
            {"account": account_id, "env": environment},
        )
    ).one_or_none()
    newest = current.version if current else None
    if newest != expected_version:
        raise PolicyConflictError(
            f"expected version {expected_version} is not the newest ({newest}); reload first"
        )
    sha = policy.content_hash()
    if current is not None and current.content_sha256 == sha:
        raise PolicyConflictError(f"identical to version {newest}: nothing to publish")
    version = (newest or 0) + 1
    row = (
        await conn.execute(
            text(
                """
                INSERT INTO risk_policies (account_id, environment, version, contract_version,
                                           body, content_sha256, rationale, created_by)
                VALUES (:account, :env, :version, :cv, CAST(:body AS jsonb), :sha, :rationale, :by)
                RETURNING id
                """
            ),
            {
                "account": account_id,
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
        action="risk.policy_published",
        payload={
            "account_id": account_id,
            "environment": environment,
            "version": version,
            "replaces": newest,
            "content_sha256": sha,
            "rationale": rationale,
        },
    )
    stored = (
        await conn.execute(
            text(_SELECT + " AND r.id = :id"),
            {"account": account_id, "env": environment, "id": row.id},
        )
    ).one()
    return _stored(stored)
