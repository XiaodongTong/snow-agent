"""Real git repositories and scripted model turns for worktree integration tests."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml

from snow_agent.core.agent_runtime import (
    INTERACTIVE_CAPABILITIES,
    ONESHOT_CAPABILITIES,
    AgentRuntime,
    RuntimeSpec,
)
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.model_messages import ToolCall
from test_agent_plan import install_adapter


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def init_repo(path: Path, *, app: str = "app.py") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    target = path / app
    target.parent.mkdir(exist_ok=True)
    content = "origin-v1\n" if app == "app.txt" else "VALUE = 1\n"
    target.write_text(content, encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "initial")
    return path.resolve()


def write_models_yaml(tmp_path: Path) -> Path:
    key = tmp_path / "k.env"
    key.write_text("fake-key\n", encoding="utf-8")
    doc = {
        "default_model": "m1",
        "models": [
            {
                "id": "m1",
                "provider": "openai",
                "protocol": "openai",
                "base_url": "https://api.example.com/v1",
                "model": "gpt-test",
                "api_key_file": key.name,
            }
        ],
    }
    cfg = tmp_path / "models.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return cfg


def calls(*items: tuple[str, str, dict[str, Any]]) -> list[ToolCall]:
    return [ToolCall(call_id, name, args) for call_id, name, args in items]


def write_call(call_id: str, path: str, content: str) -> list[ToolCall]:
    return calls((call_id, "Write", {"file_path": path, "content": content}))


def script_model(monkeypatch: pytest.MonkeyPatch, *responses: Any) -> list[Any]:
    steps = iter(responses)

    def respond(*_args: Any) -> Any:
        step = next(steps, "ok")
        if isinstance(step, Exception):
            raise step
        return step

    return install_adapter(monkeypatch, respond)


@contextmanager
def runtime(
    models: Path, store: SessionStore, cwd: Path | None = None, *,
    interactive: bool = True, **options: Any,
) -> Iterator[AgentRuntime]:
    spec = RuntimeSpec(
        capabilities=INTERACTIVE_CAPABILITIES if interactive else ONESHOT_CAPABILITIES,
        config_path=models, store=store, cwd=cwd, **options,
    )
    rt = AgentRuntime.open(spec)
    try:
        yield rt
    finally:
        rt.close_sync()


async def submit(rt: AgentRuntime, prompt: str) -> Any:
    rt.submit(prompt)
    return await rt.wait_for_completion()
