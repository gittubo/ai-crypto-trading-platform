"""T105 (3): once the legacy pause is in force, no legacy holding ever grows, whatever
happens to it (D-A5).

A sequence starts from two approved entries, sends them over a bad link, pauses, drains and
declares. It then lives through random events: stops filled whole, in part or through a gap,
take-profits, exits, refused and lost sends, crashes, acknowledged alerts, and renewed
attempts to buy. After every event the holdings the venue reports, the ones our fills add up
to and the ones the account shows are each compared with those before it.

Every sequence is seeded and runs in one transaction that is rolled back, with savepoints in
place of the application's own transactions, so thousands can share one database. Ten endings
branch off each beginning. ``DRAIN_SEQUENCES`` sets how many are run, ``DRAIN_SEED`` where the
seeds start; the suite runs a fixed sample.
"""

from __future__ import annotations

import asyncio
import os
import random
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.contracts.intents import TradeIntent
from app.core.safety import TradingMode
from app.execution.adapter import OrderRefusedError
from app.execution.cycle import Desk as CycleDesk
from app.execution.cycle import ExecutionCycle
from app.execution.executor import Executor, NotExecutableError, StoredOrder
from app.execution.paper import PaperVenue
from app.execution.types import OrderRequest, VenueOrder
from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.repository import CandleSource
from app.market_data.types import Candle, Interval
from app.risk import alerts, checks, entry_pause
from app.risk.entry_pause import PauseConflictError
from app.risk.kill_switch import TradingHaltedError
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_executor import FIRST_BAR, Clock, Flaky
from tests.execution.test_protection import take_profit  # noqa: F401  (autouse fixture)
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    CHECK_AT,
    allocate,
    check,
    close_intent,
    decide,
    fund,
    owner_of,
    publish,
)

pytestmark = requires_db

SEQUENCES = int(os.environ.get("DRAIN_SEQUENCES", "60"))
SEED = int(os.environ.get("DRAIN_SEED", "0"))
ENDINGS = 10
FIVE = timedelta(minutes=5)
INSTRUMENTS = ("BTC-USD", "ETH-USD")
EXIT_FROM = FIRST_BAR + timedelta(minutes=55)
# low, high, open, volume
BARS: dict[str, tuple[str, str, str, str]] = {
    "quiet": ("100", "102", "101", "1000000"),
    "stop_reached": ("97", "100", "98.5", "1000000"),
    "stop_reached_thinly": ("97", "100", "98.5", "60"),
    "gap": ("88", "90", "89", "1000000"),
    "target_reached": ("106", "108", "107", "1000000"),
}
LINKS: list[dict[str, Any]] = [
    {},
    {},
    {"lost": 1},
    {"lost": 2},
    {"late": 1},
    {"refuse_stops": True},
    {"crash": "before"},
    {"crash": "after"},
]


class CrashError(BaseException):
    """The process dies: nothing in the application catches it."""


class OneTransaction:
    """Stands in for the engine: every transaction is a savepoint of one connection."""

    def __init__(self, conn: AsyncConnection) -> None:
        self.conn = conn

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        async with self.conn.begin_nested():
            yield self.conn

    connect = begin

    def execution_options(self, **_: Any) -> OneTransaction:
        return Autocommit(self.conn)


class Autocommit(OneTransaction):
    """A connection of its own in autocommit: ending it undoes nothing done elsewhere."""

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        yield self.conn


@dataclass
class Link(Flaky):
    """The venue behind a link that also refuses stops, or takes the process down."""

    refuse_stops: bool = False
    crash: str | None = None  # "before" or "after" the venue took the order

    async def place(self, request: OrderRequest) -> VenueOrder:
        if self.refuse_stops and request.order_type == "stop":
            raise OrderRefusedError("stops are not accepted now")
        if self.crash == "before":
            raise CrashError
        placed = await super().place(request)
        if self.crash == "after":
            raise CrashError
        return placed


@dataclass(frozen=True)
class Desk:
    entries: tuple[int, int]  # approved risk checks, one per instrument
    exit_decision: int
    owner: Any
    instruments: dict[str, int]


Holdings = dict[str, dict[str, Decimal]]


async def holdings(conn: AsyncConnection) -> Holdings:
    ours = await conn.execute(
        text(
            "SELECT o.instrument, sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity "
            "END) AS q FROM fills f JOIN orders o ON o.id = f.order_id GROUP BY 1"
        )
    )
    venue = await conn.execute(
        text(
            "SELECT o.instrument, sum(CASE WHEN o.side = 'buy' THEN f.quantity ELSE -f.quantity "
            "END) AS q FROM paper_venue_fills f JOIN paper_venue_orders o "
            "ON o.client_order_id = f.client_order_id GROUP BY 1"
        )
    )
    account = await conn.scalar(
        text("SELECT positions FROM paper_account_snapshots ORDER BY id DESC LIMIT 1")
    )
    return {
        "fills": {r.instrument: r.q for r in ours},
        "venue": {r.instrument: r.q for r in venue},
        "account": {p["instrument"]: Decimal(p["quantity"]) for p in account},
    }


