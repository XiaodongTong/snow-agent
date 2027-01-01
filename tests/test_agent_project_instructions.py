"""Default system prompt split and AGENTS.md chains."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import build_primer, prepare_request
from snow_agent.core.agent_goal_verify import REVIEWER_PRIMER, ReadOnlyAgentTools
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_plan import PLAN_MODE_DIRECTIVE
from snow_agent.core.agent_project_instructions import (
    MAX_FILE_BYTES,
    ProjectInstructions,
    find_root,
    note_access,
)
from snow_agent.core.agent_prompt import DEFAULT_SYSTEM_PROMPT, subagent_system_prompt
from snow_agent.core.model_adapter import (
    AnthropicModelAdapter,
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
)
from snow_agent.core.model_messages import NeutralMessage, TextPart, ToolCall, ToolResultPart
from test_agent_plan import install_adapter, turn

ENTRY = ModelEntry(
    "local/test", "local", "openai", "https://example.invalid/v1", "test", Path("key"),
    context_window=8000,
)


def _tree(tmp: Path) -> Path:
    repo = tmp / "repo"
    for rel, text in (
        ("AGENTS.md", "ROOT-RULE"),
        ("api/AGENTS.md", "API-RULE"),
        ("api/v2/AGENTS.md", "V2-RULE"),
        ("web/AGENTS.md", "WEB-RULE"),
        ("vendor/lib/AGENTS.md", "LIB-RULE"),
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (repo / ".git").mkdir()
    (repo / "vendor" / "lib" / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
    return repo


def test_primer_keeps_dynamic_text_out_of_system() -> None:
    head = build_primer(
        DEFAULT_SYSTEM_PROMPT, "PRIMER-MARKER", plan_mode=True, rules="RULE-MARKER",
    )
    assert [message.role for message in head] == ["system", "user"]
    assert head[0]["content"].startswith("You are Snow.")
    assert head[0]["content"].endswith(PLAN_MODE_DIRECTIVE)
    assert "PRIMER-MARKER" not in head[0]["content"]
    assert "RULE-MARKER" not in head[0]["content"]
    assert head[1]["content"] == "PRIMER-MARKER\n\nRULE-MARKER"
    scoped = subagent_system_prompt("ROLE")
    assert scoped.startswith("ROLE") and "parent session" in scoped
    assert "Ask only when blocked" not in scoped


def test_main_and_child_prompts_require_user_authority_for_side_effects() -> None:
    child = subagent_system_prompt("ROLE")
    for prompt in (DEFAULT_SYSTEM_PROMPT, child):
        assert "explicit user request to hand off work" in prompt
        assert "git add" in prompt and "git commit" in prompt
        assert "persistent services" in prompt and "Snow daemon" in prompt
        assert "each require explicit user authorization" in prompt
        assert "Skills grant no permissions" in prompt
    assert "Direct coding requests" not in child


def test_chains_follow_the_nearest_git_root_and_stop_without_one(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    book = ProjectInstructions(repo / "api" / "v2")
    handler = book.chain_for(repo / "api" / "v2" / "handler.py", {})
    view = book.chain_for(repo / "web" / "view.ts", {})
    lib = book.chain_for(repo / "vendor" / "lib" / "lib.c", {})
    outside = book.chain_for(tmp_path / "other.txt", {})
    assert [source.text for source in handler.sources] == ["ROOT-RULE", "API-RULE", "V2-RULE"]
    assert [source.text for source in view.sources] == ["ROOT-RULE", "WEB-RULE"]
    assert [source.text for source in lib.sources] == ["LIB-RULE"]
    assert outside.outside and outside.sources == ()
    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    (tmp_path / "plain" / "AGENTS.md").write_text("PARENT-RULE", encoding="utf-8")
    (plain / "AGENTS.md").write_text("HERE-RULE", encoding="utf-8")
    local = ProjectInstructions(plain)
    chain = local.chain_for(plain / "a.txt", {})
    assert chain.root == plain.resolve()
    assert [source.text for source in chain.sources] == ["HERE-RULE"]
    assert find_root(plain) == plain.resolve()


def test_instruction_files_reject_links_and_undecodable_bytes(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / ".git").mkdir()
    target = root / "real.md"
    target.write_text("ok", encoding="utf-8")
    link = root / "AGENTS.md"
    link.symlink_to(target)
    book = ProjectInstructions(root)
    problem = book.chain_for(root / "a.txt", {}).problem
    assert problem is not None and "symlink" in problem.reason
    link.unlink()
    link.write_bytes(b"\xff")
    problem = book.chain_for(root / "a.txt", {}).problem
    assert problem is not None and "UTF-8" in problem.reason
    link.unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(link)
    else:
        link.mkdir()
    problem = book.chain_for(root / "a.txt", {}).problem
    assert problem is not None and "regular" in problem.reason
    link.rmdir() if link.is_dir() else link.unlink()
    link.write_bytes(b"\xef\xbb\xbfBOM-RULE")
    assert book.chain_for(root / "a.txt", {}).sources[0].text == "BOM-RULE"
    link.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    problem = book.chain_for(root / "a.txt", {}).problem
    assert problem is not None and "larger than" in problem.reason


def test_unreadable_parent_does_not_guess_a_higher_root(tmp_path: Path, monkeypatch) -> None:
    blocked = tmp_path / "blocked"
    child = blocked / "child"
    child.mkdir(parents=True)
    if os.name == "nt" or os.geteuid() == 0:
        original = os.lstat

        def denied(path, *args, **kwargs):
            if Path(path) == child / ".git":
                raise PermissionError(path)
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", denied)
    else:
        blocked.chmod(0)
    try:
        found = find_root(child)
    finally:
        blocked.chmod(stat.S_IRWXU)
    assert not isinstance(found, Path)
    assert "permission denied" in found.reason


def _paired(history) -> dict:
    found = {}
    for message in history:
        for part in message.parts:
            if isinstance(part, ToolResultPart):
                found[part.call_id] = json.loads(part.content)
    return found


def test_a_missing_chain_writes_nothing_and_the_next_request_carries_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _tree(tmp_path)
    seen: list[list[str]] = []

    def script(entry, history, schemas):
        del entry, schemas
        texts = [message["content"] for message in history if isinstance(message["content"], str)]
        seen.append(texts)
        paired = _paired(history)
        if any(item.get("ok") for item in paired.values()):
            return "done"
        if not any("WEB-RULE" in text for text in texts):
            return [ToolCall("w", "Write", {"file_path": "../../web/new/file.txt", "content": "x\n"})]
        return [ToolCall("w2", "Write", {"file_path": "../../web/new/file.txt", "content": "x\n"})]

    install_adapter(monkeypatch, script)
    tools = AgentTools(repo / "api" / "v2", config_dir=tmp_path / "config")
    session = AgentSession(
        ENTRY, tools, primer="PRIMER-MARKER", system_prompt=DEFAULT_SYSTEM_PROMPT,
    )
    events = turn(session, "fix both")
    assert events[-1].reply == "done"
    assert (repo / "web" / "new" / "file.txt").read_text(encoding="utf-8") == "x\n"
    assert seen[0][0] == DEFAULT_SYSTEM_PROMPT
    assert "PRIMER-MARKER" in seen[0][1]
    assert "WEB-RULE" not in "\n".join(seen[0])
    assert "V2-RULE" in "\n".join(seen[0])
    assert "WEB-RULE" in "\n".join(seen[1])
    assert seen[1][: len(seen[0])] == seen[0]
    web = next(text for text in seen[1] if "WEB-RULE" in text)
    assert "API-RULE" not in web


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_first_write_after_bash_in_nested_repo_without_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str,
) -> None:
    root = tmp_path / "outer"
    (root / "pkg" / ".git").mkdir(parents=True)
    target = root / "pkg" / "src" / "file.txt"
    params = {"file_path": str(target)}
    if tool == "Edit":
        target.parent.mkdir()
        target.write_text("old\n", encoding="utf-8")
        params.update(old_string="old", new_string="new")
    else:
        params["content"] = "new\n"

    def script(entry, history, schemas):
        paired = _paired(history)
        if "b" not in paired:
            return [ToolCall("b", "Bash", {"command": "ls -a pkg"})]
        if "w" not in paired:
            return [ToolCall("w", tool, params)]
        return "done"

    requests = install_adapter(monkeypatch, script)
    tools = AgentTools(root, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, system_prompt=DEFAULT_SYSTEM_PROMPT)
    assert turn(session, "update file")[-1].reply == "done"
    assert len(requests) == 3
    paired = _paired(requests[-1][0])
    assert paired["b"]["ok"] and paired["w"]["ok"]
    assert target.read_text(encoding="utf-8") == "new\n"


def test_empty_chain_is_rechecked_when_instructions_appear(tmp_path: Path) -> None:
    repo = tmp_path / "pkg"
    (repo / ".git").mkdir(parents=True)
    book = ProjectInstructions(tmp_path)
    book.blocks(0)
    book.commit()
    target = repo / "file.txt"
    assert book.authorize(target) is None
    agents = repo / "AGENTS.md"
    agents.write_text("NEW-RULE", encoding="utf-8")
    code, _message = book.authorize(target)
    assert code == "project_instructions_changed"
    agents.write_bytes(b"\xff")
    code, _message = book.authorize(target)
    assert code == "project_instructions_unavailable"


def test_same_chain_new_file_needs_no_extra_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _tree(tmp_path)

    def script(entry, history, schemas):
        del entry, schemas
        if not any(getattr(part, "name", None) == "Write" for message in history for part in message.parts):
            return [ToolCall("w", "Write", {"file_path": "fresh.txt", "content": "ok\n"})]
        return "done"

    install_adapter(monkeypatch, script)
    tools = AgentTools(repo / "api" / "v2", config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, system_prompt=DEFAULT_SYSTEM_PROMPT)
    assert turn(session, "add fresh")[-1].reply == "done"
    assert (repo / "api" / "v2" / "fresh.txt").read_text(encoding="utf-8") == "ok\n"


def test_a_changed_instruction_file_blocks_the_next_write(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / ".git").mkdir()
    agents = root / "AGENTS.md"
    agents.write_text("KEEP", encoding="utf-8")
    book = ProjectInstructions(root)
    book.blocks(0)
    book.commit()
    target = root / "a.txt"
    assert book.authorize(target) is None
    agents.write_text("CHANGED", encoding="utf-8")
    code, _message = book.authorize(target)
    assert code == "project_instructions_changed"


def test_direct_writes_stay_open_until_a_request_is_sent(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    tools = AgentTools(root, config_dir=tmp_path / "config")
    result = tools.execute("Write", {"file_path": "a.txt", "content": "yes\n"})
    assert result["ok"] is True


def test_reviewer_and_protocols_do_not_mix_the_main_prompt(tmp_path: Path) -> None:
    reviewer = AgentSession(ENTRY, ReadOnlyAgentTools(tmp_path), primer=REVIEWER_PRIMER)
    assert reviewer.primer_count == 1
    assert reviewer.history[0].role == "user"
    assert "You are Snow." not in reviewer.history[0]["content"]
    head = build_primer(DEFAULT_SYSTEM_PROMPT, "PRIMER-MARKER", plan_mode=False)
    request = prepare_request(
        [*head, NeutralMessage("user", (TextPart("task"),))],
        (),
        primer_count=2,
        context_window=8000,
    )
    assert [message.role for message in request.messages[:2]] == ["system", "user"]
    assert request.messages[0]["content"] == DEFAULT_SYSTEM_PROMPT
    assert "PRIMER-MARKER" not in request.messages[0]["content"]
    for adapter in (
        OpenAIModelAdapter(ENTRY),
        OpenAIResponsesModelAdapter(ENTRY),
        AnthropicModelAdapter(ENTRY),
    ):
        encoded = adapter.encode_history(request.messages)
        systems = [item.get("content") for item in encoded if item.get("role") == "system"]
        blob = repr(encoded)
        assert "PRIMER-MARKER" in blob
        if adapter.wire_api == "messages":
            assert systems == []
            assert "You are Snow." not in blob
        else:
            assert systems == [DEFAULT_SYSTEM_PROMPT]


def test_later_effects_in_the_batch_are_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _tree(tmp_path)
    (repo / "api" / "v2" / "readme.txt").write_text("hi\n", encoding="utf-8")
    calls: list[str] = []

    def script(entry, history, schemas):
        del entry, schemas
        if calls:
            paired = _paired(history)
            assert paired["w"]["error"]["code"] == "project_instructions_changed"
            assert paired["b"]["error"]["code"] == "project_instructions_changed"
            assert paired["r"]["ok"] is True
            return "stopped"
        calls.append("batch")
        return [
            ToolCall("w", "Write", {"file_path": "../../web/new/a.txt", "content": "a\n"}),
            ToolCall("b", "Bash", {"command": "echo ran > ../../web/ran.txt"}),
            ToolCall("r", "Read", {"file_path": "readme.txt"}),
        ]

    install_adapter(monkeypatch, script)
    tools = AgentTools(repo / "api" / "v2", config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, system_prompt=DEFAULT_SYSTEM_PROMPT)
    asyncio.run(_drive(session))
    assert not (repo / "web" / "ran.txt").exists()
    assert not (repo / "web" / "new").exists()


def test_authorized_writes_in_same_chain_run_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    repo = _tree(tmp_path)
    barrier = threading.Barrier(2, timeout=5)
    calls: list[str] = []

    def script(entry, history, schemas):
        del entry, schemas
        if calls:
            paired = _paired(history)
            assert paired["w1"]["ok"] and paired["w2"]["ok"]
            return "done"
        calls.append("batch")
        return [
            ToolCall("w1", "Write", {"file_path": "one.txt", "content": "1\n"}),
            ToolCall("w2", "Write", {"file_path": "two.txt", "content": "2\n"}),
        ]

    install_adapter(monkeypatch, script)
    tools = AgentTools(repo / "api" / "v2", config_dir=tmp_path / "config")
    original_write = tools.workspace._write

    def synced_write(path: str, content: str):
        barrier.wait()
        return original_write(path, content)

    monkeypatch.setattr(tools.workspace, "_write", synced_write)
    session = AgentSession(ENTRY, tools, system_prompt=DEFAULT_SYSTEM_PROMPT)
    asyncio.run(_drive(session))
    assert (repo / "api" / "v2" / "one.txt").read_text(encoding="utf-8") == "1\n"
    assert (repo / "api" / "v2" / "two.txt").read_text(encoding="utf-8") == "2\n"


def test_access_order_does_not_reorder_sources(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    book = ProjectInstructions(repo)
    first = book.begin_access(0)
    note_access("read", repo / "web" / "view.ts")
    book.end_access(first)
    second = book.begin_access(1)
    note_access("read", repo / "api" / "a.txt")
    book.end_access(second)
    book.observe(3)
    _lead, insertions = book.blocks(0)
    text = "\n".join(message["content"] for items in insertions.values() for message in items)
    assert text.index("API-RULE") < text.index("WEB-RULE")


async def _drive(session: AgentSession) -> None:
    async for _event in session.run_turn("edit", "key"):
        pass
