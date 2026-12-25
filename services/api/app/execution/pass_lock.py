"""One execution pass at a time per paper account (lock L0, plan revision 1.46).

A pass takes an account's lock before its first step there and keeps it until its last. A
second pass, in this process or another, does not wait: it skips the account. So nothing one pass
reads or sends can be overtaken by another, and in particular no pass can give up an order
that another is placing.

It is a session lock on a connection of its own. If the process dies the connection ends and
the database frees the lock; if its host vanishes, the server's keepalives end it. If only that
connection is lost, the pass no longer has the lock: ``require`` finds out. The executor asks
before each send and before it gives an order up.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.logging import get_logger

log = get_logger(__name__)


class PassLockLostError(Exception):
    """The connection that held the pass's locks was lost, so another pass may be running."""


class PassLocks:
    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    async def take(self, account_id: str) -> bool:
        """Take the account's lock until the pass ends; False if another pass has it."""
        taken = await self._conn.scalar(
            text("SELECT pg_try_advisory_lock(hashtext('execution_cycle:' || CAST(:a AS text)))"),
            {"a": account_id},
        )
        return bool(taken)

    async def require(self) -> None:
        """Fail unless the session that took the locks still answers. Once lost it does not
        come back: SQLAlchemy reconnects only after a rollback, which nothing here does."""
        try:
            await self._conn.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise PassLockLostError("the connection holding the pass's locks was lost") from exc


@asynccontextmanager
async def pass_locks(engine: AsyncEngine) -> AsyncIterator[PassLocks]:
    # Autocommit: a transaction left open for the whole pass would hold back maintenance.
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as conn:
        # A host that vanished is noticed in about a minute and a half, not two hours.
        for name, value in (("idle", 60), ("interval", 10), ("count", 3)):
            await conn.execute(text(f"SET tcp_keepalives_{name} = {value}"))
        # Since when, for the watchdog to read beside the locks (``watchdog.py``).
        await conn.execute(
            text(
                "SELECT set_config('application_name', 'execution_pass:' || "
                "CAST(floor(extract(epoch FROM clock_timestamp())) AS bigint), false)"
            )
        )
        try:
            yield PassLocks(conn)
        finally:
            # The connection goes back to the pool, and would take its locks with it.
            try:
                await conn.execute(text("SELECT pg_advisory_unlock_all()"))
            except BaseException as exc:
                await conn.invalidate()  # closing it frees them too
                if not isinstance(exc, Exception):
                    raise
                log.warning("pass_unlock_failed", error=type(exc).__name__)
