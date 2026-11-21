"""CLI acceptance tests for the built-in agent commands (plan §1, §5).

``agent run`` is exercised through two seams so no network and no provider
HTTP call happens: ``snow_agent.core.agent_loop.build_adapter`` is
patched with a scripted adapter (the real loop and workspace tools still
run), and ``snow_agent.core.services._build_session`` is patched with a
scripted session for the failure/cancellation envelopes. Key material uses a
planted fake marker; the hygiene test reuses the log-capture pattern from
``tests/test_no_secret_leak.py``.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shlex
from pathlib import Path
from typing import Any

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop, services
from snow_agent.core.agent_loop import TurnCancelled, TurnFailed, TurnFinished
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import ToolCall as AdapterToolCall

KEY_MARKER = "SNOW-TEST-KEY-MARKER-9f2a"

TWO_ENTRY_YAML = """\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: k.env

  - id: MiniMax-M3.1-flash
    provider: minimax
    protocol: anthropic
    base_url: https://api.minimaxi.com/anthropic
    model: MiniMax-M3.1-flash
    api_key_file: k.env
"""

WRITE_ARGS = {"path": "summary.md", "content": "created by fake model\n"}


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, err = cli(capsys, *args)
    return code, json.loads(out)


# ---- fixtures -------------------------------------------------------------------


@pytest.fixture
def models_yaml(tmp_path: Path) -> Path:
    """A two-entry models.yaml with a key file carrying the fake marker."""
    config_dir = tmp_path / "llm"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "k.env").write_text(KEY_MARKER + "\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(TWO_ENTRY_YAML, encoding="utf-8")
    return yaml_path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "notes").mkdir(parents=True)
    (ws / "notes" / "a.md").write_text("# notes\n", encoding="utf-8")
    return ws


class ScriptedAdapter:
    """ModelAdapter stand-in: first request issues one Write, second answers."""

    def __init__(self, entry: Any) -> None:
        self.entry = entry
        self.history_lengths: list[int] = []

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_message(self, calls: Any, results: Any) -> list[dict[str, Any]]:
        return [
            {
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": json.dumps(result),
            }
            for call, result in zip(calls, results, strict=True)
        ]

    def stream(
        self, history: Any, tools: Any, api_key: str, *, thinking: Any = None
    ) -> Any:
        self.history_lengths.append(len(history))
        return self._respond()

    async def _respond(self) -> Any:
        if len(self.history_lengths) == 1:
            yield AdapterTextDelta("Writing ")
            yield AdapterToolCall(call_id="call_1", name="Write", arguments=WRITE_ARGS)
            yield AssistantDone(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "Write",
                                "arguments": json.dumps(WRITE_ARGS),
                            },
                        }
                    ],
                }
            )
            yield StreamDone()
        else:
            yield AdapterTextDelta("Done")
            yield AssistantDone({"role": "assistant", "content": "Done"})
            yield StreamDone()


@pytest.fixture
def scripted_adapter(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch the loop's build_adapter seam; the holder keeps the instance."""
    holder: dict[str, Any] = {}

    def factory(entry: Any) -> ScriptedAdapter:
        adapter = ScriptedAdapter(entry)
        holder["adapter"] = adapter
        return adapter

    monkeypatch.setattr(agent_loop, "build_adapter", factory)
    return holder


class ScriptedSession:
    """Fake AgentSession for failure/cancellation envelopes."""

    def __init__(self, events: list[Any], tools: Any = None) -> None:
        self.events = list(events)
        self.tools = tools
        self.received: list[tuple[str, str]] = []
        self.cancel_requested = False

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.received.append((user_text, api_key))
        for event in self.events:
            yield event

    def cancel(self) -> None:
        self.cancel_requested = True


@pytest.fixture
def scripted_session(monkeypatch: pytest.MonkeyPatch):
    """Patch services._build_session; returns an installer for event scripts."""
    holders: list[ScriptedSession] = []

    def install(events: list[Any]):
        def factory(entry: Any, tools: Any, limits: Any = None) -> ScriptedSession:
            session = ScriptedSession(events, tools)
            holders.append(session)
            return session

        monkeypatch.setattr(services, "_build_session", factory)
        return holders

    return install


# ---- log capture (copied pattern from tests/test_no_secret_leak.py) --------------


class _LogBuffer:
    """In-memory view of the diagnostics log lines for one test."""

    def __init__(self, stream: io.StringIO) -> None:
        self._stream = stream

    def text(self) -> str:
        return self._stream.getvalue()

    def lines(self) -> list[str]:
        return [line for line in self.text().splitlines() if line.strip()]


