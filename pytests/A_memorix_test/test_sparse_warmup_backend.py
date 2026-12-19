from pathlib import Path

import pytest

from src.A_memorix.core.retrieval.sparse_bm25 import (
    SparseBM25Config,
    SparseBM25Index,
)
from src.A_memorix.core.storage.metadata_store import MetadataStore


def test_sparse_warmup_loads_index_and_runs_probe(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    index = None
    try:
        paragraph_hash = store.add_paragraph("艾宝 喜欢 稀疏检索 warmup 测试", source="test")
        store.add_relation("艾宝", "喜欢", "稀疏检索", source_paragraph=paragraph_hash)

        index = SparseBM25Index(
            metadata_store=store,
            config=SparseBM25Config(enable_ngram_fallback_index=False),
        )

        summary = index.warmup(sample_queries=["艾宝 稀疏检索"], relation_query="艾宝 喜欢")

        assert summary["ok"] is True
        assert summary["loaded"] is True
        assert summary["doc_count"] == 1
        assert summary["tokenized_query_count"] == 1
        assert summary["paragraph_probe_count"] >= 0
        assert summary["relation_probe_count"] >= 0
        assert summary["duration_ms"] >= 0.0
    finally:
        if index is not None:
            index.unload()
        store.close()


def test_sparse_tokenized_shadow_index_search_and_delete(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    index = None
    try:
        paragraph_hash = store.add_paragraph("唐未负责校准温湿度计，并且只喝无糖姜茶。", source="test")
        index = SparseBM25Index(
            metadata_store=store,
            config=SparseBM25Config(
                enable_ngram_fallback_index=False,
                enable_tokenized_shadow_index=True,
            ),
        )

        assert index.warmup(sample_queries=["温湿度计 姜茶"])["ok"] is True
        rows = index.search("温湿度计 姜茶", k=5)

        assert rows
        assert rows[0]["hash"] == paragraph_hash
        assert "无糖姜茶" in rows[0]["content"]

        assert index.delete_paragraph(paragraph_hash) is True
        assert index.search("温湿度计 姜茶", k=5) == []
    finally:
        if index is not None:
            index.unload()
        store.close()


def test_scoped_sparse_search_filters_in_sql_before_limit(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    index = None
    try:
        store.add_paragraph("scopeprobe 排除段落", source="test")
        allowed_paragraph = store.add_paragraph("scopeprobe 允许段落", source="test")
        store.add_relation("scopeprobe", "关联", "排除关系")
        allowed_relation = store.add_relation("scopeprobe", "关联", "允许关系")
        index = SparseBM25Index(
            metadata_store=store,
            config=SparseBM25Config(enable_ngram_fallback_index=False),
        )
        assert index.ensure_loaded()
        statements: list[str] = []
        assert index._conn is not None
        index._conn.set_trace_callback(statements.append)

        paragraph_rows = index.search("scopeprobe", k=1, allowed_ids={allowed_paragraph})
        relation_rows = index.search_relations("scopeprobe", k=1, allowed_ids={allowed_relation})

        assert [row["hash"] for row in paragraph_rows] == [allowed_paragraph]
        assert [row["hash"] for row in relation_rows] == [allowed_relation]
        match_queries = [statement for statement in statements if " MATCH " in statement]
        assert len(match_queries) == 2
        assert all("json_each" in statement for statement in match_queries)
    finally:
        if index is not None:
            index.unload()
        store.close()


def test_sparse_tokenized_shadow_index_incremental_lifecycle(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    index = None
    try:
        index = SparseBM25Index(
            metadata_store=store,
            config=SparseBM25Config(
                enable_ngram_fallback_index=False,
                enable_tokenized_shadow_index=True,
            ),
        )
        assert index.ensure_loaded()

        paragraph_hash = store.add_paragraph("探针段落 含有 蓝莓曲奇 和 事务一致性", source="test")
        assert index.search("蓝莓曲奇 事务一致性", k=5)[0]["hash"] == paragraph_hash

        assert store.mark_as_deleted([paragraph_hash], "paragraph", reason="test_soft_delete") == 1
        assert index.search("蓝莓曲奇 事务一致性", k=5) == []

        assert store.revive_if_deleted(paragraph_hashes=[paragraph_hash]) == 1
        assert index.search("蓝莓曲奇 事务一致性", k=5)[0]["hash"] == paragraph_hash

        assert store.physically_delete_paragraphs([paragraph_hash]) == 1
        assert index.search("蓝莓曲奇 事务一致性", k=5) == []
    finally:
        if index is not None:
            index.unload()
        store.close()


def test_tokenized_shadow_index_meta_tracks_incremental_lifecycle(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    try:
        assert store.ensure_paragraph_tokenized_fts_schema()
        first_hash = store.add_paragraph("第一条 tokenized meta 段落", source="test")

        conn = store._conn
        assert conn is not None
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM paragraph_tokenized_fts_meta WHERE key='paragraph_count'")
        assert cursor.fetchone()[0] == "1"

        second_hash = store.add_paragraph("第二条 tokenized meta 段落", source="test")
        cursor.execute("SELECT value FROM paragraph_tokenized_fts_meta WHERE key='paragraph_count'")
        assert cursor.fetchone()[0] == "2"

        assert store.mark_as_deleted([first_hash], "paragraph", reason="test_soft_delete") == 1
        cursor.execute("SELECT value FROM paragraph_tokenized_fts_meta WHERE key='paragraph_count'")
        assert cursor.fetchone()[0] == "1"

        assert store.revive_if_deleted(paragraph_hashes=[first_hash]) == 1
        cursor.execute("SELECT value FROM paragraph_tokenized_fts_meta WHERE key='paragraph_count'")
        assert cursor.fetchone()[0] == "2"

        assert store.physically_delete_paragraphs([first_hash, second_hash]) == 2
        cursor.execute("SELECT value FROM paragraph_tokenized_fts_meta WHERE key='paragraph_count'")
        assert cursor.fetchone()[0] == "0"
    finally:
        store.close()


def test_relation_support_batch_excludes_soft_deleted_paragraphs(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    try:
        live_hash = store.add_paragraph("关系支撑 live 段落", source="chat_summary:live")
        deleted_hash = store.add_paragraph("关系支撑 deleted 段落", source="chat_summary:deleted")
        relation_hash = store.add_relation("Alice", "记得", "蓝莓曲奇", source_paragraph=live_hash)
        assert store._conn is not None
        store._conn.execute(
            "INSERT OR IGNORE INTO paragraph_relations (paragraph_hash, relation_hash) VALUES (?, ?)",
            (deleted_hash, relation_hash),
        )
        store._conn.commit()

        assert store.mark_as_deleted([deleted_hash], "paragraph", reason="test_soft_delete") == 1

        grouped = store.get_paragraphs_by_relation_hashes([relation_hash])

        assert [item["hash"] for item in grouped[relation_hash]] == [live_hash]
    finally:
        store.close()


def test_sparse_backfill_keeps_reading_after_each_write_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    try:
        conn = store._resolve_conn()
        monkeypatch.setattr(store, "_tokenize_paragraph_for_fts", lambda text: text)
        conn.executemany(
            "INSERT INTO paragraphs(hash, content, is_deleted) VALUES (?, ?, ?)",
            [(str(i), f"token{i}", int(i == 2001)) for i in range(2002)],
        )
        conn.commit()
        assert store.ensure_paragraph_tokenized_fts_backfilled()
        assert conn.execute("SELECT COUNT(*) FROM paragraphs_tokenized_fts").fetchone()[0] == 2001
        # 模拟旧库已标注回填完成、实际仅有第一批的情况。
        conn.execute("DELETE FROM paragraphs_tokenized_fts WHERE CAST(paragraph_hash AS INTEGER) >= 1000")
        conn.commit()
        assert store.ensure_paragraph_tokenized_fts_backfilled()
        rows = conn.execute("SELECT paragraph_hash FROM paragraphs_tokenized_fts")
        assert {row[0] for row in rows} == {str(i) for i in range(2001)}
        assert store.ensure_paragraph_ngram_schema()
        assert store.ensure_paragraph_ngram_backfilled(n=2)
        rows = conn.execute("SELECT DISTINCT paragraph_hash FROM paragraph_ngrams")
        assert {row[0] for row in rows} == {str(i) for i in range(2001)}
    finally:
        store.close()


def test_tokenized_scope_preserves_text_ids_and_excludes_deleted_rows(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    try:
        conn = store._resolve_conn()
        assert store.ensure_paragraph_tokenized_fts_schema()
        conn.executemany(
            "INSERT INTO paragraphs(hash, content, is_deleted) VALUES (?, ?, ?)",
            [("7", "shared", 0), ("08", "shared", 0), ("8", "shared", 0), ("9", "shared", 1)],
        )
        conn.executemany(
            "INSERT INTO paragraphs_tokenized_fts(paragraph_hash, tokenized) VALUES (?, ?)",
            [("7", "shared"), ("08", "shared"), ("8", "shared"), ("9", "shared")],
        )
        all_rows = store.fts_search_tokenized_paragraphs_bm25("shared")
        assert {row["hash"] for row in all_rows} == {"7", "08", "8"}
        scoped = store.fts_search_tokenized_paragraphs_bm25("shared", allowed_hashes=["7", "08", "9"])
        assert scoped == [row for row in all_rows if row["hash"] != "8"]
        assert store.fts_search_tokenized_paragraphs_bm25("shared", allowed_hashes=[]) == []
    finally:
        store.close()


def test_window_reuses_only_unchanged_scope_and_committed_fts_rows(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    index = SparseBM25Index(metadata_store=store)
    try:
        first = store.add_paragraph("scopeprobe first", source="test")
        second = store.add_paragraph("scopeprobe second", source="test")
        assert index.ensure_loaded()
        conn = index._conn
        assert conn is not None
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        hits = index.search("scopeprobe", allowed_ids={first})
        assert [row["hash"] for row in hits] == [first]
        hits[0]["content"] = "modified"
        assert index.search("scopeprobe", allowed_ids={first})[0]["content"] == "scopeprobe first"
        assert sum(" MATCH " in sql for sql in statements) == 1
        assert index.search("scopeprobe", allowed_ids={second})[0]["hash"] == second
        conn.execute("UPDATE paragraphs SET content='scopeprobe temp' WHERE hash=?", (second,))
        assert index.search("scopeprobe", allowed_ids={second})[0]["content"] == "scopeprobe temp"
        conn.rollback()
        assert index.search("scopeprobe", allowed_ids={second})[0]["content"] == "scopeprobe second"
        with store.transaction() as writer:
            writer.execute("UPDATE paragraphs SET is_deleted=1 WHERE hash=?", (second,))
        assert index.search("scopeprobe", allowed_ids={second}) == []
        index.unload()
        assert not index._window_rows and index._window_ids is None
    finally:
        index.unload()
        store.close()


def test_common_fts_terms_use_shadow_rowids_without_changing_bm25(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path, cache_kib=8192)
    store.connect()
    index = SparseBM25Index(metadata_store=store)
    try:
        assert store.ensure_paragraph_tokenized_fts_schema()
        with store.transaction() as conn:
            conn.execute("""
                WITH RECURSIVE seq(i) AS (VALUES (1) UNION ALL SELECT i+1 FROM seq WHERE i < 32768)
                INSERT INTO paragraphs(hash, content) SELECT printf('%05d', i), 'common' FROM seq
            """)
            # 预分词表经历增量替换后行号与段落表不同，同分项仍按原来的命中顺序返回。
            conn.execute("""
                INSERT INTO paragraphs_tokenized_fts(rowid, paragraph_hash, tokenized)
                SELECT 40000 - rowid, hash, CASE WHEN hash='00001' THEN 'common rare' ELSE 'common' END
                FROM paragraphs
            """)
            store._refresh_paragraph_tokenized_fts_meta(conn)
        assert index.ensure_loaded()
        allowed = {"00001", "00003", "00005"}
        assert index.search("rare", allowed_ids=allowed)[0]["hash"] == "00001"
        assert index._window_rowids is None
        expected = store.fts_search_tokenized_paragraphs_bm25('"common"', allowed_hashes=allowed)
        hits = index.search("common", allowed_ids=allowed)
        assert index._window_rowids is not None
        assert {39995, 39997, 39999}.issubset(index._window_rowids)
        assert [(row["hash"], row["bm25_score"]) for row in hits] == [
            (row["hash"], row["bm25_score"]) for row in expected
        ]
        lookup = index._row_index
        assert lookup is not None
        assert [hit["hash"] for hit in index.search("common", allowed_ids={"00007"})] == ["00007"]
        assert index._row_index is lookup
        with store.transaction() as conn:
            conn.execute("UPDATE paragraphs_tokenized_fts SET rowid=50000 WHERE rowid=39999")
        assert index.search("common", allowed_ids=allowed) == hits
        assert index._row_index is not lookup
        assert index._window_rowids is not None
        assert {39995, 39997, 50000}.issubset(index._window_rowids)
        assert 39999 not in index._window_rowids
        # 同一会话再次遇到写入，直接读取该会话在新事务中的行号。
        with store.transaction() as conn:
            conn.execute("UPDATE paragraphs_tokenized_fts SET rowid=50001 WHERE rowid=50000")
        assert index.search("common", allowed_ids=allowed) == hits
        assert index._row_index is None
        assert index._window_rowids is not None
        assert set(index._window_rowids) == {39995, 39997, 50001}
        assert [hit["hash"] for hit in index.search("common", allowed_ids={"00007"})] == ["00007"]
        assert index._row_index is not None
    finally:
        index.unload()
        store.close()


def test_tokenized_shadow_index_does_not_commit_outer_transaction(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    try:
        paragraph_hash = store.add_paragraph("shadow index rollback probe 蓝莓曲奇", source="test")
        assert store.ensure_paragraph_tokenized_fts_schema()
        assert store.ensure_paragraph_tokenized_fts_backfilled()

        conn = store._conn
        assert conn is not None
        cursor = conn.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        assert conn.in_transaction is True

        assert store.fts_delete_tokenized_paragraph(paragraph_hash, conn=conn) is True
        assert conn.in_transaction is True

        cursor.execute("ROLLBACK")
        assert conn.in_transaction is False
        rows = store.fts_search_tokenized_paragraphs_bm25("蓝莓 曲奇", limit=5)
        assert {row["hash"] for row in rows} == {paragraph_hash}
    finally:
        store.close()


def test_primary_fts_delete_does_not_commit_outer_transaction(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    try:
        paragraph_hash = store.add_paragraph("primary fts rollback probe 蓝莓曲奇", source="test")
        assert store.fts_upsert_paragraph(paragraph_hash) is True

        conn = store.get_connection()
        conn.execute("BEGIN IMMEDIATE")
        assert store.fts_delete_paragraph(paragraph_hash, conn=conn) is True
        assert conn.in_transaction is True

        conn.rollback()
        rows = store.fts_search_bm25("蓝莓曲奇", limit=5)
        assert {row["hash"] for row in rows} == {paragraph_hash}
    finally:
        store.close()


def test_sparse_experimental_backend_is_explicitly_not_runtime_ready(tmp_path: Path) -> None:
    store = MetadataStore(data_dir=tmp_path)
    store.connect()
    index = None
    try:
        index = SparseBM25Index(
            metadata_store=store,
            config=SparseBM25Config(backend="tantivy"),
        )

        summary = index.warmup()

        assert summary["ok"] is False
        assert "实验接口" in summary["error"]
        assert index.loaded is False
    finally:
        if index is not None:
            index.unload()
        store.close()
