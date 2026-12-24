"""The asset ledger of a ``protective_halt`` account: its check against the venue, and what
the owner may do about a difference (design §3; plan PH-4).

``check`` runs in every pass. It reads the venue and the ledger as one consistent state,
and opens a freeze for everything the ledger does not explain. A freeze covers one asset, or
the account if the asset is a quote currency or what was found is not tied to one asset. It
ends only when the owner releases it, and only once a new check no longer finds its cause.

The owner's actions are the opening balance (``enrol``), a movement the venue made that the
platform cannot know of (``record_movement``), a trade made by somebody else
(``classify_fill``), turning what is not the platform's into platform capital
(``reclassify``), and ``release``. Each needs a re-authentication of its own, which the
database checks, and is written once, for good. None can state a balance: a movement may
only explain a difference that is there, or part of it.

The legacy account has no ledger, and every function here refuses it (D-A9). Nothing here
places, changes or stops an order.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal, Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, audit
from app.core import accounts
from app.core.logging import get_logger
from app.execution.accounting import system_principal
from app.execution.ledger_identity import (
    EXACT,
    ZERO,
    Assessment,
    Evidence,
    Finding,
    Scope,
    assess,
    fill_ref,
    legs,
)
from app.execution.venue_reads import (
    BalanceNotReportedError,
    FillReport,
    VenueAccount,
    VenueReads,
)
from app.risk import account as risk_account
from app.risk import alerts
from app.risk.service import RiskUnavailableError, active_policy

BEGINNING: Final = datetime(1970, 1, 1, tzinfo=UTC)  # the account's whole history is read
INCONCLUSIVE_LIMIT: Final = 10  # checks in a row before the owner is told (A15)
MAX_REASON: Final = 2000
MAX_EVIDENCE: Final = 500
ENTRY_LIMIT: Final = 100
log = get_logger(__name__)

Standing = Literal["platform", "unmanaged"]
Cause = Literal["deposit", "withdrawal", "venue_correction", "fee_correction", "other"]
Result = Literal["exact", "frozen", "inconclusive"]


class LedgerConflictError(Exception):
    """The action does not fit what the ledger and the venue show now."""


class NoLedgerError(LookupError):
    """There is no such account, or it is the legacy one, which has no asset ledger."""


class InconclusiveError(Exception):
    """The venue moved while it was being read, or does not yet show an order of ours, so
    nothing can be concluded (A15)."""


@runtime_checkable
class SnapshotReads(Protocol):
    """Reads of a venue that declares ``consistent_snapshot``."""

    def snapshot(self) -> Any: ...


@dataclass(frozen=True)
class Checked:
    result: Result
    findings: tuple[Finding, ...] = ()
    opened: tuple[int, ...] = ()


@dataclass(frozen=True)
class Freeze:
    id: int
    scope: Scope
    reason: str
    asset: str | None
    detail: str
    opened_at: datetime


@dataclass(frozen=True)
class Frozen:
    """What the open freezes cover: the input of the later entry gate and halt matrix."""

    account: bool
    assets: frozenset[str]

    def covers(self, instrument: str) -> bool:
        return self.account or not self.assets.isdisjoint(instrument.split("-"))


# -- reading -----------------------------------------------------------------------------------


async def _venue_account(conn: AsyncConnection, account_id: str) -> VenueAccount:
    row = (
        await conn.execute(
            text(
                "SELECT venue_account FROM paper_accounts "
                "WHERE account_id = :a AND accounting_model = 'protective_halt'"
            ),
            {"a": account_id},
        )
    ).one_or_none()
    if row is None:
        raise NoLedgerError(f"account {account_id!r} has no asset ledger")
    return VenueAccount(row.venue_account)


async def _history(reads: VenueReads, account: VenueAccount) -> tuple[Any, ...]:
    """The orders still being worked, everything that moved a balance, and the client order ids
    of the closed orders."""
    working = (await reads.open_orders(account)).value
    closed = (await reads.order_history(account, BEGINNING)).value
    fills = [f for c in closed for f in c.fills]
    for order in working:
        if order.filled_quantity and order.client_order_id is not None:
            fills += (await reads.fills(account, order.client_order_id)).value
    transfers = (
        (await reads.transfers(account, BEGINNING)).value
        if reads.capabilities.transfers_readable
        else ()
    )
    ids = frozenset(c.order.client_order_id for c in closed)
    return working, tuple(fills), tuple(transfers), ids


async def _observed(reads: VenueReads, account: VenueAccount) -> dict[str, Decimal]:
    balances = (await reads.balances(account)).value
    if balances.unreported or not balances.complete:
        raise BalanceNotReportedError(
            f"the venue does not report every balance: {sorted(balances.unreported)}"
        )
    return {b.asset: EXACT.add(b.free, b.locked) for b in balances.by_asset.values()}


async def _booked(conn: AsyncConnection, account_id: str) -> dict[str, Any]:
    params = {"a": account_id}
    sums = (
        await conn.execute(
            text(
                "SELECT asset, sum(amount) AS total, "
                "coalesce(sum(amount) FILTER (WHERE standing = 'unmanaged'), 0) AS unmanaged "
                "FROM asset_ledger_entries WHERE account_id = :a GROUP BY asset"
            ),
            params,
        )
    ).all()
    found = await conn.execute(
        text(
            # Closed, with every fill it was closed with booked. Until then a fill of it that
            # we lack is on its way: a sync can learn of the close before the last fill.
            "SELECT o.client_order_id, o.state = 'pending_submit' AS unsent, "
            "o.state IN ('filled', 'cancelled', 'rejected', 'expired') AND o.filled_quantity <= "
            "(SELECT coalesce(sum(f.quantity), 0) FROM fills f WHERE f.order_id = o.id) "
            "AS closed FROM orders o WHERE o.account_id = :a"
        ),
        params,
    )
    orders = found.all()
    fills = await conn.execute(
        text(
            "SELECT o.client_order_id, f.venue_fill_id FROM fills f "
            "JOIN orders o ON o.id = f.order_id WHERE f.account_id = :a"
        ),
        params,
    )
    refs = await conn.execute(
        text(
            "SELECT DISTINCT venue_ref FROM asset_ledger_entries "
            "WHERE account_id = :a AND venue_ref IS NOT NULL"
        ),
        params,
    )
    cash = await conn.execute(
        text(
            "SELECT quote_currency AS asset FROM paper_accounts WHERE account_id = :a "
            "UNION SELECT split_part(instrument, '-', 2) FROM orders WHERE account_id = :a "
            "UNION SELECT split_part(provider_symbol, '-', 2) FROM market_instruments"
        ),
        params,
    )
    return {
        "expected": {r.asset: r.total for r in sums},
        "unmanaged": {r.asset: r.unmanaged for r in sums},
        "orders": {r.client_order_id: r.closed for r in orders},
        "booked": frozenset((r.client_order_id, r.venue_fill_id) for r in fills),
        "classified": frozenset(r.venue_ref for r in refs),
        "cash": frozenset(r.asset for r in cash),
        "at_venue": {r.client_order_id for r in orders if not r.closed and not r.unsent},
    }


async def _one_state(engine: AsyncEngine, reads: VenueReads, account_id: str) -> Evidence:
    """The venue and the ledger as they were at one moment."""
    async with engine.connect() as conn:
        account = await _venue_account(conn, account_id)
    if reads.capabilities.consistent_snapshot:
        if not isinstance(reads, SnapshotReads):
            raise TypeError("these reads declare a consistent snapshot and offer none")
        async with reads.snapshot() as (bound, conn):
            observed = await _observed(bound, account)
            working, fills, transfers, _ = await _history(bound, account)
            booked = await _booked(conn, account_id)
    else:
        # Nothing moved a balance if the history before and after says the same (A15).
        before = await _history(reads, account)
        observed = await _observed(reads, account)
        async with engine.connect() as conn:
            await conn.execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            )
            booked = await _booked(conn, account_id)
        after = working, fills, transfers, closed = await _history(reads, account)
        if before != after:
            raise InconclusiveError("the venue moved while it was being read")
        # A venue may list an order a little after it closed. Until then its fills are missing.
        if booked["at_venue"] - closed - {o.client_order_id for o in working}:
            raise InconclusiveError("the venue does not show an order it is working yet")
    del booked["at_venue"]
    return Evidence(
        observed=observed, working=working, venue_fills=fills, transfers=transfers, **booked
    )


async def look(engine: AsyncEngine, reads: VenueReads, account_id: str) -> Assessment:
    """The account's identity now. Writes nothing."""
    return assess(await _one_state(engine, reads, account_id))


