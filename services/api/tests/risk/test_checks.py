"""Pre-trade checks and circuit breakers (ADR 0009 §6) against PostgreSQL.

Intents come from the real decision engine: strategies 1 and 2 trade BTC-USD, 3 trades
ETH-USD. Checks run through the service with a fixed clock, and through the API.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, PrincipalKind, Scope
from app.contracts.intents import TradeIntent, decision_key
from app.decisions.service import PAPER_STATES, StoredDecision, make_decision
from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.repository import CandleSource
from app.market_data.types import Candle, InstrumentRules, Interval
from app.research import registry
from app.risk import account, allocations, checks, kill_switch
from app.risk.checks import RiskCheck
from app.risk.policy import RiskPolicy
from app.risk.service import RiskUnavailableError, publish_policy
from app.risk.sizing import Sized, SizingInput, VersionBook, size_long
from app.strategies.spec import StrategySpec
from tests.auth.test_auth_api import _run
from tests.conftest import UNREACHABLE_DATABASE_URL, requires_db
from tests.quant.test_backtest import make_spec
from tests.research.conftest import REnv, renv  # noqa: F401  (fixture)
from tests.risk.test_policy import example

pytestmark = requires_db

T0 = datetime(2024, 1, 1, tzinfo=UTC)
DECIDED = T0 + timedelta(hours=10, minutes=7)  # the 09:00 bar is closed and settled
CHECK_AT = DECIDED + timedelta(minutes=5)  # the intents are valid until 11:00
RULES = InstrumentRules(Decimal("0.01"), Decimal("0.0001"), Decimal("1"), "online", True)
STRATEGIES = {1: "BTC-USD", 2: "BTC-USD", 3: "ETH-USD"}


def spec_for(instrument: str) -> StrategySpec:
    body = make_spec().model_dump(mode="json")
    body["market"]["instruments"] = [instrument]
    return StrategySpec.model_validate(body)


def h1(hour: int, close: int) -> Candle:
    p = Decimal(close)
    return Candle(Interval.H1, T0 + timedelta(hours=hour), p, p + 1, p - 1, p, Decimal(2))


def principal_of(env: REnv, kind: str) -> Principal:
    row = env.sql(
        "SELECT id, name FROM principals WHERE kind = :k ORDER BY id LIMIT 1", k=kind
    ).one()
    return Principal(row.id, PrincipalKind(kind), row.name, frozenset())


def owner_of(env: REnv) -> Principal:
    return principal_of(env, "owner")


def unguarded(env: REnv, table: str, statement: str, **params: Any) -> None:
    """Test shortcut around a table's guard trigger, for this one statement only."""
    env.sql(f"ALTER TABLE {table} DISABLE TRIGGER USER")
    try:
        env.sql(statement, **params)
    finally:
        env.sql(f"ALTER TABLE {table} ENABLE TRIGGER USER")


def make_legacy(env: REnv) -> None:
    """Every version bound to the legacy account and paper trading, as the ones that existed
    before migration 0039 are. The registry can no longer make one (T117), and real promotion
    needs backtest evidence (M4); neither is tested by the callers."""
    unguarded(
        env,
        "strategy_versions",
        "UPDATE strategy_versions SET state = 'paper_trading', account_id = 'legacy', "
        "venue_profile = 'legacy_paper'",
    )


def count(env: REnv) -> int:
    return int(env.sql("SELECT count(*) FROM risk_checks").scalar())


@pytest.fixture
def desk(renv: REnv) -> REnv:  # noqa: F811
    """Three paper-trading strategies, candles and venue rules. No policy, no money."""
    owner = owner_of(renv)

    async def setup(conn: Any) -> None:
        for sid, instrument in STRATEGIES.items():
            await registry.create_strategy(
                conn, owner, name=f"breakout {sid}", spec=spec_for(instrument), rationale="t"
            )
        for instrument in sorted(set(STRATEGIES.values())):
            base, quote = instrument.split("-")
            iid = await repo.ensure_instrument(
                conn, provider=PROVIDER, symbol=instrument, base_asset=base, quote_asset=quote
            )
            candles = [h1(h, 99) for h in range(9)] + [h1(9, 101)]
            await repo.insert_candles(conn, iid, candles, source=CandleSource.PROVIDER)
            await repo.record_rules(conn, iid, RULES, observed_at=T0, raw={})

    _run(setup, renv.url)
    make_legacy(renv)
    return renv


