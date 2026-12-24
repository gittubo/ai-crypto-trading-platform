"""The owner's risk policy (ADR 0009 §2), the kill switch (§4), the paper account (§5),
pre-trade checks (§6), alerts (ADR 0010 §10), strategy holds (ADR 0011 §2) and the pause
of the legacy account's entries (protective-halt plan, PH-2).

Every route is owner-only: agent tokens are never the owner, and no scope grants risk
access. Engaging the kill switch needs nothing more. Publishing a policy, releasing the
switch, releasing a hold, funding the paper account, acknowledging an alert and both steps
of the entry pause also re-authenticate with the owner's password and a fresh TOTP code.
The credentials are unconstrained strings in the request model, and the app's 422 handler
never echoes input (``app.main``); ``authenticate_owner`` does the checking.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.api.auth import _client
from app.auth import service as auth_service
from app.auth.deps import OwnerPrincipal, get_auth_keys, get_engine, utcnow
from app.auth.service import AuthKeys, Principal
from app.core import accounts
from app.core.logging import get_logger
from app.monitoring.health import unmeasured
from app.monitoring.service import version_health
from app.risk import account, alerts, checks, entry_pause, holds, kill_switch
from app.risk.policy import Currency, Notional, RiskPolicy
from app.risk.service import (
    MAX_RATIONALE,
    PolicyConflictError,
    RiskUnavailableError,
    StoredPolicy,
    list_policies,
    load_active_policy,
    publish_policy,
)

log = get_logger(__name__)
router = APIRouter(prefix="/risk", tags=["risk"])
Engine = Annotated[AsyncEngine, Depends(get_engine)]
EnvironmentQ = Annotated[Literal["paper"], Query()]


class PolicyOut(BaseModel):
    id: int
    environment: str
    version: int
    verified: bool
    content_sha256: str
    policy: dict[str, Any] | None
    rationale: str
    created_by: str
    created_at: datetime


class ActivePolicyOut(BaseModel):
    environment: str
    available: bool  # False: nothing can be approved
    unavailable_reason: str | None
    detail: str | None
    active: PolicyOut | None


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: RiskPolicy
    rationale: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_RATIONALE)
    ]
    expected_version: Annotated[int, Field(ge=1)] | None  # null for the first policy
    password: str
    totp_code: str


def _out(s: StoredPolicy) -> PolicyOut:
    return PolicyOut(
        id=s.id,
        environment=s.environment,
        version=s.version,
        verified=s.verified,
        content_sha256=s.content_sha256,
        policy=s.policy.model_dump(mode="json") if s.policy else None,
        rationale=s.rationale,
        created_by=s.created_by,
        created_at=s.created_at,
    )


@router.get("/policy", response_model=ActivePolicyOut)
async def active(_: OwnerPrincipal, engine: Engine, environment: EnvironmentQ = "paper") -> Any:
    """The policy the risk gateway would use now, or why there is none."""
    try:
        stored = await load_active_policy(engine, accounts.LEGACY, environment)
    except RiskUnavailableError as exc:
        return ActivePolicyOut(
            environment=environment,
            available=False,
            unavailable_reason=exc.reason,
            detail=exc.detail,
            active=None,
        )
    return ActivePolicyOut(
        environment=environment,
        available=True,
        unavailable_reason=None,
        detail=None,
        active=_out(stored),
    )


@router.get("/policies", response_model=list[PolicyOut])
async def history(_: OwnerPrincipal, engine: Engine, environment: EnvironmentQ = "paper") -> Any:
    """Every published version, newest first."""
    async with engine.connect() as conn:
        return [_out(s) for s in await list_policies(conn, accounts.LEGACY, environment)]


Keys = Annotated[AuthKeys, Depends(get_auth_keys)]


async def reauthenticate(
    principal: Principal,
    password: str,
    totp_code: str,
    request: Request,
    engine: AsyncEngine,
    keys: AuthKeys,
) -> uuid.UUID:
    """Check the owner's password and a fresh TOTP code, or answer 403. Returns the id of the
    audit event, for a record that must name its re-authentication. It runs in its own
    transaction, so failure counters and audit rows are kept even when the change is
    refused."""
    proof: uuid.UUID | None = None
    async with engine.begin() as conn:
        outcome = await auth_service.authenticate_owner(
            conn,
            keys,
            name=principal.name,
            password=password,
            totp_code=totp_code,
            now=utcnow(),
            client=_client(request),
            event="reauth",
        )
        if outcome == principal.id:
            proof = await auth_service.reauthentication_event(conn, principal.id)
    if proof is None:
        log.warning("risk.reauth_failed")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "re-authentication failed")
    return proof


@router.post("/policies", response_model=PolicyOut, status_code=status.HTTP_201_CREATED)
async def publish(
    body: PublishIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> Any:
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            stored = await publish_policy(
                conn,
                principal,
                body.policy,
                account_id=accounts.LEGACY,
                rationale=body.rationale,
                expected_version=body.expected_version,
            )
    except PolicyConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _out(stored)


# -- the kill switch (ADR 0009 §4) -----------------------------------------------------------

Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=kill_switch.MAX_REASON)
]


class KillSwitchEventOut(BaseModel):
    id: int
    action: str
    reason: str
    open_positions: str
    via: str
    by: str
    created_at: datetime


class KillSwitchOut(BaseModel):
    engaged: bool
    changed: bool | None = None  # on engage: whether this request engaged it
    last: KillSwitchEventOut | None
    history: list[KillSwitchEventOut]


class EngageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason


class ReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Reason
    password: str
    totp_code: str


def _event_out(e: kill_switch.KillSwitchEvent) -> KillSwitchEventOut:
    return KillSwitchEventOut(**e.__dict__)


async def _kill_switch_out(conn: AsyncConnection, changed: bool | None = None) -> KillSwitchOut:
    state = await kill_switch.current_state(conn)
    return KillSwitchOut(
        engaged=state.engaged,
        changed=changed,
        last=_event_out(state.last) if state.last else None,
        history=[_event_out(e) for e in await kill_switch.history(conn)],
    )


@router.get("/kill-switch", response_model=KillSwitchOut)
async def kill_switch_state(_: OwnerPrincipal, engine: Engine) -> Any:
    async with engine.connect() as conn:
        return await _kill_switch_out(conn)


@router.post("/kill-switch/engage", response_model=KillSwitchOut)
async def kill_switch_engage(body: EngageIn, principal: OwnerPrincipal, engine: Engine) -> Any:
    """Stop all new orders. No second factor: stopping must be quick. Open positions are
    left as they are."""
    async with engine.begin() as conn:
        _, changed = await kill_switch.engage(conn, principal, reason=body.reason, via="api")
        return await _kill_switch_out(conn, changed)


@router.post("/kill-switch/release", response_model=KillSwitchOut)
async def kill_switch_release(
    body: ReleaseIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> Any:
    """Allow new orders again. Owner only, re-authenticated."""
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            await kill_switch.release(conn, principal, reason=body.reason)
            return await _kill_switch_out(conn)
    except kill_switch.KillSwitchConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


# -- strategy holds (ADR 0011 §2) ------------------------------------------------------------


class HoldEventOut(BaseModel):
    id: int
    version_id: int
    strategy_id: int
    version_number: int
    action: str
    source: str
    condition: str | None
    reason: str
    by: str
    created_at: datetime


class HoldsOut(BaseModel):
    changed: bool | None = None  # on hold: whether this request held the version
    held: list[HoldEventOut]
    history: list[HoldEventOut]


class HoldIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: int = Field(ge=1)
    reason: Reason


class HoldReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: int = Field(ge=1)
    reason: Reason
    password: str
    totp_code: str


def _hold_out(e: holds.HoldEvent) -> HoldEventOut:
    return HoldEventOut(**e.__dict__)


async def _holds_out(conn: AsyncConnection, changed: bool | None = None) -> HoldsOut:
    return HoldsOut(
        changed=changed,
        held=[_hold_out(e) for e in await holds.active_holds(conn)],
        history=[_hold_out(e) for e in await holds.history(conn)],
    )


@router.get("/holds", response_model=HoldsOut)
async def list_holds(_: OwnerPrincipal, engine: Engine) -> Any:
    async with engine.connect() as conn:
        return await _holds_out(conn)


@router.post("/holds", response_model=HoldsOut)
async def hold_version(body: HoldIn, principal: OwnerPrincipal, engine: Engine) -> Any:
    """Stop one strategy version from opening positions. No second factor: stopping must
    be quick. Its open positions, exits and stops are left as they are."""
    try:
        async with engine.begin() as conn:
            _, changed = await holds.hold(conn, principal, body.version_id, reason=body.reason)
            return await _holds_out(conn, changed)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.post("/holds/release", response_model=HoldsOut)
async def release_hold(
    body: HoldReleaseIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> Any:
    """Let a held version open positions again. Owner only, re-authenticated, and refused
    while the version's open positions have no current valuation (ADR 0011 §5a): recovery
    needs fresh prices, and the monitor and risk gateway then judge the version afresh."""
    async with engine.connect() as conn:  # first, so a refusal spends no one-time code
        measured = await version_health(conn, now=utcnow())
        if await holds.is_held(conn, body.version_id) is not None:
            closed = await holds.kept_by_pause(conn, body.version_id)
            if closed is not None:
                raise HTTPException(status.HTTP_409_CONFLICT, closed)
    stale = next((h for h in measured if h.version_id == body.version_id), None)
    if stale is not None and unmeasured(stale):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"strategy version {body.version_id} holds {', '.join(stale.open_instruments)} "
            f"valued on {stale.valuation} prices (as of {stale.valued_at}): release it "
            "once its positions have current prices",
        )
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            await holds.release(conn, principal, body.version_id, reason=body.reason)
            return await _holds_out(conn)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except holds.HoldConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


# -- the pause of the legacy account's entries (A17) ---------------------------------------


class EntryPauseOut(BaseModel):
    changed: bool | None = None  # after engaging: whether this call engaged it
    account_id: str
    entries_state: str  # open, engaged, draining or in_force
    label: str | None  # "entries paused (A17) since <date>"
    since: datetime | None
    in_force_since: datetime | None
    buys_working: int  # accepted before the pause, and open or of unknown outcome
    fills_unbooked: int


class PauseStepIn(BaseModel):
    """Either step of the pause: the owner's reason, password and a fresh TOTP code."""

    model_config = ConfigDict(extra="forbid")

    reason: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=entry_pause.MAX_REASON),
    ]
    password: str
    totp_code: str


