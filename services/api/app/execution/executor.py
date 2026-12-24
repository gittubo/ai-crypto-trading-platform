"""The executor: from a risk approval to an order, and the order kept in step with the venue
(ADR 0010 §4, §6 slice B).

``execute(check_id)``:

1. ``require_paper``: no live adapter and no live mode, before anything else;
2. the approval must be valid now, and the intent it approved must still match its hash;
3. the trading gate must let the order's action class through, before the order is recorded
   and again before it is sent; an order a halt catches in between is withdrawn, never
   sent. During a halt only by ``PROTECTIVE_EXEMPT`` alerts, stops and controlled exits
   still go through (ADR 0010 §10a);
4. the order is written ahead (``pending_submit``), the send is counted, then it is sent.

An executor works for the one account its adapter trades for, and refuses any other
account's approval or order (D-A7).

A buy is neither recorded nor sent while its account's entries are closed (D-A4). One
recorded before a pause and never sent is withdrawn; one sent, that the venue confirms it
never received, ends as ``rejected / not_placed``. A buy the venue accepted is left alone.

``sync(client_order_id)`` reconciles one order: it looks the order up by its client order
id before sending anything again, adopts what the venue says, and records new fills once.

Every change to an order is a conditional update on the state it was read in, so two
workers can never both move the same order, and each change appends an ``order_events``
row.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import audit
from app.contracts.intents import TradeIntent, parse_decision
from app.core import accounts
from app.core.logging import get_logger
from app.core.safety import TradingMode
from app.execution.accounting import system_principal
from app.execution.adapter import (
    ExecutionAdapter,
    OrderOutcomeUnknownError,
    OrderRefusedError,
    require_paper,
)
from app.execution.fill_model import COST_FLOOR, PaperCosts, ceil_to, floor_to
from app.execution.orders import (
    LocalOrder,
    ReconciliationMismatchError,
    apply_venue,
    begin_submit,
    cancel_unsent,
    client_order_id,
    filled_by,
    never_placed,
    new_fills,
    not_at_venue,
    outcome_unknown,
    refused,
)
from app.execution.paper import costs_from, costs_json
from app.execution.stops import protective_stop
from app.execution.types import OrderRequest, OrderState, VenueFill, VenueOrder
from app.risk import alerts
from app.risk.account import account_state, instrument_rules
from app.risk.checks import get_check
from app.risk.holds import HoldStateUnknownError, held_for_entry
from app.risk.kill_switch import Action, TradingHaltedError, ensure_trading_allowed

ACTOR: Final = "execution"
MAX_REASON: Final = 200
ENTRIES_PAUSED: Final = "entries_paused"
PRE_PAUSE: Final = "pre-pause commitment"  # the venue took the buy before the pause (D-A5)
Now = Callable[[], datetime]
log = get_logger(__name__)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class NotExecutableError(Exception):
    """The approval cannot be acted on: rejected, expired or no longer matching."""


@dataclass(frozen=True)
class ProtectionPlan:
    """What protects a position. The last three are for ``protective_halt`` accounts only:
    the exact stop, the tick it was rounded up to, and the step its quantity rounds down to."""

    stop_price: Decimal
    take_profit: Decimal | None
    raw: Decimal | None = None
    tick: Decimal | None = None
    size_step: Decimal | None = None


@dataclass(frozen=True)
class Unplaceable:
    """Why no stop can be placed under the venue's rules. Nothing else is tried."""

    key: str
    subject: str
    detail: str


class WrongAccountError(NotExecutableError):
    """The approval or order is another account's; its own executor deals with it."""


class ConcurrentOrderUpdateError(Exception):
    """Another worker moved the order first; read it again."""


def action_of(purpose: str, side: str) -> Action:
    """The trading gate's action class of an order, from what the executor stored, never
    from a caller (ADR 0010 §10a): a stop protects, an exit reduces, and everything else,
    a buy or a take profit, counts as an entry."""
    if purpose == "stop" and side == "sell":
        return "protect"
    if purpose == "decision" and side == "sell":
        return "reduce"
    return "entry"


# Why automatic protection of an instrument stops until the owner has looked: a stop the
# venue refused or rejected. Placing another every minute would only repeat the refusal.
REJECTED_KEY: Final = "protection:rejected:{venue}:{instrument}"
UNVERIFIED_KEY: Final = "protection:unverified:{venue}:{instrument}"
# The approved distance has no price at the venue's tick (design §6): nothing is placed.
UNREPRESENTABLE_KEY: Final = "protection:stop_unrepresentable:{venue}:{instrument}"
# All that is held is less than the venue's size step, so it takes no stop for it.
BELOW_STEP_KEY: Final = "protection:below_size_step:{venue}:{instrument}"
_ACKNOWLEDGED: Final = (OrderState.OPEN, OrderState.PARTIALLY_FILLED)


