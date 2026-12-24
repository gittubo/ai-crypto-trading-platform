"""The asset ledger against PostgreSQL (plan PH-4: T1 to T3, T8, T9, T53, T79, T98, T99, T103,
T133). The account is the test-only second one (M8), its money labelled as test money."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.service import Principal, Scope
from app.core import accounts
from app.execution import asset_ledger
from app.execution.adapter import OrderOutcomeUnknownError
from app.execution.asset_ledger import Checked, LedgerConflictError, NoLedgerError
from app.execution.cycle import ExecutionCycle
from app.execution.ledger_identity import legs
from app.execution.paper import PaperVenue
from app.execution.paper_reads import PAPER_SKEW, PaperReads
from app.execution.venue_reads import (
    AssetBalance,
    BalanceNotReportedError,
    Balances,
    FillReport,
    InconsistentVenueError,
    Reading,
    Transfer,
)
from app.execution.worker import cycle_for
from app.risk import account, alerts, kill_switch
from app.risk.kill_switch import trading_gate
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import (
    TEST_DATABASE_URL,
    alembic_config,
    forget_ledger,
    migrate_to_empty,
    requires_db,
)
from tests.execution.faults import Faults
from tests.execution.test_capabilities import schema
from tests.execution.test_executor import FIRST_BAR, Clock, bars, m5
from tests.execution.test_paper_accounts import other
from tests.execution.test_paper_venue import request
from tests.execution.test_reconcile import FILLED_AT, LATER, Lying, lying, open_alerts
from tests.execution.test_two_venues import (
    BUY,
    approved,
    book,
    cids,
    cycle,
    desk,
    holding,
    on_engine,
    reconciler,
)
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, owner_of, principal_of, unguarded
from tests.risk.test_two_accounts import (
    LEGACY,
    NEW,
    SECOND,
    balance,
    enrol_for,
    open_second,
    proof_for,
    publish_for,
    two,
    venue_cash,
)

__all__ = ["approved", "holding", "two"]
pytestmark = requires_db
UNIT = Decimal("0.00000001")
TABLES = (
    "asset_ledger_actions",
    "asset_ledger_entries",
    "asset_ledger_freezes",
    "asset_ledger_checks",
)


def reads(engine: AsyncEngine, faults: Faults | None = None) -> PaperReads:
    return PaperReads(engine, clock_skew_max=PAPER_SKEW, now=Clock(LATER), faults=faults)


def off_by(**changes: str) -> Faults:
    """A venue whose balances differ from its own book: what a movement outside it does."""

    def alter(found: Balances) -> Balances:
        held = dict(found.by_asset)
        for asset, change in changes.items():
            was = held.get(asset, AssetBalance(asset, free=Decimal(0), locked=Decimal(0)))
            held[asset] = replace(was, free=was.free + Decimal(change))
        return replace(found, by_asset=held)

    return Faults(answer={"balances": alter})


def checked(env: REnv, faults: Faults | None = None, account: str = SECOND) -> Checked:
    async def go(engine: AsyncEngine) -> Checked:
        return await asset_ledger.check(engine, reads(engine, faults), account, now=LATER)

    found: Checked = on_engine(env, go)
    return found


def frozen(env: REnv, account: str = SECOND) -> set[tuple[str, str, str | None]]:
    rows = _run(lambda c: asset_ledger.open_freezes(c, account), env.url)
    return {(f.reason, f.scope, f.asset) for f in rows}


def owner_does(env: REnv, name: str, faults: Faults | None = None, **over: Any) -> int:
    """One of the owner's actions on the second account, with a fresh proof."""
    fields: dict[str, Any] = {"reason": "test", "reauth_id": proof_for(env)} | over
    who = fields.pop("who", None) or owner_of(env)
    account = fields.pop("account", SECOND)
    if name != "reclassify":
        fields.setdefault("now", LATER)

    async def go(engine: AsyncEngine) -> int:
        venue = () if name in ("reclassify", "enrol") else (reads(engine, faults),)
        done: int = await getattr(asset_ledger, name)(engine, *venue, who, account, **fields)
        return done

    result: int = on_engine(env, go)
    return result


def moves(env: REnv, asset: str, amount: str, cause: str, faults: Faults, **over: Any) -> int:
    fields: dict[str, Any] = {"standing": "platform", "evidence": "statement 1"} | over
    return owner_does(
        env, "record_movement", faults, asset=asset, amount=Decimal(amount), cause=cause, **fields
    )


def release_all(env: REnv, faults: Faults | None = None) -> None:
    for f in _run(lambda c: asset_ledger.open_freezes(c, SECOND), env.url):
        owner_does(env, "release", faults, freeze_id=f.id)


def ledger(env: REnv, *columns: str) -> list[tuple[Any, ...]]:
    names = ", ".join(columns)
    rows = env.sql(f"SELECT {names} FROM asset_ledger_entries ORDER BY id")  # noqa: S608
    return [tuple(r) for r in rows]


def sums(env: REnv) -> dict[str, Decimal]:
    rows = env.sql("SELECT asset, sum(amount) AS s FROM asset_ledger_entries GROUP BY asset")
    return {r.asset: r.s for r in rows}


def console_buy(env: REnv) -> str:
    """Somebody buys at the venue itself, with an id the platform never made."""

    async def place(engine: AsyncEngine) -> None:
        await PaperVenue(engine, SECOND, now=Clock(CHECK_AT)).place(
            request(client_order_id=other(1), **BUY)
        )

    async def match(engine: AsyncEngine) -> None:
        await PaperVenue(engine, SECOND, now=Clock(FILLED_AT)).match()

    on_engine(env, place)
    bars(env, m5(FIRST_BAR, price="99"))
    on_engine(env, match)
    fill = env.sql("SELECT venue_fill_id FROM paper_venue_fills").scalar_one()
    return f"fill:{other(1)}:{fill}"


# -- the identity in a pass -------------------------------------------------------------------


def test_every_pass_checks_the_ledger_and_a_normal_trade_is_exact(holding: REnv) -> None:
    """Entry, fees and a working stop, at a venue the legacy account trades on as well."""
    assert frozen(holding) == set()
    assert holding.sql("SELECT account_id, result FROM asset_ledger_checks").all() == [
        (SECOND, "exact")
    ]
    fill = holding.sql("SELECT * FROM fills WHERE account_id = :a", a=SECOND).one()
    assert ledger(holding, "source", "cause", "asset", "amount", "standing") == [
        ("enrolment", "opening_balance", "USD", Decimal(4000), "platform"),
        ("fill", "trade", "BTC", fill.quantity, "platform"),
        ("fill", "trade", "USD", -fill.quantity * fill.price, "platform"),
        ("fee", "quote_fee", "USD", -fill.fee, "platform"),
    ]


