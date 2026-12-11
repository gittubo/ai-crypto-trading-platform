"""Chronological validation: the holdout stays unseen until the choice is made, every run
counts as a trial, and the policy names every unmet condition."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from app.quant.backtest import CostModel
from app.quant.validation import (
    DEFAULT_POLICY,
    Evaluation,
    SplitReport,
    ValidationPolicy,
    WalkForwardReport,
    assess,
    bind,
    parameter_grid,
    run_window,
    split_validation,
    walk_forward,
)
from app.strategies.evaluate import Bar
from tests.quant.test_backtest import CROSS_SPEC, lcg_bars

SPACE = {"entry.left.period": [3, 5], "exit.stop_loss.multiple": ["1.5", "2.5"]}
BARS = lcg_bars(1500)
OTHER = lcg_bars(1500, seed=7)  # the same times, different prices


def spliced(head: list[Bar], tail: list[Bar], at: int) -> list[Bar]:
    return head[:at] + tail[at:]


# --- parameters ---------------------------------------------------------------------------


def test_the_grid_is_every_combination_in_a_fixed_order() -> None:
    assert parameter_grid(None) == [{}]
    assert parameter_grid({"b": [1, 2], "a": ["0.5"]}) == [
        {"a": "0.5", "b": 1},
        {"a": "0.5", "b": 2},
    ]
    assert len(parameter_grid(SPACE)) == 4


@pytest.mark.parametrize(
    ("space", "message"),
    [
        ({"a": 3}, "non-empty list"),
        ({"a": []}, "non-empty list"),
        ({"a": [True]}, "numbers"),
        ({"a": [{"x": 1}]}, "numbers"),
        ({"a": [1, 1]}, "repeat"),
        ({"a": list(range(30)), "b": list(range(30))}, "limit is 500"),
    ],
)
def test_a_malformed_grid_is_refused(space: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parameter_grid(space)


def test_bind_changes_only_the_named_numeric_leaves() -> None:
    bound = bind(CROSS_SPEC, {"entry.left.period": 5, "exit.stop_loss.multiple": "2.5"})
    data, original = bound.model_dump(mode="json"), CROSS_SPEC.model_dump(mode="json")
    assert data["entry"]["left"]["period"] == 5
    assert data["exit"]["stop_loss"]["multiple"] == "2.5"
    data["entry"]["left"]["period"] = 3
    data["exit"]["stop_loss"]["multiple"] = "1.5"
    assert data == original
    assert CROSS_SPEC.model_dump(mode="json") == original  # the input is untouched


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"sizing.fraction": "1"}, "only entry and exit"),
        ({"market.timeframe": "4h"}, "only entry and exit"),
        ({"entry.left.window": 5}, "no such parameter"),
        ({"exit.exit_when.right.of.of.field": 1}, "not a numeric parameter"),
        ({"entry.kind": 1}, "not a numeric parameter"),
        ({"entry.left.period": 2.5}, "whole number"),
        ({"exit.stop_loss.multiple": "abc"}, "not a number"),
        ({"entry.left.period": 0}, "invalid spec"),
    ],
)
def test_bind_refuses_anything_but_a_valid_numeric_parameter(
    params: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        bind(CROSS_SPEC, params)


# --- windows ------------------------------------------------------------------------------


def test_a_window_reads_earlier_bars_only_as_warm_up() -> None:
    start, end, costs = 900, 1200, CostModel()
    result = run_window(CROSS_SPEC, BARS, start, end, costs)
    assert len(result.equity) == len(result.in_position) == end - start
    assert result.trades and all(t.entry_index >= 1 for t in result.trades)  # nothing carried in
    # Bars before the warm-up can be anything: the window's result does not move.
    early = start - CROSS_SPEC.warmup_bars
    assert run_window(CROSS_SPEC, spliced(OTHER, BARS, early), start, end, costs) == result


def test_the_choice_and_in_sample_results_never_see_the_holdout() -> None:
    report = split_validation(CROSS_SPEC, BARS, SPACE)
    assert report.split_index == 1050
    changed = split_validation(CROSS_SPEC, spliced(BARS, OTHER, report.split_index), SPACE)
    assert changed.in_sample == report.in_sample
    assert changed.chosen == report.chosen
    assert changed.out_of_sample != report.out_of_sample  # the holdout itself did change


def test_the_holdout_result_ignores_bars_before_its_warm_up() -> None:
    report = split_validation(CROSS_SPEC, BARS, SPACE)
    assert report.chosen is not None and report.out_of_sample is not None
    warmup = bind(CROSS_SPEC, report.chosen.params).warmup_bars
    # Change only in-sample bars before the warm-up, keeping the same choice.
    edited = spliced(OTHER, BARS, report.split_index - warmup)
    again = split_validation(CROSS_SPEC, edited, {k: [v] for k, v in report.chosen.params.items()})
    assert again.out_of_sample is not None
    assert again.out_of_sample.comparison == report.out_of_sample.comparison


def test_the_chosen_configuration_is_the_best_eligible_in_sample() -> None:
    report = split_validation(CROSS_SPEC, BARS, SPACE)
    best = max(report.in_sample, key=lambda e: e.comparison.strategy.net_return_pct)
    assert report.chosen == best
    assert report.out_of_sample is not None
    assert report.out_of_sample.params == best.params
    assert report.out_of_sample.segment == "out_of_sample"
    assert {e.segment for e in report.in_sample} == {"in_sample"}
    assert report.trials == 5
    assert "best of 4 configurations" in report.caveats[0]


def test_with_too_few_trades_nothing_is_chosen_and_the_holdout_is_unused() -> None:
    strict = ValidationPolicy(min_trades_in_sample=10_000)
    report = split_validation(CROSS_SPEC, BARS, SPACE, policy=strict)
    assert report.chosen is None and report.out_of_sample is None
    assert report.trials == 4
    assert any("holdout was not used" in c for c in report.caveats)
    # Nothing was chosen, so there is no in-sample result to call biased.
    assert not any("best of" in c for c in report.caveats)


def test_too_few_bars_for_the_warm_up_is_refused() -> None:
    with pytest.raises(ValueError, match="too few bars"):
        split_validation(CROSS_SPEC, BARS[:12], SPACE)


def test_each_fold_chooses_on_earlier_bars_and_tests_the_next_window() -> None:
    report = walk_forward(CROSS_SPEC, BARS, SPACE)
    windows = [(f.test.start, f.test.end) for f in report.folds if f.test]
    assert windows == [(600, 825), (825, 1050), (1050, 1275), (1275, 1500)]
    assert all(f.chosen is not None and f.chosen.end == f.train_end for f in report.folds)
    assert report.trials == 4 * (4 + 1)
    # Changing every bar after the first fold's training window leaves its choice alone.
    first = report.folds[0]
    changed = walk_forward(CROSS_SPEC, spliced(BARS, OTHER, first.train_end), SPACE)
    assert changed.folds[0].chosen == first.chosen
    assert changed.folds[0].test != first.test


# --- the policy ---------------------------------------------------------------------------


def test_the_policy_is_frozen_and_versioned() -> None:
    assert DEFAULT_POLICY.version == "1"
    with pytest.raises(dataclasses.FrozenInstanceError):
        DEFAULT_POLICY.min_trades_in_sample = 1  # type: ignore[misc]


def improved(e: Evaluation | None, **changes: Any) -> Evaluation:
    assert e is not None
    good = {"trade_count": 40, "net_return_pct": 8.0, "expectancy": 2.0, "max_drawdown_pct": 10.0}
    strategy = dataclasses.replace(e.comparison.strategy, **(good | changes))
    return dataclasses.replace(e, comparison=dataclasses.replace(e.comparison, strategy=strategy))


def passing() -> tuple[SplitReport, WalkForwardReport]:
    split = split_validation(CROSS_SPEC, BARS, SPACE)
    split = dataclasses.replace(
        split,
        chosen=improved(split.chosen),
        out_of_sample=improved(split.out_of_sample, trade_count=20),
        profitable_grid_fraction=0.75,
    )
    walk = walk_forward(CROSS_SPEC, BARS, SPACE)
    folds = tuple(dataclasses.replace(f, test=improved(f.test, trade_count=10)) for f in walk.folds)
    walk = dataclasses.replace(
        walk, folds=folds, stitched_return_pct=12.0, test_trades=40, profitable_fold_fraction=0.75
    )
    return split, walk


def test_evidence_that_meets_every_threshold_is_accepted() -> None:
    split, walk = passing()
    verdicts = assess(split, walk)
    assert [v.requirement for v in verdicts] == [
        "backtest_evidence",
        "out_of_sample_evidence",
        "walk_forward_evidence",
    ]
    assert all(v.satisfied and not v.reasons and v.policy_version == "1" for v in verdicts)


@pytest.mark.parametrize(
    ("change", "requirement", "reason"),
    [
        ({"chosen": {"trade_count": 29}}, "backtest_evidence", "29 trades in sample"),
        ({"chosen": {"net_return_pct": 0.0}}, "backtest_evidence", "lost money in sample"),
        ({"chosen": {"expectancy": None}}, "backtest_evidence", "no positive expectancy"),
        ({"chosen": {"max_drawdown_pct": 36.0}}, "backtest_evidence", "fell 36.0% in sample"),
        ({"profitable_grid_fraction": 0.25}, "backtest_evidence", "only 25% of configurations"),
        ({"out_of_sample": {"trade_count": 14}}, "out_of_sample_evidence", "14 trades out of"),
        ({"out_of_sample": {"net_return_pct": -1.0}}, "out_of_sample_evidence", "lost money out"),
        ({"test_trades": 29}, "walk_forward_evidence", "29 trades across"),
        ({"stitched_return_pct": 0.0}, "walk_forward_evidence", "together lost money"),
        ({"profitable_fold_fraction": 0.5}, "walk_forward_evidence", "only 50% of test windows"),
        ({"fold_drawdown": 40.0}, "walk_forward_evidence", "a test window fell 40.0%"),
    ],
)
def test_each_unmet_condition_fails_its_requirement_alone(
    change: dict[str, Any], requirement: str, reason: str
) -> None:
    split, walk = passing()
    for key, value in change.items():
        if key == "chosen":
            split = dataclasses.replace(split, chosen=improved(split.chosen, **value))
        elif key == "out_of_sample":
            split = dataclasses.replace(split, out_of_sample=improved(split.out_of_sample, **value))
        elif key == "profitable_grid_fraction":
            split = dataclasses.replace(split, profitable_grid_fraction=value)
        elif key == "fold_drawdown":
            last = dataclasses.replace(
                walk.folds[-1], test=improved(walk.folds[-1].test, max_drawdown_pct=value)
            )
            walk = dataclasses.replace(walk, folds=(*walk.folds[:-1], last))
        else:
            walk = dataclasses.replace(walk, **{key: value})
    verdicts = {v.requirement: v for v in assess(split, walk)}
    failed = verdicts.pop(requirement)  # type: ignore[call-overload]
    assert not failed.satisfied
    assert any(reason in r for r in failed.reasons), failed.reasons
    assert all(v.satisfied for v in verdicts.values())


def test_a_single_configuration_skips_the_sensitivity_check_and_missing_runs_fail() -> None:
    split, _ = passing()
    alone = dataclasses.replace(split, in_sample=split.in_sample[:1], profitable_grid_fraction=0)
    backtest, holdout, forward = assess(alone, None)
    assert backtest.satisfied and holdout.satisfied
    assert not forward.satisfied and forward.reasons == ("there is no walk-forward run",)
    unrun = dataclasses.replace(split, chosen=None, out_of_sample=None)
    backtest, holdout, _ = assess(unrun, None)
    assert not backtest.satisfied and holdout.reasons == ("the holdout was not run",)


def test_a_report_from_another_policy_version_is_refused() -> None:
    split, walk = passing()
    with pytest.raises(ValueError, match="different policy version"):
        assess(split, walk, ValidationPolicy(version="2"))


# --- regression ---------------------------------------------------------------------------


def test_the_fixture_validates_reproducibly_and_fails_every_requirement() -> None:
    split = split_validation(CROSS_SPEC, BARS, SPACE)
    walk = walk_forward(CROSS_SPEC, BARS, SPACE)
    assert split.chosen is not None and split.out_of_sample is not None
    assert split.chosen.params == {"entry.left.period": 5, "exit.stop_loss.multiple": "2.5"}
    assert split.out_of_sample.comparison.strategy.trade_count == 31
    assert split.out_of_sample.comparison.strategy.net_return_pct == pytest.approx(-17.6784, 1e-4)
    assert walk.test_trades == 61
    assert walk.stitched_return_pct == pytest.approx(-27.262593, 1e-6)
    assert walk.trials == 20
    assert not any(v.satisfied for v in assess(split, walk))
