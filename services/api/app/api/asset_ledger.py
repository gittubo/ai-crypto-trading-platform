"""The owner's view of an account's asset ledger, and the actions on it (plan PH-4).

Owner only. Every action re-authenticates with the owner's password and a fresh TOTP code, and
the ledger's record of it names that re-authentication: one is good for one action. Nothing
here places, changes or cancels an order, and no route changes or removes an entry.

The legacy account has no asset ledger: every route answers 404 for it.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
)
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.risk import Keys, reauthenticate
from app.auth.deps import CurrentPrincipal, get_engine, utcnow
from app.auth.service import Principal, audit
from app.core import accounts
from app.core.logging import get_logger
from app.execution import asset_ledger
from app.execution.ledger_identity import EXACT
from app.execution.paper_reads import PAPER_SKEW, PaperReads
from app.execution.venue_reads import (
    BalanceNotReportedError,
    InconsistentVenueError,
    VenueReads,
)
from app.risk.policy import Currency, Notional

router = APIRouter(prefix="/risk/asset-ledger/{account_id}", tags=["risk"])
Engine = Annotated[AsyncEngine, Depends(get_engine)]
log = get_logger(__name__)
UNREADABLE = (BalanceNotReportedError, InconsistentVenueError, DBAPIError, OSError)


def _exact(value: Any) -> Any:
    """A JSON number with a fraction has been rounded to a float before it gets here."""
    if isinstance(value, float | bool):
        raise ValueError("send the amount as a string, so that every digit arrives")
    return value


Asset = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
# A price times a quantity has up to 24 places, and what is left of one must be enterable.
Amount = Annotated[
    Decimal,
    BeforeValidator(_exact),
    Field(max_digits=60, decimal_places=40, allow_inf_nan=False),
]


def _storable(value: str) -> str:
    """PostgreSQL text holds no NUL. Said here, where it is a bad request, not a failure."""
    if "\x00" in value:
        raise ValueError("a NUL character cannot be stored")
    return value


Reason = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=asset_ledger.MAX_REASON),
    AfterValidator(_storable),
]
Evidence = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=asset_ledger.MAX_EVIDENCE),
    AfterValidator(_storable),
]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=200), AfterValidator(_storable)]


class ActionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason
    password: str
    totp_code: str


class EnrolIn(ActionIn):
    amount: Annotated[
        Notional, BeforeValidator(_exact)
    ]  # the owner's figure; there is no default (A17-f)
    quote_currency: Currency


class MovementIn(ActionIn):
    asset: Asset
    amount: Amount  # signed: what the venue's balance changed by
    cause: asset_ledger.Cause
    standing: asset_ledger.Standing
    evidence: Evidence
    venue_transfer: Ref | None = None


class ExternalFillIn(ActionIn):
    ref: Ref


class ReclassifyIn(ActionIn):
    asset: Asset
    amount: Amount


class Done(BaseModel):
    action_id: int


class FreezeOut(BaseModel):
    id: int
    scope: Literal["asset", "account"]
    reason: str
    asset: str | None
    detail: str
    opened_at: datetime


def _plain(value: Decimal) -> str:
    """Every digit, without exponent or trailing zeros, ready to be sent back in an action."""
    return format(EXACT.normalize(value), "f")


Exact = Annotated[Decimal, PlainSerializer(_plain)]


class LineOut(BaseModel):
    asset: str
    expected: Exact
    observed: Exact
    difference: Exact
    unidentified: Exact
    unmanaged: Exact


class EntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    asset: str
    amount: Exact
    source: str
    cause: str
    standing: str
    fill_id: int | None
    action_id: int | None
    venue_ref: str | None
    created_at: datetime
    reason: str | None
    evidence: str | None


class LedgerOut(BaseModel):
    account_id: str
    basis: str = "simulated (paper)"
    last_check: str | None  # exact, frozen or inconclusive
    checked_at: datetime | None
    conclusive: bool  # False: the venue could not be read as of one moment; there are no lines
    lines: list[LineOut]
    findings: list[str]
    unknown_fills: list[str]
    unmatched_transfers: list[str]
    freezes: list[FreezeOut]
    entries: list[EntryOut]


async def _owner(principal: CurrentPrincipal, request: Request, engine: Engine) -> Principal:
    """The owner. Anybody else is refused, and the attempt recorded (T53)."""
    if not principal.is_owner:
        async with engine.begin() as conn:
            await audit(
                conn,
                actor=principal.name,
                action="ledger.refused",
                payload={
                    "principal_id": principal.id,
                    "account_id": request.path_params["account_id"][:32],
                    "method": request.method,
                    "route": request.scope["route"].path,
                },
            )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "owner only")
    return principal


LedgerOwner = Annotated[Principal, Depends(_owner)]


async def _reads(engine: Engine, account_id: str) -> VenueReads:
    """The account's venue. An account that has no asset ledger is not found here."""
    async with engine.connect() as conn:
        for account in await accounts.registered(conn):
            if account.account_id == account_id and account.accounting_model != "legacy":
                profile = accounts.default_profile(account.accounting_model)
                return PaperReads(engine, clock_skew_max=PAPER_SKEW, profile=profile)
    raise HTTPException(status.HTTP_404_NOT_FOUND, "no such account, or it has no asset ledger")


Reads = Annotated[VenueReads, Depends(_reads)]


