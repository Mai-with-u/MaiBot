"""窗口索引的标识压缩、话题行序和向量回读约定。"""

from pathlib import Path
from typing import List, Optional

import hashlib
import json
import numpy as np
import pytest
import sqlite3

from src.A_memorix.core.retrieval.topic_graph_retriever import (
    TopicImportanceSolver,
    _ParagraphPositions,
    _extend_paragraph_positions,
    _paragraph_positions,
)
from src.A_memorix.core.storage import MetadataStore, VectorStore, vector_metadata
from src.A_memorix.core.storage.packed_hashes import HashRowView, PackedHashRows, PackedHashSet
from src.A_memorix.core.storage.vector_metadata import read_vector_metadata
from src.A_memorix.core.storage.vector_store import _DiskIdOffsets, _SortedOwners


def _keys(count: int) -> List[str]:
    return [hashlib.sha256(str(i).encode()).hexdigest() for i in range(count)]


@pytest.mark.parametrize("indent", [None, 2])
def test_large_v2_json_preserves_order_duplicates_and_utf8(tmp_path: Path, indent: Optional[int]) -> None:
    path = tmp_path / "vectors_metadata.json"
    keys = [*_keys(17000), "0" * 64, "ff" + "00" * 31, "0" * 64]
    meta = {"model": "测试模型", "known_hashes": keys, "schema_version": 2, "vector_norm": "l2", "tail": "汉字"}
    path.write_text(json.dumps(meta, indent=indent, ensure_ascii=False), encoding="utf-8")
    result = read_vector_metadata(path)
    packed = result.pop("known_hashes")
    assert isinstance(packed, PackedHashSet)
    assert PackedHashSet.build(packed) is packed
    assert list(packed) == sorted(set(keys))
    assert result == {k: v for k, v in meta.items() if k != "known_hashes"}
    assert read_vector_metadata(path, header_only=True) == {**result, "known_hashes": []}


def test_large_deleted_id_list_keeps_streaming_hashes(tmp_path: Path) -> None:
    path = tmp_path / "vectors_metadata.json"
    deleted = [VectorStore._generate_id(str(i)) for i in range(26000)]
    meta = {"deleted_ids": deleted, "known_hashes": _keys(30), "schema_version": 2, "vector_norm": "l2"}
    path.write_text(json.dumps(meta), encoding="utf-8")
    actual = read_vector_metadata(path)
    assert isinstance(actual["known_hashes"], PackedHashSet)
    assert set(actual["known_hashes"]) == set(_keys(30))
    assert actual["deleted_ids"] == deleted


@pytest.mark.parametrize("offset", [-6, 0, 20])
def test_hash_array_at_block_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offset: int) -> None:
    path = tmp_path / "vectors_metadata.json"
    keys = _keys(30)
    text = json.dumps({"deleted_ids": list(range(80)), "known_hashes": keys, "schema_version": 2, "vector_norm": "l2"})
    monkeypatch.setattr(vector_metadata, "_BLOCK", text.index(keys[0]) - 1 + offset)
    path.write_text(text, encoding="utf-8")
    actual = read_vector_metadata(path)
    assert isinstance(actual["known_hashes"], PackedHashSet)
    assert set(actual["known_hashes"]) == set(keys)


def test_vector_metadata_preserves_nonstandard_layout_and_rejects_corruption(tmp_path: Path) -> None:
    path = tmp_path / "vectors_metadata.json"
    keys = _keys(9000)
    base = {"schema_version": 2, "vector_norm": "l2", "known_hashes": keys}
    for meta in (
        {**base, "known_hashes": [*keys, "混合,]\nID"]},
        {**base, "schema_version": 1},
        {**base, "vector_norm": "other"},
        {"nested": base, **base, "known_hashes": []},
    ):
        path.write_text(json.dumps(meta), encoding="utf-8")
        assert read_vector_metadata(path) == meta
    raw = json.dumps(base)
    path.write_text(raw[:-1] + ', "known_hashes": ["duplicate"]}', encoding="utf-8")
    assert read_vector_metadata(path) == {**base, "known_hashes": ["duplicate"]}
    for broken in (
        raw[:-2],
        raw[:-2] + ",]}",
        raw.replace(keys[8300], 'broken"quote'),
        raw.replace('"known_hashes":', '"known_hashes"\v:'),
        raw + "x",
    ):
        path.write_text(broken, encoding="utf-8")
        for header_only in (False, True):
            with pytest.raises(json.JSONDecodeError):
                read_vector_metadata(path, header_only=header_only)


