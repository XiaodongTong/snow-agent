"""Comprehensive tests for Stage 2A: PNG image reading, multimodal wire encoding,
persistence, evidence filtering, context budgeting, and compaction.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx2
import pytest
from PIL import Image

from snow_agent.core import (
    agent_image_normalization,
    model_anthropic,
    model_openai,
    model_openai_responses,
)
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import message_tokens, prepare_request
from snow_agent.core.agent_events import CompactionProgress, TurnFinished
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_history import HistoryView
from snow_agent.core.agent_image_normalization import MAX_BASE64_BYTES, MAX_SOURCE_BYTES
from snow_agent.core.agent_images import ImagePart, png_image_part
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_result_compaction import compact_results
from snow_agent.core.agent_result_freshness import Freshness, Observation
from snow_agent.core.agent_session_codec import (
    deserialize_message,
    message_to_public_dict,
    new_session_id,
    serialize_message,
)
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_tool_results import result_json
from snow_agent.core.agent_tool_text import tool_result_text
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import (
    AnthropicModelAdapter,
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
)
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ToolCall,
    ToolCallPart,
    ToolResultPart,
    neutral_tool_results,
    neutral_user_message,
    normalize_neutral_message,
)
from snow_agent.entrypoints.agent_tui.tool_render import render_tool_finished
from test_agent_compaction import response_bytes
from test_agent_context import ENTRY, _run
from test_model_stream_transport import _loopback, _QuietHandler


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(
    width: int = 4, height: int = 3, color: tuple[int, int, int] = (20, 120, 200)
) -> bytes:
    """Generate a valid, compact RGB PNG of arbitrary dimensions."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(color) * width
    compressed = zlib.compress(row * height, level=9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _call_msg(*calls: ToolCall) -> NeutralMessage:
    return NeutralMessage(
        role="assistant",
        parts=tuple(
            ToolCallPart(
                call_id=c.call_id,
                name=c.name,
                arguments=c.arguments,
                raw_args=json.dumps(c.arguments),
            )
            for c in calls
        ),
    )


def _image_read_envelope(
    path: str, image: ImagePart, *, note: str | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "path": path,
        "media_type": image.media_type,
        "width": image.width,
        "height": image.height,
        "bytes": image.size_bytes,
        "image": image.label,
    }
    if note:
        data["note"] = note
    return {"ok": True, "data": data}


# ---- 1. Read tool on PNG files ----------------------------------------------


def test_read_schema_matches_whole_png_attachment(tmp_path: Path) -> None:
    tools = WorkspaceTools(tmp_path)
    read = next(schema for schema in tools.schemas() if schema["name"] == "Read")
    description = read["description"]
    assert "UTF-8" in description and "PNG" in description
    assert "5 MiB of Base64" in description and "2000x2000" in description
    assert "JPEG" in description and MAX_BASE64_BYTES == 5 * 1024 * 1024
    assert "offset and limit apply only to text" in description

    raw = _make_png()
    (tmp_path / "plot.png").write_bytes(raw)
    result = tools.execute("Read", {"file_path": "plot.png", "offset": 2, "limit": 1})
    assert result["ok"] and result["data"]["media_type"] == "image/png"
    (image,) = tools.take_last_images()
    assert base64.b64decode(image.data) == raw


def test_read_png_in_workspace_and_outside_browser_dir(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    browser_dir = tmp_path / "config" / "browser"
    browser_dir.mkdir(parents=True)

    raw_local = _make_png(320, 240, (10, 20, 30))
    raw_browser = _make_png(1280, 720, (40, 50, 60))
    (ws / "diagram.png").write_bytes(raw_local)
    shot = browser_dir / "page-01.png"
    shot.write_bytes(raw_browser)

    tools = WorkspaceTools(ws)
    res1 = tools.execute("Read", {"file_path": "diagram.png"})
    imgs1 = tools.take_last_images()
    assert res1["ok"] is True
    assert res1["data"] == {
        "path": "diagram.png",
        "media_type": "image/png",
        "width": 320,
        "height": 240,
        "bytes": len(raw_local),
        "image": "[Image #1]",
    }
    assert len(imgs1) == 1
    assert imgs1[0].number == 1
    assert imgs1[0].width == 320 and imgs1[0].height == 240
    assert imgs1[0].size_bytes == len(raw_local)
    assert imgs1[0].data == base64.b64encode(raw_local).decode("ascii")
    assert imgs1[0].data not in result_json(res1)
    assert tools.take_last_images() == ()

    # Reading from <config_dir>/browser/... outside workspace works via absolute path.
    res2 = tools.execute("Read", {"file_path": str(shot)})
    imgs2 = tools.take_last_images()
    assert res2["ok"] is True
    assert res2["data"]["path"] == shot.resolve().as_posix()
    assert res2["data"]["width"] == 1280
    assert res2["data"]["height"] == 720
    assert res2["data"]["image"] == "[Image #2]"
    assert len(imgs2) == 1 and imgs2[0].number == 2
    assert imgs2[0].estimated_tokens == 40 * 23  # ((1280+31)//32) * ((720+31)//32)
    assert imgs2[0].data not in result_json(res2)


def test_read_png_by_magic_header_symlink_and_offset_note(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    raw = _make_png(64, 32)
    extensionless = ws / "capture_blob"
    extensionless.write_bytes(raw)
    link = ws / "latest.png"
    link.symlink_to(extensionless)

    tools = WorkspaceTools(ws)
    res_magic = tools.execute("Read", {"file_path": "capture_blob"})
    imgs_magic = tools.take_last_images()
    assert res_magic["ok"] is True
    assert res_magic["data"]["media_type"] == "image/png"
    assert res_magic["data"]["width"] == 64 and res_magic["data"]["height"] == 32
    assert len(imgs_magic) == 1 and imgs_magic[0].number == 1

    res_link = tools.execute("Read", {"file_path": "latest.png", "offset": 5, "limit": 10})
    imgs_link = tools.take_last_images()
    assert res_link["ok"] is True
    assert "offset/limit" in res_link["data"]["note"]
    assert len(imgs_link) == 1 and imgs_link[0].number == 2


def test_read_png_validation_errors_and_binary_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "corrupt.png").write_bytes(b"not actually a png")
    raw_valid = _make_png(8, 8)
    (ws / "truncated.png").write_bytes(raw_valid[:-16])  # missing IEND
    for name in ("oversized.png", "oversized_magic"):
        with (ws / name).open("wb") as stream:
            stream.write(raw_valid)
            stream.truncate(MAX_SOURCE_BYTES + 1)
    # Valid headers with corrupt compressed pixels must also fail before numbering.
    (ws / "bad_pixels.png").write_bytes(raw_valid.replace(b"IDAT", b"xDAT"))
    bomb = _make_png()[:16] + struct.pack(">II", 100000, 100000) + raw_valid[24:]
    (ws / "bomb.png").write_bytes(bomb)
    (ws / "other.bin").write_bytes(b"\xff\xfe\x00binary")

    tools = WorkspaceTools(ws)
    for name, expected_code in (
        ("corrupt.png", "invalid_image"),
        ("bad_pixels.png", "invalid_image"),
        ("bomb.png", "image_too_large"),
        ("truncated.png", "invalid_image"),
        ("oversized.png", "image_too_large"),
        ("oversized_magic", "image_too_large"),
        ("other.bin", "not_utf8"),
    ):
        res = tools.execute("Read", {"file_path": name})
        assert res["ok"] is False
        assert res["error"]["code"] == expected_code
        assert tools.take_last_images() == ()

    # Counter was not consumed by failed reads.
    (ws / "good.png").write_bytes(raw_valid)
    res_good = tools.execute("Read", {"file_path": "good.png"})
    assert res_good["ok"] is True
    assert res_good["data"]["image"] == "[Image #1]"
    assert tools.take_last_images()[0].number == 1


def test_read_image_text_rendering_and_tui_summary(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    raw = _make_png(800, 600)
    (ws / "shot.png").write_bytes(raw)
    tools = WorkspaceTools(ws)
    res = tools.execute("Read", {"file_path": "shot.png"})
    img = tools.take_last_images()[0]

    rendered = tool_result_text("Read", result_json(res))
    assert rendered == f"Read image shot.png (800x600, image/png, {len(raw)} bytes) [Image #1]"
    assert img.data not in rendered

    # TUI tool renderer displays byte size cleanly without crashing.
    compact, expanded = render_tool_finished(
        {"name": "Read", "arguments": {"file_path": "shot.png"}, "envelope": res},
        ok=True,
        error_code=None,
        duration_ms=120,
        width=80,
        style_for=lambda _: None,
    )
    compact_text = "\n".join(str(row[0]) for row in compact)
    expanded_text = "\n".join(str(row[0]) for row in expanded)
    assert "shot.png" in compact_text
    assert img.data not in compact_text and img.data not in expanded_text


def _padded_png(raw: bytes, length: int) -> bytes:
    # A private ancillary chunk lets us exercise exact Base64 thresholds.
    padding = _png_chunk(b"paDd", bytes(length - len(raw) - 12))
    return raw[:-12] + padding + raw[-12:]


def test_opportunistic_jpeg_thresholds_and_no_size_regression() -> None:
    threshold = 384 * 1024 * 3 // 4
    for raw in (
        _padded_png(_make_png(512, 256), threshold),
        _padded_png(_make_png(512, 128), threshold + 1),
    ):
        assert base64.b64decode(png_image_part(1, raw).data) == raw
    opaque = _padded_png(_make_png(512, 129), threshold + 1)
    image = png_image_part(1, opaque)
    assert image.media_type == "image/jpeg" and image.size_bytes < len(opaque)
    assert (image.width, image.height) == (512, 129)

    # A high-frequency pattern compresses better as PNG than as JPEG.
    pattern = Image.frombytes("L", (1600, 1600), b"\x00\xff" * (800 * 1600))
    buf = BytesIO()
    pattern.save(buf, "PNG")
    raw = _padded_png(buf.getvalue(), threshold + 1)
    assert base64.b64decode(png_image_part(2, raw).data) == raw


def test_transparency_sampling_and_png_first_resize() -> None:
    for alpha, expected in ((249, "image/png"), (250, "image/jpeg")):
        source = Image.new("RGBA", (512, 256), (20, 40, 60, alpha))
        buf = BytesIO()
        source.save(buf, "PNG", compress_level=0)
        raw = buf.getvalue()
        image = png_image_part(1, raw)
        assert image.media_type == expected
        if alpha == 249:
            assert base64.b64decode(image.data) == raw

    palette = Image.new("P", (1001, 4000), 0)
    buf = BytesIO()
    palette.save(buf, "PNG", transparency=0)
    image = png_image_part(2, buf.getvalue())
    assert image.media_type == "image/png" and (image.width, image.height) == (501, 2000)
    with Image.open(BytesIO(base64.b64decode(image.data))) as resized:
        assert resized.convert("RGBA").getpixel((0, 0))[3] == 0
    thin = png_image_part(3, _make_png(8000, 1))
    assert (thin.width, thin.height, thin.media_type) == (2000, 1, "image/png")


def test_base64_limit_and_quality_before_further_downscaling(monkeypatch) -> None:
    # The original small PNG fits in binary but exceeds 5 MiB on the wire.
    raw = _padded_png(_make_png(256, 128), MAX_BASE64_BYTES * 3 // 4 + 1)
    image = png_image_part(1, raw)
    assert image.media_type == "image/png" and len(image.data) <= MAX_BASE64_BYTES
    assert (image.width, image.height) == (256, 128)

    # Force all encoders at the first resolution to exceed the wire budget.
    attempts = []
    encode = agent_image_normalization._encode

    def limited(frame, quality):
        attempts.append((frame.size, quality))
        if frame.size == (2000, 1000):
            return raw
        return encode(frame, quality)

    monkeypatch.setattr(agent_image_normalization, "_encode", limited)
    image = png_image_part(2, _make_png(2200, 1100))
    assert attempts == [((2000, 1000), q) for q in (80, 70, 55, 40, None)] + [((1500, 750), 80)]
    assert (image.width, image.height, image.media_type) == (1500, 750, "image/jpeg")


def test_read_large_source_and_replay_stored_attachments(tmp_path: Path) -> None:
    raw = _padded_png(_make_png(1800, 1200), 6 * 1024 * 1024)
    path = tmp_path / "frame.png"
    path.write_bytes(raw)
    tools = WorkspaceTools(tmp_path)
    result = tools.execute("Read", {"file_path": path.name})
    (image,) = tools.take_last_images()
    assert len(image.data) <= MAX_BASE64_BYTES
    assert result == _image_read_envelope(path.name, image)
    assert (image.media_type, image.width, image.height) == ("image/jpeg", 1800, 1200)
    assert path.read_bytes() == raw
    assert "1800x1200, image/jpeg" in tool_result_text("Read", result_json(result))
    call = ToolCall("call", "Read", {"file_path": path.name})
    (msg,) = neutral_tool_results([call], [result], [(image,)])
    encoded = serialize_message(msg)
    assert deserialize_message(encoded) == msg
    assert image.data not in json.dumps(message_to_public_dict(msg))
    with pytest.raises(SnowError, match="Invalid image"):
        deserialize_message(encoded.replace("image/jpeg", "image/png"))
    # Legacy sessions may carry a PNG whose encoded size exceeds today's limit.
    old = _padded_png(_make_png(2500, 32), 4 * 1024 * 1024)
    legacy = ImagePart(1, base64.b64encode(old).decode("ascii"))
    original = NeutralMessage("user", (legacy,))
    assert deserialize_message(serialize_message(original)) == original
    assert png_image_part(1, old).width == 2000


# ---- 2. Protocol encoding across all 3 adapters -----------------------------


def test_protocol_encoding_tool_images_across_all_adapters() -> None:
    raw1 = _make_png(100, 80, (255, 0, 0))
    raw2 = _make_png(50, 40, (0, 255, 0))
    img1 = png_image_part(1, raw1)
    img2 = png_image_part(2, raw2)

    c1 = ToolCall("call_1", "Read", {"file_path": "a.png"})
    c2 = ToolCall("call_2", "Read", {"file_path": "notes.txt"})
    c3 = ToolCall("call_3", "Read", {"file_path": "b.png"})
    history = [
        neutral_user_message("Inspect the screenshots."),
        _call_msg(c1, c2, c3),
        *neutral_tool_results(
            [c1, c2, c3],
            [
                _image_read_envelope("a.png", img1),
                {
                    "ok": True,
                    "data": {
                        "path": "notes.txt",
                        "start_line": 1,
                        "lines": [{"line": 1, "text": "hello"}],
                        "truncated": False,
                        "total_lines": 1,
                    },
                },
                _image_read_envelope("b.png", img2),
            ],
            [(img1,), (), (img2,)],
        ),
        NeutralMessage("assistant", (TextPart("Both look good."),)),
    ]
    snapshot = list(history)

    # Anthropic: native [text, image] blocks inside tool_result content.
    anth_entry = replace(ENTRY, protocol="anthropic")
    anth_wire = AnthropicModelAdapter(anth_entry).encode_history(history)
    tool_user_msg = anth_wire[2]
    assert tool_user_msg["role"] == "user"
    blocks = tool_user_msg["content"]
    assert len(blocks) == 3
    assert blocks[0]["type"] == "tool_result" and blocks[0]["tool_use_id"] == "call_1"
    assert blocks[0]["content"] == [
        {
            "type": "text",
            "text": f"Read image a.png (100x80, image/png, {len(raw1)} bytes) [Image #1]",
        },
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": img1.data},
        },
    ]
    assert isinstance(blocks[1]["content"], str) and "1: hello" in blocks[1]["content"]
    assert blocks[2]["content"][1]["source"]["data"] == img2.data

    # OpenAI Responses: native [input_text, input_image] inside function_call_output.output.
    resp_entry = replace(ENTRY, base_url="https://api.openai.com/v1")
    resp_wire = OpenAIResponsesModelAdapter(resp_entry).encode_history(history)
    outputs = [item for item in resp_wire if item.get("type") == "function_call_output"]
    assert len(outputs) == 3
    assert outputs[0]["call_id"] == "call_1"
    assert outputs[0]["output"] == [
        {
            "type": "input_text",
            "text": f"Read image a.png (100x80, image/png, {len(raw1)} bytes) [Image #1]",
        },
        {"type": "input_image", "image_url": img1.data_url},
    ]
    assert isinstance(outputs[1]["output"], str) and "1: hello" in outputs[1]["output"]
    assert outputs[2]["output"][1] == {"type": "input_image", "image_url": img2.data_url}

    # OpenAI Chat Completions: text-only role=tool messages stay contiguous, followed
    # by ONE synthetic role=user message carrying the image_url data URLs.
    chat_wire = OpenAIModelAdapter(ENTRY).encode_history(history)
    assert [m["role"] for m in chat_wire] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "tool",
        "user",
        "assistant",
    ]
    for tool_msg in chat_wire[2:5]:
        assert isinstance(tool_msg["content"], str)
        assert img1.data not in tool_msg["content"]
        assert img2.data not in tool_msg["content"]
    synth_user = chat_wire[5]
    assert synth_user["role"] == "user"
    assert synth_user["content"] == [
        {"type": "text", "text": "Image [Image #1] from Read tool result (call_1):"},
        {"type": "image_url", "image_url": {"url": img1.data_url}},
        {"type": "text", "text": "Image [Image #2] from Read tool result (call_3):"},
        {"type": "image_url", "image_url": {"url": img2.data_url}},
    ]
    # Neutral history was never mutated by any encoder.
    assert history == snapshot


def test_chat_completions_emits_no_synthetic_user_without_tool_images() -> None:
    call = ToolCall("c1", "Read", {"file_path": "a.txt"})
    history = [
        neutral_user_message("read"),
        _call_msg(call),
        *neutral_tool_results(
            [call],
            [
                {
                    "ok": True,
                    "data": {
                        "path": "a.txt",
                        "start_line": 1,
                        "lines": [{"line": 1, "text": "ok"}],
                        "truncated": False,
                        "total_lines": 1,
                    },
                }
            ],
        ),
    ]
    wire = OpenAIModelAdapter(ENTRY).encode_history(history)
    assert [m["role"] for m in wire] == ["user", "assistant", "tool"]


@pytest.mark.parametrize(
    "protocol,adapter_cls",
    [
        ("chat", OpenAIModelAdapter),
        ("responses", OpenAIResponsesModelAdapter),
        ("messages", AnthropicModelAdapter),
    ],
)
def test_non_vision_400_surfaces_image_next_steps_for_tool_images(
    monkeypatch: pytest.MonkeyPatch, protocol: str, adapter_cls: type
) -> None:
    raw = _make_png(32, 32)
    img = png_image_part(1, raw)
    call = ToolCall("c1", "Read", {"file_path": "shot.png"})
    history = [
        neutral_user_message("check"),
        _call_msg(call),
        *neutral_tool_results([call], [_image_read_envelope("shot.png", img)], [(img,)]),
    ]

    def handler(request: Any) -> httpx2.Response:
        return httpx2.Response(
            400,
            headers={"content-type": "application/json"},
            content=json.dumps({"error": {"message": "image input not supported"}}).encode(),
            request=request,
        )

    transport = httpx2.MockTransport(handler)
    if protocol == "messages":
        from anthropic import AsyncAnthropic

        monkeypatch.setattr(
            model_anthropic,
            "_anthropic_sdk_client",
            lambda base_url, api_key: AsyncAnthropic(
                base_url=base_url,
                api_key=api_key,
                http_client=httpx2.AsyncClient(transport=transport),
                max_retries=0,
            ),
        )
        entry = replace(ENTRY, protocol="anthropic")
    else:
        from openai import AsyncOpenAI

        target_mod = model_openai_responses if protocol == "responses" else model_openai
        monkeypatch.setattr(
            target_mod,
            "_openai_sdk_client",
            lambda base_url, api_key: AsyncOpenAI(
                base_url=base_url,
                api_key=api_key,
                http_client=httpx2.AsyncClient(transport=transport),
                max_retries=0,
            ),
        )
        entry = replace(
            ENTRY,
            base_url="https://api.openai.com/v1" if protocol == "responses" else ENTRY.base_url,
        )

    adapter = adapter_cls(entry)

    async def consume() -> None:
        async for _ in adapter.stream(history, [], "key-1"):
            pass

    with pytest.raises(SnowError) as exc_info:
        asyncio.run(consume())
    assert exc_info.value.code == "model_request_failed"
    assert any("image" in step.lower() for step in exc_info.value.next_steps)


# ---- 3. End-to-end AgentSession loop across all 3 protocols -----------------


def _tool_call_sse(protocol: str, calls: list[tuple[str, str, dict[str, Any]]]) -> bytes:
    if protocol == "chat":
        frames = [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": cid,
                                    "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)},
                                }
                                for idx, (cid, name, args) in enumerate(calls)
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ]
        return b"".join(f"data: {json.dumps(f)}\n\n".encode() for f in frames) + b"data: [DONE]\n\n"
    if protocol == "responses":
        events: list[dict[str, Any]] = [
            {
                "type": "response.output_item.done",
                "output_index": idx,
                "item": {
                    "type": "function_call",
                    "call_id": cid,
                    "name": name,
                    "arguments": json.dumps(args),
                },
            }
            for idx, (cid, name, args) in enumerate(calls)
        ]
        events.append({"type": "response.completed", "response": {"status": "completed"}})
        return b"".join(f"data: {json.dumps(e)}\n\n".encode() for e in events)
    # Anthropic messages SSE
    blocks = []
    for idx, (cid, name, args) in enumerate(calls):
        blocks.extend(
            [
                (
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": idx,
                        "content_block": {"type": "tool_use", "id": cid, "name": name, "input": {}},
                    },
                ),
                (
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": idx,
                        "delta": {"type": "input_json_delta", "partial_json": json.dumps(args)},
                    },
                ),
                ("content_block_stop", {"type": "content_block_stop", "index": idx}),
            ]
        )
    events_anth = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "m1",
                    "type": "message",
                    "role": "assistant",
                    "model": "m",
                    "content": [],
                    "stop_reason": None,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            },
        ),
        *blocks,
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 5},
            },
        ),
        ("message_stop", {"type": "message_stop"}),
    ]
    return b"".join(
        f"event: {name}\ndata: {json.dumps(payload)}\n\n".encode() for name, payload in events_anth
    )