def publish(env: REnv, **over: Any) -> RiskPolicy:
    body = example(quote_currency="USD", allowed_instruments=["BTC-USD", "ETH-USD"]) | over
    policy = RiskPolicy.model_validate(body)
    _run(
        lambda c: publish_policy(
            c,
            owner_of(env),
            policy,
            account_id="legacy",
            rationale="t",
            expected_version=None,
        ),
        env.url,
    )
    return policy


def fund(env: REnv, amount: str = "10000", at: datetime = T0) -> None:
    _run(
        lambda c: account.deposit(
            c,
            owner_of(env),
            account_id="legacy",
            amount=Decimal(amount),
            quote_currency="USD",
            note="t",
            now=at,
        ),
        env.url,
    )


def version_of(env: REnv, strategy_id: int) -> int:
    return int(
        env.sql(
            "SELECT id FROM strategy_versions WHERE strategy_id = :s AND number = 1",
            s=strategy_id,
        ).scalar_one()
    )


def allocate(env: REnv, strategy_id: int = 1, amount: str = "10000", at: datetime = T0) -> None:
    """The owner's virtual capital allocation for the strategy's first version."""
    vid = version_of(env, strategy_id)
    _run(
        lambda c: allocations.set_allocation(
            c, owner_of(env), vid, amount=Decimal(amount), note="t", now=at
        ),
        env.url,
    )


@pytest.fixture
def ready(desk: REnv) -> REnv:
    """The desk with the test policy published, 10 000 USD of paper cash, all of it
    allocated to strategy 1."""
    publish(desk)
    fund(desk)
    allocate(desk)
    return desk


def decide(env: REnv, strategy_id: int = 1, mode: str = "paper") -> StoredDecision:
    stored: StoredDecision = _run(
        lambda c: make_decision(
            c,
            strategy_id=strategy_id,
            version_number=1,
            instrument=STRATEGIES[strategy_id],
            mode=mode,  # type: ignore[arg-type]
            now=DECIDED,
            settle_delay=timedelta(seconds=360),
            provider=PROVIDER,
        ),
        env.url,
    )
    assert isinstance(stored.decision, TradeIntent), stored.decision
    return stored


def check(
    env: REnv, decision_id: int, now: datetime = CHECK_AT, by: Principal | None = None
) -> RiskCheck:
    who = by or owner_of(env)
    result: RiskCheck = _run(lambda c: checks.evaluate(c, who, decision_id, now=now), env.url)
    return result


def failed(result: RiskCheck) -> set[str]:
    return {f["check"] for f in result.failures}


def position(instrument: str, quantity: str, mark: str = "100", stop: str = "95") -> dict[str, str]:
    return {
        "instrument": instrument,
        "quantity": quantity,
        "entry_price": mark,
        "stop_price": stop,
        "mark_price": mark,
    }


def hold(
    env: REnv,
    *positions: dict[str, str],
    cash: str,
    hwm: str | None = None,
    at: datetime = CHECK_AT,
) -> None:
    """Append a snapshot holding ``positions``, as if marked by the execution service
    (bypassing the trigger, which would require the fills that built them)."""
    equity = Decimal(cash) + sum(
        (Decimal(p["quantity"]) * Decimal(p["mark_price"]) for p in positions), Decimal(0)
    )
    unguarded(
        env,
        "paper_account_snapshots",
        "INSERT INTO paper_account_snapshots (account_id, quote_currency, cash, equity, "
        "high_water_mark, positions, as_of, source, note, principal_id, venue_profile, "
        "profile_version) VALUES ('legacy', 'USD', :c, :e, :h, CAST(:p AS jsonb), :t, 'mark', "
        "'test', :o, 'legacy_paper', 2)",
        c=Decimal(cash),
        e=equity,
        h=Decimal(hwm) if hwm else max(equity, Decimal(10000)),
        p=json.dumps(list(positions)),
        t=at,
        o=owner_of(env).id,
    )


# -- approval ----------------------------------------------------------------------------------


