"""Virtual capital allocations per strategy version (ADR 0009 §5a).

The owner gives each strategy version an amount of the paper account to trade with. There
is no default: a version without an allocation opens nothing. Allocations are events
(``strategy_allocations``), append-only, so a change never rewrites what came before.

A version's capital is counted from its own fills, over its whole life::

    version cash = allocation + sale proceeds - purchase cost - fees

Purchase cost and sale proceeds are fill quantity times fill price; fees are the fills'
fees. Unrealised P&L is never spendable: an open position holds its purchase cost until it
is sold. Risk sizing (``checks.evaluate``) lets a new entry spend only what is left of the
version cash once the cash of the version's pending approved entries is set aside; the
account-wide cash limit still applies on top. Exits and protective orders need no room.

Spot and long only: a buy spends quote currency, a sell returns it. Short or margined
positions would need their own valuation and are not supported (ADR 0009 §5a).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, audit
from app.core import accounts
from app.risk.account import MAX_NOTE, AccountConflictError, account_state
from app.risk.policy import MAX_NOTIONAL
from app.risk.service import RiskUnavailableError

ENVIRONMENT: Final = "paper"
HISTORY_LIMIT: Final = 200
_ZERO: Final = Decimal(0)


@dataclass(frozen=True)
class Allocation:
    id: int
    version_id: int
    amount: Decimal
    quote_currency: str
    note: str
    by: str
    created_at: datetime


@dataclass(frozen=True)
class VersionCapital:
    """What one version has to trade with, from its allocation and its own fills."""

    version_id: int
    allocation: Allocation | None
    bought: Decimal  # purchase cost, quantity times price
    sold: Decimal  # sale proceeds, quantity times price
    fees: Decimal
    holdings: tuple[tuple[str, Decimal], ...] = ()  # (instrument, quantity) still held

    @property
    def cash(self) -> Decimal | None:
        """Allocation plus proceeds less cost and fees; None without an allocation."""
        if self.allocation is None:
            return None
        return self.allocation.amount + self.sold - self.bought - self.fees


_SELECT = """
    SELECT a.id, a.version_id, a.amount, a.quote_currency, a.note, a.created_at,
           p.name AS by
    FROM strategy_allocations a JOIN principals p ON p.id = a.principal_id
"""


def _allocation(row: Any) -> Allocation:
    return Allocation(
        id=row.id,
        version_id=row.version_id,
        amount=row.amount,
        quote_currency=row.quote_currency,
        note=row.note,
        by=row.by,
        created_at=row.created_at,
    )


async def current(conn: AsyncConnection, version_id: int) -> Allocation | None:
    row = (
        await conn.execute(
            text(_SELECT + " WHERE a.version_id = :v ORDER BY a.id DESC LIMIT 1"),
            {"v": version_id},
        )
    ).one_or_none()
    return None if row is None else _allocation(row)


async def history(conn: AsyncConnection, version_id: int) -> list[Allocation]:
    """Every allocation event of the version, oldest first."""
    rows = await conn.execute(
        text(_SELECT + " WHERE a.version_id = :v ORDER BY a.id LIMIT :n"),
        {"v": version_id, "n": HISTORY_LIMIT},
    )
    return [_allocation(r) for r in rows]


async def capital(conn: AsyncConnection, version_id: int, quote_currency: str) -> VersionCapital:
    """The version's capital. Fails closed (``RiskUnavailableError``) on a fill whose fee
    or instrument is not in the account's currency: it could not be counted correctly."""
    try:
        allocation = await current(conn, version_id)
        row = (
            await conn.execute(
                text(
                    "SELECT "
                    "coalesce(sum(f.quantity * f.price) FILTER (WHERE o.side = 'buy'), 0) "
                    "  AS bought, "
                    "coalesce(sum(f.quantity * f.price) FILTER (WHERE o.side = 'sell'), 0) "
                    "  AS sold, "
                    "coalesce(sum(f.fee), 0) AS fees, "
                    "count(*) FILTER (WHERE f.fee_currency <> :q "
                    "  OR split_part(o.instrument, '-', 2) <> :q) AS foreign "
                    "FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.version_id = :v"
                ),
                {"v": version_id, "q": quote_currency},
            )
        ).one()
    except (DBAPIError, OSError) as exc:
        raise RiskUnavailableError("database_unavailable", type(exc).__name__) from exc
    if row.foreign:
        raise RiskUnavailableError(
            "allocation_currency",
            f"{row.foreign} fill(s) of version {version_id} are not in {quote_currency}",
        )
    if allocation is not None and allocation.quote_currency != quote_currency:
        raise RiskUnavailableError(
            "allocation_currency",
            f"version {version_id} is allocated in {allocation.quote_currency}, "
            f"the account is in {quote_currency}",
        )
    try:
        held = await conn.execute(
            text(
                "SELECT o.instrument, sum(CASE WHEN o.side = 'buy' THEN f.quantity "
                "ELSE -f.quantity END) AS quantity "
                "FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.version_id = :v "
                "GROUP BY o.instrument HAVING sum(CASE WHEN o.side = 'buy' THEN f.quantity "
                "ELSE -f.quantity END) <> 0 ORDER BY o.instrument"
            ),
            {"v": version_id},
        )
        holdings = tuple((r.instrument, r.quantity) for r in held)
    except (DBAPIError, OSError) as exc:
        raise RiskUnavailableError("database_unavailable", type(exc).__name__) from exc
    return VersionCapital(version_id, allocation, row.bought, row.sold, row.fees, holdings)


