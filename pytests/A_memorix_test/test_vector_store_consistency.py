from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path
from typing import Any, List, cast
from unittest.mock import Mock
import json
import os
import shutil
import time

import numpy as np
import pytest

from src.A_memorix.core.storage import vector_store as vector_store_module
from src.A_memorix.core.storage.vector_store import (
    HAS_FAISS,
    ReadOnlyVectorStoreView,
    VectorStore,
    VectorStoreIntegrityError,
)
from src.common.atomic_file import open_shared_reader


pytestmark = pytest.mark.skipif(not HAS_FAISS, reason="Faiss 未安装")


def _require_fallback_index(store: VectorStore):
    index = store._fallback_index
    if index is None:
        raise AssertionError("fallback index 未初始化")
    return index


def _require_primary_index(store: VectorStore):
    index = store._index
    if index is None:
        raise AssertionError("index 未初始化")
    return index


class _SimulatedProcessExit(BaseException):
    pass


def _vector() -> np.ndarray:
    return np.asarray([[1.0, 0.0]], dtype=np.float32)


def _second_vector() -> np.ndarray:
    return np.asarray([[0.0, 1.0]], dtype=np.float32)


def _orthogonal_vectors() -> np.ndarray:
    return np.eye(4, dtype=np.float32)


@pytest.mark.parametrize("stride", [0, 1, 2, 7])
def test_vector_reads_bound_disk_blocks_and_preserve_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stride: int,
) -> None:
    dimension = 64
    keys = [str(i) for i in range(39)]
    store = VectorStore(dimension, data_dir=tmp_path, buffer_size=1)
    vectors = np.random.default_rng(19).standard_normal((len(keys), dimension), dtype=np.float32)
    store.add(vectors, keys)
    requested = keys[::stride] if stride else keys[:8] + keys[20:]
    reference = np.fromfile(store._bin_path, dtype=np.float16).reshape(-1, dimension).astype(np.float32)
    vector_store_module.faiss.normalize_L2(reference)
    monkeypatch.setattr(store, "REPLAY_BUFFER_BYTES", 3 * dimension * 8)
    open_path = Path.open
    reads = []

    def track_read(path, *args, **kwargs):
        reader = open_path(path, *args, **kwargs)
        if path == store._bin_path and args == ("rb",):
            read = reader.read

            def counted(size):
                reads.append((reader.tell(), size))
                return read(size)

            reader.read = counted
        return reader

    monkeypatch.setattr(Path, "open", track_read)
    batches = list(store.iter_vectors_by_ids([*reversed(requested), "absent", requested[0]], batch_size=5))
    assert [key for batch in batches for key in batch] == requested
    assert all(len(batch) == 5 for batch in batches[:-1])
    assert max(size for _, size in reads) <= 3 * dimension * 2
    if stride <= 2:
        assert sum(size for _, size in reads) == len(keys) * dimension * 2
        assert all(pos + size == following for (pos, size), (following, _) in pairwise(reads))
    else:
        assert reads == [(int(key) * dimension * 2, dimension * 2) for key in requested]
    for batch in batches:
        for key, value in batch.items():
            np.testing.assert_array_equal(value, reference[int(key)])
            assert value.flags.owndata


@pytest.mark.parametrize("deleted", [False, True])
def test_replay_byte_budget_preserves_rows_across_chunks(tmp_path, monkeypatch, deleted):
    dimension = 64
    rows = 23
    store = VectorStore(dimension, data_dir=tmp_path)
    vectors = np.random.default_rng(24).normal(size=(rows, dimension)).astype(np.float16)
    ids = np.arange(rows, dtype=">i8")
    vectors.tofile(store._bin_path)
    ids.tofile(store._ids_bin_path)
    if deleted:
        store._deleted_ids.update([0, 3, 4, rows - 1])
    monkeypatch.setattr(store, "REPLAY_BUFFER_BYTES", 2400)
    chunks = []

    def record_batch(batch, batch_ids):
        chunks.append((batch.copy(), batch_ids.copy()))

    store._replay_vectors_to_index(Mock(add_with_ids=record_batch))
    expected = vectors.astype(np.float32)
    vector_store_module.faiss.normalize_L2(expected)
    live = [i for i in range(rows) if i not in store._deleted_ids]
    assert len(chunks) > 1
    assert all(len(batch) <= (3 if deleted else 6) for batch, _ in chunks)
    np.testing.assert_array_equal(np.concatenate([batch for batch, _ in chunks]), expected[live])
    np.testing.assert_array_equal(np.concatenate([ids for _, ids in chunks]), live)


def _assert_unique_search_results(store: VectorStore, *, expected_count: int) -> None:
    ids, _scores = store.search(_orthogonal_vectors()[0], k=expected_count)

    assert len(ids) == expected_count
    assert len(set(ids)) == expected_count


def test_search_contention_visible_while_request_is_waiting(tmp_path):
    store = VectorStore(2, data_dir=tmp_path)
    store.add(_vector(), ["a"])
    assert not store.has_search_pressure(time.monotonic(), 2)
    with ThreadPoolExecutor(1) as pool:
        with store._lock:
            searching = pool.submit(store.search, _vector(), k=1)
            deadline = time.monotonic() + 3
            while not store.has_search_pressure(time.monotonic(), 2):
                assert time.monotonic() < deadline
                time.sleep(0.005)
            assert not searching.done()
        assert searching.result(3)[0] == ["a"]
    assert store.has_search_pressure(time.monotonic(), 2)
    assert not store.has_search_pressure(time.monotonic() + 3, 2)


def _convert_to_v1_with_fingerprint(data_dir: Path, fingerprint: dict[str, Any]) -> None:
    meta_path = data_dir / "vectors_metadata.json"
    metadata = json.loads(meta_path.read_text(encoding="utf-8"))
    metadata["schema_version"] = 1
    metadata.pop("binary_commit", None)
    metadata["embedding_fingerprint"] = fingerprint
    meta_path.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")


def _append_orphan_vector(data_dir: Path, *, orphan_id: str, vector: np.ndarray) -> None:
    with (data_dir / "vectors.bin").open("ab") as vector_file:
        vector_file.write(np.asarray(vector, dtype=np.float16).reshape(-1).tobytes())
    with (data_dir / "vectors_ids.bin").open("ab") as id_file:
        id_file.write(np.asarray([VectorStore._generate_id(orphan_id)], dtype=">i8").tobytes())


def test_search_applies_allowed_ids_before_top_k(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    store.add(
        np.asarray(
            [
                [1.0, 0.0],
                [0.99, 0.1],
                [0.8, 0.6],
            ],
            dtype=np.float32,
        ),
        ["outside-best", "outside-second", "allowed"],
    )

    ids, scores = store.search(
        np.asarray([1.0, 0.0], dtype=np.float32),
        k=1,
        allowed_ids={"allowed"},
    )

    assert ids == ["allowed"]
    assert scores == pytest.approx([0.8])


@pytest.mark.parametrize("trained", [False, True])
def test_narrow_scope_uses_one_filtered_index_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trained: bool
) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path, buffer_size=128)
    vectors = np.random.default_rng(7).normal(size=(128, 4)).astype(np.float32)
    store.add(vectors, [str(i) for i in range(128)])
    store.min_train_threshold = 4
    store.warmup_index(force_train=trained)
    all_ids, all_scores = store.search(vectors[0], k=128)
    allowed = {all_ids[-1], all_ids[-3], "absent"}
    expected = [(key, score) for key, score in zip(all_ids, all_scores, strict=True) if key in allowed]

    index = store._index if trained else store._fallback_index
    assert index is not None
    search = index.search
    calls = []

    def record_search(query, k, **kwargs):
        calls.append(k)
        return search(query, k, **kwargs)

    monkeypatch.setattr(index, "search", record_search)
    ids, scores = store.search(vectors[0], k=10, allowed_ids=allowed)
    assert list(zip(ids, scores, strict=True)) == expected
    assert calls == [2]