@pytest.mark.parametrize(
    "protocol,adapter_cls",
    [
        ("chat", OpenAIModelAdapter),
        ("responses", OpenAIResponsesModelAdapter),
        ("messages", AnthropicModelAdapter),
    ],
)
def test_agent_session_end_to_end_parallel_read_png_and_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: str, adapter_cls: type
) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    ws = tmp_path / "ws"
    ws.mkdir()
    browser_dir = tmp_path / "cfg" / "browser"
    browser_dir.mkdir(parents=True)

    raw_a = _make_png(200, 100, (10, 20, 30))
    raw_b = _make_png(2400, 1200, (200, 100, 50))
    (ws / "a.png").write_bytes(raw_a)
    (ws / "readme.txt").write_text("hello world\n", encoding="utf-8")
    shot_b = browser_dir / "b.png"
    shot_b.write_bytes(raw_b)

    requests: list[dict[str, Any]] = []
    replies = [
        _tool_call_sse(
            protocol,
            [
                ("call_a", "Read", {"file_path": "a.png"}),
                ("call_t", "Read", {"file_path": "readme.txt"}),
                ("call_b", "Read", {"file_path": str(shot_b)}),
            ],
        ),
        response_bytes(protocol, "Saw both images and the text."),
    ]

    class Handler(_QuietHandler):
        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.reply(200, "text/event-stream", replies.pop(0))

    with _loopback(Handler) as url:
        entry = replace(
            ENTRY,
            base_url=url + "/v1",
            protocol="anthropic" if protocol == "messages" else "openai",
        )
        tools = AgentTools(ws, config_dir=tmp_path / "cfg")
        session = AgentSession(entry, tools)
        session._adapter = adapter_cls(entry)
        events = _run(session, "Read all three files.")

    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "Saw both images and the text."
    assert len(requests) == 2

    # Check neutral history has ImageParts attached cleanly without base64 in content.
    tool_msgs = [m for m in session.conversation_history if m.role == "tool"]
    assert len(tool_msgs) == 3
    p_a, p_t, p_b = (m.parts[0] for m in tool_msgs)
    assert isinstance(p_a, ToolResultPart) and len(p_a.images) == 1
    assert isinstance(p_t, ToolResultPart) and p_t.images == ()
    assert isinstance(p_b, ToolResultPart) and len(p_b.images) == 1
    assert p_a.images[0].data == base64.b64encode(raw_a).decode("ascii")
    frame = p_b.images[0]
    assert (frame.width, frame.height, frame.media_type) == (2000, 1000, "image/jpeg")
    assert frame.estimated_tokens == 63 * 32
    assert frame.data != base64.b64encode(raw_b).decode("ascii")
    assert p_a.images[0].data not in p_a.content
    assert p_b.images[0].data not in p_b.content

    # Check the second wire request carried both images properly.
    second_req = requests[1]
    b64_a = base64.b64encode(raw_a).decode("ascii")
    b64_b = frame.data
    if protocol == "messages":
        tool_blocks = second_req["messages"][-1]["content"]
        assert tool_blocks[0]["content"][1]["source"]["data"] == b64_a
        assert isinstance(tool_blocks[1]["content"], str)
        assert tool_blocks[2]["content"][1]["source"] == {
            "type": "base64", "media_type": "image/jpeg", "data": b64_b,
        }
        decoded = normalize_neutral_message(second_req["messages"][-1])
        assert decoded[2].parts[0].images[0].data_url == frame.data_url
    elif protocol == "responses":
        outputs = [i for i in second_req["input"] if i.get("type") == "function_call_output"]
        assert outputs[0]["output"][1]["image_url"] == f"data:image/png;base64,{b64_a}"
        assert isinstance(outputs[1]["output"], str)
        assert outputs[2]["output"][1]["image_url"] == f"data:image/jpeg;base64,{b64_b}"
    else:
        msgs = second_req["messages"]
        assert msgs[-1]["role"] == "user"
        assert msgs[-4]["role"] == "tool" and isinstance(msgs[-4]["content"], str)
        assert msgs[-3]["role"] == "tool" and isinstance(msgs[-3]["content"], str)
        assert msgs[-2]["role"] == "tool" and isinstance(msgs[-2]["content"], str)
        urls = [b["image_url"]["url"] for b in msgs[-1]["content"] if b["type"] == "image_url"]
        assert urls == [f"data:image/png;base64,{b64_a}", f"data:image/jpeg;base64,{b64_b}"]


