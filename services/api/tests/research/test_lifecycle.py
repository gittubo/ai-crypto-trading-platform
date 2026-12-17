"""Invariants of the lifecycle table. These are the promises of CLAUDE.md §2 and §5: a test
failing here means the policy, not just the code, changed."""

from __future__ import annotations

import itertools
from typing import Any

import pytest

from app.auth.service import PrincipalKind
from app.research import registry
from app.research.lifecycle import (
    PROMOTION_PATH,
    RULES,
    Refusal,
    Requirement,
    State,
    decide,
    rule_for,
)
from app.strategies.spec import StrategySpec
from tests.strategies.test_spec import example

EVERYTHING = frozenset(Requirement)
ALL_BUT_LIVE_SWITCH = EVERYTHING - {Requirement.LIVE_TRADING_SUPPORTED}
NEAR_LIVE = {State.APPROVED_FOR_LIVE, State.LIVE}


def _is_promotion(source: State, target: State) -> bool:
    if source is State.PAUSED:
        return target is State.LIVE
    return (
        source in PROMOTION_PATH
        and target in PROMOTION_PATH
        and PROMOTION_PATH.index(target) > PROMOTION_PATH.index(source)
    )


def test_agents_only_work_in_draft_and_research() -> None:
    for rule in RULES:
        if PrincipalKind.AGENT in rule.actors:
            assert {rule.source, rule.target} <= {State.DRAFT, State.RESEARCH}, rule


def test_only_the_owner_approves_or_goes_live_and_must_reauthenticate() -> None:
    near_live = [r for r in RULES if r.target in NEAR_LIVE]
    assert near_live
    for rule in near_live:
        assert rule.actors == {PrincipalKind.OWNER}, rule
        assert Requirement.OWNER_REAUTHENTICATION in rule.requires, rule
        if rule.target is State.LIVE:
            assert Requirement.LIVE_TRADING_SUPPORTED in rule.requires, rule


def test_promotions_need_an_executable_spec_and_each_stage_its_evidence() -> None:
    for rule in RULES:
        if _is_promotion(rule.source, rule.target) and rule.source is not State.DRAFT:
            assert Requirement.EXECUTABLE in rule.requires, rule
    evidence = {
        State.OUT_OF_SAMPLE: Requirement.BACKTEST_EVIDENCE,
        State.WALK_FORWARD: Requirement.OUT_OF_SAMPLE_EVIDENCE,
        State.PAPER_TRADING: Requirement.WALK_FORWARD_EVIDENCE,
        State.ELIGIBLE_FOR_REVIEW: Requirement.PAPER_EVIDENCE,
    }
    for target, needed in evidence.items():
        rules = [r for r in RULES if r.target is target and _is_promotion(r.source, target)]
        assert rules and all(needed in r.requires for r in rules)


def test_reducing_exposure_never_needs_evidence() -> None:
    for rule in RULES:
        if not _is_promotion(rule.source, rule.target):
            assert rule.reduces_exposure, rule
            assert not rule.requires, rule


def test_retired_is_final_and_reachable_from_everywhere_by_the_owner() -> None:
    assert not [r for r in RULES if r.source is State.RETIRED]
    for state in State:
        if state is not State.RETIRED:
            rule = rule_for(state, State.RETIRED)
            assert rule is not None and PrincipalKind.OWNER in rule.actors


def test_live_can_be_paused_by_the_system_without_evidence() -> None:
    assert decide(State.LIVE, State.PAUSED, PrincipalKind.SYSTEM, ()).allowed


def test_decide_matches_the_table_exactly() -> None:
    for source, target, actor in itertools.product(State, State, PrincipalKind):
        rule = rule_for(source, target)
        decision = decide(source, target, actor, EVERYTHING)
        assert decision.allowed == (rule is not None and actor in rule.actors)
        if rule is None:
            assert decision.refusal is Refusal.NO_SUCH_TRANSITION
        elif actor not in rule.actors:
            assert decision.refusal is Refusal.ACTOR_NOT_ALLOWED


def test_missing_requirements_are_named() -> None:
    decision = decide(State.BACKTESTING, State.OUT_OF_SAMPLE, PrincipalKind.OWNER, ())
    assert decision.refusal is Refusal.REQUIREMENTS_UNMET
    assert decision.unmet == (Requirement.BACKTEST_EVIDENCE, Requirement.EXECUTABLE)


def _reachable(actor: PrincipalKind, satisfied: frozenset[Requirement]) -> set[State]:
    seen = {State.DRAFT}
    frontier = [State.DRAFT]
    while frontier:
        source = frontier.pop()
        for target in State:
            if target not in seen and decide(source, target, actor, satisfied).allowed:
                seen.add(target)
                frontier.append(target)
    return seen


@pytest.mark.parametrize("actor", list(PrincipalKind))
def test_live_is_unreachable_while_the_build_disables_live_trading(actor: PrincipalKind) -> None:
    # Even with every piece of evidence and a re-authenticated owner.
    assert State.LIVE not in _reachable(actor, ALL_BUT_LIVE_SWITCH)


def test_without_evidence_research_cannot_get_past_backtesting() -> None:
    have = frozenset({Requirement.EXECUTABLE})
    for actor in PrincipalKind:
        assert _reachable(actor, have) <= {
            State.DRAFT,
            State.RESEARCH,
            State.BACKTESTING,
            State.RETIRED,
        }


def test_the_registry_never_claims_evidence_reauthentication_or_live_support() -> None:
    executable = StrategySpec.model_validate(example())
    unresolved = StrategySpec.model_validate(
        {**example(), "open_questions": [{"path": "entry", "question": "which average?"}]}
    )
    assert registry.satisfied_requirements(executable) == {Requirement.EXECUTABLE}
    assert registry.satisfied_requirements(unresolved) == frozenset()


def test_spec_diff_reports_leaf_changes() -> None:
    old: dict[str, Any] = {"a": {"b": 1, "c": [1, 2]}, "gone": True}
    new: dict[str, Any] = {"a": {"b": 2, "c": [1, 3]}, "added": "x"}
    assert registry.spec_diff(old, new) == [
        {"path": "a.b", "op": "changed", "old": 1, "new": 2},
        {"path": "a.c[1]", "op": "changed", "old": 2, "new": 3},
        {"path": "added", "op": "added", "new": "x"},
        {"path": "gone", "op": "removed", "old": True},
    ]
    assert registry.spec_diff(old, old) == []
    assert registry.spec_diff([1], [1, 2]) == [
        {"path": "$", "op": "changed", "old": [1], "new": [1, 2]}
    ]


@pytest.mark.parametrize("source", [State.APPROVED_FOR_LIVE, State.PAUSED])
def test_every_move_into_live_judges_paper_evidence_again(source: State) -> None:
    # ADR 0011 §9b: an approval given under an earlier policy never carries forward.
    rule = rule_for(source, State.LIVE)
    assert rule is not None
    assert {
        Requirement.PAPER_EVIDENCE,
        Requirement.OWNER_REAUTHENTICATION,
        Requirement.LIVE_TRADING_SUPPORTED,
    } <= rule.requires
