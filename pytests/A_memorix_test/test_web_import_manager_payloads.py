from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import asyncio
import json
import numpy as np
import pytest

from src.A_memorix.core.strategies.base import ChunkContext, KnowledgeType, ProcessedChunk, SourceInfo
from src.A_memorix.core.strategies.chat_log import ChatLogStrategy
from src.A_memorix.core.strategies.factual import FactualStrategy
from src.A_memorix.core.strategies.narrative import NarrativeStrategy
from src.A_memorix.core.storage.knowledge_types import ImportStrategy
from src.A_memorix.core.utils.web_import_manager import (
    ImportChunkRecord,
    ImportFileRecord,
    ImportTaskManager,
    ImportTaskRecord,
)
from src.A_memorix.core.utils.relation_write_service import RelationWriteService


class _DummyMetadataStore:
    def __init__(self) -> None:
        self.paragraphs: list[dict[str, object]] = []
        self.entities: list[str] = []
        self.relations: list[tuple[str, str, str]] = []
        self.paragraph_backfills: list[tuple[str, str]] = []
        self.relation_vector_states: list[tuple[str, str, str | None, bool]] = []

    def add_paragraph(self, **kwargs):
        self.paragraphs.append(dict(kwargs))
        return f"paragraph-{len(self.paragraphs)}"

    def add_entity(self, *, name: str, source_paragraph: str = "") -> str:
        del source_paragraph
        self.entities.append(name)
        return f"entity-{name}"

    def add_entities_batch(
        self,
        names: list[str],
        source_paragraph: str = "",
        **kwargs,
    ) -> list[str]:
        del kwargs
        return [self.add_entity(name=name, source_paragraph=source_paragraph) for name in names]

    def add_relation(self, *, subject: str, predicate: str, obj: str, **kwargs) -> str:
        del kwargs
        self.relations.append((subject, predicate, obj))
        return f"relation-{len(self.relations)}"

    def add_relations_batch(self, relations: list[tuple[str, str, str]], **kwargs) -> list[str]:
        return [
            self.add_relation(subject=subject, predicate=predicate, obj=obj, **kwargs)
            for subject, predicate, obj in relations
        ]

    def set_relation_vector_state(
        self,
        rel_hash: str,
        state: str,
        error: str | None = None,
        bump_retry: bool = False,
    ) -> None:
        self.relation_vector_states.append((rel_hash, state, error, bump_retry))

    @staticmethod
    def get_relation_status_batch(relation_hashes: list[str]) -> dict[str, dict[str, bool]]:
        return {relation_hash: {"is_inactive": False} for relation_hash in relation_hashes}

    def enqueue_paragraph_vector_backfill(self, paragraph_hash: str, *, error: str = "") -> None:
        self.paragraph_backfills.append((paragraph_hash, error))

    def get_live_paragraphs_by_source(self, source: str):
        return [
            paragraph
            for paragraph in self.paragraphs
            if paragraph.get("source") == source and not paragraph.get("is_deleted")
        ]

    @staticmethod
    def transaction(*, immediate: bool = False):
        del immediate
        return nullcontext()


class _DummyGraphStore:
    def __init__(self) -> None:
        self.nodes: list[list[str]] = []
        self.edges: list[list[tuple[str, str]]] = []

    def add_nodes(self, nodes):
        self.nodes.append(list(nodes))

    def add_edges(self, edges, relation_hashes=None):
        del relation_hashes
        self.edges.append(list(edges))

    @staticmethod
    def batch_update():
        return nullcontext()


class _DummyVectorStore:
    def __init__(self) -> None:
        self.dimension = 4
        self.ids: list[str] = []
        self._deleted_ids: set[str] = set()
        self.add_count = 0
        self.save_count = 0
        self.load_count = 0

    def __contains__(self, item: str) -> bool:
        return item in self.ids and item not in self._deleted_ids

    def add(self, vectors, ids):
        if vectors.shape[1] != self.dimension:
            raise ValueError(f"Dimension mismatch: {vectors.shape[1]} vs {self.dimension}")
        tombstoned = [item for item in ids if item in self._deleted_ids]
        if tombstoned:
            raise ValueError("向量 ID 已被删除，请先调用 restore() 恢复")
        added = 0
        for item in ids:
            if item in self.ids:
                continue
            self.ids.append(item)
            added += 1
        self.add_count += added
        return added

    def delete(self, ids) -> int:
        deleted = 0
        for item in ids:
            if item in self.ids and item not in self._deleted_ids:
                self._deleted_ids.add(item)
                deleted += 1
        return deleted

    def restore(self, ids) -> int:
        restored = 0
        for item in dict.fromkeys(ids):
            if item in self.ids and item in self._deleted_ids:
                self._deleted_ids.remove(item)
                restored += 1
        return restored

    def save(self) -> None:
        self.save_count += 1

    def load(self) -> None:
        self.load_count += 1

    def has_data(self) -> bool:
        return bool(self.ids)


class _DummyEmbeddingManager:
    def __init__(
        self,
        *,
        delay: float = 0.0,
        fail_for: str = "",
        dimension: int = 4,
        batch_size: int = 32,
        max_concurrent: int = 5,
    ) -> None:
        self.delay = delay
        self.fail_for = fail_for
        self.dimension = dimension
        self.batch_size = batch_size
        self.max_concurrent = max_concurrent
        self.inflight = 0
        self.max_inflight = 0
        self.calls: list[str] = []
        self.batch_calls: list[list[str]] = []

    async def encode(self, text: str) -> np.ndarray:
        self.calls.append(text)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.fail_for and self.fail_for in text:
                raise RuntimeError("embedding failed")
        finally:
            self.inflight -= 1
        return np.ones(self.dimension, dtype=np.float32)

    async def encode_batch(self, texts: list[str]) -> np.ndarray:
        self.batch_calls.append(list(texts))
        vectors = await asyncio.gather(*(self.encode(text) for text in texts))
        return np.asarray(vectors, dtype=np.float32)


