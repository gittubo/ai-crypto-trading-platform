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
  net after each fill and the net now; price swings between fills are not seen.
- **Data no-trades** are the newest decisions in a row that were no-trades for want of
  usable data (stale, invalid or too short).
- **Decision gap** counts closed bars of the version's timeframe since its newest
  decision, or since it entered its state if it has none.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Final, Literal

from app.market_data.types import Interval, floor_to_interval
from app.monitoring.policy import Condition, MonitoringPolicy

BASIS: Final = "simulated (paper)"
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
    peak_net: Decimal
    drawdown: Decimal | None
    open_instruments: tuple[str, ...]
    decisions: int
    last_decided_bar: datetime | None
    decision_gap_bars: int
    consecutive_data_no_trades: int
    as_of: datetime
    basis: str = BASIS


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
    closed: list[Trade] = []
    for f in fills:
        held = open_qty.get(f.instrument, ZERO)
        if f.side == "buy":
            if held == 0:
                opened[f.instrument] = f.filled_at
                flow[f.instrument] = ZERO
            open_qty[f.instrument] = held + f.quantity
            flow[f.instrument] -= f.quantity * f.price + f.fee
        else:
            if f.quantity > held:
                raise HealthInputError(f"a sale of {f.quantity} {f.instrument} exceeds {held}")
            open_qty[f.instrument] = held - f.quantity
            flow[f.instrument] += f.quantity * f.price - f.fee
            if open_qty[f.instrument] == 0:
                closed.append(
                    Trade(f.instrument, opened[f.instrument], f.filled_at, flow[f.instrument])
                )
    return closed


@dataclass(frozen=True)
class _Pnl:
    realised: Decimal
    fees: Decimal
    unrealised: Decimal | None
    peak_net: Decimal
    open_instruments: tuple[str, ...]


def _pnl(fills: Sequence[FillRow], marks: Mapping[str, Decimal]) -> _Pnl:
    qty: dict[str, Decimal] = {}
    cost: dict[str, Decimal] = {}
    realised = fees = peak = ZERO
    for f in fills:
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
        peak = max(peak, realised - fees)
    open_now = tuple(sorted(i for i, q in qty.items() if q > 0))
    unrealised: Decimal | None = None
    if all(i in marks for i in open_now):
        unrealised = sum((qty[i] * marks[i] - cost[i] for i in open_now), ZERO)
    return _Pnl(realised, fees, unrealised, peak, open_now)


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
) -> VersionHealth:
    """One version's health at ``now``. ``fills`` in fill order; ``decisions`` in any order,
    possibly only the newest of them, with ``decision_count`` then giving how many exist."""
    closed = trades(fills)
    p = _pnl(fills, marks)
    net = None if p.unrealised is None else p.realised - p.fees + p.unrealised
    peak = p.peak_net if net is None else max(p.peak_net, net)

    ordered = sorted(decisions, key=lambda d: d.bar_open_time)
    data_no_trades = _streak([d.kind == "no_trade" and d.reason in DATA_REASONS for d in ordered])
    interval = Interval(timeframe)
    newest_closed_bar = floor_to_interval(now, interval) - interval.delta
    last_bar = ordered[-1].bar_open_time if ordered else None
    reference = last_bar if last_bar is not None else floor_to_interval(active_since, interval)
    gap = max(0, (newest_closed_bar - reference) // interval.delta)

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
        consecutive_losses=_streak([t.net < 0 for t in closed]),
        realised=p.realised,
        fees=p.fees,
        unrealised=p.unrealised,
        net=net,
        peak_net=peak,
        drawdown=None if net is None else peak - net,
        open_instruments=p.open_instruments,
        decisions=len(ordered) if decision_count is None else decision_count,
        last_decided_bar=last_bar,
        decision_gap_bars=gap,
        consecutive_data_no_trades=data_no_trades,
        as_of=now,
    )


def breaches(policy: MonitoringPolicy, health: VersionHealth) -> list[Breach]:
    """Every condition of ``policy`` that ``health`` has reached. A drawdown that cannot be
    measured (an open position without a mark) is not a breach: the risk gateway already
    refuses entries while the account's marks are stale."""
    found: list[Breach] = []
    if health.drawdown is not None and health.drawdown >= policy.hold_at_version_drawdown:
        found.append(
            Breach(
                "version_drawdown",
                str(health.drawdown),
                str(policy.hold_at_version_drawdown),
                f"net paper PnL is {health.drawdown} {policy.quote_currency} below its peak",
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
    return found
