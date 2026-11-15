"""Task contracts: evidence schemas, validation policy and agent prompts.

The prompts embed the calibration and reporting contract from the delegation
requirements: the plan snapshot is immutable, the goal and acceptance
criteria never shrink, and a text reply never replaces a stage report.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from . import task_git
from .errors import SnowError

EVIDENCE_SCHEMA_VERSION = 1
MAX_INPUT_BYTES = 256 * 1024
MAX_EVIDENCE_BYTES = 256 * 1024

CALIBRATION_PROMPT = (
    "开始修改代码前，先读取当前源码、项目指令与本任务方案。此前排队任务可能已经改变实现。"
    "保持本任务目标、需求边界与验收标准不变，检查方案中的路径、接口、依赖和步骤是否需要按当前代码调整；"
    "记录必要调整后再实施。若目标已被实现，核实证据；若发现需求冲突或必须改变目标，停止并说明阻碍，"
    "不擅自缩减需求。不要覆盖原始方案快照。"
)

REPORT_PROMPT = (
    "实现、自验和文档同步完成后，调用 Snow 提供的完整 `task report ... --stage implemented` 命令，"
    "确认返回成功。实现阶段不要 Git Commit。Snow 验证通过并下发提交阶段后，生成提交信息，"
    "调用指定的受控 Git 脚本；确认提交成功后调用 `task report ... --stage committed` 并确认成功。"
    "文字回复“完成”不能代替上报。上报后不要继续修改源码；下一阶段由 Snow 续接本会话。"
)


def load_input_text(raw: bytes) -> str:
    """Decode a plan snapshot (UTF-8) and enforce the size limit."""
    if not raw:
        raise SnowError(
            "invalid_task_input",
            "The task input is empty.",
            next_steps=("Provide a non-empty --task text or --file content.",),
        )
    if len(raw) > MAX_INPUT_BYTES:
        raise SnowError(
            "invalid_task_input",
            f"The task input exceeds {MAX_INPUT_BYTES} bytes.",
            next_steps=("Split the plan or reference project files instead of inlining them.",),
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise SnowError(
            "invalid_task_input",
            "The task input is not valid UTF-8 text.",
            next_steps=("Save the plan file as UTF-8.",),
        ) from err


def _inside_dir(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def parse_evidence(data: dict[str, Any], stage: str) -> dict[str, Any]:
    """Structural validation shared by both evidence stages."""
    if not isinstance(data, dict) or data.get("schema_version") != EVIDENCE_SCHEMA_VERSION:
        raise SnowError(
            "invalid_evidence",
            f"The {stage} evidence must be an object with schema_version"
            f" {EVIDENCE_SCHEMA_VERSION}.",
            next_steps=("Regenerate the evidence file from the injected template.",),
        )
    return data


def validate_implemented_evidence(
    data: dict[str, Any],
    *,
    task_dir: Path,
    repo_paths: list[str],
    snapshots: dict[str, task_git.RepoSnapshot],
) -> dict[str, Any]:
    """Validate ``implemented.json`` against the frozen repo set and reality.

    ``snapshots`` must be taken from the workspace right before this check so
    the declared change list is compared with the actual git state.
    """
    parse_evidence(data, "implemented")
    adjustments = data.get("plan_adjustments_file")
    if not isinstance(adjustments, str) or not adjustments:
        raise SnowError(
            "invalid_evidence",
            "plan_adjustments_file is required (record the calibration outcome even"
            " when nothing changed).",
            next_steps=(
                "Write the calibration record to the task products directory and"
                " reference it by file name.",
            ),
        )
    adjustments_path = task_dir / adjustments
    if not _inside_dir(adjustments_path, task_dir) or not adjustments_path.is_file():
        raise SnowError(
            "invalid_evidence",
            f"plan_adjustments_file {adjustments!r} must be an existing file inside"
            " the task directory.",
            next_steps=("Write plan-adjustments.md into the task products directory.",),
        )
    no_change = data.get("no_change")
    if not isinstance(no_change, bool):
        raise SnowError(
            "invalid_evidence",
            "no_change must be a boolean.",
            next_steps=("Set no_change true only when the plan needs no code change.",),
        )
    changes = data.get("changes")
    if not isinstance(changes, list):
        raise SnowError("invalid_evidence", "changes must be a list.")
    declared: dict[str, list[str]] = {}
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("repo"), str):
            raise SnowError("invalid_evidence", "each change needs a repo path.")
        repo = change["repo"]
        if repo not in repo_paths:
            raise SnowError(
                "invalid_evidence",
                f"change repo {repo!r} is not part of the frozen repository set.",
                next_steps=("Declare changes only for repositories of this project.",),
            )
        paths = change.get("paths")
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise SnowError("invalid_evidence", "each change needs a list of paths.")
        declared.setdefault(repo, []).extend(paths)
    actual = {
        repo: [change["path"] for change in snapshot.changes]
        for repo, snapshot in snapshots.items()
    }
    for repo in repo_paths:
        declared_set = sorted(set(declared.get(repo, [])))
        actual_set = sorted(set(actual.get(repo, [])))
        if declared_set != actual_set:
            raise SnowError(
                "change_list_mismatch",
                f"The declared change list for {repo!r} does not match the actual git"
                " changes.",
                next_steps=(
                    "List exactly the files git reports as added/modified/deleted/"
                    "renamed; no extra or missing entries.",
                ),
                details={"declared": declared_set, "actual": actual_set},
            )
    if no_change and any(actual.get(repo) for repo in repo_paths):
        raise SnowError(
            "invalid_evidence",
            "no_change is true but the workspace has changes.",
            next_steps=("Set no_change false and list the changed paths.",),
        )
    if not no_change and not any(declared.values()):
        raise SnowError(
            "invalid_evidence",
            "changes is empty but no_change is false.",
            next_steps=("Declare the changed paths, or set no_change true.",),
        )
    validation = data.get("validation")
    if not isinstance(validation, list) or not validation:
        raise SnowError(
            "invalid_evidence",
            "validation must list at least one verification command.",
            next_steps=(
                "Provide the project's test/build command as argv; Snow re-runs it"
                " independently and does not accept a textual 'verified'.",
            ),
        )
    seen_argv: list[list[str]] = []
    for item in validation:
        if not isinstance(item, dict) or not isinstance(item.get("repo"), str):
            raise SnowError("invalid_evidence", "each validation entry needs a repo path.")
        if item["repo"] not in repo_paths:
            raise SnowError(
                "invalid_evidence",
                f"validation repo {item['repo']!r} is not part of the frozen"
                " repository set.",
            )
        argv = item.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise SnowError(
                "invalid_evidence",
                "each validation entry needs a non-empty argv list of strings.",
            )
        reason = task_git._deny_validation_argv(argv)
        if reason:
            raise SnowError(
                "invalid_validation_command",
                f"The validation command was rejected: {reason}.",
                next_steps=(
                    "Use the project's normal test/build entry point as a direct"
                    " argv without privilege escalation or shell -c strings.",
                ),
                details={"argv": argv},
            )
        seen_argv.append(argv)
    return {
        "adjustments_path": str(adjustments_path),
        "no_change": no_change,
        "declared": declared,
        "validation": [
            {"repo": item["repo"], "argv": item["argv"]} for item in validation
        ],
    }


def validate_committed_evidence(
    data: dict[str, Any],
    *,
    repo_paths: list[str],
    recorded_commits: dict[str, dict[str, Any]],
    no_change: bool,
) -> dict[str, Any]:
    """Validate ``committed.json`` against Snow's own commit records."""
    parse_evidence(data, "committed")
    if no_change:
        if data.get("commits"):
            raise SnowError(
                "invalid_evidence",
                "The task was validated as no-change but commits were declared.",
                next_steps=("Report the no-change result without commit hashes.",),
            )
        if not data.get("no_change"):
            raise SnowError(
                "invalid_evidence",
                "no_change must be true in committed.json for a no-change task.",
                next_steps=("Do not create empty commits; report no_change true.",),
            )
        return {"no_change": True, "commits": {}}
    commits = data.get("commits")
    if not isinstance(commits, list) or not commits:
        raise SnowError(
            "invalid_evidence",
            "commits must list one entry per repository with changes.",
            next_steps=("Report the parent and head returned by the commit script.",),
        )
    reported: dict[str, dict[str, str]] = {}
    for entry in commits:
        if not isinstance(entry, dict) or not isinstance(entry.get("repo"), str):
            raise SnowError("invalid_evidence", "each commit entry needs a repo path.")
        repo = entry["repo"]
        if repo not in repo_paths:
            raise SnowError(
                "invalid_evidence",
                f"commit repo {repo!r} is not part of the frozen repository set.",
            )
        for key in ("parent", "head"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise SnowError(
                    "invalid_evidence",
                    f"commit entry for {repo!r} is missing {key}.",
                )
        reported[repo] = {"parent": entry["parent"], "head": entry["head"]}
    for repo, record in recorded_commits.items():
        got = reported.get(repo)
        if got is None:
            raise SnowError(
                "invalid_evidence",
                f"No commit was reported for {repo!r}.",
                next_steps=("Report every repository the commit script committed.",),
            )
        if got["head"] != record["head"] or got["parent"] != record["parent"]:
            raise SnowError(
                "commit_hash_mismatch",
                f"The reported hashes for {repo!r} do not match Snow's commit records.",
                next_steps=(
                    "Report the hashes returned by the controlled commit script.",
                ),
                details={"recorded": record, "reported": got},
            )
    for repo in reported:
        if repo not in recorded_commits:
            raise SnowError(
                "invalid_evidence",
                f"A commit was reported for {repo!r} but Snow recorded none.",
                next_steps=("Only report commits created by the controlled script.",),
            )
    return {"no_change": False, "commits": reported}


def read_evidence_file(path: Path) -> dict[str, Any]:
    """Read and size-check one evidence JSON file."""
    raw = path.read_bytes()
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise SnowError(
            "invalid_evidence",
            f"The evidence file exceeds {MAX_EVIDENCE_BYTES} bytes.",
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "invalid_evidence",
            f"The evidence file {path.name!r} is not valid UTF-8 JSON.",
            next_steps=("Regenerate it as JSON with the injected schema.",),
        ) from err
    if not isinstance(data, dict):
        raise SnowError("invalid_evidence", "The evidence file must contain a JSON object.")
    return data


# ---- prompt construction -----------------------------------------------------


def _cli_label(cli_argv: list[str]) -> str:
    return " ".join(cli_argv)


def build_implement_prompt(
    *,
    task_id: str,
    input_path: Path,
    task_dir: Path,
    cli_argv: list[str],
) -> str:
    report_cmd = (
        f"{_cli_label(cli_argv)} task report {task_id} --stage implemented"
        f" --evidence-file {task_dir / 'products' / 'implemented.json'}"
    )
    return (
        "你是被 Snow 委派的执行 Agent。本提示由 Snow 生成，包含任务契约与方案引用。\n\n"
        "## 方案校准\n"
        f"{CALIBRATION_PROMPT}\n\n"
        "## 原始方案（只读快照，不得修改）\n"
        f"先完整读取：{input_path}\n\n"
        "## 执行产物目录\n"
        f"- 方案调整记录（必须创建，无调整也要写明检查结论）："
        f"{task_dir / 'products' / 'plan-adjustments.md'}\n"
        f"- 实现上报证据：{task_dir / 'products' / 'implemented.json'}\n\n"
        "## 上报契约\n"
        f"{REPORT_PROMPT}\n\n"
        f"实现完成后的上报命令（完整执行并确认返回成功）：\n{report_cmd}\n\n"
        "implemented.json 结构（schema_version=1）：\n"
        '{"schema_version": 1, "plan_adjustments_file": "products/plan-adjustments.md",'
        ' "changes": [{"repo": "<repo>", "paths": ["src/a.py"]}],'
        ' "validation": [{"repo": "<repo>", "argv": ["python3", "-m", "pytest", "-q"]}],'
        ' "no_change": false}\n'
        "repo 使用下方列出的仓库绝对路径；changes.paths 必须与 git 实际变更一致；"
        "若方案已由前序任务完成，设 no_change=true 并仍提供验证命令。\n\n"
        "## 本任务仓库\n"
        "__REPOS__\n\n"
        "## 结束本轮前必须完成（缺一不可）\n"
        "1. 已运行自验且通过；\n"
        "2. 已写入 plan-adjustments.md 与 implemented.json；\n"
        "3. 已执行下面的上报命令，且输出包含 \"accepted\"：\n"
        f"{report_cmd}\n"
        "在本轮最终回复之前完成上报；不要以文字说明代替上报，也不要先结束回复再等下一轮提示。\n"
    )


def build_missing_report_prompt(
    *,
    task_id: str,
    stage: str,
    task_dir: Path,
    cli_argv: list[str],
    known_commits: list[dict[str, str]] | None = None,
) -> str:
    stage_cmd = (
        f"{_cli_label(cli_argv)} task report {task_id} --stage {stage}"
        f" --evidence-file {task_dir / 'products' / f'{stage}.json'}"
    )
    lines = [
        f"Snow 未收到本任务 {stage} 阶段的有效上报，但你已结束本轮回复。",
        "不要重新开发，不要重复 Git Commit；只检查事实并补齐上报。",
        f"缺少阶段：{stage}",
        f"补报命令（完整执行并确认返回成功）：\n{stage_cmd}",
        f"证据文件路径：{task_dir / 'products' / f'{stage}.json'}",
    ]
    if stage == "implemented":
        lines.append(
            "implemented.json 按之前注入的结构生成；如实现尚未完成，先完成最小必要工作再上报。"
        )
    else:
        lines.append(
            "committed.json 包含各仓库 parent/head 或 no_change=true。"
            "提交必须通过受控提交脚本完成，不要手动 git commit。"
        )
    if known_commits:
        recorded = "; ".join(f"{c['repo']}: {c['head']}" for c in known_commits)
        lines.append(
            f"Snow 记录到以下提交已经存在：{recorded}。禁止再次提交；只补写 committed.json 并上报。"
        )
    return "\n".join(lines)


def build_repair_prompt(*, task_id: str, failure: dict[str, Any], cli_argv: list[str]) -> str:
    return (
        f"Snow 对任务 {task_id} 的独立验证未通过，需要你在本会话中修复后重新上报 implemented。\n"
        f"失败摘要：{json.dumps(failure, ensure_ascii=False)}\n"
        "修复后重新运行自验，更新 implemented.json 并再次调用上报命令；"
        "不要缩减目标或验收标准。\n"
        f"上报命令：{_cli_label(cli_argv)} task report {task_id} --stage implemented"
        " --evidence-file <implemented.json 路径>\n"
    )


def build_commit_prompt(
    *,
    task_id: str,
    task_dir: Path,
    cli_argv: list[str],
) -> str:
    script = task_dir / "commit.py"
    message_path = task_dir / "products" / "commit-message.txt"
    return (
        f"实现已通过 Snow 独立验证。现在进入任务 {task_id} 的提交阶段。\n"
        "要求：生成提交信息，调用指定提交脚本；不要继续改源码，不要重复开发。\n"
        "步骤：\n"
        f"1. 将提交信息写入 {message_path}（首行为标题）。\n"
        f"2. 执行受控提交脚本：{script} {message_path}\n"
        "3. 脚本返回各仓库 parent/head（或 no_change）后，生成 committed.json：\n"
        '{"schema_version": 1, "commits": [{"repo": "<repo>", "parent": "<parent>",'
        ' "head": "<head>"]}（无变更时 {"schema_version": 1, "no_change": true}）\n'
        f"4. 上报并确认成功：{_cli_label(cli_argv)} task report {task_id} --stage committed"
        f" --evidence-file {task_dir / 'products' / 'committed.json'}\n"
        "不要手动执行 git commit、push、amend 或 reset；提交只经由脚本完成。\n"
    )


COMMIT_SCRIPT_TEMPLATE = """#!{python}
\"\"\"Snow-controlled commit entry (generated per task; read-only contract).

Reads the commit message file path from argv, authenticates against the task
IPC socket using the environment injected by Snow, and asks the Snow worker
to stage and commit exactly the validated paths. Never commits anything else.
\"\"\"
from __future__ import annotations

import json
import os
import socket
import sys


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: commit.py COMMIT_MESSAGE_FILE", file=sys.stderr)
        return 2
    sock_path = os.environ.get("SNOW_TASK_SOCKET")
    token = os.environ.get("SNOW_REPORT_TOKEN")
    if not sock_path or not token:
        print("error: missing task environment (SNOW_TASK_SOCKET/SNOW_REPORT_TOKEN)",
              file=sys.stderr)
        return 2
    request = {{
        "op": "commit",
        "token": token,
        "task_id": os.environ.get("SNOW_TASK_ID", ""),
        "attempt_id": os.environ.get("SNOW_ATTEMPT_ID", ""),
        "commit_message_path": os.path.abspath(sys.argv[1]),
    }}
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(300)
    try:
        client.connect(sock_path)
        client.sendall((json.dumps(request) + "\\n").encode("utf-8"))
        chunks = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\\n" in chunk:
                break
    except OSError as err:
        print(f"error: task IPC unreachable: {{err}}", file=sys.stderr)
        return 1
    finally:
        client.close()
    try:
        response = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        print("error: malformed IPC response", file=sys.stderr)
        return 1
    print(json.dumps(response, ensure_ascii=False, indent=2))
    return 0 if response.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
"""


def write_commit_script(task_dir: Path) -> Path:
    """Write the per-task controlled commit script (owner read/exec only)."""
    script = task_dir / "commit.py"
    if script.exists():
        script.unlink()  # a previous round made it read-only; replace it
    body = COMMIT_SCRIPT_TEMPLATE.format(python=sys.executable or "/usr/bin/env python3")
    script.write_text(body, encoding="utf-8")
    os.chmod(script, 0o500)
    return script
