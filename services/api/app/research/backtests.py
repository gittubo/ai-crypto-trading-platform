"""Backtest runs from hash-checked snapshots (ADR 0007 §5).

A request binds one strategy version to one dataset snapshot inside an experiment. Before
anything runs it registers every backtest the run will make as a trial of that
experiment, all or none, so the budget is charged up front and nothing is hidden. The job
then verifies the snapshot's hash and the version's hash, runs the chronological split and
walk-forward (ADR 0007 §4), and records each trial's result, the run's result and the
policy's verdicts through the quant pipeline's system principal.

Costs are never below the default model: a request may raise them, never lower them, so
no result is flattered by assuming cheaper trading than the defaults.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.auth.service import Principal, PrincipalKind, audit
from app.core.logging import get_logger
from app.jobs import queue
from app.jobs.worker import Handler
from app.market_data.snapshots import SnapshotMismatchError, get_snapshot, load_snapshot_candles
from app.market_data.types import Candle
from app.quant import ENGINE_VERSION
from app.quant.backtest import CostModel
from app.quant.metrics import Metrics
from app.quant.validation import (
    DEFAULT_POLICY,
    Evaluation,
    SplitReport,
    ValidationPolicy,
    WalkForwardReport,
    assess,
    bind,
    parameter_grid,
    split_validation,
    walk_forward,
)
from app.research import ledger, registry
from app.research.ledger import Outcome, TrialResult
from app.research.lifecycle import State
from app.research.registry import ConflictError, CorruptVersionError, NotFoundError
from app.strategies.evaluate import Bar
from app.strategies.spec import StrategySpec

log = get_logger(__name__)

KIND_BACKTEST: Final = "quant.backtest"
SYSTEM_PRINCIPAL: Final = "quant-pipeline"  # created by migration 0015
ACTIVE: Final = ("queued", "running")
NOT_RUN: Final = "not run: no configuration made enough trades in sample"


class BacktestInputError(Exception):
    """The run's inputs no longer match what was requested: fail, never guess."""


# -- the plan -----------------------------------------------------------------------------


def trial_plan(grid: Sequence[dict[str, Any]], folds: int) -> list[dict[str, Any]]:
    """Every backtest a run makes, in the order it makes them: each configuration in
    sample, then the chosen one on the holdout, for the split and for each fold."""
    plan: list[dict[str, Any]] = []
    for window in ["split", *(f"fold {k}" for k in range(1, folds + 1))]:
        plan += [
            {"window": window, "segment": "in_sample", "configuration": params} for params in grid
        ]
        plan.append({"window": window, "segment": "out_of_sample", "configuration": None})
    return plan


def costs_for(requested: Mapping[str, float] | None) -> CostModel:
    default = CostModel()
    if requested is None:
        return default
    costs = CostModel(**requested)
    for name in ("fee_bps", "half_spread_bps", "slippage_bps"):
        if getattr(costs, name) < getattr(default, name):
            raise ValueError(
                f"{name} may not be below the default of {getattr(default, name):g}: "
                "a backtest may assume dearer trading, never cheaper"
            )
    return costs


# -- requests -----------------------------------------------------------------------------

_RUN_SELECT: Final = """
    SELECT r.id, r.strategy_id, r.experiment_id, v.number AS version_number,
           s.name AS snapshot, r.snapshot_sha256, r.spec_hash, r.engine_version,
           r.code_revision, r.costs, r.policy_version, r.search_space, r.first_ordinal,
           r.trial_count, r.status, r.result, r.verdicts, r.error,
           pr.name AS requested_by, r.created_at, r.started_at, r.finished_at
    FROM backtest_runs r
    JOIN strategy_versions v ON v.id = r.version_id
    JOIN dataset_snapshots s ON s.id = r.snapshot_id
    JOIN principals pr ON pr.id = r.requested_by
"""


