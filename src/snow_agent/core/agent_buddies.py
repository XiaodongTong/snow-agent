"""Configuration for chat companion agents (Buddies)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .config import resolve_config_dir
from .errors import SnowError

if TYPE_CHECKING:
    from .agent_models import ModelEntry, ThinkingChoice

_NAME_RE = r"[A-Za-z][A-Za-z0-9_-]{0,31}"

CONFIG_FILENAME = "buddies.yaml"
STATE_FILENAME = "buddy_state.yaml"
ALLOWED_TOOLS = frozenset({
    "Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash", "Write", "Edit",
})
DEFAULT_COLORS = ("#8B7CF6", "#2DD4BF", "#F4B942", "#E879A8", "#56A7D8")
DEFAULT_NAME = "mentor"
DEFAULT_PROMPT = (
    "You are the user's project mentor. Use the user's language and examples. "
    "For direct questions, answer at the requested depth.\n"
    "For both direct answers and automatic follow-ups, prefer one small Mermaid "
    "diagram whenever it makes the point faster to grasp. Use a flowchart for "
    "causes, steps or choices, sequenceDiagram for interactions, or stateDiagram-v2 "
    "for state changes. Put it in a closed ```mermaid code block. Keep labels short "
    "and show only the relationships that explain the takeaway.\n"
    "For an automatic follow-up, start from first principles: state the single "
    "root cause or core gap in plain everyday words (no jargon dumps or surface "
    "recaps). If the main reply looks incomplete or shaky, check the relevant "
    "files or main chat history before answering, and call out what is missing "
    "or unsupported directly. Do not merely repeat the main reply's own summary; "
    "distill the causal chain that actually decides the outcome and any next step. "
    "Keep prose to at most two short sentences (90 Chinese characters or 45 English "
    "words), excluding the diagram. Use prose alone when a diagram adds no clarity."
)
DEFAULT_ACTIVATION_PROMPT = (
    "Decide whether mentor should step in after the main assistant's reply. "
    "Enter if ANY of the following holds:\n"
    "1. Unreliable, incomplete, or hard to understand: key facts, premises, "
    "boundaries, or evidence appear missing or glossed over; claims sound "
    "overconfident without support; or the reply leans on jargon, file paths, "
    "or implementation details instead of plain language.\n"
    "2. Verbose or misses the root cause: the reply is long or dense, buries "
    "the takeaway in prose, lists, tables, or timeline recaps, or fails to "
    "state the underlying mechanism or root cause from first principles; or it "
    "involves complex interactions, branches, or state changes that are clearer "
    "as a diagram. A long text reply without a Mermaid diagram should still "
    "enter even if it opens with a summary or uses clean headings.\n"
    "Skip only short, direct confirmations, simple factual answers, or replies "
    "that already explain the root cause plainly (with a diagram when the logic "
    "is non-trivial)."
)
ROLE_ACTIVATION_PROMPT = (
    "Enter only if the main reply leaves a meaningful part of the user's request "
    "unanswered or ambiguous. Skip routine updates and complete answers."
)


def _activation_default(name: str) -> str:
    return DEFAULT_ACTIVATION_PROMPT if name.casefold() == DEFAULT_NAME else ROLE_ACTIVATION_PROMPT


def _thinking_text(raw: object) -> str | None:
    """A saved thinking level as text; YAML reads ``thinking: 4096`` as an int."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return None
    text = str(raw).strip()
    return text if text and text.isprintable() and "\x00" not in text else None


@dataclass(frozen=True)
class BuddyConfig:
    name: str
    model: str | None
    color: str
    tools: tuple[str, ...]
    on_main_reply: bool
    prompt: str
    activation_prompt: str = ROLE_ACTIVATION_PROMPT
    #: The thinking level ``model`` answers on, as the CLI ``--reasoning``
    #: value (``high``, ``on``, ``4096``); ``None`` keeps the model's
    #: starting level. Meaningless while ``model`` follows the chat model.
    thinking: str | None = None


