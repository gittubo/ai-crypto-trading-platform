"""The paper venue: a simulated exchange over stored public candles (ADR 0010 §5-6).

It implements ``ExecutionAdapter`` and keeps its own book (``paper_venue_orders``,
``paper_venue_fills``), which local order state is reconciled against exactly as it would
be against a real exchange. It sends nothing anywhere and holds no keys.

* One ``PaperVenue`` serves one account and sees nothing of another (D-A7). Client order ids
  are unique across the whole book: one that another account used is refused.
* ``place`` is idempotent on the client order id. An order cannot trade on a bar that
  opened before it reached the venue: its ``not_before`` moves up to the next bar boundary.
* ``match`` applies every closed bar since the last one applied to each open order, through
  the conservative fill model. A market order gets one bar; what it does not fill expires.
* A take profit paired with a stop (``one_cancels_other``) is matched with it, bar by bar.
  The first leg to fill, even in part, cancels the other; on a bar that would fill both,
  the stop wins. So the pair never sells the position twice.
* An order trades under its strategy version's profile (design §11). What an account under
  ``conservative`` or ``atomic_oco`` holds is enforced here: an order for more than is free
  is refused, whatever the platform checked, and so is a stop the market has already
  passed. ``conservative`` takes no take profit; ``atomic_oco`` takes one only together with
  its stop, in one step. ``legacy_paper`` works as it always did.
* A new buy is refused while the account's entries are paused (D-A4). A buy it already has
  is answered as before, and trades or expires as before.
* Costs are the floor, or the costs the executor recorded with the order when higher, so
  paper is never more optimistic than the research that proposed the trade.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core import accounts
from app.execution import paper_book
from app.execution.adapter import OrderRefusedError
from app.execution.fill_model import (
    BPS,
    COST_FLOOR,
    FEE_STEP,
    MAX_PARTICIPATION,
    PRECISION,
    NoFill,
    PaperCosts,
    SimFill,
    ceil_to,
    simulate,
)
from app.execution.types import OrderRequest, VenueFill, VenueOrder
from app.execution.venue_faults import OrderPoint, VenueFaults
from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.types import Candle, Interval, floor_to_interval

VENUE: Final = "paper"
MATCH_INTERVAL: Final = Interval.M5
Now = Callable[[], datetime]


class PaperRefusal(StrEnum):
    """Why this venue refuses a request."""

    CLIENT_ORDER_ID_REUSED = "client_order_id_reused"
    UNKNOWN_INSTRUMENT = "unknown_instrument"
    EXPIRES_BEFORE_TRADING = "expires_before_trading"
    NO_SUCH_ORDER = "no_such_order"
    PAIR_NOT_POSSIBLE = "pair_not_possible"
    ENTRIES_PAUSED = "entries_paused"
    # Never given under ``legacy_paper``.
    INSUFFICIENT_BALANCE = "insufficient_balance"
    PRICE_BREACHED = "price_breached"
    TAKE_PROFIT_REFUSED = "take_profit_refused"
    UNPRICED_BUY = "unpriced_buy"


def _utcnow() -> datetime:
    return datetime.now(UTC)


def costs_json(costs: PaperCosts) -> dict[str, str]:
    return {
        "fee_bps": str(costs.fee_bps),
        "half_spread_bps": str(costs.half_spread_bps),
        "slippage_bps": str(costs.slippage_bps),
    }


def costs_from(data: Mapping[str, Any]) -> PaperCosts:
    return PaperCosts(
        fee_bps=Decimal(str(data["fee_bps"])),
        half_spread_bps=Decimal(str(data["half_spread_bps"])),
        slippage_bps=Decimal(str(data["slippage_bps"])),
    )


def most_it_can_cost(quantity: Decimal, worst_price: Decimal, costs: PaperCosts) -> Decimal:
    """What a buy reserves: all of it at its worst price, with the fee rounded up as the fill
    model rounds it. ``paper_book`` counts a working buy the same way."""
    with localcontext() as ctx:
        ctx.prec = PRECISION
        cost = quantity * worst_price
        return cost + (ceil_to(cost * costs.fee_bps / BPS, FEE_STEP) if costs.fee_bps else 0)


def ceil_to_interval(value: datetime, interval: Interval) -> datetime:
    floor = floor_to_interval(value, interval)
    return floor if floor == value else floor + interval.delta


def _request(row: Any) -> OrderRequest:
    return OrderRequest(
        client_order_id=row.client_order_id,
        instrument=row.instrument,
        side=row.side,
        order_type=row.order_type,
        quantity=row.quantity,
        limit_price=row.limit_price,
        stop_price=row.stop_price,
        not_before=row.not_before,
        expires_at=row.expires_at,
        one_cancels_other=row.one_cancels_other,
    )


def _venue(row: Any) -> VenueOrder:
    return VenueOrder(
        client_order_id=row.client_order_id,
        venue_order_id=row.venue_order_id,
        status=row.status,
        quantity=row.quantity,
        filled_quantity=row.filled_quantity,
        reason=row.reason,
        updated_at=row.updated_at,
    )


def _same_order(row: Any, request: OrderRequest) -> bool:
    """Everything asked but ``not_before``, which the venue may have moved later."""
    return (
        row.instrument,
        row.side,
        row.order_type,
        row.quantity,
        row.limit_price,
        row.stop_price,
        row.expires_at,
        row.one_cancels_other,
    ) == (
        request.instrument,
        request.side,
        request.order_type,
        request.quantity,
        request.limit_price,
        request.stop_price,
        request.expires_at,
        request.one_cancels_other,
    )


_SELECT = "SELECT * FROM paper_venue_orders WHERE client_order_id = :c AND account_id = :a"


class PaperVenue:
    """The simulated exchange, for one account. ``now`` is the venue's clock; ``faults``
    is for tests only."""

    def __init__(
        self,
        engine: AsyncEngine,
        account_id: str,
        *,
        provider: str = PROVIDER,
        interval: Interval = MATCH_INTERVAL,
        participation: Decimal = MAX_PARTICIPATION,
        now: Now = _utcnow,
        faults: VenueFaults | None = None,
    ) -> None:
        self.engine = engine
        self._account_id = account_id
        self.provider = provider
        self.interval = interval
        self.participation = participation
        self.now = now
        self._faults = faults

    def _reach(self, point: OrderPoint) -> None:
        if self._faults is not None:
            self._faults.at(point)

    @property
    def name(self) -> str:
        return VENUE

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def live(self) -> bool:
        return False

    async def place(self, request: OrderRequest) -> VenueOrder:
        self._reach("place_before")
        (placed,) = await self._place(request)
        self._reach("place_after")
        return placed

    async def place_pair(
        self, stop: OrderRequest, take_profit: OrderRequest
    ) -> tuple[VenueOrder, VenueOrder]:
        """Place a stop and its take profit in one step: both, or neither. Only
        ``atomic_oco`` has this."""
        self._reach("place_before")
        if (
            stop.order_type != "stop"
            or take_profit.order_type != "limit"
            or take_profit.one_cancels_other != stop.client_order_id
        ):
            raise OrderRefusedError(
                "a pair is a stop and the take profit that names it",
                code=PaperRefusal.PAIR_NOT_POSSIBLE,
            )
        placed_stop, placed_take = await self._place(stop, take_profit)
        self._reach("place_after")
        return placed_stop, placed_take

    async def _place(self, *requests: OrderRequest) -> list[VenueOrder]:
        """Accept every request, or refuse and keep none."""
        now = self.now()
        async with self.engine.begin() as conn:
            profile = await self._profile(conn, requests[0].client_order_id)
            if profile != accounts.LEGACY_PROFILE:
                # What is free is measured and reserved with no other order in between.
                await accounts.lock(conn, "paper_venue", self._account_id)
            known = [await self._find(conn, r) for r in requests]
            if all(row is not None for row in known):
                return [_venue(row) for row in known]
            if any(row is not None for row in known):
                raise OrderRefusedError(
                    "one order of the pair is already placed without the other",
                    code=PaperRefusal.PAIR_NOT_POSSIBLE,
                )
            for request in requests:
                await self._accept(conn, request, profile, now, paired=len(requests) > 1)
            placed = [await self._find(conn, r) for r in requests]
            # Another account has the id, or a concurrent place with the same id won.
            if any(row is None for row in placed):
                raise OrderRefusedError(
                    "the client order id is already used by another order",
                    code=PaperRefusal.CLIENT_ORDER_ID_REUSED,
                )
        return [_venue(row) for row in placed]

    async def _find(self, conn: AsyncConnection, request: OrderRequest) -> Any:
        """The account's order with this id, if it is the same order."""
        row = (
            await conn.execute(text(_SELECT), {"c": request.client_order_id, "a": self._account_id})
        ).one_or_none()
        if row is not None and not _same_order(row, request):
            raise OrderRefusedError(
                "the client order id is already used by another order",
                code=PaperRefusal.CLIENT_ORDER_ID_REUSED,
            )
        return row

    async def _profile(self, conn: AsyncConnection, client_order_id: str) -> str:
        """The profile the order trades under: its version's, or for an order the platform
        did not record its account's. The database holds the label to the same rule."""
        row = (
            await conn.execute(
                text(
                    "SELECT a.accounting_model, (SELECT venue_profile FROM orders "
                    "WHERE client_order_id = :c AND account_id = :a) AS profile "
                    "FROM paper_accounts a WHERE a.account_id = :a"
                ),
                {"c": client_order_id, "a": self._account_id},
            )
        ).one()
        return str(row.profile or accounts.default_profile(row.accounting_model))

    async def _accept(
        self,
        conn: AsyncConnection,
        request: OrderRequest,
        profile: str,
        now: datetime,
        *,
        paired: bool,
    ) -> None:
        cid = request.client_order_id
        iid = await repo.get_instrument_id(conn, provider=self.provider, symbol=request.instrument)
        if iid is None:
            raise OrderRefusedError(
                f"unknown instrument {request.instrument}", code=PaperRefusal.UNKNOWN_INSTRUMENT
            )
        not_before = max(request.not_before, ceil_to_interval(now, self.interval))
        if request.expires_at is not None and not_before >= request.expires_at:
            raise OrderRefusedError(
                "the order expires before it could trade",
                code=PaperRefusal.EXPIRES_BEFORE_TRADING,
            )
        entries = await accounts.entries_state(conn, self._account_id)
        if entries == accounts.INERT or (request.side == "buy" and entries != accounts.OPEN):
            raise OrderRefusedError(
                "the account's entries are paused", code=PaperRefusal.ENTRIES_PAUSED
            )
        costs = await self._costs(conn, cid)
        if profile != accounts.LEGACY_PROFILE:
            await self._check_independent(conn, request, profile, costs, iid, now, paired=paired)
        elif paired:
            raise OrderRefusedError(
                "legacy_paper places no pair in one step", code=PaperRefusal.PAIR_NOT_POSSIBLE
            )
        if request.one_cancels_other is not None:
            await self._check_pair(conn, request)
        await conn.execute(
            text(
                "INSERT INTO paper_venue_orders (account_id, client_order_id, venue_order_id, "
                "instrument, side, order_type, quantity, limit_price, stop_price, "
                "not_before, expires_at, costs, status, filled_quantity, created_at, "
                "updated_at, one_cancels_other) VALUES (:account, :c, :v, :i, :s, :t, :q, :l, "
                ":sp, :nb, :ex, CAST(:costs AS jsonb), 'open', 0, :now, :now, :oco) "
                "ON CONFLICT (client_order_id) DO NOTHING"
            ),
            {
                "account": self._account_id,
                "c": cid,
                "v": f"paper-{cid}",
                "i": request.instrument,
                "s": request.side,
                "t": request.order_type,
                "q": request.quantity,
                "l": request.limit_price,
                "sp": request.stop_price,
                "nb": not_before,
                "ex": request.expires_at,
                "costs": json.dumps(costs_json(costs), sort_keys=True),
                "now": now,
                "oco": request.one_cancels_other,
            },
        )

    async def _check_independent(
        self,
        conn: AsyncConnection,
        request: OrderRequest,
        profile: str,
        costs: PaperCosts,
        instrument_id: int,
        now: datetime,
        *,
        paired: bool,
    ) -> None:
        """What ``conservative`` and ``atomic_oco`` refuse, and the legacy venue never did."""
        takes_profit = request.order_type == "limit" or request.one_cancels_other is not None
        if profile != accounts.ATOMIC_OCO_PROFILE and (takes_profit or paired):
            raise OrderRefusedError(
                f"{profile} takes no take profit", code=PaperRefusal.TAKE_PROFIT_REFUSED
            )
        if takes_profit != (paired and request.order_type == "limit"):
            raise OrderRefusedError(
                "a take profit is placed together with its stop, never on its own or later",
                code=PaperRefusal.PAIR_NOT_POSSIBLE,
            )
        if takes_profit:
            return  # the pair is one reservation, and its stop has made it
        if request.order_type == "stop":
            last = await repo.latest_close(conn, instrument_id, self.interval, closed_by=now)
            if last is not None and request.stop_price is not None and last <= request.stop_price:
                raise OrderRefusedError(
                    f"the market is at {last}, already at or below the stop",
                    code=PaperRefusal.PRICE_BREACHED,
                )
        base, quote = request.instrument.split("-")
        needed, asset = request.quantity, base
        if request.side == "buy":
            if request.limit_price is None:
                raise OrderRefusedError(
                    "a buy needs a worst price, so that its cost can be reserved",
                    code=PaperRefusal.UNPRICED_BUY,
                )
            needed, asset = most_it_can_cost(request.quantity, request.limit_price, costs), quote
        free = await paper_book.free(conn, self._account_id, asset)
        if needed > free:
            raise OrderRefusedError(
                f"the order needs {needed} {asset}; {free} is free",
                code=PaperRefusal.INSUFFICIENT_BALANCE,
            )

    async def lookup(self, client_order_id: str) -> VenueOrder | None:
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(text(_SELECT), {"c": client_order_id, "a": self._account_id})
            ).one_or_none()
        found = None if row is None else _venue(row)
        return found if self._faults is None else self._faults.alter("lookup", found)

    async def cancel(self, client_order_id: str) -> VenueOrder:
        self._reach("cancel_before")
        cancelled = await self._cancel(client_order_id)
        self._reach("cancel_after")
        return cancelled

    async def _cancel(self, client_order_id: str) -> VenueOrder:
        now = self.now()
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(_SELECT + " FOR UPDATE"),
                    {"c": client_order_id, "a": self._account_id},
                )
            ).one_or_none()
            if row is None:
                raise OrderRefusedError("no such order", code=PaperRefusal.NO_SUCH_ORDER)
            if row.status == "open":
                row = (
                    await conn.execute(
                        text(
                            "UPDATE paper_venue_orders SET status = 'cancelled', "
                            "reason = 'cancelled', updated_at = :now "
                            "WHERE id = :id RETURNING *"
                        ),
                        {"id": row.id, "now": max(now, row.updated_at)},
                    )
                ).one()
        return _venue(row)

    async def fills(self, client_order_id: str) -> list[VenueFill]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT * FROM paper_venue_fills WHERE client_order_id = :c "
                    "AND account_id = :a ORDER BY bar_open_time"
                ),
                {"c": client_order_id, "a": self._account_id},
            )
            return [
                VenueFill(
                    venue_fill_id=r.venue_fill_id,
                    client_order_id=r.client_order_id,
                    quantity=r.quantity,
                    price=r.price,
                    fee=r.fee,
                    liquidity=r.liquidity,
                    filled_at=r.filled_at,
                )
                for r in rows
            ]

    async def open_orders(self) -> list[VenueOrder]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT * FROM paper_venue_orders WHERE status = 'open' "
                    "AND account_id = :a ORDER BY id"
                ),
                {"a": self._account_id},
            )
            return [_venue(r) for r in rows]

    async def holdings(self) -> dict[str, Decimal]:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT o.instrument, sum(CASE WHEN o.side = 'buy' THEN f.quantity "
                    "ELSE -f.quantity END) AS held FROM paper_venue_fills f "
                    "JOIN paper_venue_orders o ON o.client_order_id = f.client_order_id "
                    "WHERE o.account_id = :a GROUP BY o.instrument ORDER BY o.instrument"
                ),
                {"a": self._account_id},
            )
            return {r.instrument: r.held for r in rows}

    async def match(self) -> int:
        """Apply every closed bar to every open order of the account. Returns the number of
        fills made."""
        now = self.now()
        async with self.engine.connect() as conn:
            ids = [
                r.id
                for r in await conn.execute(
                    text(
                        "SELECT id FROM paper_venue_orders WHERE status = 'open' "
                        "AND account_id = :a ORDER BY id"
                    ),
                    {"a": self._account_id},
                )
            ]
        made = 0
        for order_id in ids:
            async with self.engine.begin() as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT * FROM paper_venue_orders WHERE id = :id AND status = 'open' "
                            "FOR UPDATE SKIP LOCKED"
                        ),
                        {"id": order_id},
                    )
                ).one_or_none()
                if row is None:
                    continue
                if row.order_type == "stop":
                    paired = (
                        await conn.execute(
                            text(
                                "SELECT * FROM paper_venue_orders WHERE one_cancels_other = :c "
                                "AND status = 'open' FOR UPDATE"
                            ),
                            {"c": row.client_order_id},
                        )
                    ).one_or_none()
                    if paired is not None:
                        made += await self._match_pair(conn, row, paired, now)
                        continue
                elif row.one_cancels_other is not None:
                    stop_open = (
                        await conn.execute(
                            text(
                                "SELECT 1 FROM paper_venue_orders WHERE client_order_id = :c "
                                "AND status = 'open'"
                            ),
                            {"c": row.one_cancels_other},
                        )
                    ).one_or_none()
                    if stop_open is not None:
                        continue  # matched with its stop, which is locked first
                made += await self._match_one(conn, row, now)
        return made

    async def _check_pair(self, conn: AsyncConnection, request: OrderRequest) -> None:
        """A take profit pairs only with an untouched open stop on the same position."""
        stop = (
            await conn.execute(
                text(_SELECT + " FOR UPDATE"),
                {"c": request.one_cancels_other, "a": self._account_id},
            )
        ).one_or_none()
        if (
            stop is None
            or stop.status != "open"
            or stop.order_type != "stop"
            or stop.filled_quantity != 0
            or (stop.instrument, stop.side, stop.quantity)
            != (request.instrument, request.side, request.quantity)
        ):
            raise OrderRefusedError(
                "a take profit pairs only with an untouched open stop",
                code=PaperRefusal.PAIR_NOT_POSSIBLE,
            )

    def _start(self, row: Any) -> datetime:
        """The open time of the first bar not yet applied to ``row``."""
        start: datetime = (
            row.not_before
            if row.matched_through is None
            else row.matched_through + self.interval.delta
        )
        return start

    async def _match_pair(self, conn: AsyncConnection, stop: Any, take: Any, now: datetime) -> int:
        """Find the first bar on which a leg fills, stop first; cancel the other leg, then
        match the survivor as a single order."""
        iid = await repo.get_instrument_id(conn, provider=self.provider, symbol=stop.instrument)
        start = min(self._start(stop), self._start(take))
        end = now - self.interval.delta + timedelta(microseconds=1)
        bars = (
            await repo.get_candles(conn, iid, self.interval, start, end)
            if iid is not None and end > start
            else []
        )
        loser = None
        for bar in bars:
            rules = await repo.rules_at(conn, iid, bar.open_time) if iid is not None else None
            if rules is None:
                continue
            for leg, other in ((stop, take), (take, stop)):
                if bar.open_time < self._start(leg):
                    continue
                result = simulate(
                    _request(leg),
                    leg.quantity - leg.filled_quantity,
                    bar,
                    rules,
                    costs_from(leg.costs).at_least(COST_FLOOR),
                    self.participation,
                )
                if isinstance(result, SimFill):
                    loser = other
                    break
            if loser is not None:
                break
        if loser is not None:
            await conn.execute(
                text(
                    "UPDATE paper_venue_orders SET status = 'cancelled', "
                    "reason = 'one_cancels_other', updated_at = :now WHERE id = :id"
                ),
                {"id": loser.id, "now": max(now, loser.updated_at)},
            )
        made = 0
        for leg in (stop, take):
            if leg is not loser:
                made += await self._match_one(conn, leg, now)
        return made

    async def _costs(self, conn: AsyncConnection, client_order_id: str) -> PaperCosts:
        recorded = (
            await conn.execute(
                text("SELECT costs FROM orders WHERE client_order_id = :c"), {"c": client_order_id}
            )
        ).scalar_one_or_none()
        return COST_FLOOR if recorded is None else costs_from(recorded).at_least(COST_FLOOR)

    async def _bars(self, conn: AsyncConnection, iid: int, row: Any, now: datetime) -> list[Candle]:
        """The bars not yet applied to ``row`` that have closed by ``now``."""
        start = self._start(row)
        end = now - self.interval.delta + timedelta(microseconds=1)
        return await repo.get_candles(conn, iid, self.interval, start, end) if end > start else []

    async def _match_one(self, conn: AsyncConnection, row: Any, now: datetime) -> int:
        request = _request(row)
        costs = costs_from(row.costs).at_least(COST_FLOOR)
        iid = await repo.get_instrument_id(conn, provider=self.provider, symbol=row.instrument)
        bars = [] if iid is None else await self._bars(conn, iid, row, now)
        status, reason = "open", None
        filled, through, made = row.filled_quantity, row.matched_through, 0
        for bar in bars:
            if row.expires_at is not None and bar.close_time > row.expires_at:
                break
            rules = None if iid is None else await repo.rules_at(conn, iid, bar.open_time)
            result: SimFill | NoFill = (
                NoFill("trading_disabled")
                if rules is None
                else simulate(request, row.quantity - filled, bar, rules, costs, self.participation)
            )
            through = bar.open_time
            if isinstance(result, SimFill):
                await self._fill(conn, row, result, bar.close_time)
                filled += result.quantity
                made += 1
            if filled == row.quantity:
                status = "filled"
                break
            if row.order_type == "market":  # one bar only; the remainder expires
                status = "expired"
                reason = result.reason if isinstance(result, NoFill) else "remainder_expired"
                break
        if status == "open" and row.expires_at is not None and now >= row.expires_at:
            status, reason = "expired", "expired"
        if (status, filled, through) != ("open", row.filled_quantity, row.matched_through):
            await conn.execute(
                text(
                    "UPDATE paper_venue_orders SET status = :s, filled_quantity = :f, "
                    "matched_through = :m, reason = coalesce(:r, reason), updated_at = :now "
                    "WHERE id = :id"
                ),
                {
                    "s": status,
                    "f": filled,
                    "m": through,
                    "r": reason,
                    "now": max(now, row.updated_at),
                    "id": row.id,
                },
            )
        return made

    async def _fill(
        self, conn: AsyncConnection, row: Any, fill: SimFill, bar_close: datetime
    ) -> None:
        # A market order fills at the bar's open; a stop or a limit at some point within
        # it, known once the bar has closed.
        at = fill.bar_open_time if row.order_type == "market" else bar_close
        await conn.execute(
            text(
                "INSERT INTO paper_venue_fills (venue_fill_id, client_order_id, account_id, "
                "quantity, price, fee, liquidity, bar_open_time, filled_at) "
                "VALUES (:id, :c, :account, :q, :p, :fee, :liq, :bar, :at)"
            ),
            {
                "id": f"{row.venue_order_id}:{fill.bar_open_time:%Y%m%dT%H%M%SZ}",
                "c": row.client_order_id,
                "account": row.account_id,
                "q": fill.quantity,
                "p": fill.price,
                "fee": fill.fee,
                "liq": fill.liquidity,
                "bar": fill.bar_open_time,
                "at": at,
            },
        )
