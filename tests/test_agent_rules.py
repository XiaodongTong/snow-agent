"""Rule CLI, matching and the actual chat request through a loopback model."""

import json
import os
from pathlib import Path

import pytest

from _platform_checks import assert_private
from snow_agent.cli.app import run_cli
from snow_agent.core import services
from snow_agent.core.agent_rules import chat_rules
from snow_agent.core.errors import SnowError
from test_agent_first_run_e2e import LocalEndpoints, PtyCli, _chat_env, _wait_reply


def rules(capsys, *args, error=None):
    code = run_cli(["agent", "rules", *args, "--json"])
    captured = capsys.readouterr()
    assert not captured.err
    payload = json.loads(captured.out)
    if error:
        assert code == 1 and payload["error"]["code"] == error
        assert payload["error"]["next_steps"]
    else:
        assert code == 0 and payload["ok"]
    return payload


def test_rules_cli_scopes_order_and_edit(snow_config, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert rules(capsys, "list")["rules"] == []
    assert not snow_config.exists()
    project = tmp_path / "demo"
    path = project / "ui"
    path.mkdir(parents=True)
    (tmp_path / "link").symlink_to(project, target_is_directory=True)
    assert chat_rules(path) == ""
    sub = rules(capsys, "add", "--path", "link/ui", "--prompt", "子目录")["rule"]
    assert sub["path"] == str(path.resolve())
    first = rules(capsys, "add", "--path", "demo", "--prompt", "第一个")["rule"]
    prompt = "默认中文\n保留标识符的原文。"
    general = rules(capsys, "add", "--prompt", prompt)["rule"]
    assert general["path"] is None
    second = rules(capsys, "add", "--path", "./demo/.", "--prompt", "第二个")["rule"]
    listing = rules(capsys, "list")
    assert listing["rules"] == [sub, first, general, second]
    assert_private(Path(listing["config_path"]), 0o600)
    assert rules(capsys, "list", "--cwd", "demo/ui")["rules"] == [general, first, second, sub]
    assert rules(capsys, "list", "--cwd", "demo-copy")["rules"] == [general]
    assert rules(capsys, "list", "--cwd", ".")["rules"] == [general]
    assert run_cli(["agent", "rules", "list", "--cwd", "link"]) == 0
    out = capsys.readouterr().out
    assert prompt in out and "子目录" not in out and first["id"] in out

    rid = first["id"]
    updated = rules(capsys, "update", rid, "--prompt", "改写")["rule"]
    assert updated == {**first, "prompt": "改写"}
    assert rules(capsys, "list", "--cwd", "demo")["rules"] == [general, updated, second]
    assert rules(capsys, "update", rid, "--global")["rule"]["path"] is None
    assert rules(capsys, "update", rid, "--path", "link")["rule"] == updated
    assert rules(capsys, "remove", rid)["removed"] == rid
    assert rules(capsys, "list")["rules"] == [sub, general, second]
    rules(capsys, "remove", rid, error="rule_not_found")


def test_invalid_rule_does_not_change_config(snow_config, capsys):
    saved = rules(capsys, "add", "--prompt", "keep")["rule"]
    rid = saved["id"]
    for args in [
        ("add", "--prompt", "  \n"),
        ("add", "--prompt", "oops", "--path", ""),
        ("add", "--prompt", "oops", "--path", __file__),
        ("update", rid),
        ("update", rid, "--prompt", ""),
        ("update", rid, "--global", "--path", "."),
    ]:
        rules(capsys, *args, error="invalid_arguments")
    assert rules(capsys, "list")["rules"] == [saved]


@pytest.mark.parametrize(
    "bad",
    [
        "rules: [PRIVATE",
        "rules: [{id: one, prompt: PRIVATE, path: relative}]",
        "rules: [{id: one, prompt: PRIVATE, paht: /tmp}]",
        "rules: [{id: one, prompt: PRIVATE}, {id: one, prompt: duplicate}]",
    ],
)
def test_broken_config_is_not_overwritten_or_echoed(snow_config, capsys, bad):
    snow_config.mkdir()
    file = snow_config / "rules.yaml"
    file.write_text(bad)
    failure = rules(capsys, "add", "--prompt", "another", error="rules_config_invalid")
    assert file.read_text() == bad and "PRIVATE" not in str(failure)
    with pytest.raises(SnowError, match="rules_config_invalid"):
        chat_rules(snow_config)


def _submit(cli, text):
    cli.send_and_wait(text, f"❯ {text}")
    cli.send("\r")


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_chat_sends_current_rules_once_outside_history(snow_config, tmp_path, capsys):
    workspace = tmp_path / "project" / "workspace"
    workspace.mkdir(parents=True)
    scoped = rules(capsys, "add", "--prompt", "repo-v1", "--path", str(workspace.parent))["rule"]
    rules(capsys, "add", "--prompt", "unrelated-rule", "--path", str(snow_config))
    rules(capsys, "add", "--prompt", "everywhere-rule")
    endpoints = LocalEndpoints()
    env = _chat_env(snow_config, endpoints)
    args = ["agent", "chat", "--cwd", str(workspace)]
    try:
        cli = PtyCli(args, env=env, cwd=tmp_path)
        try:
            cli.wait_for("❯ Message Snow")
            _submit(cli, "first")
            _wait_reply(cli, "echo: first (done)")
            messages = endpoints.chat_requests[-1]["messages"]
            assert [m["role"] for m in messages] == ["system", "user", "user"]
            assert "everywhere-rule" not in messages[0]["content"]
            head = messages[1]["content"]
            assert head.index("Skills available") < head.index("everywhere-rule")
            assert head.index("everywhere-rule") < head.index("repo-v1")
            assert "unrelated-rule" not in str(messages)
            assert messages[-1]["content"] == "first"
            rules(capsys, "update", scoped["id"], "--prompt", "repo-v2")
            cli.send("\x1b[Z")
            cli.wait_for("Plan mode")
            _submit(cli, "second")
            _wait_reply(cli, "echo: second (done)")
            messages = endpoints.chat_requests[-1]["messages"]
            assert messages[0]["role"] == "system" and "## Plan mode" in messages[0]["content"]
            assert messages[1]["role"] == "user" and "repo-v2" in messages[1]["content"]
            assert "repo-v1" not in str(messages) and str(messages).count("repo-v2") == 1
            assert str(messages).count("everywhere-rule") == 1
            _submit(cli, "/exit")
            assert cli.wait_exit() == 0
        finally:
            cli.close()

        sid = services.agent_sessions_list(cwd=str(workspace))["sessions"][0]["session_id"]
        stored = services.agent_sessions_show(sid, include_messages=True)
        assert "repo-v" not in str(stored) and "everywhere-rule" not in str(stored)
        rules(capsys, "remove", scoped["id"])
        cli = PtyCli([*args, "--continue"], env=env, cwd=tmp_path)
        try:
            cli.wait_for("❯ Message Snow")
            _submit(cli, "third")
            _wait_reply(cli, "echo: third (done)")
            messages = endpoints.chat_requests[-1]["messages"]
            assert "repo-v" not in str(messages) and str(messages).count("everywhere-rule") == 1
            assert messages[2]["content"] == "first"
            _submit(cli, "/exit")
            assert cli.wait_exit() == 0
        finally:
            cli.close()
        services.agent_run_task("standalone", None, None, str(workspace))
        assert "everywhere-rule" not in str(endpoints.chat_requests[-1])
    finally:
        endpoints.stop()
