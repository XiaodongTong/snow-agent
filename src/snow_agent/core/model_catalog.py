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

#: Reasoning-strength suffixes that targets bake into flat model ids
#: (antigravity, cursor). Order matters only for display.
EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max", "ultra", "none")

_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)(?:-(?P<effort>" + "|".join(EFFORT_SUFFIXES) + r"))?(?P<fast>-fast)?$"
)


def split_flat_model_id(model_id: str) -> tuple[str, str | None, bool]:
    """Decompose a flat id like ``grok-4.7-high-fast`` into base/effort/fast.

    Ambiguous ids keep their full form as ``base`` (the id stays usable
    verbatim); the split is only metadata for the reasoning/fast columns.
    """
    match = _SUFFIX_RE.match(model_id)
    if not match or not match.group("base"):
        return model_id, None, False
    return (
        match.group("base"),
        match.group("effort"),
        bool(match.group("fast")),
    )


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


def parse_opencode_catalog(text: str, config_model: str | None) -> dict[str, Any]:
    """Normalize the opencode catalog; variants are the reasoning strengths.

    ``opencode run -m provider/model --variant <key>`` consumes one flat
    ``provider/model`` id plus one variant key from the model's ``variants``
    object, so a provider id is required whenever a model is specified.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for composite, data in parse_opencode_models_verbose(text).items():
        provider, _, model = composite.partition("/")
        variants = data.get("variants")
        keys = sorted(variants.keys()) if isinstance(variants, dict) else None
        groups.setdefault(provider, []).append(
            _model_entry(model, reasoning=keys)
        )
    for models in groups.values():
        models.sort(key=lambda item: item["model"])
    default: dict[str, Any] | None = None
    if config_model:
        provider, _, model = config_model.partition("/")
        default = {"provider": provider or None, "model": model}
    return {
        "agent": "opencode",
        "source": "cli-catalog",
        "source_command": "opencode models --verbose",
        "provider_mode": "required",
        "fast_supported": False,
        "providers": [
            {"provider": provider, "models": models}
            for provider, models in sorted(groups.items())
        ],
        "default": default,
        "notes": (
            "A model is selected as provider/model; the reasoning strength is"
            " the --variant key. The listing mixes the models.dev directory"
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
    """Normalize ``agent models`` (``id - label`` lines, fast/effort in ids).

    Ids are account-scoped: ``auto`` and the ``-fast`` suffixed variants are
    part of the same flat namespace, and every id passes to
    ``agent --model`` verbatim.
    """
    models = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("Available models") or " - " not in stripped:
            continue
        model_id = stripped.split(" - ", 1)[0].strip()
        if not model_id or " " in model_id:
            continue
        base, effort, fast = split_flat_model_id(model_id)
        entry = _model_entry(model_id, reasoning=[effort] if effort else None, fast=fast)
        if base != model_id:
            entry["base"] = base
        if stripped.rstrip().endswith("(current)"):
            entry["current"] = True
        models.append(entry)
    default = next(
        ({"provider": None, "model": m["model"]} for m in models if m.pop("current", False)),
        None,
    )
    return {
        "agent": "cursor",
        "source": "cli-catalog",
        "source_command": "agent models",
        "provider_mode": "none",
        "fast_supported": True,
        "providers": [{"provider": None, "models": models}],
        "default": default,
        "notes": (
            "Ids are account-scoped; reasoning strength and the fast speed"
            " tier are suffixes of the flat id. Bracket overrides"
            " (model[effort=...,fast=...]) were rejected for this account's"
            " ids; Snow composes the suffixed id instead."
        ),
    }


# ---- zcode ---------------------------------------------------------------------

ZCODE_DEFAULT_REASONING = "high"
ZCODE_PREFERRED_START_MODEL = "GLM-5.3-Flash"

_ZCODE_START_AVAILABILITY_DETAIL = {
    "available": "Active Start Plan entitlement verified via live balance query.",
    "quota_exhausted": (
        "Start Plan models are entitled, but the live balance has no remaining quota."
    ),
    "expired": "Start Plan activity has expired on this account.",
    "no_entitlement": "No active Start Plan entitlement on this account.",
    "query_failed": "Live Start Plan balance query failed; entitlement is unknown.",
    "account_unavailable": "ZCode account login or Desktop runtime is unavailable; entitlement is unknown.",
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
    """Default among usable Start Plan grants. Prefer Flash only when it is granted."""
    if not live_models:
        return None
    if ZCODE_PREFERRED_START_MODEL in live_models:
        return ZCODE_PREFERRED_START_MODEL
    return live_models[0]


def choose_zcode_coding_model(
    coding_models: list[str],
    family: str,
    plan: str,
    desktop_default: dict[str, Any] | None = None,
) -> str | None:
    """Coding Plan default: same-plan desktop choice, otherwise catalog order."""
    if not coding_models:
        return None
    expected = f"account:{family}-{plan}"
    if isinstance(desktop_default, dict):
        provider_id = desktop_default.get("provider_id")
        model_id = desktop_default.get("model_id")
        if provider_id == expected and isinstance(model_id, str) and model_id in coding_models:
            return model_id
    return coding_models[0]


def parse_zcode_catalog(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Normalize a read-only ZCode Desktop plan snapshot into the catalog shape.

    Separates version-catalog candidates, the account connection, and live
    entitlements:
    - Start Plan ``models`` are grants from live ``model:`` capabilities.
      ``known_models`` stays a candidate list and is not a support list.
    - Coding Plan lists the connected Individual or Team rule only. A missing
      rule does not borrow ordinary API template ids.
    - ``default`` follows task startup. Start Plan wins only when a grant is
      currently usable. Coding Plan then uses the same-plan desktop model when
      that id is in the catalog, otherwise catalog order.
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
        "notes": (
            "Snow selects ZCode models per task from the effective catalog and"
            " live entitlements. Start Plan is used only when the balance query"
            " confirms a usable grant (GLM-5.3-Flash first when that grant is"
            " present, otherwise the first usable grant). The connected Coding"
            " Plan then uses the desktop model for that same plan when it is in"
            " the catalog, otherwise catalog order. known_models lists catalog"
            " candidates and is not an entitlement. Task-level selection options"
            " are rejected. A pinned task keeps its model and fails if that"
            " choice is no longer valid."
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