@dataclass(frozen=True)
class StoredOrder:
    id: int
    venue: str
    purpose: str
    decision_id: int | None
    risk_check_id: int | None
    version_id: int
    account_id: str
    venue_profile: str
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
        account_id=row.account_id,
        venue_profile=row.venue_profile,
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
    account_id: str
    venue_profile: str
    label: str | None  # PRE_PAUSE, for a buy's fill booked after its account was paused


async def list_fills(conn: AsyncConnection, limit: int = 100) -> list[RecordedFill]:
    """The newest recorded fills, newest first."""
    rows = await conn.execute(
        text(
            "SELECT f.id, f.order_id, o.client_order_id, o.purpose, o.version_id, o.instrument, "
            "o.side, f.quantity, f.price, f.fee, f.fee_currency, f.liquidity, f.filled_at, "
            "o.account_id, f.venue_profile, CASE WHEN o.side = 'buy' AND EXISTS (SELECT 1 "
            "FROM paper_account_events e WHERE e.account_id = o.account_id "
            "AND e.to_state = 'engaged' AND f.recorded_at >= e.created_at) "
            "THEN CAST(:label AS text) END AS label "
            "FROM fills f JOIN orders o ON o.id = f.order_id ORDER BY f.id DESC LIMIT :n"
        ),
        {"n": limit, "label": PRE_PAUSE},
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
            "INSERT INTO order_events (order_id, account_id, state, filled_quantity, "
            "submit_attempts, event, reason, at) VALUES (:o, "
            "(SELECT account_id FROM orders WHERE id = :o), :s, :f, :a, :e, :r, :at)"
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
    "FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.instrument = :i "
    "AND o.account_id = :a"
)
_OFFERED: Final = (
    "SELECT coalesce(sum(quantity - filled_quantity), 0) FROM orders WHERE instrument = :i "
    "AND account_id = :a AND side = 'sell' "
    "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired')"
)
_PROTECTION: Final = (
    "SELECT * FROM orders WHERE parent_order_id = :p ORDER BY purpose = 'take_profit', id"
)
_WORKING_PROTECTION: Final = (
    "SELECT * FROM orders WHERE instrument = :i AND account_id = :a "
    "AND purpose IN ('stop', 'take_profit') "
    "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired') "
    "ORDER BY purpose = 'stop', id"
)
_INSERT_PROTECTION: Final = (
    "INSERT INTO orders (client_order_id, venue, purpose, parent_order_id, "
    "one_cancels_other, version_id, account_id, instrument, side, order_type, quantity, "
    "limit_price, stop_price, stop_price_raw, stop_tick, not_before, expires_at, costs, state, "
    "filled_quantity, submit_attempts, created_at, updated_at) "
    "VALUES (:c, :venue, :purpose, :parent, :oco, :v, "
    "(SELECT account_id FROM strategy_versions WHERE id = :v), :i, 'sell', "
    ":t, :q, :l, :sp, :raw, :tick, :nb, NULL, CAST(:costs AS jsonb), "
    "'pending_submit', 0, 0, :now, :now) "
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

    def _require_own(self, account_id: str) -> None:
        if account_id != self.adapter.account_id:
            raise WrongAccountError(
                f"account {account_id} is not the adapter's, {self.adapter.account_id}"
            )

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
                    text(
                        "SELECT d.*, v.account_id, v.venue_profile FROM trade_decisions d "
                        "JOIN strategy_versions v ON v.id = d.version_id WHERE d.id = :d"
                    ),
                    {"d": check.decision_id},
                )
            ).one()
            self._require_own(decision.account_id)
            intent = _intent(decision)
            if (intent.action, intent.instrument) != (check.action, check.instrument):
                raise NotExecutableError("the approval is for another action or instrument")
            if (
                decision.venue_profile != accounts.LEGACY_PROFILE
                and intent.exit_policy is not None
                and intent.exit_policy.take_profit is not None
            ):
                # Entering without it would trade another strategy than the one approved.
                raise NotExecutableError(
                    "the strategy takes profit with a resting order, which this platform does "
                    f"not place under the {decision.venue_profile} venue profile"
                )

        action: Action = "entry" if intent.side == "buy" else "reduce"
        gate = await ensure_trading_allowed(self.engine, action)  # before anything is recorded
        under_halt = gate.halt is not None  # only an exit gets here during a halt
        if under_halt and intent.ai_contribution is not None:
            raise NotExecutableError(
                f"{gate.halt}; an exit a model contributed to is not placed during a halt"
            )
        if intent.side == "buy":
            # Refused again under the recording lock below, and by the database.
            async with self.engine.begin() as conn:
                await _require_entries(conn, decision.version_id)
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
        if intent.side == "sell" and under_halt:
            # During a halt a working stop is never cancelled (ADR 0010 §10a): the exit
            # sells only what is confirmed held and no working order already offers.
            async with self.engine.connect() as conn:
                held, offered = await _coverage(conn, decision.account_id, intent.instrument)
            await self._venue_holds(intent.instrument, held)
            quantity = min(quantity, held - offered)
            if quantity <= 0:
                raise NotExecutableError(
                    f"{gate.halt}; what is held in {intent.instrument} is covered by working "
                    "protection, which is not cancelled during a halt"
                )
        elif intent.side == "sell":
            # The protective orders hold the position: they go first, and the exit sells
            # no more than is then held (a stop may have filled meanwhile).
            await self._clear_protection(decision.account_id, intent.instrument)
            async with self.engine.connect() as conn:
                held, _ = await _coverage(conn, decision.account_id, intent.instrument)
            quantity = min(quantity, held)
            if quantity <= 0:
                raise NotExecutableError(f"nothing is held in {intent.instrument}")

        request = OrderRequest(
            client_order_id=client_order_id(decision.account_id, "decision", intent.decision_key),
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
            await accounts.lock(conn, "risk_checks", decision.account_id)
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
            if intent.side == "buy":
                await _require_entries(conn, decision.version_id)
            row = (
                await conn.execute(
                    text(
                        "INSERT INTO orders (client_order_id, venue, purpose, decision_id, "
                        "risk_check_id, version_id, account_id, instrument, side, order_type, "
                        "quantity, limit_price, stop_price, not_before, expires_at, costs, "
                        "state, filled_quantity, submit_attempts, created_at, updated_at) "
                        "VALUES (:c, :venue, 'decision', :d, :k, :v, (SELECT account_id "
                        "FROM strategy_versions WHERE id = :v), :i, :s, 'market', :q, "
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
                    "under_halt": under_halt,
                },
            )
        return await self._send(order)

    async def protect(self, entry_client_order_id: str) -> list[StoredOrder]:
        """Protect the confirmed position an entry opened (ADR 0010 §9, §10a), and return
        its protective orders, stops first.

        What is held and not already offered by a working sell gets a stop, at the stop the
        approved instruction gives (the intent's distance below the confirmed average fill,
        §8), never a price read from the market. A partly filled entry is protected for
        what has filled. A stop that no longer covers what it did (rejected, withdrawn,
        cancelled, partly filled) is followed by one for the rest; a working stop is never
        cancelled or moved here. The first stop of a fully filled entry is paired with the
        intent's take profit, unless trading is halted.

        Before recording, the venue must agree with us about the instrument's working
        sells and holdings. A stop counts as placed only once the venue has acknowledged it
        and a lookup shows it working; anything less raises ``protection_failed``. Asking
        again sends what is unsent and places only what is still uncovered."""
        require_paper(self.adapter, self.mode)
        now = self.now()
        async with self.engine.connect() as conn:
            entry = await get_order(conn, entry_client_order_id)
            if entry is None:
                raise LookupError(f"order {entry_client_order_id} not found")
            self._require_own(entry.account_id)
            if entry.purpose != "decision" or entry.request.side != "buy":
                raise NotExecutableError("only an entry is protected")
            instrument = entry.request.instrument
            existing = [_stored(r) for r in await conn.execute(text(_PROTECTION), {"p": entry.id})]
            held, offered = await _coverage(conn, entry.account_id, instrument)
            plan = None
            if entry.local.filled_quantity > 0 and held > offered:
                plan = await self._protection_plan(conn, entry, held, offered, existing, now)
            refused_before = await _open_alert(conn, self._key(REJECTED_KEY, instrument))
        sent = []
        for order in existing:
            local = order.local
            if local.state is OrderState.PENDING_SUBMIT and local.submit_attempts == 0:
                order = await self._send_protection(order)
            sent.append(order)
        if plan is None:
            return sent
        if refused_before:
            # The owner's acknowledgement of the refusal is the authority to try again.
            raise NotExecutableError(
                f"a stop for {instrument} was refused; protection waits for the owner"
            )
        gate = await ensure_trading_allowed(self.engine, "protect")  # before recording
        await self._venue_agrees(instrument, held)
        if isinstance(plan, Unplaceable):
            await self._raise_unplaceable(instrument, plan)
            raise NotExecutableError(f"{instrument} is not protected: {plan.detail}")
        recorded = await self._record_protection(
            entry,
            plan=plan if gate.halt is None else replace(plan, take_profit=None),
            now=now,
        )
        for order in recorded:
            if order.local.state is OrderState.PENDING_SUBMIT and order.local.submit_attempts == 0:
                order = await self._send_protection(order)
            sent = [o for o in sent if o.id != order.id] + [order]
        return sorted(sent, key=lambda o: (o.purpose == "take_profit", o.id))

    async def _protection_plan(
        self,
        conn: AsyncConnection,
        entry: StoredOrder,
        held: Decimal,
        offered: Decimal,
        existing: list[StoredOrder],
        now: datetime,
    ) -> ProtectionPlan | Unplaceable | None:
        """The approved stop price, and the take profit if this is the entry's first
        protection and the entry is done; None until the account has applied every fill
        (the position is not confirmed until then), or when what is left beside a working
        sell is less than the venue can sell."""
        instrument = entry.request.instrument
        state = await account_state(conn, entry.account_id)
        position = next((p for p in state.positions if p.instrument == instrument), None)
        if position is None or position.quantity != held:
            return None  # its fills are not all in the account yet, or it is sold
        decision = (
            await conn.execute(
                text("SELECT * FROM trade_decisions WHERE id = :d"), {"d": entry.decision_id}
            )
        ).one()
        intent = _intent(decision)
        rules = await instrument_rules(conn, instrument, now)
        if rules is None:
            raise NotExecutableError(f"no rules for {instrument}")
        if intent.exit_policy is None:
            raise NotExecutableError("the entry's intent has no exit policy")
        target = intent.exit_policy.take_profit
        take_profit = (
            None
            if target is None or existing or not entry.state.terminal
            else ceil_to(
                position.entry_price * (1 + target.distance_pct / 100), rules.price_increment
            )
        )
        if await accounts.accounting_model(conn, entry.account_id) == accounts.LEGACY_MODEL:
            if position.stop_price is None:
                raise NotExecutableError(f"the position in {instrument} has no stop price")
            return ProtectionPlan(position.stop_price, take_profit)
        # Rounded again at the tick now in force, from the exact price: a venue that changed
        # its tick since the fill would refuse the old one.
        raw, tick = position.stop_price_raw, rules.price_increment
        if raw is None:
            raise NotExecutableError(f"the position in {instrument} has no exact stop price")
        if floor_to(held - offered, rules.size_increment) <= 0:
            if offered > 0:
                return None
            return Unplaceable(
                BELOW_STEP_KEY,
                f"{instrument}: what is held is too small for a stop",
                f"below_size_step: {held} is held and the venue sells in steps of "
                f"{rules.size_increment}. The position has no stop",
            )
        stop = protective_stop(position.entry_price, raw, tick).price
        if stop is None:
            return Unplaceable(
                UNREPRESENTABLE_KEY,
                f"{instrument}: the approved stop cannot be placed",
                f"stop_unrepresentable: the approved stop is {raw} for an entry at "
                f"{position.entry_price}, and at a tick of {tick} the next price up is not below "
                f"the entry. No other price is used; {held - offered} of the {held} held has no "
                "stop",
            )
        return ProtectionPlan(stop, take_profit, raw, tick, rules.size_increment)

    async def _raise_unplaceable(self, instrument: str, found: Unplaceable) -> None:
        """Once while the alert is open: the next pass can place nothing either."""
        async with self.engine.connect() as conn:
            if await _open_alert(conn, self._key(found.key, instrument)):
                return
        await self._raise_protection_failed(found.key, instrument, found.subject, found.detail)

    def _key(self, pattern: str, instrument: str) -> str:
        return _key_for(pattern, self.adapter.account_id, self.adapter.name, instrument)

    async def _venue_agrees(self, instrument: str, held: Decimal) -> None:
        """Fail closed unless the venue's working sells and holdings in ``instrument`` are
        exactly ours: no order we do not know, none we think working that it does not
        work, and the same quantities. Otherwise a new stop could duplicate one, so nothing
        is placed and ``protection_failed`` is raised."""
        try:
            working = await self.adapter.open_orders()
            venue_held = (await self.adapter.holdings()).get(instrument, Decimal(0))
        except (OSError, DBAPIError, OrderOutcomeUnknownError, OrderRefusedError) as exc:
            problem: str | None = f"the venue could not be read ({type(exc).__name__})"
        else:
            problem = await self._disagreement(instrument, held, working, venue_held)
        if problem is None:
            return
        await self._raise_protection_failed(
            UNVERIFIED_KEY,
            instrument,
            f"{instrument}: whether a stop is active cannot be confirmed",
            problem,
        )
        raise NotExecutableError(f"{instrument} is not protected: {problem}")

    async def _disagreement(
        self,
        instrument: str,
        held: Decimal,
        working: list[VenueOrder],
        venue_held: Decimal,
    ) -> str | None:
        async with self.engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT client_order_id, instrument, side, state, quantity, filled_quantity, "
                    "submit_attempts FROM orders WHERE account_id = :a "
                    "AND (client_order_id = ANY(:ids) OR (instrument = :i AND side = 'sell' "
                    "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired')))"
                ),
                {
                    "ids": [v.client_order_id for v in working],
                    "i": instrument,
                    "a": self.adapter.account_id,
                },
            )
            local = {r.client_order_id: r for r in rows}
        at_venue = {v.client_order_id: v for v in working}
        for cid in at_venue:
            if cid not in local:
                return f"the venue works an order we never recorded ({cid})"
        for cid, row in local.items():
            if row.instrument != instrument or row.side != "sell":
                continue
            state = OrderState(row.state)
            if state.terminal:
                if cid in at_venue:
                    return f"sell {cid} is {state.value} here but still working at the venue"
                continue
            if state in (OrderState.PENDING_SUBMIT, OrderState.UNKNOWN):
                # Ours and in flight: already counted as offered, so a new stop never
                # duplicates it, and its sync settles what the venue has.
                continue
            venue = at_venue.get(cid)
            if venue is None:
                return f"sell {cid} is {state.value} here but not working at the venue"
            ours = row.quantity - row.filled_quantity
            if venue.quantity - venue.filled_quantity != ours:
                return f"sell {cid} has {ours} left here but not at the venue"
        if venue_held != held:
            return f"our fills hold {held}; the venue holds {venue_held}"
        return None

    async def _venue_holds(self, instrument: str, held: Decimal) -> None:
        """An exit during a halt sells only confirmed holdings: the venue must agree."""
        try:
            venue_held = (await self.adapter.holdings()).get(instrument, Decimal(0))
        except (OSError, DBAPIError, OrderOutcomeUnknownError, OrderRefusedError) as exc:
            raise NotExecutableError(
                f"the venue's holdings could not be read ({type(exc).__name__})"
            ) from exc
        if venue_held != held:
            raise NotExecutableError(
                f"our fills hold {held} {instrument}; the venue holds {venue_held}"
            )

    async def _send_protection(self, order: StoredOrder) -> StoredOrder:
        """Send one protective order and, for a stop that was sent, confirm it."""
        order = await self._send(order)
        if order.purpose != "stop" or order.local.submit_attempts == 0:
            return order  # a take profit, or withdrawn unsent by a halt
        return await self._confirm_stop(order)

    async def _confirm_stop(self, order: StoredOrder) -> StoredOrder:
        """A stop counts as active only when the venue acknowledged the send and a separate
        lookup shows it working (or already trading). A send with an unknown outcome is
        reconciled once, lookup first. Anything else raises ``protection_failed`` at once."""
        cid = order.client_order_id
        instrument = order.request.instrument
        try:
            if order.state is OrderState.UNKNOWN:
                # Reconcile at once, lookup first (§4): a send the venue never saw is sent
                # again, one it did see is adopted. Never a blind re-send.
                order = await self.sync(cid)
            problem = await self._stop_problem(order)
        except (
            OSError,
            DBAPIError,
            OrderOutcomeUnknownError,
            OrderRefusedError,
            ReconciliationMismatchError,
            ConcurrentOrderUpdateError,
            TradingHaltedError,
        ) as exc:
            problem = f"stop {cid} could not be confirmed ({type(exc).__name__})"
        if problem is None:
            async with self.engine.begin() as conn:
                await audit(
                    conn,
                    actor=ACTOR,
                    action="execution.protection_confirmed",
                    payload={
                        "order_id": order.id,
                        "client_order_id": cid,
                        "instrument": instrument,
                        "quantity": str(order.request.quantity),
                        "stop_price": str(order.request.stop_price),
                    },
                )
            return order
        key = REJECTED_KEY if order.state is OrderState.REJECTED else UNVERIFIED_KEY
        await self._raise_protection_failed(
            key, instrument, f"{instrument}: a protective stop is not active", problem, order
        )
        return order

    async def _stop_problem(self, order: StoredOrder) -> str | None:
        """Why a sent stop is not confirmed active, or None: the venue acknowledged it, and
        a separate lookup shows it working or already trading."""
        cid = order.client_order_id
        if order.state is OrderState.REJECTED:
            return f"the venue refused stop {cid}: {order.local.reason or 'no reason given'}"
        if order.state not in (*_ACKNOWLEDGED, OrderState.FILLED):
            return f"stop {cid} is {order.state.value}: the venue has not acknowledged it"
        venue = await self.adapter.lookup(cid)
        if venue is None or venue.status not in ("open", "filled"):
            return f"stop {cid} is {'missing' if venue is None else venue.status} at the venue"
        return None

    async def _raise_protection_failed(
        self,
        key: str,
        instrument: str,
        subject: str,
        detail: str,
        order: StoredOrder | None = None,
    ) -> None:
        now = self.now()
        async with self.engine.begin() as conn:
            principal = await system_principal(conn)
            await alerts.raise_alert(
                conn,
                principal,
                kind="protection_failed",
                subject=accounts.about(self.adapter.account_id, subject)[: alerts.MAX_SUBJECT],
                detail=detail[: alerts.MAX_DETAIL],
                dedupe_key=self._key(key, instrument)[: alerts.MAX_KEY],
                now=now,
            )
            await audit(
                conn,
                actor=ACTOR,
                action="execution.protection_failed",
                payload={
                    "instrument": instrument,
                    "order_id": None if order is None else order.id,
                    "client_order_id": None if order is None else order.client_order_id,
                    "detail": detail[: alerts.MAX_DETAIL],
                },
            )
        log.error("protection_failed", instrument=instrument, detail=detail)

    async def _record_protection(
        self,
        entry: StoredOrder,
        *,
        plan: ProtectionPlan,
        now: datetime,
    ) -> list[StoredOrder]:
        """Record a stop for what is held and not offered, measured under the sell lock so
        no other sell lands in between. The stop's id is derived from the entry and how
        many stops it already has: two workers derive the same id, and one row is written.
        The take profit goes only with an entry's first stop, for the whole position."""
        instrument = entry.request.instrument
        recorded = []
        async with self.engine.begin() as conn:
            # The sell guard takes this lock for every new sell of the account. Taken first,
            # coverage is measured and the stop written with no other sell in between.
            await accounts.lock(conn, "orders_sell", entry.account_id)
            held, offered = await _coverage(conn, entry.account_id, instrument)
            quantity = held - offered
            if plan.size_step is not None:  # down, so never above what is free; the rest is dust
                quantity = floor_to(quantity, plan.size_step)
            if quantity <= 0:
                return []  # covered meanwhile, or less than the venue can sell
            generation = (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM orders WHERE parent_order_id = :p "
                        "AND purpose = 'stop'"
                    ),
                    {"p": entry.id},
                )
            ).scalar_one()
            key = entry.client_order_id
            if generation:
                key = f"{key}#{generation}"
            stop_id = client_order_id(entry.account_id, "stop", key)
            legs: list[tuple[str, str, Decimal | None, Decimal | None, str | None]] = [
                ("stop", stop_id, None, plan.stop_price, None)
            ]
            if plan.take_profit is not None and generation == 0 and quantity == held:
                legs.append(
                    (
                        "take_profit",
                        client_order_id(entry.account_id, "take_profit", entry.client_order_id),
                        plan.take_profit,
                        None,
                        stop_id,
                    )
                )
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
                            "i": instrument,
                            "t": "stop" if purpose == "stop" else "limit",
                            "q": quantity,
                            "l": limit,
                            "sp": stop,
                            "raw": None if stop is None else plan.raw,
                            "tick": None if stop is None else plan.tick,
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
                        "reason": "initial" if generation == 0 else "replacement",
                        "instrument": instrument,
                        "quantity": str(quantity),
                        "stop_price": None if stop is None else str(stop),
                        "stop_price_source": None if stop is None else "approved_instruction",
                        "limit_price": None if limit is None else str(limit),
                    }
                    | (
                        {}
                        if stop is None or plan.raw is None
                        else {"stop_price_raw": str(plan.raw), "stop_tick": str(plan.tick)}
                    ),
                )
                recorded.append(order)
        return recorded

    async def _clear_protection(self, account_id: str, instrument: str) -> None:
        """Cancel the account's every working stop and take profit in ``instrument``, take
        profits first, and record what they filled. Fails closed if one cannot be confirmed
        cancelled: an exit must not sell what a stop may still sell."""
        async with self.engine.connect() as conn:
            working = [
                _stored(r)
                for r in await conn.execute(
                    text(_WORKING_PROTECTION), {"i": instrument, "a": account_id}
                )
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

    async def sync(self, client_order_id: str, *, resend_buys: bool = True) -> StoredOrder:
        """Reconcile one order with the venue. Never sends again without a lookup first.
        Without ``resend_buys``, a buy the venue does not have is left as it is."""
        require_paper(self.adapter, self.mode)
        async with self.engine.connect() as conn:
            order = await get_order(conn, client_order_id)
        if order is None:
            raise LookupError(f"order {client_order_id} not found")
        self._require_own(order.account_id)
        local = order.local
        if local.state is OrderState.PENDING_SUBMIT and local.submit_attempts == 0:
            return await self._send(order)  # recorded, never sent

        # Fills first, then the order: the snapshot is then at least as new as the fills.
        reported = await self.adapter.fills(client_order_id)
        venue = await self.adapter.lookup(client_order_id)
        if venue is None:
            # Raises a mismatch for an order the venue had accepted.
            retry = not_at_venue(local)
            if (
                retry.state.terminal
                and order.request.side == "buy"
                and await self._entries_paused(order)
                and (placed := await self._placed_since(order)) is not None
            ):
                return placed
            if (
                retry.state is OrderState.PENDING_SUBMIT
                and order.request.side == "buy"
                and not resend_buys
            ):
                return order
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
                await self._gapped(conn, order, fill)
                await conn.execute(
                    text(
                        "INSERT INTO fills (order_id, account_id, venue_fill_id, quantity, price, "
                        "fee, fee_currency, liquidity, filled_at) VALUES (:o, (SELECT "
                        "account_id FROM orders WHERE id = :o), :id, :q, :p, :fee, "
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
        # Before the trading gate: a paused buy is closed even during a halt, and must never
        # stop the pass that places stops (plan M3).
        if order.request.side == "buy" and await self._entries_paused(order):
            return await self._close_paused(order)
        action = action_of(order.purpose, order.request.side)
        try:
            gate = await ensure_trading_allowed(self.engine, action)
            if gate.halt is not None and action == "reduce" and await self._model_made(order):
                raise TradingHaltedError(f"{gate.halt}; an exit a model contributed to waits")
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
            paused = (
                order.request.side == "buy"
                and await accounts.entries_closed(conn, order.version_id) is not None
            )
            if not paused:
                order = await _save(
                    conn, order, begin_submit(order.local), event="sending", at=self.now()
                )
        if paused:
            return await self._close_paused(order)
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

    async def _entries_paused(self, order: StoredOrder) -> bool:
        async with self.engine.begin() as conn:
            return await accounts.entries_closed(conn, order.version_id) is not None

    async def _placed_since(self, order: StoredOrder) -> StoredOrder | None:
        """Look a sent buy up once more after its account was seen paused: another pass may
        have placed it after the last lookup and before the pause. The pause is committed, so
        the venue takes no new buy of the account and what this finds is final."""
        reported = await self.adapter.fills(order.client_order_id)
        venue = await self.adapter.lookup(order.client_order_id)
        return None if venue is None else await self._adopt(order, venue, reported)

    async def _close_paused(self, order: StoredOrder) -> StoredOrder:
        """End a buy that may not be sent, its account's entries having been seen closed."""
        unsent = order.local.submit_attempts == 0
        if not unsent and (placed := await self._placed_since(order)) is not None:
            return placed
        async with self.engine.begin() as conn:
            return await _save(
                conn,
                order,
                cancel_unsent(order.local, ENTRIES_PAUSED) if unsent else never_placed(order.local),
                event="withdrawn" if unsent else ENTRIES_PAUSED,
                at=self.now(),
            )

    async def _model_made(self, order: StoredOrder) -> bool:
        if order.decision_id is None:
            return False
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT * FROM trade_decisions WHERE id = :d"), {"d": order.decision_id}
                )
            ).one()
        return _intent(row).ai_contribution is not None

    async def _gapped(self, conn: AsyncConnection, order: StoredOrder, fill: VenueFill) -> None:
        """A stop that filled below its stop price by more than its modelled spread and
        slippage: the market gapped through it. Raised once, as its fill is recorded."""
        stop = order.request.stop_price
        if order.purpose != "stop" or stop is None:
            return
        expected = stop * (1 - order.costs.adverse)
        rules = await instrument_rules(conn, order.request.instrument, fill.filled_at)
        if rules is not None:
            expected = floor_to(expected, rules.price_increment)
        if fill.price >= expected:
            return
        await alerts.raise_alert(
            conn,
            await system_principal(conn),
            kind="stop_gapped",
            subject=accounts.about(
                order.account_id,
                f"{order.request.instrument}: a stop filled below its stop price",
            )[: alerts.MAX_SUBJECT],
            detail=(
                f"stop {order.client_order_id} at {stop} filled {fill.quantity} at "
                f"{fill.price}; with modelled costs it would fill at {expected}"
            )[: alerts.MAX_DETAIL],
            dedupe_key=accounts.scoped(order.account_id, f"stop_gap:{order.client_order_id}")[
                : alerts.MAX_KEY
            ],
            now=self.now(),
        )


async def _require_entries(conn: AsyncConnection, version_id: int) -> None:
    closed = await accounts.entries_closed(conn, version_id)
    if closed is not None:
        raise NotExecutableError(closed)


async def _coverage(
    conn: AsyncConnection, account_id: str, instrument: str
) -> tuple[Decimal, Decimal]:
    """What the account's fills hold in ``instrument``, and what its working sells already
    offer of it: the guard on sells never lets the second exceed the first."""
    held = (await conn.execute(text(_HELD), {"i": instrument, "a": account_id})).scalar_one()
    offered = (await conn.execute(text(_OFFERED), {"i": instrument, "a": account_id})).scalar_one()
    return Decimal(held), Decimal(offered)


async def _open_alert(conn: AsyncConnection, dedupe_key: str) -> bool:
    found = await conn.execute(
        text("SELECT 1 FROM alerts WHERE dedupe_key = :k AND acknowledged_at IS NULL"),
        {"k": dedupe_key},
    )
    return found.first() is not None


ProtectionStatus = Literal["protected", "pending", "unprotected", "unverified", "legacy_managed"]
# Open alerts that mean our own records may be wrong: no position is reported protected
# while one of its account's is open (ADR 0010 §10a, D-A8).
DOUBT_KINDS: Final = frozenset(
    {"order_mismatch", "unknown_venue_order", "holdings_mismatch", "reconciliation_failed"}
)


@dataclass(frozen=True)
class Protection:
    """How far a confirmed position is protected, as the venue last told us."""

    account_id: str
    instrument: str
    held: Decimal  # bought less sold, from the venue's fills
    covered: Decimal  # by stops the venue has acknowledged and still works
    pending: Decimal  # by stops recorded or sent but not yet acknowledged
    status: ProtectionStatus
    confirmed_at: datetime | None  # the venue's newest report on a covering stop
    doubt: str | None  # an open alert that casts doubt on these figures


def protection_status(
    held: Decimal, covered: Decimal, pending: Decimal, doubt: str | None, *, legacy: bool
) -> ProtectionStatus:
    """A position of the legacy account is ``legacy_managed`` whatever its stops: protective
    halt does not cover it (D-A10). For any other, ``protected`` only when acknowledged stops
    cover all of it and nothing casts doubt on our records. Never claimed from a stop the
    venue has not acknowledged."""
    if legacy:
        return "legacy_managed"
    if doubt is not None:
        return "unverified"
    if covered >= held:
        return "protected"
    if covered + pending >= held:
        return "pending"
    return "unprotected"


async def protection_report(conn: AsyncConnection, venue: str) -> list[Protection]:
    """Every instrument our fills on ``venue`` hold for each account, with its protection."""
    held_rows = await conn.execute(
        text(
            "SELECT o.account_id, o.instrument, sum(CASE WHEN o.side = 'buy' THEN f.quantity "
            "ELSE -f.quantity END) AS held FROM fills f JOIN orders o ON o.id = f.order_id "
            "WHERE o.venue = :v GROUP BY o.account_id, o.instrument "
            "HAVING sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity END) > 0 "
            "ORDER BY o.instrument, o.account_id"
        ),
        {"v": venue},
    )
    held = {(r.account_id, r.instrument): Decimal(r.held) for r in held_rows}
    stops = await conn.execute(
        text(
            "SELECT account_id, instrument, state, quantity - filled_quantity AS left, "
            "venue_updated_at FROM orders WHERE venue = :v AND purpose = 'stop' "
            "AND state NOT IN ('filled', 'cancelled', 'rejected', 'expired')"
        ),
        {"v": venue},
    )
    covered: dict[tuple[str, str], Decimal] = {}
    pending: dict[tuple[str, str], Decimal] = {}
    confirmed: dict[tuple[str, str], datetime] = {}
    for s in stops:
        key = (s.account_id, s.instrument)
        if OrderState(s.state) in _ACKNOWLEDGED:
            covered[key] = covered.get(key, Decimal(0)) + s.left
            if s.venue_updated_at is not None:
                confirmed[key] = max(confirmed.get(key, s.venue_updated_at), s.venue_updated_at)
        else:
            pending[key] = pending.get(key, Decimal(0)) + s.left
    open_alerts = await conn.execute(
        text(
            "SELECT kind, dedupe_key, subject FROM alerts WHERE acknowledged_at IS NULL "
            "AND (kind = ANY(:doubt) OR kind = 'protection_failed') ORDER BY id"
        ),
        {"doubt": sorted(DOUBT_KINDS)},
    )
    failed: dict[tuple[str, str], str] = {}
    general: dict[str, str] = {}
    for a in open_alerts:
        if a.kind in DOUBT_KINDS:
            general.setdefault(accounts.of_key(a.dedupe_key), f"{a.kind}: {a.subject}")
            continue
        for position in held:
            account_id, instrument = position
            keys = (
                _key_for(REJECTED_KEY, account_id, venue, instrument),
                _key_for(UNVERIFIED_KEY, account_id, venue, instrument),
                _key_for(UNREPRESENTABLE_KEY, account_id, venue, instrument),
                _key_for(BELOW_STEP_KEY, account_id, venue, instrument),
            )
            if a.dedupe_key in keys:
                failed.setdefault(position, f"protection_failed: {a.subject}")
    report = []
    for key, quantity in held.items():
        account_id, instrument = key
        doubt = general.get(account_id) or failed.get(key)
        c, p = covered.get(key, Decimal(0)), pending.get(key, Decimal(0))
        report.append(
            Protection(
                account_id=account_id,
                instrument=instrument,
                held=quantity,
                covered=c,
                pending=p,
                status=protection_status(
                    quantity, c, p, doubt, legacy=account_id == accounts.LEGACY
                ),
                confirmed_at=confirmed.get(key),
                doubt=doubt,
            )
        )
    return report


def _key_for(pattern: str, account_id: str, venue: str, instrument: str) -> str:
    return accounts.scoped(account_id, pattern.format(venue=venue, instrument=instrument))