# ---- 4. Persistence, backward compatibility, evidence & budgeting -----------


def test_codec_persistence_backward_compat_and_public_redaction(tmp_path: Path) -> None:
    raw = _make_png(128, 64)
    img = png_image_part(1, raw)
    call = ToolCall("call_1", "Read", {"file_path": "shot.png"})
    (tool_msg,) = neutral_tool_results([call], [_image_read_envelope("shot.png", img)], [(img,)])

    # Round-trip serialization/deserialization.
    encoded = serialize_message(tool_msg)
    restored = deserialize_message(encoded)
    assert restored == tool_msg
    assert restored.parts[0].images == (img,)
    assert img.data not in repr(restored)

    # Legacy JSONL record without "images" field still loads cleanly.
    legacy = json.dumps(
        {
            "v": 1,
            "role": "tool",
            "parts": [{"type": "tool_result", "call_id": "c0", "name": "Read", "content": "ok"}],
        }
    )
    legacy_msg = deserialize_message(legacy)
    assert legacy_msg.parts == (ToolResultPart(call_id="c0", name="Read", content="ok", images=()),)
    assert '"images"' not in serialize_message(legacy_msg)

    # Corrupt images field raises session_corrupt.
    bad_type = json.dumps(
        {
            "v": 1,
            "role": "tool",
            "parts": [
                {
                    "type": "tool_result",
                    "call_id": "c0",
                    "name": "Read",
                    "content": "ok",
                    "images": "not-a-list",
                }
            ],
        }
    )
    with pytest.raises(SnowError) as exc_info:
        deserialize_message(bad_type)
    assert exc_info.value.code == "session_corrupt"

    with pytest.raises(SnowError) as exc_info2:
        deserialize_message(encoded.replace(img.data, "not-valid-base64"))
    assert exc_info2.value.code == "session_corrupt"

    # Public dict exposes metadata without leaking raw base64.
    public = message_to_public_dict(tool_msg)
    public_json = json.dumps(public)
    assert "[Image #1]" in public_json
    assert img.data not in public_json
    assert public["parts"][0]["images"] == [
        {
            "type": "image",
            "media_type": "image/png",
            "label": "[Image #1]",
            "width": 128,
            "height": 64,
            "bytes": len(raw),
        }
    ]

    # Full SessionStore round-trip.
    store = SessionStore(tmp_path)
    sid = new_session_id()
    delta = (
        neutral_user_message("look"),
        _call_msg(call),
        tool_msg,
        NeutralMessage("assistant", (TextPart("done"),)),
    )
    store.commit_turn(
        session_id=sid,
        cwd=str(tmp_path),
        model_id=ENTRY.id,
        thinking=None,
        user_text="look",
        reply="done",
        files=(),
        delta_messages=delta,
    )
    loaded = store.load_session(sid).messages
    assert loaded == delta