async def _entry_pause_out(conn: AsyncConnection, changed: bool | None = None) -> EntryPauseOut:
    pause = await entry_pause.current(conn)
    left = await entry_pause.drain(conn)
    return EntryPauseOut(
        changed=changed,
        account_id=pause.account_id,
        entries_state=pause.state,
        label=accounts.pause_label(pause.since),
        since=pause.since,
        in_force_since=pause.in_force_since,
        buys_working=left.working,
        fills_unbooked=left.unbooked,
    )


@router.get("/entry-pause", response_model=EntryPauseOut)
async def entry_pause_state(_: OwnerPrincipal, engine: Engine) -> Any:
    """Whether the legacy account may open positions, and what is left to drain."""
    async with engine.connect() as conn:
        return await _entry_pause_out(conn)


@router.post("/entry-pause/engage", response_model=EntryPauseOut)
async def entry_pause_engage(
    body: PauseStepIn, principal: OwnerPrincipal, request: Request, engine: Engine, keys: Keys
) -> Any:
    """Refuse every new legacy buy from now on, and hold every legacy version that trades.
    There is no way back until the transfer milestone (M2). Stops, exits and take-profits go
    on; a buy the venue already took is left to finish. Engaging twice changes nothing."""
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    async with engine.begin() as conn:
        _, changed = await entry_pause.engage(conn, principal, reason=body.reason)
        return await _entry_pause_out(conn, changed)


