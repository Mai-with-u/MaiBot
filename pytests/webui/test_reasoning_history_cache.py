from datetime import datetime
from pathlib import Path
from threading import Event, Thread, get_ident
from types import SimpleNamespace
from typing import Any, Dict
import asyncio
import json
import os

from fastapi import HTTPException
import pytest

from src.common import runtime_loop
from src.maisaka.context.compaction import ContextSummaryMessage
from src.maisaka.context.messages import ReferenceMessage, ReferenceMessageType
from src.maisaka.display.prompt_preview_logger import PromptPreviewLogger
from src.webui.routers import reasoning_process as routes


def write_record(root: Path, session: str, stem: int, text: str, stage: str = "replyer") -> Path:
    path = root / stage / session / f"{stem}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "metadata": {"model_name": "test-model", "duration_ms": 10},
        "output_items": [{"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": text}]}],
    }), encoding="utf-8")
    os.utime(path, ns=(stem * 1_000_000, stem * 1_000_000))
    return path


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)
    monkeypatch.setattr(routes, "_list_session_infos", lambda stage, names: [
        routes.ReasoningPromptSessionInfo(name=name, display_name=name, chat_type="group") for name in names
    ])
    for session in ("chat-a", "chat-b"):
        for index in range(23):
            stem = 100_000 + index * 20_000
            write_record(tmp_path, session, stem, f"answer-{index}")
        # 同输出、十秒内重复；另一聊天流的相同输出必须保留。
        write_record(tmp_path, session, 100_001, "answer-0")
    routes._cached_stage_prompt_file_record.cache_clear()
    routes._cached_replyer_output_matches.cache_clear()
    routes._cached_is_legacy_jargon_learning_update_file.cache_clear()
    routes._cached_jargon_learning_update_info.cache_clear()
    yield tmp_path
    routes._cached_stage_prompt_file_record.cache_clear()
    routes._cached_replyer_output_matches.cache_clear()
    routes._cached_is_legacy_jargon_learning_update_file.cache_clear()
    routes._cached_jargon_learning_update_info.cache_clear()


def query(**overrides: Any) -> Dict[str, Any]:
    stage = overrides.get("stage", "replyer")
    session = overrides.get("session", "chat-a")
    action = overrides.get("action", "")
    search = overrides.get("search", "")
    target_stem = overrides.get("target_stem", "")
    page = overrides.get("page", 1)
    page_size = overrides.get("page_size", 10)
    if (
        not isinstance(stage, str)
        or not isinstance(session, str)
        or not isinstance(action, str)
        or not isinstance(search, str)
        or not isinstance(target_stem, str)
    ):
        raise TypeError("推理历史查询的文本参数必须是字符串")
    if not isinstance(page, int) or isinstance(page, bool) or not isinstance(page_size, int) or isinstance(page_size, bool):
        raise TypeError("推理历史查询的页码必须是整数")
    return routes.list_reasoning_prompt_files(
        stage=stage,
        session=session,
        action=action,
        search=search,
        target_stem=target_stem,
        page=page,
        page_size=page_size,
    ).model_dump()


def test_reply_history_includes_request_type_directory(history):
    latest = write_record(history, "chat-a", 900_000, "latest-reply", stage="maisaka.replyer")
    write_record(history, "chat-a", 100_002, "answer-0", stage="maisaka.replyer")
    write_record(history, "chat-c", 920_000, "alias-only-session", stage="maisaka.replyer")

    result = query()
    assert result["total"] == 24
    assert result["items"][0]["stem"] == "900000"
    assert result["items"][0]["output_preview"] == "latest-reply"
    assert result["items"][0]["json_path"] == latest.relative_to(history).as_posix()
    assert routes._resolve_prompt_log_path(result["items"][0]["json_path"], {".json"}) == latest
    assert query(search="latest-reply")["total"] == 1
    assert query(target_stem="900000", page=3)["page"] == 1
    assert query(stage="maisaka.replyer")["items"][0]["stem"] == "900000"
    assert query(session="chat-c")["items"][0]["output_preview"] == "alias-only-session"
    assert query(session=routes.ALL_GROUP_SESSIONS)["total"] == 48
    stage = next(item for item in result["stage_infos"] if item["name"] == "replyer")
    assert stage["session_count"] == 3
    assert "maisaka.replyer" not in result["stages"]


