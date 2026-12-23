"""Paper evidence: whether a version's forward paper trading counts as evidence for review
and for approval (ADR 0011 §9 and §9a).

The lifecycle's PAPER_TRADING -> ELIGIBLE_FOR_REVIEW and ELIGIBLE_FOR_REVIEW ->
APPROVED_FOR_LIVE steps both need ``paper_evidence``, judged afresh at each step on the
record as it stands then, under the current policy: a verdict is never stored and reused,
so a version judged under an earlier policy is judged again under this one, with no
grandfathering. Policy v3 (this module) replaced v2 before any version reached
ELIGIBLE_FOR_REVIEW; every verdict names its policy version. These are research
thresholds fixed before any paper result was seen, apart from the drawdown, which is the
strategy's own declared limit under the owner's platform ceiling.

**Criteria** each have a status: met, not met, or unmeasured. The verdict is met only when
every criterion is met, so a criterion that cannot be measured never qualifies a version.
Execution shortfall cannot be measured in paper (no independent bid/ask or order-book
reference exists) and is always unmeasured: no version meets this policy until it can be
measured (ADR 0011 §9b). The paper simulator's costs against candle references are
reported, and judged, as modelled costs, never as observed slippage.

**Valuation.** A net result that depends on open positions counts only when those positions
are valued from marks no older than ``max_valuation_age``; otherwise it is unmeasured.

**The window** is fixed: from the version's first entry into paper trading to now. It is
not reset by a hold's release or by an allocation change, so a loss is never forgotten.

A met verdict promotes nothing by itself: approval still needs the owner, re-authenticated,
and live trading still cannot start in this build (``LIVE_TRADING_SUPPORTED`` is false).
Spot and long only: futures and shorts need separate valuation, exposure, leverage, margin
and liquidation-risk work before any evidence about them can count.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core import accounts
from app.market_data import repository as repo
from app.market_data.ingest import PROVIDER
from app.market_data.types import Interval, floor_to_interval
from app.monitoring.health import (
    BASIS,
    MAX_VALUATION_AGE,
    VALUATION_SOURCE,
    FillRow,
    VersionHealth,
    trades,
    valuation_status,
)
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
from app.risk import alerts, holds
from app.strategies.spec import StrategySpec


@dataclass(frozen=True, slots=True)
class PaperEvidencePolicy:
    """Fixed per version: a change is a new version, and every verdict names its version.

    v3 keeps every v2 threshold and adds two things. Each criterion now has a status:
    met, not met or unmeasured, and only met counts. Open positions must also be valued
    from marks no older than ``max_valuation_age``. Execution shortfall is unmeasured in
    paper and so never met (ADR 0011 §9b)."""

    version: str = "3"
    min_days: int = 56  # eight weeks: more than one month-end and a range of conditions
    min_closed_trades: int = 30
    max_shortfall_multiple: Decimal = Decimal("1.5")  # of the backtest's per-side cost
    candle_lag: timedelta = timedelta(minutes=15)  # newest 5m candles may not be ingested
    max_valuation_age: timedelta = MAX_VALUATION_AGE


DEFAULT_PAPER_POLICY: Final = PaperEvidencePolicy()
SCOPE: Final = "spot, long only"
OUT_OF_SCOPE: Final = f"paper evidence v3 covers {SCOPE} strategies only"
MARKET_DATA: Final = (
    "Coinbase 5-minute candles: the paper venue fills against them and the account is marked "
    "to them. They are not proof of executable prices or liquidity on any other venue"
)
DRAWDOWN_METHOD: Final = (
    "allocated-capital NAV drawdown: unitised NAV of the version's own allocation (allocation "
    "changes buy or redeem units at the NAV of the moment, so they never move it), valued at "
    "5-minute closes for peaks and lows for troughs, largest fall from a running peak, as a "
    "percentage of that peak"
)
MODELLED_COSTS: Final = (
    "modelled: the paper simulator's fills compared with Coinbase 5-minute candle reference "
    "prices. It measures the fill model's own cost assumptions, not observed execution"
)
SHORTFALL_UNMEASURED: Final = (
    "execution shortfall cannot be observed in paper: fills are simulated from candles, and "
    "no independent bid/ask or order-book price is recorded at decision or submission. It "
    "needs real fills against prices captured when the order was sent"
)
NOT_LIVE_READY: Final = (
    "met paper evidence allows owner review and approval only. It does not establish live "
    "readiness: live trading needs M9 (venue, keys, live gate) and is impossible in this build"
)

Source = Literal["recorded", "reconstructed"]
Status = Literal["met", "not_met", "unmeasured"]


@dataclass(frozen=True, slots=True)
class Criterion:
    """One mandatory criterion. Only ``met`` counts towards the verdict: an unmeasured
    criterion never qualifies a version, whatever the others say."""

    name: str
    status: Status
    detail: str


@dataclass(frozen=True, slots=True)
class Promotion:
    """The backtest the version was promoted to paper trading on, and its cost model."""

    run_id: int | None
    source: Source | None  # recorded at the move (migration 0034), or reconstructed
    modelled_per_side_bps: Decimal | None  # half spread + slippage; fees excluded
    problem: str | None = None


@dataclass(frozen=True, slots=True)
class ObservedShortfall:
    """Execution measured against an independent reference: real fills against prices
    captured when each order was sent (decision or submission time). Nothing in paper
    trading can produce one; the loader never does. It exists so that the criterion is
    defined now and can be measured once real fills exist (M9, ADR 0011 §9b)."""

    fills: int
    weighted_adverse_bps: Decimal
    reference: str  # where the reference prices came from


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
    observed: ObservedShortfall | None = None  # always None in paper
    hold: str | None = None  # who placed the hold and why; wording only


@dataclass(frozen=True, slots=True)
class PaperVerdict:
    met: bool
    reasons: tuple[str, ...]  # the detail of every criterion not met; empty when met
    policy_version: str
    since: datetime | None
    days: int | None
    closed_trades: int | None
    net: str | None  # quote currency, after fees; None unless valued from current marks
    held: bool
    halting_alert: bool
    declared_max_drawdown_pct: str | None
    platform_ceiling_pct: str | None
    drawdown: dict[str, Any] | None  # ``paper_nav.NavDrawdown``, JSON-ready, with its method
    modelled_costs: dict[str, Any] | None  # ``paper_nav.Shortfall``: modelled, not observed
    promotion: dict[str, Any]
    criteria: tuple[dict[str, str], ...] = ()
    valuation: dict[str, Any] | None = None
    market_data: str = MARKET_DATA
    live_readiness: str = NOT_LIVE_READY
    scope: str = SCOPE
    basis: str = BASIS
    account_id: str | None = None
    accounting_model: str | None = None
    entries_paused: str | None = None  # the label of a paused account (A17-c b)
    venue_profile: str | None = None
    profile_version: int | None = None  # of the fills in the window; else the current one
    profile_note: str | None = None  # what the profile's results are not evidence of


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    return value


def _plain(obj: Any) -> dict[str, Any]:
    return {k: _jsonable(v) for k, v in asdict(obj).items()}


def _valuation(h: VersionHealth, now: datetime, policy: PaperEvidencePolicy) -> dict[str, Any]:
    status = valuation_status(h.open_instruments, h.net, h.valued_at, now, policy.max_valuation_age)
    return {
        "status": status,
        "valued_at": _jsonable(h.valued_at),
        "age_seconds": None
        if h.valued_at is None or not h.open_instruments
        else int((now - h.valued_at).total_seconds()),
        "max_age_seconds": _jsonable(policy.max_valuation_age),
        "open_instruments": list(h.open_instruments),
        "source": VALUATION_SOURCE,
    }


def assess(
    inputs: Inputs, *, now: datetime, policy: PaperEvidencePolicy = DEFAULT_PAPER_POLICY
) -> PaperVerdict:
    """A pure judgement of one version's paper record. Every criterion is listed with its
    status, and the verdict is met only when every one of them is met."""
    out: list[Criterion] = []

    def add(name: str, status: Status, detail: str) -> None:
        out.append(Criterion(name, status, detail))

    h, since = inputs.health, inputs.since
    days: int | None = None
    if h is None or since is None:
        add("window_days", "unmeasured", "the version never entered paper trading")
    else:
        days = (now - since) // timedelta(days=1)
        add(
            "window_days",
            "met" if days >= policy.min_days else "not_met",
            f"{days} days of paper trading since {since:%Y-%m-%d}; {policy.min_days} are needed",
        )
    closed = inputs.closed_trades
    if closed is None:
        add("closed_trades", "unmeasured", "no paper window to count trades in")
    else:
        add(
            "closed_trades",
            "met" if closed >= policy.min_closed_trades else "not_met",
            f"{closed} closed paper trades in the window; {policy.min_closed_trades} are needed",
        )

    valuation: dict[str, Any] | None = None
    net: Decimal | None = None
    if h is None:
        add("net_after_fees", "unmeasured", "the version is not monitored in paper trading")
    else:
        valuation = _valuation(h, now, policy)
        status = valuation["status"]
        if status == "unavailable":
            add(
                "net_after_fees",
                "unmeasured",
                "an open position has no mark, so the paper result cannot be valued",
            )
        elif status == "stale":
            add(
                "net_after_fees",
                "unmeasured",
                f"the marks valuing open positions are {valuation['age_seconds']}s old, older "
                f"than the {valuation['max_age_seconds']}s allowed; an old valuation is not "
                "used as current",
            )
        elif h.net is None:
            add("net_after_fees", "unmeasured", "the paper result could not be valued")
        else:
            net = h.net
            add(
                "net_after_fees",
                "met" if net > 0 else "not_met",
                f"net paper result after fees is {net} (must be positive)",
            )

    declared, ceiling, dd = inputs.declared_pct, inputs.ceiling_pct, inputs.drawdown
    if declared is None:
        add(
            "declared_drawdown_limit",
            "not_met",
            "the strategy declares no maximum drawdown; the owner sets one in a new version "
            "(spec v2 risk_limits.max_drawdown_pct)",
        )
    else:
        add("declared_drawdown_limit", "met", f"the strategy declares {declared}%")
    if ceiling is None:
        add(
            "platform_ceiling",
            "unmeasured",
            inputs.ceiling_problem or "no platform drawdown ceiling is configured",
        )
    elif declared is not None and declared > ceiling:
        add(
            "platform_ceiling",
            "not_met",
            f"the declared maximum drawdown of {declared}% is above the platform ceiling of "
            f"{ceiling}%; it is refused, not clamped",
        )
    else:
        add("platform_ceiling", "met", f"the platform ceiling is {ceiling}%")
    if dd is None or dd.max_drawdown_pct is None:
        problem = "no paper window" if dd is None else dd.problem
        add("drawdown", "unmeasured", f"the paper NAV drawdown could not be measured: {problem}")
    elif declared is None:
        add("drawdown", "not_met", f"{dd.max_drawdown_pct}% with no declared limit to meet")
    else:
        add(
            "drawdown",
            "met" if dd.max_drawdown_pct <= declared else "not_met",
            f"allocated-capital NAV drawdown of {dd.max_drawdown_pct}% (marked to 5m lows); "
            f"the declared maximum is {declared}%",
        )

    promo = inputs.promotion
    limit: Decimal | None = None
    if promo.modelled_per_side_bps is None:
        add(
            "promotion_backtest",
            "unmeasured",
            promo.problem or "the promotion backtest's cost model is unknown",
        )
    else:
        limit = promo.modelled_per_side_bps * policy.max_shortfall_multiple
        add(
            "promotion_backtest",
            "met",
            f"backtest run {promo.run_id} ({promo.source}), {promo.modelled_per_side_bps} bps "
            "per side",
        )
    sf = inputs.shortfall
    if sf is None or sf.weighted_adverse_bps is None:
        problem = "no paper window" if sf is None else sf.problem
        add(
            "paper_cost_model",
            "unmeasured",
            f"modelled paper costs could not be measured: {problem}",
        )
    elif limit is None:
        add("paper_cost_model", "unmeasured", "no promotion cost model to compare with")
    else:
        add(
            "paper_cost_model",
            "met" if sf.weighted_adverse_bps <= limit else "not_met",
            f"modelled paper fills average {sf.weighted_adverse_bps} bps from candle reference "
            f"prices; at most {limit} bps ({policy.max_shortfall_multiple}x the backtest's "
            f"{promo.modelled_per_side_bps} bps per side). Modelled, not observed",
        )
    seen = inputs.observed
    if seen is None or seen.fills == 0:
        add("execution_shortfall", "unmeasured", SHORTFALL_UNMEASURED)
    elif limit is None:
        add("execution_shortfall", "unmeasured", "no promotion cost model to compare with")
    else:
        add(
            "execution_shortfall",
            "met" if seen.weighted_adverse_bps <= limit else "not_met",
            f"observed: {seen.fills} fills average {seen.weighted_adverse_bps} bps adverse to "
            f"{seen.reference}; at most {limit} bps is allowed",
        )

    add(
        "monitoring_hold",
        "not_met" if h is not None and h.held else "met",
        inputs.hold or "the version is held" if h is not None and h.held else "no monitoring hold",
    )
    add(
        "halting_alert",
        "not_met" if inputs.halting_alert else "met",
        "an open alert halts trading; resolve it first"
        if inputs.halting_alert
        else "no open halting alert",
    )
    add(
        "scope",
        "met" if inputs.scope_problem is None else "not_met",
        inputs.scope_problem or SCOPE,
    )

    reasons = tuple(c.detail for c in out if c.status != "met")
    return PaperVerdict(
        met=all(c.status == "met" for c in out),
        reasons=reasons,
        policy_version=policy.version,
        since=since,
        days=days,
        closed_trades=closed,
        net=None if net is None else str(net),
        held=h is not None and h.held,
        halting_alert=inputs.halting_alert,
        declared_max_drawdown_pct=None if declared is None else str(declared),
        platform_ceiling_pct=None if ceiling is None else str(ceiling),
        drawdown=None if dd is None else _plain(dd) | {"method": DRAWDOWN_METHOD},
        modelled_costs=None
        if sf is None
        else _plain(sf) | {"limit_bps": _jsonable(limit), "kind": MODELLED_COSTS},
        promotion={
            "run_id": promo.run_id,
            "source": promo.source,
            "modelled_per_side_bps": _jsonable(promo.modelled_per_side_bps),
        },
        criteria=tuple({"name": c.name, "status": c.status, "detail": c.detail} for c in out),
        valuation=valuation,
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
           f.quantity, f.price, f.fee, f.filled_at, f.account_id, f.venue_profile,
           f.profile_version
    FROM fills f JOIN orders o ON o.id = f.order_id
    WHERE o.version_id = ANY(:ids) ORDER BY f.id
"""
_SPECS = "SELECT id, spec FROM strategy_versions WHERE id = ANY(:ids)"
_ACCOUNTS = """
    SELECT v.id, a.account_id, a.accounting_model, v.venue_profile,
           paper_profile_version(v.venue_profile) AS profile_version
    FROM strategy_versions v JOIN paper_accounts a USING (account_id) WHERE v.id = ANY(:ids)
"""


