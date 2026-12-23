"""Strategy version health (ADR 0011 §4): what the monitor measures, as pure functions.

Inputs are plain rows: one version's paper fills, its decisions and the newest marks. Every
figure is simulated paper trading and carries that basis. Nothing here reads a database,
so the same inputs always give the same health and the same breaches.

- **Trades** are round trips per instrument: a trade opens when the version's quantity
  in an instrument leaves zero and closes when it returns to zero. Its net result is what
  the sales brought in, less what the buys cost, less every fee on both sides.
- **Net PnL** is realised PnL (average cost) less fees, plus unrealised PnL at the marks.
  An open quantity without a mark leaves it unmeasured (None), never guessed.
- **Drawdown** is the version's net PnL below its own peak. The peak is taken over the
  net after each fill, with open positions valued at the newest price known then (the
  last fill in that instrument), and the net now; price swings between fills are not
  seen.
- **Data no-trades** are the newest decisions in a row that were no-trades for want of
  usable data (stale, invalid or too short).
- **Decision gap** counts closed bars of the version's timeframe since its newest
  decision, or since it entered its state if it has none.

**After a release.** When the owner releases a hold, the conditions are measured afresh
from the release (``since``), so a breach the owner has looked at does not hold the version
again a minute later: the losing streak counts trades closed since, the data streak
decisions on bars that closed since, the gap bars since, and the drawdown is measured from
the version's net PnL at the release, valued at the account's marks then. Without those
marks it is unmeasured. Lifetime figures (trades, wins, losses, realised PnL, fees, net)
always cover every fill.

**Drift** (``app.monitoring.drift``) sets the trades since the version entered paper
trading, or since the newest release, against the walk-forward expectation it was promoted
on. Drift breaches are evaluated with the others.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

from app.market_data.types import Interval, floor_to_interval
from app.monitoring.drift import Baseline, Drift, PaperTrade, crossing, drift_breaches, measure
from app.monitoring.policy import Condition, MonitoringPolicy

BASIS: Final = "simulated (paper)"
VALUATION_SOURCE: Final = "Coinbase 5-minute candle closes, through the paper account's marks"
MAX_VALUATION_AGE: Final = timedelta(minutes=20)  # 15 min of ingestion lag plus one bar
"""How old the marks valuing an open position may be before its unrealised P&L is shown
as stale rather than current. Paper evidence policy v3 versions its own copy."""

PERSISTENT_STALENESS: Final = timedelta(minutes=60)
"""How long open positions may go without a current valuation before the monitor holds
their version and raises a halting alert (ADR 0011 §5a). Counted from the time of the marks
in use; longer than ``MAX_VALUATION_AGE`` so that a short ingestion delay only labels the
figures stale."""
PRICE_CONDITIONS: Final[tuple[Condition, ...]] = ("version_drawdown",)
"""The monitoring conditions measured from current prices. Every other condition is
measured from closed trades and decisions, which need none."""

PNL_DRAWDOWN_METHOD: Final = (
    "P&L drawdown: net paper P&L after fees below its running peak, in the quote currency, "
    "measured since the owner's newest release of a hold or else since the first fill. "
    "Not a percentage of allocated capital; see paper evidence for that"
)

Valuation = Literal["not_needed", "fresh", "stale", "unavailable"]


def valuation_status(
    open_instruments: Sequence[str],
    net: Decimal | None,
    valued_at: datetime | None,
    now: datetime,
    max_age: timedelta,
) -> Valuation:
    """Whether open positions are valued from current marks. ``not_needed`` when nothing is
    held; ``unavailable`` when a held instrument has no mark; ``stale`` when the marks are
    older than ``max_age`` at ``now``. Only ``fresh`` and ``not_needed`` make a net current."""
    if not open_instruments:
        return "not_needed"
    if net is None or valued_at is None:
        return "unavailable"
    if now - valued_at > max_age:
        return "stale"
    return "fresh"


DATA_REASONS: Final = frozenset({"stale_data", "invalid_data", "insufficient_history"})
ZERO: Final = Decimal(0)


class HealthInputError(ValueError):
    """The fills do not add up (a sale of more than was bought). Never expected: the
    paper account refuses such a fill first."""


@dataclass(frozen=True)
class FillRow:
    instrument: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    price: Decimal
    fee: Decimal
    filled_at: datetime
    # The order's half spread plus slippage, by which this fill's price was crossed; zero
    # for a limit fill.
    crossing_bps: Decimal = Decimal(0)


@dataclass(frozen=True)
class DecisionRow:
    kind: Literal["trade_intent", "no_trade"]
    reason: str | None
    bar_open_time: datetime


@dataclass(frozen=True)
class Trade:
    instrument: str
    opened_at: datetime
    closed_at: datetime
    net: Decimal
    entry_cost: Decimal = Decimal(0)  # what the buys paid, fees included
    costs: Decimal = Decimal(0)  # fees plus spread and slippage, both sides


@dataclass(frozen=True)
class VersionHealth:
    version_id: int
    strategy_id: int
    version_number: int
    state: str
    timeframe: str
    held: bool
    closed_trades: int
    wins: int
    losses: int
    consecutive_losses: int
    realised: Decimal
    fees: Decimal
    unrealised: Decimal | None
    net: Decimal | None
    peak_net: Decimal | None  # None: the net at the release could not be valued
    drawdown: Decimal | None
    open_instruments: tuple[str, ...]
    decisions: int
    last_decided_bar: datetime | None
    decision_gap_bars: int
    consecutive_data_no_trades: int
    measured_since: datetime | None  # the owner's newest release, or None
    as_of: datetime
    drift: Drift | None = None
    basis: str = BASIS
    valued_at: datetime | None = None  # the account marks' as_of; None without marks
    valuation: Valuation = "not_needed"
    valuation_source: str = VALUATION_SOURCE
    # The version's own, filled in by ``version_health``.
    account_id: str | None = None
    accounting_model: str | None = None
    venue_profile: str | None = None


@dataclass(frozen=True)
class Breach:
    condition: Condition
    measured: str
    threshold: str
    detail: str


def trades(fills: Sequence[FillRow]) -> list[Trade]:
    """Closed round trips, in the order they closed. ``fills`` are in fill order."""
    open_qty: dict[str, Decimal] = {}
    flow: dict[str, Decimal] = {}
    opened: dict[str, datetime] = {}
    entry: dict[str, Decimal] = {}
    costs: dict[str, Decimal] = {}
    closed: list[Trade] = []
    for f in fills:
        held = open_qty.get(f.instrument, ZERO)
        if f.side == "buy" and held == 0:
            opened[f.instrument] = f.filled_at
            flow[f.instrument] = entry[f.instrument] = costs[f.instrument] = ZERO
        if f.side == "sell" and f.quantity > held:
            raise HealthInputError(f"a sale of {f.quantity} {f.instrument} exceeds {held}")
        costs[f.instrument] += f.fee + crossing(f.side, f.quantity, f.price, f.crossing_bps)
        if f.side == "buy":
            open_qty[f.instrument] = held + f.quantity
            flow[f.instrument] -= f.quantity * f.price + f.fee
            entry[f.instrument] += f.quantity * f.price + f.fee
        else:
            open_qty[f.instrument] = held - f.quantity
            flow[f.instrument] += f.quantity * f.price - f.fee
            if open_qty[f.instrument] == 0:
                closed.append(
                    Trade(
                        f.instrument,
                        opened[f.instrument],
                        f.filled_at,
                        flow[f.instrument],
                        entry[f.instrument],
                        costs[f.instrument],
                    )
                )
    return closed


@dataclass(frozen=True)
class _Pnl:
    realised: Decimal
    fees: Decimal
    unrealised: Decimal | None
    peak_net: Decimal | None  # None: the net at ``since`` could not be valued
    open_instruments: tuple[str, ...]


def _unrealised(
    qty: Mapping[str, Decimal], cost: Mapping[str, Decimal], marks: Mapping[str, Decimal]
) -> Decimal | None:
    held = [i for i, q in qty.items() if q > 0]
    if not all(i in marks for i in held):
        return None
    return sum((qty[i] * marks[i] - cost[i] for i in held), ZERO)


def _baseline(
    qty: Mapping[str, Decimal],
    cost: Mapping[str, Decimal],
    realised_less_fees: Decimal,
    marks: Mapping[str, Decimal] | None,
) -> Decimal | None:
    """The net PnL at the release: realised less fees, plus open positions at the marks
    then. None when an open position has no mark."""
    unrealised = _unrealised(qty, cost, marks or {})
    return None if unrealised is None else realised_less_fees + unrealised


def _pnl(
    fills: Sequence[FillRow],
    marks: Mapping[str, Decimal],
    since: datetime | None = None,
    since_marks: Mapping[str, Decimal] | None = None,
) -> _Pnl:
    qty: dict[str, Decimal] = {}
    cost: dict[str, Decimal] = {}
    # The newest known price per instrument: the account's marks at the release, then each
    # fill's own price. Every open instrument has one, since it was bought at some price.
    last: dict[str, Decimal] = {}
    realised = fees = ZERO

    def value() -> Decimal:
        open_value = sum((qty[i] * last[i] - cost[i] for i in qty if qty[i] > 0), ZERO)
        return realised - fees + open_value

    # The peak starts at zero, or after a release at the net PnL valued at the release.
    peak: Decimal | None = ZERO
    started = since is None
    for f in fills:
        if not started and since is not None and f.filled_at >= since:
            peak, started = _baseline(qty, cost, realised - fees, since_marks), True
            last.update(since_marks or {})
        fees += f.fee
        q, c = qty.get(f.instrument, ZERO), cost.get(f.instrument, ZERO)
        if f.side == "buy":
            qty[f.instrument], cost[f.instrument] = q + f.quantity, c + f.quantity * f.price
        else:
            if f.quantity > q:
                raise HealthInputError(f"a sale of {f.quantity} {f.instrument} exceeds {q}")
            average = c / q
            realised += f.quantity * (f.price - average)
            qty[f.instrument], cost[f.instrument] = q - f.quantity, c - f.quantity * average
        last[f.instrument] = f.price
        if started and peak is not None:
            peak = max(peak, value())
    if not started:  # every fill came before the release
        peak = _baseline(qty, cost, realised - fees, since_marks)
    open_now = tuple(sorted(i for i, q in qty.items() if q > 0))
    return _Pnl(realised, fees, _unrealised(qty, cost, marks), peak, open_now)


def _streak(items: Sequence[bool]) -> int:
    """How many of the last ``items`` in a row are true."""
    count = 0
    for item in reversed(items):
        if not item:
            break
        count += 1
    return count


def summarise(
    *,
    version_id: int,
    strategy_id: int,
    version_number: int,
    state: str,
    timeframe: str,
    held: bool,
    fills: Sequence[FillRow],
    decisions: Sequence[DecisionRow],
    marks: Mapping[str, Decimal],
    active_since: datetime,
    now: datetime,
    decision_count: int | None = None,
    since: datetime | None = None,
    since_marks: Mapping[str, Decimal] | None = None,
    paper_since: datetime | None = None,
    baseline: Baseline | None = None,
    no_baseline: str | None = None,
) -> VersionHealth:
    """One version's health at ``now``. ``fills`` in fill order; ``decisions`` in any order,
    possibly only the newest of them, with ``decision_count`` then giving how many exist.
    ``since`` is the owner's newest release of a hold, and ``since_marks`` the account's
    marks at that time. ``paper_since`` is when the version entered paper trading, and
    ``baseline`` the walk-forward expectation it was promoted on (``no_baseline`` says why
    there is none)."""
    closed = trades(fills)
    p = _pnl(fills, marks, since, since_marks)
    net = None if p.unrealised is None else p.realised - p.fees + p.unrealised
    peak = p.peak_net if net is None or p.peak_net is None else max(p.peak_net, net)
    recent = closed if since is None else [t for t in closed if t.closed_at >= since]

    interval = Interval(timeframe)
    ordered = sorted(decisions, key=lambda d: d.bar_open_time)
    window = [d for d in ordered if since is None or d.bar_open_time + interval.delta > since]
    data_no_trades = _streak([d.kind == "no_trade" and d.reason in DATA_REASONS for d in window])
    newest_closed_bar = floor_to_interval(now, interval) - interval.delta
    last_bar = ordered[-1].bar_open_time if ordered else None
    reference = last_bar if last_bar is not None else floor_to_interval(active_since, interval)
    if since is not None:
        reference = max(reference, floor_to_interval(since, interval))
    gap = max(0, (newest_closed_bar - reference) // interval.delta)
    drift_since = paper_since
    if paper_since is not None and since is not None:
        drift_since = max(paper_since, since)
    drift = measure(
        baseline=baseline,
        no_baseline=no_baseline,
        trades=[PaperTrade(t.closed_at, t.net, t.entry_cost, t.costs) for t in closed],
        since=drift_since,
        timeframe=timeframe,
        now=now,
    )

    return VersionHealth(
        version_id=version_id,
        strategy_id=strategy_id,
        version_number=version_number,
        state=state,
        timeframe=timeframe,
        held=held,
        closed_trades=len(closed),
        wins=sum(t.net > 0 for t in closed),
        losses=sum(t.net < 0 for t in closed),
        consecutive_losses=_streak([t.net < 0 for t in recent]),
        realised=p.realised,
        fees=p.fees,
        unrealised=p.unrealised,
        net=net,
        peak_net=peak,
        drawdown=None if net is None or peak is None else peak - net,
        open_instruments=p.open_instruments,
        decisions=len(ordered) if decision_count is None else decision_count,
        last_decided_bar=last_bar,
        decision_gap_bars=gap,
        consecutive_data_no_trades=data_no_trades,
        measured_since=since,
        as_of=now,
        drift=drift,
    )


def _priced(health: VersionHealth) -> bool:
    """Whether ``health``'s price-dependent figures rest on a current valuation."""
    return health.valuation in ("fresh", "not_needed")


