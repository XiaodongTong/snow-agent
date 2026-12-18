"""Three-layer skill discovery, on-demand loading and direct invocation.

The built-in agent sees one effective skill list merged from three layers,
masked by priority ``project (``<workspace>``/``.agents/skills/``) > global
(``<config dir>/``skills/``) > builtin (``<config dir>/``builtin/skills/``)``.
Shipped builtin skills (including the rendered ``snow`` template) are synced
into ``<config dir>/builtin/skills/`` so sessions expose clean local paths
instead of package install directories and direct file reads always see
rendered instructions. Every skill is a directory holding ``SKILL.md`` with
a YAML frontmatter (``name``, ``description``) and an instruction body, plus
optional companion files. A skill directory may itself be a symlink (for
example the ``.agents/skills/<name> -> ../../skills/<name>`` install layout):
discovery follows it and keeps the link path as the skill path, so companion
files resolve from the link directory. ``SKILL.md`` may be a symlink to a
regular file: discovery follows it, reads the target's metadata and later
loads the body from that same target.

The full text is never pushed into context up front. Sessions receive only
name / source / path / description summaries (see :func:`session_primer`)
and read a body or companion file with the ordinary file tools when a
request matches. An explicit ``/{skill-name}`` draft is resolved by Snow,
which hands the skill body to that task together with the text after the
command (:func:`skill_invocation`).

Damaged skills - missing or unparsable frontmatter, empty description,
unreadable file, broken or looping ``SKILL.md`` symlink, a skill directory
symlink that dangles, loops or points at a non-directory - are skipped with
an observable ``agent_skill_scan`` diagnostic and never break discovery or
the session.

The builtin ``snow`` entry is the reviewed template in
``snow_agent/skills/snow/SKILL.md`` rendered through
:func:`snow_agent.core.skills.render_snow_skill_markdown`, so the delegation
targets stay in sync with the adapter registry and the external
``snow-agent skill`` install cannot drift from the built-in copy.
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

import yaml

from .agent_images import join_prompt, prompt_tail
from .errors import SnowError
from .logutil import log_event
from .skills import render_snow_skill_markdown

#: Directory of one skill inside a skill root; holds SKILL.md and companions.
SKILL_FILENAME = "SKILL.md"
#: Project-level skill root, relative to the workspace.
PROJECT_SKILLS_RELATIVE = (".agents", "skills")
#: Global skill root, relative to the Snow config directory.
GLOBAL_SKILLS_DIRNAME = "skills"
#: Materialized builtin skill root, relative to the Snow config directory.
BUILTIN_SKILLS_RELATIVE = ("builtin", "skills")
#: Package directory holding the shipped builtin skills.
_BUILTIN_DIR = Path(__file__).resolve().parent.parent / "skills" / "builtin"
#: The install template that is also the builtin ``snow`` skill.
_SNOW_TEMPLATE = Path(__file__).resolve().parent.parent / "skills" / "snow" / SKILL_FILENAME
_SKIP_BUILTIN_NAMES = frozenset({"__pycache__", ".DS_Store"})

#: Names a skill directory may take; matches the documented Agent Skills slug.
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Maximum size in bytes of one SKILL.md that discovery reads.
MAX_SKILL_FILE_BYTES = 256 * 1024

_SNOW_NAME = "snow"

_FRONTMATTER_SPLIT = re.compile(r"\A---[ \t]*\r?\n(.*)\r?\n---[ \t]*\r?\n?", re.DOTALL)
#: An explicit skill invocation: ``/{skill-name}`` then the rest of the draft.
_SKILL_COMMAND = re.compile(r"/(?P<name>[^/\s]+)(?P<argument>[\s\S]*)")


class _InvalidSkill(Exception):
    """Internal signal: one skill directory is damaged and will be skipped."""


@dataclass(frozen=True)
class SkillEntry:
    """One effective skill: identity, summary and where its files live."""

    name: str
    description: str
    source: str  # "project" | "global" | "builtin"
    #: The SKILL.md inside the skill directory; may be a symlink. Its parent
    #: is the skill directory the companion files are relative to.
    path: Path
    #: The regular file that discovery read and loading reads again: the
    #: symlink target, or ``path`` itself for a plain file.
    target: Path


@dataclass(frozen=True)
class SkippedSkill:
    """One damaged skill directory that discovery refused to load."""

    path: str
    reason: str


@dataclass(frozen=True)
class SkillExclusion:
    """Rule matching a skill entry to exclude from discovery and Read loading."""

    name: str
    source: str | None = None

    def matches(self, entry: SkillEntry) -> bool:
        if entry.name.lower() != self.name.strip().lower():
            return False
        return self.source is None or entry.source == self.source


#: Skill entries hidden from every subagent session while keeping independent
#: project or global overrides available.
SUBAGENT_EXCLUDED_SKILLS: tuple[SkillExclusion, ...] = (
    SkillExclusion(name=_SNOW_NAME, source="builtin"),
)


def _same_target(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


@dataclass(frozen=True)
class SkillCatalog:
    """The merged, priority-masked view of all three skill layers."""

    entries: tuple[SkillEntry, ...]
    skipped: tuple[SkippedSkill, ...]
    excluded: tuple[SkillEntry, ...] = ()

    def find(self, name: str) -> SkillEntry | None:
        lowered = name.strip().lower()
        return next((e for e in self.entries if e.name.lower() == lowered), None)

    def excluded_target(self, target: Path) -> SkillEntry | None:
        return next((e for e in self.excluded if _same_target(target, e.target)), None)


@dataclass(frozen=True)
class SkillInvocation:
    """One explicit ``/{skill-name} [ARGS]`` draft resolved to its skill."""

    name: str
    source: str
    #: What the model receives: the command line, then the skill's name,
    #: source and directory, then the full SKILL.md body.
    text: str


def global_skills_dir(config_dir: Path | None = None) -> Path:
    """The user-level skill directory under the Snow config directory."""
    from .config import resolve_config_dir

    return (config_dir if config_dir is not None else resolve_config_dir()) / (
        GLOBAL_SKILLS_DIRNAME
    )


def builtin_skills_dir(config_dir: Path | None = None) -> Path:
    """The materialized builtin skill directory under the Snow config directory."""
    from .config import resolve_config_dir

    return (config_dir if config_dir is not None else resolve_config_dir()).joinpath(
        *BUILTIN_SKILLS_RELATIVE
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


def _resolve_skill_file(skill_path: Path) -> Path:
    """The regular file a ``SKILL.md`` reads through, following a symlink."""
    try:
        link_st = os.lstat(skill_path)
    except OSError:
        raise _InvalidSkill("SKILL.md is not accessible")
    if stat.S_ISLNK(link_st.st_mode):
        try:
            file_st = os.stat(skill_path)
        except FileNotFoundError as err:
            raise _InvalidSkill("SKILL.md is a dangling symlink") from err
        except OSError as err:
            if err.errno == errno.ELOOP:
                raise _InvalidSkill("SKILL.md symlink loop") from err
            raise _InvalidSkill(
                f"SKILL.md symlink cannot be followed ({err.__class__.__name__})"
            ) from err
    else:
        file_st = link_st
    if not stat.S_ISREG(file_st.st_mode):
        raise _InvalidSkill("SKILL.md is not a regular file")
    if file_st.st_size > MAX_SKILL_FILE_BYTES:
        raise _InvalidSkill(f"SKILL.md exceeds the {MAX_SKILL_FILE_BYTES}-byte limit")
    return Path(os.path.realpath(skill_path))


def _entry_from_directory(source: str, directory: Path) -> SkillEntry | None:
    """Build one entry from a skill directory; ``None`` when it holds no SKILL.md."""
    skill_path = directory / SKILL_FILENAME
    if not directory.is_dir() or not os.path.lexists(skill_path):
        return None
    target = _resolve_skill_file(skill_path)
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise _InvalidSkill(f"SKILL.md is unreadable ({err.__class__.__name__})") from err
    front_name, description = _parse_skill_document(text)
    name = directory.name if not front_name else front_name
    if SKILL_NAME_RE.match(name) is None:
        raise _InvalidSkill(f"skill name {name!r} is not a valid slug")
    return SkillEntry(
        name=name, description=description, source=source, path=skill_path, target=target
    )


def _symlink_directory_fault(path: Path) -> str | None:
    """Why a directory symlink cannot serve as a skill directory; ``None`` when
    it resolves to a directory (inside or outside the workspace, by intent:
    ``.agents/skills/<name> -> ../../skills/<name>`` is a supported layout)."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return "skill directory is a dangling symlink"
    except OSError as err:
        if err.errno == errno.ELOOP:
            return "skill directory symlink loop"
        return f"skill directory is inaccessible ({err.__class__.__name__})"
    if not stat.S_ISDIR(mode):
        return "skill directory symlink does not point to a directory"
    return None