@pytest.fixture
def log_capture():
    """Capture snow_agent diagnostics at INFO into a dedicated buffer."""
    logger = logging.getLogger("snow_agent")
    previous_level = logger.level
    previous_handlers = list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    buffer = _LogBuffer(stream)
    yield buffer

    logger.removeHandler(handler)
    for stale in list(logger.handlers):
        logger.removeHandler(stale)
    for original in previous_handlers:
        logger.addHandler(original)
    logger.setLevel(previous_level)


# ---- agent models -----------------------------------------------------------------


def test_agent_models_text_lists_configs(models_yaml: Path, capsys) -> None:
    code, out, err = cli(
        capsys, "agent", "models", "--config", str(models_yaml)
    )
    assert code == 0
    assert err == ""
    assert f"Model configs ({models_yaml}):" in out
    assert "gpt-6-luna" in out and "provider: openai" in out and "protocol: openai" in out
    assert "MiniMax-M3.1-flash" in out and "protocol: anthropic" in out
    assert "[default]" in out
    assert KEY_MARKER not in out and "k.env" not in out


def test_agent_models_json_shape_has_no_key_material(
    models_yaml: Path, capsys
) -> None:
    code, payload = json_out(
        capsys, "agent", "models", "--config", str(models_yaml), "--json"
    )
    assert code == 0
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["config_path"] == str(models_yaml)
    models = payload["models"]
    assert [model["id"] for model in models] == [
        "gpt-6-luna",
        "MiniMax-M3.1-flash",
    ]
    assert models[0] == {
        "id": "gpt-6-luna",
        "provider": "openai",
        "provider_name": "openai",
        "protocol": "openai",
        "model": "gpt-6-luna",
        "reasoning": False,
        "default": True,
    }
    assert models[1]["default"] is False and models[1]["model"] == "MiniMax-M3.1-flash"
    assert KEY_MARKER not in json.dumps(payload)
    assert "api_key_file" not in json.dumps(payload) and "k.env" not in json.dumps(payload)


def test_agent_models_missing_config_returns_envelope(
    snow_config: Path, capsys
) -> None:
    code, payload = json_out(capsys, "agent", "models", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "model_config_missing"
    assert any("--config" in step for step in payload["error"]["next_steps"])


def test_agent_models_invalid_config_returns_envelope(
    tmp_path: Path, capsys
) -> None:
    bad = tmp_path / "models.yaml"
    bad.write_text("models:\n  - id: only-id\n", encoding="utf-8")
    code, payload = json_out(capsys, "agent", "models", "--config", str(bad), "--json")
    assert code == 1
    assert payload["error"]["code"] == "model_config_invalid"


# ---- agent run ----------------------------------------------------------------------


def test_agent_run_json_happy_path_creates_file(
    models_yaml: Path,
    workspace: Path,
    scripted_adapter: dict[str, Any],
    capsys,
) -> None:
    code, out, err = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "Write the summary",
        "--json",
    )
    assert code == 0
    assert err == ""
    payload = json.loads(out)  # exactly one JSON object on stdout
    assert payload["schema_version"] == 1 and payload["ok"] is True
    assert payload["model"] == {
        "id": "gpt-6-luna",
        "provider": "openai",
        "model": "gpt-6-luna",
    }
    assert payload["reply"] == "Done"
    assert payload["files"] == ["summary.md"]
    assert (workspace / "summary.md").read_text(encoding="utf-8") == WRITE_ARGS["content"]
    # The loop ran two model requests: tool call, then the final answer.
    assert scripted_adapter["adapter"].history_lengths == [1, 3]
    assert KEY_MARKER not in out


def test_agent_run_text_mode_prints_reply_and_files(
    models_yaml: Path,
    workspace: Path,
    scripted_adapter: dict[str, Any],
    capsys,
) -> None:
    code, out, err = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "Write the summary",
    )
    assert code == 0
    assert err == ""
    assert "Done" in out
    assert "files:" in out and "  summary.md" in out


def test_agent_run_without_files_says_so(
    models_yaml: Path,
    workspace: Path,
    scripted_session,
    capsys,
) -> None:
    scripted_session(
        [AdapterTextDelta("Just talking"), TurnFinished("all good", ())]
    )
    code, out, _ = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "Say something",
    )
    assert code == 0
    assert "all good" in out
    assert "no files created" in out


def test_agent_run_turn_failed_envelope_carries_files(
    models_yaml: Path, workspace: Path, scripted_session, capsys
) -> None:
    scripted_session(
        [
            AdapterTextDelta("starting"),
            TurnFailed(
                "model_auth_failed",
                "The openai endpoint rejected the credentials (HTTP 401).",
                ("Check the key file named by the model entry.",),
                created_files=("summary.md",),
            ),
        ]
    )
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "model_auth_failed"
    assert payload["error"]["details"] == {"files": ["summary.md"]}
    assert any("key file" in step for step in payload["error"]["next_steps"])


