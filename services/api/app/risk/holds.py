"""Strategy holds (ADR 0011 §2): a per-version stop on new exposure.

A hold is the per-version counterpart of the kill switch, stored the same way: an
append-only list of hold and release events per strategy version, the newest of which is
its state. A held version may open no new position. Its exits, stops and take profits are
not affected, and its lifecycle state does not change, so a hold can never become a route
towards live.

The owner, or a system principal (the monitor, ADR 0011 slice C), may hold a version; only
the owner may release one, and the API re-authenticates the owner first. A database
trigger enforces the same rules, so a raw-SQL insert is held to them too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, PrincipalKind, audit
from app.core import accounts

MAX_REASON: Final = 2000
HISTORY_LIMIT: Final = 200
CONDITION: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")  # mirrors ck_strategy_holds_condition
Source = Literal["owner", "monitor"]


class HoldConflictError(Exception):
    """A release was asked for while the version was not held, or its hold must stay."""


class HoldStateUnknownError(Exception):
    """The hold state could not be read. Callers must treat the version as held."""


@dataclass(frozen=True)
class HoldEvent:
    id: int
    version_id: int
    strategy_id: int
    version_number: int
    action: Literal["hold", "release"]
    source: Source
    condition: str | None
    reason: str
    by: str
    created_at: datetime


_SELECT = """
    SELECT h.id, h.version_id, v.strategy_id, v.number AS version_number, h.action,
           h.source, h.condition, h.reason, p.name AS by, h.created_at
    FROM strategy_holds h
    JOIN principals p ON p.id = h.principal_id
    JOIN strategy_versions v ON v.id = h.version_id
"""

# The newest event of each version, where that event is a hold.
_HELD_NOW = """
    WHERE h.action = 'hold'
      AND h.id IN (SELECT max(id) FROM strategy_holds GROUP BY version_id)
    ORDER BY h.id DESC
