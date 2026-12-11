"""The decisions API (ADR 0008 §4). The engine and the stored answers have their own tests
in tests/decisions; these cover access, validation and the HTTP shape. No market data is
ingested here, so every decision is a no-trade whatever the time of day."""

from __future__ import annotations

import pytest

from app.auth.service import Scope
from tests.conftest import TEST_DATABASE_URL
from tests.research.conftest import REnv

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(TEST_DATABASE_URL is None, reason="TEST_DATABASE_URL not set"),
]
ASK = "/strategies/1/versions/1/decisions"


def test_a_research_decision_is_stored_once(renv: REnv) -> None:
    env = renv.as_owner()
    assert env.create().status_code == 201
    first = env.post(ASK, {"instrument": "BTC-USD"})
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["created"] is True
    d = body["decision"]
    assert (d["kind"], d["mode"], d["reason"]) == ("no_trade", "research", "stale_data")
    again = env.post(ASK, {"instrument": "BTC-USD"})
    assert again.status_code == 200 and again.json()["id"] == body["id"]
    other = env.post(ASK, {"instrument": "ETH-USD"}).json()["decision"]
    assert other["reason"] == "outside_strategy_scope"

    listed = env.get("/strategies/1/decisions").json()
    assert len(listed) == 2
    assert env.get("/strategies/1/decisions?mode=paper").json() == []
    assert env.get("/strategies/1/decisions?version=2").json() == []


@pytest.mark.parametrize(
    "body",
    [{"instrument": "btc-usd"}, {"instrument": "BTC-USD", "mode": "paper"}, {}],
)
def test_requests_are_validated(renv: REnv, body: dict[str, str]) -> None:
    env = renv.as_owner()
    env.create()
    assert env.post(ASK, body).status_code == 422


def test_unknown_versions_are_404(renv: REnv) -> None:
    env = renv.as_owner()
    env.create()
    assert (
        env.post("/strategies/1/versions/9/decisions", {"instrument": "BTC-USD"}).status_code == 404
    )


def test_asking_needs_write_and_listing_needs_read(renv: REnv) -> None:
    renv.as_owner().create()
    reader = renv.as_agent(Scope.STRATEGIES_READ)
    assert reader.post(ASK, {"instrument": "BTC-USD"}).status_code == 403
    assert reader.get("/strategies/1/decisions").status_code == 200
    stranger = renv.as_agent(Scope.KNOWLEDGE_READ)
    assert stranger.get("/strategies/1/decisions").status_code == 403
    writer = renv.as_agent(Scope.STRATEGIES_WRITE)
    assert writer.post(ASK, {"instrument": "BTC-USD"}).status_code == 201