def test_a_valid_intent_is_approved_with_a_quantity_risk_computed(desk: REnv) -> None:
    policy = publish(desk)
    fund(desk)
    allocate(desk)
    stored = decide(desk)
    intent = stored.decision
    assert isinstance(intent, TradeIntent) and intent.exit_policy is not None
    result = check(desk, stored.id)
    assert result.outcome == "approved", result.failures
    assert result.created and result.failures == [] and result.by == owner_of(desk).name

    # The same computation from the same trusted inputs; the intent's advisory budget unused.
    state = _run(lambda c: account.account_state(c, "legacy"), desk.url)
    expected = size_long(
        policy,
        state,
        RULES,
        SizingInput(
            instrument="BTC-USD",
            entry_price=intent.entry.worst_price,
            stop_distance_pct=intent.exit_policy.stop_loss.distance_pct,
            round_trip_bps=intent.expected_costs.round_trip_bps,
        ),
        allocation_room=Decimal(10000),  # the whole allocation, nothing spent or pending
        version=VersionBook(Decimal(10000)),  # the allocation, its equity; nothing held
    )
    assert isinstance(expected, Sized)
    assert result.quantity == expected.quantity and result.binding_limit == expected.binding
    assert result.risk_amount is not None and result.risk_amount <= Decimal(50)  # 0.5% of 10k
    assert result.expires_at == intent.expires_at
    assert result.inputs["policy"]["version"] == 1
    assert result.inputs["account_snapshot_id"] == state.snapshot_id
    assert "risk.check_approved" in desk.audit_actions()


def test_the_first_verdict_is_final(ready: REnv) -> None:
    stored = decide(ready)
    first = check(ready, stored.id)
    again = check(ready, stored.id, now=CHECK_AT + timedelta(minutes=1))
    assert (again.id, again.outcome, again.created) == (first.id, first.outcome, False)
    assert count(ready) == 1


# -- outages fail closed -----------------------------------------------------------------------


def test_without_a_policy_nothing_is_approved(desk: REnv) -> None:
    fund(desk)
    result = check(desk, decide(desk).id)
    assert result.outcome == "rejected" and failed(result) == {"policy"}
    assert result.quantity is None


def test_a_policy_that_fails_verification_blocks(ready: REnv) -> None:
    unguarded(ready, "risk_policies", "UPDATE risk_policies SET content_sha256 = repeat('0', 64)")
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"policy"}


def test_without_money_nothing_is_approved(desk: REnv) -> None:
    publish(desk)
    result = check(desk, decide(desk).id)
    assert result.outcome == "rejected" and failed(result) == {"account"}


def test_an_account_valued_at_old_marks_blocks(ready: REnv) -> None:
    hold(ready, position("ETH-USD", "1"), cash="9900")
    stored = decide(ready)
    result = check(ready, stored.id, now=CHECK_AT + timedelta(seconds=121))  # policy: 120 s
    assert result.outcome == "rejected" and failed(result) == {"account"}
    assert "stale_account" in result.failures[0]["detail"]


def test_an_engaged_kill_switch_blocks(ready: REnv) -> None:
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="incident", via="api"), ready.url)
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"kill_switch"}


def test_an_unreachable_database_gives_no_verdict(ready: REnv) -> None:
    stored = decide(ready)
    owner = owner_of(ready)

    async def go() -> None:
        engine = create_async_engine(UNREACHABLE_DATABASE_URL)
        try:
            await checks.evaluate_with_engine(engine, owner, stored.id, now=CHECK_AT)
        finally:
            await engine.dispose()

    with pytest.raises(RiskUnavailableError, match="database_unavailable"):
        asyncio.run(go())
    assert count(ready) == 0


def test_every_failed_check_is_recorded(desk: REnv) -> None:
    _run(lambda c: kill_switch.engage(c, owner_of(desk), reason="x", via="api"), desk.url)
    stored = decide(desk)
    unguarded(desk, "strategy_versions", "UPDATE strategy_versions SET state = 'paused'")
    result = check(desk, stored.id, now=DECIDED + timedelta(hours=1))
    assert failed(result) == {"kill_switch", "policy", "account", "timing", "strategy_state"}


# -- the intent --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "now", [DECIDED - timedelta(seconds=1), T0 + timedelta(hours=11), T0 + timedelta(days=1)]
)
def test_an_intent_is_only_good_inside_its_window(ready: REnv, now: datetime) -> None:
    result = check(ready, decide(ready).id, now=now)
    assert result.outcome == "rejected" and failed(result) == {"timing"}


