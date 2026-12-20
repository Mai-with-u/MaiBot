"""人物事实可信写回和历史重验的真实存储测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, cast

import pytest

from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services.ingest_service import MemoryIngestService
from src.A_memorix.core.runtime.services.profile_admin_service import MemoryProfileAdminService
from src.A_memorix.core.storage.metadata_store import MetadataStore
from src.A_memorix.core.utils.person_profile_service import PersonProfileService
from src.A_memorix.core.utils.profile_text import build_profile_injection_text, build_structured_profile_text
from src.services import person_fact_reverification


def test_verified_repeat_promotes_existing_uncertain_claim(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    writer = MemoryIngestService(cast(SDKMemoryKernel, SimpleNamespace(metadata_store=store)))
    try:
        content = "她喜欢猫。"
        paragraph_hash = store.add_paragraph(content=content, source="person_fact:test:alice", knowledge_type="factual")
        writer._write_person_fact_claims(
            paragraph_hash=paragraph_hash,
            content=content,
            person_ids=["test:alice"],
            metadata={
                "evidence_message_ids": ["old"],
                "fact_claim": {"stability": "uncertain", "profile_section": "uncertain_notes"},
            },
            timestamp=None,
        )
        assert store.list_current_person_fact_claims("test:alice") == []
        writer._write_person_fact_claims(
            paragraph_hash=paragraph_hash,
            content=content,
            person_ids=["test:alice"],
            metadata={"evidence_message_ids": ["new"], "fact_claim": {"trust": "server_verified"}},
            timestamp=None,
        )
        assert len(store.list_current_person_fact_claims("test:alice", limit=300)) == 1
    finally:
        store.close()


def test_relevant_uncertain_facts_are_labeled_beside_stable_profile() -> None:
    profile_text = build_structured_profile_text(
        person_id="test:alice",
        primary_name="Alice",
        aliases=["Alice"],
        stable_facts=["她住在杭州。"],
        uncertain_notes=["她喜欢猫。"],
    )
    injection = build_profile_injection_text(
        profile_text,
        uncertain_candidates=["她喜欢猫。", "她使用青轴键盘。", "她喜欢猫。"],
        include_uncertain_fallback=False,
    )
    assert "## 稳定了解" in injection
    assert "## 不确定信息（未确认，不可当作确定事实）" in injection
    assert injection.count("她喜欢猫。") == 1
    assert "她使用青轴键盘。" in injection


@pytest.mark.asyncio
async def test_257_uncertain_facts_remain_searchable_and_historical_recheck_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MetadataStore(data_dir=tmp_path / "metadata")
    store.connect()
    writer = MemoryIngestService(cast(SDKMemoryKernel, SimpleNamespace(metadata_store=store)))
    try:
        for index in range(257):
            text = f"她收藏藏品{index:03d}。"
            metadata = {
                "person_id": "test:alice",
                "person_name": "Alice",
                "chat_id": "stream-1",
                "evidence_source": "user_supported",
                "evidence_message_ids": [f"m-{index}"],
                "fact_claim": {
                    "stability": "uncertain",
                    "profile_section": "uncertain_notes",
                    "authority": "summary_derived",
                },
            }
            paragraph_hash = store.add_paragraph(
                content=text, source="person_fact:test:alice", metadata=metadata, knowledge_type="factual"
            )
            writer._write_person_fact_claims(
                paragraph_hash=paragraph_hash,
                content=text,
                person_ids=["test:alice"],
                metadata=metadata,
                timestamp=None,
            )
        profiles = PersonProfileService(metadata_store=store)
        monkeypatch.setattr(profiles, "_verified_profile_evidence", lambda pid, limit: [{"content": "她收藏藏品256。"}])
        service = MemoryProfileAdminService(
            cast(
                SDKMemoryKernel,
                SimpleNamespace(
                    metadata_store=store,
                    person_profile_service=profiles,
                ),
            )
        )
        candidates = service._uncertain_profile_candidates("test:alice", "你还收藏藏品256吗")
        assert candidates["uncertain_fact_count"] == 257
        assert any("藏品256" in item["text"] for item in candidates["uncertain_candidates"])
        assert len(store.list_uncertain_person_fact_claims("test:alice", limit=10)) == 10

        async def initialize() -> None:
            return None

        admin = MemoryProfileAdminService(
            cast(
                SDKMemoryKernel,
                SimpleNamespace(
                    metadata_store=store,
                    person_profile_service=profiles,
                    initialize=initialize,
                ),
            )
        )
        profile = await admin.memory_profile_admin(
            action="query", person_id="test:alice", context_text="你还收藏藏品256吗", force_refresh=True
        )
        assert profile["success"] is True
        assert profile["uncertain_fact_count"] == 257
        assert any("藏品256" in item["text"] for item in profile["uncertain_candidates"])

        host = SimpleNamespace(get_runtime_data_dir=lambda: tmp_path)
        monkeypatch.setattr(person_fact_reverification, "a_memorix_host_service", host)

        def inspect(row, pid, fact):
            if (
                pid == "test:alice"
                and row["metadata"]["evidence_message_ids"] == ["m-256"]
                and fact == "她收藏藏品256。"
            ):
                return "verified", "m-256"
            return "insufficient", ""

        monkeypatch.setattr(person_fact_reverification, "inspect_source", inspect)

        async def fact_admin(*, action: str, **kwargs: Any) -> Dict[str, Any]:
            claim_id = str(kwargs["claim_id"])
            if action == "get":
                return {"claim": store.get_fact_claim(claim_id)}
            claim = store.update_fact_claim_classification(
                claim_id,
                authority=str(kwargs["authority"]),
                stability=str(kwargs["stability"]),
                profile_section=str(kwargs["profile_section"]),
                confidence=float(kwargs["confidence"]),
                valid_from=None,
                valid_to=None,
                reason=str(kwargs["reason"]),
            )
            return {"success": True, "claim": claim}

        monkeypatch.setattr(person_fact_reverification.memory_service, "fact_admin", fact_admin)
        cursor = ""
        promoted = 0
        while True:
            result = await person_fact_reverification.reclassify_historical_person_facts(cursor, limit=37)
            cursor = result["next_cursor"]
            promoted += result["promoted"]
            if not result["has_more"]:
                break
        assert promoted == 1
        assert len(store.list_current_person_fact_claims("test:alice", limit=300)) == 1
        assert store.count_uncertain_person_fact_claims("test:alice") == 256
        assert (await person_fact_reverification.reclassify_historical_person_facts("", limit=300))["promoted"] == 0
    finally:
        store.close()
