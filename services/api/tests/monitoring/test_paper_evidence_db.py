"""Paper evidence and owner re-authentication in the lifecycle (ADR 0011 §9, §9a), against
PostgreSQL: the two requirements the API proves for one move and grants to the registry.
Paper evidence (policy v3) is judged on entering review, again at approval, and again on
every move into LIVE, always under the current policy: nothing judged earlier carries
forward. Every move records the verdict's policy version and criterion statuses.

The met path is tested with a verdict built from an ``ObservedShortfall``: nothing in paper
trading produces one, so a real paper record never meets v3 (ADR 0011 §9b)."""

from __future__ import annotations

from typing import Any

import pytest

from app.auth.service import Principal, PrincipalKind, Scope
from app.monitoring import evidence
from app.research import registry
from app.research.lifecycle import Requirement, State
from tests.auth.test_auth_api import PASSWORD, _run
from tests.conftest import requires_db
from tests.monitoring.test_drift_db import ENTERED, enter_paper
from tests.monitoring.test_evidence import NOW, OBSERVED, inputs
from tests.research.conftest import REnv
from tests.risk.test_checks import owner_of, unguarded
from tests.risk.test_holds import version_id

pytestmark = requires_db

MOVE = "/strategies/1/versions/1/transitions"
REPORT = "/strategies/1/report"


def move(env: REnv, source: str, target: str, **creds: str) -> Any:
    return env.post(MOVE, {"from_state": source, "to_state": target, "reason": "reviewed"} | creds)


def fresh(env: REnv) -> dict[str, str]:
    step, code = env._fresh_code()
    env._used = step  # spent once the server accepts it
    return {"password": PASSWORD, "totp_code": code}


def force_state(env: REnv, state: str) -> None:
    unguarded(
        env,
        "strategy_versions",
        "UPDATE strategy_versions SET state = :s WHERE id = :v",
        s=state,
        v=version_id(env),
    )


def last_audit(env: REnv, action: str) -> dict[str, Any]:
    return dict(
        env.sql(
            "SELECT payload FROM audit_events WHERE action = :a ORDER BY id DESC LIMIT 1",
            a=action,
        ).scalar_one()
    )


def state_of(env: REnv) -> str:
    return str(
        env.sql("SELECT state FROM strategy_versions WHERE id = :v", v=version_id(env)).scalar()
    )


def test_the_verdict_is_read_from_the_paper_record(ready: REnv) -> None:
    enter_paper(ready)
    body = ready.as_owner().get("/strategies/1/versions/1/paper-evidence").json()
    assert body["met"] is False and body["basis"] == "simulated (paper)"
    assert body["since"] == ENTERED.isoformat() and body["closed_trades"] == 0
    assert any("closed paper trades" in r for r in body["reasons"])
    assert body["policy_version"] == evidence.DEFAULT_PAPER_POLICY.version


def test_review_needs_paper_evidence_and_the_refusal_says_why(ready: REnv) -> None:
    enter_paper(ready)
    refused = move(ready.as_owner(), "paper_trading", "eligible_for_review")
    assert refused.status_code == 409, refused.text
    detail = refused.json()["detail"]
    assert [u["requirement"] for u in detail["unmet"]] == ["paper_evidence"]
    assert detail["paper_evidence"]["met"] is False and detail["paper_evidence"]["reasons"]
    assert state_of(ready) == "paper_trading"
    refusal = last_audit(ready, "strategy.transition_refused")
    assert refusal["unmet"] == ["paper_evidence"]
    judged = refusal["paper_evidence"]
    assert judged["policy_version"] == evidence.DEFAULT_PAPER_POLICY.version == "3"
    assert judged["met"] is False and judged["criteria"]["execution_shortfall"] == "unmeasured"


def met_verdict() -> evidence.PaperVerdict:
    verdict = evidence.assess(inputs(observed=OBSERVED), now=NOW)
    assert verdict.met
    return verdict


