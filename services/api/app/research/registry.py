"""Strategy registry: strategies, immutable versions and audited transitions (ADR 0006 §4-5).

A version is created once and never changed; any edit is a new version with its parent and
a stored diff. Its lifecycle state moves only through ``lifecycle.decide`` and every move
writes a transition row and an audit event in the same transaction. The database refuses
anything else (migration 0012), so this module is not the only line of defence.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, PrincipalKind, audit
from app.core import accounts
from app.core.safety import LIVE_TRADING_SUPPORTED
from app.quant.validation import DEFAULT_POLICY
from app.research.lifecycle import (
    Decision,
    Refusal,
    Requirement,
    State,
    decide,
    needs_open_entries,
)
from app.strategies.spec import StrategySpec

MAX_RATIONALE: Final = 4000
MAX_REASON: Final = 2000


class RegistryError(Exception):
    pass


class NotFoundError(RegistryError):
    pass


class ConflictError(RegistryError):
    pass


class LimitAuthorityError(RegistryError):
    """Someone other than the owner tried to introduce, raise or remove a risk limit."""


def _declared_drawdown(spec: dict[str, Any] | None) -> Decimal | None:
    raw = ((spec or {}).get("risk_limits") or {}).get("max_drawdown_pct")
    return None if raw is None else Decimal(str(raw))


def check_limit_authority(
    principal: Principal, parent_spec: dict[str, Any] | None, spec: StrategySpec
) -> None:
    """Only the owner may introduce or raise a strategy's declared risk limits (ADR 0006
    §2a). Anyone else, an AI researcher included, may keep the parent's limit or lower it,
    and may neither add one where the parent has none nor drop one the parent has. Migration
    0033 enforces the same rule in the database."""
    if principal.kind is PrincipalKind.OWNER:
        return
    parent = _declared_drawdown(parent_spec)
    child = spec.max_drawdown_pct
    if parent is None and child is not None:
        raise LimitAuthorityError("only the owner may declare a maximum drawdown")
    if parent is not None and child is None:
        raise LimitAuthorityError("only the owner may remove the declared maximum drawdown")
    if parent is not None and child is not None and child > parent:
        raise LimitAuthorityError(
            f"only the owner may raise the declared maximum drawdown above {parent:f}%"
        )


class CorruptVersionError(RuntimeError):
    """A stored spec no longer matches its hash. Never expected; fail closed if it happens."""


@dataclass(frozen=True, slots=True)
class VersionRef:
    strategy_id: int
    number: int


@dataclass(frozen=True, slots=True)
class Version:
    id: int
    strategy_id: int
    number: int
    parent_number: int | None
    spec: StrategySpec
    spec_hash: str
    rationale: str
    diff: list[dict[str, Any]]
    state: State
    state_changed_at: datetime
    created_by: str
    created_at: datetime
    account_id: str
    accounting_model: str
    venue_profile: str
    derived_from: VersionRef | None  # display and audit only: no query follows it


@dataclass(frozen=True, slots=True)
class StrategySummary:
    id: int
    name: str
    created_by: str
    created_at: datetime
    latest_number: int
    latest_state: State


@dataclass(frozen=True, slots=True)
class Transition:
    from_state: State
    to_state: State
    reason: str
    created_by: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TransitionOutcome:
    decision: Decision
    version: Version


def spec_diff(old: Any, new: Any, path: str = "") -> list[dict[str, Any]]:
    """Leaf-level differences between two JSON values, in a stable order."""
    if isinstance(old, dict) and isinstance(new, dict):
        out: list[dict[str, Any]] = []
        for key in sorted(old.keys() | new.keys()):
            at = f"{path}.{key}" if path else key
            if key not in new:
                out.append({"path": at, "op": "removed", "old": old[key]})
            elif key not in old:
                out.append({"path": at, "op": "added", "new": new[key]})
            else:
                out += spec_diff(old[key], new[key], at)
        return out
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        out = []
        for i, (a, b) in enumerate(zip(old, new, strict=True)):
            out += spec_diff(a, b, f"{path}[{i}]")
        return out
    if old == new:
        return []
    return [{"path": path or "$", "op": "changed", "old": old, "new": new}]


GRANTABLE: Final = frozenset({Requirement.PAPER_EVIDENCE, Requirement.OWNER_REAUTHENTICATION})

BACKTEST_REQUIREMENTS: Final = frozenset(
    {
        Requirement.BACKTEST_EVIDENCE,
        Requirement.OUT_OF_SAMPLE_EVIDENCE,
        Requirement.WALK_FORWARD_EVIDENCE,
    }
)


def satisfied_requirements(
    spec: StrategySpec, evidence: frozenset[Requirement] = frozenset()
) -> frozenset[Requirement]:
    """What is true of a version now. ``evidence`` is what its latest backtest showed
    (``backtest_evidence``). Paper evidence and owner re-authentication are never true
    here: the API proves them for one move and passes them to ``transition`` as ``granted``
    (ADR 0011 §9), so every other path to those steps fails closed."""
    have: set[Requirement] = set()
    if spec.is_executable:
        have.add(Requirement.EXECUTABLE)
        have |= evidence & BACKTEST_REQUIREMENTS
    if LIVE_TRADING_SUPPORTED:
        have.add(Requirement.LIVE_TRADING_SUPPORTED)
    return frozenset(have)


async def backtest_evidence(conn: AsyncConnection, version_id: int) -> frozenset[Requirement]:
    """The requirements the version's latest successful backtest satisfied under the
    current evidence policy. Only the latest counts, so a later run that fails a threshold
    withdraws what an earlier one showed; a run judged under another policy version shows
    nothing until it is run again."""
    row = (
        await conn.execute(
            text(
                "SELECT verdicts, policy_version FROM backtest_runs WHERE version_id = :v "
                "AND status = 'succeeded' ORDER BY id DESC LIMIT 1"
            ),
            {"v": version_id},
        )
    ).one_or_none()
    if row is None or row.policy_version != DEFAULT_POLICY.version:
        return frozenset()
    names = {r.value for r in BACKTEST_REQUIREMENTS}
    return frozenset(
        Requirement(v["requirement"])
        for v in row.verdicts
        if v["satisfied"] and v["requirement"] in names
    )


_VERSION_SELECT: Final = """
    SELECT v.id, v.strategy_id, v.number, p.number AS parent_number, v.spec, v.spec_hash,
           v.rationale, v.diff, v.state, v.state_changed_at, pr.name AS created_by,
           v.created_at, v.account_id, a.accounting_model, v.venue_profile,
           src.strategy_id AS derived_strategy, src.number AS derived_number
    FROM strategy_versions v
    JOIN paper_accounts a ON a.account_id = v.account_id
    JOIN principals pr ON pr.id = v.created_by
    LEFT JOIN strategy_versions p ON p.id = v.parent_id
    LEFT JOIN strategy_versions src ON src.id = v.derived_from_version_id
