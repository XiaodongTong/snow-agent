"""Decision providers, private settings and typed yes/no questions.

A decision model answers a typed yes/no question with a probability instead
of generating text. Snow asks one ``enter`` question per automatic Buddy
follow-up (``core/agent_runtime/buddy_gate.py``); an answer only counts
when it parses strictly, so a malformed or refused answer never admits a
Buddy.

Providers come from two places. OpenCode Go and OpenCode are bundled
(:data:`BUNDLED_PROVIDERS`), so the picker works before any directory has
been fetched; their own ``/models`` route publishes the decision models a
key may use. Every other provider comes from the models.dev decision
directory (:mod:`snow_agent.core.decision_catalog`, cached under the
configuration directory): the provider, its models and the endpoint and
protocol to call. Hosts that publish no decision models of their own are
verified with one minimal question before their models are offered.

Two wire protocols are supported, chosen by each endpoint:

- ``systemone`` (TypeSafe): ``POST {base_url}/systemone`` with ``state`` and
  a ``questions`` map of ``noul`` questions; the answer is
  ``answers.{question}.noul``.
- ``decisions`` (OpenAI Decisions API): ``POST {base_url}/decisions`` with
  ``input`` and a ``questions`` list of ``predicate`` questions; the answer
  is the ``probability`` of the ``answers`` item named after the question.

The choice lives in ``decision_model.yaml`` (mode ``0600``): the provider,
the model, the endpoint to call, and either a private ``api_key`` or
``key_from``, the id of a chat entry on the same host whose key is read at
request time. A file written before endpoints were saved still names a
bundled provider and runs on that provider's bundled endpoint.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from .agent_models import _PROVIDER_ID_RE, ModelEntry, read_api_key
from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml, locked_yaml
from .decision_catalog import (
    PROTOCOLS,
    DecisionCatalog,
    DecisionEndpoint,
    base_url_problem,
    read_cached_decision_catalog,
    valid_request_path,
)
from .errors import SnowError
from .logutil import log_event
from .model_limits import classify_limit
from .provider_catalog import read_cached_catalog
from .provider_models import list_endpoint_models

SYSTEMONE = "systemone"
DECISIONS = "decisions"

#: How many of a directory provider's models one key verification tries
#: before reporting that the key has no usable model.
_VERIFY_ATTEMPTS = 5

_CHECK_STATE = "Snow decision model check."
_CHECK_QUESTION = "check"
_CHECK_INSTRUCTIONS = "Is this text a connectivity check?"


@dataclass(frozen=True)
class DecisionProvider:
    """One provider of decision models."""

    id: str
    name: str
    doc: str | None
    env: tuple[str, ...]
    #: The endpoint every listed model of this provider is called on;
    #: ``None`` when each model carries its own (directory providers).
    endpoint: DecisionEndpoint | None = None
    #: Base URL of the OpenAI-style ``/models`` route that publishes this
    #: host's decision models; ``None`` when the host has none.
    listing_url: str | None = None
    #: Base URL of chat entries that share this provider's credential.
    chat_url: str | None = None

    def accepts(self, entry: ModelEntry) -> bool:
        """Whether ``entry`` is a chat configuration on this provider's host."""
        return bool(self.chat_url) and entry.base_url.rstrip("/") == self.chat_url.rstrip("/")


#: The providers that need no directory. Each lists its decision models on
#: its own ``/models`` route, so they work offline and follow the key's
#: workspace entitlements.
BUNDLED_PROVIDERS: Mapping[str, DecisionProvider] = {
    "opencode-go": DecisionProvider(
        id="opencode-go",
        name="OpenCode Go",
        doc="https://opencode.ai/docs/console/go",
        env=("OPENCODE_API_KEY",),
        endpoint=DecisionEndpoint(SYSTEMONE, "https://opencode.ai/inference/go/systemone/v1"),
        listing_url="https://opencode.ai/inference/go/v1",
        chat_url="https://opencode.ai/inference/go/openai/v1",
    ),
    "opencode": DecisionProvider(
        id="opencode",
        name="OpenCode",
        doc="https://opencode.ai/docs/console/models",
        env=("OPENCODE_API_KEY",),
        endpoint=DecisionEndpoint(SYSTEMONE, "https://opencode.ai/inference/systemone/v1"),
        listing_url="https://opencode.ai/inference/v1",
        chat_url="https://opencode.ai/inference/openai/v1",
    ),
}


