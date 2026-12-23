"""Paper execution reports (ADR 0010 §14, slice F): orders, fills and PnL per strategy
version. Read only, owner only. Every response carries its basis, ``simulated (paper)``,
so no client can show these figures without the label. Nothing here places, changes or
cancels an order: only the execution worker does (§13).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.deps import OwnerPrincipal, get_engine
from app.execution.accounting import BASIS, pnl_by_version
from app.execution.executor import StoredOrder, list_fills, list_orders, protection_report
from app.execution.paper import VENUE

router = APIRouter(prefix="/execution", tags=["execution"])
Engine = Annotated[AsyncEngine, Depends(get_engine)]
Limit = Annotated[int, Query(ge=1, le=500)]
DEFAULT_LIMIT: Final = 100


class OrderOut(BaseModel):
    id: int
    account_id: str
    venue_profile: str
    client_order_id: str
    purpose: str
    version_id: int
    decision_id: int | None
    risk_check_id: int | None
    parent_order_id: int | None
    instrument: str
    side: str
    order_type: str
    quantity: Decimal
    filled_quantity: Decimal
    limit_price: Decimal | None
    stop_price: Decimal | None
    state: str
    reason: str | None
    created_at: datetime
    updated_at: datetime


class OrdersOut(BaseModel):
    basis: str = BASIS
    orders: list[OrderOut]


class FillOut(BaseModel):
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
    label: str | None  # "pre-pause commitment": a buy's fill booked after the pause


class FillsOut(BaseModel):
    basis: str = BASIS
    fills: list[FillOut]


class ProtectionOut(BaseModel):
    account_id: str
    instrument: str
    held: Decimal
    covered: Decimal
    pending: Decimal
    status: str
    confirmed_at: datetime | None
    doubt: str | None


class ProtectionsOut(BaseModel):
    basis: str = BASIS
    positions: list[ProtectionOut]


class PnlRowOut(BaseModel):
    account_id: str
    accounting_model: str
    venue_profile: str
    version_id: int
    instrument: str
    bought: Decimal
    sold: Decimal
    open_quantity: Decimal
    average_cost: Decimal | None
    fees: Decimal
    realised: Decimal
    unrealised: Decimal | None  # None: an open quantity without a mark
    net: Decimal | None


class PnlOut(BaseModel):
    basis: str = BASIS
    rows: list[PnlRowOut]


def _order_out(o: StoredOrder) -> OrderOut:
    r = o.request
    return OrderOut(
        id=o.id,
        account_id=o.account_id,
        venue_profile=o.venue_profile,
        client_order_id=o.client_order_id,
        purpose=o.purpose,
        version_id=o.version_id,
        decision_id=o.decision_id,
        risk_check_id=o.risk_check_id,
        parent_order_id=o.parent_order_id,
        instrument=r.instrument,
        side=r.side,
        order_type=r.order_type,
        quantity=r.quantity,
        filled_quantity=o.local.filled_quantity,
        limit_price=r.limit_price,
        stop_price=r.stop_price,
        state=o.state.value,
        reason=o.local.reason,
        created_at=o.created_at,
        updated_at=o.updated_at,
    )


@router.get("/orders", response_model=OrdersOut)
async def orders(_: OwnerPrincipal, engine: Engine, limit: Limit = DEFAULT_LIMIT) -> Any:
    """The newest paper orders, newest first: entries, exits and their protection."""
    async with engine.connect() as conn:
        found = await list_orders(conn, limit)
    return OrdersOut(orders=[_order_out(o) for o in found])


@router.get("/fills", response_model=FillsOut)
async def fills(_: OwnerPrincipal, engine: Engine, limit: Limit = DEFAULT_LIMIT) -> Any:
    """The newest simulated fills, newest first, with the fees charged."""
    async with engine.connect() as conn:
        found = await list_fills(conn, limit)
    return FillsOut(fills=[FillOut(**f.__dict__) for f in found])


@router.get("/protection", response_model=ProtectionsOut)
async def protection(_: OwnerPrincipal, engine: Engine) -> Any:
    """Each held instrument's protection (ADR 0010 §10a). A position of the legacy account is
    always ``legacy_managed``: protective halt does not cover it (D-A10); what its stops
    cover, and any doubt, are shown beside it. For any other account, ``protected`` only when
    stops the venue has acknowledged cover all of it and no open alert casts doubt on our
    records; otherwise ``pending``, ``unprotected`` or ``unverified``, never a guess."""
    async with engine.connect() as conn:
        found = await protection_report(conn, VENUE)
    return ProtectionsOut(positions=[ProtectionOut(**p.__dict__) for p in found])


@router.get("/pnl", response_model=PnlOut)
async def pnl(_: OwnerPrincipal, engine: Engine) -> Any:
    """Average-cost PnL per strategy version and instrument, from every fill, marked at
    the newest account snapshot."""
    async with engine.connect() as conn:
        rows = await pnl_by_version(conn)
    return PnlOut(
        rows=[
            PnlRowOut(**{k: v for k, v in p.__dict__.items() if k != "basis"}, net=p.net)
            for p in rows
        ]
    )