@pytest.mark.parametrize("trained", [False, True])
def test_scoped_search_preserves_global_tie_order(tmp_path: Path, trained: bool) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path, buffer_size=16)
    store.add(np.tile(_vector(), (16, 1)), [str(i) for i in range(16)])
    store.min_train_threshold = 1
    store.warmup_index(force_train=trained)
    index = store._index if trained else store._fallback_index
    assert index is not None
    allowed = {"0", "1", "2", "3"}
    # 旧检索先取 2*k 个全局候选；同分时保留这个窗口内的 FAISS 顺序。
    scores, ids = index.search(_vector(), 4)
    expected = [(store._int_to_str_map[i], float(s)) for i, s in zip(ids[0], scores[0], strict=True)]
    expected = [(key, score) for key, score in expected if key in allowed][:2]
    keys, scores = store.search(_vector(), k=2, allowed_ids=allowed)
    assert list(zip(keys, scores, strict=True)) == expected


def test_save_reuses_unchanged_index_and_publishes_restored_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path, buffer_size=1)
    store.add(np.eye(2, dtype=np.float32), ["a", "b"])
    store.min_train_threshold = 1
    assert store.warmup_index(force_train=True)["trained"]
    write_index = vector_store_module.faiss.write_index
    writes = []

    def record_write(index, filename):
        writes.append(index.ntotal)
        write_index(index, filename)

    monkeypatch.setattr(vector_store_module.faiss, "write_index", record_write)
    store.save()
    store.save(embedding_fingerprint={"hash": "new"})
    assert writes == [2]
    store.delete(["a"])
    store.save()
    store.restore(["a"])
    index_file = tmp_path / "vectors.index"
    before = index_file.read_bytes()

    def fail_publish(index, filename):
        write_index(index, filename)
        raise OSError("index write interrupted")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(vector_store_module.faiss, "write_index", fail_publish)
        with pytest.raises(OSError, match="index write interrupted"):
            store.save()
    assert index_file.read_bytes() == before
    store.save()
    assert writes == [2, 1, 2]
    (tmp_path / "vectors.index").unlink()
    store.save()
    assert writes == [2, 1, 2, 2]
    reloaded = VectorStore(dimension=2, data_dir=tmp_path)
    reloaded.load(expected_embedding_fingerprint={"hash": "new"})
    assert set(reloaded.search(_vector()[0], k=2)[0]) == {"a", "b"}


def test_reading_one_vector_skips_unmatched_payloads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path)
    vectors = np.random.default_rng(11).normal(size=(10100, 2)).astype(np.float32)
    store.add(vectors, [str(i) for i in range(len(vectors))])
    store.save()
    normalized_shapes = []
    normalize = vector_store_module.faiss.normalize_L2

    def record_normalize(block):
        normalized_shapes.append(block.shape)
        normalize(block)

    monkeypatch.setattr(vector_store_module.faiss, "normalize_L2", record_normalize)
    result = store.get_vectors(["10099", "absent", "10099"])
    assert list(result) == ["10099"]
    assert result["10099"] == pytest.approx(vectors[-1] / np.linalg.norm(vectors[-1]), abs=0.001)
    assert normalized_shapes == [(1, 2)]


def test_v1_owners_are_resolved_once_only_during_migration(tmp_path: Path) -> None:
    fingerprint = {"hash": "model"}
    store = VectorStore(dimension=2, data_dir=tmp_path)
    store.add(_vector(), ["active"])
    store.save(embedding_fingerprint=fingerprint)
    calls = []

    def resolve() -> List[str]:
        calls.append("loaded")
        return ["active"]

    def reload_store() -> None:
        VectorStore(dimension=2, data_dir=tmp_path).load(
            expected_embedding_fingerprint=fingerprint,
            v1_valid_hashes=resolve,
            v1_evidence_root=tmp_path / "evidence",
        )

    reload_store()
    assert calls == []
    path = tmp_path / "vectors_metadata.json"
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta["schema_version"] = 1
    meta.pop("binary_commit")
    path.write_text(json.dumps(meta), encoding="utf-8")
    reload_store()
    reload_store()
    assert calls == ["loaded"]
    assert json.loads(path.read_text(encoding="utf-8"))["schema_version"] == 2


def test_v1_id_mismatch_exposes_structured_integrity_error_and_trusted_view(tmp_path: Path) -> None:
    data_dir = tmp_path / "vectors"
    fingerprint = {"hash": "embedding-fingerprint-v1"}
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(np.asarray([[1.0, 0.0], [0.0, 1.0]], dtype=np.float32), ["known-a", "known-b"])
    store.save(embedding_fingerprint=fingerprint)
    _convert_to_v1_with_fingerprint(data_dir, fingerprint)
    _append_orphan_vector(data_dir, orphan_id="orphan", vector=np.asarray([1.0, 1.0], dtype=np.float32))

    reloaded = VectorStore(dimension=2, data_dir=data_dir)
    with pytest.raises(VectorStoreIntegrityError) as exc_info:
        reloaded.load(expected_embedding_fingerprint=fingerprint)

    error = exc_info.value
    assert error.error_code == "v1_id_set_mismatch"
    assert error.missing_count == 0
    assert error.unexpected_count == 1
    assert error.pair_aligned is True
    assert error.dimension_status == "matched"
    assert error.fingerprint_status == "matched"

    view = ReadOnlyVectorStoreView.open_trusted_v1(
        data_dir=data_dir,
        dimension=2,
        expected_embedding_fingerprint=fingerprint,
    )
    assert view.report.trusted_count == 2
    assert view.report.unexpected_count == 1
    assert view.report.coverage == 1.0
    assert set(view.get_vectors(["known-a", "known-b", "orphan"])) == {"known-a", "known-b"}
    ids, _scores = view.search(np.asarray([1.0, 0.0], dtype=np.float32), k=3)
    assert "orphan" not in ids
    with pytest.raises(RuntimeError, match="只读"):
        view.add(_vector(), ["new"])


