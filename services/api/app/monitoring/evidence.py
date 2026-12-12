"""Paper evidence: whether a version's forward paper trading counts as evidence for review
and for approval (ADR 0011 §9 and §9a).

The lifecycle's PAPER_TRADING -> ELIGIBLE_FOR_REVIEW and ELIGIBLE_FOR_REVIEW ->
APPROVED_FOR_LIVE steps both need ``paper_evidence``, judged afresh at each step on the
record as it stands then. Policy v2 (this module) replaced v1 before any version reached
ELIGIBLE_FOR_REVIEW; every verdict names its policy version. These are research
thresholds fixed before any paper result was seen, apart from the drawdown, which is the
strategy's own declared limit under the owner's platform ceiling.

**The window** is fixed: from the version's first entry into paper trading to now. It is
not reset by a hold's release or by an allocation change, so a loss is never forgotten.

A met verdict promotes nothing by itself: approval still needs the owner, re-authenticated,
and live trading still cannot start in this build (``LIVE_TRADING_SUPPORTED`` is false).
Spot and long only: futures and shorts need separate valuation, exposure, leverage, margin
and liquidation-risk work before any evidence about them can count.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.types import Interval, floor_to_interval
from app.monitoring.health import BASIS, FillRow, VersionHealth, trades
from app.monitoring.paper_nav import (
    AllocationSet,
    Candle5m,
    NavDrawdown,
    NavFill,
    NavInputError,
    Shortfall,
    ShortfallFill,
    nav_drawdown,
    shortfall,
)
from app.monitoring.service import version_health
from app.monitoring.store import MonitoringUnavailableError, active_policy
from app.risk import alerts
from app.strategies.spec import StrategySpec


@dataclass(frozen=True, slots=True)
class PaperEvidencePolicy:
    """Fixed per version: a change is a new version, and every verdict names its version."""

    version: str = "2"
    min_days: int = 56  # eight weeks: more than one month-end and a range of conditions
    min_closed_trades: int = 30
    max_shortfall_multiple: Decimal = Decimal("1.5")  # of the modelled per-side cost
    candle_lag: timedelta = timedelta(minutes=15)  # newest 5m candles may not be ingested


DEFAULT_PAPER_POLICY: Final = PaperEvidencePolicy()
SCOPE: Final = "spot, long only"
OUT_OF_SCOPE: Final = f"paper evidence v2 covers {SCOPE} strategies only"

Source = Literal["recorded", "reconstructed"]


@dataclass(frozen=True, slots=True)
class Promotion:
    """The backtest the version was promoted to paper trading on, and its cost model."""

    run_id: int | None
    source: Source | None  # recorded at the move (migration 0034), or reconstructed
    modelled_per_side_bps: Decimal | None  # half spread + slippage; fees excluded
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class Inputs:
    """What one verdict is judged on, gathered by ``paper_evidence_all``."""

    health: VersionHealth | None
    halting_alert: bool
    since: datetime | None  # first entry into paper trading
    closed_trades: int | None
    declared_pct: Decimal | None
    ceiling_pct: Decimal | None
    ceiling_problem: str | None
    drawdown: NavDrawdown | None
    shortfall: Shortfall | None
    promotion: Promotion
    scope_problem: str | None = None


@dataclass(frozen=True, slots=True)
class PaperVerdict:
    met: bool
    reasons: tuple[str, ...]  # why it is not met; empty when met
    policy_version: str
    since: datetime | None
    days: int | None
    closed_trades: int | None
    net: str | None  # quote currency, after fees, as a string to keep it exact
    held: bool
    halting_alert: bool
    declared_max_drawdown_pct: str | None
    platform_ceiling_pct: str | None
    drawdown: dict[str, Any] | None  # ``paper_nav.NavDrawdown``, JSON-ready
    shortfall: dict[str, Any] | None  # ``paper_nav.Shortfall`` with the limit applied
    promotion: dict[str, Any]
    scope: str = SCOPE
    basis: str = BASIS


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _plain(obj: Any) -> dict[str, Any]:
    return {k: _jsonable(v) for k, v in asdict(obj).items()}


def assess(
    inputs: Inputs, *, now: datetime, policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY
) -> PaperVerdict:
    """A pure judgement of one version's paper record. Every unmet condition is listed."""
    reasons: list[str] = []
    h, since = inputs.health, inputs.since
    days: int | None = None
    if h is None or since is None:
        reasons.append("the version never entered paper trading")
    else:
        days = (now - since) // timedelta(days=1)
        if days < policy.min_days:
            reasons.append(
                f"{days} days of paper trading since {since:%Y-%m-%d}; {policy.min_days} are needed"
            )
    closed = inputs.closed_trades
    if closed is not None and closed < policy.min_closed_trades:
        reasons.append(
            f"{closed} closed paper trades in the window; {policy.min_closed_trades} are needed"
        )
    if h is not None:
        if h.net is None:
            reasons.append("the paper result could not be valued (an open position has no mark)")
        elif h.net <= 0:
            reasons.append("the paper result is not positive after fees")

    declared, ceiling, dd = inputs.declared_pct, inputs.ceiling_pct, inputs.drawdown
    if declared is None:
        reasons.append(
            "the strategy declares no maximum drawdown; the owner sets one in a new version "
            "(spec v2 risk_limits.max_drawdown_pct)"
        )
    if ceiling is None:
        reasons.append(inputs.ceiling_problem or "no platform drawdown ceiling is configured")
    elif declared is not None and declared > ceiling:
        reasons.append(
            f"the declared maximum drawdown of {declared}% is above the platform ceiling of "
            f"{ceiling}%; it is refused, not clamped"
        )
    if dd is not None:
        if dd.max_drawdown_pct is None:
            reasons.append(f"the paper drawdown could not be measured: {dd.problem}")
        elif declared is not None and dd.max_drawdown_pct > declared:
            reasons.append(
                f"the paper drawdown of {dd.max_drawdown_pct}% (NAV, marked to 5m lows) is "
                f"above the declared maximum of {declared}%"
            )

    promo = inputs.promotion
    limit: Decimal | None = None
    if promo.modelled_per_side_bps is None:
        reasons.append(promo.problem or "the promotion backtest's cost model is unknown")
    else:
        limit = promo.modelled_per_side_bps * policy.max_shortfall_multiple
    sf = inputs.shortfall
    if sf is not None:
        if sf.weighted_adverse_bps is None:
            reasons.append(f"execution shortfall could not be measured: {sf.problem}")
        elif limit is not None and sf.weighted_adverse_bps > limit:
            reasons.append(
                f"execution shortfall averages {sf.weighted_adverse_bps} bps against reference "
                f"prices; at most {limit} bps ({policy.max_shortfall_multiple}x the modelled "
                f"{promo.modelled_per_side_bps} bps per side) is allowed"
            )
    if h is not None and h.held:
        reasons.append("monitoring holds the version")
    if inputs.halting_alert:
        reasons.append("an open alert halts trading; resolve it first")
    if inputs.scope_problem is not None:
        reasons.append(inputs.scope_problem)

    return PaperVerdict(
        met=not reasons,
        reasons=tuple(reasons),
        policy_version=policy.version,
        since=since,
        days=days,
        closed_trades=closed,
        net=None if h is None or h.net is None else str(h.net),
        held=h is not None and h.held,
        halting_alert=inputs.halting_alert,
        declared_max_drawdown_pct=None if declared is None else str(declared),
        platform_ceiling_pct=None if ceiling is None else str(ceiling),
        drawdown=None if dd is None else _plain(dd),
        shortfall=None if sf is None else _plain(sf) | {"limit_bps": _jsonable(limit)},
        promotion={
            "run_id": promo.run_id,
            "source": promo.source,
            "modelled_per_side_bps": _jsonable(promo.modelled_per_side_bps),
        },
    )


