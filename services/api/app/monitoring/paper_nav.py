"""Paper evidence measurements (ADR 0011 §9a, §9b): a version's mark-to-market drawdown on
its virtual allocation, its exposure, and the paper simulator's modelled execution costs
against candle reference prices (``Shortfall``: modelled, never observed slippage). Pure
functions: no database, network or model, so the same inputs always give the same figures.

**Unitised NAV.** A version's capital is its allocation (ADR 0009 §5a). The first
allocation buys units at a NAV of 1.0. Every later change of the allocation buys or redeems
units at the NAV of that moment, so adding or withdrawing capital never moves the NAV and
an earlier loss is never diluted away. The version's equity is its allocation flows, plus
what its sales brought in, less what its buys cost and every fee, plus its open quantity at
the price of the moment; the NAV is that equity per unit.

**Valuation points.** The NAV is valued at the start of the window, at every allocation
change and fill, and at every completed 5-minute candle while the version holds a position.
The peak is taken from those values, using candle closes; the trough of each candle from
its *lows*, with every held instrument at its low in the same candle, which overstates an
intrabar loss when instruments move apart (pessimistic on purpose). The drawdown is the
largest fall from a running peak to a later trough over the whole window, as a percentage
of the peak.

**Fail closed.** A missing candle while a position is held, fills before the first
allocation, or an allocation withdrawn while capital is still at risk give no figure and a
reason, never a guess. Spot and long only: a sale beyond the version's holding is an input
error; shorts and futures need their own valuation and margin model.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

ZERO: Final = Decimal(0)
ONE: Final = Decimal(1)
HUNDRED: Final = Decimal(100)
BPS: Final = Decimal(10_000)
BAR: Final = timedelta(minutes=5)
PLACES: Final = Decimal("0.0001")


class NavInputError(ValueError):
    """Inputs no spot, long-only version can produce (a sale beyond its holding)."""


@dataclass(frozen=True, slots=True)
class AllocationSet:
    """The version's allocation became ``amount`` at ``at``. Allocations are set, not
    added: the capital flow is the difference from the previous amount."""

    at: datetime
    amount: Decimal


@dataclass(frozen=True, slots=True)
class NavFill:
    at: datetime
    instrument: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    price: Decimal
    fee: Decimal


@dataclass(frozen=True, slots=True)
class Candle5m:
    instrument: str
    open_time: datetime
    open: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class NavDrawdown:
    max_drawdown_pct: Decimal | None  # None: not measurable, see ``problem``
    problem: str | None
    peak_nav: Decimal | None
    peak_at: datetime | None
    trough_nav: Decimal | None
    trough_at: datetime | None
    nav_now: Decimal | None
    candles_valued: int
    # Reported apart from the drawdown, never mixed into it: the largest share of the
    # version's equity held in open positions at any valuation (closes). A low figure next
    # to a low drawdown means idle allocated capital, not a safe strategy.
    max_exposure_pct: Decimal | None = None


def _fail(problem: str, valued: int = 0) -> NavDrawdown:
    return NavDrawdown(None, problem, None, None, None, None, None, valued)


def _ceil(t: datetime) -> datetime:
    """The first 5-minute boundary at or after ``t``."""
    floored = t.replace(second=0, microsecond=0) - timedelta(minutes=t.minute % 5)
    return floored if floored == t else floored + BAR


class _Book:
    """The version's capital and NAV as events are applied, and the running drawdown."""

    def __init__(self, start: datetime) -> None:
        self.start = start
        self.cash = ZERO
        self.qty: dict[str, Decimal] = {}
        self.last: dict[str, Decimal] = {}  # the newest known price per instrument
        self.units = ZERO
        self.nav = ONE
        self.amount = ZERO
        self.peak: Decimal | None = None
        self.peak_at: datetime | None = None
        self.worst = ZERO
        self.trough: Decimal | None = None
        self.trough_at: datetime | None = None
        self.exposure = ZERO

    def held(self) -> list[str]:
        return [i for i, q in self.qty.items() if q > 0]

    def equity(self, prices: Mapping[str, Decimal]) -> Decimal:
        return self.cash + sum((self.qty[i] * prices[i] for i in self.held()), ZERO)

    def _fall(self, value: Decimal, at: datetime) -> None:
        if self.peak is not None and self.peak > 0:
            fall = (self.peak - value) / self.peak
            if fall > self.worst:
                self.worst, self.trough, self.trough_at = fall, value, at

    def observe(
        self, at: datetime, prices: Mapping[str, Decimal], low: Mapping[str, Decimal]
    ) -> None:
        """Value the NAV at ``at``: the trough at ``low`` prices against the peak so far,
        then the peak at ``prices``."""
        if at < self.start or self.units <= 0:
            return
        self._fall(self.equity({**self.last, **low}) / self.units, at)
        marked = {**self.last, **prices}
        equity = self.equity(marked)
        if equity > 0:
            held = sum((self.qty[i] * marked[i] for i in self.held()), ZERO)
            self.exposure = max(self.exposure, held / equity)
        value = equity / self.units
        if self.peak is None or value > self.peak:
            self.peak, self.peak_at = value, at
        self._fall(value, at)

    def allocate(self, item: AllocationSet) -> str | None:
        flow = item.amount - self.amount
        self.amount = item.amount
        current = self.equity(self.last)
        if self.units > 0:
            self.nav = current / self.units
        elif current != 0:
            return "the version holds capital at risk with no allocation units"
        if self.nav <= 0:
            return "the version's NAV fell to zero or below"
        self.units += flow / self.nav
        self.cash += flow
        if self.units < 0 or (self.units == 0 and (self.held() or self.cash != 0)):
            return "the allocation was withdrawn while capital was still at risk"
        self.observe(item.at, {}, {})
        return None

    def fill(self, item: NavFill) -> None:
        held = self.qty.get(item.instrument, ZERO)
        if item.side == "sell" and item.quantity > held:
            raise NavInputError(f"a sale of {item.quantity} {item.instrument} exceeds {held}")
        if item.side == "buy":
            self.qty[item.instrument] = held + item.quantity
            self.cash -= item.quantity * item.price + item.fee
        else:
            self.qty[item.instrument] = held - item.quantity
            self.cash += item.quantity * item.price - item.fee
        self.last[item.instrument] = item.price
        self.observe(item.at, {}, {})


