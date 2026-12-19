from pathlib import Path

import numpy as np
import pytest

from src.A_memorix.core.retrieval import topic_graph_retriever as topic_graph
from src.A_memorix.core.storage.vector_store import VectorStore


def test_missing_relation_vectors_share_zero_storage(tmp_path: Path) -> None:
    store = VectorStore(dimension=2048, data_dir=tmp_path)
    ids = [str(i) for i in range(2048)]
    matrix, valid = topic_graph.TopicImportanceSolver._fetch_vectors_matrix(
        store,
        ids,
        2048,
        typed_prefix="relation:",
    )

    assert matrix.shape == (2048, 2048) and matrix.dtype == np.float32
    assert matrix.strides == (0, 0) and not matrix.flags.writeable
    assert matrix[0, 0] == 0 and not valid.any()


def test_replay_keeps_original_rows_across_append_delete_and_file_replacement(tmp_path: Path) -> None:
    store = VectorStore(dimension=8, data_dir=tmp_path)
    keys = [str(i) for i in range(32)]
    source = np.random.default_rng(6).standard_normal((len(keys), 8), dtype=np.float32)
    store.add(source[:-1], keys[:-1])
    store.delete([keys[5]])
    wanted = [keys[i] for i in (30, 5, 0, 31)]
    reference, _ = topic_graph.TopicImportanceSolver._fetch_vectors_matrix(store, wanted, 8)
    positions = {key: row for row, key in enumerate(wanted)}
    with store.open_vector_replay(positions) as restore:
        assert restore is not None
        out = np.full_like(reference, np.nan)
        restore(out)
        saved = out.copy()
        assert not np.any(saved[[1, 3]])
        assert topic_graph._l2_normalize_rows(out)[0].tobytes() == reference.tobytes()
        store.add(source[-1:], keys[-1:])
        store._flush_write_buffer()
        store.delete([keys[0]])
        store.clear()
        store.add(-source, keys)
        store._flush_write_buffer()
        out.fill(np.nan)
        restore(out)
        assert out.tobytes() == saved.tobytes()
    with pytest.raises(ValueError, match="closed file"):
        restore(out)
    with store.open_vector_replay({"missing": 0}) as empty:
        assert empty is None
    assert not store._pinned_readers


def test_replay_preserves_uncommitted_tail_during_rollback_and_releases_after_error(tmp_path: Path) -> None:
    store = VectorStore(dimension=8, data_dir=tmp_path)
    vectors = np.eye(3, 8, dtype=np.float32)
    store.add(vectors[:1], ["first"])
    store.save()
    store.add(vectors[1:2], ["second"])
    with pytest.raises(RuntimeError, match="cancel build"):
        with store.open_vector_replay({"second": 0, "first": 1}) as restore:
            assert restore is not None
            store.clear()
            store.add(vectors[2:], ["third"])
            store._flush_write_buffer()
            out = np.empty((2, 8), dtype=np.float32)
            restore(out)
            np.testing.assert_array_equal(out, vectors[[1, 0]])
            raise RuntimeError("cancel build")
    assert not store._pinned_readers
    assert not list(tmp_path.glob("*.rollback"))
    np.testing.assert_array_equal(store.get_vectors(["third"])["third"], vectors[2])


def test_replay_still_reads_original_mapping_after_compaction(tmp_path: Path) -> None:
    store = VectorStore(dimension=8, data_dir=tmp_path)
    vectors = np.eye(8, dtype=np.float32)
    keys = [str(i) for i in range(len(vectors))]
    store.add(vectors, keys)
    store.save()
    with store.open_vector_replay({key: i for i, key in enumerate(keys)}) as restore:
        assert restore is not None
        store.delete(["1"])
        store.rebuild_index()
        out = np.empty_like(vectors)
        restore(out)
        np.testing.assert_array_equal(out, vectors)
    assert "1" not in store and not store._pinned_readers


def test_mixed_relation_vectors_keep_original_rows_and_scores(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = VectorStore(dimension=8, data_dir=tmp_path)
    ids = [str(i) for i in range(520)]
    keys = ["relation:1", "1", "256", "relation:519"]
    vectors = np.random.default_rng(7).normal(size=(len(keys), 8)).astype(np.float32)
    store.add(vectors, keys)
    stored = store.get_vectors(keys)
    expected = np.zeros((len(ids), 8), dtype=np.float32)
    expected[[1, 256, 519]] = [stored["relation:1"], stored["256"], stored["relation:519"]]
    expected, expected_valid = topic_graph._l2_normalize_rows(expected)
    batch_rows = []
    norm = np.linalg.norm

    def record_norm(block: np.ndarray, *, axis: int) -> np.ndarray:
        batch_rows.append(len(block))
        return norm(block, axis=axis)

    monkeypatch.setattr(np.linalg, "norm", record_norm)
    actual, valid = topic_graph.TopicImportanceSolver._fetch_vectors_matrix(
        store,
        ids,
        8,
        typed_prefix="relation:",
    )
    assert actual.tobytes() == expected.tobytes()
    np.testing.assert_array_equal(valid, expected_valid)
    assert sum(batch_rows) == len(ids) and max(batch_rows) < len(ids)


def test_normalize_owned_and_strided_rows_preserves_values_and_ownership() -> None:
    source = np.random.default_rng(97).standard_normal((519, 22), dtype=np.float32)
    source[[0, 255, 256, 518]] = 0
    original = source.copy()
    strided = source[:, ::2]
    expected = strided.copy()
    norms = np.linalg.norm(expected, axis=1)
    valid = norms > 1e-8
    expected[valid] /= norms[valid, None]

    normalized, mask = topic_graph._l2_normalize_rows(strided)
    assert normalized.tobytes() == expected.tobytes()
    np.testing.assert_array_equal(mask, valid)
    np.testing.assert_array_equal(source, original)

    owned = strided.copy()
    normalized, mask = topic_graph._l2_normalize_rows(owned, copy=False)
    assert normalized is owned and normalized.tobytes() == expected.tobytes()
    np.testing.assert_array_equal(mask, valid)