def _build_manager(
    *,
    embedding_manager: _DummyEmbeddingManager | None = None,
    relation_vectorization_enabled: bool = False,
    vector_pool_mode: str = "single",
    data_dir: Path | None = None,
) -> tuple[ImportTaskManager, _DummyMetadataStore]:
    metadata_store = _DummyMetadataStore()
    config = {
        "retrieval.relation_vectorization": {
            "enabled": relation_vectorization_enabled,
            "write_on_import": relation_vectorization_enabled,
        },
        "retrieval.vector_pools.mode": vector_pool_mode,
    }
    if data_dir is not None:
        config["storage.data_dir"] = str(data_dir)
    graph_store = _DummyGraphStore()
    legacy_vector_store = _DummyVectorStore()
    paragraph_vector_store = _DummyVectorStore()
    graph_vector_store = _DummyVectorStore()
    profile_refreshes: list[tuple[list[str], str]] = []

    def record_person_evidence_written(person_ids: list[str], *, reason: str) -> None:
        profile_refreshes.append((list(person_ids), reason))

    plugin = SimpleNamespace(
        metadata_store=metadata_store,
        graph_store=graph_store,
        vector_store=legacy_vector_store,
        paragraph_vector_store=paragraph_vector_store,
        graph_vector_store=graph_vector_store,
        embedding_manager=embedding_manager or _DummyEmbeddingManager(),
        relation_write_service=None,
        get_config=lambda key, default=None: config.get(key, default),
        _is_embedding_degraded=lambda: False,
        _allow_metadata_only_write=lambda: True,
        profile_refreshes=profile_refreshes,
        record_person_evidence_written=record_person_evidence_written,
    )
    manager = ImportTaskManager(plugin)
    return manager, metadata_store


def test_runtime_store_persistence_uses_fingerprint_entrypoint() -> None:
    manager, _ = _build_manager()
    persisted: list[object] = []
    graph_saves: list[bool] = []
    manager.plugin.persist_vector_store = lambda store: persisted.append(store)
    manager.plugin.graph_store.save = lambda: graph_saves.append(True)
    expected_stores = manager._vector_stores_for_persistence()

    manager._save_runtime_stores_locked()

    assert persisted == expected_stores
    assert graph_saves == [True]


def _build_progress_task(task_id: str, total_chunks: int = 2) -> ImportTaskRecord:
    file_record = ImportFileRecord(
        file_id="file-1",
        name="demo.txt",
        source_kind="paste",
        input_mode="text",
        total_chunks=total_chunks,
        chunks=[
            ImportChunkRecord(chunk_id=f"chunk-{index}", index=index, chunk_type="text")
            for index in range(total_chunks)
        ],
    )
    return ImportTaskRecord(task_id=task_id, source="paste", params={}, files=[file_record])


def _build_chunk(data) -> ProcessedChunk:
    return ProcessedChunk(
        type=KnowledgeType.FACTUAL,
        source=SourceInfo(file="demo.txt", offset_start=0, offset_end=4),
        chunk=ChunkContext(chunk_id="chunk-1", index=0, text="Alice 持有地图"),
        data=data,
    )


def _test_manifest_path(name: str) -> Path:
    path = Path("temp") / "web_import_manager_tests" / name
    if path.exists():
        path.unlink()
    return path


def _test_directory(name: str) -> Path:
    path = Path("temp") / "web_import_manager_tests" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_import_state_uses_data_dir_imports_and_migrates_legacy_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "a-memorix"
    legacy_manifest = data_dir / "import_manifest.json"
    legacy_reports = data_dir / "web_import_reports"
    legacy_tasks = data_dir / "web_import_tmp"
    legacy_reports.mkdir(parents=True)
    legacy_tasks.mkdir(parents=True)
    legacy_manifest.write_text('{"source": {"status": "completed"}}', encoding="utf-8")
    (legacy_reports / "report.json").write_text("{}", encoding="utf-8")
    (legacy_tasks / "stale.txt").write_text("stale", encoding="utf-8")
    plugin = SimpleNamespace(
        get_config=lambda key, default=None: str(data_dir) if key == "storage.data_dir" else default,
    )

    manager = ImportTaskManager(plugin)

    assert manager._temp_root == data_dir / "imports" / "tasks"
    assert manager._reports_root == data_dir / "imports" / "reports"
    assert manager._manifest_path == data_dir / "imports" / "manifest.json"
    assert manager._load_manifest() == {"source": {"status": "completed"}}
    assert (manager._reports_root / "report.json").is_file()
    assert not legacy_manifest.exists()
    assert not legacy_reports.exists()
    assert (legacy_tasks / "stale.txt").is_file()


def test_import_aliases_are_fixed_under_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "a-memorix"
    external_dir = tmp_path / "external"
    config = {
        "storage.data_dir": str(data_dir),
        "web.import.path_aliases": {"raw": str(external_dir), "outside": str(external_dir)},
    }
    plugin = SimpleNamespace(get_config=lambda key, default=None: config.get(key, default))

    manager = ImportTaskManager(plugin)

    assert manager.get_path_aliases() == {
        "raw": str((data_dir / "imports" / "source" / "raw").resolve()),
        "lpmm": str((data_dir / "imports" / "source" / "lpmm").resolve()),
        "maibot": str((data_dir / "imports" / "source" / "maibot").resolve()),
        "converted": str((data_dir / "imports" / "converted").resolve()),
    }
    assert all(Path(path).is_dir() for path in manager.get_path_aliases().values())
    with pytest.raises(ValueError, match="未知路径别名"):
        manager.resolve_path_alias("outside")


def test_import_task_kinds_use_their_fixed_aliases(tmp_path: Path) -> None:
    data_dir = tmp_path / "a-memorix"
    plugin = SimpleNamespace(
        get_config=lambda key, default=None: str(data_dir) if key == "storage.data_dir" else default,
    )
    manager = ImportTaskManager(plugin)

    with pytest.raises(ValueError, match="raw 导入目录"):
        manager._normalize_raw_scan_params({"alias": "lpmm"})
    with pytest.raises(ValueError, match="lpmm 导入目录"):
        manager._normalize_lpmm_openie_params({"alias": "raw"})
    with pytest.raises(ValueError, match="lpmm 导入目录"):
        manager._normalize_lpmm_convert_params({"alias": "raw"})
    with pytest.raises(ValueError, match="converted 导入目录"):
        manager._normalize_lpmm_convert_params({"target_alias": "raw"})

    legacy_target = manager._normalize_lpmm_convert_params({"target_alias": "plugin_data"})
    assert legacy_target["target_alias"] == "converted"


