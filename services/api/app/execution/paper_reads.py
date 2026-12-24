"""The account-scoped reads over the paper venue's book (design §2.1; plan PH-1).

Read-only: nothing here writes. Every account-dependent read contains that account's
orders and fills only (D-A7). The register says which account of the platform a venue
account belongs to.

The venue has a cash record for every account but the legacy one, and gives all their
balances. For the legacy account the book holds orders and fills, not cash: its opening
balance is in the platform's own account snapshots. Reading it back from there would check the
platform's figure against itself, so every quote currency is reported as unreported.

``snapshot`` gives reads that all see one state of the venue, in one ``REPEATABLE READ READ
ONLY`` transaction, and the connection it is on, so that the platform's own ledger can be
read from the same state. That is what lets the venue declare ``consistent_snapshot``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core import accounts
from app.execution.capabilities import LEGACY_PROFILE, paper_capabilities
from app.execution.ledger_identity import EXACT
from app.execution.paper import Now, _utcnow
from app.execution.paper_book import INDEPENDENT, ORDERS
from app.execution.venue_faults import AnswerPoint, VenueFaults
from app.execution.venue_reads import (
    AssetBalance,
    Balances,
    ClosedOrder,
    FillReport,
    InconsistentVenueError,
    OrderReport,
    Reading,
    Transfer,
    TransfersNotReadableError,
    UnknownVenueAccountError,
    VenueAccount,
    VenueCondition,
)
from app.market_data.types import ensure_utc

# The paper venue runs on the platform's own clock, so this is the only value it accepts.
PAPER_SKEW: Final = timedelta(0)

_BALANCES = f"""
    SELECT o.instrument,
           sum(CASE WHEN o.side = 'buy' THEN f.traded ELSE -f.traded END) AS held,
           sum(CASE WHEN o.side = 'sell' THEN o.reserved ELSE 0 END) AS locked
    FROM ({ORDERS} WHERE o.account_id = :account) o
    CROSS JOIN LATERAL (SELECT coalesce(sum(quantity), 0) AS traded FROM paper_venue_fills
                        WHERE client_order_id = o.client_order_id) f
    GROUP BY o.instrument
"""  # noqa: S608 - built from constants only
_FILLS = """
    SELECT f.*, o.instrument, o.side FROM paper_venue_fills f
    JOIN paper_venue_orders o ON o.client_order_id = f.client_order_id
    WHERE f.client_order_id = ANY(:ids) AND f.account_id = :account ORDER BY f.bar_open_time, f.id
