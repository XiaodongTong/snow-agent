"""项目级开发运维 skills 的验收测试。

覆盖 script/s-plan.sh、script/s-tag.sh 的固化行为，以及 skills/ 正本与
.agents/skills/ 软链接的布局完整性。脚本测试在临时目录中构造最小仓库结构，
不触碰真实 proposals/ 与版本文件。
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "skills"
AGENTS_SKILLS_DIR = REPO_ROOT / ".agents" / "skills"

VERSION_FILE_REL = "src/snow_agent/__init__.py"

README_BODY = (
    "# snow-agent\n\n"
    "已发布至 [PyPI](https://pypi.org/project/snow-agent/0.1.0/)，要求 Python >= 3.10。\n"
)


def run_script(
    script: Path, *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), *args],
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
        timeout=60,
    )


def init_version_tree(tmp_path: Path) -> Path:
    """构造 script/s-tag.sh 可运行的最小 git 仓库（脚本按自身位置定位仓库根）。"""
    repo = tmp_path / "repo"
    (repo / "script").mkdir(parents=True)
    (repo / "src" / "snow_agent").mkdir(parents=True)
    for name in ("s-tag.sh", "check_source_budget.py"):
        shutil.copy(REPO_ROOT / "script" / name, repo / "script" / name)
    (repo / VERSION_FILE_REL).write_text(
        '"""snow-agent package."""\n\n__version__ = "0.1.0"\n', encoding="utf-8"
    )
    (repo / "README.md").write_text(README_BODY, encoding="utf-8")
    git("-C", str(repo), "init", "-b", "main")
    git("-C", str(repo), "config", "user.email", "test@example.com")
    git("-C", str(repo), "config", "user.name", "test")
    git("-C", str(repo), "add", "-A")
    git("-C", str(repo), "commit", "-m", "init")
    return repo


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=60
    )
    if result.returncode != 0:
        raise AssertionError(f"git {args} failed: {result.stderr}")
    return result.stdout


def read_version(repo: Path) -> str:
    text = (repo / VERSION_FILE_REL).read_text(encoding="utf-8")
    match = re.search(r'^__version__ = "(\d+\.\d+\.\d+)"$', text, re.MULTILINE)
    assert match, text
    return match.group(1)


# ---------------------------------------------------------------------------
# 布局完整性：skills/ 正本与 .agents/skills/ 软链接一一对应
# ---------------------------------------------------------------------------


def test_canonical_skills_have_agent_symlinks() -> None:
    canonical = sorted(p.stem for p in SKILLS_DIR.glob("s-*.md"))
    assert canonical, "skills/ 下必须存在 s-* 正本"
    for name in canonical:
        link = AGENTS_SKILLS_DIR / name / "SKILL.md"
        assert link.is_symlink(), f"缺少软链接: {link}"
        assert link.resolve() == (SKILLS_DIR / f"{name}.md").resolve()
        body = link.read_text(encoding="utf-8")
        assert f"name: {name}" in body


def test_agent_skills_have_no_orphans() -> None:
    names = {p.stem for p in SKILLS_DIR.glob("s-*.md")}
    linked = {
        p.parent.name
        for p in AGENTS_SKILLS_DIR.glob("s-*/SKILL.md")
        if p.is_symlink()
    }
    assert linked <= names


def test_release_workflow_exists() -> None:
    workflow = REPO_ROOT / ".github" / "workflows" / "release.yml"
    text = workflow.read_text(encoding="utf-8")
    assert 'tags:\n      - "v*"' in text
    assert "pypa/gh-action-pypi-publish" in text
    assert "id-token: write" in text


# ---------------------------------------------------------------------------
# script/s-plan.sh
# ---------------------------------------------------------------------------


@pytest.fixture()
def plan_root(tmp_path: Path) -> Path:
    root = tmp_path / "plan-repo"
    (root / "script").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "script" / "s-plan.sh", root / "script" / "s-plan.sh")
    (root / "proposals").mkdir()
    return root


def test_s_plan_list_empty(plan_root: Path) -> None:
    result = run_script(plan_root / "script" / "s-plan.sh", "list")
    assert result.returncode == 0
    assert result.stdout.strip() == ""


def test_s_plan_list_excludes_archive_directories_and_plans(plan_root: Path) -> None:
    proposals = plan_root / "proposals"
    completed = proposals / "delegate" / "completed"
    completed.mkdir(parents=True)
    (completed / "01-archived-plan.md").touch()
    (proposals / "complete").mkdir()
    (proposals / "completed").mkdir()
    result = run_script(plan_root / "script" / "s-plan.sh", "list")
    assert result.returncode == 0
    assert result.stdout.strip() == "delegate (0)"


def test_s_plan_list_counts_numbered_plans(plan_root: Path) -> None:
    topic = plan_root / "proposals" / "delegate"
    topic.mkdir()
    (topic / "01-first-plan.md").write_text("x", encoding="utf-8")
    (topic / "02-second-plan.md").write_text("x", encoding="utf-8")
    (topic / "notes.md").write_text("x", encoding="utf-8")
    result = run_script(plan_root / "script" / "s-plan.sh", "list")
    assert result.stdout.strip() == "delegate (2)"


def test_s_plan_next_creates_first_number(plan_root: Path) -> None:
    result = run_script(
        plan_root / "script" / "s-plan.sh", "next", "delegate", "queue-impl"
    )
    assert result.returncode == 0
    expected = plan_root / "proposals" / "delegate" / "01-queue-impl-plan.md"
    assert result.stdout.strip() == str(expected)
    assert expected.parent.is_dir()


@pytest.mark.parametrize(
    ("active_number", "archived_number", "next_number"),
    [("07", "05", "08"), ("05", "08", "09"), (None, "100", "101")],
)
def test_s_plan_next_increments_highest_number(
    plan_root: Path, active_number: str | None, archived_number: str, next_number: str
) -> None:
    topic = plan_root / "proposals" / "delegate"
    completed = topic / "completed"
    completed.mkdir(parents=True)
    (completed / f"{archived_number}-archived-plan.md").touch()
    if active_number is not None:
        (topic / f"{active_number}-active-plan.md").touch()
    result = run_script(
        plan_root / "script" / "s-plan.sh", "next", "delegate", "next-step"
    )
    assert result.returncode == 0
    assert result.stdout.strip() == str(topic / f"{next_number}-next-step-plan.md")


def test_s_plan_next_rejects_bad_subject(plan_root: Path) -> None:
    for bad in ("Hello World", "kebab_case", "中文主题", ""):
        result = run_script(
            plan_root / "script" / "s-plan.sh", "next", "delegate", bad
        )
        assert result.returncode == 1, bad
        assert "kebab-case" in result.stderr


def test_s_plan_next_rejects_nested_and_reserved_topic(plan_root: Path) -> None:
    for bad in ("a/b", "complete", "completed", ".."):
        result = run_script(plan_root / "script" / "s-plan.sh", "next", bad, "topic")
        assert result.returncode == 1, bad


def test_s_plan_rejects_unknown_command(plan_root: Path) -> None:
    result = run_script(plan_root / "script" / "s-plan.sh", "bogus")
    assert result.returncode == 1


# ---------------------------------------------------------------------------
# script/s-tag.sh
# ---------------------------------------------------------------------------


def test_s_tag_patch_bump(tmp_path: Path) -> None:
    repo = init_version_tree(tmp_path)
    result = run_script(repo / "script" / "s-tag.sh", "patch")
    assert result.returncode == 0, result.stderr
    assert read_version(repo) == "0.1.1"
    assert 'snow-agent/0.1.1/' in (repo / "README.md").read_text(encoding="utf-8")
    assert git("-C", str(repo), "rev-parse", "v0.1.1").strip()
    log = git("-C", str(repo), "log", "--format=%s", "-1")
    assert log.strip() == "chore: 发布 v0.1.1"
    assert "未配置 origin，跳过推送" in result.stdout
    # 发布后工作区保持干净
    status = git("-C", str(repo), "status", "--porcelain")
    assert status == ""


def test_s_tag_minor_major_explicit(tmp_path: Path) -> None:
    for bump, expected in (("minor", "0.2.0"), ("major", "1.0.0"), ("0.3.5", "0.3.5")):
        repo = init_version_tree(tmp_path / expected.replace(".", "-"))
        result = run_script(repo / "script" / "s-tag.sh", bump)
        assert result.returncode == 0, result.stderr
        assert read_version(repo) == expected
        assert git("-C", str(repo), "rev-parse", f"v{expected}").strip()


def test_s_tag_allows_dirty_worktree(tmp_path: Path) -> None:
    """发布不校验工作区。脏 README 没有 PyPI 链接时原样进入发布提交。"""
    repo = init_version_tree(tmp_path)
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    result = run_script(repo / "script" / "s-tag.sh", "3")
    assert result.returncode == 0, result.stderr
    assert read_version(repo) == "0.1.1"
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty\n"
    assert git("-C", str(repo), "rev-parse", "v0.1.1").strip()


def test_s_tag_tags_the_current_branch(tmp_path: Path) -> None:
    """发布不要求 main，tag 打在当前分支上。"""
    repo = init_version_tree(tmp_path)
    git("-C", str(repo), "checkout", "-b", "feature")
    result = run_script(repo / "script" / "s-tag.sh", "3")
    assert result.returncode == 0, result.stderr
    assert read_version(repo) == "0.1.1"
    assert git("-C", str(repo), "branch", "--show-current").strip() == "feature"
    assert git("-C", str(repo), "rev-parse", "v0.1.1").strip()


def test_s_tag_refuses_existing_tag(tmp_path: Path) -> None:
    repo = init_version_tree(tmp_path)
    git("-C", str(repo), "tag", "v0.1.1")
    result = run_script(repo / "script" / "s-tag.sh", "patch")
    assert result.returncode == 1
    assert "v0.1.1" in result.stderr
    assert read_version(repo) == "0.1.0"


def test_s_tag_refuses_invalid_argument(tmp_path: Path) -> None:
    repo = init_version_tree(tmp_path)
    for bad in ("beta", "1.2", "1.2.3.4"):
        result = run_script(repo / "script" / "s-tag.sh", bad)
        assert result.returncode == 1, bad
        assert read_version(repo) == "0.1.0"


def test_s_tag_rejects_oversized_source_before_changing_version(tmp_path: Path) -> None:
    repo = init_version_tree(tmp_path)
    source = repo / "src/snow_agent/over_budget.yaml"
    source.write_bytes(b"x" * 51_201)
    head = git("-C", str(repo), "rev-parse", "HEAD")

    result = run_script(repo / "script" / "s-tag.sh", "patch")

    assert result.returncode == 1
    assert "over_budget.yaml: 51201 bytes (+1 over 51200)" in result.stdout
    assert read_version(repo) == "0.1.0"
    assert git("-C", str(repo), "rev-parse", "HEAD") == head
    assert git("-C", str(repo), "tag") == ""


def test_s_tag_default_argument_is_patch(tmp_path: Path) -> None:
    repo = init_version_tree(tmp_path)
    result = run_script(repo / "script" / "s-tag.sh")
    assert result.returncode == 0, result.stderr
    assert read_version(repo) == "0.1.1"


def _init_repo_with_origin(tmp_path: Path) -> tuple[Path, Path]:
    repo = init_version_tree(tmp_path)
    origin = tmp_path / "origin.git"
    git("init", "--bare", str(origin))
    git("-C", str(repo), "remote", "add", "origin", str(origin))
    return repo, origin


def test_s_tag_with_origin_upgrades_when_pypi_ready(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    pypi_dir = tmp_path / "pypi" / "0.1.1"
    pypi_dir.mkdir(parents=True)
    (pypi_dir / "json").write_text('{"info": {"version": "0.1.1"}}', encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "uv_called.txt"
    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        f'#!/usr/bin/env bash\n'
        f'if [ "$1" = "tool" ] && [ "$2" = "list" ]; then\n'
        f'  echo "snow-agent v0.1.0"\n'
        f'  exit 0\n'
        f'fi\n'
        f'echo "$@" > "{marker}"\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)
    snow_stub = bin_dir / "snow"
    snow_stub.write_text('#!/usr/bin/env bash\necho "snow-agent 0.1.1"\n', encoding="utf-8")
    snow_stub.chmod(0o755)

    import os
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["S_TAG_PYPI_URL_BASE"] = pypi_dir.parent.as_uri()
    env["S_TAG_WAIT_TIMEOUT"] = "5"
    env["S_TAG_POLL_INTERVAL"] = "1"

    result = subprocess.run(
        ["bash", str(repo / "script" / "s-tag.sh"), "patch"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "检测到 PyPI 已发布 snow-agent 0.1.1" in result.stdout
    assert "本地 snow 已更新: snow-agent 0.1.1" in result.stdout
    assert "snow-agent==0.1.1" in marker.read_text(encoding="utf-8")


def test_s_tag_with_origin_ignores_gh_workflow_failure(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_stub = bin_dir / "gh"
    gh_stub.write_text('#!/usr/bin/env bash\necho "completed:failure"\n', encoding="utf-8")
    gh_stub.chmod(0o755)

    import os
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["S_TAG_PYPI_URL_BASE"] = (tmp_path / "missing_pypi").as_uri()
    env["S_TAG_WAIT_TIMEOUT"] = "5"
    env["S_TAG_POLL_INTERVAL"] = "1"

    result = subprocess.run(
        ["bash", str(repo / "script" / "s-tag.sh"), "patch"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "GitHub Actions Release 工作流未通过（conclusion=failure），忽略并结束" in result.stdout


def test_s_tag_with_origin_ignores_timeout(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_origin(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_stub = bin_dir / "gh"
    gh_stub.write_text('#!/usr/bin/env bash\necho "in_progress:"\n', encoding="utf-8")
    gh_stub.chmod(0o755)

    import os
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["S_TAG_PYPI_URL_BASE"] = (tmp_path / "missing_pypi").as_uri()
    env["S_TAG_WAIT_TIMEOUT"] = "1"
    env["S_TAG_POLL_INTERVAL"] = "1"

    result = subprocess.run(
        ["bash", str(repo / "script" / "s-tag.sh"), "patch"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "仍未检测到 PyPI 新版本 0.1.1，忽略并结束" in result.stdout