def test_a_fill_the_venue_made_and_we_have_not_booked_is_no_difference(approved: REnv) -> None:
    cycle(approved)
    bars(approved, m5(FIRST_BAR))

    async def match(engine: AsyncEngine) -> None:
        await PaperVenue(engine, SECOND, now=Clock(FILLED_AT)).match()

    on_engine(approved, match)
    assert approved.sql("SELECT count(*) FROM fills").scalar_one() == 0
    assert checked(approved).result == "exact"
    assert sums(approved) == {"USD": Decimal(4000)}


@pytest.mark.parametrize(
    ("asset", "scope"), [("BTC", "asset"), ("ETH", "asset"), ("USD", "account")]
)
def test_one_unit_of_any_asset_freezes_it(holding: REnv, asset: str, scope: str) -> None:
    """T2 and the scope: cash freezes the account."""
    result = checked(holding, off_by(**{asset: str(UNIT)}))
    assert result.result == "frozen" and len(result.opened) == 1
    assert frozen(holding) == {("unexplained_difference", scope, asset)}
    alert = next(a for a in open_alerts(holding) if a.kind == "ledger_freeze")
    assert alert.halts is False and alert.dedupe_key.startswith(f"account:{SECOND}:ledger:")
    # The same difference again opens nothing new, and its going away releases nothing.
    assert checked(holding, off_by(**{asset: str(UNIT)})).opened == ()
    again = checked(holding)
    assert (again.result, again.findings) == ("frozen", ())


def test_a_freeze_covers_its_asset_or_the_account(two: REnv) -> None:
    def covers() -> tuple[bool, bool]:
        found = _run(lambda c: asset_ledger.frozen(c, SECOND), two.url)
        return found.covers("BTC-USD"), found.covers("ETH-USD")

    assert covers() == (False, False)
    checked(two, off_by(BTC="1"))
    assert covers() == (True, False)
    checked(two, off_by(USD="1"))
    assert covers() == (True, True)


def test_a_freeze_never_reaches_the_legacy_account(holding: REnv) -> None:
    checked(holding, off_by(USD="1"))
    assert on_engine(holding, trading_gate).halt is None
    with pytest.raises(NoLedgerError):
        checked(holding, account=LEGACY)
    assert frozen(holding, LEGACY) == set()
    for table in TABLES:
        found = holding.sql(f"SELECT DISTINCT account_id FROM {table}").scalars().all()  # noqa: S608
        assert found == [SECOND], table


def test_an_incomplete_report_is_a_failure_and_not_a_zero(two: REnv) -> None:
    partial = Faults(answer={"balances": lambda b: replace(b, complete=False)})
    with pytest.raises(BalanceNotReportedError):
        checked(two, partial)
    unread = Faults(answer={"balances": lambda b: replace(b, unreported=frozenset({"USD"}))})
    with pytest.raises(BalanceNotReportedError):
        checked(two, unread)
    assert frozen(two) == set()


def unread() -> Faults:
    return Faults(answer={"balances": lambda b: replace(b, complete=False)})


@pytest.mark.parametrize("missing", [True, False])
def test_a_ledger_that_cannot_be_checked_has_its_own_alert(two: REnv, missing: bool) -> None:
    async def go(engine: AsyncEngine) -> Exception | None:
        d = desk(engine, SECOND, LATER)
        d.reads = None if missing else reads(engine, unread())
        return (await reconciler(d).run()).unchecked

    assert isinstance(on_engine(two, go), RuntimeError if missing else BalanceNotReportedError)
    assert [(a.kind, a.halts) for a in open_alerts(two)] == [("ledger_unchecked", False)]


def test_an_unchecked_ledger_stops_new_orders_in_its_own_account_only(approved: REnv) -> None:
    """What is held there still gets its stop; the legacy account trades on."""

    def broken_cycle(at: Any) -> None:
        async def go(engine: AsyncEngine) -> None:
            desks = [desk(engine, n, at) for n in (LEGACY, SECOND)]
            desks[1].reads = reads(engine, unread())
            await ExecutionCycle(desks).run()

        with pytest.raises(BalanceNotReportedError):
            on_engine(approved, go)

    broken_cycle(CHECK_AT)
    assert [p for p, _ in book(approved, LEGACY)] == ["decision"]
    assert book(approved, SECOND) == []
    assert on_engine(approved, trading_gate).halt is None
    cycle(approved)
    assert [p for p, _ in book(approved, SECOND)] == ["decision"]
    bars(approved, m5(FIRST_BAR))
    broken_cycle(FILLED_AT)
    for account_id in (LEGACY, SECOND):
        assert [p for p, _ in book(approved, account_id)] == ["decision", "stop"]


class Lost(Lying):
    """A venue that never gets the order, and does not say so."""

    async def place(self, request: Any) -> Any:
        raise OrderOutcomeUnknownError("timeout")


def test_a_lost_buy_is_not_sent_again_before_the_ledger_is_checked(approved: REnv) -> None:
    def cycled(adapter: Any = None, balances: Any = None) -> None:
        async def go(engine: AsyncEngine) -> None:
            d = desk(engine, SECOND, CHECK_AT, *([adapter] if adapter else []))
            if balances is not None:
                d.reads = reads(engine, balances)
            await ExecutionCycle([d]).run()

        on_engine(approved, go)

    at_venue = "SELECT count(*) FROM paper_venue_orders"
    cycled(Lost(None))  # type: ignore[arg-type]
    assert book(approved, SECOND) == [("decision", "unknown")]
    with pytest.raises(BalanceNotReportedError):
        cycled(balances=unread())
    assert book(approved, SECOND) == [("decision", "unknown")]
    assert approved.sql(at_venue).scalar_one() == 0
    cycled()  # checked, so it goes out in the same pass
    assert book(approved, SECOND) == [("decision", "open")]
    assert approved.sql(at_venue).scalar_one() == 1


class Racing(Lying):
    """A venue that fills the order between the two reads of a sync."""

    async def fills(self, client_order_id: str) -> Any:
        found = await self.inner.fills(client_order_id)
        await self.inner.match()
        return found


def test_our_own_last_fill_arriving_during_a_sync_is_no_difference(approved: REnv) -> None:
    """The order closes here before its last fill is booked. The next pass books it."""
    cycle(approved)
    bars(approved, m5(FIRST_BAR))
    (cid,) = cids(approved, "orders", SECOND)

    async def race(engine: AsyncEngine) -> None:
        d = desk(engine, SECOND, FILLED_AT, Racing(None))  # type: ignore[arg-type]
        await d.executor.sync(cid)

    on_engine(approved, race)
    assert book(approved, SECOND) == [("decision", "filled")]
    count = "SELECT count(*) FROM fills WHERE account_id = :a"
    assert approved.sql(count, a=SECOND).scalar_one() == 0
    assert checked(approved).result == "exact"

    async def again(engine: AsyncEngine) -> Any:
        return await reconciler(desk(engine, SECOND, FILLED_AT)).run()

    assert on_engine(approved, again).findings == ()
    assert approved.sql(count, a=SECOND).scalar_one() == 1
    assert checked(approved).result == "exact"
    assert len(ledger(approved, "id")) == 4


