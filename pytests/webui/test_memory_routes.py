from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, Sequence, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient
import json
import pickle
import pytest

from src.services.memory_service import MemorySearchResult
from src.A_memorix.core.storage.metadata_store import MetadataStore
from src.common.database.database_model import ChatSession
from src.webui.routers import memory as memory_router_module
from src.webui.routers.memory import compat_router
from src.webui.routes import router as main_router


class _FakeDbContext:
    def __init__(self, db_session):
        self.db_session = db_session

    def __enter__(self):
        return self.db_session

    def __exit__(self, exc_type, exc, tb):
        return False


def _paragraph_row(
    row_hash: str,
    content: str,
    created_at: float,
    updated_at: Optional[float] = None,
    metadata: Any = None,
    source: str = "external",
    is_deleted: int = 0,
    deleted_at: Any = None,
) -> dict[str, Any]:
    return {
        "hash": row_hash,
        "content": content,
        "created_at": created_at,
        "updated_at": created_at if updated_at is None else updated_at,
        "metadata": {} if metadata is None else metadata,
        "source": source,
        "is_deleted": is_deleted,
        "deleted_at": deleted_at,
    }


def _episode_row(
    episode_id: str,
    source: str,
    title: str,
    summary: str,
    paragraph_count: int,
    created_at: float,
    event_time_start: float,
    event_time_end: float,
) -> dict[str, Any]:
    return {
        "episode_id": episode_id,
        "source": source,
        "title": title,
        "summary": summary,
        "paragraph_count": paragraph_count,
        "created_at": created_at,
        "updated_at": created_at,
        "event_time_start": event_time_start,
        "event_time_end": event_time_end,
    }


class _FakeMemoryMetadataStore:
    def __init__(self):
        self.paragraph_rows = [
            _paragraph_row("p-source", "来源命中的聊天摘要段落", 100.0, 105.0, source="chat_summary:chat-1"),
            _paragraph_row("p-meta", "metadata 命中的聊天历史段落", 110.0, metadata={"chat_id": "chat-1"}),
            _paragraph_row("p-memory-source", "普通运行时记忆段落", 115.0, source="memory:chat-1"),
            _paragraph_row("p-other", "其他聊天流段落", 120.0, metadata={"chat_id": "chat-2"}, source="chat_summary:chat-2"),
        ]
        self.episode_rows = [
            _episode_row("ep-1", "chat_summary:chat-1", "聊天摘要 Episode", "Episode 摘要", 2, 130.0, 100.0, 130.0),
            _episode_row("ep-memory", "memory:chat-1", "普通记忆 Episode", "普通记忆 Episode 摘要", 1, 125.0, 115.0, 125.0),
        ]
        self.feedback_rows = [
            {
                "id": 7,
                "query_tool_id": "tool-7",
                "session_id": "chat-1",
                "query_timestamp": 140.0,
                "status": "applied",
                "decision_json": '{"profile_person_ids":["person-1"]}',
                "query_snapshot_json": "{}",
                "rollback_plan_json": "{}",
                "rollback_result_json": "{}",
                "created_at": 139.0,
                "updated_at": 145.0,
                "rolled_back_at": 150.0,
                "rollback_reason": "测试回滚",
            }
        ]
        self.delete_rows = [
            {
                "operation_id": "op-1",
                "mode": "source",
                "selector": '{"sources":["chat_summary:chat-1"]}',
                "reason": "清理来源",
                "requested_by": "tester",
                "status": "restored",
                "created_at": 160.0,
                "restored_at": 170.0,
                "summary_json": '{"sources":["chat_summary:chat-1"]}',
            }
        ]
        self.delete_item_rows = [
            {
                "operation_id": "op-1",
                "item_type": "paragraph",
                "item_hash": "p-source",
                "item_key": "chat_summary:chat-1",
                "payload_json": '{"source":"chat_summary:chat-1","paragraph_hash":"p-source"}',
                "created_at": 160.0,
            }
        ]

    def query(self, sql: str, params: Optional[Sequence[Any]] = None):
        if "FROM paragraphs" in sql and "WHERE hash = ?" in sql:
            assert params is not None
            wanted_hash = params[0]
            return [row for row in self.paragraph_rows if row["hash"] == wanted_hash]
        if "FROM paragraphs" in sql and "SELECT hash, content" in sql:
            return list(self.paragraph_rows)
        if "FROM episodes" in sql:
            return list(self.episode_rows)
        if "FROM memory_feedback_tasks" in sql:
            return list(self.feedback_rows)
        if "FROM delete_operations" in sql:
            return list(self.delete_rows)
        if "FROM delete_operation_items" in sql:
            return list(self.delete_item_rows)
        if "person_profile" in sql or "FROM relations" in sql:
            return []
        return []


class _CountingTimelineMetadataStore(_FakeMemoryMetadataStore):
    def __init__(self):
        super().__init__()
        self.delete_item_query_count = 0
        self.profile_paragraph_query_count = 0
        self.paragraph_rows.append(
            {
                "hash": "p-zero",
                "content": "零时间戳段落",
                "created_at": 0.0,
                "updated_at": 0.0,
                "metadata": json.dumps({"chat_id": "chat-1"}).encode("utf-8"),
                "source": "external",
                "is_deleted": 0,
                "deleted_at": None,
            }
        )
        self.paragraph_rows.append(
            {
                "hash": "p-pickle",
                "content": "pickle metadata 不应在请求路径反序列化",
                "created_at": 180.0,
                "updated_at": 180.0,
                "metadata": pickle.dumps({"chat_id": "chat-1"}),
                "source": "external",
                "is_deleted": 0,
                "deleted_at": None,
            }
        )
        self.delete_rows.append(
            {
                "operation_id": "op-2",
                "mode": "source",
                "selector": '{"sources":["chat_summary:chat-1"]}',
                "reason": "第二次清理",
                "requested_by": "tester",
                "status": "done",
                "created_at": 175.0,
                "restored_at": None,
                "summary_json": '{"sources":["chat_summary:chat-1"]}',
            }
        )

    def query(self, sql: str, params=None):
        if "FROM delete_operation_items" in sql:
            self.delete_item_query_count += 1
        if "FROM paragraph_entities" in sql and "JOIN paragraphs" in sql:
            self.profile_paragraph_query_count += 1
        return super().query(sql, params)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(main_router)
    app.include_router(compat_router)
    return TestClient(app)


class _AdminSpy:
    """按调用顺序回放管理接口结果，并记下 action 与 kwargs。"""

    def __init__(self, results: list[Any]):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._results = results

    async def __call__(self, *, action: str, **kwargs: Any) -> Any:
        self.calls.append((action, kwargs))
        result = self._results[len(self.calls) - 1]
        return result(kwargs) if callable(result) else result


def _patch_admin(monkeypatch: pytest.MonkeyPatch, service: str, results: list[Any]) -> _AdminSpy:
    spy = _AdminSpy(results)
    monkeypatch.setattr(memory_router_module.memory_service, service, spy)
    return spy


def _http(client: TestClient, method: str, path: str, params: Any = None, body: Any = None):
    request_kwargs: dict[str, Any] = {}
    if params is not None:
        request_kwargs["params"] = params
    if body is not None:
        request_kwargs["json"] = body
    return getattr(client, method)(path, **request_kwargs)


def _step(method: str, path: str, params: Any = None, body: Any = None, result: Any = None, check: bool = False):
    payload = {"success": True} if result is None else result
    return (method, path, params, body, payload, check)


def _chat_session(**overrides: Any) -> SimpleNamespace:
    payload: dict[str, Any] = {
        "session_id": "chat-1",
        "platform": "qq",
        "group_id": "100",
        "user_id": None,
        "account_id": "bot-1",
        "group_name": "测试群",
        "user_cardname": None,
        "user_nickname": None,
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _patch_attrs(monkeypatch: pytest.MonkeyPatch, target: Any, **attrs: Any) -> None:
    for name, value in attrs.items():
        monkeypatch.setattr(target, name, value)


def _patch_timeline(
    monkeypatch: pytest.MonkeyPatch,
    store: Any,
    *,
    session: Any = None,
    messages: Optional[dict[str, dict[str, Any]]] = None,
    session_name: Optional[str] = None,
    missing_chat_id: Optional[str] = None,
) -> None:
    chat = session or _chat_session()

    def find(chat_id: str):
        if missing_chat_id is not None:
            assert chat_id == missing_chat_id
            return None
        return chat if chat_id == chat.session_id else None

    monkeypatch.setattr(memory_router_module._chat_manager, "get_existing_session_by_session_id", find)
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
    monkeypatch.setattr(memory_router_module, "_TIMELINE_INDEXES_READY", isinstance(store, _FakeMemoryMetadataStore))
    monkeypatch.setattr(
        memory_router_module,
        "batch_latest_message_identities",
        lambda session_ids, db_session: {} if messages is None else messages,
    )
    if session_name is not None:
        monkeypatch.setattr(memory_router_module._chat_manager, "get_session_name", lambda chat_id: session_name)


_MIXED_DELETE_SELECTOR = {
    "entity_hashes": ["entity-1"],
    "paragraph_hashes": ["p-1"],
    "relation_hashes": ["rel-1"],
    "sources": ["demo"],
}
_QQ_RESOLVE_KWARGS = {"platform": "qq", "user_id": "12345", "strict_known": False}


def _memory_record_store(tmp_path: Path) -> tuple[MetadataStore, dict[str, str]]:
    store = MetadataStore(data_dir=tmp_path / "metadata-records")
    store.connect()
    paragraph_hash = store.add_paragraph(
        "小明喜欢咖啡，并经常去街角咖啡店。",
        source="chat_summary:chat-1",
        metadata={"chat_id": "chat-1"},
        knowledge_type="factual",
    )
    entity_hash = store.add_entity("小明", source_paragraph=paragraph_hash)
    store.add_entity("咖啡", source_paragraph=paragraph_hash)
    relation_hash = store.add_relation(
        "小明",
        "喜欢",
        "咖啡",
        confidence=0.92,
        source_paragraph=paragraph_hash,
    )
    claim = store.upsert_fact_claim(
        scope_type="person",
        scope_id="person-1",
        fact_key="favorite_drink",
        value_text="咖啡",
        authority="direct_user",
        stability="stable",
        evidence_type="paragraph",
        evidence_id=paragraph_hash,
        reason="webui metadata query test",
    )
    now = 1_720_000_000.0
    store.query(
        """
        INSERT INTO episodes (
            episode_id, source, title, summary, paragraph_count,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        ("episode-1", "chat_summary:chat-1", "咖啡店闲聊", "小明谈到自己喜欢咖啡。", 1, now, now),
    )
    store.query(
        "INSERT INTO episode_paragraphs (episode_id, paragraph_hash, position) VALUES (?, ?, ?)",
        ("episode-1", paragraph_hash, 0),
    )
    store.query(
        """
        INSERT INTO person_profile_snapshots (
            person_id, profile_version, profile_text, evidence_ids_json,
            fact_claim_ids_json, updated_at, source_note
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "person-1",
            1,
            "小明喜欢咖啡。",
            json.dumps([paragraph_hash]),
            json.dumps([claim["claim_id"]]),
            now,
            "test",
        ),
    )
    store.query(
        """
        INSERT INTO relation_graph_projection_jobs (
            relation_hash, subject, object, desired_active,
            desired_lifecycle_revision, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (relation_hash, "小明", "咖啡", 1, 0, "pending", now, now),
    )
    store.get_connection().commit()
    return store, {
        "paragraph": paragraph_hash,
        "entity": entity_hash,
        "relation": relation_hash,
        "fact": str(claim["claim_id"]),
    }


@pytest.fixture
def memory_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store, ids = _memory_record_store(tmp_path)
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
    try:
        yield store, ids
    finally:
        store.close()


def test_webui_memory_records_searches_authoritative_metadata(client: TestClient, memory_records):
    store, ids = memory_records
    try:
        response = client.get(
            "/api/webui/memory/records/search",
            params={"query": "咖啡", "types": "paragraph,entity,relation,fact", "limit": 20},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["success"] is True
        assert {item["type"] for item in payload["items"]} == {"paragraph", "entity", "relation", "fact"}
        assert ids["paragraph"] in {item["id"] for item in payload["items"]}
        assert payload["counts"] == {"paragraph": 1, "entity": 1, "relation": 1, "fact": 1}
        before_delete = client.get(
            "/api/webui/memory/records/search",
            params={"query": "小明", "types": "entity"},
        ).json()
        entity_item = before_delete["items"][0]
        assert entity_item["metadata"]["active_evidence_count"] == 1
        cumulative_count = entity_item["metadata"]["appearance_count"]

        store.mark_as_deleted([ids["paragraph"]], "paragraph", reason="test_source_delete")
        after_delete = client.get(
            "/api/webui/memory/records/search",
            params={"query": "小明", "types": "entity"},
        ).json()
        assert after_delete["items"][0]["metadata"]["active_evidence_count"] == 0
        assert after_delete["items"][0]["metadata"]["appearance_count"] == cumulative_count
        assert after_delete["items"][0]["summary"] == "由 0 条有效段落支撑"

        store.query("UPDATE fact_claims SET status = 'retracted' WHERE claim_id = ?", (ids["fact"],))
        store.get_connection().commit()
        active_only = client.get(
            "/api/webui/memory/records/search",
            params={"query": "咖啡", "types": "fact"},
        ).json()
        with_inactive = client.get(
            "/api/webui/memory/records/search",
            params={"query": "咖啡", "types": "fact", "include_inactive": True},
        ).json()
        assert active_only["items"] == []
        assert with_inactive["items"][0]["status"] == "retracted"
    finally:
        store.close()


def test_webui_memory_record_context_derives_related_content(
    client: TestClient,
    monkeypatch,
    tmp_path: Path,
):
    store, ids = _memory_record_store(tmp_path)
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
    try:
        response = client.get(f"/api/webui/memory/records/paragraph/{ids['paragraph']}")

        assert response.status_code == 200
        payload = response.json()
        assert payload["record"]["id"] == ids["paragraph"]
        assert ids["entity"] in {item["id"] for item in payload["related"]["entities"]}
        assert ids["relation"] in {item["id"] for item in payload["related"]["relations"]}
        assert ids["fact"] in {item["id"] for item in payload["related"]["facts"]}
        assert payload["related"]["episodes"][0]["id"] == "episode-1"
        assert payload["related"]["profiles"][0]["person_id"] == "person-1"
        assert payload["projection"]["graph_pending_count"] == 1
        assert payload["available_actions"] == ["graph", "correct", "delete"]
    finally:
        store.close()


def test_webui_fact_context_limits_paragraph_evidence_after_filtering_type(
    client: TestClient,
    monkeypatch,
    tmp_path: Path,
):
    store, ids = _memory_record_store(tmp_path)
    store.add_fact_evidence(
        ids["fact"],
        evidence_type="relation",
        evidence_id=ids["relation"],
        observed_at=9_999_999_999.0,
    )
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
    try:
        response = client.get(
            f"/api/webui/memory/records/fact/{ids['fact']}",
            params={"limit": 1},
        )

        assert response.status_code == 200
        paragraphs = response.json()["related"]["paragraphs"]
        assert [item["id"] for item in paragraphs] == [ids["paragraph"]]
    finally:
        store.close()


def test_webui_memory_record_context_finds_profile_beyond_recent_snapshot_window(
    client: TestClient,
    monkeypatch,
    tmp_path: Path,
):
    store, ids = _memory_record_store(tmp_path)
    connection = store.get_connection()
    now = 1_720_000_000.0
    connection.executemany(
        """
        INSERT INTO person_profile_snapshots (
            person_id, profile_version, profile_text, evidence_ids_json,
            fact_claim_ids_json, updated_at, source_note
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                f"unrelated-{index}",
                1,
                f"无关画像 {index}",
                "[]",
                "[]",
                now + index + 1,
                "test",
            )
            for index in range(201)
        ],
    )
    connection.commit()
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
    try:
        response = client.get(f"/api/webui/memory/records/paragraph/{ids['paragraph']}")

        assert response.status_code == 200
        profiles = response.json()["related"]["profiles"]
        assert [item["person_id"] for item in profiles] == ["person-1"]
    finally:
        store.close()


