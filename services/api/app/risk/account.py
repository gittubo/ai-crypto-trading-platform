"""Trusted paper account state and instrument rules (ADR 0009 §5).

The account is an append-only list of snapshots. Each one holds cash, equity, the
high-water mark and the open positions, valued at marks taken at ``as_of``. Risk sizes
only from the newest snapshot, and never from anything an intent or a model says about the
account.

Until M7 the only writer is the owner's deposit. Deposits are re-authenticated by the API,
checked here and again by a database trigger, which also checks the arithmetic. Loading
fails closed: a missing, unparseable, inconsistent or stale snapshot raises
``RiskUnavailableError``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Final

from pydantic import AfterValidator, Field, PlainSerializer, ValidationError, model_validator
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, audit
from app.contracts.intents import Dec, Instrument, UtcTime, _Model
from app.core import accounts
from app.market_data import repository as market_repo
from app.market_data.ingest import PROVIDER
from app.market_data.types import InstrumentRules
from app.risk.policy import MAX_NOTIONAL, Currency, Notional, _at_most_places
from app.risk.service import RiskUnavailableError

MAX_NOTE: Final = 2000
MAX_POSITIONS: Final = 50

Money = Annotated[Dec, Field(ge=0, le=MAX_NOTIONAL), _at_most_places(18)]
Price = Annotated[Dec, Field(gt=0, le=MAX_NOTIONAL), _at_most_places(18)]
Quantity = Annotated[Dec, Field(gt=0, le=MAX_NOTIONAL), _at_most_places(18)]


def _exact(value: Decimal) -> Decimal:
    """``value`` without trailing zeros, but with every other digit. ``Dec`` keeps 28, which
    could round an exact stop price down."""
    if not value.is_finite():
        raise ValueError("must be a finite number")
    digits = format(value, "f")
    return Decimal(digits.rstrip("0").rstrip(".") if "." in digits else digits)


ExactPrice = Annotated[
    Decimal,
    AfterValidator(_exact),
    PlainSerializer(lambda d: format(d, "f"), return_type=str, when_used="json"),
    Field(gt=0, le=MAX_NOTIONAL),
]


class AccountConflictError(Exception):
    """The deposit does not fit the account as it stands."""


class Position(_Model):
    """An open long spot position, valued at ``mark_price``.

    A position of a ``protective_halt`` account carries ``stop_price_raw``, its exact stop
    before rounding to the tick, and has no ``stop_price`` when the approved distance cannot
    be represented (design §6). ``stop_price`` is the one booked with the fill: if the venue's
    tick grows afterwards, protection finds that and blocks entries, and this stays. A legacy
    position always has a stop price and no raw one."""

    instrument: Instrument
    quantity: Quantity
    entry_price: Price
    stop_price: Price | None = None
    mark_price: Price
    stop_price_raw: ExactPrice | None = None

    @model_validator(mode="after")
    def _has_a_stop(self) -> Position:
        if self.stop_price is None and self.stop_price_raw is None:
            raise ValueError(f"the position in {self.instrument} has no stop price")
        return self

    @property
    def base_asset(self) -> str:
        return self.instrument.split("-")[0]

    @property
    def value(self) -> Decimal:
        return self.quantity * self.mark_price

    @property
    def unit_risk(self) -> Decimal:
        """What one unit loses from the mark if the stop is hit; nothing once the stop is at
        or above the mark (it would already have triggered). Without a stop price, all of it."""
        return max(self.mark_price - (self.stop_price or Decimal(0)), Decimal(0))

    @property
    def open_risk(self) -> Decimal:
        return self.quantity * self.unit_risk


class AccountState(_Model):
    snapshot_id: Annotated[int, Field(ge=1)]
    quote_currency: Currency
    cash: Money
    equity: Money
    high_water_mark: Annotated[Dec, Field(gt=0, le=MAX_NOTIONAL), _at_most_places(18)]
    positions: Annotated[list[Position], Field(max_length=MAX_POSITIONS)]
    as_of: UtcTime

    @model_validator(mode="after")
    def _adds_up(self) -> AccountState:
        instruments = [p.instrument for p in self.positions]
        if len(set(instruments)) != len(instruments):
            raise ValueError("one position per instrument")
        foreign = [i for i in instruments if i.split("-")[1] != self.quote_currency]
        if foreign:
            raise ValueError(f"positions not quoted in {self.quote_currency}: {foreign}")
        if self.equity != self.cash + sum((p.value for p in self.positions), Decimal(0)):
            raise ValueError("equity must equal cash plus the positions at their marks")
        if self.high_water_mark < self.equity:
            raise ValueError("the high-water mark may not be below equity")
        return self

    def exposure(self, base_asset: str) -> Decimal:
        """Value of the positions in ``base_asset``, at their marks."""
        return sum((p.value for p in self.positions if p.base_asset == base_asset), Decimal(0))

    @property
    def open_risk(self) -> Decimal:
        return sum((p.open_risk for p in self.positions), Decimal(0))


class _Deposit(_Model):
    amount: Notional
    quote_currency: Currency


_SELECT = """
    SELECT id, quote_currency, cash, equity, high_water_mark, positions, as_of
    FROM paper_account_snapshots WHERE account_id = :account ORDER BY id DESC LIMIT 1