async def open_freezes(conn: AsyncConnection, account_id: str) -> list[Freeze]:
    rows = await conn.execute(
        text(
            "SELECT id, scope, reason, asset, detail, opened_at FROM asset_ledger_freezes "
            "WHERE account_id = :a AND released_at IS NULL ORDER BY id"
        ),
        {"a": account_id},
    )
    return [Freeze(**r._asdict()) for r in rows]


async def frozen(conn: AsyncConnection, account_id: str) -> Frozen:
    found = await open_freezes(conn, account_id)
    return Frozen(
        account=any(f.scope == "account" for f in found),
        assets=frozenset(f.asset for f in found if f.asset is not None),
    )


# -- the check ---------------------------------------------------------------------------------


async def _freeze(
    conn: AsyncConnection, account_id: str, findings: tuple[Finding, ...], now: datetime
) -> tuple[int, ...]:
    """Open a freeze, and tell the owner, for every finding that has none yet."""
    opened = []
    for f in findings:
        freeze_id = await conn.scalar(
            text(
                "INSERT INTO asset_ledger_freezes (account_id, scope, reason, asset, key, detail) "
                "VALUES (:a, :s, :r, :asset, :k, :d) "
                "ON CONFLICT (account_id, reason, key, scope) WHERE released_at IS NULL DO NOTHING "
                "RETURNING id"
            ),
            {
                "a": account_id,
                "s": f.scope,
                "r": f.reason,
                "asset": f.asset,
                "k": f.key,
                "d": f.detail,
            },
        )
        if freeze_id is None:
            continue
        opened.append(int(freeze_id))
        what = f"{f.asset} is" if f.scope == "asset" else "the whole account is"
        await alerts.raise_alert(
            conn,
            await system_principal(conn),
            kind="ledger_freeze",
            subject=accounts.about(account_id, f"{what} frozen: {f.reason}")[: alerts.MAX_SUBJECT],
            detail=f.detail[: alerts.MAX_DETAIL],
            dedupe_key=accounts.scoped(account_id, f"ledger:{freeze_id}"),
            now=now,
        )
        log.warning("ledger_freeze", account=account_id, reason=f.reason, scope=f.scope)
    return tuple(opened)