"""


def _version(row: Any) -> Version:
    spec = StrategySpec.model_validate(row.spec)
    if spec.content_hash() != row.spec_hash:
        raise CorruptVersionError(f"strategy version {row.id} does not match its hash")
    return Version(
        id=row.id,
        strategy_id=row.strategy_id,
        number=row.number,
        parent_number=row.parent_number,
        spec=spec,
        spec_hash=row.spec_hash,
        rationale=row.rationale,
        diff=row.diff,
        state=State(row.state),
        state_changed_at=row.state_changed_at,
        created_by=row.created_by,
        created_at=row.created_at,
        account_id=row.account_id,
        accounting_model=row.accounting_model,
        venue_profile=row.venue_profile,
        derived_from=(
            None
            if row.derived_strategy is None
            else VersionRef(row.derived_strategy, row.derived_number)
        ),
    )


def _text(value: str, field: str, limit: int) -> str:
    value = value.strip()
    if not 1 <= len(value) <= limit:
        raise ValueError(f"{field} must be 1 to {limit} characters")
    return value


async def create_strategy(
    conn: AsyncConnection,
    principal: Principal,
    *,
    name: str,
    spec: StrategySpec,
    rationale: str,
    derived_from: VersionRef | None = None,
    venue_profile: accounts.NewProfile = "conservative",
) -> Version:
    """A new strategy and its first version, a draft. ``derived_from`` records which version
    of another strategy it was copied from; nothing of that version's record is inherited."""
    name = _text(name, "name", 120)
    strategy_id = (
        await conn.execute(
            text(
                "INSERT INTO strategies (name, created_by) VALUES (:n, :p) "
                "ON CONFLICT ON CONSTRAINT uq_strategies_name DO NOTHING RETURNING id"
            ),
            {"n": name, "p": principal.id},
        )
    ).scalar_one_or_none()
    if strategy_id is None:
        raise ConflictError(f"a strategy named {name!r} already exists")
    await audit(
        conn,
        actor=principal.name,
        action="strategy.created",
        payload={"strategy_id": strategy_id, "name": name},
    )
    return await create_version(
        conn,
        principal,
        strategy_id=strategy_id,
        spec=spec,
        rationale=rationale,
        derived_from=derived_from,
        venue_profile=venue_profile,
    )