async def set_allocation(
    conn: AsyncConnection,
    principal: Principal,
    version_id: int,
    *,
    amount: Decimal,
    note: str,
    now: datetime,
) -> Allocation:
    """Set the version's allocation to ``amount``. Owner only; the API re-authenticates
    first, and a database trigger checks the owner, the version and the total again.

    The allocations of the account's versions not retired may not add up to more than its
    equity. Lowering an allocation below what the version has committed is
    allowed: it blocks new entries until positions close, and liquidates nothing."""
    if not principal.is_owner:
        raise PermissionError("only the owner may allocate capital")
    note = note.strip()
    if not 1 <= len(note) <= MAX_NOTE:
        raise ValueError(f"a note of 1 to {MAX_NOTE} characters is required")
    if not _ZERO <= amount <= MAX_NOTIONAL:
        raise ValueError(f"the amount must be between 0 and {MAX_NOTIONAL:f}")

    paper_account = await conn.scalar(
        text("SELECT account_id FROM strategy_versions WHERE id = :v"), {"v": version_id}
    )
    if paper_account is None:
        raise LookupError(f"version {version_id} not found")
    # Risk checks first, then the account: the order evaluate and accounting take them in.
    await accounts.lock(conn, "risk_checks", paper_account)
    await accounts.lock(conn, "paper_account", paper_account)
    state = await conn.scalar(
        text("SELECT state FROM strategy_versions WHERE id = :v"), {"v": version_id}
    )
    if state in ("retired", "live"):
        raise AccountConflictError(f"a {state} version cannot be allocated paper capital")
    entries = await accounts.entries_state(conn, paper_account)
    previous = await current(conn, version_id)
    if entries == accounts.INERT or (
        entries != accounts.OPEN and amount > (_ZERO if previous is None else previous.amount)
    ):
        raise AccountConflictError(
            f"account {paper_account} takes no more capital (its entries are {entries})"
        )
    account = await account_state(conn, paper_account)
    others = (
        await conn.execute(
            text(
                "SELECT coalesce(sum(latest.amount), 0) FROM ("
                "SELECT DISTINCT ON (a.version_id) a.amount FROM strategy_allocations a "
                "JOIN strategy_versions v ON v.id = a.version_id "
                "WHERE a.version_id <> :v AND v.state <> 'retired' AND a.account_id = :account "
                "ORDER BY a.version_id, a.id DESC) latest"
            ),
            {"v": version_id, "account": paper_account},
        )
    ).scalar_one()
    if others + amount > account.equity:
        raise AccountConflictError(
            f"allocations would total {others + amount:f}, more than the account equity "
            f"of {account.equity:f}"
        )
    new_id = (
        await conn.execute(
            text(
                "INSERT INTO strategy_allocations (version_id, account_id, environment, "
                "quote_currency, amount, note, principal_id, created_at) "
                "VALUES (:v, (SELECT account_id FROM strategy_versions WHERE id = :v), "
                ":e, :q, :a, :n, :p, :t) RETURNING id"
            ),
            {
                "v": version_id,
                "e": ENVIRONMENT,
                "q": account.quote_currency,
                "a": amount,
                "n": note,
                "p": principal.id,
                "t": now,
            },
        )
    ).scalar_one()
    await audit(
        conn,
        actor=principal.name,
        action="risk.allocation_set",
        payload={
            "allocation_id": new_id,
            "version_id": version_id,
            "amount": format(amount, "f"),
            "previous": None if previous is None else format(previous.amount, "f"),
            "quote_currency": account.quote_currency,
            "note": note,
        },
    )
    row = (await conn.execute(text(_SELECT + " WHERE a.id = :id"), {"id": new_id})).one()
    return _allocation(row)
