"""Paper portfolio accounting (ADR 0010 §8, slice C).

Recorded fills become paper account snapshots, one per fill, in the order they were
recorded; ``mark`` revalues open positions at the close of the newest closed M5 bar. Both
write as the system principal ``paper-execution``, and the database trigger re-checks the
arithmetic of every snapshot. Risk keeps reading only the newest snapshot (ADR 0009 §5).

Nothing here trusts a figure from the intent beyond its stop distance: quantities, prices
and fees come from the venue's fills, and marks from stored candles.

``attribute`` reports fees and realised and unrealised PnL per strategy version and
instrument, from the fills and the newest marks. Every figure is simulated paper trading.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.service import Principal, PrincipalKind, audit
from app.contracts.intents import TradeIntent, parse_decision
from app.core import accounts
from app.execution.fill_model import ceil_to, floor_to
from app.execution.stops import protective_stop, raw_stop
from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.types import Interval
from app.risk.account import AccountState, Position, account_state, instrument_rules
from app.risk.service import RiskUnavailableError

SYSTEM_PRINCIPAL: Final = "paper-execution"
MARK_INTERVAL: Final = Interval.M5
MARK_LOOKBACK: Final = timedelta(days=1)
ENTRY_STEP: Final = Decimal("1e-12")  # the average entry price, rounded up
BASIS: Final = "simulated (paper)"


class AccountingError(Exception):
    """A fill cannot be applied to the account as it stands. Nothing is written; the
    account stays at its last good snapshot and goes stale, which blocks new entries."""


@dataclass(frozen=True)
class LedgerFill:
    fill_id: int
    version_id: int
    instrument: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    price: Decimal
    fee: Decimal
    filled_at: datetime
    account_id: str
    venue_profile: str


@dataclass(frozen=True)
class Applied:
    """The account after one fill or mark."""

    cash: Decimal
    positions: tuple[Position, ...]
    equity: Decimal
    high_water_mark: Decimal
    as_of: datetime


def _totals(
    prev: AccountState, cash: Decimal, positions: list[Position], as_of: datetime
) -> Applied:
    equity = cash + sum((p.value for p in positions), Decimal(0))
    return Applied(
        cash, tuple(positions), equity, max(prev.high_water_mark, equity), max(as_of, prev.as_of)
    )


def apply_fill(
    prev: AccountState,
    fill: LedgerFill,
    *,
    stop_distance_pct: Decimal | None,
    tick: Decimal,
    accounting_model: str,
) -> Applied:
    """The account after ``fill``. A buy opens or adds to the long, re-measuring its stop
    from the average entry; a sell reduces it, never below zero. The legacy account rounds
    the stop down to ``tick`` (A18). Any other rounds it up and keeps the exact price; if the
    approved distance cannot be represented the fill is booked all the same, with no stop
    price, and protection refuses it (design §6).
    The fill's instrument is marked at the fill price; other positions are untouched.

    ``as_of`` is the time of the oldest mark: with other positions open it stays where it
    was, so a fill never makes older marks look fresh."""
    held = next((p for p in prev.positions if p.instrument == fill.instrument), None)
    others = [p for p in prev.positions if p.instrument != fill.instrument]
    notional = fill.quantity * fill.price
    changed: Position | None
    if fill.side == "buy":
        if stop_distance_pct is None:
            raise AccountingError("a buy needs the stop distance of its intent")
        cash = prev.cash - notional - fill.fee
        if cash < 0:
            raise AccountingError(f"fill {fill.fill_id} costs more cash than the account holds")
        quantity = fill.quantity + (held.quantity if held else Decimal(0))
        cost = notional + (held.quantity * held.entry_price if held else Decimal(0))
        entry = ceil_to(cost / quantity, ENTRY_STEP)
        raw: Decimal | None = None
        stop: Decimal | None
        if accounting_model == accounts.LEGACY_MODEL:
            stop = floor_to(entry * (1 - stop_distance_pct / 100), tick)
            if stop <= 0:
                raise AccountingError(f"fill {fill.fill_id}: the stop rounds to zero")
        else:
            raw = raw_stop(entry, stop_distance_pct)
            stop = protective_stop(entry, raw, tick).price
        changed = Position(
            instrument=fill.instrument,
            quantity=quantity,
            entry_price=entry,
            stop_price=stop,
            mark_price=fill.price,
            stop_price_raw=raw,
        )
    else:
        if held is None or fill.quantity > held.quantity:
            raise AccountingError(f"fill {fill.fill_id} sells more than is held")
        cash = prev.cash + notional - fill.fee
        rest = held.quantity - fill.quantity
        changed = (
            held.model_copy(update={"quantity": rest, "mark_price": fill.price}) if rest else None
        )
    positions = sorted([*others, *([changed] if changed else [])], key=lambda p: p.instrument)
    as_of = prev.as_of if others else fill.filled_at
    return _totals(prev, cash, positions, as_of)


# -- attribution -------------------------------------------------------------------------------


@dataclass(frozen=True)
class VersionPnl:
    """One strategy version's paper trading in one instrument. ``unrealised`` is None
    when an open quantity has no mark."""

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
    unrealised: Decimal | None
    basis: str = BASIS

    @property
    def net(self) -> Decimal | None:
        """Realised plus unrealised, less fees."""
        return None if self.unrealised is None else self.realised + self.unrealised - self.fees


def attribute(
    account: accounts.Account, fills: Sequence[LedgerFill], marks: Mapping[str, Decimal]
) -> list[VersionPnl]:
    """Average-cost attribution of one account's fills, per (version, instrument), taken in
    the order given. Realised PnL is the sale price less the average cost, before fees; fees
    are reported on their own and subtracted in ``net``. Fills of another account, or of one
    version under two venue profiles, are refused."""
    books: dict[tuple[int, str], dict[str, Decimal]] = {}
    profiles: dict[int, str] = {}
    for f in fills:
        profile = profiles.setdefault(f.version_id, f.venue_profile)
        if (f.account_id, f.venue_profile) != (account.account_id, profile):
            raise accounts.MixedRecordsError(
                f"fill {f.fill_id} is of account {f.account_id} under {f.venue_profile}; it is "
                f"not combined with account {account.account_id} under {profile}"
            )
        b = books.setdefault(
            (f.version_id, f.instrument),
            {k: Decimal(0) for k in ("bought", "sold", "open", "cost", "fees", "realised")},
        )
        b["fees"] += f.fee
        if f.side == "buy":
            b["bought"] += f.quantity
            b["open"] += f.quantity
            b["cost"] += f.quantity * f.price
        else:
            if f.quantity > b["open"]:
                raise AccountingError(f"fill {f.fill_id} sells more than its version bought")
            average = b["cost"] / b["open"]
            b["sold"] += f.quantity
            b["realised"] += f.quantity * (f.price - average)
            b["cost"] -= f.quantity * average
            b["open"] -= f.quantity
    result = []
    for (version_id, instrument), b in sorted(books.items()):
        mark = marks.get(instrument)
        unrealised: Decimal | None
        if not b["open"]:
            unrealised = Decimal(0)
        elif mark is None:
            unrealised = None
        else:
            unrealised = b["open"] * mark - b["cost"]
        result.append(
            VersionPnl(
                account_id=account.account_id,
                accounting_model=account.accounting_model,
                venue_profile=profiles[version_id],
                version_id=version_id,
                instrument=instrument,
                bought=b["bought"],
                sold=b["sold"],
                open_quantity=b["open"],
                average_cost=b["cost"] / b["open"] if b["open"] else None,
                fees=b["fees"],
                realised=b["realised"],
                unrealised=unrealised,
            )
        )
    return result


# -- the database ------------------------------------------------------------------------------


async def system_principal(conn: AsyncConnection) -> Principal:
    row = (
        await conn.execute(
            text(
                "SELECT id, name FROM principals WHERE name = :n AND kind = 'system' "
                "AND disabled_at IS NULL"
            ),
            {"n": SYSTEM_PRINCIPAL},
        )
    ).one_or_none()
    if row is None:
        raise RuntimeError(f"system principal {SYSTEM_PRINCIPAL!r} is missing or disabled")
    return Principal(row.id, PrincipalKind.SYSTEM, row.name, frozenset())


def _ledger(row: Any) -> LedgerFill:
    return LedgerFill(
        fill_id=row.id,
        version_id=row.version_id,
        instrument=row.instrument,
        side=row.side,
        quantity=row.quantity,
        price=row.price,
        fee=row.fee,
        filled_at=row.filled_at,
        account_id=row.account_id,
        venue_profile=row.venue_profile,
    )


_LEDGER = (
    "SELECT f.id, f.quantity, f.price, f.fee, f.filled_at, o.version_id, o.instrument, "
    "o.side, o.decision_id, f.account_id, f.venue_profile "
    "FROM fills f JOIN orders o ON o.id = f.order_id "
    "WHERE o.account_id = :account ORDER BY f.id"
)
_UNAPPLIED = (
    "SELECT f.id, f.quantity, f.price, f.fee, f.filled_at, o.version_id, o.instrument, "
    "o.side, o.decision_id, f.account_id, f.venue_profile "
    "FROM fills f JOIN orders o ON o.id = f.order_id "
    "WHERE o.account_id = :account AND NOT EXISTS ("
    "SELECT 1 FROM paper_account_snapshots s WHERE s.fill_id = f.id) ORDER BY f.id LIMIT :n"
)


async def _stop_distance(conn: AsyncConnection, decision_id: int | None) -> Decimal | None:
    if decision_id is None:
        return None
    body = (
        await conn.execute(
            text("SELECT body FROM trade_decisions WHERE id = :d"), {"d": decision_id}
        )
    ).scalar_one()
    intent = parse_decision(body)
    if not isinstance(intent, TradeIntent) or intent.exit_policy is None:
        return None
    return intent.exit_policy.stop_loss.distance_pct


async def _insert(
    conn: AsyncConnection,
    account_id: str,
    principal: Principal,
    prev: AccountState,
    state: Applied,
    *,
    source: Literal["fill", "mark"],
    note: str,
    fill_id: int | None = None,
) -> None:
    # What a position does not have is left out: a legacy one is written as it always was.
    positions = [p.model_dump(mode="json", exclude_none=True) for p in state.positions]
    await conn.execute(
        text(
            "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
            "high_water_mark, positions, as_of, source, fill_id, note, principal_id) "
            "VALUES (:account, :q, :c, :e, :h, CAST(:p AS jsonb), :t, :s, :f, :n, :o)"
        ),
        {
            "account": account_id,
            "q": prev.quote_currency,
            "c": state.cash,
            "e": state.equity,
            "h": state.high_water_mark,
            "p": json.dumps(positions, sort_keys=True),
            "t": state.as_of,
            "s": source,
            "f": fill_id,
            "n": note,
            "o": principal.id,
        },
    )


async def apply_fills(conn: AsyncConnection, account_id: str, *, limit: int = 100) -> int:
    """Apply the account's recorded fills not yet in its balance, oldest first. Returns how many.
    Run inside a transaction: on any error nothing of the batch is kept."""
    await accounts.lock(conn, "paper_account", account_id)
    principal = await system_principal(conn)
    model = await accounts.accounting_model(conn, account_id)
    rows = (
        await conn.execute(
            text(_UNAPPLIED),
            {"account": account_id, "n": limit},
        )
    ).all()
    for row in rows:
        fill = _ledger(row)
        prev = await account_state(conn, account_id)
        rules = await instrument_rules(conn, fill.instrument, fill.filled_at)
        if rules is None:
            raise AccountingError(f"no venue rules for {fill.instrument} at the fill")
        distance = await _stop_distance(conn, row.decision_id) if fill.side == "buy" else None
        state = apply_fill(
            prev,
            fill,
            stop_distance_pct=distance,
            tick=rules.price_increment,
            accounting_model=model,
        )
        await _insert(
            conn,
            account_id,
            principal,
            prev,
            state,
            source="fill",
            note=f"fill {fill.fill_id}",
            fill_id=fill.fill_id,
        )
        await audit(
            conn,
            actor=principal.name,
            action="execution.fill_applied",
            payload={
                "account_id": account_id,
                "fill_id": fill.fill_id,
                "instrument": fill.instrument,
                "side": fill.side,
                "quantity": format(fill.quantity, "f"),
                "price": format(fill.price, "f"),
                "fee": format(fill.fee, "f"),
                "cash": format(state.cash, "f"),
            },
        )
    return len(rows)


async def mark(conn: AsyncConnection, account_id: str, *, now: datetime) -> AccountState | None:
    """Revalue every open position of the account at the close of its newest closed M5 bar. Writes
    nothing, and so lets the account go stale, unless every position has a bar newer than
    the snapshot's ``as_of``: a missing price is never filled in."""
    await accounts.lock(conn, "paper_account", account_id)
    prev = await account_state(conn, account_id)
    if not prev.positions:
        return None
    marked, times = [], []
    for p in prev.positions:
        iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=p.instrument)
        bars = (
            []
            if iid is None
            else await repo.get_candles(
                conn,
                iid,
                MARK_INTERVAL,
                now - MARK_LOOKBACK,
                now - MARK_INTERVAL.delta + timedelta(microseconds=1),
            )
        )
        if not bars:
            return None
        marked.append(p.model_copy(update={"mark_price": bars[-1].close}))
        times.append(bars[-1].close_time)
    as_of = min(times)
    if as_of <= prev.as_of:
        return None
    state = _totals(prev, prev.cash, marked, as_of)
    principal = await system_principal(conn)
    await _insert(conn, account_id, principal, prev, state, source="mark", note="mark")
    return await account_state(conn, account_id)


async def ledger(conn: AsyncConnection, account_id: str) -> list[LedgerFill]:
    rows = await conn.execute(text(_LEDGER), {"account": account_id})
    return [_ledger(r) for r in rows]


async def pnl_by_version(conn: AsyncConnection) -> list[VersionPnl]:
    """Attribution from every recorded fill. Each account's fills are attributed on their
    own, at the marks of that account's newest snapshot, and every row names its account."""
    rows: list[VersionPnl] = []
    for account in await accounts.registered(conn):
        try:
            state = await account_state(conn, account.account_id)
        except RiskUnavailableError:
            marks: dict[str, Decimal] = {}  # no readable account: open lots show no mark
        else:
            marks = {p.instrument: p.mark_price for p in state.positions}
        rows += attribute(account, await ledger(conn, account.account_id), marks)
    return sorted(rows, key=lambda r: (r.version_id, r.instrument))
