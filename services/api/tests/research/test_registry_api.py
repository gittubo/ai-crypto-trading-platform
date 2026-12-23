"""Registry and lifecycle through the API, and the database guarantees behind them."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.auth.service import Scope
from tests.auth.test_auth_api import OWNER
from tests.conftest import requires_db
from tests.research.conftest import REnv, bind_to_legacy
from tests.strategies.test_spec import example

pytestmark = requires_db


def _faster(spec: dict[str, Any], period: int) -> dict[str, Any]:
    changed = copy.deepcopy(spec)
    changed["entry"]["left"]["period"] = period
    return changed


def test_versions_are_numbered_diffed_and_deduplicated(renv: REnv) -> None:
    renv.as_owner()
    first = renv.create()
    assert first.status_code == 201, first.text
    body = first.json()
    assert (body["number"], body["state"], body["parent_number"]) == (1, "draft", None)
    assert body["executable"] and body["warmup_bars"] == 50 and body["diff"] == []

    assert renv.create().status_code == 409  # name taken
    same = renv.post("/strategies/1/versions", {"spec": example(), "rationale": "again"})
    assert same.status_code == 409  # identical spec

    # Same meaning, different spelling: still identical.
    respelled = example()
    respelled["sizing"]["fraction"] = "0.1000"
    assert (
        renv.post("/strategies/1/versions", {"spec": respelled, "rationale": "x"}).status_code
        == 409
    )

    second = renv.post(
        "/strategies/1/versions", {"spec": _faster(example(), 10), "rationale": "faster"}
    )
    assert second.status_code == 201, second.text
    assert second.json()["parent_number"] == 1 and second.json()["number"] == 2
    assert second.json()["diff"] == [
        {"path": "entry.left.period", "op": "changed", "old": 20, "new": 10}
    ]
    third = renv.post(
        "/strategies/1/versions",
        {"spec": _faster(example(), 15), "rationale": "branch from v1", "parent_number": 1},
    )
    assert third.json()["parent_number"] == 1 and third.json()["number"] == 3
    assert (
        renv.post(
            "/strategies/1/versions",
            {"spec": _faster(example(), 5), "rationale": "x", "parent_number": 9},
        ).status_code
        == 404
    )

    listed = renv.get("/strategies").json()
    assert [(s["name"], s["latest_number"], s["latest_state"]) for s in listed] == [
        ("SMA cross", 3, "draft")
    ]
    assert [v["number"] for v in renv.get("/strategies/1/versions").json()] == [1, 2, 3]
    assert renv.get("/strategies/1/versions/4").status_code == 404
    assert renv.get("/strategies/2").status_code == 404
    assert renv.audit_actions().count("strategy.version_created") == 3


def test_free_text_rules_are_refused_and_nothing_is_stored(renv: REnv) -> None:
    renv.as_owner()
    spec = example()
    spec["entry"] = {"kind": "text", "rule": "buy the dip"}
    assert renv.create(spec=spec).status_code == 422
    assert renv.sql("SELECT count(*) FROM strategies").scalar_one() == 0


def test_lifecycle_moves_are_audited_and_evidence_gates_fail_closed(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    assert renv.move(1, "draft", "research").json()["state"] == "research"
    assert renv.move(1, "draft", "research").status_code == 409  # stale: it is in research now
    assert renv.move(1, "research", "backtesting").json()["state"] == "backtesting"

    refused = renv.move(1, "backtesting", "out_of_sample")
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["refusal"] == "requirements_unmet"
    assert [u["requirement"] for u in detail["unmet"]] == ["backtest_evidence"]

    assert renv.move(1, "backtesting", "live").json()["detail"]["refusal"] == "no_such_transition"
    assert renv.move(1, "backtesting", "research").json()["state"] == "research"
    assert renv.move(1, "research", "retired").json()["state"] == "retired"
    assert renv.move(1, "retired", "research").status_code == 409

    history = renv.get("/strategies/1/versions/1/transitions").json()
    assert [(h["from_state"], h["to_state"]) for h in history] == [
        ("draft", "research"),
        ("research", "backtesting"),
        ("backtesting", "research"),
        ("research", "retired"),
    ]
    assert all(h["created_by"] == OWNER for h in history)
    actions = renv.audit_actions()
    assert actions.count("strategy.transitioned") == 4
    assert actions.count("strategy.transition_refused") == 3  # unmet, no rule, retired


def test_open_questions_keep_a_version_in_research(renv: REnv) -> None:
    renv.as_owner()
    spec = {**example(), "open_questions": [{"path": "exit", "question": "trail the stop?"}]}
    assert renv.create(spec=spec).json()["executable"] is False
    renv.move(1, "draft", "research")
    refused = renv.move(1, "research", "backtesting")
    assert [u["requirement"] for u in refused.json()["detail"]["unmet"]] == ["executable"]


def test_agents_draft_and_research_but_cannot_promote(renv: REnv) -> None:
    renv.as_agent(Scope.STRATEGIES_READ, Scope.STRATEGIES_WRITE)
    created = renv.create()
    assert created.status_code == 201 and created.json()["created_by"] == "researcher"
    assert renv.move(1, "draft", "research").status_code == 200
    for target in ("backtesting", "retired"):
        refused = renv.move(1, "research", target)
        assert refused.status_code == 403
        assert refused.json()["detail"]["refusal"] == "actor_not_allowed"
    assert renv.get("/strategies/1/versions/1").json()["state"] == "research"
    assert renv.audit_actions().count("strategy.transition_refused") == 2


def test_scopes_and_authentication_are_required(renv: REnv) -> None:
    assert renv.client.get("/strategies").status_code == 401
    renv.as_agent(Scope.STRATEGIES_READ)
    assert renv.get("/strategies").status_code == 200
    assert renv.get("/strategies/lifecycle").status_code == 200
    assert renv.create().status_code == 403
    renv.as_agent(Scope.KNOWLEDGE_READ)
    assert renv.get("/strategies").status_code == 403


def test_approval_needs_reauthentication_even_from_a_tampered_state(renv: REnv) -> None:
    # Force a version to ELIGIBLE_FOR_REVIEW the only way the database allows: with a
    # matching transition record. The policy still refuses approval and live: it rechecks
    # the paper evidence (none here) and asks for the owner's credentials.
    renv.as_owner()
    renv.create()
    bind_to_legacy(renv)
    renv.sql(
        "INSERT INTO strategy_transitions (version_id, from_state, to_state, reason, created_by) "
        "VALUES (1, 'draft', 'eligible_for_review', 'test setup', 1)"
    )
    renv.sql("UPDATE strategy_versions SET state = 'eligible_for_review' WHERE id = 1")
    refused = renv.move(1, "eligible_for_review", "approved_for_live")
    assert refused.status_code == 409
    assert [u["requirement"] for u in refused.json()["detail"]["unmet"]] == [
        "owner_reauthentication",
        "paper_evidence",
    ]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE strategy_versions SET spec = '{}'::jsonb WHERE id = 1",
        "UPDATE strategy_versions SET rationale = 'rewritten' WHERE id = 1",
        "UPDATE strategy_versions SET state = 'live' WHERE id = 1",  # no transition record
        "DELETE FROM strategy_versions WHERE id = 1",
        "UPDATE strategies SET name = 'renamed' WHERE id = 1",
        "DELETE FROM strategies WHERE id = 1",
        "UPDATE strategy_transitions SET reason = 'edited' WHERE id = 1",
        "DELETE FROM strategy_transitions WHERE id = 1",
    ],
)
def test_the_database_refuses_rewriting_history(renv: REnv, statement: str) -> None:
    renv.as_owner()
    renv.create()
    renv.move(1, "draft", "research")
    with pytest.raises(DBAPIError, match=r"append-only|immutable|transition record"):
        renv.sql(statement)
    with renv.sync.connect() as conn:
        row = conn.execute(text("SELECT state, rationale FROM strategy_versions")).one()
    assert tuple(row) == ("research", "from reviewed claims")


def test_lifecycle_table_is_published(renv: REnv) -> None:
    renv.as_owner()
    rules = renv.get("/strategies/lifecycle").json()
    approve = next(r for r in rules if r["to_state"] == "approved_for_live")
    assert approve["actors"] == ["owner"]
    assert "owner_reauthentication" in approve["requires"]


def test_a_venue_profile_is_chosen_for_each_version_and_never_the_legacy_one(renv: REnv) -> None:
    """T69. ``conservative`` unless the request says otherwise; ``legacy_paper`` is not offered."""
    renv.as_owner()
    base = {"name": "chosen", "spec": example(), "rationale": "t"}
    later = {"spec": _faster(example(), 10), "rationale": "t"}
    assert renv.post("/strategies", base | {"venue_profile": "legacy_paper"}).status_code == 422
    first = renv.post("/strategies", base | {"venue_profile": "atomic_oco"})
    assert first.status_code == 201, first.text
    path = f"/strategies/{first.json()['strategy_id']}/versions"
    assert renv.post(path, later | {"venue_profile": "legacy_paper"}).status_code == 422
    assert renv.post(path, later).status_code == 201
    third = {"spec": _faster(example(), 15), "rationale": "t", "venue_profile": "atomic_oco"}
    assert renv.post(path, third).status_code == 201
    stored = renv.sql("SELECT venue_profile FROM strategy_versions ORDER BY number").scalars().all()
    assert stored == ["atomic_oco", "conservative", "atomic_oco"]
