"""Backtest runs (ADR 0007 §5): trials are charged before running, inputs are hash-checked,
results are recorded only by the pipeline, and evidence comes from the latest run."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth.service import Principal, PrincipalKind, Scope
from app.jobs.worker import Worker
from app.market_data import repository as repo
from app.market_data.repository import CandleSource
from app.market_data.snapshots import create_snapshot
from app.market_data.types import Candle, Interval
from app.quant.validation import ValidationPolicy, split_validation, walk_forward
from app.research import backtests, ledger
from app.research.backtests import NOT_RUN, Backtester, costs_for, trial_plan, trial_results
from app.research.ledger import ForbiddenError, Outcome, TrialResult
from app.research.report import BACKTESTS_ONLY
from tests.auth.test_auth_api import _run
from tests.quant.test_backtest import CROSS_SPEC, lcg_bars
from tests.research.conftest import REnv, bind_to_legacy
from tests.research.test_drafting import db

T0 = datetime(2024, 1, 1, tzinfo=UTC)
CLOSE = {"kind": "price", "field": "close"}
SPACE = {"exit.max_holding_bars": [3, 4]}
TRIALS = (2 + 1) * (4 + 1)  # (grid + holdout) for the split and each of 4 folds


def momentum_spec() -> dict[str, Any]:
    """Buy after an up bar, hold a few bars: profitable after costs on a steady rise, and
    never triggered on a steady fall."""
    return {
        "spec_version": "1",
        "name": "Up-bar momentum",
        "market": {"instruments": ["BTC-USD"], "market_type": "spot", "timeframe": "1h"},
        "side": "long",
        "entry": {"kind": "gt", "left": CLOSE, "right": {"kind": "lag", "of": CLOSE, "bars": 1}},
        "exit": {"stop_loss": {"kind": "percent", "percent": "2"}, "max_holding_bars": 3},
        "sizing": {"method": "fixed_fraction", "fraction": "0.5"},
        "regime_assumptions": ["steady trends"],
        "expected_trades_per_month": {"min_per_month": "1", "max_per_month": "300"},
        "known_failure_modes": ["sideways markets"],
    }


def _d(x: float) -> Decimal:
    return Decimal(f"{x:.6f}")


def trend(first_hour: int, n: int, rate: float, start: float = 100.0) -> list[Candle]:
    out, close = [], start
    for i in range(n):
        open_ = close
        close = open_ * (1 + rate)
        out.append(
            Candle(
                Interval.H1,
                T0 + timedelta(hours=first_hour + i),
                _d(open_),
                _d(max(open_, close) * 1.001),
                _d(min(open_, close) * 0.999),
                _d(close),
                Decimal("1"),
            )
        )
    return out


def seed(env: REnv, name: str, candles: list[Candle], symbol: str = "BTC-USD") -> None:
    async def insert(conn: Any) -> None:
        iid = await repo.ensure_instrument(
            conn, provider="test", symbol=symbol, base_asset=symbol[:3], quote_asset="USD"
        )
        await repo.insert_candles(conn, iid, candles, source=CandleSource.PROVIDER)

    async def snapshot(conn: Any) -> None:
        iid = await repo.get_instrument_id(conn, provider="test", symbol=symbol)
        assert iid is not None
        db_now = (await conn.execute(text("SELECT now()"))).scalar_one()
        await create_snapshot(
            conn,
            name=name,
            instrument_id=iid,
            interval=Interval.H1,
            start=candles[0].open_time,
            end=candles[-1].open_time + timedelta(hours=1),
            as_of=db_now,
        )

    _run(insert, env.url)
    _run(snapshot, env.url)


def work(env: REnv) -> int:
    async def go() -> int:
        engine = create_async_engine(env.url)
        try:
            worker = Worker(engine, Backtester().handlers(), worker_id="test")
            ran = 0
            while await worker.run_once():
                ran += 1
            return ran
        finally:
            await engine.dispose()

    return asyncio.run(go())


@pytest.fixture
def owner(renv: REnv) -> REnv:
    renv.as_owner()
    assert renv.create(spec=momentum_spec()).status_code == 201
    for source, target in (("draft", "research"), ("research", "backtesting")):
        assert renv.move(1, source, target).json()["state"] == target
    created = renv.post(
        "/strategies/1/experiments",
        {"purpose": "holding period", "search_space": SPACE, "trial_budget": 100},
    )
    assert created.status_code == 201, created.text
    seed(renv, "up", trend(0, 600, 0.004))
    return renv


def request(env: REnv, snapshot: str = "up", experiment: int = 1, **body: Any) -> Any:
    return env.post(
        f"/strategies/1/experiments/{experiment}/backtests",
        {"version_number": 1, "snapshot": snapshot, **body},
    )


def trials(env: REnv) -> list[dict[str, Any]]:
    response = env.get("/strategies/1/experiments/1/trials")
    assert response.status_code == 200, response.text
    trial_list: list[dict[str, Any]] = response.json()
    return trial_list


def next_step(env: REnv, target: str) -> dict[str, Any]:
    version = env.get("/strategies/1/report").json()["versions"][0]
    step: dict[str, Any] = next(s for s in version["next_steps"] if s["to_state"] == target)
    return step


# -- pure parts ---------------------------------------------------------------------------


def test_the_plan_lists_every_backtest_in_run_order() -> None:
    plan = trial_plan([{"a": 1}, {"a": 2}], folds=2)
    assert [(p["window"], p["segment"], p["configuration"]) for p in plan] == [
        ("split", "in_sample", {"a": 1}),
        ("split", "in_sample", {"a": 2}),
        ("split", "out_of_sample", None),
        ("fold 1", "in_sample", {"a": 1}),
        ("fold 1", "in_sample", {"a": 2}),
        ("fold 1", "out_of_sample", None),
        ("fold 2", "in_sample", {"a": 1}),
        ("fold 2", "in_sample", {"a": 2}),
        ("fold 2", "out_of_sample", None),
    ]


def test_costs_may_be_raised_but_never_lowered() -> None:
    assert costs_for(None) == costs_for({"fee_bps": 10, "half_spread_bps": 5, "slippage_bps": 5})
    assert costs_for({"fee_bps": 25, "half_spread_bps": 5, "slippage_bps": 9}).fee_bps == 25
    with pytest.raises(ValueError, match="fee_bps may not be below"):
        costs_for({"fee_bps": 0, "half_spread_bps": 5, "slippage_bps": 5})


def test_a_holdout_never_run_is_recorded_as_abandoned_and_still_counted() -> None:
    bars = lcg_bars(1500)
    strict = ValidationPolicy(min_trades_in_sample=10_000)
    space = {"entry.left.period": [3, 5]}
    split = split_validation(CROSS_SPEC, bars, space, policy=strict)
    walk = walk_forward(CROSS_SPEC, bars, space, policy=strict)
    results = trial_results(split, walk, bars, first=7)
    assert len(results) == len(trial_plan([{}, {}], 4))
    assert [r.ordinal for r in results] == list(range(7, 7 + len(results)))
    holdouts = results[2::3]
    assert all(r.outcome is Outcome.ABANDONED and r.note == NOT_RUN for r in holdouts)
    assert all(r.outcome is Outcome.COMPLETED for i, r in enumerate(results) if i % 3 != 2)


# -- through the API, the worker and the ledger -------------------------------------------


@db
def test_a_run_charges_its_trials_first_then_earns_evidence(owner: REnv) -> None:
    assert not next_step(owner, "out_of_sample")["allowed"]
    created = request(owner)
    assert created.status_code == 201, created.text
    run = created.json()
    assert run["status"] == "queued" and run["label"] == "backtest"
    assert run["trial_count"] == TRIALS and run["first_ordinal"] == 1
    assert run["costs"] == {"fee_bps": 10.0, "half_spread_bps": 5.0, "slippage_bps": 5.0}
    assert (run["engine_version"], run["policy_version"]) == ("3", "1")
    assert run["code_revision"] is None
    assert len(run["snapshot_sha256"]) == 64 and len(run["spec_hash"]) == 64
    # Charged before anything ran: every trial exists, registered.
    assert [t["outcome"] for t in trials(owner)] == ["registered"] * TRIALS

    assert work(owner) == 1
    run = owner.get(f"/strategies/1/backtests/{run['id']}").json()
    assert run["status"] == "succeeded" and run["error"] is None
    assert [t["outcome"] for t in trials(owner)] == ["completed"] * TRIALS
    first = trials(owner)[0]["result"]
    assert first["label"] == "backtest" and first["segment"] == "in_sample"
    assert all(v["satisfied"] for v in run["verdicts"]), run["verdicts"]
    result = run["result"]
    assert result["split"]["out_of_sample"]["strategy"]["net_return_pct"] > 0
    assert result["trials"] == TRIALS
    assert "best of 2 configurations" in result["split"]["caveats"][0]
    held_out = result["split"]["out_of_sample"]["capacity"]
    assert held_out["label"] == "backtest" and held_out["fills"] > 0
    assert held_out["max_participation_pct"] >= held_out["median_participation_pct"] > 0

    # The latest run's verdicts are what the lifecycle now sees.
    for source, target in (
        ("backtesting", "out_of_sample"),
        ("out_of_sample", "walk_forward"),
    ):
        moved = owner.move(1, source, target)
        assert moved.status_code == 200, moved.text
    # The new account may not trade yet, whatever the evidence (T116).
    closed = owner.move(1, "walk_forward", "paper_trading")
    assert closed.status_code == 409
    assert closed.json()["detail"]["refusal"] == "entries_closed"
    bind_to_legacy(owner)
    moved = owner.move(1, "walk_forward", "paper_trading")
    assert moved.status_code == 200, moved.text
    # The move into paper trading pins the run it was promoted on (ADR 0011 §9a).
    pinned = owner.sql(
        "SELECT p.backtest_run_id, t.from_state, t.to_state FROM promotion_evidence p "
        "JOIN strategy_transitions t ON t.id = p.transition_id"
    ).all()
    assert [tuple(r) for r in pinned] == [(run["id"], "walk_forward", "paper_trading")]
    blocked = owner.move(1, "paper_trading", "eligible_for_review")
    assert blocked.status_code == 409
    unmet = blocked.json()["detail"]["unmet"]
    assert [u["requirement"] for u in unmet] == ["paper_evidence"]

    report = owner.get("/strategies/1/report").json()
    assert report["results"]["statement"] == BACKTESTS_ONLY
    assert [r["id"] for r in report["results"]["backtest"]] == [run["id"]]
    markdown = owner.get("/strategies/1/report.md").text
    assert f"### Backtest {run['id']} (simulated)" in markdown
    assert "backtest_evidence: met" in markdown
    actions = owner.audit_actions()
    for action in (
        "research.trials_registered",
        "research.backtest_requested",
        "research.trials_finished",
        "research.backtest_finished",
    ):
        assert action in actions


@db
def test_a_later_run_that_fails_the_policy_withdraws_the_evidence(owner: REnv) -> None:
    seed(owner, "down", trend(1000, 600, -0.004, start=1000.0))
    assert request(owner).status_code == 201
    work(owner)
    assert next_step(owner, "out_of_sample")["allowed"]

    assert request(owner, "down").status_code == 201
    work(owner)
    latest = owner.get("/strategies/1/backtests").json()[-1]
    assert latest["status"] == "succeeded"
    assert not any(v["satisfied"] for v in latest["verdicts"])
    assert any("no configuration made 30 trades" in r for r in latest["verdicts"][0]["reasons"])
    step = next_step(owner, "out_of_sample")
    assert not step["allowed"] and step["unmet"][0]["requirement"] == "backtest_evidence"
    # Nothing qualified, so every holdout was abandoned, and each still counts.
    outcomes = [t["outcome"] for t in trials(owner)[TRIALS:]]
    assert outcomes.count("abandoned") == 5 and outcomes.count("completed") == TRIALS - 5
    assert owner.get("/strategies/1/ledger").json()["trials_total"] == 2 * TRIALS


@db
def test_requests_are_refused_before_any_trial_counts(owner: REnv) -> None:
    seed(owner, "eth", trend(0, 100, 0.004), symbol="ETH-USD")
    cases = [
        (request(owner, "nope"), 404, "snapshot not found"),
        (request(owner, "eth"), 409, "the snapshot is ETH-USD"),
        (
            request(owner, costs={"fee_bps": 1, "half_spread_bps": 5, "slippage_bps": 5}),
            422,
            "never cheaper",
        ),
        (request(owner, experiment=9), 404, "experiment not found"),
    ]
    for response, code, message in cases:
        assert response.status_code == code, response.text
        assert message in response.json()["detail"]

    small = owner.post(
        "/strategies/1/experiments",
        {"purpose": "too small", "search_space": SPACE, "trial_budget": TRIALS - 1},
    )
    assert small.status_code == 201
    refused = request(owner, experiment=2)
    assert refused.status_code == 409 and f"needs {TRIALS} trials" in refused.json()["detail"]

    risky = owner.post(
        "/strategies/1/experiments",
        {"purpose": "risk", "search_space": {"sizing.fraction": ["1"]}, "trial_budget": 50},
    )
    assert risky.status_code == 201
    refused = request(owner, experiment=3)
    assert refused.status_code == 422 and "only entry and exit" in refused.json()["detail"]

    assert owner.get("/strategies/1/ledger").json()["trials_total"] == 0
    assert owner.get("/strategies/1/backtests").json() == []

    owner.as_agent(Scope.STRATEGIES_READ)
    assert request(owner).status_code == 403


@db
def test_a_tampered_snapshot_fails_the_run_and_every_trial(owner: REnv) -> None:
    assert request(owner).status_code == 201
    owner.sql("ALTER TABLE market_candles DISABLE TRIGGER USER")
    owner.sql("UPDATE market_candles SET volume = 2 WHERE open_time = :t", t=T0)
    owner.sql("ALTER TABLE market_candles ENABLE TRIGGER USER")
    work(owner)
    run = owner.get("/strategies/1/backtests").json()[0]
    assert run["status"] == "failed" and "snapshot up" in run["error"]
    assert run["result"] is None and run["verdicts"] is None
    assert [t["outcome"] for t in trials(owner)] == ["failed"] * TRIALS
    assert not next_step(owner, "out_of_sample")["allowed"]


@db
def test_runs_start_queued_finish_once_and_are_never_deleted(owner: REnv) -> None:
    assert request(owner).status_code == 201
    work(owner)
    for statement in (
        "UPDATE backtest_runs SET verdicts = '[]'",
        "UPDATE backtest_runs SET status = 'running'",
        "DELETE FROM backtest_runs",
        "TRUNCATE backtest_runs CASCADE",  # promotion_evidence references it (0034)
        "INSERT INTO backtest_runs (strategy_id, experiment_id, version_id, snapshot_id, "
        "snapshot_sha256, spec_hash, engine_version, costs, policy_version, search_space, "
        "first_ordinal, trial_count, status, result, verdicts, finished_at, requested_by) "
        "SELECT strategy_id, experiment_id, version_id, snapshot_id, snapshot_sha256, "
        "spec_hash, engine_version, costs, policy_version, search_space, 90, 1, "
        "'succeeded', result, verdicts, now(), requested_by FROM backtest_runs",
    ):
        with pytest.raises(DBAPIError, match="never deleted"):
            owner.sql(statement)


@db
def test_only_the_pipeline_records_results(owner: REnv) -> None:
    assert request(owner).status_code == 201
    for kind in (PrincipalKind.OWNER, PrincipalKind.AGENT):
        principal = Principal(1, kind, "someone", frozenset())

        async def record(conn: Any, p: Principal = principal) -> None:
            await ledger.record_trial_results(
                conn,
                p,
                strategy_id=1,
                experiment_id=1,
                results=[TrialResult(1, Outcome.COMPLETED, {"net_return_pct": 99})],
            )

        with pytest.raises(ForbiddenError):
            _run(record, owner.url)
    assert [t["outcome"] for t in trials(owner)] == ["registered"] * TRIALS


@db
def test_a_run_under_another_policy_version_gives_no_evidence(owner: REnv) -> None:
    other = ValidationPolicy(version="2")
    owner_principal = Principal(1, PrincipalKind.OWNER, "owner", frozenset())

    def queue_one() -> None:
        _run(
            lambda conn: backtests.request_backtest(
                conn,
                owner_principal,
                strategy_id=1,
                experiment_id=1,
                version_number=1,
                snapshot_name="up",
                policy=other,
            ),
            owner.url,
        )

    queue_one()
    # A worker applying policy 1 refuses a run requested under policy 2.
    work(owner)
    refused = owner.get("/strategies/1/backtests").json()[0]
    assert refused["status"] == "failed" and "policy 2" in refused["error"]

    async def run_under(policy: ValidationPolicy) -> None:
        engine = create_async_engine(owner.url)
        try:
            worker = Worker(engine, Backtester(policy).handlers(), worker_id="v2")
            while await worker.run_once():
                pass
        finally:
            await engine.dispose()

    queue_one()
    asyncio.run(run_under(other))
    latest = owner.get("/strategies/1/backtests").json()[-1]
    assert latest["status"] == "succeeded" and latest["policy_version"] == "2"
    assert all(v["satisfied"] for v in latest["verdicts"])
    assert not next_step(owner, "out_of_sample")["allowed"]  # policy 1 is in force