def _hold_text(hold: holds.HoldEvent) -> str:
    """Who placed the hold and why. The hold counts the same whoever placed it."""
    who = (
        f"the monitor ({hold.condition})" if hold.source == "monitor" else f"the owner ({hold.by})"
    )
    return f"held by {who} since {hold.created_at:%Y-%m-%d}: {hold.reason}"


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


def _made_under(bound: Any, rows: list[Any]) -> accounts.Label:
    """What the version's fills were all made under: its own account and profile, and one
    version of that profile. Anything else is refused, never combined."""
    own = accounts.Label(bound.account_id, bound.venue_profile, bound.profile_version)
    made = accounts.only(
        accounts.Label(f.account_id, f.venue_profile, f.profile_version) for f in rows
    )
    if made is None:
        return own
    if (made.account_id, made.venue_profile) != (own.account_id, own.venue_profile):
        raise accounts.MixedRecordsError(f"not combined: {made}; the version is of {own}")
    return made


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
    by_id = {
        h.version_id: h
        for h in await version_health(conn, now=now, max_valuation_age=policy.max_valuation_age)
    }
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
    held = {h.version_id: _hold_text(h) for h in await holds.active_holds(conn)}
    bound = {r.id: r for r in await conn.execute(text(_ACCOUNTS), ids)}
    paused = await accounts.paused_since(conn)
    end = floor_to_interval(now, Interval.M5)
    out: dict[int, PaperVerdict] = {}
    for v in version_ids:
        since, spec, account = entered.get(v), specs.get(v), bound.get(v)
        promo = await _promotion(conn, v, since, recorded)
        scope = None
        if spec is not None and (spec.market.market_type != "spot" or spec.side != "long"):
            scope = OUT_OF_SCOPE
        closed: int | None = None
        dd: NavDrawdown | None = None
        sf: Shortfall | None = None
        made: accounts.Label | None = None
        mixed = False
        if account is not None:
            try:
                made = _made_under(account, fills[v])
            except accounts.MixedRecordsError as exc:
                scope, mixed = f"the version's paper record is not one result: {exc}", True
        if since is not None and not mixed:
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
        verdict = assess(
            Inputs(
                # Its figures would be the refused combination too.
                health=None if mixed else by_id.get(v),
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
                hold=held.get(v),
            ),
            now=now,
            policy=policy,
        )
        if account is not None:
            verdict = replace(
                verdict,
                account_id=account.account_id,
                accounting_model=account.accounting_model,
                entries_paused=accounts.pause_label(paused.get(account.account_id)),
                venue_profile=account.venue_profile,
                profile_version=None if made is None else made.profile_version,
                profile_note=accounts.profile_note(account.venue_profile),
            )
        out[v] = verdict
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
    out["criteria"] = [dict(c) for c in verdict.criteria]
    out["since"] = None if verdict.since is None else verdict.since.isoformat()
    return out


def audit_summary(verdict: PaperVerdict) -> dict[str, Any]:
    """What a lifecycle move records of the verdict it was judged on: the policy version,
    the outcome and every criterion's status, so each decision names the policy it used, and
    the account and venue profile the record is of."""
    return {
        "account_id": verdict.account_id,
        "accounting_model": verdict.accounting_model,
        "venue_profile": verdict.venue_profile,
        "profile_version": verdict.profile_version,
        "policy_version": verdict.policy_version,
        "met": verdict.met,
        "criteria": {c["name"]: c["status"] for c in verdict.criteria},
    }
