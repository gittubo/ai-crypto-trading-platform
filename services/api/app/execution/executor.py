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
from decimal import Decimal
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
from app.execution.fill_model import COST_FLOOR, PaperCosts, ceil_to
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
from app.risk.account import account_state, instrument_rules
from app.risk.checks import RESERVATION_LOCK, get_check
from app.risk.holds import HoldStateUnknownError, held_for_entry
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
    parent_order_id: int | None = None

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
            one_cancels_other=row.one_cancels_other,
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
        parent_order_id=row.parent_order_id,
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


@dataclass(frozen=True)
class RecordedFill:
    """A recorded fill with what its order was for, for reports."""

    id: int
    order_id: int
    client_order_id: str
    purpose: str
    version_id: int
    instrument: str
    side: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    fee_currency: str
    liquidity: str
    filled_at: datetime


async def list_fills(conn: AsyncConnection, limit: int = 100) -> list[RecordedFill]:
    """The newest recorded fills, newest first."""
    rows = await conn.execute(
        text(
            "SELECT f.id, f.order_id, o.client_order_id, o.purpose, o.version_id, o.instrument, "
            "o.side, f.quantity, f.price, f.fee, f.fee_currency, f.liquidity, f.filled_at "
            "FROM fills f JOIN orders o ON o.id = f.order_id ORDER BY f.id DESC LIMIT :n"
        ),
        {"n": limit},
    )
    return [RecordedFill(**r._mapping) for r in rows]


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