def test_a_freeze_widens_when_its_asset_becomes_cash(two: REnv) -> None:
    checked(two, off_by(BTC="1"))
    two.sql(
        "INSERT INTO market_instruments SELECT (jsonb_populate_record(m, jsonb_build_object("
        "'id', 999, 'provider_symbol', 'ETH-BTC'))).* FROM market_instruments m "
        "WHERE provider_symbol = 'ETH-USD'"
    )
    assert len(checked(two, off_by(BTC="1")).opened) == 1
    assert {(s, a) for _, s, a in frozen(two)} == {("asset", "BTC"), ("account", "BTC")}


def test_an_asset_with_an_odd_name_is_frozen_and_can_be_explained(two: REnv) -> None:
    name = "1000000MOG.locked"
    checked(two, off_by(**{name: "1", "BTC": "1", "X": "1"}))
    assert {a for _, _, a in frozen(two)} == {name, "BTC", "X"}
    for asset in (name, "X"):
        moves(two, asset, "1", "other", off_by(**{name: "1", "X": "1"}))


def test_the_worker_checks_the_real_new_account(two: REnv) -> None:
    async def go(engine: AsyncEngine) -> ExecutionCycle:
        made = await cycle_for(engine, None)
        for d in made.desks:
            if d.reads is not None:
                await reconciler(d).run()
        return made

    desks = {d.account_id: d.reads for d in on_engine(two, go).desks}
    assert set(desks) == {LEGACY, NEW, SECOND} and None not in desks.values()
    rows = two.sql("SELECT account_id, result FROM asset_ledger_checks ORDER BY account_id").all()
    assert rows == [(NEW, "exact"), (SECOND, "exact")]
    assert two.sql("SELECT count(*) FROM asset_ledger_entries WHERE account_id = :a", a=NEW)


@pytest.mark.parametrize("who", ["check", "owner"])
def test_a_check_and_the_owners_actions_wait_for_each_other(two: REnv, who: str) -> None:
    """Or an action could fall between what a check reads and what it writes."""
    proof = proof_for(two)

    async def go(engine: AsyncEngine) -> bool:
        async def work() -> None:
            if who == "check":
                await asset_ledger.check(engine, reads(engine), SECOND, now=LATER)
            else:
                with pytest.raises(LedgerConflictError):
                    await asset_ledger.reclassify(
                        engine,
                        owner_of(two),
                        SECOND,
                        asset="USD",
                        amount=Decimal(1),
                        reason="r",
                        reauth_id=proof,
                    )

        async with engine.begin() as conn:
            await accounts.lock(conn, "asset_ledger", SECOND)
            task = asyncio.create_task(work())
            done, _ = await asyncio.wait({task}, timeout=1)
        await task
        return not done

    assert on_engine(two, go) is True


# -- T3a, T3b ---------------------------------------------------------------------------------


def test_two_instruments_sharing_a_base_asset_reconcile(holding: REnv) -> None:
    """T3a: the venue holds BTC, not BTC-USD. How it spreads it over instruments is nothing."""
    elsewhere = {"BTC-USD": Decimal(-1), "BTC-EUR": Decimal(1)}

    async def go(engine: AsyncEngine, account: str) -> list[str]:
        d = desk(engine, account, LATER, lying(extra_held=elsewhere))
        return [f.dedupe_key for f in (await reconciler(d).run()).findings]

    assert on_engine(holding, lambda e: go(e, SECOND)) == []
    # The legacy account keeps the comparison it always had (T111).
    found = on_engine(holding, lambda e: go(e, LEGACY))
    assert found == ["holdings:paper:BTC-EUR", "holdings:paper:BTC-USD"]


def test_an_asset_that_differs_in_total_is_still_a_mismatch(holding: REnv) -> None:
    held = {"BTC-USD": Decimal(-1), "BTC-EUR": Decimal(1) + UNIT}

    async def go(engine: AsyncEngine) -> set[str]:
        d = desk(engine, SECOND, LATER, lying(extra_held=held))
        return {f.kind for f in (await reconciler(d).run()).findings}

    assert on_engine(holding, go) == {"holdings_mismatch"}


# -- T8: somebody else's trade ----------------------------------------------------------------


def test_a_working_order_nobody_knows_freezes_the_account(two: REnv) -> None:
    async def place(engine: AsyncEngine) -> None:
        await PaperVenue(engine, SECOND, now=Clock(CHECK_AT)).place(
            request(client_order_id=other(1), **BUY)
        )

    on_engine(two, place)
    checked(two)
    assert frozen(two) == {("unknown_venue_order", "account", None)}


def test_a_console_trade_freezes_until_it_is_the_platforms(two: REnv) -> None:
    ref = console_buy(two)
    checked(two)
    differs = {
        ("unexplained_difference", "asset", "BTC"),
        ("unexplained_difference", "account", "USD"),
    }
    assert frozen(two) == {*differs, ("unknown_fill", "account", None)}
    held = balance(two, SECOND)

    # The owner may not type what the venue can tell: all of the difference is that fill's.
    with pytest.raises(LedgerConflictError, match="book it first"):
        moves(two, "BTC", "1", "other", Faults())
    owner_does(two, "classify_fill", ref=ref)
    with pytest.raises(LedgerConflictError, match="no unknown fill"):
        owner_does(two, "classify_fill", ref=ref)
    rows = ledger(two, "cause", "asset", "standing", "venue_ref")[1:]
    assert rows == [
        ("external_trade", "BTC", "unmanaged", ref),
        ("external_trade", "USD", "unmanaged", ref),
        ("external_fee", "USD", "unmanaged", ref),
    ]
    assert checked(two).result == "frozen"  # T3b: the sums agree, and it is not ours
    assert {r for r, _, _ in frozen(two)} >= {"unmanaged_balance"}
    with pytest.raises(LedgerConflictError, match="still unresolved: unmanaged_balance"):
        release_all(two)

    unmanaged = dict(
        two.sql(
            "SELECT asset, sum(amount) FROM asset_ledger_entries WHERE standing = 'unmanaged' "
            "GROUP BY asset"
        ).all()
    )
    before = sums(two)
    for asset, amount in unmanaged.items():
        with pytest.raises(LedgerConflictError, match="not part of what is unmanaged"):
            owner_does(two, "reclassify", asset=asset, amount=amount * 2)
        owner_does(two, "reclassify", asset=asset, amount=amount)
    assert sums(two) == before
    release_all(two)
    assert frozen(two) == set() and checked(two).result == "exact"
    # It became no strategy's position, no order of ours, and no change of the risk balance.
    assert book(two, SECOND) == [] and balance(two, SECOND) == held