def test_binary_keys_keep_leading_zeroes_mixed_ids_and_snapshot_order() -> None:
    keys = ["0" * 64, "f" * 64, *_keys(4096), "legacy", "北\n京", "A" * 64, "0" * 32]
    packed = PackedHashSet.build([*keys, *keys[:20]])
    assert isinstance(packed, PackedHashSet)
    assert len(packed.base.data) == 32 * 4098
    assert set(keys) == packed and packed == set(keys)
    assert list(packed.ordered()) == sorted(keys)
    assert packed.base[0] == keys[0] and packed.base[-1] == keys[1]
    assert packed.base[::-5] == sorted(keys[:4098])[::-5]
    for key in keys[:4098]:
        assert packed.base[packed.base.find(key)] == key
    assert packed.base.find("F" * 64) == -1
    assert "F" * 64 not in packed
    base = packed.base
    pending = packed.ordered()
    packed.update([keys[0], "other"])
    assert list(pending) == sorted(keys)
    assert list(packed.ordered()) == sorted([*keys, "other"])
    packed.clear()
    assert not packed and base[0] == keys[0]
    assert isinstance(PackedHashSet.build(keys[:128]), set)
    assert isinstance(PackedHashSet.build([f"entity:{x}" for x in keys]), set)


@pytest.mark.parametrize("kind", ["exact", "subrange", "mixed", "empty", "duplicates"])
def test_hash_view_obeys_sql_row_order_and_incremental_visibility(kind: str) -> None:
    keys = sorted(_keys(5003))
    packed = PackedHashSet.build(keys)
    assert isinstance(packed, PackedHashSet)
    rows = {
        "exact": keys,
        "subrange": keys[:-9],
        "mixed": [*keys[3:], "missing", "0" * 64],
        "empty": [],
        "duplicates": [*keys, " " + keys[0]],
    }[kind]
    store = MetadataStore()
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    store._conn = db
    try:
        db.execute(
            "CREATE TABLE paragraphs(hash TEXT PRIMARY KEY, event_time_end REAL, event_time REAL, "
            "updated_at REAL, created_at REAL, is_deleted INTEGER)"
        )
        db.executemany(
            "INSERT INTO paragraphs VALUES(?, NULL, ?, NULL, NULL, 0)",
            ((key, i) for i, key in enumerate(rows)),
        )
        expected, times, _ = TopicImportanceSolver._paragraph_timeline(store)
        view, actual_times, _ = TopicImportanceSolver._paragraph_timeline(store, hash_references=packed.base)
        assert isinstance(view, HashRowView) and view.base is packed.base
        assert list(view) == expected and view[::-19] == expected[::-19]
        assert times.tobytes() == actual_times.tobytes()
        positions = _paragraph_positions(view, True)
        assert dict(positions) == {key: i for i, key in enumerate(expected)}
        if kind in ("empty", "duplicates"):
            assert isinstance(positions, dict)
        else:
            assert isinstance(positions, _ParagraphPositions)
            assert (positions.slots is packed.base.slots) == (kind == "exact")
        extended = view.extend(["new"]).extend(["new2"])
        updated = _extend_paragraph_positions(positions, ["new", "new2"], len(view))
        assert list(extended) == [*expected, "new", "new2"]
        assert updated["new2"] == len(view) + 1 and "new" not in positions
        assert extended[-1] == "new2"
        with pytest.raises(IndexError):
            _ = extended[-len(extended) - 1]
    finally:
        store.close()


def test_packed_selection_keeps_first_disk_row_and_freezes_deletes_and_additions() -> None:
    keys = _keys(4500)
    packed = PackedHashSet.build(keys)
    assert isinstance(packed, PackedHashSet)
    owners = _SortedOwners(packed)
    a, b, c = [VectorStore._generate_id(x) for x in keys[:3]]
    owners.update([(17, "appended")])
    deleted = {b, 19}
    select = owners.snapshot_selector(deleted)
    deleted.clear()
    owners.update([(23, "later")])
    assert select(np.array([a, a, b, 23, 17, -1], dtype=">i8")) == [(0, keys[0]), (4, "appended")]
    assert select(np.array([17, b, c, a], dtype=">i8")) == [(2, keys[2])]


