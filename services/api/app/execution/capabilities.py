"""What a venue can do, as declared, versioned data (protective-halt design §2.1).

Capabilities choose the *method*; observed truth decides whether to write. So a declaration
has to be true, and whatever is not known takes the conservative value. Two values describe
only how the paper venue has worked since M7, and are refused on any other profile than
``legacy_paper``: they are not something a new account may rely on.

``record_capabilities`` stores a declaration once per venue, profile and version. A stored
version never changes: different content needs a new version. Nothing in the running worker
records or reads one yet (plan PH-1).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Final

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.execution.paper import VENUE, PaperRefusal

LEGACY_PROFILE: Final = "legacy_paper"


class SellReservation(StrEnum):
    INDEPENDENT = "independent"
    SHARED = "shared"  # legacy_paper only: a stop and its take profit reserve once


class NativeOco(StrEnum):
    NONE = "none"
    ATOMIC_PAIR = "atomic_pair"
    ATTACHED_TO_STOP = "attached_to_stop"  # legacy_paper only: joined to a working stop


class OcoOnPartialFill(StrEnum):
    CANCELS_OTHER = "cancels_other"
    REDUCES_OTHER = "reduces_other"
    UNKNOWN = "unknown"


class AmendMode(StrEnum):
    NONE = "none"
    QUANTITY = "quantity"
    PRICE_AND_QUANTITY = "price_and_quantity"


class BreachedStop(StrEnum):
    REJECT = "reject"
    TRIGGER_IMMEDIATELY = "trigger_immediately"
    UNKNOWN = "unknown"


class CidDedupe(StrEnum):
    PERMANENT = "permanent"
    OPEN_ORDERS_ONLY = "open_orders_only"
    NONE = "none"
    UNKNOWN = "unknown"


class RejectCategory(StrEnum):
    """Why a venue refused (design §8.2). ``UNKNOWN`` is never retried automatically."""

    TRANSIENT = "transient"
    INVALID_ORDER = "invalid_order"
    BELOW_MINIMUM = "below_minimum"
    PRICE_BREACHED = "price_breached"
    INSUFFICIENT_BALANCE = "insufficient_balance"
    PERMISSION = "permission"
    UNKNOWN = "unknown"


class ClockSkewError(ValueError):
    """No valid clock-skew limit: the adapter must not start (design §2.4)."""


class CapabilityVersionConflictError(Exception):
    """This version is already recorded with other content."""


RejectCategories = Annotated[
    Mapping[str, RejectCategory],
    AfterValidator(lambda m: MappingProxyType(dict(m))),
    PlainSerializer(dict, return_type=dict[str, RejectCategory]),
]


class Capabilities(BaseModel):
    """One version of one venue profile. What has no safe default must be given."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    venue: str = Field(min_length=1, max_length=20)
    profile: str = Field(min_length=1, max_length=40)
    version: int = Field(ge=1)
    reject_categories: RejectCategories
    clock_skew_max: timedelta = Field(ge=timedelta(0))
    sell_reservation: SellReservation = SellReservation.INDEPENDENT
    native_oco: NativeOco = NativeOco.NONE
    oco_on_partial_fill: OcoOnPartialFill = OcoOnPartialFill.UNKNOWN
    amend: AmendMode = AmendMode.NONE
    breached_stop: BreachedStop = BreachedStop.UNKNOWN
    cid_dedupe: CidDedupe = CidDedupe.UNKNOWN
    lookup_settle: timedelta | None = Field(default=None, ge=timedelta(0))
    """After this long "not found" is reliable. ``None``: never known to be."""
    transfers_readable: bool = False
    consistent_snapshot: bool = False
    """All account reads can be made on one snapshot of the venue (A15)."""

    @model_validator(mode="after")
    def _legacy_values_stay_legacy(self) -> Capabilities:
        if self.profile != LEGACY_PROFILE and (
            self.sell_reservation is SellReservation.SHARED
            or self.native_oco is NativeOco.ATTACHED_TO_STOP
        ):
            raise ValueError(f"shared and attached_to_stop belong to {LEGACY_PROFILE} only")
        return self

    def classify(self, code: str | None) -> RejectCategory:
        """The category of a refusal. One without a mapping is unknown."""
        if code is None:
            return RejectCategory.UNKNOWN
        return self.reject_categories.get(code, RejectCategory.UNKNOWN)


def check_clock_skew(value: timedelta | None, *, lower: timedelta, upper: timedelta) -> timedelta:
    """``value`` if an adapter may start with it; there is no default to fall back on."""
    if value is None:
        raise ClockSkewError("clock_skew_max is not set; the adapter cannot start")
    if not lower <= value <= upper:
        raise ClockSkewError(f"clock_skew_max {value} is outside {lower} to {upper}")
    return value


