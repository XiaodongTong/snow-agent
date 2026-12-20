"""Discovery, private settings and typed System One decisions."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import yaml

from .agent_models import ModelEntry, read_api_key
from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml, locked_yaml
from .errors import SnowError
from .provider_models import list_endpoint_models


@dataclass(frozen=True)
class DecisionProvider:
    name: str
    url: str

    def accepts(self, entry: ModelEntry) -> bool:
        return entry.base_url.rstrip("/") == self.url + "/openai/v1"


PROVIDERS = {
    "opencode-go": DecisionProvider("OpenCode Go", "https://opencode.ai/inference/go"),
    "opencode": DecisionProvider("OpenCode", "https://opencode.ai/inference"),
}


@dataclass(frozen=True)
class DecisionKey:
    api_key: str = field(default="", repr=False)
    key_from: str = ""

    def resolve(self, provider: str, entries: tuple[ModelEntry, ...]) -> str:
        if self.api_key:
            return self.api_key
        for entry in entries:
            if entry.id == self.key_from and PROVIDERS[provider].accepts(entry):
                return read_api_key(entry)
        raise SnowError("decision_key_unavailable", "Enter a new API key for this provider.")


@dataclass(frozen=True)
class DecisionModel:
    provider: str
    model: str
    key: DecisionKey

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.model}"


def decision_path() -> Path:
    return resolve_config_dir(None) / "decision_model.yaml"


def _valid(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and value == value.strip()


def load_decision_model() -> DecisionModel | None:
    try:
        raw = yaml.safe_load(decision_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, yaml.YAMLError) as err:
        raise SnowError("decision_config_invalid", "Cannot read decision settings.") from err
    if isinstance(raw, dict) and raw.get("protocol") == "systemone":
        provider, model = raw.get("provider"), raw.get("model")
        key, ref = raw.get("api_key", ""), raw.get("key_from", "")
        if (
            _valid(provider) and provider in PROVIDERS and _valid(model)
            and ((_valid(key) and ref == "") or (_valid(ref) and key == ""))
        ):
            return DecisionModel(provider, model, DecisionKey(key, ref))
    raise SnowError("decision_config_invalid", "Invalid decision model settings.")


def save_decision_model(choice: DecisionModel) -> None:
    path = decision_path()
    doc = {"protocol": "systemone", "provider": choice.provider, "model": choice.model}
    if choice.key.key_from:
        doc["key_from"] = choice.key.key_from
    else:
        doc["api_key"] = choice.key.api_key
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with locked_yaml(path, path.name + ".lock"):
            atomic_write_yaml(path, yaml.safe_dump(doc))
    except OSError as err:
        raise SnowError("decision_config_write_failed", "Cannot save decision model.") from err


async def discover_decisions(
    provider: str, key: DecisionKey, entries: tuple[ModelEntry, ...],
) -> list[DecisionModel]:
    """Use the authenticated inference list without chat curation or catalog fallback."""
    rows = await list_endpoint_models(
        protocol="openai", base_url=PROVIDERS[provider].url + "/v1",
        api_key=key.resolve(provider, entries),
    )
    ids = dict.fromkeys(
        row.id for row in rows
        if row.kind == "decision" and _valid(row.id) and row.retire_date is None
        and (row.apis is None or "systemone" in row.apis)
    )
    return [DecisionModel(provider, model, key) for model in ids]


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate decision response field")
    return result


def _probability(payload: bytes, question: str) -> float:
    data = json.loads(payload, object_pairs_hook=_unique_fields)
    if isinstance(data, dict) and "error" not in data:
        answers = data.get("answers")
        if isinstance(answers, dict) and answers.keys() == {question}:
            answer = answers[question]
            if isinstance(answer, dict) and answer.get("type") == "noul":
                value = answer.get("noul")
                if type(value) in (float, int) and 0 <= value <= 1:
                    return float(value)
    raise ValueError("Invalid System One answer")


async def ask_probability(
    choice: DecisionModel, entries: tuple[ModelEntry, ...], *,
    state: str, question: str, instructions: str,
) -> float:
    """Ask one binary question. Callers decide what probability warrants action."""
    import httpx2

    key = choice.key.resolve(choice.provider, entries)
    async with httpx2.AsyncClient(timeout=35) as client:
        response = await client.post(
            PROVIDERS[choice.provider].url + "/systemone/v1/systemone",
            headers={"Authorization": f"Bearer {key}", "x-opencode-session": uuid4().hex},
            json={
                "model": choice.model,
                "state": state,
                "questions": {question: {"type": "noul", "instructions": instructions}},
            },
        )
        response.raise_for_status()
        return _probability(response.content, question)
