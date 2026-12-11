"""The decision engine (ADR 0008 §4): a pure function of a spec, a snapshot's candles,
the cost model and the decision policy.

It evaluates the spec's rules at the decision bar's close with the reference evaluator,
the same one the backtester is checked against, and turns the result into a contract
object. It holds no position state: "entry rule true" proposes an open and "exit rule
true" proposes a close. Whether a position exists is for the risk gateway (M6) and
execution (M7) to check. Stops and holding limits are carried in the intent's exit
policy for execution to apply.

Costs and edge gate opens only. A close is never withheld for being expensive.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Final

from app.contracts.intents import (
    CONTRACT_VERSION,
    TIMEFRAMES,
    Costs,
    Entry,
    EvidenceRef,
    ExitPolicy,
    Level,
    Mode,
    NoTrade,
    NoTradeReason,
    RiskBudget,
    SnapshotRef,
    StrategyRef,
    TradeIntent,
    decision_key,
)
from app.market_data.types import Candle
from app.quant.backtest import CostModel
from app.strategies.evaluate import Bar, evaluate, series
from app.strategies.spec import Atr, PercentDistance, RiskMultiple, StrategySpec

ENGINE_VERSION: Final = "1"
PRICE_STEP: Final = Decimal("1e-8")
PCT_STEP: Final = Decimal("1e-4")
MAX_TEXT: Final = 2000
MAX_CONDITIONS: Final = 20


@dataclass(frozen=True, slots=True)
class DecisionPolicy:
    """Thresholds an open must meet. A change is a new version, recorded with every
    decision."""

    version: str = "1"
    # Above this round trip, no strategy in v1's spot universe should be trading.
    max_round_trip_bps: Decimal = Decimal(100)
    # The target (or, with no target, the stop distance as 1R) must be worth at least
    # this many round trips of cost.
    min_reward_to_cost: Decimal = Decimal(2)


DEFAULT_POLICY: Final = DecisionPolicy()


@dataclass(frozen=True, slots=True)
class Context:
    """What a decision is about and when it is made."""

    strategy: StrategyRef
    spec: StrategySpec
    instrument: str
    mode: Mode
    bar_open_time: datetime
    decided_at: datetime

    @property
    def key(self) -> str:
        return decision_key(
            strategy_id=self.strategy.strategy_id,
            version_number=self.strategy.version_number,
            instrument=self.instrument,
            timeframe=self.spec.market.timeframe,
            bar_open_time=self.bar_open_time,
            mode=self.mode,
        )

    @property
    def bar_close_time(self) -> datetime:
        return self.bar_open_time + TIMEFRAMES[self.spec.market.timeframe]


def _common(ctx: Context) -> dict[str, object]:
    return {
        "contract_version": CONTRACT_VERSION,
        "mode": ctx.mode,
        "decision_key": ctx.key,
        "strategy": ctx.strategy,
        "instrument": ctx.instrument,
        "market_type": "spot",
        "timeframe": ctx.spec.market.timeframe,
        "bar_open_time": ctx.bar_open_time,
        "decided_at": ctx.decided_at,
    }


def no_trade(
    ctx: Context,
    reason: NoTradeReason,
    detail: str,
    *,
    snapshot: SnapshotRef | None = None,
    data_as_of: datetime | None = None,
) -> NoTrade:
    return NoTrade.model_validate(
        {
            **_common(ctx),
            "kind": "no_trade",
            "reason": reason,
            "detail": detail[:MAX_TEXT],
            "data_as_of": data_as_of,
            "market_snapshot": snapshot,
        }
    )


def _dec(value: float | int | Decimal) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(repr(value))


def costs_of(model: CostModel) -> Costs:
    fee, spread, slip = (
        _dec(model.fee_bps),
        _dec(model.half_spread_bps),
        _dec(model.slippage_bps),
    )
    return Costs(
        fee_bps=fee,
        half_spread_bps=spread,
        slippage_bps=slip,
        round_trip_bps=2 * (fee + spread + slip),
    )


def _bars(candles: Sequence[Candle]) -> list[Bar]:
    return [
        Bar(
            c.open_time, float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume)
        )
        for c in candles
    ]


def _atr_pct(period: int, multiple: Decimal, bars: Sequence[Bar], ref: Decimal) -> Decimal:
    value = series(Atr(kind="atr", period=period), bars)[-1]
    if value is None:  # the snapshot always covers the spec's warm-up
        raise ValueError("ATR undefined at the decision bar: the window is shorter than warm-up")
    return _dec(value) * multiple / ref * 100


def _clip(text: str) -> str:
    return text[:MAX_TEXT]


def decide(
    ctx: Context,
    *,
    candles: Sequence[Candle],
    snapshot: SnapshotRef,
    costs: CostModel,
    evidence: Sequence[EvidenceRef],
    policy: DecisionPolicy = DEFAULT_POLICY,
) -> TradeIntent | NoTrade:
    """The decision for ``ctx``'s bar from the snapshot's candles (oldest first, ending
    at the decision bar, at least the spec's warm-up long)."""
    spec = ctx.spec
    if not candles or candles[-1].open_time != ctx.bar_open_time:
        raise ValueError("the candles must end at the decision bar")
    if len(candles) <= spec.warmup_bars:
        raise ValueError(f"need {spec.warmup_bars + 1} bars for this spec, got {len(candles)}")
    bars = _bars(candles)
    signals = evaluate(spec, bars)
    entry, exit_ = signals.entry[-1], signals.exit[-1]
    close_time = ctx.bar_close_time
    tf = spec.market.timeframe
    bar_text = f"the {tf} bar opening {ctx.bar_open_time.isoformat()} on {ctx.instrument}"

    def refuse(reason: NoTradeReason, detail: str) -> NoTrade:
        return no_trade(ctx, reason, detail, snapshot=snapshot, data_as_of=close_time)

    if entry and exit_:
        return refuse("conflicting_signals", f"entry and exit rules both held at {bar_text}")
    if not entry and not exit_:
        return refuse("no_signal", f"no rule held at the close of {bar_text}")

    ref = candles[-1].close
    cost = costs_of(costs)
    adverse = 2 * (cost.half_spread_bps + cost.slippage_bps) / 10_000
    common = {
        **_common(ctx),
        "kind": "trade_intent",
        "data_as_of": close_time,
        "expires_at": close_time + TIMEFRAMES[tf],
        "market_snapshot": snapshot,
        "evidence_refs": list(evidence),
        "expected_costs": cost,
        "ai_contribution": None,
    }

    if exit_:
        worst = (ref * (1 - adverse)).quantize(PRICE_STEP, rounding=ROUND_FLOOR)
        return TradeIntent.model_validate(
            {
                **common,
                "action": "close_long",
                "side": "sell",
                "entry": Entry(order="market_next_open", reference_price=ref, worst_price=worst),
                "exit_policy": None,
                "thesis": _clip(f"{spec.name}: the exit rule held at the close of {bar_text}."),
                "invalidation_conditions": [
                    "Execution finds no open long position for this strategy version and "
                    "instrument, so there is nothing to close."
                ],
                "proposed_risk_budget": None,
                "expected_holding_bars": None,
            }
        )

    # open_long: costs and edge are checked before anything is proposed.
    if cost.round_trip_bps > policy.max_round_trip_bps:
        return refuse(
            "excessive_costs",
            f"expected round trip {cost.round_trip_bps} bps exceeds the policy maximum of "
            f"{policy.max_round_trip_bps} bps",
        )
    stop_rule = spec.exit.stop_loss
    if isinstance(stop_rule, PercentDistance):
        stop_pct = _dec(stop_rule.percent)
    else:
        stop_pct = _atr_pct(stop_rule.period, _dec(stop_rule.multiple), bars, ref)
    stop_pct = stop_pct.quantize(PCT_STEP, rounding=ROUND_HALF_EVEN)
    if not 0 < stop_pct < 100:
        return refuse(
            "invalid_data", f"the stop distance at {bar_text} is {stop_pct}%, outside (0, 100)"
        )
    tp_rule = spec.exit.take_profit
    tp_pct: Decimal | None
    if tp_rule is None:
        tp_pct = None
    elif isinstance(tp_rule, PercentDistance):
        tp_pct = _dec(tp_rule.percent)
    elif isinstance(tp_rule, RiskMultiple):
        tp_pct = stop_pct * _dec(tp_rule.multiple)
    else:
        tp_pct = _atr_pct(tp_rule.period, _dec(tp_rule.multiple), bars, ref)
    if tp_pct is not None:
        tp_pct = tp_pct.quantize(PCT_STEP, rounding=ROUND_HALF_EVEN)
        if tp_pct <= 0:
            return refuse("invalid_data", f"the target distance at {bar_text} is {tp_pct}%")
    reward_bps = (tp_pct if tp_pct is not None else stop_pct) * 100
    needed = policy.min_reward_to_cost * cost.round_trip_bps
    if reward_bps < needed:
        what = "target" if tp_pct is not None else "stop distance (1R)"
        return refuse(
            "insufficient_edge",
            f"the {what} is {reward_bps.normalize():f} bps away, less than "
            f"{policy.min_reward_to_cost} round trips of cost ({needed.normalize():f} bps)",
        )

    stop_price = (ref * (1 - stop_pct / 100)).quantize(PRICE_STEP, rounding=ROUND_HALF_EVEN)
    stop = Level(kind=stop_rule.kind, distance_pct=stop_pct, indicative_price=stop_price)
    target = None
    if tp_rule is not None and tp_pct is not None:
        tp_price = (ref * (1 + tp_pct / 100)).quantize(PRICE_STEP, rounding=ROUND_HALF_EVEN)
        target = Level(kind=tp_rule.kind, distance_pct=tp_pct, indicative_price=tp_price)
    holding = spec.exit.max_holding_bars
    conditions = [f"Price trades at or below the stop at {stop_price.normalize():f}."]
    if holding is not None:
        conditions.append(f"The position is still open after {holding} {tf} bars.")
    conditions += [_clip(f"Known failure mode: {m}") for m in spec.known_failure_modes]
    worst = (ref * (1 + adverse)).quantize(PRICE_STEP, rounding=ROUND_CEILING)
    return TradeIntent.model_validate(
        {
            **common,
            "action": "open_long",
            "side": "buy",
            "entry": Entry(order="market_next_open", reference_price=ref, worst_price=worst),
            "exit_policy": ExitPolicy(
                stop_loss=stop,
                take_profit=target,
                exit_rule=spec.exit.exit_when is not None,
                max_holding_bars=holding,
            ),
            "thesis": _clip(f"{spec.name}: the entry rule held at the close of {bar_text}."),
            "invalidation_conditions": conditions[:MAX_CONDITIONS],
            "proposed_risk_budget": RiskBudget(
                basis="spec_sizing_fraction", fraction=_dec(spec.sizing.fraction), advisory=True
            ),
            "expected_holding_bars": holding,
        }
    )