def test_a_trade_and_a_withdrawal_that_cancel_out_are_both_found(two: REnv) -> None:
    """Somebody buys BTC at the venue and moves it out: the BTC balance looks right."""
    ref = console_buy(two)
    checked(two)
    bought = two.sql("SELECT quantity FROM paper_venue_fills").scalar_one()
    gone = off_by(BTC=f"-{bought}")
    (btc,) = [
        f for f in _run(lambda c: asset_ledger.open_freezes(c, SECOND), two.url) if f.asset == "BTC"
    ]
    assert all(f.asset != "BTC" for f in checked(two, gone).findings)
    with pytest.raises(LedgerConflictError, match=r"still unresolved: .*unknown_fill"):
        owner_does(two, "release", gone, freeze_id=btc.id)
    with pytest.raises(LedgerConflictError, match="book it first"):
        moves(two, "BTC", f"-{bought}", "withdrawal", gone)
    owner_does(two, "classify_fill", gone, ref=ref)
    moves(two, "BTC", f"-{bought}", "withdrawal", gone, standing="unmanaged")
    owner_does(two, "release", gone, freeze_id=btc.id)


def test_what_is_transferred_out_is_a_classified_withdrawal(two: REnv) -> None:
    """The other way out of the freeze (T8)."""
    checked(two, off_by(BTC="1"))
    moves(two, "BTC", "1", "deposit", off_by(BTC="1"), standing="unmanaged")
    checked(two, off_by(BTC="1"))
    assert ("unmanaged_balance", "asset", "BTC") in frozen(two)
    with pytest.raises(LedgerConflictError, match="still unresolved"):
        release_all(two, off_by(BTC="1"))
    moves(two, "BTC", "-1", "withdrawal", Faults(), standing="unmanaged")
    release_all(two)
    assert checked(two).result == "exact"


# -- T9: transfers and corrections --------------------------------------------------------------


class Transfers(PaperReads):
    """The paper venue, able to list the transfers of the account."""

    listed: tuple[Transfer, ...] = ()

    @asynccontextmanager
    async def snapshot(self) -> AsyncIterator[Any]:
        async with super().snapshot() as (bound, conn):
            yield self._able(bound), conn

    def _able(self, bound: PaperReads) -> PaperReads:
        bound.capabilities = bound.capabilities.model_copy(update={"transfers_readable": True})

        async def transfers(account: Any, since: datetime) -> Reading[tuple[Transfer, ...]]:
            return Reading(self.listed, venue_time=LATER, received_at=LATER)

        bound.transfers = transfers  # type: ignore[method-assign]
        return bound


def test_a_deposit_the_venue_lists_is_matched_exactly(two: REnv) -> None:
    deposit = Transfer(venue_transfer_id="t1", asset="USD", amount=Decimal("25.5"), at=LATER)

    def on(step: Callable[[AsyncEngine, PaperReads], Awaitable[Any]]) -> Any:
        async def go(engine: AsyncEngine) -> Any:
            venue = Transfers(
                engine, clock_skew_max=PAPER_SKEW, now=Clock(LATER), faults=off_by(USD="25.5")
            )
            venue.listed = (deposit,)
            return await step(engine, venue)

        return on_engine(two, go)

    def explain(amount: str, ref: str | None) -> Any:
        proof = proof_for(two)
        return on(
            lambda e, v: asset_ledger.record_movement(
                e, v, owner_of(two), SECOND, asset="USD", amount=Decimal(amount),
                cause="deposit", standing="platform", reason="r", evidence="e",
                venue_transfer=ref, reauth_id=proof, now=LATER,
            )
        )  # fmt: skip

    def check() -> Checked:
        found: Checked = on(lambda e, v: asset_ledger.check(e, v, SECOND, now=LATER))
        return found

    assert {f.reason for f in check().findings} == {
        "unexplained_difference",
        "unmatched_transfer",
    }
    for amount, ref in (("25.5", None), ("25", "transfer:t1"), ("25.5", "transfer:t2")):
        with pytest.raises(LedgerConflictError):
            explain(amount, ref)
    explain("25.5", "transfer:t1")
    for f in _run(lambda c: asset_ledger.open_freezes(c, SECOND), two.url):
        released = partial(asset_ledger.release, reason="r", reauth_id=proof_for(two), now=LATER)
        on(partial(lambda i, do, e, v: do(e, v, owner_of(two), SECOND, i), f.id, released))
    assert check().result == "exact"


def test_only_a_part_of_the_difference_can_be_explained(two: REnv) -> None:
    faults = off_by(USD="-10")
    checked(two, faults)
    for wrong in ("10", "-10.00000001", "0"):
        with pytest.raises(LedgerConflictError, match="not part of the difference"):
            moves(two, "USD", wrong, "other", faults)
    with pytest.raises(LedgerConflictError, match="not part of the difference"):
        moves(two, "BTC", "-1", "other", faults)
    with pytest.raises(LedgerConflictError, match="a deposit is positive"):
        moves(two, "USD", "-10", "deposit", faults)
    moves(two, "USD", "-4", "withdrawal", faults)
    with pytest.raises(LedgerConflictError, match="still unresolved"):
        release_all(two, faults)
    moves(two, "USD", "-6", "fee_correction", faults)
    assert frozen(two) == {("unexplained_difference", "account", "USD")}  # explained, not over
    release_all(two, faults)
    assert checked(two, faults).result == "exact"
    assert two.sql("SELECT kind FROM asset_ledger_actions ORDER BY id").scalars().all() == [
        "enrolment",
        "movement",
        "movement",
        "release",
    ]


def test_a_difference_is_frozen_before_it_is_explained(two: REnv) -> None:
    """Explaining it first does not spare the owner the release."""
    faults = off_by(USD="5")
    moves(two, "USD", "5", "deposit", faults)
    assert frozen(two) == {("unexplained_difference", "account", "USD")}


def test_an_asset_freeze_ends_while_another_asset_is_unresolved(two: REnv) -> None:
    checked(two, off_by(BTC="1", ETH="1"))
    left = off_by(ETH="1")
    (btc,) = [
        f for f in _run(lambda c: asset_ledger.open_freezes(c, SECOND), two.url) if f.asset == "BTC"
    ]
    owner_does(two, "release", left, freeze_id=btc.id)
    assert frozen(two) == {("unexplained_difference", "asset", "ETH")}
    with pytest.raises(LedgerConflictError, match="no open freeze"):
        owner_does(two, "release", left, freeze_id=btc.id)


# -- who may act (T53, T99) ---------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["agent", "system"])
def test_only_the_owner_acts_on_the_ledger(two: REnv, kind: str) -> None:
    if kind == "agent":
        two.as_agent(*Scope)
    who: Principal = principal_of(two, kind)
    with pytest.raises(PermissionError):
        owner_does(two, "reclassify", asset="USD", amount=Decimal(1), who=who)
    with pytest.raises(DBAPIError, match="only the owner may act"):
        insert_action(two, principal_id=who.id, reauth_id=proof_for(two, principal_id=who.id))


def insert_action(env: REnv, **over: Any) -> None:
    values = {
        "account_id": SECOND,
        "kind": "movement",
        "principal_id": owner_of(env).id,
        "reauth_id": None,
    } | over
    if values["reauth_id"] is None:
        values["reauth_id"] = proof_for(env)
    env.sql(
        "INSERT INTO asset_ledger_actions (account_id, kind, reason, evidence, principal_id, "
        "reauth_id) VALUES (:account_id, :kind, 'r', 'e', :principal_id, :reauth_id)",
        **values,
    )


