"""The executor: from a risk approval to an order, and the order kept in step with the venue
(ADR 0010 §4, §6 slice B).

``execute(check_id)``:

1. ``require_paper``: no live adapter and no live mode, before anything else;
2. the approval must be valid now, and the intent it approved must still match its hash;
3. the kill switch must be released, before the order is recorded and again before it is
   sent; an order the switch catches in between is withdrawn, never sent;
4. the order is written ahead (``pending_submit``), the send is counted, then it is sent.

``sync(client_order_id)`` reconciles one order: it looks the order up by its client order
id before sending anything again, adopts what the venue says, and records new fills once.

Every change to an order is a conditional update on the state it was read in, so two
workers can never both move the same order, and each change appends an ``order_events``
row.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import audit
from app.contracts.intents import TradeIntent, parse_decision
from app.core.logging import get_logger
from app.core.safety import TradingMode
from app.execution.adapter import (
    ExecutionAdapter,
    OrderOutcomeUnknownError,
    OrderRefusedError,
    require_paper,
)
from app.execution.fill_model import COST_FLOOR, PaperCosts
from app.execution.orders import (
    LocalOrder,
    ReconciliationMismatchError,
    apply_venue,
    begin_submit,
    cancel_unsent,
    client_order_id,
    filled_by,
    new_fills,
    not_at_venue,
    outcome_unknown,
    refused,
)
from app.execution.paper import costs_from, costs_json
from app.execution.types import OrderRequest, OrderState, VenueFill, VenueOrder
from app.risk.checks import get_check
from app.risk.kill_switch import TradingHaltedError, ensure_trading_allowed

ACTOR: Final = "execution"
MAX_REASON: Final = 200
Now = Callable[[], datetime]
log = get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class NotExecutableError(Exception):
    """The approval cannot be acted on: rejected, expired or no longer matching."""


class ConcurrentOrderUpdateError(Exception):
    """Another worker moved the order first; read it again."""


@dataclass(frozen=True)
class StoredOrder:
    id: int
    venue: str
    purpose: str
    decision_id: int | None
    risk_check_id: int | None
    version_id: int
    request: OrderRequest
    costs: PaperCosts
    local: LocalOrder
    venue_order_id: str | None
    created_at: datetime
    updated_at: datetime

    @property
    def client_order_id(self) -> str:
        return self.request.client_order_id

    @property
    def state(self) -> OrderState:
        return self.local.state


def _stored(row: Any) -> StoredOrder:
    return StoredOrder(
        id=row.id,
        venue=row.venue,
        purpose=row.purpose,
        decision_id=row.decision_id,
        risk_check_id=row.risk_check_id,
        version_id=row.version_id,
        request=OrderRequest(
            client_order_id=row.client_order_id,
            instrument=row.instrument,
            side=row.side,
            order_type=row.order_type,
            quantity=row.quantity,
            limit_price=row.limit_price,
            stop_price=row.stop_price,
            not_before=row.not_before,
            expires_at=row.expires_at,
        ),
        costs=costs_from(row.costs),
        local=LocalOrder(
            client_order_id=row.client_order_id,
            quantity=row.quantity,
            state=OrderState(row.state),
            filled_quantity=row.filled_quantity,
            submit_attempts=row.submit_attempts,
            venue_updated_at=row.venue_updated_at,
            reason=row.reason,
        ),
        venue_order_id=row.venue_order_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def get_order(conn: AsyncConnection, client_order_id: str) -> StoredOrder | None:
    row = (
        await conn.execute(
            text("SELECT * FROM orders WHERE client_order_id = :c"), {"c": client_order_id}
        )
    ).one_or_none()
    return None if row is None else _stored(row)


async def list_orders(conn: AsyncConnection, limit: int = 100) -> list[StoredOrder]:
    rows = await conn.execute(text("SELECT * FROM orders ORDER BY id DESC LIMIT :n"), {"n": limit})
    return [_stored(r) for r in rows]


async def recorded_fills(conn: AsyncConnection, order_id: int) -> list[VenueFill]:
    rows = await conn.execute(
        text(
            "SELECT f.*, o.client_order_id FROM fills f JOIN orders o ON o.id = f.order_id "
            "WHERE f.order_id = :o ORDER BY f.filled_at, f.id"
        ),
        {"o": order_id},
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


async def _event(
    conn: AsyncConnection, order_id: int, local: LocalOrder, event: str, at: datetime
) -> None:
    await conn.execute(
        text(
            "INSERT INTO order_events (order_id, state, filled_quantity, submit_attempts, "
            "event, reason, at) VALUES (:o, :s, :f, :a, :e, :r, :at)"
        ),
        {
            "o": order_id,
            "s": local.state.value,
            "f": local.filled_quantity,
            "a": local.submit_attempts,
            "e": event,
            "r": None if local.reason is None else local.reason[:MAX_REASON],
            "at": at,
        },
    )


async def _save(
    conn: AsyncConnection,
    order: StoredOrder,
    new: LocalOrder,
    *,
    event: str,
    at: datetime,
    venue_order_id: str | None = None,
) -> StoredOrder:
    """Move ``order`` to ``new`` if it is still as it was read; append the event."""
    old = order.local
    row = (
        await conn.execute(
            text(
                "UPDATE orders SET state = :s, filled_quantity = :f, submit_attempts = :a, "
                "venue_order_id = coalesce(:v, venue_order_id), venue_updated_at = :vu, "
                "reason = :r, updated_at = :at "
                "WHERE id = :id AND state = :os AND filled_quantity = :of "
                "AND submit_attempts = :oa RETURNING *"
            ),
            {
                "s": new.state.value,
                "f": new.filled_quantity,
                "a": new.submit_attempts,
                "v": venue_order_id,
                "vu": new.venue_updated_at,
                "r": None if new.reason is None else new.reason[:MAX_REASON],
                "at": at,
                "id": order.id,
                "os": old.state.value,
                "of": old.filled_quantity,
                "oa": old.submit_attempts,
            },
        )
    ).one_or_none()
    if row is None:
        raise ConcurrentOrderUpdateError(f"order {order.client_order_id} changed meanwhile")
    await _event(conn, order.id, new, event, at)
    return _stored(row)


def _intent(row: Any) -> TradeIntent:
    """The stored intent, re-verified against its hash."""
    try:
        parsed = parse_decision(row.body)
    except ValidationError as exc:
        raise NotExecutableError("the stored intent no longer validates") from exc
    if not isinstance(parsed, TradeIntent) or parsed.content_hash() != row.content_sha256:
        raise NotExecutableError("the stored intent does not match its hash")
    return parsed


class Executor:
    def __init__(
        self,
        engine: AsyncEngine,
        adapter: ExecutionAdapter,
        *,
        mode: TradingMode,
        now: Now = _utcnow,
    ) -> None:
        self.engine = engine
        self.adapter = adapter
        self.mode = mode
        self.now = now

    async def execute(self, check_id: int) -> StoredOrder:
        """The order for approval ``check_id``: recorded, then sent. Idempotent: asking
        again returns the order already made for it."""
        require_paper(self.adapter, self.mode)
        now = self.now()
        async with self.engine.connect() as conn:
            existing = (
                await conn.execute(
                    text("SELECT * FROM orders WHERE risk_check_id = :c"), {"c": check_id}
                )
            ).one_or_none()
            if existing is not None:
                return _stored(existing)
            check = await get_check(conn, check_id)
            if check is None:
                raise LookupError(f"risk check {check_id} not found")
            if not check.approved or check.quantity is None or check.expires_at is None:
                raise NotExecutableError("the risk check rejected the intent")
            if now >= check.expires_at:
                raise NotExecutableError("the approval has expired")
            decision = (
                await conn.execute(
                    text("SELECT * FROM trade_decisions WHERE id = :d"), {"d": check.decision_id}
                )
            ).one()
            intent = _intent(decision)
            if (intent.action, intent.instrument) != (check.action, check.instrument):
                raise NotExecutableError("the approval is for another action or instrument")

        await ensure_trading_allowed(self.engine)  # before anything is recorded

        request = OrderRequest(
            client_order_id=client_order_id("decision", intent.decision_key),
            instrument=intent.instrument,
            side=intent.side,
            order_type="market",
            quantity=check.quantity,
            limit_price=intent.entry.worst_price,
            stop_price=None,
            not_before=intent.data_as_of,
            expires_at=intent.expires_at,
        )
        expected = intent.expected_costs
        costs = PaperCosts(
            fee_bps=expected.fee_bps,
            half_spread_bps=expected.half_spread_bps,
            slippage_bps=expected.slippage_bps,
        ).at_least(COST_FLOOR)
        async with self.engine.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "INSERT INTO orders (client_order_id, venue, purpose, decision_id, "
                        "risk_check_id, version_id, instrument, side, order_type, quantity, "
                        "limit_price, stop_price, not_before, expires_at, costs, state, "
                        "filled_quantity, submit_attempts, created_at, updated_at) "
                        "VALUES (:c, :venue, 'decision', :d, :k, :v, :i, :s, 'market', :q, "
                        ":l, NULL, :nb, :ex, CAST(:costs AS jsonb), 'pending_submit', 0, 0, "
                        ":now, :now) ON CONFLICT DO NOTHING RETURNING *"
                    ),
                    {
                        "c": request.client_order_id,
                        "venue": self.adapter.name,
                        "d": decision.id,
                        "k": check_id,
                        "v": decision.version_id,
                        "i": request.instrument,
                        "s": request.side,
                        "q": request.quantity,
                        "l": request.limit_price,
                        "nb": request.not_before,
                        "ex": request.expires_at,
                        "costs": json.dumps(costs_json(costs), sort_keys=True),
                        "now": now,
                    },
                )
            ).one_or_none()
            if row is None:  # recorded meanwhile by another worker
                found = await get_order(conn, request.client_order_id)
                if found is None:
                    raise ConcurrentOrderUpdateError("the order exists but cannot be read")
                return found
            order = _stored(row)
            await _event(conn, order.id, order.local, "recorded", now)
            await audit(
                conn,
                actor=ACTOR,
                action="execution.order_recorded",
                payload={
                    "order_id": order.id,
                    "client_order_id": order.client_order_id,
                    "risk_check_id": check_id,
                    "decision_id": decision.id,
                    "venue": order.venue,
                    "side": request.side,
                    "instrument": request.instrument,
                    "quantity": str(request.quantity),
                },
            )
        return await self._send(order)

    async def sync(self, client_order_id: str) -> StoredOrder:
        """Reconcile one order with the venue. Never sends again without a lookup first."""
        require_paper(self.adapter, self.mode)
        async with self.engine.connect() as conn:
            order = await get_order(conn, client_order_id)
        if order is None:
            raise LookupError(f"order {client_order_id} not found")
        local = order.local
        if local.state is OrderState.PENDING_SUBMIT and local.submit_attempts == 0:
            return await self._send(order)  # recorded, never sent

        # Fills first, then the order: the snapshot is then at least as new as the fills.
        reported = await self.adapter.fills(client_order_id)
        venue = await self.adapter.lookup(client_order_id)
        if venue is None:
            # Raises a mismatch for an order the venue had accepted.
            retry = not_at_venue(local)
            async with self.engine.begin() as conn:
                order = await _save(conn, order, retry, event="not_at_venue", at=self.now())
            if retry.state is OrderState.PENDING_SUBMIT:
                return await self._send(order)
            return order
        return await self._adopt(order, venue, reported)

    async def _adopt(
        self, order: StoredOrder, venue: VenueOrder, reported: list[VenueFill]
    ) -> StoredOrder:
        async with self.engine.begin() as conn:
            moved = apply_venue(order.local, venue)
            changed = moved != order.local
            if changed:
                order = await _save(
                    conn,
                    order,
                    moved,
                    event="venue",
                    at=self.now(),
                    venue_order_id=venue.venue_order_id,
                )
            known = {f.venue_fill_id: f for f in await recorded_fills(conn, order.id)}
            added = new_fills(order.local, known, reported)
            if filled_by([*known.values(), *added]) > order.local.filled_quantity:
                raise ReconciliationMismatchError(
                    f"fills exceed the {order.local.filled_quantity} the venue reports filled"
                )
            for fill in added:
                await conn.execute(
                    text(
                        "INSERT INTO fills (order_id, venue_fill_id, quantity, price, fee, "
                        "fee_currency, liquidity, filled_at) VALUES (:o, :id, :q, :p, :fee, "
                        ":cur, :liq, :at) ON CONFLICT (order_id, venue_fill_id) DO NOTHING"
                    ),
                    {
                        "o": order.id,
                        "id": fill.venue_fill_id,
                        "q": fill.quantity,
                        "p": fill.price,
                        "fee": fill.fee,
                        "cur": order.request.instrument.split("-")[1],
                        "liq": fill.liquidity,
                        "at": fill.filled_at,
                    },
                )
        if added or changed:
            log.info(
                "order_synced",
                client_order_id=order.client_order_id,
                state=order.state.value,
                filled=str(order.local.filled_quantity),
                new_fills=len(added),
            )
        return order

    async def _send(self, order: StoredOrder) -> StoredOrder:
        require_paper(self.adapter, self.mode)
        try:
            await ensure_trading_allowed(self.engine)
        except TradingHaltedError:
            if order.local.submit_attempts == 0:
                async with self.engine.begin() as conn:
                    return await _save(
                        conn,
                        order,
                        cancel_unsent(order.local, "kill_switch"),
                        event="withdrawn",
                        at=self.now(),
                    )
            raise
        async with self.engine.begin() as conn:
            order = await _save(
                conn, order, begin_submit(order.local), event="sending", at=self.now()
            )
        try:
            venue = await self.adapter.place(order.request)
        except OrderOutcomeUnknownError:
            async with self.engine.begin() as conn:
                return await _save(
                    conn,
                    order,
                    outcome_unknown(order.local),
                    event="outcome_unknown",
                    at=self.now(),
                )
        except OrderRefusedError as exc:
            async with self.engine.begin() as conn:
                return await _save(
                    conn, order, refused(order.local, str(exc)), event="refused", at=self.now()
                )
        return await self._adopt(order, venue, [])