async def check(
    engine: AsyncEngine, reads: VenueReads, account_id: str, *, now: datetime
) -> Checked:
    """Compare the ledger with the venue, exactly. Raises if either cannot be read."""
    async with engine.begin() as conn:
        # Held from before the reads, so no action of the owner falls between them and what
        # is written.
        await accounts.lock(conn, "asset_ledger", account_id)
        try:
            findings = (await look(engine, reads, account_id)).findings
        except InconclusiveError as exc:
            in_a_row = await _record(conn, account_id, "inconclusive")
            if in_a_row % INCONCLUSIVE_LIMIT == 0:
                await alerts.raise_alert(
                    conn,
                    await system_principal(conn),
                    kind="snapshot_inconclusive",
                    subject=accounts.about(account_id, "the venue cannot be read consistently"),
                    detail=f"{in_a_row} balance checks in a row were inconclusive; last: {exc}",
                    dedupe_key=accounts.scoped(account_id, "ledger:inconclusive"),
                    now=now,
                )
            return Checked("inconclusive")
        opened = await _freeze(conn, account_id, findings, now)
        result: Result = "frozen" if await open_freezes(conn, account_id) else "exact"
        await _record(conn, account_id, result)
    return Checked(result, findings, opened)


async def _record(conn: AsyncConnection, account_id: str, result: Result) -> int:
    row = await conn.scalar(
        text(
            "INSERT INTO asset_ledger_checks (account_id, result, inconclusive_in_a_row) "
            "VALUES (:a, :r, :first) "
            "ON CONFLICT (account_id) DO UPDATE SET result = EXCLUDED.result, "
            "checked_at = clock_timestamp(), inconclusive_in_a_row = CASE WHEN "
            "EXCLUDED.result = 'inconclusive' "
            "THEN asset_ledger_checks.inconclusive_in_a_row + 1 ELSE 0 END "
            "RETURNING inconclusive_in_a_row"
        ),
        {"a": account_id, "r": result, "first": int(result == "inconclusive")},
    )
    return int(row or 0)


