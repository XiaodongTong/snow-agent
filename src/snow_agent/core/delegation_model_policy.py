"""Versioned delegation model policy shared by catalog, submit and launch.

Rules live in ``delegation_model_policy.json``. Callers may pass another
mapping with the same shape; rank, ``fast`` authorization and free-model
order then change the decision without a code change. A model that the
policy does not name stays denied. Price feeds are not consulted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import SnowError

POLICY_PATH = Path(__file__).with_name("delegation_model_policy.json")

_CURSOR_NEXT = (
    "Run 'snow-agent delegate models --agent grok' and use an allowed standard id.",
    "Fast is launched only when this task explicitly requests a model whose"
    " policy allows it and the account catalog lists that id.",
)


@dataclass(frozen=True)
class PolicyDecision:
    """One allow or reject result. ``model`` is the native id to launch."""

    ok: bool
    model: str | None = None
    fast: bool = False
    code: str | None = None
    message: str = ""
    alternatives: tuple[str, ...] = ()

    def as_error(self) -> SnowError:
        listed = ", ".join(self.alternatives) if self.alternatives else "none"
        return SnowError(
            self.code or "model_policy_rejected",
            f"{self.message} Alternatives: {listed}.",
            next_steps=_CURSOR_NEXT,
            details={"alternatives": list(self.alternatives)},
        )


def load_policy() -> dict[str, Any]:
    """The policy shipped with this build."""
    return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


def zcode_key(value: str) -> str:
    """Case-folded ZCode id. Hyphens and spaces compare equal; Flash stays distinct."""
    collapsed = value.strip().lower().replace("_", " ").replace("-", " ")
    return "-".join(part for part in collapsed.split() if part)


def _split(model_id: str) -> tuple[str, str | None, bool]:
    from .model_ids import split_flat_model_id

    return split_flat_model_id(model_id)


def _cursor_rules(policy: dict[str, Any]) -> list[dict[str, Any]]:
    return list(policy["cursor"]["models"])


def _ranked_standard(policy: dict[str, Any]) -> list[dict[str, Any]]:
    ranked = [rule for rule in _cursor_rules(policy) if rule.get("standard") == "allow"]
    return sorted(ranked, key=lambda rule: int(rule.get("rank", 1000)))


def _names(rule: dict[str, Any]) -> set[str]:
    names = {str(rule["id"]).lower(), *(str(alias).lower() for alias in rule.get("aliases") or [])}
    stripped: set[str] = set()
    for name in names:
        while name.startswith("cursor-"):
            name = name[len("cursor-") :]
        stripped.add(name)
    return stripped


def identify_cursor(model_id: str, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Classify one native Cursor id, including case, ``cursor-`` aliases and suffixes."""
    rules = policy or load_policy()
    text = model_id.strip().lower()
    while text.startswith("cursor-"):
        text = text[len("cursor-") :]
    dynamic = {item.lower() for item in rules["cursor"].get("dynamic") or []}
    base, effort, fast = _split(text)
    if text in dynamic or base in dynamic:
        return {
            "id": text, "base": base, "effort": effort, "fast": fast,
            "dynamic": True, "rule": None,
        }
    rule = next((item for item in _cursor_rules(rules) if base in _names(item)), None)
    return {
        "id": text, "base": base, "effort": effort, "fast": fast,
        "dynamic": False, "rule": rule,
    }


def compose_cursor_model_id(model: str, reasoning: str | None, fast: bool) -> str:
    """Join a base id with reasoning and fast suffixes, rejecting conflicts."""
    base, effort, already_fast = _split(model) if model else ("", None, False)
    if effort:
        conflict = []
        if reasoning and reasoning != effort:
            conflict.append(f"reasoning {reasoning!r}")
        if fast and not already_fast:
            conflict.append("--fast")
        if conflict:
            raise SnowError(
                "agent_model_invalid",
                f"model {model!r} already pins {' and '.join(conflict)}; pass the"
                f" base id {base!r} without the suffix instead",
            )
        return model
    composed = model
    if reasoning:
        composed = f"{composed}-{reasoning}"
    if fast:
        composed = f"{composed}-fast"
    return composed