def test_a_research_intent_is_not_for_trading(ready: REnv) -> None:
    result = check(ready, decide(ready, mode="research").id)
    assert result.outcome == "rejected" and failed(result) == {"mode"}


def test_a_strategy_paused_after_deciding_blocks(ready: REnv) -> None:
    stored = decide(ready)
    unguarded(ready, "strategy_versions", "UPDATE strategy_versions SET state = 'paused'")
    result = check(ready, stored.id)
    assert result.outcome == "rejected" and failed(result) == {"strategy_state"}


def test_a_tampered_intent_is_rejected(ready: REnv) -> None:
    stored = decide(ready)
    unguarded(
        ready,
        "trade_decisions",
        "UPDATE trade_decisions SET body = jsonb_set(body, '{entry,worst_price}', '\"1000\"')",
    )
    result = check(ready, stored.id)
    assert result.outcome == "rejected" and failed(result) == {"decision_integrity"}


def test_the_paper_states_match_the_decision_engine() -> None:
    assert {str(s) for s in PAPER_STATES} == checks.PAPER_STATES


# -- instruments -------------------------------------------------------------------------------


def test_an_instrument_outside_the_policy_is_rejected(desk: REnv) -> None:
    publish(desk, allowed_instruments=["ETH-USD"])
    fund(desk)
    allocate(desk)
    result = check(desk, decide(desk).id)
    assert result.outcome == "rejected" and failed(result) == {"instrument_allowed"}


def test_a_venue_halt_is_rejected(ready: REnv) -> None:
    halted = InstrumentRules(RULES.price_increment, RULES.size_increment, None, "offline", False)

    async def halt(conn: Any) -> None:
        iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol="BTC-USD")
        assert iid is not None
        await repo.record_rules(conn, iid, halted, observed_at=DECIDED, raw={})

    _run(halt, ready.url)
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"instrument_rules"}


# -- duplicates, conflicts and capacity --------------------------------------------------------


def test_a_second_entry_in_the_same_instrument_is_a_duplicate(ready: REnv) -> None:
    allocate(ready, 1, "5000")
    allocate(ready, 2, "5000")
    assert check(ready, decide(ready, 1).id).outcome == "approved"
    second = check(ready, decide(ready, 2).id)
    assert second.outcome == "rejected" and failed(second) == {"duplicate"}


def test_an_open_position_makes_an_entry_a_duplicate(ready: REnv) -> None:
    hold(ready, position("BTC-USD", "1"), cash="9900")
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"duplicate"}


def test_a_pending_approval_reserves_its_cash(desk: REnv) -> None:
    # 1 000 of cash and a 1.5% risk budget: the BTC entry takes about three quarters of
    # the cash, so the ETH entry must fit in what the pending BTC approval leaves. The
    # allocations add up to the equity, so the ETH version's own allocation binds first:
    # the account cash limit stays as the backstop behind it.
    publish(
        desk,
        max_risk_per_trade_pct="1.5",
        max_open_risk_pct="20",
        max_position_notional_pct="100",
        max_asset_exposure_pct="100",
    )
    fund(desk, "1000")
    allocate(desk, 1, "900")
    allocate(desk, 3, "100")
    btc = check(desk, decide(desk, 1).id)
    # 1.5% of the version's own 900, not of the account's 1 000 (ADR 0009 §5b).
    assert btc.outcome == "approved" and btc.binding_limit == "version_risk_per_trade", btc.inputs
    assert btc.cash_required is not None and btc.cash_required > Decimal(500)
    eth = check(desk, decide(desk, 3).id)
    # The ETH version's own 1.5% of 100 binds before its allocation's cash does.
    assert eth.outcome == "approved" and eth.binding_limit == "version_risk_per_trade", eth.inputs
    assert eth.cash_required is not None and eth.cash_required <= Decimal(100)
    assert btc.cash_required + eth.cash_required <= Decimal(1000)
    assert Decimal(eth.inputs["sizing"]["reserved_cash"]) == btc.cash_required


def test_pending_entries_count_towards_concurrent_positions(desk: REnv) -> None:
    publish(desk, max_concurrent_positions=1)
    fund(desk)
    allocate(desk, 1, "5000")
    allocate(desk, 3, "5000")
    assert check(desk, decide(desk, 1).id).outcome == "approved"
    eth = check(desk, decide(desk, 3).id)
    assert eth.outcome == "rejected" and failed(eth) == {"concurrent_positions"}