"""


def _order(row: Any) -> OrderReport:
    return OrderReport(
        client_order_id=row.client_order_id,
        venue_order_id=row.venue_order_id,
        instrument=row.instrument,
        side=row.side,
        order_type=row.order_type,
        quantity=row.quantity,
        filled_quantity=row.filled_quantity,
        status=row.status,
        limit_price=row.limit_price,
        stop_price=row.stop_price,
        linked_to=row.one_cancels_other,
        reserved=row.reserved,
        reason=row.reason,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _fill(row: Any) -> FillReport:
    return FillReport(
        venue_fill_id=row.venue_fill_id,
        client_order_id=row.client_order_id,
        instrument=row.instrument,
        side=row.side,
        quantity=row.quantity,
        price=row.price,
        fee=row.fee,
        fee_asset=_assets(row.instrument)[1],  # this venue always charges the quote asset
        liquidity=row.liquidity,
        filled_at=row.filled_at,
    )


def _assets(instrument: str) -> tuple[str, str]:
    base, quote = instrument.split("-")
    return base, quote


def _balances(rows: Iterable[Any]) -> Balances:
    held: dict[str, Decimal] = {}
    locked: dict[str, Decimal] = {}
    quotes: set[str] = set()
    for row in rows:
        base, quote = _assets(row.instrument)
        quotes.add(quote)
        held[base] = held.get(base, Decimal(0)) + row.held
        locked[base] = locked.get(base, Decimal(0)) + row.locked
    # An asset that is also a quote currency moves with trades this book does not price into
    # a balance, so its base-side sum alone would be wrong.
    known = {}
    for asset in held.keys() - quotes:
        free = held[asset] - locked[asset]
        if free < 0:
            raise InconsistentVenueError(
                f"working sells of {asset} reserve {locked[asset]}; the venue holds {held[asset]}"
            )
        known[asset] = AssetBalance(asset, free=free, locked=locked[asset])
    return Balances(by_asset=known, unreported=frozenset(quotes), complete=False)


def _reported(rows: Iterable[Any]) -> Balances:
    """Every balance of an account the venue keeps cash for."""
    for row in rows:
        if row.total < row.locked:
            raise InconsistentVenueError(
                f"working orders reserve {row.locked} {row.asset}; the venue holds {row.total}"
            )
    return Balances(
        by_asset={
            r.asset: AssetBalance(r.asset, free=EXACT.subtract(r.total, r.locked), locked=r.locked)
            for r in rows
        },
        unreported=frozenset(),
        complete=True,
    )


class PaperReads:
    """``VenueReads`` over the paper venue, as declared for ``profile``. ``now`` is
    the clock venue and platform share; ``faults`` is for tests only."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        clock_skew_max: timedelta | None,
        now: Now = _utcnow,
        faults: VenueFaults | None = None,
        profile: str = LEGACY_PROFILE,
    ) -> None:
        self.capabilities = paper_capabilities(clock_skew_max, profile)
        self._engine = engine
        self._now = now
        self._faults = faults
        self._conn: AsyncConnection | None = None  # set, with its time, inside a snapshot
        self._as_of: datetime | None = None

    @asynccontextmanager
    async def snapshot(self) -> AsyncIterator[tuple[PaperReads, AsyncConnection]]:
        """The same reads, all on one state of the venue, and the connection they are on.

        Their venue time is fixed just before that state is taken, so a read made later in
        the transaction does not present old data as new."""
        async with self._engine.connect() as conn:
            await conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            bound = PaperReads(
                self._engine,
                clock_skew_max=self.capabilities.clock_skew_max,
                now=self._now,
                faults=self._faults,
                profile=self.capabilities.profile,
            )
            bound._conn, bound._as_of = conn, self._now()
            await conn.execute(text("SELECT 1"))  # takes the snapshot now, not at first use
            yield bound, conn

    async def balances(self, account: VenueAccount) -> Reading[Balances]:
        owner = await self._owner(account)
        at = self._data_time()
        found = (
            _balances(await self._rows(_BALANCES, account=owner))
            if owner == accounts.LEGACY
            else _reported(await self._rows(INDEPENDENT, account=owner))
        )
        return self._reading(self._seen("balances", found), at)

    async def open_orders(self, account: VenueAccount) -> Reading[tuple[OrderReport, ...]]:
        owner = await self._owner(account)
        at = self._data_time()
        rows = await self._rows(
            ORDERS + " WHERE o.account_id = :account AND o.status = 'open' ORDER BY o.id",
            account=owner,
        )
        return self._reading(self._seen("open_orders", tuple(_order(r) for r in rows)), at)

    async def lookup(
        self, account: VenueAccount, client_order_id: str
    ) -> Reading[OrderReport | None]:
        owner = await self._owner(account)
        at = self._data_time()
        rows = await self._rows(
            ORDERS + " WHERE o.account_id = :account AND o.client_order_id = :c",
            account=owner,
            c=client_order_id,
        )
        return self._reading(self._seen("lookup", _order(rows[0]) if rows else None), at)

    async def order_history(
        self, account: VenueAccount, since: datetime
    ) -> Reading[tuple[ClosedOrder, ...]]:
        owner = await self._owner(account)
        ensure_utc(since)
        at = self._data_time()
        async with self._connection() as conn:
            # A closed order and its fills never change again, so two statements agree.
            orders = (
                await conn.execute(
                    text(
                        ORDERS + " WHERE o.account_id = :account AND o.status <> 'open' "
                        "AND o.updated_at >= :since ORDER BY o.updated_at, o.id"
                    ),
                    {"since": since, "account": owner},
                )
            ).all()
            fills: dict[str, list[FillReport]] = {o.client_order_id: [] for o in orders}
            for row in await conn.execute(text(_FILLS), {"ids": list(fills), "account": owner}):
                fills[row.client_order_id].append(_fill(row))
        value = tuple(
            ClosedOrder(_order(o), self._seen("fills", tuple(fills[o.client_order_id])))
            for o in orders
        )
        return self._reading(value, at)

    async def fills(
        self, account: VenueAccount, client_order_id: str
    ) -> Reading[tuple[FillReport, ...]]:
        owner = await self._owner(account)
        at = self._data_time()
        rows = await self._rows(_FILLS, ids=[client_order_id], account=owner)
        return self._reading(self._seen("fills", tuple(_fill(r) for r in rows)), at)

    async def transfers(
        self, account: VenueAccount, since: datetime
    ) -> Reading[tuple[Transfer, ...]]:
        await self._owner(account)
        raise TransfersNotReadableError("the paper venue does not expose transfers")

    async def server_time(self) -> Reading[datetime]:
        at = self._now()
        return self._reading(at, at)

    async def venue_status(self) -> Reading[VenueCondition]:
        """The simulated venue is never down; if its database is, this raises."""
        await self._rows("SELECT 1")
        return self._reading(self._seen("venue_status", VenueCondition.NORMAL), self._now())

    async def _owner(self, account: VenueAccount) -> str:
        """The platform account that ``account`` belongs to, or a refusal."""
        rows = (
            await self._rows(
                "SELECT account_id FROM paper_accounts WHERE venue_account = :name",
                name=account.name,
            )
            if isinstance(account, VenueAccount)
            else []
        )
        if not rows:
            raise UnknownVenueAccountError(f"the paper venue has no account {account!r}")
        return str(rows[0].account_id)

    def _data_time(self) -> datetime:
        return self._now() if self._as_of is None else self._as_of

    def _seen[T](self, point: AnswerPoint, value: T) -> T:
        return value if self._faults is None else self._faults.alter(point, value)

    def _reading[T](self, value: T, venue_time: datetime) -> Reading[T]:
        return Reading(value, venue_time=venue_time, received_at=self._now())

    @asynccontextmanager
    async def _connection(self) -> AsyncIterator[AsyncConnection]:
        if self._conn is not None:
            yield self._conn
        else:
            async with self._engine.connect() as conn:
                yield conn

    async def _rows(self, sql: str, **params: Any) -> list[Any]:
        async with self._connection() as conn:
            return list(await conn.execute(text(sql), params))