_HELD: Final = (
    "SELECT coalesce(sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END), 0) "
    "FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.instrument = :i"
)
_PROTECTION: Final = (
    "SELECT * FROM orders WHERE parent_order_id = :p ORDER BY purpose = 'take_profit', id"
)
_WORKING_PROTECTION: Final = (
    "SELECT * FROM orders WHERE instrument = :i AND purpose IN ('stop', 'take_profit') "
    "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired') "
    "ORDER BY purpose = 'stop', id"
)
_INSERT_PROTECTION: Final = (
    "INSERT INTO orders (client_order_id, venue, purpose, parent_order_id, "
    "one_cancels_other, version_id, instrument, side, order_type, quantity, limit_price, "
    "stop_price, not_before, expires_at, costs, state, filled_quantity, submit_attempts, "
    "created_at, updated_at) VALUES (:c, :venue, :purpose, :parent, :oco, :v, :i, 'sell', "
    ":t, :q, :l, :sp, :nb, NULL, CAST(:costs AS jsonb), 'pending_submit', 0, 0, :now, :now) "
    "ON CONFLICT DO NOTHING RETURNING *"
)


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
        if intent.action == "open_long":
            # An approval given before the version was held must not open a position after.
            try:
                strategy_hold = await held_for_entry(self.engine, decision.version_id)
            except HoldStateUnknownError as exc:
                raise NotExecutableError(str(exc)) from exc
            if strategy_hold is not None:
                raise NotExecutableError(
                    f"the strategy version is held by {strategy_hold.by}: {strategy_hold.reason}"
                )

        quantity = check.quantity
        if intent.side == "sell":
            # The protective orders hold the position: they go first, and the exit sells
            # no more than is then held (a stop may have filled meanwhile).
            await self._clear_protection(intent.instrument)
            async with self.engine.connect() as conn:
                held = (await conn.execute(text(_HELD), {"i": intent.instrument})).scalar_one()
            quantity = min(quantity, held)
            if quantity <= 0:
                raise NotExecutableError(f"nothing is held in {intent.instrument}")

        request = OrderRequest(
            client_order_id=client_order_id("decision", intent.decision_key),
            instrument=intent.instrument,
            side=intent.side,
            order_type="market",
            quantity=quantity,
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
            # Under the reservation lock, and against the clock as it is now: a check that
            # counted this approval as expired, and so free, must never see an order for it
            # appear after. Until the order is recorded the approval reserves until expiry;
            # once recorded it reserves until its fills are booked (ADR 0009 §8).
            await conn.execute(text(RESERVATION_LOCK))
            recorded = (
                await conn.execute(
                    text("SELECT * FROM orders WHERE risk_check_id = :c"), {"c": check_id}
                )
            ).one_or_none()
            if recorded is not None:
                return _stored(recorded)
            now = self.now()
            if now >= check.expires_at:
                raise NotExecutableError("the approval has expired")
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

    async def protect(self, entry_client_order_id: str) -> list[StoredOrder]:
        """The stop, and the take profit if the intent has one, for a filled entry: recorded
        once, then sent, stop first. Returns nothing while the entry is still working or its
        fills are not yet in the account. Asking again sends what is still unsent.

        The stop is the position's own (re-measured from the fill in slice C1); the take
        profit is the intent's distance from the average entry, rounded up to the tick.
        Both are for the quantity held and stay working until filled or cancelled."""
        require_paper(self.adapter, self.mode)
        now = self.now()
        async with self.engine.connect() as conn:
            entry = await get_order(conn, entry_client_order_id)
            if entry is None:
                raise LookupError(f"order {entry_client_order_id} not found")
            if entry.purpose != "decision" or entry.request.side != "buy":
                raise NotExecutableError("only an entry is protected")
            existing = [_stored(r) for r in await conn.execute(text(_PROTECTION), {"p": entry.id})]
            if not existing:
                if not entry.state.terminal or entry.local.filled_quantity == 0:
                    return []
                state = await account_state(conn)
                position = next(
                    (p for p in state.positions if p.instrument == entry.request.instrument),
                    None,
                )
                if position is None:
                    return []  # its fill is not in the account yet, or it is already sold
                decision = (
                    await conn.execute(
                        text("SELECT * FROM trade_decisions WHERE id = :d"),
                        {"d": entry.decision_id},
                    )
                ).one()
                intent = _intent(decision)
                rules = await instrument_rules(conn, entry.request.instrument, now)
                if rules is None:
                    raise NotExecutableError(f"no rules for {entry.request.instrument}")
                if intent.exit_policy is None:
                    raise NotExecutableError("the entry's intent has no exit policy")
                target = intent.exit_policy.take_profit
                take_profit = (
                    None
                    if target is None
                    else ceil_to(
                        position.entry_price * (1 + target.distance_pct / 100),
                        rules.price_increment,
                    )
                )
                plan = (position.quantity, position.stop_price, take_profit)
        if not existing:
            await ensure_trading_allowed(self.engine)  # before anything is recorded
            quantity, stop_price, take_profit = plan
            existing = await self._record_protection(
                entry,
                quantity=quantity,
                stop_price=stop_price,
                take_profit=take_profit,
                now=now,
            )
        sent = []
        for order in existing:
            local = order.local
            if local.state is OrderState.PENDING_SUBMIT and local.submit_attempts == 0:
                order = await self._send(order)
            sent.append(order)
        return sent

    async def _record_protection(
        self,
        entry: StoredOrder,
        *,
        quantity: Decimal,
        stop_price: Decimal,
        take_profit: Decimal | None,
        now: datetime,
    ) -> list[StoredOrder]:
        stop_id = client_order_id("stop", entry.client_order_id)
        legs: list[tuple[str, str, Decimal | None, Decimal | None, str | None]] = [
            ("stop", stop_id, None, stop_price, None)
        ]
        if take_profit is not None:
            legs.append(
                (
                    "take_profit",
                    client_order_id("take_profit", entry.client_order_id),
                    take_profit,
                    None,
                    stop_id,
                )
            )
        recorded = []
        async with self.engine.begin() as conn:
            for purpose, cid, limit, stop, oco in legs:
                row = (
                    await conn.execute(
                        text(_INSERT_PROTECTION),
                        {
                            "c": cid,
                            "venue": self.adapter.name,
                            "purpose": purpose,
                            "parent": entry.id,
                            "oco": oco,
                            "v": entry.version_id,
                            "i": entry.request.instrument,
                            "t": "stop" if purpose == "stop" else "limit",
                            "q": quantity,
                            "l": limit,
                            "sp": stop,
                            "nb": now,
                            "costs": json.dumps(costs_json(entry.costs), sort_keys=True),
                            "now": now,
                        },
                    )
                ).one_or_none()
                if row is None:  # recorded meanwhile by another worker
                    found = await get_order(conn, cid)
                    if found is None:
                        raise ConcurrentOrderUpdateError("the order exists but cannot be read")
                    recorded.append(found)
                    continue
                order = _stored(row)
                await _event(conn, order.id, order.local, "recorded", now)
                await audit(
                    conn,
                    actor=ACTOR,
                    action="execution.protection_recorded",
                    payload={
                        "order_id": order.id,
                        "client_order_id": cid,
                        "entry_order_id": entry.id,
                        "purpose": purpose,
                        "instrument": order.request.instrument,
                        "quantity": str(quantity),
                        "stop_price": None if stop is None else str(stop),
                        "limit_price": None if limit is None else str(limit),
                    },
                )
                recorded.append(order)
        return recorded

    async def _clear_protection(self, instrument: str) -> None:
        """Cancel every working stop and take profit in ``instrument``, take profits
        first, and record what they filled. Fails closed if one cannot be confirmed
        cancelled: an exit must not sell what a stop may still sell."""
        async with self.engine.connect() as conn:
            working = [
                _stored(r) for r in await conn.execute(text(_WORKING_PROTECTION), {"i": instrument})
            ]
        for order in working:
            local = order.local
            if local.state is OrderState.PENDING_SUBMIT and local.submit_attempts == 0:
                async with self.engine.begin() as conn:
                    await _save(
                        conn, order, cancel_unsent(local, "exit"), event="withdrawn", at=self.now()
                    )
                continue
            try:
                venue = await self.adapter.cancel(order.client_order_id)
            except (OrderRefusedError, OrderOutcomeUnknownError) as exc:
                raise NotExecutableError(
                    f"protective order {order.client_order_id} could not be cancelled: {exc}"
                ) from exc
            reported = await self.adapter.fills(order.client_order_id)
            order = await self._adopt(order, venue, reported)
            if not order.state.terminal:
                raise NotExecutableError(
                    f"protective order {order.client_order_id} is still {order.state.value}"
                )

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
        pair = order.request.one_cancels_other
        if pair is not None and order.local.submit_attempts == 0:
            # A take profit goes only beside its working, untouched stop.
            async with self.engine.connect() as conn:
                stop = await get_order(conn, pair)
            if stop is None or stop.state.terminal or stop.local.filled_quantity > 0:
                async with self.engine.begin() as conn:
                    return await _save(
                        conn,
                        order,
                        cancel_unsent(order.local, "one_cancels_other"),
                        event="withdrawn",
                        at=self.now(),
                    )
            if stop.state is not OrderState.OPEN:
                return order  # sent once the stop is open (protect or sync again)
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
