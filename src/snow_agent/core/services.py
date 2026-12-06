"""High-level capability operations shared by every frontend.

The CLI and any future TUI/agent loop call these functions; the behaviour
lives here while frontends only parse input and render results.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from pathlib import Path
from typing import Any

from .config import CommandConfig, ConfigStore
from .errors import SnowError
from .execution import execute
from .models import ExecutionRequest, ExecutionResult
from .pairing import PairingStore, initiate_pairing, poll_pairing
from .probes import check_command
from .skills import install_snow_skill
from .task_ipc import client_report
from .task_transport import remote_call

__all__ = [
    "add_command",
    "agent_chat_launch",
    "agent_list_models",
    "agent_list_providers",
    "agent_search_remove",
    "agent_run_task",
    "agent_search_add",
    "agent_search_list",
    "agent_search_set_default",
    "agent_sessions_delete",
    "agent_sessions_list",
    "agent_sessions_show",
    "agent_setup_provider",
    "await_pairing",
    "check_command",
    "cancel_delegation",
    "config_paths",
    "config_show",
    "daemon_start",
    "daemon_status",
    "daemon_stop",
    "delegate_models",
    "delegate_targets",
    "delete_delegation",
    "execute",
    "init_config",
    "install_snow_skill",
    "list_commands",
    "list_delegations",
    "list_hosts",
    "list_paired_devices",
    "pause_delegation",
    "read_plan_input",
    "remove_command",
    "remove_host",
    "report_stage",
    "resume_delegation",
    "run_command",
    "run_doctor",
    "show_command",
    "show_delegation",
    "show_host",
    "start_pairing",
    "submit_delegation",
    "unpair_device",
    "upgrade_package",
]


def init_config(store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).init()


def config_paths() -> dict[str, Any]:
    """Read-only view over the core configuration and runtime paths."""
    from .config_inspect import inspect_paths

    return inspect_paths()


def config_show(
    section: str = "all", models_config_path: str | None = None
) -> dict[str, Any]:
    """Read-only, redacted effective-configuration view."""
    from .config_inspect import inspect_config

    return inspect_config(section=section, models_config_path=models_config_path)


def run_doctor(
    *,
    only: str | None = None,
    network: bool = False,
    config_path: str | None = None,
    timeout: str | None = None,
) -> dict[str, Any]:
    """The structured offline-first diagnostic tree."""
    from .doctor import parse_probe_timeout
    from .doctor import run_doctor as _run_doctor

    return _run_doctor(
        only=only,
        network=network,
        config_path=config_path,
        timeout_s=parse_probe_timeout(timeout),
    )


# ---- pairing (caller side stores peers; callee side stores pairings) ------------


def start_pairing(address: str, name: str) -> dict[str, Any]:
    """Ask the device at ``address`` for a one-time pairing code.

    Returns everything the caller needs to direct a human to the target
    device's browser; the credential only arrives later, once the target
    device's owner confirms (see :func:`await_pairing`).
    """
    from .config import RESERVED_HOST_NAMES, validate_host_name

    validate_host_name(name)
    if name in RESERVED_HOST_NAMES:
        raise SnowError(
            "reserved_host_name",
            "'local' is the built-in local execution target and cannot be registered.",
            next_steps=("Choose another alias; 'local' always works without registration.",),
        )
    reply = initiate_pairing(address, name)
    return {
        "address": address,
        "name": name,
        "pairing_code": reply["pairing_code"],
        "caller_ip": reply["caller_ip"],
        "expires_in": reply.get("expires_in"),
        "link": f"{address.rstrip('/')}/pair/{reply['pairing_code']}",
    }


def await_pairing(
    address: str,
    name: str,
    pairing_code: str,
    *,
    timeout_s: float = 600.0,
    poll_interval_s: float = 0.5,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Block until the pairing resolves; save the credential on success.

    The command is expected to print the pairing link before calling this, so
    the wait itself stays quiet. A confirmed pairing hands out its
    credential exactly once; the saved host record replaces any earlier one
    with the same name.
    """
    deadline = time.monotonic() + max(1.0, timeout_s)
    last_status = "pending"
    while True:
        reply = poll_pairing(address, pairing_code)
        last_status = reply.get("status", "pending")
        if last_status == "confirmed":
            token = reply.get("token")
            if not isinstance(token, str) or not token:
                raise SnowError(
                    "pairing_failed",
                    "The pairing was confirmed but no credential was returned.",
                    next_steps=("Start a new pairing with 'snow-agent host pair'.",),
                )
            host = (store or ConfigStore()).pair_host(
                name, address, token, paired_ip=reply.get("paired_ip")
            )
            return {"host": host, "status": "confirmed"}
        if last_status == "denied":
            raise SnowError(
                "pairing_denied",
                "The pairing was denied on the target device.",
                next_steps=(
                    "Confirm the request on the target device, then pair again"
                    " with 'snow-agent host pair'.",
                ),
            )
        if last_status == "expired":
            raise SnowError(
                "pairing_expired",
                "The pairing code expired before it was confirmed.",
                next_steps=(
                    "Pair again with 'snow-agent host pair <address> <name>'.",
                ),
            )
        if time.monotonic() >= deadline:
            raise SnowError(
                "pairing_timeout",
                "The pairing was not confirmed in time.",
                next_steps=(
                    "Open the pairing link on the target device and confirm it,"
                    " then pair again with 'snow-agent host pair'.",
                ),
                details={"status": last_status},
            )
        time.sleep(poll_interval_s)


