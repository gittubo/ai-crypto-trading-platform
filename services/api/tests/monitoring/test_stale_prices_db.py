"""Fail-closed monitoring on stale prices (pre-M9 fix 2, ADR 0011 §5a), against PostgreSQL.

A paper position is valued from the newest closed 5-minute candle of its instrument. When
those candles stop arriving, its valuation goes stale: price-dependent conditions become
unmeasured, entries are refused, and past the persistent-staleness limit the version is
held and a halting alert raised. Neither clears when prices resume: the owner releases
the hold, and only on fresh prices. Every figure here is simulated paper trading."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.execution.accounting import mark
from app.monitoring.health import PERSISTENT_STALENESS, VersionHealth
from app.monitoring.service import version_health
from app.risk.account import AccountState
from app.risk.kill_switch import TradingHaltedError, ensure_trading_allowed
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.execution.test_accounting import apply, filled
from tests.execution.test_executor import FIRST_BAR, Clock, bars, execute, m5, match_and_sync
from tests.monitoring.test_monitor import acknowledge, all_alerts, hold_events, monitor
from tests.monitoring.test_monitoring_db import HEALTH, publish_as
from tests.research.conftest import REnv
from tests.risk.test_checks import allocate, check, decide, failed, owner_of
from tests.risk.test_holds import _release_api, version_id

pytestmark = requires_db

# Thresholds no condition but staleness can reach here.
LOOSE: dict[str, Any] = {
    "hold_at_version_drawdown": "1000000",
    "hold_at_consecutive_losses": 100,
    "hold_at_consecutive_data_no_trades": 100,
    "hold_at_decision_gap_bars": 1000,
}
MARKED = FIRST_BAR + timedelta(minutes=5)  # the close time of the fill's own bar


def marked_at(env: REnv, now: datetime) -> AccountState | None:
    async def go(conn: AsyncConnection) -> AccountState | None:
        return await mark(conn, "legacy", now=now)

    result: AccountState | None = _run(go, env.url)
    return result


def holding(env: REnv) -> int:
    """Strategy 1 holds BTC-USD, marked at the 10:15 bar's close. Returns its version."""
    filled(env)
    apply(env)
    marked = marked_at(env, FIRST_BAR + timedelta(minutes=6))
    assert marked is not None and marked.as_of == MARKED
    return version_id(env, 1)


def two_holdings(env: REnv) -> tuple[int, int]:
    """Strategy 1 holds BTC-USD and strategy 3 ETH-USD, both marked at 10:20."""
    allocate(env, 1, "5000")
    allocate(env, 3, "5000")
    btc = check(env, decide(env, 1).id)
    eth = check(env, decide(env, 3).id)
    assert btc.approved and eth.approved, (btc.failures, eth.failures)
    orders = [execute(env, btc.id), execute(env, eth.id)]
    bars(env, m5(FIRST_BAR))
    bars(env, m5(FIRST_BAR), instrument="ETH-USD")
    for order in orders:
        done = match_and_sync(env, order.client_order_id, Clock(FIRST_BAR + timedelta(minutes=5)))
        assert done.state.value == "filled"
    apply(env)
    marked = marked_at(env, FIRST_BAR + timedelta(minutes=6))
    assert marked is not None and marked.as_of == MARKED and len(marked.positions) == 2
    return version_id(env, 1), version_id(env, 3)


def stale_alerts(env: REnv) -> list[Any]:
    return [a for a in all_alerts(env) if a.kind == "stale_valuation"]


def health_of(env: REnv, vid: int, at: datetime) -> VersionHealth:
    found: list[VersionHealth] = _run(lambda c: version_health(c, now=at), env.url)
    (one,) = [h for h in found if h.version_id == vid]
    return one


def halted(env: REnv) -> bool:
    async def go() -> bool:
        engine = create_async_engine(env.url)
        try:
            await ensure_trading_allowed(engine)
        except TradingHaltedError:
            return True
        finally:
            await engine.dispose()
        return False

    return asyncio.run(go())


# -- short staleness: unmeasured, never "no breach" --------------------------------------------


def test_a_stale_valuation_leaves_the_drawdown_unmeasured_and_keeps_the_old_figure(
    ready: REnv,
) -> None:
    vid = holding(ready)
    publish_as(ready, owner_of(ready), **LOOSE)
    at = MARKED + timedelta(minutes=30)  # no candle since: the ingestion is delayed
    h = health_of(ready, vid, at)
    assert h.valuation == "stale" and h.valued_at == MARKED
    assert h.net is not None  # the last valuation is still shown, labelled stale
    report = monitor(ready, at)
    assert report.unmeasured == {vid: ["version_drawdown"]}
    assert report.held == [] and hold_events(ready) == [] and all_alerts(ready) == []