def test_v1_reconciliation_preserves_active_rows_and_keeps_excluded_vectors(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "vectors"
    evidence_root = tmp_path / "vector_reconciliation_evidence"
    fingerprint = {"hash": "embedding-fingerprint-v1"}
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["active"])
    store.save(embedding_fingerprint=fingerprint)
    metadata_path = data_dir / "vectors_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata.update(
        {
            "schema_version": 1,
            "known_hashes": ["active", "missing", "inactive", "duplicate-active"],
            "deleted_ids": [],
        }
    )
    metadata.pop("binary_commit", None)
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    source_vectors = np.asarray(
        [
            [1.0, 0.0],
            [0.0, 1.0],
            [0.5, 0.5],
            [-1.0, 0.0],
            [0.0, -1.0],
        ],
        dtype=np.float16,
    )
    source_ids = np.asarray(
        [
            VectorStore._generate_id("active"),
            VectorStore._generate_id("tail"),
            VectorStore._generate_id("orphan"),
            VectorStore._generate_id("duplicate-active"),
            VectorStore._generate_id("duplicate-active"),
        ],
        dtype=">i8",
    )
    (data_dir / "vectors.bin").write_bytes(source_vectors.tobytes())
    (data_dir / "vectors_ids.bin").write_bytes(source_ids.tobytes())

    reloaded = VectorStore(dimension=2, data_dir=data_dir)
    reloaded.load(
        expected_embedding_fingerprint=fingerprint,
        v1_valid_hashes={"active", "tail", "missing", "current-only", "duplicate-active"},
        v1_evidence_root=evidence_root,
    )

    assert set(reloaded._known_hashes) == {"active", "tail"}
    assert reloaded.num_vectors == 2
    migrated_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert migrated_metadata["schema_version"] == 2
    assert migrated_metadata["binary_commit"]["id_bytes"] == 16
    evidence_dirs = list(evidence_root.iterdir())
    assert len(evidence_dirs) == 1
    report = json.loads((evidence_dirs[0] / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "completed"
    assert report["preserved"] == ["active"]
    assert report["recovered_tail"] == ["tail"]
    assert report["missing_requires_explicit_rebuild"] == ["current-only", "duplicate-active", "missing"]
    assert report["counts"] == {
        "source_rows": 5,
        "accepted_rows": 2,
        "excluded_rows": 3,
        "missing": 3,
    }
    with np.load(evidence_dirs[0] / "excluded_vectors.npz", allow_pickle=False) as evidence:
        assert evidence["row_indices"].tolist() == [2, 3, 4]
        assert evidence["int64_ids"].tolist() == source_ids[[2, 3, 4]].astype(np.int64).tolist()
        assert np.array_equal(evidence["vectors"], source_vectors[[2, 3, 4]])
    assert not (data_dir / "vectors_compaction.json").exists()
    assert not (data_dir / "vectors.bin.compaction.bak").exists()
    assert not (data_dir / "vectors_ids.bin.compaction.bak").exists()

    second = VectorStore(dimension=2, data_dir=data_dir)
    second.load(expected_embedding_fingerprint=fingerprint)
    assert set(second._known_hashes) == {"active", "tail"}
    assert len(list(evidence_root.iterdir())) == 1


def test_v1_reconciliation_pair_switch_failure_restores_source_and_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    evidence_root = tmp_path / "vector_reconciliation_evidence"
    fingerprint = {"hash": "embedding-fingerprint-v1"}
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["active"])
    store.save(embedding_fingerprint=fingerprint)
    _convert_to_v1_with_fingerprint(data_dir, fingerprint)
    _append_orphan_vector(data_dir, orphan_id="orphan", vector=np.asarray([0.0, 1.0], dtype=np.float32))
    original_files = {
        path.name: path.read_bytes()
        for path in (
            data_dir / "vectors.bin",
            data_dir / "vectors_ids.bin",
            data_dir / "vectors_metadata.json",
        )
    }
    original_replace = vector_store_module.replace_file

    def fail_id_pair_switch(source: str | Path, target: str | Path) -> None:
        source_path = Path(source)
        target_path = Path(target)
        if source_path == data_dir / "vectors_ids.bin.tmp" and target_path == data_dir / "vectors_ids.bin":
            raise OSError("injected V1 pair switch failure")
        original_replace(Path(source), Path(target))

    monkeypatch.setattr(vector_store_module, "replace_file", fail_id_pair_switch)
    interrupted = VectorStore(dimension=2, data_dir=data_dir)
    with pytest.raises(OSError, match="injected V1 pair switch failure"):
        interrupted.load(
            expected_embedding_fingerprint=fingerprint,
            v1_valid_hashes={"active"},
            v1_evidence_root=evidence_root,
        )

    for file_name, payload in original_files.items():
        assert (data_dir / file_name).read_bytes() == payload
    assert not (data_dir / "vectors_compaction.json").exists()
    assert not (data_dir / "vectors.bin.compaction.bak").exists()
    assert not (data_dir / "vectors_ids.bin.compaction.bak").exists()
    first_evidence_dir = next(evidence_root.iterdir())
    first_report = json.loads((first_evidence_dir / "report.json").read_text(encoding="utf-8"))
    assert first_report["status"] == "prepared"
    assert (first_evidence_dir / "excluded_vectors.npz").exists()

    monkeypatch.setattr(vector_store_module, "replace_file", original_replace)
    retried = VectorStore(dimension=2, data_dir=data_dir)
    retried.load(
        expected_embedding_fingerprint=fingerprint,
        v1_valid_hashes={"active"},
        v1_evidence_root=evidence_root,
    )

    assert set(retried._known_hashes) == {"active"}
    assert json.loads((data_dir / "vectors_metadata.json").read_text(encoding="utf-8"))["schema_version"] == 2
    assert first_evidence_dir.exists()


def test_trusted_v1_view_rejects_missing_fingerprint_without_mutation(tmp_path: Path) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["known"])
    store.save()
    _convert_to_v1_with_fingerprint(data_dir, {})
    before = {path.name: path.read_bytes() for path in data_dir.iterdir() if path.is_file()}

    with pytest.raises(VectorStoreIntegrityError) as exc_info:
        ReadOnlyVectorStoreView.open_trusted_v1(
            data_dir=data_dir,
            dimension=2,
            expected_embedding_fingerprint={"hash": "current"},
        )

    assert exc_info.value.error_code == "legacy_view_incompatible"
    assert exc_info.value.fingerprint_status == "missing"
    after = {path.name: path.read_bytes() for path in data_dir.iterdir() if path.is_file()}
    assert after == before


@pytest.mark.parametrize("invalid_deleted_ids", [{"unexpected": 1}, ["invalid"], [True]])
def test_trusted_v1_view_rejects_invalid_deleted_ids(
    tmp_path: Path,
    invalid_deleted_ids: object,
) -> None:
    data_dir = tmp_path / "vectors"
    fingerprint = {"hash": "embedding-fingerprint-v1"}
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["known"])
    store.save(embedding_fingerprint=fingerprint)
    _convert_to_v1_with_fingerprint(data_dir, fingerprint)
    metadata_path = data_dir / "vectors_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["deleted_ids"] = invalid_deleted_ids
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(VectorStoreIntegrityError) as exc_info:
        ReadOnlyVectorStoreView.open_trusted_v1(
            data_dir=data_dir,
            dimension=2,
            expected_embedding_fingerprint=fingerprint,
        )

    assert exc_info.value.error_code == "legacy_view_metadata_invalid"


