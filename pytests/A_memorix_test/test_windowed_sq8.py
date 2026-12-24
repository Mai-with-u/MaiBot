from pathlib import Path
from shutil import copytree
from typing import List, Tuple
from unittest.mock import patch

import json
import numpy as np
import pytest

from src.A_memorix.core.storage import vector_store as storage, windowed_sq8
from src.A_memorix.core.storage.vector_store import VectorStore

faiss = pytest.importorskip("faiss")
pytestmark = pytest.mark.skipif(
    not hasattr(faiss, "ZeroCopyIOReader") or not hasattr(faiss, "IO_FLAG_MMAP_IFC"),
    reason="当前 FAISS 不支持 SQ8 编码分块访问",
)

WindowedSQ8 = storage.WindowedSQ8


def _sample() -> Tuple[np.ndarray, List[str]]:
    vectors = np.random.default_rng(715).standard_normal((93, 32), dtype=np.float32)
    vectors[::7] = vectors[3]
    return vectors, [f"paragraph-{i}" for i in range(len(vectors))]


def _store(path: Path, budget: int = 1) -> VectorStore:
    store = VectorStore(32, data_dir=path, buffer_size=16, index_cache_mib=budget)
    vectors, keys = _sample()
    store.add(vectors[:64], keys[:64])
    assert store.warmup_index(force_train=True)["trained"]
    store.add(vectors[64:], keys[64:])
    return store


def test_pending_codes_use_index_directory(tmp_path: Path) -> None:
    directory = tmp_path / "bounded"
    with patch.object(windowed_sq8, "TemporaryFile", wraps=windowed_sq8.TemporaryFile) as temporary:
        store = _store(directory)
        temporary.assert_called_with(mode="w+b", dir=directory)
        store.save()
        temporary.reset_mock()
        restored = VectorStore(32, data_dir=directory, index_cache_mib=1)
        restored.load()
        vectors, _ = _sample()
        restored.add(vectors[:1], ["after-restart"])
        restored.save()
        temporary.assert_called_with(mode="w+b", dir=directory)


def test_windowed_matches_native_across_writes_and_restarts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(WindowedSQ8, "BLOCK_BYTES", 32 * 5)
    vectors, keys = _sample()
    native = _store(tmp_path / "native", 0)
    bounded = _store(tmp_path / "bounded")
    queries = np.vstack([vectors[3:13], np.zeros(32, dtype=np.float32)])

    def compare() -> None:
        assert isinstance(bounded._index, WindowedSQ8)
        bounded._index.cache_bytes = 512
        for allowed in (None, keys[:5], keys[::3], keys[7:], [], ["missing"], keys[::10]):
            for k in (1, 8):
                expected = [native.search(q, k=k, allowed_ids=allowed) for q in queries]
                assert bounded.search_batch(queries, k=k, allowed_ids=allowed) == expected
        for store in (native, bounded):
            store.save()
        assert native.data_dir is not None and bounded.data_dir is not None
        assert (native.data_dir / "vectors.index").read_bytes() == (bounded.data_dir / "vectors.index").read_bytes()

    compare()
    for store in (native, bounded):
        store.delete(keys[::10])
    compare()
    for allowed in (keys[:4], keys[::10]):
        for _ in range(2):
            assert bounded.search(queries[0], 8, False, allowed) == native.search(queries[0], 8, False, allowed)
    for store in (native, bounded):
        assert store.restore(keys[::20]) == len(keys[::20])
    compare()
    bounded = VectorStore(32, data_dir=tmp_path / "bounded", index_cache_mib=1)
    bounded.load()
    compare()
    for store in (native, bounded):
        store.add(vectors[:3], ["a", "b", "c"])
    compare()
    for store in (native, bounded):
        store.delete(keys + ["a", "b", "c"])
    compare()
    bounded.load()
    assert bounded.search(queries[0]) == ([], [])