# -- the owner's actions -----------------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    source: Literal["enrolment", "transfer", "adjustment"]
    cause: str
    asset: str
    amount: Decimal
    standing: Standing
    venue_ref: str | None = None


ActionKind = Literal["enrolment", "movement", "external_fill", "reclassification", "release"]


@asynccontextmanager
async def _action(engine: AsyncEngine, principal: Principal, account_id: str) -> AsyncIterator[Any]:
    """A transaction with the account's ledger to itself."""
    if not principal.is_owner:
        raise PermissionError("only the owner may act on the asset ledger")
    async with engine.begin() as conn:
        await _venue_account(conn, account_id)  # refuses an account without a ledger
        await accounts.lock(conn, "asset_ledger", account_id)
        yield conn


async def _write(
    conn: AsyncConnection,
    principal: Principal,
    account_id: str,
    kind: ActionKind,
    reauth_id: UUID,
    entries: tuple[_Entry, ...] = (),
    *,
    reason: str,
    evidence: str = "",
    **payload: Any,
) -> tuple[int, list[int]]:
    """Record the action with its entries. Returns its id and theirs."""
    if entries and await accounts.entries_state(conn, account_id) == accounts.INERT:
        raise LedgerConflictError(f"account {account_id} takes no balance until it is enabled")
    reason, evidence = reason.strip(), evidence.strip()
    if not 1 <= len(reason) <= MAX_REASON:
        raise ValueError(f"a reason of 1 to {MAX_REASON} characters is required")
    if kind == "movement" and not evidence:
        raise ValueError("a movement needs evidence")
    if len(evidence) > MAX_EVIDENCE:
        raise ValueError(f"evidence may have at most {MAX_EVIDENCE} characters")
    action_id = (
        await conn.execute(
            text(
                "INSERT INTO asset_ledger_actions (account_id, kind, reason, evidence, "
                "principal_id, reauth_id) VALUES (:a, :k, :r, :e, :p, :proof) RETURNING id"
            ),
            {
                "a": account_id,
                "k": kind,
                "r": reason,
                "e": evidence,
                "p": principal.id,
                "proof": reauth_id,
            },
        )
    ).scalar_one()
    ids = []
    for e in entries:
        ids.append(
            (
                await conn.execute(
                    text(
                        "INSERT INTO asset_ledger_entries (account_id, asset, amount, source, "
                        "cause, standing, action_id, venue_ref) "
                        "VALUES (:a, :asset, :m, :s, :c, :st, :act, :ref) RETURNING id"
                    ),
                    {
                        "a": account_id,
                        "asset": e.asset,
                        "m": e.amount,
                        "s": e.source,
                        "c": e.cause,
                        "st": e.standing,
                        "act": action_id,
                        "ref": e.venue_ref,
                    },
                )
            ).scalar_one()
        )
    await audit(
        conn,
        actor=principal.name,
        action=f"ledger.{kind}",
        payload={
            "account_id": account_id,
            "action_id": action_id,
            "reauth_id": reauth_id,
            "reason": reason,
            "evidence": evidence,
            "entries": [
                {
                    "asset": e.asset,
                    "amount": format(e.amount, "f"),
                    "cause": e.cause,
                    "standing": e.standing,
                    "venue_ref": e.venue_ref,
                }
                for e in entries
            ],
            **payload,
        },
    )
    return int(action_id), ids


