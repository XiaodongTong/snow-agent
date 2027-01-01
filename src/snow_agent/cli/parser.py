"""Parse command lines against the unified capability declarations.

The parser resolves the command path, separates Snow options and positionals
from the verbatim target argv after ``--``, and validates presence and arity
against the declaration. It contains no execution logic.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..core.capabilities import PLANNED_COMMANDS, ROOT, CommandDecl, OptDecl
from ..core.errors import SnowError

_HELP_FLAGS = ("--help", "-h")
_COMMON_FLAGS = ("--json", "--no-input")


@dataclass
class ParsedInvocation:
    """Result of parsing one command line."""

    decl: CommandDecl
    path: tuple[str, ...]
    options: dict[str, str | bool] = field(default_factory=dict)
    #: Every value of each ``repeatable`` option, in occurrence order; the
    #: last value also lands in ``options`` so single-value readers are
    #: unaffected.
    multi_options: dict[str, list[str]] = field(default_factory=dict)
    arguments: dict[str, str | list[str]] = field(default_factory=dict)
    target_argv: tuple[str, ...] = ()
    wants_help: bool = False


def parse_invocation(argv: list[str]) -> ParsedInvocation:
    """Parse argv into a resolved declaration plus options, arguments and target argv."""
    decl = ROOT
    path: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        child = decl.child(token)
        if child is None:
            if token.startswith("-"):
                break
            if not path and token in PLANNED_COMMANDS:
                raise SnowError(
                    "not_available",
                    f"Command '{token}' is planned but not available in this build.",
                    next_steps=("Run 'snow-agent --help' to see available commands.",),
                )
            if not path:
                raise SnowError(
                    "unknown_command",
                    f"There is no command '{token}'.",
                    next_steps=(
                        "Run 'snow-agent --help' to see available commands.",
                        "Run 'snow-agent help COMMAND' for any command.",
                    ),
                )
            break
        decl = child
        path.append(token)
        index += 1

    parsed = ParsedInvocation(decl=decl, path=tuple(path))
    _parse_tail(parsed, argv[index:])
    return parsed


def _parse_tail(parsed: ParsedInvocation, tokens: list[str]) -> None:
    decl = parsed.decl
    positionals: list[str] = []
    target: list[str] = []
    after_separator = False

    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if after_separator:
            target.append(token)
            continue
        if token == "--":
            after_separator = True
            continue
        if parsed.path == ("help",) and ROOT.child(token) is not None:
            positionals.append(token)
            continue
        if token in _HELP_FLAGS:
            parsed.wants_help = True
            continue
        if token.startswith("-") and token != "-":
            flag, has_value, inline_value = token.partition("=")
            opt = _option_for(decl, flag)
            if opt is None:
                raise SnowError(
                    "unknown_option",
                    f"Unknown option '{flag}' for '{_path_label(parsed.path)}'.",
                    next_steps=(
                        f"Run '{_help_hint(parsed.path)}' to see valid options.",
                    ),
                )
            if opt.kind == "flag":
                if has_value:
                    raise SnowError(
                        "invalid_option_value",
                        f"Option '{flag}' does not take a value.",
                        next_steps=(f"Use '{flag}' on its own.",),
                    )
                parsed.options[opt.flag] = True
                continue
            if has_value:
                value = inline_value
            elif index < len(tokens):
                value = tokens[index]
                index += 1
            else:
                raise SnowError(
                    "missing_option_value",
                    f"Option '{flag}' needs a value ({opt.placeholder}).",
                    next_steps=(
                        f"Use '{flag} {opt.placeholder}',"
                        f" or see '{_help_hint(parsed.path)}'.",
                    ),
                )
            parsed.options[opt.flag] = value
            if opt.repeatable:
                parsed.multi_options.setdefault(opt.flag, []).append(value)
            continue
        positionals.append(token)

    _assign_options(parsed, validate=not parsed.wants_help)
    _assign_arguments(parsed, positionals, validate=not parsed.wants_help)
    parsed.target_argv = tuple(target)


def _option_for(decl: CommandDecl, flag: str) -> OptDecl | None:
    for opt in decl.options:
        if opt.flag == flag or opt.alias == flag:
            return opt
    if flag in _COMMON_FLAGS:
        return OptDecl(flag=flag, placeholder=None, help="Common option.", kind="flag")
    return None


def _assign_options(parsed: ParsedInvocation, *, validate: bool = True) -> None:
    decl = parsed.decl
    for opt in decl.options:
        if opt.kind == "value" and opt.flag not in parsed.options and opt.default is not None:
            parsed.options[opt.flag] = opt.default
        if validate and opt.required and opt.flag not in parsed.options:
            label = f"{opt.flag} {opt.placeholder}" if opt.placeholder else opt.flag
            raise SnowError(
                "missing_required_option",
                f"Option '{label}' is required for '{_path_label(parsed.path)}'.",
                next_steps=(
                    f"Run '{_help_hint(parsed.path)}' for usage and examples.",
                ),
            )


def _assign_arguments(
    parsed: ParsedInvocation, positionals: list[str], *, validate: bool = True
) -> None:
    decl = parsed.decl
    for position, arg in enumerate(decl.arguments):
        if arg.variadic:
            rest = positionals[position:]
            if validate and arg.required and not rest:
                raise SnowError(
                    "missing_argument",
                    f"Argument '{arg.name}' is required for '{_path_label(parsed.path)}'.",
                    next_steps=(
                        f"Run '{_help_hint(parsed.path)}'"
                        " for usage and examples.",
                    ),
                )
            parsed.arguments[arg.name] = rest
            return
        if position < len(positionals):
            parsed.arguments[arg.name] = positionals[position]
        elif validate and arg.required:
            raise SnowError(
                "missing_argument",
                f"Argument '{arg.name}' is required for '{_path_label(parsed.path)}'.",
                next_steps=(
                    f"Run '{_help_hint(parsed.path)}'"
                    " for usage and examples.",
                ),
            )
    if validate and len(positionals) > len(decl.arguments):
        raise SnowError(
            "unexpected_argument",
            f"Unexpected argument {positionals[len(decl.arguments)]!r} for "
            f"'{_path_label(parsed.path)}'.",
            next_steps=(
                f"Run '{_help_hint(parsed.path)}' for usage.",
            ),
        )


def _path_label(path: tuple[str, ...]) -> str:
    return " ".join(path) if path else "snow-agent"


def _help_hint(path: tuple[str, ...]) -> str:
    """The 'snow-agent ... --help' command for a path; no doubled program name."""
    if not path:
        return "snow-agent --help"
    return f"snow-agent {' '.join(path)} --help"