def nav_drawdown(
    *,
    allocations: Sequence[AllocationSet],
    fills: Sequence[NavFill],
    candles: Sequence[Candle5m],
    start: datetime,
    end: datetime,
    lag: timedelta = timedelta(0),
) -> NavDrawdown:
    """The largest peak-to-trough fall of the version's NAV between ``start`` (when it
    entered paper trading) and ``end``. A candle missing while a position is held fails
    closed, except one closing within ``lag`` of ``end``, which may not have been ingested
    yet: the valuation then stops at the newest candle present."""
    if not allocations:
        return _fail("the version has no capital allocation")
    if fills and fills[0].at < allocations[0].at:
        return _fail(
            "the version traded before its first allocation; a fresh baseline needs a new version"
        )
    bars = {(c.instrument, c.open_time): c for c in candles}
    book = _Book(start)
    # One instant: the window's start, then allocation changes, then fills.
    events: list[tuple[datetime, int, int, AllocationSet | NavFill | None]] = [(start, 0, 0, None)]
    events += [(a.at, 1, i, a) for i, a in enumerate(allocations)]
    events += [(f.at, 2, i, f) for i, f in enumerate(fills)]
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    boundary = _ceil(start)  # the open time of the next candle to value
    valued = 0
    stopped = False  # the newest candles are not ingested yet: valuation has stopped

    def value_until(until: datetime) -> str | None:
        """Value every candle closing at or before ``until`` while a position is held."""
        nonlocal boundary, valued, stopped
        while not stopped and boundary + BAR <= until:
            held = book.held()
            if held and book.units > 0:
                found = [bars.get((i, boundary)) for i in held]
                if None in found:
                    if boundary + BAR > end - lag:
                        stopped = True
                        return None
                    missing = held[found.index(None)]
                    return f"no 5m candle for {missing} at {boundary:%Y-%m-%d %H:%M} UTC"
                present = [c for c in found if c is not None]
                closes = {c.instrument: c.close for c in present}
                book.observe(boundary + BAR, closes, {c.instrument: c.low for c in present})
                book.last.update(closes)
                valued += 1
            boundary += BAR
        return None

    for at, _, _, item in events:
        if at > end:
            break
        if at >= start and (problem := value_until(at)) is not None:
            return _fail(problem, valued)
        if item is None:
            book.observe(at, {}, {})
        elif isinstance(item, AllocationSet):
            if (problem := book.allocate(item)) is not None:
                return _fail(problem, valued)
        else:
            book.fill(item)
    if (problem := value_until(end)) is not None:
        return _fail(problem, valued)
    if book.units <= 0 or book.peak is None:
        return _fail("the version has no allocation units in the window", valued)
    return NavDrawdown(
        max_drawdown_pct=(book.worst * HUNDRED).quantize(PLACES),
        problem=None,
        peak_nav=book.peak.quantize(PLACES),
        peak_at=book.peak_at,
        trough_nav=None if book.trough is None else book.trough.quantize(PLACES),
        trough_at=book.trough_at,
        nav_now=(book.equity(book.last) / book.units).quantize(PLACES),
        candles_valued=valued,
        max_exposure_pct=(book.exposure * HUNDRED).quantize(PLACES),
    )


