"""T88: the ledger is compared with the venue as both were at one moment, whatever happens
meanwhile (A15). Stops of both accounts fill in small pieces, on one instrument, and are
booked between any two reads of a check. No check may call that a difference.

The bracketed reads of an adapter without ``consistent_snapshot`` (VO-4) are tried the same
way: they may be inconclusive, never wrong."""

from __future__ import annotations

import random
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.safety import TradingMode
from app.execution import asset_ledger
from app.execution.executor import Executor
from app.execution.paper import PaperVenue
from app.execution.paper_reads import PAPER_SKEW, PaperReads
from app.execution.venue_reads import VenueAccount
from tests.conftest import requires_db
from tests.execution.test_executor import Clock, bars, m5
from tests.execution.test_reconcile import LATER, open_alerts
from tests.execution.test_two_venues import BOTH, approved, holding, on_engine
from tests.research.conftest import REnv
from tests.risk.test_two_accounts import LEGACY, SECOND, two

__all__ = ["approved", "holding", "two"]
pytestmark = requires_db

SHARDS = 8
CHECKS = 130  # in each shard: 1 040 in all
BARS = 500
START = LATER + timedelta(minutes=4)  # 10:35, a bar's open
Act = Callable[[], Awaitable[None]]


class Interleaved:
    """Reads with something else happening before each of them."""

    def __init__(self, inner: PaperReads, act: Act, *, consistent: bool = True) -> None:
        self.inner, self.act = inner, act
        self.capabilities = inner.capabilities.model_copy(
            update={"consistent_snapshot": consistent}
        )

    @asynccontextmanager
    async def snapshot(self) -> AsyncIterator[Any]:
        await self.act()
        async with self.inner.snapshot() as (bound, conn):
            yield Interleaved(bound, self.act), conn

    def __getattr__(self, name: str) -> Any:
        read = getattr(self.inner, name)

        async def after(account: VenueAccount, *args: Any) -> Any:
            await self.act()
            return await read(account, *args)

        return after


class Market:
    """Both accounts' stops, filled by one more bar or booked, at random."""

    def __init__(self, engine: AsyncEngine, stops: dict[str, str], seed: int) -> None:
        self.engine, self.stops = engine, stops
        self.rng = random.Random(seed)  # noqa: S311 - a repeatable order, not a secret
        self.clock = Clock(START)
        self.seen: Counter[str] = Counter()

    async def match(self, account: str) -> None:
        self.clock.t += timedelta(minutes=5)
        await PaperVenue(self.engine, account, now=self.clock).match()

    async def book(self, account: str) -> None:
        venue = PaperVenue(self.engine, account, now=self.clock)
        executor = Executor(self.engine, venue, mode=TradingMode.PAPER, now=self.clock)
        await executor.sync(self.stops[account])
        self.seen[f"booked {account}"] += 1

    async def act(self) -> None:
        if self.rng.random() < 0.5:
            step = self.rng.choice([self.match, self.book])
            await step(self.rng.choice([SECOND, SECOND, LEGACY]))

    async def always(self) -> None:
        await self.match(SECOND)

    def reads(self, act: Act, *, consistent: bool = True) -> Interleaved:
        inner = PaperReads(self.engine, clock_skew_max=PAPER_SKEW, now=self.clock)
        return Interleaved(inner, act, consistent=consistent)

    async def check(self, act: Act, *, consistent: bool = True) -> asset_ledger.Checked:
        reads: Any = self.reads(act, consistent=consistent)
        return await asset_ledger.check(self.engine, reads, SECOND, now=self.clock())


async def idle() -> None:
    pass


@pytest.fixture
def falling(holding: REnv) -> REnv:
    """The market is through both stops, and each bar has volume for a small piece only."""

    def at(n: int) -> datetime:
        return START + n * timedelta(minutes=5)

    bars(holding, *(m5(at(n), price="90", volume="0.2") for n in range(BARS)))
    return holding


def run(env: REnv, seed: int, go: Callable[[Market], Awaitable[Any]]) -> Any:
    stops = {
        r.account_id: r.client_order_id
        for r in env.sql("SELECT account_id, client_order_id FROM orders WHERE purpose = 'stop'")
    }
    assert set(stops) == set(BOTH)
    return on_engine(env, lambda engine: go(Market(engine, stops, seed)))