def decision_providers(catalog: DecisionCatalog | None = None) -> dict[str, DecisionProvider]:
    """Every selectable decision provider: bundled first, then the directory's by name.

    ``catalog`` is the loaded decision directory; ``None`` reads its cache.
    A directory provider's ``chat_url`` is the base URL the chat catalog
    (the models.dev v1 cache) documents for the same provider id, so a chat
    entry saved through the LLM wizard can lend its key.
    """
    out = dict(BUNDLED_PROVIDERS)
    if catalog is None:
        catalog = read_cached_decision_catalog()
    if catalog is None:
        return out
    records = [record for record in catalog.providers() if record.id not in out]
    if not records:
        return out
    chat = read_cached_catalog()
    chat_urls: dict[str, str] = {}
    if chat is not None:
        chat_urls = {provider.id: provider.api_base for provider in chat.providers()}
    for record in records:
        out[record.id] = DecisionProvider(
            id=record.id,
            name=record.name,
            doc=record.doc,
            env=record.env,
            chat_url=chat_urls.get(record.id),
        )
    return out


def decision_provider(
    provider_id: str, catalog: DecisionCatalog | None = None
) -> DecisionProvider | None:
    """The decision provider ``provider_id``, bundled or from the directory."""
    return decision_providers(catalog).get(provider_id)


@dataclass(frozen=True)
class DecisionKey:
    api_key: str = field(default="", repr=False)
    key_from: str = ""

    def resolve(self, provider: DecisionProvider | str, entries: tuple[ModelEntry, ...]) -> str:
        """The key to send: the private one, or the lending chat entry's.

        ``provider`` is the provider record or its id. Raises
        ``decision_key_unavailable`` when the lending entry is gone or no
        longer points at the provider's host; the choice is then configured
        again.
        """
        if self.api_key:
            return self.api_key
        record = BUNDLED_PROVIDERS.get(provider) if isinstance(provider, str) else provider
        if record is None and isinstance(provider, str):
            record = decision_provider(provider)
        for entry in entries:
            if entry.id == self.key_from and record is not None and record.accepts(entry):
                return read_api_key(entry)
        raise SnowError("decision_key_unavailable", "Enter a new API key for this provider.")


@dataclass(frozen=True)
class DecisionModel:
    provider: str
    model: str
    key: DecisionKey
    #: Where to call; ``None`` only for a bundled provider, which then runs
    #: on its bundled endpoint. Derived data: two choices naming the same
    #: provider, model and key are the same choice wherever they resolved to.
    endpoint: DecisionEndpoint | None = field(default=None, compare=False)

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.model}"

    def resolve_endpoint(self) -> DecisionEndpoint:
        """The endpoint to call; a bundled provider defaults to its bundled one."""
        if self.endpoint is not None:
            return self.endpoint
        bundled = BUNDLED_PROVIDERS.get(self.provider)
        if bundled is None or bundled.endpoint is None:
            raise SnowError(
                "decision_endpoint_unavailable",
                "The decision model has no endpoint to call. Configure it again.",
            )
        return bundled.endpoint


@dataclass(frozen=True)
class DecisionChoices:
    """The decision models one key may use on one provider."""

    models: tuple[DecisionModel, ...]
    #: Index of the model that answered the verification question;
    #: ``None`` when no verification was sent.
    verified: int | None = None


def decision_path() -> Path:
    return resolve_config_dir(None) / "decision_model.yaml"


