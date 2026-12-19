from pathlib import Path
from types import SimpleNamespace
from typing import Iterator, List, Sequence, cast
from unittest.mock import Mock

import sqlite3

import pytest

from src.A_memorix.core.retrieval import RetrievalScope
from src.A_memorix.core.retrieval.topic_graph_retriever import TopicGraphRetriever
from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services.search_hit_processing_service import MemorySearchHitProcessingService
from src.A_memorix.core.storage.metadata_store import MetadataStore


def _search_service(store: MetadataStore) -> MemorySearchHitProcessingService:
    kernel = SimpleNamespace(metadata_store=store)
    return MemorySearchHitProcessingService(cast(SDKMemoryKernel, kernel))


def _scope_reader(store: MetadataStore):
    service = _search_service(store)

    def read(chat_id: str, shared_chat_ids: Sequence[str] = (), *, paragraphs_only: bool = False) -> RetrievalScope:
        scope = service._resolve_retrieval_scope(chat_id, shared_chat_ids, paragraphs_only=paragraphs_only)
        assert scope is not None
        return scope

    return read


@pytest.fixture
def paragraphs(tmp_path: Path) -> Iterator[MetadataStore]:
    store = MetadataStore(tmp_path)
    store.connect()
    try:
        with store.transaction() as conn:
            conn.executemany(
                "INSERT INTO paragraphs(hash, content, source, metadata, updated_at) VALUES (?, 'text', ?, '{}', ?)",
                [("a", "chat_summary:a", 10), ("b", "chat_summary:b", 20), ("c", "chat_summary:a,b", 30)],
            )
        yield store
    finally:
        store.close()


def test_scope_tracks_commits_without_reusing_uncommitted_ids(paragraphs: MetadataStore) -> None:
    read = _scope_reader(paragraphs)
    statements: List[str] = []
    paragraphs.get_connection().set_trace_callback(statements.append)
    assert read("a").paragraph_ids == {"a"}
    assert read("a").paragraph_ids == {"a"}
    assert sum("json_tree" in sql for sql in statements) == 1
    assert read("a,b").paragraph_ids == {"c"}
    assert read("a", ("b",)).paragraph_ids == {"a", "b"}
    with pytest.raises(RuntimeError):
        with paragraphs.transaction() as conn:
            conn.execute("UPDATE paragraphs SET is_deleted = 1 WHERE hash='a'")
            assert not read("a").paragraph_ids
            raise RuntimeError("rollback")
    assert read("a").paragraph_ids == {"a"}
    other = sqlite3.connect(paragraphs.get_db_path())
    try:
        other.execute("UPDATE paragraphs SET source='chat_summary:b' WHERE hash='a'")
        other.commit()
        assert not read("a").paragraph_ids
        assert read("b").paragraph_ids == {"a", "b"}
        other.execute("UPDATE paragraphs SET metadata=? WHERE hash='a'", ('{"chat_id":"a"}',))
        other.commit()
        assert read("b").paragraph_ids == {"b"}
        assert read("a").paragraph_ids == {"a"}
        other.execute("UPDATE paragraphs SET is_deleted=1 WHERE hash='a'")
        other.commit()
        assert not read("a").paragraph_ids
        other.execute("UPDATE paragraphs SET is_deleted=NULL, hash='new' WHERE hash='a'")
        other.commit()
        assert read("a").paragraph_ids == {"new"}
        other.execute("DELETE FROM paragraphs WHERE hash='new'")
        other.commit()
        assert not read("a").paragraph_ids
    finally:
        other.close()


def test_scope_prefilter_preserves_legacy_values_and_shared_chats(paragraphs: MetadataStore) -> None:
    read = _scope_reader(paragraphs)
    with paragraphs.transaction() as conn:
        conn.executemany(
            "INSERT INTO paragraphs(hash, content, metadata) VALUES (?, 'scope', ?)",
            [
                ("escaped", r'{"chat_id":"\u0061"}'),
                ("numeric", '{"session_id":1e3}'),
                ("nested", '{"chat_ids":[["a"], "b"]}'),
                ("global", '{"scope_type":"GLOBAL"}'),
                ("legacy", '{"source":"web_import:local"}'),
                ("irrelevant", '{"unrelated":"a"}'),
            ],
        )
    assert read("a").paragraph_ids == {"a", "escaped", "nested", "global", "legacy"}
    assert read("1000.0").paragraph_ids == {"numeric", "global", "legacy"}
    assert read("a", ("b",)).paragraph_ids == {"a", "b", "escaped", "nested", "global", "legacy"}