def default_buddy() -> BuddyConfig:
    """The packaged, opt-in project mentor uses the currently selected chat model."""
    return BuddyConfig(
        name=DEFAULT_NAME, model=None, color=DEFAULT_COLORS[0],
        tools=("Glob", "Grep", "Read"), on_main_reply=True, prompt=DEFAULT_PROMPT,
        activation_prompt=DEFAULT_ACTIVATION_PROMPT,
    )


def buddies_path(config_dir: str | Path | None = None) -> Path:
    return resolve_config_dir(config_dir) / CONFIG_FILENAME


def _read_workspaces(path: Path) -> dict[str, list[str]]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, yaml.YAMLError) as err:
        raise OSError(f"Cannot read Buddy state from {path}.") from err
    if raw is None or raw == {}:
        return {}
    workspaces = raw.get("workspaces") if isinstance(raw, dict) else None
    if not isinstance(workspaces, dict) or any(
        not isinstance(key, str) or not isinstance(names, list)
        or not all(isinstance(name, str) for name in names)
        for key, names in workspaces.items()
    ):
        raise OSError(f"Invalid Buddy state in {path}.")
    return workspaces


def load_active_buddies(workspace: str | Path, config_dir: str | Path | None = None) -> frozenset[str]:
    """Return enabled Buddy names for one resolved workspace."""
    path = resolve_config_dir(config_dir) / STATE_FILENAME
    workspace_key = str(Path(workspace).expanduser().resolve())
    try:
        names = _read_workspaces(path).get(workspace_key, ())
    except OSError:
        return frozenset()
    return frozenset(name.casefold() for name in names)


def save_active_buddies(
    workspace: str | Path, names: set[str] | frozenset[str], config_dir: str | Path | None = None,
    *, previous: set[str] | frozenset[str] | None = None,
) -> None:
    """Replace a workspace selection, or merge just the changes from a chat's previous selection."""
    from .config_yaml import atomic_write_yaml, locked_yaml

    path = resolve_config_dir(config_dir) / STATE_FILENAME
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    workspace_key = str(Path(workspace).expanduser().resolve())
    selected = {name.casefold() for name in names}
    with locked_yaml(path, STATE_FILENAME + ".lock"):
        workspaces = _read_workspaces(path)
        if previous is not None:
            before = {name.casefold() for name in previous}
            current = {name.casefold() for name in workspaces.get(workspace_key, ())}
            selected = (current - (before - selected)) | (selected - before)
        if selected:
            workspaces[workspace_key] = sorted(selected)
        else:
            workspaces.pop(workspace_key, None)
        atomic_write_yaml(path, yaml.safe_dump({"workspaces": workspaces}, sort_keys=True, allow_unicode=True))


