"""Research ledger (ADR 0006 §6): hypotheses cite reviewed claims, experiments declare a
trial budget up front, every trial counts, and only the quant pipeline records results."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from sqlalchemy.exc import DBAPIError

from app.auth.service import Principal, PrincipalKind, Scope
from app.research import ledger
from app.research.ledger import ForbiddenError, Outcome
from app.research.registry import ConflictError
from tests.auth.test_auth_api import OWNER, _run
from tests.conftest import requires_db
from tests.research.conftest import REnv

pytestmark = requires_db


def _claim(env: REnv, review_status: str = "accepted", title: str = "My notes") -> int:
    """A claim on a one-chunk source, inserted directly: the knowledge pipeline has its
    own tests, and the ledger only reads these rows."""
    digest = hashlib.sha256(f"{title}{review_status}".encode()).hexdigest()
    source = env.sql(
        "INSERT INTO knowledge_sources (title, source_kind, media_type, blob_sha256, "
        "size_bytes, rights_basis, allow_ai_processing, uploaded_by) VALUES (:t, 'text', "
        "'text/plain', :d, 40, 'own_work', true, 1) RETURNING id",
        t=title,
        d=digest,
    ).scalar_one()
    extraction = env.sql(
        "INSERT INTO knowledge_extractions (source_id, extractor, text_sha256, char_count, "
        "chunk_count) VALUES (:s, 'plain', :d, 40, 1) RETURNING id",
        s=source,
        d=digest,
    ).scalar_one()
    chunk = env.sql(
        "INSERT INTO knowledge_chunks (extraction_id, source_id, ordinal, text, char_start, "
        "char_end, line_start, line_end) VALUES (:e, :s, 0, "
        "'Risk at most 1% of equity per trade.', 0, 36, 3, 4) RETURNING id",
        e=extraction,
        s=source,
    ).scalar_one()
    run = env.sql(
        "INSERT INTO knowledge_claim_runs (source_id, provider, requested_model, "
        "prompt_version, effort, requested_by) VALUES (:s, 'fake', 'm', 'claims-v1', 'low', 1) "
        "RETURNING id",
        s=source,
    ).scalar_one()
    claim: int = env.sql(
        "INSERT INTO knowledge_claims (run_id, source_id, chunk_id, kind, statement, quote, "
        "review_status) VALUES (:r, :s, :c, 'risk_rule', 'Risk one percent per trade.', "
        "'Risk at most 1% of equity per trade.', :rs) RETURNING id",
        r=run,
        s=source,
        c=chunk,
        rs=review_status,
    ).scalar_one()
    return claim


def _hypothesis(env: REnv) -> Any:
    return env.post(
        "/strategies/1/hypotheses",
        {
            "statement": "Trend following on BTC-USD daily beats holding after costs.",
            "falsification": "Out-of-sample Sharpe below buy-and-hold's over 3 years.",
        },
    )


def _experiment(env: REnv, budget: int = 2, sid: int = 1) -> Any:
    return env.post(
        f"/strategies/{sid}/experiments",
        {
            "purpose": "fast period sweep",
            "search_space": {"period": [5, 50]},
            "trial_budget": budget,
        },
    )


def _trial(env: REnv, eid: int = 1, version: int = 1, sid: int = 1) -> Any:
    return env.post(
        f"/strategies/{sid}/experiments/{eid}/trials",
        {"version_number": version, "parameters": {"period": 10}},
    )


def _record(env: REnv, kind: PrincipalKind, ordinal: int, **kw: Any) -> Any:
    principal = Principal(1, kind, "quant-pipeline", frozenset())
    return _run(
        lambda conn: ledger.record_trial_result(
            conn, principal, strategy_id=1, experiment_id=1, ordinal=ordinal, **kw
        ),
        env.url,
    )


def test_hypotheses_cite_reviewed_claims_with_a_snapshot(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    accepted, unreviewed, rejected = (
        _claim(renv),
        _claim(renv, "unreviewed", "Draft notes"),
        _claim(renv, "rejected", "Bad notes"),
    )
    created = _hypothesis(renv)
    assert created.status_code == 201, created.text
    assert created.json()["evidence"] == [] and created.json()["created_by"] == OWNER

    cite = renv.post(
        "/strategies/1/hypotheses/1/evidence",
        {"claim_id": accepted, "stance": "supports", "note": "the sizing rule"},
    )
    assert cite.status_code == 201, cite.text
    evidence = cite.json()
    assert evidence["claim_id"] == accepted and evidence["source_title"] == "My notes"
    assert evidence["quote"] == "Risk at most 1% of equity per trade."
    assert (evidence["claim_kind"], evidence["line_start"], evidence["line_end"]) == (
        "risk_rule",
        3,
        4,
    )
    again = {"claim_id": accepted, "stance": "contradicts"}
    assert renv.post("/strategies/1/hypotheses/1/evidence", again).status_code == 409
    for claim in (unreviewed, rejected):
        refused = renv.post(
            "/strategies/1/hypotheses/1/evidence", {"claim_id": claim, "stance": "supports"}
        )
        assert refused.status_code == 409 and "cited" in refused.text
    missing = {"claim_id": 999, "stance": "supports"}
    assert renv.post("/strategies/1/hypotheses/1/evidence", missing).status_code == 404
    assert renv.post("/strategies/1/hypotheses/9/evidence", again).status_code == 404

    # Deleting the source clears the link; the short snapshot keeps the provenance.
    assert renv.client.delete("/knowledge/sources/1", headers=renv.headers).status_code == 204
    [kept] = renv.get("/strategies/1/hypotheses").json()[0]["evidence"]
    assert kept["claim_id"] is None and kept["quote"] == evidence["quote"]
    assert kept["source_id"] == evidence["source_id"]
    actions = renv.audit_actions()
    assert actions.count("research.hypothesis_created") == 1
    assert actions.count("research.evidence_cited") == 1


def test_citing_needs_knowledge_read(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    claim = _claim(renv)
    _hypothesis(renv)
    body = {"claim_id": claim, "stance": "supports"}
    renv.as_agent(Scope.STRATEGIES_READ, Scope.STRATEGIES_WRITE)
    assert _hypothesis(renv).status_code == 201  # agents may write hypotheses
    assert renv.post("/strategies/1/hypotheses/1/evidence", body).status_code == 403
    renv.as_agent(Scope.STRATEGIES_READ, Scope.STRATEGIES_WRITE, Scope.KNOWLEDGE_READ)
    assert renv.post("/strategies/1/hypotheses/1/evidence", body).status_code == 201
    renv.as_agent(Scope.STRATEGIES_READ)
    assert renv.get("/strategies/1/ledger").status_code == 200
    assert _experiment(renv).status_code == 403


def test_every_trial_counts_against_a_fixed_budget(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    declared = _experiment(renv, budget=2)
    assert declared.status_code == 201, declared.text
    assert declared.json()["trials_used"] == 0 and declared.json()["status"] == "open"

    assert _trial(renv).json()["ordinal"] == 1
    abandoned = renv.post("/strategies/1/experiments/1/trials/1/abandon", {"reason": "bad data"})
    assert abandoned.json()["outcome"] == "abandoned" and abandoned.json()["note"] == "bad data"
    assert (
        renv.post("/strategies/1/experiments/1/trials/1/abandon", {"reason": "x"}).status_code
        == 409
    )
    assert _trial(renv).json()["ordinal"] == 2
    full = _trial(renv)
    assert full.status_code == 409 and "budget" in full.text  # the abandoned one still counts
    assert _trial(renv, version=7).status_code in (404, 409)

    assert renv.get("/strategies/1/experiments").json()[0]["trials"] == {
        "abandoned": 1,
        "registered": 1,
    }
    _experiment(renv, budget=1)
    assert _trial(renv, eid=2, version=9).status_code == 404  # no such version
    assert _trial(renv, eid=2).status_code == 201
    closed = renv.post("/strategies/1/experiments/2/close", {"reason": "done"})
    assert closed.json()["status"] == "closed" and closed.json()["closed_at"] is not None
    assert renv.post("/strategies/1/experiments/2/close", {"reason": "x"}).status_code == 409

    _experiment(renv, budget=5)
    renv.post("/strategies/1/experiments/3/close", {"reason": "changed my mind"})
    assert _trial(renv, eid=3).status_code == 409  # closed

    summary = renv.get("/strategies/1/ledger").json()
    assert summary == {
        "strategy_id": 1,
        "experiments": 3,
        "trials_total": 3,
        "trials": {"abandoned": 1, "registered": 2},
    }
    actions = renv.audit_actions()
    assert actions.count("research.trial_registered") == 3
    assert actions.count("research.experiment_declared") == 3
    assert actions.count("research.experiment_closed") == 2
    assert actions.count("research.trial_finished") == 1


def test_only_the_pipeline_records_results(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    _experiment(renv, budget=3)
    _trial(renv)
    _trial(renv)
    for kind in (PrincipalKind.OWNER, PrincipalKind.AGENT):
        with pytest.raises(ForbiddenError):
            _record(renv, kind, 1, outcome=Outcome.COMPLETED, result={"sharpe": "9.9"})
    with pytest.raises(ValueError, match="needs a result"):
        _record(renv, PrincipalKind.SYSTEM, 1, outcome=Outcome.COMPLETED, result=None)
    with pytest.raises(ValueError, match="no result"):
        _record(renv, PrincipalKind.SYSTEM, 1, outcome=Outcome.FAILED, result={"x": 1})
    with pytest.raises(ValueError, match="completed or failed"):
        _record(renv, PrincipalKind.SYSTEM, 1, outcome=Outcome.ABANDONED, result=None)

    done = _record(renv, PrincipalKind.SYSTEM, 1, outcome=Outcome.COMPLETED, result={"n": 3})
    assert done.outcome is Outcome.COMPLETED and done.result == {"n": 3}
    failed = _record(renv, PrincipalKind.SYSTEM, 2, outcome=Outcome.FAILED, result=None)
    assert failed.outcome is Outcome.FAILED
    with pytest.raises(ConflictError):
        _record(renv, PrincipalKind.SYSTEM, 1, outcome=Outcome.FAILED, result=None)

    # No HTTP route can write a result.
    trials = "/strategies/1/experiments/1/trials"
    for path in (f"{trials}/1", f"{trials}/1/result", f"{trials}/1/complete"):
        assert renv.post(path, {"outcome": "completed", "result": {}}).status_code in (404, 405)
    assert [t["outcome"] for t in renv.get(trials).json()] == ["completed", "failed"]


def test_search_space_and_budget_are_validated(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    assert _experiment(renv, budget=0).status_code == 422
    assert _experiment(renv, budget=10_001).status_code == 422
    assert _experiment(renv, sid=9).status_code == 404
    big = {"purpose": "x", "search_space": {"k": "v" * 20_000}, "trial_budget": 1}
    assert renv.post("/strategies/1/experiments", big).status_code == 422
    bad_link = {"purpose": "x", "search_space": {}, "trial_budget": 1, "hypothesis_id": 4}
    assert renv.post("/strategies/1/experiments", bad_link).status_code == 404


APPEND_ONLY = "is append-only"
DECLARED = "declaration is immutable"
_INSERT = (
    "INSERT INTO experiment_trials (experiment_id, ordinal, version_id, parameters, "
    "created_by) VALUES "
)


@pytest.mark.parametrize(
    ("statement", "refusal"),
    [
        ("UPDATE strategy_hypotheses SET statement = 'rewritten'", APPEND_ONLY),
        ("DELETE FROM strategy_hypotheses", APPEND_ONLY),
        ("UPDATE hypothesis_evidence SET stance = 'contradicts'", APPEND_ONLY),
        ("UPDATE hypothesis_evidence SET quote = 'rewritten'", APPEND_ONLY),
        ("UPDATE hypothesis_evidence SET claim_id = NULL, note = 'x'", APPEND_ONLY),
        ("DELETE FROM hypothesis_evidence", APPEND_ONLY),
        ("UPDATE strategy_experiments SET trial_budget = 100 WHERE id = 1", DECLARED),
        ("UPDATE strategy_experiments SET search_space = '{}'::jsonb WHERE id = 1", DECLARED),
        ("UPDATE strategy_experiments SET status = 'open' WHERE id = 2", DECLARED),
        ("DELETE FROM strategy_experiments", APPEND_ONLY),
        (_INSERT + "(1, 2, 1, '{}', 1)", "budget of 1 is used up"),
        (_INSERT + "(2, 1, 1, '{}', 1)", "experiment 2 is closed"),
        (_INSERT + "(3, 1, 2, '{}', 1)", "not of this experiment's strategy"),
        (
            "INSERT INTO experiment_trials (experiment_id, ordinal, version_id, parameters, "
            "outcome, result, finished_at, created_by) "
            "VALUES (3, 1, 1, '{}', 'completed', '{}', now(), 1)",
            "registered before it runs",
        ),
        (
            "UPDATE experiment_trials SET outcome = 'registered', finished_at = NULL",
            "recorded once",
        ),
        ("UPDATE experiment_trials SET result = '{\"sharpe\": 3}'", "recorded once"),
        ("UPDATE experiment_trials SET parameters = '{}'", "recorded once"),
        ("DELETE FROM experiment_trials", APPEND_ONLY),
    ],
)
def test_the_database_refuses_rewriting_the_ledger(
    renv: REnv, statement: str, refusal: str
) -> None:
    renv.as_owner()
    renv.create()
    renv.create(name="other")  # strategy 2, version id 2
    _hypothesis(renv)
    renv.post(
        "/strategies/1/hypotheses/1/evidence", {"claim_id": _claim(renv), "stance": "supports"}
    )
    _experiment(renv, budget=1)
    _trial(renv)
    renv.post("/strategies/1/experiments/1/trials/1/abandon", {"reason": "x"})
    _experiment(renv, budget=1)
    renv.post("/strategies/1/experiments/2/close", {"reason": "x"})
    _experiment(renv, budget=1)
    before = renv.get("/strategies/1/ledger").json()
    with pytest.raises(DBAPIError) as refused:
        renv.sql(statement)
    assert refusal in str(refused.value)
    assert renv.get("/strategies/1/ledger").json() == before
    assert renv.sql("SELECT count(*) FROM hypothesis_evidence").scalar_one() == 1