def _catalog_hit(wanted: str, catalog_ids: list[str]) -> str | None:
    key = wanted.strip().lower()
    for item in catalog_ids:
        if isinstance(item, str) and item.strip().lower() == key:
            return item
    return None


def _matching_standards(
    rule: dict[str, Any], catalog_ids: list[str], policy: dict[str, Any]
) -> list[str]:
    found = []
    for item in catalog_ids:
        ident = identify_cursor(item, policy)
        if (
            ident["rule"]
            and ident["rule"]["id"] == rule["id"]
            and not ident["fast"]
            and ident["rule"].get("standard") == "allow"
        ):
            found.append(item)
    return found


def pick_standard(
    rule: dict[str, Any],
    catalog_ids: list[str],
    policy: dict[str, Any],
    prefer_effort: str | None,
) -> str | None:
    """One standard-tier id. Prefer the requested effort, then the bare id."""
    found = _matching_standards(rule, catalog_ids, policy)
    if prefer_effort:
        for item in found:
            if identify_cursor(item, policy)["effort"] == prefer_effort:
                return item
    for item in found:
        if identify_cursor(item, policy)["effort"] is None:
            return item
    return found[0] if found else None


def available_standards(catalog_ids: list[str], policy: dict[str, Any] | None = None) -> list[str]:
    rules = policy or load_policy()
    chosen = []
    for rule in _ranked_standard(rules):
        picked = pick_standard(rule, catalog_ids, rules, None)
        if picked:
            chosen.append(picked)
    return chosen


def _reject(
    message: str, alternatives: list[str], *, code: str, fast: bool = False
) -> PolicyDecision:
    return PolicyDecision(
        False,
        fast=fast,
        code=code,
        message=message,
        alternatives=tuple(alternatives),
    )


def structural_cursor(
    composed: str, policy: dict[str, Any] | None = None, *, request_fast: bool = False
) -> PolicyDecision:
    """Policy check that does not need the account catalog."""
    rules = policy or load_policy()
    ident = identify_cursor(composed, rules)
    approved = [rule["id"] for rule in _ranked_standard(rules)]
    fast = request_fast or bool(ident["fast"])
    if ident["dynamic"]:
        return _reject(
            f"{composed} is dynamic routing and is not a delegation candidate.",
            approved,
            code="model_policy_rejected",
            fast=fast,
        )
    rule = ident["rule"]
    if rule is None:
        return _reject(
            f"{composed} is not an approved delegation model.",
            approved,
            code="model_policy_rejected",
            fast=fast,
        )
    if rule.get("standard") == "deny" and rule.get("fast") == "deny":
        return _reject(
            f"{rule['id']} and every variant are denied.",
            approved,
            code="model_policy_rejected",
            fast=fast,
        )
    if fast and rule.get("fast") not in ("explicit", "allow"):
        return _reject(
            f"{rule['id']} fast tier is not allowed.",
            approved,
            code="model_policy_rejected",
            fast=True,
        )
    if not fast and rule.get("standard") != "allow":
        return _reject(
            f"{rule['id']} standard tier is not allowed.",
            approved,
            code="model_policy_rejected",
        )
    return PolicyDecision(True, model=composed, fast=fast)


def reject_cursor_submission(selection: Any) -> None:
    """Reject a forbidden explicit Grok Build model before a task is stored."""
    if not getattr(selection, "model", None):
        return
    # Effort is separate in Grok Build. The legacy adapter composes and
    # checks its final id against the account catalog at launch.
    decision = structural_cursor(selection.model, request_fast=selection.fast)
    if not decision.ok:
        raise decision.as_error()