def _scan_layer(source: str, root: Path) -> tuple[list[SkillEntry], list[SkippedSkill]]:
    """All usable entries under one skill root plus the damaged ones.

    A child qualifies when it is a directory, directly or through a symlink;
    one damaged child is skipped with a diagnostic and never breaks the scan.
    """
    entries: list[SkillEntry] = []
    skipped: list[SkippedSkill] = []
    try:
        children = sorted(os.scandir(root), key=lambda item: item.name)
    except OSError:
        return entries, skipped  # a missing or unreadable layer simply has no skills
    for child in children:
        try:
            if child.is_symlink():
                fault = _symlink_directory_fault(Path(child.path))
                if fault is not None:
                    skipped.append(SkippedSkill(path=child.path, reason=fault))
                    continue
            elif not child.is_dir(follow_symlinks=False):
                continue  # a plain file never was a skill
            entry = _entry_from_directory(source, Path(child.path))
        except _InvalidSkill as invalid:
            skipped.append(SkippedSkill(path=child.path, reason=str(invalid)))
            continue
        except OSError as err:
            skipped.append(
                SkippedSkill(
                    path=child.path, reason=f"skill directory is inaccessible ({err.__class__.__name__})"
                )
            )
            continue
        if entry is not None:
            entries.append(entry)
    return entries, skipped