def grown(before: Holdings, after: Holdings) -> list[str]:
    return [
        f"{source} {instrument}: {before[source].get(instrument, 0)} -> {quantity}"
        for source, held in after.items()
        for instrument, quantity in held.items()
        if quantity > before[source].get(instrument, Decimal(0))
    ]


class Sequence:
    def __init__(self, conn: AsyncConnection, desk: Desk, rng: random.Random) -> None:
        self.conn, self.desk, self.rng = conn, desk, rng
        self.engine: Any = OneTransaction(conn)
        self.clock = Clock(CHECK_AT)
        self.log: list[str] = []

    def executor(self, **link: Any) -> tuple[Executor, PaperVenue]:
        venue = PaperVenue(self.engine, "legacy", now=self.clock)
        return Executor(
            self.engine, Link(venue, **link), mode=TradingMode.PAPER, now=self.clock
        ), venue

    async def cycle(self, **link: Any) -> None:
        ex, venue = self.executor(**link)
        try:
            await ExecutionCycle([CycleDesk(ex, venue)]).run()
        except CrashError:
            self.log.append("crashed")

    async def bar(self, kind: str) -> None:
        """The next five-minute bar of both instruments, and the moment it closes."""
        low, high, opened, volume = map(Decimal, BARS[kind])
        start = max(self.clock.t, FIRST_BAR)
        start -= timedelta(minutes=start.minute % 5, seconds=start.second)
        for iid in self.desk.instruments.values():
            candle = Candle(Interval.M5, start, opened, high, low, opened, volume)
            await repo.insert_candles(self.conn, iid, [candle], source=CandleSource.PROVIDER)
        self.clock.t = start + FIVE

    async def execute(self, check_id: int, how: str) -> None:
        ex, _ = self.executor(
            lost=how == "lost", late=how == "late", crash={"dies": "before"}.get(how)
        )
        if how == "unsent":

            async def keep(order: StoredOrder) -> StoredOrder:
                return order

            ex._send = keep  # type: ignore[method-assign]
        with suppress(TradingHaltedError, CrashError):
            try:
                await ex.execute(check_id)
            except NotExecutableError as exc:
                self.log.append("buy_paused" if "are paused (A17" in str(exc) else "buy_refused")

    async def pause(self) -> None:
        _, changed = await entry_pause.engage(self.conn, self.desk.owner, reason="A17")
        assert changed

    async def beginning(self, *, paused: bool = True) -> None:
        """Entries over a bad link, the pause at any point among them, then the drain. Not
        ``paused``: one entry, then all of it booked, so only a new buy can add anything."""
        ways = ["sent"] * 5 + ["lost", "late", "dies", "unsent"]
        steps: list[Callable[[], Awaitable[None]]] = [
            partial(self.execute, c, self.rng.choice(ways)) for c in self.desk.entries
        ]
        if paused:
            if self.rng.choice([1, 2, 2, 2]) == 1:
                steps.pop()  # still approved, and tried only once the pause is in force
            steps.append(self.pause)
        else:
            # Sent at once: one never sent would go out in a later pass and add its own fill.
            steps = [partial(self.execute, self.desk.entries[0], "sent")]
        for step in steps:
            await step()
        for _ in range(12):
            await self.bar(self.rng.choice(["quiet", "quiet", "stop_reached_thinly"]))
            await self.cycle(**self.rng.choice(LINKS))
            await self.acknowledge()
            if not paused:
                if (await entry_pause.drain(self.conn)).done:
                    return
                continue
            try:
                async with self.conn.begin_nested():
                    await entry_pause.declare_in_force(self.conn, self.desk.owner, reason="d")
                return
            except PauseConflictError:
                continue
        left = await entry_pause.drain(self.conn)
        orders = await self.conn.execute(
            text("SELECT instrument, side, purpose, state, reason, submit_attempts FROM orders")
        )
        raise AssertionError(f"the drain never ended: {left}, {[tuple(o) for o in orders]}")

    async def exit(self) -> None:
        """The strategy decides to leave, and the risk service approves."""
        while self.clock.t < EXIT_FROM:
            await self.bar("quiet")
        await self.cycle()
        verdict = await checks.evaluate(
            self.conn, self.desk.owner, self.desk.exit_decision, now=self.clock.t
        )
        self.log.append(f"exit_{verdict.outcome}")

    async def acknowledge(self) -> None:
        for row in (
            await self.conn.execute(text("SELECT id FROM alerts WHERE acknowledged_at IS NULL"))
        ).all():
            await alerts.acknowledge(
                self.conn, self.desk.owner, row.id, note="seen", now=self.clock.t
            )

    async def event(self, *, first: bool) -> None:
        """One thing that happens, then a bar and a pass of the cycle. Exits mostly come
        first: later the stop has usually sold already."""
        exits = ["exit"] * (6 if first else 1)
        what = self.rng.choice(["pass"] * 6 + ["acknowledge", "acknowledge", "buy", *exits])
        if what == "exit":
            await self.exit()
        elif what == "acknowledge":
            await self.acknowledge()
        elif what == "buy":
            await self.execute(self.rng.choice(self.desk.entries), "sent")
        kind = self.rng.choice(list(BARS))
        link = self.rng.choice(LINKS)
        self.log += [what, kind, *link]
        await self.bar(kind)
        await self.cycle(**link)

    async def ending(self) -> list[str]:
        """Random events. Returns what grew, if anything did."""
        before = await holdings(self.conn)
        for n in range(self.rng.randint(2, 6)):
            await self.event(first=n == 0)
            after = await holdings(self.conn)
            if found := grown(before, after):
                return found
            before = after
        return []

    async def happened(self) -> list[str]:
        rows = await self.conn.execute(
            text(
                "SELECT DISTINCT CASE WHEN state IN ('filled', 'open', 'partially_filled') "
                "THEN purpose || ' ' || side || ' ' || state "
                "ELSE side || ' ' || coalesce(reason, state) END AS what FROM orders"
            )
        )
        return [r.what for r in rows] + self.log