def test_webui_memory_records_exposes_invalid_type_and_unavailable_database(
    client: TestClient,
    monkeypatch,
):
    invalid_response = client.get("/api/webui/memory/records/search", params={"types": "vector"})
    assert invalid_response.status_code == 400

    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: None)
    unavailable_response = client.get("/api/webui/memory/records/search")
    assert unavailable_response.status_code == 503


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("unavailable", 503), ("paragraphs", 500), ("paragraph_entities", 500),
        ("paragraph_relations", 500), ("missing", 404), ("deleted", 404), ("present", 200),
    ],
)
def test_graph_paragraph_detail_distinguishes_read_errors(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, case: str, status: int,
) -> None:
    def query(sql: str, params: Sequence[Any]):
        assert params == ("p1",)
        if f"FROM {case}" in sql:
            raise OSError("metadata read failed")
        if "FROM paragraphs" in sql and case != "missing":
            return [_paragraph_row("p1", "测试段落", 1.0, is_deleted=int(case == "deleted"))]
        return []

    store = None if case == "unavailable" else SimpleNamespace(query=query)
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
    response = client.get("/api/webui/memory/graph/paragraph-detail", params={"paragraph_hash": "p1"})
    assert response.status_code == status
    if status == 500:
        assert "metadata read failed" in response.json()["detail"]
    elif status == 200:
        assert response.json()["paragraph"]["content"] == "测试段落"


@pytest.mark.parametrize("route", ["profiles/search?person_id=p", "profiles/search?person_keyword=A", "profiles/query?person_keyword=A"])
def test_profile_lookup_reports_unavailable_metadata(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, route: str,
) -> None:
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: None)
    assert client.get(f"/api/webui/memory/{route}").status_code == 503


@pytest.mark.parametrize("case", ["aliases", "identity", "card", "profiles", "sources"])
def test_memory_identity_read_errors_are_visible(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    def query(sql: str, params: Sequence[Any]):
        if case == "aliases" and "person_identity_aliases" in sql:
            raise OSError("alias read failed")
        return []

    def read_people(_statement):
        if case == "card":
            return [("p", "Alice", "A", "not-json")]
        raise OSError("person read failed")

    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: SimpleNamespace(query=query))
    monkeypatch.setattr(
        memory_router_module, "get_db_session", lambda auto_commit: _FakeDbContext(SimpleNamespace(exec=read_people)),
    )
    route = "profiles/search?person_keyword=Alice"
    if case == "profiles":
        _patch_admin(monkeypatch, "profile_admin", [{"success": True, "items": [{"person_id": "p"}]}])
        route = "profiles"
    elif case == "sources":
        _patch_admin(monkeypatch, "source_admin", [{"success": True, "items": [{"source": "person_fact:p"}]}])
        route = "sources"
    response = client.get(f"/api/webui/memory/{route}")
    assert response.status_code == 500
    if case == "aliases":
        assert "alias read failed" in response.json()["detail"]


def _fwd(case_id, method, path, service, calls, result, params=None, body=None):
    return pytest.param(method, path, params, body, service, calls, result, id=case_id)


def _seq(case_id, service, steps, calls):
    return pytest.param(service, steps, calls, id=case_id)


_GRAPH_NODE_RESULT = {
    "success": True,
    "node": {"id": "Alice", "type": "entity", "content": "Alice", "appearance_count": 3},
    "relations": [{"predicate": "持有"}],
    "evidence_graph": {"focus_entities": ["Alice"]},
}
_GRAPH_EDGE_RESULT = {
    "success": True,
    "edge": {"predicates": ["持有"]},
    "paragraphs": [{"source": "demo"}],
    "evidence_graph": {"edges": [{"kind": "supports"}]},
}
_FACT_CREATE_KWARGS = {
    "scope_type": "person", "scope_id": "person-1", "fact_key": "favorite_drink", "value_text": "咖啡",
    "polarity": "positive", "cardinality": "set", "stability": "stable",
    "profile_section": "interaction_preferences", "authority": "manual", "confidence": 1.0,
    "valid_from": None, "valid_to": None, "reason": "webui_fact_create", "updated_by": "webui",
}
_CORRECTION_PREVIEW_KWARGS = {
    "request_text": "把小明喜欢蓝色修正为喜欢绿色", "scope": "person_profile", "person_id": "person-1",
    "person_keyword": "", "chat_id": "", "limit": 5, "requested_by": "tester", "reason": "manual correction",
}
_DEFAULT_LIMIT_KWARGS = {
    "request_text": "按配置默认候选上限", "scope": "person_profile", "person_id": "person-1",
    "person_keyword": "", "chat_id": "", "limit": None, "requested_by": "webui", "reason": "",
}
_EVIDENCE_CORRECT = {
    "person_id": "person-1", "evidence_type": "relation", "hash": "rel-1", "requested_by": "tester",
    "reason": "wrong_relation", "refresh": True, "limit": 6,
}
_DELETE_EXECUTE_MIXED = {
    "success": True, "mode": "mixed", "operation_id": "op-mixed-1", "deleted_count": 4,
    "deleted_entity_count": 1, "deleted_relation_count": 1, "deleted_paragraph_count": 1,
    "deleted_source_count": 1, "counts": {"entities": 1, "paragraphs": 1, "relations": 1, "sources": 1},
}


@pytest.mark.parametrize(
    ("method", "path", "params", "body", "service", "calls", "result"),
    [
        _fwd("graph-get", "get", "/api/webui/memory/graph", "graph_admin", [("get_graph", {"limit": 77})], {"success": True, "limit": 77, "edges": [{"predicates": ["持有"], "relation_count": 1, "evidence_count": 2}]}, params={"limit": 77}),
        _fwd("graph-search", "get", "/api/webui/memory/graph/search", "graph_admin", [("search", {"query": "Alice", "limit": 33})], {"success": True, "query": "Alice", "limit": 33, "count": 1, "items": [{"type": "entity", "title": "Alice"}]}, params={"query": "Alice", "limit": 33}),
        _fwd("graph-node-detail", "get", "/api/webui/memory/graph/node-detail", "graph_admin", [("node_detail", {"node_id": "Alice", "relation_limit": 20, "paragraph_limit": 20, "evidence_node_limit": 80})], _GRAPH_NODE_RESULT, params={"node_id": "Alice"}),
        _fwd("graph-edge-detail", "get", "/api/webui/memory/graph/edge-detail", "graph_admin", [("edge_detail", {"source": "Alice", "target": "Map", "paragraph_limit": 20, "evidence_node_limit": 80})], _GRAPH_EDGE_RESULT, params={"source": "Alice", "target": "Map"}),
        _fwd("profile-evidence", "get", "/api/webui/memory/profiles/person-1/evidence", "profile_admin", [("evidence", {"person_id": "person-1", "limit": 7, "force_refresh": True})], {"success": True, "person_id": "person-1", "evidence": [{"evidence_type": "person_fact", "hash": "p-1"}]}, params={"limit": 7, "force_refresh": True}),
        _fwd("profile-evidence-correct", "post", "/api/webui/memory/profiles/person-1/evidence/correct", "profile_admin", [("correct_evidence", _EVIDENCE_CORRECT)], {"success": True, "operation_id": "delete-1"}, body={k: v for k, v in _EVIDENCE_CORRECT.items() if k != "person_id"}),
        _fwd("v5-status", "get", "/api/webui/memory/v5/status", "v5_admin", [("status", {"target": "mai", "limit": 50})], {"success": True, "active_count": 1, "inactive_count": 2, "deleted_count": 3}, params={"target": "mai"}),
        _fwd("delete-preview", "post", "/api/webui/memory/delete/preview", "delete_admin", [("preview", {"mode": "paragraph", "selector": {"query": "demo"}})], {"success": True, "counts": {"paragraphs": 1}, "dry_run": True}, body={"mode": "paragraph", "selector": {"query": "demo"}}),
        _fwd("delete-preview-mixed", "post", "/api/webui/memory/delete/preview", "delete_admin", [("preview", {"mode": "mixed", "selector": _MIXED_DELETE_SELECTOR})], {"success": True, "mode": "mixed", "counts": {"entities": 1, "paragraphs": 1, "relations": 1, "sources": 1}}, body={"mode": "mixed", "selector": _MIXED_DELETE_SELECTOR}),
        _fwd("delete-execute-mixed", "post", "/api/webui/memory/delete/execute", "delete_admin", [("execute", {"mode": "mixed", "selector": _MIXED_DELETE_SELECTOR, "reason": "knowledge_graph_delete_entity", "requested_by": "knowledge_graph"})], _DELETE_EXECUTE_MIXED, body={"mode": "mixed", "selector": _MIXED_DELETE_SELECTOR, "reason": "knowledge_graph_delete_entity", "requested_by": "knowledge_graph"}),
        _fwd("delete-execute", "post", "/api/webui/memory/delete/execute", "delete_admin", [("execute", {"mode": "source", "selector": {"source": "chat_summary:stream-1"}, "reason": "cleanup", "requested_by": "tester"})], {"success": True, "operation_id": "del-1"}, body={"mode": "source", "selector": {"source": "chat_summary:stream-1"}, "reason": "cleanup", "requested_by": "tester"}),
        _fwd("bundle-uninstall", "delete", "/api/webui/memory/bundles/install-1", "bundle_admin", [("uninstall", {"installation_id": "install-1"})], {"success": True, "installation_id": "install-1", "removed_memories": True, "removed": {"paragraphs": 2}}),
    ],
)
def test_memory_admin_forwards_action_arguments(client, monkeypatch, method, path, params, body, service, calls, result):
    spy = _patch_admin(monkeypatch, service, [result])
    response = _http(client, method, path, params, body)
    assert response.status_code == 200
    assert response.json() == result
    assert spy.calls == calls