def load_buddies(config_dir: str | Path | None = None) -> tuple[BuddyConfig, ...]:
    """Load user buddies and include the packaged mentor unless overridden."""
    path = buddies_path(config_dir)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return (default_buddy(),)
    except (OSError, ValueError, yaml.YAMLError):
        return (default_buddy(),)
    if not isinstance(raw, dict) or not isinstance(raw.get("buddies"), list):
        return (default_buddy(),)
    result: list[BuddyConfig] = []
    names: set[str] = set()
    for index, item in enumerate(raw["buddies"]):
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        model = item.get("model")
        prompt = item.get("prompt", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", name):
            continue
        activation_prompt = item.get("activation_prompt", _activation_default(name))
        if name.casefold() in names or (model is not None and (not isinstance(model, str) or not model.strip())):
            continue
        if not all(isinstance(t, str) and t.strip() and "\x00" not in t for t in (prompt, activation_prompt)):
            continue
        names.add(name.casefold())
        color = item.get("color")
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            color = DEFAULT_COLORS[index % len(DEFAULT_COLORS)]
        raw_tools = item.get("tools", ())
        requested = {
            value.casefold() for value in raw_tools if isinstance(value, str)
        } if isinstance(raw_tools, list) else set()
        tools = tuple(tool for tool in ("Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash", "Write", "Edit")
                      if tool.casefold() in requested)
        model_id = model.strip() if isinstance(model, str) else None
        result.append(BuddyConfig(
            name=name, model=model_id, color=color, tools=tools,
            on_main_reply=item.get("on_main_reply", True) is True,
            prompt=prompt.strip(), activation_prompt=activation_prompt.strip(),
            thinking=_thinking_text(item.get("thinking")) if model_id else None,
        ))
    if DEFAULT_NAME.casefold() not in names:
        result.insert(0, default_buddy())
    return tuple(result)


def buddy_by_name(configs: tuple[BuddyConfig, ...], name: str) -> BuddyConfig | None:
    return next((buddy for buddy in configs if buddy.name.casefold() == name.casefold()), None)


def _parse_config(path: Path) -> list[BuddyConfig]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, yaml.YAMLError) as err:
        raise ValueError from err
    if not isinstance(raw, dict) or set(raw) != {"buddies"} or not isinstance(raw["buddies"], list):
        raise ValueError
    result: list[BuddyConfig] = []
    seen: set[str] = set()
    for item in raw["buddies"]:
        if not isinstance(item, dict) or item.keys() - {"name", "model", "color", "tools", "on_main_reply", "prompt", "activation_prompt", "thinking"}:
            raise ValueError
        name, model = item.get("name"), item.get("model")
        color, tools, follow, prompt = item.get("color"), item.get("tools"), item.get("on_main_reply"), item.get("prompt")
        if not isinstance(name, str) or not re.fullmatch(_NAME_RE, name) or name.casefold() in seen:
            raise ValueError
        activation_prompt = item.get("activation_prompt", _activation_default(name))
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError
        thinking = item.get("thinking")
        if thinking is not None and _thinking_text(thinking) is None:
            raise ValueError
        if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            raise ValueError
        if not isinstance(tools, list) or any(not isinstance(tool, str) or tool not in ALLOWED_TOOLS for tool in tools):
            raise ValueError
        if not isinstance(follow, bool) or not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
            raise ValueError
        if not isinstance(activation_prompt, str) or not activation_prompt.strip() or "\x00" in activation_prompt:
            raise ValueError
        seen.add(name.casefold())
        result.append(BuddyConfig(
            name, model.strip() if model else None, color, tuple(tools), follow, prompt.strip(),
            activation_prompt.strip(), _thinking_text(thinking) if model else None,
        ))
    return result


def _config_error(path: Path, *, write: bool = False) -> SnowError:
    code = "buddies_write_failed" if write else "buddies_config_invalid"
    message = f"Cannot {'save' if write else 'load'} Buddy configuration at {path}."
    return SnowError(code, message, next_steps=("Check buddies.yaml permissions and YAML fields. Use 'snow-agent agent buddies list --json' to inspect available Buddy names.",), details={"config_path": str(path)})


@contextmanager
def _edit(path: Path) -> Iterator[list[BuddyConfig]]:
    from .config_yaml import atomic_write_yaml, locked_yaml

    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with locked_yaml(path, "buddies.lock"):
            try:
                buddies = _parse_config(path)
            except ValueError as err:
                raise _config_error(path) from err
            yield buddies
            atomic_write_yaml(path, yaml.safe_dump({"buddies": [_document(b) for b in buddies]}, sort_keys=False, allow_unicode=True))
    except SnowError:
        raise
    except Exception as err:
        raise _config_error(path, write=True) from err


def _document(buddy: BuddyConfig) -> dict[str, Any]:
    """The buddies.yaml row: ``thinking`` appears once a Buddy has a level of its own."""
    row = _public(buddy)
    if buddy.thinking is None:
        del row["thinking"]
    return row