def test_evidence_and_history_recall_never_leak_base64() -> None:
    raw = _make_png(256, 256)
    img = png_image_part(1, raw)
    call = ToolCall("call_1", "Read", {"file_path": "browser/login.png"})
    (tool_msg,) = neutral_tool_results(
        [call], [_image_read_envelope("browser/login.png", img)], [(img,)]
    )
    messages = (
        neutral_user_message("check login page"),
        _call_msg(call),
        tool_msg,
        NeutralMessage("assistant", (TextPart("Login button is visible."),)),
    )

    policy = EvidencePolicy()
    ev = policy.project(messages, 2)
    assert ev is not None
    assert "browser/login.png" in ev.text
    assert "256x256" in ev.text
    assert "[Image #1]" in ev.text
    assert img.data not in ev.text

    view = HistoryView(messages, policy, lambda: False)
    search_res = view.execute("HistorySearch", {"query": "login.png"})
    assert search_res["ok"] is True
    assert len(search_res["data"]["hits"]) == 1
    assert img.data not in json.dumps(search_res)

    read_res = view.execute("HistoryRead", {"message_index": 2})
    assert read_res["ok"] is True
    assert "[Image #1]" in read_res["data"]["text"]
    assert img.data not in json.dumps(read_res)


def test_context_budget_counts_tool_result_image_tokens() -> None:
    raw = _make_png(1280, 720)
    img = png_image_part(1, raw)
    assert img.estimated_tokens == 920

    call = ToolCall("c1", "Read", {"file_path": "shot.png"})
    (with_img,) = neutral_tool_results([call], [_image_read_envelope("shot.png", img)], [(img,)])
    (without_img,) = neutral_tool_results([call], [_image_read_envelope("shot.png", img)], [()])

    assert message_tokens(with_img) - message_tokens(without_img) == img.estimated_tokens

    req_with = prepare_request(
        (neutral_user_message("hi"), _call_msg(call), with_img),
        (),
        primer_count=0,
        context_window=16000,
    )
    req_without = prepare_request(
        (neutral_user_message("hi"), _call_msg(call), without_img),
        (),
        primer_count=0,
        context_window=16000,
    )
    assert req_with.budget.input_tokens - req_without.budget.input_tokens == img.estimated_tokens