@pytest.mark.parametrize(
    ("service", "steps", "calls"),
    [
        _seq("profile-aliases", "profile_admin", [
            _step("get", "/api/webui/memory/profiles/person-1/aliases"),
            _step("put", "/api/webui/memory/profiles/person-1/aliases", body={"aliases": ["新别名", "正式称呼"], "updated_by": "tester", "source": "webui"}),
            _step("delete", "/api/webui/memory/profiles/person-1/aliases"),
        ], [
            ("get_aliases", {"person_id": "person-1"}),
            ("set_aliases", {"person_id": "person-1", "aliases": ["新别名", "正式称呼"], "updated_by": "tester", "source": "webui"}),
            ("delete_aliases", {"person_id": "person-1"}),
        ]),
        _seq("fact-crud", "fact_admin", [
            _step("post", "/api/webui/memory/facts", body={"scope_type": "person", "scope_id": "person-1", "fact_key": "favorite_drink", "value_text": "咖啡", "profile_section": "interaction_preferences"}),
            _step("patch", "/api/webui/memory/facts/claim-1", body={"value_text": "绿茶", "confidence": 0.8, "valid_to": None, "reason": "人工修正"}),
            _step("post", "/api/webui/memory/facts/claim-1/retract", body={"reason": "信息失效", "requested_by": "tester"}),
            _step("post", "/api/webui/memory/facts/claim-1/restore", body={"reason": "误操作", "requested_by": "tester"}),
        ], [
            ("create", _FACT_CREATE_KWARGS),
            ("update", {"claim_id": "claim-1", "value_text": "绿茶", "confidence": 0.8, "valid_to": None, "reason": "人工修正", "updated_by": "webui"}),
            ("retract", {"claim_id": "claim-1", "reason": "信息失效", "requested_by": "tester"}),
            ("restore", {"claim_id": "claim-1", "reason": "误操作", "requested_by": "tester"}),
        ]),
        _seq("bundle-export-list", "bundle_admin", [
            _step("post", "/api/webui/memory/bundles/export", body={"content_level": "knowledge", "selector": {"type": "all"}}, result={"success": True, "file_name": "demo.amembundle"}, check=True),
            _step("get", "/api/webui/memory/bundles", params={"limit": 12}),
        ], [
            ("export", {"timeout_ms": 600000, "content_level": "knowledge", "selector": {"type": "all"}}),
            ("list", {"limit": 12}),
        ]),
        _seq("delete-operations", "delete_admin", [
            _step("get", "/api/webui/memory/delete/operations", params={"limit": 5, "mode": "paragraph"}, result={"success": True, "items": [{"operation_id": "del-1"}], "count": 1}, check=True),
            _step("get", "/api/webui/memory/delete/operations/del-1", result={"success": True, "operation": {"operation_id": "del-1", "mode": "paragraph"}}, check=True),
        ], [
            ("list_operations", {"limit": 5, "mode": "paragraph"}),
            ("get_operation", {"operation_id": "del-1"}),
        ]),
        _seq("memory-corrections", "memory_correction_admin", [
            _step("post", "/api/webui/memory/corrections/preview", body={k: v for k, v in _CORRECTION_PREVIEW_KWARGS.items() if k not in {"person_keyword", "chat_id"}}, result={"success": True, "plan": {"plan_id": "corr-1", "status": "pending"}}, check=True),
            _step("post", "/api/webui/memory/corrections/execute", body={"plan_id": "corr-1", "confirmed": True, "requested_by": "tester", "reason": "confirmed"}, result={"success": True, "plan": {"plan_id": "corr-1", "status": "executed"}}, check=True),
            _step("get", "/api/webui/memory/corrections/plans", params={"limit": 7, "status": "pending", "scope": "person_profile"}, result={"success": True, "items": [{"plan_id": "corr-1"}], "count": 1}, check=True),
            _step("get", "/api/webui/memory/corrections/plans/corr-1", result={"success": True, "plan": {"plan_id": "corr-1"}}, check=True),
            _step("post", "/api/webui/memory/corrections/plans/corr-1/rollback", body={"requested_by": "tester", "reason": "undo"}, result={"success": True, "rollback_result": {"restored": 1}}, check=True),
        ], [
            ("preview", _CORRECTION_PREVIEW_KWARGS),
            ("execute", {"plan_id": "corr-1", "confirmed": True, "requested_by": "tester", "reason": "confirmed"}),
            ("list", {"limit": 7, "status": "pending", "scope": "person_profile"}),
            ("get", {"plan_id": "corr-1"}),
            ("rollback", {"plan_id": "corr-1", "requested_by": "tester", "reason": "undo"}),
        ]),
        _seq("correction-default-limit", "memory_correction_admin", [
            _step("post", "/api/webui/memory/corrections/preview", body={"request_text": "按配置默认候选上限", "scope": "person_profile", "person_id": "person-1"}),
        ], [("preview", _DEFAULT_LIMIT_KWARGS)]),
        _seq("feedback-corrections", "feedback_admin", [
            _step("get", "/api/webui/memory/feedback-corrections", params={"limit": 7, "status": "applied", "rollback_status": "none", "query": "green"}, result={"success": True, "items": [{"task_id": 11, "query_text": "what color"}], "count": 1}, check=True),
            _step("get", "/api/webui/memory/feedback-corrections/11", result={"success": True, "task": {"task_id": 11, "query_text": "what color", "action_logs": []}}, check=True),
            _step("post", "/api/webui/memory/feedback-corrections/11/rollback", body={"requested_by": "tester", "reason": "manual revert"}, result={"success": True, "result": {"restored_relation_hashes": ["rel-1"]}}, check=True),
        ], [
            ("list", {"limit": 7, "statuses": ["applied"], "rollback_statuses": ["none"], "query": "green"}),
            ("get", {"task_id": 11}),
            ("rollback", {"task_id": 11, "requested_by": "tester", "reason": "manual revert"}),
        ]),
    ],
)
def test_memory_admin_action_sequences(client, monkeypatch, service, steps, calls):
    spy = _patch_admin(monkeypatch, service, [step[4] for step in steps])
    for method, path, params, body, result, check in steps:
        response = _http(client, method, path, params, body)
        assert response.status_code == 200
        if check:
            assert response.json() == result
    assert spy.calls == calls




def test_webui_memory_graph_mutation_routes_forward_audit_fields(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "graph_admin", [{"success": True}])
    response = client.post(
        "/api/webui/memory/graph/edge",
        json={
            "subject": "Alice",
            "predicate": "喜欢",
            "object": "Bob",
            "confidence": 0.8,
            "reason": "人工维护",
            "updated_by": "operator-1",
        },
    )
    invalid = client.post("/api/webui/memory/graph/edge/weight", json={"hash": "relation-1", "weight": 1.1})

    assert response.status_code == 200
    assert spy.calls == [(
        "create_edge",
        {
            "subject": "Alice",
            "predicate": "喜欢",
            "object": "Bob",
            "confidence": 0.8,
            "reason": "人工维护",
            "updated_by": "operator-1",
        },
    )]
    assert invalid.status_code == 422


@pytest.mark.parametrize(
    "params",
    [
        {"query": "", "limit": 50},
        {"query": "Alice", "limit": 0},
        {"query": "Alice", "limit": 201},
    ],
)
def test_webui_memory_graph_search_route_validation(client: TestClient, params):
    response = client.get("/api/webui/memory/graph/search", params=params)

    assert response.status_code == 422


@pytest.mark.parametrize(
    ("path", "params", "action", "detail"),
    [
        ("/api/webui/memory/graph/node-detail", {"node_id": "Missing"}, "node_detail", "未找到节点: Missing"),
        (
            "/api/webui/memory/graph/edge-detail",
            {"source": "Alice", "target": "Missing"},
            "edge_detail",
            "未找到边: Alice -> Missing",
        ),
    ],
)
def test_webui_memory_graph_detail_route_returns_404(client: TestClient, monkeypatch, path, params, action, detail):
    spy = _patch_admin(monkeypatch, "graph_admin", [{"success": False, "error": detail}])
    response = client.get(path, params=params)

    assert response.status_code == 404
    assert response.json()["detail"] == detail
    assert spy.calls[0][0] == action


@pytest.mark.parametrize(
    ("params", "resolve_id", "admin_kwargs", "exact"),
    [
        pytest.param(
            {"platform": "qq", "user_id": "12345", "person_keyword": "Alice", "limit": 9, "force_refresh": True},
            "resolved-person-id",
            {"person_id": "resolved-person-id", "person_keyword": "Alice", "limit": 9, "force_refresh": True},
            True,
            id="resolve-platform-user",
        ),
        pytest.param(
            {"person_id": "explicit-person-id", "platform": "qq", "user_id": "12345"},
            None,
            {"person_id": "explicit-person-id"},
            False,
            id="explicit-person-id",
        ),
    ],
)
def test_webui_memory_profile_query_resolves_person(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    params,
    resolve_id,
    admin_kwargs,
    exact: bool,
):
    def fake_resolve(**kwargs):
        if resolve_id is None:
            raise AssertionError(f"不应解析平台账号: {kwargs}")
        assert kwargs == _QQ_RESOLVE_KWARGS
        return resolve_id

    person_id = resolve_id or params["person_id"]
    monkeypatch.setattr(memory_router_module, "resolve_person_id_for_memory", fake_resolve)
    spy = _patch_admin(monkeypatch, "profile_admin", [{"success": True, "person_id": person_id, "profile_text": "profile"}])
    response = client.get("/api/webui/memory/profiles/query", params=params)

    assert response.status_code == 200
    assert response.json()["person_id"] == person_id
    assert spy.calls[0][0] == "query"
    if exact:
        assert response.json()["success"] is True
        assert spy.calls[0][1] == admin_kwargs
    else:
        for key, value in admin_kwargs.items():
            assert spy.calls[0][1][key] == value


def test_webui_memory_profile_list_enriches_person_identity(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "profile_admin", [{
        "success": True,
        "items": [
            {"person_id": "person-1", "profile_text": "profile-1"},
            {"person_id": "person-2", "profile_text": "profile-2"},
        ],
    }])
    monkeypatch.setattr(
        memory_router_module,
        "_get_person_identities",
        lambda person_ids: {"person-1": {"person_name": "Alice", "user_nickname": "小A", "group_cardname_list": ["群里的A"]}},
    )

    response = client.get("/api/webui/memory/profiles", params={"limit": 7})

    assert response.status_code == 200
    assert spy.calls == [("list", {"limit": 7})]
    # 身份字段补齐：姓名、昵称与群名片都随列表返回，供检索与展示使用
    assert response.json()["items"][0]["person_name"] == "Alice"
    assert response.json()["items"][0]["user_nickname"] == "小A"
    assert response.json()["items"][0]["group_cardname_list"] == ["群里的A"]
    # 查不到身份的人物回落到空值，不影响画像主体数据
    assert response.json()["items"][1]["person_name"] == ""
    assert response.json()["items"][1]["user_nickname"] == ""
    assert response.json()["items"][1]["group_cardname_list"] == []


@pytest.mark.parametrize(
    ("params", "profiles", "people", "expected_ids", "expected_first"),
    [
        # 群名片是用户最常用来指代某人的说法，必须能命中（此前只匹配 person_name/profile_text）。
        pytest.param(
            {"person_keyword": "群里的B"},
            [("person-1", "喜欢咖啡"), ("person-2", "喜欢茶")],
            [
                ("person-1", "Alice", "小A", '[{"group_id": "g1", "group_cardname": "群里的A"}]'),
                ("person-2", "Bob", "小B", '[{"group_id": "g2", "group_cardname": "群里的B"}]'),
            ],
            ["person-2"],
            None,
            id="group-cardname",
        ),
        # 平台昵称同样要参与命中，否则用户按聊天里看到的名字搜不到画像。
        pytest.param(
            {"person_keyword": "小A"},
            [("person-1", "喜欢咖啡"), ("person-2", "喜欢茶")],
            [("person-1", "Alice", "小A", "[]"), ("person-2", "Bob", "小B", "[]")],
            ["person-1"],
            None,
            id="user-nickname",
        ),
        # 身份缺失或不在 PersonInfo 里时，仍可通过画像正文检索。
        pytest.param(
            {"person_keyword": "咖啡"},
            [("person-1", "喜欢咖啡"), ("person-2", "喜欢茶")],
            [("person-2", "Bob", "小B", None)],
            ["person-1"],
            None,
            id="missing-person-info",
        ),
        pytest.param(
            {"person_keyword": "咖啡", "limit": 50},
            [("person-1", "喜欢咖啡"), ("person-2", "喜欢茶")],
            [("person-1", "Alice", "", "[]"), ("person-2", "Bob", "", "[]")],
            ["person-1"],
            {"person_id": "person-1", "person_name": "Alice", "profile_text": "喜欢咖啡"},
            id="keyword-profile-text",
        ),
    ],
)
def test_webui_memory_profile_search_matches_identity_fields(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    params,
    profiles,
    people,
    expected_ids,
    expected_first,
):
    store = MetadataStore(data_dir=tmp_path / "profile-search-identities")
    store.connect()
    try:
        conn = store.get_connection()
        now = 1_720_000_000.0
        for index, (pid, text) in enumerate(profiles):
            conn.execute(
                """
                INSERT INTO person_profile_snapshots (
                    person_id, profile_version, profile_text, evidence_ids_json,
                    fact_claim_ids_json, updated_at, source_note
                ) VALUES (?, 1, ?, '[]', '[]', ?, 'seed')
                """,
                (pid, text, now + index),
            )
        conn.commit()

        class _PeopleSession:
            def exec(self, statement):
                del statement
                return people

        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
        monkeypatch.setattr(
            memory_router_module,
            "get_db_session",
            lambda auto_commit=False: _FakeDbContext(_PeopleSession()),
        )
        spy = _patch_admin(monkeypatch, "profile_admin", [])

        response = client.get("/api/webui/memory/profiles/search", params=params)
        assert response.status_code == 200, response.text
        items = response.json()["items"]
        assert [item["person_id"] for item in items] == expected_ids
        if expected_first is not None:
            for key, value in expected_first.items():
                assert items[0][key] == value
        assert spy.calls == []
    finally:
        store.close()


