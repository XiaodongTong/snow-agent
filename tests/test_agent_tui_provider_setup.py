"""First-run and in-chat provider setup with injected adapters.

The provider page opens instantly on the bundled curated directory; the
injected catalog loader stands in for models.dev and only refines the page
in the background. Non-curated catalog providers surface through the filter
under a "More from models.dev" header, and the chosen model gains a
thinking-intensity stage before the save.
"""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from textual.widgets import Input, OptionList, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    banner_count,
    focus_and_enter,
    open_model_picker,
    pick_highlighted,
    screen_query,
    static_texts,
    transcript,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_loop import TurnCancelled
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.provider_setup import _default_provider_saver


def _mini_catalog() -> Any:
    from snow_agent.core.provider_catalog import ProviderCatalog

    return ProviderCatalog(
        {
            "minimax-cn": {
                "name": "MiniMax China",
                "api": "https://api.minimaxi.com/anthropic",
                "env": ["MINIMAX_API_KEY"],
                "models": {
                    "MiniMax-M2.5": {"name": "MiniMax M2.5", "reasoning": False},
                },
            },
            "zhipu": {
                "name": "Zhipu GLM",
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": ["ZHIPUAI_API_KEY"],
                "models": {
                    "glm-4.7": {
                        "name": "GLM-4.7",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    }
                },
            },
        }
    )



def _discovered() -> Any:
    from snow_agent.core.provider_models import DiscoveredModel

    return [
        DiscoveredModel(
            id="glm-4.6", name=None, reasoning=False, reasoning_options=(), source="endpoint"
        ),
        DiscoveredModel(
            id="glm-4.7",
            name="GLM-4.7",
            reasoning=True,
            reasoning_options=({"type": "effort", "values": ["low", "high"]},),
            source="endpoint",
        ),
    ]



def _curated_offline_rows() -> list[Any]:
    from snow_agent.core.provider_directory import curated_providers

    return curated_providers(None)



def _option_ids(picker: OptionList) -> list[Any]:
    return [option.id for option in picker.options]



def _header_texts(picker: OptionList) -> list[str]:
    return [
        str(option.prompt)
        for option in picker.options
        if option.disabled
    ]



async def wait_for_stage(app: Any, pilot: Any, selector: str) -> None:
    await wait_until(lambda: bool(app.query(selector)), pilot)
    await pilot.pause()



async def select_extended_provider(app: Any, pilot: Any, needle: str, provider_id: str) -> None:
    """Filter the provider page and confirm the non-curated catalog row.

    The extended rows appear once the background catalog loader has
    returned; the walk lands past the disabled "More from models.dev"
    header.
    """
    filter_input = app.query_one("#provider-filter", Input)
    filter_input.value = needle
    await wait_until(
        lambda: provider_id in _option_ids(app.query_one("#provider-list", OptionList)),
        pilot,
    )
    picker = app.query_one("#provider-list", OptionList)
    await pilot.press("down")
    await pilot.pause()
    while picker.get_option_at_index(picker.highlighted).id != provider_id:
        await pilot.press("down")
        await pilot.pause()
    await pilot.press("enter")



def test_provider_page_opens_instantly_lists_curated_rows_and_exposes_extended(
    tmp_path: Path,
) -> None:
    """The curated page renders while models.dev is still loading; the
    loaded catalog later adds the non-curated rows under the filter."""
    config_path = tmp_path / "models.yaml"
    gate = threading.Event()
    loader_calls: list[int] = []

    def loader() -> Any:
        loader_calls.append(1)
        assert gate.wait(timeout=10), "test did not release the catalog loader"
        return _mini_catalog()

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=loader,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            await wait_until(lambda: len(loader_calls) == 1, pilot)
            filter_input = app.query_one("#provider-filter", Input)
            assert filter_input.has_focus  # typing filters immediately
            picker = app.query_one("#provider-list", OptionList)
            # No loading stage: the bundled curated directory is already
            # listed while the loader thread is blocked on models.dev.
            assert "Select a model provider" in " ".join(static_texts(app, ".stage-title"))
            assert not app.query("#retry-catalog")
            assert "Loading the provider catalog" not in " ".join(static_texts(app, ".hint"))

            rows = _curated_offline_rows()
            ids = _option_ids(picker)
            assert ids[0] == "__custom__"  # Custom endpoint first on empty filter
            assert picker.highlighted == 0
            # Curated rows appear as a flat list with no group headers.
            assert [option for option in picker.options if option.disabled] == []
            assert ids[1:] == [row.provider.id for row in rows]
            assert ids[1] == "deepseek"
            assert picker.option_count == 1 + len(rows)
            assert all(option.id != "zhipu" for option in picker.options)  # not curated

            # Keyboard navigation walks the curated list cleanly.
            for _ in picker.options:
                await pilot.press("down")
                await pilot.pause()
                assert picker.get_option_at_index(picker.highlighted).disabled is False
            await pilot.press("up")
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).disabled is False

            # Filtering hits curated rows by keyword; no extended rows yet.
            filter_input.value = "zhip"
            await pilot.pause()
            picker = app.query_one("#provider-list", OptionList)
            assert _option_ids(picker) == ["zhipuai", "zhipuai-coding-plan"]
            await pilot.press("down")  # remember the highlight across the refresh
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == "zhipuai-coding-plan"

            # The catalog arrives: the page rebuilds, keeps the highlighted
            # row and appends the extended catalog providers.
            gate.set()
            await wait_until(
                lambda: "More from models.dev" in " ".join(_header_texts(picker)),
                pilot,
            )
            assert picker.get_option_at_index(picker.highlighted).id == "zhipuai-coding-plan"
            extended_header = next(
                index
                for index, option in enumerate(picker.options)
                if option.disabled and "More from models.dev" in str(option.prompt)
            )
            assert _option_ids(picker)[extended_header + 1] == "zhipu"

            # Selecting the extended row uses the catalog's base URL.
            await pilot.press("down")
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == "zhipu"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            assert (
                app.query_one("#base-url", Input).value
                == "https://open.bigmodel.cn/api/paas/v4"
            )

    asyncio.run(scenario())
    assert app.result is None  # never saved in this scenario



def test_provider_filter_matches_chinese_keywords(tmp_path: Path) -> None:
    """Chinese keywords from the directory rows find the curated providers."""
    config_path = tmp_path / "models.yaml"
    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=_unused_lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "智谱"
            await pilot.pause()
            picker = app.query_one("#provider-list", OptionList)
            ids = _option_ids(picker)
            assert not any(option.disabled for option in picker.options)
            assert ids == ["zhipuai", "zhipuai-coding-plan", "zai"]
            assert picker.get_option_at_index(picker.highlighted).id == "zhipuai"

    asyncio.run(scenario())





def test_filter_exposes_catalog_providers_without_a_cap(tmp_path: Path) -> None:
    """Catalog providers beyond the directory surface through the filter."""
    from snow_agent.core.provider_catalog import ProviderCatalog

    def catalog() -> Any:
        raw = {
            f"p{index:03d}": {
                "name": f"P{index:03d}",
                "api": f"https://api.example.com/p{index:03d}/v1",
            }
            for index in range(320)
        }
        return ProviderCatalog(raw)

    config_path = tmp_path / "models.yaml"
    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=catalog,
        model_lister=_discovered,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            assert app.query_one("#setup-key-hints").region.bottom <= app.size.height
            await pilot.resize_terminal(80, 48)
            await pilot.pause()
            assert app.query_one("#provider-list").region.height > app.size.height // 2
            app.query_one("#provider-filter", Input).value = "p319"
            await wait_until(
                lambda: "p319" in _option_ids(app.query_one("#provider-list", OptionList)),
                pilot,
            )
            picker = app.query_one("#provider-list", OptionList)
            assert "More from models.dev" in " ".join(_header_texts(picker))
            assert picker.option_count == 2  # one header + the one hit
            assert str(app.query_one("#provider-status", Static).content) == "1/1 · providers"
            assert picker.get_option_at_index(picker.highlighted).id == "p319"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            assert app.query_one("#base-url", Input).value == "https://api.example.com/p319/v1"

    asyncio.run(scenario())