async def enrol(
    engine: AsyncEngine,
    principal: Principal,
    account_id: str,
    *,
    amount: Decimal,
    quote_currency: str,
    reason: str,
    reauth_id: UUID,
    now: datetime,
) -> int:
    """Give the account its opening balance: the owner's amount, as new paper money (A17-f).
    Once. The ledger, the venue and the balance the risk checks read get it together."""
    async with _action(engine, principal, account_id) as conn:
        if await accounts.entries_state(conn, account_id) == accounts.INERT:
            raise LedgerConflictError(f"account {account_id} takes no balance until it is enabled")
        if await conn.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM asset_ledger_entries "
                "WHERE account_id = :a AND source = 'enrolment')"
            ),
            {"a": account_id},
        ):
            raise LedgerConflictError(f"account {account_id} has its opening balance")
        try:
            policy = await active_policy(conn, account_id, "paper")
        except RiskUnavailableError as exc:
            raise LedgerConflictError(f"the account needs its risk policy first: {exc}") from exc
        currencies = {
            await accounts.quote_currency(conn, account_id),
            policy.policy.quote_currency if policy.policy else None,
        }
        if currencies != {quote_currency}:
            raise LedgerConflictError(
                f"the account and its risk policy are in {currencies}, not {quote_currency}"
            )
        entry = _Entry("enrolment", "opening_balance", quote_currency, amount, "platform")
        action_id, (entry_id,) = await _write(
            conn, principal, account_id, "enrolment", reauth_id, (entry,), reason=reason
        )
        await conn.execute(
            text(
                "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note, "
                "ledger_entry_id) VALUES (:a, :c, :m, 'enrolment', :n, :e)"
            ),
            {
                "a": account_id,
                "c": quote_currency,
                "m": amount,
                "n": f"opening balance, ledger action {action_id}",
                "e": entry_id,
            },
        )
        try:
            await risk_account.add_cash(
                conn,
                principal,
                account_id=account_id,
                amount=amount,
                quote_currency=quote_currency,
                note=f"opening balance, ledger action {action_id}",
                now=now,
            )
        except risk_account.AccountConflictError as exc:
            raise LedgerConflictError(str(exc)) from exc
        return action_id


async def _now(
    conn: AsyncConnection, engine: AsyncEngine, reads: VenueReads, account_id: str, now: datetime
) -> Assessment:
    """What an action is judged against. A difference not seen by a check yet is frozen first,
    so that explaining it never replaces releasing it."""
    try:
        seen = await look(engine, reads, account_id)
    except InconclusiveError as exc:
        raise LedgerConflictError(f"{exc}; try again") from exc
    await _freeze(conn, account_id, seen.findings, now)
    return seen


def _part_of(amount: Decimal, whole: Decimal) -> bool:
    """Whether ``amount`` is some or all of ``whole``, on the same side of zero."""
    return 0 < amount <= whole or whole <= amount < 0


async def record_movement(
    engine: AsyncEngine,
    reads: VenueReads,
    principal: Principal,
    account_id: str,
    *,
    asset: str,
    amount: Decimal,
    cause: Cause,
    standing: Standing,
    reason: str,
    evidence: str,
    reauth_id: UUID,
    now: datetime,
    venue_transfer: str | None = None,
) -> int:
    """Explain all or part of a difference (design §3.7). ``amount`` is signed. It may not
    exceed what is still unidentified, so no entry can create a difference of its own.
    ``venue_transfer`` names a transfer the venue lists; the entry is then exactly that one."""
    async with _action(engine, principal, account_id) as conn:
        seen = await _now(conn, engine, reads, account_id, now)
        moves = cause in ("deposit", "withdrawal")
        if moves and (amount > 0) != (cause == "deposit"):
            raise LedgerConflictError("a deposit is positive and a withdrawal negative")
        if venue_transfer is not None:
            listed = seen.unmatched.get(venue_transfer)
            if listed is None or not moves or (listed.asset, listed.amount) != (asset, amount):
                raise LedgerConflictError("the venue lists no such transfer to explain")
        elif asset in seen.unbooked_assets:
            # Booked from the venue's report first: until then what is left to explain is not
            # what the ledger differs by.
            raise LedgerConflictError(f"an unknown fill or transfer moved {asset}: book it first")
        elif not _part_of(amount, seen.line(asset).unidentified):
            raise LedgerConflictError(
                f"{amount:f} {asset} is not part of the difference to explain, which is "
                f"{seen.line(asset).unidentified:f}"
            )
        entry = _Entry(
            "transfer" if moves else "adjustment", cause, asset, amount, standing, venue_transfer
        )
        action_id, _ = await _write(
            conn,
            principal,
            account_id,
            "movement",
            reauth_id,
            (entry,),
            reason=reason,
            evidence=evidence,
        )
        return action_id