def judged_met(monkeypatch: pytest.MonkeyPatch) -> None:
    async def judged(*_: Any, **__: Any) -> evidence.PaperVerdict:
        return met_verdict()

    async def judged_all(_: Any, ids: list[int], **__: Any) -> dict[int, evidence.PaperVerdict]:
        return {i: met_verdict() for i in ids}

    monkeypatch.setattr(evidence, "paper_evidence", judged)  # as the API calls it
    monkeypatch.setattr(evidence, "paper_evidence_all", judged_all)


def test_met_paper_evidence_lets_the_version_be_reviewed(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    judged_met(monkeypatch)
    moved = move(ready.as_owner(), "paper_trading", "eligible_for_review")
    assert moved.status_code == 200, moved.text
    assert moved.json()["state"] == "eligible_for_review"
    moved_audit = last_audit(ready, "strategy.transitioned")
    assert moved_audit["granted"] == ["paper_evidence"]
    assert moved_audit["paper_evidence"]["policy_version"] == "3"
    assert moved_audit["paper_evidence"]["met"] is True


def test_approval_rechecks_paper_evidence_on_the_record_as_it_stands(ready: REnv) -> None:
    # Eligible for review, but the paper record does not meet policy v3: re-authenticated
    # (granted at the registry, as a second fresh code can fall outside the TOTP window),
    # approval is still refused for paper evidence alone.
    enter_paper(ready)
    force_state(ready, "eligible_for_review")
    owner = ready.as_owner()
    bare = move(owner, "eligible_for_review", "approved_for_live")
    assert bare.status_code == 409, bare.text
    detail = bare.json()["detail"]
    assert [u["requirement"] for u in detail["unmet"]] == [
        "owner_reauthentication",
        "paper_evidence",
    ]
    assert detail["paper_evidence"]["met"] is False
    assert detail["paper_evidence"]["policy_version"] == "3"

    outcome = _run(
        lambda c: registry.transition(
            c,
            owner_of(ready),
            strategy_id=1,
            number=1,
            from_state=State.ELIGIBLE_FOR_REVIEW,
            to_state=State.APPROVED_FOR_LIVE,
            reason="t",
            granted=frozenset({Requirement.OWNER_REAUTHENTICATION}),
        ),
        ready.url,
    )
    assert not outcome.decision.allowed
    assert outcome.decision.unmet == (Requirement.PAPER_EVIDENCE,)
    assert state_of(ready) == "eligible_for_review"


def test_approval_needs_the_owner_re_authenticated_and_live_stays_shut(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    judged_met(monkeypatch)
    force_state(ready, "eligible_for_review")
    owner = ready.as_owner()

    bare = move(owner, "eligible_for_review", "approved_for_live")
    assert bare.status_code == 409, bare.text
    assert [u["requirement"] for u in bare.json()["detail"]["unmet"]] == ["owner_reauthentication"]
    wrong = move(
        owner, "eligible_for_review", "approved_for_live", password="wrong", totp_code="000000"
    )
    assert wrong.status_code == 403, wrong.text
    assert state_of(ready) == "eligible_for_review"

    approved = move(owner, "eligible_for_review", "approved_for_live", **fresh(owner))
    assert approved.status_code == 200, approved.text
    assert state_of(ready) == "approved_for_live"
    assert last_audit(ready, "strategy.transitioned")["granted"] == [
        "owner_reauthentication",
        "paper_evidence",
    ]

    live = move(owner, "approved_for_live", "live")
    assert live.status_code == 409, live.text
    # Paper evidence is judged again (met here) and recorded; live stays shut regardless.
    assert {u["requirement"] for u in live.json()["detail"]["unmet"]} == {
        "owner_reauthentication",
        "live_trading_supported",
    }
    assert last_audit(ready, "strategy.transition_refused")["paper_evidence"]["met"] is True
    # Even re-authenticated, live stays shut. Granted at the registry, because a second
    # fresh code so soon can fall outside the server's TOTP window.
    outcome = _run(
        lambda c: registry.transition(
            c,
            owner_of(ready),
            strategy_id=1,
            number=1,
            from_state=State.APPROVED_FOR_LIVE,
            to_state=State.LIVE,
            reason="t",
            granted=frozenset({Requirement.OWNER_REAUTHENTICATION}),
        ),
        ready.url,
    )
    assert not outcome.decision.allowed
    assert set(outcome.decision.unmet) == {
        Requirement.PAPER_EVIDENCE,
        Requirement.LIVE_TRADING_SUPPORTED,
    }
    assert state_of(ready) == "approved_for_live"


def test_an_existing_approval_is_judged_again_under_the_current_policy(ready: REnv) -> None:
    # As if approved under an earlier policy: the move to LIVE judges the paper record
    # afresh under v3, which it does not meet, and nothing earlier is carried forward.
    enter_paper(ready)
    force_state(ready, "approved_for_live")
    owner = ready.as_owner()
    live = move(owner, "approved_for_live", "live", **fresh(owner))
    assert live.status_code == 409, live.text
    detail = live.json()["detail"]
    assert {u["requirement"] for u in detail["unmet"]} == {
        "paper_evidence",
        "live_trading_supported",
    }
    assert detail["paper_evidence"]["policy_version"] == "3"
    judged = last_audit(ready, "strategy.transition_refused")["paper_evidence"]
    assert judged["met"] is False and judged["criteria"]["execution_shortfall"] == "unmeasured"
    assert state_of(ready) == "approved_for_live"


def test_an_agent_can_neither_approve_nor_be_granted_anything(ready: REnv) -> None:
    force_state(ready, "eligible_for_review")
    agent = ready.as_agent(Scope.STRATEGIES_READ, Scope.STRATEGIES_WRITE)
    refused = move(
        agent, "eligible_for_review", "approved_for_live", password=PASSWORD, totp_code="000000"
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["refusal"] == "actor_not_allowed"
    assert state_of(ready) == "eligible_for_review"


def test_the_registry_grants_only_the_two_requirements_and_reauth_only_to_the_owner(
    ready: REnv,
) -> None:
    force_state(ready, "eligible_for_review")
    owner = owner_of(ready)

    def attempt(who: Principal, granted: frozenset[Requirement]) -> Any:
        return _run(
            lambda c: registry.transition(
                c,
                who,
                strategy_id=1,
                number=1,
                from_state=State.ELIGIBLE_FOR_REVIEW,
                to_state=State.APPROVED_FOR_LIVE,
                reason="t",
                granted=granted,
            ),
            ready.url,
        )

    with pytest.raises(ValueError, match="only paper evidence"):
        attempt(owner, frozenset({Requirement.LIVE_TRADING_SUPPORTED}))
    system = Principal(id=owner.id, kind=PrincipalKind.SYSTEM, name="pipeline", scopes=frozenset())
    with pytest.raises(ValueError, match="only the owner"):
        attempt(system, frozenset({Requirement.OWNER_REAUTHENTICATION}))
    assert state_of(ready) == "eligible_for_review"


def test_the_report_shows_paper_evidence_while_paper_trading_and_in_review(
    ready: REnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    enter_paper(ready)
    owner = ready.as_owner()
    paper = owner.get(REPORT).json()["versions"][0]
    assert paper["paper_evidence"]["met"] is False
    (review,) = [s for s in paper["next_steps"] if s["to_state"] == "eligible_for_review"]
    assert not review["allowed"] and not review["reauthenticate"]

    force_state(ready, "eligible_for_review")
    eligible = owner.get(REPORT).json()["versions"][0]
    assert eligible["paper_evidence"]["met"] is False
    (approve,) = [s for s in eligible["next_steps"] if s["to_state"] == "approved_for_live"]
    # Credentials alone would not do: the evidence is unmet, so none are asked for.
    assert not approve["reauthenticate"] and not approve["allowed"]

    judged_met(monkeypatch)
    eligible = owner.get(REPORT).json()["versions"][0]
    assert eligible["paper_evidence"]["met"] is True
    (approve,) = [s for s in eligible["next_steps"] if s["to_state"] == "approved_for_live"]
    assert approve["reauthenticate"] and not approve["allowed"]
