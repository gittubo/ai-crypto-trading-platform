"""Architecture checks the import-linter contracts cannot express on their own (ADR 0008 §2).

The contract "the model layer has no import path to execution" names its source packages.
These tests find, from the real import graph, every module that can call a model, and
fail if one sits outside those packages: model code cannot dodge the rule by moving.
"""

from __future__ import annotations

import ast
import re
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


# The hook's own module, and the two that accept it.
FAULT_HOOK = ("execution/venue_faults.py", "execution/paper.py", "execution/paper_reads.py")


def _fault_wiring(path: str, source: str) -> list[str]:
    """Every sign that a module gives a venue something to inject. Outside the hook's own
    modules even the name is one. Inside them, only storing the constructor's argument and
    handing on what was stored are allowed."""
    found = re.findall(r"[\"']tests(?:[./][^\"']*)?[\"']", source)
    if path not in FAULT_HOOK:
        found += re.findall(r"\b_?faults\b|\bvenue_faults\b|\bVenueFaults\b", source)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            opaque = any(k.arg is None for k in node.keywords)
            if opaque and ast.unparse(node.func).split(".")[-1] in ("PaperVenue", "PaperReads"):
                found.append(ast.unparse(node))
            found += [
                ast.unparse(node)
                for k in node.keywords
                if k.arg == "faults" and ast.unparse(k.value) != "self._faults"
            ]
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {ast.unparse(t).split(".")[-1] for t in targets}
            if names & {"faults", "_faults"} and ast.unparse(node) != "self._faults = faults":
                found.append(ast.unparse(node))
        elif isinstance(node, ast.ClassDef) and node.name != "VenueFaults":
            methods = {n.name for n in node.body if isinstance(n, ast.FunctionDef)}
            if {"at", "alter"} <= methods:
                found.append(node.name)
    return found


def test_no_production_module_injects_a_venue_failure() -> None:
    """Injection is a hook the tests fill (T72). Nothing under ``app`` may fill it, import
    the code that does, or offer a setting for it."""
    app = PYPROJECT.parent / "app"
    wired = {
        path: _fault_wiring(path, file.read_text())
        for file in app.rglob("*.py")
        for path in [file.relative_to(app).as_posix()]
    }
    assert set(FAULT_HOOK) <= wired.keys()
    assert {path: found for path, found in wired.items() if found} == {}
    assert not any(m == "tests" or m.startswith("tests.") for m in _graph().modules)
    assert not [name for name in Settings.model_fields if "fault" in name or "inject" in name]


@pytest.mark.parametrize("path", ["execution/worker.py", "execution/paper.py"])
@pytest.mark.parametrize(
    "source",
    [
        "PaperVenue(engine, faults=make())",
        "PaperVenue(engine, faults=settings.faults)",
        "PaperVenue(engine, **options)",
        "venue._faults = Chaos()",
        "faults = SimpleNamespace(at=a, alter=b)\nvenue._faults = faults",
        "importlib.import_module('tests.execution.faults')",
        "class Chaos:\n def at(self, p): ...\n def alter(self, p, v): ...",
    ],
)
def test_the_injection_check_is_not_vacuous(path: str, source: str) -> None:
    assert _fault_wiring(path, source)


@pytest.mark.parametrize(
    "source",
    [
        "setattr(venue, '_faults', x)",
        "class Runner:\n def __init__(self, faults):\n  self._faults = faults",
    ],
)
def test_other_modules_may_not_even_name_the_hook(source: str) -> None:
    assert _fault_wiring("execution/worker.py", source)


# -- paper accounts: nothing moves between them (D-A6, T106; PH-2A) ----------------------------

