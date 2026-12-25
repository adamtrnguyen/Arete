"""Architecture, import-hygiene, domain-purity, and acyclicity contract tests.

Every structural invariant reads the Python AST or `grimp` module graph directly and
includes planted positive controls proving the check catches real violations.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import grimp

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = REPO_ROOT / "src" / "arete"

# `composition/factory.py` intentionally imports infrastructure adapters via
# `importlib.import_module` so CLI startup avoids loading `anki`/`httpx`/`networkx`
# (pinned by `tests/application/test_factory.py::test_cli_and_factory_defer_heavy_imports`).
_ALLOWED_DYNAMIC_IMPORTS = frozenset({"composition/factory.py"})

_DOMAIN_FORBIDDEN_ATTRS = frozenset(
    {"read_text", "write_text", "read_bytes", "write_bytes", "mkdir", "unlink", "rmdir"}
)
_DOMAIN_FORBIDDEN_CALLS = frozenset({"open"})
_INFRA_ONLY_TOP_LEVEL = frozenset({"httpx", "sqlite3", "anki", "socket", "requests", "aiohttp"})


def _iter_source_trees(root: Path = PACKAGE) -> Iterator[tuple[str, ast.AST]]:
    for path in sorted(root.rglob("*.py")):
        yield path.relative_to(PACKAGE).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _private_imports(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("arete"):
            hits.extend(alias.name for alias in node.names if alias.name.startswith("_"))
    return hits


def _dynamic_imports(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "__import__":
            return True
        if isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
            return True
    return False


def _protocol_imports(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in {"typing", "typing_extensions"}:
            hits.extend(f"{node.module}.{a.name}" for a in node.names if a.name == "Protocol")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "Protocol"
            and isinstance(node.value, ast.Name)
            and node.value.id in {"typing", "typing_extensions", "t"}
        ):
            hits.append(f"{node.value.id}.Protocol")
    return hits


def _domain_io_calls(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in _DOMAIN_FORBIDDEN_CALLS:
            hits.append(node.func.id)
        elif isinstance(node.func, ast.Attribute) and node.func.attr in _DOMAIN_FORBIDDEN_ATTRS:
            hits.append(node.func.attr)
    return hits


def _infra_only_imports(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        for mod in mods:
            top = mod.split(".")[0]
            if top in _INFRA_ONLY_TOP_LEVEL or mod == "urllib.request":
                hits.append(mod)
    return hits


def _find_cycle(adj: dict[str, set[str]]) -> list[str]:
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> list[str]:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(adj.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                return [*stack[stack.index(nxt) :], nxt]
            if st == 0 and (found := dfs(nxt)):
                return found
        stack.pop()
        state[node] = 2
        return []

    for node in sorted(adj):
        if state.get(node, 0) == 0 and (found := dfs(node)):
            return found
    return []


def test_no_cross_module_private_imports() -> None:
    found = {rel: names for rel, tree in _iter_source_trees() if (names := _private_imports(tree))}
    assert found == {}, f"Make shared helpers public instead of importing _private names: {found}"


def test_no_dynamic_imports_outside_composition_root() -> None:
    found = [
        rel
        for rel, tree in _iter_source_trees()
        if _dynamic_imports(tree) and rel not in _ALLOWED_DYNAMIC_IMPORTS
    ]
    assert found == [], f"Avoid importlib.import_module/__import__ outside factory.py: {found}"


def test_zero_protocol_usage_across_entire_package() -> None:
    found = {rel: hits for rel, tree in _iter_source_trees() if (hits := _protocol_imports(tree))}
    assert found == {}, f"Use abc.ABC or Callable instead of typing.Protocol: {found}"


def test_domain_layer_has_zero_filesystem_io_calls() -> None:
    found = {
        rel: hits
        for rel, tree in _iter_source_trees(PACKAGE / "domain")
        if (hits := _domain_io_calls(tree))
    }
    assert found == {}, f"Domain layer must stay pure (no filesystem I/O): {found}"


def test_non_infrastructure_layers_never_import_network_db_or_anki() -> None:
    found: dict[str, list[str]] = {}
    for layer in ("domain", "application", "composition", "interface"):
        for rel, tree in _iter_source_trees(PACKAGE / layer):
            if hits := _infra_only_imports(tree):
                found[rel] = hits
    assert found == {}, f"Only infrastructure may import network/DB/anki libraries: {found}"


def test_interfaces_never_import_infrastructure_directly() -> None:
    graph = grimp.build_graph("arete", cache_dir=None)
    infra_mods = {m for m in graph.modules if m.startswith("arete.infrastructure")}
    iface_mods = [m for m in graph.modules if m.startswith("arete.interface")]
    violations = [
        (mod, bad)
        for mod in sorted(iface_mods)
        for bad in sorted(set(graph.find_modules_directly_imported_by(mod)) & infra_mods)
    ]
    assert violations == [], f"Interfaces must route through composition/application: {violations}"


def test_module_import_graph_is_acyclic() -> None:
    """All concrete modules under `src/arete` (excluding package `__init__` re-exports) form a DAG."""
    graph = grimp.build_graph("arete", cache_dir=None)
    leaf_modules = {
        m
        for m in graph.modules
        if not (PACKAGE.joinpath(*m.split(".")[1:]) / "__init__.py").is_file()
    }
    adj = {m: set(graph.find_modules_directly_imported_by(m)) & leaf_modules for m in leaf_modules}
    cycle = _find_cycle(adj)
    assert cycle == [], f"Module import cycle detected in src/arete: {cycle}"


def test_architecture_rules_catch_planted_violations() -> None:
    assert _private_imports(ast.parse("from arete.domain.models import _secret")) == ["_secret"]
    assert _dynamic_imports(ast.parse("importlib.import_module('x')")) is True
    assert _dynamic_imports(ast.parse("__import__('os')")) is True
    assert _dynamic_imports(ast.parse("import json")) is False
    assert _protocol_imports(ast.parse("from typing import Protocol\nclass P(Protocol): ...\n"))
    assert _domain_io_calls(ast.parse("open('x')\npath.read_text()\n")) == ["open", "read_text"]
    assert _infra_only_imports(
        ast.parse("import httpx\nimport sqlite3\nimport urllib.request")
    ) == [
        "httpx",
        "sqlite3",
        "urllib.request",
    ]
    assert _find_cycle({"a": {"b"}, "b": {"c"}, "c": {"a"}}) == ["a", "b", "c", "a"]
    assert _find_cycle({"a": {"b"}, "b": {"c"}, "c": set()}) == []
