"""用真实 SQLite、FAISS 和运行时依赖验证去重的向量池及模型引用约束。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import json

import numpy as np
import pytest

from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services.ingest_service import MemoryIngestService
from src.A_memorix.core.storage.metadata_store import MetadataStore
from src.A_memorix.core.storage.vector_store import VectorStore
from src.A_memorix.core.utils.fact_deduplication import FactDeduplicator
from src.llm_models.payload_content.resp_format import RespFormatType
from src.services import llm_service


@pytest.fixture
def kernel(tmp_path, monkeypatch):
    value = SDKMemoryKernel(
        plugin_root=Path(__file__).resolve().parents[2],
        config={
            "storage": {"data_dir": str(tmp_path)},
            "embedding": {"dimension": 4},
            "retrieval": {"vector_pools": {"mode": "dual"}},
        },
    )
    value.metadata_store = MetadataStore(data_dir=tmp_path)
    value.metadata_store.connect()
    value.vector_store = VectorStore(4, data_dir=tmp_path / "vectors")
    value.paragraph_vector_store = VectorStore(4, data_dir=tmp_path / "vectors" / "paragraph")
    value.graph_vector_store = VectorStore(4, data_dir=tmp_path / "vectors" / "graph")
    embedding = SimpleNamespace(encode=AsyncMock(return_value=np.ones(4, dtype=np.float32)))
    monkeypatch.setattr(value, "embedding_manager", embedding)
    value._dual_vector_pools_ready = True
    yield value
    value.metadata_store.close()


def seed_paragraph(kernel, scope):
    paragraph = kernel.metadata_store.add_paragraph(content="甲偏爱茗饮。", source=scope)
    kernel._paragraph_store().add(np.ones((1, 4), dtype=np.float32), [paragraph])
    return paragraph


def reuse_first_candidate(monkeypatch):
    calls = []

    async def generate(request):
        payload = json.loads(request.prompt[request.prompt.index("{") :])
        calls.append(payload)
        fact = payload["facts"][0]
        return SimpleNamespace(
            success=True,
            completion=SimpleNamespace(
                response=json.dumps(
                    {
                        "decisions": [
                            {
                                "fact_id": fact["fact_id"],
                                "action": "reuse",
                                "target_id": payload["candidates"][fact["fact_id"]][0]["id"],
                            }
                        ],
                        "relation_support": {},
                    }
                )
            ),
        )

    monkeypatch.setattr(llm_service, "generate", generate)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("dual_ready", [True, False])
async def test_summary_dedup_searches_the_pool_used_for_paragraph_writes(kernel, monkeypatch, dual_ready):
    kernel._dual_vector_pools_ready = dual_ready
    paragraph = seed_paragraph(kernel, "chat_summary:chat-a")
    kernel._refresh_runtime_dependents(preserve_managers=True)
    importer = kernel.summary_importer
    calls = reuse_first_candidate(monkeypatch)

    plan = await FactDeduplicator(
        importer.metadata_store,
        importer.embedding_manager,
        importer.vector_store,
    ).plan(
        scope_type="chat",
        scope_id="chat-a",
        facts=[{"fact_id": "f1", "text": "甲习惯喝绿茶。"}],
        source={},
    )

    assert plan["decisions"][0]["action"] == "reuse"
    assert plan["decisions"][0]["target"]["paragraph_hash"] == paragraph
    assert len(calls) == 1
    if dual_ready:
        assert kernel.vector_store.num_vectors == 0


@pytest.mark.asyncio
async def test_person_dedup_reuses_history_in_the_paragraph_pool(kernel, monkeypatch):
    monkeypatch.setattr(
        "src.A_memorix.core.storage.person_verification.inspect_source", lambda *args: ("verified", "proof")
    )
    paragraph = seed_paragraph(kernel, "person_fact:qq:1")
    calls = reuse_first_candidate(monkeypatch)
    monkeypatch.setattr(kernel, "initialize", AsyncMock())
    monkeypatch.setattr(
        MemoryIngestService,
        "_ingest_text_raw",
        AsyncMock(side_effect=AssertionError("重复事实不应新建段落")),
    )
    monkeypatch.setattr(kernel, "_persist", lambda: None)
    monkeypatch.setattr(kernel, "_enqueue_person_profile_refresh", lambda *args, **kwargs: None)

    result = await kernel.ingest_text(
        external_id="person-source",
        source_type="person_fact",
        chat_id="chat-a",
        person_ids=["qq:1"],
        text="甲习惯喝绿茶。",
        metadata={"platform": "qq", "evidence_message_ids": ["m1"], "writeback_source": "memory_flow_service"},
    )

    assert result["detail"] == "fact_reused"
    assert result["skipped_ids"] == [paragraph]
    assert len(kernel.metadata_store.query("SELECT * FROM paragraphs")) == 1
    assert kernel.vector_store.num_vectors == 0 and len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fact_index,target", [(1, "input:f1"), (1, "f1"), (1, "input:f2"), (2, "input:f1")])
async def test_model_references_are_checked_locally(kernel, monkeypatch, fact_index: int, target: str):
    async def generate(request):
        payload = json.loads(request.prompt[request.prompt.index("{") :])
        assert request.response_format.format_type == RespFormatType.JSON_OBJ
        data = {
            "decisions": [
                {"fact_id": "f1", "action": "keep", "target_id": None, "candidate_ids": []},
                {"fact_id": "f2", "action": "reuse", "target_id": "input:f1", "candidate_ids": []},
                {"fact_id": "f3", "action": "keep", "target_id": None, "candidate_ids": []},
            ],
            "relation_support": {},
        }
        assert [row["id"] for row in payload["candidates"]["f2"]] == ["input:f1"]
        assert payload["candidates"]["f3"] == []
        data["decisions"][fact_index].update(action="reuse", target_id=target)
        return SimpleNamespace(success=True, completion=SimpleNamespace(response=json.dumps(data)))

    monkeypatch.setattr(llm_service, "generate", generate)
    operation = FactDeduplicator(kernel.metadata_store).plan(
        scope_type="chat",
        scope_id="chat-a",
        source={},
        facts=[
            {"fact_id": "f1", "text": "甲喜欢绿茶。", "person_ids": ["qq:1"]},
            {"fact_id": "f2", "text": "甲偏爱茗饮。", "person_ids": ["qq:1"]},
            {"fact_id": "f3", "text": "乙住杭州。", "person_ids": ["qq:2"]},
        ],
    )
    if (fact_index, target) != (1, "input:f1"):
        with pytest.raises(ValueError, match="去重目标不属于当前候选"):
            await operation
        return
    plan = await operation
    assert plan["decisions"][1]["target"]["input_fact_id"] == "f1"


@pytest.mark.asyncio
async def test_invalid_target_exposes_reference_context_without_writing(kernel, monkeypatch):
    async def generate(request):
        return SimpleNamespace(
            success=True,
            completion=SimpleNamespace(
                response=json.dumps(
                    {
                        "decisions": [
                            {"fact_id": "f1", "action": "keep"},
                            {"fact_id": "f2", "action": "reuse", "target_id": "f1"},
                        ],
                        "relation_support": {},
                    }
                )
            ),
        )

    monkeypatch.setattr(llm_service, "generate", generate)
    with pytest.raises(ValueError, match="去重目标不属于当前候选") as error:
        await FactDeduplicator(kernel.metadata_store).plan(
            scope_type="chat",
            scope_id="chat-a",
            source={},
            facts=[{"fact_id": "f1", "text": "甲喜欢绿茶。"}, {"fact_id": "f2", "text": "甲偏爱茗饮。"}],
        )
    message = str(error.value)
    assert "fact_id=f2" in message and "target_id='f1'" in message
    assert "input:f1" in message and "chat-a" in message
    assert "甲喜欢绿茶" not in message
    assert kernel.metadata_store.query("SELECT * FROM fact_claims") == []
