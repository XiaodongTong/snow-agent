"""Import boundaries for the Textual components and core capability graph."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from importlib.util import resolve_name
from pathlib import Path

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
