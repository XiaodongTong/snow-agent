"""Shared CLI declaration types and constructors."""

from __future__ import annotations

from dataclasses import dataclass, field

_JSON_OPT = (
    "--json",
    None,
    "Emit a machine-readable result object on stdout instead of text.",
)


@dataclass(frozen=True)
class OptDecl:
    """One option of a command."""

    flag: str
    placeholder: str | None
    help: str
    required: bool = False
    default: str | None = None
    kind: str = "value"  # "value" or "flag"
    alias: str | None = None  # accepted alternative spelling, shown in help
    repeatable: bool = False  # value options only: each occurrence appends


@dataclass(frozen=True)
class ArgDecl:
    """One positional argument of a command."""

    name: str
    help: str
    required: bool = True
    variadic: bool = False


@dataclass(frozen=True)
class CommandDecl:
    """One command or command group in the unified declaration."""

    path: tuple[str, ...]
    summary: str
    usage: str
    details: str = ""
    arguments: tuple[ArgDecl, ...] = ()
    options: tuple[OptDecl, ...] = ()
    examples: tuple[str, ...] = ()
    output: str = ""
    errors: tuple[tuple[str, str], ...] = ()
    next_steps: tuple[str, ...] = ()
    side_effects: str = ""
    subcommands: tuple[CommandDecl, ...] = ()
    extra: tuple[str, ...] = field(default=())

    @property
    def name(self) -> str:
        return self.path[-1] if self.path else "snow-agent"

    @property
    def is_group(self) -> bool:
        return bool(self.subcommands)

    def child(self, name: str) -> CommandDecl | None:
        for sub in self.subcommands:
            if sub.name == name:
                return sub
        return None

    def option(self, flag: str) -> OptDecl | None:
        for opt in self.options:
            if opt.flag == flag:
                return opt
        return None


def _value(
    flag: str,
    placeholder: str,
    help_text: str,
    required: bool = False,
    default: str | None = None,
    repeatable: bool = False,
) -> OptDecl:
    return OptDecl(
        flag=flag,
        placeholder=placeholder,
        help=help_text,
        required=required,
        default=default,
        kind="value",
        repeatable=repeatable,
    )


def _flag(flag: str, help_text: str, alias: str | None = None) -> OptDecl:
    return OptDecl(flag=flag, placeholder=None, help=help_text, kind="flag", alias=alias)


def _leaf(**kwargs) -> CommandDecl:
    """Build a leaf command; every leaf accepts the common --json option."""
    options = kwargs.get("options", ())
    kwargs["options"] = tuple(options) + (_flag(_JSON_OPT[0], _JSON_OPT[2]),)
    return CommandDecl(**kwargs)
