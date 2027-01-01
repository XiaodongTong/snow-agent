"""Declarations of the ``agent search`` commands: list, add, choose and remove
the WebSearch providers whose credentials live in ``config.yaml`` under ``web_search``."""

from __future__ import annotations

from ..search_providers import supported_provider_ids
from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

_SEARCH_IDS = ", ".join(supported_provider_ids())


_SEARCH_ADD = "snow-agent agent search add --provider ID --api-key-stdin"


AGENT_SEARCH_LIST = _leaf(
    path=("agent", "search", "list"),
    summary="List the supported WebSearch providers and their configuration state.",
    usage="snow-agent agent search list",
    details=(
        "Lists every connected search provider with its configuration state and"
        " the default marker, plus any configured id this build cannot use."
        " Reads web_search metadata in config.yaml only. Key files are"
        " not read and no network access"
        f" happens. Supported providers: {_SEARCH_IDS}."
    ),
    options=(),
    examples=("snow-agent agent search list", "snow-agent agent search list --json"),
    output=(
        "stdout: one line per provider (id, name, configured state, default"
        " marker) plus the config path; --json: {schema_version, ok,"
        " config_path, default_provider, providers:[{id, name, doc_url,"
        " configured, default, key_source}], unrecognized:[{id}]}."
    ),
    errors=(
        ("search_config_invalid", "Check the web_search section in config.yaml."),
    ),
    side_effects="None; reads the search configuration file only.",
    next_steps=(_SEARCH_ADD, "snow-agent agent search default ID"),
)


AGENT_SEARCH_ADD = _leaf(
    path=("agent", "search", "add"),
    summary="Add or update a search provider's API credential.",
    usage=(
        "snow-agent agent search add --provider ID"
        " [--api-key-stdin | --api-key-file PATH]"
    ),
    details=(
        "Stores the API key of one WebSearch provider in the web_search section of config.yaml"
        " (configuration directory, POSIX mode 0600). The key is read from standard"
        " input (--api-key-stdin, saved inline) or referenced from a key file"
        " (--api-key-file PATH, saved as api_key_file); secrets are never"
        " accepted as command-line arguments and never appear in output or"
        " logs. Adding an existing provider id replaces its credential in"
        " place. No network access happens and the key is not verified"
        " against the provider. When exactly one provider ends up configured"
        " and no default is named, it becomes the default."
        f" Supported providers: {_SEARCH_IDS}."
    ),
    options=(
        _value(
            "--provider",
            "ID",
            "Search provider id (from 'agent search list').",
            required=True,
        ),
        _flag(
            "--api-key-stdin",
            "Read the single-line API key from standard input.",
        ),
        _value(
            "--api-key-file",
            "PATH",
            "Path to a file holding the single-line API key (saved as"
            " api_key_file instead of inline api_key).",
        ),
    ),
    examples=(
        _SEARCH_ADD,
        _SEARCH_ADD + " --json",
        "snow-agent agent search add --provider ID --api-key-file ./id.key --json",
    ),
    output=(
        "stdout: the saved provider and the default; --json: {schema_version,"
        " ok, config_path, default_provider, provider:{id, name, doc_url,"
        " configured, default, key_source}}."
    ),
    errors=(
        (
            "invalid_provider_id",
            "The --provider value is not a valid provider slug.",
        ),
        (
            "search_provider_unsupported",
            "The --provider id is not a connected search provider.",
        ),
        (
            "search_api_key_invalid",
            "No valid single-line API key was provided via stdin or --api-key-file.",
        ),
        (
            "invalid_arguments",
            "Both --api-key-stdin and --api-key-file were given.",
        ),
        ("search_config_invalid", "Cannot merge web_search in config.yaml."),
    ),
    side_effects=(
        "Atomically writes the provider entry to the web_search section of config.yaml (POSIX mode 0600) in the"
        " configuration directory."
    ),
    next_steps=(
        "snow-agent agent search list",
        "snow-agent agent search default ID",
        "snow -p 'Search the web for the latest httpx release notes'",
    ),
)


AGENT_SEARCH_DEFAULT = _leaf(
    path=("agent", "search", "default"),
    summary="Choose which configured search provider WebSearch tries first.",
    usage="snow-agent agent search default PROVIDER",
    details=(
        "Records PROVIDER as default_provider in the web_search section of config.yaml. WebSearch tries"
        " the default first and, when it fails with a service fault (rate"
        " limit, unreachable, rejected key, exhausted quota, server error),"
        " the remaining configured providers in turn. With a single provider"
        " configured it is the default automatically; no network access happens."
    ),
    arguments=(
        ArgDecl(
            name="PROVIDER",
            help="A configured search provider id (from 'agent search list').",
        ),
    ),
    examples=("snow-agent agent search default ID", "snow-agent agent search default ID --json"),
    output=(
        "stdout: the default provider; --json: {schema_version, ok,"
        " config_path, default_provider}."
    ),
    errors=(
        ("invalid_provider_id", "The PROVIDER value is not a valid provider slug."),
        ("search_provider_unsupported", "The PROVIDER id is not a connected search provider."),
        (
            "search_provider_not_configured",
            "The provider has no stored credential; configure it with 'agent search add'.",
        ),
        ("search_config_invalid", "Cannot merge web_search in config.yaml."),
    ),
    side_effects="Atomically rewrites the web_search section of config.yaml in the configuration directory.",
    next_steps=("snow-agent agent search list",),
)


AGENT_SEARCH_REMOVE = _leaf(
    path=("agent", "search", "remove"),
    summary="Delete a search provider's stored credential.",
    usage="snow-agent agent search remove PROVIDER",
    details=(
        "Deletes the provider entry from the web_search section of config.yaml. When the removed provider"
        " was the default and exactly one connected provider remains, that one"
        " becomes the default; otherwise the first remaining entry is used"
        " first. The key file of a removed entry is not deleted. No network"
        " access happens."
    ),
    arguments=(
        ArgDecl(name="PROVIDER", help="The configured search provider id to remove."),
    ),
    examples=("snow-agent agent search remove ID", "snow-agent agent search remove ID --json"),
    output=(
        "stdout: confirmation and the default provider; --json: {schema_version,"
        " ok, config_path, removed, default_provider}."
    ),
    errors=(
        ("invalid_provider_id", "The PROVIDER value is not a valid provider slug."),
        (
            "search_provider_not_configured",
            "No entry with this id is configured.",
        ),
        ("search_config_invalid", "Cannot merge web_search in config.yaml."),
    ),
    side_effects="Atomically rewrites the web_search section of config.yaml in the configuration directory.",
    next_steps=("snow-agent agent search list",),
)


AGENT_SEARCH = CommandDecl(
    path=("agent", "search"),
    summary="Configure the WebSearch providers of the built-in agent.",
    usage="snow-agent agent search SUBCOMMAND [OPTIONS]",
    details=(
        "The built-in agent's WebSearch tool searches through providers the"
        " user configures with their own API keys, stored in the web_search section of config.yaml in the"
        " configuration directory. List the supported providers, add or update"
        " a credential (the key on standard input or in a file), choose the"
        " default provider and remove one. Every command works non-interactively"
        " and prints a JSON object with --json. Viewing never reads key content"
        f" and no command accesses the network. Supported providers: {_SEARCH_IDS}."
    ),
    examples=("snow-agent agent search list",),
    next_steps=(_SEARCH_ADD,),
    subcommands=(AGENT_SEARCH_LIST, AGENT_SEARCH_ADD, AGENT_SEARCH_DEFAULT, AGENT_SEARCH_REMOVE),
)