def test_webui_memory_profile_search_resolves_platform_user_id(client: TestClient, monkeypatch):
    def fake_resolve_person_id_for_memory(**kwargs):
        assert kwargs == _QQ_RESOLVE_KWARGS
        return "resolved-person-id"

    def load_profiles(person_ids: list[str]):
        assert person_ids == ["resolved-person-id"]
        return [
            {"person_id": "resolved-person-id", "person_name": "Alice", "profile_text": "喜欢咖啡"},
            {"person_id": "other-person-id", "person_name": "Bob", "profile_text": "喜欢茶"},
        ]

    monkeypatch.setattr(memory_router_module, "resolve_person_id_for_memory", fake_resolve_person_id_for_memory)
    monkeypatch.setattr(memory_router_module, "_load_profile_search_items", load_profiles)

    response = client.get(
        "/api/webui/memory/profiles/search",
        params={"platform": "qq", "user_id": "12345", "limit": 50},
    )

    assert response.status_code == 200
    assert response.json()["items"] == [
        {"person_id": "resolved-person-id", "person_name": "Alice", "profile_text": "喜欢咖啡"}
    ]


def test_webui_memory_profile_search_finds_person_id_beyond_recent_window(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    store = MetadataStore(data_dir=tmp_path / "profile-search-id")
    store.connect()
    try:
        connection = store.get_connection()
        now = 1_720_000_000.0
        connection.execute(
            """
            INSERT INTO person_profile_snapshots (
                person_id, profile_version, profile_text, evidence_ids_json,
                fact_claim_ids_json, updated_at, source_note
            ) VALUES (?, ?, ?, '[]', '[]', ?, 'seed')
            """,
            ("older-target", 1, "喜欢拿铁", now),
        )
        connection.executemany(
            """
            INSERT INTO person_profile_snapshots (
                person_id, profile_version, profile_text, evidence_ids_json,
                fact_claim_ids_json, updated_at, source_note
            ) VALUES (?, 1, ?, '[]', '[]', ?, 'seed')
            """,
            [(f"recent-{index}", f"画像 {index}", now + index + 1) for index in range(205)],
        )
        connection.commit()

        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
        monkeypatch.setattr(
            memory_router_module,
            "_get_person_identities",
            lambda person_ids: {
                "older-target": {
                    "person_name": "TargetUser",
                    "user_nickname": "小T",
                    "group_cardname_list": ["群里的T"],
                }
            },
        )
        spy = _patch_admin(monkeypatch, "profile_admin", [])

        response = client.get("/api/webui/memory/profiles/search", params={"person_id": "older-target"})
        assert response.status_code == 200
        assert [item["person_id"] for item in response.json()["items"]] == ["older-target"]
        assert response.json()["items"][0]["person_name"] == "TargetUser"

        filtered = client.get(
            "/api/webui/memory/profiles/search",
            params={"person_id": "older-target", "person_keyword": "群里的T"},
        )
        assert filtered.status_code == 200
        assert [item["person_id"] for item in filtered.json()["items"]] == ["older-target"]
        assert spy.calls == []
    finally:
        store.close()


def test_webui_memory_profile_search_queries_metadata_without_profile_list_rpc(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    store = MetadataStore(data_dir=tmp_path / "profile-search-batch")
    store.connect()
    try:
        conn = store.get_connection()
        now = 1_720_000_000.0
        conn.executemany(
            """
            INSERT INTO person_profile_snapshots (
                person_id, profile_version, profile_text, evidence_ids_json,
                fact_claim_ids_json, updated_at, source_note
            ) VALUES (?, 1, ?, '[]', '[]', ?, 'seed')
            """,
            [
                (f"person-{index}", "白水", now + index + 10)
                for index in range(250)
            ]
            + [("target-older", "拿铁", now)],
        )
        conn.commit()

        class _EmptySession:
            def exec(self, statement):
                del statement
                return []

        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
        monkeypatch.setattr(
            memory_router_module,
            "get_db_session",
            lambda auto_commit=False: _FakeDbContext(_EmptySession()),
        )
        spy = _patch_admin(monkeypatch, "profile_admin", [])

        response = client.get("/api/webui/memory/profiles/search", params={"person_keyword": "拿铁"})
        assert response.status_code == 200, response.text
        assert [item["person_id"] for item in response.json()["items"]] == ["target-older"]

        recent_resp = client.get("/api/webui/memory/profiles/search", params={"limit": 3})
        assert recent_resp.status_code == 200, recent_resp.text
        assert [item["person_id"] for item in recent_resp.json()["items"]] == ["person-249", "person-248", "person-247"]
        assert spy.calls == []
    finally:
        store.close()


def test_episode_list_does_not_query_missing_people_again(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def read_people(_statement):
        calls.append(1)
        return [("known", "Alice", "A", None)]

    monkeypatch.setattr(
        memory_router_module, "get_db_session", lambda auto_commit: _FakeDbContext(SimpleNamespace(exec=read_people)),
    )
    items = [{"person_id": pid} for pid in ("known", "missing", "missing")]
    _patch_admin(monkeypatch, "episode_admin", [{"success": True, "items": items}])
    response = client.get("/api/webui/memory/episodes")
    assert response.status_code == 200
    assert [row["person_name"] for row in response.json()["items"]] == ["Alice", "", ""]
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("params", "resolve_id", "admin_kwargs", "exact_kwargs", "expect_name"),
    [
        pytest.param(
            {"query": "咖啡", "limit": 9, "source": "chat_summary:demo", "platform": "qq", "user_id": "12345", "time_start": 100, "time_end": 200},
            "resolved-person-id",
            {"query": "咖啡", "limit": 9, "source": "chat_summary:demo", "person_id": "resolved-person-id", "time_start": 100.0, "time_end": 200.0},
            True, "测试人物", id="resolve-platform-user",
        ),
        pytest.param(
            {"person_id": "explicit-person-id", "platform": "qq", "user_id": "12345"},
            None, {"person_id": "explicit-person-id"}, False, None, id="explicit-person-id",
        ),
    ],
)
def test_webui_memory_episode_list_resolves_person(
    client, monkeypatch, params, resolve_id, admin_kwargs, exact_kwargs: bool, expect_name,
):
    def fake_resolve(**kwargs):
        if resolve_id is None:
            raise AssertionError(f"不应解析平台账号: {kwargs}")
        assert kwargs == _QQ_RESOLVE_KWARGS
        return resolve_id

    result_items = [] if expect_name is None else [{"episode_id": "ep-1", "person_id": resolve_id, "summary": "喝咖啡"}]
    monkeypatch.setattr(memory_router_module, "resolve_person_id_for_memory", fake_resolve)
    spy = _patch_admin(monkeypatch, "episode_admin", [{"success": True, "items": result_items, "count": len(result_items)}])
    monkeypatch.setattr(memory_router_module, "_get_person_identities", lambda ids: {pid: {"person_name": "测试人物"} for pid in ids})

    response = client.get("/api/webui/memory/episodes", params=params)

    assert response.status_code == 200
    assert spy.calls[0][0] == "list"
    if exact_kwargs:
        assert spy.calls[0][1] == admin_kwargs
    else:
        for key, value in admin_kwargs.items():
            assert spy.calls[0][1][key] == value
    if expect_name is None:
        assert response.json()["items"] == []
    else:
        assert response.json()["items"][0]["person_name"] == expect_name


def test_webui_memory_timeline_returns_chat_scoped_events(client: TestClient, monkeypatch):
    _patch_timeline(monkeypatch, _FakeMemoryMetadataStore(), session_name="测试群")

    response = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-1", "time_start": 90, "time_end": 180, "limit": 50},
    )

    assert response.status_code == 200
    payload = response.json()
    event_types = {item["event_type"] for item in payload["items"]}
    assert payload["success"] is True
    assert payload["chat"]["chat_id"] == "chat-1"
    assert "paragraph_created" in event_types
    assert "episode_created" in event_types
    assert "feedback_correction_applied" in event_types
    assert "feedback_correction_rollback" in event_types
    assert "delete_executed" in event_types
    assert "delete_restored" in event_types
    assert any(item["key_id"] == "p-meta" and item["attribution"] == "metadata.chat_id" for item in payload["items"])
    assert any(item["key_id"] == "p-source" and item["attribution"] == "source" for item in payload["items"])
    assert any(item["key_id"] == "p-memory-source" and item["attribution"] == "source" for item in payload["items"])
    assert any(item["key_id"] == "ep-memory" and item["attribution"] == "source" for item in payload["items"])
    paragraph_created = next(
        item for item in payload["items"]
        if item["event_type"] == "paragraph_created" and item["key_id"] == "p-meta"
    )
    assert paragraph_created["jump_target"] == {
        "tab": "graph",
        "params": {"paragraph_hash": "p-meta"},
    }
    delete_executed = next(item for item in payload["items"] if item["event_type"] == "delete_executed")
    assert delete_executed["jump_target"] == {
        "tab": "delete",
        "params": {"operation_id": "op-1"},
    }
    assert all(item["jump_target"]["tab"] in {"graph", "delete", "episodes", "feedback", "profiles"} for item in payload["items"])
    assert payload["range"]["min_time"] == 100.0
    assert payload["range"]["max_time"] == 170.0


def test_memory_metadata_matches_chat_ids_list() -> None:
    assert memory_router_module._metadata_matches_chat({"chat_ids": ["chat-1"]}, "chat-1") is True
    assert (
        memory_router_module._metadata_matches_chat(
            {"source_context": {"chat_ids": ["chat-2"], "chat_id": "chat-3"}},
            "chat-2",
        )
        is True
    )
    assert memory_router_module._metadata_matches_chat({"chat_ids": ["chat-1"]}, "chat-2") is False


def test_webui_memory_timeline_filters_types_and_limit(client: TestClient, monkeypatch):
    _patch_timeline(monkeypatch, _FakeMemoryMetadataStore())

    response = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-1", "types": "episode", "limit": 1},
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["items"]) == 1
    assert payload["items"][0]["category"] == "episode"
    assert payload["items"][0]["jump_target"]["params"]["episode_id"] == "ep-1"


def test_webui_memory_timeline_deleted_paragraph_prefers_delete_operation(client: TestClient, monkeypatch):
    store = _FakeMemoryMetadataStore()
    store.paragraph_rows = [
        {
            "hash": "p-deleted",
            "content": "已经删除的段落",
            "created_at": 80.0,
            "updated_at": 80.0,
            "metadata": {"chat_id": "chat-1"},
            "source": "external",
            "is_deleted": 1,
            "deleted_at": 165.0,
        }
    ]
    store.delete_rows = []
    store.delete_item_rows = [
        {
            "operation_id": "op-paragraph-delete",
            "item_type": "paragraph",
            "item_hash": "p-deleted",
            "item_key": "p-deleted",
            "payload_json": '{"paragraph_hash":"p-deleted"}',
            "created_at": 165.0,
        }
    ]
    _patch_timeline(monkeypatch, store)

    response = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-1", "time_start": 90, "time_end": 180, "limit": 20},
    )

    assert response.status_code == 200
    paragraph_deleted = next(item for item in response.json()["items"] if item["event_type"] == "paragraph_deleted")
    assert paragraph_deleted["jump_target"] == {
        "tab": "delete",
        "params": {"operation_id": "op-paragraph-delete"},
    }


def test_webui_memory_timeline_uses_latest_message_snapshot(client: TestClient, monkeypatch):
    _patch_timeline(
        monkeypatch,
        _FakeMemoryMetadataStore(),
        session=_chat_session(group_id=None, user_id="user-1", group_name=None),
        messages={
            "chat-1": {
                "group_id": None,
                "group_name": None,
                "user_id": "user-1",
                "user_cardname": "测试名片",
                "user_nickname": "测试昵称",
            }
        },
        session_name="",
    )

    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "limit": 1})

    assert response.status_code == 200
    assert response.json()["chat"]["chat_name"] == "测试名片的私聊"


