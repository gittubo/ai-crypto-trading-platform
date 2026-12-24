"""The legacy paper account's outputs, replayed against a stored record (T111, T118, and the
regression part of T110; protective-halt plan, PH-2).

``legacy_replay.json`` was captured at commit ``e99b502``, before the platform had more
than one paper account. Each scenario drives the whole execution cycle against PostgreSQL and
compares every row it leaves behind, the reports and the paper evidence verdict with that
record. The legacy account keeps its accounting and its stop behaviour (D-A9), so a
difference here is a defect, not a reason to capture again.

Only two things may differ: columns and keys in ``ADDED``, which later milestones add, and
the wall-clock columns, which are left out.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from app.contracts.intents import TradeIntent
from app.execution.accounting import pnl_by_version
from app.execution.adapter import OrderRefusedError
from app.execution.executor import protection_report
from app.execution.paper import VENUE, PaperVenue
from app.execution.types import OrderRequest, OrderState, VenueOrder
from app.market_data.types import Candle, Interval
from app.monitoring import evidence
from app.monitoring.service import version_health
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_accounting import apply, filled
from tests.execution.test_cycle import cycle
from tests.execution.test_executor import FIRST_BAR, Clock, Flaky, approved, bars, m5, run
from tests.execution.test_protection import PLACED, take_profit  # noqa: F401  (autouse fixture)
from tests.execution.test_protective_halt import acknowledge, failures
from tests.execution.test_reconcile import Lying
from tests.monitoring.test_drift_db import ENTERED, backtest, enter_paper
from tests.monitoring.test_evidence import NOW, OBSERVED, dd, health, inputs, sf
from tests.research.conftest import REnv
from tests.risk.test_checks import CHECK_AT, check, close_intent, decide

RECORD = Path(__file__).with_name("legacy_replay.json")
# What later milestones add beside the legacy record, and its one value on an account that is
# not paused. Nothing else may appear.
ADDED = {
    "account_id": "legacy",
    "accounting_model": "legacy",
    "entries_paused": None,
    "venue_profile": "legacy_paper",
    "profile_version": 2,
    "profile_note": None,
    "stop_price_raw": None,
    "stop_tick": None,
}

# Rows are compared whole, less the columns the database stamps with its own clock.
TABLES = {
    "orders": (),
    "order_events": ("created_at",),
    "fills": ("recorded_at",),
    "paper_account_snapshots": ("created_at",),
    "strategy_allocations": ("created_at",),
    "risk_checks": ("created_at",),
    "paper_venue_orders": (),
    "paper_venue_fills": (),
    "alerts": ("created_at",),
}


def at(minutes: int) -> datetime:
    """10:15 and ``minutes``."""
    return FIRST_BAR + timedelta(minutes=minutes)


def plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def candle(
    minutes: int, low: str, high: str, *, start: str | None = None, volume: str = "1000000"
) -> Candle:
    lo, hi = Decimal(low), Decimal(high)
    mid = (lo + hi) / 2
    opened = mid if start is None else Decimal(start)
    return Candle(Interval.M5, at(minutes), opened, hi, lo, mid, Decimal(volume))


# -- scenarios ---------------------------------------------------------------------------------


def lying(**kw: Any) -> Lying:
    return Lying(None, **kw)  # type: ignore[arg-type]  # the venue is set per run


def enter(env: REnv, *, first: Lying | None = None, second: Lying | None = None) -> None:
    """An approved entry, sent at 10:12, filled by the 10:15 bar and protected at 10:20."""
    approved(env)
    cycle(env, CHECK_AT, liar=first)
    bars(env, m5(FIRST_BAR))
    cycle(env, at(5), liar=second)


def stop_fills(env: REnv) -> None:
    enter(env)
    bars(env, candle(5, "97", "100"))
    cycle(env, at(10))
    cycle(env, at(11))


def take_profit_fills(env: REnv) -> None:
    enter(env)
    bars(env, candle(5, "106", "108"))
    cycle(env, at(10))
    cycle(env, at(11))


def strategy_exits(env: REnv) -> None:
    enter(env)
    bars(env, *(m5(at(n)) for n in range(5, 55, 5)))
    cycle(env, at(55))
    entry = decide(env)
    opened, hour = entry.decision, timedelta(hours=1)
    assert isinstance(opened, TradeIntent)
    # From the next bar: a version decides once per bar.
    moved = ("bar_open_time", "data_as_of", "decided_at", "expires_at")
    later = {name: getattr(opened, name) + hour for name in moved}
    decision = opened.model_copy(update=later)
    exit_id = close_intent(env, replace(entry, decision=decision), strategy_id=1)
    assert check(env, exit_id, now=at(55)).outcome == "approved"
    cycle(env, at(56))
    bars(env, m5(at(55)), m5(at(60), price="102"))
    cycle(env, at(65))


def stop_fills_in_part_then_gaps(env: REnv) -> None:
    enter(env)
    bars(env, candle(5, "96", "98", volume="100"))  # the stop sells 10 of about 20.5858
    cycle(env, at(10))
    bars(env, candle(10, "89", "91", start="90"))
    cycle(env, at(15))
    cycle(env, at(16))


def sends_are_lost(env: REnv) -> None:
    approved(env)
    cycle(env, CHECK_AT, liar=lying(lost=1))  # the entry, sent again a minute later
    cycle(env, CHECK_AT + timedelta(minutes=1))
    bars(env, m5(FIRST_BAR))
    cycle(env, at(5), liar=lying(lost=2))  # the stop, lost twice
    cycle(env, at(6))
    acknowledge(env, failures(env)[0].id)
    cycle(env, at(7))
    bars(env, m5(at(5)), candle(10, "97", "100"))
    cycle(env, at(15))


def the_entry_never_fills(env: REnv) -> None:
    approved(env)
    cycle(env, CHECK_AT)
    bars(env, m5(FIRST_BAR, price="110"))  # beyond the entry's worst price
    cycle(env, at(5))
    cycle(env, at(6))


@dataclass
class RefusesStops(Lying):
    async def place(self, request: OrderRequest) -> VenueOrder:
        if request.order_type == "stop":
            raise OrderRefusedError("stops are not accepted now")
        return await super().place(request)


def the_stop_is_rejected(env: REnv) -> None:
    enter(env, second=RefusesStops(None))  # type: ignore[arg-type]
    cycle(env, at(6))
    (alert,) = failures(env)
    acknowledge(env, alert.id)
    cycle(env, at(7))
    bars(env, m5(at(5)), candle(10, "97", "100"))
    cycle(env, at(15))


def the_venue_disagrees(env: REnv) -> None:
    enter(env)
    cycle(env, at(6), liar=lying(extra_held={"BTC-USD": Decimal(1)}))
    cycle(env, at(7))
    bars(env, candle(5, "97", "100"))
    cycle(env, at(10))


SCENARIOS: dict[str, Callable[[REnv], None]] = {
    f.__name__: f
    for f in (
        stop_fills,
        take_profit_fills,
        strategy_exits,
        stop_fills_in_part_then_gaps,
        sends_are_lost,
        the_entry_never_fills,
        the_stop_is_rejected,
        the_venue_disagrees,
    )
}


def judged(verdict: evidence.PaperVerdict) -> dict[str, Any]:
    """What policy v3 decided and measured. The criteria's wording is not policy."""
    body = evidence.as_dict(verdict)
    del body["reasons"]
    body["criteria"] = {c["name"]: c["status"] for c in verdict.criteria}
    return body


