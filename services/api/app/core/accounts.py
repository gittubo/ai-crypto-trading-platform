"""The paper accounts (plan revision 1.43; migration 0039).

``legacy`` is the account that existed before accounts were told apart. It keeps its own
accounting and takes no new strategy version. ``protective_halt`` is the account every new
version is bound to; it cannot trade until the owner enables it, which nothing here does.
A version, and every record made for it, stays in one account for good.

Whether an account may open positions is its ``entries_state`` (migration 0040). The checks
here let callers refuse in good order; the database refuses on its own account.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core import account_ids

LEGACY: Final = account_ids.LEGACY
PROTECTIVE_HALT: Final = "protective_halt"

# The accounting model of the account of the same name, the only one with that model.
LEGACY_MODEL: Final = "legacy"

LEGACY_PROFILE: Final = "legacy_paper"
CONSERVATIVE_PROFILE: Final = "conservative"
ATOMIC_OCO_PROFILE: Final = "atomic_oco"
# What a new version may trade under. ``atomic_oco`` is research only, and chosen explicitly.
NewProfile = Literal["conservative", "atomic_oco"]

OPEN: Final = "open"
INERT: Final = "inert"
# The steps of an entry pause (A17-a), in order.
PAUSED: Final = ("engaged", "draining", "in_force")


@dataclass(frozen=True)
class Account:
    """What every report on an account's trading names (D-A11)."""

    account_id: str
    accounting_model: str


async def registered(conn: AsyncConnection) -> list[Account]:
    """Every registered account, in the order of its id."""
    rows = await conn.execute(
        text("SELECT account_id, accounting_model FROM paper_accounts ORDER BY account_id")
    )
    return [Account(r.account_id, r.accounting_model) for r in rows]


def scoped(account_id: str, key: str) -> str:
    """The dedupe key of an alert about one account's trading. The legacy account's keys stay
    as they always were, so an open alert is never raised twice nor an acknowledged one lost
    (plan M9); any other account's name it, and no key of the legacy account starts so."""
    return key if account_id == LEGACY else f"account:{account_id}:{key}"


def of_key(key: str) -> str:
    """The account whose alert has the ``scoped`` key ``key``."""
    return key.split(":")[1] if key.startswith("account:") else LEGACY


def about(account_id: str, subject: str) -> str:
    """An alert's subject, naming the account unless it is the legacy one."""
    return subject if account_id == LEGACY else f"account {account_id}: {subject}"


class MixedRecordsError(ValueError):
    """Results of different accounts or venue profiles, which are never combined."""


@dataclass(frozen=True, order=True)
class Label:
    """What a paper record was made under."""

    account_id: str
    venue_profile: str
    profile_version: int

    def __str__(self) -> str:
        return f"account {self.account_id}, {self.venue_profile} version {self.profile_version}"


def only(labels: Iterable[Label]) -> Label | None:
    """The one label all of a result's records have; None without records. Records that
    differ are refused, not combined (D-A11, T70)."""
    found = sorted(set(labels))
    if len(found) > 1:
        raise MixedRecordsError(f"not combined: {'; '.join(map(str, found))}")
    return found[0] if found else None


# The locks each account holds on its own, in the order they are taken (D-A8).
Lock = Literal["asset_ledger", "risk_checks", "orders_sell", "paper_account", "paper_venue"]


async def lock(conn: AsyncConnection, name: Lock, account_id: str) -> None:
    """Take the account's ``name`` lock until this transaction ends. The database function is
    the one the triggers use, so both sides always mean the same lock."""
    await conn.execute(text("SELECT paper_lock(:n, :a)"), {"n": name, "a": account_id})


def profile_note(venue_profile: str) -> str | None:
    """What a report on results under the profile must say of them (design §11)."""
    if venue_profile == ATOMIC_OCO_PROFILE:
        return (
            "atomic_oco is a research profile that represents no particular exchange: these "
            "results are not evidence about the venue live trading will use"
        )
    return None


def default_profile(accounting_model: str) -> str:
    """The venue profile of what belongs to an account but to none of its orders."""
    return LEGACY_PROFILE if accounting_model == "legacy" else CONSERVATIVE_PROFILE


async def accounting_model(conn: AsyncConnection, account_id: str) -> str:
    """How the account is accounted for. Raises for an account that is not registered."""
    return str(
        (
            await conn.execute(
                text("SELECT accounting_model FROM paper_accounts WHERE account_id = :a"),
                {"a": account_id},
            )
        ).scalar_one()
    )


async def quote_currency(conn: AsyncConnection, account_id: str) -> str | None:
    """The currency the account is registered in; None for the legacy account, whose
    currency is that of its first deposit."""
    currency: str | None = await conn.scalar(
        text("SELECT quote_currency FROM paper_accounts WHERE account_id = :a"), {"a": account_id}
    )
    return currency


async def entries_state(conn: AsyncConnection, account_id: str) -> str:
    """The account's ``entries_state``, locked: until this transaction ends the state
    cannot move, so what is written on the strength of it is written before any pause."""
    return str(
        (
            await conn.execute(
                text("SELECT entries_state FROM paper_accounts WHERE account_id = :a FOR SHARE"),
                {"a": account_id},
            )
        ).scalar_one()
    )


async def entries_states(conn: AsyncConnection) -> dict[str, str]:
    """Every account's ``entries_state``, unlocked: for reports, never for a decision."""
    rows = await conn.execute(text("SELECT account_id, entries_state FROM paper_accounts"))
    return {r.account_id: r.entries_state for r in rows}


async def paused_since(conn: AsyncConnection) -> dict[str, datetime]:
    """When each paused account's pause was engaged."""
    rows = await conn.execute(
        text("SELECT account_id, created_at FROM paper_account_events WHERE to_state = 'engaged'")
    )
    return {r.account_id: r.created_at for r in rows}


def pause_label(since: datetime | None) -> str | None:
    """What every report on a version of a paused account carries (A17-c b)."""
    return None if since is None else f"entries paused (A17) since {since:%Y-%m-%d}"


async def version_account(conn: AsyncConnection, version_id: int) -> str:
    return str(
        (
            await conn.execute(
                text("SELECT account_id FROM strategy_versions WHERE id = :v"), {"v": version_id}
            )
        ).scalar_one()
    )


async def entries_closed(conn: AsyncConnection, version_id: int) -> str | None:
    """Why the version may open no position, or None if its account's entries are open.
    Locks the state as ``entries_state`` does."""
    account = await version_account(conn, version_id)
    state = await entries_state(conn, account)
    if state == OPEN:
        return None
    if state in PAUSED:
        return f"entries of account {account} are paused (A17, {state})"
    return f"account {account} is not enabled ({state})"