def test_trusted_v1_batches_preserve_index_bytes_and_tie_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vectors = np.array([[1, 0], [0, 0], [1, 0], [0, 1], [1, 0], [1, -1], [2, 1]], dtype=np.float16)
    names = [f"key-{i}" for i in range(len(vectors))]
    ids = np.asarray([VectorStore._generate_id(name) for name in names], dtype=np.int64)
    order = [4, 3, 0, 5, 2, 1, 6]
    fingerprint = {"hash": "batch-test"}
    meta = {
        "schema_version": 1,
        "dimension": 2,
        "known_hashes": [names[i] for i in order],
        "embedding_fingerprint": fingerprint,
    }
    (tmp_path / "vectors_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    vectors.tofile(tmp_path / "vectors.bin")
    ids.astype(">i8").tofile(tmp_path / "vectors_ids.bin")

    faiss = vector_store_module.faiss
    reference = faiss.IndexIDMap2(faiss.IndexFlatIP(2))
    rows = vectors[order].astype(np.float32)
    faiss.normalize_L2(rows)
    reference.add_with_ids(rows, ids[order])
    normalize = faiss.normalize_L2
    batch_sizes = []

    def record_batch(block: np.ndarray) -> None:
        batch_sizes.append(len(block))
        normalize(block)

    monkeypatch.setattr(VectorStore, "REPLAY_BUFFER_BYTES", 32)
    monkeypatch.setattr(faiss, "normalize_L2", record_batch)
    view = ReadOnlyVectorStoreView.open_trusted_v1(
        data_dir=tmp_path,
        dimension=2,
        expected_embedding_fingerprint=fingerprint,
    )
    assert batch_sizes == [2, 2, 2, 1]
    np.testing.assert_array_equal(faiss.serialize_index(view._index), faiss.serialize_index(reference))
    query = np.asarray([[1, 0]], dtype=np.float32)
    expected_scores, expected_ids = reference.search(query, 3)
    owners = dict(zip(ids, names, strict=True))
    result_names, scores = view.search(query, k=3)
    assert result_names == [owners[i] for i in expected_ids[0]]
    np.testing.assert_array_equal(scores, expected_scores[0])


def test_trusted_v1_view_uses_only_unique_intersection_for_missing_and_duplicate_ids(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "vectors"
    fingerprint = {"hash": "embedding-fingerprint-v1"}
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=8)
    store.add(
        np.asarray(
            [
                [1.0, 0.0],
                [0.0, 1.0],
                [1.0, 1.0],
                [1.0, -1.0],
            ],
            dtype=np.float32,
        ),
        ["known-a", "known-b", "known-c", "known-d"],
    )
    store.save(embedding_fingerprint=fingerprint)
    _convert_to_v1_with_fingerprint(data_dir, fingerprint)
    disk_ids = [
        VectorStore._generate_id("known-a"),
        VectorStore._generate_id("known-b"),
        VectorStore._generate_id("known-b"),
        VectorStore._generate_id("orphan"),
    ]
    (data_dir / "vectors_ids.bin").write_bytes(np.asarray(disk_ids, dtype=">i8").tobytes())

    reloaded = VectorStore(dimension=2, data_dir=data_dir)
    with pytest.raises(VectorStoreIntegrityError) as exc_info:
        reloaded.load(expected_embedding_fingerprint=fingerprint)
    assert exc_info.value.missing_count == 2
    assert exc_info.value.unexpected_count == 2

    view = ReadOnlyVectorStoreView.open_trusted_v1(
        data_dir=data_dir,
        dimension=2,
        expected_embedding_fingerprint=fingerprint,
    )
    assert view.report.trusted_count == 1
    assert view.report.coverage == pytest.approx(0.25)
    assert view.report.missing_count == 2
    assert view.report.unexpected_count == 2
    assert set(view.get_vectors(["known-a", "known-b", "known-c", "known-d", "orphan"])) == {"known-a"}


def test_v2_dimension_and_fingerprint_mismatch_are_structured_and_non_mutating(
    tmp_path: Path,
) -> None:
    dimension_dir = tmp_path / "dimension"
    dimension_store = VectorStore(dimension=4, data_dir=dimension_dir, buffer_size=1)
    dimension_store.add(np.eye(1, 4, dtype=np.float32), ["known"])
    dimension_store.save(embedding_fingerprint={"hash": "current"})
    dimension_before = {path.name: path.read_bytes() for path in dimension_dir.iterdir() if path.is_file()}

    with pytest.raises(VectorStoreIntegrityError) as dimension_error:
        VectorStore(dimension=2, data_dir=dimension_dir).load(expected_embedding_fingerprint={"hash": "current"})
    assert dimension_error.value.error_code == "v2_dimension_mismatch"
    assert dimension_error.value.dimension_status == "mismatched"
    assert {path.name: path.read_bytes() for path in dimension_dir.iterdir() if path.is_file()} == dimension_before

    fingerprint_dir = tmp_path / "fingerprint"
    fingerprint_store = VectorStore(dimension=2, data_dir=fingerprint_dir, buffer_size=1)
    fingerprint_store.add(_vector(), ["known"])
    fingerprint_store.save(embedding_fingerprint={"hash": "old"})
    fingerprint_before = {path.name: path.read_bytes() for path in fingerprint_dir.iterdir() if path.is_file()}

    with pytest.raises(VectorStoreIntegrityError) as fingerprint_error:
        VectorStore(dimension=2, data_dir=fingerprint_dir).load(expected_embedding_fingerprint={"hash": "current"})
    assert fingerprint_error.value.error_code == "v2_fingerprint_mismatch"
    assert fingerprint_error.value.fingerprint_status == "mismatched"
    assert {path.name: path.read_bytes() for path in fingerprint_dir.iterdir() if path.is_file()} == fingerprint_before


def test_vector_id_map_cache_detects_equal_size_membership_change(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors")
    store._known_hashes = {"old"}
    store._invalidate_id_map()
    old_map = dict(store._int_to_str_map)

    store._known_hashes = {"new"}
    store._invalidate_id_map()

    assert old_map != store._int_to_str_map
    assert set(store._int_to_str_map.values()) == {"new"}


def test_vector_compaction_removes_deleted_hash_and_allows_readd(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    assert store.add(_vector(), ["relation-1"]) == 1
    assert store.delete(["relation-1"]) == 1

    store.rebuild_index()

    assert "relation-1" not in store
    assert store.add(_vector(), ["relation-1"]) == 1


def test_vector_compaction_journal_restores_consistent_backup(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    store.add(_vector(), ["relation-1"])
    store.save()
    original_bin = store._bin_path.read_bytes()
    original_ids = store._ids_bin_path.read_bytes()
    shutil.copy2(store._bin_path, store._bin_backup_path)
    shutil.copy2(store._ids_bin_path, store._ids_backup_path)
    store._bin_path.write_bytes(b"broken")
    store._compaction_journal_path.write_text(
        json.dumps(
            {
                "version": 2,
                "transaction_id": "interrupted-compaction",
                "base_vector_bytes": len(original_bin),
                "base_id_bytes": len(original_ids),
                "target_vector_bytes": 8,
                "target_id_bytes": 16,
            }
        ),
        encoding="utf-8",
    )

    store._recover_interrupted_compaction_unlocked()

    assert store._bin_path.read_bytes() == original_bin
    assert store._ids_bin_path.read_bytes() == original_ids
    assert not store._compaction_journal_path.exists()


def test_recovery_pair_replacement_keeps_independent_readers_on_old_files(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path)
    store._bin_path.write_bytes(b"old-vectors")
    store._ids_bin_path.write_bytes(b"old-ids")
    store._bin_recovery_tmp_path.write_bytes(b"new-vectors")
    store._ids_recovery_tmp_path.write_bytes(b"new-ids")
    with (
        open(store._bin_path, "rb", opener=open_shared_reader) as vectors,
        open(store._ids_bin_path, "rb", opener=open_shared_reader) as ids,
    ):
        assert not store._pinned_readers
        store._replace_compaction_recovery_pair_unlocked()
        assert (vectors.read(), ids.read()) == (b"old-vectors", b"old-ids")
        assert (store._bin_path.read_bytes(), store._ids_bin_path.read_bytes()) == (b"new-vectors", b"new-ids")


def test_untrained_search_flushes_each_vector_to_fallback_once(tmp_path: Path) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path / "vectors")
    ids = ["vector-1", "vector-2", "vector-3", "vector-4"]

    assert store.add(_orthogonal_vectors(), ids) == 4
    assert _require_fallback_index(store).ntotal == 0

    _assert_unique_search_results(store, expected_count=4)

    assert _require_fallback_index(store).ntotal == 4
    assert store._bin_count == 4


def test_untrained_save_and_repeated_search_do_not_grow_fallback(tmp_path: Path) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path / "vectors")
    ids = ["vector-1", "vector-2", "vector-3", "vector-4"]
    store.add(_orthogonal_vectors(), ids)

    store.save()
    assert _require_fallback_index(store).ntotal == 4
    assert store._bin_count == 4

    store.save()
    _assert_unique_search_results(store, expected_count=4)

    assert _require_fallback_index(store).ntotal == 4
    assert store._bin_count == 4


def test_buffer_threshold_and_search_do_not_duplicate_untrained_vector(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)

    assert store.add(_vector(), ["vector-1"]) == 1
    assert _require_fallback_index(store).ntotal == 1

    ids, _scores = store.search(_vector()[0], k=1)

    assert ids == ["vector-1"]
    assert _require_fallback_index(store).ntotal == 1
    assert store._bin_count == 1


def test_training_transition_keeps_one_index_entry_per_vector(tmp_path: Path) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path / "vectors")
    store.min_train_threshold = 4
    ids = ["vector-1", "vector-2", "vector-3", "vector-4"]
    store.add(_orthogonal_vectors(), ids)

    summary = store.warmup_index(force_train=True)

    assert summary["ok"] is True
    assert summary["trained"] is True
    assert summary["index_ntotal"] == 4
    assert summary["fallback_ntotal"] == 0
    _assert_unique_search_results(store, expected_count=4)
    assert _require_primary_index(store).ntotal == 4


@pytest.mark.parametrize("failure", ["interrupted", "wrong_id"])
def test_failed_sq8_replay_preserves_flat_and_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path)
    store.min_train_threshold = 1
    keys = ["a", "b", "c", "deleted"]
    vectors = _orthogonal_vectors()
    store.add(vectors, keys)
    store.save()
    store.delete(["deleted"])
    original_flat = store._fallback_index
    before = store.search(vectors[2], k=4)
    replay = store._replay_vectors_to_index

    def broken_replay(candidate) -> None:
        replay(candidate)
        candidate.remove_ids(np.array([store._generate_id("c")], dtype=np.int64))
        if failure == "interrupted":
            raise OSError("interrupted replay")
        candidate.add_with_ids(vectors[2:3], np.array([store._generate_id("wrong")], dtype=np.int64))

    with monkeypatch.context() as fault:
        fault.setattr(store, "_replay_vectors_to_index", broken_replay)
        failed = store.warmup_index(force_train=True)

    assert not failed["ok"] and not failed["trained"] and failed["error"]
    assert store._fallback_index is original_flat
    assert store.search(vectors[2], k=4) == before
    assert store.search(vectors[2], k=1, allowed_ids={"c"})[0] == ["c"]
    store.save()
    assert not (tmp_path / "vectors.index").exists()
    assert store.needs_training(1)

    success = store.warmup_index(force_train=True)
    assert success["ok"] and success["trained"]
    assert success["index_ntotal"] == 3 and success["fallback_ntotal"] == 0
    assert store._fallback_index is not original_flat
    assert set(store.search(vectors[2], k=4)[0]) == {"a", "b", "c"}
    assert store.restore(["deleted"]) == 1
    store.save()
    reloaded = VectorStore(dimension=4, data_dir=tmp_path)
    reloaded.load()
    assert reloaded.search(vectors[3], k=4) == store.search(vectors[3], k=4)