@pytest.mark.asyncio
async def test_staged_upload_must_stay_under_import_root(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "a-memorix"
    manager, _ = _build_manager(data_dir=data_dir)
    staged_file = data_dir / "imports" / "staging" / "request" / "demo.txt"
    staged_file.parent.mkdir(parents=True)
    staged_file.write_text("demo", encoding="utf-8")

    async def skip_worker() -> None:
        return None

    monkeypatch.setattr(manager, "_ensure_worker", skip_worker)
    summary = await manager.create_upload_task(
        [{"staged_path": str(staged_file), "filename": "demo.txt"}],
        {"strategy_override": "factual"},
    )

    task = manager._tasks[summary["task_id"]]
    temp_path = task.files[0].temp_path
    if temp_path is None:
        raise AssertionError("staged temp_path 未写入")
    assert Path(temp_path).is_relative_to(data_dir / "imports" / "tasks")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside", encoding="utf-8")
    with pytest.raises(ValueError, match="必须位于导入目录"):
        await manager.create_upload_task(
            [{"staged_path": str(outside_file), "filename": "outside.txt"}],
            {"strategy_override": "factual"},
        )


def test_maibot_migration_allows_live_db_or_import_directory(tmp_path: Path) -> None:
    data_dir = tmp_path / "a-memorix"
    plugin = SimpleNamespace(
        get_config=lambda key, default=None: str(data_dir) if key == "storage.data_dir" else default,
    )
    manager = ImportTaskManager(plugin)
    import_db = data_dir / "imports" / "source" / "maibot" / "history.db"

    default_params = manager._normalize_migration_params({})
    relative_params = manager._normalize_migration_params({"source_db": "history.db"})
    absolute_params = manager._normalize_migration_params({"source_db": str(import_db)})

    assert Path(default_params["source_db"]) == manager._default_maibot_source_db().resolve()
    assert Path(relative_params["source_db"]) == import_db.resolve()
    assert Path(absolute_params["source_db"]) == import_db.resolve()
    with pytest.raises(ValueError, match="必须位于导入目录"):
        manager._normalize_migration_params({"source_db": str(tmp_path / "outside.db")})


@pytest.mark.asyncio
async def test_temporal_backfill_always_targets_active_store(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "a-memorix"
    (data_dir / "metadata").mkdir(parents=True)
    plugin = SimpleNamespace(
        get_config=lambda key, default=None: str(data_dir) if key == "storage.data_dir" else default,
    )
    manager = ImportTaskManager(plugin)

    async def skip_worker() -> None:
        return None

    monkeypatch.setattr(manager, "_ensure_worker", skip_worker)
    summary = await manager.create_temporal_backfill_task(
        {"alias": "plugin_data", "relative_path": "ignored", "dry_run": True}
    )

    task = manager._tasks[summary["task_id"]]
    assert task.files[0].source_path == str(data_dir.resolve())
    assert "alias" not in task.params
    assert "relative_path" not in task.params


def test_import_params_include_configurable_chunk_windows() -> None:
    manager, _ = _build_manager()

    params = manager._normalize_common_import_params({}, default_dedupe="content_hash")

    assert params["narrative_window_size"] == 1600
    assert params["narrative_overlap"] == 400
    assert params["factual_target_size"] == 1200

    customized = manager._normalize_common_import_params(
        {
            "narrative_window_size": 2400,
            "narrative_overlap": 600,
            "factual_target_size": 1400,
        },
        default_dedupe="content_hash",
    )

    assert customized["narrative_window_size"] == 2400
    assert customized["narrative_overlap"] == 600
    assert customized["factual_target_size"] == 1400

def test_import_scope_is_explicit_and_legacy_payloads_remain_compatible() -> None:
    manager, _ = _build_manager()

    explicit_global = manager._normalize_common_import_params(
        {"scope_type": "global"},
        default_dedupe="content_hash",
    )
    explicit_chat = manager._normalize_common_import_params(
        {"scope_type": "chat", "chat_id": "session-1"},
        default_dedupe="content_hash",
    )
    legacy_chat = manager._normalize_common_import_params(
        {"chat_id": "session-legacy"},
        default_dedupe="content_hash",
    )

    assert manager._chat_metadata_from_params(explicit_global) == {"scope_type": "global"}
    assert manager._chat_metadata_from_params(explicit_chat) == {
        "scope_type": "chat",
        "chat_id": "session-1",
    }
    assert legacy_chat["scope_type"] == "chat"

    with pytest.raises(ValueError, match="不能同时提供 chat_id"):
        manager._normalize_common_import_params(
            {"scope_type": "global", "chat_id": "session-1"},
            default_dedupe="content_hash",
        )

def test_import_strategy_uses_configurable_chunk_windows() -> None:
    manager, _ = _build_manager()

    narrative = manager._instantiate_strategy(
        "demo.txt",
        strategy=ImportStrategy.NARRATIVE,
        import_params={"narrative_window_size": 2400, "narrative_overlap": 600},
    )
    factual = manager._instantiate_strategy(
        "demo.txt",
        strategy=ImportStrategy.FACTUAL,
        import_params={"factual_target_size": 1400},
    )

    assert isinstance(narrative, NarrativeStrategy)
    assert narrative.window_size == 2400
    assert narrative.overlap == 600
    assert isinstance(factual, FactualStrategy)
    assert factual.target_size == 1400


def test_narrative_split_progresses_with_high_overlap_and_newline_backoff() -> None:
    manager, _ = _build_manager()
    narrative = manager._instantiate_strategy(
        "demo.txt",
        strategy=ImportStrategy.NARRATIVE,
        import_params={"narrative_window_size": 200, "narrative_overlap": 199},
    )
    assert isinstance(narrative, NarrativeStrategy)

    text = "第一段内容" * 30 + "\n" + "第二段内容" * 30 + "\n" + "第三段内容" * 30

    chunks = narrative.split(text)
    offsets = [chunk.source.offset_start for chunk in chunks]

    assert chunks
    assert len(chunks) < len(text)
    assert offsets == sorted(offsets)
    assert len(set(offsets)) == len(offsets)


def test_chat_log_split_keeps_message_boundaries_and_multiline_content() -> None:
    manager, _ = _build_manager()
    strategy = manager._determine_strategy(
        "chat.txt",
        "",
        "narrative",
        chat_log=True,
        import_params={
            "chat_log": True,
            "narrative_window_size": 200,
            "narrative_overlap": 50,
        },
    )
    assert isinstance(strategy, ChatLogStrategy)

    messages = [
        f"[2026-08-21 10:{index:02d}] 用户{index}：第{index}条消息" + "内容" * 25
        for index in range(6)
    ]
    messages[2] += "\n这是同一条消息的第二行"
    chunks = strategy.split("\n".join(messages))

    assert len(chunks) > 1
    assert all(chunk.chunk.text.startswith("[2026-08-21") for chunk in chunks)
    assert all("这是同一条消息的第二行" not in chunk.chunk.text or "用户2" in chunk.chunk.text for chunk in chunks)
    assert [chunk.source.offset_start for chunk in chunks] == sorted(
        chunk.source.offset_start for chunk in chunks
    )
    assert strategy.split_warning == ""


def test_chat_log_split_warns_when_message_headers_are_not_recognized() -> None:
    strategy = ChatLogStrategy("chat.txt", window_size=200, overlap=50)

    chunks = strategy.split("用户甲说了一段没有时间消息头的聊天内容。" * 30)

    assert chunks
    assert "未识别" in strategy.split_warning


@pytest.mark.asyncio
async def test_json_paragraph_person_ids_are_stored_and_refresh_profiles() -> None:
    manager, metadata_store = _build_manager()
    task = _build_progress_task("task-person-ids", total_chunks=0)
    task.files[0].input_mode = "json"
    manager._tasks[task.task_id] = task
    units, warnings = manager._build_json_units(
        {
            "paragraphs": [
                {
                    "content": "用户甲喜欢观星",
                    "person_ids": ["person-a", "person-a", "person-b"],
                }
            ]
        },
        task.files[0].file_id,
        task.files[0].name,
        "script_json",
    )
    await manager._register_json_units(task.task_id, task.files[0].file_id, units)

    await manager._process_json_unit(
        task.task_id,
        task.files[0],
        units[0],
        asyncio.Semaphore(1),
        paragraph_metadata={"scope_type": "global"},
    )

    assert warnings == []
    assert units[0]["person_ids"] == ["person-a", "person-b"]
    assert metadata_store.paragraphs[0]["metadata"] == {
        "scope_type": "global",
        "person_ids": ["person-a", "person-b"],
    }
    assert manager.plugin.profile_refreshes == [
        (["person-a", "person-b"], "web_import_json")
    ]


@pytest.mark.asyncio
async def test_json_paragraph_profile_refresh_failure_is_reported_without_failing_write() -> None:
    manager, metadata_store = _build_manager()
    task = _build_progress_task("task-profile-refresh-failure", total_chunks=0)
    task.files[0].input_mode = "json"
    manager._tasks[task.task_id] = task
    units, warnings = manager._build_json_units(
        {
            "paragraphs": [
                {
                    "content": "用户甲喜欢观星",
                    "person_ids": ["person-a"],
                }
            ]
        },
        task.files[0].file_id,
        task.files[0].name,
        "script_json",
    )
    await manager._register_json_units(task.task_id, task.files[0].file_id, units)

    def fail_profile_refresh(person_ids: list[str], *, reason: str) -> None:
        del person_ids, reason
        raise RuntimeError("queue unavailable")

    manager.plugin.record_person_evidence_written = fail_profile_refresh

    await manager._process_json_unit(
        task.task_id,
        task.files[0],
        units[0],
        asyncio.Semaphore(1),
        paragraph_metadata={"scope_type": "global"},
    )

    assert warnings == []
    assert len(metadata_store.paragraphs) == 1
    assert task.files[0].chunks[0].status == "completed"
    assert task.files[0].warning_count == 1
    assert "人物画像刷新入队失败" in task.files[0].warnings[0]


def test_json_paragraph_rejects_non_array_person_ids() -> None:
    manager, _ = _build_manager()

    units, warnings = manager._build_json_units(
        {"paragraphs": [{"content": "用户甲喜欢观星", "person_ids": "person-a"}]},
        "file-1",
        "demo.json",
        "script_json",
    )

    assert units == []
    assert any("paragraph_person_ids_invalid" in warning for warning in warnings)


def test_json_paragraph_rejects_non_string_person_id_items() -> None:
    manager, _ = _build_manager()

    units, warnings = manager._build_json_units(
        {"paragraphs": [{"content": "用户甲喜欢观星", "person_ids": ["person-a", 42]}]},
        "file-1",
        "demo.json",
        "script_json",
    )

    assert units == []
    assert any("paragraph_person_ids_invalid" in warning for warning in warnings)


def test_manifest_hit_requires_existing_live_source() -> None:
    manager, metadata_store = _build_manager()
    manager._manifest_path = _test_manifest_path("manifest_hit.json")
    manager._manifest_cache = None
    file_record = ImportFileRecord(file_id="file-1", name="demo.txt", source_kind="paste", input_mode="text")
    content_hash = "abc123"
    manager._save_manifest(
        {
            "hash:abc123": {
                "hash": content_hash,
                "imported": True,
                "name": "demo.txt",
                "source_kind": "paste",
            }
        }
    )

    assert manager._is_manifest_hit(file_record, content_hash, "content_hash") is False
    assert manager._load_manifest() == {}

    metadata_store.paragraphs.append({"source": "web_import:demo.txt", "is_deleted": 0})
    manager._save_manifest(
        {
            "hash:abc123": {
                "hash": content_hash,
                "imported": True,
                "name": "demo.txt",
                "source_kind": "paste",
            }
        }
    )

    assert manager._is_manifest_hit(file_record, content_hash, "content_hash") is True


@pytest.mark.asyncio
async def test_invalidate_manifest_for_sources_matches_recorded_imported_sources() -> None:
    manager, _ = _build_manager()
    manager._manifest_path = _test_manifest_path("invalidate_sources.json")
    manager._manifest_cache = None
    manager._save_manifest(
        {
            "hash:abc123": {
                "hash": "abc123",
                "imported": True,
                "name": "custom.json",
                "source_kind": "upload",
                "sources": ["custom:knowledge"],
            },
            "hash:def456": {
                "hash": "def456",
                "imported": True,
                "name": "other.txt",
                "source_kind": "paste",
            },
        }
    )

    result = await manager.invalidate_manifest_for_sources(["custom:knowledge"])

    assert result["removed_count"] == 1
    assert result["removed_keys"] == ["hash:abc123"]
    assert "hash:def456" in manager._load_manifest()


@pytest.mark.asyncio
async def test_persist_processed_chunk_rejects_non_object_before_paragraph_write() -> None:
    manager, metadata_store = _build_manager()
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")

    with pytest.raises(ValueError, match="分块抽取结果 必须返回 JSON 对象"):
        await manager._persist_processed_chunk(cast(ImportFileRecord, file_record), _build_chunk(["bad"]))

    assert metadata_store.paragraphs == []


@pytest.mark.asyncio
async def test_chunk_terminal_progress_uses_successful_chunks_only() -> None:
    manager, _ = _build_manager()

    task = _build_progress_task("task-fail-then-complete")
    manager._tasks[task.task_id] = task

    await manager._set_chunk_failed(task.task_id, "file-1", "chunk-0", "boom")
    await manager._set_chunk_completed(task.task_id, "file-1", "chunk-1")

    file_record = task.files[0]
    assert file_record.done_chunks == 1
    assert file_record.failed_chunks == 1
    assert file_record.progress == pytest.approx(0.5)
    assert task.progress == pytest.approx(0.5)

    reverse_task = _build_progress_task("task-complete-then-fail")
    manager._tasks[reverse_task.task_id] = reverse_task

    await manager._set_chunk_completed(reverse_task.task_id, "file-1", "chunk-0")
    await manager._set_chunk_failed(reverse_task.task_id, "file-1", "chunk-1", "boom")

    reverse_file = reverse_task.files[0]
    assert reverse_file.done_chunks == 1
    assert reverse_file.failed_chunks == 1
    assert reverse_file.progress == pytest.approx(0.5)
    assert reverse_task.progress == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_cancelled_chunks_do_not_increase_file_progress() -> None:
    manager, _ = _build_manager()
    task = _build_progress_task("task-cancelled-progress", total_chunks=3)
    manager._tasks[task.task_id] = task

    await manager._set_chunk_completed(task.task_id, "file-1", "chunk-0")
    await manager._set_chunk_cancelled(task.task_id, "file-1", "chunk-1", "任务已取消")

    file_record = task.files[0]
    assert file_record.done_chunks == 1
    assert file_record.cancelled_chunks == 1
    assert file_record.progress == pytest.approx(1 / 3)
    assert task.progress == pytest.approx(1 / 3)


@pytest.mark.asyncio
async def test_persist_processed_chunk_skips_invalid_nested_items() -> None:
    manager, metadata_store = _build_manager()
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")

    await manager._persist_processed_chunk(
        cast(ImportFileRecord, file_record),
        _build_chunk(
            {
                "triples": [{"subject": "Alice", "predicate": "持有", "object": "地图"}, ["bad"]],
                "relations": [{"subject": "Alice", "predicate": "", "object": "地图"}],
                "entities": ["Alice", {"name": "地图"}, ["bad"]],
            }
        ),
    )

    assert len(metadata_store.paragraphs) == 1
    assert set(metadata_store.entities) >= {"Alice", "地图"}
    assert metadata_store.relations == [("Alice", "持有", "地图")]


@pytest.mark.asyncio
async def test_persist_processed_chunk_accepts_hash_shaped_business_names() -> None:
    manager, metadata_store = _build_manager()
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")
    subject = "a" * 64
    obj = "b" * 32

    await manager._persist_processed_chunk(
        cast(ImportFileRecord, file_record),
        _build_chunk(
            {
                "entities": [subject],
                "relations": [
                    {"subject": subject, "predicate": "映射到", "object": obj},
                ],
            }
        ),
    )

    assert len(metadata_store.paragraphs) == 1
    assert set(metadata_store.entities) >= {subject, obj}
    assert metadata_store.relations == [(subject, "映射到", obj)]


@pytest.mark.asyncio
async def test_persist_processed_chunk_writes_chat_id_metadata() -> None:
    manager, metadata_store = _build_manager()
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")

    await manager._persist_processed_chunk(
        cast(ImportFileRecord, file_record),
        _build_chunk({"entities": ["Alice"]}),
        metadata={"chat_id": "session-1"},
    )

    assert metadata_store.paragraphs[0]["metadata"] == {"chat_id": "session-1"}
    assert metadata_store.paragraphs[0]["source"] == "web_import:demo.txt"


@pytest.mark.asyncio
async def test_persist_processed_chunk_keeps_events_in_metadata_instead_of_entities() -> None:
    manager, metadata_store = _build_manager()
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="chat.txt")

    await manager._persist_processed_chunk(
        cast(ImportFileRecord, file_record),
        _build_chunk(
            {
                "events": ["用户甲发送了一张图片"],
                "entities": ["用户甲"],
                "relations": [{"subject": "用户甲", "predicate": "认识", "object": "用户乙"}],
            }
        ),
        metadata={"chat_id": "session-1"},
    )

    assert metadata_store.paragraphs[0]["metadata"] == {
        "chat_id": "session-1",
        "extracted_events": ["用户甲发送了一张图片"],
    }
    assert set(metadata_store.entities) == {"用户甲", "用户乙"}
    assert "用户甲发送了一张图片" not in metadata_store.entities


@pytest.mark.asyncio
async def test_persist_processed_chunk_does_not_hold_storage_lock_during_embedding() -> None:
    embedding_manager = _DummyEmbeddingManager(delay=0.05)
    manager, metadata_store = _build_manager(embedding_manager=embedding_manager)
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")

    await asyncio.gather(
        manager._persist_processed_chunk(
            cast(ImportFileRecord, file_record),
            ProcessedChunk(
                type=KnowledgeType.FACTUAL,
                source=SourceInfo(file="demo.txt", offset_start=0, offset_end=4),
                chunk=ChunkContext(chunk_id="chunk-1", index=0, text="第一段事实"),
                data={},
            ),
        ),
        manager._persist_processed_chunk(
            cast(ImportFileRecord, file_record),
            ProcessedChunk(
                type=KnowledgeType.FACTUAL,
                source=SourceInfo(file="demo.txt", offset_start=5, offset_end=9),
                chunk=ChunkContext(chunk_id="chunk-2", index=1, text="第二段事实"),
                data={},
            ),
        ),
    )

    assert len(metadata_store.paragraphs) == 2
    assert embedding_manager.max_inflight == 2


@pytest.mark.asyncio
async def test_paragraph_vector_write_is_idempotent_after_concurrent_encode() -> None:
    embedding_manager = _DummyEmbeddingManager(delay=0.01)
    manager, _ = _build_manager(embedding_manager=embedding_manager)

    results = await asyncio.gather(
        manager._write_paragraph_vector_or_enqueue(
            paragraph_hash="paragraph-same",
            content="同一段落内容",
            context="pytest",
        ),
        manager._write_paragraph_vector_or_enqueue(
            paragraph_hash="paragraph-same",
            content="同一段落内容",
            context="pytest",
        ),
    )

    assert manager.plugin.vector_store.ids == ["paragraph-same"]
    assert manager.plugin.vector_store.add_count == 1
    assert {result["detail"] for result in results} <= {
        "",
        "vector_already_exists_after_encode",
        "vector_already_exists",
    }


@pytest.mark.asyncio
async def test_dual_pool_paragraph_vector_write_uses_paragraph_store() -> None:
    manager, _ = _build_manager(vector_pool_mode="dual")

    result = await manager._write_paragraph_vector_or_enqueue(
        paragraph_hash="paragraph-dual",
        content="双池段落内容",
        context="pytest",
    )

    assert result["vector_written"] is True
    assert manager.plugin.paragraph_vector_store.ids == ["paragraph-dual"]
    assert manager.plugin.vector_store.ids == []
    assert manager.plugin.graph_vector_store.ids == []


@pytest.mark.asyncio
async def test_relation_vector_failure_keeps_metadata_and_marks_failed() -> None:
    manager, metadata_store = _build_manager(
        embedding_manager=_DummyEmbeddingManager(fail_for="关系是持有"),
        relation_vectorization_enabled=True,
    )

    relation_hash = await manager._add_relation("Alice", "持有", "地图", source_paragraph="paragraph-1")

    assert relation_hash == "relation-1"
    assert metadata_store.relations == [("Alice", "持有", "地图")]
    assert ("relation-1", "pending", None, False) in metadata_store.relation_vector_states
    assert metadata_store.relation_vector_states[-1] == ("relation-1", "failed", "embedding failed", True)


@pytest.mark.asyncio
async def test_relation_vector_value_error_marks_failed_when_vector_missing() -> None:
    manager, metadata_store = _build_manager(
        embedding_manager=_DummyEmbeddingManager(dimension=5),
        relation_vectorization_enabled=True,
    )

    relation_hash = await manager._add_relation("Alice", "持有", "地图", source_paragraph="paragraph-1")

    assert relation_hash == "relation-1"
    assert "relation-1" not in manager.plugin.vector_store
    assert metadata_store.relation_vector_states[-1][0] == "relation-1"
    assert metadata_store.relation_vector_states[-1][1] == "failed"
    assert metadata_store.relation_vector_states[-1][3] is True
    assert "Dimension mismatch" in str(metadata_store.relation_vector_states[-1][2])


@pytest.mark.asyncio
async def test_dual_pool_import_writes_graph_vectors_to_graph_store() -> None:
    manager, metadata_store = _build_manager(
        relation_vectorization_enabled=True,
        vector_pool_mode="dual",
    )
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")

    await manager._persist_processed_chunk(
        cast(ImportFileRecord, file_record),
        ProcessedChunk(
            type=KnowledgeType.FACTUAL,
            source=SourceInfo(file="demo.txt", offset_start=0, offset_end=4),
            chunk=ChunkContext(chunk_id="chunk-1", index=0, text="Alice 持有地图"),
            data={
                "triples": [{"subject": "Alice", "predicate": "持有", "object": "地图"}],
                "entities": ["线索"],
            },
        ),
    )

    assert metadata_store.paragraphs[0]["content"] == "Alice 持有地图"
    assert manager.plugin.vector_store.ids == []
    assert manager.plugin.paragraph_vector_store.ids == ["paragraph-1"]
    assert set(manager.plugin.graph_vector_store.ids) == {
        "entity:entity-Alice",
        "entity:entity-地图",
        "entity:entity-线索",
        "relation:relation-1",
    }
    assert metadata_store.relation_vector_states[-1] == ("relation-1", "ready", None, False)


@pytest.mark.asyncio
async def test_dual_pool_import_batches_entity_and_relation_embeddings() -> None:
    embedding_manager = _DummyEmbeddingManager()
    manager, metadata_store = _build_manager(
        embedding_manager=embedding_manager,
        relation_vectorization_enabled=True,
        vector_pool_mode="dual",
    )
    manager.plugin.relation_write_service = RelationWriteService(
        metadata_store=metadata_store,
        graph_store=manager.plugin.graph_store,
        vector_store=manager.plugin.vector_store,
        embedding_manager=embedding_manager,
        graph_vector_store=manager.plugin.graph_vector_store,
        use_typed_relation_ids=True,
    )
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="demo.txt")

    await manager._persist_processed_chunk(
        cast(ImportFileRecord, file_record),
        ProcessedChunk(
            type=KnowledgeType.FACTUAL,
            source=SourceInfo(file="demo.txt", offset_start=0, offset_end=8),
            chunk=ChunkContext(chunk_id="chunk-1", index=0, text="Alice持有地图，Bob居住于广州"),
            data={
                "triples": [
                    {"subject": "Alice", "predicate": "持有", "object": "地图"},
                    {"subject": "Bob", "predicate": "居住于", "object": "广州"},
                ],
                "entities": ["线索"],
            },
        ),
    )

    assert [len(batch) for batch in embedding_manager.batch_calls] == [5, 2]
    assert set(manager.plugin.graph_vector_store.ids) == {
        "entity:entity-Alice",
        "entity:entity-地图",
        "entity:entity-Bob",
        "entity:entity-广州",
        "entity:entity-线索",
        "relation:relation-1",
        "relation:relation-2",
    }
    assert metadata_store.relation_vector_states[-2:] == [
        ("relation-1", "ready", None, False),
        ("relation-2", "ready", None, False),
    ]