def list_paired_devices(store: PairingStore | None = None) -> list[dict[str, str]]:
    """Devices whose calls this machine accepts (the callee's view)."""
    return (store or PairingStore()).list_pairings()


def unpair_device(name: str, store: PairingStore | None = None) -> dict[str, str]:
    """Drop one pairing; that device's next call is rejected immediately."""
    return (store or PairingStore()).remove(name)


def list_hosts(store: ConfigStore | None = None) -> list[dict[str, Any]]:
    return (store or ConfigStore()).list_hosts()


def show_host(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).show_host(name)


def remove_host(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).remove_host(name)


def add_command(
    name: str,
    host: str,
    bin_path: str,
    cwd: str | None,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    return (store or ConfigStore()).add_command(name, host, bin_path, cwd)


def list_commands(store: ConfigStore | None = None) -> list[dict[str, Any]]:
    return (store or ConfigStore()).list_commands()


def show_command(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).show_command(name)


def remove_command(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).remove_command(name)


def resolve_command(name: str, store: ConfigStore | None = None) -> CommandConfig:
    """Return the registered command configuration or raise command_not_found."""
    effective_store = store or ConfigStore()
    cmd = next((item for item in effective_store.load().commands if item.name == name), None)
    if cmd is None:
        raise SnowError(
            "command_not_found",
            f"Command {name!r} is not registered.",
            next_steps=(
                "Run 'snow-agent command list' to see registered commands.",
                "Register it with 'snow-agent command add <alias> --host <host>"
                " --bin <executable>'.",
            ),
        )
    return cmd


def run_command(
    name: str,
    argv: tuple[str, ...],
    *,
    timeout: float | None = None,
    capture: bool = True,
    store: ConfigStore | None = None,
) -> ExecutionResult:
    """Run a registered command's executable with ``argv`` as its arguments."""
    cmd = resolve_command(name, store)
    request = ExecutionRequest(
        host=cmd.host, argv=(cmd.bin, *argv), cwd=cmd.cwd, timeout=timeout
    )
    return execute(request, capture=capture, store=store)


# ---- delegation -------------------------------------------------------------


def read_plan_input(*, file: str | None, task: str | None) -> str:
    """Read the plan text exactly once (--file xor --task)."""
    if (file is None) == (task is None):
        raise SnowError(
            "invalid_arguments",
            "Provide exactly one of --file or --task.",
            next_steps=(
                "Use --file PLAN.md for a plan file or --task 'TEXT' for inline"
                " text.",
            ),
        )
    if task is not None:
        return task
    try:
        raw = open(file, "rb").read()  # noqa: SIM115 - read-once, closed by gc scope
    except OSError as err:
        raise SnowError(
            "invalid_task_input",
            f"The plan file {file!r} could not be read: {err}",
            next_steps=("Check the path and permissions on the calling machine.",),
        ) from err
    from .task_contract import load_input_text

    return load_input_text(raw)


def submit_delegation(
    *,
    cwd: str,
    agent: str,
    file: str | None = None,
    task: str | None = None,
    title: str | None = None,
    host: str = "local",
    workflow: str | None = None,
    idempotency_key: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    fast: bool = False,
    deliver_from: str | None = None,
) -> dict[str, Any]:
    task_text = read_plan_input(file=file, task=task)
    payload = {
            "cwd": cwd,
            "agent": agent,
            "task_text": task_text,
            # The caller's plan path string, kept as typed; an older executor
            # ignores the field and persists a task without it.
            "source_path": file,
            # The caller's short summary; an older executor ignores the field
            # and the task is persisted without a title.
            "title": title,
            "workflow": workflow,
            "idempotency_key": idempotency_key,
            "provider": provider,
            "model": model,
            "reasoning": reasoning,
            "fast": fast,
    }
    if deliver_from:
        payload["deliver_from"] = deliver_from
    result = remote_call(host, "submit", payload)
    if (provider or model or reasoning or fast) and "model_selection_request" not in result:
        # An executor predating task-level selection ignores the selection
        # params and answers with a task view that lacks the field; the task
        # would run on the agent's own model against the caller's intent.
        raise SnowError(
            "executor_model_selection_unsupported",
            f"Task {result.get('task_id')} was created but the executor's"
            " snow-agent ignored the model selection (its installed version"
            " predates task-level selection).",
            next_steps=(
                f"Cancel it with 'snow-agent task cancel {result.get('task_id')}'.",
                "Upgrade snow-agent on the execution device ('snow-agent upgrade')"
                " and restart its daemon, then resubmit.",
            ),
            details={"task_id": result.get("task_id")},
        )
    if deliver_from and "delivery" not in result:
        raise SnowError(
            "executor_delivery_unsupported",
            f"Task {result.get('task_id')} was created but the executor's"
            " snow-agent ignored --deliver-from (its installed version predates"
            " delivery branches).",
            next_steps=(
                f"Cancel it with 'snow-agent task cancel {result.get('task_id')}'.",
                "Upgrade snow-agent on the execution device ('snow-agent upgrade')"
                " and restart its daemon, then resubmit.",
            ),
            details={"task_id": result.get("task_id")},
        )
    return result


def list_delegations(
    *,
    host: str = "local",
    cwd: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    view: str = "queue",
) -> dict[str, Any]:
    """One page of one task list view (queue or history)."""
    result = remote_call(
        host,
        "list",
        {"cwd": cwd, "limit": limit, "cursor": cursor, "type": view},
    )
    if result.get("type") != view:
        # An executor predating the queue/history split answers with the old
        # mixed newest-first list; neither view would match the request.
        raise SnowError(
            "executor_list_type_unsupported",
            "The execution device's snow-agent predates the queue/history"
            " split and cannot serve this list view.",
            next_steps=(
                "Upgrade snow-agent on the execution device ('snow-agent upgrade')"
                " and restart its daemon, then list again.",
            ),
        )
    if "pagination" not in result:  # an older executor without pagination
        result = {
            **result,
            "tasks": result.get("tasks", []),
            "pagination": {"limit": limit or 10, "has_more": False, "next_cursor": None},
        }
    return result


def show_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "show", {"task_id": task_id})