# --- Loading ---------------------------------------------------------------------------

_ENTERED = """
    SELECT DISTINCT ON (version_id) version_id, created_at FROM strategy_transitions
    WHERE to_state = 'paper_trading' AND version_id = ANY(:ids)
    ORDER BY version_id, id
"""
_RECORDED = """
    SELECT DISTINCT ON (p.version_id) p.version_id, r.id, r.costs
    FROM promotion_evidence p JOIN backtest_runs r ON r.id = p.backtest_run_id
    WHERE p.version_id = ANY(:ids) ORDER BY p.version_id, p.id
"""
# Promotions before migration 0034: the highest-id successful run finished by the move.
_RECONSTRUCTED = """
    SELECT id, costs FROM backtest_runs
    WHERE version_id = :v AND status = 'succeeded' AND finished_at <= :t
    ORDER BY id DESC LIMIT 1
"""
_ALLOCATIONS = """
    SELECT version_id, amount, created_at FROM strategy_allocations
    WHERE version_id = ANY(:ids) ORDER BY id
"""
_FILLS = """
    SELECT o.version_id, o.instrument, o.side, o.order_type, o.stop_price, o.limit_price,
           f.quantity, f.price, f.fee, f.filled_at
    FROM fills f JOIN orders o ON o.id = f.order_id
    WHERE o.version_id = ANY(:ids) ORDER BY f.id
"""
_SPECS = "SELECT id, spec FROM strategy_versions WHERE id = ANY(:ids)"