@pytest.mark.asyncio
async def test_relation_batch_failure_is_limited_to_failed_write_batch() -> None:
    embedding_manager = _DummyEmbeddingManager(
        fail_for="Bob和广州的关系是居住于",
        batch_size=1,
        max_concurrent=1,
    )
    manager, metadata_store = _build_manager(
        embedding_manager=embedding_manager,
        relation_vectorization_enabled=True,
        vector_pool_mode="dual",
    )
    service = RelationWriteService(
        metadata_store=metadata_store,
        graph_store=manager.plugin.graph_store,
        vector_store=manager.plugin.vector_store,
        embedding_manager=embedding_manager,
        graph_vector_store=manager.plugin.graph_vector_store,
        use_typed_relation_ids=True,
    )

    results = await service.upsert_relations_with_vectors(
        [
            ("Alice", "持有", "地图"),
            ("Bob", "居住于", "广州"),
            ("Carol", "维护", "项目"),
        ],
        source_paragraph="paragraph-1",
    )

    assert [result.vector_state for result in results] == ["ready", "failed", "ready"]
    assert set(manager.plugin.graph_vector_store.ids) == {
        "relation:relation-1",
        "relation:relation-3",
    }
    assert metadata_store.relation_vector_states[-3:] == [
        ("relation-1", "ready", None, False),
        ("relation-2", "failed", "embedding failed", True),
        ("relation-3", "ready", None, False),
    ]