# ---- 5. Compaction & freshness preserve screenshot prefixes ---------------


def test_compaction_preserves_every_screenshot_and_protocol_prefix() -> None:
    raw_old = _make_png(2560, 1440, (10, 10, 10))
    raw_mid = _make_png(1280, 720, (20, 20, 20))
    raw_new = _make_png(1280, 720, (30, 30, 30))
    img_old = png_image_part(1, raw_old)
    img_mid = png_image_part(2, raw_mid)
    img_new = png_image_part(3, raw_new)

    c1 = ToolCall("c1", "Read", {"file_path": "shot.png"})
    c2 = ToolCall("c2", "Read", {"file_path": "shot.png"})
    c3 = ToolCall("c3", "Read", {"file_path": "latest.png"})

    messages = (
        neutral_user_message("inspect"),  # 0
        _call_msg(c1),  # 1
        *neutral_tool_results([c1], [_image_read_envelope("shot.png", img_old)], [(img_old,)]),  # 2
        _call_msg(c2),  # 3
        *neutral_tool_results([c2], [_image_read_envelope("shot.png", img_mid)], [(img_mid,)]),  # 4
        _call_msg(c3),  # 5 (newest_step)
        *neutral_tool_results(
            [c3], [_image_read_envelope("latest.png", img_new)], [(img_new,)]
        ),  # 6
    )

    replacements = compact_results(
        messages,
        covered=0,
        cuts=(3, 5),
        policy=EvidencePolicy(),
        recall=True,
        cancelled=lambda: False,
    )

    assert replacements == {}
    raw_req = prepare_request(messages, (), primer_count=0, context_window=4000)
    compacted_req = prepare_request(
        messages, (), primer_count=0, context_window=4000, replacements=replacements
    )
    assert raw_req.budget == compacted_req.budget

    for adapter in (
        OpenAIModelAdapter(ENTRY),
        OpenAIResponsesModelAdapter(replace(ENTRY, base_url="https://api.openai.com/v1")),
        AnthropicModelAdapter(replace(ENTRY, protocol="anthropic")),
    ):
        wire = json.dumps(adapter.encode_history(compacted_req.messages))
        assert wire == json.dumps(adapter.encode_history(raw_req.messages))
        assert all(wire.count(img.data) == 1 for img in (img_old, img_mid, img_new))


