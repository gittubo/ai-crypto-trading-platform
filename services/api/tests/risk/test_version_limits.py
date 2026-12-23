"""Per-version open-risk and asset-exposure limits, against PostgreSQL (ADR 0009 §5c).

Each version is held to the owner's policy percentages on its own capital base, the
smaller of its allocation and its equity at the account's marks, as well as on the whole
account. Every figure here is simulated paper trading."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import DBAPIError

from app.auth.service import Scope
from app.contracts.intents import TradeIntent
from app.decisions.service import make_decision
from app.market_data.ingest import PROVIDER
from app.research import registry
from app.risk import allocations
from app.risk.checks import RiskCheck
from app.risk.policy import RiskPolicy
from app.risk.service import publish_policy
from app.strategies.spec import StrategySpec
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.research.conftest import REnv
from tests.risk.test_allocations import _fill
from tests.risk.test_checks import (
    DECIDED,
    allocate,
    check,
    decide,
    failed,
    fund,
    hold,
    make_legacy,
    owner_of,
    position,
    principal_of,
    publish,
    spec_for,
    version_of,
)
from tests.risk.test_concurrency import evaluate, race, set_allocation
from tests.risk.test_policy import example

pytestmark = requires_db

D = Decimal
LOOSE = {  # so that only the version's open-risk or exposure share binds
    "max_position_notional_pct": "100",
    "max_position_notional": 20000,
    "max_asset_exposure_pct": "100",
    "max_concurrent_positions": 5,
}


def pair(env: REnv) -> int:
    """A strategy trading BTC-USD and ETH-USD in one version. Returns its id."""
    body = spec_for("BTC-USD").model_dump(mode="json")
    body["market"]["instruments"] = ["BTC-USD", "ETH-USD"]
    spec = StrategySpec.model_validate(body)
    owner = owner_of(env)
    created = _run(
        lambda c: registry.create_strategy(c, owner, name="pair", spec=spec, rationale="t"),
        env.url,
    )
    make_legacy(env)
    return int(created.id)


def decide_on(env: REnv, sid: int, instrument: str) -> int:
    stored = _run(
        lambda c: make_decision(
            c,
            strategy_id=sid,
            version_number=1,
            instrument=instrument,
            mode="paper",
            now=DECIDED,
            settle_delay=timedelta(seconds=360),
            provider=PROVIDER,
        ),
        env.url,
    )
    assert isinstance(stored.decision, TradeIntent), stored.decision
    return int(stored.id)


def holding_btc(env: REnv, sid: int) -> None:
    """The pair version bought 10 BTC at 100 (no fee); the account marks them at 100 with
    the stop at 95: 1 000 of exposure and 50 of open risk, all the version's."""
    _fill(env, version_of(env, sid), "buy", "10", "100", "0", via=2)
    hold(env, position("BTC-USD", "10", mark="100", stop="95"), cash="9000")


# -- the version's own book --------------------------------------------------------------------


def test_a_versions_open_positions_use_its_open_risk_budget(desk: REnv) -> None:
    sid = pair(desk)
    publish(desk, max_risk_per_trade_pct="3", max_open_risk_pct="3", **LOOSE)
    fund(desk)
    allocate(desk, sid, "2000")
    holding_btc(desk, sid)
    eth = check(desk, decide_on(desk, sid, "ETH-USD"))
    # 3% of the version's 2 000 is 60; its BTC position already risks 50. The account's
    # 3% of 10 000 (300) and the version's 3% per trade (60) leave far more room.
    assert eth.outcome == "approved", eth.failures
    assert eth.binding_limit == "version_open_risk"
    assert eth.risk_amount is not None and eth.risk_amount <= D(10)
    book = eth.inputs["allocation"]
    assert (book["base"], book["open_risk"], book["exposure"]) == ("2000", "50", {"BTC": "1000"})


def test_exposure_is_per_asset_and_the_held_asset_does_not_count_against_another(
    desk: REnv,
) -> None:
    sid = pair(desk)
    publish(
        desk,
        **(LOOSE | {"max_asset_exposure_pct": "10"}),
        max_risk_per_trade_pct="5",
        max_open_risk_pct="20",
    )
    fund(desk)
    allocate(desk, sid, "2000")
    holding_btc(desk, sid)
    eth = check(desk, decide_on(desk, sid, "ETH-USD"))
    # 10% of the version's 2 000 is 200 of ETH; its 1 000 of BTC is another asset.
    assert eth.outcome == "approved", eth.failures
    assert eth.binding_limit == "version_asset_exposure"
    assert eth.notional is not None and D(190) < eth.notional <= D(200)