@pytest.mark.asyncio
async def test_high_concurrency_persist_processed_chunks_keep_all_writes_consistent() -> None:
    chunk_count = 60
    relations_per_chunk = 2
    entities_per_chunk = 5
    embedding_manager = _DummyEmbeddingManager(delay=0.001)
    manager, metadata_store = _build_manager(
        embedding_manager=embedding_manager,
        relation_vectorization_enabled=True,
    )
    file_record = SimpleNamespace(source_path="", source_kind="paste", name="stress.txt")

    async def persist(index: int) -> None:
        await manager._persist_processed_chunk(
            cast(ImportFileRecord, file_record),
            ProcessedChunk(
                type=KnowledgeType.FACTUAL,
                source=SourceInfo(file="stress.txt", offset_start=index * 10, offset_end=index * 10 + 9),
                chunk=ChunkContext(chunk_id=f"chunk-{index}", index=index, text=f"第 {index} 段高并发事实"),
                data={
                    "triples": [
                        {"subject": f"subject-{index}-a", "predicate": "关联", "object": f"object-{index}-a"},
                    ],
                    "relations": [
                        {"subject": f"subject-{index}-b", "predicate": "包含", "object": f"object-{index}-b"},
                    ],
                    "entities": [f"marker-{index}"],
                },
            ),
        )

    await asyncio.wait_for(
        asyncio.gather(*(persist(index) for index in range(chunk_count))),
        timeout=15,
    )

    vector_ids = set(manager.plugin.vector_store.ids)
    ready_states = [state for _, state, _, _ in metadata_store.relation_vector_states if state == "ready"]
    failed_states = [state for _, state, _, _ in metadata_store.relation_vector_states if state == "failed"]

    assert len(metadata_store.paragraphs) == chunk_count
    assert len(metadata_store.relations) == chunk_count * relations_per_chunk
    assert len(manager.plugin.graph_store.edges) == chunk_count * relations_per_chunk
    assert len({paragraph["source"] for paragraph in metadata_store.paragraphs}) == 1
    assert len(vector_ids) == chunk_count * (1 + entities_per_chunk + relations_per_chunk)
    assert len(ready_states) == chunk_count * relations_per_chunk
    assert failed_states == []
    assert metadata_store.paragraph_backfills == []
    assert embedding_manager.max_inflight > 1