def decide_cursor_explicit(
    composed: str, catalog_ids: list[str], policy: dict[str, Any] | None = None
) -> PolicyDecision:
    """Explicit request plus account membership. Does not substitute another model."""
    rules = policy or load_policy()
    structural = structural_cursor(composed, rules)
    alternatives = available_standards(catalog_ids, rules)
    if not structural.ok:
        return PolicyDecision(
            False,
            fast=structural.fast,
            code=structural.code,
            message=structural.message,
            alternatives=tuple(alternatives) or structural.alternatives,
        )
    hit = _catalog_hit(composed, catalog_ids)
    if hit is None:
        return _reject(
            f"model {composed!r} is not in the account catalog.",
            alternatives,
            code="agent_model_invalid",
            fast=structural.fast,
        )
    return PolicyDecision(True, model=hit, fast=structural.fast)


def decide_cursor_auto(
    native_current: str | None,
    catalog_ids: list[str],
    policy: dict[str, Any] | None = None,
) -> PolicyDecision:
    """Launch id when the task did not name a model.

    A compliant standard current id is kept. Fast on an allowed model drops
    to that model's standard id; the native default is not a fast grant.
    Denied, dynamic, unknown or missing current ids use policy rank.
    """
    rules = policy or load_policy()
    alternatives = available_standards(catalog_ids, rules)
    if native_current:
        ident = identify_cursor(native_current, rules)
        rule = ident["rule"]
        native = _catalog_hit(native_current, catalog_ids)
        if (
            rule
            and not ident["dynamic"]
            and not ident["fast"]
            and rule.get("standard") == "allow"
            and native
        ):
            return PolicyDecision(True, model=native)
        if rule and not ident["dynamic"] and ident["fast"] and rule.get("standard") == "allow":
            picked = pick_standard(rule, catalog_ids, rules, ident["effort"])
            if picked:
                return PolicyDecision(True, model=picked)
    for rule in _ranked_standard(rules):
        picked = pick_standard(rule, catalog_ids, rules, None)
        if picked:
            return PolicyDecision(True, model=picked)
    return _reject(
        "No compliant Grok Build standard model is available on this account.",
        alternatives,
        code="model_policy_rejected",
    )


