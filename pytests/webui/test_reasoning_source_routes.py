from pathlib import Path
from threading import get_ident
from unittest.mock import Mock
from urllib.parse import quote
import json

from fastapi import HTTPException
import pytest

from src.common.data_models.llm_service_data_models import LLMServiceResult
from src.webui.routers import reasoning_process as routes


@pytest.mark.parametrize("name,content,parses", [
    ("100.json", '{"metadata":{"model_name":"model-a"},"request_items":[]}\n', 1),
    ("100.txt", "[请求信息]\n请求模型: model-a\n", 0),
])
def test_prompt_file_reads_plain_record_once(tmp_path, monkeypatch, name, content, parses):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    file = tmp_path / name
    file.write_text(content, encoding="utf-8")
    read_text = Mock(wraps=file.read_text)
    parse = Mock(wraps=json.loads)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(json, "loads", parse)

    result = routes.get_reasoning_prompt_file(file.name)

    assert result.content == content
    assert result.model_name == "model-a"
    assert read_text.call_count == 1
    assert parse.call_count == parses


def test_prompt_file_adapts_legacy_jargon_update(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    (tmp_path / "100.json").write_text('{"record_type":"jargon_learning_update"}', encoding="utf-8")
    result = routes.get_reasoning_prompt_file("100.json")
    assert json.loads(result.content)["request"]["kind"] == "jargon_learning_update"


def test_prompt_file_uses_merged_snapshot_for_avatars_metadata_and_content(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    load_avatars = Mock(return_value={})
    monkeypatch.setattr(routes, "_load_message_avatar_map", load_avatars)
    (tmp_path / "100.json").write_text('{"metadata":{}}', encoding="utf-8")
    event = {
        "type": "succeeded", "recorded_at": "2026-11-01", "metadata": {"model_name": "new"},
        "generation_attempts": [], "output_items": [], "request_items": [{"text": '<message msg_id="42">'}],
    }
    (tmp_path / "100.events.jsonl").write_text(json.dumps(event), encoding="utf-8")

    result = routes.get_reasoning_prompt_file("100.json")

    assert result.model_name == "new"
    assert json.loads(result.content)["request_items"] == event["request_items"]
    load_avatars.assert_called_once_with(message_ids=["42"], session_info=None)


@pytest.mark.parametrize("event", ["{", "{}", '{"type":"unknown"}'])
def test_prompt_file_reports_corrupt_event(tmp_path, monkeypatch, event):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    (tmp_path / "100.json").write_text('{"metadata":{}}', encoding="utf-8")
    (tmp_path / "100.events.jsonl").write_text(event, encoding="utf-8")
    with pytest.raises(HTTPException) as error:
        routes.get_reasoning_prompt_file("100.json")
    assert error.value.status_code == 500
    assert "100.events.jsonl" in error.value.detail


def _item_meta(item_id: str):
    return {"item_id": item_id, "logical_turn_id": "turn", "timestamp": "2026-11-01T00:00:00"}


def test_replay_preserves_image_shaped_tool_arguments():
    args = {"type": "image", "parts": [{"type": "image", "image_path": "outside.png"}]}
    call = {
        "item_type": "FunctionCallItem", "meta": _item_meta("call"),
        "tool_call": {"call_id": "1", "func_name": "describe", "args": args},
    }
    output = {
        "item_type": "FunctionCallOutputItem", "meta": _item_meta("result"),
        "call_id": "1", "tool_name": "describe", "output": "done", "success": True,
    }
    items = routes._deserialize_replay_items([call, output])
    assert routes.serialize_context_item_snapshot(items[0])["tool_call"]["args"] == args


@pytest.mark.asyncio
async def test_replay_does_not_send_request_with_corrupt_source(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    monkeypatch.setattr(routes, "_ensure_replay_model_exists", lambda name: name)
    monkeypatch.setattr(routes, "_resolve_replay_task_name", lambda *_: pytest.fail("重放应在选择模型任务前停止"))
    (tmp_path / "100.json").write_text('{"metadata":{}}', encoding="utf-8")
    (tmp_path / "100.events.jsonl").write_text("{", encoding="utf-8")
    request = routes.ReasoningReplayRequest(
        model_name="m", source_path="100.json",
        request_items=[{
            "item_type": "UserMessageItem", "meta": _item_meta("user"), "parts": [{"type": "text", "text": "hi"}],
        }],
    )
    result = await routes.replay_reasoning_prompt(request)
    assert not result.success
    assert result.error and "100.events.jsonl" in result.error


@pytest.mark.asyncio
async def test_replay_loads_message_images_off_event_loop(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "REPLAY_IMAGE_ROOTS", (tmp_path,))
    monkeypatch.setattr(routes, "_ensure_replay_model_exists", lambda name: name)
    monkeypatch.setattr(routes, "_resolve_replay_task_name", lambda stage, model: "test")
    image = tmp_path / "a.png"
    image.write_bytes(b"abc")
    parts = [
        {"type": "image", "image_reference": {"image_path": str(image)}},
        {"type": "image", "image_uri": (tmp_path / "missing.png").as_uri()},
    ]
    message = {"item_type": "UserMessageItem", "meta": _item_meta("user"), "parts": parts}
    loop_thread = get_ident()
    read_bytes = Path.read_bytes

    def read_image(path):
        assert get_ident() != loop_thread
        return read_bytes(path)

    async def generate(request):
        item, = request.context_factory(None)
        assert routes.serialize_context_item_snapshot(item)["parts"] == [
            {"type": "image", "image_base64": "YWJj", "image_format": "png"},
            {"type": "text", "text": "[图片]"},
        ]
        return LLMServiceResult(success=True)

    monkeypatch.setattr(Path, "read_bytes", read_image)
    monkeypatch.setattr(routes, "generate_llm_response", generate)
    result = await routes.replay_reasoning_prompt(routes.ReasoningReplayRequest(model_name="m", request_items=[message]))
    assert result.success
    with pytest.raises(ValueError, match="不在允许目录"):
        routes._deserialize_replay_items([dict(message, parts=[{"type": "image", "image_path": "outside.png"}])])


@pytest.mark.parametrize("source_session,exists", [("chat", True), ("other-chat", True), ("chat", False)])
def test_passive_reply_source_uses_explicit_planner_record(tmp_path, monkeypatch, source_session, exists):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    source_path = f"planner/{source_session}/100.json"
    if exists:
        source_file = tmp_path / source_path
        source_file.parent.mkdir(parents=True)
        source_file.write_text(json.dumps({"output_items": []}), encoding="utf-8")
    reply_file = tmp_path / "replyer/chat/200.json"
    reply_file.parent.mkdir(parents=True)
    reply_file.write_text(
        json.dumps(
            {
                "request": {"selection_reason": "调用 ID: execution"},
                "metadata": {
                    "source_planner_uri": f"/api/webui/config/maisaka-prompt-preview?path={quote(source_path, safe='')}",
                },
            }
        ),
        encoding="utf-8",
    )
    detail = routes.get_reasoning_prompt_file("replyer/chat/200.json", include_related=True)
    if source_session == "chat" and exists:
        assert [(item.stage, item.session, item.stem, item.call_id) for item in detail.related_records] == [
            ("planner", "chat", "100", "execution"),
            ("replyer", "chat", "200", ""),
        ]
    else:
        assert [(item.stage, item.session, item.stem) for item in detail.related_records] == [
            ("replyer", "chat", "200")
        ]


def test_explicit_tool_call_source_still_works(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    source_file = tmp_path / "planner/chat/100.json"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(json.dumps({"output_items": [{
        "item_type": "FunctionCallItem", "tool_call": {"call_id": "call-1"},
    }]}), encoding="utf-8")
    reply_file = tmp_path / "replyer/chat/200.json"
    reply_file.parent.mkdir(parents=True)
    reply_file.write_text(json.dumps({"request": {"selection_reason": "调用 ID: call-1"}}), encoding="utf-8")
    detail = routes.get_reasoning_prompt_file("replyer/chat/200.json", include_related=True)
    assert [(item.stage, item.session, item.stem, item.call_id) for item in detail.related_records] == [
        ("planner", "chat", "100", "call-1"),
        ("replyer", "chat", "200", ""),
    ]


def test_tool_call_records_skips_concurrently_deleted_files(tmp_path, monkeypatch):
    routes._cached_tool_call_ids.cache_clear()
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    planner_dir = tmp_path / "planner/chat"
    planner_dir.mkdir(parents=True)
    (planner_dir / "100.json").write_text(
        json.dumps(
            {
                "output_items": [
                    {"item_type": "FunctionCallItem", "tool_call": {"call_id": "call-vanished"}},
                    {"item_type": "FunctionCallItem", "tool_call": {"call_id": "call-live"}},
                ]
            }
        ),
        encoding="utf-8",
    )
    reply_dir = tmp_path / "replyer/chat"
    reply_dir.mkdir(parents=True)
    (reply_dir / "250.json").write_text(
        json.dumps({"request": {"selection_reason": "调用 ID: call-live"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(routes, "_numeric_json_stems", lambda _session_dir: (250, 200))

    detail = routes.get_reasoning_prompt_file("planner/chat/100.json", include_related=True)

    assert [(item.call_id, item.stage, item.stem) for item in detail.related_records] == [
        ("", "planner", "100"),
        ("call-live", "replyer", "250"),
    ]
    assert routes._cached_tool_call_ids.cache_info().currsize == 1

