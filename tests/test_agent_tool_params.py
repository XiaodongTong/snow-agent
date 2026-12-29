"""Unit tests for the tool-name and argument normalisation of the built-in
agent's tools.

Models carry habits over from other agents: a lowercase tool name, ``cmd``
for ``command``, a file named with ``path``, a number sent as a string, an
optional parameter sent as ``null``. :func:`canonical_tool_name` maps the
name before anything consumes it and :func:`canonical_arguments` maps one
call's arguments onto the declared names and types, returning a sentence for
every change so the tool result can tell the model. A value that cannot be
interpreted is left as sent for schema validation to report.
"""

from __future__ import annotations

from typing import Any

import pytest

from snow_agent.core.agent_shell import MAX_BASH_TIMEOUT_SECONDS
from snow_agent.core.agent_tool_params import (
    BUILTIN_TOOLS,
    PARAM_ALIASES,
    canonical_arguments,
    canonical_event,
    canonical_tool_name,
)
from snow_agent.core.agent_tool_schemas import HISTORY_SCHEMAS, TOOL_SCHEMAS
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    TextDelta,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
)


@pytest.mark.parametrize(
    "sent,expected",
    [
        ("Glob", "Glob"),
        ("glob", "Glob"),
        ("GREP", "Grep"),
        ("webfetch", "WebFetch"),
        ("bash", "Bash"),
        ("sh", "Bash"),
        ("shell", "Bash"),
        ("Execute", "Execute"),  # not a tool of this agent: left for the error
        ("", ""),
    ],
)
def test_canonical_tool_name(sent: str, expected: str) -> None:
    assert canonical_tool_name(sent) == expected


def test_canonical_tool_name_leaves_non_strings_alone() -> None:
    assert canonical_tool_name(42) == 42
    assert canonical_tool_name(None) is None


def test_every_tool_is_reached_from_its_lowercase_name() -> None:
    for name in BUILTIN_TOOLS:
        assert canonical_tool_name(name.lower()) == name


def test_canonical_event_rewrites_the_names_of_stream_events() -> None:
    """Turn events and the history message carry the same declared name."""
    part = ToolCallPart(
        call_id="c1", name="shell", arguments={"cmd": "ls"}, raw_args='{"cmd":"ls"}'
    )
    event = canonical_event(AssistantDone(NeutralMessage("assistant", (part,))))
    rewritten = event.message.parts[0]
    assert isinstance(rewritten, ToolCallPart)
    assert rewritten.name == "Bash"
    assert rewritten.arguments == {"cmd": "ls"} and rewritten.raw_args == '{"cmd":"ls"}'
    assert canonical_event(ToolCall(call_id="c2", name="read", arguments={})) == ToolCall(
        call_id="c2", name="Read", arguments={}
    )
    assert canonical_event(ToolCallInvalid(call_id="c3", name="grep", raw_args="{")) == (
        ToolCallInvalid(call_id="c3", name="Grep", raw_args="{")
    )
    other = TextDelta("text")
    assert canonical_event(other) is other
    # the original event is not modified
    assert part.name == "shell"


def test_every_alias_points_at_a_declared_parameter() -> None:
    schemas = [*TOOL_SCHEMAS, *HISTORY_SCHEMAS.values()]
    declared = {schema["name"]: schema["parameters"]["properties"] for schema in schemas}
    for tool, aliases in PARAM_ALIASES.items():
        for target in aliases.values():
            assert target in declared[tool], (tool, target)


# ---- aliases -------------------------------------------------------------------------


def test_read_aliases_and_coerced_numbers() -> None:
    params, notes = canonical_arguments(
        "Read", {"path": "a.md", "start_line": 5, "line_count": "10"}
    )
    assert params == {"file_path": "a.md", "offset": 5, "limit": 10}
    assert notes == (
        "Parameter 'path' was applied as 'file_path'.",
        "Parameter 'start_line' was applied as 'offset'.",
        "Parameter 'line_count' was applied as 'limit'.",
        "Parameter 'limit' was sent as \"10\" and applied as 10.",
    )


def test_a_declared_name_sent_beside_its_alias_wins() -> None:
    params, notes = canonical_arguments(
        "Edit",
        {
            "file_path": "declared.md",
            "path": "alias.md",
            "old_text": "a",
            "new_string": "b",
        },
    )
    assert params == {"file_path": "declared.md", "old_string": "a", "new_string": "b"}
    assert notes == ("Parameter 'old_text' was applied as 'old_string'.",)