def test_a_pending_entry_reserves_the_versions_open_risk(desk: REnv) -> None:
    sid = pair(desk)
    publish(desk, max_risk_per_trade_pct="0.5", max_open_risk_pct="0.8", **LOOSE)
    fund(desk)
    allocate(desk, sid, "1000")
    btc = check(desk, decide_on(desk, sid, "BTC-USD"))
    assert btc.outcome == "approved" and btc.binding_limit == "version_risk_per_trade"
    assert btc.risk_amount is not None
    eth = check(desk, decide_on(desk, sid, "ETH-USD"))
    # 0.8% of 1 000 is 8 for the version; the pending BTC entry holds its 5 or so, while
    # the account's 0.8% of 10 000 (80) and the version's cash would allow far more.
    assert eth.outcome == "approved" and eth.binding_limit == "version_open_risk"
    assert D(eth.inputs["allocation"]["reserved_open_risk"]) == btc.risk_amount
    assert eth.risk_amount is not None and btc.risk_amount + eth.risk_amount <= D(8)


def test_another_versions_pending_entry_does_not_use_this_versions_budget(desk: REnv) -> None:
    publish(desk, max_risk_per_trade_pct="2", max_open_risk_pct="3", **LOOSE)
    fund(desk)
    allocate(desk, 1, "1000")
    allocate(desk, 3, "1000")
    assert check(desk, decide(desk, 1).id).outcome == "approved"
    eth = check(desk, decide(desk, 3).id)
    assert eth.outcome == "approved" and eth.binding_limit == "version_risk_per_trade"
    assert eth.inputs["allocation"]["reserved_open_risk"] == "0"


# -- allocation changes ------------------------------------------------------------------------


@pytest.mark.parametrize("amount", ["500", "2000"])
def test_an_allocation_change_never_releases_a_pending_reservation(desk: REnv, amount: str) -> None:
    sid = pair(desk)
    publish(desk, max_risk_per_trade_pct="2", max_open_risk_pct="3", **LOOSE)
    fund(desk)
    allocate(desk, sid, "1000")
    btc = check(desk, decide_on(desk, sid, "BTC-USD"))
    assert btc.approved and btc.risk_amount is not None
    allocate(desk, sid, amount)
    eth = check(desk, decide_on(desk, sid, "ETH-USD"))
    assert D(eth.inputs["allocation"]["reserved_open_risk"]) == btc.risk_amount
    if amount == "500":  # 3% of 500 is 15, less than the 20 or so already reserved
        assert eth.outcome == "rejected" and failed(eth) == {"sizing"}
        assert D(eth.inputs["sizing"]["caps"]["version_open_risk"]) == 0
    else:  # 3% of 2 000 is 60: room for the rest, never for the reservation again
        assert eth.approved and eth.risk_amount is not None
        assert btc.risk_amount + eth.risk_amount <= D(60)


def test_an_allocation_lowered_concurrently_is_seen_by_the_open_risk_cap(desk: REnv) -> None:
    sid = pair(desk)
    publish(desk, max_risk_per_trade_pct="2", max_open_risk_pct="3", **LOOSE)
    fund(desk)
    allocate(desk, sid, "1000")
    btc = check(desk, decide_on(desk, sid, "BTC-USD"))
    assert btc.approved
    lowered = set_allocation(desk, version_of(desk, sid), "500")
    results, queued = race(
        desk, lowered, evaluate(desk, decide_on(desk, sid, "ETH-USD")), ordered=True
    )
    assert queued == 2
    eth = results[1]
    assert isinstance(eth, RiskCheck) and eth.outcome == "rejected", eth
    assert eth.inputs["allocation"]["amount"] == "500"


# -- several strategies against the account ----------------------------------------------------