def test_auto_train_failure_keeps_buffered_add_searchable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path, buffer_size=1024)
    ids = [str(i) for i in range(10000)]
    rows = np.random.default_rng(29).normal(size=(len(ids), 2)).astype(np.float32)
    store.add(rows[:9950], ids[:9950])
    flat = store._fallback_index

    def fail(candidate) -> None:
        raise OSError("training replay interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(store, "_replay_vectors_to_index", fail)
        assert store.add(rows[9950:], ids[9950:]) == 50
    assert store._fallback_index is flat and not store._is_trained
    for pos in (0, 9949, 9950, 9999):
        assert store.search(rows[pos], k=1, allowed_ids={ids[pos]})[0] == [ids[pos]]
    assert store.warmup_index()["index_ntotal"] == len(ids)


def test_compaction_replay_failure_keeps_committed_pair_and_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path)
    store.min_train_threshold = 1
    store.add(_orthogonal_vectors(), ["a", "b", "c", "d"])
    assert store.warmup_index()["trained"]
    store.delete(["d"])
    store.save()
    paths = [store._bin_path, store._ids_bin_path, tmp_path / "vectors.index"]
    before = [p.read_bytes() for p in paths]
    hits = store.search(_orthogonal_vectors()[1], k=4)

    def fail(candidate) -> None:
        raise OSError("compaction replay interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(store, "_replay_vectors_to_index", fail)
        with pytest.raises(OSError, match="compaction replay interrupted"):
            store.rebuild_index()
    assert [p.read_bytes() for p in paths] == before
    metadata = json.loads((tmp_path / "vectors_metadata.json").read_text("utf-8"))
    assert metadata["deleted_ids"] == [store._generate_id("d")]
    assert store.search(_orthogonal_vectors()[1], k=4) == hits
    assert store.is_tombstoned("d") and not store._compaction_journal_path.exists()
    store.rebuild_index()
    assert store.num_vectors == 3 and not store.is_tombstoned("d")


def test_runtime_training_threshold_respects_store_minimum(tmp_path: Path) -> None:
    store = VectorStore(dimension=4, data_dir=tmp_path / "vectors")
    store.add(_orthogonal_vectors(), ["vector-1", "vector-2", "vector-3", "vector-4"])

    assert store.needs_training(4) is False

    store.min_train_threshold = 4
    assert store.needs_training(4) is True

    summary = store.warmup_index(force_train=True)

    assert summary["trained"] is True
    assert store.needs_training(4) is False


def test_add_rejects_tombstoned_id_without_mutating_store(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    assert store.add(_vector(), ["relation-1"]) == 1
    assert store.delete(["relation-1"]) == 1
    bin_before = store._bin_path.read_bytes()
    ids_before = store._ids_bin_path.read_bytes()
    deleted_before = set(store._deleted_ids)
    known_before = set(store._known_hashes)

    with pytest.raises(ValueError, match="restore"):
        store.add(_second_vector(), ["relation-1"])

    assert store._bin_path.read_bytes() == bin_before
    assert store._ids_bin_path.read_bytes() == ids_before
    assert store._deleted_ids == deleted_before
    assert store._known_hashes == known_before
    assert store._bin_count == 1
    assert _require_fallback_index(store).ntotal == 0
    assert "relation-1" not in store


def test_restore_reuses_persisted_vector_without_duplicate_or_disk_growth(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    assert store.add(_vector(), ["relation-1"]) == 1
    assert store.delete(["relation-1"]) == 1
    bin_size_before = store._bin_path.stat().st_size
    ids_size_before = store._ids_bin_path.stat().st_size

    assert store.restore(["relation-1"]) == 1

    assert "relation-1" in store
    assert store._bin_count == 1
    assert store._bin_path.stat().st_size == bin_size_before
    assert store._ids_bin_path.stat().st_size == ids_size_before
    assert _require_fallback_index(store).ntotal == 1
    ids, _scores = store.search(_vector()[0], k=2)
    assert ids == ["relation-1"]
    np.testing.assert_allclose(store.get_vectors(["relation-1"])["relation-1"], _vector()[0])

    # 已恢复 ID 再次执行 restore 是无副作用的幂等操作。
    assert store.restore(["relation-1", "relation-1"]) == 0
    assert store._bin_count == 1
    assert _require_fallback_index(store).ntotal == 1


def test_restored_vector_survives_save_and_reload_without_duplicate(tmp_path: Path) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["relation-1"])
    store.delete(["relation-1"])
    assert store.restore(["relation-1"]) == 1
    store.save()

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()
    summary = reloaded.warmup_index(force_train=False)

    assert summary["bin_count"] == 1
    assert summary["fallback_ntotal"] == 1
    assert "relation-1" in reloaded
    ids, _scores = reloaded.search(_vector()[0], k=2)
    assert ids == ["relation-1"]
    np.testing.assert_allclose(reloaded.get_vectors(["relation-1"])["relation-1"], _vector()[0])


def test_restore_returns_missing_after_compaction_and_allows_clean_add(tmp_path: Path) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    store.add(_vector(), ["relation-1"])
    store.delete(["relation-1"])
    store.rebuild_index()

    assert store.restore(["relation-1"]) == 0
    assert "relation-1" not in store
    assert store._bin_count == 0

    assert store.add(_second_vector(), ["relation-1"]) == 1
    assert store._bin_count == 1
    assert "relation-1" in store
    ids, _scores = store.search(_second_vector()[0], k=2)
    assert ids == ["relation-1"]


def test_restore_index_failure_keeps_tombstone_and_removes_partial_entry(tmp_path: Path) -> None:
    class FailAfterWriteIndex:
        def __init__(self, delegate: Any) -> None:
            self.delegate = delegate

        @property
        def ntotal(self) -> int:
            return int(self.delegate.ntotal)

        def remove_ids(self, ids: np.ndarray) -> Any:
            return self.delegate.remove_ids(ids)

        def add_with_ids(self, vectors: np.ndarray, ids: np.ndarray) -> None:
            self.delegate.add_with_ids(vectors, ids)
            raise RuntimeError("injected restore failure")

    store = VectorStore(dimension=2, data_dir=tmp_path / "vectors", buffer_size=1)
    store.add(_vector(), ["relation-1"])
    store.delete(["relation-1"])
    fallback_index = store._fallback_index
    if fallback_index is None:
        raise AssertionError("fallback index 未初始化")
    store._fallback_index = cast(Any, FailAfterWriteIndex(fallback_index))

    with pytest.raises(RuntimeError, match="injected restore failure"):
        store.restore(["relation-1"])

    assert "relation-1" not in store
    assert store.num_vectors == 0
    assert store._generate_id("relation-1") in store._deleted_ids
    assert _require_fallback_index(store).ntotal == 0
    assert store._bin_count == 1


def test_append_pair_second_file_failure_rolls_back_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    store.add(_vector(), ["vector-1"])
    store.save()
    committed_vector_bytes = store._bin_path.stat().st_size
    committed_id_bytes = store._ids_bin_path.stat().st_size

    original_sync_append = store._sync_append

    def fail_id_append(path: Path, payload: bytes) -> None:
        if path == store._ids_bin_path:
            raise OSError("injected ID append failure")
        original_sync_append(path, payload)

    monkeypatch.setattr(store, "_sync_append", fail_id_append)
    store.add(_second_vector(), ["vector-2"])
    with pytest.raises(OSError, match="injected ID append failure"):
        store.save()

    assert store._bin_path.stat().st_size == committed_vector_bytes
    assert store._ids_bin_path.stat().st_size == committed_id_bytes
    assert store._write_buffer_ids == [store._generate_id("vector-2")]
    assert store._bin_count == 1
    assert not store._append_journal_path.exists()

    monkeypatch.setattr(store, "_sync_append", original_sync_append)
    store.save()

    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=2)
    assert store._bin_path.stat().st_size == committed_vector_bytes + 4
    assert store._ids_bin_path.stat().st_size == committed_id_bytes + 8
    ids, _scores = store.search(_second_vector()[0], k=2)
    assert ids[0] == "vector-2"
    assert store.delete(["vector-2"]) == 1
    assert store.restore(["vector-2"]) == 1
    assert store.search(_second_vector()[0], k=2)[0][0] == "vector-2"


def test_load_rolls_back_process_exit_between_pair_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    store.add(_vector(), ["vector-1"])
    store.save()
    committed_vector_bytes = store._bin_path.stat().st_size
    committed_id_bytes = store._ids_bin_path.stat().st_size
    original_sync_append = store._sync_append

    def exit_during_id_append(path: Path, payload: bytes) -> None:
        if path == store._ids_bin_path:
            raise _SimulatedProcessExit()
        original_sync_append(path, payload)

    monkeypatch.setattr(store, "_sync_append", exit_during_id_append)
    store.add(_second_vector(), ["vector-2"])
    with pytest.raises(_SimulatedProcessExit):
        store.save()

    assert store._bin_path.stat().st_size == committed_vector_bytes + 4
    assert store._ids_bin_path.stat().st_size == committed_id_bytes
    assert store._append_journal_path.exists()

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    reloaded.load()
    reloaded.warmup_index(force_train=False)

    assert reloaded._bin_path.stat().st_size == committed_vector_bytes
    assert reloaded._ids_bin_path.stat().st_size == committed_id_bytes
    assert not reloaded._append_journal_path.exists()
    assert "vector-1" in reloaded
    assert "vector-2" not in reloaded
    assert reloaded.search(_vector()[0], k=2)[0] == ["vector-1"]
    assert reloaded.delete(["vector-1"]) == 1
    assert reloaded.restore(["vector-1"]) == 1


def test_load_rolls_back_complete_pair_when_metadata_was_not_committed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    store.add(_vector(), ["vector-1"])
    store.save()
    committed_vector_bytes = store._bin_path.stat().st_size
    committed_id_bytes = store._ids_bin_path.stat().st_size
    original_write_json = vector_store_module._write_json_object

    def exit_before_metadata_commit(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "vectors_metadata.json":
            raise _SimulatedProcessExit()
        original_write_json(path, payload)

    monkeypatch.setattr(vector_store_module, "_write_json_object", exit_before_metadata_commit)
    store.add(_second_vector(), ["vector-2"])
    with pytest.raises(_SimulatedProcessExit):
        store.save()

    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=2)
    assert store._append_journal_path.exists()

    monkeypatch.setattr(vector_store_module, "_write_json_object", original_write_json)
    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    reloaded.load()
    reloaded.warmup_index(force_train=False)

    assert reloaded._bin_path.stat().st_size == committed_vector_bytes
    assert reloaded._ids_bin_path.stat().st_size == committed_id_bytes
    assert "vector-1" in reloaded
    assert "vector-2" not in reloaded
    assert reloaded.search(_vector()[0], k=2)[0] == ["vector-1"]


def test_load_keeps_pair_when_metadata_commit_precedes_journal_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    store.add(_vector(), ["vector-1"])
    store.save()
    store.add(_second_vector(), ["vector-2"])

    def exit_before_journal_removal() -> None:
        raise _SimulatedProcessExit()

    monkeypatch.setattr(store, "_finalize_append_commit_unlocked", exit_before_journal_removal)
    with pytest.raises(_SimulatedProcessExit):
        store.save()

    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=2)
    assert store._append_journal_path.exists()

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=16)
    reloaded.load()
    reloaded.warmup_index(force_train=False)

    assert reloaded._vector_pair_matches(reloaded._bin_path, reloaded._ids_bin_path, expected_count=2)
    assert not reloaded._append_journal_path.exists()
    assert "vector-1" in reloaded
    assert "vector-2" in reloaded
    assert reloaded.search(_second_vector()[0], k=2)[0][0] == "vector-2"