def test_cache_preserves_deduplication_search_and_pagination(history, monkeypatch):
    queries = [{}, {"page": 2}, {"page": 3}, {"target_stem": "100001"}, {"target_stem": "100000"},
               {"search": "answer-1"}, {"action": "missing"}, {"session": routes.ALL_GROUP_SESSIONS}]
    with monkeypatch.context() as uncached:
        uncached.setattr(routes, "_hydrate_cached_stage_prompt_file_record", routes._hydrate_prompt_file_record)
        expected = [query(**params) for params in queries]
    assert expected[0]["total"] == 23
    assert expected[-1]["total"] == 46

    reads = []
    load = routes._load_prompt_json

    def counted_load(path):
        reads.append(path)
        return load(path)

    monkeypatch.setattr(routes, "_load_prompt_json", counted_load)
    assert [query(**params) for params in queries] == expected
    assert len(set(reads)) == 48
    reads.clear()
    assert [query(**params) for params in queries] == expected
    assert reads == []


def test_cache_refreshes_only_changed_records_and_removes_deleted_records(history, monkeypatch):
    query()
    reads = []
    load = routes._load_prompt_json

    def counted_load(path):
        reads.append(path.name)
        return load(path)

    monkeypatch.setattr(routes, "_load_prompt_json", counted_load)
    # 原地等长改写，不依赖目录时间或总大小，重复数量应立即变化。
    changed = history / "replyer/chat-a/100001.json"
    stat = changed.stat()
    changed.write_bytes(changed.read_bytes().replace(b"answer-0", b"changed!"))
    os.utime(changed, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    write_record(history, "chat-a", 900_000, "new answer")
    result = query()
    assert result["total"] == 25
    assert sorted(reads) == ["100001.json", "900000.json"]
    changed.unlink()
    reads.clear()
    assert query()["total"] == 24
    assert reads == []


def test_event_append_invalidates_summary_and_cached_models_are_isolated(history):
    result = query()
    assert result["total"] == 23
    event_path = history / "replyer/chat-a/100001.events.jsonl"
    event_path.write_text(json.dumps({
        "type": "succeeded", "recorded_at": "2026-11-01T00:00:00", "metadata": {}, "generation_attempts": [],
        "output_items": [{"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": "event reply"}]}],
    }) + "\n", encoding="utf-8")
    assert query()["total"] == 24
    records = routes._collect_prompt_file_records_for_session("replyer", "chat-a", {})
    items = routes._hydrate_prompt_file_records(records, include_output_preview=True)
    items[0].output_preview = "mutated"
    again = routes._hydrate_prompt_file_records(records, include_output_preview=True)
    assert again[0].output_preview != "mutated"
    event_path.unlink()
    assert query()["total"] == 23


