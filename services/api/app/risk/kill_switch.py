"""The kill switch (ADR 0009 §4, plan amendment A4).

One global switch, stored as an append-only list of engage and release events; the newest
event is the state. While it is engaged, no new order may be placed, in any environment.
``ensure_trading_allowed`` is the check the executor (M7) runs first; the risk gateway reads
the switch itself. It fails closed: if the state cannot be read, trading is halted.

Engaging is deliberately easy: the owner, or an operator on the server through the CLI,
needs no second factor to stop trading. Releasing is not: only the owner may release, and
the API re-authenticates first. Engaging never closes or changes open positions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, PrincipalKind, audit
from app.risk import alerts

CLI_PRINCIPAL: Final = "kill-switch-cli"
OPEN_POSITIONS: Final = "leave_open"  # the only handling v1 knows
MAX_REASON: Final = 2000
HISTORY_LIMIT: Final = 100
Via = Literal["api", "cli"]


class TradingHaltedError(Exception):
    """No new order may be placed: the switch is engaged, or its state is unknown."""


class KillSwitchConflictError(Exception):
    """A release was asked for while the switch was not engaged."""


@dataclass(frozen=True)
class KillSwitchEvent:
    id: int
    action: Literal["engage", "release"]
    reason: str
    open_positions: str
    via: str
    by: str
    created_at: datetime


@dataclass(frozen=True)
class KillSwitchState:
    engaged: bool
    last: KillSwitchEvent | None  # None: never engaged


_SELECT = """
    SELECT k.id, k.action, k.reason, k.open_positions, k.via, p.name AS by, k.created_at
    FROM kill_switch_events k JOIN principals p ON p.id = k.principal_id
"""


def _event(row: Any) -> KillSwitchEvent:
    return KillSwitchEvent(
        id=row.id,
        action=row.action,
        reason=row.reason,
        open_positions=row.open_positions,
        via=row.via,
        by=row.by,
        created_at=row.created_at,
    )


async def current_state(conn: AsyncConnection) -> KillSwitchState:
    row = (await conn.execute(text(_SELECT + " ORDER BY k.id DESC LIMIT 1"))).one_or_none()
    last = _event(row) if row else None
    return KillSwitchState(engaged=last is not None and last.action == "engage", last=last)


async def history(conn: AsyncConnection, limit: int = HISTORY_LIMIT) -> list[KillSwitchEvent]:
    rows = await conn.execute(text(_SELECT + " ORDER BY k.id DESC LIMIT :n"), {"n": limit})
    return [_event(r) for r in rows]


Action = Literal["entry", "protect", "reduce"]

# The halting alert kinds that still let deterministic protective actions through (ADR 0010
# §10a): a stale-price halt must not stop the platform protecting what it holds, and a
# failed stop on one instrument must not stop it protecting another. Every other halt,
# and the kill switch, stops protective actions too.
PROTECTIVE_EXEMPT: Final = frozenset({"stale_valuation", "protection_failed"})


@dataclass(frozen=True)
class TradingGate:
    halt: str | None  # why new exposure is blocked; None while trading is allowed
    protective_only: bool  # halted only by kinds that let protective actions through

    def allows(self, action: Action) -> bool:
        return self.halt is None or (action != "entry" and self.protective_only)


async def trading_gate(engine: AsyncEngine) -> TradingGate:
    """The kill switch and every open halting alert. Fails closed: state that cannot be
    read halts everything, protective actions included."""
    try:
        async with engine.connect() as conn:
            state = await current_state(conn)
            halting = await alerts.open_halting(conn)
    except (DBAPIError, OSError) as exc:
        return TradingGate(f"trading state unknown ({type(exc).__name__})", False)
    if state.last is not None and state.engaged:
        return TradingGate(f"kill switch engaged by {state.last.by}: {state.last.reason}", False)
    if halting:
        first = halting[0]
        return TradingGate(
            f"alert {first.id} ({first.kind}) awaits the owner: {first.subject}",
            all(a.kind in PROTECTIVE_EXEMPT for a in halting),
        )
    return TradingGate(None, False)


async def ensure_trading_allowed(engine: AsyncEngine, action: Action = "entry") -> TradingGate:
    """Raise ``TradingHaltedError`` unless ``action`` may go ahead (ADR 0010 §10, §10a).

    ``entry`` (the default) passes only while the switch is known to be released and no
    halting alert is open. ``protect`` and ``reduce`` also pass while every open halting
    alert is of a ``PROTECTIVE_EXEMPT`` kind; the returned gate then has ``halt`` set, and
    the caller applies the narrower rules of §10a. The executor derives ``action`` from
    the order it is about to record or send, never from a caller's say-so."""
    gate = await trading_gate(engine)
    if not gate.allows(action):
        raise TradingHaltedError(gate.halt)
    return gate


def _reason(reason: str) -> str:
    reason = reason.strip()
    if not 1 <= len(reason) <= MAX_REASON:
        raise ValueError(f"a reason of 1 to {MAX_REASON} characters is required")
    return reason


async def _append(
    conn: AsyncConnection, principal: Principal, action: str, reason: str, via: str
) -> KillSwitchState:
    await conn.execute(
        text(
            "INSERT INTO kill_switch_events (action, reason, open_positions, via, principal_id) "
            "VALUES (:a, :r, :o, :v, :p)"
        ),
        {"a": action, "r": reason, "o": OPEN_POSITIONS, "v": via, "p": principal.id},
    )
    await audit(
        conn,
        actor=principal.name,
        action=f"risk.kill_switch_{action}d",
        payload={"reason": reason, "via": via, "open_positions": OPEN_POSITIONS},
    )
    return await current_state(conn)


async def _lock(conn: AsyncConnection) -> KillSwitchState:
    # The same lock the table's trigger takes, so reading the state and appending to it
    # happen as one step.
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('kill_switch'))"))
    return await current_state(conn)


async def engage(
    conn: AsyncConnection, principal: Principal, *, reason: str, via: Via
) -> tuple[KillSwitchState, bool]:
    """Engage the switch. Engaging an engaged switch changes nothing and is not an error:
    pressing the button twice in an emergency must never fail. Returns the state, and
    whether this call engaged it."""
    if principal.kind not in (PrincipalKind.OWNER, PrincipalKind.SYSTEM):
        raise PermissionError("only the owner or the operator CLI may engage the kill switch")
    reason = _reason(reason)
    state = await _lock(conn)
    if state.engaged:
        return state, False
    return await _append(conn, principal, "engage", reason, via), True


async def release(conn: AsyncConnection, principal: Principal, *, reason: str) -> KillSwitchState:
    """Release the switch. Owner only; the API re-authenticates the owner first."""
    if not principal.is_owner:
        raise PermissionError("only the owner may release the kill switch")
    reason = _reason(reason)
    state = await _lock(conn)
    if not state.engaged:
        raise KillSwitchConflictError("the kill switch is not engaged")
    return await _append(conn, principal, "release", reason, "api")


async def cli_principal(conn: AsyncConnection) -> Principal:
    """The system principal the operator CLI engages the switch as."""
    row = (
        await conn.execute(
            text(
                "SELECT id, name FROM principals WHERE name = :n AND kind = 'system' "
                "AND disabled_at IS NULL"
            ),
            {"n": CLI_PRINCIPAL},
        )
    ).one_or_none()
    if row is None:
        raise RuntimeError(f"system principal {CLI_PRINCIPAL!r} is missing or disabled")
    return Principal(row.id, PrincipalKind.SYSTEM, row.name, frozenset())