def test_an_approval_reserves_nothing_once_it_expires(ready: REnv) -> None:
    btc = check(ready, decide(ready).id)
    assert btc.outcome == "approved" and btc.expires_at is not None
    expires = btc.expires_at
    before = _run(lambda c: checks._pending(c, "legacy", expires - timedelta(seconds=1)), ready.url)
    after = _run(lambda c: checks._pending(c, "legacy", expires), ready.url)
    assert (len(before), after) == (1, [])


# -- circuit breakers --------------------------------------------------------------------------


def test_the_daily_loss_breaker_trips(ready: REnv) -> None:
    # Opened the day at 10 000; now 9 000 cash and ETH worth 750: down 2.5%, limit 2%.
    hold(ready, position("ETH-USD", "7.5", stop="99"), cash="9000")
    result = check(ready, decide(ready).id)
    assert result.outcome == "rejected" and failed(result) == {"daily_loss"}
    assert result.inputs["daily_baseline"] == "10000"


def test_a_loss_just_under_the_limit_does_not_trip(ready: REnv) -> None:
    hold(ready, position("ETH-USD", "8.01", stop="99"), cash="9000")  # 9 801: down 1.99%
    assert check(ready, decide(ready).id).outcome == "approved"


def test_money_deposited_today_neither_hides_a_loss_nor_counts_as_gain(ready: REnv) -> None:
    fund(ready, "5000", at=T0 + timedelta(hours=1))
    # 15 000 in, 14 600 now: down 400 of 15 000, 2.67%. Without the deposit in the baseline
    # it would look like a 46% gain.
    hold(ready, position("ETH-USD", "6", stop="99"), cash="14000", hwm="15000")
    result = check(ready, decide(ready).id)
    assert failed(result) == {"daily_loss"} and result.inputs["daily_baseline"] == "15000"


def test_the_drawdown_breaker_trips(ready: REnv) -> None:
    unguarded(
        ready,
        "paper_account_snapshots",
        "UPDATE paper_account_snapshots SET high_water_mark = 12000",
    )
    result = check(ready, decide(ready).id)  # 10 000 is 16.7% below 12 000, limit 10%
    assert result.outcome == "rejected" and failed(result) == {"drawdown"}


# -- exits -------------------------------------------------------------------------------------


def close_intent(env: REnv, entry: StoredDecision, strategy_id: int = 2) -> int:
    """A stored close_long for BTC-USD from ``strategy_id``, built from the engine's entry
    for strategy 1: the test spec has no exit that fires on these candles."""
    opened = entry.decision
    assert isinstance(opened, TradeIntent)
    version = env.sql(
        "SELECT id, spec_hash FROM strategy_versions WHERE strategy_id = :s", s=strategy_id
    ).one()
    ref = opened.entry.reference_price
    body = opened.model_dump(mode="json") | {
        "action": "close_long",
        "side": "sell",
        "exit_policy": None,
        "proposed_risk_budget": None,
        "strategy": {
            "strategy_id": strategy_id,
            "version_number": 1,
            "spec_hash": version.spec_hash,
        },
        "entry": {**opened.entry.model_dump(mode="json"), "worst_price": str(ref - 1)},
        "decision_key": decision_key(
            strategy_id=strategy_id,
            version_number=1,
            instrument=opened.instrument,
            timeframe=opened.timeframe,
            bar_open_time=opened.bar_open_time,
            mode=opened.mode,
        ),
    }
    intent = TradeIntent.model_validate(body)
    row = env.sql(
        "INSERT INTO trade_decisions (decision_key, version_id, mode, kind, action, instrument, "
        "timeframe, bar_open_time, decided_at, market_snapshot_id, contract_version, "
        "engine_version, policy_version, content_sha256, body) VALUES (:k, :v, 'paper', "
        "'trade_intent', 'close_long', :i, :tf, :b, :d, :s, '1', '1', '1', :h, "
        "CAST(:body AS jsonb)) RETURNING id",
        k=intent.decision_key,
        v=version.id,
        i=intent.instrument,
        tf=intent.timeframe,
        b=intent.bar_open_time,
        d=intent.decided_at,
        s=intent.market_snapshot.snapshot_id,
        h=intent.content_hash(),
        body=intent.canonical_json(),
    ).one()
    return int(row.id)