def test_search_keeps_matching_full_output_beyond_preview_and_refreshes(history, monkeypatch):
    path = write_record(history, "chat-a", 900_000, "long reply " * 30 + "unique-tail")
    assert "unique-tail" not in query()["items"][0]["output_preview"]
    assert query(search="unique-tail")["total"] == 1

    reads = []
    load = routes._load_prompt_json

    def counted_load(file_path):
        reads.append(file_path)
        return load(file_path)

    monkeypatch.setattr(routes, "_load_prompt_json", counted_load)
    assert query(search="unique-tail")["total"] == 1
    assert reads == []
    stat = path.stat()
    path.write_bytes(path.read_bytes().replace(b"unique-tail", b"changed-end"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert query(search="unique-tail")["total"] == 0
    assert set(reads) == {path}


def test_clear_stage_deletes_both_replyer_storage_dirs(tmp_path, monkeypatch):
    resolved_root = tmp_path.resolve()
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", resolved_root)
    monkeypatch.setattr(PromptPreviewLogger, "_BASE_DIR", resolved_root)
    monkeypatch.setattr(PromptPreviewLogger, "_IMAGE_DIR", (resolved_root / "prompt_imgs").resolve())
    monkeypatch.setattr(PromptPreviewLogger, "_image_index_ready", False)
    monkeypatch.setattr(PromptPreviewLogger, "_images_by_preview", {})
    monkeypatch.setattr(PromptPreviewLogger, "_previews_by_image", {})
    monkeypatch.setattr(PromptPreviewLogger, "_record_signatures", {})
    monkeypatch.setattr(PromptPreviewLogger, "_index_pending", set())

    write_record(resolved_root, "chat-a", 100_000, "legacy-1", stage="replyer")
    write_record(resolved_root, "chat-a", 101_000, "legacy-2", stage="replyer")
    write_record(resolved_root, "chat-b", 102_000, "new-1", stage="maisaka.replyer")

    res = routes.clear_reasoning_prompt_stage("replyer")
    assert res.stage == "replyer"
    assert res.deleted_files == 3
    assert not (resolved_root / "replyer").exists()
    assert not (resolved_root / "maisaka.replyer").exists()

    write_record(resolved_root, "chat-c", 103_000, "only-alias", stage="maisaka.replyer")
    res_alias = routes.clear_reasoning_prompt_stage("maisaka.replyer")
    assert res_alias.stage == "replyer"
    assert res_alias.deleted_files == 1
    assert not (resolved_root / "maisaka.replyer").exists()

    res_empty = routes.clear_reasoning_prompt_stage("replyer")
    assert res_empty.stage == "replyer"
    assert res_empty.deleted_files == 0


def test_legacy_jargon_learning_update_detection_uses_lru_cache(history, monkeypatch):
    legacy_path = history / "jargon_learning_update/chat-a/100000.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps({"record_type": "jargon_learning_update", "learning_session_id": "s1"}),
        encoding="utf-8",
    )
    os.utime(legacy_path, ns=(100_000_000, 100_000_000))

    new_path = history / "jargon_learning_update/chat-a/200000.json"
    new_path.write_text(
        json.dumps(
            {
                "request": {"selection_reason": "词条: 绝绝子\n推断阶段: compare"},
                "metadata": {"model_name": "m", "duration_ms": 5},
                "output_items": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.utime(new_path, ns=(200_000_000, 200_000_000))

    orig_open = Path.open
    opened_legacy = 0
    counting = True

    def counted_open(self, *args, **kwargs):
        nonlocal opened_legacy
        if counting and self == legacy_path:
            opened_legacy += 1
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted_open)

    first = query(stage="jargon_learning_update", session="chat-a")
    assert first["total"] == 1
    assert first["items"][0]["stem"] == "200000"
    assert opened_legacy == 1
    assert routes._cached_is_legacy_jargon_learning_update_file.cache_info().misses == 2

    second = query(stage="jargon_learning_update", session="chat-a")
    assert second["total"] == 1
    assert opened_legacy == 1
    assert routes._cached_is_legacy_jargon_learning_update_file.cache_info().hits == 2

    counting = False
    stat = legacy_path.stat()
    legacy_path.write_text(
        json.dumps({"record_type": "jargon_learning_update", "learning_session_id": "s2-updated"}),
        encoding="utf-8",
    )
    os.utime(legacy_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    counting = True

    third = query(stage="jargon_learning_update", session="chat-a")
    assert third["total"] == 1
    assert opened_legacy == 2
    assert routes._cached_is_legacy_jargon_learning_update_file.cache_info().misses == 3
    assert routes._cached_is_legacy_jargon_learning_update_file.cache_info().hits == 3

    counting = False
    stat = legacy_path.stat()
    legacy_path.write_text(
        json.dumps({"metadata": {"model_name": "m", "duration_ms": 1}, "output_items": []}),
        encoding="utf-8",
    )
    os.utime(legacy_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    counting = True

    fourth = query(stage="jargon_learning_update", session="chat-a")
    assert fourth["total"] == 2
    assert routes._cached_is_legacy_jargon_learning_update_file.cache_info().misses == 4
    assert routes._cached_is_legacy_jargon_learning_update_file.cache_info().hits == 4


def test_non_replyer_stages_collapse_equivalent_cache_keys(history, monkeypatch):
    for idx in range(14):
        stem = 200_000 + idx * 1_000
        path = history / "planner/chat-a" / f"{stem}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "metadata": {"model_name": "planner-m", "duration_ms": 10 + idx},
                    "output_items": [
                        {
                            "item_type": "FunctionCallItem",
                            "tool_call": {
                                "call_id": f"call-{idx}",
                                "func_name": "reply" if idx % 2 == 0 else "skip_turn",
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        os.utime(path, ns=(stem * 1_000_000, stem * 1_000_000))

    for stage, payload in (
        (
            "llm_error",
            {
                "metadata": {"model_name": "err-m", "duration_ms": 50, "status": "failed"},
                "generation_attempts": [{"error": {"message": "timeout"}}],
            },
        ),
        (
            "expression_selector",
            {
                "metadata": {"model_name": "expr-m", "duration_ms": 12},
                "request_items": [
                    {
                        "item_type": "SystemMessageItem",
                        "parts": [{"type": "text", "text": "1: 情景=打招呼 | 风格=俏皮"}],
                    }
                ],
                "output_items": [
                    {"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": '{"selected_ids": [1]}'}]}
                ],
            },
        ),
        (
            "replyer_creative",
            {
                "metadata": {"model_name": "creative-m", "duration_ms": 20},
                "output_items": [
                    {"item_type": "AssistantMessageItem", "parts": [{"type": "text", "text": "creative-reply"}]}
                ],
            },
        ),
    ):
        file_path = history / stage / "chat-a" / "300000.json"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.utime(file_path, ns=(300_000_000, 300_000_000))

    reads: list[str] = []
    orig_load = routes._load_prompt_json

    def counted_load(file_path: Path) -> Dict[str, Any]:
        reads.append(f"{file_path.parent.parent.name}/{file_path.name}")
        return orig_load(file_path)

    monkeypatch.setattr(routes, "_load_prompt_json", counted_load)
    routes._cached_stage_prompt_file_record.cache_clear()

    browse_planner = query(stage="planner", session="chat-a", page=1, page_size=10)
    assert browse_planner["total"] == 14
    assert len(reads) == 10
    assert routes._cached_stage_prompt_file_record.cache_info().currsize == 10

    reads.clear()
    filtered_planner = query(stage="planner", session="chat-a", action="reply", page=1, page_size=10)
    assert filtered_planner["total"] == 7
    # 首页 10 条已命中同一缓存槽，仅补读剩余 4 条，且 LRU 槽位不翻倍。
    assert len(reads) == 4
    assert routes._cached_stage_prompt_file_record.cache_info().currsize == 14

    reads.clear()
    assert query(stage="planner", session="chat-a", search="skip_turn", page=1, page_size=10)["total"] == 7
    assert reads == []

    for stage, search_term in (
        ("llm_error", "timeout"),
        ("expression_selector", "俏皮"),
        ("replyer_creative", "creative-reply"),
    ):
        reads.clear()
        before_size = routes._cached_stage_prompt_file_record.cache_info().currsize
        assert query(stage=stage, session="chat-a", page=1, page_size=10)["total"] == 1
        assert len(reads) == 1
        after_browse_size = routes._cached_stage_prompt_file_record.cache_info().currsize
        assert after_browse_size == before_size + 1

        reads.clear()
        assert query(stage=stage, session="chat-a", search=search_term, page=1, page_size=10)["total"] == 1
        assert reads == []
        assert routes._cached_stage_prompt_file_record.cache_info().currsize == after_browse_size


@pytest.mark.asyncio
async def test_get_chat_active_context_bridges_main_loop_and_avoids_double_read(tmp_path, monkeypatch):
    from src.chat.heart_flow import heartflow_manager as hf_module
    from src.maisaka.focus import focus_mode_manager

    webui_thread = get_ident()
    main_loop = asyncio.new_event_loop()
    main_ready = Event()
    main_thread_ids: list[int] = []

    def _run_main_loop() -> None:
        asyncio.set_event_loop(main_loop)
        main_thread_ids.append(get_ident())
        main_ready.set()
        main_loop.run_forever()

    main_thread = Thread(target=_run_main_loop, daemon=True)
    main_thread.start()
    assert main_ready.wait(timeout=5)
    main_thread_id = main_thread_ids[0]
    monkeypatch.setattr(runtime_loop, "get_main_loop", lambda: main_loop)
    monkeypatch.setattr(routes, "PROMPT_LOG_ROOT", tmp_path)

    try:
        # 1. Focus 会话必须在主循环读取可变状态并返回不可变快照
        focus_summary = ContextSummaryMessage(content="focus-summary", timestamp=datetime.now())

        class ThreadCheckedFocusGroup:
            def __init__(self) -> None:
                self._service = SimpleNamespace(_active_tool_names=("reply", "wait"))

            @property
            def history(self):
                assert get_ident() == main_thread_id
                return [focus_summary]

        monkeypatch.setattr(focus_mode_manager, "groups", {"scope-1": ThreadCheckedFocusGroup()})

        focus_res = await routes.get_chat_active_context("focus:scope-1")
        assert focus_res.runtime_active is True
        assert focus_res.memory == [focus_summary.processed_plain_text]
        assert focus_res.tools == ["reply", "wait"]

        inactive_focus = await routes.get_chat_active_context("focus:missing")
        assert inactive_focus.runtime_active is False
        assert inactive_focus.memory == []
        assert inactive_focus.tools == []

        # 2. 缺失聊天流触发 404，且 DB 检查发生在工作线程（既非 WebUI 循环也非主循环）
        db_threads: list[int] = []

        class FakeChatManager:
            def __init__(self, known: set[str]) -> None:
                self._known = known

            def get_existing_session_by_session_id(self, session_id: str):
                db_threads.append(get_ident())
                return SimpleNamespace(session_id=session_id) if session_id in self._known else None

        monkeypatch.setattr(routes, "_get_chat_manager", lambda: FakeChatManager({"chat-1", "chat-idle"}))

        with pytest.raises(HTTPException) as missing_exc:
            await routes.get_chat_active_context("chat-missing")
        assert missing_exc.value.status_code == 404
        assert db_threads[-1] not in {webui_thread, main_thread_id}

        # 3. 活跃聊天流在主循环仅读取一次 _focus_group，磁盘表达式读取在工作线程
        chat_summary = ContextSummaryMessage(content="group-summary", timestamp=datetime.now())
        jargon_msg = ReferenceMessage(
            content="黑话",
            timestamp=datetime.now(),
            reference_type=ReferenceMessageType.JARGON,
            jargon_entries=(("yyds", "永远的神"),),
        )

        class SingleReadFocusRuntime:
            def __init__(self) -> None:
                self.focus_reads = 0
                self._chat_history = [jargon_msg]
                self._chat_loop_service = SimpleNamespace(_active_tool_names=("reply",))

            @property
            def _focus_group(self):
                assert get_ident() == main_thread_id
                self.focus_reads += 1
                if self.focus_reads > 1:
                    return None
                return SimpleNamespace(history=[chat_summary])

        runtime = SingleReadFocusRuntime()
        monkeypatch.setattr(
            hf_module.heartflow_manager,
            "heartflow_chat_list",
            {"chat-1": runtime},
        )

        expr_threads: list[int] = []

        def fake_latest_expressions(session_id: str):
            expr_threads.append(get_ident())
            assert session_id == "chat-1"
            return ["俏皮一点"], 123456

        monkeypatch.setattr(routes, "_latest_replyer_expressions", fake_latest_expressions)

        active_res = await routes.get_chat_active_context("chat-1")
        assert runtime.focus_reads == 1
        assert db_threads[-1] not in {webui_thread, main_thread_id}
        assert len(expr_threads) == 1
        assert expr_threads[0] not in {webui_thread, main_thread_id}
        assert active_res.runtime_active is True
        assert active_res.memory == [chat_summary.processed_plain_text]
        assert [(item.name, item.meaning) for item in active_res.jargon] == [("yyds", "永远的神")]
        assert active_res.expressions == ["俏皮一点"]
        assert active_res.replyer_timestamp == 123456
        assert active_res.tools == ["reply"]

        # 4. 非活跃聊天流不读磁盘表达式
        idle_res = await routes.get_chat_active_context("chat-idle")
        assert idle_res.runtime_active is False
        assert idle_res.expressions == []
        assert len(expr_threads) == 1
    finally:
        main_loop.call_soon_threadsafe(main_loop.stop)
        main_thread.join(timeout=5)
        main_loop.close()