def test_webui_memory_timeline_rejects_unknown_chat(client: TestClient, monkeypatch):
    _patch_timeline(monkeypatch, _FakeMemoryMetadataStore(), missing_chat_id="missing-chat")

    response = client.get("/api/webui/memory/timeline", params={"chat_id": "missing-chat"})

    assert response.status_code == 400
    assert response.json()["detail"] == "聊天流不存在: missing-chat"


def test_webui_memory_timeline_handles_json_bytes_zero_timestamp_and_batches_items(
    client: TestClient,
    monkeypatch,
):
    store = _CountingTimelineMetadataStore()
    _patch_timeline(monkeypatch, store)

    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "limit": 50})

    assert response.status_code == 200
    payload = response.json()
    paragraph_ids = {
        item["key_id"]
        for item in payload["items"]
        if item["event_type"] == "paragraph_created"
    }
    assert "p-zero" in paragraph_ids
    assert "p-pickle" not in paragraph_ids
    # 来源选择器已能直接确定归属时，无需读取删除明细。
    assert store.delete_item_query_count == 0


def test_timeline_time_window_precedes_limit_and_skips_unrequested_tables(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, memory_records,
) -> None:
    store, _ = memory_records
    _patch_timeline(monkeypatch, store)
    with store.transaction() as conn:
        conn.executemany(
            """INSERT INTO episodes (episode_id, source, title, summary, created_at, updated_at)
               VALUES (?, 'memory:chat-1', '摘要', '内容', ?, ?)""",
            [(str(index), index, index + 2) for index in range(1, 702)],
        )
    queries = []
    query = store.query

    def track(sql: str, params: Sequence[Any]):
        queries.append(sql)
        return query(sql, params)

    monkeypatch.setattr(store, "query", track)
    response = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-1", "types": "episode_created", "time_start": 1, "time_end": 1, "limit": 200},
    )
    assert response.status_code == 200, response.text
    assert [event["key_id"] for event in response.json()["items"]] == ["1"]
    assert len(queries) == 1 and "FROM episodes" in queries[0]


def test_timeline_delete_paginates_past_other_chats_and_batches_selectors(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, memory_records,
) -> None:
    store, _ = memory_records
    _patch_timeline(monkeypatch, store)
    with store.transaction() as conn:
        conn.executemany(
            """INSERT INTO delete_operations (operation_id, mode, selector, status, created_at, summary_json)
               VALUES (?, 'source', ?, 'done', 100, '{}')""",
            [(f"op-{index:04d}", "memory:chat-2") for index in range(800)] + [("first", "memory:chat-1")],
        )
    batches = []
    query = store.query

    def track(sql: str, params: Sequence[Any]):
        if "SELECT operation_id, selector" in sql:
            batches.append(len(params))
        return query(sql, params)

    monkeypatch.setattr(store, "query", track)
    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "types": "delete", "limit": 200})
    assert response.status_code == 200, response.text
    assert [event["key_id"] for event in response.json()["items"]] == ["first"]
    assert batches == [300, 300, 201]


def test_timeline_unscoped_delete_counts_each_item_once(client: TestClient, monkeypatch, memory_records) -> None:
    store, _ = memory_records
    _patch_timeline(monkeypatch, store)
    with store.transaction() as conn:
        conn.execute(
            """INSERT INTO delete_operations (operation_id, mode, status, created_at)
               VALUES ('op', 'source', 'done', 100)"""
        )
        conn.execute(
            """INSERT INTO delete_operation_items (operation_id, item_type, item_key, created_at)
               VALUES ('op', 'paragraph', 'memory:chat-1', 100)"""
        )
    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "types": "delete"})
    assert response.status_code == 200, response.text
    assert [item["object_count"] for item in response.json()["items"]] == [1]


def test_timeline_real_store_preserves_profile_feedback_and_relation_times(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, memory_records,
) -> None:
    store, ids = memory_records
    _patch_timeline(monkeypatch, store)
    with store.transaction() as conn:
        conn.execute(
            """INSERT INTO memory_feedback_tasks
               (query_tool_id, session_id, query_timestamp, due_at, created_at, updated_at, decision_json)
               VALUES ('tool', 'chat-1', 1, 2, 1, 2, ?)""",
            (json.dumps({"profile_person_ids": ["feedback-person"]}),),
        )
        conn.execute(
            "UPDATE relations SET created_at=10, last_reinforced=20, reinforcement_count=1 WHERE hash=?",
            (ids["relation"],),
        )
        conn.executemany(
            """INSERT INTO person_profile_overrides (person_id, override_text, updated_at, source)
               VALUES (?, '覆写', 1, ?)""",
            [("override-person", "memory:chat-1"), ("other", "memory:chat-10")],
        )
    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "types": "profile"})
    assert response.status_code == 200, response.text
    assert {event["key_id"] for event in response.json()["items"]} == {"person-1", "feedback-person", "override-person"}
    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "time_start": 10, "time_end": 10})
    assert response.status_code == 200, response.text
    assert [event["key_id"] for event in response.json()["items"]] == [ids["relation"]]


@pytest.mark.parametrize("unavailable", [True, False])
def test_timeline_fails_when_metadata_query_is_unavailable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, unavailable: bool,
) -> None:
    def failed_query(sql: str, params: Sequence[Any]) -> None:
        raise RuntimeError("读取失败")

    _patch_timeline(monkeypatch, None if unavailable else SimpleNamespace(query=failed_query))
    response = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "types": "episode"})
    assert response.status_code == (503 if unavailable else 500)
    assert "detail" in response.json()


def test_compat_aggregate_route(client: TestClient, monkeypatch):
    async def fake_search(query: str, **kwargs):
        assert kwargs["mode"] == "aggregate"
        assert kwargs["respect_filter"] is False
        return MemorySearchResult(summary=f"summary:{query}", hits=[])

    monkeypatch.setattr(memory_router_module.memory_service, "search", fake_search)

    response = client.get("/api/query/aggregate", params={"query": "mai"})

    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "summary": "summary:mai",
        "hits": [],
        "filtered": False,
        "error": "",
    }


def test_auto_save_routes(client: TestClient, monkeypatch):
    async def fake_runtime_admin(*, action: str, **kwargs):
        if action == "get_config":
            return {
                "success": True,
                "auto_save": True,
                "config": {"integration": {"fuzzy_modify_candidate_limit": 33}},
            }
        if action == "set_auto_save":
            return {"success": True, "auto_save": kwargs["enabled"]}
        raise AssertionError(action)

    monkeypatch.setattr(memory_router_module.memory_service, "runtime_admin", fake_runtime_admin)

    get_response = client.get("/api/config/auto_save")
    post_response = client.post("/api/config/auto_save", json={"enabled": False})
    runtime_response = client.get("/api/webui/memory/runtime/config")

    assert get_response.status_code == 200
    assert get_response.json() == {"success": True, "auto_save": True}
    assert post_response.status_code == 200
    assert post_response.json() == {"success": True, "auto_save": False}
    assert runtime_response.status_code == 200
    assert runtime_response.json()["fuzzy_modify_candidate_limit"] == 33


def test_memory_config_routes(client: TestClient, monkeypatch):
    _patch_attrs(
        monkeypatch,
        memory_router_module.a_memorix_host_service,
        get_config_schema=lambda: {"layout": {"type": "tabs"}, "sections": {"plugin": {"fields": {}}}},
        get_config_path=lambda: memory_router_module.Path("/tmp/config/bot_config.toml"),
        get_config=lambda: {"plugin": {"enabled": True}},
        get_raw_config=lambda: "[plugin]\nenabled = true\n",
        get_raw_config_with_meta=lambda: {"config": "[plugin]\nenabled = true\n", "exists": True, "using_default": False},
    )

    schema_response = client.get("/api/webui/memory/config/schema")
    config_response = client.get("/api/webui/memory/config")
    raw_response = client.get("/api/webui/memory/config/raw")
    expected_path = memory_router_module.Path("/tmp/config/bot_config.toml").as_posix()

    assert schema_response.status_code == 200
    assert memory_router_module.Path(schema_response.json()["path"]).as_posix() == expected_path
    assert schema_response.json()["schema"]["layout"]["type"] == "tabs"

    assert config_response.status_code == 200
    assert config_response.json()["success"] is True
    assert config_response.json()["config"] == {"plugin": {"enabled": True}}
    assert memory_router_module.Path(config_response.json()["path"]).as_posix() == expected_path

    assert raw_response.status_code == 200
    assert raw_response.json()["success"] is True
    assert raw_response.json()["config"] == "[plugin]\nenabled = true\n"
    assert memory_router_module.Path(raw_response.json()["path"]).as_posix() == expected_path


def test_memory_config_raw_returns_default_template_when_file_missing(client: TestClient, monkeypatch):
    _patch_attrs(
        monkeypatch,
        memory_router_module.a_memorix_host_service,
        get_config_path=lambda: memory_router_module.Path("/tmp/config/bot_config.toml"),
        get_raw_config_with_meta=lambda: {"config": "[plugin]\nenabled = true\n", "exists": False, "using_default": True},
    )

    response = client.get("/api/webui/memory/config/raw")

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["config"] == "[plugin]\nenabled = true\n"
    assert response.json()["exists"] is False
    assert response.json()["using_default"] is True


def test_memory_config_update_routes(client: TestClient, monkeypatch):
    async def fake_update_config(config):
        assert config == {"plugin": {"enabled": False}}
        return {"success": True, "config_path": "config/bot_config.toml"}

    async def fake_update_raw(raw_config):
        assert raw_config == "[plugin]\nenabled = false\n"
        return {"success": True, "config_path": "config/bot_config.toml"}

    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "update_config", fake_update_config)
    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "update_raw_config", fake_update_raw)

    config_response = client.put("/api/webui/memory/config", json={"config": {"plugin": {"enabled": False}}})
    raw_response = client.put("/api/webui/memory/config/raw", json={"config": "[plugin]\nenabled = false\n"})

    assert config_response.status_code == 200
    assert config_response.json() == {"success": True, "config_path": "config/bot_config.toml"}

    assert raw_response.status_code == 200
    assert raw_response.json() == {"success": True, "config_path": "config/bot_config.toml"}


@pytest.mark.parametrize(
    ("path", "payload", "method_name", "expected_arg"),
    [
        ("/api/webui/memory/config", {"config": {"memory": {"half_life_hours": 0}}}, "update_config", {"memory": {"half_life_hours": 0}}),
        ("/api/webui/memory/config/raw", {"config": "[a_memorix.memory]\nhalf_life_hours = 0\n"}, "update_raw_config", "[a_memorix.memory]\nhalf_life_hours = 0\n"),
    ],
)
def test_memory_config_rejects_invalid_semantic_value(client, monkeypatch, path, payload, method_name, expected_arg):
    async def fail(arg):
        assert arg == expected_arg
        raise ValueError("half_life_hours 必须大于等于 0.1")

    monkeypatch.setattr(memory_router_module.a_memorix_host_service, method_name, fail)
    response = client.put(path, json=payload)
    assert response.status_code == 400
    assert response.json()["detail"] == "配置数据验证失败: half_life_hours 必须大于等于 0.1"


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/api/webui/memory/config", {"config": {"plugin": {"enabled": False}}}),
        ("/api/webui/memory/config/raw", {"config": "[a_memorix.plugin]\nenabled = false\n"}),
    ],
)
def test_memory_config_update_reports_reload_failure(client: TestClient, monkeypatch, path: str, payload):
    async def fail_update(*args, **kwargs):
        raise RuntimeError("A_Memorix 配置重载失败，已恢复写入前的配置")

    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "update_config", fail_update)
    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "update_raw_config", fail_update)

    response = client.put(path, json=payload)

    assert response.status_code == 500
    assert response.json()["detail"] == "A_Memorix 配置重载失败，已恢复写入前的配置"


def test_memory_config_raw_rejects_invalid_toml(client: TestClient):
    response = client.put("/api/webui/memory/config/raw", json={"config": "[plugin\nenabled = true"})

    assert response.status_code == 400
    assert "TOML 格式错误" in response.json()["detail"]


def test_recycle_bin_route(client: TestClient, monkeypatch):
    async def fake_get_recycle_bin(*, limit: int):
        return {"success": True, "items": [{"hash": "deadbeef"}], "count": 1, "limit": limit}

    monkeypatch.setattr(memory_router_module.memory_service, "get_recycle_bin", fake_get_recycle_bin)

    response = client.get("/api/memory/recycle_bin", params={"limit": 10})

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["count"] == 1
    assert response.json()["limit"] == 10