def test_a_proof_is_good_once_for_five_minutes_and_for_its_owner(two: REnv) -> None:
    """T99, at the database: replayed, expired, somebody else's, not one at all."""
    used = two.sql("SELECT reauth_id FROM asset_ledger_actions").scalar_one()
    with pytest.raises(DBAPIError, match="uq_asset_ledger_actions_reauth"):
        insert_action(two, reauth_id=used)
    with pytest.raises(DBAPIError, match="has expired"):
        insert_action(two, reauth_id=proof_for(two, age=timedelta(minutes=5, seconds=1)))
    with pytest.raises(DBAPIError, match="has expired"):  # from the future
        insert_action(two, reauth_id=proof_for(two, age=-timedelta(minutes=1)))
    system = principal_of(two, "system").id
    with pytest.raises(DBAPIError, match="is not a re-authentication of this owner"):
        insert_action(two, reauth_id=proof_for(two, principal_id=system))
    another = two.sql(
        "INSERT INTO audit_events (id, actor, action, payload) VALUES (gen_random_uuid(), 'x', "
        "'auth.login_succeeded', jsonb_build_object('principal_id', CAST(:p AS bigint))) "
        "RETURNING id",
        p=owner_of(two).id,
    ).scalar_one()
    with pytest.raises(DBAPIError, match="is not a re-authentication of this owner"):
        insert_action(two, reauth_id=another)
    insert_action(two)  # the control


# -- the record (append-only, sources, T103) ----------------------------------------------------


@pytest.mark.parametrize("table", TABLES[:3])
@pytest.mark.parametrize("statement", ["DELETE FROM {}", "TRUNCATE {} CASCADE"])
def test_nothing_is_removed_from_the_ledger(two: REnv, table: str, statement: str) -> None:
    checked(two, off_by(BTC="1"))
    with pytest.raises(DBAPIError, match="append-only"):
        two.sql(statement.format(table))


@pytest.mark.parametrize(
    "change",
    [
        "asset_ledger_entries SET amount = 1",
        "asset_ledger_entries SET account_id = 'protective_halt'",
        "asset_ledger_actions SET reason = 'x'",
        "asset_ledger_actions SET made_in = txid_current()",
    ],
)
def test_no_entry_or_action_changes(two: REnv, change: str) -> None:
    with pytest.raises(DBAPIError, match="append-only"):
        two.sql(f"UPDATE {change}")


def test_a_freeze_only_ends_by_the_owners_release(two: REnv) -> None:
    checked(two, off_by(BTC="1"))
    for change in ("detail = 'x'", "scope = 'account'", "account_id = 'protective_halt'"):
        with pytest.raises(DBAPIError, match="never changes"):
            two.sql(f"UPDATE asset_ledger_freezes SET {change}")  # noqa: S608
    action = two.sql("SELECT id FROM asset_ledger_actions").scalar_one()
    with pytest.raises(DBAPIError, match="only the owner's own release action"):
        two.sql("UPDATE asset_ledger_freezes SET release_action_id = :a", a=action)
    with pytest.raises(DBAPIError, match="only the owner's own release action"):
        two.sql("UPDATE asset_ledger_freezes SET released_at = now()")
    with pytest.raises(DBAPIError, match="starts in force"):
        two.sql(
            "INSERT INTO asset_ledger_freezes (account_id, scope, reason, asset, key, detail, "
            "release_action_id, released_at) VALUES (:a, 'asset', 'unknown_fill', 'X1', 'k', "
            "'d', :act, now())",
            a=SECOND,
            act=action,
        )
    release_all(two)
    with pytest.raises(DBAPIError, match="never changes"):
        two.sql("UPDATE asset_ledger_freezes SET released_at = now()")


def raw_action(env: REnv, account_id: str, kind: str, *then: str) -> None:
    """An action of the owner and what is written with it, straight into the database."""
    proof, owner = proof_for(env), owner_of(env).id
    engine = create_engine(env.url)
    try:
        with engine.begin() as conn:
            action = conn.scalar(
                text(
                    "INSERT INTO asset_ledger_actions (account_id, kind, reason, evidence, "
                    "principal_id, reauth_id) VALUES (:a, :k, 'r', 'e', :p, :r) RETURNING id"
                ),
                {"a": account_id, "k": kind, "p": owner, "r": proof},
            )
            for statement in then:
                conn.execute(text(statement), {"action": action})
    finally:
        engine.dispose()


def test_one_release_ends_one_freeze(two: REnv) -> None:
    checked(two, off_by(BTC="1", ETH="1"))
    end = "UPDATE asset_ledger_freezes SET release_action_id = :action, released_at = now()"
    with pytest.raises(DBAPIError, match="uq_asset_ledger_freezes_release_action"):
        raw_action(two, SECOND, "release", end)
    assert len(frozen(two)) == 2
    raw_action(two, SECOND, "release", end + " WHERE asset = 'BTC'")
    assert len(frozen(two)) == 1


def test_an_inert_account_takes_no_balance_under_any_name(two: REnv) -> None:
    faults = off_by(USD="5")
    with pytest.raises(LedgerConflictError, match="until it is enabled"):
        moves(two, "USD", "5", "deposit", faults, account=NEW)
    entry = (
        "INSERT INTO asset_ledger_entries (account_id, asset, amount, source, cause, standing, "
        "action_id) VALUES ('protective_halt', 'USD', 5, 'transfer', 'deposit', 'platform', "
        ":action)"
    )
    with pytest.raises(DBAPIError, match="takes no balance until it is enabled"):
        raw_action(two, NEW, "movement", entry)


def insert_entry(env: REnv, **over: Any) -> None:
    values: dict[str, Any] = {
        "account_id": SECOND,
        "asset": "USD",
        "amount": Decimal(1),
        "source": "adjustment",
        "cause": "other",
        "standing": "platform",
        "fill_id": None,
        "action_id": None,
        "venue_ref": None,
    } | over
    names = ", ".join(values)
    marks = ", ".join(f":{n}" for n in values)
    env.sql(f"INSERT INTO asset_ledger_entries ({names}) VALUES ({marks})", **values)  # noqa: S608


def test_no_movement_is_recorded_without_its_source(holding: REnv) -> None:
    with pytest.raises(DBAPIError, match="needs the owner's own movement action"):
        insert_entry(holding)
    insert_action(holding)  # a real action, in a transaction that is over
    late = holding.sql("SELECT max(id) FROM asset_ledger_actions").scalar_one()
    with pytest.raises(DBAPIError, match="needs the owner's own movement action"):
        insert_entry(holding, action_id=late)
    fill = holding.sql("SELECT id FROM fills WHERE account_id = :a", a=SECOND).scalar_one()
    theirs = holding.sql("SELECT id FROM fills WHERE account_id = 'legacy'").scalar_one()
    as_fill = {"source": "fill", "cause": "trade"}
    for ref in (None, fill, theirs):  # no fill, the wrong amount, another account's fill
        with pytest.raises(DBAPIError, match="is not what fill"):
            insert_entry(holding, fill_id=ref, **as_fill)
    quantity = holding.sql("SELECT quantity FROM fills WHERE id = :i", i=fill).scalar_one()
    with pytest.raises(DBAPIError, match="uq_asset_ledger_entries_fill"):
        insert_entry(holding, fill_id=fill, asset="BTC", amount=quantity, **as_fill)