@pytest.mark.parametrize("shard", range(SHARDS))
def test_what_happens_during_a_check_is_never_a_difference(falling: REnv, shard: int) -> None:
    async def go(market: Market) -> Counter[str]:
        for n in range(CHECKS):
            found = await market.check(market.act)
            assert (found.result, found.findings) == ("exact", ()), f"check {n}"
        # A real difference is not masked by what goes on around it, however small it is.
        async with market.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note) "
                    "VALUES (:a, 'USD', :m, 'fixture', 'test money')"
                ),
                {"a": SECOND, "m": Decimal("1e-12")},
            )
        found = await market.check(market.act)
        assert [(f.reason, f.asset) for f in found.findings] == [("unexplained_difference", "USD")]
        return market.seen

    seen = run(falling, shard, go)
    for account in BOTH:  # it was not vacuous
        pieces = falling.sql(
            "SELECT (SELECT count(*) FROM paper_venue_fills WHERE account_id = :a), "
            "(SELECT count(*) FROM fills WHERE account_id = :a)",
            a=account,
        ).one()
        assert min(pieces) > 20 and seen[f"booked {account}"] > 20, (pieces, seen)


def test_bracketed_reads_are_inconclusive_and_never_wrong(falling: REnv) -> None:
    async def go(market: Market) -> Counter[str]:
        results: Counter[str] = Counter()
        for _ in range(CHECKS):
            found = await market.check(market.act, consistent=False)
            assert found.findings == ()
            results[found.result] += 1
        return results

    results = run(falling, 99, go)
    assert set(results) == {"exact", "inconclusive"} and min(results.values()) > 5, results


def test_ten_inconclusive_checks_in_a_row_tell_the_owner(falling: REnv) -> None:
    def alerted() -> list[tuple[bool, str]]:
        found = open_alerts(falling)
        return [(a.halts, a.dedupe_key) for a in found if a.kind == "snapshot_inconclusive"]

    async def go(market: Market) -> None:
        for _ in range(9):
            assert (await market.check(market.always, consistent=False)).result == "inconclusive"
        assert (await market.check(idle, consistent=False)).result == "exact"  # starts again
        for _ in range(9):
            await market.check(market.always, consistent=False)
        assert alerted() == []
        await market.check(market.always, consistent=False)
        assert alerted() == [(False, f"account:{SECOND}:ledger:inconclusive")]

    run(falling, 1, go)
    assert falling.sql("SELECT count(*) FROM asset_ledger_freezes").scalar_one() == 0


def test_an_order_the_venue_does_not_list_yet_is_inconclusive(falling: REnv) -> None:
    """It filled and left the open orders; the history lags. Its fill is not a difference."""

    class Lagging(Interleaved):
        def __getattr__(self, name: str) -> Any:
            read = super().__getattr__(name)
            if name not in ("open_orders", "order_history"):
                return read

            async def without_the_stop(account: VenueAccount, *args: Any) -> Any:
                found = await read(account, *args)
                kept = [o for o in found.value if getattr(o, "order", o).order_type != "stop"]
                return replace(found, value=tuple(kept))

            return without_the_stop

    async def go(market: Market) -> list[str]:
        await market.match(SECOND)
        inner = PaperReads(market.engine, clock_skew_max=PAPER_SKEW, now=market.clock)
        lagging: Any = Lagging(inner, idle, consistent=False)
        late = await asset_ledger.check(market.engine, lagging, SECOND, now=market.clock())
        return [late.result, (await market.check(idle, consistent=False)).result]

    assert run(falling, 1, go) == ["inconclusive", "exact"]


@pytest.mark.parametrize("consistent", [True, False])
def test_the_ledger_itself_is_read_as_of_one_moment(
    falling: REnv, monkeypatch: pytest.MonkeyPatch, consistent: bool
) -> None:
    """Its orders, fills and entries take several statements, between which a fill may commit."""
    seen: list[str] = []
    booked = asset_ledger._booked

    async def noted(conn: Any, account_id: str) -> Any:
        seen.append(await conn.scalar(text("SHOW transaction_isolation")))
        return await booked(conn, account_id)

    monkeypatch.setattr(asset_ledger, "_booked", noted)
    run(falling, 1, lambda market: market.check(idle, consistent=consistent))
    assert seen == ["repeatable read"]


def test_a_difference_is_found_through_bracketed_reads_too(falling: REnv) -> None:
    async def go(market: Market) -> asset_ledger.Checked:
        async with market.engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO paper_venue_cash (account_id, asset, amount, source, note) "
                    "VALUES (:a, 'USD', 1, 'fixture', 'test money')"
                ),
                {"a": SECOND},
            )
        return await market.check(idle, consistent=False)

    found = run(falling, 1, go)
    assert [f.key for f in found.findings] == ["USD"]
