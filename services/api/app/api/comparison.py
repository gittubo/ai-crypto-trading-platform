"""Version comparison (ADR 0011 §8, slice F): two versions of one strategy side by side.

Read only, with ``strategies:read``. For each version: its spec and state, its newest
successful backtest (in sample, out of sample, walk-forward) labelled ``backtest``, and its
paper results labelled ``simulated (paper)`` when it is monitored. The spec diff goes from
version a to version b. Figures of different bases are kept in separate blocks.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from app.api.strategies import Engine, Reader
from app.auth.deps import utcnow
from app.monitoring.health import VersionHealth
from app.monitoring.service import version_health
from app.research import backtests, comparison, registry

router = APIRouter(prefix="/strategies/{strategy_id}", tags=["research"])


class Side(BaseModel):
    number: int
    parent_number: int | None
    state: str
    spec_hash: str
    executable: bool
    name: str
    created_at: datetime
    spec: dict[str, Any]
    backtest: dict[str, Any]
    paper: dict[str, Any]


class ComparisonOut(BaseModel):
    strategy_id: int
    statement: str
    a: Side
    b: Side
    spec_diff: list[dict[str, Any]]


def _s(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def paper_block(health: VersionHealth | None, state: str) -> dict[str, Any]:
    if health is None:
        return {
            "basis": "simulated (paper)",
            "missing": f"not monitored in paper trading (state {state})",
        }
    d = health.drift
    return {
        "basis": health.basis,
        "missing": None,
        "as_of": health.as_of,
        "measured_since": health.measured_since,
        "held": health.held,
        "closed_trades": health.closed_trades,
        "wins": health.wins,
        "losses": health.losses,
        "net": _s(health.net),
        "fees": _s(health.fees),
        "drawdown": _s(health.drawdown),
        "valuation": health.valuation,
        "valued_at": health.valued_at,
        "consecutive_losses": health.consecutive_losses,
        "drift": None
        if d is None
        else {
            "basis": d.basis,
            "since": d.since,
            "paper_bars": d.paper_bars,
            "paper_trades": d.paper_trades,
            "expected_trades": _s(d.expected_trades),
            "expectancy_pct": _s(d.expectancy_pct),
            "expected_expectancy_pct": _s(d.expected_expectancy_pct),
            "cost_bps": _s(d.cost_bps),
            "modelled_cost_bps": _s(d.modelled_cost_bps),
            "baseline_run_id": d.baseline.run_id if d.baseline else None,
            "no_baseline": d.no_baseline,
        },
    }


def _side(
    v: registry.Version, runs: list[dict[str, Any]], health: dict[int, VersionHealth]
) -> Side:
    return Side(
        number=v.number,
        parent_number=v.parent_number,
        state=v.state.value,
        spec_hash=v.spec_hash,
        executable=v.spec.is_executable,
        name=v.spec.name,
        created_at=v.created_at,
        spec=v.spec.model_dump(mode="json"),
        backtest=comparison.backtest_block(comparison.latest_succeeded(runs, v.number)),
        paper=paper_block(health.get(v.id), v.state.value),
    )


@router.get("/compare", response_model=ComparisonOut)
async def compare(
    strategy_id: int,
    _: Reader,
    engine: Engine,
    a: Annotated[int, Query(ge=1)],
    b: Annotated[int, Query(ge=1)],
) -> ComparisonOut:
    if a == b:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "choose two different versions")
    try:
        async with engine.connect() as conn:
            va = await registry.get_version(conn, strategy_id, a)
            vb = await registry.get_version(conn, strategy_id, b)
            runs = await backtests.list_runs(conn, strategy_id)
            health = {h.version_id: h for h in await version_health(conn, now=utcnow())}
    except registry.NotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    sa, sb = _side(va, runs, health), _side(vb, runs, health)
    return ComparisonOut(
        strategy_id=strategy_id,
        statement=comparison.STATEMENT,
        a=sa,
        b=sb,
        spec_diff=comparison.diff_specs(sa.spec, sb.spec),
    )