def test_windowed_reuses_scope_and_scans_once_per_batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    store.save()
    store.load()
    index = store._index
    assert isinstance(index, WindowedSQ8)
    index.cache_bytes = 600
    vectors, keys = _sample()
    blocks = index._blocks
    scans = []

    def count_blocks(rows=None):
        scans.append(None if rows is None else len(rows))
        yield from blocks(rows)

    monkeypatch.setattr(index, "_blocks", count_blocks)
    store.save()
    assert not scans
    expected = store.search(vectors[1], k=2, allowed_ids=keys[1:6])
    assert store.search(vectors[1], k=2, allowed_ids=keys[5:0:-1]) == expected
    assert scans == [5]
    store.add(vectors[:1], ["unrelated"])
    assert store.search(vectors[1], k=2, allowed_ids=keys[1:6]) == expected
    assert scans == [5]
    store.search(vectors[1], k=2, allowed_ids=keys[8:12])
    store.search_batch(vectors[1:7], k=4)
    assert scans == [5, 4, None]
    store.delete([keys[8]])
    assert keys[8] not in store.search(vectors[8], k=4, allowed_ids=keys[8:12])[0]
    assert store.restore([keys[8]]) == 1
    assert keys[8] in store.search(vectors[8], k=4, allowed_ids=keys[8:12])[0]
    store.save()


def test_global_batch_reuses_prefix_until_delete_or_scope_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(WindowedSQ8, "BLOCK_BYTES", 5 * 32)
    native = _store(tmp_path / "native", 0)
    store = _store(tmp_path / "bounded")
    store.save()
    store.load()
    index = store._index
    assert isinstance(index, WindowedSQ8)
    index.cache_bytes = 17 * 32
    vectors, keys = _sample()
    queries = np.vstack([vectors[:19], np.zeros(32, dtype=np.float32)])
    blocks = index._blocks
    reads = []

    def count_blocks(rows=None, *, skip=0):
        read = 0
        for block in blocks(rows, skip=skip):
            read += len(block)
            yield block
        reads.append((skip, read))

    monkeypatch.setattr(index, "_blocks", count_blocks)

    def compare(skip: int, count: int) -> None:
        reads.clear()
        assert store.search_batch(queries, k=8) == [native.search(q, k=8) for q in queries]
        assert reads == [(skip, count)]
        assert index._prefix is not None
        assert index._prefix.nbytes == index.cache_bytes

    compare(0, 93)
    compare(17, 76)
    for pool in (native, store):
        pool.add(vectors[:2], ["new-a", "new-b"])
    compare(17, 78)
    for pool in (native, store):
        pool.delete([keys[1], keys[-1]])
    assert index._prefix is None
    compare(0, 93)
    assert store.search(queries[2], k=2, allowed_ids=keys[2:6]) == native.search(
        queries[2],
        k=2,
        allowed_ids=keys[2:6],
    )
    assert index._prefix is None and index._cache is not None


def test_large_batch_splits_scoring_without_changing_ties(tmp_path: Path) -> None:
    vectors = np.random.default_rng(412).standard_normal((512, 32), dtype=np.float32)
    vectors[::4] = vectors[0]
    native = VectorStore(32, data_dir=tmp_path)
    native.add(vectors, [str(i) for i in range(len(vectors))])
    assert native.warmup_index(force_train=True)["trained"]
    native.save()
    store = VectorStore(32, data_dir=tmp_path, index_cache_mib=1)
    store.load()
    assert isinstance(store._index, WindowedSQ8)
    store._index.cache_bytes = 32 * 480
    queries = vectors[:160]
    assert store.search_batch(queries, k=8) == [native.search(q, k=8) for q in queries]
    assert store._index.search(queries[:0], 8)[0].shape == (0, 8)


def test_overlapping_windows_reuse_only_unchanged_global_queries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vectors = np.random.default_rng(305).standard_normal((4099, 256), dtype=np.float32)
    vectors[::9] = vectors[2]
    keys = [str(i) for i in range(len(vectors))]
    native = VectorStore(256, data_dir=tmp_path / "native")
    native.add(vectors, keys)
    assert native.warmup_index(force_train=True)["trained"]
    native.save()
    assert native.data_dir is not None
    copytree(native.data_dir, tmp_path / "bounded")
    store = VectorStore(256, data_dir=tmp_path / "bounded", index_cache_mib=1)
    store.load()
    index = store._index
    assert isinstance(index, WindowedSQ8)
    scan = index._scan
    batches = []

    def count_scan(query, k, positions, labels):
        batches.append(len(query))
        return scan(query, k, positions, labels)

    monkeypatch.setattr(index, "_scan", count_scan)
    queries = vectors[:20].copy()
    aggregate = vectors[25]

    def compare(k: int = 8) -> None:
        expected = [native.search(q, k=k) for q in queries]
        result = store.search_batch(queries, k=k)
        assert result == expected
        result[0][0].clear()
        result[1][1].clear()
        assert store.search(aggregate, k=5) == native.search(aggregate, k=5)

    compare()
    compare()
    assert batches == [20, 1]
    queries = np.vstack([queries[1:], vectors[20]])
    compare()
    assert batches == [20, 1, 1]
    queries = queries[::-1]
    compare()
    compare(9)
    assert batches == [20, 1, 1, 20]
    assert index._prefix is not None
    assert index._prefix.nbytes + sum(a.nbytes for entry in index._recent.values() for a in entry) <= index.cache_bytes
    for pool in (native, store):
        pool.add(vectors[20:21], ["new"])
    compare(9)
    assert batches[-2:] == [20, 1]
    for pool in (native, store):
        pool.delete([keys[2]])
    assert not index._recent
    compare(9)
    for pool in (native, store):
        assert pool.restore([keys[2]]) == 1
    assert not index._recent
    compare(9)
    assert store.search(aggregate, k=5, allowed_ids=keys[:100]) == native.search(aggregate, k=5, allowed_ids=keys[:100])
    assert not index._recent
    store.save()
    store.load()
    compare()
    assert store.data_dir is not None
    path = store.data_dir / "vectors.index"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    with pytest.raises(RuntimeError, match="快照已被替换"):
        store.search_batch(queries, k=8)