"""


def _parse(row: Any) -> AccountState:
    try:
        return AccountState.model_validate(
            {
                "snapshot_id": row.id,
                "quote_currency": row.quote_currency,
                "cash": row.cash,
                "equity": row.equity,
                "high_water_mark": row.high_water_mark,
                "positions": row.positions,
                "as_of": row.as_of,
            }
        )
    except ValidationError as exc:
        errors = "; ".join(e["msg"] for e in exc.errors()[:3])
        raise RiskUnavailableError("invalid_account", f"snapshot {row.id}: {errors}") from exc


async def account_state(
    conn: AsyncConnection,
    account_id: str,
    *,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
) -> AccountState:
    """The account's newest snapshot, verified. With ``max_age_seconds`` (the policy's), a snapshot
    holding positions must be younger than that at ``now``. Cash alone needs no prices, so a
    cash-only account does not go stale."""
    row = (await conn.execute(text(_SELECT), {"account": account_id})).one_or_none()
    if row is None:
        raise RiskUnavailableError("no_account", "the owner has not funded the paper account")
    state = _parse(row)
    if max_age_seconds is not None and state.positions:
        if now is None:
            raise ValueError("now is required with max_age_seconds")
        if now - state.as_of > timedelta(seconds=max_age_seconds):
            raise RiskUnavailableError(
                "stale_account",
                f"positions valued at {state.as_of.isoformat()}, older than {max_age_seconds}s",
            )
    return state


async def load_account_state(
    engine: AsyncEngine,
    account_id: str,
    *,
    now: datetime | None = None,
    max_age_seconds: int | None = None,
) -> AccountState:
    """``account_state`` on its own connection; a database failure is a
    ``RiskUnavailableError`` too."""
    try:
        async with engine.connect() as conn:
            return await account_state(conn, account_id, now=now, max_age_seconds=max_age_seconds)
    except (DBAPIError, OSError) as exc:
        raise RiskUnavailableError("database_unavailable", type(exc).__name__) from exc


async def deposit(
    conn: AsyncConnection,
    principal: Principal,
    *,
    account_id: str,
    amount: Decimal,
    quote_currency: str,
    note: str,
    now: datetime,
) -> AccountState:
    """Add paper cash to the legacy account. An account with an asset ledger is funded by its
    enrolment instead, which records the money there too (plan PH-4)."""
    if await accounts.accounting_model(conn, account_id) != accounts.LEGACY_MODEL:
        raise AccountConflictError(f"account {account_id} is funded by its enrolment")
    return await add_cash(
        conn,
        principal,
        account_id=account_id,
        amount=amount,
        quote_currency=quote_currency,
        note=note,
        now=now,
    )


async def add_cash(
    conn: AsyncConnection,
    principal: Principal,
    *,
    account_id: str,
    amount: Decimal,
    quote_currency: str,
    note: str,
    now: datetime,
) -> AccountState:
    """The balance after ``amount`` more cash, for ``deposit`` and the ledger's enrolment. The
    amount raises cash, equity and the high-water mark alike. Owner only; the API
    re-authenticates first, and the trigger checks the owner and the sums."""
    if not principal.is_owner:
        raise PermissionError("only the owner may fund the paper account")
    note = note.strip()
    if not 1 <= len(note) <= MAX_NOTE:
        raise ValueError(f"a note of 1 to {MAX_NOTE} characters is required")
    checked = _Deposit.model_validate({"amount": amount, "quote_currency": quote_currency})
    amount, quote_currency = checked.amount, checked.quote_currency

    await accounts.lock(conn, "paper_account", account_id)
    if await accounts.entries_state(conn, account_id) == accounts.INERT:
        raise AccountConflictError(f"account {account_id} takes no balance until it is enabled")
    registered = await accounts.quote_currency(conn, account_id)
    if registered is not None and registered != quote_currency:
        raise AccountConflictError(f"account {account_id} is in {registered}")
    row = (await conn.execute(text(_SELECT), {"account": account_id})).one_or_none()
    if row is None:
        cash = equity = hwm = amount
    else:
        prev = _parse(row)
        if prev.quote_currency != quote_currency:
            raise AccountConflictError(f"the account is in {prev.quote_currency}")
        if prev.positions:
            raise AccountConflictError("deposits wait until every position is closed")
        cash, equity, hwm = prev.cash + amount, prev.equity + amount, prev.high_water_mark + amount
    if cash > MAX_NOTIONAL:
        raise AccountConflictError(f"the balance may not exceed {MAX_NOTIONAL:f}")

    await conn.execute(
        text(
            "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
            "high_water_mark, positions, as_of, source, amount, note, principal_id) "
            "VALUES (:account, :q, :c, :e, :h, '[]'::jsonb, :t, 'deposit', :a, :n, :p)"
        ),
        {
            "account": account_id,
            "q": quote_currency,
            "c": cash,
            "e": equity,
            "h": hwm,
            "t": now,
            "a": amount,
            "n": note,
            "p": principal.id,
        },
    )
    await audit(
        conn,
        actor=principal.name,
        action="risk.account_deposit",
        payload={
            "account_id": account_id,
            "amount": format(amount, "f"),
            "quote_currency": quote_currency,
            "cash": format(cash, "f"),
            "note": note,
        },
    )
    return await account_state(conn, account_id)


async def instrument_rules(
    conn: AsyncConnection, instrument: str, at: datetime
) -> InstrumentRules | None:
    """The venue rules for ``instrument`` in force at ``at``, as last synced from the
    provider; None if the instrument or its rules are unknown (callers refuse to size)."""
    iid = await market_repo.get_instrument_id(conn, provider=PROVIDER, symbol=instrument)
    return None if iid is None else await market_repo.rules_at(conn, iid, at)


async def daily_baseline(conn: AsyncConnection, account_id: str, now: datetime) -> Decimal:
    """The equity the account's loss of the day is measured from: its equity at 00:00 UTC, plus
    the money deposited since, so new money neither counts as a gain nor hides a loss."""
    day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    row = (
        await conn.execute(
            text(
                """
                SELECT
                  (SELECT equity FROM paper_account_snapshots
                   WHERE account_id = :account AND as_of <= :start
                   ORDER BY as_of DESC, id DESC LIMIT 1) AS opening,
                  (SELECT coalesce(sum(amount), 0) FROM paper_account_snapshots
                   WHERE account_id = :account AND source = 'deposit'
                     AND as_of > :start AND as_of <= :now) AS deposited
                """
            ),
            {"account": account_id, "start": day_start, "now": now},
        )
    ).one()
    return Decimal(row.opening or 0) + Decimal(row.deposited)