def outputs(env: REnv) -> dict[str, Any]:
    """Everything the account left behind, and what is reported from it."""
    out: dict[str, Any] = {}
    for table, clocks in TABLES.items():
        rows = env.sql(f"SELECT * FROM {table} ORDER BY id")  # noqa: S608  (fixed names)
        out[table] = [{k: v for k, v in r._mapping.items() if k not in clocks} for r in rows]
    out["audit"] = [
        [r.actor, r.action, r.payload]
        for r in env.sql(
            "SELECT actor, action, payload FROM audit_events WHERE actor = 'execution' "
            "OR action LIKE 'risk.%' ORDER BY occurred_at, action, CAST(payload AS text)"
        )
    ]
    out["pnl"] = [asdict(p) for p in _run(lambda c: pnl_by_version(c), env.url)]
    out["health"] = [asdict(h) for h in _run(lambda c: version_health(c, now=at(65)), env.url)]
    report = _run(lambda c: protection_report(c, VENUE), env.url)
    # T108 renames a legacy position's status; its quantities and any doubt stay.
    out["protection"] = [{k: v for k, v in asdict(p).items() if k != "status"} for p in report]
    out["evidence"] = judged(_run(lambda c: evidence.paper_evidence(c, 1, now=at(65)), env.url))
    return dict(plain(out))