@pytest.mark.asyncio
async def test_cancel_queued_task_records_user_origin_and_writes_report() -> None:
    manager, _ = _build_manager()
    manager._reports_root = _test_directory("cancel_user_reports")
    task = _build_progress_task("task-user-cancel")
    manager._tasks[task.task_id] = task
    manager._queue.append(task.task_id)

    summary = await manager.cancel_task(task.task_id)
    await manager._run_task(task.task_id)

    assert summary is not None
    assert summary["status"] == "cancelled"
    assert summary["cancel_origin"] == "user_request"
    assert summary["cancel_requested_at"] is not None
    report = json.loads((manager._reports_root / f"{task.task_id}_summary.json").read_text(encoding="utf-8"))
    assert report["status"] == "cancelled"
    assert report["cancel_origin"] == "user_request"


@pytest.mark.asyncio
async def test_worker_parent_cancellation_is_reported_and_propagated(monkeypatch) -> None:
    manager, _ = _build_manager()
    manager._reports_root = _test_directory("cancel_parent_reports")
    manager._temp_root = _test_directory("cancel_parent_temp")
    task = _build_progress_task("task-parent-cancel")
    manager._tasks[task.task_id] = task
    manager._queue.append(task.task_id)
    started = asyncio.Event()

    async def blocked_run(task_id: str) -> None:
        manager._tasks[task_id].status = "running"
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(manager, "_run_task", blocked_run)
    worker = asyncio.create_task(manager._worker_loop())
    await started.wait()
    worker.cancel()

    with pytest.raises(asyncio.CancelledError):
        await worker

    assert task.status == "cancelled"
    assert task.cancel_origin == "parent_cancel"
    report = json.loads((manager._reports_root / f"{task.task_id}_summary.json").read_text(encoding="utf-8"))
    assert report["cancel_origin"] == "parent_cancel"