def cancel_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "cancel", {"task_id": task_id})


def resume_delegation(
    task_id: str, *, host: str = "local", deliver_from: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"task_id": task_id}
    if deliver_from:
        params["deliver_from"] = deliver_from
    return remote_call(host, "resume", params)


def pause_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "pause", {"task_id": task_id})


def delete_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "delete", {"task_id": task_id})


def delegate_targets(*, host: str = "local") -> list[dict[str, Any]]:
    result = remote_call(host, "targets", {})
    return result["targets"]


def delegate_models(agent: str, *, host: str = "local") -> dict[str, Any]:
    """The execution device's provider/model/reasoning catalog for one agent."""
    result = remote_call(host, "models", {"agent": agent})
    return result["catalog"]


def report_stage(
    task_id: str,
    stage: str,
    evidence_file: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    return client_report(task_id, stage, evidence_file, summary=summary)


# ---- daemon -----------------------------------------------------------------


def _daemon_control():
    from ..runtime.daemon import DaemonControl

    return DaemonControl()


def daemon_start(port: int | None = None) -> dict[str, Any]:
    return _daemon_control().start(port=port)


def daemon_stop() -> dict[str, Any]:
    return _daemon_control().stop()


def daemon_status() -> dict[str, Any]:
    return _daemon_control().status()


def _daemon_is_running() -> bool:
    try:
        return bool(_daemon_control().is_running())
    except OSError:
        return False


def upgrade_package(*, check_only: bool = False) -> dict[str, Any]:
    """Upgrade this install, and note when a running daemon still has old code."""
    from .upgrade import upgrade

    result = upgrade(check_only=check_only)
    running = _daemon_is_running()
    result["daemon_running"] = running
    if running and result.get("updated"):
        steps = list(result.get("next_steps") or [])
        for step in ("snow-agent daemon stop", "snow-agent daemon start"):
            if step not in steps:
                steps.append(step)
        result["next_steps"] = steps
    return result


# ---- built-in agent ---------------------------------------------------------


def agent_list_models(config_path: str | None) -> dict[str, Any]:
    """Offline listing of the configured agent models (metadata only)."""
    from .agent_models import describe_models, load_models_config

    config = load_models_config(config_path)
    return {"models": describe_models(config), "config_path": str(config.config_path)}


def agent_list_providers(
    *,
    filter_query: str | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """List API-backed model providers from the models.dev catalog."""
    from .provider_catalog import load_catalog

    catalog = load_catalog(force=refresh)
    providers = catalog.providers()
    if filter_query is not None and filter_query.strip():
        needle = filter_query.strip().lower()
        providers = [
            item
            for item in providers
            if needle in item.id.lower() or needle in item.name.lower()
        ]
    return {
        "count": len(providers),
        "providers": [
            {
                "id": item.id,
                "name": item.name,
                "protocol": item.protocol,
                "api_base": item.api_base,
                "env_var": item.env_var,
                "doc_url": item.doc_url,
            }
            for item in providers
        ],
    }


def agent_setup_provider(
    *,
    provider_id: str,
    base_url: str | None = None,
    protocol: str | None = None,
    name: str | None = None,
    default_model: str | None = None,
    config_path: str | None = None,
    api_key_stdin: str | None = None,
    api_key_file: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Non-interactive provider setup: discover models and save to models.yaml.

    The catalog provider is resolved with ``match_endpoint``: by id
    (exact first, then case-insensitive) and, when ``--base-url`` is
    given, by comparing it against the catalog API bases. A match supplies
    the endpoint default, the protocol and the per-model metadata; when
    only the base URL matches, the user's slug stays the display name.
    """
    from .agent_models import (
        _CONTROL_RE,
        _PROVIDER_ID_RE,
        ALLOWED_PROTOCOLS,
        ModelEntry,
        _base_url_problem,
        _resolve_config_path,
        _resolve_key_path,
        load_models_config,
        read_api_key,
        save_provider,
    )
    from .provider_catalog import load_catalog
    from .provider_models import discover_models

    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        raise SnowError(
            "invalid_provider_id",
            f"The provider id {provider_id!r} must be a short slug"
            " (letters, digits, '.', '_' or '-').",
            next_steps=(
                "Use a slug like 'zhipu' or 'my-vllm', or run"
                " 'snow-agent agent providers' to list catalog provider ids.",
            ),
            details={"provider": provider_id},
        )
    if protocol is not None and protocol not in ALLOWED_PROTOCOLS:
        raise SnowError(
            "model_protocol_unsupported",
            f"Unsupported protocol {protocol!r}.",
            next_steps=(f"Set --protocol to one of: {', '.join(ALLOWED_PROTOCOLS)}.",),
            details={"protocol": protocol},
        )
    if name is not None and (
        not isinstance(name, str) or not name.strip() or _CONTROL_RE.search(name)
    ):
        raise SnowError(
            "model_config_invalid",
            "The --name label must be a non-empty single-line string.",
            next_steps=("Provide a single-line display name or omit --name.",),
            details={"provider": provider_id, "field": "name"},
        )
    if api_key_stdin is not None and api_key_file is not None:
        raise SnowError(
            "invalid_arguments",
            "Specify either --api-key-stdin or --api-key-file, not both.",
            next_steps=(
                "Pipe the key on standard input with --api-key-stdin,"
                " or pass --api-key-file PATH.",
            ),
        )

    resolved_config_path = _resolve_config_path(config_path)
    key_file_value: str | None = None
    if api_key_file is not None:
        if (
            not isinstance(api_key_file, str)
            or not api_key_file.strip()
            or _CONTROL_RE.search(api_key_file)
        ):
            raise SnowError(
                "model_api_key_invalid",
                "The --api-key-file path must be a non-empty string without"
                " control characters.",
                next_steps=("Point --api-key-file at a readable single-line key file.",),
            )
        candidate = Path(api_key_file)
        if candidate.is_absolute():
            resolved_key_path = candidate
        elif (resolved_config_path.parent / candidate).is_file():
            resolved_key_path = (resolved_config_path.parent / candidate).resolve()
        elif candidate.is_file():
            resolved_key_path = candidate.resolve()
        else:
            resolved_key_path = _resolve_key_path(resolved_config_path, api_key_file)
        probe_entry = ModelEntry(
            id=f"{provider_id}/_setup",
            provider=provider_id,
            protocol=protocol or "openai",
            base_url="https://api.example.com/v1",
            model="_setup",
            api_key_path=resolved_key_path,
        )
        api_key = read_api_key(probe_entry)
        key_file_value = str(resolved_key_path)
    else:
        if api_key_stdin is None:
            raise SnowError(
                "model_api_key_invalid",
                "No API key provided on standard input.",
                next_steps=(
                    "Pipe the single-line API key on standard input with"
                    " --api-key-stdin, or pass --api-key-file PATH.",
                ),
            )
        trimmed = api_key_stdin.strip()
        if not trimmed:
            raise SnowError(
                "model_api_key_invalid",
                "The API key read from standard input is blank.",
                next_steps=(
                    "Pipe a non-empty single-line API key on standard input"
                    " with --api-key-stdin.",
                ),
            )
        if "\n" in trimmed or "\r" in trimmed or _CONTROL_RE.search(trimmed):
            raise SnowError(
                "model_api_key_invalid",
                "The API key read from standard input must be a single-line"
                " string without control characters.",
                next_steps=(
                    "Pass a single-line API key on standard input with --api-key-stdin.",
                ),
            )
        api_key = trimmed

    catalog_provider = None
    catalog_models = ()
    matched_by: str | None = None
    if base_url is None:
        catalog = load_catalog()
        match = catalog.match_endpoint(provider_id)
        if match is None:
            raise SnowError(
                "provider_not_found",
                f"Provider {provider_id!r} is not in the provider catalog and"
                " no --base-url was given.",
                next_steps=(
                    "Run 'snow-agent agent providers' to list catalog provider ids,"
                    " or pass --base-url URL for a custom endpoint.",
                ),
                details={"provider": provider_id},
            )
        catalog_provider = match.provider
        matched_by = match.matched_by
        catalog_models = tuple(catalog.models_for(catalog_provider.id))
    else:
        try:
            catalog = load_catalog()
            match = catalog.match_endpoint(provider_id, base_url)
        except SnowError:
            match = None
        if match is not None:
            catalog_provider = match.provider
            matched_by = match.matched_by
            catalog_models = tuple(catalog.models_for(match.provider.id))

    effective_base_url = (
        base_url if base_url is not None else catalog_provider.api_base
    )
    problem = _base_url_problem(effective_base_url)
    if problem is not None:
        raise SnowError(
            "model_config_invalid",
            f"The 'base_url' of provider {provider_id!r} {problem}:"
            f" {effective_base_url!r}.",
            next_steps=(
                "Point --base-url at a valid HTTPS endpoint (plain http is"
                " allowed only for loopback hosts).",
            ),
            details={"provider": provider_id, "field": "base_url"},
        )
    effective_protocol = (
        protocol
        if protocol is not None
        else (catalog_provider.protocol if catalog_provider is not None else "openai")
    )
    effective_name = (
        name.strip()
        if name is not None
        else (
            catalog_provider.name
            if catalog_provider is not None and matched_by == "id"
            else provider_id
        )
    )

    discovered = asyncio.run(
        discover_models(
            protocol=effective_protocol,
            base_url=effective_base_url,
            api_key=api_key,
            catalog_models=catalog_models,
        )
    )
    if not discovered:
        raise SnowError(
            "model_list_empty",
            f"The {provider_id!r} endpoint returned no models.",
            next_steps=("Check the base URL and API key, then retry.",),
            details={"provider": provider_id},
        )

    by_id = {model.id: model for model in discovered}
    if default_model is not None:
        raw_target = (
            default_model[len(provider_id) + 1 :]
            if default_model.startswith(f"{provider_id}/")
            else default_model
        )
        if raw_target not in by_id:
            available = [f"{provider_id}/{model.id}" for model in discovered]
            raise SnowError(
                "model_not_found",
                f"Model {default_model!r} is not among the models served by"
                f" {provider_id!r}; available ids: {', '.join(available[:20])}.",
                next_steps=(
                    "Pass one of the discovered model ids to --default-model,"
                    " or omit --default-model to pick the first model.",
                ),
                details={
                    "requested_id": default_model,
                    "available_ids": available,
                },
            )
        chosen_default = f"{provider_id}/{raw_target}"
    else:
        chosen_default = f"{provider_id}/{discovered[0].id}"

    if not dry_run:
        provider_mapping: dict[str, Any] = {
            "id": provider_id,
            "protocol": effective_protocol,
            "base_url": effective_base_url,
        }
        if effective_name != provider_id:
            provider_mapping["name"] = effective_name
        if key_file_value is not None:
            provider_mapping["api_key_file"] = key_file_value
        else:
            provider_mapping["api_key"] = api_key
        provider_mapping["models"] = [
            {
                "id": model.id,
                **({"name": model.name} if model.name else {}),
                "reasoning": bool(model.reasoning),
                **(
                    {
                        "reasoning_options": [
                            dict(option) for option in model.reasoning_options
                        ]
                    }
                    if model.reasoning_options
                    else {}
                ),
            }
            for model in discovered
        ]
        saved_path = save_provider(
            resolved_config_path, provider_mapping, default_model=chosen_default
        )
        reloaded = load_models_config(saved_path)
        effective_default = reloaded.default_id or (
            reloaded.entries[0].id if reloaded.entries else chosen_default
        )
    else:
        saved_path = resolved_config_path
        effective_default = chosen_default

    return {
        "saved": not dry_run,
        "config_path": str(saved_path),
        "provider": {
            "id": provider_id,
            "name": effective_name,
            "protocol": effective_protocol,
            "base_url": effective_base_url,
        },
        "default_model": effective_default,
        "source": discovered[0].source,
        "models": [
            {
                "id": model.id,
                "selection_id": f"{provider_id}/{model.id}",
                "name": model.name,
                "reasoning": bool(model.reasoning),
                "reasoning_options": [
                    dict(option) for option in model.reasoning_options
                ],
            }
            for model in discovered
        ],
    }


# ---- search providers (WebSearch credentials) --------------------------------


def _require_provider_slug(provider_id: Any) -> None:
    """Require a provider id slug, or raise ``invalid_provider_id``."""
    from .agent_models import _PROVIDER_ID_RE

    if not isinstance(provider_id, str) or _PROVIDER_ID_RE.match(provider_id) is None:
        raise SnowError(
            "invalid_provider_id",
            f"The provider id {provider_id!r} must be a short slug"
            " (letters, digits, '.', '_' or '-').",
            next_steps=(
                "Use a provider id from 'snow-agent agent search list'.",
            ),
            details={"provider": provider_id},
        )


def _require_search_provider(provider_id: str) -> None:
    """Require a connected search provider id, or raise ``search_provider_unsupported``."""
    from .search_providers import SEARCH_PROVIDERS

    _require_provider_slug(provider_id)
    if provider_id not in SEARCH_PROVIDERS:
        raise SnowError(
            "search_provider_unsupported",
            f"Search provider {provider_id!r} is not supported; supported ids are:"
            f" {', '.join(SEARCH_PROVIDERS)}.",
            next_steps=("Run 'snow-agent agent search list' to see the supported providers.",),
            details={"provider": provider_id, "supported": list(SEARCH_PROVIDERS)},
        )


def agent_search_list() -> dict[str, Any]:
    """Offline listing of the connected search providers and their configuration.

    Reads the configuration metadata only: no key content and no network.
    """
    from .search_config import describe_search_providers, effective_default, load_search_config

    config = load_search_config()
    return {
        "config_path": str(config.config_path),
        "default_provider": effective_default(config),
        "providers": describe_search_providers(config),
        "unrecognized": [{"id": item} for item in config.unknown_ids],
    }


def agent_search_add(
    *,
    provider_id: str,
    api_key_stdin: str | None = None,
    api_key_file: str | None = None,
) -> dict[str, Any]:
    """Add or update one provider's credential in search.yaml; no network access.

    The key comes from standard input (stored inline) or from a file (stored
    as a reference to that file); it is read once and never appears in the
    result. With exactly one connected provider configured afterwards and no
    default named, that provider becomes the default.
    """
    from .agent_models import _CONTROL_RE, _resolve_key_path
    from .search_config import (
        SearchProviderEntry,
        describe_search_providers,
        effective_default,
        load_search_config,
        read_search_key,
        resolve_search_config_path,
        save_search_provider,
    )

    _require_search_provider(provider_id)
    if api_key_stdin is not None and api_key_file is not None:
        raise SnowError(
            "invalid_arguments",
            "Specify either --api-key-stdin or --api-key-file, not both.",
            next_steps=(
                "Pipe the key on standard input with --api-key-stdin,"
                " or pass --api-key-file PATH.",
            ),
        )
    config_path = resolve_search_config_path()
    if api_key_file is not None:
        if (
            not isinstance(api_key_file, str)
            or not api_key_file.strip()
            or _CONTROL_RE.search(api_key_file)
        ):
            raise SnowError(
                "search_api_key_invalid",
                "The --api-key-file path must be a non-empty string without"
                " control characters.",
                next_steps=("Point --api-key-file at a readable single-line key file.",),
            )
        candidate = Path(api_key_file)
        if candidate.is_absolute():
            resolved_key_path = candidate
        elif (config_path.parent / candidate).is_file():
            resolved_key_path = (config_path.parent / candidate).resolve()
        elif candidate.is_file():
            resolved_key_path = candidate.resolve()
        else:
            resolved_key_path = _resolve_key_path(config_path, api_key_file)
        # Read the key now so a missing or malformed file fails here, before
        # the reference is saved; the content itself is not kept.
        read_search_key(SearchProviderEntry(provider_id, resolved_key_path))
        save_search_provider(config_path, provider_id, api_key_file=str(resolved_key_path))
    else:
        if api_key_stdin is None:
            raise SnowError(
                "search_api_key_invalid",
                "No API key provided on standard input.",
                next_steps=(
                    "Pipe the single-line API key on standard input with"
                    " --api-key-stdin, or pass --api-key-file PATH.",
                ),
            )
        key = api_key_stdin.strip()
        if not key:
            raise SnowError(
                "search_api_key_invalid",
                "The API key read from standard input is blank.",
                next_steps=(
                    "Pipe a non-empty single-line API key on standard input"
                    " with --api-key-stdin.",
                ),
            )
        if "\n" in key or "\r" in key or _CONTROL_RE.search(key):
            raise SnowError(
                "search_api_key_invalid",
                "The API key read from standard input must be a single-line"
                " string without control characters.",
                next_steps=(
                    "Pass a single-line API key on standard input with --api-key-stdin.",
                ),
            )
        save_search_provider(config_path, provider_id, api_key=key)
    config = load_search_config(config_path)
    return {
        "config_path": str(config_path),
        "default_provider": effective_default(config),
        "provider": next(
            item for item in describe_search_providers(config) if item["id"] == provider_id
        ),
    }


def agent_search_set_default(provider_id: str) -> dict[str, Any]:
    """Point the default at an already configured provider (offline)."""
    from .search_config import (
        effective_default,
        load_search_config,
        resolve_search_config_path,
        set_default_search_provider,
    )

    _require_search_provider(provider_id)
    config_path = resolve_search_config_path()
    set_default_search_provider(config_path, provider_id)
    return {
        "config_path": str(config_path),
        "default_provider": effective_default(load_search_config(config_path)),
    }


def agent_search_remove(provider_id: str) -> dict[str, Any]:
    """Delete one provider entry (any configured id) and repair the default."""
    from .search_config import remove_search_provider, resolve_search_config_path

    _require_provider_slug(provider_id)
    config_path = resolve_search_config_path()
    return {
        "config_path": str(config_path),
        **remove_search_provider(config_path, provider_id),
    }


def _build_session(
    entry: Any,
    tools: Any,
    limits: Any | None = None,
    primer: str | None = None,
    thinking: Any | None = None,
    initial_history: Any = (),
) -> Any:
    """The AgentSession construction seam; tests replace this with a fake."""
    from .agent_loop import AgentSession

    return AgentSession(
        entry,
        tools,
        limits=limits,
        thinking=thinking,
        primer=primer,
        initial_history=initial_history,
    )


def _call_session_factory(
    factory: Any,
    entry: Any,
    tools: Any,
    *,
    limits: Any | None = None,
    primer: str | None = None,
    thinking: Any | None = None,
    initial_history: Any = (),
) -> Any:
    """Invoke the session factory seam, tolerating legacy 4-argument fakes.

    Tests monkeypatch ``_build_session`` with fakes declared before
    persistence existed; when the replacement does not accept the newer
    keyword arguments, the legacy call shape is used instead.
    """
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return factory(entry, tools, limits, primer)
    if "thinking" in params and "initial_history" in params:
        return factory(
            entry,
            tools,
            limits=limits,
            primer=primer,
            thinking=thinking,
            initial_history=initial_history,
        )
    return factory(entry, tools, limits=limits, primer=primer)


class ServiceSnowOps:
    """Snow capability backend for the built-in agent's ``Snow`` tool.

    Each method resolves the module-level service function at call time, so
    tests monkeypatching ``services.*`` stay effective. The operation and
    parameter validation lives in the tool layer
    (:mod:`~snow_agent.core.agent_capability_tools`); this class only adapts
    the service functions to the ``SnowOps`` interface.
    """

    def targets(self, *, host: str) -> Any:
        return delegate_targets(host=host)

    def models(self, *, agent: str, host: str) -> Any:
        return delegate_models(agent, host=host)

    def daemon_status(self) -> Any:
        return daemon_status()

    def submit(
        self,
        *,
        cwd: str,
        agent: str,
        host: str = "local",
        task: str | None = None,
        title: str | None = None,
        workflow: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        fast: bool = False,
    ) -> Any:
        return submit_delegation(
            cwd=cwd,
            agent=agent,
            task=task,
            title=title,
            host=host,
            workflow=workflow,
            provider=provider,
            model=model,
            reasoning=reasoning,
            fast=fast,
        )

    def task_list(
        self, *, host: str, view: str, limit: int | None, cursor: str | None
    ) -> Any:
        return list_delegations(host=host, view=view, limit=limit, cursor=cursor)

    def task_show(self, *, task_id: str, host: str) -> Any:
        return show_delegation(task_id, host=host)

    def task_cancel(self, *, task_id: str, host: str) -> Any:
        return cancel_delegation(task_id, host=host)

    def task_pause(self, *, task_id: str, host: str) -> Any:
        return pause_delegation(task_id, host=host)

    def task_resume(self, *, task_id: str, host: str) -> Any:
        return resume_delegation(task_id, host=host)

    def task_delete(self, *, task_id: str, host: str) -> Any:
        return delete_delegation(task_id, host=host)


def _files_payload(files: Any) -> list[dict[str, str]]:
    """The ``[{path, change}]`` detail entries for a turn's FileChange tuple."""
    return [{"path": change.path, "change": change.change} for change in files]


async def _consume_one_turn(
    session: Any,
    task_text: str,
    api_key: str,
    *,
    initial_notifications: tuple[Any, ...] = (),
) -> dict[str, Any]:
    """Run one turn and reduce its events to the final reply and changed files.

    The turn generator is always iterated to its natural end (never abandoned
    at a terminal event), so closing it never throws GeneratorExit back into
    the running loop. ``usage`` carries the terminal event's usage snapshot,
    ``None`` for sessions (or test fakes) predating usage tracking.
    """
    from .agent_loop import TextDelta, TurnCancelled, TurnFailed, TurnFinished

    outcome: dict[str, Any] | SnowError | None = None
    stream = (
        session.run_turn(
            task_text, api_key, initial_notifications=initial_notifications
        )
        if initial_notifications
        else session.run_turn(task_text, api_key)
    )
    async for event in stream:
        if isinstance(event, TextDelta):
            continue
        if isinstance(event, TurnFinished):
            outcome = {
                "reply": event.reply,
                "files": _files_payload(event.files),
                "usage": getattr(event, "usage", None),
            }
        elif isinstance(event, TurnFailed):
            outcome = SnowError(
                event.code,
                event.message,
                next_steps=event.next_steps,
                details={"files": _files_payload(event.files)},
            )
        elif isinstance(event, TurnCancelled):
            outcome = SnowError(
                "turn_cancelled",
                "The agent turn was cancelled before the model answered.",
                next_steps=("Run the task again, or submit a smaller one.",),
                details={"files": _files_payload(event.files)},
            )
    if outcome is None:
        raise SnowError(
            "model_stream_interrupted",
            "The agent turn ended without a terminal event.",
            next_steps=("Retry the task; if it persists, switch models.",),
        )
    if isinstance(outcome, SnowError):
        raise outcome
    return outcome


def agent_sessions_list(
    *, cwd: str | None = None, limit: Any = 20, cursor: str | None = None
) -> dict[str, Any]:
    """One page of saved built-in agent sessions (offline, read-only)."""
    from .agent_sessions import agent_sessions_list as _impl

    return _impl(cwd=cwd, limit=limit, cursor=cursor)


def agent_sessions_show(
    session_id: str, *, include_messages: bool = False, limit: Any = None
) -> dict[str, Any]:
    """One session's stored turns (and optionally its neutral messages)."""
    from .agent_sessions import agent_sessions_show as _impl

    return _impl(session_id, include_messages=include_messages, limit=limit)


def agent_sessions_delete(session_id: str) -> dict[str, Any]:
    """Delete one saved built-in agent session under its exclusive lock."""
    from .agent_sessions import agent_sessions_delete as _impl

    return _impl(session_id)


def _merge_file_entries(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> None:
    seen = {item["path"] for item in existing}
    for item in incoming:
        if item["path"] not in seen:
            existing.append(item)
            seen.add(item["path"])


def agent_run_task(
    task: str,
    config_path: str | None,
    model_id: str | None,
    cwd: str | None,
    *,
    session_id: str | None = None,
    continue_latest: bool = False,
) -> dict[str, Any]:
    """Run one foreground agent task and its background continuations.

    Finished turns persist into ``agent_sessions.sqlite3``. Interruption or
    exit terminates the session's background commands and subagents.
    """
    from .agent_background import run_turns_until_background_done
    from .agent_capability_tools import AgentTools
    from .agent_models import load_models_config, read_api_key
    from .agent_sessions import open_or_resume_session

    if not isinstance(task, str) or not task.strip():
        raise SnowError(
            "invalid_task_input",
            "The task text is empty.",
            next_steps=("Pass the task with --task 'TEXT'.",),
        )
    config = load_models_config(config_path)
    opened = open_or_resume_session(
        config=config,
        model_id=model_id,
        cwd=cwd,
        session_id=session_id,
        continue_latest=continue_latest,
        mode="run",
    )
    controller = opened.controller
    tools: Any = None
    all_files: list[dict[str, Any]] = []
    try:
        entry = opened.entry
        api_key = read_api_key(entry)
        root = Path(opened.cwd)
        if not root.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Workspace root {root} is not an existing directory.",
                next_steps=("Point the agent at an existing workspace directory.",),
            )
        tools = AgentTools(root, snow_ops=ServiceSnowOps(), model_config_path=config.config_path)
        session = _call_session_factory(
            _build_session,
            entry,
            tools,
            primer=tools.primer(),
            thinking=opened.thinking,
            initial_history=opened.messages,
        )

        def _commit(user_text: str, completed: dict[str, Any]) -> None:
            controller.commit_finished_turn(
                session,
                user_text=user_text,
                reply=completed["reply"],
                files=completed["files"],
                entry=entry,
                thinking=opened.thinking,
            )

        try:
            turn = asyncio.run(
                run_turns_until_background_done(
                    session=session,
                    task=task,
                    api_key=api_key,
                    consume_turn=_consume_one_turn,
                    commit_turn=_commit,
                    on_files=lambda incoming: _merge_file_entries(all_files, incoming),
                    all_files_fn=lambda: list(all_files),
                )
            )
        except KeyboardInterrupt:
            raise SnowError(
                "turn_cancelled",
                "The agent turn was cancelled before the model answered.",
                next_steps=("Run the task again, or submit a smaller one.",),
                details={"files": list(all_files)},
            ) from None
    finally:
        if tools is not None:
            tools.close()
        controller.close()
    result = {
        "session_id": controller.session_id,
        "model": {"id": entry.id, "provider": entry.provider, "model": entry.model},
        "reply": turn["reply"],
        "files": all_files,
    }
    from .agent_usage import empty_usage_dict, usage_to_dict

    snapshot = turn.get("usage")
    result["usage"] = usage_to_dict(snapshot) if snapshot is not None else empty_usage_dict()
    if opened.model_fallback_from:
        result["model_fallback_from"] = opened.model_fallback_from
    return result


def agent_run_goal(
    goal: str,
    *,
    criteria: Any,
    budget: Any,
    config_path: str | None = None,
    model_id: str | None = None,
    cwd: str | None = None,
    session_id: str | None = None,
    continue_latest: bool = False,
) -> dict[str, Any]:
    """Run one foreground goal loop (worker rounds until checks and the
    independent reviewer accept, or a budget stops it); see
    :mod:`snow_agent.core.agent_goal_service` for the contract."""
    from .agent_goal_service import agent_run_goal as _impl

    return _impl(
        goal,
        criteria=criteria,
        budget=budget,
        config_path=config_path,
        model_id=model_id,
        cwd=cwd,
        session_id=session_id,
        continue_latest=continue_latest,
        snow_ops=ServiceSnowOps(),
        build_session=lambda entry, tools, **kwargs: _call_session_factory(
            _build_session, entry, tools, **kwargs
        ),
    )


def agent_chat_launch(
    config_path: str | None,
    model_id: str | None,
    cwd: str | None,
    *,
    session_id: str | None = None,
    continue_latest: bool = False,
) -> int:
    """Pre-checked hand-off to the interactive TUI; returns its exit code."""
    from ..entrypoints import tui

    return tui.launch(
        [],
        config_path=config_path,
        model_id=model_id,
        cwd=cwd,
        session_id=session_id,
        continue_latest=continue_latest,
    )