_SYNC_TMP_PREFIX = ".snow-sync-"


def _is_sync_temp(name: str) -> bool:
    return name.startswith(_SYNC_TMP_PREFIX) and name.endswith(".tmp")


def _desired_builtin_files() -> tuple[dict[Path, bytes], list[SkippedSkill]]:
    """Collect shipped builtin skill files plus the rendered ``snow`` SKILL.md."""
    desired: dict[Path, bytes] = {}
    skipped: list[SkippedSkill] = []
    if _BUILTIN_DIR.is_dir():
        try:
            children = sorted(os.scandir(_BUILTIN_DIR), key=lambda item: item.name)
        except OSError as err:
            skipped.append(SkippedSkill(path=str(_BUILTIN_DIR), reason=str(err)))
            children = []
        for child in children:
            if (
                child.name in _SKIP_BUILTIN_NAMES
                or child.name.startswith(".")
                or child.is_symlink()
                or not child.is_dir(follow_symlinks=False)
            ):
                continue
            skill_root = Path(child.path)
            for dirpath, dirnames, filenames in os.walk(skill_root, followlinks=False):
                dirnames[:] = sorted(
                    d for d in dirnames if d not in _SKIP_BUILTIN_NAMES and not d.startswith(".")
                )
                for filename in sorted(filenames):
                    if filename in _SKIP_BUILTIN_NAMES or filename.endswith((".pyc", ".pyo")):
                        continue
                    source_file = Path(dirpath) / filename
                    if source_file.is_symlink() or not source_file.is_file():
                        continue
                    rel = source_file.relative_to(_BUILTIN_DIR)
                    try:
                        desired[rel] = source_file.read_bytes()
                    except OSError as err:
                        skipped.append(SkippedSkill(path=str(source_file), reason=str(err)))
    if not _SNOW_TEMPLATE.is_file():
        skipped.append(SkippedSkill(path=str(_SNOW_TEMPLATE), reason="builtin template missing"))
    else:
        try:
            rendered = render_snow_skill_markdown()
            _parse_skill_document(rendered)
            desired[Path(_SNOW_NAME) / SKILL_FILENAME] = rendered.encode("utf-8")
        except (_InvalidSkill, OSError, UnicodeDecodeError, RuntimeError) as err:
            skipped.append(SkippedSkill(path=str(_SNOW_TEMPLATE), reason=str(err)))
    return desired, skipped


def _expected_dirs(desired: dict[Path, bytes]) -> set[Path]:
    dirs: set[Path] = set()
    for rel in desired:
        parent = rel.parent
        while parent != Path("."):
            dirs.add(parent)
            parent = parent.parent
    return dirs


def _matches_materialized(root: Path, desired: dict[Path, bytes]) -> bool:
    """Fast check: True when ``root`` already matches ``desired`` byte-for-byte."""
    if root.is_symlink() or not root.is_dir():
        return False
    expected_dirs = _expected_dirs(desired)
    found_files: set[Path] = set()
    found_dirs: set[Path] = set()
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            rel_dir = current.relative_to(root)
            if rel_dir != Path("."):
                found_dirs.add(rel_dir)
            for dirname in dirnames:
                if (current / dirname).is_symlink():
                    return False
            for filename in filenames:
                if _is_sync_temp(filename):
                    continue
                candidate = current / filename
                if candidate.is_symlink():
                    return False
                found_files.add(candidate.relative_to(root))
        if found_files != set(desired) or found_dirs != expected_dirs:
            return False
        for rel, content in desired.items():
            if (root / rel).read_bytes() != content:
                return False
    except OSError:
        return False
    return True


