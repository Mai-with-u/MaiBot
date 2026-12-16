"""窗口索引的标识压缩、话题行序和向量回读约定。"""

from pathlib import Path
from typing import List, Optional

import hashlib
import json
import pytest

from src.A_memorix.core.storage.packed_hashes import PackedHashSet
from src.A_memorix.core.storage.vector_metadata import read_vector_metadata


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
        raw[:-2], raw[:-2] + ",]}", raw.replace(keys[8300], 'broken"quote'),
        raw.replace('"known_hashes":', '"known_hashes"\v:'), raw + "x",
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