# --- Execution shortfall -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ShortfallFill:
    at: datetime
    side: Literal["buy", "sell"]
    order_type: Literal["market", "stop", "limit"]
    quantity: Decimal
    price: Decimal
    reference: Decimal | None  # None: no reference price could be found


@dataclass(frozen=True, slots=True)
class Shortfall:
    """The paper simulator's fills against candle reference prices, measured apart from the
    fill model's arithmetic. The fills themselves are modelled, so this measures modelled
    costs, not observed execution (paper evidence v3 judges it as ``paper_cost_model``).
    A market order against the open of the 5m candle it filled in, a stop against its stop
    price (so a gap through the stop counts), a take-profit limit against its limit price.
    A favourable fill counts as 0. Every figure is in basis points of the reference."""

    fills: int
    weighted_adverse_bps: Decimal | None  # notional-weighted; None when not measurable
    max_adverse_bps: Decimal | None
    over_model_pct: Decimal | None  # share of fills above the modelled per-side cost
    modelled_per_side_bps: Decimal | None
    stop_gap_fills: int
    stop_gap_bps: Decimal | None  # notional-weighted over the gapped stop fills
    stop_gap_loss: Decimal  # quote currency given up to stop gaps
    problem: str | None


def adverse_bps(fill: ShortfallFill) -> Decimal:
    """How far ``fill`` was worse than its reference, in bps; 0 when it was better."""
    if fill.reference is None or fill.reference <= 0:
        raise ValueError("a fill without a reference price has no shortfall")
    move = fill.price - fill.reference if fill.side == "buy" else fill.reference - fill.price
    return max(ZERO, move / fill.reference * BPS)


def shortfall(fills: Sequence[ShortfallFill], modelled_per_side_bps: Decimal | None) -> Shortfall:
    def unmeasured(count: int, problem: str) -> Shortfall:
        return Shortfall(count, None, None, None, modelled_per_side_bps, 0, None, ZERO, problem)

    if not fills:
        return unmeasured(0, "the version has no paper fills in the window")
    missing = next((f for f in fills if f.reference is None or f.reference <= 0), None)
    if missing is not None:
        return unmeasured(
            len(fills),
            f"no reference price for the {missing.order_type} fill at "
            f"{missing.at:%Y-%m-%d %H:%M} UTC",
        )
    adverse = [adverse_bps(f) for f in fills]
    notional = [f.quantity * f.price for f in fills]
    weighted = sum((a * n for a, n in zip(adverse, notional, strict=True)), ZERO)
    over = None
    if modelled_per_side_bps is not None:
        count = sum(a > modelled_per_side_bps for a in adverse)
        over = (Decimal(count) / len(fills) * HUNDRED).quantize(PLACES)
    gaps = [
        (a, n, f)
        for a, n, f in zip(adverse, notional, fills, strict=True)
        if f.order_type == "stop" and a > 0
    ]
    gap_notional = sum((n for _, n, _ in gaps), ZERO)
    return Shortfall(
        fills=len(fills),
        weighted_adverse_bps=(weighted / sum(notional, ZERO)).quantize(PLACES),
        max_adverse_bps=max(adverse).quantize(PLACES),
        over_model_pct=over,
        modelled_per_side_bps=modelled_per_side_bps,
        stop_gap_fills=len(gaps),
        stop_gap_bps=(
            (sum((a * n for a, n, _ in gaps), ZERO) / gap_notional).quantize(PLACES)
            if gaps
            else None
        ),
        stop_gap_loss=sum(
            (f.quantity * (f.reference or ZERO) - f.quantity * f.price for _, _, f in gaps), ZERO
        ),
        problem=None,
    )
