"""插件数据库能力必须区分正常空结果和事务失败。"""

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import Table, inspect
from sqlmodel import Session, create_engine
import pytest

from src.common.database.database_model import ToolRecord
from src.plugin_runtime.capabilities.data import RuntimeDataCapabilityMixin
from src.services import database_service


@pytest.mark.asyncio
@pytest.mark.parametrize("query_type", ["create", "get", "update", "delete", "count"])
async def test_plugin_database_query_reports_database_errors(query_type: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(auto_commit: bool = True) -> None:
        raise OSError("database offline")

    monkeypatch.setattr(database_service, "get_db_session", unavailable)
    result = await RuntimeDataCapabilityMixin()._cap_database_query(
        "demo",
        "database.query",
        {"model_name": "ToolRecord", "query_type": query_type, "data": {"tool_name": "test"}, "filters": {"id": 1}},
    )
    assert result == {"success": False, "error": "database offline"}


@pytest.fixture
def tool_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    engine = create_engine(f"sqlite:///{tmp_path / 'tools.db'}")
    table = inspect(ToolRecord).local_table
    assert isinstance(table, Table)
    table.create(engine)

    @contextmanager
    def isolated_session(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(database_service, "get_db_session", isolated_session)
    try:
        yield
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("tool_database")
async def test_database_empty_results_and_field_errors() -> None:
    assert await database_service.db_get(ToolRecord) == []
    assert await database_service.db_get(ToolRecord, single_result=True) is None
    assert await database_service.db_count(ToolRecord) == 0
    assert await database_service.db_update(ToolRecord, {"tool_name": "test"}, {"id": 1}) == 0
    assert await database_service.db_delete(ToolRecord, {"id": 1}) == 0
    with pytest.raises(ValueError, match="missing_field"):
        await database_service.db_get(ToolRecord, {"missing_field": 1}, single_result=True)
    with pytest.raises(ValueError, match="missing_field"):
        await database_service.db_save(ToolRecord, {"missing_field": 1})


@pytest.mark.asyncio
@pytest.mark.usefixtures("tool_database")
async def test_database_reports_commit_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject_commit(session: Session) -> None:
        raise OSError("commit failed")

    monkeypatch.setattr(Session, "commit", reject_commit)
    with pytest.raises(OSError, match="commit failed"):
        await database_service.db_save(ToolRecord, {"tool_id": "1", "session_id": "s", "tool_name": "test"})
    assert await database_service.db_count(ToolRecord) == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("tool_database")
async def test_database_upsert_and_ordered_single_result() -> None:
    for tool_id in ("1", "2"):
        await database_service.db_save(ToolRecord, {"tool_id": tool_id, "session_id": "s", "tool_name": "test"})
    saved = await database_service.db_save(ToolRecord, {"tool_name": "new"}, key_field="tool_id", key_value="2")
    assert saved["tool_name"] == "new"
    assert isinstance(saved["timestamp"], str)
    assert await database_service.db_count(ToolRecord) == 2
    assert await database_service.db_get(ToolRecord, order_by="-id", single_result=True) == saved
    assert await database_service.db_update(ToolRecord, {"tool_name": "old"}, {"tool_id": "1"}) == 1
    assert await database_service.db_delete(ToolRecord, {"tool_name": "old"}) == 1
    assert await database_service.db_get(ToolRecord) == [saved]


def test_latest_schema_detector_rejects_partial_unreleased_jargon_versions() -> None:
    from src.common.database.migrations import builtin as builtin_migrations
    from src.common.database.migrations.models import ColumnSchema, DatabaseSchemaSnapshot, TableSchema

    for removed in ("V58_SCHEMA_VERSION", "V59_SCHEMA_VERSION", "V61_SCHEMA_VERSION", "V62_SCHEMA_VERSION"):
        assert not hasattr(builtin_migrations, removed)

    def cols(*names: str) -> dict[str, ColumnSchema]:
        return {name: ColumnSchema(name, "TEXT", None, False, 0) for name in names}

    partial = DatabaseSchemaSnapshot(
        tables={
            "jargons": TableSchema("jargons", cols("id", "scope_kind", "scope_id", "baseline_id", "archived", "revision")),
            "jargon_learning_records": TableSchema("jargon_learning_records", cols("id")),
            "jargon_evidence_links": TableSchema("jargon_evidence_links", cols("jargon_id")),
            "jargon_snapshot_members": TableSchema("jargon_snapshot_members", cols("end_id")),
            "images": TableSchema("images", cols("id")),
        }
    )
    assert builtin_migrations.LatestSchemaVersionDetector().detect_version(partial) is None


def test_v37_v38_v39_paginated_migrations_and_unlink_after_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from src.common.database.migrations import v38_to_v39 as v38_mod
    from src.common.database.migrations.models import MigrationExecutionContext
    from src.common.database.migrations.v36_to_v37 import migrate_v36_to_v37
    from src.common.database.migrations.v37_to_v38 import migrate_v37_to_v38

    engine = create_engine(f"sqlite:///{tmp_path / 'reply_effects.db'}")
    with engine.begin() as conn:
        ctx = MigrationExecutionContext(connection=conn, current_version=36, target_version=37, step_index=1, step_name="v36_to_v37", total_steps=1)
        migrate_v36_to_v37(ctx)
        for idx in range(215):
            payload = json.dumps({"reply": {"reply_metadata": {"model": "m", "idx": idx}}})
            conn.exec_driver_sql(
                "INSERT INTO maisaka_reply_effects (effect_id, session_id, status, created_at, prompt_fingerprint, record_json) "
                "VALUES (?, 's', 'finalized', '2026-01-01 00:00:00', ?, ?)",
                (f"eff-{idx:04d}", f"pf-{idx}", payload),
            )
    with engine.begin() as conn:
        ctx37 = MigrationExecutionContext(connection=conn, current_version=37, target_version=38, step_index=1, step_name="v37_to_v38", total_steps=1)
        migrate_v37_to_v38(ctx37)
        count = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM maisaka_reply_effects WHERE request_fingerprint != ''"
        ).scalar_one()
        assert count == 215

    mirror_dir = tmp_path / "mirrors" / "s"
    mirror_dir.mkdir(parents=True)
    mirror_file = mirror_dir / "eff-0001.json"
    mirror_file.write_text('{"ok": true}', encoding="utf-8")
    monkeypatch.setattr(v38_mod, "_REPLY_EFFECT_BASE_DIR", tmp_path / "mirrors")

    with engine.connect() as conn:
        ctx38 = MigrationExecutionContext(connection=conn, current_version=38, target_version=39, step_index=1, step_name="v38_to_v39", total_steps=1)

        def fail_commit() -> None:
            raise OSError("disk error during commit")

        monkeypatch.setattr(conn, "commit", fail_commit)
        with pytest.raises(OSError, match="disk error during commit"):
            v38_mod.migrate_v38_to_v39(ctx38)
        assert mirror_file.exists()

    with engine.connect() as conn:
        ctx38 = MigrationExecutionContext(connection=conn, current_version=38, target_version=39, step_index=1, step_name="v38_to_v39", total_steps=1)
        v38_mod.migrate_v38_to_v39(ctx38)
        assert not mirror_file.exists()
        assert (mirror_dir / "eff-0001.json.gz").exists()
        blob_count = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM maisaka_reply_effects WHERE record_blob IS NOT NULL AND record_json = '{}'"
        ).scalar_one()
        assert blob_count == 215
    engine.dispose()


