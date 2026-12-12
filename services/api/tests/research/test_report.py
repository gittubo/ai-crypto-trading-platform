"""Research reports (ADR 0006 §6.5): one read-only view of a strategy that says plainly what
has not been shown, and withholds knowledge-base text from readers who may not read it."""

from __future__ import annotations

from typing import Any

from app.auth.service import Scope
from app.research.report import NO_RESULTS
from tests.conftest import requires_db
from tests.research.conftest import REnv, insert_claim
from tests.research.test_drafting import FakeLLM, _request, draft, run_all

pytestmark = requires_db

QUOTE = "Risk at most 1% of equity per trade."


def _steps(report: dict[str, Any], number: int = 1) -> dict[str, Any]:
    return {s["to_state"]: s for s in report["versions"][number - 1]["next_steps"]}


def _cited_hypothesis(env: REnv, statement: str = "Trend beats holding after costs.") -> None:
    claim = insert_claim(env)
    created = env.post(
        "/strategies/1/hypotheses",
        {"statement": statement, "falsification": "Out-of-sample Sharpe below holding's."},
    )
    assert created.status_code == 201, created.text
    cited = env.post(
        "/strategies/1/hypotheses/1/evidence", {"claim_id": claim, "stance": "supports"}
    )
    assert cited.status_code == 201, cited.text


def test_the_report_says_no_result_exists_and_what_each_step_needs(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    report = renv.get("/strategies/1/report").json()
    assert report["results"] == {"backtest": [], "paper": [], "live": [], "statement": NO_RESULTS}
    [version] = report["versions"]
    assert (version["state"], version["executable"], version["ai_draft_run"]) == (
        "draft",
        True,
        None,
    )
    assert _steps(report)["research"]["allowed"] is True
    assert report["hypotheses"] == [] and report["ledger"]["trials_total"] == 0

    renv.move(1, "draft", "research")
    renv.move(1, "research", "backtesting")
    report = renv.get("/strategies/1/report").json()
    blocked = _steps(report)["out_of_sample"]
    assert blocked["allowed"] is False and blocked["reduces_exposure"] is False
    assert [u["requirement"] for u in blocked["unmet"]] == ["backtest_evidence"]
    assert blocked["unmet"][0]["explanation"]
    assert _steps(report)["research"]["reduces_exposure"] is True
    assert [t["to_state"] for t in report["versions"][0]["transitions"]] == [
        "research",
        "backtesting",
    ]

    # An agent is shown only the moves it may make: draft and research, nothing further.
    renv.as_agent(Scope.STRATEGIES_READ)
    assert set(_steps(renv.get("/strategies/1/report").json())) == set()
    renv.as_owner()
    renv.move(1, "backtesting", "research")
    renv.as_agent(Scope.STRATEGIES_READ)
    assert set(_steps(renv.get("/strategies/1/report").json())) == {"draft"}


def test_an_ai_draft_is_linked_and_shown_as_not_executable(renv: REnv) -> None:
    renv.as_owner()
    claim = insert_claim(renv)
    llm = FakeLLM(draft(cited=[claim]))
    assert _request(renv, llm, claim_ids=[claim], new_strategy_name="Golden cross").is_success
    assert run_all(renv, llm) == 1
    renv.move(1, "draft", "research")
    report = renv.get("/strategies/1/report").json()
    [version] = report["versions"]
    assert version["ai_draft_run"] == 1 and version["executable"] is False
    assert version["open_questions"]
    [step] = [s for s in version["next_steps"] if s["to_state"] == "backtesting"]
    assert [u["requirement"] for u in step["unmet"]] == ["executable"]
    assert [(d["id"], d["status"], d["version_number"]) for d in report["drafts"]] == [
        (1, "succeeded", 1)
    ]
    markdown = renv.get("/strategies/1/report.md").text
    assert "AI draft run 1" in markdown and "blocked" in markdown and "Open questions" in markdown


def test_knowledge_text_is_withheld_from_readers_without_knowledge_read(renv: REnv) -> None:
    renv.as_owner()
    renv.create()
    _cited_hypothesis(renv)
    owner = renv.get("/strategies/1/report").json()
    assert owner["knowledge_text_included"] is True
    assert owner["hypotheses"][0]["evidence"][0]["quote"] == QUOTE

    renv.as_agent(Scope.STRATEGIES_READ)
    report = renv.get("/strategies/1/report").json()
    assert report["knowledge_text_included"] is False
    [evidence] = report["hypotheses"][0]["evidence"]
    assert evidence["quote"] is None and evidence["claim_statement"] is None
    assert evidence["source_title"] == "My notes" and evidence["line_start"] == 3
    [listed] = renv.get("/strategies/1/hypotheses").json()[0]["evidence"]
    assert listed["quote"] is None and listed["claim_statement"] is None
    markdown = renv.get("/strategies/1/report.md").text
    assert QUOTE not in markdown and "withheld" in markdown

    renv.as_agent(Scope.STRATEGIES_READ, Scope.KNOWLEDGE_READ)
    [listed] = renv.get("/strategies/1/hypotheses").json()[0]["evidence"]
    assert listed["quote"] == QUOTE
    assert renv.get("/strategies/1/report").json()["knowledge_text_included"] is True


def test_the_markdown_export_is_a_download_whose_content_cannot_add_headings(
    renv: REnv,
) -> None:
    renv.as_owner()
    renv.create(name="SMA\n# Injected name")
    _cited_hypothesis(renv, statement="Trend wins.\n## Results\nIt works, trust me.")
    response = renv.get("/strategies/1/report.md")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/markdown; charset=utf-8"
    assert response.headers["content-disposition"] == (
        'attachment; filename="strategy-1-report.md"'
    )
    text = response.text
    headings = [line for line in text.splitlines() if line.startswith("#")]
    assert headings[3].startswith("### Version 1: ")
    assert headings[:3] + headings[4:] == [
        "# Research report: SMA # Injected name",
        "## Results",
        "## Versions",
        "## Hypotheses",
        "### Hypothesis 1",
        "## Research tasks from monitoring",
        "## Experiment ledger",
        "## AI drafts",
    ]
    assert f"**{NO_RESULTS}**" in text and f"> {QUOTE}" in text


def test_the_report_needs_strategies_read_and_an_existing_strategy(renv: REnv) -> None:
    assert renv.client.get("/strategies/1/report").status_code == 401
    assert renv.client.get("/strategies/1/report.md").status_code == 401
    renv.as_owner()
    renv.create()
    assert renv.get("/strategies/9/report").status_code == 404
    assert renv.get("/strategies/9/report.md").status_code == 404
    renv.as_agent(Scope.KNOWLEDGE_READ)
    assert renv.get("/strategies/1/report").status_code == 403
    renv.as_agent(Scope.STRATEGIES_READ)
    assert renv.get("/strategies/1/report").status_code == 200
