"""Import boundaries for the Textual components and core capability graph."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "src" / "snow_agent"
TUI = "snow_agent.entrypoints.agent_tui"
CORE = "snow_agent.core"
ENTRYPOINTS = {"snow_agent.entrypoints.tui", "snow_agent.entrypoints.cli"}


def _module_name(root: Path, path: Path) -> str:
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(("snow_agent", *(parts[:-1] if parts[-1] == "__init__" else parts)))


def _in_domain(name: str, domain: str) -> bool:
    return name == domain or name.startswith(domain + ".")


def _declares_app(tree: ast.Module) -> bool:
    app_names = {"textual.app.App"}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "textual.app":
            app_names.update(alias.asname or "App" for alias in node.names if alias.name == "App")
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                inherited = base.value if isinstance(base, ast.Subscript) else base
                if ast.unparse(inherited) in app_names:
                    return True
    return False


def _targets(node: ast.AST, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        prefix = "." * node.level + (node.module or "")
        module = resolve_name(prefix, package)
        return [module, *(f"{module}.{alias.name}" for alias in node.names)]
    return []


def _cycle_edges(graph: dict[str, dict[str, int]]) -> list[str]:
    active: set[str] = set()
    done: set[str] = set()
    errors = []

    def visit(name: str) -> None:
        active.add(name)
        for target, lineno in sorted(graph[name].items()):
            if target in active:
                errors.append(f"cyclic import: {name}:{lineno} -> {target}")
            elif target not in done:
                visit(target)
        active.remove(name)
        done.add(name)

    for name in sorted(graph):
        if name not in done:
            visit(name)
    return errors


def architecture_violations(root: Path) -> list[str]:
    paths = {_module_name(root, path): path for path in sorted(root.rglob("*.py"))}
    in_scope = {
        name: ast.parse(path.read_bytes(), filename=str(path))
        for name, path in paths.items()
        if _in_domain(name, CORE) or _in_domain(name, TUI)
    }
    apps = {
        name for name, tree in in_scope.items() if _in_domain(name, TUI) and _declares_app(tree)
    }
    graphs: dict[str, dict[str, dict[str, int]]] = {CORE: {}, TUI: {}}
    errors = []
    for name, tree in in_scope.items():
        domain = CORE if _in_domain(name, CORE) else TUI
        edges = graphs[domain][name] = {}
        package = name if paths[name].name == "__init__.py" else name.rpartition(".")[0]
        for node in ast.walk(tree):
            for target in _targets(node, package):
                if target in in_scope and _in_domain(target, domain) and target != name:
                    edges[target] = node.lineno
                if (
                    domain == CORE
                    and _in_domain(target, TUI)
                    or domain == TUI
                    and target in ENTRYPOINTS
                    or domain == TUI
                    and name not in apps
                    and target in apps
                ):
                    errors.append(f"forbidden import: {name}:{node.lineno} -> {target}")
    for graph in graphs.values():
        errors.extend(_cycle_edges(graph))
    return sorted(errors)


def test_source_import_boundaries() -> None:
    violations = architecture_violations(SOURCE)
    assert not violations, "\n".join(violations)


def test_architecture_gate_rejects_new_modules_with_forbidden_edges(tmp_path: Path) -> None:
    sources = {
        "core/command_declarations/new.py": (
            "from . import sibling\nfrom ...entrypoints.agent_tui import terminal\n"
        ),
        "core/command_declarations/sibling.py": "from .new import value\n",
        "entrypoints/agent_tui/new_host.py": (
            "from textual.app import App as TextualApp\nclass NewHost(TextualApp[None]): pass\n"
        ),
        "entrypoints/agent_tui/controls/new.py": (
            "from ..new_host import NewHost\nfrom ... import tui\n"
        ),
        "entrypoints/agent_tui/terminal.py": "",
        "entrypoints/tui.py": "",
    }
    for relative, code in sources.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, encoding="utf-8")
    violations = architecture_violations(tmp_path)
    assert violations == [
        "cyclic import: snow_agent.core.command_declarations.sibling:1"
        " -> snow_agent.core.command_declarations.new",
        "forbidden import: snow_agent.core.command_declarations.new:2"
        " -> snow_agent.entrypoints.agent_tui",
        "forbidden import: snow_agent.core.command_declarations.new:2"
        " -> snow_agent.entrypoints.agent_tui.terminal",
        "forbidden import: snow_agent.entrypoints.agent_tui.controls.new:1"
        " -> snow_agent.entrypoints.agent_tui.new_host",
        "forbidden import: snow_agent.entrypoints.agent_tui.controls.new:2"
        " -> snow_agent.entrypoints.tui",
    ]


UPPER_LAYERS = ("runtime", "entrypoints", "cli", "adapters")
#: The one sanctioned upward edge: the daemon service drives the runtime's
#: control object for start / stop / status.
CORE_UPWARD_ALLOWED = {("snow_agent.core.services.daemon", "snow_agent.runtime.daemon")}
TRANSCRIPT_CORE = f"{TUI}.transcript_blocks"
TRANSCRIPT_FAMILIES = ("transcript_narration", "transcript_tools", "transcript_goal")


def _module_graph(root: Path) -> dict[str, dict[str, int]]:
    """Every package module and each package module it imports, at any depth.

    Function-level imports count: a lazy import still couples two modules.
    """
    paths = {_module_name(root, path): path for path in sorted(root.rglob("*.py"))}
    graph: dict[str, dict[str, int]] = {name: {} for name in paths}
    for name, path in paths.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            for target in _targets(node, package):
                if target in paths and target != name:
                    graph[name][target] = node.lineno
    return graph


def core_upward_edges(root: Path) -> list[str]:
    """Core modules importing an upper layer, beyond the sanctioned edge."""
    edges = []
    for name, targets in _module_graph(root).items():
        if not _in_domain(name, CORE):
            continue
        for target in sorted(targets):
            layer = target.split(".")[1] if target.count(".") >= 1 else ""
            if layer in UPPER_LAYERS and (name, target) not in CORE_UPWARD_ALLOWED:
                edges.append(f"core imports upward: {name}:{targets[target]} -> {target}")
    return edges


def test_package_import_graph_has_no_cycle() -> None:
    errors = _cycle_edges(_module_graph(SOURCE))
    assert not errors, "\n".join(errors)


def test_core_never_imports_an_upper_layer() -> None:
    assert not core_upward_edges(SOURCE), "\n".join(core_upward_edges(SOURCE))


def test_layering_gate_rejects_a_core_cycle_through_the_runtime(tmp_path: Path) -> None:
    sources = {
        "core/services/daemon.py": "from ...runtime.daemon import DaemonControl\n",
        "core/task_transport.py": "def f():\n    from ..runtime.daemon import DaemonControl\n",
        "runtime/daemon.py": "from ..core import task_transport\n",
    }
    for relative, code in sources.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, encoding="utf-8")
    graph = _module_graph(tmp_path)
    assert _cycle_edges(graph) == [
        "cyclic import: snow_agent.core.task_transport:2"
        " -> snow_agent.runtime.daemon"
    ]
    assert core_upward_edges(tmp_path) == [
        "core imports upward: snow_agent.core.task_transport:2"
        " -> snow_agent.runtime.daemon"
    ]


def test_transcript_families_depend_only_on_the_emission_core() -> None:
    graph = _module_graph(SOURCE)
    family_modules = {f"{TUI}.{name}" for name in TRANSCRIPT_FAMILIES}
    for name in sorted(family_modules):
        assert not (graph[name].keys() & (family_modules | {f"{TUI}.transcript"})), (
            f"{name} must build on {TRANSCRIPT_CORE} alone"
        )
    assert not graph[TRANSCRIPT_CORE].keys() & family_modules


def _declared_leaves(decl: Any, into: set[tuple[str, ...]]) -> None:
    if decl.subcommands:
        for subcommand in decl.subcommands:
            _declared_leaves(subcommand, into)
    else:
        into.add(decl.path)


def test_cli_handlers_belong_to_one_command_family() -> None:
    from snow_agent.cli import app
    from snow_agent.core.capabilities import ROOT

    owners: dict[tuple[str, ...], str] = {}
    for family in app._FAMILIES:
        for path in family.HANDLERS:
            assert path not in owners, (
                f"{' '.join(path)} is handled by both {owners[path]} and {family.__name__}"
            )
            owners[path] = family.__name__
    assert owners.keys() == app.HANDLERS.keys()
    assert not [name for name in vars(app) if name.startswith("_cmd_")], (
        "cli.app only dispatches; a handler belongs to its command family module"
    )
    leaves: set[tuple[str, ...]] = set()
    _declared_leaves(ROOT, leaves)
    assert leaves == owners.keys(), (
        f"declared without handler: {sorted(leaves - owners.keys())}; "
        f"handled without declaration: {sorted(owners.keys() - leaves)}"
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["agent", "--help"],
        ["task", "list", "--help"],
        ["agent", "chat", "--help", "--json"],
        ["agent", "sessions", "--help"],
        ["agent", "sessions", "list", "--help", "--json"],
        ["help", "delegate", "submit", "--format", "json"],
    ],
)
def test_help_keeps_textual_and_sdks_unloaded(argv: list[str]) -> None:
    code = """
