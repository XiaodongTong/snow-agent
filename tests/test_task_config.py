"""Task model defaults and native delegation selection."""

import json
import os
import subprocess

import pytest

from snow_agent.core.delegation import submit_task
from snow_agent.core.errors import SnowError
from snow_agent.core.model_selection import ModelSelection, read_candidates, read_selection
from snow_agent.core.task_config import task_defaults
from snow_agent.core.task_store import TaskStore


@pytest.mark.parametrize("agent", ["cursor", "grok", "grok-build"])
def test_grok_aliases_share_order_and_preserve_ids(tmp_path, agent):
    assert task_defaults(tmp_path, agent) == ()
    config = tmp_path / "config.yaml"
    config.write_text(
        "task_config:\n  grok-build:\n    - {Model: auto, Effort: high, Fast: true}\n    - {model: Future-v7}\n"
    )
    assert task_defaults(tmp_path, agent) == (
        ModelSelection(model="auto", reasoning="high", fast=True),
        ModelSelection(model="Future-v7"),
    )


@pytest.mark.parametrize(
    "bad",
    [
        "[]",
        "codex: [{}]",
        "codex: [{model: a, fast: 1}]",
        "codex: [{model: a, typo: true}]",
        "codex: [",
    ],
)
def test_invalid_defaults_and_explicit_bypass(tmp_path, bad):
    store = TaskStore(tmp_path / "cfg")
    store.init()
    (store.base_dir / "config.yaml").write_text("task_config:\n  " + bad)
    kwargs = {
        "cwd": str(tmp_path),
        "agent": "codex",
        "workflow": "free",
        "input_text": "test",
        "idempotency_key": "request",
        "store": store,
    }
    with pytest.raises(SnowError) as error:
        submit_task(**kwargs)
    assert error.value.code == "task_config_invalid"
    explicit = submit_task(**kwargs, selection=ModelSelection(reasoning="low"))
    assert explicit["model_selection_request"] == {"reasoning": "low"}


def test_snapshot_survives_replay_and_config_changes(tmp_path):
    store = TaskStore(tmp_path / "cfg")
    store.init()
    config = store.base_dir / "config.yaml"
    config.write_text("task_config:\n  opencode: [{model: A/x}, {provider: B, model: y, effort: high}]")
    kwargs = {
        "cwd": str(tmp_path),
        "agent": "opencode",
        "workflow": "free",
        "input_text": "test",
        "store": store,
    }
    task = submit_task(**kwargs, idempotency_key="original")
    config.write_text("task_config:\n  opencode: [{model: C/z}]")
    replay = submit_task(**kwargs, idempotency_key="original")
    assert replay["task_id"] == task["task_id"]
    assert read_candidates(store.task_dir(task["task_id"])) == (
        ModelSelection(model="A/x"),
        ModelSelection(model="y", provider="B", reasoning="high"),
    )
    new = submit_task(**kwargs, idempotency_key="new")
    assert new["model_selection_request"] == {"model": "C/z"}
    explicit = submit_task(
        **kwargs, idempotency_key="override", selection=ModelSelection(model="D/m")
    )
    assert read_candidates(store.task_dir(explicit["task_id"])) == (ModelSelection(model="D/m"),)


def test_cursor_launch_leaves_default_and_passes_explicit_id(
    fake_cursor_bin, tmp_path, monkeypatch
):
    from snow_agent.adapters.cursor import CursorAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec

    config = tmp_path / "cfg"
    task = config / "tasks" / "t-policy"
    task.mkdir(parents=True)
    fake_cfg = tmp_path / "cursor-fake.json"
    fake_cfg.write_text(
        json.dumps(
            {
                "projects": {str(tmp_path): {"implement_steps": ["noop"]}},
            }
        )
    )
    monkeypatch.setenv("SNOW_FAKE_CURSOR_CONFIG", str(fake_cfg))
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config))
    monkeypatch.setenv("SNOW_TASK_ID", "t-policy")
    spec = AgentStartSpec(cwd=tmp_path, task_dir=task, prompt="ping", env={})
    adapter = CursorAdapter()
    argv = adapter._argv(spec)
    assert "--model" not in argv
    assert read_selection(task).is_empty()

    fast = AgentStartSpec(
        cwd=tmp_path,
        task_dir=task,
        prompt="ping",
        env={},
        selection=ModelSelection(model="grok-4.7", reasoning="high", fast=True),
    )
    fast_argv = adapter._argv(fast)
    assert fast_argv[fast_argv.index("--model") + 1] == "grok-4.7-high-fast"
    fast_proc = subprocess.run(
        fast_argv, cwd=tmp_path, capture_output=True, text=True, timeout=15, env=os.environ.copy()
    )
    assert json.loads(fast_proc.stdout.splitlines()[0])["model"] == "grok-4.7-high-fast"
    spec.selection = ModelSelection(model="grok-4.5-low")
    assert "grok-4.5-low" in adapter._argv(spec)
