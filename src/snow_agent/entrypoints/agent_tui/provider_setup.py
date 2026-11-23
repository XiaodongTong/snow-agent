"""Shared provider setup component and its first-run and chat hosts."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Button, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from ...core.errors import SnowError
from .exit_keys import _EXIT_CONFIRM_TEXT, _EXIT_WINDOW_SECONDS

#: Slug shape a custom provider id must fit (mirrors the parser rule).
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Label and search keywords for the custom-endpoint wizard entry.
_CUSTOM_PROVIDER_LABEL = "Custom endpoint (self-hosted vLLM, Ollama, …)"
_CUSTOM_PROVIDER_KEYWORDS = (
    "custom",
    "endpoint",
    "self-hosted",
    "vllm",
    "ollama",
    "自定义",
)


def _default_catalog_loader() -> Any:
    """Load the provider catalog; runs inside a thread worker."""
    from ...core.provider_catalog import load_catalog

    return load_catalog()


async def _default_model_lister(**kwargs: Any) -> Any:
    """Discover a provider's models; runs inside an async worker."""
    from ...core.provider_models import discover_models

    return await discover_models(**kwargs)


def _default_provider_saver(
    config_path: Path, provider: dict[str, Any], *, default_model: str | None = None
) -> Path:
    """Persist one provider section; runs inside a thread worker."""
    from ...core.agent_models import save_provider

    return save_provider(config_path, provider, default_model=default_model)


def _default_models_path() -> Path:
    """The models.yaml location when no ``--config`` path was given.

    Same resolution rules as ``load_models_config(None)``: the
    ``SNOW_AGENT_CONFIG_DIR`` directory when set, otherwise ``~/.snow-agent``.
    """
    from ...core.agent_models import MODELS_FILENAME
    from ...core.config import ConfigStore

    return ConfigStore().base_dir / MODELS_FILENAME