@pytest.mark.parametrize(
    "tool,raw,expected",
    [
        ("Read", {"Path": "a.md", "OFFSET": "3"}, {"file_path": "a.md", "offset": 3}),
        ("Write", {"filePath": "a.md", "content": "x"}, {"file_path": "a.md", "content": "x"}),
        (
            "Edit",
            {"file": "a.md", "oldString": "a", "newString": "b", "replaceAll": "true"},
            {"file_path": "a.md", "old_string": "a", "new_string": "b", "replace_all": True},
        ),
        (
            "Grep",
            {"query": "x", "include": "*.py", "ignore_case": True, "fixed_strings": True},
            {"pattern": "x", "glob": "*.py", "ignore_case": True, "literal": True},
        ),
        (
            "Bash",
            {"cmd": "ls", "cwd": "src", "run_in_background": True, "timeout_ms": 2600},
            {"command": "ls", "workdir": "src", "background": True, "timeout": 3},
        ),
    ],
)
def test_habitual_names_and_values(
    tool: str, raw: dict[str, Any], expected: dict[str, Any]
) -> None:
    params, _notes = canonical_arguments(tool, raw)
    assert params == expected


def test_null_on_an_optional_parameter_means_not_given() -> None:
    params, notes = canonical_arguments("Glob", {"pattern": "*", "path": None, "hidden": None})
    assert params == {"pattern": "*"}
    assert notes == ()
    # a required parameter sent as null is left for validation to report
    params, _notes = canonical_arguments("Read", {"file_path": None})
    assert params == {"file_path": None}


def test_values_become_their_declared_type() -> None:
    params, notes = canonical_arguments("Read", {"file_path": "a.md", "offset": 2.0, "limit": 3})
    assert params == {"file_path": "a.md", "offset": 2, "limit": 3}
    assert notes == ()  # the same number in another spelling is no change
    params, notes = canonical_arguments(
        "Grep",
        {
            "pattern": "x",
            "output_mode": "Files_With_Matches",
            "literal": "TRUE",
            "ignore_case": "false",
        },
    )
    assert params == {
        "pattern": "x",
        "output_mode": "files_with_matches",
        "literal": True,
        "ignore_case": False,
    }
    assert len(notes) == 3


@pytest.mark.parametrize(
    "tool,params,key",
    [
        ("Read", {"file_path": "a.md", "offset": "2.5"}, "offset"),
        ("Read", {"file_path": "a.md", "limit": "many"}, "limit"),
        ("Read", {"file_path": "a.md", "offset": "nan"}, "offset"),
        ("Grep", {"pattern": "x", "output_mode": "nonsense"}, "output_mode"),
        ("Grep", {"pattern": "x", "literal": "yes"}, "literal"),
        ("Glob", {"pattern": "*", "hidden": 1}, "hidden"),
        ("Bash", {"command": "ls", "background": "maybe"}, "background"),
    ],
)
def test_a_value_that_cannot_be_read_is_left_for_validation(
    tool: str, params: dict[str, Any], key: str
) -> None:
    normalised, notes = canonical_arguments(tool, params)
    assert normalised[key] == params[key]
    assert notes == ()


# ---- Grep flags ----------------------------------------------------------------------


def test_grep_flags_that_depend_on_another_parameter() -> None:
    params, notes = canonical_arguments(
        "Grep", {"pattern": "x", "regex": False, "caseSensitive": False, "files_only": True}
    )
    assert params == {
        "pattern": "x",
        "literal": True,
        "ignore_case": True,
        "output_mode": "files_with_matches",
    }
    assert notes == (
        "Parameter 'literal' was sent as {\"regex\": false} and applied as true.",
        "Parameter 'ignore_case' was sent as {\"caseSensitive\": false} and applied as true.",
        "Parameter 'output_mode' was sent as {\"files_only\": true} and applied as"
        ' "files_with_matches".',
    )
    # a flag sent beside the parameter it would set changes nothing
    params, notes = canonical_arguments("Grep", {"pattern": "x", "regex": False, "literal": False})
    assert params == {"pattern": "x", "literal": False}
    assert notes == ()
    # line numbers always come with a match, so the switch for them is moot
    params, notes = canonical_arguments("Grep", {"pattern": "x", "-n": False})
    assert params == {"pattern": "x"}
    assert notes == ()