def paper_capabilities(
    clock_skew_max: timedelta | None, profile: str = LEGACY_PROFILE
) -> Capabilities:
    """What the paper venue does under ``profile``. It runs on the platform's own clock, so
    the only skew it accepts is zero."""
    zero = timedelta(0)
    check_clock_skew(clock_skew_max, lower=zero, upper=zero)
    return PAPER_PROFILES[profile]


def _legacy_paper() -> Capabilities:
    zero = timedelta(0)
    return Capabilities(
        venue=VENUE,
        profile=LEGACY_PROFILE,
        version=2,  # 2: refuses new buys while the account's entries are paused (PH-2A)
        # None of its refusals is one that trying again could satisfy.
        reject_categories={
            PaperRefusal.CLIENT_ORDER_ID_REUSED: RejectCategory.UNKNOWN,
            PaperRefusal.UNKNOWN_INSTRUMENT: RejectCategory.UNKNOWN,
            PaperRefusal.EXPIRES_BEFORE_TRADING: RejectCategory.UNKNOWN,
            PaperRefusal.NO_SUCH_ORDER: RejectCategory.UNKNOWN,
            PaperRefusal.PAIR_NOT_POSSIBLE: RejectCategory.UNKNOWN,
            PaperRefusal.ENTRIES_PAUSED: RejectCategory.UNKNOWN,
        },
        clock_skew_max=zero,
        sell_reservation=SellReservation.SHARED,
        native_oco=NativeOco.ATTACHED_TO_STOP,
        oco_on_partial_fill=OcoOnPartialFill.CANCELS_OTHER,
        amend=AmendMode.NONE,
        # Neither refused nor triggered on arrival: such a stop rests until a later bar trades
        # down to it. No declared value says that, so it takes the conservative one.
        breached_stop=BreachedStop.UNKNOWN,
        cid_dedupe=CidDedupe.PERMANENT,
        lookup_settle=zero,
        transfers_readable=False,
        consistent_snapshot=True,
    )


def _independent(profile: str, oco: NativeOco, on_partial: OcoOnPartialFill) -> Capabilities:
    """What ``conservative`` and ``atomic_oco`` share (design §11)."""
    return Capabilities(
        venue=VENUE,
        profile=profile,
        version=1,
        # Anything not known to be satisfiable by trying again stays unknown.
        reject_categories=dict.fromkeys(map(str, PaperRefusal), RejectCategory.UNKNOWN)
        | {
            str(PaperRefusal.INSUFFICIENT_BALANCE): RejectCategory.INSUFFICIENT_BALANCE,
            str(PaperRefusal.PRICE_BREACHED): RejectCategory.PRICE_BREACHED,
            str(PaperRefusal.TAKE_PROFIT_REFUSED): RejectCategory.INVALID_ORDER,
            str(PaperRefusal.UNPRICED_BUY): RejectCategory.INVALID_ORDER,
        },
        clock_skew_max=timedelta(0),
        sell_reservation=SellReservation.INDEPENDENT,
        native_oco=oco,
        oco_on_partial_fill=on_partial,
        amend=AmendMode.NONE,
        breached_stop=BreachedStop.REJECT,
        cid_dedupe=CidDedupe.PERMANENT,
        lookup_settle=timedelta(0),
        transfers_readable=False,
        consistent_snapshot=True,
    )


LEGACY_PAPER: Final = _legacy_paper()
# The default for new paper trading.
CONSERVATIVE: Final = _independent("conservative", NativeOco.NONE, OcoOnPartialFill.UNKNOWN)
# Research only, chosen explicitly for a version. It represents no particular exchange, and
# is no evidence about the one live trading will use.
ATOMIC_OCO: Final = _independent(
    "atomic_oco", NativeOco.ATOMIC_PAIR, OcoOnPartialFill.CANCELS_OTHER
)
PAPER_PROFILES: Final = MappingProxyType(
    {c.profile: c for c in (LEGACY_PAPER, CONSERVATIVE, ATOMIC_OCO)}
)


async def record_capabilities(conn: AsyncConnection, capabilities: Capabilities) -> int:
    """Store the declaration, once, and return its id."""
    key = {
        "v": capabilities.venue,
        "p": capabilities.profile,
        "n": capabilities.version,
    }
    body = capabilities.model_dump(mode="json", exclude={"venue", "profile", "version"})
    await conn.execute(
        text(
            "INSERT INTO venue_capabilities (venue, profile, version, capabilities) "
            "VALUES (:v, :p, :n, CAST(:c AS jsonb)) "
            "ON CONFLICT (venue, profile, version) DO NOTHING"
        ),
        key | {"c": json.dumps(body, sort_keys=True)},
    )
    row = (
        await conn.execute(
            text(
                "SELECT id, capabilities FROM venue_capabilities "
                "WHERE venue = :v AND profile = :p AND version = :n"
            ),
            key,
        )
    ).one()
    if row.capabilities != body:
        raise CapabilityVersionConflictError(
            f"{capabilities.venue}/{capabilities.profile} version {capabilities.version} is "
            "recorded with other content; a change needs a new version"
        )
    return int(row.id)