"""


def _event(row: Any) -> HoldEvent:
    return HoldEvent(
        id=row.id,
        version_id=row.version_id,
        strategy_id=row.strategy_id,
        version_number=row.version_number,
        action=row.action,
        source=row.source,
        condition=row.condition,
        reason=row.reason,
        by=row.by,
        created_at=row.created_at,
    )


async def last_event(conn: AsyncConnection, version_id: int) -> HoldEvent | None:
    row = (
        await conn.execute(
            text(_SELECT + " WHERE h.version_id = :v ORDER BY h.id DESC LIMIT 1"),
            {"v": version_id},
        )
    ).one_or_none()
    return _event(row) if row else None


async def is_held(conn: AsyncConnection, version_id: int) -> HoldEvent | None:
    """The hold event in force for ``version_id``, or None if it is not held."""
    last = await last_event(conn, version_id)
    return last if last is not None and last.action == "hold" else None


async def active_holds(conn: AsyncConnection) -> list[HoldEvent]:
    """Every version currently held, newest hold first."""
    rows = await conn.execute(text(_SELECT + _HELD_NOW))
    return [_event(r) for r in rows]


async def history(conn: AsyncConnection, limit: int = HISTORY_LIMIT) -> list[HoldEvent]:
    rows = await conn.execute(text(_SELECT + " ORDER BY h.id DESC LIMIT :n"), {"n": limit})
    return [_event(r) for r in rows]


async def held_for_entry(engine: AsyncEngine, version_id: int) -> HoldEvent | None:
    """The executor's check before an entry. Fails closed: if the state cannot be read,
    raises ``HoldStateUnknownError`` rather than answer "not held"."""
    try:
        async with engine.connect() as conn:
            return await is_held(conn, version_id)
    except (DBAPIError, OSError) as exc:
        raise HoldStateUnknownError(f"hold state unknown ({type(exc).__name__})") from exc


def _reason(reason: str) -> str:
    reason = reason.strip()
    if not 1 <= len(reason) <= MAX_REASON:
        raise ValueError(f"a reason of 1 to {MAX_REASON} characters is required")
    return reason


async def lock(conn: AsyncConnection, version_id: int) -> HoldEvent | None:
    # The same lock the table's trigger takes, so reading the state and appending to it
    # happen as one step.
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('strategy_hold'), CAST(:v AS int))"),
        {"v": version_id},
    )
    return await last_event(conn, version_id)


async def _version_exists(conn: AsyncConnection, version_id: int) -> None:
    found = (
        await conn.execute(text("SELECT 1 FROM strategy_versions WHERE id = :v"), {"v": version_id})
    ).one_or_none()
    if found is None:
        raise LookupError(f"strategy version {version_id} not found")


async def _append(
    conn: AsyncConnection,
    principal: Principal,
    *,
    version_id: int,
    action: str,
    source: Source,
    condition: str | None,
    reason: str,
) -> HoldEvent:
    await conn.execute(
        text(
            "INSERT INTO strategy_holds (version_id, action, source, condition, reason, "
            "principal_id) VALUES (:v, :a, :s, :c, :r, :p)"
        ),
        {"v": version_id, "a": action, "s": source, "c": condition, "r": reason, "p": principal.id},
    )
    await audit(
        conn,
        actor=principal.name,
        action=f"risk.strategy_{'held' if action == 'hold' else 'released'}",
        payload={
            "version_id": version_id,
            "source": source,
            "condition": condition,
            "reason": reason,
        },
    )
    event = await last_event(conn, version_id)
    if event is None:  # pragma: no cover - just inserted in this transaction
        raise RuntimeError("the hold event just written cannot be read back")
    return event


async def hold(
    conn: AsyncConnection,
    principal: Principal,
    version_id: int,
    *,
    reason: str,
    condition: str | None = None,
    measured_since: datetime | Literal["unchecked"] | None = "unchecked",
) -> tuple[HoldEvent | None, bool]:
    """Hold ``version_id``. The owner holds by hand (no condition); a system principal
    holds on a predefined ``condition``. Holding a held version changes nothing and is not
    an error. Returns the newest event, and whether this call made it.

    ``measured_since`` is the release the caller's measurement started from (None: none).
    If the newest release is a different one, the owner released the version after the
    caller looked: nothing is held, and the next measurement starts from that release."""
    if principal.kind is PrincipalKind.OWNER:
        if condition is not None:
            raise ValueError("an owner hold names no condition")
        source: Source = "owner"
    elif principal.kind is PrincipalKind.SYSTEM:
        if condition is None or not CONDITION.fullmatch(condition):
            raise ValueError("a monitor hold must name its condition")
        source = "monitor"
    else:
        raise PermissionError("only the owner or the monitor may hold a strategy version")
    reason = _reason(reason)
    await _version_exists(conn, version_id)
    last = await lock(conn, version_id)
    if last is not None and last.action == "hold":
        return last, False
    if measured_since != "unchecked":
        released_at = last.created_at if last is not None else None
        if released_at != measured_since:
            return last, False
    event = await _append(
        conn,
        principal,
        version_id=version_id,
        action="hold",
        source=source,
        condition=condition,
        reason=reason,
    )
    return event, True


async def kept_by_pause(conn: AsyncConnection, version_id: int) -> str | None:
    """Why the version's hold may not be released now, or None if it may."""
    account = await accounts.version_account(conn, version_id)
    entries = await accounts.entries_state(conn, account)
    if entries in accounts.PAUSED:
        return f"entries of account {account} are paused (A17, {entries}); its holds stay"
    return None


async def release(
    conn: AsyncConnection, principal: Principal, version_id: int, *, reason: str
) -> HoldEvent:
    """Release ``version_id``. Owner only; the API re-authenticates the owner first. Refused
    while the entries of the version's account are paused (A17-c)."""
    if not principal.is_owner:
        raise PermissionError("only the owner may release a strategy hold")
    reason = _reason(reason)
    await _version_exists(conn, version_id)
    last = await lock(conn, version_id)
    if last is None or last.action != "hold":
        raise HoldConflictError(f"strategy version {version_id} is not held")
    kept = await kept_by_pause(conn, version_id)
    if kept is not None:
        raise HoldConflictError(kept)
    return await _append(
        conn,
        principal,
        version_id=version_id,
        action="release",
        source="owner",
        condition=None,
        reason=reason,
    )