async def create_version(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    spec: StrategySpec,
    rationale: str,
    parent_number: int | None = None,
    derived_from: VersionRef | None = None,
    venue_profile: accounts.NewProfile = "conservative",
) -> Version:
    """A draft bound for good to the new account and to ``venue_profile``. The profile is
    chosen for each version: a later one does not take over its parent's."""
    rationale = _text(rationale, "rationale", MAX_RATIONALE)
    # Lock the strategy so concurrent creators get consecutive numbers.
    locked = (
        await conn.execute(
            text("SELECT id FROM strategies WHERE id = :s FOR UPDATE"), {"s": strategy_id}
        )
    ).scalar_one_or_none()
    if locked is None:
        raise NotFoundError("strategy not found")
    existing = (
        await conn.execute(
            text("SELECT number FROM strategy_versions WHERE strategy_id = :s AND spec_hash = :h"),
            {"s": strategy_id, "h": spec.content_hash()},
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(f"version {existing} already has exactly this spec")

    latest = (
        await conn.execute(
            text("SELECT max(number) FROM strategy_versions WHERE strategy_id = :s"),
            {"s": strategy_id},
        )
    ).scalar_one()
    parent: Any = None
    if latest is not None:
        wanted = latest if parent_number is None else parent_number
        parent = (
            await conn.execute(
                text(
                    "SELECT id, number, spec FROM strategy_versions "
                    "WHERE strategy_id = :s AND number = :n"
                ),
                {"s": strategy_id, "n": wanted},
            )
        ).one_or_none()
        if parent is None:
            raise NotFoundError(f"parent version {wanted} not found")
    elif parent_number is not None:
        raise NotFoundError(f"parent version {parent_number} not found")
    source_id: int | None = None
    if derived_from is not None:
        if parent is not None:
            raise ConflictError("only the first version of a strategy is derived from another")
        source_id = (await get_version(conn, derived_from.strategy_id, derived_from.number)).id

    check_limit_authority(principal, parent.spec if parent is not None else None, spec)
    dumped = spec.model_dump(mode="json")
    diff = spec_diff(parent.spec, dumped) if parent is not None else []
    version_id = (
        await conn.execute(
            text(
                """
                INSERT INTO strategy_versions
                    (strategy_id, number, parent_id, spec_version, spec, spec_hash,
                     rationale, diff, created_by, account_id, venue_profile,
                     derived_from_version_id)
                VALUES (:s, :n, :parent, :sv, CAST(:spec AS jsonb), :h, :r,
                        CAST(:diff AS jsonb), :p, :account, :profile, :source)
                RETURNING id
                """
            ),
            {
                "s": strategy_id,
                "n": (latest or 0) + 1,
                "parent": parent.id if parent is not None else None,
                "sv": spec.spec_version,
                "spec": spec.canonical_json(),
                "h": spec.content_hash(),
                "r": rationale,
                "diff": json.dumps(diff),
                "p": principal.id,
                # Every new version: the legacy account takes none (migration 0039).
                "account": accounts.PROTECTIVE_HALT,
                "profile": venue_profile,
                "source": source_id,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor=principal.name,
        action="strategy.version_created",
        payload={
            "strategy_id": strategy_id,
            "version_id": version_id,
            "number": (latest or 0) + 1,
            "parent_number": parent.number if parent is not None else None,
            "spec_hash": spec.content_hash(),
            "executable": spec.is_executable,
            "changed_paths": [d["path"] for d in diff],
            "account_id": accounts.PROTECTIVE_HALT,
            "venue_profile": venue_profile,
            "derived_from_version_id": source_id,
        },
    )
    return await get_version(conn, strategy_id, (latest or 0) + 1)


async def list_strategies(conn: AsyncConnection) -> list[StrategySummary]:
    rows = await conn.execute(
        text(
            """
            SELECT s.id, s.name, pr.name AS created_by, s.created_at,
                   v.number AS latest_number, v.state AS latest_state
            FROM strategies s
            JOIN principals pr ON pr.id = s.created_by
            JOIN LATERAL (
                SELECT number, state FROM strategy_versions
                WHERE strategy_id = s.id ORDER BY number DESC LIMIT 1
            ) v ON true
            ORDER BY s.id
            """
        )
    )
    return [
        StrategySummary(
            id=r.id,
            name=r.name,
            created_by=r.created_by,
            created_at=r.created_at,
            latest_number=r.latest_number,
            latest_state=State(r.latest_state),
        )
        for r in rows
    ]


async def get_strategy(conn: AsyncConnection, strategy_id: int) -> StrategySummary:
    for summary in await list_strategies(conn):
        if summary.id == strategy_id:
            return summary
    raise NotFoundError("strategy not found")


async def list_versions(conn: AsyncConnection, strategy_id: int) -> list[Version]:
    rows = await conn.execute(
        text(_VERSION_SELECT + " WHERE v.strategy_id = :s ORDER BY v.number"),
        {"s": strategy_id},
    )
    return [_version(r) for r in rows]


async def get_version(
    conn: AsyncConnection, strategy_id: int, number: int, *, for_update: bool = False
) -> Version:
    row = (
        await conn.execute(
            text(
                _VERSION_SELECT
                + " WHERE v.strategy_id = :s AND v.number = :n"
                + (" FOR UPDATE OF v" if for_update else "")
            ),
            {"s": strategy_id, "n": number},
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("strategy version not found")
    return _version(row)


async def transition(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    number: int,
    from_state: State,
    to_state: State,
    reason: str,
    granted: frozenset[Requirement] = frozenset(),
    evidence: Mapping[str, Any] | None = None,
) -> TransitionOutcome:
    """Move a version if the policy allows it. A refusal is returned, not raised, so the
    caller commits the audit event that records it. ``granted`` holds what the caller has
    just proved for this move, and may only be paper evidence or owner re-authentication;
    re-authentication counts only for an owner. ``evidence`` is the paper evidence verdict
    the caller judged, if any (its policy version and every criterion's status); it is
    recorded in the audit event, granted or refused."""
    reason = _text(reason, "reason", MAX_REASON)
    if not granted <= GRANTABLE:
        raise ValueError("only paper evidence and owner re-authentication may be granted")
    if Requirement.OWNER_REAUTHENTICATION in granted and principal.kind is not PrincipalKind.OWNER:
        raise ValueError("only the owner re-authenticates")
    version = await get_version(conn, strategy_id, number, for_update=True)
    if version.state is not from_state:
        raise ConflictError(f"version is {version.state.value}, not {from_state.value}")
    have = satisfied_requirements(version.spec, await backtest_evidence(conn, version.id))
    if version.spec.is_executable:
        have |= granted
    decision = decide(from_state, to_state, principal.kind, have)
    entries = await accounts.entries_state(conn, version.account_id)
    if (
        decision.allowed
        and entries != accounts.OPEN
        and needs_open_entries(from_state, to_state, paused=entries in accounts.PAUSED)
    ):
        decision = Decision(
            False,
            Refusal.ENTRIES_CLOSED,
            f"account {version.account_id} opens no positions ({entries}), so no version "
            f"enters {to_state.value}",
        )
    payload: dict[str, Any] = {
        "strategy_id": strategy_id,
        "version_id": version.id,
        "number": number,
        "from": from_state.value,
        "to": to_state.value,
        "reason": reason,
        "granted": sorted(r.value for r in granted),
    }
    if evidence is not None:
        payload["paper_evidence"] = dict(evidence)
    if not decision.allowed:
        await audit(
            conn,
            actor=principal.name,
            action="strategy.transition_refused",
            payload={
                **payload,
                "refusal": decision.reason,
                "unmet": [r.value for r in decision.unmet],
            },
        )
        return TransitionOutcome(decision, version)

    transition_id = (
        await conn.execute(
            text(
                "INSERT INTO strategy_transitions (version_id, from_state, to_state, reason, "
                "created_by) VALUES (:v, :f, :t, :r, :p) RETURNING id"
            ),
            {
                "v": version.id,
                "f": from_state.value,
                "t": to_state.value,
                "r": reason,
                "p": principal.id,
            },
        )
    ).scalar_one()
    if from_state is State.WALK_FORWARD and to_state is State.PAPER_TRADING:
        # Pin the backtest the promotion rested on: paper evidence v2 measures execution
        # against this run's cost model (ADR 0011 §9a, migration 0034). It is the latest
        # successful run, the one ``backtest_evidence`` just judged.
        await conn.execute(
            text(
                "INSERT INTO promotion_evidence (version_id, transition_id, backtest_run_id) "
                "SELECT :v, :t, id FROM backtest_runs WHERE version_id = :v "
                "AND status = 'succeeded' ORDER BY id DESC LIMIT 1"
            ),
            {"v": version.id, "t": transition_id},
        )
    await conn.execute(
        text("UPDATE strategy_versions SET state = :t, state_changed_at = now() WHERE id = :v"),
        {"t": to_state.value, "v": version.id},
    )
    await audit(conn, actor=principal.name, action="strategy.transitioned", payload=payload)
    return TransitionOutcome(decision, await get_version(conn, strategy_id, number))


async def list_transitions(
    conn: AsyncConnection, strategy_id: int, number: int
) -> list[Transition]:
    version = await get_version(conn, strategy_id, number)
    rows = await conn.execute(
        text(
            """
            SELECT t.from_state, t.to_state, t.reason, pr.name AS created_by, t.created_at
            FROM strategy_transitions t JOIN principals pr ON pr.id = t.created_by
            WHERE t.version_id = :v ORDER BY t.id
            """
        ),
        {"v": version.id},
    )
    return [
        Transition(State(r.from_state), State(r.to_state), r.reason, r.created_by, r.created_at)
        for r in rows
    ]
