"""Three-layer skill discovery, on-demand loading and direct invocation.

The built-in agent sees one effective skill list merged from three layers,
masked by priority ``project (``<workspace>``/``.agents/skills/``) > global
(``<config dir>/``skills/``) > builtin (shipped with the package)``. Every
skill is a directory holding ``SKILL.md`` with a YAML frontmatter (``name``,
``description``) and an instruction body, plus optional companion files.
A skill directory may itself be a symlink (for example the
``.agents/skills/<name> -> ../../skills/<name>`` install layout): discovery
follows it and keeps the link path as the skill path, so companion files
resolve from the link directory. ``SKILL.md`` may be a symlink to a regular
file: discovery follows it, reads the target's metadata and later loads the
body from that same target.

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
import stat
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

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
#: The install template that is also the builtin ``snow`` skill.
_SNOW_TEMPLATE = Path(__file__).resolve().parent.parent / "skills" / "snow" / SKILL_FILENAME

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


@dataclass(frozen=True)
class SkillCatalog:
    """The merged, priority-masked view of all three skill layers."""

    entries: tuple[SkillEntry, ...]
    skipped: tuple[SkippedSkill, ...]
    excluded: tuple[SkillEntry, ...] = ()

    def find(self, name: str) -> SkillEntry | None:
        lowered = name.strip().lower()
        return next((e for e in self.entries if e.name.lower() == lowered), None)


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


def _builtin_entries() -> tuple[list[SkillEntry], list[SkippedSkill]]:
    """The shipped skills plus the ``snow`` entry rendered from the template.

    ``snow`` deliberately has no copy under ``skills/builtin/``: its single
    source of truth is the reviewed install template, rendered with the
    current delegation registry at read time so the two stay in sync.
    """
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
    builtin, builtin_skipped = _builtin_entries()
    skipped.extend(builtin_skipped)
    scanned.extend(builtin)
    for entry in builtin:
        entries.setdefault(entry.name.lower(), entry)
    ordered = tuple(sorted(entries.values(), key=lambda item: item.name.lower()))
    excluded: tuple[SkillEntry, ...] = ()
    if exclude:
        rules = tuple(exclude)
        kept = tuple(
            entry for entry in ordered if not any(rule.matches(entry) for rule in rules)
        )
        kept_targets = {entry.target for entry in kept}
        excluded_list: list[SkillEntry] = []
        seen_targets: set[Path] = set()
        for entry in scanned:
            if (
                any(rule.matches(entry) for rule in rules)
                and entry.target not in kept_targets
                and entry.target not in seen_targets
            ):
                seen_targets.add(entry.target)
                excluded_list.append(entry)
        ordered = kept
        excluded = tuple(excluded_list)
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
    return match.group("name"), match.group("argument").strip()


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
    command = f"/{entry.name}" + (f" {argument}" if argument else "")
    task_text = "\n".join(
        (
            command,
            "",
            f'Skill "{entry.name}" [{entry.source}]. Its full instructions follow below:'
            " follow them for the request on the first line without reading SKILL.md"
            f" again; supporting files are in {entry.path.parent}.",
            "",
            skill_body(entry).strip(),
        )
    )
    return SkillInvocation(name=entry.name, source=entry.source, text=task_text)


# ---- session primer ------------------------------------------------------------


def session_primer(catalog: SkillCatalog, workspace: Path) -> str:
    """Seed the workspace context and the skill summaries for a session.

    Only name, source, path and description are listed: a body is read with
    the file tools when a request matches it.
    """
    lines = [
        "You are the snow-agent built-in assistant working in"
        f" {workspace} (the file tools accept workspace-relative and"
        " absolute paths).",
        "",
        "## Skills available in this session",
    ]
    for entry in catalog.entries:
        lines.append(f"- {entry.name} [{entry.source}] {entry.path}: {entry.description}")
    if not catalog.entries:
        lines.append("- (none discovered)")
    else:
        lines += [
            "",
            "When a request matches a skill's description, or the user names a"
            " skill, read its SKILL.md with the Read tool before acting and follow"
            " it with the tools you have; supporting files sit in the same"
            " directory. A request that already quotes a skill's instructions"
            " carries them in full: follow them without reading the file again.",
        ]
    if catalog.skipped:
        lines += [
            "",
            f"Note: {len(catalog.skipped)} skill director(ies) were skipped as damaged"
            " and are not usable.",
        ]
    return "\n".join(lines)


__all__ = [
    "MAX_SKILL_FILE_BYTES",
    "SKILL_FILENAME",
    "SKILL_NAME_RE",
    "SUBAGENT_EXCLUDED_SKILLS",
    "SkillCatalog",
    "SkillEntry",
    "SkillExclusion",
    "SkillInvocation",
    "SkippedSkill",
    "discover_skills",
    "global_skills_dir",
    "project_skills_dir",
    "session_primer",
    "skill_body",
    "skill_command",
    "skill_invocation",
]