def test_failed_catalog_loader_keeps_wizard_usable_and_hints_on_model_page(
    tmp_path: Path,
) -> None:
    """A broken models.dev never blocks the wizard: the curated page works
    end to end and the model page admits the missing metadata."""
    from snow_agent.core.errors import SnowError
    from snow_agent.core.provider_models import DiscoveredModel

    def broken_loader() -> Any:
        raise SnowError(
            "provider_catalog_unavailable",
            "The provider catalog could not be downloaded.",
            next_steps=("Retry.",),
        )

    async def lister(**kwargs: Any) -> list[Any]:
        return [
            DiscoveredModel(
                id="glm-4.6", name=None, reasoning=False, reasoning_options=(), source="endpoint"
            )
        ]

    config_path = tmp_path / "cfg" / "models.yaml"
    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=broken_loader,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            # The provider page shows no error and no Retry: it already works.
            await pilot.pause()
            assert not app.query("#retry-catalog")
            assert "provider_catalog_unavailable" not in " ".join(static_texts(app, ".hint"))
            assert app.check_action("wizard_back", ()) is False

            # Curated row (bundled endpoint facts) carries the whole flow.
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            picker = app.query_one("#provider-list", OptionList)
            assert picker.get_option_at_index(picker.highlighted).id == "zhipuai"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            assert (
                app.query_one("#base-url", Input).value
                == "https://open.bigmodel.cn/api/paas/v4"
            )
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "offline-key"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            assert any(
                "Model catalog (models.dev) unavailable" in text
                for text in static_texts(app, ".hint")
            )
            await pilot.press("enter")  # glm-4.6 has no thinking: saves directly
            await wait_until(lambda: app.result == config_path, pilot)

    asyncio.run(scenario())
    assert app.result == config_path



def test_setup_wizard_thinking_stage_saves_chosen_intensity_and_esc_returns(
    tmp_path: Path,
) -> None:
    """A model with reasoning options gains a thinking stage that opens on
    the model's default, saves the chosen intensity and walks back intact."""
    from snow_agent.core.agent_models import load_models_config, read_api_key

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            await select_extended_provider(app, pilot, "zhip", "zhipu")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            api_key = app.query_one("#api-key", Input)
            assert api_key.password is True
            api_key.value = "wizard-key-1"
            await pilot.press("enter")

            # Model stage: choose the reasoning model.
            await wait_for_stage(app, pilot, "#model-list")
            models = app.query_one("#model-list", OptionList)
            prompts = [str(option.prompt) for option in models.options]
            assert prompts[0].startswith("❯ glm-4.6")
            assert prompts[1].startswith("  glm-4.7") and "Thinking" in prompts[1]
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("enter")

            # Thinking stage: model id as a muted line, default preselected.
            await wait_for_stage(app, pilot, "#thinking-list")
            assert "Thinking intensity" in " ".join(static_texts(app, ".stage-title"))
            assert any(text.strip() == "glm-4.7" for text in static_texts(app, ".hint"))
            thinking = app.query_one("#thinking-list", OptionList)
            labels = [str(option.prompt).strip() for option in thinking.options]
            assert [label.lstrip("❯ ").strip() for label in labels] == ["low", "high"]
            assert labels[0].startswith("❯")  # no medium: the first is the default
            assert "↑/↓ select · enter confirm" in str(
                app.query_one("#setup-key-hints", Static).content
            )
            # esc returns to the model list with its rows intact.
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#model-list")
            models = app.query_one("#model-list", OptionList)
            assert [option.id for option in models.options] == ["glm-4.6", "glm-4.7"]
            # forward again: choose glm-4.7, then the second intensity
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#thinking-list")
            thinking = app.query_one("#thinking-list", OptionList)
            assert thinking.get_option_at_index(thinking.highlighted).id == "0"
            await pilot.press("down")
            await pilot.pause()
            await pilot.press("enter")  # high: stores the choice and saves

            await wait_until(lambda: app.result is not None, pilot)

    asyncio.run(scenario())
    assert app.result == config_path
    config = load_models_config(config_path)
    assert [entry.id for entry in config.entries] == ["zhipu/glm-4.6", "zhipu/glm-4.7"]
    assert config.default_id == "zhipu/glm-4.7"
    assert read_api_key(config.entries[0]) == "wizard-key-1"
    assert config.entries[1].reasoning is True
    assert config.entries[1].reasoning_options == (
        {"type": "effort", "values": ["low", "high"]},
    )
    # First run persists the chosen intensity for the first chat session.
    assert config.saved_thinking is not None and config.saved_thinking.value == "high"



def test_setup_wizard_plain_model_saves_without_thinking_stage(tmp_path: Path) -> None:
    from snow_agent.core.agent_models import load_models_config

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()[:1]  # glm-4.6 has no reasoning options

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            await select_extended_provider(app, pilot, "zhip", "zhipu")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            await pilot.press("enter")  # single enter saves and exits immediately

            await wait_until(lambda: app.result is not None, pilot)
            assert not app.query("#thinking-list")

    asyncio.run(scenario())
    assert app.result == config_path
    config = load_models_config(config_path)
    assert [entry.id for entry in config.entries] == ["zhipu/glm-4.6"]
    assert config.default_id == "zhipu/glm-4.6"
    assert config.saved_thinking is None



def test_setup_wizard_esc_back_preserves_form_draft(tmp_path: Path) -> None:
    config_path = tmp_path / "models.yaml"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            app.query_one("#base-url", Input).value = "https://custom.zhipu.example/v4"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-2"
            await pilot.press("enter")  # fetch
            await wait_for_stage(app, pilot, "#model-list")
            # esc walks back: models -> api_key (key intact)
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#api-key")
            assert app.query_one("#api-key", Input).value == "wizard-key-2"
            # esc again: api_key -> base_url (edited URL intact)
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#base-url")
            assert app.query_one("#base-url", Input).value == "https://custom.zhipu.example/v4"
            # esc again: base_url -> providers (query intact, Back hidden)
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#provider-filter")
            assert app.query_one("#provider-filter", Input).value == "zhip"
            assert app.check_action("wizard_back", ()) is False
            # esc on the root stage does nothing harmful
            await pilot.press("escape")
            await pilot.pause()
            assert app.query("#provider-filter")
            # forward again: retained URL & key are enough to fetch
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            await pilot.press("enter")  # api-key retained → fetch
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert app.result is None  # never saved



def test_setup_wizard_field_validation_focuses_offender(tmp_path: Path) -> None:
    config_path = tmp_path / "models.yaml"
    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=_unused_lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            # custom endpoint via keyboard: first option is pre-highlighted
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#custom-id")
            custom_id = app.query_one("#custom-id", Input)
            assert custom_id.has_focus
            assert custom_id.cursor_blink is False
            assert "custom name" in custom_id.placeholder.lower()
            assert custom_id.region.height == 2
            assert custom_id.styles.border.top[0] == ""
            assert custom_id.styles.border.bottom[0] == "solid"
            labels = [str(w.content) for w in app.query("#setup-body .field-label")]
            assert any("Provider name (ID)" in text for text in labels)
            assert "Protocol" in labels
            protocol_current = app.query_one("#custom-protocol SelectCurrent")
            assert protocol_current.styles.border.top[0] == ""
            assert protocol_current.styles.border.bottom[0] == "solid"
            assert protocol_current.styles.border.bottom[1] != custom_id.styles.border.bottom[1]
            # enter with an empty id: the error names the field and keeps it
            await pilot.press("enter")
            await pilot.pause()
            assert "invalid_provider_id" in str(
                app.query_one("#cred-status", Static).content
            )
            assert custom_id.has_focus
            await type_text(pilot, "my-vllm")
            await pilot.press("enter")  # custom-id → base-url step
            await wait_for_stage(app, pilot, "#base-url")
            base_url = app.query_one("#base-url", Input)
            assert base_url.has_focus
            # invalid base URL keeps focus and reports invalid_base_url
            base_url.value = "ftp://bad"
            await pilot.press("enter")
            await pilot.pause()
            assert "invalid_base_url" in str(
                app.query_one("#cred-status", Static).content
            )
            assert base_url.has_focus
            base_url.value = "https://my.endpoint/v1"
            await pilot.press("enter")  # base-url → api-key step
            await wait_for_stage(app, pilot, "#api-key")
            assert app.query_one("#api-key", Input).has_focus
            await pilot.press("enter")  # submit with no key
            await pilot.pause()
            status = str(app.query_one("#cred-status", Static).content)
            assert "missing_api_key" in status
            assert app.query_one("#api-key", Input).has_focus

    asyncio.run(scenario())



