"""The strategy lifecycle policy: one table of allowed transitions (ADR 0006 §5).

Every transition that is not a row of ``RULES`` is refused. A row names who may take it and
what must be true first. The table is deterministic data: no agent, model, request or
database row can add to it, and the invariants it must keep are pinned by tests.

Two principles shape it:

- Moving towards live needs evidence; moving away from live (back to research, pausing,
  retiring) never does, so reducing exposure is never blocked by missing paperwork.
- Agents work only in DRAFT and RESEARCH. Only the owner approves for live, and going live
  is refused while the build does not support live trading.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from app.auth.service import PrincipalKind


class State(StrEnum):
    DRAFT = "draft"
    RESEARCH = "research"
    BACKTESTING = "backtesting"
    OUT_OF_SAMPLE = "out_of_sample"
    WALK_FORWARD = "walk_forward"
    PAPER_TRADING = "paper_trading"
    ELIGIBLE_FOR_REVIEW = "eligible_for_review"
    APPROVED_FOR_LIVE = "approved_for_live"
    LIVE = "live"
    PAUSED = "paused"
    RETIRED = "retired"


# The promotion path, from furthest from live to live.
PROMOTION_PATH: Final = (
    State.DRAFT,
    State.RESEARCH,
    State.BACKTESTING,
    State.OUT_OF_SAMPLE,
    State.WALK_FORWARD,
    State.PAPER_TRADING,
    State.ELIGIBLE_FOR_REVIEW,
    State.APPROVED_FOR_LIVE,
    State.LIVE,
)


class Requirement(StrEnum):
    EXECUTABLE = "executable"
    BACKTEST_EVIDENCE = "backtest_evidence"
    OUT_OF_SAMPLE_EVIDENCE = "out_of_sample_evidence"
    WALK_FORWARD_EVIDENCE = "walk_forward_evidence"
    PAPER_EVIDENCE = "paper_evidence"
    OWNER_REAUTHENTICATION = "owner_reauthentication"
    LIVE_TRADING_SUPPORTED = "live_trading_supported"


EXPLANATIONS: Final[dict[Requirement, str]] = {
    Requirement.EXECUTABLE: "the spec has open questions; resolve them in a new version",
    Requirement.BACKTEST_EVIDENCE: "the latest backtest must meet the in-sample policy",
    Requirement.OUT_OF_SAMPLE_EVIDENCE: "the latest backtest must meet the out-of-sample policy",
    Requirement.WALK_FORWARD_EVIDENCE: "the latest backtest must meet the walk-forward policy",
    Requirement.PAPER_EVIDENCE: (
        "needs forward paper-trading results that meet the paper evidence policy (v2), "
        "judged on the record as it stands at this step"
    ),
    Requirement.OWNER_REAUTHENTICATION: (
        "needs the owner to re-authenticate (password and a fresh TOTP code) for this step"
    ),
    Requirement.LIVE_TRADING_SUPPORTED: (
        "live trading is disabled in this build until the Milestone 9 readiness review"
    ),
}

OWNER: Final = frozenset({PrincipalKind.OWNER})
OWNER_OR_AGENT: Final = frozenset({PrincipalKind.OWNER, PrincipalKind.AGENT})
OWNER_OR_SYSTEM: Final = frozenset({PrincipalKind.OWNER, PrincipalKind.SYSTEM})


@dataclass(frozen=True, slots=True)
class Rule:
    source: State
    target: State
    actors: frozenset[PrincipalKind]
    requires: frozenset[Requirement] = frozenset()

    @property
    def reduces_exposure(self) -> bool:
        return self.target in (State.DRAFT, State.RESEARCH, State.PAUSED, State.RETIRED) or (
            self.source is State.APPROVED_FOR_LIVE and self.target is State.ELIGIBLE_FOR_REVIEW
        )


def _req(*items: Requirement) -> frozenset[Requirement]:
    return frozenset({Requirement.EXECUTABLE, *items})


# Every move into LIVE judges paper evidence again, under the policy current then (ADR
# 0011 §9b): an earlier approval never carries forward. LIVE_TRADING_SUPPORTED keeps these
# moves shut in this build; going live itself is M9.
_GO_LIVE = _req(
    Requirement.OWNER_REAUTHENTICATION,
    Requirement.PAPER_EVIDENCE,
    Requirement.LIVE_TRADING_SUPPORTED,
)

_PROMOTIONS: Final = (
    Rule(State.DRAFT, State.RESEARCH, OWNER_OR_AGENT),
    Rule(State.RESEARCH, State.BACKTESTING, OWNER_OR_SYSTEM, _req()),
    Rule(
        State.BACKTESTING,
        State.OUT_OF_SAMPLE,
        OWNER_OR_SYSTEM,
        _req(Requirement.BACKTEST_EVIDENCE),
    ),
    Rule(
        State.OUT_OF_SAMPLE,
        State.WALK_FORWARD,
        OWNER_OR_SYSTEM,
        _req(Requirement.OUT_OF_SAMPLE_EVIDENCE),
    ),
    Rule(
        State.WALK_FORWARD,
        State.PAPER_TRADING,
        OWNER_OR_SYSTEM,
        _req(Requirement.WALK_FORWARD_EVIDENCE),
    ),
    Rule(
        State.PAPER_TRADING,
        State.ELIGIBLE_FOR_REVIEW,
        OWNER_OR_SYSTEM,
        _req(Requirement.PAPER_EVIDENCE),
    ),
    # Paper evidence is judged again at approval, on the record as it stands then
    # (paper evidence v2, ADR 0011 §9a): a version that kept trading on paper after it
    # became eligible may no longer meet it.
    Rule(
        State.ELIGIBLE_FOR_REVIEW,
        State.APPROVED_FOR_LIVE,
        OWNER,
        _req(Requirement.PAPER_EVIDENCE, Requirement.OWNER_REAUTHENTICATION),
    ),
    Rule(State.APPROVED_FOR_LIVE, State.LIVE, OWNER, _GO_LIVE),
    Rule(State.PAUSED, State.LIVE, OWNER, _GO_LIVE),
)

_REDUCTIONS: Final = (
    Rule(State.RESEARCH, State.DRAFT, OWNER_OR_AGENT),
    *(
        Rule(source, State.RESEARCH, OWNER_OR_SYSTEM)
        for source in (
            State.BACKTESTING,
            State.OUT_OF_SAMPLE,
            State.WALK_FORWARD,
            State.PAPER_TRADING,
            State.ELIGIBLE_FOR_REVIEW,
            State.APPROVED_FOR_LIVE,
            State.PAUSED,
        )
    ),
    Rule(State.APPROVED_FOR_LIVE, State.ELIGIBLE_FOR_REVIEW, OWNER),
    Rule(State.LIVE, State.PAUSED, OWNER_OR_SYSTEM),
    *(Rule(source, State.RETIRED, OWNER) for source in State if source is not State.RETIRED),
)

RULES: Final[tuple[Rule, ...]] = (*_PROMOTIONS, *_REDUCTIONS)
_BY_EDGE: Final = {(r.source, r.target): r for r in RULES}
if len(_BY_EDGE) != len(RULES):  # pragma: no cover
    raise RuntimeError("duplicate transition rule")


class Refusal(StrEnum):
    NO_SUCH_TRANSITION = "no_such_transition"
    ACTOR_NOT_ALLOWED = "actor_not_allowed"
    REQUIREMENTS_UNMET = "requirements_unmet"
    ENTRIES_CLOSED = "entries_closed"


TRADING_STATES: Final = frozenset(
    {State.PAPER_TRADING, State.ELIGIBLE_FOR_REVIEW, State.APPROVED_FOR_LIVE, State.LIVE}
)


def needs_open_entries(source: State, target: State, *, paused: bool) -> bool:
    """Whether the move is refused while the version's account may open no position (A17-c,
    T116): any move into a state that trades. On a ``paused`` account, whose versions may be
    there already, stepping back from approval stays allowed. Mirrors migration 0040."""
    if target not in TRADING_STATES:
        return False
    steps_back = source in (State.APPROVED_FOR_LIVE, State.LIVE) and target is not State.LIVE
    return not (paused and steps_back)


def rule_for(source: State, target: State) -> Rule | None:
    return _BY_EDGE.get((source, target))


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    refusal: Refusal | None = None
    reason: str | None = None
    unmet: tuple[Requirement, ...] = ()


def decide(
    source: State, target: State, actor: PrincipalKind, satisfied: Iterable[Requirement]
) -> Decision:
    """Whether ``actor`` may move a version from ``source`` to ``target`` now."""
    rule = rule_for(source, target)
    if rule is None:
        return Decision(
            False,
            Refusal.NO_SUCH_TRANSITION,
            f"no transition from {source.value} to {target.value}",
        )
    if actor not in rule.actors:
        return Decision(
            False,
            Refusal.ACTOR_NOT_ALLOWED,
            f"{actor.value} may not move {source.value} to {target.value}",
        )
    unmet = tuple(sorted(rule.requires - frozenset(satisfied)))
    if unmet:
        return Decision(False, Refusal.REQUIREMENTS_UNMET, "requirements not met", unmet)
    return Decision(True)