def test_import_guide_route(client: TestClient, monkeypatch):
    async def fake_import_admin(*, action: str, **kwargs):
        assert kwargs == {}
        if action == "get_guide":
            return {"success": True}
        if action == "get_settings":
            return {"success": True, "settings": {"path_aliases": {"raw": "/tmp/raw"}}}
        raise AssertionError(action)

    monkeypatch.setattr(memory_router_module.memory_service, "import_admin", fake_import_admin)

    response = client.get("/api/webui/memory/import/guide")

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["source"] == "local"
    assert "长期记忆导入说明" in response.json()["content"]


@pytest.mark.parametrize("nested", [True, False])
def test_import_upload_route(client: TestClient, monkeypatch, tmp_path, nested: bool):
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path)
    monkeypatch.setattr(
        memory_router_module._chat_manager,
        "get_existing_session_by_session_id",
        lambda chat_id: SimpleNamespace(session_id=chat_id) if chat_id == "session-1" else None,
    )

    async def fake_import_admin(*, action: str, **kwargs):
        assert action == "create_upload"
        assert kwargs["chat_id"] == "session-1"
        staged_files = kwargs["staged_files"]
        assert len(staged_files) == 1
        assert staged_files[0]["filename"] == "demo.txt"
        assert memory_router_module.Path(staged_files[0]["staged_path"]).exists()
        return {"success": True, "task_id": "task-1"}

    monkeypatch.setattr(memory_router_module.memory_service, "import_admin", fake_import_admin)

    payload = {"source": "upload", "chat_id": "session-1"}
    response = client.post(
        "/api/import/upload",
        data={"payload_json": json.dumps({"payload": payload} if nested else payload)},
        files=[("files", ("demo.txt", b"hello world", "text/plain"))],
    )

    assert response.status_code == 200
    assert response.json() == {"success": True, "task_id": "task-1"}
    assert list(tmp_path.iterdir()) == []


def test_import_upload_route_uses_runtime_import_staging(client: TestClient, monkeypatch, tmp_path):
    data_dir = tmp_path / "a-memorix"
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", None)
    monkeypatch.setattr(
        memory_router_module.a_memorix_host_service,
        "get_runtime_data_dir",
        lambda: data_dir,
    )
    monkeypatch.setattr(
        memory_router_module._chat_manager,
        "get_existing_session_by_session_id",
        lambda chat_id: SimpleNamespace(session_id=chat_id),
    )

    async def fake_import_admin(*, action: str, **kwargs):
        assert action == "create_upload"
        staged_path = memory_router_module.Path(kwargs["staged_files"][0]["staged_path"])
        assert staged_path.is_relative_to(data_dir / "imports" / "staging")
        assert staged_path.is_file()
        return {"success": True, "task_id": "task-runtime-staging"}

    monkeypatch.setattr(memory_router_module.memory_service, "import_admin", fake_import_admin)

    response = client.post(
        "/api/import/upload",
        data={"payload_json": "{\"chat_id\": \"session-1\"}"},
        files=[("files", ("demo.txt", b"hello world", "text/plain"))],
    )

    assert response.status_code == 200
    assert response.json() == {"success": True, "task_id": "task-runtime-staging"}
    assert list((data_dir / "imports" / "staging").iterdir()) == []


@pytest.mark.parametrize(
    ("payload_json", "field"),
    [
        ('{"chat_id":"session-1",}', "payload_json"),
        ('["session-1"]', "payload_json"),
        ("null", "payload_json"),
        ('{"payload":[]}', "payload 必须为对象"),
        ('{"chat_id":false}', "chat_id"),
    ],
)
def test_import_upload_rejects_invalid_payload_before_staging(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload_json: str, field: str,
) -> None:
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path / "staging")
    spy = _patch_admin(monkeypatch, "import_admin", [{"success": True}])

    response = client.post(
        "/api/webui/memory/import/upload",
        data={"payload_json": payload_json},
        files={"files": ("demo.txt", b"hello world", "text/plain")},
    )

    assert response.status_code == 400
    assert field in response.json()["detail"]
    assert spy.calls == []
    assert not (tmp_path / "staging").exists()


def test_import_cleanup_error_preserves_submitted_task(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    def fail_cleanup(path: Path) -> None:
        raise PermissionError(path)

    errors: list[str] = []
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path)
    monkeypatch.setattr(memory_router_module, "shutil", SimpleNamespace(rmtree=fail_cleanup))
    monkeypatch.setattr(memory_router_module, "logger", SimpleNamespace(exception=errors.append))
    result = {"success": True, "task_id": "task-already-submitted"}
    spy = _patch_admin(monkeypatch, "import_admin", [result])

    response = client.post("/api/import/upload", files={"files": ("demo.txt", b"hello", "text/plain")})

    assert response.json() == result
    assert len(spy.calls) == 1
    assert "chat_id" not in spy.calls[0][1]
    assert len(errors) == 1 and str(tmp_path) in errors[0]


def test_import_upload_route_rejects_unknown_chat_id(client: TestClient, monkeypatch, tmp_path):
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path)
    monkeypatch.setattr(memory_router_module._chat_manager, "get_existing_session_by_session_id", lambda chat_id: None)
    monkeypatch.setattr(
        memory_router_module,
        "get_db_session",
        lambda: pytest.fail("聊天流归属由 ChatManager 判定"),
    )

    response = client.post(
        "/api/import/upload",
        data={"payload_json": "{\"chat_id\": \"missing-session\"}"},
        files=[("files", ("demo.txt", b"hello world", "text/plain"))],
    )

    assert response.status_code == 400
    assert "聊天流不存在" in response.json()["detail"]
    assert list(tmp_path.iterdir()) == []


def test_import_propagates_chat_lookup_error(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_lookup(chat_id: str) -> None:
        raise RuntimeError("会话存储不可用")

    monkeypatch.setattr(memory_router_module._chat_manager, "get_existing_session_by_session_id", fail_lookup)
    monkeypatch.setattr(memory_router_module, "get_db_session", lambda: pytest.fail("不能绕过 ChatManager 重查"))
    spy = _patch_admin(monkeypatch, "import_admin", [{"success": True}])
    with pytest.raises(RuntimeError, match="会话存储不可用"):
        client.post("/api/webui/memory/import/paste", json={"chat_id": "session-1"})
    assert spy.calls == []


def test_memory_bundle_import_route_uses_real_chat_and_cleans_staging(
    client: TestClient,
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path)
    monkeypatch.setattr(
        memory_router_module._chat_manager,
        "get_existing_session_by_session_id",
        lambda chat_id: SimpleNamespace(session_id=chat_id) if chat_id == "session-1" else None,
    )

    async def fake_bundle_admin(*, action: str, **kwargs):
        assert action == "import"
        assert kwargs["scope_type"] == "chat"
        assert kwargs["chat_id"] == "session-1"
        assert Path(kwargs["path"]).is_file()
        assert Path(kwargs["path"]).suffix == ".amembundle"
        return {"success": True, "installation_id": "install-1"}

    monkeypatch.setattr(memory_router_module.memory_service, "bundle_admin", fake_bundle_admin)

    response = client.post(
        "/api/webui/memory/bundles/import",
        data={"payload_json": '{"scope_type":"chat","chat_id":"session-1"}'},
        files={"file": ("demo.amembundle", b"bundle", "application/zip")},
    )

    assert response.status_code == 200
    assert response.json()["installation_id"] == "install-1"
    assert list(tmp_path.iterdir()) == []


def test_memory_bundle_download_route_returns_registered_file(client: TestClient, monkeypatch, tmp_path: Path):
    bundle_path = tmp_path / "demo.amembundle"
    bundle_path.write_bytes(b"bundle-content")

    async def fake_bundle_admin(*, action: str, **kwargs):
        assert action == "resolve_file"
        assert kwargs == {"file_name": "demo.amembundle"}
        return {"success": True, "path": str(bundle_path), "file_name": bundle_path.name}

    monkeypatch.setattr(memory_router_module.memory_service, "bundle_admin", fake_bundle_admin)

    response = client.get("/api/webui/memory/bundles/download/demo.amembundle")

    assert response.status_code == 200
    assert response.content == b"bundle-content"
    assert "demo.amembundle" in response.headers["content-disposition"]


def test_import_chat_targets_route(client: TestClient, monkeypatch):
    chat_session = _chat_session(
        session_id="session-1", group_id="10001", group_name="测试群", user_id="20002",
        account_id="bot-1", scope="default", last_active_timestamp=None,
    )
    monkeypatch.setattr(memory_router_module._chat_manager, "get_session_name", lambda chat_id: "")
    monkeypatch.setattr(memory_router_module, "batch_latest_message_identities", lambda session_ids, db_session: {})
    monkeypatch.setattr(
        memory_router_module,
        "get_db_session",
        lambda: _FakeDbContext(
            SimpleNamespace(exec=lambda statement: SimpleNamespace(all=lambda: [chat_session], first=lambda: None))
        ),
    )

    response = client.get("/api/webui/memory/import/chat-targets")

    assert response.status_code == 200, response.json()
    assert response.json()["success"] is True
    assert response.json()["data"][0]["chat_id"] == "session-1"
    assert response.json()["data"][0]["chat_name"] == "测试群"
    assert response.json()["data"][0]["platform"] == "qq"
    assert response.json()["data"][0]["group_id"] == "10001"
    assert response.json()["data"][0]["user_id"] == "20002"
    assert response.json()["data"][0]["account_id"] == "bot-1"
    assert response.json()["data"][0]["scope"] == "default"


def test_memory_chat_name_ignores_private_latest_message_identity(monkeypatch):
    chat_session = SimpleNamespace(
        session_id="group-session",
        group_id="571780722",
        group_name="麦麦脑电图｜技术交流群｜部署/配置",
        user_id=None,
        user_nickname=None,
        user_cardname=None,
    )
    latest_messages = {
        "group-session": {
            "group_id": None,
            "group_name": None,
            "user_id": "2814567326",
            "user_nickname": "麦麦",
            "user_cardname": None,
        }
    }
    monkeypatch.setattr(memory_router_module._chat_manager, "get_session_name", lambda chat_id: "")

    assert (
        memory_router_module._get_chat_name(cast(ChatSession, chat_session), latest_messages)
        == "麦麦脑电图｜技术交流群｜部署/配置"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/webui/memory/episodes/process-pending",
        "/api/episodes/process_pending",
    ],
)
def test_episode_process_pending_route(client: TestClient, monkeypatch, path: str):
    result = {"success": True, "processed": 3}
    spy = _patch_admin(monkeypatch, "episode_admin", [result])
    response = client.post(path, json={"limit": 7, "max_retry": 4})
    assert response.status_code == 200
    assert response.json() == result
    assert spy.calls == [("process_sources", {"limit": 7, "max_retry": 4})]


@pytest.mark.parametrize(
    ("path", "method", "dry_run"),
    [
        ("/api/webui/memory/episodes/migration-backfill", "get", True),
        ("/api/webui/memory/episodes/migration-backfill/discard", "post", False),
        ("/api/episodes/migration_backfill", "get", True),
        ("/api/episodes/migration_backfill/discard", "post", False),
    ],
)
def test_episode_migration_backfill_route(client: TestClient, monkeypatch, path: str, method: str, dry_run: bool):
    spy = _patch_admin(monkeypatch, "episode_admin", [{"success": True, "candidates": 2, "discarded": 0 if dry_run else 2}])
    response = getattr(client, method)(path)
    assert response.status_code == 200
    assert response.json()["discarded"] == (0 if dry_run else 2)
    assert spy.calls == [("discard_migration_backfill", {"dry_run": dry_run})]


@pytest.mark.parametrize(
    "path",
    [
        "/api/webui/memory/episodes/process-pending",
        "/api/episodes/process_pending",
    ],
)
def test_episode_process_pending_route_rejects_zero_attempt_budget(client: TestClient, monkeypatch, path: str):
    spy = _patch_admin(monkeypatch, "episode_admin", [{"success": True}])
    response = client.post(path, json={"limit": 7, "max_retry": 0})
    assert response.status_code == 422
    assert spy.calls == []


def test_import_list_route_includes_settings(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "import_admin", [
        {"success": True, "items": [{"task_id": "task-1"}]},
        {"success": True, "settings": {"path_aliases": {"lpmm": "/tmp/lpmm"}}},
    ])
    response = client.get("/api/webui/memory/import/tasks", params={"limit": 9})
    assert response.status_code == 200
    assert response.json()["items"] == [{"task_id": "task-1"}]
    assert response.json()["settings"] == {"path_aliases": {"lpmm": "/tmp/lpmm"}}
    assert spy.calls == [("list", {"limit": 9}), ("get_settings", {})]


def test_tuning_profile_route_backfills_settings(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "tuning_admin", [
        {"success": True, "profile": {"retrieval": {"top_k": 8}}},
        {"success": True, "settings": {"profiles": ["default"]}},
    ])
    response = client.get("/api/webui/memory/retrieval_tuning/profile")
    assert response.status_code == 200
    assert response.json()["profile"] == {"retrieval": {"top_k": 8}}
    assert response.json()["settings"] == {"profiles": ["default"]}
    assert spy.calls == [("get_profile", {}), ("get_settings", {})]