def replay(env: REnv, name: str) -> dict[str, Any]:
    backtest(env, ENTERED - timedelta(hours=1), test_trades=50)
    enter_paper(env)
    SCENARIOS[name](env)
    return outputs(env)


def differences(before: Any, after: Any, path: str = "") -> list[str]:
    if isinstance(before, dict) and isinstance(after, dict):
        found = [f"{path}.{k} is new" for k in sorted(set(after) - set(before) - set(ADDED))]
        found += [
            f"{path}.{k} is {after[k]!r}, not {v!r}"
            for k, v in ADDED.items()
            if k in after and k not in before and after[k] != v
        ]
        found += [f"{path}.{k} is gone" for k in sorted(set(before) - set(after))]
        for k in sorted(set(before) & set(after)):
            found += differences(before[k], after[k], f"{path}.{k}")
        return found
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            return [f"{path} had {len(before)} entries, now {len(after)}"]
        return [
            d
            for i, (b, a) in enumerate(zip(before, after, strict=True))
            for d in differences(b, a, f"{path}[{i}]")
        ]
    return [] if before == after else [f"{path} was {before!r}, now {after!r}"]


def recorded() -> dict[str, Any]:
    return dict(json.loads(RECORD.read_text(encoding="utf-8")))


def db[F: Callable[..., Any]](test: F) -> F:
    for marker in requires_db:
        test = marker(test)
    return test


@db
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_the_legacy_account_replays_as_recorded(ready: REnv, name: str) -> None:
    assert differences(recorded()["scenarios"][name], replay(ready, name)) == []


def test_every_recorded_scenario_is_replayed() -> None:
    assert set(recorded()["scenarios"]) == set(SCENARIOS)


def test_the_comparison_sees_a_changed_a_new_and_a_missing_value() -> None:
    before = {"a": [{"x": "1"}], "b": 2}
    assert differences(before, {"a": [{"x": "1", "account_id": "legacy"}], "b": 2}) == []
    assert differences(before, {"a": [{"x": "2"}], "b": 2}) == [".a[0].x was '1', now '2'"]
    assert differences(before, {"a": [], "b": 2, "c": 3}) == [
        ".c is new",
        ".a had 1 entries, now 0",
    ]
    assert differences(before, {"a": [{"x": "1"}]}) == [".b is gone"]


# -- policy v3 (T110, regression) --------------------------------------------------------------