def _write_atomic(target: Path, content: bytes) -> None:
    tmp = target.parent / f"{_SYNC_TMP_PREFIX}{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_bytes(content)
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sync_builtin_tree(root: Path, desired: dict[Path, bytes]) -> bool:
    """Materialize ``desired`` into ``root``, repairing edits and pruning stale files."""
    if _matches_materialized(root, desired):
        return True
    try:
        if root.is_symlink():
            raise OSError("builtin skills root must not be a symlink")
        if root.exists() and not root.is_dir():
            root.unlink()
        root.mkdir(parents=True, exist_ok=True)
        expected_dirs = _expected_dirs(desired)
        for rel_dir in sorted(expected_dirs, key=lambda item: len(item.parts)):
            dir_path = root / rel_dir
            if dir_path.is_symlink() or (dir_path.exists() and not dir_path.is_dir()):
                dir_path.unlink()
            dir_path.mkdir(parents=True, exist_ok=True)
        for rel, content in desired.items():
            target = root / rel
            if target.is_symlink():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
            elif target.is_file():
                try:
                    if target.read_bytes() == content:
                        continue
                except OSError:
                    pass
            _write_atomic(target, content)
        for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
            current = Path(dirpath)
            for filename in filenames:
                if _is_sync_temp(filename):
                    continue
                candidate = current / filename
                rel = candidate.relative_to(root)
                if candidate.is_symlink() or rel not in desired:
                    candidate.unlink(missing_ok=True)
            for dirname in dirnames:
                candidate = current / dirname
                rel = candidate.relative_to(root)
                if candidate.is_symlink():
                    candidate.unlink(missing_ok=True)
                elif rel not in expected_dirs:
                    try:
                        candidate.rmdir()
                    except OSError:
                        pass
    except OSError as err:
        log_event("agent_skill_sync", failed=True, path=str(root), reason=str(err))
        return False
    return True


def sync_builtin_skills(config_dir: Path | None = None) -> Path:
    """Materialize shipped builtin skills into ``<config_dir>/builtin/skills/``."""
    root = builtin_skills_dir(config_dir)
    desired, _ = _desired_builtin_files()
    _sync_builtin_tree(root, desired)
    return root


def _fallback_builtin_entries() -> tuple[list[SkillEntry], list[SkippedSkill]]:
    """Read shipped builtin skills directly when the config directory is unwritable."""
    entries, skipped = _scan_layer("builtin", _BUILTIN_DIR)
    if not _SNOW_TEMPLATE.is_file():
        skipped.append(SkippedSkill(path=str(_SNOW_TEMPLATE), reason="builtin template missing"))
        return entries, skipped
    try:
        # Parse the RENDERED document so the description (and body) carry
        # the current delegation targets instead of raw placeholders.
        _, description = _parse_skill_document(render_snow_skill_markdown())
    except (_InvalidSkill, OSError, UnicodeDecodeError, RuntimeError) as err:
        skipped.append(SkippedSkill(path=str(_SNOW_TEMPLATE), reason=str(err)))
        return entries, skipped
    entries.append(
        SkillEntry(
            name=_SNOW_NAME,
            description=description,
            source="builtin",
            path=_SNOW_TEMPLATE,
            target=_SNOW_TEMPLATE,
        )
    )
    return entries, skipped


def _builtin_entries(
    config_dir: Path | None = None,
) -> tuple[list[SkillEntry], list[SkippedSkill]]:
    """Materialize shipped skills (with rendered ``snow``) and scan that mirror.

    ``snow`` deliberately has no copy under ``skills/builtin/``: its single
    source of truth is the reviewed install template, rendered with the
    current delegation registry before materialization so direct ``Read``
    calls always see the rendered targets rather than raw placeholders.
    """
    desired, skipped = _desired_builtin_files()
    root = builtin_skills_dir(config_dir)
    if _sync_builtin_tree(root, desired):
        entries, scan_skipped = _scan_layer("builtin", root)
        return entries, [*skipped, *scan_skipped]
    return _fallback_builtin_entries()


