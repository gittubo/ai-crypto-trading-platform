"""The protective stop price of a position (design §6, PH-3). Pure: no I/O.

A sell stop triggers when the price falls to it, so a higher one is more protective. It is
rounded **up** to the venue's tick: the realised distance from the entry never exceeds the
approved one. When that reaches the entry itself, the approved distance cannot be expressed
at this tick. Then there is no stop price: none is ever invented.

``protective_halt`` accounts only. The legacy account keeps its rounding down (A18).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, localcontext
from typing import Final

from app.execution.fill_model import ceil_to

# Far more digits than any product here has. A result that did not fit would raise, never
# round: a raw price rounded down could put the stop below the approved distance.
_EXACT: Final = Context(prec=400, traps=[Inexact, InvalidOperation])


@dataclass(frozen=True, slots=True)
class StopPrice:
    raw: Decimal
    """The entry less the approved distance, exactly."""
    price: Decimal | None
    """The stop to place; None if the approved distance cannot be represented."""


def raw_stop(entry: Decimal, distance_pct: Decimal) -> Decimal:
    if not entry > 0 or not 0 < distance_pct < 100:
        raise ValueError(f"no stop is {distance_pct}% below an entry at {entry}")
    with localcontext(_EXACT):
        return entry - entry * distance_pct.scaleb(-2)


def protective_stop(entry: Decimal, raw: Decimal, tick: Decimal) -> StopPrice:
    """The stop price for a position bought at ``entry`` on average."""
    if not 0 < raw < entry or not tick > 0:
        raise ValueError(f"no stop at {raw} for an entry at {entry} and a tick of {tick}")
    with localcontext(_EXACT):
        price = ceil_to(raw, tick)
    return StopPrice(raw, price if price < entry else None)


def raise_to_minimum(
    price: Decimal, *, tick: Decimal, min_price: Decimal, last_price: Decimal | None
) -> Decimal | None:
    """``price`` moved up by whole ticks to a venue's minimum price, the only adjustment ever
    made to a stop. None if the stop would then be at or above the last known market price,
    or that price is not known. Never lower than ``price``. No venue here has such a filter
    yet, so nothing calls this until one is on-boarded or its refusals are handled (PH-8)."""
    if price >= min_price:
        return price
    with localcontext(_EXACT):
        raised = price + ceil_to(min_price - price, tick)
    return raised if last_price is not None and raised < last_price else None