def test_consecutive_flushes_share_transaction_and_second_failure_keeps_first_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    assert store.add(_vector(), ["vector-1"]) == 1
    first_journal = json.loads(store._append_journal_path.read_text(encoding="utf-8"))
    original_sync_append = store._sync_append

    def fail_second_id_append(path: Path, payload: bytes) -> None:
        if path == store._ids_bin_path:
            raise OSError("injected second batch failure")
        original_sync_append(path, payload)

    monkeypatch.setattr(store, "_sync_append", fail_second_id_append)
    with pytest.raises(OSError, match="injected second batch failure"):
        store.add(_second_vector(), ["vector-2"])

    after_failure = json.loads(store._append_journal_path.read_text(encoding="utf-8"))
    assert after_failure["transaction_id"] == first_journal["transaction_id"]
    assert after_failure["target_vector_bytes"] == first_journal["target_vector_bytes"]
    assert after_failure["target_id_bytes"] == first_journal["target_id_bytes"]
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=1)
    assert _require_fallback_index(store).ntotal == 1
    assert store._write_buffer_ids == [store._generate_id("vector-2")]

    monkeypatch.setattr(store, "_sync_append", original_sync_append)
    store.save()

    assert not store._append_journal_path.exists()
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=2)
    assert _require_fallback_index(store).ntotal == 2
    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()
    reloaded.warmup_index(force_train=False)
    assert set(reloaded.search(np.asarray([1.0, 1.0], dtype=np.float32), k=2)[0]) == {
        "vector-1",
        "vector-2",
    }


def test_compaction_commits_pending_append_before_rewriting_pair(tmp_path: Path) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.add(_second_vector(), ["vector-2"])
    assert store._append_journal_path.exists()
    assert store.delete(["vector-1"]) == 1

    store.rebuild_index()

    assert not store._append_journal_path.exists()
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=1)
    assert "vector-1" not in store
    assert "vector-2" in store
    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()
    reloaded.warmup_index(force_train=False)
    assert "vector-1" not in reloaded
    assert "vector-2" in reloaded
    assert reloaded.search(_second_vector()[0], k=2)[0] == ["vector-2"]


@pytest.mark.parametrize(
    ("vector_bytes", "id_bytes"),
    [
        (b"\x00" * 4, b""),
        (b"\x00" * 8, b"\x00" * 8),
        (b"\x00", b"\x00" * 8),
    ],
)
def test_load_rejects_unjournaled_vector_pair_mismatch(
    tmp_path: Path,
    vector_bytes: bytes,
    id_bytes: bytes,
) -> None:
    data_dir = tmp_path / "vectors"
    data_dir.mkdir()
    (data_dir / "vectors.bin").write_bytes(vector_bytes)
    (data_dir / "vectors_ids.bin").write_bytes(id_bytes)
    store = VectorStore(dimension=2, data_dir=data_dir)

    with pytest.raises(RuntimeError, match="不完整记录|记录数不一致"):
        store.load()


def test_load_rejects_unjournaled_missing_pair_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "vectors"
    data_dir.mkdir()
    (data_dir / "vectors.bin").write_bytes(b"\x00" * 4)
    store = VectorStore(dimension=2, data_dir=data_dir)

    with pytest.raises(RuntimeError, match="必须成对存在"):
        store.load()