@router.post("/entry-pause/declare", response_model=EntryPauseOut)
async def entry_pause_declare(
    body: PauseStepIn, principal: OwnerPrincipal, request: Request, engine: Engine, keys: Keys
) -> Any:
    """Record that the pause is in force. Refused while a legacy buy is open or of unknown
    outcome, or a fill is not booked."""
    async with engine.connect() as conn:  # first, so a refusal spends no one-time code
        found = await _entry_pause_out(conn)
    if found.entries_state != "draining" or found.buys_working or found.fills_unbooked:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"the pause is {found.entries_state}; {found.buys_working} buy(s) open or of unknown "
            f"outcome, {found.fills_unbooked} fill(s) not booked",
        )
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            await entry_pause.declare_in_force(conn, principal, reason=body.reason)
            return await _entry_pause_out(conn)
    except entry_pause.PauseConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc


# -- alerts (ADR 0010 §10) -----------------------------------------------------------------


class AlertOut(BaseModel):
    id: int
    kind: str
    severity: str
    halts: bool
    subject: str
    detail: str
    raised_by: str
    raised_at: datetime
    last_seen_at: datetime
    occurrences: int
    acknowledged_at: datetime | None
    acknowledged_by: str | None
    ack_note: str | None


class AlertsOut(BaseModel):
    halted: bool  # an open halting alert stops every new order
    open: int
    alerts: list[AlertOut]


class AcknowledgeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=alerts.MAX_NOTE)
    ]
    password: str
    totp_code: str


def _alert_out(a: alerts.Alert) -> AlertOut:
    return AlertOut(**{k: v for k, v in a.__dict__.items() if k != "dedupe_key"})


@router.get("/alerts", response_model=AlertsOut)
async def list_alerts(
    _: OwnerPrincipal, engine: Engine, open_only: Annotated[bool, Query()] = False
) -> Any:
    """Newest first, with whether an open alert is halting trading."""
    async with engine.connect() as conn:
        opened = await alerts.list_alerts(conn, open_only=True)
        listed = opened if open_only else await alerts.list_alerts(conn)
    return AlertsOut(
        halted=any(a.halts for a in opened),
        open=len(opened),
        alerts=[_alert_out(a) for a in listed],
    )


