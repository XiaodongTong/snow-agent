"""Parsers and builders for delegation target model catalogs.

Each delegation target exposes its provider / model / thinking-strength
directory through a different native surface; the ``catalog()`` function in
every adapter module collects the raw data on the execution device and
normalizes it through the parsers below into one shape:

``{agent, source, source_command, provider_mode, fast_supported, providers,
default, notes}`` where ``providers`` lists ``{provider, models}`` groups and
every model entry carries ``{model, reasoning, default_reasoning, fast}`` plus
whatever pass-through identifier the target's own CLI consumes (``model`` is
always the value to hand to the target).

Parsers are pure: tests feed them recorded native output.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .model_ids import split_flat_model_id


def _model_entry(
    model: str,
    *,
    reasoning: list[str] | None = None,
    default_reasoning: str | None = None,
    fast: bool = False,
    base: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"model": model, "fast": fast}
    if reasoning is not None:
        entry["reasoning"] = reasoning
    if default_reasoning is not None:
        entry["default_reasoning"] = default_reasoning
    if base is not None and base != model:
        entry["base"] = base
    return entry


# ---- codex ---------------------------------------------------------------------


def parse_codex_catalog(payload: dict[str, Any], config: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize ``codex debug models`` JSON plus the parsed config.toml.

    The catalog is the account's model directory: one provider group, flat
    ``slug`` ids usable with ``-m``, per-model reasoning levels and the fast
    speed tier flag. The default comes from the user config, which is what
    the CLI uses when ``-m`` is omitted.
    """
    models = []
    for item in payload.get("models") or []:
        if not isinstance(item, dict) or not item.get("slug"):
            continue
        if item.get("visibility") not in (None, "list"):
            continue  # hidden entries are not selectable in the picker
        levels = [
            level.get("effort")
            for level in item.get("supported_reasoning_levels") or []
            if isinstance(level, dict) and level.get("effort")
        ]
        fast = bool(item.get("additional_speed_tiers"))
        models.append(
            _model_entry(
                str(item["slug"]),
                reasoning=levels or None,
                default_reasoning=item.get("default_reasoning_level"),
                fast=fast,
            )
        )
    config = config or {}
    default: dict[str, Any] | None = None
    if config.get("model"):
        default = {
            "provider": config.get("model_provider"),
            "model": str(config["model"]),
            "reasoning": config.get("model_reasoning_effort"),
        }
    return {
        "agent": "codex",
        "source": "cli-catalog",
        "source_command": "codex debug models",
        "provider_mode": "optional",
        "fast_supported": True,
        "providers": [{"provider": None, "models": models}],
        "default": default,
        "notes": (
            "Provider ids come from the user config's [model_providers.*]"
            " tables and are passed through with -c model_provider=...;"
            " the built-in account catalog needs none."
        ),
    }


# ---- opencode ---------------------------------------------------------------------


def parse_opencode_models_verbose(text: str) -> dict[str, dict[str, Any]]:
    """Parse ``opencode models --verbose`` (header line + pretty JSON blocks).

    Returns ``{provider/model: {variants: [keys], ...metadata}}``. Each model
    is one ``provider/model`` header line followed by one pretty-printed JSON
    object whose opening brace is not indented, so headers are recognized by
    their ``provider/model`` shape and the block ends when the accumulated
    buffer parses completely.
    """
    entries: dict[str, dict[str, Any]] = {}
    decoder = json.JSONDecoder()
    header_re = re.compile(r"^[\w.-]+/[\w.-]+$")
    header: str | None = None
    buffer = ""

    def flush() -> None:
        nonlocal buffer
        if header is None or not buffer.strip():
            buffer = ""
            return
        try:
            data, _ = decoder.raw_decode(buffer)
            if isinstance(data, dict):
                entries[header] = data
        except json.JSONDecodeError:
            pass
        buffer = ""

    for line in text.splitlines() + [""]:
        if header_re.match(line.strip()) and not line.startswith(("Available models", "Tip:")):
            flush()
            header = line.strip()
            continue
        if header is None or not line.strip():
            continue
        buffer += line + "\n"
        try:
            data, end = decoder.raw_decode(buffer)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            entries[header] = data
        header = None
        buffer = ""
    flush()
    return entries