def discover_skills(
    workspace: Path,
    config_dir: Path | None = None,
    *,
    exclude: Collection[SkillExclusion] = (),
) -> SkillCatalog:
    """Merge the three layers with priority project > global > builtin.

    Same-named skills from lower layers are masked, not removed, so the
    catalog carries the effective entry with its own source; damaged
    entries are skipped with a diagnostic log event and reported in
    ``catalog.skipped``. A broken skill never prevents the others or the
    session from working. When ``exclude`` is given, matching entries are
    removed from the effective scope and recorded in ``catalog.excluded``
    so direct file reads can enforce the same boundary.
    """
    layers: list[tuple[str, Path]] = [
        ("project", project_skills_dir(workspace)),
        ("global", global_skills_dir(config_dir)),
    ]
    entries: dict[str, SkillEntry] = {}
    scanned: list[SkillEntry] = []
    skipped: list[SkippedSkill] = []
    for source, root in layers:
        layer_entries, layer_skipped = _scan_layer(source, root)
        skipped.extend(layer_skipped)
        scanned.extend(layer_entries)
        for entry in layer_entries:
            entries.setdefault(entry.name.lower(), entry)
    builtin, builtin_skipped = _builtin_entries(config_dir)
    skipped.extend(builtin_skipped)
    scanned.extend(builtin)
    for entry in builtin:
        entries.setdefault(entry.name.lower(), entry)
    ordered = tuple(sorted(entries.values(), key=lambda item: item.name.lower()))
    excluded: tuple[SkillEntry, ...] = ()
    if exclude:
        rules = tuple(exclude)
        excluded = tuple(e for e in scanned if any(rule.matches(e) for rule in rules))
        ordered = tuple(
            e for e in ordered if not any(_same_target(e.target, x.target) for x in excluded)
        )
    for item in skipped:
        log_event("agent_skill_scan", skipped=True, path=item.path, reason=item.reason)
    return SkillCatalog(entries=ordered, skipped=tuple(skipped), excluded=excluded)


# ---- loading -----------------------------------------------------------------


def skill_body(entry: SkillEntry) -> str:
    """The full SKILL.md text of one entry, placeholders rendered for builtin."""
    try:
        text = entry.target.read_text(encoding="utf-8")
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


def skill_command(text: str) -> tuple[str, str] | None:
    """Split an explicit ``/{skill-name} [ARGS]`` draft into ``(name, argument)``.

    ``None`` when ``text`` is not that form. The argument is everything
    after the command name, stripped; it may span several lines.
    """
    match = _SKILL_COMMAND.match(text)
    if match is None:
        return None
    return match.group("name"), prompt_tail(text, match.start("argument"))


def skill_invocation(catalog: SkillCatalog, text: str) -> SkillInvocation | None:
    """Resolve an explicit ``/{skill-name} [ARGS]`` draft against ``catalog``.

    ``None`` when the draft is not a skill command or names no discovered
    skill. The returned text is what the model receives for that task.
    """
    parsed = skill_command(text)
    if parsed is None:
        return None
    entry = catalog.find(parsed[0])
    if entry is None:
        return None
    argument = parsed[1]
    task_text = join_prompt((
        f"/{entry.name}" + (" " if argument else ""),
        argument,
        f'\n\nSkill "{entry.name}" [{entry.source}] ({entry.path.parent}).\n\n',
        skill_body(entry).strip(),
    ))
    return SkillInvocation(name=entry.name, source=entry.source, text=task_text)


# ---- session primer ------------------------------------------------------------


def session_primer(catalog: SkillCatalog, workspace: Path) -> str:
    """Expose the workspace and effective skill summaries with their SKILL.md paths."""
    lines = [f"Workspace: {workspace}"]
    if catalog.entries:
        lines.extend(("", "Skills available:"))
        for entry in catalog.entries:
            lines.append(f"- {entry.name} [{entry.source}] {entry.path}: {entry.description}")
    return "\n".join(lines)


__all__ = [
    "BUILTIN_SKILLS_RELATIVE",
    "MAX_SKILL_FILE_BYTES",
    "SKILL_FILENAME",
    "SKILL_NAME_RE",
    "SUBAGENT_EXCLUDED_SKILLS",
    "SkillCatalog",
    "SkillEntry",
    "SkillExclusion",
    "SkillInvocation",
    "SkippedSkill",
    "builtin_skills_dir",
    "discover_skills",
    "global_skills_dir",
    "project_skills_dir",
    "session_primer",
    "skill_body",
    "skill_command",
    "skill_invocation",
    "sync_builtin_skills",
]