async def classify_fill(
    engine: AsyncEngine,
    reads: VenueReads,
    principal: Principal,
    account_id: str,
    *,
    ref: str,
    reason: str,
    reauth_id: UUID,
    now: datetime,
) -> int:
    """Book a trade the platform did not make, from the venue's own report of it. What it
    moved is unmanaged: it never enters a strategy's position (design §3.5)."""
    async with _action(engine, principal, account_id) as conn:
        fill = (await _now(conn, engine, reads, account_id, now)).unknown_fills.get(ref)
        if fill is None:
            raise LedgerConflictError(f"the venue reports no unknown fill {ref}")
        action_id, _ = await _write(
            conn,
            principal,
            account_id,
            "external_fill",
            reauth_id,
            _foreign(fill),
            reason=reason,
            evidence=ref,
        )
        return action_id


def _foreign(fill: FillReport) -> tuple[_Entry, ...]:
    return tuple(
        _Entry(
            "adjustment",
            "external_trade" if leg.source == "fill" else "external_fee",
            leg.asset,
            leg.amount,
            "unmanaged",
            fill_ref(fill),
        )
        for leg in legs(fill)
    )


async def reclassify(
    engine: AsyncEngine,
    principal: Principal,
    account_id: str,
    *,
    asset: str,
    amount: Decimal,
    reason: str,
    reauth_id: UUID,
) -> int:
    """Make ``amount`` of what is unmanaged platform capital (K11). The balance stays."""
    async with _action(engine, principal, account_id) as conn:
        held = (await _booked(conn, account_id))["unmanaged"].get(asset, ZERO)
        if not _part_of(amount, held):
            raise LedgerConflictError(
                f"{amount:f} {asset} is not part of what is unmanaged, which is {held:f}"
            )
        pair = (
            _Entry("adjustment", "reclassified", asset, EXACT.minus(amount), "unmanaged"),
            _Entry("adjustment", "reclassified", asset, amount, "platform"),
        )
        action_id, _ = await _write(
            conn, principal, account_id, "reclassification", reauth_id, pair, reason=reason
        )
        return action_id


async def release(
    engine: AsyncEngine,
    reads: VenueReads,
    principal: Principal,
    account_id: str,
    freeze_id: int,
    *,
    reason: str,
    reauth_id: UUID,
    now: datetime,
) -> int:
    """End a freeze. Refused while its scope still has anything unexplained or unmanaged: all
    of the account's for an account freeze, the asset's for an asset freeze (K11)."""
    async with _action(engine, principal, account_id) as conn:
        found = {f.id: f for f in await open_freezes(conn, account_id)}.get(freeze_id)
        if found is None:
            raise LedgerConflictError(f"account {account_id} has no open freeze {freeze_id}")
        seen = await _now(conn, engine, reads, account_id, now)
        whole = found.scope == "account" or found.asset in seen.unbooked_assets
        left = [f for f in seen.findings if whole or f.asset == found.asset]
        if left:
            raise LedgerConflictError(
                "still unresolved: " + "; ".join(f"{f.reason}: {f.detail}" for f in left)
            )
        action_id, _ = await _write(
            conn,
            principal,
            account_id,
            "release",
            reauth_id,
            reason=reason,
            freeze_id=freeze_id,
            freeze_reason=found.reason,
        )
        await conn.execute(
            text(
                "UPDATE asset_ledger_freezes SET release_action_id = :act, "
                "released_at = clock_timestamp() WHERE id = :id"
            ),
            {"act": action_id, "id": freeze_id},
        )
        return action_id


# -- reports -----------------------------------------------------------------------------------


async def recent_entries(conn: AsyncConnection, account_id: str) -> list[Any]:
    """Newest first."""
    rows = await conn.execute(
        text(
            "SELECT e.id, e.asset, e.amount, e.source, e.cause, e.standing, e.fill_id, "
            "e.action_id, e.venue_ref, e.created_at, a.reason, a.evidence "
            "FROM asset_ledger_entries e LEFT JOIN asset_ledger_actions a ON a.id = e.action_id "
            "WHERE e.account_id = :a ORDER BY e.id DESC LIMIT :n"
        ),
        {"a": account_id, "n": ENTRY_LIMIT},
    )
    return list(rows)


async def last_check(conn: AsyncConnection, account_id: str) -> Any:
    return (
        await conn.execute(
            text("SELECT result, checked_at FROM asset_ledger_checks WHERE account_id = :a"),
            {"a": account_id},
        )
    ).one_or_none()
