"""Version comparison (ADR 0011 §8) through the API, against PostgreSQL."""

from __future__ import annotations

from datetime import timedelta

from app.auth.service import Scope
from app.monitoring.health import BASIS as PAPER_BASIS
from app.research import registry
from app.research.comparison import BACKTEST_BASIS, STATEMENT
from tests.auth.test_auth_api import _run
from tests.conftest import requires_db
from tests.monitoring.test_drift_db import ENTERED, backtest, enter_paper
from tests.research.conftest import REnv
from tests.risk.test_checks import owner_of

pytestmark = requires_db

COMPARE = "/strategies/1/compare"


def second_version(env: REnv) -> None:
    owner = owner_of(env)
    v1 = _run(lambda c: registry.list_versions(c, 1), env.url)[0]
    spec = v1.spec.model_copy(update={"name": "the revision"})
    _run(
        lambda c: registry.create_version(c, owner, strategy_id=1, spec=spec, rationale="t"),
        env.url,
    )


def test_two_versions_side_by_side_each_figure_with_its_basis(ready: REnv) -> None:
    run = backtest(ready, ENTERED - timedelta(hours=1), test_trades=50)
    enter_paper(ready)
    second_version(ready)
    response = ready.as_agent(Scope.STRATEGIES_READ).get(f"{COMPARE}?a=1&b=2")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["statement"] == STATEMENT
    a, b = body["a"], body["b"]
    assert (a["number"], a["state"], b["number"], b["state"]) == (1, "paper_trading", 2, "draft")
    assert b["parent_number"] == 1
    assert [d["path"] for d in body["spec_diff"]] == ["name"]

    assert a["backtest"]["basis"] == BACKTEST_BASIS and a["backtest"]["run_id"] == run
    assert a["backtest"]["walk_forward"]["folds"] == 1
    assert b["backtest"] == {
        "basis": BACKTEST_BASIS,
        "run_id": None,
        "missing": "no successful backtest",
    }
    assert a["paper"]["basis"] == PAPER_BASIS and a["paper"]["missing"] is None
    assert a["paper"]["drift"]["baseline_run_id"] == run
    assert b["paper"]["missing"] == "not monitored in paper trading (state draft)"


def test_a_comparison_needs_two_existing_versions_and_strategies_read(ready: REnv) -> None:
    second_version(ready)
    assert ready.client.get(f"{COMPARE}?a=1&b=2").status_code == 401
    assert ready.as_agent(Scope.KNOWLEDGE_READ).get(f"{COMPARE}?a=1&b=2").status_code == 403
    reader = ready.as_agent(Scope.STRATEGIES_READ)
    assert reader.get(f"{COMPARE}?a=1&b=1").status_code == 422
    assert reader.get(f"{COMPARE}?a=1&b=9").status_code == 404
    assert reader.get("/strategies/99/compare?a=1&b=2").status_code == 404
    assert reader.get(f"{COMPARE}?a=1").status_code == 422