def parse_opencode_listing(text: str) -> list[str]:
    """The ``provider/model`` ids of ``opencode models``, one per line."""
    ids: list[str] = []
    for line in text.splitlines():
        tokens = line.split()
        if tokens and re.fullmatch(r"[\w.-]+/[\w.-]+", tokens[0]):
            ids.append(tokens[0])
    return ids


def parse_opencode_model_list(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Variant keys per ``provider/model`` from ``opencode api model.list``.

    The native payload carries provider settings including credentials;
    only the ids and the variant keys survive here.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    entries: dict[str, dict[str, Any]] = {}
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        provider, model = item.get("providerID"), item.get("id")
        if not isinstance(provider, str) or not isinstance(model, str):
            continue
        keys = [
            variant["id"]
            for variant in item.get("variants") or []
            if isinstance(variant, dict) and isinstance(variant.get("id"), str)
        ]
        entries[f"{provider}/{model}"] = {"variants": keys}
    return entries


def opencode_default(composite: str) -> dict[str, Any]:
    """The default-model block of one ``provider/model`` id."""
    provider, _, model = composite.partition("/")
    return {"provider": provider or None, "model": model}


def build_opencode_catalog(
    entries: dict[str, dict[str, Any]],
    default: dict[str, Any] | None,
    *,
    source_command: str,
) -> dict[str, Any]:
    """Normalize the opencode catalog; variants are the reasoning strengths.

    ``entries`` maps each ``provider/model`` to its ``variants`` object (or
    list of variant keys). A model is passed to ``-m`` as that flat id and
    its reasoning strength is one variant key, so a provider id is required
    whenever a model is specified.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for composite, data in entries.items():
        provider, _, model = composite.partition("/")
        variants = data.get("variants")
        if isinstance(variants, dict):
            keys = sorted(str(key) for key in variants)
        else:
            keys = sorted(str(key) for key in variants or [])
        groups.setdefault(provider, []).append(_model_entry(model, reasoning=keys))
    for models in groups.values():
        models.sort(key=lambda item: item["model"])
    return {
        "agent": "opencode",
        "source": "cli-catalog",
        "source_command": source_command,
        "provider_mode": "required",
        "fast_supported": False,
        "providers": [
            {"provider": provider, "models": models}
            for provider, models in sorted(groups.items())
        ],
        "default": default,
        "notes": (
            "A model is selected as provider/model; the reasoning strength is"
            " one of its variant keys. The listing mixes the models.dev directory"
            " with credential and user-config providers, so its composition"
            " follows the device's configuration."
        ),
    }


# ---- antigravity ---------------------------------------------------------------------


def parse_antigravity_catalog(text: str) -> dict[str, Any]:
    """Normalize ``agy models`` (``id<TAB>label`` lines, effort in the id).

    Every listed id is passed to ``agy --model`` verbatim; a bare ``--effort``
    level composes with a base id on the native side, so ids keep their
    parsed ``base``/``reasoning`` metadata.
    """
    models = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line or "\t" not in line or line.endswith("..."):
            continue
        model_id = line.split("\t", 1)[0].strip()
        if not model_id or " " in model_id:
            continue
        base, effort, _fast = split_flat_model_id(model_id)
        models.append(_model_entry(model_id, reasoning=[effort] if effort else None, base=base))
    return {
        "agent": "antigravity",
        "source": "cli-catalog",
        "source_command": "agy models",
        "provider_mode": "none",
        "fast_supported": False,
        "providers": [{"provider": None, "models": models}],
        "default": None,
        "notes": (
            "The account's model picker defines the default; a bare --effort"
            " composes with a base model id on the native side."
        ),
    }


# ---- claude-code ---------------------------------------------------------------------


def claude_static_catalog(default_model: str | None) -> dict[str, Any]:
    """The verified static surface of ``claude -p`` (no headless catalog).

    ``--model`` takes the documented aliases or any full model name the
    auth backend resolves, ``--effort`` the fixed level ladder; which
    concrete models the account may use is decided by the configured auth
    backend, so nothing here claims account availability.
    """
    aliases = ["fable", "opus", "sonnet", "haiku"]
    levels = ["low", "medium", "high", "xhigh", "max"]
    return {
        "agent": "claude-code",
        "source": "static-help",
        "source_command": None,
        "provider_mode": "none",
        "fast_supported": False,
        "providers": [
            {
                "provider": None,
                "models": [
                    _model_entry(alias, reasoning=list(levels)) for alias in aliases
                ],
            }
        ],
        "default": (
            {"provider": None, "model": default_model, "reasoning": None}
            if default_model
            else None
        ),
        "notes": (
            "Full model names pass through to the configured auth backend;"
            " account-available models are not programmatically enumerable,"
            " and the result JSON of a round records the model actually used."
        ),
    }


# ---- cursor ---------------------------------------------------------------------


def parse_cursor_catalog(text: str) -> dict[str, Any]:
    """Normalize Grok Build bullets and legacy Cursor ``id - label`` rows."""
    models = []
    native_default = None
    current = None
    marked_default = None
    has_bullets = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Default model:"):
            native_default = stripped.removeprefix("Default model:").strip() or None
            continue
        bullet = re.fullmatch(r"[-*]\s+(\S+)(?:\s+\(default\))?", stripped)
        if bullet:
            model_id = bullet[1]
            has_bullets = True
        elif " - " in stripped:
            model_id = stripped.split(" - ", 1)[0].strip()
        else:
            continue
        if not re.fullmatch(r"\S+", model_id):
            continue
        base, effort, fast = split_flat_model_id(model_id)
        models.append(
            _model_entry(model_id, reasoning=[effort] if effort else None, fast=fast, base=base)
        )
        if stripped.endswith("(current)"):
            current = model_id
        elif stripped.endswith("(default)"):
            marked_default = model_id
    default = native_default or current or marked_default
    return _apply_cursor_policy({
        "agent": "cursor",
        "source": "cli-catalog",
        "source_command": "grok models" if has_bullets else "cursor-agent models",
        "provider_mode": "none",
        "fast_supported": any(model["fast"] for model in models),
        "providers": [{"provider": None, "models": models}],
        "default": {"provider": None, "model": default} if default else None,
        "notes": (
            "Grok Build takes reasoning effort separately. Fast requires a listed"
            " and policy-approved fast id."
            if has_bullets
            else "This legacy catalog encodes reasoning strength and fast as model-id suffixes."
        ),
    })


def _apply_cursor_policy(parsed: dict[str, Any]) -> dict[str, Any]:
    from .delegation_model_policy import apply_cursor_catalog

    return apply_cursor_catalog(parsed)


# ---- zcode ---------------------------------------------------------------------

ZCODE_DEFAULT_REASONING = "high"

_ZCODE_START_AVAILABILITY_DETAIL = {
    "available": "Active Start Plan entitlement verified via live balance query.",
    "quota_exhausted": (
        "Start Plan models are entitled, but the live balance has no remaining quota."
    ),
    "expired": "Start Plan activity has expired on this account.",
    "no_entitlement": "No active Start Plan entitlement on this account.",
    "query_failed": "Live Start Plan balance query failed; entitlement is unknown.",
    "account_unavailable": (
        "ZCode account login or Desktop runtime is unavailable; entitlement is unknown."
    ),
}

_ZCODE_CATALOG_SOURCE = {
    "effective": "effective-catalog",
    "bundled": "bundled-catalog",
    "override": "override-catalog",
}


def _dedupe_strings(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        value = item.strip()
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def choose_zcode_start_model(live_models: list[str]) -> str | None:
    """Highest policy-ranked usable Start Plan grant. Other grants are not defaults."""
    from .delegation_model_policy import choose_zcode_free

    return choose_zcode_free(live_models)


def choose_zcode_coding_model(
    coding_models: list[str],
    family: str,
    plan: str,
    desktop_default: dict[str, Any] | None = None,
) -> str | None:
    """Policy order for a connected Coding Plan. Denied ids are not selected."""
    from .delegation_model_policy import choose_zcode_plan

    return choose_zcode_plan(coding_models, family, plan, desktop_default)


def parse_zcode_catalog(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Normalize a read-only ZCode Desktop plan snapshot into the catalog shape.

    Separates version-catalog candidates, the account connection, and live
    entitlements:
    - Start Plan ``models`` are grants from live ``model:`` capabilities.
      ``known_models`` stays a candidate list and is not a support list.
    - Coding Plan lists the connected Individual or Team rule only. A missing
      rule does not borrow ordinary API template ids.
    - ``default`` follows task startup and ``delegation_model_policy.json``.
      Start Plan wins only when a ranked grant is currently usable. Individual
      Coding Plan then prefers its allow list. Team Coding Plan drops the
      exact GLM-5.3 ban and then uses the same-plan desktop model when that
      id is still compliant, otherwise catalog order.
    """
    family = "zai" if snapshot.get("family") == "zai" else "bigmodel"
    account_status = str(snapshot.get("account_status") or "account_unavailable")
    logged_in = account_status == "logged_in"

    builtin = snapshot.get("builtin") if isinstance(snapshot.get("builtin"), dict) else {}
    start_known = _dedupe_strings(builtin.get("start_plan_models"))
    individual_known = _dedupe_strings(builtin.get("individual_coding_plan_models"))
    team_known = _dedupe_strings(builtin.get("team_coding_plan_models"))
    builtin_meta = (
        snapshot.get("builtin_catalog")
        if isinstance(snapshot.get("builtin_catalog"), dict)
        else {}
    )
    builtin_source = (
        builtin_meta.get("source") if isinstance(builtin_meta.get("source"), str) else None
    )
    builtin_revision = builtin_meta.get("revision")
    if isinstance(builtin_revision, bool) or not isinstance(builtin_revision, int):
        builtin_revision = None
    catalog_source_label = _ZCODE_CATALOG_SOURCE.get(builtin_source or "", "builtin-catalog")
    catalog_phrase = {
        "effective": "the effective ZCode catalog",
        "bundled": "the installed ZCode catalog",
        "override": "the explicitly configured ZCode catalog",
    }.get(builtin_source or "", "the ZCode catalog")

    conn = snapshot.get("connection") if isinstance(snapshot.get("connection"), dict) else {}
    conn_kind = conn.get("kind") if isinstance(conn.get("kind"), str) else None
    conn_status = str(conn.get("status") or "connection_missing")
    conn_connected = bool(conn.get("connected")) and conn_status == "connected"

    desktop_default = (
        snapshot.get("desktop_default")
        if isinstance(snapshot.get("desktop_default"), dict)
        else None
    )
    desktop_reasoning = (
        desktop_default.get("reasoning")
        if isinstance(desktop_default, dict)
        and isinstance(desktop_default.get("reasoning"), str)
        and desktop_default["reasoning"].strip()
        else None
    )

    sp = snapshot.get("start_plan") if isinstance(snapshot.get("start_plan"), dict) else {}
    sp_status = str(sp.get("status") or "account_unavailable")
    if sp_status not in _ZCODE_START_AVAILABILITY_DETAIL:
        sp_status = "account_unavailable"
    authorized = _dedupe_strings(sp.get("models")) if isinstance(sp.get("models"), list) else []
    usable_field = sp.get("usable_models")
    usable = _dedupe_strings(usable_field) if isinstance(usable_field, list) else None
    if sp_status == "available":
        if usable is None:
            usable = list(authorized)
        if not authorized and not usable:
            sp_status = "no_entitlement"
            authorized = []
            usable = []
        elif not usable:
            sp_status = "quota_exhausted"
            authorized = authorized or list(usable)
    elif sp_status == "quota_exhausted":
        usable = []
        if not authorized:
            sp_status = "no_entitlement"
    else:
        authorized = []
        usable = []
    usable_set = set(usable or [])
    sp_reason = sp.get("reason") if isinstance(sp.get("reason"), str) else None

    start_live_checked = sp_status in ("available", "quota_exhausted", "expired", "no_entitlement")
    start_provider_id = f"account:{family}-start-plan"
    start_detail = _ZCODE_START_AVAILABILITY_DETAIL[sp_status]
    refresh_at = sp.get("quota_refreshes_at")
    if (
        isinstance(refresh_at, (int, float))
        and not isinstance(refresh_at, bool)
        and sp_status == "quota_exhausted"
    ):
        start_detail += f" Quota refresh evidence: {refresh_at}."
    if sp_status == "account_unavailable" and sp_reason == "not_logged_in":
        start_detail = "ZCode account is not logged in; Start Plan entitlement is unknown."
    elif sp_status == "account_unavailable" and sp_reason == "family_mismatch":
        start_detail = (
            f"Logged-in ZCode account does not match the selected {family!r} family;"
            " Start Plan entitlement is unknown."
        )
    elif sp_status == "account_unavailable" and sp_reason == "missing_jwt":
        start_detail = "ZCode account token is unavailable; Start Plan entitlement is unknown."

    start_group: dict[str, Any] = {
        "provider": start_provider_id,
        "plan": "start-plan",
        "label": "Start Plan",
        "source": "live-entitlement" if start_live_checked else catalog_source_label,
        "availability": sp_status,
        "availability_detail": start_detail,
        "models": [
            _start_model_entry(model_id, usable=model_id in usable_set)
            for model_id in authorized
        ],
        "known_models": start_known,
    }

    # Coding Plan candidates follow the connected plan's own rule. They are
    # listed as models only once that connection exists; otherwise they stay
    # in known_models and are not treated as authorized.
    if conn_kind == "team-coding-plan":
        coding_plan = "team-coding-plan"
        coding_label = "Coding Plan (Team)"
        coding_provider_id = f"account:{family}-team-coding-plan"
        coding_candidates = team_known
    elif conn_kind == "individual-coding-plan":
        coding_plan = "individual-coding-plan"
        coding_label = "Coding Plan (Individual)"
        coding_provider_id = f"account:{family}-individual-coding-plan"
        coding_candidates = individual_known
    else:
        coding_plan = "coding-plan"
        coding_label = "Coding Plan"
        coding_provider_id = f"account:{family}-coding-plan"
        coding_candidates = individual_known or team_known
    coding_models = list(coding_candidates) if conn_connected else []

    if conn_connected and logged_in:
        coding_availability = "connected"
        coding_detail = (
            f"Connected {coding_label} for {family}; model ids are candidates"
            f" from {catalog_phrase} (live quota is not probed)."
        )
    elif conn_connected and not logged_in:
        coding_availability = "account_unavailable"
        coding_detail = (
            f"{coding_label} is configured for {family}, but the account is not"
            f" logged in; candidates come from {catalog_phrase}."
        )
    elif conn_status == "connection_incomplete":
        coding_availability = "connection_incomplete"
        coding_detail = (
            "Team Coding Plan connection is missing organization or project"
            f" details; candidates from {catalog_phrase} are not authorized."
        )
    elif conn_status == "unsupported_connection":
        coding_availability = "unsupported_connection"
        coding_detail = (
            f"Selected connection {conn_kind!r} is not a supported Coding Plan;"
            " catalog candidates are not authorized."
        )
    else:
        coding_availability = "connection_missing"
        coding_detail = (
            f"No Coding Plan connection is selected for {family}; catalog"
            " candidates are not authorized."
        )

    coding_group: dict[str, Any] = {
        "provider": coding_provider_id,
        "plan": coding_plan,
        "label": coding_label,
        "source": catalog_source_label,
        "availability": coding_availability,
        "availability_detail": coding_detail,
        "models": [
            _model_entry(
                model_id,
                reasoning=[ZCODE_DEFAULT_REASONING],
                default_reasoning=ZCODE_DEFAULT_REASONING,
            )
            for model_id in coding_models
        ],
        "known_models": list(coding_candidates),
    }

    coding_default_model = (
        choose_zcode_coding_model(coding_candidates, family, coding_plan, desktop_default)
        if conn_connected
        else None
    )
    same_plan_desktop = (
        isinstance(desktop_default, dict)
        and desktop_default.get("provider_id") == coding_provider_id
        and desktop_default.get("model_id") == coding_default_model
    )
    coding_reasoning = (
        desktop_reasoning if same_plan_desktop and desktop_reasoning else ZCODE_DEFAULT_REASONING
    )
    chosen_start = (
        choose_zcode_start_model(list(usable or [])) if sp_status == "available" else None
    )

    if chosen_start:
        default: dict[str, Any] = {
            "plan": "start-plan",
            "label": "Start Plan",
            "provider": start_provider_id,
            "model": chosen_start,
            "reasoning": ZCODE_DEFAULT_REASONING,
            "status": "confirmed",
            "availability": "available",
        }
    elif logged_in and coding_availability == "connected" and coding_default_model:
        default = {
            "plan": coding_plan,
            "label": coding_label,
            "provider": coding_provider_id,
            "model": coding_default_model,
            "reasoning": coding_reasoning,
            "status": "confirmed",
            "availability": "connected",
        }
    elif logged_in and coding_availability == "connected" and coding_models:
        default = {
            "plan": coding_plan,
            "label": coding_label,
            "provider": coding_provider_id,
            "model": None,
            "reasoning": ZCODE_DEFAULT_REASONING,
            "status": "unavailable",
            "availability": "no_compliant_model",
        }
    elif sp_status in ("query_failed", "account_unavailable"):
        default = {
            "plan": "start-plan",
            "label": "Start Plan",
            "provider": start_provider_id,
            "model": None,
            "reasoning": ZCODE_DEFAULT_REASONING,
            "status": "unknown",
            "availability": sp_status,
        }
    else:
        default = {
            "plan": "start-plan",
            "label": "Start Plan",
            "provider": start_provider_id,
            "model": None,
            "reasoning": ZCODE_DEFAULT_REASONING,
            "status": "unavailable",
            "availability": "no_usable_plan",
        }

    from .delegation_model_policy import annotate_zcode_group, load_policy

    annotate_zcode_group(start_group, "start-plan")
    annotate_zcode_group(coding_group, coding_plan if conn_connected else "coding-plan")
    policy_version = load_policy().get("version")

    parsed = {
        "agent": "zcode",
        "source": "account-plan" if start_live_checked else "builtin-catalog",
        "source_command": None,
        "provider_mode": "none",
        "fast_supported": False,
        "account": {
            "family": family,
            "status": account_status,
            "coding_plan_connection": conn_kind if conn_connected else None,
            "coding_plan_status": coding_availability,
        },
        "providers": [start_group, coding_group],
        "default": default,
        "policy_version": policy_version,
        "notes": (
            "Snow selects ZCode models from delegation_model_policy.json."
            " Start Plan uses only live grants that the policy ranks, in that"
            " order. Individual Coding Plan prefers its allow list. Team Coding"
            " Plan keeps desktop-then-catalog order after the exact GLM-5.3 ban."
            " known_models are catalog candidates, not entitlements. native_models"
            " are the account-visible rows; allowed_models are the Snow subset;"
            " default is the launch choice. A pinned model that is no longer"
            " compliant fails instead of being replaced."
        ),
    }
    if builtin_source:
        parsed["builtin_catalog"] = {"source": builtin_source, "revision": builtin_revision}
    return parsed


def _start_model_entry(model_id: str, *, usable: bool) -> dict[str, Any]:
    entry = _model_entry(
        model_id,
        reasoning=[ZCODE_DEFAULT_REASONING],
        default_reasoning=ZCODE_DEFAULT_REASONING,
    )
    if not usable:
        entry["usable"] = False
    return entry


def zcode_catalog(snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Normalize ZCode plan models from a read-only snapshot (or empty fallback)."""
    return parse_zcode_catalog(snapshot or {})