def _valid(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value.isprintable() and value == value.strip()


def _config_endpoint(
    raw: Mapping[str, object], protocol: str, provider: str
) -> DecisionEndpoint | None:
    """The endpoint a saved choice names, or its bundled provider's.

    ``None`` when the file states no usable ``base_url`` and the provider is
    not bundled.
    """
    base_url = raw.get("base_url")
    if base_url is None:
        bundled = BUNDLED_PROVIDERS.get(provider)
        return bundled.endpoint if bundled is not None else None
    if base_url_problem(base_url) is not None:
        return None
    path = raw.get("path")
    if not valid_request_path(path):
        return None
    return DecisionEndpoint(protocol, base_url.rstrip("/"), path)


def load_decision_model() -> DecisionModel | None:
    try:
        raw = yaml.safe_load(decision_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, yaml.YAMLError) as err:
        raise SnowError("decision_config_invalid", "Cannot read decision settings.") from err
    if isinstance(raw, dict):
        protocol, provider = raw.get("protocol"), raw.get("provider")
        model = raw.get("model")
        key, ref = raw.get("api_key", ""), raw.get("key_from", "")
        if (
            protocol in PROTOCOLS and _valid(provider) and _PROVIDER_ID_RE.match(provider)
            and _valid(model)
            and ((_valid(key) and ref == "") or (_valid(ref) and key == ""))
        ):
            endpoint = _config_endpoint(raw, protocol, provider)
            if endpoint is not None:
                return DecisionModel(provider, model, DecisionKey(key, ref), endpoint)
    raise SnowError("decision_config_invalid", "Invalid decision model settings.")


def save_decision_model(choice: DecisionModel) -> None:
    endpoint = choice.resolve_endpoint()
    doc = {
        "protocol": endpoint.protocol,
        "provider": choice.provider,
        "model": choice.model,
        "base_url": endpoint.base_url.rstrip("/"),
    }
    if endpoint.path is not None:
        doc["path"] = endpoint.path
    if choice.key.key_from:
        doc["key_from"] = choice.key.key_from
    else:
        doc["api_key"] = choice.key.api_key
    path = decision_path()
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with locked_yaml(path, path.name + ".lock"):
            atomic_write_yaml(path, yaml.safe_dump(doc))
    except OSError as err:
        raise SnowError("decision_config_write_failed", "Cannot save decision model.") from err


async def discover_decisions(
    provider: DecisionProvider | str, key: DecisionKey, entries: tuple[ModelEntry, ...],
    *, catalog: DecisionCatalog | None = None,
) -> DecisionChoices:
    """The decision models ``key`` may use on ``provider`` (its record or id).

    A provider with a ``listing_url`` answers from its own listing: only the
    rows typed ``decision`` that speak System One and publish no shutdown
    date are kept, each on the provider's endpoint. That listing already
    follows the key's entitlements, so nothing else is verified.

    Every other provider's models come from the directory (``catalog``, or
    its cache). Such hosts publish no decision models themselves, so one
    minimal question is sent to up to :data:`_VERIFY_ATTEMPTS` models until
    one answers: rejected credentials, a rate limit or an unreachable host
    surface immediately, and a key for which no model answers gets
    ``decision_models_unavailable``. The answering model is reported as
    ``verified``.
    """
    record = decision_provider(provider, catalog) if isinstance(provider, str) else provider
    if record is None:
        raise SnowError("decision_provider_unknown", "Unknown decision model provider.")
    api_key = key.resolve(record, entries)
    if record.listing_url is not None and record.endpoint is not None:
        rows = await list_endpoint_models(
            protocol="openai", base_url=record.listing_url, api_key=api_key
        )
        ids = dict.fromkeys(
            row.id for row in rows
            if row.kind == "decision" and _valid(row.id) and row.retire_date is None
            and (row.apis is None or SYSTEMONE in row.apis)
        )
        return DecisionChoices(
            tuple(DecisionModel(record.id, model, key, record.endpoint) for model in ids)
        )
    directory = catalog if catalog is not None else read_cached_decision_catalog()
    models = tuple(
        DecisionModel(record.id, model.id, key, model.endpoint)
        for model in (directory.models_for(record.id) if directory is not None else ())
    )
    return DecisionChoices(models, await _verify_key(models, api_key))


async def _verify_key(models: tuple[DecisionModel, ...], api_key: str) -> int | None:
    """The index of the first model that answers, else fail with a reason.

    A model that exists in the directory but is closed to this key usually
    answers with an HTTP error or nothing usable; that only moves on to the
    next model. Credentials, rate limits and transport failures do not.
    """
    for index, choice in enumerate(models[:_VERIFY_ATTEMPTS]):
        try:
            await _ask(
                choice, api_key, state=_CHECK_STATE, question=_CHECK_QUESTION,
                instructions=_CHECK_INSTRUCTIONS,
            )
            return index
        except SnowError as err:
            status = err.details.get("status_code")
            if status is None or err.code in (
                "model_auth_failed", "model_rate_limited", "model_quota_exhausted",
            ):
                raise
    raise SnowError(
        "decision_models_unavailable",
        "No supported decision models available for this key.",
        next_steps=("Check that the provider serves decision models to this key.",),
    )


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate decision response field")
    return result


def _unit(value: object) -> float:
    if type(value) in (float, int) and 0 <= value <= 1:
        return float(value)
    raise ValueError("Decision probability out of range")


def _body(
    endpoint: DecisionEndpoint, model: str, state: str, question: str, instructions: str
) -> dict[str, object]:
    """The request body of one yes/no question in the endpoint's protocol."""
    if endpoint.protocol == DECISIONS:
        return {
            "model": model,
            "input": state,
            "questions": [{"type": "predicate", "name": question, "instructions": instructions}],
        }
    return {
        "model": model,
        "state": state,
        "questions": {question: {"type": "noul", "instructions": instructions}},
    }


def _probability(data: object, question: str, protocol: str) -> float:
    """The probability of one strict yes/no answer; ``ValueError`` otherwise."""
    if isinstance(data, dict) and "error" not in data:
        answers = data.get("answers")
        if protocol == DECISIONS:
            if isinstance(answers, list):
                matches = [
                    answer for answer in answers
                    if isinstance(answer, dict) and answer.get("name") == question
                ]
                if len(matches) == 1 and matches[0].get("type") == "predicate":
                    return _unit(matches[0].get("probability"))
        elif isinstance(answers, dict) and answers.keys() == {question}:
            answer = answers[question]
            if isinstance(answer, dict) and answer.get("type") == "noul":
                return _unit(answer.get("noul"))
    raise ValueError("Invalid decision answer")


async def _post(
    endpoint: DecisionEndpoint, api_key: str, body: Mapping[str, object]
) -> tuple[int, bytes, Mapping[str, str]]:
    """Return the status, body and headers needed for quota classification.

    OpenCode's gateway groups a session's requests by ``x-opencode-session``;
    other hosts get the bearer credential only.
    """
    import httpx2

    headers = {"Authorization": f"Bearer {api_key}"}
    if urlsplit(endpoint.base_url).hostname == "opencode.ai":
        headers["x-opencode-session"] = uuid4().hex
    async with httpx2.AsyncClient(timeout=35) as client:
        response = await client.post(endpoint.url, headers=headers, json=body)
    return response.status_code, response.content, response.headers


def _response_error(
    status: int, endpoint: DecisionEndpoint, data: object, headers: Mapping[str, str]
) -> SnowError:
    limit = classify_limit(base_url=endpoint.base_url, status=status, body=data, headers=headers)
    # Some gateways report an empty balance as a typed error on a 403 response.
    error = data.get("error", data) if isinstance(data, dict) else None
    exhausted = isinstance(error, dict) and any(
        error.get(field) in (
            "InsufficientBalanceError", "insufficient_balance", "quota_exhausted", "quota_exceeded",
        )
        for field in ("code", "type")
    )
    if status == 402 or exhausted or (limit and limit.kind == "budget"):
        return SnowError(
            "model_quota_exhausted",
            "The decision model has no remaining quota.",
            next_steps=("Check the provider balance or choose another decision model.",),
            details={"status_code": status},
        )
    if limit:
        return SnowError(
            "model_rate_limited",
            f"The provider rate limited the decision request (HTTP {status}).",
            next_steps=("Retry after a short wait.",),
            details={"status_code": status},
        )
    if 200 <= status < 300:
        return SnowError(
            "decision_answer_invalid", "The decision model returned an unusable answer.",
            details={"status_code": status},
        )
    if status in (401, 403):
        return SnowError(
            "model_auth_failed",
            f"The provider rejected the decision model credentials (HTTP {status}).",
            next_steps=("Check the API key, then retry.",),
            details={"status_code": status},
        )
    return SnowError(
        "model_request_failed",
        f"The decision request failed (HTTP {status}).",
        next_steps=("Check the provider and the model, then retry.",),
        details={"status_code": status},
    )


async def _ask(
    choice: DecisionModel, api_key: str, *, state: str, question: str, instructions: str
) -> float:
    """One question to one model; a non-2xx status or an unusable answer raises."""
    endpoint = choice.resolve_endpoint()
    body = _body(endpoint, choice.model, state, question, instructions)
    try:
        status, content, headers = await _post(endpoint, api_key, body)
    except Exception as err:  # noqa: BLE001 - the transport fails in many shapes
        log_event("decision_request_failed", category=type(err).__name__)
        raise SnowError(
            "model_request_failed",
            "The decision request could not reach the provider.",
            next_steps=("Check network reachability, then retry.",),
            details={"category": type(err).__name__},
        ) from err
    data = None
    try:
        data = json.loads(content, object_pairs_hook=_unique_fields)
        if 200 <= status < 300:
            return _probability(data, question, endpoint.protocol)
    except ValueError:
        pass
    raise _response_error(status, endpoint, data, headers)


async def ask_probability(
    choice: DecisionModel,
    entries: tuple[ModelEntry, ...],
    *,
    provider: DecisionProvider | None = None,
    state: str,
    question: str,
    instructions: str,
) -> float:
    """Ask one binary question. Callers decide what probability warrants action.

    ``provider`` spares looking the choice's provider up (bundled, or in the
    cached directory) when a lent key has to be resolved; it only matters
    for a ``key_from`` choice.
    """
    record = provider if provider is not None else choice.provider
    return await _ask(
        choice, choice.key.resolve(record, entries),
        state=state, question=question, instructions=instructions,
    )


async def verify_decision(
    choice: DecisionModel, entries: tuple[ModelEntry, ...], *,
    provider: DecisionProvider | None = None,
) -> None:
    """Raise when ``choice`` cannot answer one minimal question with its key."""
    await ask_probability(
        choice, entries, provider=provider, state=_CHECK_STATE, question=_CHECK_QUESTION,
        instructions=_CHECK_INSTRUCTIONS,
    )