@pytest.mark.asyncio
async def test_prompt_manager_revision_locking_async_and_locale_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading
    from src.common.i18n import use_locale
    from src.prompt import prompt_manager as pm_mod
    from src.prompt.prompt_manager import Prompt, PromptManager

    custom_root = tmp_path / "custom_prompts"
    (custom_root / "zh-CN").mkdir(parents=True)
    (custom_root / "en-US").mkdir(parents=True)
    (custom_root / "zh-CN" / "custom_only.prompt").write_text("zh-content", encoding="utf-8")
    (custom_root / "en-US" / "custom_only.prompt").write_text("en-content", encoding="utf-8")
    monkeypatch.setattr(pm_mod, "CUSTOM_PROMPTS_DIR", custom_root)

    with use_locale("en-US"):
        dirs = pm_mod._iter_active_custom_prompt_dirs()
        assert dirs[0] == custom_root / "en-US"
        assert dirs[1] == custom_root / "zh-CN"
        manager = PromptManager()
        manager.load_prompts()
        assert manager.get_prompt("custom_only").template == "en-content"

    # 验证目标 revision 在读盘前捕获，且并发读取不会惊群多次重扫。
    revision = {"val": 1}
    load_calls = 0
    monkeypatch.setattr(pm_mod, "get_prompt_cache_revision", lambda: revision["val"])
    monkeypatch.setattr(pm_mod, "list_prompt_templates", lambda prompts_root=None: {})

    def fake_load_template(name, **_kwargs):
        return type("Resolved", (), {"template": f"v{revision['val']}"})()

    monkeypatch.setattr(pm_mod, "load_prompt_template", fake_load_template)
    manager2 = PromptManager()
    manager2.load_prompts()
    assert manager2.get_prompt("custom_only").template == "v1"

    # 先验证 load_prompts 自身在读盘过程中发生 revision 变更不会吞掉更新。
    manager3 = PromptManager()
    monkeypatch.setattr(
        pm_mod,
        "load_prompt_template",
        lambda name, **_kwargs: (revision.__setitem__("val", 3) if revision["val"] == 2 else None)
        or type("Resolved", (), {"template": "stale-v2"})(),
    )
    revision["val"] = 2
    manager3.load_prompts()
    assert manager3._loaded_cache_revision == 2
    assert manager3._loaded_cache_revision != revision["val"]

    # 验证多线程并发检测到同一新 revision 时只触发一次 load_prompts。
    monkeypatch.setattr(pm_mod, "load_prompt_template", fake_load_template)
    revision["val"] = 10
    load_calls = 0
    orig_load = manager2.load_prompts
    barrier = threading.Barrier(4)

    def count_load() -> None:
        nonlocal load_calls
        load_calls += 1
        orig_load()

    monkeypatch.setattr(manager2, "load_prompts", count_load)
    revision["val"] = 11

    def worker() -> str:
        barrier.wait()
        return manager2.get_prompt("custom_only").template

    results = await asyncio.gather(*(asyncio.to_thread(worker) for _ in range(4)))
    assert results == ["v11"] * 4
    assert load_calls == 1

    fetched = await manager2.get_prompt_async("custom_only")
    assert fetched.template == "v11"

    # 验证 render_prompt 嵌套引用走 get_prompt_async。
    manager2.prompts["nested"] = Prompt("nested", "hello")
    manager2.prompts["outer"] = Prompt("outer", "{nested} world")
    async_calls: list[str] = []
    orig_get_async = manager2.get_prompt_async

    async def spy_get_async(name: str) -> Prompt:
        async_calls.append(name)
        return await orig_get_async(name)

    monkeypatch.setattr(manager2, "get_prompt_async", spy_get_async)
    outer = await manager2.get_prompt_async("outer")
    assert await manager2.render_prompt(outer) == "hello world"
    assert async_calls == ["outer", "nested"]