def test_concurrent_strategies_together_stay_within_the_accounts_open_risk(desk: REnv) -> None:
    # 10 000 of equity: 7 000 in an unallocated SOL position risking 7, and two versions
    # of 5 000 each. Each may risk 0.3% of its own 5 000 (15); the account 0.3% of
    # 10 000 (30) less the 7 already at risk: 23 for both together.
    publish(desk, max_risk_per_trade_pct="0.3", max_open_risk_pct="0.3", **LOOSE)
    fund(desk)
    allocate(desk, 1, "5000")
    allocate(desk, 3, "5000")
    hold(desk, position("SOL-USD", "70", mark="100", stop="99.9"), cash="3000")
    results, queued = race(
        desk, evaluate(desk, decide(desk, 1).id), evaluate(desk, decide(desk, 3).id)
    )
    assert queued == 2
    done = sorted((r for r in results if isinstance(r, RiskCheck)), key=lambda r: r.id)
    assert len(done) == 2 and all(r.approved for r in done), results
    first, second = done
    assert first.risk_amount is not None and second.risk_amount is not None
    assert first.risk_amount <= D(15) and second.risk_amount <= D(15)
    assert first.risk_amount + second.risk_amount <= D(23)
    assert second.binding_limit == "open_risk"
    assert D(second.inputs["sizing"]["reserved_open_risk"]) == first.risk_amount


# -- owner-only limits, at the database too ----------------------------------------------------


def _insert_approved(env: REnv, decision_id: int, *, risk: str, notional: str, cash: str) -> None:
    snapshot = env.sql("SELECT max(id) FROM paper_account_snapshots").scalar_one()
    policy = env.sql("SELECT max(id) FROM risk_policies").scalar_one()
    env.sql(
        "INSERT INTO risk_checks (decision_id, account_id, instrument, action, expires_at, "
        "outcome, quantity, notional, risk_amount, cash_required, binding_limit, failures, inputs, "
        "policy_id, account_snapshot_id, evaluated_at, principal_id) VALUES (:d, 'legacy', "
        "'BTC-USD', 'open_long', now() + interval '1 hour', 'approved', 1, :n, :r, :c, 'cash', "
        "'[]'::jsonb, '{}'::jsonb, :pol, :acct, now(), :p)",
        d=decision_id,
        n=D(notional),
        r=D(risk),
        c=D(cash),
        pol=policy,
        acct=snapshot,
        p=owner_of(env).id,
    )


def test_the_database_refuses_an_entry_beyond_the_versions_allocation(ready: REnv) -> None:
    # Strategy 1 is allocated 10 000 under the test policy: at most 0.5% (50) at risk,
    # 25% (2 500) of notional and 30% of exposure on one trade.
    allocate(ready, 1, "1000")  # now 5 at risk, 250 of notional
    _insert_approved(ready, decide(ready, 1).id, risk="5", notional="250", cash="250")
    for risk, notional, cash in (
        ("5.01", "100", "100"),
        ("1", "250.01", "251"),
        ("1", "1", "1000.01"),
    ):
        with pytest.raises(DBAPIError, match="exceeds what version"):
            _insert_approved(ready, decide(ready, 1).id, risk=risk, notional=notional, cash=cash)


def test_the_database_refuses_an_entry_for_a_version_without_an_allocation(ready: REnv) -> None:
    with pytest.raises(DBAPIError, match="has no allocation"):
        _insert_approved(ready, decide(ready, 3).id, risk="1", notional="1", cash="1")


def test_no_agent_can_raise_a_versions_limits(ready: REnv) -> None:
    agent = principal_of(ready.as_agent(*Scope), "agent")
    vid = version_of(ready, 1)
    with pytest.raises(PermissionError):
        _run(
            lambda c: allocations.set_allocation(
                c, agent, vid, amount=D(20000), note="t", now=DECIDED
            ),
            ready.url,
        )
    looser = RiskPolicy.model_validate(
        example(quote_currency="USD", allowed_instruments=["BTC-USD"], max_open_risk_pct="20")
    )
    with pytest.raises(PermissionError):
        _run(
            lambda c: publish_policy(
                c, agent, looser, account_id="legacy", rationale="t", expected_version=1
            ),
            ready.url,
        )
    # At the database as well: an allocation written in the agent's name is refused.
    with pytest.raises(DBAPIError):
        ready.sql(
            "INSERT INTO strategy_allocations (version_id, account_id, environment, "
            "quote_currency, amount, note, principal_id) VALUES (:v, 'legacy', 'paper', 'USD', "
            "20000, 't', :p)",
            v=vid,
            p=agent.id,
        )