class ProviderSetupFlow(Vertical):
    """Provider form, its drafts, and the catalog/discovery/save workers."""

    def __init__(
        self,
        *,
        config_path: Path,
        title: str,
        completed: Callable[[Path | None], None],
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        saver: Callable[..., Any] = _default_provider_saver,
    ) -> None:
        super().__init__()
        self._config_path = config_path
        self._title = title
        self._completed = completed
        self._flow_finished = False
        self._catalog_token = 0
        self._catalog_loader = catalog_loader
        self._model_lister = model_lister
        self._saver = saver
        self._catalog: Any = None
        self._providers: list[Any] = []
        self._provider: Any = None  # catalog provider, or None for custom
        self._discovered: list[Any] = []
        self._chosen_model: str | None = None
        self._pending: dict[str, str] | None = None
        self._stage = "loading"
        #: Per-provider form drafts (custom endpoint under "__custom__");
        #: the API key lives only in this in-memory draft, masked on screen.
        self._form_drafts: dict[str, dict[str, str]] = {}
        self._provider_query = ""
        self._fetch_token = 0
        self._saving = False
        self._model_labels: dict[str, str] = {}
        # unified double-ctrl+c exit confirmation
        self._exit_window_open = False
        self._exit_timer: Any = None

    def compose(self) -> ComposeResult:
        with Vertical(id="setup"):
            yield Static(self._title, classes="stage-title")
            yield Static(
                f"Model configuration will be saved to {self._config_path}.",
                classes="hint",
            )
            yield Vertical(id="setup-body")
            yield Static("", id="cred-status", classes="status", markup=False)
        yield Static("", id="setup-exit-status", markup=False)

    @property
    def can_go_back(self) -> bool:
        return not self._saving and self._stage in (
            "custom_endpoint",
            "base_url",
            "api_key",
            "models",
        )

    def _finish(self, path: Path | None) -> None:
        self._discard_drafts()
        self._completed(path)

    def _discard_drafts(self) -> None:
        self._flow_finished = True
        self._fetch_token += 1
        self._catalog_token += 1
        self._pending = None
        self._form_drafts.clear()

    def on_unmount(self) -> None:
        self._discard_drafts()

    def on_mount(self) -> None:
        self.refresh_bindings()
        # markup=False: status lines carry error codes in [brackets] that
        # Rich markup would otherwise swallow as style tags.
        self._clear_cred_status()
        self._body.mount(
            Static(
                "Loading the provider catalog (models.dev)…",
                id="catalog-status",
                markup=False,
            )
        )
        self._load_catalog()

    @property
    def _body(self) -> Vertical:
        return self.query_one("#setup-body", Vertical)

    def _status_line(self, err: SnowError) -> str:
        steps = " ".join(err.next_steps or ())
        return f"error[{err.code}]: {err.message}\n  next: {steps}"

    def _set_stage(self, stage: str) -> None:
        self._stage = stage
        self._clear_cred_status()
        self.refresh_bindings()

    def _clear_cred_status(self) -> None:
        try:
            status = self.query_one("#cred-status", Static)
        except Exception:  # noqa: BLE001 - teardown races
            return
        status.update("")
        status.display = False

    def _set_cred_status(self, text: str) -> None:
        try:
            status = self.query_one("#cred-status", Static)
        except Exception:  # noqa: BLE001 - teardown races
            return
        status.update(text)
        status.display = bool(text)

    # ---- exit confirmation ----------------------------------------------

    def _open_exit_window(self) -> None:
        if self._exit_timer is not None:
            self._exit_timer.stop()
            self._exit_timer = None
        self._exit_window_open = True
        self._exit_timer = self.set_timer(_EXIT_WINDOW_SECONDS, self._expire_exit_window)
        try:
            bar = self.query_one("#setup-exit-status", Static)
            bar.update(_EXIT_CONFIRM_TEXT)
            bar.display = True
        except Exception:  # noqa: BLE001 - teardown races
            pass

    def cancel_exit_window(self) -> None:
        if not self._exit_window_open:
            return
        self._exit_window_open = False
        if self._exit_timer is not None:
            self._exit_timer.stop()
            self._exit_timer = None
        try:
            bar = self.query_one("#setup-exit-status", Static)
            bar.update("")
            bar.display = False
        except Exception:  # noqa: BLE001 - teardown races
            pass

    def _expire_exit_window(self) -> None:
        self._exit_window_open = False
        self._exit_timer = None
        try:
            bar = self.query_one("#setup-exit-status", Static)
            bar.update("")
            bar.display = False
        except Exception:  # noqa: BLE001 - teardown races
            pass

    def action_quit_setup(self) -> None:
        if self._saving:
            return  # a confirmed save must finish before leaving
        if self._exit_window_open:
            self._finish(None)
            return
        self._open_exit_window()

    def on_key(self, event: Any) -> None:
        if event.key != "ctrl+c":
            self.cancel_exit_window()
        if self._stage != "providers":
            return
        try:
            filter_input = self.query_one("#provider-filter", Input)
            option_list = self.query_one("#provider-list", OptionList)
        except Exception:  # noqa: BLE001 - stage not mounted
            return
        if self.screen.focused is filter_input:
            if event.key == "down":
                option_list.action_cursor_down()
                event.stop()
                event.prevent_default()
            elif event.key == "up":
                option_list.action_cursor_up()
                event.stop()
                event.prevent_default()
            elif event.key == "pagedown":
                option_list.action_page_down()
                event.stop()
                event.prevent_default()
            elif event.key == "pageup":
                option_list.action_page_up()
                event.stop()
                event.prevent_default()

    def on_mouse_down(self, _event: Any) -> None:
        self.cancel_exit_window()

    # ---- catalog stage --------------------------------------------------

    def _load_catalog(self) -> None:
        self._catalog_token += 1
        self._catalog_worker(self._catalog_token)

    @work(thread=True, exclusive=True, group="catalog")
    def _catalog_worker(self, token: int) -> None:
        try:
            catalog = self._catalog_loader()
        except SnowError as err:
            self.app.call_from_thread(self._catalog_failed, token, err)
            return
        except Exception:  # noqa: BLE001 - any loader break is a setup failure
            self.app.call_from_thread(
                self._catalog_failed,
                token,
                SnowError(
                    "provider_catalog_unavailable",
                    "The provider catalog could not be loaded.",
                    next_steps=("Retry, or configure models.yaml manually.",),
                ),
            )
            return
        self.app.call_from_thread(self._catalog_loaded, token, catalog)

    def _catalog_loaded(self, token: int, catalog: Any) -> None:
        if self._flow_finished or token != self._catalog_token:
            return
        self._catalog = catalog
        self._providers = catalog.providers()
        self._show_providers()

    def _catalog_failed(self, token: int, err: SnowError) -> None:
        if self._flow_finished or token != self._catalog_token:
            return
        self._set_stage("loading")
        body = self._body
        status = body.query_one("#catalog-status", Static)
        status.update(self._status_line(err))
        body.mount(Button("Retry", id="retry-catalog"))

    # ---- provider stage ---------------------------------------------------

    def _show_providers(self) -> None:
        self._set_stage("providers")
        body = self._body
        body.remove_children()
        body.mount(Static("Pick a model provider", classes="stage-title"))
        body.mount(
            Static(
                "Type to filter, ↑/↓ to highlight, enter to select."
                " Pick 'Custom endpoint' for self-hosted vLLM, Ollama and"
                " other OpenAI/Anthropic-compatible services.",
                classes="hint",
            )
        )
        body.mount(
            Input(
                placeholder="filter providers…",
                id="provider-filter",
                value=self._provider_query,
            )
        )
        status = Static("", id="provider-status", markup=False)
        body.mount(status)
        option_list = OptionList(id="provider-list")
        self._add_provider_options(option_list, self._provider_query)
        body.mount(option_list)
        self._highlight_provider_choice(option_list)
        self._update_provider_status(option_list, self._provider_query)
        self.call_after_refresh(self.query_one("#provider-filter", Input).focus)

    @staticmethod
    def _custom_matches(needle: str) -> bool:
        if not needle:
            return True
        if needle in _CUSTOM_PROVIDER_LABEL.lower():
            return True
        return any(needle in kw for kw in _CUSTOM_PROVIDER_KEYWORDS)

    def _add_provider_options(self, option_list: OptionList, query: str) -> None:
        needle = query.strip().lower()
        if not needle:
            option_list.add_option(Option(_CUSTOM_PROVIDER_LABEL, id="__custom__"))
        shown = 0
        for provider in self._providers:
            if shown >= 300:
                break
            label = f"{provider.name} ({provider.id})"
            if needle and needle not in label.lower():
                continue
            option_list.add_option(Option(label, id=provider.id))
            shown += 1
        if needle and self._custom_matches(needle):
            option_list.add_option(Option(_CUSTOM_PROVIDER_LABEL, id="__custom__"))

    def _rebuild_provider_options(self, query: str) -> None:
        try:
            option_list = self.query_one("#provider-list", OptionList)
        except Exception:  # noqa: BLE001 - stage left meanwhile
            return
        option_list.clear_options()
        self._add_provider_options(option_list, query)
        self._highlight_provider_choice(option_list)
        self._update_provider_status(option_list, query)

    def _highlight_provider_choice(self, option_list: OptionList) -> None:
        """Highlight the first available option, or None when empty."""
        if not option_list.option_count:
            option_list.highlighted = None
            return
        option_list.highlighted = 0

    def _update_provider_status(self, option_list: OptionList, query: str) -> None:
        try:
            status = self.query_one("#provider-status", Static)
        except Exception:  # noqa: BLE001 - stage not mounted
            return
        count = option_list.option_count
        if count:
            status.update(f"{count} options")
        else:
            status.update(
                f"no provider matches {query.strip()!r} — clear filter to pick Custom endpoint"
            )

    def _select_highlighted_provider(self) -> None:
        try:
            option_list = self.query_one("#provider-list", OptionList)
        except Exception:  # noqa: BLE001 - stage not mounted
            return
        highlighted = option_list.highlighted
        if highlighted is None or option_list.option_count == 0:
            return
        option = option_list.get_option_at_index(highlighted)
        if option.disabled or option.id is None:
            return
        self._choose_provider(option.id)

    def _choose_provider(self, option_id: str) -> None:
        if option_id == "__custom__":
            self._provider = None
            self._show_custom_endpoint()
        else:
            self._provider = next((item for item in self._providers if item.id == option_id), None)
            if self._provider is None:
                return
            self._show_base_url()

    # ---- credentials stages (split single-input steps) --------------------

    @property
    def _provider_key(self) -> str:
        return "__custom__" if self._provider is None else str(self._provider.id)

    def _provider_draft(self) -> dict[str, str]:
        return self._form_drafts.setdefault(self._provider_key, {})

    def _capture_current_stage_draft(self) -> None:
        """Snapshot the currently mounted credential field into the draft."""
        draft = self._provider_draft()
        if self._stage == "custom_endpoint":
            try:
                draft["custom_id"] = self._input_value("custom-id")
            except Exception:  # noqa: BLE001
                pass
            try:
                draft["protocol"] = str(self.query_one("#custom-protocol", Select).value)
            except Exception:  # noqa: BLE001
                draft.setdefault("protocol", "openai")
        elif self._stage == "base_url":
            try:
                draft["base_url"] = self._input_value("base-url")
            except Exception:  # noqa: BLE001
                pass
        elif self._stage == "api_key":
            try:
                draft["api_key"] = self._input_value("api-key")
            except Exception:  # noqa: BLE001
                pass

    def _show_custom_endpoint(self) -> None:
        self._set_stage("custom_endpoint")
        body = self._body
        body.remove_children()
        draft = self._provider_draft()
        body.mount(Static("Custom endpoint", classes="stage-title"))
        body.mount(
            Static(
                "Choose a provider id (slug) and protocol; press enter to"
                " continue to Base URL (esc goes back).",
                classes="hint",
            )
        )
        body.mount(
            Input(
                placeholder="provider id, e.g. my-vllm",
                id="custom-id",
                value=draft.get("custom_id", ""),
            )
        )
        body.mount(
            Select(
                [("openai", "openai"), ("anthropic", "anthropic")],
                value=draft.get("protocol", "openai"),
                allow_blank=False,
                id="custom-protocol",
            )
        )
        body.mount(Button("Continue", id="custom-next", variant="primary"))
        self.call_after_refresh(self.query_one("#custom-id", Input).focus)

    def _submit_custom_endpoint(self) -> None:
        provider_id = self._input_value("custom-id")
        if not provider_id or _PROVIDER_ID_RE.match(provider_id) is None:
            self._report_invalid_provider_id()
            return
        self._capture_current_stage_draft()
        self._show_base_url()

    def _show_base_url(self) -> None:
        self._set_stage("base_url")
        body = self._body
        body.remove_children()
        draft = self._provider_draft()
        if self._provider is None:
            custom_id = draft.get("custom_id", "")
            protocol = draft.get("protocol", "openai")
            body.mount(Static(f"Custom endpoint: {custom_id}", classes="stage-title"))
            body.mount(Static(f"protocol: {protocol}", classes="hint"))
            body.mount(
                Static(
                    "Step 1/2: Enter the endpoint Base URL, then press enter (esc goes back).",
                    classes="hint",
                )
            )
            base_prefill = draft.get("base_url", "")
        else:
            provider = self._provider
            body.mount(
                Static(
                    f"Provider: {provider.name} ({provider.id})",
                    classes="stage-title",
                )
            )
            body.mount(Static(f"protocol: {provider.protocol}", classes="hint"))
            body.mount(
                Static(
                    "Step 1/2: Base URL (press enter to use the catalog"
                    " default or edit it; esc goes back).",
                    classes="hint",
                )
            )
            base_prefill = draft.get("base_url", "") or provider.api_base
        body.mount(Input(value=base_prefill, placeholder="https://…/v1", id="base-url"))
        self.call_after_refresh(self.query_one("#base-url", Input).focus)

    def _submit_base_url(self) -> None:
        base_url = self._input_value("base-url")
        problem = self._base_url_problem(base_url)
        if problem is not None:
            self._report_base_url_error(problem)
            return
        self._provider_draft()["base_url"] = base_url
        self._show_api_key()

    def _show_api_key(self) -> None:
        self._set_stage("api_key")
        body = self._body
        body.remove_children()
        draft = self._provider_draft()
        if self._provider is None:
            custom_id = draft.get("custom_id", "")
            protocol = draft.get("protocol", "openai")
            body.mount(Static(f"Custom endpoint: {custom_id}", classes="stage-title"))
            body.mount(
                Static(
                    f"protocol: {protocol}  ·  base URL: {draft.get('base_url', '')}",
                    classes="hint",
                    markup=False,
                )
            )
        else:
            provider = self._provider
            body.mount(
                Static(
                    f"Provider: {provider.name} ({provider.id})",
                    classes="stage-title",
                )
            )
            body.mount(
                Static(
                    f"protocol: {provider.protocol}  ·  base URL:"
                    f" {draft.get('base_url') or provider.api_base}",
                    classes="hint",
                    markup=False,
                )
            )
            if provider.env_var:
                body.mount(
                    Static(
                        f"The provider documents the key environment variable {provider.env_var}.",
                        classes="hint",
                    )
                )
        body.mount(
            Static(
                "Step 2/2: Paste or type the API key, then press enter to"
                " load models (esc edits Base URL).",
                classes="hint",
            )
        )
        body.mount(
            Input(
                password=True,
                placeholder="API key",
                id="api-key",
                value=draft.get("api_key", ""),
            )
        )
        self.call_after_refresh(self.query_one("#api-key", Input).focus)

    # ---- model stage ------------------------------------------------------

    def _show_models(self, models: list[Any]) -> None:
        self._set_stage("models")
        body = self._body
        body.remove_children()
        source = models[0].source if models else "endpoint"
        body.mount(Static(f"{len(models)} models ({source})", classes="stage-title"))
        if source == "catalog":
            body.mount(
                Static(
                    "The endpoint exposes no listing route or could not be"
                    " reached; the current-generation catalog model list is"
                    " shown instead.",
                    classes="hint",
                )
            )
        else:
            body.mount(
                Static(
                    "The endpoint's own listing, curated to the currently"
                    " offerable models: retired, non-chat and superseded"
                    " generations are folded away, newest first.",
                    classes="hint",
                )
            )
        option_list = OptionList(id="model-list")
        self._model_labels = {}
        for model in models:
            label = model.id + ("  · thinking" if model.reasoning else "")
            if getattr(model, "retire_date", None):
                label += f"  · retires {model.retire_date}"
            self._model_labels[model.id] = label
            option_list.add_option(Option(label, id=model.id))
        body.mount(option_list)
        if option_list.option_count:
            option_list.highlighted = 0
        body.mount(
            Static(
                "↑/↓ to browse - enter or click a model to save and start chatting; esc goes back.",
                id="save-status",
                classes="status",
                markup=False,
            )
        )
        self.call_after_refresh(option_list.focus)

    def _choose_model(self, model_id: str) -> None:
        if self._saving or self._flow_finished:
            return
        if self._saving:
            return
        self._chosen_model = model_id
        try:
            option_list = self.query_one("#model-list", OptionList)
            for index in range(option_list.option_count):
                option = option_list.get_option_at_index(index)
                if option.id is None:
                    continue
                label = self._model_labels.get(option.id, option.id)
                option_list.replace_option_prompt(
                    option.id, ("● " if option.id == model_id else "  ") + label
                )
        except Exception:  # noqa: BLE001 - stage not mounted yet
            pass
        self._save()

    # ---- widget events ------------------------------------------------------

    def on_input_changed(self, event: Input.Changed) -> None:
        self.cancel_exit_window()
        if event.input.id != "provider-filter":
            return
        self._provider_query = event.value
        self._rebuild_provider_options(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.cancel_exit_window()
        input_id = event.input.id
        if input_id == "provider-filter":
            self._select_highlighted_provider()
        elif input_id == "custom-id":
            self._submit_custom_endpoint()
        elif input_id == "base-url":
            self._submit_base_url()
        elif input_id == "api-key":
            self._start_fetch()

    def _focus_or_report(self, selector: str) -> None:
        try:
            self.query_one(selector, Input).focus()
        except Exception:  # noqa: BLE001 - stage not mounted
            pass

    @staticmethod
    def _base_url_problem(base_url: str) -> str | None:
        from ...core.agent_models import _base_url_problem

        if not base_url:
            return "must start with https:// (or http:// for loopback hosts)"
        return _base_url_problem(base_url)

    def _report_invalid_provider_id(self) -> None:
        self._set_cred_status(
            "error[invalid_provider_id]: the provider id must be a short slug"
            " (letters, digits, '.', '_' or '-')."
        )
        self._focus_or_report("#custom-id")

    def _report_base_url_error(self, problem: str) -> None:
        self._set_cred_status(f"error[invalid_base_url]: the base URL {problem}.")
        self._focus_or_report("#base-url")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.cancel_exit_window()
        if event.option_list.id == "provider-list":
            if event.option.id:
                self._choose_provider(event.option.id)
        elif event.option_list.id == "model-list" and event.option.id:
            self._choose_model(event.option.id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.cancel_exit_window()
        if event.button.id == "retry-catalog":
            status = self._body.query_one("#catalog-status", Static)
            status.update("Loading the provider catalog (models.dev)…")
            self._load_catalog()
        elif event.button.id == "custom-next":
            self._submit_custom_endpoint()

    def go_back(self) -> None:
        """Esc walks one stage back."""
        if not self.can_go_back:
            return
        self.cancel_exit_window()
        if self._stage == "models":
            self._show_api_key()
        elif self._stage == "api_key":
            self._capture_current_stage_draft()
            self._fetch_token += 1  # discard any in-flight fetch result
            self._show_base_url()
        elif self._stage == "base_url":
            self._capture_current_stage_draft()
            if self._provider is None:
                self._show_custom_endpoint()
            else:
                self._show_providers()
        elif self._stage == "custom_endpoint":
            self._capture_current_stage_draft()
            self._show_providers()

    # ---- flow helpers -------------------------------------------------------

    def _input_value(self, widget_id: str) -> str:
        try:
            return self.query_one(f"#{widget_id}", Input).value.strip()
        except Exception:  # noqa: BLE001 - stage not mounted
            return ""

    def _current_protocol(self) -> str:
        if self._provider is not None:
            return self._provider.protocol
        return self._provider_draft().get("protocol", "openai")

    def _current_provider_id(self) -> str:
        if self._provider is not None:
            return self._provider.id
        return self._provider_draft().get("custom_id", "")

    def _start_fetch(self) -> None:
        draft = self._provider_draft()
        provider_id = self._current_provider_id()
        base_url = (
            draft.get("base_url") or (self._provider.api_base if self._provider is not None else "")
        ).strip()
        api_key = self._input_value("api-key")
        if self._provider is None and (
            not provider_id or _PROVIDER_ID_RE.match(provider_id) is None
        ):
            self._show_custom_endpoint()
            self._report_invalid_provider_id()
            return
        problem = self._base_url_problem(base_url)
        if problem is not None:
            self._show_base_url()
            self._report_base_url_error(problem)
            return
        if not api_key:
            self._set_cred_status(
                "error[missing_api_key]: enter the API key before fetching models."
            )
            self._focus_or_report("#api-key")
            return
        draft["api_key"] = api_key
        draft["base_url"] = base_url
        self._pending = {
            "provider_id": provider_id,
            "protocol": self._current_protocol(),
            "base_url": base_url,
            "api_key": api_key,
        }
        self._fetch_token += 1
        self._fetch_models_worker(self._fetch_token)

    @work(exclusive=True, group="models")
    async def _fetch_models_worker(self, token: int) -> None:
        pending = self._pending
        if pending is None:
            return
        catalog_models: list[Any] = []
        if self._provider is not None:
            catalog_models = list(self._catalog.models_for(self._provider.id))
        self._set_cred_status("Fetching models from the provider…")
        try:
            models = await self._model_lister(
                protocol=pending["protocol"],
                base_url=pending["base_url"],
                api_key=pending["api_key"],
                catalog_models=catalog_models,
            )
        except SnowError as err:
            self._fetch_report(token, self._status_line(err))
            return
        except Exception:  # noqa: BLE001 - the wizard must survive any fetch error
            self._fetch_report(
                token,
                "error[model_request_failed]: the fetch failed unexpectedly;"
                " check the base URL and key, then retry.",
            )
            return
        if not models:
            self._fetch_report(
                token,
                "error[model_list_empty]: the endpoint returned no models;"
                " check the base URL and key, then retry.",
            )
            return
        # A late result must not pull the user back to the model stage if
        # they walked away while the request was in flight.
        if self._flow_finished or token != self._fetch_token or self._stage != "api_key":
            return
        self._discovered = list(models)
        self._chosen_model = None
        self._show_models(self._discovered)

    def _fetch_report(self, token: int, message: str) -> None:
        """Report a fetch failure only if the API key page is current."""
        if self._flow_finished or token != self._fetch_token or self._stage != "api_key":
            return
        self._set_cred_status(message)

    def _save(self) -> None:
        if self._flow_finished or self._saving:
            return
        if not self._chosen_model or not self._discovered or not self._pending:
            return
        self._saving = True
        self.refresh_bindings()
        try:
            status = self.query_one("#save-status", Static)
            status.update("Saving configuration…")
        except Exception:  # noqa: BLE001 - stage not mounted
            pass
        pending = self._pending
        provider_id = pending["provider_id"]
        provider: dict[str, Any] = {
            "id": provider_id,
            "protocol": pending["protocol"],
            "base_url": pending["base_url"],
            "api_key": pending["api_key"],
        }
        if self._provider is not None and self._provider.name != provider_id:
            provider["name"] = self._provider.name
        provider["models"] = [
            {
                "id": model.id,
                **({"name": model.name} if model.name else {}),
                "reasoning": bool(model.reasoning),
                **(
                    {"reasoning_options": [dict(option) for option in model.reasoning_options]}
                    if model.reasoning_options
                    else {}
                ),
            }
            for model in self._discovered
        ]
        default_model = f"{provider_id}/{self._chosen_model}"
        self._save_worker(provider, default_model)

    @work(thread=True, exclusive=True, group="save")
    def _save_worker(self, provider: dict[str, Any], default_model: str) -> None:
        try:
            path = self._saver(self._config_path, provider, default_model=default_model)
        except SnowError as err:
            self.app.call_from_thread(self._save_failed, self._status_line(err))
            return
        except Exception:  # noqa: BLE001 - surface as a retryable save failure
            self.app.call_from_thread(
                self._save_failed,
                "error[model_config_invalid]: saving failed unexpectedly; retry"
                " or configure models.yaml manually.",
            )
            return
        self.app.call_from_thread(self._saved, path)

    def _save_failed(self, message: str) -> None:
        if self._flow_finished:
            return
        self._saving = False
        self.refresh_bindings()
        try:
            self.query_one("#save-status", Static).update(message)
        except Exception:  # noqa: BLE001 - stage not mounted
            pass

    def _saved(self, path: Path) -> None:
        if not self._flow_finished:
            self._finish(path)