def manage_buddies(action: str, *, name: str | None = None, model: str | None = None,
                   color: str | None = None, tools: tuple[str, ...] | None = None,
                   on_main_reply: bool | None = None, prompt: str | None = None,
                   activation_prompt: str | None = None, thinking: str | None = None) -> dict[str, Any]:
    """Manage global Buddy definitions. The packaged mentor is the fallback default."""
    path = buddies_path()
    if action == "list":
        loaded = load_buddies()
        explicit = {b.name.casefold() for b in _read_cli_config(path)}
        return {"config_path": str(path), "buddies": [_public(b) | {"source": "config" if b.name.casefold() in explicit else "builtin"} for b in loaded]}
    if action not in {"show", "add", "update", "remove"}:
        raise ValueError(action)
    if not name or not re.fullmatch(_NAME_RE, name):
        raise SnowError("invalid_arguments", "Buddy name must start with a letter and contain at most 32 letters, digits, '_' or '-'.")
    if action == "show":
        buddy = buddy_by_name(load_buddies(), name)
        if buddy is None:
            raise _not_found(name)
        explicit = {b.name.casefold() for b in _read_cli_config(path)}
        return {"config_path": str(path), "buddy": _public(buddy) | {"source": "config" if buddy.name.casefold() in explicit else "builtin"}}
    with _edit(path) as buddies:
        index = next((i for i, b in enumerate(buddies) if b.name.casefold() == name.casefold()), None)
        if action == "add":
            if index is not None or name.casefold() == DEFAULT_NAME:
                raise SnowError("buddy_already_exists", f"Buddy {name!r} already exists.", next_steps=("Use 'snow-agent agent buddies update NAME' to change it.",))
            base = _validated(BuddyConfig(
                name, model, color if color is not None else DEFAULT_COLORS[len(buddies) % len(DEFAULT_COLORS)],
                tools if tools is not None else ("Glob", "Grep", "Read"),
                True if on_main_reply is None else on_main_reply,
                prompt if prompt is not None else "Help with the user's request using the configured tools.",
                activation_prompt if activation_prompt is not None else _activation_default(name),
                thinking,
            ))
            buddies.append(base)
            chosen = base
        elif action == "remove":
            if index is None:
                raise _not_found(name)
            buddies.pop(index)
            chosen = None
        else:
            if index is None and name.casefold() == DEFAULT_NAME:
                base = default_buddy()
                buddies.insert(0, base)
                index = 0
            elif index is None:
                raise _not_found(name)
            old = buddies[index]
            # A level belongs to its model: another model starts on its own default.
            level = thinking
            if level is None and (model is None or model == old.model):
                level = old.thinking
            chosen = _validated(BuddyConfig(old.name, model if model is not None else old.model,
                color if color is not None else old.color, tools if tools is not None else old.tools,
                on_main_reply if on_main_reply is not None else old.on_main_reply,
                prompt if prompt is not None else old.prompt,
                activation_prompt if activation_prompt is not None else old.activation_prompt, level))
            buddies[index] = chosen
    if chosen is None:
        return {"config_path": str(path), "removed": name}
    return {"config_path": str(path), "buddy": _public(chosen)}


def set_buddy_model(
    name: str, model: str | None, thinking: str | None = None, *,
    entries: tuple[ModelEntry, ...] | None = None,
) -> BuddyConfig:
    """Point one Buddy at a configured model and thinking level, or back to the chat model.

    ``entries`` are the models the chat loaded; the default models.yaml is
    consulted when omitted. The packaged mentor is written to buddies.yaml
    on its first override. The saved choice applies to the Buddy's next
    answer; a running one keeps its session.
    """
    if not name or not re.fullmatch(_NAME_RE, name):
        raise SnowError("invalid_arguments", "Buddy name must start with a letter and contain at most 32 letters, digits, '_' or '-'.")
    with _edit(buddies_path()) as buddies:
        index = next((i for i, b in enumerate(buddies) if b.name.casefold() == name.casefold()), None)
        if index is None and name.casefold() == DEFAULT_NAME:
            buddies.insert(0, default_buddy())
            index = 0
        elif index is None:
            _not_found(name)
        old = buddies[index]
        buddies[index] = chosen = _validated(BuddyConfig(
            old.name, model, old.color, old.tools, old.on_main_reply, old.prompt,
            old.activation_prompt, thinking if model else None,
        ), entries)
    return chosen


