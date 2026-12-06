"""Three-layer skill discovery, on-demand loading and creation.

The built-in agent sees one effective skill list merged from three layers,
masked by priority ``project (``<workspace>``/``.agents/skills/``) > global
(``<config dir>/``skills/``) > builtin (shipped with the package)``. Every
skill is a directory holding ``SKILL.md`` with a YAML frontmatter (``name``,
``description``) and an instruction body; companion files (``references/``,
``scripts/``, ``examples/``) load on demand. The full text is never pushed
into context up front: sessions receive only name/source/description
summaries (see :func:`session_primer`) and load bodies through the ``Skill``
tool.

Damaged skills - missing or unparsable frontmatter, empty description,
unreadable file - are skipped with an observable ``agent_skill_scan``
diagnostic and never break discovery or the session.

The builtin ``snow`` entry is the reviewed template in
``snow_agent/skills/snow/SKILL.md`` rendered through
:func:`snow_agent.core.skills.render_snow_skill_markdown`, so the delegation
targets stay in sync with the adapter registry and the external
``snow-agent skill`` install cannot drift from the built-in copy.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import SnowError
from .logutil import log_event
from .skills import render_snow_skill_markdown

#: Directory of one skill inside a skill root; holds SKILL.md and companions.
SKILL_FILENAME = "SKILL.md"
#: Project-level skill root, relative to the workspace.
PROJECT_SKILLS_RELATIVE = (".agents", "skills")
#: Global skill root, relative to the Snow config directory.
GLOBAL_SKILLS_DIRNAME = "skills"
#: Package directory holding the shipped builtin skills.
_BUILTIN_DIR = Path(__file__).resolve().parent.parent / "skills" / "builtin"

#: Names a skill directory may take; matches the documented Agent Skills slug.
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Maximum size in bytes of one skill file returned by the read helpers.
MAX_SKILL_FILE_BYTES = 256 * 1024

_SOURCES = ("project", "global", "builtin")

_FRONTMATTER_SPLIT = re.compile(r"\A---[ \t]*\r?\n(.*)\r?\n---[ \t]*\r?\n?", re.DOTALL)


class _InvalidSkill(Exception):
    """Internal signal: one skill directory is damaged and will be skipped."""


@dataclass(frozen=True)
class SkillEntry:
    """One effective skill: identity, summary and where its files live."""

    name: str
    description: str
    source: str  # "project" | "global" | "builtin"
    path: Path  # absolute SKILL.md path

    def summary(self) -> dict[str, str]:
        """The discovery summary; never carries the body."""
        return {
            "name": self.name,
            "source": self.source,
            "description": self.description,
        }


@dataclass(frozen=True)
class SkippedSkill:
    """One damaged skill directory that discovery refused to load."""

    path: str
    reason: str


@dataclass(frozen=True)
class SkillCatalog:
    """The merged, priority-masked view of all three skill layers."""

    entries: tuple[SkillEntry, ...]
    skipped: tuple[SkippedSkill, ...]

    def find(self, name: str) -> SkillEntry | None:
        lowered = name.strip().lower()
        return next((e for e in self.entries if e.name.lower() == lowered), None)

    def summaries(self) -> list[dict[str, str]]:
        return [entry.summary() for entry in self.entries]


def global_skills_dir(config_dir: Path | None = None) -> Path:
    """The user-level skill directory under the Snow config directory."""
    from .config import resolve_config_dir

    return (config_dir if config_dir is not None else resolve_config_dir()) / (
        GLOBAL_SKILLS_DIRNAME
    )


def project_skills_dir(workspace: Path) -> Path:
    """The project-level skill directory inside ``workspace``."""
    return workspace.joinpath(*PROJECT_SKILLS_RELATIVE)


def _parse_skill_document(text: str) -> tuple[str, str]:
    """Split SKILL.md into ``(name, description)`` metadata; raise when damaged."""
    match = _FRONTMATTER_SPLIT.match(text)
    if match is None:
        raise _InvalidSkill("missing or unterminated YAML frontmatter")
    try:
        metadata = yaml.safe_load(match.group(1))
    except yaml.YAMLError as err:
        raise _InvalidSkill(f"frontmatter is not valid YAML ({err.__class__.__name__})") from err
    if not isinstance(metadata, dict):
        raise _InvalidSkill("frontmatter is not a mapping")
    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        raise _InvalidSkill("frontmatter has no non-empty 'description'")
    name = metadata.get("name")
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise _InvalidSkill("frontmatter 'name' is not a non-empty string")
    return (name.strip() if isinstance(name, str) else ""), description.strip()


def _entry_from_directory(source: str, directory: Path) -> SkillEntry | None:
    """Build one entry from a skill directory; ``None`` when unusable."""
    skill_path = directory / SKILL_FILENAME
    try:
        if not directory.is_dir() or not skill_path.is_file():
            return None
        if stat.S_ISLNK(os.lstat(skill_path).st_mode):
            raise _InvalidSkill("SKILL.md is a symlink")
    except OSError:
        return None
    try:
        text = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise _InvalidSkill(f"SKILL.md is unreadable ({err.__class__.__name__})") from err
    front_name, description = _parse_skill_document(text)
    name = directory.name if not front_name else front_name
    if SKILL_NAME_RE.match(name) is None:
        raise _InvalidSkill(f"skill name {name!r} is not a valid slug")
    return SkillEntry(name=name, description=description, source=source, path=skill_path)


def _scan_layer(source: str, root: Path) -> tuple[list[SkillEntry], list[SkippedSkill]]:
    """All usable entries under one skill root plus the damaged ones."""
    entries: list[SkillEntry] = []
    skipped: list[SkippedSkill] = []
    try:
        children = sorted(os.scandir(root), key=lambda item: item.name)
    except OSError:
        return entries, skipped  # a missing or unreadable layer simply has no skills
    for child in children:
        if not child.is_dir(follow_symlinks=False):
            continue
        try:
            entry = _entry_from_directory(source, Path(child.path))
        except _InvalidSkill as invalid:
            skipped.append(SkippedSkill(path=child.path, reason=str(invalid)))
            continue
        if entry is not None:
            entries.append(entry)
    return entries, skipped


def _builtin_entries() -> tuple[list[SkillEntry], list[SkippedSkill]]:
    """The shipped skills plus the ``snow`` entry rendered from the template.

    ``snow`` deliberately has no copy under ``skills/builtin/``: its single
    source of truth is the reviewed install template, rendered with the
    current delegation registry at read time so the two stay in sync.
    """
    entries, skipped = _scan_layer("builtin", _BUILTIN_DIR)
    template = Path(__file__).resolve().parent.parent / "skills" / "snow" / SKILL_FILENAME
    if template.is_file():
        try:
            # Parse the RENDERED document so the description (and body) carry
            # the current delegation targets instead of raw placeholders.
            _, description = _parse_skill_document(render_snow_skill_markdown())
            entries.append(
                SkillEntry(name="snow", description=description, source="builtin", path=template)
            )
        except (_InvalidSkill, OSError, UnicodeDecodeError, RuntimeError) as err:
            skipped.append(SkippedSkill(path=str(template), reason=str(err)))
    else:
        skipped.append(SkippedSkill(path=str(template), reason="builtin template missing"))
    return entries, skipped


def discover_skills(workspace: Path, config_dir: Path | None = None) -> SkillCatalog:
    """Merge the three layers with priority project > global > builtin.

    Same-named skills from lower layers are masked, not removed; damaged
    entries are skipped with a diagnostic log event and reported in
    ``catalog.skipped``. A broken skill never prevents the others or the
    session from working.
    """
    layers: list[tuple[str, Path]] = [
        ("project", project_skills_dir(workspace)),
        ("global", global_skills_dir(config_dir)),
    ]
    entries: dict[str, SkillEntry] = {}
    skipped: list[SkippedSkill] = []
    for source, root in layers:
        layer_entries, layer_skipped = _scan_layer(source, root)
        skipped.extend(layer_skipped)
        for entry in layer_entries:
            entries.setdefault(entry.name.lower(), entry)
    builtin, builtin_skipped = _builtin_entries()
    skipped.extend(builtin_skipped)
    for entry in builtin:
        entries.setdefault(entry.name.lower(), entry)
    ordered = tuple(sorted(entries.values(), key=lambda item: item.name.lower()))
    for item in skipped:
        log_event("agent_skill_scan", skipped=True, path=item.path, reason=item.reason)
    return SkillCatalog(entries=ordered, skipped=tuple(skipped))


# ---- on-demand loading -------------------------------------------------------


def skill_body(entry: SkillEntry) -> str:
    """The full SKILL.md text of one entry, placeholders rendered for builtin."""
    try:
        text = entry.path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise SnowError(
            "skill_unreadable",
            f"The skill file {entry.path} could not be read.",
            next_steps=("Check the file permissions and encoding, then retry.",),
        ) from err
    if entry.source == "builtin" and "{{" in text:
        try:
            return render_snow_skill_markdown()
        except (OSError, RuntimeError) as err:  # template damage must not crash
            raise SnowError(
                "skill_unreadable",
                f"The builtin snow skill template could not be rendered: {err}",
                next_steps=("Reinstall snow-agent to restore the shipped skill template.",),
            ) from err
    return text


def companion_files(entry: SkillEntry) -> list[str]:
    """Relative posix paths of the regular files shipped beside SKILL.md.

    Symlinks are followed: directory symlinks are traversed (guarded by a
    visited set of ``(st_dev, st_ino)`` directory ids so a loop terminates)
    and file symlinks are listed when they point at a regular file.
    Unreadable directories are skipped silently.
    """
    root = entry.path.parent
    found: list[str] = []
    stack: list[tuple[Path, str]] = [(root, "")]
    visited: set[tuple[int, int]] = set()
    while stack:
        directory, prefix = stack.pop()
        try:
            st = os.stat(directory)
        except OSError:
            continue
        marker = (st.st_dev, st.st_ino)
        if marker in visited:
            continue
        visited.add(marker)
        try:
            children = sorted(os.scandir(directory), key=lambda item: item.name)
        except OSError:
            continue
        for child in children:
            rel = f"{prefix}/{child.name}" if prefix else child.name
            if rel == SKILL_FILENAME:
                continue
            try:
                if child.is_dir(follow_symlinks=True):
                    stack.append((Path(child.path), rel))
                elif child.is_file(follow_symlinks=True):
                    found.append(rel)
            except OSError:
                continue
    return sorted(found)


def read_skill_file(entry: SkillEntry, relative: str) -> str:
    """One companion file's text; symlinks are followed to its real location."""
    root = entry.path.parent.resolve()
    if not relative or relative in (".", "..") or relative.endswith("/"):
        raise SnowError(
            "invalid_skill_file",
            f"The companion file path {relative!r} is not a file inside the skill.",
        )
    if relative.startswith("/") or ".." in Path(relative).parts or "\\" in relative:
        raise SnowError(
            "invalid_skill_file",
            f"The companion file path {relative!r} must be relative to the skill directory.",
        )
    candidate = root / relative
    try:
        resolved = candidate.resolve(strict=True)
        if resolved == root:
            raise SnowError("invalid_skill_file", "The skill directory itself is not a file.")
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            raise SnowError(
                "not_regular_file", f"The companion file {relative!r} is not a regular file."
            )
        if st.st_size > MAX_SKILL_FILE_BYTES:
            raise SnowError(
                "content_too_large",
                f"The companion file {relative!r} exceeds the"
                f" {MAX_SKILL_FILE_BYTES}-byte read limit.",
            )
        return resolved.read_text(encoding="utf-8")
    except SnowError:
        raise
    except (OSError, RuntimeError) as err:
        raise SnowError(
            "not_found",
            f"The companion file {relative!r} could not be read from skill"
            f" {entry.name!r}.",
            next_steps=("List the skill's files with the Skill tool first.",),
        ) from err