def two_entries(env: REnv) -> Desk:
    publish(env)
    fund(env)
    allocate(env, 3, "5000")
    allocate(env, 1, "5000")
    stored = {s: decide(env, s) for s in (1, 3)}
    verdicts = {s: check(env, d.id) for s, d in stored.items()}
    assert {v.outcome for v in verdicts.values()} == {"approved"}
    opened = stored[1].decision
    assert isinstance(opened, TradeIntent)
    moved = ("bar_open_time", "data_as_of", "decided_at", "expires_at")
    later: dict[str, datetime] = {n: getattr(opened, n) + timedelta(hours=1) for n in moved}
    leaving = replace(stored[1], decision=opened.model_copy(update=later))
    exit_decision = close_intent(env, leaving, strategy_id=1)

    async def ids(conn: Any) -> dict[str, int]:
        found = {}
        for name in INSTRUMENTS:
            iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=name)
            assert iid is not None
            found[name] = iid
        return found

    return Desk(
        entries=(verdicts[1].id, verdicts[3].id),
        exit_decision=exit_decision,
        owner=owner_of(env),
        instruments=_run(ids, env.url),
    )


def play(env: REnv, desk: Desk, sequences: int, *, paused: bool = True) -> tuple[Any, Any]:
    """Run ``sequences`` endings. Returns what grew, by seed, and what was seen to happen."""

    async def go() -> tuple[dict[str, list[str]], Counter[str]]:
        failed: dict[str, list[str]] = {}
        seen: Counter[str] = Counter()
        engine = create_async_engine(env.url)
        try:
            async with engine.connect() as conn:
                for first in range(SEED, SEED + sequences, ENDINGS):
                    async with conn.begin() as whole:
                        start = Sequence(conn, desk, random.Random(first))  # noqa: S311
                        await start.beginning(paused=paused)
                        for seed in range(first, min(first + ENDINGS, SEED + sequences)):
                            branch = await conn.begin_nested()
                            rng = random.Random(f"{seed}")  # noqa: S311
                            end = Sequence(conn, desk, rng)
                            end.clock.t = start.clock.t
                            if grew := await end.ending():
                                failed[f"seed {seed}"] = [*grew, *end.log]
                            seen.update(set(await end.happened()))
                            await branch.rollback()
                        await whole.rollback()
        finally:
            await engine.dispose()
        return failed, seen

    return asyncio.run(go())


@pytest.fixture(autouse=True)
def nothing_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """Engaging also holds every version, and a hold refuses entries on its own. It is left out
    here, so that the pause alone has to keep the property."""

    async def not_held(*_: Any) -> None:
        return None

    monkeypatch.setattr("app.execution.executor.held_for_entry", not_held)


def test_no_legacy_holding_grows_once_the_pause_is_in_force(desk: REnv) -> None:
    failed, seen = play(desk, two_entries(desk), SEQUENCES)
    print(f"{SEQUENCES} sequences from seed {SEED}: {dict(seen.most_common())}")
    assert failed == {}
    # The sample would prove little if these had not happened in it.
    for what in (
        "stop sell filled",
        "take_profit sell filled",
        "decision sell filled",
        "buy not_placed",
        "crashed",
        "refuse_stops",
        "buy_paused",  # an approval still good, refused for the pause and nothing else
    ):
        assert seen[what] > 0, (what, dict(seen))


def test_the_property_can_fail(desk: REnv) -> None:
    """The control: without the pause, the same events do buy more."""
    failed, _ = play(desk, two_entries(desk), 60, paused=False)
    assert failed != {}