def _per_side(costs: dict[str, Any]) -> Decimal:
    return Decimal(str(costs["half_spread_bps"])) + Decimal(str(costs["slippage_bps"]))


async def _promotion(
    conn: AsyncConnection, version_id: int, since: datetime | None, recorded: dict[int, Any]
) -> Promotion:
    row = recorded.get(version_id)
    if row is not None:
        return Promotion(row.id, "recorded", _per_side(row.costs))
    if since is None:
        return Promotion(None, None, None, "the version never entered paper trading")
    old = (await conn.execute(text(_RECONSTRUCTED), {"v": version_id, "t": since})).one_or_none()
    if old is None:
        return Promotion(
            None, None, None, "no successful backtest had finished when it entered paper trading"
        )
    return Promotion(old.id, "reconstructed", _per_side(old.costs))


async def _ceiling(conn: AsyncConnection) -> tuple[Decimal | None, str | None]:
    try:
        stored = await active_policy(conn, "paper")
    except MonitoringUnavailableError as exc:
        return None, f"no platform drawdown ceiling: {exc.detail}"
    p = stored.policy
    if p is None or p.max_strategy_drawdown_pct is None:
        contract = "unknown" if p is None else p.contract_version
        return None, (
            f"the active monitoring policy (contract {contract}) has no platform drawdown "
            "ceiling; the owner publishes a contract 3 policy to set one"
        )
    return p.max_strategy_drawdown_pct, None


async def _candles(
    conn: AsyncConnection, instruments: set[str], start: datetime, end: datetime
) -> tuple[list[Candle5m], str | None]:
    """Coinbase 5m candles (the market data provider), not the paper venue's own prices."""
    out: list[Candle5m] = []
    for symbol in sorted(instruments):
        iid = await repo.get_instrument_id(conn, provider=PROVIDER, symbol=symbol)
        if iid is None:
            return [], f"no market data instrument for {symbol}"
        rows = await repo.get_candles(conn, iid, Interval.M5, start, end)
        out += [Candle5m(symbol, c.open_time, c.open, c.low, c.close) for c in rows]
    return out, None


def _reference(f: Any, opens: dict[tuple[str, datetime], Decimal]) -> ShortfallFill:
    """Reference prices independent of the fill model: a market order against the open of
    the 5m candle it filled in, a stop against its stop price, a take-profit limit against
    its limit price."""
    match f.order_type:
        case "stop":
            ref = f.stop_price
        case "limit":
            ref = f.limit_price
        case _:
            ref = opens.get((f.instrument, floor_to_interval(f.filled_at, Interval.M5)))
    return ShortfallFill(f.filled_at, f.side, f.order_type, f.quantity, f.price, ref)