@pytest.mark.asyncio
async def test_data_models_hardening_and_slots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import base64
    import importlib
    import io
    import json
    from PIL import Image as PILImage
    from maim_message import BaseMessageInfo, GroupInfo as MaimGroupInfo, MessageBase, Seg, UserInfo as MaimUserInfo

    from src.common.data_models.embedding_service_data_models import ImageEmbeddingResult
    from src.common.data_models.image_data_model import MaiImage
    from src.common.data_models.jargon_data_model import MaiJargon
    from src.common.data_models.llm_service_data_models import (
        LLMAudioTranscriptionResult,
        LLMEmbeddingResult,
        LLMGenerationOptions,
        LLMImageOptions,
        LLMResponseResult,
        LLMServiceRequest,
        LLMServiceResult,
    )
    from src.common.data_models.mai_message_data_model import MaiMessage
    from src.common.data_models.message_component_data_model import (
        EmojiComponent,
        ImageComponent,
        MessageSequence,
        VoiceComponent,
    )
    from src.common.database.database_model import Jargon
    from src.platform_io.types import RouteKey

    # CORE-P3-16: BaseDataModel __slots__
    slotted_instances = (
        LLMServiceRequest(task_name="t", request_type="r", prompt="hi"),
        LLMResponseResult(),
        LLMServiceResult(),
        LLMGenerationOptions(),
        LLMImageOptions(),
        LLMAudioTranscriptionResult(),
        LLMEmbeddingResult(),
        ImageEmbeddingResult(),
    )
    for inst in slotted_instances:
        assert not hasattr(inst, "__dict__")

    # CORE-P3-17: expression_data_model removed
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("src.common.data_models.expression_data_model")

    # CORE-P2-24: no-suffix filename preserved via with_suffix and single to_thread
    buf = io.BytesIO()
    PILImage.new("RGB", (2, 2), color="red").save(buf, format="PNG")
    img_bytes = buf.getvalue()
    no_ext = tmp_path / "avatar"
    no_ext.write_bytes(img_bytes)
    model = MaiImage(no_ext)
    to_thread_calls = 0
    orig_to_thread = asyncio.to_thread

    async def counting_to_thread(func, /, *args, **kwargs):
        nonlocal to_thread_calls
        to_thread_calls += 1
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", counting_to_thread)
    await model.calculate_hash_format()
    assert to_thread_calls == 1
    assert model.full_path.name == "avatar.png"
    assert model.full_path.exists()

    # CORE-P2-25: MaiJargon.from_db_instance rejects corrupted or non-dict JSON
    with pytest.raises(json.JSONDecodeError):
        MaiJargon.from_db_instance(Jargon(content="x", meaning="y", session_id_dict="{bad"))
    with pytest.raises(ValueError, match="JSON 对象"):
        MaiJargon.from_db_instance(Jargon(content="x", meaning="y", session_id_dict="[1, 2]"))

    # CORE-P3-18: MaiMessage str(None) guard, optional group_name, async b64encode, and unknown component error
    msg_none_id = MessageBase(
        message_info=BaseMessageInfo(
            platform="qq",
            message_id=None,
            time=1700000000.0,
            user_info=MaimUserInfo(user_id="u1", user_nickname="n1"),
        ),
        message_segment=Seg(type="text", data="hi"),
    )
    with pytest.raises(ValueError, match="message_id"):
        MaiMessage.from_maim_message(msg_none_id, route_key=RouteKey(platform="qq"))

    msg_no_group_name = MessageBase(
        message_info=BaseMessageInfo(
            platform="qq",
            message_id="m1",
            time=1700000000.0,
            user_info=MaimUserInfo(user_id="u1", user_nickname="n1"),
            group_info=MaimGroupInfo(group_id="g1", group_name=None),
        ),
        message_segment=Seg(type="text", data="hi"),
    )
    parsed = MaiMessage.from_maim_message(msg_no_group_name, route_key=RouteKey(platform="qq"))
    assert parsed.message_info.group_info is not None
    assert parsed.message_info.group_info.group_name == ""

    to_thread_calls = 0
    for comp, expected_type in (
        (ImageComponent(binary_data=img_bytes), "image"),
        (EmojiComponent(binary_data=img_bytes), "emoji"),
        (VoiceComponent(binary_data=img_bytes), "voice"),
    ):
        seg = await comp.to_seg()
        assert seg.type == expected_type
        assert seg.data == base64.b64encode(img_bytes).decode("ascii")
    assert to_thread_calls == 3

    with pytest.raises(TypeError, match="不支持的消息组件类型"):
        MessageSequence([object()]).to_dict()  # type: ignore[list-item]
