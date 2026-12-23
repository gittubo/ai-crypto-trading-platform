"""The paper accounts (plan revision 1.43; migration 0039).

``legacy`` is the account that existed before accounts were told apart. It keeps its own
accounting and takes no new strategy version. ``protective_halt`` is the account every new
version is bound to; it cannot trade until the owner enables it, which nothing here does.
A version, and every record made for it, stays in one account for good.

Whether an account may open positions is its ``entries_state`` (migration 0040). The checks
here let callers refuse in good order; the database refuses on its own account.
"""

from __future__ import annotations

from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

LEGACY: Final = "legacy"
PROTECTIVE_HALT: Final = "protective_halt"

LEGACY_PROFILE: Final = "legacy_paper"
CONSERVATIVE_PROFILE: Final = "conservative"

OPEN: Final = "open"
INERT: Final = "inert"
# The steps of an entry pause (A17-a), in order.
PAUSED: Final = ("engaged", "draining", "in_force")


async def entries_state(conn: AsyncConnection, account_id: str) -> str:
    """The account's ``entries_state``, locked: until this transaction ends the state
    cannot move, so what is written on the strength of it is written before any pause."""
    return str(
        (
            await conn.execute(
                text("SELECT entries_state FROM paper_accounts WHERE account_id = :a FOR SHARE"),
                {"a": account_id},
            )
        ).scalar_one()
    )


async def version_account(conn: AsyncConnection, version_id: int) -> str:
    return str(
        (
            await conn.execute(
                text("SELECT account_id FROM strategy_versions WHERE id = :v"), {"v": version_id}
            )
        ).scalar_one()
    )


async def entries_closed(conn: AsyncConnection, version_id: int) -> str | None:
    """Why the version may open no position, or None if its account's entries are open.
    Locks the state as ``entries_state`` does."""
    account = await version_account(conn, version_id)
    state = await entries_state(conn, account)
    if state == OPEN:
        return None
    if state in PAUSED:
        return f"entries of account {account} are paused (A17, {state})"
    return f"account {account} is not enabled ({state})"