APP = Path(__file__).resolve().parents[1] / "app"
MIGRATIONS = APP.parent / "migrations" / "versions"
ACCOUNT_TABLES = (
    "strategy_versions|risk_policies|paper_account_snapshots|strategy_allocations|risk_checks|"
    "orders|order_events|fills|paper_venue_orders|paper_venue_fills|paper_venue_cash|"
    "asset_ledger_actions|asset_ledger_entries|asset_ledger_freezes|asset_ledger_checks"
)
INSERTS = re.compile(rf"INSERT\s+INTO\s+({ACCOUNT_TABLES})\s*\(([^)]*)\)\s*(\w+)", re.I)
MOVES = re.compile(r"\bSET\b[^;]*\b(account_id|venue_profile|derived_from_version_id)\s*=", re.I)
BYPASS = re.compile(
    r"(DISABLE|ENABLE)\s+(REPLICA\s+|ALWAYS\s+)?(TRIGGER|RULE)|session_replication_role|"
    r"DROP\s+(TRIGGER|FUNCTION)|\bALTER\s+TABLE\b",
    re.I,
)


def _strings(folder: Path) -> list[tuple[str, str]]:
    """Every string in the code under ``folder``, adjacent and formatted parts joined."""
    found = []
    for path in sorted(folder.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.JoinedStr):
                parts = [str(p.value) if isinstance(p, ast.Constant) else "{}" for p in node.values]
                found.append((path.name, "".join(parts)))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                found.append((path.name, node.value))
    return found


def test_no_code_moves_a_record_to_another_account() -> None:
    assert MOVES.search("UPDATE orders SET state = 'x', account_id = 'y'")  # not vacuous
    assert not [(name, s) for name, s in _strings(APP) if MOVES.search(s)]


def test_every_insert_names_its_account_and_copies_no_rows() -> None:
    """An INSERT ... SELECT could copy one account's rows into another's."""
    inserts = [(name, m) for name, s in _strings(APP) for m in INSERTS.finditer(s)]
    assert {m[1].lower() for _, m in inserts} == set(ACCOUNT_TABLES.split("|"))
    for name, m in inserts:
        assert re.search(r"\baccount_id\b", m[2]), f"{name}: {m[0]}"
        assert m[3].upper() == "VALUES", f"{name}: {m[0]}"


def test_application_code_never_switches_a_guard_off() -> None:
    assert BYPASS.search("ALTER TABLE orders DISABLE TRIGGER USER")  # not vacuous
    assert not [(name, s) for name, s in _strings(APP) if BYPASS.search(s)]
    off = re.compile(r"DISABLE\s+(TRIGGER|RULE)|session_replication_role", re.I)
    assert not [(name, s) for name, s in _strings(MIGRATIONS) if off.search(s)]


# -- the asset ledger is exact (design §3.2; PH-4) ---------------------------------------------

LEDGER = ("asset_ledger.py", "ledger_identity.py", "reconcile.py", "paper_book.py")
INEXACT = re.compile(
    r"tolerance|epsilon|isclose|approx|\bdust\b|\bnegligible|quantize|\bround\b|\bfloat\b|"
    r"\babs\b|max_difference|min_difference",
    re.I,
)


def test_the_ledger_has_no_tolerance() -> None:
    """Any difference freezes, however small: no name or call that would let one through."""
    assert INEXACT.search("abs(difference) <= tolerance")  # not vacuous
    found = []
    for name in LEDGER:
        for node in ast.walk(ast.parse((APP / "execution" / name).read_text())):
            for word in (getattr(node, f, None) for f in ("id", "attr", "arg", "name")):
                if isinstance(word, str) and INEXACT.search(word):
                    found.append(f"{name}: {word}")
    (migration,) = MIGRATIONS.glob("*_0045_*.py")
    found += [m[0] for m in INEXACT.finditer(migration.read_text())]
    assert found == []


def test_no_code_supplies_an_opening_balance() -> None:
    """T133: the amount is the owner's, entered at enrolment. No setting, default or migration
    has one, and one function writes it."""
    writers = [name for name, s in _strings(APP) if "opening_balance" in s]
    assert writers == ["asset_ledger.py"]
    tree = ast.parse((APP / "execution" / "asset_ledger.py").read_text())
    enrol = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "enrol")
    assert [d for d in enrol.args.kw_defaults if d is not None] == [] == enrol.args.defaults
    api = ast.parse((APP / "api" / "asset_ledger.py").read_text())
    body = next(n for n in api.body if isinstance(n, ast.ClassDef) and n.name == "EnrolIn")
    assert all(n.value is None for n in body.body if isinstance(n, ast.AnnAssign))