import json, sys
from snow_agent.entrypoints.cli import main
assert main(json.loads(sys.argv[1])) == 0
assert not {
    name for name in sys.modules
    if name.split(".")[0] in {"textual", "openai", "anthropic", "httpx2"}
    or name.startswith("snow_agent.entrypoints.agent_tui")
}
"""
    result = subprocess.run(
        [sys.executable, "-c", code, json.dumps(argv)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if "json" in argv or "--json" in argv:
        assert isinstance(json.loads(result.stdout), dict)
    else:
        assert "USAGE" in result.stdout


INDEPENDENT_MODULES = [
    *[
        _module_name(SOURCE, path)
        for folder in ("entrypoints/agent_tui", "core/command_declarations")
        for path in sorted((SOURCE / folder).rglob("*.py"))
    ],
    *[
        f"{CORE}.{module}"
        for module in (
            "agent_goal",
            "agent_goal_service",
            "agent_goal_verify",
            "agent_inbox",
            "agent_session_codec",
            "agent_session_schema",
            "agent_session_store",
            "agent_sessions",
            "model_adapter_base",
            "model_anthropic",
            "model_messages",
            "model_openai",
            "model_thinking",
            "model_transport",
            "task_policy",
            "task_queries",
            "task_schema",
            "task_stop",
        )
    ],
    "snow_agent.runtime.worker_process",
]


@pytest.mark.parametrize("module", INDEPENDENT_MODULES)
def test_component_imports_on_its_own(module: str) -> None:
    code = """
from importlib import import_module
import sys
import_module(sys.argv[1])
assert 'snow_agent.entrypoints.tui' not in sys.modules
assert 'openai' not in sys.modules and 'anthropic' not in sys.modules
"""
    result = subprocess.run([sys.executable, "-c", code, module], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