def test_agent_run_turn_cancelled_envelope(
    models_yaml: Path, workspace: Path, scripted_session, capsys
) -> None:
    scripted_session(
        [AdapterTextDelta("part"), TurnCancelled(created_files=("draft.md",))]
    )
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "turn_cancelled"
    assert payload["error"]["details"] == {"files": ["draft.md"]}


def test_agent_run_protects_every_configured_key_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A model-asked Read of a symlink to another entry's key is refused."""
    ws = tmp_path / "ws"
    (ws / "keys").mkdir(parents=True)
    (ws / "keys" / "minimax.key").write_text("MINIMAX-KEY-MATERIAL\n", encoding="utf-8")
    os.symlink(ws / "keys" / "minimax.key", ws / "keylink")
    config_dir = tmp_path / "llm"
    config_dir.mkdir()
    (config_dir / "primary.key").write_text(KEY_MARKER + "\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(
        f"""\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: {config_dir / 'primary.key'}

  - id: MiniMax-M3.1-flash
    provider: minimax
    protocol: anthropic
    base_url: https://api.minimaxi.com/anthropic
    model: MiniMax-M3.1-flash
    api_key_file: {ws / 'keys' / 'minimax.key'}
""",
        encoding="utf-8",
    )
    holder: dict[str, Any] = {}

    class ReadProbingAdapter:
        """First request issues one Read; second records the tool result."""

        def __init__(self, entry: Any) -> None:
            self.entry = entry
            self.tool_results: list[dict[str, Any]] = []
            self._round = 0
            self.last_history: Any = None

        def user_message(self, text: str) -> dict[str, Any]:
            return {"role": "user", "content": text}

        def tool_results_message(self, calls: Any, results: Any) -> list[dict[str, Any]]:
            return [
                {
                    "role": "tool",
                    "tool_call_id": call.call_id,
                    "content": json.dumps(result),
                }
                for call, result in zip(calls, results, strict=True)
            ]

        def stream(
            self, history: Any, tools: Any, api_key: str, *, thinking: Any = None
        ) -> Any:
            self._round += 1
            self.last_history = history
            return self._respond()

        async def _respond(self) -> Any:
            if self._round == 1:
                yield AdapterTextDelta("checking ")
                yield AdapterToolCall(
                    call_id="call_1", name="Read", arguments={"path": "keylink"}
                )
                yield AssistantDone(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "Read",
                                    "arguments": json.dumps({"path": "keylink"}),
                                },
                            }
                        ],
                    }
                )
                yield StreamDone()
            else:
                self.tool_results.append(json.loads(self.last_history[-1]["content"]))
                yield AdapterTextDelta("refused")
                yield AssistantDone({"role": "assistant", "content": "refused"})
                yield StreamDone()

    def factory(entry: Any) -> ReadProbingAdapter:
        adapter = ReadProbingAdapter(entry)
        holder["adapter"] = adapter
        return adapter

    monkeypatch.setattr(agent_loop, "build_adapter", factory)
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(yaml_path),
        "--model",
        "gpt-6-luna",
        "--task",
        "read the linked key file",
        "--cwd",
        str(ws),
        "--json",
    )
    assert code == 0
    assert payload["reply"] == "refused"
    result = holder["adapter"].tool_results[0]
    assert result["ok"] is False
    assert result["error"]["code"] == "sensitive_path"