@pytest.mark.parametrize("global_search", [False, True])
def test_windowed_rejects_replaced_snapshot_even_on_cache_hit(tmp_path: Path, global_search: bool) -> None:
    store = _store(tmp_path)
    store.save()
    vectors, keys = _sample()
    assert isinstance(store._index, WindowedSQ8)
    store._index.cache_bytes = len(vectors) * 32
    allowed = None if global_search else keys[:5]
    store.search(vectors[1], k=2, allowed_ids=allowed)
    path = tmp_path / "vectors.index"
    replacement = tmp_path / "replacement"
    replacement.write_bytes(path.read_bytes())
    replacement.replace(path)
    with pytest.raises(RuntimeError, match="快照已被替换"):
        store.search(vectors[1], k=2, allowed_ids=allowed)


def test_windowed_reuses_only_unchanged_metadata_fingerprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    fingerprint = {"hash": "first", "models": ["a"]}
    store.save(embedding_fingerprint=fingerprint)
    fingerprint["models"].append("modified")
    path = tmp_path / "vectors_metadata.json"
    read = storage._read_json_object

    def reject_metadata_read(source: Path):
        if source == path:
            pytest.fail("元数据未变时不应为继承指纹重读所有 ID")
        return read(source)

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_read_json_object", reject_metadata_read)
        store.save()
    meta = read(path)
    assert meta["embedding_fingerprint"] == {"hash": "first", "models": ["a"]}
    meta["embedding_fingerprint"] = {"hash": "replacement"}
    path.write_text(json.dumps(meta), encoding="utf-8")
    store.save()
    assert read(path)["embedding_fingerprint"] == {"hash": "replacement"}


def test_windowed_failed_snapshot_validation_keeps_previous_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    store.save()
    path = tmp_path / "vectors.index"
    original = path.read_bytes()
    vectors, _ = _sample()
    store.add(vectors[:1], ["added"])
    search = store.search(vectors[0])

    def fail_validation(*args):
        raise RuntimeError("validation failed")

    with monkeypatch.context() as patch:
        patch.setattr(WindowedSQ8, "open", fail_validation)
        with pytest.raises(RuntimeError, match="validation failed"):
            store.save()
    assert path.read_bytes() == original
    assert store.search(vectors[0]) == search
    store.save()
    native = VectorStore(32, data_dir=tmp_path)
    native.load()
    assert native.search(vectors[0]) == search


def test_windowed_preserves_legacy_flat_scores(tmp_path: Path) -> None:
    native = _store(tmp_path, 0)
    native.save()
    vectors, keys = _sample()
    flat = faiss.IndexIDMap2(faiss.IndexFlatIP(32))
    faiss.normalize_L2(vectors)
    flat.add_with_ids(vectors, np.asarray([native._generate_id(k) for k in keys], dtype=np.int64))
    faiss.write_index(flat, str(tmp_path / "vectors.index"))
    metadata_path = tmp_path / "vectors_metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf8"))
    metadata["index_sha256"] = native._file_sha256(tmp_path / "vectors.index")
    metadata_path.write_text(json.dumps(metadata), encoding="utf8")
    native.load()
    bounded = VectorStore(32, data_dir=tmp_path, index_cache_mib=1)
    bounded.load()
    assert isinstance(bounded._index, faiss.IndexIDMap2)
    assert bounded.search(vectors[1]) == native.search(vectors[1])
