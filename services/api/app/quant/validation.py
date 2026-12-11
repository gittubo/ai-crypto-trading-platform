"""Chronological validation (ADR 0007 §4): an in-sample / out-of-sample split, anchored
walk-forward, parameter sensitivity, and a versioned policy that decides what counts as
evidence.

The rules that keep the holdout honest:

- Configurations are chosen on in-sample bars only, and only the chosen one is run out
  of sample, once.
- An out-of-sample or test window reads earlier bars only as indicator warm-up. No
  position carries into it.
- Every backtest run is a trial: ``trials`` counts them, and the runner charges them to
  the experiment's budget before anything runs.
- The policy's thresholds are fixed per version, before any result exists.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal

from pydantic import ValidationError

from app.quant.backtest import BacktestResult, CostModel, check_bars, run_backtest
from app.quant.metrics import Comparison, compare
from app.strategies.evaluate import Bar
from app.strategies.spec import StrategySpec

MAX_GRID: Final = 500
# Never sizing or market: tuning how much to risk is a risk decision, not research.
SEARCHABLE_ROOTS: Final = ("entry", "exit")
_NUMBER: Final = re.compile(r"^-?\d+(\.\d+)?$")

Params = dict[str, Any]
Segment = Literal["in_sample", "out_of_sample"]
Requirement = Literal["backtest_evidence", "out_of_sample_evidence", "walk_forward_evidence"]


@dataclass(frozen=True, slots=True)
class ValidationPolicy:
    """What a result must show to count as evidence. Fixed per version: a change is a new
    version, and every stored run names the version it was judged by. These are research
    thresholds, not trading risk limits (those are the owner's)."""

    version: str = "1"
    in_sample_fraction: float = 0.7
    walk_forward_train_fraction: float = 0.4  # the first, anchored training window
    walk_forward_folds: int = 4
    min_trades_in_sample: int = 30
    min_trades_out_of_sample: int = 15
    min_trades_walk_forward: int = 30  # across all test windows
    max_drawdown_pct: float = 35.0
    min_profitable_grid_fraction: float = 0.5  # of configurations, in sample
    min_profitable_fold_fraction: float = 0.6


DEFAULT_POLICY: Final = ValidationPolicy()


@dataclass(frozen=True, slots=True)
class Evaluation:
    segment: Segment
    params: Params
    start: int  # bar indices into the full series; end is exclusive
    end: int
    comparison: Comparison


@dataclass(frozen=True, slots=True)
class SplitReport:
    policy_version: str
    split_index: int
    in_sample: tuple[Evaluation, ...]  # every configuration, in grid order
    chosen: Evaluation | None  # picked on in-sample results alone
    out_of_sample: Evaluation | None  # the chosen configuration, run once on the holdout
    profitable_grid_fraction: float
    trials: int
    caveats: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Fold:
    train_end: int
    candidates: tuple[Evaluation, ...]  # every configuration, in sample, in grid order
    chosen: Evaluation | None  # in sample, on bars [0, train_end)
    test: Evaluation | None  # out of sample, on bars [train_end, test end)


@dataclass(frozen=True, slots=True)
class WalkForwardReport:
    policy_version: str
    folds: tuple[Fold, ...]
    stitched_return_pct: float  # each test window's net return, compounded
    test_trades: int
    profitable_fold_fraction: float
    trials: int


@dataclass(frozen=True, slots=True)
class Verdict:
    requirement: Requirement
    satisfied: bool
    reasons: tuple[str, ...]  # every unmet condition; empty when satisfied
    policy_version: str


# --- parameters ---------------------------------------------------------------------------


def parameter_grid(search_space: dict[str, Any] | None) -> list[Params]:
    """``{"entry.left.period": [5, 10]}`` -> every combination, keys in sorted order."""
    if not search_space:
        return [{}]
    keys = sorted(search_space)
    for key in keys:
        values = search_space[key]
        if not isinstance(values, list) or not values:
            raise ValueError(f"{key}: give a non-empty list of values")
        if any(isinstance(v, bool) or not isinstance(v, int | float | str) for v in values):
            raise ValueError(f"{key}: values must be numbers")
        if len({str(v) for v in values}) != len(values):
            raise ValueError(f"{key}: values repeat")
    size = math.prod(len(search_space[k]) for k in keys)
    if size > MAX_GRID:
        raise ValueError(f"the grid has {size} configurations; the limit is {MAX_GRID}")
    combos = itertools.product(*(search_space[k] for k in keys))
    return [dict(zip(keys, combo, strict=True)) for combo in combos]


def bind(spec: StrategySpec, params: Params) -> StrategySpec:
    """The spec with each numeric leaf named in ``params`` replaced, then re-validated.
    Only numeric leaves that already exist under entry or exit can change: never a rule's
    shape, its size or its market."""
    data = spec.model_dump(mode="json")
    for path, value in params.items():
        parts = path.split(".")
        if parts[0] not in SEARCHABLE_ROOTS:
            raise ValueError(f"{path}: only entry and exit parameters can be searched")
        parent: Any = data
        for part in parts[:-1]:
            parent = _child(parent, part, path)
        leaf = parts[-1]
        old = _child(parent, leaf, path)
        new: Any
        if isinstance(old, bool) or not isinstance(old, int | str):
            raise ValueError(f"{path}: not a numeric parameter")
        if isinstance(old, int):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{path}: needs a whole number")
            new = value
        else:
            if not _NUMBER.match(old):
                raise ValueError(f"{path}: not a numeric parameter")
            try:
                new = format(Decimal(str(value)), "f")
            except InvalidOperation as exc:
                raise ValueError(f"{path}: not a number") from exc
        if isinstance(parent, list):
            parent[int(leaf)] = new
        else:
            parent[leaf] = new
    try:
        return StrategySpec.model_validate(data)
    except ValidationError as exc:
        raise ValueError(f"the parameters make an invalid spec: {exc.errors()[0]['msg']}") from exc


def _child(node: Any, part: str, path: str) -> Any:
    if isinstance(node, dict) and part in node:
        return node[part]
    if isinstance(node, list) and part.isdigit() and int(part) < len(node):
        return node[int(part)]
    raise ValueError(f"{path}: no such parameter in the spec")


# --- windows ------------------------------------------------------------------------------


def run_window(
    spec: StrategySpec, bars: Sequence[Bar], start: int, end: int, costs: CostModel
) -> BacktestResult:
    """A backtest of bars [start, end) that reads earlier bars only as warm-up: the run
    begins ``warmup_bars`` early, so its first decision is at ``start`` or later, and the
    result is cut to begin at ``start``. Indices in it are relative to ``start``."""
    history = max(start - spec.warmup_bars, 0)
    full = run_backtest(spec, bars[history:end], costs)
    cut = start - history
    return replace(
        full,
        equity=full.equity[cut:],
        in_position=full.in_position[cut:],
        first_decision_index=full.first_decision_index - cut,
        trades=tuple(
            replace(t, entry_index=t.entry_index - cut, exit_index=t.exit_index - cut)
            for t in full.trades
        ),
    )


def _evaluate(
    segment: Segment,
    spec: StrategySpec,
    params: Params,
    bars: Sequence[Bar],
    start: int,
    end: int,
    costs: CostModel,
) -> Evaluation:
    result = run_window(bind(spec, params), bars, start, end, costs)
    comparison = compare(result, bars[start:end], spec.market.timeframe)
    return Evaluation(segment, params, start, end, comparison)


def _choose(candidates: Sequence[Evaluation], min_trades: int) -> Evaluation | None:
    """Highest in-sample net return among configurations with enough trades; a tie goes
    to the earlier configuration in grid order."""
    eligible = [e for e in candidates if e.comparison.strategy.trade_count >= min_trades]
    return max(eligible, key=lambda e: e.comparison.strategy.net_return_pct, default=None)


def _need_room(spec: StrategySpec, grid: list[Params], train_end: int, end: int) -> None:
    warmup = max(bind(spec, p).warmup_bars for p in grid)
    if train_end <= warmup + 1 or end - train_end < 2:
        raise ValueError("too few bars: each side of the split needs more than the warm-up")


# --- split and walk-forward ---------------------------------------------------------------


def split_validation(
    spec: StrategySpec,
    bars: Sequence[Bar],
    search_space: dict[str, Any] | None = None,
    costs: CostModel | None = None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> SplitReport:
    """Every configuration in sample, the best chosen there, and only it run on the
    holdout."""
    costs = costs or CostModel()
    check_bars(bars, spec.market.timeframe)
    grid = parameter_grid(search_space)
    split = int(len(bars) * policy.in_sample_fraction)
    _need_room(spec, grid, split, len(bars))
    in_sample = tuple(_evaluate("in_sample", spec, p, bars, 0, split, costs) for p in grid)
    chosen = _choose(in_sample, policy.min_trades_in_sample)
    holdout = None
    if chosen is not None:
        holdout = _evaluate("out_of_sample", spec, chosen.params, bars, split, len(bars), costs)
    profitable = sum(e.comparison.strategy.net_return_pct > 0 for e in in_sample)
    caveats = []
    if len(grid) > 1 and chosen is not None:
        caveats.append(
            f"The in-sample result is the best of {len(grid)} configurations, so it is "
            "biased upwards; expect the out-of-sample result to be worse."
        )
    if chosen is None:
        caveats.append(
            f"No configuration made {policy.min_trades_in_sample} trades in sample, so none "
            "was chosen and the holdout was not used."
        )
    return SplitReport(
        policy_version=policy.version,
        split_index=split,
        in_sample=in_sample,
        chosen=chosen,
        out_of_sample=holdout,
        profitable_grid_fraction=profitable / len(grid),
        trials=len(grid) + (holdout is not None),
        caveats=tuple(caveats),
    )


def walk_forward(
    spec: StrategySpec,
    bars: Sequence[Bar],
    search_space: dict[str, Any] | None = None,
    costs: CostModel | None = None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> WalkForwardReport:
    """Anchored walk-forward: each fold chooses on every bar before its test window, then
    runs the choice once on that window."""
    costs = costs or CostModel()
    check_bars(bars, spec.market.timeframe)
    grid = parameter_grid(search_space)
    n, k_folds = len(bars), policy.walk_forward_folds
    first = int(n * policy.walk_forward_train_fraction)
    step = (n - first) // k_folds
    folds: list[Fold] = []
    trials, growth, trades = 0, 1.0, 0
    for k in range(k_folds):
        train_end = first + k * step
        test_end = n if k == k_folds - 1 else train_end + step
        _need_room(spec, grid, train_end, test_end)
        candidates = [_evaluate("in_sample", spec, p, bars, 0, train_end, costs) for p in grid]
        trials += len(candidates)
        chosen = _choose(candidates, policy.min_trades_in_sample)
        test = None
        if chosen is not None:
            test = _evaluate("out_of_sample", spec, chosen.params, bars, train_end, test_end, costs)
            trials += 1
            growth *= 1 + test.comparison.strategy.net_return_pct / 100
            trades += test.comparison.strategy.trade_count
        folds.append(Fold(train_end, tuple(candidates), chosen, test))
    profitable = sum(
        f.test is not None and f.test.comparison.strategy.net_return_pct > 0 for f in folds
    )
    return WalkForwardReport(
        policy_version=policy.version,
        folds=tuple(folds),
        stitched_return_pct=(growth - 1) * 100,
        test_trades=trades,
        profitable_fold_fraction=profitable / len(folds),
        trials=trials,
    )


# --- the policy's verdicts ----------------------------------------------------------------


def assess(
    split: SplitReport,
    walk: WalkForwardReport | None,
    policy: ValidationPolicy = DEFAULT_POLICY,
) -> tuple[Verdict, ...]:
    """Which evidence requirements the reports satisfy under ``policy``, naming every
    unmet condition. Reports produced under another policy version are refused."""
    for report in (split, walk):
        if report is not None and report.policy_version != policy.version:
            raise ValueError("the report was produced under a different policy version")

    backtest: list[str] = []
    if split.chosen is None:
        backtest.append(f"no configuration made {policy.min_trades_in_sample} trades in sample")
    else:
        backtest += _quality(split.chosen, policy.min_trades_in_sample, policy, "in sample")
        if (
            len(split.in_sample) > 1
            and split.profitable_grid_fraction < policy.min_profitable_grid_fraction
        ):
            backtest.append(
                f"only {split.profitable_grid_fraction:.0%} of configurations were profitable "
                f"in sample; at least {policy.min_profitable_grid_fraction:.0%} must be, so the "
                "result does not hang on one setting"
            )

    holdout: list[str] = []
    if split.out_of_sample is None:
        holdout.append("the holdout was not run")
    else:
        holdout += _quality(
            split.out_of_sample, policy.min_trades_out_of_sample, policy, "out of sample"
        )

    forward: list[str] = []
    if walk is None:
        forward.append("there is no walk-forward run")
    else:
        if walk.test_trades < policy.min_trades_walk_forward:
            forward.append(
                f"{walk.test_trades} trades across the test windows; at least "
                f"{policy.min_trades_walk_forward} are needed"
            )
        if walk.stitched_return_pct <= 0:
            forward.append("the test windows together lost money after costs")
        if walk.profitable_fold_fraction < policy.min_profitable_fold_fraction:
            forward.append(
                f"only {walk.profitable_fold_fraction:.0%} of test windows were profitable; "
                f"at least {policy.min_profitable_fold_fraction:.0%} must be"
            )
        drawdowns = [f.test.comparison.strategy.max_drawdown_pct for f in walk.folds if f.test]
        if drawdowns and max(drawdowns) > policy.max_drawdown_pct:
            forward.append(
                f"a test window fell {max(drawdowns):.1f}%; "
                f"the limit is {policy.max_drawdown_pct:g}%"
            )

    return (
        Verdict("backtest_evidence", not backtest, tuple(backtest), policy.version),
        Verdict("out_of_sample_evidence", not holdout, tuple(holdout), policy.version),
        Verdict("walk_forward_evidence", not forward, tuple(forward), policy.version),
    )


def _quality(e: Evaluation, min_trades: int, policy: ValidationPolicy, where: str) -> list[str]:
    m = e.comparison.strategy
    out = []
    if m.trade_count < min_trades:
        out.append(f"{m.trade_count} trades {where}; at least {min_trades} are needed")
    if m.net_return_pct <= 0:
        out.append(f"lost money {where} after costs ({m.net_return_pct:.2f}%)")
    if m.expectancy is None or m.expectancy <= 0:
        out.append(f"no positive expectancy per trade {where}")
    if m.max_drawdown_pct > policy.max_drawdown_pct:
        out.append(
            f"fell {m.max_drawdown_pct:.1f}% {where}; the limit is {policy.max_drawdown_pct:g}%"
        )
    return out