@pytest.mark.asyncio
async def test_cancel_running_task_interrupts_active_run_and_keeps_worker_alive(monkeypatch) -> None:
    manager, _ = _build_manager()
    manager._reports_root = _test_directory("cancel_running_reports")
    manager._temp_root = _test_directory("cancel_running_temp")
    first_task = _build_progress_task("task-running-cancel")
    second_task = _build_progress_task("task-after-cancel")
    manager._tasks[first_task.task_id] = first_task
    manager._tasks[second_task.task_id] = second_task
    manager._queue.extend([first_task.task_id, second_task.task_id])
    first_started = asyncio.Event()
    second_completed = asyncio.Event()

    async def controlled_run(task_id: str) -> None:
        manager._tasks[task_id].status = "running"
        if task_id == first_task.task_id:
            first_started.set()
            await asyncio.Future()
        manager._tasks[task_id].status = "completed"
        second_completed.set()

    monkeypatch.setattr(manager, "_run_task", controlled_run)
    worker = asyncio.create_task(manager._worker_loop())
    manager._worker_task = worker
    await first_started.wait()

    summary = await manager.cancel_task(first_task.task_id)
    await asyncio.wait_for(second_completed.wait(), timeout=1)

    assert summary is not None
    assert summary["status"] == "cancel_requested"
    assert first_task.status == "cancelled"
    assert first_task.cancel_origin == "user_request"
    assert second_task.status == "completed"
    assert not worker.done()

    await manager.shutdown()


