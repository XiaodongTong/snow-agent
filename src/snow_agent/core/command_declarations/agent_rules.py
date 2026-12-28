"""CLI declarations for global and workspace-specific chat instructions."""

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

_LIST = "snow-agent agent rules list"
_ADD = "snow-agent agent rules add --prompt 'Reply in Chinese.'"
_SCOPE = (
    " Chat applies global rules first, then rules for the workspace and its"
    " ancestors from broadest to most specific, in insertion order per directory."
)
_PATH = _value("--path", "DIR", "Apply to this directory and its descendants. Resolves ~ and .")
_ID = (ArgDecl("ID", "Rule ID from 'agent rules list'."),)
_READ_ERRORS = (("rules_config_invalid", "Cannot read or validate rules.yaml."),)
_WRITE_ERRORS = _READ_ERRORS + (("rules_write_failed", "Cannot save rules.yaml."),)
_MISSING = ("rule_not_found", "No rule has this ID. Check 'agent rules list'.")
_INVALID = ("invalid_arguments", "Check the prompt, directory and scope options.")
_WRITE = "Writes rules.yaml atomically in the configuration directory (POSIX 0600)."
_OUTPUT = "stdout: ID and scope. --json: {schema_version, ok, config_path, rule:{id,path,prompt}}."


AGENT_RULES_LIST = _leaf(
    path=("agent", "rules", "list"),
    summary="List all chat rules or preview the rules for one workspace.",
    usage=_LIST + " [--cwd DIR]",
    details="Shows full prompts in creation order. With --cwd, shows only matching rules." + _SCOPE,
    options=(_value("--cwd", "DIR", "Preview the rules in chat order for this workspace."),),
    examples=(_LIST, _LIST + " --cwd . --json"),
    output=(
        "stdout: ID, scope and prompt. --json: {schema_version, ok, config_path,"
        " rules:[{id,path,prompt}]}. A null path means global."
    ),
    errors=_READ_ERRORS + (("invalid_arguments", "Invalid workspace directory."),),
    side_effects="None. Reads only rules.yaml.",
    next_steps=(_ADD,),
)

AGENT_RULES_ADD = _leaf(
    path=("agent", "rules", "add"),
    summary="Add a chat rule, global by default.",
    usage="snow-agent agent rules add --prompt TEXT [--path DIR]",
    details=(
        "Omit --path to apply in all workspaces. Relative paths resolve against the"
        " current directory when saved. Multiple rules may share a scope." + _SCOPE
    ),
    options=(_value("--prompt", "TEXT", "Non-blank instruction for the model.", True), _PATH),
    examples=(_ADD, "snow-agent agent rules add --path . --prompt 'Run pytest.' --json"),
    output=_OUTPUT,
    errors=_WRITE_ERRORS + (_INVALID,),
    side_effects=_WRITE,
    next_steps=(_LIST + " --cwd .",),
)

AGENT_RULES_UPDATE = _leaf(
    path=("agent", "rules", "update"),
    summary="Edit a chat rule's prompt or scope in place.",
    usage="snow-agent agent rules update ID [--prompt TEXT] [--path DIR | --global]",
    details="Supply at least one change. Omitted fields keep their values.",
    arguments=_ID,
    options=(
        _value("--prompt", "TEXT", "Replacement instruction for the model."),
        _PATH,
        _flag("--global", "Apply in every workspace. Mutually exclusive with --path."),
    ),
    examples=("snow-agent agent rules update ID --prompt 'Run pytest -q.'",),
    output=_OUTPUT,
    errors=_WRITE_ERRORS + (_MISSING, _INVALID),
    side_effects=_WRITE,
    next_steps=(_LIST,),
)

AGENT_RULES_REMOVE = _leaf(
    path=("agent", "rules", "remove"),
    summary="Remove one chat rule by ID.",
    usage="snow-agent agent rules remove ID",
    details="Other rules remain in their original order.",
    arguments=_ID,
    examples=("snow-agent agent rules remove ID",),
    output="stdout: removed ID. --json: {schema_version, ok, config_path, removed}.",
    errors=_WRITE_ERRORS + (_MISSING,),
    side_effects=_WRITE,
    next_steps=(_LIST,),
)

AGENT_RULES = CommandDecl(
    path=("agent", "rules"),
    summary="Manage global and directory-specific instructions for agent chat.",
    usage="snow-agent agent rules SUBCOMMAND [OPTIONS]",
    details=(
        "Manage rules.yaml in the Snow configuration directory offline. Each chat turn"
        " sends matching prompts to the main model as session context." + _SCOPE
    ),
    examples=(_ADD, _LIST + " --cwd ."),
    subcommands=(AGENT_RULES_LIST, AGENT_RULES_ADD, AGENT_RULES_UPDATE, AGENT_RULES_REMOVE),
)