@pytest.mark.parametrize(
    ("kind", "entries", "message"),
    [
        ("movement", [{"amount": Decimal("NaN")}], "ck_asset_ledger_entries_amount"),
        ("movement", [{"amount": Decimal(0)}], "ck_asset_ledger_entries_amount"),
        ("movement", [{"asset": "u s"}], "ck_asset_ledger_entries_asset"),
        ("movement", [{"cause": "trade"}], "ck_asset_ledger_entries_cause"),
        ("movement", [{"standing": "whose"}], "ck_asset_ledger_entries_standing"),
        (
            "movement",
            [{"source": "transfer", "cause": "deposit", "amount": Decimal(-1)}],
            "ck_asset_ledger_entries_sign",
        ),
        (
            "movement",
            [{"source": "transfer", "cause": "withdrawal"}],
            "ck_asset_ledger_entries_sign",
        ),
        ("movement", [{"account_id": NEW}], "needs the owner's own movement action"),
        ("movement", [{"cause": "reclassified"}], "needs the owner's own reclassification"),
        ("external_fill", [{"cause": "external_trade"}], "another trader did is unmanaged"),
        ("reclassification", [{"cause": "reclassified"}], "may not change a balance"),
        (
            "reclassification",
            [
                {"cause": "reclassified", "amount": Decimal(-1)},
                {"cause": "reclassified", "standing": "unmanaged"},
            ],
            "only what is unmanaged can be reclassified",
        ),
        ("movement", [{}, {"asset": "BTC"}], "uq_asset_ledger_entries_movement"),
        (
            "external_fill",
            [{"cause": "external_fee", "standing": "unmanaged", "venue_ref": " "}],
            "another trader did is unmanaged",
        ),
    ],
)
def test_the_database_refuses_an_entry_that_is_not_what_it_says(
    two: REnv, kind: str, entries: list[dict[str, Any]], message: str
) -> None:
    proof, owner = proof_for(two), owner_of(two).id
    engine = create_engine(two.url)
    try:
        with pytest.raises(DBAPIError, match=message), engine.begin() as conn:
            action = conn.scalar(
                text(
                    "INSERT INTO asset_ledger_actions (account_id, kind, reason, evidence, "
                    "principal_id, reauth_id) VALUES (:a, :k, 'r', 'e', :p, :r) RETURNING id"
                ),
                {"a": SECOND, "k": kind, "p": owner, "r": proof},
            )
            for over in entries:
                row = {"account_id": SECOND, "asset": "USD", "amount": Decimal(1)}
                row |= {"source": "adjustment", "cause": "other", "standing": "platform"}
                row |= {"action_id": action} | over
                names, marks = ", ".join(row), ", ".join(f":{n}" for n in row)
                conn.execute(
                    text(f"INSERT INTO asset_ledger_entries ({names}) VALUES ({marks})"),  # noqa: S608
                    row,
                )
    finally:
        engine.dispose()


def test_no_ledger_row_can_belong_to_the_legacy_account(two: REnv) -> None:
    """D-A9 and T79: neither a freeze nor a classification of the legacy account exists."""
    with pytest.raises(DBAPIError, match="fk_asset_ledger_actions_account_model"):
        insert_action(two, account_id=LEGACY)
    for table, columns, values in (
        ("freezes", "scope, reason, key, detail", "'account', 'unmanaged_balance', 'k', 'd'"),
        ("checks", "result, inconclusive_in_a_row", "'exact', 0"),
    ):
        with pytest.raises(DBAPIError, match=f"fk_asset_ledger_{table}_account_model"):
            two.sql(
                f"INSERT INTO asset_ledger_{table} (account_id, {columns}) "  # noqa: S608
                f"VALUES ('legacy', {values})"
            )
    with pytest.raises(DBAPIError, match="accounting_model"):
        two.sql(
            "INSERT INTO asset_ledger_checks (account_id, accounting_model, result, "
            "inconclusive_in_a_row) VALUES ('legacy', 'legacy', 'exact', 0)"
        )
    with pytest.raises(NoLedgerError):
        owner_does(two, "reclassify", asset="USD", amount=Decimal(1), account=LEGACY)


@pytest.mark.parametrize("fee_asset", ["BTC", "USD", "BNB"])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_the_database_and_the_code_agree_on_what_a_fill_moves(
    holding: REnv, fee_asset: str, side: str
) -> None:
    unguarded(holding, "orders", "UPDATE orders SET side = :s WHERE purpose = 'decision'", s=side)
    row = holding.sql("SELECT * FROM fills WHERE account_id = :a", a=SECOND).one()
    fee = Decimal("0.00012345")
    unguarded(
        holding,
        "fills",
        "UPDATE fills SET fee_currency = :c, fee = :f, price = 33333.37, quantity = 0.00001234 "
        "WHERE id = :i",
        c=fee_asset,
        f=fee,
        i=row.id,
    )
    report = FillReport(
        venue_fill_id="x",
        client_order_id="c",
        instrument="BTC-USD",
        side=side,  # type: ignore[arg-type]
        quantity=Decimal("0.00001234"),
        price=Decimal("33333.37"),
        fee=fee,
        fee_asset=fee_asset,
        liquidity="taker",
        filled_at=LATER,
    )
    found = holding.sql("SELECT * FROM asset_ledger_legs(:i)", i=row.id).all()
    assert {(r.source, r.cause, r.asset, r.amount) for r in found} == {
        (leg.source, leg.cause, leg.asset, leg.amount) for leg in legs(report)
    }
    assert {r.account_id for r in found} == {SECOND}


# -- T133: the opening balance --------------------------------------------------------------------


def test_an_account_has_no_balance_before_the_owner_enrols_it(ready: REnv) -> None:
    open_second(ready)
    publish_for(ready, SECOND)
    for table in (*TABLES, "paper_venue_cash"):
        assert ready.sql(f"SELECT count(*) FROM {table}").scalar_one() == 0, table  # noqa: S608
    enrol_for(ready, SECOND, "1234.5")
    assert ledger(ready, "source", "asset", "amount") == [("enrolment", "USD", Decimal("1234.5"))]
    cash = ready.sql("SELECT source, asset, amount FROM paper_venue_cash").all()
    assert cash == [("enrolment", "USD", Decimal("1234.5"))]
    assert balance(ready, SECOND).cash == Decimal("1234.5")
    assert checked(ready).result == "exact"
    done = ready.sql(
        "SELECT payload FROM audit_events WHERE action = 'ledger.enrolment'"
    ).scalar_one()
    proof = ready.sql("SELECT reauth_id FROM asset_ledger_actions").scalar_one()
    assert done["reauth_id"] == str(proof) and done["entries"][0]["amount"] == "1234.5"
    with pytest.raises(LedgerConflictError, match="has its opening balance"):
        enrol_for(ready, SECOND, "1")