# ---- creation ----------------------------------------------------------------


def create_skill(
    *,
    target: str,
    name: str,
    content: str,
    workspace: Path,
    config_dir: Path | None = None,
    files: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Write a new skill directory into the project or global layer.

    Creation only: an existing ``SKILL.md`` is never overwritten. Missing
    parent directories are created. ``files`` are optional companion files
    (``{"path": "references/x.md", "content": "..."}``) confined to the new
    skill directory. The returned catalog entry proves the skill is
    immediately discoverable.
    """
    if target not in ("project", "global"):
        raise SnowError(
            "invalid_skill_target",
            f"Skill target {target!r} must be 'project' or 'global'.",
            next_steps=("Use 'project' for <workspace>/.agents/skills or"
                        " 'global' for the config-dir skills directory.",),
        )
    if not isinstance(name, str) or SKILL_NAME_RE.match(name) is None:
        raise SnowError(
            "invalid_skill_name",
            f"Skill name {name!r} must be a slug of lowercase letters, digits,"
            " '.', '_' or '-' (1-64 characters, starting with a letter or digit).",
            next_steps=("Pick a short slug like 'release-notes' or 'api-checks'.",),
        )
    if not isinstance(content, str) or not content.strip():
        raise SnowError(
            "invalid_skill_content",
            "The SKILL.md content is empty.",
            next_steps=("Pass the full Markdown text including the YAML frontmatter.",),
        )
    front_name, _description = _require_parseable_content(content)
    if front_name and front_name != name:
        raise SnowError(
            "invalid_skill_content",
            f"The frontmatter name {front_name!r} does not match the skill name"
            f" {name!r}.",
            next_steps=("Make the frontmatter 'name' equal the directory name.",),
        )
    root = project_skills_dir(workspace) if target == "project" else global_skills_dir(config_dir)
    skill_dir = root / name
    skill_path = skill_dir / SKILL_FILENAME
    if skill_path.exists():
        raise SnowError(
            "skill_already_exists",
            f"A skill named {name!r} already exists in the {target} layer.",
            next_steps=(
                f"Review it with the Skill tool (name {name!r}) or pick another name.",
            ),
        )
    companion_paths = _validate_companion_files(files)
    try:
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(content.rstrip() + "\n", encoding="utf-8")
        written: list[str] = [SKILL_FILENAME]
        for item in companion_paths:
            target_path = skill_dir / item["path"]
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(item["content"], encoding="utf-8")
            written.append(item["path"])
    except OSError as err:
        raise SnowError(
            "skill_write_failed",
            f"Writing skill {name!r} into {skill_dir} failed: {err}",
            next_steps=("Check the directory permissions, then retry.",),
        ) from err
    catalog = discover_skills(workspace, config_dir)
    created = catalog.find(name)
    return {
        "source": target,
        "root": str(root),
        "files": written,
        "discoverable": created is not None,
        "summary": created.summary() if created is not None else None,
    }


def _require_parseable_content(content: str) -> tuple[str, str]:
    try:
        return _parse_skill_document(content)
    except _InvalidSkill as err:
        raise SnowError(
            "invalid_skill_content",
            f"The SKILL.md content is not a valid skill document: {err}",
            next_steps=(
                "Start with a '---' frontmatter block holding 'name' and"
                " 'description', then the Markdown instructions.",
            ),
        ) from err


def _validate_companion_files(files: list[dict[str, str]] | None) -> list[dict[str, str]]:
    if not files:
        return []
    if not isinstance(files, list):
        raise SnowError(
            "invalid_skill_content",
            "The companion 'files' must be a list of {path, content} objects.",
        )
    validated: list[dict[str, str]] = []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise SnowError(
                "invalid_skill_content",
                "Each companion file needs a 'path' string and a 'content' string.",
            )
        rel = item["path"]
        parts = Path(rel).parts
        if (
            not rel
            or rel in (SKILL_FILENAME,)
            or rel.startswith("/")
            or "\\" in rel
            or ".." in parts
        ):
            raise SnowError(
                "invalid_skill_content",
                f"The companion file path {rel!r} must stay inside the skill"
                " directory and may not be SKILL.md.",
            )
        if not isinstance(item.get("content"), str):
            raise SnowError(
                "invalid_skill_content",
                f"The companion file {rel!r} needs a 'content' string.",
            )
        validated.append({"path": rel, "content": item["content"]})
    names = [item["path"] for item in validated]
    if len(names) != len(set(names)):
        raise SnowError(
            "invalid_skill_content", "Companion file paths must be unique."
        )
    return validated


# ---- session primer ------------------------------------------------------------


def session_primer(
    catalog: SkillCatalog, workspace: Path, *, allowed: frozenset[str] | None = None
) -> str:
    """Seed the workspace context and guidance for the tools the session can use."""
    lines = [
        "You are the snow-agent built-in assistant working in"
        f" {workspace} (the file tools accept workspace-relative and"
        " absolute paths).",
    ]
    has_skill = allowed is None or "Skill" in allowed
    if has_skill:
        lines += ["", "## Skills available in this session"]
        if catalog.entries:
            for entry in catalog.entries:
                lines.append(f"- {entry.name} [{entry.source}]: {entry.description}")
            lines += [
                "",
                "Load a skill's full instructions with the Skill tool before acting"
                " on a matching request (or when the user asks about skills): call"
                " it with no arguments to (re)list skills, or with a name to read"
                " the full SKILL.md; use its 'file' parameter for companion files.",
            ]
        else:
            lines.append("- (none discovered)")
    if allowed is None or "SkillCreate" in allowed:
        lines += ["", "## Creating a skill"]
        if has_skill:
            lines.append(
                "When the user asks to create a skill, load the 'skill-creator' skill"
                " and follow it; write new skills with the SkillCreate tool (targets:"
                " 'project' or 'global')."
            )
        else:
            lines.append("Write new skills with SkillCreate (targets: 'project' or 'global').")
    if allowed is None or "Snow" in allowed:
        skill = " Load the 'snow' skill before delegating;" if has_skill else ""
        submit = " submit" if has_skill else " Submit"
        lines += [
            "",
            "## Snow delegation and task management",
            "The Snow tool executes snow-agent capabilities directly - operations:"
            " targets, models, daemon_status, submit, task_list, task_show,"
            f" task_cancel, task_pause, task_resume, task_delete.{skill}{submit}"
            " takes the plan text ('task') or a workspace-relative plan file ('file')."
            " Report real results and task IDs instead of telling the user to run commands.",
        ]
    if has_skill and catalog.skipped:
        lines += [
            "",
            f"Note: {len(catalog.skipped)} skill directory(ies) were skipped as"
            " damaged; they are listed when you call the Skill tool without"
            " arguments.",
        ]
    return "\n".join(lines)


__all__ = [
    "SKILL_FILENAME",
    "SkillCatalog",
    "SkillEntry",
    "SkippedSkill",
    "companion_files",
    "create_skill",
    "discover_skills",
    "global_skills_dir",
    "project_skills_dir",
    "read_skill_file",
    "session_primer",
    "skill_body",
]
