"""Only the owner declares or raises a strategy's maximum drawdown (ADR 0006 §2a).

Checked at two layers: the registry (the API's 403), and migration 0033's trigger in the
database, which holds even for an insert that bypasses the registry.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from app.auth.service import Scope
from tests.conftest import requires_db
from tests.research.conftest import REnv
from tests.strategies.test_spec import example

pytestmark = requires_db


def limited(limit: str | None, period: int = 20) -> dict[str, Any]:
    spec = copy.deepcopy(example())
    spec["entry"]["left"]["period"] = period
    if limit is not None:
        spec["spec_version"] = "2"
        spec["risk_limits"] = {"max_drawdown_pct": limit}
    return spec


def new_version(env: REnv, spec: dict[str, Any], parent: int | None = None) -> Any:
    body: dict[str, Any] = {"spec": spec, "rationale": "limit test"}
    if parent is not None:
        body["parent_number"] = parent
    return env.post("/strategies/1/versions", body)


def test_agents_may_keep_or_lower_a_limit_but_never_add_raise_or_remove_one(
    renv: REnv,
) -> None:
    renv.as_owner()
    assert renv.create(spec=limited("20")).status_code == 201

    renv.as_agent(Scope.STRATEGIES_READ, Scope.STRATEGIES_WRITE)
    for spec in (limited("25", 10), limited(None, 10)):
        refused = new_version(renv, spec)
        assert refused.status_code == 403, refused.text
        assert "owner" in refused.json()["detail"]
    kept = new_version(renv, limited("20", 10))
    assert kept.status_code == 201, kept.text
    lowered = new_version(renv, limited("15", 11))
    assert lowered.status_code == 201 and lowered.json()["number"] == 3
    # The parent is now v3 at 15%: going back to 20% is a raise.
    assert new_version(renv, limited("20", 12)).status_code == 403
    # Branching from v1 (20%), the same 20% is a keep.
    assert new_version(renv, limited("20", 12), parent=1).status_code == 201

    renv.as_owner()
    raised = new_version(renv, limited("30", 13))
    assert raised.status_code == 201, raised.text
    removed = new_version(renv, limited(None, 14))
    assert removed.status_code == 201, removed.text
    assert renv.get("/strategies/1/versions/5").json()["spec"]["risk_limits"] == {
        "max_drawdown_pct": "30"
    }


def test_an_agent_cannot_declare_a_limit_on_a_new_strategy(renv: REnv) -> None:
    renv.as_agent(Scope.STRATEGIES_READ, Scope.STRATEGIES_WRITE)
    refused = renv.create(spec=limited("20"))
    assert refused.status_code == 403, refused.text
    assert renv.get("/strategies").json() == []
    assert renv.create(spec=limited(None)).status_code == 201


def _insert(
    env: REnv, principal: int, spec: dict[str, Any], parent: int | None, spec_version: str = ""
) -> None:
    """Straight into the table, bypassing the registry and the model's validation."""
    raw = json.dumps(spec, sort_keys=True)
    number = env.sql(
        "SELECT coalesce(max(number), 0) + 1 FROM strategy_versions WHERE strategy_id = 1"
    ).scalar_one()
    env.sql(
        "INSERT INTO strategy_versions (strategy_id, number, parent_id, spec_version, spec, "
        "spec_hash, rationale, diff, created_by, account_id, venue_profile) VALUES (1, :n, "
        ":parent, :sv, CAST(:spec AS jsonb), :h, 'direct', '[]'::jsonb, :p, 'protective_halt', "
        "'conservative')",
        n=number,
        parent=parent,
        sv=spec_version or spec["spec_version"],
        spec=raw,
        h=hashlib.sha256(raw.encode()).hexdigest(),
        p=principal,
    )


def _agent_id(env: REnv) -> int:
    env.as_agent(Scope.STRATEGIES_READ)
    agent: int = env.sql("SELECT id FROM principals WHERE kind = 'agent'").scalar_one()
    return agent


@pytest.mark.parametrize(
    ("parent_limit", "child_limit", "parent"),
    [(None, "20", 1), (None, "20", None), ("20", "25", 1), ("20", None, 1)],
    ids=["declare", "declare-unparented", "raise", "remove"],
)
def test_the_database_refuses_a_non_owner_loosening_a_limit(
    renv: REnv, parent_limit: str | None, child_limit: str | None, parent: int | None
) -> None:
    renv.as_owner()
    assert renv.create(spec=limited(parent_limit)).status_code == 201
    agent = _agent_id(renv)
    with pytest.raises(DBAPIError, match="only the owner"):
        _insert(renv, agent, limited(child_limit, 10), parent=parent)
    assert renv.sql("SELECT count(*) FROM strategy_versions").scalar_one() == 1


def test_the_database_allows_keeping_or_lowering_and_checks_spec_version(
    renv: REnv,
) -> None:
    renv.as_owner()
    assert renv.create(spec=limited("20")).status_code == 201
    owner: int = renv.sql("SELECT id FROM principals WHERE kind = 'owner'").scalar_one()
    agent = _agent_id(renv)
    _insert(renv, agent, limited("20", 10), parent=1)
    _insert(renv, agent, limited("10", 11), parent=1)
    _insert(renv, owner, limited("40", 12), parent=1)  # the owner may raise

    with pytest.raises(DBAPIError, match="does not match"):
        _insert(renv, owner, limited("10", 13), parent=1, spec_version="1")
    v1_with_limits = limited(None, 13) | {"risk_limits": {"max_drawdown_pct": "10"}}
    with pytest.raises(DBAPIError, match="needs spec_version 2"):
        _insert(renv, owner, v1_with_limits, parent=1)
    assert renv.sql("SELECT count(*) FROM strategy_versions").scalar_one() == 4