def buddy_thinking(entry: ModelEntry, value: str | None) -> ThinkingChoice | None:
    """The saved level as this model's choice; ``None`` when unset or no longer offered."""
    from .agent_models import thinking_choices

    if value is None:
        return None
    return next((choice for choice in thinking_choices(entry) if choice.value == value), None)


def _public(buddy: BuddyConfig) -> dict[str, Any]:
    return asdict(buddy) | {"tools": list(buddy.tools)}


def _read_cli_config(path: Path) -> list[BuddyConfig]:
    try:
        return _parse_config(path)
    except ValueError as err:
        raise SnowError("buddies_config_invalid", f"Cannot load Buddy configuration from {path}.", next_steps=("Check buddies.yaml syntax and required fields.",), details={"config_path": str(path)}) from err


def _validated(buddy: BuddyConfig, entries: tuple[ModelEntry, ...] | None = None) -> BuddyConfig:
    if buddy.model is None and buddy.thinking is not None:
        buddy = replace(buddy, thinking=None)  # a level belongs to a model of the Buddy's own
    if buddy.model is not None and not buddy.model.strip():
        raise SnowError("invalid_arguments", "Model ID must not be blank.")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", buddy.color):
        raise SnowError("invalid_arguments", "Color must use #RRGGBB format.")
    if any(tool not in ALLOWED_TOOLS for tool in buddy.tools):
        raise SnowError("invalid_arguments", "Buddy tools must be a subset of Glob,Grep,Read,WebFetch,WebSearch,Bash,Write,Edit.")
    if not isinstance(buddy.prompt, str) or not buddy.prompt.strip() or "\x00" in buddy.prompt:
        raise SnowError("invalid_arguments", "Buddy prompt must contain non-blank text.")
    if not isinstance(buddy.activation_prompt, str) or not buddy.activation_prompt.strip() or "\x00" in buddy.activation_prompt:
        raise SnowError("invalid_arguments", "Buddy activation prompt must contain non-blank text.")
    if buddy.model is not None:
        if entries is None:
            from .agent_models import load_models_config
            entries = load_models_config().entries
        entry = next((item for item in entries if item.id == buddy.model), None)
        if entry is None:
            raise SnowError("invalid_arguments", f"Model {buddy.model!r} is not configured.", next_steps=("Run 'snow-agent agent models --json' to list configured model IDs, or omit --model to follow the current chat model.",))
        if buddy.thinking is not None and buddy_thinking(entry, buddy.thinking) is None:
            raise SnowError("invalid_arguments", f"Model {buddy.model!r} does not offer thinking level {buddy.thinking!r}.", next_steps=("Pick a level from 'reasoning_levels' in 'snow-agent agent models --json', or omit it for the model's starting level.",))
    return buddy


def _not_found(name: str):
    raise SnowError("buddy_not_found", f"No Buddy named {name!r} is configured.", next_steps=("Run 'snow-agent agent buddies list'.",))


__all__ = [
    "ALLOWED_TOOLS", "BuddyConfig", "DEFAULT_ACTIVATION_PROMPT", "DEFAULT_NAME",
    "buddy_by_name", "buddies_path", "buddy_thinking", "default_buddy",
    "load_active_buddies", "load_buddies", "manage_buddies",
    "save_active_buddies", "set_buddy_model",
]