def verdicts() -> dict[str, Any]:
    """Policy v3 over fixed records, one per way a criterion can fall."""
    long_ago = NOW - timedelta(days=90)
    cases = {
        "all_but_shortfall": inputs(),
        "met": inputs(observed=OBSERVED),
        "held": inputs(health=health(held=True), observed=OBSERVED),
        "halting_alert": inputs(halting_alert=True, observed=OBSERVED),
        "never_entered": inputs(health=None, since=None, closed_trades=None),
        "too_short": inputs(since=NOW - timedelta(days=3), observed=OBSERVED),
        "losing": inputs(health=health(net=Decimal(-1)), observed=OBSERVED),
        "stale_marks": inputs(
            health=health(open_instruments=("BTC-USD",), unrealised=Decimal(5), as_of=long_ago)
        ),
        "drawdown": inputs(drawdown=dd("20.1"), observed=OBSERVED),
        "no_limits": inputs(declared_pct=None, ceiling_pct=None, ceiling_problem="none is set"),
        "costly": inputs(
            shortfall=sf("16"), observed=replace(OBSERVED, weighted_adverse_bps=Decimal(16))
        ),
        "out_of_scope": inputs(scope_problem=evidence.OUT_OF_SCOPE, observed=OBSERVED),
    }
    # The account is named by the service, not by the policy; named here as it names it.
    named = partial(
        replace,
        account_id="legacy",
        accounting_model="legacy",
        venue_profile="legacy_paper",
        profile_version=2,
    )
    return {
        name: plain(judged(named(evidence.assess(case, now=NOW))))
        for name, case in sorted(cases.items())
    }


def test_policy_v3_judges_as_recorded() -> None:
    before, after = recorded()["verdicts"], verdicts()
    assert set(before) == set(after)
    assert differences(before, after) == []
    # The record covers both outcomes, or it could not show a change.
    assert {v["met"] for v in before.values()} == {True, False}


# -- the paper venue assumptions behind leaving legacy re-sends alone (T118) -------------------


@dataclass
class NotFoundOnce(Flaky):
    """A venue that took the order but once answers that it did not."""

    denials: int = 1

    async def lookup(self, client_order_id: str) -> VenueOrder | None:
        if self.denials:
            self.denials -= 1
            return None
        return await self.inner.lookup(client_order_id)


@db
def test_a_legacy_stop_sent_again_after_not_found_is_one_venue_order(ready: REnv) -> None:
    entry = filled(ready)
    apply(ready)
    venues: list[NotFoundOnce] = []

    def wrap(venue: PaperVenue) -> NotFoundOnce:
        venues.append(NotFoundOnce(venue, late=1))  # it arrives; the answer is lost
        return venues[0]

    stop, _ = run(ready, lambda ex, _: ex.protect(entry.client_order_id), Clock(PLACED), wrap=wrap)
    assert venues[0].sent.count(stop.client_order_id) == 2
    at_venue = "SELECT count(*) FROM paper_venue_orders WHERE client_order_id = :c"
    assert ready.sql(at_venue, c=stop.client_order_id).scalar() == 1

    bars(ready, candle(10, "97", "100"))

    async def settle(ex: Any, venue: PaperVenue) -> Any:
        await venue.match()
        await venue.match()
        await ex.sync(stop.client_order_id)
        return await ex.sync(stop.client_order_id)

    settled = run(ready, settle, Clock(at(16)))
    assert settled.state is OrderState.FILLED
    assert ready.sql("SELECT count(*) FROM fills WHERE order_id = :o", o=stop.id).scalar() == 1


@db
def test_the_paper_venue_keeps_one_order_per_client_order_id(ready: REnv) -> None:
    request = OrderRequest(
        client_order_id="c0ffee00-0000-5000-8000-0000000000a1",
        instrument="BTC-USD",
        side="sell",
        order_type="stop",
        quantity=Decimal(1),
        limit_price=None,
        stop_price=Decimal(95),
        not_before=PLACED,
        expires_at=None,
    )

    async def step(_: Any, venue: PaperVenue) -> tuple[VenueOrder, VenueOrder | None, VenueOrder]:
        first = await venue.place(request)
        seen = await venue.lookup(request.client_order_id)  # straight after the place
        again = await venue.place(request)
        with pytest.raises(OrderRefusedError, match="already used"):
            await venue.place(replace(request, quantity=Decimal(2)))
        return first, seen, again

    first, seen, again = run(ready, step, Clock(PLACED))
    assert seen == first == again
    assert ready.sql("SELECT count(*) FROM paper_venue_orders").scalar() == 1