def test_an_exit_sells_the_whole_position(ready: REnv) -> None:
    entry = decide(ready)
    hold(ready, position("BTC-USD", "1.23456"), cash="9876.544")
    result = check(ready, close_intent(ready, entry))
    assert result.outcome == "approved", result.failures
    assert result.quantity == Decimal("1.2345")  # down to the 0.0001 increment
    assert (result.risk_amount, result.cash_required) == (Decimal(0), Decimal(0))


def test_an_exit_without_a_position_is_rejected(ready: REnv) -> None:
    result = check(ready, close_intent(ready, decide(ready)))
    assert result.outcome == "rejected" and failed(result) == {"no_position"}


def test_breakers_do_not_block_an_exit(ready: REnv) -> None:
    entry = decide(ready)
    # Down 30% from the high-water mark and 30% today: both breakers well past their limits.
    hold(ready, position("BTC-USD", "10", mark="50", stop="40"), cash="6500", hwm="10000")
    result = check(ready, close_intent(ready, entry))
    assert result.outcome == "approved", result.failures


def test_an_exit_conflicts_with_a_pending_entry(ready: REnv) -> None:
    entry = decide(ready)
    assert check(ready, entry.id).outcome == "approved"
    hold(ready, position("BTC-USD", "1"), cash="9900")
    result = check(ready, close_intent(ready, entry))
    assert result.outcome == "rejected" and failed(result) == {"conflict"}


def test_the_kill_switch_blocks_exits_too(ready: REnv) -> None:
    # Engaging blocks new orders of every kind; how open positions are handled is the
    # operator's call (ADR 0009 §4), never an automatic liquidation.
    entry = decide(ready)
    hold(ready, position("BTC-USD", "1"), cash="9900")
    _run(lambda c: kill_switch.engage(c, owner_of(ready), reason="x", via="api"), ready.url)
    result = check(ready, close_intent(ready, entry))
    assert result.outcome == "rejected" and failed(result) == {"kill_switch"}


# -- who may check -----------------------------------------------------------------------------


def test_the_service_refuses_agents(ready: REnv) -> None:
    ready.as_agent(Scope.STRATEGIES_READ)
    stored = decide(ready)
    with pytest.raises(PermissionError):
        check(ready, stored.id, by=principal_of(ready, "agent"))
    assert count(ready) == 0


def test_the_system_may_check(ready: REnv) -> None:
    system = principal_of(ready, "system")
    result = check(ready, decide(ready).id, by=system)
    assert result.outcome == "approved" and result.by == system.name


def test_unknown_and_no_trade_decisions_are_not_checked(ready: REnv) -> None:
    with pytest.raises(LookupError):
        check(ready, 999)
    no_trade = _run(
        lambda c: make_decision(
            c,
            strategy_id=1,
            version_number=1,
            instrument="BTC-USD",
            mode="paper",
            now=DECIDED + timedelta(days=30),  # no fresh candles then
            settle_delay=timedelta(seconds=360),
            provider=PROVIDER,
        ),
        ready.url,
    )
    assert not isinstance(no_trade.decision, TradeIntent)
    with pytest.raises(checks.NotATradeIntentError):
        check(ready, no_trade.id)
    assert count(ready) == 0


# -- the API -----------------------------------------------------------------------------------


def test_the_api_checks_with_the_real_clock(ready: REnv) -> None:
    owner = ready.as_owner()
    stored = decide(owner)
    first = owner.post("/risk/checks", {"decision_id": stored.id})
    assert first.status_code == 201, first.text
    body = first.json()
    # The intent's bar is in 2024, long expired.
    assert body["outcome"] == "rejected" and {f["check"] for f in body["failures"]} == {"timing"}
    assert body["created"] is True and body["quantity"] is None
    again = owner.post("/risk/checks", {"decision_id": stored.id})
    assert again.status_code == 200 and again.json()["id"] == body["id"]
    assert again.json()["created"] is False
    assert owner.get(f"/risk/checks/{body['id']}").json()["id"] == body["id"]
    assert [c["id"] for c in owner.get("/risk/checks").json()] == [body["id"]]
    assert owner.post("/risk/checks", {"decision_id": 999}).status_code == 404
    assert owner.get("/risk/checks/999").status_code == 404