def test_a_fresh_valuation_measures_every_condition(ready: REnv) -> None:
    vid = holding(ready)
    publish_as(ready, owner_of(ready), **LOOSE)
    report = monitor(ready, MARKED + timedelta(minutes=10))
    assert health_of(ready, vid, MARKED + timedelta(minutes=10)).valuation == "fresh"
    assert report.unmeasured == {} and report.held == []


# -- persistent staleness: hold and halt -------------------------------------------------------


def test_persistent_staleness_with_an_open_position_holds_and_halts(ready: REnv) -> None:
    vid = holding(ready)
    before = MARKED + PERSISTENT_STALENESS
    assert monitor(ready, before).held == [] and stale_alerts(ready) == []  # not yet persistent

    at = before + timedelta(seconds=1)
    report = monitor(ready, at)  # no monitoring policy is needed for this
    assert report.held == [vid] and report.policy_version is None
    assert hold_events(ready) == [(vid, "hold", "monitor", "stale_valuation")]
    (stale,) = stale_alerts(ready)
    assert stale.halts is True
    assert halted(ready)
    # The health view (at the wall clock, later still) says what could not be measured.
    (shown,) = [
        v for v in ready.as_owner().get(HEALTH).json()["versions"] if v["version_id"] == vid
    ]
    assert shown["valuation"] == "stale" and shown["unmeasured"] == ["version_drawdown"]
    assert [b["condition"] for b in shown["breaches"]] == ["stale_valuation"]
    # New entries are refused on the stale account, in any instrument.
    eth = check(ready, decide(ready, 3).id, now=at)
    assert eth.outcome == "rejected" and "account" in failed(eth)


def test_a_version_without_open_positions_is_never_held_for_staleness(ready: REnv) -> None:
    holding(ready)
    monitor(ready, MARKED + PERSISTENT_STALENESS * 3)
    held = {e[0] for e in hold_events(ready)}
    assert held == {version_id(ready, 1)}  # strategies 2 and 3 hold nothing


def test_every_stale_version_with_positions_is_held(ready: REnv) -> None:
    """Two versions hold positions in two instruments, and neither feed resumes."""
    btc, eth = two_holdings(ready)
    at = MARKED + PERSISTENT_STALENESS + timedelta(minutes=1)
    report = monitor(ready, at)
    assert sorted(report.held) == sorted([btc, eth])
    assert {e[3] for e in hold_events(ready)} == {"stale_valuation"}
    assert len(stale_alerts(ready)) == 2


def test_an_acknowledged_alert_is_raised_again_while_prices_are_still_stale(ready: REnv) -> None:
    holding(ready)
    at = MARKED + PERSISTENT_STALENESS + timedelta(minutes=1)
    monitor(ready, at)
    monitor(ready, at)  # the open alert counts another occurrence
    (alert,) = stale_alerts(ready)
    assert alert.occurrences == 2
    acknowledge(ready, alert.id)
    assert not halted(ready)
    monitor(ready, at + timedelta(minutes=1))
    assert [a.acknowledged_at is None for a in stale_alerts(ready)] == [False, True]
    assert halted(ready)


# -- recovery after an outage ------------------------------------------------------------------


def test_recovery_needs_fresh_prices_and_the_owner(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = holding(ready)
    outage = MARKED + PERSISTENT_STALENESS + timedelta(minutes=5)
    clock = [outage]

    async def health_then(conn: AsyncConnection, *, now: datetime) -> list[VersionHealth]:
        return await version_health(conn, now=clock[0])  # the API's read, at the test's time

    monkeypatch.setattr("app.api.risk.version_health", health_then)
    monitor(ready, outage)
    owner = ready.as_owner()
    refused = _release_api(owner, vid)
    assert refused.status_code == 409 and "stale" in refused.json()["detail"]

    # The delayed candles arrive: every bar since the fill's, and the account is re-marked.
    times = [FIRST_BAR + timedelta(minutes=5 * k) for k in range(1, 15)]
    bars(ready, *[m5(t, price="102") for t in times])
    later = times[-1] + timedelta(minutes=6)
    assert marked_at(ready, later) is not None
    clock[0] = later
    assert health_of(ready, vid, later).valuation == "fresh"

    # Fresh prices lift nothing by themselves: the monitor never releases.
    monitor(ready, later)
    assert [e[1] for e in hold_events(ready)] == ["hold"]
    (alert,) = stale_alerts(ready)
    assert alert.acknowledged_at is None and halted(ready)

    released = _release_api(owner, vid)
    assert released.status_code == 200, released.text
    acknowledge(ready, alert.id)
    assert not halted(ready)
    monitor(ready, later + timedelta(minutes=1))  # measured afresh, on fresh prices
    assert [e[1] for e in hold_events(ready)] == ["hold", "release"]
    assert len(stale_alerts(ready)) == 1
