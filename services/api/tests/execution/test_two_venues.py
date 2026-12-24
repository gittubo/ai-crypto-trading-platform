"""One venue, two accounts: neither sees, moves or stops the other (plan PH-2B; T107, T109's
cycle side and T114). The second account is a test-only one (M8)."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core import accounts
from app.core.safety import TradingMode
from app.execution.adapter import OrderRefusedError
from app.execution.cycle import CycleReport, Desk, ExecutionCycle
from app.execution.executor import (
    DOUBT_KINDS,
    Executor,
    WrongAccountError,
    protection_report,
)
from app.execution.orders import Purpose, client_order_id
from app.execution.paper import PaperRefusal, PaperVenue
from app.execution.paper_reads import PaperReads
from app.execution.pass_lock import pass_locks
from app.execution.reconcile import Reconciler
from app.execution.venue_reads import VenueAccount
from app.execution.worker import cycle_for
from app.market_data.types import Candle, Interval
from app.risk import alerts, kill_switch
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_entry_pause import move
from tests.execution.test_executor import FIRST_BAR, Clock, bars, m5
from tests.execution.test_paper_accounts import copy_row, other
from tests.execution.test_paper_venue import request
from tests.execution.test_reconcile import FILLED_AT, LATER, Lying, lying, open_alerts, stranger
from tests.research.conftest import REnv
from tests.risk.test_checks import (
    CHECK_AT,
    T0,
    check,
    close_intent,
    decide,
    owner_of,
    principal_of,
    unguarded,
)
from tests.risk.test_two_accounts import LEGACY, NEW, SECOND, two

__all__ = ["two"]
pytestmark = requires_db
BOTH = (LEGACY, SECOND)


def on_engine(env: REnv, step: Callable[[AsyncEngine], Awaitable[Any]]) -> Any:
    async def go() -> Any:
        engine = create_async_engine(env.url)
        try:
            return await step(engine)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def desk(engine: AsyncEngine, name: str, at: Any, liar: Lying | None = None) -> Desk:
    clock = Clock(at)
    venue = PaperVenue(engine, name, now=clock)
    if liar is not None:
        liar.inner = venue
    return Desk(Executor(engine, liar or venue, mode=TradingMode.PAPER, now=clock), venue)


def cycle(env: REnv, at: Any = CHECK_AT, **liars: Lying) -> CycleReport:
    async def go(engine: AsyncEngine) -> CycleReport:
        return await ExecutionCycle([desk(engine, n, at, liars.get(n)) for n in BOTH]).run()

    report: CycleReport = on_engine(env, go)
    return report


def book(env: REnv, account_id: str) -> list[tuple[str, str]]:
    rows = env.sql(
        "SELECT purpose, state FROM orders WHERE account_id = :a ORDER BY id", a=account_id
    )
    return [(r.purpose, r.state) for r in rows]


def cids(env: REnv, table: str, account_id: str) -> set[str]:
    rows = env.sql(f"SELECT client_order_id FROM {table} WHERE account_id = :a", a=account_id)  # noqa: S608
    return {r.client_order_id for r in rows}


@pytest.fixture
def approved(two: REnv) -> REnv:
    """An approved entry in BTC-USD on each account, of different sizes."""
    for strategy_id in (1, 2):
        result = check(two, decide(two, strategy_id).id)
        assert result.outcome == "approved", result.failures
    return two


@pytest.fixture
def holding(approved: REnv) -> REnv:
    """Both accounts hold BTC-USD, each with a working stop."""
    first = cycle(approved)
    assert (first.executed, first.skipped) == (2, [])
    bars(approved, m5(FIRST_BAR))
    second = cycle(approved, FILLED_AT)
    assert (second.protected, second.skipped) == (2, [])
    for name in BOTH:
        assert book(approved, name) == [("decision", "filled"), ("stop", "open")]
    return approved


# -- T107 --------------------------------------------------------------------------------------


def test_every_read_contains_the_accounts_own_activity_only(holding: REnv) -> None:
    async def go(engine: AsyncEngine) -> dict[str, Any]:
        reads = PaperReads(engine, clock_skew_max=timedelta(0), now=Clock(LATER))
        seen = {}
        for name, partner in (BOTH, BOTH[::-1]):
            mine, theirs = VenueAccount(name), cids(holding, "orders", partner)
            history = (await reads.order_history(mine, T0)).value
            seen[name] = {
                "held": (await reads.balances(mine)).value.of("BTC").total,
                "open": {o.client_order_id for o in (await reads.open_orders(mine)).value},
                "closed": {c.order.client_order_id for c in history},
                "filled": sum(f.quantity for c in history for f in c.fills),
                "theirs": [
                    ((await reads.lookup(mine, c)).value, (await reads.fills(mine, c)).value)
                    for c in theirs
                ],
            }
        return seen

    seen = on_engine(holding, go)
    for name in BOTH:
        bought = holding.sql(
            "SELECT quantity FROM orders WHERE account_id = :a AND side = 'buy'", a=name
        ).scalar_one()
        assert seen[name]["held"] == seen[name]["filled"] == bought
        assert seen[name]["open"] | seen[name]["closed"] == cids(holding, "orders", name)
        assert seen[name]["theirs"] == [(None, ())] * 2
    assert seen[LEGACY]["held"] != seen[SECOND]["held"]


def test_an_adapter_neither_finds_nor_touches_another_accounts_orders(holding: REnv) -> None:
    async def go(engine: AsyncEngine) -> None:
        for name, partner in (BOTH, BOTH[::-1]):
            venue = PaperVenue(engine, name, now=Clock(LATER))
            mine = cids(holding, "paper_venue_orders", name)
            assert {o.client_order_id for o in await venue.open_orders()} < mine
            held = holding.sql(
                "SELECT sum(quantity) FROM paper_venue_fills WHERE account_id = :a", a=name
            ).scalar_one()
            assert await venue.holdings() == {"BTC-USD": held}
            for cid in cids(holding, "paper_venue_orders", partner):
                assert await venue.lookup(cid) is None and await venue.fills(cid) == []
                with pytest.raises(OrderRefusedError) as refusal:
                    await venue.cancel(cid)
                assert refusal.value.code == PaperRefusal.NO_SUCH_ORDER

    on_engine(holding, go)
    assert holding.sql("SELECT count(*) FROM orders WHERE state = 'open'").scalar_one() == 2


def test_an_account_matches_its_own_orders_only(approved: REnv) -> None:
    cycle(approved)
    bars(approved, m5(FIRST_BAR))

    async def go(engine: AsyncEngine) -> int:
        return await PaperVenue(engine, SECOND, now=Clock(FILLED_AT)).match()

    assert on_engine(approved, go) == 1
    rows = approved.sql("SELECT account_id FROM paper_venue_fills").all()
    assert [r.account_id for r in rows] == [SECOND]


@pytest.mark.parametrize(("wrong", "right"), [BOTH, BOTH[::-1]])
def test_a_disagreement_belongs_to_one_account(holding: REnv, wrong: str, right: str) -> None:
    """A difference at one account's venue is that account's finding, under its own key."""

    async def go(engine: AsyncEngine) -> tuple[int, int]:
        liar = Lying(None, extra_held={"BTC-USD": Decimal(1)})  # type: ignore[arg-type]
        bad = await Reconciler(desk(engine, wrong, LATER, liar).executor).run()
        good = await Reconciler(desk(engine, right, LATER).executor).run()
        return len(bad.findings), len(good.findings)

    assert on_engine(holding, go) == (1, 0)
    (alert,) = (a for a in open_alerts(holding) if a.kind == "holdings_mismatch")
    key = "holdings:paper:BTC-USD"
    assert alert.dedupe_key == (key if wrong == LEGACY else f"account:{SECOND}:{key}")
    subject = holding.sql(
        "SELECT subject FROM alerts WHERE kind = 'holdings_mismatch'"
    ).scalar_one()
    assert subject.startswith("account second: ") == (wrong == SECOND)


@pytest.mark.parametrize("broken", BOTH)
def test_one_accounts_failure_ends_its_own_pass_only(approved: REnv, broken: str) -> None:
    fine = next(n for n in BOTH if n != broken)
    cycle(approved)
    bars(approved, m5(FIRST_BAR))
    # The venue connection of one account drops during reconciliation.
    with pytest.raises(OSError, match="connection reset"):
        cycle(approved, FILLED_AT, **{broken: Lying(None, broken=True)})  # type: ignore[arg-type]
    booked = approved.sql(
        "SELECT account_id, source FROM paper_account_snapshots WHERE source <> 'deposit' "
        "ORDER BY id"
    ).all()
    assert [(r.account_id, r.source) for r in booked] == [(fine, "fill"), (fine, "mark")]
    assert ("decision", "filled") in book(approved, fine)


def test_a_refusal_on_one_account_leaves_the_other_trading(approved: REnv) -> None:
    class Refusing(Lying):
        async def place(self, request: Any) -> Any:
            raise OrderRefusedError("no", code="busy")

    report = cycle(approved, second=Refusing(None))  # type: ignore[arg-type]
    assert report.halted is None
    assert book(approved, LEGACY) == [("decision", "open")]
    assert book(approved, SECOND) == [("decision", "rejected")]


@pytest.mark.parametrize("name", BOTH)
def test_a_lost_stop_is_replaced_on_its_own_account(holding: REnv, name: str) -> None:
    """Both hold the same instrument, both entries are filled, and one stop is gone."""
    settled = cycle(holding, FILLED_AT)
    assert (settled.protected, settled.skipped) == (0, [])  # nothing is left to protect
    stop = holding.sql(
        "SELECT client_order_id FROM orders WHERE purpose = 'stop' AND account_id = :a", a=name
    ).scalar_one()

    async def lose(engine: AsyncEngine) -> None:
        await PaperVenue(engine, name, now=Clock(FILLED_AT)).cancel(stop)

    on_engine(holding, lose)
    report = cycle(holding, LATER)
    assert report.skipped == [] and report.protected == 2  # the lost one, and its replacement
    partner = next(n for n in BOTH if n != name)
    assert book(holding, name) == [
        ("decision", "filled"),
        ("stop", "cancelled"),
        ("stop", "open"),
    ]
    assert book(holding, partner) == [("decision", "filled"), ("stop", "open")]


@pytest.mark.parametrize("name", BOTH)
def test_a_missing_stop_is_reported_for_its_own_account(holding: REnv, name: str) -> None:
    """The partner's working stop does not hide it, nor does the partner's newer fill."""
    partner = next(n for n in BOTH if n != name)
    stop = holding.sql(
        "SELECT client_order_id FROM orders WHERE purpose = 'stop' AND account_id = :a", a=name
    ).scalar_one()
    unguarded(
        holding,
        "fills",
        "UPDATE fills SET filled_at = :t WHERE account_id = :a",
        t=LATER,
        a=partner,
    )

    async def go(engine: AsyncEngine) -> dict[str, set[str]]:
        await PaperVenue(engine, name, now=Clock(FILLED_AT)).cancel(stop)
        found: dict[str, set[str]] = {}
        for n in BOTH:
            report = await Reconciler(desk(engine, n, LATER).executor).run()
            found[n] = {f.kind for f in report.findings}
        return found

    assert on_engine(holding, go) == {name: {"unprotected_position"}, partner: set()}


def test_an_exit_clears_the_protection_of_its_own_account_only(holding: REnv) -> None:
    now = FILLED_AT + timedelta(minutes=1)
    approval = check(holding, close_intent(holding, decide(holding, 2), 3), now=now)
    assert approval.outcome == "approved", approval.failures

    async def go(engine: AsyncEngine) -> None:
        await desk(engine, SECOND, now).executor.execute(approval.id)

    on_engine(holding, go)
    assert book(holding, SECOND)[1:] == [("stop", "cancelled"), ("decision", "open")]
    assert book(holding, LEGACY) == [("decision", "filled"), ("stop", "open")]


# One the second account's venue balance covers.
BUY: dict[str, Any] = {
    "side": "buy",
    "order_type": "market",
    "stop_price": None,
    "limit_price": Decimal(100),
}


def test_an_order_unknown_to_us_is_found_on_its_own_account(two: REnv) -> None:
    async def go(engine: AsyncEngine) -> list[int]:
        venue = PaperVenue(engine, SECOND, now=Clock(CHECK_AT))
        await venue.place(request(client_order_id=other(1), **BUY))
        found = []
        for name in BOTH:
            report = await Reconciler(desk(engine, name, CHECK_AT).executor).run()
            found.append(len(report.findings))
        return found

    assert on_engine(two, go) == [0, 1]


def test_another_accounts_order_is_unknown_to_this_one(holding: REnv) -> None:
    """The venue working, for one account, an id the platform recorded for the other."""
    theirs = min(cids(holding, "orders", LEGACY))
    liar = lying(extra_open=[replace(stranger(1), client_order_id=theirs)])

    async def go(engine: AsyncEngine) -> Any:
        return await Reconciler(desk(engine, SECOND, LATER, liar).executor).run()

    kinds = {f.kind: f.subject for f in on_engine(holding, go).findings}
    assert theirs in kinds["unknown_venue_order"]


def test_an_executor_refuses_another_accounts_work(holding: REnv) -> None:
    async def go(engine: AsyncEngine) -> None:
        for name, partner in (BOTH, BOTH[::-1]):
            executor = desk(engine, name, LATER).executor
            for cid in cids(holding, "orders", partner):
                with pytest.raises(WrongAccountError):
                    await executor.sync(cid)
            entry = holding.sql(
                "SELECT client_order_id FROM orders WHERE side = 'buy' AND account_id = :a",
                a=partner,
            ).scalar_one()
            with pytest.raises(WrongAccountError):
                await executor.protect(entry)

    on_engine(holding, go)


def test_an_executor_refuses_another_accounts_approval(approved: REnv) -> None:
    async def go(engine: AsyncEngine) -> None:
        for name, partner in (BOTH, BOTH[::-1]):
            check_id = approved.sql(
                "SELECT id FROM risk_checks WHERE account_id = :a", a=partner
            ).scalar_one()
            with pytest.raises(WrongAccountError):
                await desk(engine, name, CHECK_AT).executor.execute(check_id)

    on_engine(approved, go)
    assert approved.sql("SELECT count(*) FROM orders").scalar_one() == 0


def test_a_doubt_about_one_account_says_nothing_about_the_other(holding: REnv) -> None:
    async def go(engine: AsyncEngine) -> None:
        liar = Lying(None, extra_held={"BTC-USD": Decimal(1)})  # type: ignore[arg-type]
        await Reconciler(desk(engine, LEGACY, LATER, liar).executor).run()

    on_engine(holding, go)
    report = {p.account_id: p for p in _run(lambda c: protection_report(c, "paper"), holding.url)}
    assert report[SECOND].status == "protected" and report[SECOND].doubt is None
    assert report[LEGACY].doubt is not None and "holdings_mismatch" in DOUBT_KINDS


def test_a_failed_stop_of_one_account_says_nothing_about_the_other(holding: REnv) -> None:
    for name in BOTH:
        key = accounts.scoped(name, "protection:rejected:paper:BTC-USD")
        _run(
            lambda c, k=key: alerts.raise_alert(  # type: ignore[misc]
                c,
                principal_of(holding, "system"),
                kind="protection_failed",
                subject="s",
                detail="d",
                dedupe_key=k,
                now=T0,
            ),
            holding.url,
        )
        report = {
            p.account_id: p.doubt
            for p in _run(lambda c: protection_report(c, "paper"), holding.url)
        }
        assert report[name] is not None
        if name == LEGACY:
            assert report[SECOND] is None


# -- pause, inertness and the kill switch -------------------------------------------------------


def test_the_venue_judges_a_buy_by_its_own_accounts_state(two: REnv) -> None:
    move(two, "open", "engaged")
    buy = BUY

    async def go(engine: AsyncEngine) -> None:
        def venue(name: str) -> PaperVenue:
            return PaperVenue(engine, name, now=Clock(CHECK_AT))

        with pytest.raises(OrderRefusedError) as paused:
            await venue(LEGACY).place(request(client_order_id=other(1), **buy))
        assert paused.value.code == PaperRefusal.ENTRIES_PAUSED
        placed = await venue(SECOND).place(request(client_order_id=other(2), **buy))
        assert placed.status == "open"
        for n, order in enumerate((buy, {}), start=3):  # an inert account takes no sell either
            with pytest.raises(OrderRefusedError) as inert:
                await venue(NEW).place(request(client_order_id=other(n), **order))
            assert inert.value.code == PaperRefusal.ENTRIES_PAUSED

    on_engine(two, go)


def test_the_kill_switch_stops_the_pass_of_both(approved: REnv) -> None:
    cycle(approved)
    bars(approved, m5(FIRST_BAR))
    _run(
        lambda c: kill_switch.engage(c, owner_of(approved), reason="t", via="api"),
        approved.url,
    )
    report = cycle(approved, FILLED_AT)
    assert report.halted is not None and report.protected == 0
    for name in BOTH:
        assert book(approved, name) == [("decision", "filled")]  # booked, and no stop placed


def test_the_worker_runs_one_pass_per_registered_account(two: REnv) -> None:
    async def go(engine: AsyncEngine) -> list[str]:
        return [d.account_id for d in (await cycle_for(engine, None)).desks]

    assert on_engine(two, go) == [LEGACY, NEW, SECOND]


# -- T114 ---------------------------------------------------------------------------------------


def test_ids_of_different_accounts_never_collide() -> None:
    """Random orders on both accounts, deliberately with the same keys, and made again as a
    restarted process would: each always has one id, and no two share one."""
    purposes: tuple[Purpose, ...] = ("decision", "stop", "take_profit")
    for seed in range(20):
        rng = random.Random(seed)  # noqa: S311 - a reproducible test, not a secret
        keys = [f"{rng.getrandbits(64):x}#{rng.randrange(3)}" for _ in range(100)]
        asked = [
            (rng.choice([*BOTH, NEW]), rng.choice(purposes), rng.choice(keys)) for _ in range(500)
        ]
        first = {a: client_order_id(*a) for a in asked}
        assert len(set(first.values())) == len(first)
        rng.shuffle(asked)
        assert {a: client_order_id(*a) for a in asked} == first


def test_an_order_is_judged_under_its_own_accounts_profile(holding: REnv) -> None:
    """Not under that of the account which recorded the same id: ``legacy_paper`` would let a
    buy without a worst price through."""
    theirs = min(cids(holding, "orders", LEGACY))

    async def go(engine: AsyncEngine) -> None:
        with pytest.raises(OrderRefusedError) as refusal:
            await PaperVenue(engine, SECOND, now=Clock(LATER)).place(
                request(**(BUY | {"client_order_id": theirs, "limit_price": None}))
            )
        assert refusal.value.code == PaperRefusal.UNPRICED_BUY

    on_engine(holding, go)


def test_a_stop_the_market_passed_is_refused_once_and_alerted(approved: REnv) -> None:
    """``conservative`` refuses it through the whole pass: no retry, one critical alert, and
    the legacy account's stop works as before."""
    cycle(approved)
    o, h, lo, c = (Decimal(p) for p in ("100", "101", "80", "80"))
    bars(approved, Candle(Interval.M5, FIRST_BAR, o, h, lo, c, Decimal(1000)))
    cycle(approved, FILLED_AT)
    assert book(approved, LEGACY) == [("decision", "filled"), ("stop", "open")]
    refused = [("decision", "filled"), ("stop", "rejected")]
    assert book(approved, SECOND) == refused

    def failures() -> list[tuple[str, str]]:
        found = [a for a in open_alerts(approved) if a.kind == "protection_failed"]
        return [(a.dedupe_key, a.detail) for a in found]

    (alert,) = failures()
    assert SECOND in alert[0] and "already at or below the stop" in alert[1]
    cycle(approved, FILLED_AT + timedelta(minutes=1))
    assert book(approved, SECOND) == refused
    assert failures() == [alert]