def test_freshness_detects_reread_and_removed_image() -> None:
    freshness = Freshness(lambda: False)
    # Reverse scan: msg 5 removes shot.png, msg 2 read shot.png.
    freshness.inspect(
        Observation(
            5,
            "Bash",
            {"command": "rm shot.png"},
            {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "truncated": False},
        )
    )
    stale = freshness.inspect(
        Observation(
            2,
            "Read",
            {"file_path": "shot.png"},
            {
                "path": "shot.png",
                "media_type": "image/png",
                "width": 640,
                "height": 480,
                "bytes": 1234,
                "image": "[Image #1]",
            },
        )
    )
    assert stale is not None
    assert any("removed" in fact and "[msg:5]" in fact for fact in stale.facts)


def test_agent_session_auto_compaction_shortens_text_and_preserves_screenshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise the actual local reduction path with a large text result and four frames."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    imgs = [png_image_part(i, _make_png(1280, 720, (i * 20, 40, 80))) for i in range(1, 5)]
    calls = [ToolCall(f"c{i}", "Read", {"file_path": f"shot_{i}.png"}) for i in range(1, 5)]
    initial = [neutral_user_message("browse pages")]
    for call, img in zip(calls, imgs, strict=True):
        initial.append(_call_msg(call))
        initial.extend(
            neutral_tool_results(
                [call], [_image_read_envelope(call.arguments["file_path"], img)], [(img,)]
            )
        )
    text_call = ToolCall("log", "Read", {"file_path": "log.txt"})
    initial.append(_call_msg(text_call))
    log = {
        "path": "log.txt",
        "start_line": 1,
        "lines": [{"line": i, "text": "a" * 500} for i in range(1, 101)],
        "total_lines": 100,
        "truncated": False,
    }
    initial.extend(neutral_tool_results([text_call], [{"ok": True, "data": log}]))
    initial.append(NeutralMessage("assistant", (TextPart("Checked all 4 pages."),)))

    requests: list[dict[str, Any]] = []

    class Handler(_QuietHandler):
        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.reply(200, "text/event-stream", response_bytes("messages", "All clear."))

    with _loopback(Handler) as url:
        entry = replace(
            ENTRY,
            base_url=url + "/v1",
            protocol="anthropic",
            context_window=18000,
        )
        session = AgentSession(entry, AgentTools(tmp_path), initial_history=tuple(initial))
        session._adapter = AnthropicModelAdapter(entry)
        events = _run(session, "Summarize what you saw.")

    assert isinstance(events[-1], TurnFinished)
    compactions = [e for e in events if isinstance(e, CompactionProgress)]
    assert any(e.status == "reduced" and e.reduced_results == 1 for e in compactions)
    assert session.usage_snapshot.summary_requests == 0
    wire = json.dumps(requests[0])
    assert "Snow compacted Read result" in wire
    for img in imgs:
        assert wire.count(img.data) == 1
    # Original session history retains all ImageParts untouched.
    tool_msgs = [m for m in session.conversation_history if m.role == "tool"]
    assert [img for m in tool_msgs for img in m.parts[0].images] == imgs