@pytest.mark.asyncio
async def test_import_process_is_terminated_when_active_run_is_cancelled(monkeypatch) -> None:
    manager, _ = _build_manager()
    process_started = asyncio.Event()
    process_terminated = asyncio.Event()

    class BlockingProcess:
        returncode: int | None = None

        async def wait(self) -> int:
            process_started.set()
            await asyncio.Future()
            return 0

    process = BlockingProcess()

    async def not_cancel_requested(task_id: str) -> bool:
        assert task_id == "task-process-cancel"
        return False

    async def terminate_process(target) -> None:
        assert target is process
        process.returncode = -15
        process_terminated.set()

    monkeypatch.setattr(manager, "_is_cancel_requested", not_cancel_requested)
    monkeypatch.setattr(manager, "_terminate_process", terminate_process)

    run_task = asyncio.create_task(
        manager._wait_for_import_process(
            cast(asyncio.subprocess.Process, process),
            task_id="task-process-cancel",
        )
    )
    await process_started.wait()
    run_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await run_task

    assert process_terminated.is_set()


@pytest.mark.asyncio
async def test_shutdown_records_runtime_cancellation(monkeypatch) -> None:
    manager, _ = _build_manager()
    manager._reports_root = _test_directory("cancel_runtime_reports")
    manager._temp_root = _test_directory("cancel_runtime_temp")
    task = _build_progress_task("task-runtime-cancel")
    manager._tasks[task.task_id] = task
    manager._queue.append(task.task_id)
    started = asyncio.Event()

    async def blocked_run(task_id: str) -> None:
        manager._tasks[task_id].status = "running"
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(manager, "_run_task", blocked_run)
    worker = asyncio.create_task(manager._worker_loop())
    manager._worker_task = worker
    await started.wait()

    await manager.shutdown()

    assert task.status == "cancelled"
    assert task.cancel_origin == "runtime_shutdown"
    report = json.loads((manager._reports_root / f"{task.task_id}_summary.json").read_text(encoding="utf-8"))
    assert report["cancel_origin"] == "runtime_shutdown"


@pytest.mark.asyncio
async def test_run_task_assigns_unhandled_file_error_to_file(monkeypatch) -> None:
    manager, _ = _build_manager()
    manager._reports_root = _test_directory("file_error_reports")
    task = _build_progress_task("task-file-error")
    task.params.update({"file_concurrency": 1, "chunk_concurrency": 1})
    manager._tasks[task.task_id] = task

    async def failed_file(*args, **kwargs) -> None:
        del args, kwargs
        raise RuntimeError("unexpected file failure")

    monkeypatch.setattr(manager, "_process_file", failed_file)
    await manager._run_task(task.task_id)

    assert task.files[0].status == "failed"
    assert task.status == "completed_with_errors"
    assert "unexpected file failure" in task.files[0].error


@pytest.mark.asyncio
async def test_late_user_cancellation_keeps_completed_result() -> None:
    manager, _ = _build_manager()
    task = _build_progress_task("task-late-cancel")
    task.status = "completed"
    manager._tasks[task.task_id] = task

    summary = await manager.cancel_task(task.task_id)

    assert summary is not None
    assert summary["status"] == "completed"
    assert summary["cancel_origin"] == ""
    assert summary["cancel_requested_at"] is None


def test_metadata_only_import_ready_check_does_not_require_vector_stores() -> None:
    manager, _ = _build_manager()
    manager.plugin.vector_store = None
    manager.plugin.paragraph_vector_store = None
    manager.plugin.graph_vector_store = None

    manager._ensure_ready()

    manager.plugin.get_config = lambda key, default=None: (
        False if key == "embedding.fallback.allow_metadata_only_write" else default
    )
    with pytest.raises(ValueError, match="paragraph_vector_store, graph_vector_store"):
        manager._ensure_ready()