async def _measure(
    conn: AsyncConnection,
    rows: list[Any],
    allocations: list[AllocationSet],
    since: datetime,
    end: datetime,
    modelled: Decimal | None,
    policy: PaperEvidencePolicy,
) -> tuple[NavDrawdown, Shortfall, bool]:
    """The NAV drawdown and the shortfall over the window, and whether the fills fell
    outside the spot, long-only scope."""
    start = floor_to_interval(since, Interval.M5)
    candles, missing = await _candles(conn, {f.instrument for f in rows}, start, end)
    out_of_scope = False
    if missing is not None:
        dd = NavDrawdown(None, missing, None, None, None, None, None, 0)
    else:
        try:
            dd = nav_drawdown(
                allocations=allocations,
                fills=[
                    NavFill(f.filled_at, f.instrument, f.side, f.quantity, f.price, f.fee)
                    for f in rows
                ],
                candles=candles,
                start=since,
                end=end,
                lag=policy.candle_lag,
            )
        except NavInputError as exc:
            dd = NavDrawdown(None, str(exc), None, None, None, None, None, 0)
            out_of_scope = True
    opens = {(c.instrument, c.open_time): c.open for c in candles}
    return dd, shortfall([_reference(f, opens) for f in rows], modelled), out_of_scope


async def paper_evidence_all(
    conn: AsyncConnection,
    version_ids: list[int],
    *,
    now: datetime,
    policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY,
) -> dict[int, PaperVerdict]:
    """Verdicts for several versions, in the caller's transaction."""
    if not version_ids:
        return {}
    by_id = {h.version_id: h for h in await version_health(conn, now=now)}
    halting = await alerts.first_halting(conn) is not None
    ceiling, ceiling_problem = await _ceiling(conn)
    ids = {"ids": version_ids}
    entered = {r.version_id: r.created_at for r in await conn.execute(text(_ENTERED), ids)}
    recorded = {r.version_id: r for r in await conn.execute(text(_RECORDED), ids)}
    allocations: dict[int, list[AllocationSet]] = {v: [] for v in version_ids}
    for r in await conn.execute(text(_ALLOCATIONS), ids):
        allocations[r.version_id].append(AllocationSet(r.created_at, r.amount))
    fills: dict[int, list[Any]] = {v: [] for v in version_ids}
    for r in await conn.execute(text(_FILLS), ids):
        fills[r.version_id].append(r)
    specs = {
        r.id: StrategySpec.model_validate(r.spec) for r in await conn.execute(text(_SPECS), ids)
    }
    end = floor_to_interval(now, Interval.M5)
    out: dict[int, PaperVerdict] = {}
    for v in version_ids:
        since, spec = entered.get(v), specs.get(v)
        promo = await _promotion(conn, v, since, recorded)
        scope = None
        if spec is not None and (spec.market.market_type != "spot" or spec.side != "long"):
            scope = OUT_OF_SCOPE
        closed: int | None = None
        dd: NavDrawdown | None = None
        sf: Shortfall | None = None
        if since is not None:
            # Every fill in the window counts, those of open trades included.
            rows = [f for f in fills[v] if f.filled_at >= since]
            as_rows = [
                FillRow(f.instrument, f.side, f.quantity, f.price, f.fee, f.filled_at) for f in rows
            ]
            try:
                closed = len(trades(as_rows))
            except ValueError:  # a sale beyond the holding: reported as out of scope below
                closed = 0
            dd, sf, short = await _measure(
                conn, rows, allocations[v], since, end, promo.modelled_per_side_bps, policy
            )
            if short:
                scope = OUT_OF_SCOPE
        out[v] = assess(
            Inputs(
                health=by_id.get(v),
                halting_alert=halting,
                since=since,
                closed_trades=closed,
                declared_pct=None if spec is None else spec.max_drawdown_pct,
                ceiling_pct=ceiling,
                ceiling_problem=ceiling_problem,
                drawdown=dd,
                shortfall=sf,
                promotion=promo,
                scope_problem=scope,
            ),
            now=now,
            policy=policy,
        )
    return out


async def paper_evidence(
    conn: AsyncConnection,
    version_id: int,
    *,
    now: datetime,
    policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY,
) -> PaperVerdict:
    return (await paper_evidence_all(conn, [version_id], now=now, policy=policy))[version_id]


def as_dict(verdict: PaperVerdict) -> dict[str, Any]:
    """JSON-ready: an error detail is not passed through FastAPI's encoder."""
    out = asdict(verdict)
    out["reasons"] = list(verdict.reasons)
    out["since"] = None if verdict.since is None else verdict.since.isoformat()
    return out