async def request_backtest(
    conn: AsyncConnection,
    principal: Principal,
    *,
    strategy_id: int,
    experiment_id: int,
    version_number: int,
    snapshot_name: str,
    costs: Mapping[str, float] | None = None,
    code_revision: str | None = None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    version = await registry.get_version(conn, strategy_id, version_number)
    spec = version.spec
    if not spec.is_executable:
        raise ConflictError("the version has open questions; it cannot be backtested")
    if version.state in (State.DRAFT, State.RETIRED):
        raise ConflictError(f"a {version.state.value} version is not backtested")
    experiment = await ledger.get_experiment(conn, strategy_id, experiment_id)
    grid = parameter_grid(experiment.search_space)
    for params in grid:
        bind(spec, params)  # every configuration must make a valid spec before anything counts
    snapshot = await get_snapshot(conn, snapshot_name)
    if snapshot is None:
        raise NotFoundError("snapshot not found")
    symbol = (
        await conn.execute(
            text("SELECT provider_symbol FROM market_instruments WHERE id = :i"),
            {"i": snapshot.instrument_id},
        )
    ).scalar_one()
    if symbol not in spec.market.instruments:
        raise ConflictError(
            f"the snapshot is {symbol}; the spec trades {', '.join(spec.market.instruments)}"
        )
    if snapshot.interval.value != spec.market.timeframe:
        raise ConflictError(
            f"the snapshot has {snapshot.interval.value} bars; the spec uses "
            f"{spec.market.timeframe}"
        )
    cost_model = costs_for(costs)
    plan = trial_plan(grid, policy.walk_forward_folds)
    ordinals = await ledger.register_trials(
        conn,
        principal,
        strategy_id=strategy_id,
        experiment_id=experiment_id,
        version_number=version_number,
        parameters=[{"kind": "backtest", "snapshot": snapshot.name, **p} for p in plan],
    )
    run_id = (
        await conn.execute(
            text(
                """
                INSERT INTO backtest_runs (strategy_id, experiment_id, version_id, snapshot_id,
                    snapshot_sha256, spec_hash, engine_version, code_revision, costs,
                    policy_version, search_space, first_ordinal, trial_count, requested_by)
                VALUES (:s, :x, :v, :snap, :sha, :spec, :engine, :rev, CAST(:costs AS jsonb),
                        :policy, CAST(:space AS jsonb), :first, :count, :p)
                RETURNING id
                """
            ),
            {
                "s": strategy_id,
                "x": experiment_id,
                "v": version.id,
                "snap": snapshot.id,
                "sha": snapshot.content_sha256,
                "spec": version.spec_hash,
                "engine": ENGINE_VERSION,
                "rev": code_revision,
                "costs": json.dumps(asdict(cost_model)),
                "policy": policy.version,
                "space": json.dumps(experiment.search_space, sort_keys=True),
                "first": ordinals[0],
                "count": len(ordinals),
                "p": principal.id,
            },
        )
    ).scalar_one()
    await queue.enqueue(
        conn, kind=KIND_BACKTEST, key=f"{KIND_BACKTEST}:{run_id}", payload={"run_id": run_id}
    )
    await audit(
        conn,
        actor=principal.name,
        action="research.backtest_requested",
        payload={
            "run_id": run_id,
            "strategy_id": strategy_id,
            "experiment_id": experiment_id,
            "version_number": version_number,
            "snapshot": snapshot.name,
            "snapshot_sha256": snapshot.content_sha256,
            "trials": len(ordinals),
        },
    )
    return await get_run(conn, strategy_id, run_id)


async def get_run(conn: AsyncConnection, strategy_id: int, run_id: int) -> dict[str, Any]:
    row = (
        (
            await conn.execute(
                text(_RUN_SELECT + " WHERE r.id = :id AND r.strategy_id = :s"),
                {"id": run_id, "s": strategy_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise NotFoundError("backtest run not found")
    return {**row, "label": "backtest"}


async def list_runs(conn: AsyncConnection, strategy_id: int) -> list[dict[str, Any]]:
    await registry.get_strategy(conn, strategy_id)  # NotFoundError
    rows = await conn.execute(
        text(_RUN_SELECT + " WHERE r.strategy_id = :s ORDER BY r.id"), {"s": strategy_id}
    )
    return [{**r, "label": "backtest"} for r in rows.mappings()]


# -- results ------------------------------------------------------------------------------


def _headline(m: Metrics) -> dict[str, Any]:
    return {
        "net_return_pct": m.net_return_pct,
        "annualised_return_pct": m.annualised_return_pct,
        "max_drawdown_pct": m.max_drawdown_pct,
        "exposure_pct": m.exposure_pct,
        "turnover": m.turnover,
        "trade_count": m.trade_count,
        "win_rate_pct": m.win_rate_pct,
        "expectancy": m.expectancy,
        "expectancy_pct": m.expectancy_pct,
        "profit_factor": m.profit_factor,
        "sharpe": m.sharpe,
        "sortino": m.sortino,
        "fees_paid": m.fees_paid,
        "caveats": list(m.caveats),
    }


def _evaluation(e: Evaluation, bars: Sequence[Bar]) -> dict[str, Any]:
    c = e.comparison
    return {
        "label": "backtest",
        "segment": e.segment,
        "configuration": e.params,
        "bars": [e.start, e.end],
        "from": bars[e.start].open_time.isoformat(),
        "to": bars[e.end - 1].open_time.isoformat(),
        "strategy": _headline(c.strategy),
        "buy_and_hold_net_return_pct": c.buy_and_hold.net_return_pct,
        "no_trade_net_return_pct": c.no_trade.net_return_pct,
        "beats_buy_and_hold": c.beats_buy_and_hold,
        "capacity": asdict(c.capacity),
    }


def trial_results(
    split: SplitReport, walk: WalkForwardReport, bars: Sequence[Bar], first: int
) -> list[TrialResult]:
    """One result per planned trial, in ``trial_plan`` order. A holdout that was not run
    (nothing qualified in sample) is abandoned with the reason: it still counts."""
    windows = [(split.in_sample, split.out_of_sample)] + [
        (f.candidates, f.test) for f in walk.folds
    ]
    out: list[TrialResult] = []
    for candidates, holdout in windows:
        for e in candidates:
            out.append(TrialResult(first + len(out), Outcome.COMPLETED, _evaluation(e, bars)))
        if holdout is None:
            out.append(TrialResult(first + len(out), Outcome.ABANDONED, None, NOT_RUN))
        else:
            out.append(TrialResult(first + len(out), Outcome.COMPLETED, _evaluation(holdout, bars)))
    return out


def run_result(split: SplitReport, walk: WalkForwardReport, bars: Sequence[Bar]) -> dict[str, Any]:
    def one(e: Evaluation | None) -> dict[str, Any] | None:
        return None if e is None else _evaluation(e, bars)

    return {
        "label": "backtest",
        "bars": len(bars),
        "from": bars[0].open_time.isoformat(),
        "to": bars[-1].open_time.isoformat(),
        "split": {
            "split_index": split.split_index,
            "configurations": len(split.in_sample),
            "profitable_grid_fraction": split.profitable_grid_fraction,
            "in_sample": one(split.chosen),
            "out_of_sample": one(split.out_of_sample),
            "caveats": list(split.caveats),
        },
        "walk_forward": {
            "folds": [
                {"train_end": f.train_end, "chosen": one(f.chosen), "test": one(f.test)}
                for f in walk.folds
            ],
            "stitched_return_pct": walk.stitched_return_pct,
            "test_trades": walk.test_trades,
            "profitable_fold_fraction": walk.profitable_fold_fraction,
        },
        "trials": split.trials + walk.trials,
    }


def to_bars(candles: Sequence[Candle]) -> list[Bar]:
    return [
        Bar(
            c.open_time,
            float(c.open),
            float(c.high),
            float(c.low),
            float(c.close),
            float(c.volume),
        )
        for c in candles
    ]


def _validate(
    spec: StrategySpec,
    bars: Sequence[Bar],
    space: dict[str, Any],
    costs: CostModel,
    policy: ValidationPolicy,
) -> tuple[SplitReport, WalkForwardReport]:
    split = split_validation(spec, bars, space, costs, policy)
    walk = walk_forward(spec, bars, space, costs, policy)
    return split, walk


# -- the job ------------------------------------------------------------------------------


async def _system(conn: AsyncConnection) -> Principal:
    row = (
        await conn.execute(
            text(
                "SELECT id, name FROM principals WHERE name = :n AND kind = 'system' "
                "AND disabled_at IS NULL"
            ),
            {"n": SYSTEM_PRINCIPAL},
        )
    ).one_or_none()
    if row is None:  # fail closed: results are recorded by the pipeline or not at all
        raise RuntimeError(f"system principal {SYSTEM_PRINCIPAL!r} is missing or disabled")
    return Principal(row.id, PrincipalKind.SYSTEM, row.name, frozenset())


class Backtester:
    def __init__(self, policy: ValidationPolicy = DEFAULT_POLICY) -> None:
        self.policy = policy

    def handlers(self) -> dict[str, Handler]:
        return {KIND_BACKTEST: self.handle}

    async def handle(self, engine: AsyncEngine, payload: Mapping[str, Any]) -> None:
        run_id = int(payload["run_id"])
        bound = log.bind(run_id=run_id)
        async with engine.begin() as conn:
            run = (
                await conn.execute(
                    text(
                        "SELECT r.*, v.number AS version_number FROM backtest_runs r "
                        "JOIN strategy_versions v ON v.id = r.version_id "
                        "WHERE r.id = :id FOR UPDATE OF r"
                    ),
                    {"id": run_id},
                )
            ).one_or_none()
            if run is None or run.status not in ACTIVE:
                return
            await conn.execute(
                text(
                    "UPDATE backtest_runs SET status = 'running', started_at = now() WHERE id = :id"
                ),
                {"id": run_id},
            )
        try:
            if run.policy_version != self.policy.version:
                raise BacktestInputError(
                    f"requested under policy {run.policy_version}; this worker applies "
                    f"{self.policy.version}"
                )
            if run.engine_version != ENGINE_VERSION:
                raise BacktestInputError(
                    f"requested for engine {run.engine_version}; this worker runs {ENGINE_VERSION}"
                )
            async with engine.connect() as conn:
                version = await registry.get_version(conn, run.strategy_id, run.version_number)
                if version.spec_hash != run.spec_hash:
                    raise BacktestInputError("the version's spec hash changed")
                name = (
                    await conn.execute(
                        text("SELECT name FROM dataset_snapshots WHERE id = :i"),
                        {"i": run.snapshot_id},
                    )
                ).scalar_one()
                snapshot = await get_snapshot(conn, name)
                if snapshot is None or snapshot.content_sha256 != run.snapshot_sha256:
                    raise BacktestInputError("the snapshot is not the one requested")
                candles = await load_snapshot_candles(conn, snapshot)  # verifies the hash
            bars = to_bars(candles)
            costs = CostModel(**run.costs)
            # CPU-bound: off the event loop, so the job's lease heartbeat keeps running.
            split, walk = await asyncio.to_thread(
                _validate, version.spec, bars, run.search_space, costs, self.policy
            )
        except (BacktestInputError, SnapshotMismatchError, CorruptVersionError, ValueError) as exc:
            async with engine.begin() as conn:
                await _fail(conn, run, str(exc))
            bound.warning("research.backtest_failed", error=str(exc))
            return

        results = trial_results(split, walk, bars, run.first_ordinal)
        if len(results) != run.trial_count:  # pragma: no cover - the plan and the run agree
            raise RuntimeError("the run made a different number of trials than it registered")
        verdicts = [asdict(v) for v in assess(split, walk, self.policy)]
        async with engine.begin() as conn:
            if not await _still_running(conn, run_id):
                return
            system = await _system(conn)
            await ledger.record_trial_results(
                conn,
                system,
                strategy_id=run.strategy_id,
                experiment_id=run.experiment_id,
                results=results,
            )
            await conn.execute(
                text(
                    "UPDATE backtest_runs SET status = 'succeeded', finished_at = now(), "
                    "result = CAST(:r AS jsonb), verdicts = CAST(:v AS jsonb) WHERE id = :id"
                ),
                {
                    "id": run_id,
                    "r": json.dumps(run_result(split, walk, bars)),
                    "v": json.dumps(verdicts),
                },
            )
            await audit(
                conn,
                actor=system.name,
                action="research.backtest_finished",
                payload={
                    "run_id": run_id,
                    "status": "succeeded",
                    "satisfied": [v["requirement"] for v in verdicts if v["satisfied"]],
                },
            )
        bound.info("research.backtest_succeeded", trials=len(results))


async def _still_running(conn: AsyncConnection, run_id: int) -> bool:
    status = (
        await conn.execute(
            text("SELECT status FROM backtest_runs WHERE id = :id FOR UPDATE"), {"id": run_id}
        )
    ).scalar_one()
    return bool(status == "running")


async def _fail(conn: AsyncConnection, run: Any, error: str) -> None:
    if not await _still_running(conn, run.id):
        return
    system = await _system(conn)
    error = error[:2000]
    await ledger.record_trial_results(
        conn,
        system,
        strategy_id=run.strategy_id,
        experiment_id=run.experiment_id,
        results=[
            TrialResult(run.first_ordinal + i, Outcome.FAILED, None, error)
            for i in range(run.trial_count)
        ],
    )
    await conn.execute(
        text(
            "UPDATE backtest_runs SET status = 'failed', finished_at = now(), error = :e "
            "WHERE id = :id"
        ),
        {"id": run.id, "e": error},
    )
    await audit(
        conn,
        actor=system.name,
        action="research.backtest_finished",
        payload={"run_id": run.id, "status": "failed", "error": error},
    )
