from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, cast
from unittest.mock import AsyncMock, Mock
import asyncio
import json

import pytest

from src.A_memorix.core.embedding import EmbeddingAPIAdapter
from src.A_memorix.core.retrieval import RetrievalResult
from src.A_memorix.core.retrieval.sparse_bm25 import SparseBM25Index
from src.A_memorix.core.runtime.models import KernelSearchRequest
from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services.knowledge_search_service import (
    KnowledgeInstallationUnavailable,
    KnowledgeSearchService,
)
from src.A_memorix.core.runtime.services.memory_search_service import MemorySearchService
from src.A_memorix.core.storage import MetadataStore
from src.A_memorix.core.storage.vector_store import VectorStore
from src.A_memorix.core.utils.search_execution_service import SearchExecutionRequest, SearchExecutionService
from src.services.memory_service import MemoryService

from pytests.A_memorix_test.test_memory_bundle_admin import _BundleKernel, _bundle_admin, _copy_bundle_for_install


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    value = _BundleKernel(tmp_path / "store")
    monkeypatch.setattr(value, "_is_chat_filtered", lambda **kwargs: False, raising=False)
    monkeypatch.setattr(value, "_build_runtime_config", lambda: {}, raising=False)

    def status():
        return {
            "degraded": False,
            "retrieval_ready": True,
            "retrieval_mode": "hybrid",
            "available_channels": ["semantic", "sparse"],
            "unavailable_channels": [],
        }

    monkeypatch.setattr(value, "_runtime_capability_status", status, raising=False)
    retriever = SimpleNamespace(
        config=SimpleNamespace(top_k_paragraphs=20, top_k_relations=10, enable_ppr=False),
        retrieve=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(value, "retriever", retriever, raising=False)
    yield value
    value.metadata_store.close()


def install(
    kernel,
    installation_id="global",
    *,
    chat_id="",
    content="蓝舟号的船长是林舟。",
    content_level="knowledge",
    status="installed",
    document_metadata=None,
    version="1.0",
):
    paragraph_hash = kernel.metadata_store.add_paragraph(
        content,
        source="knowledge_pack:synthetic",
        metadata={"chat_id": "deliberately-wrong-chat"},
    )
    _bundle_admin(kernel)._register_installation(
        {
            "package": {
                "id": "synthetic." + installation_id,
                "version": version,
                "name": installation_id,
                "description": "公开合成资料" * 30,
            },
            "content_level": content_level,
            "content_digest": installation_id,
        },
        installation_id=installation_id,
        scope_type="chat" if chat_id else "global",
        scope_key=chat_id or "global",
        chat_id=chat_id,
        mappings=[("doc", paragraph_hash)],
        resources=[],
        status=status,
        document_metadata={"doc": document_metadata} if document_metadata else None,
    )
    return paragraph_hash


def result(hash_value, content="body", score=0.001):
    return RetrievalResult(hash_value, content, score, "paragraph", "test", {"private_source": "never-return"})


@pytest.mark.asyncio
async def test_catalog_and_scope_share_installation_visibility(kernel):
    hashes = {
        name: install(kernel, name, chat_id=chat, content=name, content_level=level, status=status)
        for name, chat, level, status in [
            ("global", "", "knowledge", "installed"),
            ("current", "a", "knowledge", "installed"),
            ("shared", "b", "knowledge", "installed"),
            ("other", "c", "knowledge", "installed"),
            ("full", "", "full", "installed"),
            ("pending", "", "knowledge", "installing"),
            ("removed", "", "knowledge", "uninstalled"),
        ]
    }
    service = KnowledgeSearchService(kernel)
    catalog = await service.catalog("a", ["b"])
    packages, _, scope = service.resolve("a", ["b"])
    assert {p["installation_id"] for p in packages} == {"global", "current", "shared"}
    assert {p["installation_id"] for p in catalog["items"]} == {"global", "current", "shared"}
    assert scope.paragraph_ids == {hashes[k] for k in ("global", "current", "shared")}
    assert all(len(p["description"]) <= 80 for p in catalog["items"])
    errors = []
    for unavailable in ("other", "missing", "full", "pending", "removed"):
        with pytest.raises(KnowledgeInstallationUnavailable) as caught:
            service.resolve("a", ["b"], [unavailable])
        errors.append(str(caught.value))
    assert len(set(errors)) == 1


@pytest.mark.asyncio
async def test_catalog_truncation_does_not_restrict_search(kernel):
    for index in reversed(range(23)):
        install(kernel, f"p-{index:02}", content=str(index))
    service = KnowledgeSearchService(kernel)
    catalog = await service.catalog("a")
    assert catalog["total"] == 23 and catalog["truncated"]
    assert [p["installation_id"] for p in catalog["items"]] == [f"p-{i:02}" for i in range(20)]
    assert len(service.resolve("a")[2].paragraph_ids) == 23
    assert len(service.resolve("a", (), ["p-22"])[2].paragraph_ids) == 1


def test_duplicate_paragraph_installations_have_independent_provenance(kernel):
    paragraph = install(kernel, "a", chat_id="a", document_metadata={"original_source": "a.md"})
    assert install(kernel, "b", chat_id="b", document_metadata={"original_source": "b.md"}) == paragraph
    service = KnowledgeSearchService(kernel)
    for chat in ("a", "b"):
        packages, mappings, scope = service.resolve(chat)
        assert scope.paragraph_ids == {paragraph}
        hits = service.build_evidence([result(paragraph)], packages, mappings, 5)
        assert hits[0]["evidence_id"] == "K1"
        assert hits[0]["metadata"] == {}
        assert [s["installation_id"] for s in hits[0]["provenance"]] == [chat]
        assert hits[0]["provenance"][0]["original_source"] == chat + ".md"
    packages, mappings, _ = service.resolve("a", ["b"])
    assert len(service.build_evidence([result(paragraph)], packages, mappings, 5)[0]["provenance"]) == 2


def test_scope_derives_entities_relations_from_allowed_paragraphs(kernel):
    allowed = install(kernel, "a", chat_id="a")
    secret = install(kernel, "b", chat_id="b", content="隐藏的知识")
    visible_entity = kernel.metadata_store.add_entity("蓝舟", source_paragraph=allowed)
    secret_entity = kernel.metadata_store.add_entity("隐秘", source_paragraph=secret)
    visible_relation = kernel.metadata_store.add_relation("蓝舟", "船长", "林舟", source_paragraph=allowed)
    secret_relation = kernel.metadata_store.add_relation("隐秘", "属于", "他人", source_paragraph=secret)
    scope = KnowledgeSearchService(kernel).resolve("a")[2]
    assert visible_entity in scope.entity_ids and secret_entity not in scope.entity_ids
    assert visible_relation in scope.relation_ids and secret_relation not in scope.relation_ids


def test_exact_dedup_preserves_exceptions_and_combines_sources(kernel):
    short = install(kernel, "short", content="蓝舟号允许访客登船。")
    long = install(kernel, "long", content="蓝舟号允许访客登船。但风暴期间禁止登船。")
    install(kernel, "copy", content="蓝舟号允许访客登船。")
    service = KnowledgeSearchService(kernel)
    packages, mappings, _ = service.resolve("a")
    hits = service.build_evidence([result(short), result(long), result(short)], packages, mappings, 5)
    assert len(hits) == 2
    assert len(hits[0]["provenance"]) == 2
    assert "风暴" in hits[1]["content"]
    assert all("original_source" not in s for h in hits for s in h["provenance"])


def test_context_only_uses_document_order_and_obeys_budget(kernel):
    hashes = []
    for index in range(12):
        hashes.append(install(kernel, f"p-{index}", content=f"段落{index}" + "文" * 1200))
        # 模拟同一安装中的分块，而非十二份文档。
    with kernel.metadata_store.transaction(immediate=True) as conn:
        conn.execute("DELETE FROM knowledge_package_paragraphs")
        for index, paragraph in enumerate(hashes):
            conn.execute(
                "INSERT INTO knowledge_package_paragraphs VALUES (?, ?, ?, ?)",
                (
                    "p-0",
                    str(index),
                    paragraph,
                    json.dumps({"document_id": "manual", "section_path": "rules", "chunk_index": index}),
                ),
            )
    service = KnowledgeSearchService(kernel)
    packages, mappings, _ = service.resolve("a")
    _, subset, _ = service.resolve("a", include_associations=False, evidence_hashes=[hashes[4]])
    assert {row["paragraph_hash"] for row in subset} == set(hashes[3:6])
    hits = service.build_evidence([result(hashes[i]) for i in (1, 4, 7, 10)], packages, mappings, 5)
    assert len(hits) == 4
    assert sum(len(h["context"]) for h in hits) == 8
    assert all(len(h["context"]) <= 2 for h in hits)
    assert sum(len(h["content"]) + sum(len(c["content"]) for c in h["context"]) for h in hits) <= 16000
    # 补充段落先让出预算，命中正文保持完整。
    for mapping in mappings:
        mapping["content"] += "长" * 2300
    hits = service.build_evidence([result(hashes[i]) for i in (1, 4, 7, 10)], packages, mappings, 5)
    assert len(hits) == 4 and not any(h["context"] for h in hits)
    for mapping in mappings:
        mapping["document_metadata_json"] = None
    hits = service.build_evidence([result(hashes[1])], packages, mappings, 5)
    assert not hits[0]["context"]


def test_multiple_sources_still_add_only_one_neighbor_in_each_direction(kernel):
    order = {"document_id": "manual", "section_path": "rules", "chunk_index": 1}
    paragraph = install(kernel, "a", content="共同命中", document_metadata=order)
    install(kernel, "b", content="共同命中", document_metadata=order)
    for installation, index, content in (("a", 0, "甲的前文"), ("b", 0, "乙的前文"), ("b", 2, "乙的后文")):
        neighbor = kernel.metadata_store.add_paragraph(content)
        with kernel.metadata_store.transaction() as conn:
            conn.execute(
                "INSERT INTO knowledge_package_paragraphs VALUES (?, ?, ?, ?)",
                (
                    installation,
                    str(index),
                    neighbor,
                    json.dumps({**order, "chunk_index": index}),
                ),
            )
    service = KnowledgeSearchService(kernel)
    packages, mappings, _ = service.resolve("real")
    hits = service.build_evidence([result(paragraph)], packages, mappings, 5)
    assert {c["provenance"][0]["chunk_index"] for c in hits[0]["context"]} == {0, 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [0, 1, 3, 8])
async def test_knowledge_candidates_never_claim_sufficiency(kernel, count):
    hashes = [install(kernel, str(i), content=f"合成事实{i}") for i in range(count)]
    kernel.retriever.retrieve.return_value = [result(h) for h in hashes]
    response = await MemorySearchService(kernel).search_memory(
        KernelSearchRequest(
            purpose="knowledge",
            query="合成事实",
            chat_id="a",
        )
    )
    assert response["retrieval_status"] == ("candidates" if count else "empty")
    assert response["evidence_assessment"] == "unverified"
    if count:
        kwargs = kernel.retriever.retrieve.call_args.kwargs
        assert kwargs["scope"].paragraph_ids == set(hashes)
        assert kwargs["policy"].fusion_method == "weighted_rrf"
        assert kwargs["top_k"] == 30
    assert len(response["hits"]) == min(count, 5)


@pytest.mark.asyncio
async def test_error_filtered_unavailable_distinguishable(kernel):
    service = KnowledgeSearchService(kernel)
    invalid = await service.search(KernelSearchRequest(purpose="knowledge", query="x", person_id="person"))
    assert invalid["retrieval_status"] == "error"
    unavailable = await service.search(
        KernelSearchRequest(purpose="knowledge", query="x", installation_ids=["missing"])
    )
    assert unavailable["retrieval_status"] == "unavailable"
    kernel._is_chat_filtered = lambda **kwargs: True
    assert (await service.catalog("blocked"))["filtered"]
    filtered = await service.search(KernelSearchRequest(purpose="knowledge", query="x"))
    assert filtered["retrieval_status"] == "filtered"
    kernel._is_chat_filtered = lambda **kwargs: False
    install(kernel)
    kernel.retriever.retrieve.side_effect = RuntimeError("synthetic failure")
    failed = await service.search(KernelSearchRequest(purpose="knowledge", query="x"))
    assert failed["retrieval_status"] == "error" and "synthetic failure" in failed["error"]
    kernel.retriever = None
    offline = await service.search(KernelSearchRequest(purpose="knowledge", query="x"))
    assert offline["retrieval_status"] == "unavailable"


@pytest.mark.asyncio
async def test_graph_only_runtime_and_oversized_evidence_are_not_empty_results(kernel):
    status = kernel._runtime_capability_status()
    status["available_channels"] = ["metadata", "graph"]
    kernel._runtime_capability_status = lambda: status
    service = KnowledgeSearchService(kernel)
    response = await service.search(KernelSearchRequest(purpose="knowledge", query="x"))
    assert response["retrieval_status"] == "unavailable"
    status["available_channels"] = ["metadata", "sparse"]
    paragraph = install(kernel, content="完整段落" * 5000)
    kernel.retriever.retrieve.return_value = [result(paragraph)]
    response = await service.search(KernelSearchRequest(purpose="knowledge", query="x"))
    assert response["retrieval_status"] == "filtered"
    assert response["reason"] == "evidence_budget_exceeded"
    assert response["hits"] == []


def test_request_keys_include_purpose_selection_and_policy():
    variants: List[Dict[str, Any]] = [
        {},
        {"purpose": "knowledge"},
        {"purpose": "knowledge", "installation_ids": ("a",)},
        {"purpose": "knowledge", "installation_ids": ("b",)},
        {"purpose": "knowledge", "policy_key": "knowledge-v2"},
    ]
    requests = [SearchExecutionRequest(caller="test", query="same", **kwargs) for kwargs in variants]
    assert len({SearchExecutionService._build_request_key(r, "search", 5, None) for r in requests}) == 5


@pytest.mark.asyncio
async def test_bundle_roundtrip_retains_real_source_and_optional_order(tmp_path):
    source = _BundleKernel(tmp_path / "source")
    target = _BundleKernel(tmp_path / "target")
    try:
        metadata = {
            "original_source": "https://example.org/synthetic-manual",
            "document_id": "manual",
            "section_path": ["3", "3.1"],
            "chunk_index": 4,
        }
        source.metadata_store.add_paragraph("公开合成资料。", source="manual", metadata=metadata)
        exported = await _bundle_admin(source).memory_bundle_admin(
            action="export",
            content_level="knowledge",
            include_vectors=False,
            selector={"type": "source", "value": "manual"},
        )
        installed = await _bundle_admin(target).memory_bundle_admin(
            action="import",
            path=str(_copy_bundle_for_install(exported["path"], target.data_dir)),
            scope_type="global",
        )
        assert installed["success"]
        stored = target.metadata_store.query("SELECT document_metadata_json FROM knowledge_package_paragraphs")
        assert json.loads(stored[0]["document_metadata_json"]) == metadata
        reexported = await _bundle_admin(target).memory_bundle_admin(
            action="export",
            content_level="knowledge",
            include_vectors=False,
            selector={"type": "package", "installation_id": installed["installation_id"]},
        )
        loaded = _bundle_admin(target)._load_bundle(Path(reexported["path"]))
        restored_doc = loaded["knowledge"]["docs"][0]
        assert all(restored_doc[key] == value for key, value in metadata.items())
    finally:
        source.metadata_store.close()
        target.metadata_store.close()


@pytest.mark.parametrize("version", [29, 31, 32, 33])
def test_legacy_database_mapping_upgrade_is_idempotent(tmp_path, version):
    store = MetadataStore(tmp_path)
    store.connect()
    with store.transaction(immediate=True) as conn:
        conn.execute("ALTER TABLE knowledge_package_paragraphs DROP COLUMN document_metadata_json")
        conn.execute("DELETE FROM schema_migrations WHERE version > 29")
    store.set_schema_version(version)
    store.close()
    for _ in range(2):
        store = MetadataStore(tmp_path)
        store.connect()
        assert "document_metadata_json" in {
            r["name"] for r in store.query("PRAGMA table_info(knowledge_package_paragraphs)")
        }
        store.close()


@pytest.mark.asyncio
async def test_host_model_preserves_knowledge_evidence_and_runtime_status(monkeypatch):
    service = MemoryService()
    invoke = AsyncMock(
        return_value={
            "success": True,
            "retrieval_status": "candidates",
            "evidence_assessment": "unverified",
            "degraded": True,
            "available_channels": ["sparse"],
            "unavailable_channels": ["semantic"],
            "hits": [
                {
                    "evidence_id": "K1",
                    "content": "证据正文",
                    "provenance": [{"name": "资料", "version": "1"}],
                    "context": [{"evidence_id": "K1.1", "content": "例外", "provenance": []}],
                }
            ],
        }
    )
    monkeypatch.setattr(service, "_invoke", invoke)
    response = await service.search("问题", purpose="knowledge", installation_ids=["a"], chat_id="real")
    assert invoke.call_args.args[1]["purpose"] == "knowledge"
    assert invoke.call_args.args[1]["installation_ids"] == ["a"]
    assert response.to_dict()["degraded"]
    assert response.to_dict()["evidence_assessment"] == "unverified"
    assert "K1.1" in response.to_text() and "来源" in response.to_text() and "例外" in response.to_text()


@pytest.mark.asyncio
async def test_host_keeps_real_chat_for_knowledge_with_global_memory_sharing(monkeypatch):
    from pytests.A_memorix_test.test_host_service_shared_memory_groups import _FakeKernel, _ready_service

    fake = _FakeKernel()
    host = _ready_service(fake)
    monkeypatch.setattr(host, "is_enabled", lambda: True)
    monkeypatch.setattr(host, "_read_config", lambda: {"global_memory_sharing_enabled": True})
    monkeypatch.setattr("src.A_memorix.host_service.resolve_scope", lambda *_: ({"shared"}, True))
    await host._invoke(
        "search_memory", {"query": "q", "chat_id": "real", "purpose": "knowledge", "installation_ids": ["p"]}
    )
    request = fake.requests[0]
    assert request.chat_id == "real" and request.shared_chat_ids == ("shared",)
    assert request.purpose == "knowledge" and request.installation_ids == ("p",)
    await host._invoke("search_memory", {"query": "q", "chat_id": "real"})
    assert fake.requests[1].chat_id == "" and fake.requests[1].purpose == "memory"


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_mode", ["single", "dual"])
async def test_knowledge_forces_both_channels_without_mutating_configuration(kernel, pool_mode):
    from dataclasses import asdict
    from src.A_memorix.core.retrieval import (
        DualPathRetriever,
        DualPathRetrieverConfig,
        SparseBM25Config,
        VectorPoolsConfig,
    )
    from src.A_memorix.core.retrieval.policy import KNOWLEDGE_POLICY
    from pytests.A_memorix_test.test_dual_vector_pool_retrieval import _FakeEmbeddingManager

    semantic = install(kernel, "semantic", content="蓝舟号船长林舟。")
    keyword = install(kernel, "keyword", content="QL-471 例外：风暴期间禁止登船。")
    secret = install(kernel, "private", chat_id="private", content="QL-471 隐藏资料。")
    scope = KnowledgeSearchService(kernel).resolve("real")[2]
    events = []

    class SemanticStore:
        dimension = 4

        def search(self, query, k=10, allowed_ids=None):
            events.append(("semantic", allowed_ids))
            rows = [(secret, 1.0), (semantic, 0.99)]
            rows = [(h, score) for h, score in rows if allowed_ids is None or h in allowed_ids]
            return [r[0] for r in rows[:k]], [r[1] for r in rows[:k]]

    class SparseIndex:
        def search_relations(self, query, k, allowed_ids=None):
            return []

        def search(self, query, k, allowed_ids=None):
            events.append(("sparse", allowed_ids))
            return [
                {"hash": h, "score": score, "matched_token_count": 1}
                for h, score in [(secret, 10), (keyword, 1)]
                if allowed_ids is None or h in allowed_ids
            ][:k]

    config = DualPathRetrieverConfig(
        enable_ppr=False,
        sparse=SparseBM25Config(mode="auto"),
        vector_pools=VectorPoolsConfig(mode=pool_mode),
    )
    retriever = DualPathRetriever(
        cast(VectorStore, SemanticStore()),
        None,
        kernel.metadata_store,
        cast(EmbeddingAPIAdapter, _FakeEmbeddingManager()),
        sparse_index=cast(SparseBM25Index, SparseIndex()),
        config=config,
    )
    if pool_mode == "single":
        # 单池运行时仍会构造两个独立的空向量库。
        retriever.paragraph_vector_store = Mock(spec=VectorStore, search=Mock(return_value=([], [])))
        retriever.graph_vector_store = Mock(spec=VectorStore, search=Mock(return_value=([], [])))
    before = asdict(config)
    memory, knowledge = await asyncio.gather(
        retriever.retrieve("QL-471", top_k=5, scope=scope),
        retriever.retrieve("QL-471", top_k=5, scope=scope, policy=KNOWLEDGE_POLICY),
    )
    assert asdict(config) == before
    assert semantic in {r.hash_value for r in memory}
    assert {r.hash_value for r in knowledge} == {semantic, keyword}
    retriever.set_runtime_sparse_only(True)
    previous_events = len(events)
    degraded = await retriever.retrieve("QL-471", top_k=5, scope=scope, policy=KNOWLEDGE_POLICY)
    assert {r.hash_value for r in degraded} == {keyword}
    assert [channel for channel, _ in events[previous_events:]] == ["sparse"]
    assert any(channel == "sparse" for channel, _ in events)
    assert all(ids is not None for _, ids in events)
    assert all(r.metadata["score_breakdown"]["score_calibration_method"] == "weighted_rrf" for r in knowledge)


@pytest.mark.asyncio
async def test_graph_support_scope_is_applied_before_expansion_limit(kernel):
    from src.A_memorix.core.retrieval import DualPathRetriever, DualPathRetrieverConfig, VectorPoolsConfig
    from src.A_memorix.core.retrieval.policy import KNOWLEDGE_POLICY
    from pytests.A_memorix_test.test_dual_vector_pool_retrieval import _FakeEmbeddingManager

    hidden = [install(kernel, f"secret-{i}", chat_id="private", content=f"蓝舟 船长 林舟 秘密{i}") for i in range(8)]
    visible = install(kernel, "visible", content="蓝舟 船长 林舟")
    relation = kernel.metadata_store.add_relation("蓝舟", "船长", "林舟", source_paragraph=hidden[0])
    with kernel.metadata_store.transaction() as conn:
        for paragraph in [*hidden, visible]:
            conn.execute("INSERT OR IGNORE INTO paragraph_relations VALUES (?, ?)", (paragraph, relation))

    class Store:
        dimension = 4

        def search(self, query, k=10, allowed_ids=None):
            rows = [("relation:" + relation, 0.9)]
            rows = [(h, score) for h, score in rows if allowed_ids is None or h in allowed_ids]
            return [r[0] for r in rows[:k]], [r[1] for r in rows[:k]]

    retriever = DualPathRetriever(
        cast(VectorStore, Store()),
        None,
        kernel.metadata_store,
        cast(EmbeddingAPIAdapter, _FakeEmbeddingManager()),
        config=DualPathRetrieverConfig(enable_ppr=False, vector_pools=VectorPoolsConfig(mode="dual")),
    )
    scope = KnowledgeSearchService(kernel).resolve("real")[2]
    hits = await retriever.retrieve("蓝舟 船长 林舟", scope=scope, policy=KNOWLEDGE_POLICY)
    assert [h.hash_value for h in hits] == [visible]


@pytest.mark.asyncio
async def test_catalog_host_uses_configured_sharing_instead_of_caller_scope(monkeypatch):
    from pytests.A_memorix_test.test_host_service_shared_memory_groups import _FakeKernel, _ready_service

    fake = _FakeKernel()
    admin = AsyncMock(return_value={"success": True, "items": []})
    monkeypatch.setattr(fake, "memory_bundle_admin", admin, raising=False)
    host = _ready_service(fake)
    monkeypatch.setattr(host, "is_enabled", lambda: True)
    monkeypatch.setattr("src.A_memorix.host_service.resolve_scope", lambda *_: ({"shared"}, True))
    await host._invoke("memory_bundle_admin", {"action": "catalog", "chat_id": "real", "shared_chat_ids": ["private"]})
    admin.assert_awaited_once_with(action="catalog", chat_id="real", shared_chat_ids=("shared",))


@pytest.mark.asyncio
async def test_multi_chat_installation_roundtrip_deduplicates_coordinates(tmp_path: Path):
    source, target, restored = [_BundleKernel(tmp_path / name) for name in ("source", "target", "restored")]
    try:
        for i in range(3):
            source.metadata_store.add_paragraph(
                f"测试章节{i}",
                source="manual",
                metadata={
                    "session_id": "old",
                    "chat_ids": ["other"],
                    "document_id": "d",
                    "section_path": ["s"],
                    "chunk_index": i,
                },
            )
        package = {"id": "test.guide", "version": "1.0", "name": "章节"}
        exported = await _bundle_admin(source).memory_bundle_admin(
            action="export",
            content_level="knowledge",
            include_vectors=False,
            package=package,
            selector={"type": "source", "value": "manual"},
        )
        admin = _bundle_admin(target)
        for sid in ("first", "second"):
            await admin.memory_bundle_admin(
                action="import",
                path=str(_copy_bundle_for_install(exported["path"], target.data_dir)),
                scope_type="chat",
                chat_id=sid,
            )
        for sid in ("first", "second"):
            assert len(admin._select_chat_paragraphs(sid)) == 3
        assert not admin._select_chat_paragraphs("old")
        assert not admin._select_chat_paragraphs("other")
        combined = await admin.memory_bundle_admin(
            action="export",
            content_level="knowledge",
            include_vectors=False,
            package=package,
            selector={"type": "package", "package_id": package["id"]},
        )
        await _bundle_admin(restored).memory_bundle_admin(
            action="import",
            path=str(_copy_bundle_for_install(combined["path"], restored.data_dir)),
            scope_type="global",
        )
        search = KnowledgeSearchService(cast(SDKMemoryKernel, restored))
        packages, mappings, _ = search.resolve("first")
        assert len(mappings) == 3
        middle = next(row for row in mappings if row["content"] == "测试章节1")
        hits = search.build_evidence([result(middle["paragraph_hash"])], packages, mappings, 1)
        assert len(hits[0]["context"]) == 2
    finally:
        for instance in (source, target, restored):
            instance.metadata_store.close()