def test_statistics_and_scope_have_independent_revisions(paragraphs: MetadataStore) -> None:
    vectors = Mock(spec_set=["num_vectors"], num_vectors=3)
    retriever = TopicGraphRetriever(
        paragraph_vector_store=vectors,
        metadata_store=paragraphs,
        graph_store=Mock(),
        embedding_manager=Mock(),
    )
    read = _scope_reader(paragraphs)
    stats = retriever._vector_and_metadata_key
    statements: List[str] = []
    conn = paragraphs.get_connection()
    conn.set_trace_callback(statements.append)
    assert read("a").paragraph_ids == {"a"}
    assert stats() == (3, 3, 3, 30.0)
    conn.execute("UPDATE paragraphs SET access_count = 1")
    conn.commit()
    vectors.num_vectors = 4
    assert stats() == (4, 4, 3, 30.0)
    conn.execute("UPDATE paragraphs SET updated_at = 55 WHERE hash='b'")
    conn.commit()
    assert read("a").paragraph_ids == {"a"}
    assert sum("json_tree" in sql for sql in statements) == 1
    assert stats() == (4, 4, 3, 55.0)
    conn.execute("UPDATE paragraphs SET source='chat_summary:b' WHERE hash='a'")
    conn.commit()
    assert not read("a").paragraph_ids
    assert stats() == (4, 4, 3, 55.0)
    assert sum("MAX(updated_at)" in sql for sql in statements) == 2
    conn.execute("UPDATE paragraphs SET is_deleted=1 WHERE hash='b'")
    conn.commit()
    assert stats() == (4, 4, 2, 30.0)
    conn.execute("INSERT INTO paragraphs(hash, content, source) VALUES('d', 'new', 'web_import:public')")
    conn.commit()
    assert stats() == (4, 4, 3, 30.0)
    assert read("a").paragraph_ids == {"d"}
    conn.execute("DELETE FROM paragraphs WHERE hash='c'")
    conn.commit()
    assert stats() == (4, 4, 2, 10.0)


def test_scope_index_matches_full_scan_for_mixed_metadata(paragraphs: MetadataStore) -> None:
    service = _search_service(paragraphs)
    with paragraphs.transaction() as conn:
        conn.executemany(
            "INSERT INTO paragraphs(hash, content, source, metadata) VALUES (?, 'scope', ?, ?)",
            [
                ("empty", "web_import:file", "{}"),
                ("plain", "manual", '{"chat_id":"test_b","scope_type":"chat"}'),
                ("old", "chat_summary:test_b", None),
                ("reassigned", "chat_summary:test_a", '{"chat_id":"test_b"}'),
                ("alternate", "manual", '{"chat_id":"test_a","session_id":"test_b"}'),
                ("duplicate", "manual", '{"chat_id":"test_a","chat_id":"test_b"}'),
                ("escaped", "manual", r'{"chat_id":"test_\u0062"}'),
                ("shared", "manual", '{"chat_ids":["test_a","test_b"]}'),
                ("global", "manual", '{"chat_id":"test_a","scope_type":"GLOBAL"}'),
                ("other", "manual", '{"chat_id":"test_b","scope_type":"unknown"}'),
                ("archived", "manual", '{"chat_id":"test_c"}'),
            ],
        )
    conn = paragraphs.get_connection()
    queries: List[str] = []
    conn.set_trace_callback(queries.append)
    for chats in ({"test_b"}, {"test_a"}, {"test_a", "test_c"}, {"absent"}):
        actual = service._visible_paragraph_ids(chats)
        indexed = queries[-1]
        reads = paragraphs.paragraph_reads
        try:
            paragraphs.paragraph_reads = None
            assert service._visible_paragraph_ids(chats) == actual
        finally:
            paragraphs.paragraph_reads = reads
        plan = conn.execute("EXPLAIN QUERY PLAN " + indexed).fetchall()
        assert any("SEARCH paragraphs USING INDEX idx_paragraphs_scope_bucket" in row[3] for row in plan)
    assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2


def test_scope_caches_large_chats_within_shared_budget_but_not_associations(paragraphs: MetadataStore) -> None:
    read = _scope_reader(paragraphs)
    assert not read("a").entity_ids
    entity = paragraphs.add_entity("新增实体", source_paragraph="a")
    assert read("a").entity_ids == {entity}
    narrow = read("a", paragraphs_only=True)
    assert narrow.paragraph_ids == {"a"}
    assert not narrow.entity_ids
    with paragraphs.transaction() as conn:
        conn.executemany(
            "INSERT INTO paragraphs(hash, content, source) VALUES (?, 'large', 'chat_summary:big')",
            [(str(i),) for i in range(4097)],
        )
    statements: List[str] = []
    paragraphs.get_connection().set_trace_callback(statements.append)
    assert len(read("big").paragraph_ids) == 4097
    assert len(read("big").paragraph_ids) == 4097
    assert sum("json_tree" in sql for sql in statements) == 1


def test_scope_cache_evicts_by_total_ids(paragraphs: MetadataStore, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = paragraphs.paragraph_reads
    assert cache is not None
    monkeypatch.setattr(cache, "_MAX_PARAGRAPH_IDS", 2)
    calls = []

    def read(chat: str, size: int) -> None:
        ids = frozenset(f"{chat}-{i}" for i in range(size))

        def load() -> frozenset[str]:
            calls.append(chat)
            return ids

        assert cache.visible_ids(paragraphs.get_connection(), frozenset([chat]), load) == ids

    for chat, size in [("a", 2), ("b", 1), ("b", 1), ("a", 2), ("big", 3), ("big", 3), ("a", 2)]:
        read(chat, size)
    assert calls == ["a", "b", "a", "big", "big"]
