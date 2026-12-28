"""CLI declarations for project companion agents."""

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

_NAME = (ArgDecl("NAME", "Buddy name from 'agent buddies list'."),)
_TOOLS = _value("--tools", "LIST", "Comma-separated tools: Glob,Grep,Read,WebFetch,WebSearch,Bash,Write,Edit.")
_FIELDS = (
    _value("--model", "ID", "Configured model ID; omit to follow the current chat model. A new model starts on its default thinking level."),
    _value("--color", "HEX", "Display color such as #8B7CF6."),
    _TOOLS,
    _value("--prompt", "TEXT", "Buddy instructions."),
    _value("--activation-prompt", "TEXT", "When this Buddy should follow up on a main reply."),
    _flag("--no-follow-main-replies", "Only respond to manual /ask questions."),
    _flag("--follow-main-replies", "Evaluate the activation criteria after main replies."),
)

AGENT_BUDDIES_LIST = _leaf(
    path=("agent", "buddies", "list"), summary="List configured Buddies and the built-in mentor.",
    usage="snow-agent agent buddies list", examples=("snow-agent agent buddies list --json",),
    output="stdout: Buddy names, models, tools and follow status. --json: {schema_version, ok, config_path, buddies:[...] }.",
    errors=(("buddies_config_invalid", "Cannot read buddies.yaml."),), side_effects="None.",
    next_steps=("snow-agent agent buddies show mentor", "snow-agent agent buddies add NAME --prompt TEXT"),
)
AGENT_BUDDIES_SHOW = _leaf(
    path=("agent", "buddies", "show"), summary="Show a Buddy configuration.",
    usage="snow-agent agent buddies show NAME", arguments=_NAME,
    examples=("snow-agent agent buddies show mentor --json",),
    output="stdout: Buddy configuration. --json: {schema_version, ok, config_path, buddy:{...}}.",
    errors=(("buddy_not_found", "No Buddy has this name."),), side_effects="None.",
)
AGENT_BUDDIES_ADD = _leaf(
    path=("agent", "buddies", "add"), summary="Add a project Buddy.",
    usage="snow-agent agent buddies add NAME --prompt TEXT [--activation-prompt TEXT] [--model ID] [--tools LIST] [--color HEX] [--no-follow-main-replies]",
    arguments=_NAME, options=(_value("--prompt", "TEXT", "Buddy instructions.", True),) + _FIELDS[:3] + _FIELDS[4:],
    examples=("snow-agent agent buddies add reviewer --prompt 'Explain the main reply.' --tools Glob,Grep,Read --json",),
    output="stdout: saved Buddy. --json: {schema_version, ok, config_path, buddy:{...}}.",
    errors=(("buddy_already_exists", "A Buddy with this name already exists."), ("invalid_arguments", "Check Buddy name, tools and fields."), ("buddies_write_failed", "Cannot save buddies.yaml.")),
    side_effects="Writes buddies.yaml atomically in the configuration directory (POSIX 0600).",
)
AGENT_BUDDIES_UPDATE = _leaf(
    path=("agent", "buddies", "update"), summary="Update a Buddy configuration.",
    usage="snow-agent agent buddies update NAME [--model ID] [--tools LIST] [--color HEX] [--prompt TEXT] [--activation-prompt TEXT] [--follow-main-replies | --no-follow-main-replies]",
    arguments=_NAME, options=_FIELDS,
    examples=("snow-agent agent buddies update mentor --activation-prompt 'Only clarify missing steps.'",),
    output="stdout: saved Buddy. --json: {schema_version, ok, config_path, buddy:{...}}.",
    errors=(("buddy_not_found", "No Buddy has this name."), ("invalid_arguments", "Check Buddy fields."), ("buddies_write_failed", "Cannot save buddies.yaml.")),
    side_effects="Writes buddies.yaml atomically in the configuration directory (POSIX 0600).",
)
AGENT_BUDDIES_REMOVE = _leaf(
    path=("agent", "buddies", "remove"), summary="Remove a configured Buddy.",
    usage="snow-agent agent buddies remove NAME", arguments=_NAME,
    examples=("snow-agent agent buddies remove reviewer --json",),
    output="stdout: removed Buddy. --json: {schema_version, ok, config_path, removed}.",
    errors=(("buddy_not_found", "No configured Buddy has this name."),),
    side_effects="Writes buddies.yaml atomically in the configuration directory (POSIX 0600).",
)
AGENT_BUDDIES = CommandDecl(
    path=("agent", "buddies"), summary="Manage project companion agents (Buddies).",
    usage="snow-agent agent buddies SUBCOMMAND [OPTIONS]",
    details=("The built-in mentor is named 'mentor', follows the current chat model and is available even when no buddies.yaml exists. User-defined entries are stored globally in buddies.yaml. The --tools option accepts Glob,Grep,Read,WebFetch,WebSearch,Bash,Write,Edit; new Buddies default to Glob,Grep,Read. A row's optional thinking is a reasoning_levels value from 'snow-agent agent models --json' for its model; chat sets both with /model-buddy. Use /buddy in agent chat to enable or disable a Buddy; automatic follow-up uses --activation-prompt to decide when to respond. Set an optional decision model with /decision-model or the Decision model tab of /connect. If unset, out of quota or rate limited, the Buddy uses its own chat model for this check. Manual /ask questions bypass this decision."),
    examples=("snow-agent agent buddies list", "snow-agent agent buddies update mentor --prompt 'Explain technical terms simply.'"),
    subcommands=(AGENT_BUDDIES_LIST, AGENT_BUDDIES_SHOW, AGENT_BUDDIES_ADD, AGENT_BUDDIES_UPDATE, AGENT_BUDDIES_REMOVE),
)