def test_an_account_with_a_ledger_is_funded_by_its_enrolment_alone(two: REnv) -> None:
    """A deposit would move the risk balance and not the ledger."""
    before = balance(two, SECOND)

    async def deposit(conn: Any) -> None:
        await account.deposit(
            conn,
            owner_of(two),
            account_id=SECOND,
            amount=Decimal(1),
            quote_currency="USD",
            note="test",
            now=LATER,
        )

    with pytest.raises(account.AccountConflictError, match="is funded by its enrolment"):
        _run(deposit, two.url)
    assert balance(two, SECOND) == before


def test_enrolment_is_refused_where_it_does_not_belong(ready: REnv) -> None:
    open_second(ready)
    with pytest.raises(LedgerConflictError, match="needs its risk policy first"):
        enrol_for(ready, SECOND, "1")
    publish_for(ready, SECOND)
    with pytest.raises(LedgerConflictError, match="not EUR"):
        enrol_for(ready, SECOND, "1", "EUR")
    with pytest.raises(LedgerConflictError, match="until it is enabled"):
        enrol_for(ready, NEW, "1")
    with pytest.raises(NoLedgerError):
        enrol_for(ready, LEGACY, "1")
    assert ledger(ready, "id") == [] and frozen(ready) == set()


@pytest.mark.parametrize(
    ("account", "asset", "policy", "message"),
    [
        (NEW, "USD", None, "takes no balance until it is enabled"),
        (SECOND, "EUR", None, "is enrolled in the currency"),
        (SECOND, "USD", "EUR", "is enrolled in the currency"),
    ],
)
def test_the_database_refuses_the_same_enrolments(
    ready: REnv, account: str, asset: str, policy: str | None, message: str
) -> None:
    open_second(ready)
    publish_for(ready, SECOND)
    if policy:  # the service publishes no such policy
        unguarded(
            ready,
            "risk_policies",
            "UPDATE risk_policies SET body = jsonb_set(body, '{quote_currency}', to_jsonb(CAST(:c "
            "AS text))) WHERE account_id = :a",
            c=policy,
            a=SECOND,
        )
    with pytest.raises(DBAPIError, match=message):
        enrol_raw(ready, account, asset, owner_of(ready).id, proof_for(ready))


def enrol_raw(env: REnv, account: str, asset: str, owner: int, proof: Any) -> None:
    engine = create_engine(env.url)
    try:
        with engine.begin() as conn:
            action = conn.scalar(
                text(
                    "INSERT INTO asset_ledger_actions (account_id, kind, reason, evidence, "
                    "principal_id, reauth_id) VALUES (:a, 'enrolment', 'r', '', :p, :r) "
                    "RETURNING id"
                ),
                {"a": account, "p": owner, "r": proof},
            )
            conn.execute(
                text(
                    "INSERT INTO asset_ledger_entries (account_id, asset, amount, source, cause, "
                    "standing, action_id) VALUES (:a, :c, 1, 'enrolment', 'opening_balance', "
                    "'platform', :act)"
                ),
                {"a": account, "c": asset, "act": action},
            )
    finally:
        engine.dispose()


def test_a_second_enrolment_is_refused_by_the_database_too(two: REnv) -> None:
    with pytest.raises(DBAPIError, match="uq_asset_ledger_entries_enrolment"):
        enrol_raw(two, SECOND, "USD", owner_of(two).id, proof_for(two))


def test_venue_money_says_it_is_an_enrolment_only_if_the_ledger_does(two: REnv) -> None:
    entry = two.sql("SELECT id FROM asset_ledger_entries").scalar_one()
    statement = (
        "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note, ledger_entry_id) "
        "VALUES (:a, 'USD', :m, 'enrolment', 'x', :e)"
    )
    with pytest.raises(DBAPIError, match="ck_paper_venue_cash_source"):
        two.sql(statement.replace("'enrolment'", "'fixture'"), a=SECOND, m=Decimal(1), e=entry)
    with pytest.raises(DBAPIError, match="no enrolment in the ledger says so"):
        two.sql(statement, a=SECOND, m=Decimal(1), e=entry)
    with pytest.raises(DBAPIError, match="uq_paper_venue_cash_ledger_entry"):
        two.sql(statement, a=SECOND, m=Decimal(4000), e=entry)


# -- the API (T53, T99) --------------------------------------------------------------------------

PATH = f"/risk/asset-ledger/{SECOND}"


def post(env: REnv, route: str, *, account: str = SECOND, **body: Any) -> Any:
    # Test shortcut: the owner waits for the next code; the test does not.
    env.sql("UPDATE owner_credentials SET totp_last_step = 0")
    code = body.pop("totp_code", None) or env.next_code()
    fields = {"reason": "r", "password": PASSWORD, "totp_code": code} | body
    return env.post(f"/risk/asset-ledger/{account}{route}", fields)


ROUTES: list[tuple[str, dict[str, Any]]] = [
    ("/enrolment", {"amount": "1", "quote_currency": "USD"}),
    (
        "/movements",
        {"asset": "USD", "amount": "1", "cause": "deposit", "standing": "platform"}
        | {"evidence": "e"},
    ),
    ("/external-fills", {"ref": "fill:x:y"}),
    ("/reclassifications", {"asset": "USD", "amount": "1"}),
    ("/freezes/1/release", {}),
]


@pytest.mark.parametrize(("route", "body"), ROUTES, ids=[r for r, _ in ROUTES])
def test_every_action_needs_the_owner_and_a_fresh_proof(
    two: REnv, route: str, body: dict[str, Any]
) -> None:
    checked(two, off_by(BTC="1"))
    actions = two.sql("SELECT count(*) FROM asset_ledger_actions").scalar_one()
    two.as_owner()
    for bad in ({"password": "wrong"}, {"totp_code": "000000"}):
        refused = post(two, route, **body, **bad)
        assert (refused.status_code, refused.json()["detail"]) == (403, "re-authentication failed")
    assert post(two, route, account=LEGACY, **body).status_code == 404
    two.as_agent(*Scope)
    assert post(two, route, **body).status_code == 403
    assert two.get(PATH).status_code == 403
    assert two.audit_actions()[-2:] == ["ledger.refused"] * 2
    refused = two.sql(
        "SELECT DISTINCT payload ->> 'account_id' FROM audit_events WHERE action = 'ledger.refused'"
    )
    assert refused.scalars().all() == [SECOND]
    two.headers = {}
    assert post(two, route, **body).status_code == 401
    assert two.sql("SELECT count(*) FROM asset_ledger_actions").scalar_one() == actions


