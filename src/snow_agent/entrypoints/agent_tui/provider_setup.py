"""Shared provider setup component and its first-run and chat hosts.

The provider page opens instantly on the bundled curated directory
(``core/provider_directory``); models.dev loads in the background and only
refines the page and the model metadata. After the model choice a thinking
stage stores the intensity, and the outcome carries model and intensity so
an in-chat ``/connect`` can switch the running session.
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Button, Input, OptionList, Select, Static

from ...core.errors import SnowError
from .brand import render_setup_header
from .exit_keys import _EXIT_CONFIRM_TEXT, _EXIT_WINDOW_SECONDS
from .inline_card import MaskedKeyInput, PickerList, PickerOption
from .presentation import heading
from .wizard_busy import BusyStatus

if TYPE_CHECKING:
    from ...core.agent_models import ThinkingChoice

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


def _empty_catalog() -> Any:
    """A catalog without records, for the instant offline provider page."""
    from ...core.provider_catalog import ProviderCatalog

    return ProviderCatalog({})


def _curated_rows(catalog: Any) -> list[Any]:
    """The curated directory resolved against ``catalog`` (display order)."""
    from ...core.provider_directory import curated_providers

    return curated_providers(catalog)


def _extended_rows(catalog: Any, needle: str, exclude: set[str]) -> list[Any]:
    """Catalog providers outside the curated rows the filter text hits."""
    from ...core.provider_directory import extended_providers

    return extended_providers(catalog, needle, exclude=exclude)


def _thinking_choices_for(reasoning_options: Any) -> list[Any]:
    from ...core.agent_models import thinking_choices_from_options

    return thinking_choices_from_options(reasoning_options)


def _default_thinking_for(reasoning_options: Any) -> Any:
    from ...core.agent_models import default_thinking_from_options

    return default_thinking_from_options(reasoning_options)


#: Upper bound for waiting on the background catalog before model discovery
#: proceeds without its metadata.
_CATALOG_WAIT_SECONDS = 60.0


@dataclass(frozen=True)
class SetupOutcome:
    """What one completed wizard run wrote and chose.

    ``model_id`` is the saved selection id ``<provider id>/<model id>``;
    ``thinking`` is the intensity picked on the thinking stage (``None``
    when the model has no reasoning options).
    """

    path: Path
    model_id: str
    thinking: ThinkingChoice | None = None
    purpose: str = "llm"


class ProviderSetupFlow(Vertical):
    """Provider form, its drafts, and the catalog/discovery/save workers."""

    def __init__(
        self,
        *,
        config_path: Path,
        title: str,
        completed: Callable[[SetupOutcome | None], None],
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        saver: Callable[..., Any] = _default_provider_saver,
        in_chat: bool = False,
        configured: frozenset[str] = frozenset(),
        decision_models: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__()
        self._config_path = config_path
        self._title = title
        self._completed = completed
        self._in_chat = in_chat
        self._decision_models = decision_models
        self._configured = configured
        self._flow_finished = False
        self._catalog_token = 0
        self._catalog_loader = catalog_loader
        self._model_lister = model_lister
        self._saver = saver
        self._catalog: Any = _empty_catalog()
        self._curated: list[Any] = []
        self._provider: Any = None  # catalog provider, or None for custom
        self._discovered: list[Any] = []
        self._chosen_model: str | None = None
        self._chosen_model_id: str | None = None
        self._chosen_thinking: Any = None
        self._thinking_choices: list[Any] = []
        self._pending: dict[str, str] | None = None
        self._stage = "providers"
        self._stage_field: Input | PickerList | None = None
        self._catalog_ready = False
        self._catalog_unavailable = False
        self._catalog_event = threading.Event()
        self._busy = BusyStatus()
        #: Per-provider form drafts (custom endpoint under "__custom__");
        #: the API key lives only in this in-memory draft, masked on screen.
        self._form_drafts: dict[str, dict[str, str]] = {}
        self._provider_query = ""
        self._fetch_token = 0
        self._saving = False
        self._exit_window_open = False
        self._exit_timer: Any = None

    def compose(self) -> ComposeResult:
        with Vertical(id="setup"):
            yield Static(
                self._title,
                id="setup-title",
                classes="wizard-title" if self._in_chat else "wizard-title wizard-brand",
                markup=False,
            )
            yield Vertical(id="setup-body")
            yield Static("", id="cred-status", classes="status", markup=False)
            # Persistent so the stages never remount it (a fast stage switch
            # would race the removal of the previous stage's widgets).
            yield Static("", id="save-status", classes="status", markup=False)
            yield Static("", id="setup-key-hints", classes="hint", markup=False)
            yield Static("", id="setup-exit-status", markup=False)

    def _refresh_setup_header(self) -> None:
        if self._in_chat:
            return
        from ... import __version__

        try:
            width = max(1, int(self.app.size.width) - 4)
            height = int(self.app.size.height)
            widget = self.query_one("#setup-title", Static)
        except Exception:  # noqa: BLE001 - before mount
            return
        widget.update(
            render_setup_header(
                self._title, f"snow-agent {__version__}", width=width, height=height
            )
        )
        widget.set_class(height >= 24 and width >= 44, "wizard-brand")

    @property
    def saving(self) -> bool:
        return self._saving

    def _focus_stage(self, field: Input | PickerList) -> None:
        # The previous step may still be unmounting. Keep the new control
        # explicitly so a tab switch never restores focus to the old one.
        self._stage_field = field
        self.call_after_refresh(self._focus_visible_stage)

    def _focus_visible_stage(self) -> None:
        if self.display and not self._flow_finished and self._stage_field is not None:
            self._stage_field.focus()

    def activate(self) -> None:
        """Restore this step even if discovery finished while the tab was hidden."""
        if self._stage_field is None:
            self._start_provider_picker()
            return
        if isinstance(self._stage_field, Input):
            self._stage_field.select_on_focus = False
        self.screen.set_focus(self._stage_field)

    @property
    def can_go_back(self) -> bool:
        return not self._saving and self._stage in (
            "custom_endpoint",
            "base_url",
            "api_key",
            "models",
            "thinking",
        )

    def _finish(self, outcome: SetupOutcome | None) -> None:
        self._discard_drafts()
        self._completed(outcome)

    def _discard_drafts(self) -> None:
        self._flow_finished = True
        self._fetch_token += 1
        self._catalog_token += 1
        self._pending = None
        self._form_drafts.clear()
        self._busy.stop()
        self._catalog_event.set()  # release a waiting model fetch promptly

    def on_unmount(self) -> None:
        self._discard_drafts()

    def on_mount(self) -> None:
        self._refresh_setup_header()
        self.refresh_bindings()
        try:
            self.query_one("#save-status", Static).display = False
        except Exception:  # noqa: BLE001 - before mount
            pass
        if self.display:
            self._start_provider_picker()

    def _start_provider_picker(self) -> None:
        # The curated directory is bundled, so the provider page renders
        # immediately; models.dev only refines it in the background.
        self._curated = _curated_rows(self._catalog)
        self._set_stage(self._stage)
        self._show_providers()
        self._load_catalog()

    def on_resize(self) -> None:
        self._refresh_setup_header()

    @property
    def _body(self) -> Vertical:
        return self.query_one("#setup-body", Vertical)

    def _status_line(self, err: SnowError) -> str:
        steps = " ".join(err.next_steps or ())
        return f"error[{err.code}]: {err.message}\n  next: {steps}"

    def _set_stage(self, stage: str) -> None:
        self._stage = stage
        self._busy.stop()
        self._clear_cred_status()
        self._clear_save_status()
        hints = {
            "providers": "↑/↓ select · enter confirm",
            "custom_endpoint": "enter continue",
            "base_url": "enter continue",
            "api_key": "enter find models",
            "models": "↑/↓ select · enter save",
            "thinking": "↑/↓ select · enter confirm",
        }.get(stage, "")
        if self._in_chat:
            if stage == "custom_endpoint":
                hints = "↑/↓ protocol · enter continue"
            exit_hint = "esc / ctrl+c back" if self.can_go_back else "esc / ctrl+c cancel"
        else:
            if self.can_go_back:
                hints += " · esc back"
            exit_hint = "ctrl+c quit"
        self.query_one("#setup-key-hints", Static).update(
            f"{hints} · {exit_hint}" if hints else exit_hint
        )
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

    def _clear_save_status(self) -> None:
        try:
            status = self.query_one("#save-status", Static)
        except Exception:  # noqa: BLE001 - teardown races
            return
        status.update("")
        status.display = False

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
        if self._in_chat and self._stage == "custom_endpoint" and event.key in ("up", "down"):
            protocol = self.query_one("#custom-protocol", Select)
            protocol.value = "anthropic" if protocol.value == "openai" else "openai"
            event.stop()
            event.prevent_default()
            return
        if self._stage != "providers":
            return
        try:
            filter_input = self.query_one("#provider-filter", Input)
            option_list = self.query_one("#provider-list", PickerList)
        except Exception:  # noqa: BLE001 - stage not mounted
            return
        if self.screen.focused is filter_input:
            option_list.navigate(event)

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
        self._catalog_ready = True
        self._curated = _curated_rows(catalog)
        self._catalog_event.set()
        if self._stage == "providers":
            self._rebuild_provider_options(
                self._provider_query, selected_id=self._highlighted_provider_id()
            )

    def _catalog_failed(self, token: int, err: SnowError) -> None:
        if self._flow_finished or token != self._catalog_token:
            return
        # The provider page already works without models.dev; only the model
        # metadata (thinking levels, context windows) may be incomplete.
        self._catalog_unavailable = True
        self._catalog_event.set()

    # ---- provider stage ---------------------------------------------------

    def _show_providers(self) -> None:
        self._set_stage("providers")
        body = self._body
        body.remove_children()
        title = "Select a model provider"
        if self._decision_models is not None:
            from ...core.agent_buddies import load_decision_model

            try:
                current = load_decision_model() or "current chat model"
            except SnowError:
                current = "unavailable"
            title = f"Choose a model or connect a provider · Current: {current}"
        body.mount(Static(title, classes="stage-title", markup=False))
        body.mount(
            Input(placeholder="Filter providers…", id="provider-filter", value=self._provider_query)
        )
        status = Static("", id="provider-status", classes="hint", markup=False)
        option_list = PickerList(id="provider-list", counter=status, noun="providers")
        body.mount(option_list, status)
        self._rebuild_provider_options(self._provider_query)
        self._focus_stage(self.query_one("#provider-filter", Input))

    @staticmethod
    def _custom_matches(needle: str) -> bool:
        if not needle:
            return True
        if needle in _CUSTOM_PROVIDER_LABEL.lower():
            return True
        return any(needle in kw for kw in _CUSTOM_PROVIDER_KEYWORDS)

    def _highlighted_provider_id(self) -> str | None:
        try:
            option_list = self.query_one("#provider-list", PickerList)
            highlighted = option_list.highlighted
            if highlighted is None or option_list.option_count == 0:
                return None
            return option_list.get_option_at_index(highlighted).id
        except Exception:  # noqa: BLE001 - stage not mounted
            return None

    def _rebuild_provider_options(self, query: str, *, selected_id: str | None = None) -> None:
        try:
            option_list = self.query_one("#provider-list", PickerList)
        except Exception:  # noqa: BLE001 - stage left meanwhile
            return
        needle = query.strip().casefold()
        custom = PickerOption(_CUSTOM_PROVIDER_LABEL, id="__custom__")
        options = []
        curated_ids: set[str] = set()
        selected: int | None = None

        def mark(option_id: str | None) -> None:
            nonlocal selected
            if selected is None and option_id is not None and option_id == selected_id:
                selected = len(options) - 1

        def provider_option(provider: Any) -> PickerOption:
            label = provider.name
            if provider.id in self._configured:
                label += " · Configured"
            width = 24 if self._in_chat else 18
            return PickerOption(label, id=provider.id, details=((provider.id, width),))

        if self._decision_models is not None:
            for model_id in self._decision_models:
                if needle in model_id.casefold():
                    options.append(PickerOption(model_id, id="model:" + model_id,
                                                details=(("Use existing", 14),)))
                    mark("model:" + model_id)
        if not needle:
            options.append(custom)
            mark("__custom__")
        for row in self._curated:
            if not row.matches(needle):
                continue
            provider = row.provider
            options.append(provider_option(provider))
            curated_ids.add(provider.id)
            mark(provider.id)
        if needle and self._custom_matches(needle):
            options.append(custom)
            mark("__custom__")
        if needle and self._catalog_ready:
            extended = _extended_rows(self._catalog, needle, curated_ids)
            if extended:
                options.append(PickerOption(heading("More from models.dev"), disabled=True))
                for provider in extended:
                    options.append(provider_option(provider))
                    mark(provider.id)
        option_list.set_rows(
            options,
            selected=selected,
            empty="No matching providers · Clear the filter for Custom endpoint",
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
        if self._decision_models is not None and option_id.startswith("model:"):
            if self._saving:
                return
            self._chosen_model_id = option_id.removeprefix("model:")
            self._chosen_thinking = None
            self._saving = True
            self._save_worker(None, self._chosen_model_id)
            return
        if option_id == "__custom__":
            self._provider = None
            self._show_custom_endpoint()
            return
        row = next((item for item in self._curated if item.provider.id == option_id), None)
        if row is not None:
            # self._curated is refreshed when the background catalog arrives,
            # so the row already carries the freshest endpoint facts.
            self._provider = row.provider
            self._show_base_url()
            return
        needle = self._provider_query.strip().casefold()
        self._provider = next(
            (
                provider
                for provider in _extended_rows(
                    self._catalog, needle, {item.provider.id for item in self._curated}
                )
                if provider.id == option_id
            ),
            None,
        )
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

    def _show_custom_endpoint(self) -> None:
        self._set_stage("custom_endpoint")
        body = self._body
        body.remove_children()
        draft = self._provider_draft()
        body.mount(Static("Custom endpoint", classes="stage-title"))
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
        if not self._in_chat:
            body.mount(Button("Continue", id="custom-next", variant="primary"))
        self._focus_stage(self.query_one("#custom-id", Input))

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
            body.mount(
                Static(f"Custom endpoint · {custom_id}", classes="stage-title", markup=False)
            )
            body.mount(
                Static(
                    f"Step 1/2 · Base URL · protocol: {protocol}",
                    classes="hint",
                    markup=False,
                )
            )
            base_prefill = draft.get("base_url", "")
        else:
            provider = self._provider
            body.mount(
                Static(
                    f"{provider.name} · {provider.id}",
                    classes="stage-title",
                    markup=False,
                )
            )
            body.mount(
                Static(
                    f"Step 1/2 · Base URL · protocol: {provider.protocol}",
                    classes="hint",
                    markup=False,
                )
            )
            base_prefill = draft.get("base_url", "") or provider.api_base
        body.mount(Input(value=base_prefill, placeholder="https://…/v1", id="base-url"))
        self._focus_stage(self.query_one("#base-url", Input))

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
            base_url = draft.get("base_url", "")
            body.mount(
                Static(f"Custom endpoint · {custom_id}", classes="stage-title", markup=False)
            )
            key_hint = "API key"
        else:
            provider = self._provider
            protocol = provider.protocol
            base_url = draft.get("base_url") or provider.api_base
            body.mount(
                Static(
                    f"{provider.name} · {provider.id}",
                    classes="stage-title",
                    markup=False,
                )
            )
            key_hint = f"API key ({provider.env_var})" if provider.env_var else "API key"
        body.mount(
            Static(
                f"Step 2/2 · API key · {protocol} · {base_url}",
                classes="hint",
                markup=False,
            )
        )
        body.mount(
            MaskedKeyInput(
                placeholder=key_hint,
                id="api-key",
                value=draft.get("api_key", ""),
            )
        )
        self._focus_stage(self.query_one("#api-key", Input))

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
                    "Endpoint listing unavailable · Showing catalog models",
                    classes="hint",
                )
            )
        if self._catalog_unavailable:
            body.mount(
                Static(
                    "Model catalog (models.dev) unavailable"
                    " · thinking levels and context windows may be missing",
                    classes="hint",
                    markup=False,
                )
            )
        count = Static("", classes="hint", markup=False)
        option_list = PickerList(id="model-list", counter=count, noun="models")
        body.mount(option_list, count)
        option_list.set_rows(
            (
                PickerOption(
                    model.id, id=model.id,
                    details=(
                        ("Thinking" if model.reasoning else "", 8),
                        (f"{model.context_window:,} ctx" if model.context_window else "", 13),
                    ),
                )
                for model in models
            ),
            empty="No models available",
        )
        self._focus_stage(option_list)

    def _choose_model(self, model_id: str) -> None:
        if self._saving or self._flow_finished:
            return
        model = next((item for item in self._discovered if item.id == model_id), None)
        if model is None:
            return
        self._chosen_model = model_id
        self._chosen_thinking = None
        choices = _thinking_choices_for(model.reasoning_options)
        if not choices:
            self._save()
            return
        self._show_thinking(model, choices)

    def _show_thinking(self, model: Any, choices: list[Any]) -> None:
        self._thinking_choices = list(choices)
        self._set_stage("thinking")
        body = self._body
        body.remove_children()
        body.mount(Static("Thinking intensity", classes="stage-title", markup=False))
        body.mount(Static(model.id, classes="hint", markup=False))
        count = Static("", classes="hint", markup=False)
        option_list = PickerList(id="thinking-list", counter=count, noun="options")
        body.mount(option_list, count)
        default = _default_thinking_for(model.reasoning_options)
        preselect = next(
            (index for index, choice in enumerate(choices) if choice == default), 0
        )
        option_list.set_rows(
            (
                PickerOption(
                    choice.label.removeprefix("thinking: "), id=str(index)
                )
                for index, choice in enumerate(choices)
            ),
            selected=preselect,
        )
        self._focus_stage(option_list)

    def _choose_thinking(self, index: int) -> None:
        if self._saving or self._flow_finished:
            return
        if not 0 <= index < len(self._thinking_choices):
            return
        self._chosen_thinking = self._thinking_choices[index]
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
        elif event.option_list.id == "thinking-list" and event.option.id is not None:
            try:
                self._choose_thinking(int(event.option.id))
            except ValueError:
                return

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.cancel_exit_window()
        if event.button.id == "custom-next":
            self._submit_custom_endpoint()

    def go_back(self) -> None:
        """Esc walks one stage back."""
        if not self.can_go_back:
            return
        self.cancel_exit_window()
        if self._stage == "thinking":
            self._chosen_thinking = None
            self._show_models(self._discovered)
        elif self._stage == "models":
            self._show_api_key()
        elif self._stage == "api_key":
            if self._in_chat:
                self.query_one("#api-key", Input).value = ""
                self._provider_draft().pop("api_key", None)
                self._pending = None
            else:
                self._provider_draft()["api_key"] = self._input_value("api-key")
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

    def go_back_or_cancel(self) -> None:
        if self.can_go_back:
            self.go_back()
        elif not self._saving:
            self._finish(None)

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
        status = self._status_widget("#cred-status")
        if not (self._catalog_ready or self._catalog_unavailable):
            # Model metadata (thinking levels, context windows) needs the
            # catalog; give the background loader a bounded chance first.
            self._busy.start(status, "Waiting for the model catalog (models.dev)…")
            await asyncio.to_thread(self._catalog_event.wait, _CATALOG_WAIT_SECONDS)
            self._busy.stop()
            if self._flow_finished:
                return
        catalog_models: list[Any] = []
        catalog_provider_id: str | None = None
        if self._provider is not None:
            catalog_provider_id = self._provider.id
            catalog_models = list(self._catalog.models_for(catalog_provider_id))
        else:
            # A custom endpoint may still be a catalog provider reached
            # through a different slug; its base URL resolves the metadata.
            match = self._catalog.match_endpoint(pending["provider_id"], pending["base_url"])
            if match is not None:
                catalog_provider_id = match.provider.id
                catalog_models = list(self._catalog.models_for(catalog_provider_id))
        self._busy.start(status, "Fetching models from the provider…")
        try:
            models = await self._model_lister(
                protocol=pending["protocol"],
                base_url=pending["base_url"],
                api_key=pending["api_key"],
                catalog_models=catalog_models,
                catalog_provider_id=catalog_provider_id,
            )
        except SnowError as err:
            self._busy.stop()
            self._fetch_report(token, self._status_line(err))
            return
        except Exception:  # noqa: BLE001 - the wizard must survive any fetch error
            self._busy.stop()
            self._fetch_report(
                token,
                "error[model_request_failed]: the fetch failed unexpectedly;"
                " check the base URL and key, then retry.",
            )
            return
        self._busy.stop()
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

    def _status_widget(self, selector: str) -> Any:
        try:
            return self.query_one(selector, Static)
        except Exception:  # noqa: BLE001 - stage not mounted
            return None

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
        self._busy.start(self._status_widget("#save-status"), "Saving configuration…")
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
                **(
                    {"context_window": model.context_window}
                    if getattr(model, "context_window", None)
                    else {}
                ),
            }
            for model in self._discovered
            if self._decision_models is None or model.id == self._chosen_model
        ]
        self._chosen_model_id = f"{provider_id}/{self._chosen_model}"
        self._save_worker(provider, self._chosen_model_id)

    @work(thread=True, exclusive=True, group="save")
    def _save_worker(self, provider: dict[str, Any] | None, default_model: str) -> None:
        try:
            if self._decision_models is not None:
                from ...core.agent_buddies import save_decision_model

                path = save_decision_model(
                    default_model, provider=provider,
                    thinking=asdict(self._chosen_thinking) if self._chosen_thinking else None,
                )
            else:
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
        if not self._in_chat and self._chosen_thinking is not None:
            # First run: the chat after the wizard starts on the chosen
            # intensity; a persistence problem never fails the setup.
            try:
                from ...core.agent_sessions import remember_model_selection

                remember_model_selection(path, default_model, self._chosen_thinking)
            except SnowError as err:
                from ...core.logutil import log_event

                log_event(
                    "provider_setup_thinking_persist_failed",
                    code=err.code,
                    message=err.message,
                )
        self.app.call_from_thread(self._saved, path)

    def _save_failed(self, message: str) -> None:
        if self._flow_finished:
            return
        self._busy.stop()
        self._saving = False
        self.refresh_bindings()
        try:
            status = self.query_one("#save-status", Static)
            status.update(message)
            status.display = True
        except Exception:  # noqa: BLE001 - stage not mounted
            pass

    def _saved(self, path: Path) -> None:
        if self._flow_finished:
            return
        outcome = SetupOutcome(
            path=path,
            model_id=self._chosen_model_id or "",
            thinking=self._chosen_thinking,
            purpose="buddy_decision" if self._decision_models is not None else "llm",
        )
        self._finish(outcome)