def test_tuning_report_route_flattens_report_payload(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "tuning_admin", [{
        "success": True,
        "report": {"format": "json", "content": "{\"ok\": true}", "path": "/tmp/report.json"},
    }])
    response = client.get("/api/webui/memory/retrieval_tuning/tasks/task-1/report", params={"format": "json"})
    assert response.status_code == 200
    assert response.json() == {"success": True, "format": "json", "content": "{\"ok\": true}", "path": "/tmp/report.json", "error": ""}
    assert spy.calls == [("get_report", {"task_id": "task-1", "format": "json"})]


def test_tuning_apply_best_defaults_to_runtime_only(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "tuning_admin", [{"success": True, "applied": {"retrieval": {"top_k_final": 8}}, "runtime_rebuilt": True}])
    response = client.post("/api/webui/memory/retrieval_tuning/tasks/task-1/apply-best")
    assert response.status_code == 200
    assert response.json()["persisted"] is False
    assert spy.calls == [("apply_best", {"task_id": "task-1", "validate": True})]


def test_tuning_apply_best_persists_when_requested(client: TestClient, monkeypatch):
    calls = []

    async def fake_tuning_admin(*, action: str, **kwargs):
        calls.append((action, kwargs))
        return {"success": True, "applied": {"retrieval": {"top_k_final": 8}}, "runtime_rebuilt": True}

    async def fake_runtime_admin(*, action: str, **kwargs):
        calls.append((action, kwargs))
        return {"success": True, "config": {"retrieval": {"top_k_final": 8}}}

    async def fake_update_config(config):
        calls.append(("update_config", config))
        return {"success": True, "path": "bot_config.toml"}

    monkeypatch.setattr(memory_router_module.memory_service, "tuning_admin", fake_tuning_admin)
    monkeypatch.setattr(memory_router_module.memory_service, "runtime_admin", fake_runtime_admin)
    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "update_config", fake_update_config)

    response = client.post(
        "/api/webui/memory/retrieval_tuning/tasks/task-1/apply-best",
        json={"persist": True, "validate": False},
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["persisted"] is True
    assert payload["persist_result"] == {"success": True, "path": "bot_config.toml"}
    assert calls == [
        ("apply_best", {"task_id": "task-1", "validate": False}),
        ("get_config", {}),
        ("update_config", {"retrieval": {"top_k_final": 8}}),
    ]


def test_tuning_apply_best_reports_persist_error(client: TestClient, monkeypatch):
    async def fake_tuning_admin(*, action: str, **kwargs):
        return {"success": True, "applied": {"retrieval": {"top_k_final": 8}}, "runtime_rebuilt": True}

    async def fake_runtime_admin(*, action: str, **kwargs):
        return {"success": True, "config": {"retrieval": {"top_k_final": 8}}}

    async def fake_update_config(config):
        raise OSError("write denied")

    monkeypatch.setattr(memory_router_module.memory_service, "tuning_admin", fake_tuning_admin)
    monkeypatch.setattr(memory_router_module.memory_service, "runtime_admin", fake_runtime_admin)
    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "update_config", fake_update_config)

    response = client.post(
        "/api/webui/memory/retrieval_tuning/tasks/task-1/apply-best",
        json={"persist": True},
    )

    payload = response.json()
    assert response.status_code == 200
    assert payload["success"] is True
    assert payload["persisted"] is False
    assert payload["persist_error"] == "persist_failed: write denied"


def test_sources_route(client: TestClient, monkeypatch):
    spy = _patch_admin(monkeypatch, "source_admin", [{"success": True, "items": [{"source": "demo", "count": 2}], "count": 1}])
    response = client.get("/api/webui/memory/sources")
    assert spy.calls == [("list", {})]

    assert response.status_code == 200
    assert response.json()["items"] == [{
        "source": "demo",
        "count": 2,
        "paragraph_count": 2,
        "source_kind": "",
        "chat_id": "",
        "chat_name": "",
        "person_id": "",
        "person_name": "",
    }]


def test_memory_correction_preview_forwards_selected_targets(client: TestClient, monkeypatch):
    captured = {}

    async def preview(**kwargs):
        captured.update(kwargs)
        return {"success": True, "plan_id": "selected-plan"}

    monkeypatch.setattr(memory_router_module.memory_service, "memory_correction_admin", preview)
    targets = [{"type": "paragraph", "id": "paragraph-1"}, {"type": "relation", "id": "relation-1"}]
    response = client.post("/api/webui/memory/corrections/preview", json={
        "request_text": "修正所选记忆", "scope": "memory", "targets": targets,
    })
    assert response.status_code == 200
    assert captured["targets"] == targets
    for invalid in ([], [{"type": "entity", "id": "entity-1"}], [{"type": "paragraph", "id": ""}]):
        response = client.post("/api/webui/memory/corrections/preview", json={
            "request_text": "修正所选记忆", "scope": "memory", "targets": invalid,
        })
        assert response.status_code == 422


def test_memory_correction_preview_resolves_fuzzy_chat_id(client: TestClient, monkeypatch):
    chat_session = _chat_session(
        session_id="session-1", group_id="10001", group_name="测试群", user_id=None,
        account_id="bot-1", scope="group", last_active_timestamp=None, created_timestamp=None,
    )
    message = SimpleNamespace(
        session_id="session-1", group_id="10001", group_name="测试群",
        user_id=None, user_cardname=None, user_nickname=None,
    )

    class _FakeExecResult:
        def __init__(self, rows):
            self.rows = rows

        def all(self):
            return self.rows

        def first(self):
            return None

    class _FakeSession:
        def __init__(self):
            self.exec_count = 0

        def exec(self, statement):
            self.exec_count += 1
            return _FakeExecResult([chat_session] if self.exec_count == 1 else [message])

    spy = _patch_admin(monkeypatch, "memory_correction_admin", [{"success": True, "plan": {"plan_id": "corr-1"}}])
    monkeypatch.setattr(memory_router_module._chat_manager, "get_existing_session_by_session_id", lambda chat_id: None)
    monkeypatch.setattr(memory_router_module, "batch_latest_message_identities", lambda session_ids, db_session: {})
    monkeypatch.setattr(memory_router_module._chat_manager, "get_session_name", lambda chat_id: "测试群")
    monkeypatch.setattr(memory_router_module, "get_db_session", lambda: _FakeDbContext(_FakeSession()))

    response = client.post(
        "/api/webui/memory/corrections/preview",
        json={"request_text": "只检索测试群里的旧记忆", "scope": "memory", "chat_id": "测试群"},
    )
    assert response.status_code == 200
    assert response.json()["plan"]["plan_id"] == "corr-1"
    assert spy.calls[0][0] == "preview"
    assert spy.calls[0][1]["chat_id"] == "session-1"


@pytest.mark.parametrize(
    "case",
    ["overrides", "identity", "person", "card", "card_shape", "aliases", "same_alias", "same_card"],
)
def test_profile_query_requires_unique_alias_across_sources(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    def query(sql: str, params: Sequence[Any]):
        if "person_profile_alias_overrides" in sql:
            if case == "overrides":
                raise RuntimeError("人工别名读取失败")
            rows = [{"person_id": "person-1", "aliases_json": '["可儿"]'}]
            if case == "aliases":
                rows.append({"person_id": "person-2", "aliases_json": '["可儿",]'})
            return rows
        assert "person_identity_aliases" in sql
        if case == "identity":
            raise RuntimeError("身份别名读取失败")
        if case == "same_alias":
            return [{"person_id": "person-2", "alias": "可儿"}]
        return []

    def read_people(statement: Any):
        if case == "person":
            raise RuntimeError("人物档案读取失败")
        if case == "card":
            return [("person-2", "乙", "乙", '[{"group_cardname":"可儿",]')]
        if case == "card_shape":
            return [("person-2", "乙", "乙", '[{"group_cardname":"可儿"}]')]
        if case == "same_card":
            return [("person-2", "乙", "乙", '[{"group_id":"1","group_cardname":"可儿"}]')]
        return []

    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: SimpleNamespace(query=query))
    monkeypatch.setattr(
        memory_router_module, "get_db_session", lambda auto_commit: _FakeDbContext(SimpleNamespace(exec=read_people)),
    )
    spy = _patch_admin(monkeypatch, "profile_admin", [{"success": True}])
    response = client.get("/api/webui/memory/profiles/query", params={"person_keyword": "可儿"})
    if case in ("same_alias", "same_card"):
        assert response.status_code == 200
        assert spy.calls[0][1]["person_id"] == ""
    else:
        assert response.status_code == 500
        assert spy.calls == []


def test_webui_memory_profile_search_and_query_support_alias_overrides_and_ranking(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    store = MetadataStore(data_dir=tmp_path / "profile-alias-overrides")
    store.connect()
    try:
        connection = store.get_connection()
        now = 1_725_000_000.0
        for pid, text, ts in (
            ("person-exact-alias", "平时喜欢画画", now + 1),
            ("person-prefix", "日常潜水", now + 20),
            ("person-substring", "群里活跃", now + 50),
            ("person-mention", "经常和可儿一起打游戏", now + 100),
        ):
            connection.execute(
                """
                INSERT INTO person_profile_snapshots (
                    person_id, profile_version, profile_text, evidence_ids_json,
                    fact_claim_ids_json, updated_at, source_note
                ) VALUES (?, 1, ?, '[]', '[]', ?, 'seed')
                """,
                (pid, text, ts),
            )
        connection.commit()

        store.set_person_profile_alias_override(
            person_id="person-exact-alias",
            aliases=["可儿", "KeEr"],
            updated_by="webui",
        )

        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)
        people_rows = [
            ("person-exact-alias", "某群友", "画师A", "[]"),
            ("person-prefix", "可儿酱", "", "[]"),
            ("person-substring", "路人乙", "", '[{"group_id":"g1","group_cardname":"群可儿"}]'),
            ("person-mention", "路人丙", "", "[]"),
        ]

        class _FakePeopleSession:
            def exec(self, statement):
                statement_text = str(statement)
                if "IN" in statement_text:
                    # 按 sqlmodel IN 查询时返回全部样例，由 _iter_person_identities 过滤归集
                    return people_rows
                return people_rows

        monkeypatch.setattr(
            memory_router_module,
            "get_db_session",
            lambda auto_commit=False: _FakeDbContext(_FakePeopleSession()),
        )

        search_resp = client.get("/api/webui/memory/profiles/search", params={"person_keyword": "可儿"})
        assert search_resp.status_code == 200
        assert [item["person_id"] for item in search_resp.json()["items"]] == [
            "person-exact-alias",
            "person-prefix",
            "person-substring",
            "person-mention",
        ]

        spy = _patch_admin(
            monkeypatch,
            "profile_admin",
            [{"success": True, "person_id": "person-exact-alias", "profile_text": "平时喜欢画画"}],
        )
        query_resp = client.get("/api/webui/memory/profiles/query", params={"person_keyword": "可儿"})
        assert query_resp.status_code == 200
        assert spy.calls[0][0] == "query"
        assert spy.calls[0][1]["person_id"] == "person-exact-alias"

        # Ambiguous exact alias across two people must not claim an arbitrary person_id.
        store.set_person_profile_alias_override(
            person_id="person-substring",
            aliases=["可儿"],
            updated_by="webui",
        )
        spy_ambiguous = _patch_admin(
            monkeypatch,
            "profile_admin",
            [{"success": False, "error": "person_id 无效，且未能通过别名解析"}],
        )
        ambiguous_resp = client.get("/api/webui/memory/profiles/query", params={"person_keyword": "可儿"})
        assert ambiguous_resp.status_code == 200
        assert spy_ambiguous.calls[0][1]["person_id"] == ""
    finally:
        store.close()


def test_timeline_skips_other_chat_delete_items_and_scans_bounded_batches(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    memory_records,
) -> None:
    store, _ = memory_records
    _patch_timeline(monkeypatch, store)
    with store.transaction() as conn:
        conn.executemany(
            """INSERT INTO delete_operations (operation_id, mode, selector, status, created_at, summary_json)
               VALUES (?, 'source', ?, 'done', ?, ?)""",
            [
                ("op-other-summary", "ignored", 300.0, '{"sources":["memory:chat-2"]}'),
                ("op-other-selector", "memory:chat-2", 250.0, "{}"),
                ("op-other-2", "memory:chat-3", 240.0, "{}"),
                ("op-other-3", "memory:chat-4", 230.0, "{}"),
                ("op-mixed-empty-summary", "memory:chat-1", 150.0, '{"sources":["memory:chat-2", ""]}'),
                ("op-mine-old", "memory:chat-1", 100.0, "{}"),
            ],
        )

    queries: list[str] = []
    orig_query = store.query

    def track(sql: str, params: Sequence[Any]):
        queries.append(sql)
        return orig_query(sql, params)

    monkeypatch.setattr(store, "query", track)
    monkeypatch.setattr(memory_router_module, "_DELETE_TIMELINE_SCAN_BATCH_SIZE", 2)

    unbounded = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "types": "delete", "limit": 2})
    assert unbounded.status_code == 200, unbounded.text
    # 即使前几批全是他群操作，仍按游标分批扫完并命中本群旧操作，且混合/空来源 summary 不会被跳过、他群行不查 delete_operation_items。
    assert [item["key_id"] for item in unbounded.json()["items"]] == ["op-mixed-empty-summary", "op-mine-old"]
    delete_batch_queries = [sql for sql in queries if "FROM (SELECT operation_id" in sql and "delete_operations" in sql]
    assert len(delete_batch_queries) == 3
    assert not any("FROM delete_operation_items" in sql for sql in queries)

    queries.clear()
    bounded = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-1", "types": "delete", "time_start": 50.0, "time_end": 120.0, "limit": 10},
    )
    assert bounded.status_code == 200, bounded.text
    assert [item["key_id"] for item in bounded.json()["items"]] == ["op-mine-old"]
    assert not any("FROM delete_operation_items" in sql for sql in queries)


