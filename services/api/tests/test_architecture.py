"""Architecture checks the import-linter contracts cannot express on their own (ADR 0008 §2).

The contract "the model layer has no import path to execution" names its source packages.
These tests find, from the real import graph, every module that can call a model, and
fail if one sits outside those packages: model code cannot dodge the rule by moving.
"""

from __future__ import annotations

import tomllib
from functools import cache
from pathlib import Path

import grimp

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
MODEL_CLIENTS = ("anthropic", "openai", "app.knowledge.llm")
EXECUTION = "app.execution"
# Entry points and API routes build the client from settings, or receive it, and pass it
# to the model layer. They may hold it, but none may also import execution (below).
WIRING_PREFIXES = ("app.main", "app.cli", "app.api.")


@cache
def _graph() -> grimp.ImportGraph:
    return grimp.build_graph("app", include_external_packages=True)


def _contract(name: str) -> dict[str, list[str]]:
    contracts = tomllib.loads(PYPROJECT.read_text())["tool"]["importlinter"]["contracts"]
    matches: list[dict[str, list[str]]] = [c for c in contracts if c["name"] == name]
    (contract,) = matches
    return contract


def _model_callers() -> set[str]:
    graph = _graph()
    callers: set[str] = set()
    for client in MODEL_CLIENTS:
        if client in graph.modules:
            callers |= graph.find_modules_that_directly_import(client)
    return callers - set(MODEL_CLIENTS)


def _inside(module: str, packages: list[str]) -> bool:
    return any(module == p or module.startswith(p + ".") for p in packages)


def test_the_check_is_not_vacuous() -> None:
    callers = _model_callers()
    # The places that call a model today; if they move, update the contract too.
    assert {
        "app.knowledge.claims",
        "app.research.drafting",
        "app.explanations.service",
    } <= callers
    assert EXECUTION in _graph().modules


def test_every_module_that_calls_a_model_is_covered_by_the_execution_contract() -> None:
    sources = _contract("The model layer has no import path to execution")["source_modules"]
    stray = {
        m for m in _model_callers() if not _inside(m, sources) and not m.startswith(WIRING_PREFIXES)
    }
    assert not stray, f"model callers outside {sources}: {sorted(stray)}"


def test_no_route_both_holds_a_model_client_and_imports_execution() -> None:
    graph = _graph()
    for module in _model_callers():
        if module.startswith("app.api."):
            imported = graph.find_modules_directly_imported_by(module)
            assert not any(_inside(m, [EXECUTION]) for m in imported), module


def test_no_import_chain_joins_the_model_layer_and_execution() -> None:
    graph = _graph()
    sources = _contract("The model layer has no import path to execution")["source_modules"]
    for package in sources:
        assert not graph.chain_exists(package, EXECUTION, as_packages=True), package
        assert not graph.chain_exists(EXECUTION, package, as_packages=True), package
    for client in ("anthropic", "openai"):
        if client in graph.modules:
            assert not graph.chain_exists(EXECUTION, client, as_packages=True), client


# -- ADR 0009 §3: risk limits are immutable to agents ----------------------------------------

RISK = "app.risk"


def test_the_risk_contract_covers_the_same_model_layer_as_execution() -> None:
    execution = _contract("The model layer has no import path to execution")["source_modules"]
    risk = _contract("The model layer has no import path to risk")["source_modules"]
    assert sorted(risk) == sorted(execution)
    assert "app.risk.service" in _graph().modules


def test_no_import_chain_joins_the_model_layer_and_risk() -> None:
    graph = _graph()
    sources = _contract("The model layer has no import path to risk")["source_modules"]
    for package in sources:
        assert not graph.chain_exists(package, RISK, as_packages=True), package
        assert not graph.chain_exists(RISK, package, as_packages=True), package
    for client in MODEL_CLIENTS:
        if client in graph.modules:
            assert not graph.chain_exists(RISK, client, as_packages=True), client


def test_the_monitoring_contract_covers_the_same_model_layer_as_execution() -> None:
    execution = _contract("The model layer has no import path to execution")["source_modules"]
    monitoring = _contract("The model layer has no import path to monitoring")["source_modules"]
    assert sorted(monitoring) == sorted(execution)
    assert "app.monitoring.store" in _graph().modules


def test_no_route_both_holds_a_model_client_and_imports_risk() -> None:
    graph = _graph()
    for module in _model_callers():
        if module.startswith("app.api."):
            imported = graph.find_modules_directly_imported_by(module)
            assert not any(_inside(m, [RISK]) for m in imported), module