def unmeasured(health: VersionHealth) -> list[Condition]:
    """The conditions that cannot be judged now because open positions have no current
    valuation. Unmeasured is never "no breach": the monitor reports them, the risk gateway
    refuses entries on the stale account, and ``staleness_breach`` holds if it lasts."""
    if not health.open_instruments or _priced(health):
        return []
    return list(PRICE_CONDITIONS)


def staleness_breach(
    health: VersionHealth, now: datetime, limit: timedelta = PERSISTENT_STALENESS
) -> Breach | None:
    """A breach when ``health`` has open positions whose valuation has not been current for
    longer than ``limit``. With no time to count from (no readable account), at once."""
    if not health.open_instruments or _priced(health):
        return None
    held = ", ".join(health.open_instruments)
    if health.valued_at is None:
        return Breach(
            "stale_valuation",
            "unavailable",
            f"{int(limit.total_seconds())}s",
            f"open positions in {held} cannot be valued at all",
        )
    age = now - health.valued_at
    if age <= limit:
        return None
    return Breach(
        "stale_valuation",
        f"{int(age.total_seconds())}s",
        f"{int(limit.total_seconds())}s",
        f"open positions in {held} have had no current price since "
        f"{health.valued_at.isoformat()} ({health.valuation})",
    )


def breaches(policy: MonitoringPolicy, health: VersionHealth) -> list[Breach]:
    """Every condition of ``policy`` that ``health`` has reached. A drawdown measured on
    stale marks is still a breach, said to be stale: holding is the safe direction. A
    drawdown that is not a breach on stale marks is unmeasured (``unmeasured``), not met."""
    found: list[Breach] = []
    if health.drawdown is not None and health.drawdown >= policy.hold_at_version_drawdown:
        stale = (
            ""
            if _priced(health)
            else f", measured on {health.valuation} marks of {health.valued_at}"
        )
        found.append(
            Breach(
                "version_drawdown",
                str(health.drawdown),
                str(policy.hold_at_version_drawdown),
                f"net paper PnL is {health.drawdown} {policy.quote_currency} below its peak"
                + stale,
            )
        )
    if health.consecutive_losses >= policy.hold_at_consecutive_losses:
        found.append(
            Breach(
                "consecutive_losses",
                str(health.consecutive_losses),
                str(policy.hold_at_consecutive_losses),
                f"the last {health.consecutive_losses} closed trades each lost money",
            )
        )
    if health.consecutive_data_no_trades >= policy.hold_at_consecutive_data_no_trades:
        found.append(
            Breach(
                "data_no_trades",
                str(health.consecutive_data_no_trades),
                str(policy.hold_at_consecutive_data_no_trades),
                f"the last {health.consecutive_data_no_trades} decisions had no usable data",
            )
        )
    if health.decision_gap_bars >= policy.hold_at_decision_gap_bars:
        found.append(
            Breach(
                "decision_gap",
                str(health.decision_gap_bars),
                str(policy.hold_at_decision_gap_bars),
                f"no decision for {health.decision_gap_bars} closed {health.timeframe} bars",
            )
        )
    if policy.drift is not None and health.drift is not None:
        found += [
            Breach(d.condition, d.measured, d.threshold, d.detail)
            for d in drift_breaches(policy.drift, health.drift)
        ]
    return found
