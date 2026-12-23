"""The owner's pause of an account's entries (A17-a, D-A4, D-A5; plan PH-2A).

Two owner actions, both re-authenticated by the API, and no way back (M2):

* ``engage`` refuses every new buy of the legacy account from this instant, and holds every
  one of its versions in a paper-trading state that is not already held. The drain then
  begins: buys the venue had accepted finish or expire. None is cancelled.
* ``declare_in_force`` records that the drain is over. Refused while a buy is open, of
  unknown outcome, or not booked.

The database enforces both (migration 0040); this module takes the locks in one order and
gives the reasons.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, audit
from app.core import accounts
from app.risk import holds
from app.risk.checks import PAPER_STATES

MAX_REASON: Final = 2000
HOLD_REASON: Final = "entries paused (A17)"


class PauseConflictError(Exception):
    """The account is not at the step the action needs, or the drain is not over."""


@dataclass(frozen=True)
class EntryPause:
    """Where the pause of an account stands. ``since`` is when it was engaged."""

    account_id: str
    state: str
    since: datetime | None
    in_force_since: datetime | None

    @property
    def paused(self) -> bool:
        return self.state in accounts.PAUSED


@dataclass(frozen=True)
class Drain:
    """What is left of buys accepted before the pause."""

    working: int  # open or of unknown outcome, here or at the venue
    unbooked: int  # fills not yet in the account

    @property
    def done(self) -> bool:
        return self.working == 0 and self.unbooked == 0


async def current(conn: AsyncConnection, account_id: str = accounts.LEGACY) -> EntryPause:
    row = (
        await conn.execute(
            text(
                "SELECT a.entries_state, "
                "(SELECT created_at FROM paper_account_events e "
                "WHERE e.account_id = a.account_id AND e.to_state = 'engaged') AS since, "
                "(SELECT created_at FROM paper_account_events e "
                "WHERE e.account_id = a.account_id AND e.to_state = 'in_force') AS in_force "
                "FROM paper_accounts a WHERE a.account_id = :a"
            ),
            {"a": account_id},
        )
    ).one()
    return EntryPause(account_id, row.entries_state, row.since, row.in_force)


async def drain(conn: AsyncConnection, account_id: str = accounts.LEGACY) -> Drain:
    row = (
        await conn.execute(
            text(
                "SELECT (SELECT count(*) FROM (SELECT client_order_id FROM orders "
                "WHERE account_id = :a AND side = 'buy' "
                "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired') "
                "UNION SELECT client_order_id FROM paper_venue_orders "
                "WHERE account_id = :a AND side = 'buy' AND status = 'open') w) AS working, "
                "(SELECT count(*) FROM (SELECT vf.client_order_id, vf.venue_fill_id "
                "FROM paper_venue_fills vf JOIN paper_venue_orders vo "
                "ON vo.client_order_id = vf.client_order_id "
                "WHERE vo.account_id = :a AND vo.side = 'buy' "
                "UNION SELECT o.client_order_id, f.venue_fill_id FROM fills f "
                "JOIN orders o ON o.id = f.order_id "
                "WHERE o.account_id = :a AND o.side = 'buy' "
                "EXCEPT SELECT o.client_order_id, f.venue_fill_id FROM fills f "
                "JOIN orders o ON o.id = f.order_id "
                "JOIN paper_account_snapshots s ON s.fill_id = f.id) u) AS unbooked"
            ),
            {"a": account_id},
        )
    ).one()
    return Drain(working=row.working, unbooked=row.unbooked)


def _reason(principal: Principal, reason: str) -> str:
    if not principal.is_owner:
        raise PermissionError("only the owner may pause an account's entries")
    reason = reason.strip()
    if not 1 <= len(reason) <= MAX_REASON:
        raise ValueError(f"a reason of 1 to {MAX_REASON} characters is required")
    return reason


async def _step(
    conn: AsyncConnection, principal: Principal, old: str, new: str, reason: str
) -> None:
    await conn.execute(
        text(
            "INSERT INTO paper_account_events (account_id, from_state, to_state, reason, "
            "principal_id) VALUES (:a, :f, :t, :r, :p)"
        ),
        {"a": accounts.LEGACY, "f": old, "t": new, "r": reason, "p": principal.id},
    )


async def engage(
    conn: AsyncConnection, principal: Principal, *, reason: str
) -> tuple[EntryPause, bool]:
    """Pause the legacy account's entries. Engaging twice changes nothing and is not an
    error. Returns the pause, and whether this call engaged it."""
    reason = _reason(principal, reason)
    # Versions, then their hold locks, then the account's row: the order a promotion and a
    # release take them in. NO KEY UPDATE leaves order recording, which only refers to the
    # version, unhindered.
    versions = (
        await conn.execute(
            text(
                "SELECT id, state FROM strategy_versions WHERE account_id = :a "
                "ORDER BY id FOR NO KEY UPDATE"
            ),
            {"a": accounts.LEGACY},
        )
    ).all()
    for v in versions:
        await holds.lock(conn, v.id)
    before = await conn.scalar(
        text("SELECT entries_state FROM paper_accounts WHERE account_id = :a FOR NO KEY UPDATE"),
        {"a": accounts.LEGACY},
    )
    if before != accounts.OPEN:
        return await current(conn), False
    await _step(conn, principal, accounts.OPEN, "engaged", reason)
    held = []
    for v in versions:
        if v.state in PAPER_STATES:
            _, changed = await holds.hold(conn, principal, v.id, reason=HOLD_REASON)
            if changed:
                held.append(v.id)
    await _step(conn, principal, "engaged", "draining", reason)
    left = await drain(conn)
    await audit(
        conn,
        actor=principal.name,
        action="risk.entry_pause_engaged",
        payload={
            "account_id": accounts.LEGACY,
            "reason": reason,
            "held_version_ids": held,
            "buys_working": left.working,
            "fills_unbooked": left.unbooked,
        },
    )
    return await current(conn), True


async def declare_in_force(
    conn: AsyncConnection, principal: Principal, *, reason: str
) -> EntryPause:
    """Record that no buy accepted before the pause is left."""
    reason = _reason(principal, reason)
    state = await conn.scalar(
        text("SELECT entries_state FROM paper_accounts WHERE account_id = :a FOR NO KEY UPDATE"),
        {"a": accounts.LEGACY},
    )
    if state != "draining":
        raise PauseConflictError(f"the pause is {state}, not draining")
    left = await drain(conn)
    if not left.done:
        raise PauseConflictError(
            f"the drain is not over: {left.working} buy(s) open or of unknown outcome, "
            f"{left.unbooked} fill(s) not booked"
        )
    await _step(conn, principal, "draining", "in_force", reason)
    await audit(
        conn,
        actor=principal.name,
        action="risk.entry_pause_in_force",
        payload={"account_id": accounts.LEGACY, "reason": reason},
    )
    return await current(conn)