def test_a_buy_the_venue_has_no_money_for_is_final_and_reserves_nothing(approved: REnv) -> None:
    unguarded(approved, "paper_venue_cash", "UPDATE paper_venue_cash SET amount = 1")
    cycle(approved)
    assert book(approved, LEGACY) == [("decision", "open")]
    assert book(approved, SECOND) == [("decision", "rejected")]
    assert cids(approved, "paper_venue_orders", SECOND) == set()
    cycle(approved, CHECK_AT + timedelta(minutes=1))
    assert book(approved, SECOND) == [("decision", "rejected")]


def test_the_book_refuses_an_id_another_account_used(two: REnv) -> None:
    async def go(engine: AsyncEngine) -> None:
        await PaperVenue(engine, LEGACY, now=Clock(CHECK_AT)).place(request(**BUY))
        with pytest.raises(OrderRefusedError) as refusal:
            await PaperVenue(engine, SECOND, now=Clock(CHECK_AT)).place(request(**BUY))
        assert refusal.value.code == PaperRefusal.CLIENT_ORDER_ID_REUSED

    on_engine(two, go)
    with pytest.raises(DBAPIError, match="uq_paper_venue_orders_client"):
        copy_row(two, "paper_venue_orders", SECOND, venue_order_id="x")


def test_a_pass_running_for_one_account_does_not_hold_up_the_other(approved: REnv) -> None:
    """The lock on passes is the account's own (D-A8, plan revision 1.46)."""

    async def go(engine: AsyncEngine) -> CycleReport:
        async with pass_locks(engine) as locks:
            assert await locks.take(LEGACY)
            return await asyncio.to_thread(cycle, approved)

    report: CycleReport = on_engine(approved, go)
    assert report.overlapped == [LEGACY]
    assert book(approved, LEGACY) == []
    assert book(approved, SECOND) == [("decision", "open")]


def test_a_pass_held_up_on_one_account_leaves_the_other_to_the_next(
    approved: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    match = PaperVenue.match
    reports: list[CycleReport] = []

    async def slow(venue: PaperVenue) -> int:
        monkeypatch.setattr(PaperVenue, "match", match)
        reports.append(await asyncio.to_thread(cycle, approved))
        return await match(venue)

    monkeypatch.setattr(PaperVenue, "match", slow)
    first = cycle(approved)
    assert [r.overlapped for r in reports] == [[LEGACY]]
    assert first.overlapped == []
    assert book(approved, LEGACY) == book(approved, SECOND) == [("decision", "open")]