def test_rebuilding_owners_merges_new_hashes_without_mutating_an_old_reader(tmp_path: Path) -> None:
    keys = _keys(12290)
    pool = VectorStore(8, data_dir=tmp_path, index_cache_mib=1)
    pool._known_hashes = set(keys[:4096])
    pool._invalidate_id_map()
    first = pool._int_to_str_map
    assert isinstance(pool._known_hashes, PackedHashSet)
    old = pool._known_hashes.base
    pool._known_hashes.update([*keys[4096:], "other"])
    pool._invalidate_id_map()
    second = pool._int_to_str_map
    assert len(old) == len(first) == 4096
    assert first[pool._generate_id(keys[0])] == keys[0]
    assert pool._generate_id(keys[-1]) not in first
    assert second[pool._generate_id(keys[-1])] == keys[-1]
    assert list(pool._known_hashes.base) == sorted(keys)
    assert pool._known_hashes.extra == {"other"}


def test_disk_offsets_preserve_signed_ids_and_report_the_first_physical_duplicate() -> None:
    raw = np.array([-(2**63), 7, 0, 2**63 - 1, 15, -2], dtype=">i8")
    offsets = _DiskIdOffsets.build(raw)
    assert len(offsets) == len(raw) and offsets.rows.dtype == np.int32
    assert [offsets.get(int(key)) for key in raw] == list(range(len(raw)))
    assert offsets.get(42) is None
    with pytest.raises(RuntimeError, match="重复 int64 ID: 15$"):
        _DiskIdOffsets.build(np.array([15, 10, 15, 10, 10], dtype=">i8"))


def test_packed_replay_append_restore_compact_and_reload(tmp_path: Path) -> None:
    keys = [*_keys(5300), "UPPER", '换行\n"\\', "entity:abc"]
    values = np.random.default_rng(603).standard_normal((len(keys), 8), dtype=np.float32)
    path = tmp_path / "vectors"
    pool = VectorStore(8, data_dir=path, index_cache_mib=1)
    pool.add(values, keys)
    pool.warmup_index(force_train=True)
    pool.save()
    original = pool.vector_source_digest()
    pool.load()
    assert isinstance(pool._known_hashes, PackedHashSet)
    assert original == pool.vector_source_digest()
    frozen = pool.snapshot_hash_references(compact=True)
    assert isinstance(frozen, PackedHashRows)
    assert frozen is pool._known_hashes.base
    assert pool.delete(keys[1:4]) == 3
    assert pool.restore([keys[2]]) == 1
    assert isinstance(pool._id_offsets, _DiskIdOffsets)
    assert pool.add(values[:1], ["extra"]) == 1
    selected = [*keys[1:], "extra", "not-in-store"]
    positions = {key: i for i, key in enumerate(selected)}
    expected = pool.get_vectors(selected)
    assert not pool._id_offsets
    out = np.empty((len(positions), 8), dtype=np.float32)
    with pool.open_vector_replay(positions) as replay:
        assert replay is not None
        replay(out)
        pool.delete([keys[4]])
        pool.rebuild_index()
        again = np.zeros_like(out)
        replay(again)
    assert out.tobytes() == again.tobytes()
    for row, key in enumerate(selected):
        if key in expected:
            assert out[row].tobytes() == expected[key].tobytes()
        else:
            assert not out[row].any()
    assert frozen[frozen.find(keys[1])] == keys[1] and keys[1] not in pool
    assert pool.add(values[1:2], [keys[1]]) == 1
    pool.save()
    meta = json.loads((path / "vectors_metadata.json").read_text(encoding="utf-8"))
    assert set(meta["known_hashes"]) == (set(keys) - {keys[3], keys[4]}) | {"extra"}
    assert len(meta["known_hashes"]) == pool.num_vectors
    digest = pool.vector_source_digest()
    hits = pool.search(values[0], k=8)
    pool.load()
    assert pool.vector_source_digest() == digest and pool.search(values[0], k=8) == hits
    assert pool._int_to_str_map[pool._generate_id(keys[1])] == keys[1]
    pool.clear()
    assert not pool._cached_map and not pool._known_hashes and frozen[0] == min(keys[:5300])
