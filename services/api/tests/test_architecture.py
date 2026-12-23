"""Architecture checks the import-linter contracts cannot express on their own (ADR 0008 §2).

The contract "the model layer has no import path to execution" names its source packages.
These tests find, from the real import graph, every module that can call a model, and
fail if one sits outside those packages: model code cannot dodge the rule by moving.
"""

from __future__ import annotations

import ast
import tomllib
from functools import cache
from pathlib import Path

import grimp
import pytest

from app.core.config import Settings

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


def _fault_wiring(source: str) -> list[str]:
    """Every place that gives a venue something to inject. Handing on what was given
    (``faults=self._faults``, and ``__init__`` storing its argument) is not one."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.keyword) and node.arg == "faults":
            if ast.unparse(node.value) != "self._faults":
                found.append(ast.unparse(node.value))
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            stored = any(isinstance(t, ast.Attribute) and "fault" in t.attr for t in targets)
            if stored and node.value is not None and ast.unparse(node.value) != "faults":
                found.append(ast.unparse(node.value))
        elif isinstance(node, ast.ClassDef) and node.name != "VenueFaults":
            methods = {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
            if {"at", "alter"} <= methods:
                found.append(node.name)
    return found


def test_no_production_module_injects_a_venue_failure() -> None:
    """Injection is a hook the tests fill (T72). Nothing under ``app`` may fill it, import
    the code that does, or offer a setting for it."""
    app = PYPROJECT.parent / "app"
    wired = {str(p.relative_to(app)): _fault_wiring(p.read_text()) for p in app.rglob("*.py")}
    assert {path: found for path, found in wired.items() if found} == {}
    users = _graph().find_modules_that_directly_import("app.execution.venue_faults")
    assert users == {"app.execution.paper", "app.execution.paper_reads"}
    assert not any(m == "tests" or m.startswith("tests.") for m in _graph().modules)
    assert not [name for name in Settings.model_fields if "fault" in name or "inject" in name]


@pytest.mark.parametrize(
    "source",
    [
        "PaperVenue(engine, faults=make())",
        "PaperVenue(engine, faults=settings.faults)",
        "venue._faults = Chaos()",
        "class Chaos:\n def at(self, p): ...\n def alter(self, p, v): ...",
    ],
)
def test_the_injection_check_is_not_vacuous(source: str) -> None:
    assert _fault_wiring(source)