def test_summary_belongs_to_other_chats_rejects_empty_and_mixed_sources() -> None:
    assert memory_router_module._summary_belongs_to_other_chats({"sources": ["memory:chat-2"]}, "chat-1") is True
    assert memory_router_module._summary_belongs_to_other_chats({"sources": ["memory:chat-2", ""]}, "chat-1") is False
    assert memory_router_module._summary_belongs_to_other_chats({"sources": ["memory:chat-2", None]}, "chat-1") is False
    assert memory_router_module._summary_belongs_to_other_chats({"sources": ["memory:chat-2"], "source": ""}, "chat-1") is False
    assert memory_router_module._summary_belongs_to_other_chats({"sources": ["memory:chat-2", "global"]}, "chat-1") is False
    assert memory_router_module._summary_belongs_to_other_chats({"sources": ["memory:chat-2", "memory:chat-1"]}, "chat-1") is False
    assert memory_router_module._summary_belongs_to_other_chats({}, "chat-1") is False


def test_timeline_caches_target_paragraph_hashes_across_profile_and_relations(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    memory_records,
) -> None:
    store, ids = memory_records
    _patch_timeline(monkeypatch, store)
    with store.transaction() as conn:
        conn.execute(
            """INSERT INTO person_profile_snapshots (
                person_id, profile_version, profile_text, aliases_json, relation_edges_json,
                vector_evidence_json, evidence_ids_json, fact_claim_ids_json, updated_at, source_note
            ) VALUES ('person-profile', 1, '测试画像', '[]', '[]', '[]', ?, '[]', 200.0, 'seed')""",
            (json.dumps([ids["paragraph"]]),),
        )

    queries: list[str] = []
    orig_query = store.query

    def track(sql: str, params: Sequence[Any]):
        queries.append(sql)
        return orig_query(sql, params)

    monkeypatch.setattr(store, "query", track)

    response = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-1", "types": "profile_updated,relation_reinforced"},
    )
    assert response.status_code == 200, response.text
    paragraph_like_scans = [sql for sql in queries if "CAST(metadata AS TEXT) LIKE" in sql]
    # 同一请求内 profile 与 maintenance 共用缓存的目标段落哈希，只做 1 次段落 LIKE 扫描
    assert len(paragraph_like_scans) == 1

    queries.clear()
    _patch_timeline(monkeypatch, store, session=_chat_session(session_id="chat-no-data"))
    empty_chat_resp = client.get(
        "/api/webui/memory/timeline",
        params={"chat_id": "chat-no-data", "types": "profile_updated,relation_reinforced"},
    )
    assert empty_chat_resp.status_code == 200, empty_chat_resp.text
    # 无目标段落时，profile 与 relations 查询直接短路跳过
    assert not any("person_profile_snapshots" in sql for sql in queries)
    assert not any("FROM relations" in sql for sql in queries)


def test_ensure_timeline_indexes_tracks_per_store_and_guards_closed_store(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store_a = MetadataStore(data_dir=tmp_path / "store-a")
    store_b = MetadataStore(data_dir=tmp_path / "store-b")
    store_a.connect()
    store_b.connect()
    try:
        txn_counts = {"a": 0, "b": 0}
        orig_txn_a = store_a.transaction
        orig_txn_b = store_b.transaction

        def spy_txn_a():
            txn_counts["a"] += 1
            return orig_txn_a()

        def spy_txn_b():
            txn_counts["b"] += 1
            return orig_txn_b()

        monkeypatch.setattr(store_a, "transaction", spy_txn_a)
        monkeypatch.setattr(store_b, "transaction", spy_txn_b)
        monkeypatch.setattr(memory_router_module, "_TIMELINE_INDEXES_READY", False)

        current_store: list[Any] = [store_a]
        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: current_store[0])

        memory_router_module._ensure_timeline_indexes()
        assert txn_counts["a"] == 1
        memory_router_module._ensure_timeline_indexes()
        assert txn_counts["a"] == 1

        # 切换到另一个 store_b 时不能因全局布尔标记而跳过建索引
        current_store[0] = store_b
        memory_router_module._ensure_timeline_indexes()
        assert txn_counts["b"] == 1

        # 关库后查询时间线明确返回 503，而不是抛未捕获连接异常
        store_b.close()
        _patch_timeline(monkeypatch, store_b)
        closed_resp = client.get("/api/webui/memory/timeline", params={"chat_id": "chat-1", "types": "episode"})
        assert closed_resp.status_code == 503
    finally:
        store_a.close()
        store_b.close()


def test_stage_upload_files_enforces_size_limit_and_cleans_staging(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path)
    monkeypatch.setattr(memory_router_module, "_import_upload_limits", lambda: (10, 5, 10))
    spy = _patch_admin(monkeypatch, "import_admin", [{"success": True}])

    oversized_resp = client.post(
        "/api/webui/memory/import/upload",
        data={"payload_json": "{}"},
        files=[("files", ("big.txt", b"0123456789", "text/plain"))],
    )
    assert oversized_resp.status_code == 413
    assert list(tmp_path.iterdir()) == []
    assert spy.calls == []


def test_memory_records_search_slices_before_decorating_origins(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = MetadataStore(data_dir=tmp_path / "records-slice")
    store.connect()
    try:
        conn = store.get_connection()
        conn.executemany(
            """
            INSERT INTO paragraphs (hash, content, source, knowledge_type, word_count, created_at, updated_at, is_deleted)
            VALUES (?, ?, ?, 'mixed', 3, ?, ?, 0)
            """,
            [(f"p-{idx}", f"段落 {idx}", f"chat_summary:chat-{idx}", 100.0 + idx, 100.0 + idx) for idx in range(5)],
        )
        conn.execute(
            "INSERT INTO entities (hash, name, appearance_count, created_at, is_deleted) VALUES ('e-1', '测试实体', 2, 105.0, 0)"
        )
        conn.executemany(
            "INSERT INTO paragraph_entities (paragraph_hash, entity_hash) VALUES (?, 'e-1')",
            [("p-0",), ("p-1",)],
        )
        conn.commit()
        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)

        decorated_batches: list[int] = []
        orig_decorate = memory_router_module._decorate_record_origins

        def track_decorate(rows):
            decorated_batches.append(len(rows))
            return orig_decorate(rows)

        monkeypatch.setattr(memory_router_module, "_decorate_record_origins", track_decorate)
        monkeypatch.setattr(
            memory_router_module,
            "_resolve_source_chat_names",
            lambda chat_ids: {cid: f"群-{cid}" for cid in chat_ids},
        )

        resp = client.get("/api/webui/memory/records/search", params={"types": "paragraph", "limit": 2})
        assert resp.status_code == 200, resp.text
        assert [item["id"] for item in resp.json()["items"]] == ["p-4", "p-3"]
        assert decorated_batches == [2]

        detail_resp = client.get("/api/webui/memory/records/entity/e-1")
        assert detail_resp.status_code == 200, detail_resp.text
        detail_payload = detail_resp.json()
        assert detail_payload["record"]["metadata"]["active_evidence_count"] == 2
        assert detail_payload["related"]["entities"][0]["metadata"]["active_evidence_count"] == 2
        assert len(detail_payload["related"]["paragraphs"]) == 2
    finally:
        store.close()


def test_import_guide_preserves_backend_failure(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_admin(monkeypatch, "import_admin", [{"success": False, "error": "guide unavailable"}])
    response = client.get("/api/webui/memory/import/guide")
    assert response.status_code == 200
    assert response.json() == {"success": False, "error": "guide unavailable"}


def test_profile_search_supports_non_ascii_casefold_and_chunks_identity_queries(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = MetadataStore(data_dir=tmp_path / "profile-non-ascii")
    store.connect()
    try:
        conn = store.get_connection()
        conn.execute(
            """
            INSERT INTO person_profile_snapshots (
                person_id, profile_version, profile_text, evidence_ids_json,
                fact_claim_ids_json, updated_at, source_note
            ) VALUES ('p-cafe', 1, '常去 CAFÉ 与 АЛИСА 聚会', '[]', '[]', 100.0, 'seed')
            """
        )
        conn.commit()
        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)

        class _EmptySession:
            def exec(self, _statement):
                return []

        monkeypatch.setattr(
            memory_router_module,
            "get_db_session",
            lambda auto_commit=False: _FakeDbContext(_EmptySession()),
        )

        for query in ("café", "алиса"):
            resp = client.get("/api/webui/memory/profiles/search", params={"person_keyword": query})
            assert resp.status_code == 200, resp.text
            assert [item["person_id"] for item in resp.json()["items"]] == ["p-cafe"]

        # 超过 SQLite 999 绑定参数上限时应分批执行 PersonInfo IN 查询。
        from sqlalchemy import create_engine
        from sqlmodel import SQLModel, Session
        from src.common.database.database_model import PersonInfo

        person_engine = create_engine("sqlite:///:memory:")
        SQLModel.metadata.tables["individuals"].create(person_engine)
        SQLModel.metadata.tables["person_info"].create(person_engine)
        with Session(person_engine) as session:
            session.add(PersonInfo(person_id="p-0", platform="qq", user_id="u0", user_nickname="Zero", group_cardname="[]"))
            session.add(PersonInfo(person_id="p-1050", platform="qq", user_id="u1050", user_nickname="Max", group_cardname="[]"))
            session.commit()

        monkeypatch.setattr(
            memory_router_module,
            "get_db_session",
            lambda auto_commit=False: _FakeDbContext(Session(person_engine)),
        )
        identities = memory_router_module._get_person_identities([f"p-{idx}" for idx in range(1100)])
        assert identities["p-0"]["user_nickname"] == "Zero"
        assert identities["p-1050"]["user_nickname"] == "Max"
        person_engine.dispose()
    finally:
        store.close()


def test_import_upload_limits_and_bundle_upload_stream_without_arbitrary_cutoff(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_cfg = SimpleNamespace(
        a_memorix=SimpleNamespace(
            web=SimpleNamespace(
                import_config=SimpleNamespace(max_files_per_task=10, max_file_size_mb=5)
            )
        )
    )
    monkeypatch.setattr(memory_router_module.config_manager, "global_config", fake_cfg)
    assert memory_router_module._import_upload_limits() == (10, 5 * 1024 * 1024, 50 * 1024 * 1024)

    monkeypatch.setattr(memory_router_module, "STAGING_ROOT", tmp_path)
    seen_limits: list[tuple[Any, Any, Any]] = []
    orig_stage = memory_router_module._stage_upload_files

    async def spy_stage(files, *, max_files=None, max_file_bytes=None, max_total_bytes=None):
        seen_limits.append((max_files, max_file_bytes, max_total_bytes))
        return await orig_stage(
            files,
            max_files=max_files,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )

    monkeypatch.setattr(memory_router_module, "_stage_upload_files", spy_stage)
    spy = _patch_admin(monkeypatch, "bundle_admin", [{"success": True, "imported": 1}])
    resp = client.post(
        "/api/webui/memory/bundles/import",
        data={"payload_json": "{}", "preview": "false"},
        files={"file": ("bundle.zip", b"zip-content", "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    assert seen_limits == [(1, None, None)]
    assert spy.calls[0][0] == "import"
    assert list(tmp_path.iterdir()) == []


def test_memory_routes_block_during_host_shutting_down_window(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_store = SimpleNamespace(_closed=False, get_connection=lambda: object())
    fake_kernel = SimpleNamespace(metadata_store=fake_store, image_memory_runtime=SimpleNamespace())
    monkeypatch.setattr(memory_router_module, "get_runtime_kernel", lambda: fake_kernel)
    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "_runtime_state", "ready")
    monkeypatch.setattr(memory_router_module.a_memorix_host_service, "_shutting_down", True)

    assert memory_router_module._get_memory_metadata_store() is None
    resp = client.get("/api/webui/memory/images/asset-1/content")
    assert resp.status_code == 503
    assert "关闭或重载" in resp.json()["detail"]