def test_the_api_refuses_a_no_trade(ready: REnv) -> None:
    owner = ready.as_owner()
    no_trade = _run(
        lambda c: make_decision(
            c,
            strategy_id=1,
            version_number=1,
            instrument="BTC-USD",
            mode="paper",
            now=DECIDED + timedelta(days=30),
            settle_delay=timedelta(seconds=360),
            provider=PROVIDER,
        ),
        ready.url,
    )
    assert owner.post("/risk/checks", {"decision_id": no_trade.id}).status_code == 409


def test_agents_cannot_use_the_check_api(ready: REnv) -> None:
    stored = decide(ready)
    agent = ready.as_agent(*Scope)
    assert agent.post("/risk/checks", {"decision_id": stored.id}).status_code == 403
    assert agent.get("/risk/checks").status_code == 403
    assert agent.get("/risk/checks/1").status_code == 403
    assert count(ready) == 0


# -- the table ---------------------------------------------------------------------------------

INSERT = (
    "INSERT INTO risk_checks (decision_id, account_id, instrument, action, outcome, quantity, "
    "notional, risk_amount, cash_required, failures, inputs, evaluated_at, principal_id, "
    "expires_at, policy_id, account_snapshot_id) "
    "SELECT :d, 'legacy', 'BTC-USD', 'open_long', :o, :q, :q, :q, :q, CAST(:f AS jsonb), "
    "'{}'::jsonb, now(), p.id, now(), (SELECT max(id) FROM risk_policies), "
    "(SELECT max(id) FROM paper_account_snapshots) "
    "FROM principals p WHERE p.kind = :k ORDER BY p.id LIMIT 1"
)
ONE_FAILURE = '[{"check": "duplicate", "detail": "x"}]'


@pytest.mark.parametrize(
    ("kind", "outcome", "quantity", "failures", "message"),
    [
        ("agent", "approved", 1, "[]", "only the owner or the system"),
        ("owner", "approved", 1, ONE_FAILURE, "ck_risk_checks_verdict"),
        ("owner", "approved", None, "[]", "ck_risk_checks_verdict"),
        ("owner", "rejected", None, "[]", "ck_risk_checks_verdict"),
        ("owner", "rejected", 1, ONE_FAILURE, "ck_risk_checks_verdict"),
    ],
)
def test_the_database_guards_verdicts(
    ready: REnv, kind: str, outcome: str, quantity: int | None, failures: str, message: str
) -> None:
    stored = decide(ready)
    ready.as_agent(Scope.STRATEGIES_READ)
    with pytest.raises(DBAPIError, match=message):
        ready.sql(INSERT, d=stored.id, o=outcome, q=quantity, f=failures, k=kind)
    assert count(ready) == 0


def test_the_database_accepts_a_well_formed_verdict(ready: REnv) -> None:
    """The control for the cases above: the same insert, valid, is accepted."""
    stored = decide(ready)
    ready.sql(INSERT, d=stored.id, o="approved", q=1, f="[]", k="owner")
    assert count(ready) == 1


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE risk_checks SET outcome = 'approved'",
        "DELETE FROM risk_checks",
        "TRUNCATE risk_checks CASCADE",  # orders reference it (0023)
    ],
)
def test_verdicts_are_append_only(ready: REnv, statement: str) -> None:
    check(ready, decide(ready).id)
    with pytest.raises(DBAPIError, match="append-only"):
        ready.sql(statement)
    assert count(ready) == 1


# -- the version's capital base (ADR 0009 §5b) -------------------------------------------------


def test_a_small_allocation_sizes_on_its_own_capital_not_the_accounts(desk: REnv) -> None:
    # 10 000 in the account, 1 000 allocated: risk 0.5% of 1 000, not of 10 000.
    publish(desk)
    fund(desk)
    allocate(desk, 1, "1000")
    result = check(desk, decide(desk).id)
    assert result.outcome == "approved", result.failures
    assert result.risk_amount is not None and result.risk_amount <= Decimal(5)
    assert result.binding_limit in ("version_risk_per_trade", "version_position_notional_pct")
    assert result.inputs["allocation"]["base"] == "1000"
    assert result.inputs["allocation"]["equity"] == "1000"