async def _done(
    engine: AsyncEngine, principal: Principal, account_id: str, request: Request, action: Any
) -> Done:
    """The action's result, or why it was refused. A refusal is recorded: the proof given for
    it is spent."""
    cause: Exception
    try:
        return Done(action_id=await action)
    except asset_ledger.LedgerConflictError as exc:
        detail, cause = str(exc), exc
    except (IntegrityError, ProgrammingError) as exc:  # the database's own rules
        detail, cause = "the ledger refused the action", exc
    except UNREADABLE as exc:
        log.warning("ledger_action_failed", error=type(exc).__name__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "the venue or the database did not answer; read the ledger before trying again",
        ) from exc
    log.warning("ledger_action_refused", error=type(cause).__name__)
    async with engine.begin() as conn:
        await audit(
            conn,
            actor=principal.name,
            action="ledger.conflict",
            payload={
                "principal_id": principal.id,
                "account_id": account_id,
                "route": request.scope["route"].path,
                "detail": detail[: asset_ledger.MAX_EVIDENCE],
            },
        )
    raise HTTPException(status.HTTP_409_CONFLICT, detail) from cause


@router.get("", response_model=LedgerOut)
async def ledger(_: LedgerOwner, account_id: str, engine: Engine, reads: Reads) -> Any:
    """What the ledger and the venue say now, and what is frozen. Changes nothing."""
    try:
        seen = await asset_ledger.look(engine, reads, account_id)
    except (asset_ledger.InconclusiveError, *UNREADABLE):
        seen = None  # what is frozen shows all the same
    async with engine.connect() as conn:
        last = await asset_ledger.last_check(conn, account_id)
        freezes = await asset_ledger.open_freezes(conn, account_id)
        entries = await asset_ledger.recent_entries(conn, account_id)
    return LedgerOut(
        account_id=account_id,
        last_check=last.result if last else None,
        checked_at=last.checked_at if last else None,
        conclusive=seen is not None,
        lines=[
            LineOut(
                asset=line.asset,
                expected=line.expected,
                observed=line.observed,
                difference=line.difference,
                unidentified=line.unidentified,
                unmanaged=line.unmanaged,
            )
            for line in (seen.lines if seen else ())
        ],
        findings=[f"{f.reason}: {f.detail}" for f in (seen.findings if seen else ())],
        unknown_fills=sorted(seen.unknown_fills) if seen else [],
        unmatched_transfers=sorted(seen.unmatched) if seen else [],
        freezes=[
            FreezeOut(
                id=f.id,
                scope=f.scope,
                reason=f.reason,
                asset=f.asset,
                detail=f.detail,
                opened_at=f.opened_at,
            )
            for f in freezes
        ],
        entries=[EntryOut.model_validate(e) for e in entries],
    )


@router.post("/enrolment", response_model=Done, status_code=status.HTTP_201_CREATED)
async def enrol(
    body: EnrolIn,
    principal: LedgerOwner,
    account_id: str,
    request: Request,
    engine: Engine,
    keys: Keys,
    _: Reads,
) -> Any:
    """The account's opening balance: new paper money, once."""
    proof = await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    return await _done(
        engine,
        principal,
        account_id,
        request,
        asset_ledger.enrol(
            engine,
            principal,
            account_id,
            amount=body.amount,
            quote_currency=body.quote_currency,
            reason=body.reason,
            reauth_id=proof,
            now=utcnow(),
        ),
    )


@router.post("/movements", response_model=Done, status_code=status.HTTP_201_CREATED)
async def movement(
    body: MovementIn,
    principal: LedgerOwner,
    account_id: str,
    request: Request,
    engine: Engine,
    keys: Keys,
    reads: Reads,
) -> Any:
    """Explain all or part of a difference."""
    proof = await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    return await _done(
        engine,
        principal,
        account_id,
        request,
        asset_ledger.record_movement(
            engine,
            reads,
            principal,
            account_id,
            asset=body.asset,
            amount=body.amount,
            cause=body.cause,
            standing=body.standing,
            reason=body.reason,
            evidence=body.evidence,
            venue_transfer=body.venue_transfer,
            reauth_id=proof,
            now=utcnow(),
        ),
    )


@router.post("/external-fills", response_model=Done, status_code=status.HTTP_201_CREATED)
async def external_fill(
    body: ExternalFillIn,
    principal: LedgerOwner,
    account_id: str,
    request: Request,
    engine: Engine,
    keys: Keys,
    reads: Reads,
) -> Any:
    """Book a trade the platform did not make, as the venue reports it."""
    proof = await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    return await _done(
        engine,
        principal,
        account_id,
        request,
        asset_ledger.classify_fill(
            engine,
            reads,
            principal,
            account_id,
            ref=body.ref,
            reason=body.reason,
            reauth_id=proof,
            now=utcnow(),
        ),
    )


@router.post("/reclassifications", response_model=Done, status_code=status.HTTP_201_CREATED)
async def reclassification(
    body: ReclassifyIn,
    principal: LedgerOwner,
    account_id: str,
    request: Request,
    engine: Engine,
    keys: Keys,
    _: Reads,
) -> Any:
    """Make what is unmanaged platform capital."""
    proof = await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    return await _done(
        engine,
        principal,
        account_id,
        request,
        asset_ledger.reclassify(
            engine,
            principal,
            account_id,
            asset=body.asset,
            amount=body.amount,
            reason=body.reason,
            reauth_id=proof,
        ),
    )


@router.post("/freezes/{freeze_id}/release", response_model=Done)
async def release(
    body: ActionIn,
    principal: LedgerOwner,
    account_id: str,
    freeze_id: int,
    request: Request,
    engine: Engine,
    keys: Keys,
    reads: Reads,
) -> Any:
    """End a freeze whose cause is gone."""
    proof = await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    return await _done(
        engine,
        principal,
        account_id,
        request,
        asset_ledger.release(
            engine,
            reads,
            principal,
            account_id,
            freeze_id,
            reason=body.reason,
            reauth_id=proof,
            now=utcnow(),
        ),
    )