async def _unused_lister(**kwargs: Any) -> list[Any]:
    return []



def test_setup_wizard_fetch_failure_then_retry(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError

    config_path = tmp_path / "models.yaml"
    calls: list[int] = []

    async def lister(**kwargs: Any) -> list[Any]:
        calls.append(1)
        if len(calls) == 1:
            raise SnowError(
                "model_auth_failed",
                "The endpoint rejected the credentials while listing models (HTTP 401).",
                next_steps=("Check the API key and base URL, then retry the fetch.",),
            )
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")
            await wait_until(
                lambda: "model_auth_failed"
                in str(app.query_one("#cred-status", Static).content),
                pilot,
            )
            # retry directly by pressing enter on the key again
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert len(calls) == 2



def test_setup_wizard_slow_fetch_does_not_pull_back_after_leaving(
    tmp_path: Path,
) -> None:
    """A late fetch result must not drag the user to a stage they left."""
    config_path = tmp_path / "models.yaml"
    release = asyncio.Event()
    calls: list[int] = []

    async def lister(**kwargs: Any) -> list[Any]:
        calls.append(1)
        await release.wait()
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")  # URL advances to API key
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await pilot.press("enter")  # slow fetch starts
            await wait_until(
                lambda: "Fetching models"
                in str(app.query_one("#cred-status", Static).content),
                pilot,
            )
            # walk back to base_url then providers while the request is in flight
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#provider-list")
            release.set()
            for _ in range(10):
                await pilot.pause()
            # the late result landed but must not have advanced the stage
            assert not app.query("#model-list")
            assert app.query("#provider-list")
            # forward again: the retained draft is enough to fetch and pass
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            await pilot.press("enter")  # api-key retained → fetch
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert len(calls) == 2
    assert app.result is None  # never saved in this scenario



def test_busy_fetch_line_animates_and_stops_when_done(tmp_path: Path) -> None:
    """While the model lister is pending the status line carries a spinner
    frame and elapsed seconds, changes over time, and stops afterwards."""
    config_path = tmp_path / "models.yaml"
    release = asyncio.Event()

    async def lister(**kwargs: Any) -> list[Any]:
        await release.wait()
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            await select_extended_provider(app, pilot, "zhip", "zhipu")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "busy-key"
            await pilot.press("enter")
            status = app.query_one("#cred-status", Static)
            await wait_until(
                lambda: "Fetching models from the provider…" in str(status.content),
                pilot,
            )
            first = str(status.content)
            assert first[0] in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
            assert re.search(r"· \d+s$", first.rstrip())
            await asyncio.sleep(0.4)
            await pilot.pause()
            second = str(status.content)
            assert second != first  # spinner frame and/or seconds advanced
            release.set()
            await wait_for_stage(app, pilot, "#model-list")
            # the wait ended: the idle wizard writes nothing more
            assert str(status.content) == ""
            assert status.display is False

    asyncio.run(scenario())
    assert app.result is None



def test_setup_wizard_double_ctrl_c_quit_with_broken_catalog(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError

    def broken_loader() -> Any:
        raise SnowError(
            "provider_catalog_unavailable",
            "The provider catalog could not be downloaded.",
            next_steps=("Retry.",),
        )

    app = tui.ProviderSetupApp(
        config_path=tmp_path / "models.yaml",
        catalog_loader=broken_loader,
        model_lister=_unused_lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-filter")
            assert app.check_action("wizard_back", ()) is False
            # 1st ctrl+c shows exit confirmation and stays alive
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            hint = app.query_one("#setup-exit-status", Static)
            assert hint.display is True
            assert "Press ctrl+c again to quit." in str(hint.content)
            # Another key cancels confirmation
            await pilot.press("tab")
            await pilot.pause()
            assert hint.display is False
            assert app.is_running
            # Two consecutive ctrl+c presses quit without saving
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running
            assert app.result is None

    asyncio.run(scenario())



def test_setup_wizard_double_ctrl_c_works_while_input_focused(tmp_path: Path) -> None:
    app = tui.ProviderSetupApp(
        config_path=tmp_path / "models.yaml",
        catalog_loader=_mini_catalog,
        model_lister=_unused_lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-filter")
            assert app.query_one("#provider-filter", Input).has_focus
            # Even with Input focused, ctrl+c uses the unified exit confirmation
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert app.is_running
            assert "Press ctrl+c again to quit." in str(
                app.query_one("#setup-exit-status", Static).content
            )
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running
            assert app.result is None

    asyncio.run(scenario())



def test_setup_wizard_and_model_picker_tolerate_corrupted_catalog(
    tmp_path: Path, snow_config: Path,
) -> None:
    """Wizard and /model keep working with missing/corrupted catalog fields.

    The corrupted record only affects the non-curated row exposed through
    the filter; the curated page itself comes from the bundled directory.
    """
    from snow_agent.core.agent_models import load_models_config
    from snow_agent.core.provider_catalog import ProviderCatalog
    from snow_agent.core.provider_models import DiscoveredModel

    corrupted_catalog = ProviderCatalog(
        {
            "broken/id": {"name": "Broken", "api": "https://api.example.com/v1"},
            "bad-url": {"name": "Bad URL", "api": "ftp://nope"},
            "zhipu": {
                "name": ["Not a string"],  # degrades to 'zhipu'
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": 12345,
                "models": {
                    "glm-degraded": {
                        "name": {"bad": 1},
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": 999},  # bad type
                            {"type": "unknown_kind"},
                        ],
                    },
                    "glm-healthy": {
                        "name": "GLM Healthy",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    },
                },
            },
        }
    )

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[DiscoveredModel]:
        catalog_models = kwargs.get("catalog_models") or ()
        return [
            DiscoveredModel(
                id=m.id,
                name=m.name,
                reasoning=m.reasoning,
                reasoning_options=m.reasoning_options,
                source="catalog",
            )
            for m in catalog_models
        ]

    wizard = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=lambda: corrupted_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def run_wizard() -> None:
        async with wizard.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(wizard, pilot, "#provider-list")
            # The curated page ignores the corrupted catalog completely.
            assert "deepseek" in _option_ids(wizard.query_one("#provider-list", OptionList))
            await select_extended_provider(wizard, pilot, "zhip", "zhipu")
            await wait_for_stage(wizard, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(wizard, pilot, "#api-key")
            wizard.query_one("#api-key", Input).value = "wizard-key-corrupt"
            await pilot.press("enter")
            await wait_for_stage(wizard, pilot, "#model-list")
            models_list = wizard.query_one("#model-list", OptionList)
            prompts = [str(opt.prompt) for opt in models_list.options]
            # glm-degraded degraded to no-thinking; glm-healthy kept thinking.
            assert prompts[0].startswith("❯ glm-degraded") and "Thinking" not in prompts[0]
            assert prompts[1].startswith("  glm-healthy") and "Thinking" in prompts[1]
            models_list.highlighted = 0
            await focus_and_enter(pilot, models_list)
            await wait_until(lambda: wizard.result is not None, pilot)

    asyncio.run(run_wizard())
    config = load_models_config(config_path)
    assert [e.id for e in config.entries] == ["zhipu/glm-degraded", "zhipu/glm-healthy"]
    assert config.entries[0].reasoning is False
    assert config.entries[0].reasoning_options == ()

    # Now drive AgentTuiApp /model on the saved entries: switching to degraded
    # model skips thinking picker and does not crash.
    degraded_entry, healthy_entry = config.entries
    session = FakeTuiSession(healthy_entry, [])
    chat_app = tui.AgentTuiApp(
        entries=config.entries,
        entry=healthy_entry,
        tools=WorkspaceTools(tmp_path),
        workspace=tmp_path,
        session_factory=lambda entry, tools, thinking=None: session,
        config_path=config_path,
    )

    async def run_chat() -> None:
        async with chat_app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, chat_app)
            await pilot.press("right")
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == "zhipu/glm-degraded"
            )
            await pick_highlighted(pilot, picker)
            await wait_until(
                lambda: chat_app.current_entry.id == "zhipu/glm-degraded", pilot
            )
            assert chat_app.current_thinking is None

    asyncio.run(run_chat())



def _seed_config(tmp_path: Path) -> tuple[Path, Path]:
    """A one-provider models.yaml (api_key_file, no inline key) in the workspace."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.key").write_text("seed-key-1\n", encoding="utf-8")
    config_path = ws / "models.yaml"
    config_path.write_text(
        "default_model: openai-cn/gpt-test\n"
        "providers:\n"
        "  - id: openai-cn\n"
        "    name: OpenAI China\n"
        "    protocol: openai\n"
        "    base_url: https://api.example.com/v1\n"
        "    api_key_file: seed.key\n"
        "    models:\n"
        "      - id: gpt-test\n"
        "        name: GPT Test\n",
        encoding="utf-8",
    )
    return config_path, ws



def _seed_zhipu_config(tmp_path: Path) -> tuple[Path, Path]:
    """A one-provider models.yaml whose current model is the plain glm-4.6."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "seed.key").write_text("seed-key-1\n", encoding="utf-8")
    config_path = ws / "models.yaml"
    config_path.write_text(
        "default_model: zhipu/glm-4.6\n"
        "providers:\n"
        "  - id: zhipu\n"
        "    name: Zhipu GLM\n"
        "    protocol: openai\n"
        "    base_url: https://open.bigmodel.cn/api/paas/v4\n"
        "    api_key_file: seed.key\n"
        "    models:\n"
        "      - id: glm-4.6\n"
        "      - id: glm-4.7\n"
        "        reasoning: true\n"
        "        reasoning_options:\n"
        "          - type: effort\n"
        "            values: [low, high]\n",
        encoding="utf-8",
    )
    return config_path, ws



def _decision_directory_down() -> Any:
    """Stand in for an unreachable decision directory: the bundled providers remain."""
    raise OSError("decision directory unreachable")


def _make_connect_app(
    tmp_path: Path,
    config_path: Path,
    ws: Path,
    lister: Any,
    sessions: dict[str, FakeTuiSession] | None = None,
    saver: Any = None,
    decision_catalog_loader: Any = _decision_directory_down,
) -> tuple[Any, Any]:
    """The chat app over the seeded config with the wizard collaborators injected."""
    from snow_agent.core.agent_models import load_models_config

    config = load_models_config(config_path)
    store: dict[str, FakeTuiSession] = sessions if sessions is not None else {}

    def factory(entry: Any, tools: Any, thinking: Any = None) -> FakeTuiSession:
        if entry.id not in store:
            store[entry.id] = FakeTuiSession(entry, [])
        created.append(store[entry.id])
        return store[entry.id]

    created: list[FakeTuiSession] = []
    tools = WorkspaceTools(ws)
    app = tui.AgentTuiApp(
        entries=config.entries,
        entry=config.entries[0],
        tools=tools,
        workspace=ws,
        session_factory=factory,
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        provider_saver=saver if saver is not None else _default_provider_saver,
        decision_catalog_loader=decision_catalog_loader,
    )
    app.created_sessions = created
    return app, tools



async def wait_for_field(app: Any, pilot: Any, field_id: str) -> None:
    """Each wizard step assigns focus after the new controls have rendered."""
    await wait_until(lambda: getattr(app.screen.focused, "id", None) == field_id, pilot)


async def open_connect_wizard(pilot: Any, app: Any) -> None:
    """Type /connect through the menu and wait for the wizard's provider page."""
    await type_text(pilot, "/connect")
    await pilot.press("enter")
    await wait_for_field(app, pilot, "provider-filter")


def test_connect_wizard_switches_session_to_chosen_model_and_intensity(
    tmp_path: Path, snow_config: Path,
) -> None:
    """The full /connect loop on a seeded one-provider config.

    Saving merges the second provider into the loaded models.yaml, switches
    the running session to the chosen model (same session object, history
    intact), remembers it as the default, and refreshes the grouped /model
    picker. Both switches share the same startup banner.
    """
    from snow_agent.core.agent_models import load_models_config, read_api_key

    config_path, ws = _seed_config(tmp_path)
    key_marker = "connect-key-9"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app, tools = _make_connect_app(tmp_path, config_path, ws, lister)
    before_bytes = config_path.read_bytes()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            seeded_session = app.created_sessions[0]
            # seeded config carries no inline key: the file tools can read it
            assert tools.execute("Read", {"file_path": "models.yaml"})["ok"] is True

            # /connect is a menu candidate and opens the wizard as a modal
            await type_text(pilot, "/co")
            menu = app.query_one("#command-menu", Static)
            menu_text = str(menu.content)
            assert "/connect" in menu_text
            await type_text(pilot, "nnect")
            await pilot.press("enter")
            await wait_for_field(app, pilot, "provider-filter")
            assert len(app.screen_stack) == 2
            assert app.screen.outer_size == app.size
            assert app.screen.query_one("#provider-list").size.height > app.size.height // 2
            title = app.screen.query_one("#connect-title", Static)
            tabs = app.screen.query_one("#connect-tabs", Static)
            hint = app.screen.query_one("#connect-switch-hint", Static)
            assert str(title.content) == "Connect your providers"
            assert str(tabs.content).split() == ["[LLM]", "Web", "Search", "Decision", "model"]
            assert str(hint.content) == "←/→ switch"
            assert hint.styles.color.hex == "#60FDFF"
            assert not hint.rich_style.bold
            assert title.region.bottom <= tabs.region.y == hint.region.y
            assert hint.region.right == app.screen.content_region.right

            # provider (extended zhipu row) → base URL → masked key → models
            await select_extended_provider(app.screen, pilot, "zhip", "zhipu")
            await wait_for_field(app, pilot, "base-url")
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_field(app, pilot, "api-key")
            key_input = app.screen.query_one("#api-key", Input)
            assert key_input.password is True
            key_input.value = key_marker
            await pilot.press("enter")
            await wait_for_field(app, pilot, "model-list")
            await pilot.press("enter")  # glm-4.6 (no thinking): save, switch, return

            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            await wait_until(lambda: "Switched to zhipu/glm-4.6." in transcript(app), pilot)
            chat_text = transcript(app)
            assert key_marker not in chat_text  # the key never enters the chat
            assert app.query_one("#input", TextArea).has_focus
            # the wizard's choice applied to the running session and stuck
            assert app.current_entry.id == "zhipu/glm-4.6"
            assert banner_count(app) == 1
            assert transcript_lines(app)[3].endswith("glm-4.6")
            assert str(app.query_one("#status-model", Static).content).startswith("glm-4.6 ·")
            assert app.current_thinking is None
            assert app.created_sessions == [seeded_session]  # same session, history intact
            assert load_models_config(config_path).default_id == "zhipu/glm-4.6"

            # The refreshed picker exposes both providers as separate tabs.
            picker = await open_model_picker(pilot, app)
            tabs = app.screen.query_one("#model-tabs", Static)
            assert "[Favorites]   OpenAI China   Zhipu GLM" in str(tabs.content)
            await pilot.press("right")
            assert [option.id for option in picker.options] == ["openai-cn/gpt-test"]
            await pilot.press("right")
            assert "[Zhipu GLM]" in str(tabs.content)
            assert any(option.id == "zhipu/glm-4.6" for option in picker.options)
            assert all(not option.disabled for option in picker.options)

            # switch to the added thinking model: picker, context preserved
            search = app.screen.query_one("#picker-search", Input)
            search.value = "glm-4.7"
            await pilot.pause()
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            await pilot.press("down")  # high
            await pilot.press("enter")
            await wait_until(
                lambda: app.current_thinking and app.current_thinking.effort == "high", pilot
            )
            assert app.created_sessions == [seeded_session]  # same session, history intact
            assert "Switched to zhipu/glm-4.7 (thinking: high)." in transcript(app)
            assert transcript_lines(app)[3].endswith("glm-4.7 · high")
            assert banner_count(app) == 1

    asyncio.run(scenario())
    assert config_path.read_bytes() != before_bytes  # the wizard really saved

    merged = load_models_config(config_path)
    assert [entry.id for entry in merged.entries] == [
        "openai-cn/gpt-test",
        "zhipu/glm-4.6",
        "zhipu/glm-4.7",
    ]
    assert merged.default_id == "zhipu/glm-4.7"  # the explicit switch is remembered
    assert merged.saved_thinking is not None and merged.saved_thinking.value == "high"
    assert read_api_key(merged.entries[0]) == "seed-key-1"
    assert read_api_key(merged.entries[1]) == key_marker
    # the running session's file tools read the saved config like any file
    assert tools.execute("Read", {"file_path": "models.yaml"})["ok"] is True
    assert tools.execute("Read", {"file_path": "seed.key"})["ok"] is True



def test_connect_reselecting_current_model_posts_already_current_note(
    tmp_path: Path,
) -> None:
    """/connect saving the provider the session already runs on changes
    nothing: the note says so and no switch banner appears."""
    from snow_agent.core.agent_models import load_models_config

    config_path, ws = _seed_zhipu_config(tmp_path)

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app, _tools = _make_connect_app(tmp_path, config_path, ws, lister)
    before_bytes = config_path.read_bytes()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            session = app.created_sessions[0]
            await open_connect_wizard(pilot, app)
            await select_extended_provider(app.screen, pilot, "zhip", "zhipu")
            await wait_for_field(app, pilot, "base-url")
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_field(app, pilot, "api-key")
            app.screen.query_one("#api-key", Input).value = "refreshed-key"
            await pilot.press("enter")
            await wait_until(
                lambda: bool(app.screen.query("#model-list"))
                and app.screen.query_one("#model-list", OptionList).has_focus, pilot
            )
            await pilot.press("enter")  # glm-4.6, the current model and intensity

            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            await wait_until(
                lambda: "Saved zhipu/glm-4.6 · already the current model" in transcript(app),
                pilot,
            )
            assert "Switched to" not in transcript(app)
            assert app.created_sessions == [session]
            assert app.current_entry.id == "zhipu/glm-4.6"
            assert app.query_one("#input", TextArea).has_focus
            assert load_models_config(config_path).default_id == "zhipu/glm-4.6"

    asyncio.run(scenario())
    assert config_path.read_bytes() != before_bytes  # the provider section was rewritten



def test_connect_cancel_and_fetch_error_return_to_chat_without_changes(
    tmp_path: Path,
) -> None:
    """Backing out after a failed fetch leaves the config and session untouched."""
    config_path, ws = _seed_config(tmp_path)

    async def lister(**kwargs: Any) -> list[Any]:
        from snow_agent.core.errors import SnowError

        raise SnowError(
            "model_request_failed",
            "The endpoint rejected the request.",
            next_steps=("Check the base URL and key, then retry.",),
        )

    app, tools = _make_connect_app(tmp_path, config_path, ws, lister)
    before_bytes = config_path.read_bytes()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            session = app.created_sessions[0]
            await open_connect_wizard(pilot, app)
            filter_input = app.screen.query_one("#provider-filter", Input)
            filter_input.value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_field(app, pilot, "base-url")
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_field(app, pilot, "api-key")
            app.screen.query_one("#api-key", Input).value = "doomed-key"
            await pilot.press("enter")

            # the fetch error surfaces in the wizard and never reaches the chat
            status = app.screen.query_one("#cred-status", Static)
            await wait_until(lambda: "model_request_failed" in str(status.content), pilot)
            chat_text = transcript(app)
            assert "model_request_failed" not in chat_text
            assert "doomed-key" not in chat_text

            await pilot.press("ctrl+c")
            await wait_for_field(app, pilot, "base-url")
            await pilot.press("enter")
            await wait_for_field(app, pilot, "api-key")
            assert app.screen.query_one("#api-key", Input).value == ""
            await pilot.press("ctrl+c")
            await wait_for_field(app, pilot, "base-url")
            await pilot.press("ctrl+c")
            await wait_until(lambda: bool(app.screen.query("#provider-list")), pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert not app._exit_window_open
            assert config_path.read_bytes() == before_bytes
            assert app.created_sessions == [session]
            assert app.query_one("#input", TextArea).has_focus
            assert "Saved" not in transcript(app)

    asyncio.run(scenario())
    assert config_path.read_bytes() == before_bytes



@pytest.mark.parametrize("command", ["/connect", "/provider"])
def test_connect_refused_while_turn_running_keeps_draft(tmp_path: Path, command: str) -> None:
    config_path, ws = _seed_config(tmp_path)

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app, _tools = _make_connect_app(tmp_path, config_path, ws, lister)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            session = app.created_sessions[0]
            session.turns = [[WaitCancel(), TurnCancelled(files=())]]
            app._input.text = "hello"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)

            await type_text(pilot, command)
            await pilot.press("enter")
            await wait_until(
                lambda: "Finish or cancel the current turn" in transcript(app), pilot
            )
            assert len(app.screen_stack) == 1  # no wizard opened
            assert app._input.text == command  # draft stays for editing

            await pilot.press("ctrl+c")  # stop the turn before teardown
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())



def test_confirmed_save_finishes_before_wizard_can_leave(tmp_path: Path) -> None:
    from threading import Event

    config_path = tmp_path / "models.yaml"
    started, release = Event(), Event()
    saves = []

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    def saver(path: Path, provider: dict[str, Any], *, default_model: str) -> Path:
        saves.append(default_model)
        started.set()
        assert release.wait(timeout=10), "test did not release the save worker"
        return _default_provider_saver(path, provider, default_model=default_model)

    app = tui.ProviderSetupApp(
        config_path=config_path, catalog_loader=_mini_catalog, model_lister=lister, saver=saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            try:
                await wait_for_stage(app, pilot, "#provider-list")
                app.query_one("#provider-filter", Input).value = "zhip"
                await pilot.pause()
                await pilot.press("enter")
                await wait_for_stage(app, pilot, "#base-url")
                await pilot.press("enter")
                await wait_for_stage(app, pilot, "#api-key")
                app.query_one("#api-key", Input).value = "save-key"
                await pilot.press("enter")
                await wait_for_stage(app, pilot, "#model-list")
                await pilot.press("enter")
                assert await asyncio.to_thread(started.wait, 5)
                await pilot.press("escape", "ctrl+c", "ctrl+c", "enter")
                assert app.query("#model-list")
                assert "Saving configuration" in str(app.query_one("#save-status", Static).content)
                assert app.result is None and not config_path.exists()
            finally:
                release.set()
            await wait_until(lambda: app.result == config_path, pilot)

    asyncio.run(scenario())
    assert len(saves) == 1
    assert config_path.is_file()



def _openai_catalog() -> Any:
    from snow_agent.core.provider_catalog import ProviderCatalog

    return ProviderCatalog(
        {
            "openai": {
                "name": "OpenAI",
                "npm": "@ai-sdk/openai",
                "env": ["OPENAI_API_KEY"],
                "doc": "https://platform.openai.com/docs",
                "models": {"gpt-test": {"name": "GPT Test", "reasoning": False}},
            }
        }
    )



def test_setup_wizard_prefills_bundled_openai_endpoint_and_keeps_edits(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "models.yaml"
    captured: list[dict[str, Any]] = []

    async def lister(**kwargs: Any) -> list[Any]:
        captured.append(kwargs)
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_openai_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            picker = app.query_one("#provider-list", OptionList)
            labels = [str(option.prompt) for option in picker.options]
            assert any("OpenAI" in label and label.endswith("openai") for label in labels)
            app.query_one("#provider-filter", Input).value = "openai"
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == "openai"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            assert "protocol: openai" in "\n".join(static_texts(app, ".hint"))
            base_url = app.query_one("#base-url", Input)
            assert base_url.value == "https://api.openai.com/v1"
            base_url.value = "https://override.example/v1"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "openai-key"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")

    asyncio.run(scenario())
    assert captured[0]["base_url"] == "https://override.example/v1"
    assert captured[0]["protocol"] == "openai"



def test_setup_wizard_narrow_terminal_keeps_lists_and_actions_visible(tmp_path: Path) -> None:
    config_path = tmp_path / "models.yaml"

    async def lister(**kwargs: Any) -> list[Any]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(56, 18)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            plist = app.query_one("#provider-list", OptionList)
            assert plist.region.height >= 3
            assert plist.region.bottom <= 17
            await pilot.press("enter")  # custom endpoint
            await wait_for_stage(app, pilot, "#custom-next")
            btn = app.query_one("#custom-next")
            assert btn.region.bottom <= 17
            await pilot.press("escape")
            await wait_for_stage(app, pilot, "#provider-filter")
            app.query_one("#provider-filter", Input).value = "zhip"
            await pilot.pause()
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "k"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            mlist = app.query_one("#model-list", OptionList)
            save_status = app.query_one("#save-status", Static)
            assert mlist.region.height >= 2
            assert save_status.region.bottom <= 17

    asyncio.run(scenario())



def test_setup_wizard_custom_endpoint_resolves_catalog_by_base_url(
    tmp_path: Path,
) -> None:
    """A custom slug whose base URL equals a catalog api_base inherits its metadata."""
    config_path = tmp_path / "models.yaml"
    captured: list[dict[str, Any]] = []
    saved: list[dict[str, Any]] = []

    async def lister(**kwargs: Any) -> list[Any]:
        captured.append(kwargs)
        return _discovered()

    def saver(path: Path, provider: dict[str, Any], *, default_model: str) -> Path:
        saved.append(provider)
        return _default_provider_saver(path, provider, default_model=default_model)

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            await pilot.press("enter")  # first option: Custom endpoint
            await wait_for_stage(app, pilot, "#custom-id")
            app.query_one("#custom-id", Input).value = "myrelay"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            # zhipu's catalog api_base under a different slug
            app.query_one("#base-url", Input).value = "https://open.bigmodel.cn/api/paas/v4"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "relay-key"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            await pilot.press("enter")  # save and exit

    asyncio.run(scenario())
    # The zhipu catalog models backed the custom endpoint's discovery.
    assert [model.id for model in captured[0]["catalog_models"]] == ["glm-4.7"]
    assert captured[0]["catalog_provider_id"] == "zhipu"
    # A base-URL-only match never renames the custom slug.
    assert "name" not in saved[0]
    assert app.result == config_path



@pytest.mark.parametrize(
    ("model_id", "levels", "selected"),
    [
        ("glm-4.7", ["low", "high"], "high"),
        ("alias", ["Use endpoint settings", "low", "medium", "high", "xhigh", "max"], "high"),
        ("alias", ["Use endpoint settings", "low", "medium", "high", "xhigh", "max"], None),
    ],
)
def test_setup_wizard_custom_endpoint_chooses_thinking_before_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    model_id: str, levels: list[str], selected: str | None,
) -> None:
    from snow_agent.core import provider_models
    from snow_agent.core.agent_models import default_thinking, load_models_config
    from snow_agent.core.model_thinking import translate_thinking_params

    config_path = tmp_path / "models.yaml"
    captured: list[dict[str, Any]] = []

    async def listing(**kwargs: Any) -> list[Any]:
        return [provider_models.EndpointModel(model_id, None, context_window=1000000)]

    monkeypatch.setattr(provider_models, "list_endpoint_models", listing)

    async def lister(**kwargs: Any) -> list[Any]:
        captured.append(kwargs)
        return await provider_models.discover_models(**kwargs)

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            await pilot.press("enter")  # first option: Custom endpoint
            await wait_for_stage(app, pilot, "#custom-id")
            app.query_one("#custom-id", Input).value = "myrelay"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            app.query_one("#base-url", Input).value = "https://my.endpoint/v1"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "relay-key"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#thinking-list")
            assert not config_path.exists()
            picker = app.query_one("#thinking-list", OptionList)
            assert [str(row.prompt).lstrip("❯ ").strip() for row in picker.options] == levels
            assert picker.highlighted == 0
            if selected:
                picker.highlighted = levels.index(selected)
            await focus_and_enter(pilot, picker)
            await wait_until(lambda: app.result is not None, pilot)

    asyncio.run(scenario())
    assert captured[0]["catalog_models"] == []
    assert captured[0]["catalog_provider_id"] is None
    config = load_models_config(config_path)
    assert config.default_id == f"myrelay/{model_id}"
    entry, = config.entries
    assert entry.context_window == 1000000
    assert (config.saved_thinking.value if config.saved_thinking else None) == selected
    actual = config.saved_thinking or default_thinking(entry)
    assert translate_thinking_params(entry, [], actual) == (
        {"reasoning_effort": selected} if selected else {}
    )


def test_setup_wizard_minimax_row_offers_and_saves_retained_m27(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MiniMax row lists MiniMax-M2.7 through the real curation and saves it."""
    import yaml

    from snow_agent.core import provider_models
    from snow_agent.core.provider_catalog import ProviderCatalog

    def minimax_catalog() -> Any:
        return ProviderCatalog(
            {
                "minimax-cn": {
                    "name": "MiniMax China",
                    "api": "https://api.minimax.cn/anthropic/v1",
                    "env": ["MINIMAX_API_KEY"],
                    "models": {
                        "MiniMax-M2.7": {
                            "name": "MiniMax-M2.7",
                            "status": "deprecated",
                            "family": "minimax-m",
                            "release_date": "2026-03-18",
                            "reasoning": True,
                            "tool_call": True,
                            "limit": {"context": 204800},
                        },
                        "MiniMax-M2.7-highspeed": {
                            "status": "deprecated",
                            "family": "minimax-m",
                            "release_date": "2026-03-18",
                            "reasoning": True,
                        },
                        "MiniMax-M4": {
                            "name": "MiniMax-M4",
                            "family": "minimax-m",
                            "release_date": "2026-12-03",
                            "reasoning": True,
                            "reasoning_options": [{"type": "effort", "values": ["low", "high"]}],
                        },
                    },
                }
            }
        )

    class FakeModels:
        async def list(self) -> Any:
            return SimpleNamespace(
                data=[
                    SimpleNamespace(id=model_id)
                    for model_id in (
                        "MiniMax-M2.5",
                        "MiniMax-M2.7",
                        "MiniMax-M2.7-highspeed",
                        "MiniMax-M4",
                    )
                ]
            )

    class FakeClient:
        models = FakeModels()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        provider_models, "_anthropic_listing_client", lambda base_url, api_key: FakeClient()
    )
    config_path = tmp_path / "cfg" / "models.yaml"
    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=minimax_catalog,
        saver=_default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await wait_for_stage(app, pilot, "#provider-list")
            # "(minimax-cn)" hits the id of the MiniMax row alone.
            app.query_one("#provider-filter", Input).value = "(minimax-cn)"
            await wait_until(
                lambda: _option_ids(app.query_one("#provider-list", OptionList))
                == ["minimax-cn"],
                pilot,
            )
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#base-url")
            assert (
                app.query_one("#base-url", Input).value
                == "https://api.minimax.cn/anthropic/v1"
            )
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#api-key")
            app.query_one("#api-key", Input).value = "minimax-key"
            await pilot.press("enter")
            await wait_for_stage(app, pilot, "#model-list")
            assert _option_ids(app.query_one("#model-list", OptionList)) == [
                "MiniMax-M4",
                "MiniMax-M2.7",
            ]
            await pilot.press("down")
            await pilot.press("enter")  # no thinking levels: saves and exits
            await wait_until(lambda: app.result == config_path, pilot)
            assert not app.query("#thinking-list")

    asyncio.run(scenario())
    doc = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    provider_doc = doc["providers"][0]
    assert provider_doc["id"] == "minimax-cn"
    assert [model["id"] for model in provider_doc["models"]] == [
        "MiniMax-M4",
        "MiniMax-M2.7",
    ]
    assert provider_doc["models"][1]["reasoning"] is True
    assert "reasoning_options" not in provider_doc["models"][1]
    assert doc["default_model"] == "minimax-cn/MiniMax-M2.7"


def test_connect_background_discovery_preserves_other_tab_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, ws = _seed_config(tmp_path)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path))
    release = asyncio.Event()
    started = asyncio.Event()

    async def lister(**kwargs: Any) -> list[Any]:
        assert kwargs["protocol"] == "anthropic"
        started.set()
        await release.wait()
        return _discovered()

    app, _tools = _make_connect_app(tmp_path, config_path, ws, lister)

    async def scenario() -> None:
        async with app.run_test(size=(100, 26)) as pilot:
            await open_connect_wizard(pilot, app)
            await pilot.press("enter")
            await wait_for_field(app, pilot, "custom-id")
            await pilot.press("right")
            assert app.screen.focused.id == "custom-id"
            await type_text(pilot, "custom")
            await pilot.press("left")
            assert app.screen.focused.cursor_position == 5
            await pilot.press("tab")
            assert app.screen.focused.id == "custom-protocol"
            await pilot.press("shift+tab")
            assert app.screen.focused.id == "custom-id"
            assert app.screen.focused.value == "custom"
            await pilot.press("down", "enter")
            await wait_for_field(app, pilot, "base-url")
            app.screen.query_one("#base-url", Input).value = "https://example.test/v1"
            await pilot.press("enter")
            await wait_for_field(app, pilot, "api-key")
            app.screen.query_one("#api-key", Input).value = "model-key"
            await pilot.press("enter")
            await wait_until(started.is_set, pilot)
            await pilot.press("tab", "right", "enter")
            await type_text(pilot, "partial")
            release.set()
            await wait_until(lambda: bool(app.screen.query("#model-list")), pilot)
            await pilot.pause()
            assert app.screen.focused.id == "search-key-input"
            await pilot.press("shift+tab", "left")
            assert app.screen.focused.id == "model-list"
            await pilot.press("right", "x")
            assert app.screen.focused.value == "partialx"
            await pilot.press("ctrl+c", "ctrl+c")
            assert app._input.has_focus and not app._exit_window_open
            assert "model-key" not in transcript(app) and "partial" not in transcript(app)

    asyncio.run(scenario())


def test_decision_tab_only_offers_typed_models_and_isolates_selection(
    tmp_path, snow_config, monkeypatch,
):
    from snow_agent.core import agent_decisions
    from snow_agent.core.provider_models import EndpointModel

    path, ws = _seed_config(tmp_path)
    original = path.read_bytes()
    calls = []

    async def listing(**kwargs):
        calls.append(kwargs)
        return [
            EndpointModel("gpt-6-luna", None, "chat"),
            EndpointModel("jev-1.14", None, "decision"),
            EndpointModel("gemini-embedding-2", None, "embedding"),
            EndpointModel("jev-1.16", None, "decision"),
            EndpointModel("gpt-6-luna-decision", None, "decision"),
        ]

    monkeypatch.setattr(agent_decisions, "list_endpoint_models", listing)
    checked = []

    async def verify(choice, entries, **kwargs):
        checked.append(choice.model)

    monkeypatch.setattr(agent_decisions, "verify_decision", verify)
    app, _ = _make_connect_app(tmp_path, path, ws, _discovered)

    async def scenario():
        async with app.run_test(size=(96, 26)) as pilot:
            initial = app.current_entry
            await open_connect_wizard(pilot, app)
            await pilot.press("left")
            assert "[Decision model]" in str(app.screen.query_one("#connect-tabs", Static).content)
            assert app.screen.focused.option_count == 2
            # An unreachable directory leaves the bundled providers and says so.
            await wait_until(lambda: "built-in providers only" in str(
                app.screen.query_one("#decision-detail", Static).content), pilot)
            await pilot.press("enter")
            assert app.screen.focused.id == "decision-key" and app.screen.focused.password
            app.screen.focused.value = "decision-key-test"
            await pilot.press("tab", "right", "left")
            assert app.screen.focused.value == "decision-key-test"
            await pilot.press("enter")
            await wait_until(lambda: getattr(app.screen.focused, "id", "") == "decision-options", pilot)
            options = app.screen.focused
            assert [options.get_option_at_index(i).id for i in range(options.option_count)] == [
                "jev-1.14", "jev-1.16", "gpt-6-luna-decision",
            ]
            assert calls == [dict(protocol="openai", base_url="https://opencode.ai/inference/go/v1",
                                  api_key="decision-key-test")]
            assert checked == []  # a listing provider verifies nothing while listing
            await pilot.press("down", "enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert checked == ["jev-1.16"]  # ... and the saved choice once before saving
            assert agent_decisions.load_decision_model().id == "opencode-go/jev-1.16"
            assert "Decision model saved: opencode-go/jev-1.16" in transcript(app)
            assert path.read_bytes() == original
            assert app.current_entry == initial and tuple(app._entries) == (initial,)
            assert "decision-key-test" not in transcript(app)
            await open_connect_wizard(pilot, app)
            await pilot.press("right", "right", "enter", "enter")
            await wait_until(lambda: len(calls) == 2, pilot)
            assert calls[1] == calls[0] and checked == ["jev-1.16"]
            await pilot.press("ctrl+c", "escape", "ctrl+c")
            assert app._input.has_focus and not app._exit_window_open

    asyncio.run(scenario())


def test_decision_tab_empty_or_failed_listing_never_falls_back(tmp_path, snow_config, monkeypatch):
    from snow_agent.core import agent_decisions
    from snow_agent.core.provider_models import EndpointModel

    path, ws = _seed_config(tmp_path)
    path.write_text(path.read_text().replace(
        "https://api.example.com/v1", "https://opencode.ai/inference/go/openai/v1"
    ))
    calls = []

    async def listing(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ValueError("private provider details")
        if len(calls) == 2:
            return [EndpointModel("fake-decision", None, "chat")]
        return [EndpointModel("jev-1.16", None, "decision")]

    monkeypatch.setattr(agent_decisions, "list_endpoint_models", listing)

    async def verify(choice, entries, **kwargs):
        assert choice.key.key_from == "openai-cn/gpt-test"

    monkeypatch.setattr(agent_decisions, "verify_decision", verify)
    app, _ = _make_connect_app(tmp_path, path, ws, _discovered)

    async def scenario():
        async with app.run_test(size=(96, 26)) as pilot:
            await open_connect_wizard(pilot, app)
            await pilot.press("left", "enter")
            assert "Leave blank to use the key from openai-cn/gpt-test" in str(
                app.screen.query_one("#decision-detail", Static).content)
            status = app.screen.query_one("#decision-status", Static)
            for message in ("Could not load", "No supported decision models"):
                await pilot.press("enter")
                await wait_until(lambda: message in str(status.content), pilot)
                assert app.screen.focused.id == "decision-key"
                assert "private provider details" not in str(status.content)
                assert not agent_decisions.decision_path().exists()
            await pilot.press("enter", "enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert all(call["api_key"] == "seed-key-1" for call in calls)
            assert "seed-key-1" not in agent_decisions.decision_path().read_text()
            assert agent_decisions.load_decision_model().key.resolve(
                "opencode-go", app._entries
            ) == "seed-key-1"

    asyncio.run(scenario())


def test_decision_model_command_opens_the_decision_tab_directly(
    tmp_path, snow_config, monkeypatch,
):
    """/decision-model is /connect started on Decision model; the other tabs stay reachable."""
    from snow_agent.core import agent_decisions
    from snow_agent.core.provider_models import EndpointModel

    path, ws = _seed_config(tmp_path)
    original = path.read_bytes()
    calls = []

    async def listing(**kwargs):
        calls.append(kwargs)
        return [EndpointModel("gpt-6-luna", None, "chat"), EndpointModel("jev-1.16", None, "decision")]

    monkeypatch.setattr(agent_decisions, "list_endpoint_models", listing)

    async def verify(choice, entries, **kwargs):
        pass

    monkeypatch.setattr(agent_decisions, "verify_decision", verify)
    app, _ = _make_connect_app(tmp_path, path, ws, _discovered)

    async def scenario():
        async with app.run_test(size=(96, 26)) as pilot:
            await pilot.pause()
            initial = app.current_entry
            session = app.created_sessions[0]
            session.turns = [[WaitCancel(), TurnCancelled(files=())]]
            app._input.text = "hello"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)

            # Like /connect: refused during a turn, the draft stays for later.
            await type_text(pilot, "/decision-model")
            await pilot.press("enter")
            await wait_until(
                lambda: "Finish or cancel the current turn" in transcript(app), pilot
            )
            assert len(app.screen_stack) == 1 and app._input.text == "/decision-model"
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)

            app._input.text = ""
            await type_text(pilot, "/decision-model")
            await pilot.press("enter")
            await wait_until(
                lambda: getattr(app.screen.focused, "id", "") == "decision-options", pilot
            )
            tabs = str(app.screen.query_one("#connect-tabs", Static).content)
            assert "[Decision model]" in tabs and "LLM" in tabs and "Web Search" in tabs
            assert app.screen.focused.option_count == 2
            assert not screen_query(app, "#provider-list")  # the LLM page never started
            await pilot.press("enter")
            assert app.screen.focused.id == "decision-key" and app.screen.focused.password
            app.screen.focused.value = "decision-key-test"
            await pilot.press("enter")
            await wait_until(
                lambda: getattr(app.screen.focused, "id", "") == "decision-options", pilot
            )
            assert calls == [dict(protocol="openai", base_url="https://opencode.ai/inference/go/v1",
                                  api_key="decision-key-test")]
            await pilot.press("enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert agent_decisions.load_decision_model().id == "opencode-go/jev-1.16"
            assert "Decision model saved: opencode-go/jev-1.16" in transcript(app)
            assert path.read_bytes() == original and app.current_entry == initial
            assert app._input.has_focus and "decision-key-test" not in transcript(app)

            # Right from Decision model opens the LLM page and starts its provider list.
            app.execute_command("/decision-model")
            await wait_until(
                lambda: getattr(app.screen.focused, "id", "") == "decision-options", pilot
            )
            await pilot.press("right")
            assert "[LLM]" in str(app.screen.query_one("#connect-tabs", Static).content)
            await wait_until(lambda: bool(screen_query(app, "#provider-list")), pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert app._input.has_focus and not app._exit_window_open

    asyncio.run(scenario())


def test_decision_tab_lists_directory_providers_and_saves_their_endpoint(
    tmp_path, snow_config, monkeypatch,
):
    """Directory providers join the list with their models, endpoints and protocols."""
    import json
    import time

    import httpx2
    import yaml

    from snow_agent.core import agent_decisions
    from snow_agent.core.decision_catalog import DecisionCatalog, decision_catalog_cache_path
    from snow_agent.core.provider_catalog import catalog_cache_path

    raw = {
        "openrouter": {
            "name": "OpenRouter", "env": ["OPENROUTER_API_KEY"],
            "models": {
                "typesafe/jev-1.16": {
                    "type": "decision", "release_date": "2026-12-16",
                    "api": {"systemone": {"base_url": "https://openrouter.ai/api/v1"}},
                },
                "typesafe/jev-1.14": {
                    "type": "decision", "release_date": "2026-10-14",
                    "api": {"systemone": {"base_url": "https://openrouter.ai/api/v1"}},
                },
            },
        },
        "vercel": {
            "name": "Vercel AI Gateway", "env": ["AI_GATEWAY_API_KEY"],
            "models": {
                "typesafe-ai/jev": {
                    "type": "decision",
                    "api": {"decisions": {"base_url": "https://ai-gateway.vercel.sh/v1"}},
                },
            },
        },
    }
    for cache_path, document in (
        (decision_catalog_cache_path(), raw),
        (catalog_cache_path(), {"openrouter": {
            "name": "OpenRouter", "npm": "@openrouter/ai-sdk-provider",
            "api": "https://openrouter.ai/api/v1", "models": {},
        }}),
    ):
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({
            "fetched_at": time.time(), "etag": None, "refresh_failed_at": None, "catalog": document,
        }), encoding="utf-8")
    path, ws = _seed_config(tmp_path)
    path.write_text(path.read_text().replace(
        "https://api.example.com/v1", "https://openrouter.ai/api/v1"
    ))
    # A listing verification, a choice closed to the key, then the decisions protocol.
    replies = iter([
        (200, b'{"answers":{"check":{"type":"noul","noul":0.5}}}'),
        (404, b'{"error":"model closed to this key"}'),
        (200, b'{"answers":[{"type":"predicate","name":"check","probability":0.5}]}'),
    ])
    calls = []

    async def send(client, request, **kwargs):
        calls.append(request)
        status, content = next(replies)
        return httpx2.Response(status, content=content, request=request)

    monkeypatch.setattr(httpx2.AsyncClient, "send", send)
    app, _ = _make_connect_app(
        tmp_path, path, ws, _discovered, decision_catalog_loader=lambda: DecisionCatalog(raw)
    )

    async def scenario():
        async with app.run_test(size=(96, 26)) as pilot:
            await open_connect_wizard(pilot, app)
            await pilot.press("left")
            options = app.screen.query_one("#decision-options", OptionList)
            detail = app.screen.query_one("#decision-detail", Static)
            status = app.screen.query_one("#decision-status", Static)
            await wait_until(lambda: options.option_count == 4, pilot)
            assert [str(options.get_option_at_index(i).label) for i in range(4)] == [
                "OpenCode Go", "OpenCode", "OpenRouter", "Vercel AI Gateway",
            ]

            # The chat entry on the provider's host lends its key; one question
            # verifies the key and the first answering model is preselected.
            await pilot.press("down", "down", "enter")
            assert app.screen.focused.id == "decision-key"
            assert "Leave blank to use the key from openai-cn/gpt-test" in str(detail.content)
            await pilot.press("enter")
            await wait_until(lambda: options.noun == "models" and options.option_count == 2, pilot)
            assert [options.get_option_at_index(i).id for i in range(2)] == [
                "typesafe/jev-1.16", "typesafe/jev-1.14",
            ]
            assert options.highlighted == 0 and app.screen.focused.id == "decision-options"
            listing, = calls
            assert str(listing.url) == "https://openrouter.ai/api/v1/systemone"
            assert listing.headers["authorization"] == "Bearer seed-key-1"
            assert "x-opencode-session" not in listing.headers

            # A choice that does not answer stays unsaved with a reason; the
            # verified one saves without another request.
            await pilot.press("down", "enter")
            await wait_until(lambda: "did not answer" in str(status.content), pilot)
            assert len(calls) == 2 and not agent_decisions.decision_path().exists()
            assert app.screen.focused.id == "decision-options"
            await pilot.press("up", "enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert len(calls) == 2
            choice = agent_decisions.load_decision_model()
            assert choice.id == "openrouter/typesafe/jev-1.16"
            assert choice.resolve_endpoint().url == "https://openrouter.ai/api/v1/systemone"
            saved = yaml.safe_load(agent_decisions.decision_path().read_text(encoding="utf-8"))["decision_model"]
            assert saved == {
                "protocol": "systemone", "provider": "openrouter", "model": "typesafe/jev-1.16",
                "base_url": "https://openrouter.ai/api/v1", "key_from": "openai-cn/gpt-test",
            }

            # The configured provider is preselected; a decisions-protocol
            # provider verifies and saves in its own wire format.
            app.execute_command("/decision-model")
            await wait_until(lambda: screen_query(app, "#decision-options"), pilot)
            options = app.screen.query_one("#decision-options", OptionList)
            await wait_until(lambda: options.option_count == 4, pilot)
            def highlighted() -> str:
                option = options.get_option_at_index(options.highlighted)
                return str(option.label)

            await wait_until(lambda: highlighted() == "OpenRouter", pilot)
            await pilot.press("down", "enter")
            assert app.screen.focused.id == "decision-key"
            app.screen.focused.value = "vercel-key"
            await pilot.press("enter")
            await wait_until(lambda: options.noun == "models" and options.option_count == 1, pilot)
            request, = calls[2:]
            assert str(request.url) == "https://ai-gateway.vercel.sh/v1/decisions"
            assert request.headers["authorization"] == "Bearer vercel-key"
            assert json.loads(request.content)["questions"] == [{
                "type": "predicate", "name": "check",
                "instructions": "Is this text a connectivity check?",
            }]
            await pilot.press("enter")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert len(calls) == 3
            choice = agent_decisions.load_decision_model()
            assert choice.id == "vercel/typesafe-ai/jev" and choice.key.api_key == "vercel-key"
            assert choice.resolve_endpoint().url == "https://ai-gateway.vercel.sh/v1/decisions"
            transcript_text = transcript(app)
            assert "Decision model saved: vercel/typesafe-ai/jev" in transcript_text
            assert "vercel-key" not in transcript_text and "seed-key-1" not in transcript_text

    asyncio.run(scenario())