def test_load_rebuilds_trained_index_when_id_multiset_is_from_wrong_generation(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.min_train_threshold = 1
    store.add(_vector(), ["vector-1"])
    assert store.warmup_index(force_train=True)["trained"] is True
    store.save()

    wrong_index = vector_store_module.faiss.IndexIDMap2(vector_store_module.faiss.IndexFlatIP(2))
    wrong_index.add_with_ids(
        _second_vector(),
        np.asarray([store._generate_id("vector-2")], dtype=np.int64),
    )
    vector_store_module.faiss.write_index(wrong_index, str(data_dir / "vectors.index"))

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()

    assert reloaded._faiss_id_multiset(reloaded._index) == {
        reloaded._generate_id("vector-1"): 1,
    }
    assert reloaded.search(_vector()[0], k=2)[0] == ["vector-1"]
    assert "vector-2" not in reloaded


def test_load_rejects_pair_that_exceeds_v2_metadata_commit_length(tmp_path: Path) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.save()

    with store._bin_path.open("ab") as vector_file:
        vector_file.write(_second_vector().astype(np.float16).tobytes())
    with store._ids_bin_path.open("ab") as id_file:
        id_file.write(np.asarray([store._generate_id("vector-2")], dtype=">i8").tobytes())

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    with pytest.raises(RuntimeError, match="提交长度与成对文件不一致"):
        reloaded.load()


def test_compaction_switch_without_metadata_commit_rolls_back_whole_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.add(_second_vector(), ["vector-2"])
    store.save()
    store.delete(["vector-1"])
    original_write_json = vector_store_module._write_json_object

    def exit_after_compaction_switch(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "vectors_metadata.json" and store._compaction_journal_path.exists():
            raise _SimulatedProcessExit()
        original_write_json(path, payload)

    monkeypatch.setattr(vector_store_module, "_write_json_object", exit_after_compaction_switch)
    with pytest.raises(_SimulatedProcessExit):
        store.rebuild_index()

    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=1)
    assert store._compaction_journal_path.exists()
    assert store._bin_backup_path.exists()
    assert store._ids_backup_path.exists()

    monkeypatch.setattr(vector_store_module, "_write_json_object", original_write_json)
    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()
    reloaded.warmup_index(force_train=False)

    # canonical metadata 未提交，整个 pair 回到压缩前的 2 条；
    # tombstone 已在切换前持久化，所以活动索引仍只有 vector-2。
    assert reloaded._vector_pair_matches(reloaded._bin_path, reloaded._ids_bin_path, expected_count=2)
    assert not reloaded._compaction_journal_path.exists()
    assert "vector-1" not in reloaded
    assert "vector-2" in reloaded
    assert reloaded.search(_second_vector()[0], k=2)[0] == ["vector-2"]


def test_compaction_backup_recovery_is_reentrant_after_first_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.add(_second_vector(), ["vector-2"])
    store.save()
    store.delete(["vector-1"])
    original_write_json = vector_store_module._write_json_object

    def exit_after_compaction_switch(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "vectors_metadata.json" and store._compaction_journal_path.exists():
            raise _SimulatedProcessExit()
        original_write_json(path, payload)

    monkeypatch.setattr(vector_store_module, "_write_json_object", exit_after_compaction_switch)
    with pytest.raises(_SimulatedProcessExit):
        store.rebuild_index()
    monkeypatch.setattr(vector_store_module, "_write_json_object", original_write_json)

    first_recovery = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)

    def exit_after_first_recovery_replace() -> None:
        os.replace(first_recovery._bin_recovery_tmp_path, first_recovery._bin_path)
        raise _SimulatedProcessExit()

    monkeypatch.setattr(
        first_recovery,
        "_replace_compaction_recovery_pair_unlocked",
        exit_after_first_recovery_replace,
    )
    with pytest.raises(_SimulatedProcessExit):
        first_recovery.load()

    assert first_recovery._compaction_journal_path.exists()
    assert first_recovery._bin_backup_path.exists()
    assert first_recovery._ids_backup_path.exists()
    assert first_recovery._bin_path.stat().st_size // 4 == 2
    assert first_recovery._ids_bin_path.stat().st_size // 8 == 1

    second_recovery = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    second_recovery.load()
    second_recovery.warmup_index(force_train=False)

    assert second_recovery._vector_pair_matches(
        second_recovery._bin_path,
        second_recovery._ids_bin_path,
        expected_count=2,
    )
    assert not second_recovery._compaction_journal_path.exists()
    assert not second_recovery._bin_backup_path.exists()
    assert not second_recovery._ids_backup_path.exists()
    assert second_recovery.search(_second_vector()[0], k=2)[0] == ["vector-2"]


def test_compaction_metadata_commit_before_cleanup_keeps_canonical_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.add(_second_vector(), ["vector-2"])
    store.save()
    store.delete(["vector-1"])

    def exit_before_compaction_cleanup() -> None:
        raise _SimulatedProcessExit()

    monkeypatch.setattr(
        store,
        "_finalize_compaction_commit_unlocked",
        exit_before_compaction_cleanup,
    )
    with pytest.raises(_SimulatedProcessExit):
        store.rebuild_index()

    assert store._compaction_journal_path.exists()
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=1)

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()

    assert reloaded._vector_pair_matches(reloaded._bin_path, reloaded._ids_bin_path, expected_count=1)
    assert not reloaded._compaction_journal_path.exists()
    assert not reloaded._bin_backup_path.exists()
    assert not reloaded._ids_backup_path.exists()
    assert "vector-1" not in reloaded
    assert "vector-2" in reloaded
    assert reloaded.search(_second_vector()[0], k=2)[0] == ["vector-2"]


def test_compaction_metadata_oserror_allows_same_instance_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.add(_second_vector(), ["vector-2"])
    store.save()
    assert store.delete(["vector-1"]) == 1
    original_write_json = vector_store_module._write_json_object
    failure_count = 0

    def fail_first_canonical_metadata(path: Path, payload: dict[str, Any]) -> None:
        nonlocal failure_count
        if path.name == "vectors_metadata.json" and store._compaction_journal_path.exists() and failure_count == 0:
            failure_count += 1
            raise OSError("injected canonical metadata failure")
        original_write_json(path, payload)

    monkeypatch.setattr(vector_store_module, "_write_json_object", fail_first_canonical_metadata)
    with pytest.raises(OSError, match="injected canonical metadata failure"):
        store.rebuild_index()

    # 第一次失败时内存已是压缩后状态，持久化基线仍为 2 行 + tombstone。
    assert store._bin_count == 1
    assert store._known_hashes == {"vector-2"}
    assert store._deleted_ids == set()
    assert store._compaction_journal_path.exists()

    # 同一实例直接重试：先回滚 pair，再从已提交 metadata 恢复
    # known/deleted/bin_count/index，随后重新压缩并提交。
    store.rebuild_index()

    assert failure_count == 1
    assert store._bin_count == 1
    assert store._known_hashes == {"vector-2"}
    assert store._deleted_ids == set()
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=1)
    assert store.search(_second_vector()[0], k=2)[0] == ["vector-2"]

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()

    assert reloaded._bin_count == 1
    assert reloaded._known_hashes == {"vector-2"}
    assert reloaded._deleted_ids == set()
    assert reloaded.search(_second_vector()[0], k=2)[0] == ["vector-2"]


def test_compaction_runtime_reload_failure_keeps_transaction_for_same_instance_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "vectors"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.add(_second_vector(), ["vector-2"])
    store.save()
    assert store.delete(["vector-1"]) == 1
    original_write_json = vector_store_module._write_json_object
    metadata_failure_count = 0

    def fail_first_canonical_metadata(path: Path, payload: dict[str, Any]) -> None:
        nonlocal metadata_failure_count
        if (
            path.name == "vectors_metadata.json"
            and store._compaction_journal_path.exists()
            and metadata_failure_count == 0
        ):
            metadata_failure_count += 1
            raise OSError("injected canonical metadata failure")
        original_write_json(path, payload)

    monkeypatch.setattr(vector_store_module, "_write_json_object", fail_first_canonical_metadata)
    with pytest.raises(OSError, match="injected canonical metadata failure"):
        store.rebuild_index()

    original_reload_runtime = store._reload_runtime_after_compaction_rollback_unlocked
    reload_failure_count = 0

    def fail_first_runtime_reload() -> None:
        nonlocal reload_failure_count
        if reload_failure_count == 0:
            reload_failure_count += 1
            raise OSError("injected runtime reload failure")
        original_reload_runtime()

    monkeypatch.setattr(
        store,
        "_reload_runtime_after_compaction_rollback_unlocked",
        fail_first_runtime_reload,
    )
    with pytest.raises(OSError, match="injected runtime reload failure"):
        store.rebuild_index()

    # pair 已恢复到基线，但运行时尚未重载；journal 和成对备份不能提前清理。
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=2)
    assert store._compaction_journal_path.exists()
    assert store._bin_backup_path.exists()
    assert store._ids_backup_path.exists()

    store.rebuild_index()

    assert metadata_failure_count == 1
    assert reload_failure_count == 1
    assert not store._compaction_journal_path.exists()
    assert not store._bin_backup_path.exists()
    assert not store._ids_backup_path.exists()
    assert store._vector_pair_matches(store._bin_path, store._ids_bin_path, expected_count=1)
    assert store._known_hashes == {"vector-2"}
    assert store._deleted_ids == set()
    assert store.search(_second_vector()[0], k=2)[0] == ["vector-2"]

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()

    assert reloaded._vector_pair_matches(reloaded._bin_path, reloaded._ids_bin_path, expected_count=1)
    assert reloaded._known_hashes == {"vector-2"}
    assert reloaded._deleted_ids == set()
    assert reloaded.search(_second_vector()[0], k=2)[0] == ["vector-2"]