def apply_cursor_catalog(
    parsed: dict[str, Any], policy: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Mark native rows and replace ``default`` with the launch choice."""
    rules = policy or load_policy()
    native = parsed.get("default")
    parsed["native_default"] = native
    parsed["policy_version"] = rules.get("version")
    models = parsed["providers"][0]["models"]
    for entry in models:
        ident = identify_cursor(str(entry["model"]), rules)
        if ident["dynamic"] or ident["rule"] is None:
            label = "deny"
        elif ident["fast"]:
            label = "explicit" if ident["rule"].get("fast") == "explicit" else (
                "allow" if ident["rule"].get("fast") == "allow" else "deny"
            )
        else:
            label = "allow" if ident["rule"].get("standard") == "allow" else "deny"
        entry["policy"] = label
        entry["allowed"] = label in ("allow", "explicit")
    native_id = native.get("model") if isinstance(native, dict) else None
    if not isinstance(native_id, str):
        native_id = None
    decision = decide_cursor_auto(native_id, [str(entry["model"]) for entry in models], rules)
    if decision.ok and decision.model:
        parsed["default"] = {"provider": None, "model": decision.model}
    else:
        parsed["default"] = {
            "provider": None,
            "model": None,
            "status": "unavailable",
            "availability": "no_compliant_model",
        }
    note = (
        f" Delegation policy v{rules.get('version')} keeps a compliant standard"
        " current model, drops fast on an allowed model to that model's standard"
        " id, then prefers the ranked standard models. Auto and unapproved ids"
        " stay denied."
    )
    if native_id and decision.model and native_id != decision.model:
        note += f" Native current {native_id} is not the launch default."
    parsed["notes"] = (parsed.get("notes") or "") + note
    return parsed


def zcode_compliant(model_id: str, plan: str, policy: dict[str, Any] | None = None) -> bool:
    rules = policy or load_policy()
    denied = {zcode_key(item) for item in rules["zcode"].get("deny_exact") or []}
    if zcode_key(model_id) in denied:
        return False
    plan_rule = (rules["zcode"].get("plans") or {}).get(plan) or {}
    if "allow" in plan_rule:
        return zcode_key(model_id) in {zcode_key(item) for item in plan_rule["allow"]}
    if plan == "start-plan":
        return zcode_key(model_id) in {zcode_key(item) for item in plan_rule.get("rank") or []}
    return True


def zcode_policy_label(model_id: str, plan: str, policy: dict[str, Any] | None = None) -> str:
    return "allow" if zcode_compliant(model_id, plan, policy) else "deny"


def _find_native(wanted: str, models: list[str]) -> str | None:
    key = zcode_key(wanted)
    for item in models:
        if zcode_key(item) == key:
            return item
    return None


def _pinned_rejected(model: str, plan: str, alternatives: list[str]) -> SnowError:
    listed = ", ".join(alternatives) if alternatives else "none"
    return SnowError(
        "model_policy_rejected",
        f"Pinned model {model} is not allowed for {plan}. Alternatives: {listed}.",
        next_steps=(
            "Submit a new task. A pinned model that the policy denies is not replaced.",
        ),
        details={"alternatives": alternatives, "model": model, "plan": plan},
    )


def _ranked_live(live: list[str], rules: dict[str, Any]) -> list[str]:
    rank = (rules["zcode"].get("plans") or {}).get("start-plan", {}).get("rank") or []
    chosen = []
    for wanted in rank:
        native = _find_native(str(wanted), live)
        if native and zcode_compliant(native, "start-plan", rules):
            chosen.append(native)
    return chosen


def choose_zcode_free(
    live_models: list[str],
    policy: dict[str, Any] | None = None,
    pinned: str | None = None,
) -> str | None:
    """Highest ranked live grant. Catalog presence alone is not a grant."""
    rules = policy or load_policy()
    live = [item for item in live_models if isinstance(item, str) and item.strip()]
    if pinned:
        native = _find_native(pinned, live)
        if native is None:
            return None
        if not zcode_compliant(native, "start-plan", rules):
            raise _pinned_rejected(native, "start-plan", _ranked_live(live, rules))
        return native
    ranked = _ranked_live(live, rules)
    return ranked[0] if ranked else None


def choose_zcode_plan(
    models: list[str],
    family: str,
    plan: str,
    desktop: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
    pinned: str | None = None,
) -> str | None:
    """Coding-plan choice. ``prefer`` replaces desktop order; otherwise desktop then catalog."""
    rules = policy or load_policy()
    listed = [item for item in models if isinstance(item, str) and item.strip()]
    compliant = [item for item in listed if zcode_compliant(item, plan, rules)]
    if pinned:
        native = _find_native(pinned, listed)
        if native is None:
            return None
        if not zcode_compliant(native, plan, rules):
            raise _pinned_rejected(native, plan, compliant)
        return native
    plan_rule = (rules["zcode"].get("plans") or {}).get(plan) or {}
    if plan_rule.get("prefer"):
        for wanted in plan_rule["prefer"]:
            native = _find_native(str(wanted), compliant)
            if native:
                return native
        return None
    if isinstance(desktop, dict):
        provider = desktop.get("provider_id")
        model_id = desktop.get("model_id")
        if provider == f"account:{family}-{plan}" and isinstance(model_id, str):
            native = _find_native(model_id, compliant)
            if native:
                return native
    return compliant[0] if compliant else None


def annotate_zcode_group(
    group: dict[str, Any], plan: str, policy: dict[str, Any] | None = None
) -> None:
    """Mark each native row and list the Snow-allowed subset."""
    rules = policy or load_policy()
    native: list[str] = []
    allowed: list[str] = []
    for entry in group.get("models") or []:
        model_id = str(entry.get("model") or "")
        label = zcode_policy_label(model_id, plan, rules)
        entry["policy"] = label
        entry["allowed"] = label == "allow"
        if model_id:
            native.append(model_id)
            if entry["allowed"]:
                allowed.append(model_id)
    group["native_models"] = native
    group["allowed_models"] = allowed
    group["policy_version"] = rules.get("version")