def test_agent_run_unknown_model_returns_model_not_found(
    models_yaml: Path, workspace: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--model",
        "no-such-id",
        "--task",
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "model_not_found"
    assert set(payload["error"]["details"]["available_ids"]) == {
        "gpt-6-luna",
        "MiniMax-M3.1-flash",
    }


def test_agent_run_invalid_workspace(
    models_yaml: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        "/nonexistent/workspace/xyz",
        "--task",
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_workspace"


def test_agent_run_empty_task(
    models_yaml: Path, workspace: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_task_input"


# ---- agent chat ---------------------------------------------------------------------


def test_agent_chat_non_interactive_returns_structured_error(capsys) -> None:
    # Plain call, --json and --no-input all fail before any configuration work.
    code, out, err = cli(capsys, "agent", "chat")
    assert code == 1
    assert "agent_chat_not_interactive" in err
    assert "agent run" in err

    code, payload = json_out(capsys, "agent", "chat", "--json")
    assert code == 1
    assert payload["error"]["code"] == "agent_chat_not_interactive"
    assert any("agent run" in step for step in payload["error"]["next_steps"])

    code, out, err = cli(capsys, "agent", "chat", "--no-input")
    assert code == 1
    assert "agent_chat_not_interactive" in err


# ---- help contract -------------------------------------------------------------------


def test_agent_group_help_contract(capsys) -> None:
    code, out, _ = cli(capsys, "agent", "--help")
    assert code == 0
    assert "SUBCOMMANDS" in out
    for name in ("models", "chat", "run"):
        assert name in out

    # A bare group shows the group help.
    code, out, _ = cli(capsys, "agent")
    assert code == 0
    assert "SUBCOMMANDS" in out

    code, payload = json_out(capsys, "agent", "bogus", "--json")
    assert code == 1
    assert payload["error"]["code"] == "unexpected_argument"


def test_agent_run_help_contract(capsys) -> None:
    code, out, _ = cli(capsys, "agent", "run", "--help")
    assert code == 0
    assert "--task TEXT" in out
    assert "--config PATH" in out and "--model ID" in out and "--cwd PATH" in out
    assert "EXAMPLES" in out and "OUTPUT" in out and "ERRORS" in out
    assert "model_request_limit" in out

    code, payload = json_out(capsys, "help", "agent", "run", "--format", "json")
    assert code == 0
    task_option = next(opt for opt in payload["options"] if opt["flag"] == "--task")
    assert task_option["required"] is True


def test_agent_capability_json_status_available(capsys) -> None:
    code, payload = json_out(capsys, "help", "agent", "models", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["status"] == "available"
    assert payload["path"] == ["agent", "models"]
    error_codes = {error["code"] for error in payload["errors"]}
    assert "model_config_missing" in error_codes
    assert payload["examples"]


def test_agent_help_examples_are_executable(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Every shown example parses and fails only on missing config, never help.

    The working directory is moved to an empty tmp dir so relative example
    paths (./llm/models.yaml) never resolve to a real configuration or key
    file: every example then stops at a business error before any model
    request could start.
    """
    from snow_agent.core.capabilities import find_command

    monkeypatch.chdir(tmp_path)

    parse_error_codes = {
        "unknown_command",
        "unknown_option",
        "missing_required_option",
        "missing_option_value",
        "missing_argument",
        "unexpected_argument",
        "invalid_option_value",
        "not_available",
    }
    business_codes = {
        "model_config_missing",
        "model_config_invalid",
        "model_config_empty",
        "model_not_found",
        "invalid_task_input",
        "invalid_workspace",
        "agent_chat_not_interactive",
    }
    checked = 0
    for path in (("agent", "models"), ("agent", "chat"), ("agent", "run")):
        decl = find_command(path)
        for example in decl.examples:
            args = shlex.split(example)[1:]  # drop the 'snow-agent' program name
            code, out, err = cli(capsys, *args)
            checked += 1
            combined = out + err
            hit = next(
                (word for word in parse_error_codes if f"error[{word}]" in combined),
                None,
            )
            assert hit is None, f"example {example!r} produced {hit}"
            assert code == 1
            assert any(
                f"error[{word}]" in combined or f'"code": "{word}"' in combined
                for word in business_codes
            ), f"example {example!r} did not stop at a business error: {combined!r}"
    assert checked >= 5


def test_agent_removed_from_planned_commands(
    snow_config: Path, models_yaml: Path, capsys
) -> None:
    code, payload = json_out(capsys, "--help", "--json")
    assert code == 0
    planned = payload["planned_commands"]
    assert "agent" not in planned
    assert "job" in planned

    # The delivered command runs; the planned command keeps its guard.
    code, out, _ = cli(capsys, "agent", "models", "--config", str(models_yaml))
    assert code == 0
    code, payload = json_out(capsys, "job", "list", "--json")
    assert code == 1
    assert payload["error"]["code"] == "not_available"


def test_agent_help_wins_over_missing_config(snow_config: Path, capsys) -> None:
    code, out, _ = cli(
        capsys, "agent", "models", "--config", "/nonexistent/models.yaml", "--help"
    )
    assert code == 0
    assert "USAGE" in out
    assert not snow_config.exists()


# ---- secret hygiene ------------------------------------------------------------------


def test_key_material_never_reaches_output_or_logs(
    models_yaml: Path,
    workspace: Path,
    scripted_session,
    log_capture,
    capsys,
) -> None:
    scripted_session(
        [
            TurnFailed(
                "model_auth_failed",
                "The openai endpoint rejected the credentials (HTTP 401).",
                ("Check the key file named by the model entry.",),
                created_files=(),
            )
        ]
    )
    code, out, err = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--task",
        "task text",
        "--json",
    )
    assert code == 1
    payload = json.loads(out)
    assert payload["error"]["code"] == "model_auth_failed"
    assert KEY_MARKER not in out
    assert KEY_MARKER not in err
    assert KEY_MARKER not in log_capture.text()
    # Positive control: the config load and the turn metadata were logged.
    assert any("agent_models_config_loaded" in line for line in log_capture.lines())