def test_cleanup_checkpoint_defers_compaction_and_restores_threshold_batch(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "cleanup-checkpoint-threshold"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=2048)
    vector_ids = [f"vector-{index}" for index in range(1002)]
    vectors = np.repeat(_vector(), len(vector_ids), axis=0)
    store.add(vectors, vector_ids)
    store.save()
    baseline_pair_sizes = store._vector_pair_sizes_unlocked()

    checkpoint_token = store.begin_cleanup_checkpoint()
    assert store.delete(vector_ids[:1001]) == 1001
    assert store._cleanup_compaction_deferred is True
    assert store._vector_pair_sizes_unlocked() == baseline_pair_sizes
    with pytest.raises(RuntimeError, match="checkpoint 活动期间禁止手工压缩"):
        store.rebuild_index()

    store.rollback_cleanup_checkpoint(checkpoint_token)

    assert store.num_vectors == len(vector_ids)
    assert store._known_hashes == set(vector_ids)
    assert store._deleted_ids == set()
    assert store._vector_pair_sizes_unlocked() == baseline_pair_sizes
    assert all(vector_id in store for vector_id in vector_ids)


def test_cleanup_checkpoint_commit_validation_failure_can_rollback_and_unlock(
    tmp_path: Path,
) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path / "checkpoint-commit-validation", buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.save()
    checkpoint_token = store.begin_cleanup_checkpoint()
    store.delete(["vector-1"])

    with pytest.raises(RuntimeError, match="tombstone 不一致"):
        store.commit_cleanup_checkpoint(checkpoint_token)
    store.rollback_cleanup_checkpoint(checkpoint_token)

    assert "vector-1" in store
    second_checkpoint = store.begin_cleanup_checkpoint()
    store.rollback_cleanup_checkpoint(second_checkpoint)
    assert "vector-1" in store


def test_broken_cleanup_checkpoint_blocks_reads_but_new_instance_can_reload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "checkpoint-broken-read-guard"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.save()
    checkpoint_token = store.begin_cleanup_checkpoint()
    store.delete(["vector-1"])

    def fail_rollback_truncate(_path: Path, _size: int) -> None:
        raise OSError("injected checkpoint rollback failure")

    monkeypatch.setattr(store, "_truncate_and_sync", fail_rollback_truncate)
    with pytest.raises(RuntimeError, match="checkpoint 回滚失败"):
        store.rollback_cleanup_checkpoint(checkpoint_token)

    with pytest.raises(RuntimeError, match="禁止继续读写"):
        store.search(_vector()[0], k=1)
    with pytest.raises(RuntimeError, match="禁止继续读写"):
        store.get_vectors(["vector-1"])
    with pytest.raises(RuntimeError, match="禁止继续读写"):
        _ = "vector-1" in store
    with pytest.raises(RuntimeError, match="禁止继续读写"):
        _ = store.num_vectors
    rejected_operations = [
        lambda: store.add(_second_vector(), ["vector-2"]),
        lambda: store.restore(["vector-1"]),
        lambda: store.is_tombstoned("vector-1"),
        lambda: store.delete(["vector-1"]),
        lambda: store.rebuild_index(),
        lambda: store.save(),
        lambda: store.migrate_legacy_npy(),
        lambda: store.load(),
        lambda: store.clear(),
        lambda: store.has_data(),
        lambda: store.needs_training(1),
        lambda: store.warmup_index(force_train=False),
        lambda: list(store.iter_vectors_by_ids(["vector-1"])),
    ]
    for operation in rejected_operations:
        with pytest.raises(RuntimeError, match="禁止继续读写"):
            operation()

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()
    reloaded.warmup_index(force_train=False)

    assert "vector-1" in reloaded
    assert reloaded.num_vectors == 1
    assert reloaded.search(_vector()[0], k=1)[0] == ["vector-1"]


def test_clear_removes_committed_state_and_reloads_as_empty(tmp_path: Path) -> None:
    data_dir = tmp_path / "clear-committed-state"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.save()

    store.clear()

    assert store.has_data() is False
    assert store.num_vectors == 0
    assert not (data_dir / "vectors_metadata.json").exists()
    assert not (data_dir / "vectors.index").exists()
    assert (data_dir / "vectors.bin").stat().st_size == 0
    assert (data_dir / "vectors_ids.bin").stat().st_size == 0

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()

    assert reloaded.has_data() is False
    assert reloaded.num_vectors == 0
    assert reloaded.search(_vector()[0], k=1)[0] == []


def test_clear_pair_switch_failure_restores_committed_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clear-switch-rollback"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.save()
    original_replace = vector_store_module.replace_file

    def fail_id_pair_switch(source: str | Path, target: str | Path) -> None:
        if Path(source).name == "vectors_ids.bin.tmp":
            raise OSError("injected clear pair switch failure")
        original_replace(Path(source), Path(target))

    monkeypatch.setattr(vector_store_module, "replace_file", fail_id_pair_switch)

    with pytest.raises(OSError, match="injected clear pair switch failure"):
        store.clear()

    assert store.has_data() is True
    assert store.num_vectors == 1
    assert "vector-1" in store
    assert store.search(_vector()[0], k=1)[0] == ["vector-1"]


def test_interrupted_clear_before_metadata_commit_recovers_previous_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "clear-interrupted-before-metadata"
    store = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    store.add(_vector(), ["vector-1"])
    store.save()
    original_write_json = vector_store_module._write_json_object

    def interrupt_metadata_commit(path: Path, payload: dict[str, Any]) -> None:
        if path.name == "vectors_metadata.json" and store._compaction_journal_path.exists():
            raise _SimulatedProcessExit("injected clear metadata interruption")
        original_write_json(path, payload)

    monkeypatch.setattr(vector_store_module, "_write_json_object", interrupt_metadata_commit)

    with pytest.raises(_SimulatedProcessExit, match="injected clear metadata interruption"):
        store.clear()

    reloaded = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    reloaded.load()

    assert reloaded.has_data() is True
    assert reloaded.num_vectors == 1
    assert "vector-1" in reloaded
    assert reloaded.search(_vector()[0], k=1)[0] == ["vector-1"]


def test_clear_accepts_committed_pair_from_previous_dimension(tmp_path: Path) -> None:
    data_dir = tmp_path / "clear-previous-dimension"
    previous = VectorStore(dimension=2, data_dir=data_dir, buffer_size=1)
    previous.add(_vector(), ["vector-1"])
    previous.save()

    current = VectorStore(dimension=4, data_dir=data_dir, buffer_size=1)
    current.clear()

    assert current.has_data() is False
    assert current.num_vectors == 0
    assert (data_dir / "vectors.bin").stat().st_size == 0
    assert (data_dir / "vectors_ids.bin").stat().st_size == 0

    reloaded = VectorStore(dimension=4, data_dir=data_dir, buffer_size=1)
    reloaded.load()
    assert reloaded.num_vectors == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_unverified_index_is_rebuilt_before_native_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    store = VectorStore(dimension=2, data_dir=tmp_path, buffer_size=1)
    store.add(_vector(), ["one"])
    store._force_train_small_data()
    store.save()

    meta_path = tmp_path / "vectors_metadata.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if legacy:
        del meta["index_sha256"]
    else:
        meta["index_sha256"] = "0" * 64
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    def reject_unverified_read(path: str) -> None:
        pytest.fail(f"Attempted native load of unverified index: {path}")

    with monkeypatch.context() as patch:
        patch.setattr(vector_store_module.faiss, "read_index", reject_unverified_read)
        VectorStore(dimension=2, data_dir=tmp_path).load()

    repaired_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert repaired_meta["index_sha256"] == store._file_sha256(tmp_path / "vectors.index")
    reopened = VectorStore(dimension=2, data_dir=tmp_path)
    reopened.load()
    assert reopened.search(_vector(), k=1)[0] == ["one"]