@router.post("/alerts/{alert_id}/acknowledge", response_model=AlertOut)
async def acknowledge_alert(
    alert_id: int,
    body: AcknowledgeIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> Any:
    """The owner has looked. A halting alert stops trading until this; if the problem is
    still there, the next reconciliation raises it again. Owner only, re-authenticated."""
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            alert = await alerts.acknowledge(
                conn, principal, alert_id, note=body.note, now=utcnow()
            )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except alerts.AlertConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _alert_out(alert)


# -- the paper account (ADR 0009 §5) ---------------------------------------------------------


class AccountView(BaseModel):
    available: bool  # False: nothing can be sized
    unavailable_reason: str | None
    detail: str | None
    account: dict[str, Any] | None  # AccountState, with decimals as strings
    account_id: str = accounts.LEGACY  # the one account these views and deposits are about
    accounting_model: str = "legacy"


class DepositIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: Notional
    quote_currency: Currency
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=account.MAX_NOTE)
    ]
    password: str
    totp_code: str


def _account_view(state: account.AccountState) -> AccountView:
    return AccountView(
        available=True,
        unavailable_reason=None,
        detail=None,
        account=state.model_dump(mode="json"),
    )


@router.get("/account", response_model=AccountView)
async def account_view(_: OwnerPrincipal, engine: Engine) -> Any:
    """The newest paper account snapshot, or why there is none. Staleness is judged when a
    trade is checked, against the policy then active."""
    try:
        return _account_view(await account.load_account_state(engine, accounts.LEGACY))
    except RiskUnavailableError as exc:
        return AccountView(
            available=False, unavailable_reason=exc.reason, detail=exc.detail, account=None
        )


@router.post("/account/deposits", response_model=AccountView, status_code=status.HTTP_201_CREATED)
async def account_deposit(
    body: DepositIn,
    principal: OwnerPrincipal,
    request: Request,
    engine: Engine,
    keys: Keys,
) -> Any:
    """Add paper cash. The amount is capital the owner chooses (blueprint §15.6), so the
    owner re-authenticates first."""
    await reauthenticate(principal, body.password, body.totp_code, request, engine, keys)
    try:
        async with engine.begin() as conn:
            state = await account.deposit(
                conn,
                principal,
                account_id=accounts.LEGACY,
                amount=body.amount,
                quote_currency=body.quote_currency,
                note=body.note,
                now=utcnow(),
            )
    except account.AccountConflictError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except RiskUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, exc.reason) from exc
    return _account_view(state)


# -- pre-trade checks (ADR 0009 §6) ------------------------------------------------------------


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision_id: Annotated[int, Field(ge=1)]


class CheckOut(BaseModel):
    id: int
    decision_id: int
    instrument: str
    action: str
    outcome: str
    quantity: str | None
    notional: str | None
    risk_amount: str | None
    cash_required: str | None
    binding_limit: str | None
    failures: list[dict[str, str]]
    inputs: dict[str, Any]
    expires_at: datetime | None
    evaluated_at: datetime
    by: str
    created: bool


def _check_out(c: checks.RiskCheck) -> CheckOut:
    def s(value: Decimal | None) -> str | None:
        return None if value is None else format(value, "f")

    return CheckOut(
        id=c.id,
        decision_id=c.decision_id,
        instrument=c.instrument,
        action=c.action,
        outcome=c.outcome,
        quantity=s(c.quantity),
        notional=s(c.notional),
        risk_amount=s(c.risk_amount),
        cash_required=s(c.cash_required),
        binding_limit=c.binding_limit,
        failures=c.failures,
        inputs=c.inputs,
        expires_at=c.expires_at,
        evaluated_at=c.evaluated_at,
        by=c.by,
        created=c.created,
    )


@router.post("/checks", response_model=CheckOut, status_code=status.HTTP_201_CREATED)
async def run_check(
    body: CheckIn, principal: OwnerPrincipal, engine: Engine, response: Response
) -> Any:
    """Check a stored paper trade intent. The first verdict is final: asking again returns
    it (200). Nothing here places an order."""
    try:
        check = await checks.evaluate_with_engine(engine, principal, body.decision_id, now=utcnow())
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except checks.NotATradeIntentError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except RiskUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, exc.reason) from exc
    if not check.created:
        response.status_code = status.HTTP_200_OK
    return _check_out(check)


@router.get("/checks", response_model=list[CheckOut])
async def list_risk_checks(_: OwnerPrincipal, engine: Engine) -> Any:
    """Newest first."""
    async with engine.connect() as conn:
        return [_check_out(c) for c in await checks.list_checks(conn)]


@router.get("/checks/{check_id}", response_model=CheckOut)
async def get_risk_check(check_id: int, _: OwnerPrincipal, engine: Engine) -> Any:
    async with engine.connect() as conn:
        found = await checks.get_check(conn, check_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "risk check not found")
    return _check_out(found)