def test_the_owner_enrols_and_reads_the_account_over_the_api(ready: REnv) -> None:
    open_second(ready)
    publish_for(ready, SECOND)
    ready.as_owner()
    done = post(ready, "/enrolment", amount="500", quote_currency="USD")
    assert done.status_code == 201, done.text
    assert post(ready, "/enrolment", amount=500.12345678, quote_currency="USD").status_code == 422
    assert post(ready, "/enrolment", amount="500", quote_currency="USD").status_code == 409
    assert ready.audit_actions().count("ledger.conflict") == 1
    assert ready.audit_actions().count("ledger.enrolment") == 1
    checked(ready)
    body = ready.get(PATH).json()
    assert body["last_check"] == "exact" and body["conclusive"] is True
    assert [(x["asset"], x["expected"], x["difference"]) for x in body["lines"]] == [
        ("USD", "500", "0")
    ]
    assert body["freezes"] == [] and body["entries"][0]["source"] == "enrolment"


def test_the_owner_resolves_a_console_trade_over_the_api(two: REnv) -> None:
    ref = console_buy(two)
    checked(two)
    two.as_owner()
    seen = two.get(PATH).json()
    assert seen["unknown_fills"] == [ref] and len(seen["freezes"]) == 3
    assert post(two, "/external-fills", ref=ref).status_code == 201
    for line in two.get(PATH).json()["lines"]:
        body = {"asset": line["asset"], "amount": line["unmanaged"]}
        assert post(two, "/reclassifications", **body).status_code == 201
    for f in two.get(PATH).json()["freezes"]:
        done = post(two, f"/freezes/{f['id']}/release")
        assert done.status_code == 200, done.text
    after = two.get(PATH).json()
    assert after["freezes"] == [] and after["findings"] == []


@pytest.mark.parametrize(
    "over",
    [
        {"amount": "NaN"},
        {"amount": "Infinity"},
        {"asset": "usd'"},
        {"cause": "external_trade"},
        {"cause": "opening_balance"},
        {"standing": None},
        {"evidence": " "},
        {"reason": ""},
        {"x": 1},
        {"amount": 0.1},
        {"amount": True},
        {"evidence": "a\x00b"},
        {"reason": "a\x00b"},
        {"venue_transfer": "a\x00b"},
    ],
)
def test_a_malformed_movement_is_refused_without_echoing_credentials(
    two: REnv, over: dict[str, Any]
) -> None:
    two.as_owner()
    secret = "hunter2-do-not-echo"
    response = post(two, "/movements", **(ROUTES[1][1] | over), password=secret)
    assert response.status_code == 422 and secret not in response.text


@pytest.mark.parametrize("error", [InconsistentVenueError("x"), OSError("10.0.0.1")])
def test_a_venue_that_does_not_answer_hides_no_freeze(
    two: REnv, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    checked(two, off_by(BTC="1"))

    async def fail(*_: Any) -> Any:
        raise error

    monkeypatch.setattr(PaperReads, "balances", fail)
    two.as_owner()
    body = two.get(PATH).json()
    assert (body["conclusive"], body["lines"], len(body["freezes"])) == (False, [], 1)
    answer = post(two, "/movements", **ROUTES[1][1])
    assert answer.status_code == 503 and str(error) not in answer.text


# -- T98 -------------------------------------------------------------------------------------------


def test_the_migration_is_reversible_and_refuses_to_lose_a_ledger(two: REnv) -> None:
    cfg, engine = alembic_config(two.url), create_engine(two.url)
    try:
        before = schema(engine)
        with pytest.raises(RuntimeError, match="asset_ledger_actions holds 1 row"):
            command.downgrade(cfg, "0044")
        assert schema(engine) == before
        with engine.begin() as conn:
            forget_ledger(conn)
        command.downgrade(cfg, "0044")
        with engine.connect() as conn:
            left = conn.scalars(text("SELECT proname FROM pg_proc WHERE proname LIKE 'asset_%'"))
            assert left.all() == []
        with pytest.raises(DBAPIError, match="ck_paper_venue_cash_source"):
            two.sql(
                "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note) "
                "VALUES (:a, 'USD', 1, 'enrolment', 'x')",
                a=SECOND,
            )
        command.upgrade(cfg, "0045")
        assert schema(engine) == before
        venue_cash(two, SECOND, "1")
    finally:
        engine.dispose()


def test_the_downgrade_restores_what_0044_had() -> None:
    assert TEST_DATABASE_URL is not None
    db_url = TEST_DATABASE_URL
    cfg, engine = alembic_config(db_url), create_engine(db_url)
    try:
        migrate_to_empty(db_url)
        command.upgrade(cfg, "0044")
        before = schema(engine)
        command.upgrade(cfg, "0045")
        assert schema(engine) != before
        command.downgrade(cfg, "0044")
        assert schema(engine) == before
    finally:
        engine.dispose()
        migrate_to_empty(db_url)


def test_the_downgrade_leaves_no_alert_that_cannot_be_closed(two: REnv) -> None:
    async def go(engine: AsyncEngine) -> None:
        d = desk(engine, SECOND, LATER)
        d.reads = None
        await reconciler(d).run()

    on_engine(two, go)
    cfg, engine = alembic_config(two.url), create_engine(two.url)
    try:
        with engine.begin() as conn:
            forget_ledger(conn, alerts=False)
        with pytest.raises(RuntimeError, match=r"alerts holds 1 open one\(s\)"):
            command.downgrade(cfg, "0044")
        alert = two.sql("SELECT id FROM alerts").scalar_one()
        _run(
            lambda c: alerts.acknowledge(c, owner_of(two), alert, note="seen", now=LATER),
            two.url,
        )
        command.downgrade(cfg, "0044")
        command.upgrade(cfg, "0045")
        assert two.sql("SELECT kind FROM alerts").scalars().all() == ["ledger_unchecked"]
    finally:
        engine.dispose()


def test_the_upgrade_books_fills_that_were_there_before(holding: REnv) -> None:
    cfg, engine = alembic_config(holding.url), create_engine(holding.url)
    columns = ("source", "cause", "asset", "amount", "standing", "fill_id")
    try:
        before = ledger(holding, *columns)[1:]
        with engine.begin() as conn:
            forget_ledger(conn)
        command.downgrade(cfg, "0044")
        command.upgrade(cfg, "0045")
        assert sorted(ledger(holding, *columns)) == sorted(before)
    finally:
        engine.dispose()


def test_no_gate_reads_the_ledger_yet(two: REnv) -> None:
    """PH-4 records freezes. The entry gate (PH-7) and the matrix (PH-9) will act on them."""
    checked(two, off_by(USD="1"))
    assert on_engine(two, trading_gate).halt is None
    assert _run(kill_switch.current_state, two.url).engaged is False
    assert (
        two.sql(
            "SELECT entries_state FROM paper_accounts WHERE account_id = :a", a=NEW
        ).scalar_one()
        == accounts.INERT
    )
