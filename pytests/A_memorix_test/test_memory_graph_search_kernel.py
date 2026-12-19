from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from src.A_memorix.core.retrieval import RetrievalResult, RetrievalScope
from src.A_memorix.core.runtime.sdk_memory_kernel import KernelSearchRequest
from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.storage import MetadataStore


class _DummyMetadataStore:
    def __init__(self, *, entities: list[dict[str, Any]], relations: list[dict[str, Any]]) -> None:
        self._entities = entities
        self._relations = relations

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        sql_token = " ".join(str(sql or "").lower().split())
        keyword = str(params[0] or "").strip("%").lower() if params else ""
        if "from entities" in sql_token:
            rows = [dict(item) for item in self._entities if not bool(item.get("is_deleted", 0))]
            if not keyword:
                return rows
            return [
                row
                for row in rows
                if keyword in str(row.get("name", "") or "").lower()
                or keyword in str(row.get("hash", "") or "").lower()
            ]
        if "from relations" in sql_token:
            rows = [dict(item) for item in self._relations if not bool(item.get("is_inactive", 0))]
            if not keyword:
                return rows
            return [
                row
                for row in rows
                if keyword in str(row.get("subject", "") or "").lower()
                or keyword in str(row.get("object", "") or "").lower()
                or keyword in str(row.get("predicate", "") or "").lower()
                or keyword in str(row.get("hash", "") or "").lower()
            ]
        raise AssertionError(f"unexpected query: {sql_token}")