def test_grep_hyphen_led_flag_is_an_alias() -> None:
    """Other agents name the flag ``-i``; some models cannot send such a key
    at all, so the declared name is a plain identifier."""
    params, notes = canonical_arguments("Grep", {"pattern": "x", "-i": True})
    assert params == {"pattern": "x", "ignore_case": True}
    assert notes == ("Parameter '-i' was applied as 'ignore_case'.",)
    params, notes = canonical_arguments("Grep", {"pattern": "x", "i": True})
    assert params == {"pattern": "x", "ignore_case": True}
    # the declared name sent beside the alias wins
    params, _notes = canonical_arguments(
        "Grep", {"pattern": "x", "ignore_case": False, "-i": True}
    )
    assert params == {"pattern": "x", "ignore_case": False}


def test_grep_earlier_shape_keeps_its_meaning() -> None:
    """Sessions recorded before this contract used ``query`` for the text and
    ``pattern`` for the file filter; a model continuing one sends the same."""
    params, notes = canonical_arguments("Grep", {"query": "delay", "pattern": "**/*.md"})
    assert params == {"pattern": "delay", "glob": "**/*.md"}
    assert notes == ("Parameters 'query' and 'pattern' were applied as 'pattern' and 'glob'.",)
    params, notes = canonical_arguments(
        "Grep", {"query": "delay", "pattern": "**/*.md", "glob": "a.md"}
    )
    assert params == {"pattern": "delay", "glob": "a.md"}


# ---- Read window ---------------------------------------------------------------------


def test_read_inclusive_end_line_becomes_a_count() -> None:
    params, notes = canonical_arguments("Read", {"file_path": "a.md", "offset": 10, "end_line": 24})
    assert params == {"file_path": "a.md", "offset": 10, "limit": 15}
    assert notes == (
        'Parameter \'limit\' was sent as {"offset": 10, "end_line": 24} and applied as 15.',
    )
    # without an offset the page starts at line 1; an unusable value is dropped
    params, _notes = canonical_arguments("Read", {"file_path": "a.md", "end_line": 40})
    assert params == {"file_path": "a.md", "limit": 40}
    params, _notes = canonical_arguments(
        "Read", {"file_path": "a.md", "offset": "x", "end_line": 40}
    )
    assert params == {"file_path": "a.md", "offset": "x"}


# ---- Bash timeout units --------------------------------------------------------------


@pytest.mark.parametrize("over", [MAX_BASH_TIMEOUT_SECONDS + 1, 900, 9999])
def test_bash_timeout_caps_excess_seconds(over: int) -> None:
    params, notes = canonical_arguments("Bash", {"command": "ls", "timeout": over})
    assert params == {"command": "ls", "timeout": MAX_BASH_TIMEOUT_SECONDS}
    assert notes == (
        f"Parameter 'timeout' of {over} seconds exceeded the foreground"
        f" limit and was capped at {MAX_BASH_TIMEOUT_SECONDS} seconds.",
    )


def test_bash_timeout_units() -> None:
    for millis, seconds in [(10_000, 10), (120_000, 120)]:
        params, notes = canonical_arguments("Bash", {"command": "ls", "timeout": millis})
        assert params == {"command": "ls", "timeout": seconds}
        assert notes == (
            f"Parameter 'timeout' is in seconds (at most {MAX_BASH_TIMEOUT_SECONDS});"
            f" {millis} was read as milliseconds and applied as {seconds}.",
        )
    # a value inside the range is seconds, and ``timeout`` sent too wins
    params, notes = canonical_arguments(
        "Bash", {"command": "ls", "timeout": 600, "timeout_ms": 5000}
    )
    assert params == {"command": "ls", "timeout": 600}
    assert notes == ()
    params, notes = canonical_arguments("Bash", {"command": "ls", "timeout_ms": 300})
    assert params == {"command": "ls", "timeout": 1}
    assert notes == ("Parameter 'timeout' was sent as {\"timeout_ms\": 300} and applied as 1.",)
    for milliseconds, seconds in [(600000, 600), (601000, 601), (900000, 900)]:
        params, notes = canonical_arguments("Bash", {"command": "ls", "timeout_ms": milliseconds})
        assert params["timeout"] == seconds
        assert len(notes) == 1


# ---- input that is not a call --------------------------------------------------------


@pytest.mark.parametrize("raw", ["a.md", None, 7, ["a.md"]])
def test_arguments_that_are_not_an_object(raw: Any) -> None:
    assert canonical_arguments("Read", raw) == ({}, ())


def test_an_unknown_tool_gets_its_arguments_back_untouched() -> None:
    raw = {"anything": 1}
    assert canonical_arguments("Nope", raw) == (raw, ())


def test_undeclared_keys_stay_for_the_caller_to_report() -> None:
    params, notes = canonical_arguments("Read", {"file_path": "a.md", "unknown": 1})
    assert params == {"file_path": "a.md", "unknown": 1}
    assert notes == ()