class _ScopedSearchMetadataStore:
    @staticmethod
    def fact_relation_has_support(relation_hash, paragraph):
        return True

    @staticmethod
    def project_fact_paragraph(paragraph: dict[str, Any], person_id: str = "") -> dict[str, Any]:
        return paragraph

    def __init__(self) -> None:
        self.paragraphs = {
            "para-current": {
                "hash": "para-current",
                "content": "当前群聊提到绿色围巾。",
                "source": "chat_summary:session-current",
                "metadata": {"chat_id": "session-current", "source_type": "chat_summary"},
            },
            "para-other": {
                "hash": "para-other",
                "content": "其他群聊提到秘密计划。",
                "source": "chat_summary:session-other",
                "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
            },
            "para-current-relation": {
                "hash": "para-current-relation",
                "content": "当前群聊支撑的关系。",
                "source": "chat_summary:session-current",
                "metadata": {"chat_id": "session-current", "source_type": "chat_summary"},
            },
            "para-other-relation": {
                "hash": "para-other-relation",
                "content": "其他群聊支撑的关系。",
                "source": "chat_summary:session-other",
                "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
            },
        }
        self.relation_paragraphs = {
            "rel-current": [self.paragraphs["para-current-relation"]],
            "rel-other": [self.paragraphs["para-other-relation"]],
        }

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        del params
        sql_token = " ".join(str(sql or "").lower().split())
        if "from paragraphs" in sql_token:
            return [dict(paragraph) for paragraph in self.paragraphs.values()]
        if "join relations r" in sql_token:
            return [
                {
                    "hash": relation_hash,
                    "source_paragraph": "",
                    "paragraph_hash": paragraph["hash"],
                }
                for relation_hash, paragraphs in self.relation_paragraphs.items()
                for paragraph in paragraphs
            ]
        if "join paragraph_entities pe" in sql_token or "from episode_paragraphs" in sql_token:
            return []
        raise AssertionError(f"unexpected query: {sql_token}")

    def get_paragraphs_by_hashes(self, paragraph_hashes: list[str]) -> dict[str, dict[str, Any]]:
        return {
            paragraph_hash: self.paragraphs[paragraph_hash]
            for paragraph_hash in paragraph_hashes
            if paragraph_hash in self.paragraphs
        }

    def get_paragraphs_by_relation_hashes(self, relation_hashes: list[str]) -> dict[str, list[dict[str, Any]]]:
        return {
            relation_hash: list(self.relation_paragraphs.get(relation_hash, []))
            for relation_hash in relation_hashes
        }

    def get_relation_status_batch(self, hashes: list[str]) -> dict[str, dict[str, Any]]:
        return {str(hash_value): {"is_inactive": False} for hash_value in hashes}

    def apply_relation_lifecycle_event(self, hashes: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        del hashes, kwargs
        return []

    def get_paragraph_relations(self, paragraph_hash: str) -> list[dict[str, Any]]:
        del paragraph_hash
        return []

    def get_paragraph_stale_relation_marks_batch(self, paragraph_hashes: list[str]) -> dict[str, list[dict[str, Any]]]:
        return {str(paragraph_hash): [] for paragraph_hash in paragraph_hashes}

    def list_fuzzy_modify_plans(self, **kwargs: Any) -> list[dict[str, Any]]:
        del kwargs
        return []


class _RetrievalTypeFilterMetadataStore(_ScopedSearchMetadataStore):
    def __init__(self) -> None:
        super().__init__()
        self.paragraphs.update(
            {
                "para-stream-other": {
                    "hash": "para-stream-other",
                    "content": "其他聊天流普通记忆。",
                    "source": "maibot.chat_history:session-other",
                    "metadata": {"chat_id": "session-other", "source_type": "chat_history"},
                },
                "para-stream-current": {
                    "hash": "para-stream-current",
                    "content": "当前聊天流普通记忆。",
                    "source": "maibot.chat_history:session-current",
                    "metadata": {"chat_id": "session-current", "source_type": "chat_history"},
                },
                "para-summary-current": {
                    "hash": "para-summary-current",
                    "content": "当前群聊摘要。",
                    "source": "chat_summary:session-current",
                    "metadata": {"chat_id": "session-current", "source_type": "chat_summary"},
                },
                "para-summary-other": {
                    "hash": "para-summary-other",
                    "content": "其他群聊摘要。",
                    "source": "chat_summary:session-other",
                    "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
                },
                "para-person-fact": {
                    "hash": "para-person-fact",
                    "content": "人物事实不属于聊天流过滤范围。",
                    "source": "person_fact",
                    "metadata": {"source_type": "person_fact"},
                },
            }
        )
        self.relation_paragraphs.update(
            {
                "rel-stream-current": [self.paragraphs["para-stream-current"]],
                "rel-stream-other": [self.paragraphs["para-stream-other"]],
                "rel-summary-other": [self.paragraphs["para-summary-other"]],
            }
        )


class _ScopedSearchRetriever:
    config = type("RetrieverConfig", (), {"enable_ppr": False})()

    def __init__(self) -> None:
        self.top_k_values: list[int] = []

    async def retrieve(
        self,
        *,
        query: str,
        top_k: int,
        temporal: Any,
        enable_ppr: bool,
        scope: RetrievalScope | None = None,
    ) -> list[RetrievalResult]:
        del query, enable_ppr
        self.top_k_values.append(top_k)
        results = [
            RetrievalResult(
                hash_value="para-other",
                content="其他群聊提到秘密计划。",
                score=0.99,
                result_type="paragraph",
                source="paragraph_search",
                metadata={},
            ),
            RetrievalResult(
                hash_value="rel-other",
                content="其他群聊 讨论 秘密计划",
                score=0.98,
                result_type="relation",
                source="relation_search",
                metadata={},
            ),
            RetrievalResult(
                hash_value="para-current",
                content="当前群聊提到绿色围巾。",
                score=0.97,
                result_type="paragraph",
                source="paragraph_search",
                metadata={},
            ),
            RetrievalResult(
                hash_value="rel-current",
                content="当前群聊 讨论 绿色围巾",
                score=0.96,
                result_type="relation",
                source="relation_search",
                metadata={},
            ),
        ]
        if scope is not None:
            return [
                item
                for item in results
                if (
                    item.result_type == "paragraph"
                    and item.hash_value in scope.paragraph_ids
                )
                or (
                    item.result_type == "relation"
                    and item.hash_value in scope.relation_ids
                )
            ][:top_k]
        return results


class _RetrievalTypeFilterSearchRetriever:
    config = type("RetrieverConfig", (), {"enable_ppr": False})()

    async def retrieve(
        self,
        *,
        query: str,
        top_k: int,
        temporal: Any,
        enable_ppr: bool,
        scope: RetrievalScope | None = None,
    ) -> list[RetrievalResult]:
        del query, temporal, enable_ppr
        results = [
            RetrievalResult(
                hash_value="para-stream-other",
                content="其他聊天流普通记忆。",
                score=0.99,
                result_type="paragraph",
                source="paragraph_search",
                metadata={},
            ),
            RetrievalResult(
                hash_value="para-stream-current",
                content="当前聊天流普通记忆。",
                score=0.98,
                result_type="paragraph",
                source="paragraph_search",
                metadata={},
            ),
        ]
        if scope is not None:
            results = [item for item in results if item.hash_value in scope.paragraph_ids]
        return results[:top_k]


def _build_kernel(*, entities: list[dict[str, Any]], relations: list[dict[str, Any]]) -> SDKMemoryKernel:
    kernel = SDKMemoryKernel(plugin_root=Path.cwd(), config={})

    async def _fake_initialize() -> None:
        return None

    kernel.initialize = _fake_initialize  # type: ignore[method-assign]
    kernel.metadata_store = cast(MetadataStore, _DummyMetadataStore(entities=entities, relations=relations))
    kernel.graph_store = object()  # type: ignore[assignment]
    return kernel


def _build_scoped_search_kernel(tmp_path) -> tuple[SDKMemoryKernel, _ScopedSearchRetriever]:
    kernel = SDKMemoryKernel(
        plugin_root=tmp_path,
        config={
            "retrieval": {
                "search": {
                    "smart_fallback": {"enabled": False},
                    "safe_content_dedup": {"enabled": False},
                }
            }
        },
    )
    retriever = _ScopedSearchRetriever()

    async def _fake_initialize() -> None:
        return None

    kernel.initialize = _fake_initialize  # type: ignore[method-assign]
    kernel._initialized = True
    kernel.metadata_store = _ScopedSearchMetadataStore()  # type: ignore[assignment]
    kernel.graph_store = object()  # type: ignore[assignment]
    kernel.vector_store = object()  # type: ignore[assignment]
    kernel.embedding_manager = cast(Any, object())
    kernel.retriever = retriever  # type: ignore[assignment]
    kernel.episode_retriever = object()  # type: ignore[assignment]
    kernel.aggregate_query_service = object()  # type: ignore[assignment]
    kernel.threshold_filter = None
    return kernel, retriever


def _build_retrieval_filter_kernel(config: dict[str, Any]) -> SDKMemoryKernel:
    kernel = SDKMemoryKernel(plugin_root=Path.cwd(), config=config)
    kernel.metadata_store = _RetrievalTypeFilterMetadataStore()  # type: ignore[assignment]
    return kernel


def _build_retrieval_filter_search_kernel(tmp_path, config: dict[str, Any]) -> SDKMemoryKernel:
    kernel = SDKMemoryKernel(plugin_root=tmp_path, config=config)

    async def _fake_initialize() -> None:
        return None

    kernel.initialize = _fake_initialize  # type: ignore[method-assign]
    kernel._initialized = True
    kernel.metadata_store = _RetrievalTypeFilterMetadataStore()  # type: ignore[assignment]
    kernel.graph_store = object()  # type: ignore[assignment]
    kernel.vector_store = object()  # type: ignore[assignment]
    kernel.embedding_manager = cast(Any, object())
    kernel.retriever = _RetrievalTypeFilterSearchRetriever()  # type: ignore[assignment]
    kernel.episode_retriever = object()  # type: ignore[assignment]
    kernel.aggregate_query_service = object()  # type: ignore[assignment]
    kernel.threshold_filter = None
    return kernel


@pytest.mark.asyncio
async def test_memory_graph_admin_search_orders_and_dedupes_results() -> None:
    kernel = _build_kernel(
        entities=[
            {
                "hash": "e1",
                "name": "Alice",
                "appearance_count": 5,
                "active_evidence_count": 2,
                "is_deleted": 0,
            },
            {"hash": "e1", "name": "Alice Duplicate", "appearance_count": 99, "is_deleted": 0},
            {"hash": "e2", "name": "Alice Cooper", "appearance_count": 7, "is_deleted": 0},
            {"hash": "e3", "name": "my alice note", "appearance_count": 11, "is_deleted": 0},
            {"hash": "e4", "name": "alice deleted", "appearance_count": 100, "is_deleted": 1},
        ],
        relations=[
            {"hash": "r1", "subject": "Alice", "predicate": "knows", "object": "Bob", "confidence": 0.6, "created_at": 100, "is_inactive": 0},
            {"hash": "r3", "subject": "Alice", "predicate": "supports", "object": "Carol", "confidence": 0.9, "created_at": 90, "is_inactive": 0},
            {"hash": "r1", "subject": "Alice", "predicate": "knows duplicate", "object": "Bob", "confidence": 0.99, "created_at": 200, "is_inactive": 0},
            {"hash": "r2", "subject": "Alice Cooper", "predicate": "likes", "object": "Tea", "confidence": 0.2, "created_at": 50, "is_inactive": 0},
            {"hash": "", "subject": "Carol", "predicate": "mentions alice", "object": "Topic", "confidence": 0.8, "created_at": 70, "is_inactive": 0},
            {"hash": "", "subject": "Carol", "predicate": "mentions alice", "object": "Topic", "confidence": 0.3, "created_at": 10, "is_inactive": 0},
            {"hash": "r4", "subject": "alice inactive", "predicate": "old", "object": "Data", "confidence": 1.0, "created_at": 300, "is_inactive": 1},
        ],
    )

    payload = await kernel.memory_graph_admin(action="search", query="alice", limit=20)

    assert payload["success"] is True
    assert payload["count"] == len(payload["items"])
    entity_items = [item for item in payload["items"] if item["type"] == "entity"]
    relation_items = [item for item in payload["items"] if item["type"] == "relation"]

    assert [item["entity_hash"] for item in entity_items] == ["e1", "e2", "e3"]
    assert entity_items[0]["active_evidence_count"] == 2
    assert entity_items[0]["appearance_count"] == 5
    assert [item["relation_hash"] for item in relation_items] == ["r3", "r1", "r2", ""]
    assert relation_items[0]["confidence"] == pytest.approx(0.9)
    assert relation_items[1]["confidence"] == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_memory_graph_admin_search_filters_deleted_and_inactive_records() -> None:
    kernel = _build_kernel(
        entities=[
            {"hash": "e-deleted", "name": "Ghost Alice", "appearance_count": 10, "is_deleted": 1},
        ],
        relations=[
            {
                "hash": "r-inactive",
                "subject": "Ghost Alice",
                "predicate": "linked",
                "object": "Ghost Bob",
                "confidence": 0.9,
                "created_at": 10,
                "is_inactive": 1,
            },
        ],
    )

    payload = await kernel.memory_graph_admin(action="search", query="ghost", limit=50)

    assert payload["success"] is True
    assert payload["items"] == []
    assert payload["count"] == 0


@pytest.mark.asyncio
async def test_search_memory_filters_hits_to_current_chat_scope(tmp_path) -> None:
    kernel, retriever = _build_scoped_search_kernel(tmp_path)

    payload = await kernel.search_memory(
        KernelSearchRequest(
            query="围巾",
            limit=2,
            mode="search",
            chat_id="session-current",
        )
    )

    assert payload["summary"]
    assert [item["hash"] for item in payload["hits"]] == ["para-current", "rel-current"]
    assert retriever.top_k_values == [30]


@pytest.mark.asyncio
async def test_search_memory_allows_configured_shared_chat_scope(tmp_path) -> None:
    kernel, retriever = _build_scoped_search_kernel(tmp_path)

    payload = await kernel.search_memory(
        KernelSearchRequest(
            query="围巾",
            limit=4,
            mode="search",
            chat_id="session-current",
            shared_chat_ids=("session-current", "session-other"),
        )
    )

    assert [item["hash"] for item in payload["hits"]] == [
        "para-other",
        "rel-other",
        "para-current",
        "rel-current",
    ]
    assert retriever.top_k_values == [30]


def test_retrieval_scope_keeps_explicit_and_legacy_global_data(tmp_path) -> None:
    kernel, _ = _build_scoped_search_kernel(tmp_path)
    metadata_store = kernel.metadata_store
    assert isinstance(metadata_store, _ScopedSearchMetadataStore)
    metadata_store.paragraphs.update(
        {
            "para-explicit-global": {
                "hash": "para-explicit-global",
                "content": "新版全局资料。",
                "source": "web_import:new.txt",
                "metadata": {"scope_type": "global"},
            },
            "para-legacy-global": {
                "hash": "para-legacy-global",
                "content": "旧版全局资料。",
                "source": "web_import:legacy.txt",
                "metadata": {},
            },
            "para-unknown": {
                "hash": "para-unknown",
                "content": "来源不明的旧资料。",
                "source": "manual",
                "metadata": {},
            },
        }
    )
    metadata_store.relation_paragraphs["rel-global"] = [
        metadata_store.paragraphs["para-explicit-global"]
    ]

    service = kernel._get_search_hit_service()
    scope = type(service)._resolve_retrieval_scope(service, "session-current")

    assert scope is not None
    assert scope.paragraph_ids == frozenset(
        {
            "para-current",
            "para-current-relation",
            "para-explicit-global",
            "para-legacy-global",
        }
    )
    assert scope.relation_ids == frozenset({"rel-current", "rel-global"})


def test_retrieval_scope_filters_real_store_associations_in_sql(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "memory"
    kernel = SDKMemoryKernel(
        plugin_root=tmp_path,
        config={"storage": {"data_dir": str(data_dir)}},
    )
    metadata_store = MetadataStore(data_dir=data_dir / "metadata")
    metadata_store.connect()
    try:
        current_paragraph = metadata_store.add_paragraph(
            "当前聊天范围段落",
            source="chat_summary:session-current",
            metadata={"scope_type": "chat", "chat_id": "session-current"},
        )
        other_paragraph = metadata_store.add_paragraph(
            "其他聊天范围段落",
            source="chat_summary:session-other",
            metadata={"scope_type": "chat", "chat_id": "session-other"},
        )
        global_paragraph = metadata_store.add_paragraph(
            "旧版全局导入段落",
            source="web_import:legacy.txt",
        )
        current_entity = metadata_store.add_entity("当前范围实体", source_paragraph=current_paragraph)
        other_entity = metadata_store.add_entity("其他范围实体", source_paragraph=other_paragraph)
        current_relation = metadata_store.add_relation("当前", "属于", "范围", source_paragraph=current_paragraph)
        other_relation = metadata_store.add_relation("其他", "属于", "范围", source_paragraph=other_paragraph)
        connection = metadata_store._conn
        if connection is None:
            raise AssertionError("metadata store 未连接")
        connection.execute(
            "UPDATE entities SET is_deleted = NULL WHERE hash IN (?, ?)",
            (current_entity, other_entity),
        )
        connection.execute(
            "UPDATE relations SET is_inactive = NULL WHERE hash IN (?, ?)",
            (current_relation, other_relation),
        )
        connection.commit()
        kernel.metadata_store = metadata_store
        statements: list[str] = []
        association_rows: dict[str, list[dict[str, Any]]] = {}
        original_query = metadata_store.query

        def recording_query(sql: str, params: tuple[Any, ...] | None = None) -> list[dict[str, Any]]:
            rows = original_query(sql, params)
            normalized_sql = " ".join(sql.split())
            if "JOIN relations r" in normalized_sql:
                association_rows["relations"] = rows
            elif "JOIN paragraph_entities pe" in normalized_sql:
                association_rows["entities"] = rows
            return rows

        monkeypatch.setattr(metadata_store, "query", recording_query)
        connection.set_trace_callback(statements.append)

        service = kernel._get_search_hit_service()
        scope = type(service)._resolve_retrieval_scope(service, "session-current")

        assert scope is not None
        assert scope.paragraph_ids == frozenset({current_paragraph, global_paragraph})
        assert current_entity in scope.entity_ids
        assert other_entity not in scope.entity_ids
        assert current_relation in scope.relation_ids
        assert other_relation not in scope.relation_ids
        assert {row["hash"] for row in association_rows["relations"]} == {current_relation}
        assert {row["entity_hash"] for row in association_rows["entities"]} == {current_entity}
        association_queries = [
            statement
            for statement in statements
            if any(table in statement for table in ("JOIN relations r", "JOIN paragraph_entities pe", "FROM episode_paragraphs"))
        ]
        assert len(association_queries) == 3
        assert all("json_each" in statement for statement in association_queries)
    finally:
        metadata_store.close()


@pytest.mark.asyncio
async def test_search_memory_keeps_global_results_without_chat_id(tmp_path) -> None:
    kernel, retriever = _build_scoped_search_kernel(tmp_path)

    payload = await kernel.search_memory(
        KernelSearchRequest(
            query="围巾",
            limit=2,
            mode="search",
            chat_id="",
        )
    )

    assert [item["hash"] for item in payload["hits"]] == ["para-other", "rel-other"]
    assert retriever.top_k_values == [30]


def test_retrieval_type_filter_is_disabled_by_default() -> None:
    kernel = _build_retrieval_filter_kernel(config={})
    hits = [
        {
            "type": "paragraph",
            "hash": "para-summary-other",
            "content": "其他群聊摘要。",
            "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
        }
    ]

    assert kernel._filter_hits_by_retrieval_type_scope(hits) == hits


def test_chat_scope_filter_accepts_chat_ids_metadata() -> None:
    kernel = _build_retrieval_filter_kernel(config={})
    metadata_store = kernel.metadata_store
    assert isinstance(metadata_store, _RetrievalTypeFilterMetadataStore)
    hits = [
        {
            "type": "paragraph",
            "hash": "para-rebound",
            "content": "重复导入后绑定到当前聊天流的段落。",
            "metadata": {"chat_ids": ["session-current"]},
        },
        {
            "type": "relation",
            "hash": "rel-rebound",
            "content": "Alice 持有 地图",
            "metadata": {},
        },
    ]
    metadata_store.paragraphs["para-rebound"] = {
        "hash": "para-rebound",
        "content": "重复导入后绑定到当前聊天流的段落。",
        "source": "web_import:demo.txt",
        "metadata": {"chat_ids": ["session-current"]},
    }
    metadata_store.paragraphs["para-rebound-relation"] = {
        "hash": "para-rebound-relation",
        "content": "重复导入后绑定到当前聊天流的关系支撑段落。",
        "source": "web_import:demo.txt",
        "metadata": {"chat_ids": ["session-current"]},
    }
    metadata_store.relation_paragraphs["rel-rebound"] = [
        metadata_store.paragraphs["para-rebound-relation"]
    ]

    filtered = kernel._filter_hits_by_chat_scope(hits, chat_id="session-current")

    assert [item["hash"] for item in filtered] == ["para-rebound", "rel-rebound"]


def test_chat_scope_filter_defers_stale_metadata_to_store_for_rebound_records() -> None:
    kernel = _build_retrieval_filter_kernel(config={})
    metadata_store = kernel.metadata_store
    assert isinstance(metadata_store, _RetrievalTypeFilterMetadataStore)
    hits = [
        {
            "type": "paragraph",
            "hash": "para-rebound",
            "content": "重复导入后绑定到当前聊天流的段落。",
            "metadata": {"chat_ids": ["session-other"]},
        },
        {
            "type": "relation",
            "hash": "rel-rebound",
            "content": "Alice 持有 地图",
            "metadata": {"chat_ids": ["session-other"]},
        },
        {
            "type": "episode",
            "hash": "episode-other",
            "content": "其他聊天流片段。",
            "metadata": {"chat_ids": ["session-other"]},
        },
    ]
    metadata_store.paragraphs["para-rebound"] = {
        "hash": "para-rebound",
        "content": "重复导入后绑定到当前聊天流的段落。",
        "source": "web_import:demo.txt",
        "metadata": {"chat_ids": ["session-current"]},
    }
    metadata_store.paragraphs["para-rebound-relation"] = {
        "hash": "para-rebound-relation",
        "content": "重复导入后绑定到当前聊天流的关系支撑段落。",
        "source": "web_import:demo.txt",
        "metadata": {"chat_ids": ["session-current"]},
    }
    metadata_store.relation_paragraphs["rel-rebound"] = [
        metadata_store.paragraphs["para-rebound-relation"]
    ]

    filtered = kernel._filter_hits_by_chat_scope(hits, chat_id="session-current")

    assert [item["hash"] for item in filtered] == ["para-rebound", "rel-rebound"]


def test_retrieval_type_filter_requires_enabled_flag() -> None:
    kernel = _build_retrieval_filter_kernel(
        config={
            "filter": {
                "retrieval": {
                    "episode": {
                        "enabled": True,
                        "mode": "blacklist",
                        "chats": [],
                    },
                    "chat_summary": {
                        "mode": "whitelist",
                        "chats": ["stream:session-current"],
                    }
                }
            }
        }
    )
    hits = [
        {
            "type": "paragraph",
            "hash": "para-summary-other",
            "content": "其他群聊摘要。",
            "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
        }
    ]

    assert kernel._filter_hits_by_retrieval_type_scope(hits) == hits


def test_retrieval_type_filter_matches_group_blacklist(monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = _build_retrieval_filter_kernel(
        config={
            "filter": {
                "retrieval": {
                    "chat_summary": {
                        "enabled": True,
                        "mode": "blacklist",
                        "chats": ["group:group-other"],
                    }
                }
            }
        }
    )

    monkeypatch.setattr(
        "src.A_memorix.core.runtime.sdk_memory_kernel.chat_manager.get_existing_session_by_session_id",
        lambda session_id: type(
            "Session",
            (),
            {
                "group_id": "group-other" if session_id == "session-other" else "group-current",
                "user_id": "",
            },
        )(),
    )
    hits = [
        {
            "type": "paragraph",
            "hash": "para-summary-current",
            "content": "当前群聊摘要。",
            "metadata": {"chat_id": "session-current", "source_type": "chat_summary"},
        },
        {
            "type": "paragraph",
            "hash": "para-summary-other",
            "content": "其他群聊摘要。",
            "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
        },
    ]

    filtered = kernel._filter_hits_by_retrieval_type_scope(hits)

    assert [item["hash"] for item in filtered] == ["para-summary-current"]


def test_retrieval_type_filter_keeps_current_group_when_source_is_blacklisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = _build_retrieval_filter_kernel(
        config={
            "filter": {
                "retrieval": {
                    "chat_summary": {
                        "enabled": True,
                        "mode": "blacklist",
                        "chats": ["group:group-current"],
                    }
                }
            }
        }
    )

    monkeypatch.setattr(
        "src.A_memorix.core.runtime.sdk_memory_kernel.chat_manager.get_existing_session_by_session_id",
        lambda session_id: type(
            "Session",
            (),
            {
                "group_id": "group-current" if session_id == "session-current" else "group-other",
                "user_id": "",
            },
        )(),
    )
    hits = [
        {
            "type": "paragraph",
            "hash": "para-summary-current",
            "content": "当前群聊摘要。",
            "metadata": {"chat_id": "session-current", "source_type": "chat_summary"},
        },
        {
            "type": "paragraph",
            "hash": "para-summary-other",
            "content": "其他群聊摘要。",
            "metadata": {"chat_id": "session-other", "source_type": "chat_summary"},
        },
    ]

    filtered = kernel._filter_hits_by_retrieval_type_scope(
        hits,
        current_stream_id="session-current",
        current_group_id="group-current",
    )

    assert [item["hash"] for item in filtered] == ["para-summary-current", "para-summary-other"]


def test_retrieval_type_filter_matches_stream_when_session_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = _build_retrieval_filter_kernel(
        config={
            "filter": {
                "retrieval": {
                    "episode": {
                        "enabled": True,
                        "mode": "blacklist",
                        "chats": ["stream:session-other"],
                    }
                }
            }
        }
    )

    monkeypatch.setattr(
        "src.A_memorix.core.runtime.sdk_memory_kernel.chat_manager.get_existing_session_by_session_id",
        lambda session_id: None,
    )
    hits = [
        {
            "type": "episode",
            "episode_id": "episode-current",
            "content": "当前 episode",
            "metadata": {"source": "chat_summary:session-current"},
        },
        {
            "type": "episode",
            "episode_id": "episode-other",
            "content": "其他 episode",
            "metadata": {"source": "chat_summary:session-other"},
        },
    ]

    filtered = kernel._filter_hits_by_retrieval_type_scope(hits)

    assert [item["episode_id"] for item in filtered] == ["episode-current"]


def test_retrieval_type_filter_keeps_non_chat_sources_when_chat_stream_whitelisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = _build_retrieval_filter_kernel(
        config={
            "filter": {
                "retrieval": {
                    "chat_stream": {
                        "enabled": True,
                        "mode": "whitelist",
                        "chats": ["stream:session-current"],
                    }
                }
            }
        }
    )

    monkeypatch.setattr(
        "src.A_memorix.core.runtime.sdk_memory_kernel.chat_manager.get_existing_session_by_session_id",
        lambda session_id: None,
    )
    hits = [
        {
            "type": "paragraph",
            "hash": "para-person-fact",
            "content": "人物事实不属于聊天流过滤范围。",
            "metadata": {"source_type": "person_fact"},
        }
    ]

    assert kernel._filter_hits_by_retrieval_type_scope(hits) == hits


@pytest.mark.asyncio
async def test_search_memory_respect_filter_false_skips_retrieval_type_filter(tmp_path) -> None:
    kernel = _build_retrieval_filter_search_kernel(
        tmp_path,
        config={
            "retrieval": {
                "search": {
                    "smart_fallback": {"enabled": False},
                    "safe_content_dedup": {"enabled": False},
                }
            },
            "filter": {
                "retrieval": {
                    "chat_stream": {
                        "enabled": True,
                        "mode": "whitelist",
                        "chats": ["stream:session-current"],
                    }
                }
            },
        },
    )

    payload = await kernel.search_memory(
        KernelSearchRequest(
            query="普通记忆",
            limit=10,
            mode="search",
            respect_filter=False,
        )
    )

    assert [item["hash"] for item in payload["hits"]] == ["para-stream-other", "para-stream-current"]


@pytest.mark.asyncio
async def test_search_memory_retrieval_type_filter_keeps_current_chat_even_when_not_whitelisted(
    tmp_path,
) -> None:
    kernel = _build_retrieval_filter_search_kernel(
        tmp_path,
        config={
            "retrieval": {
                "search": {
                    "smart_fallback": {"enabled": False},
                    "safe_content_dedup": {"enabled": False},
                }
            },
            "filter": {
                "retrieval": {
                    "chat_stream": {
                        "enabled": True,
                        "mode": "whitelist",
                        "chats": ["stream:session-other"],
                    }
                }
            },
        },
    )

    payload = await kernel.search_memory(
        KernelSearchRequest(
            query="普通记忆",
            limit=10,
            mode="search",
            chat_id="session-current",
            shared_chat_ids=("session-current", "session-other"),
        )
    )

    assert [item["hash"] for item in payload["hits"]] == ["para-stream-other", "para-stream-current"]


def test_retrieval_type_filter_applies_to_relation_source_paragraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kernel = _build_retrieval_filter_kernel(
        config={
            "filter": {
                "retrieval": {
                    "chat_stream": {
                        "enabled": True,
                        "mode": "whitelist",
                        "chats": ["stream:session-current"],
                    }
                }
            }
        }
    )

    monkeypatch.setattr(
        "src.A_memorix.core.runtime.sdk_memory_kernel.chat_manager.get_existing_session_by_session_id",
        lambda session_id: None,
    )
    hits = [
        {
            "type": "relation",
            "hash": "rel-stream-current",
            "content": "当前聊天流 讨论 普通记忆",
            "metadata": {},
        },
        {
            "type": "relation",
            "hash": "rel-stream-other",
            "content": "其他聊天流 讨论 普通记忆",
            "metadata": {},
        },
    ]

    filtered = kernel._filter_hits_by_retrieval_type_scope(hits)

    assert [item["hash"] for item in filtered] == ["rel-stream-current"]
