"""模型空间的输入指纹可以压缩，但不能改变已有向量复用判断。"""

from pathlib import Path

import hashlib
import json
import pytest

from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.storage import input_fingerprints
from src.A_memorix.core.storage.input_fingerprints import InputFingerprints


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_input_fingerprints_round_trip_and_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(input_fingerprints, "_BLOCK", 577)
    path = tmp_path / "embedding_inputs.json"
    original = {
        f"{kind}:{_hash(str(i))}": _hash(str(i if i % 2 else -i))
        for kind in ("paragraph", "entity", "relation")
        for i in range(333)
    }
    original.update(
        {
            "paragraph:" + "0" * 64: "0" * 64,
            "paragraph:" + "F" * 64: "0" * 64,
            'paragraph:非标准, "键\n': "值",
            "custom:key": "old",
            "relation:" + "f" * 64: "legacy",
        }
    )
    path.write_text(json.dumps(original, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    loaded = InputFingerprints.read(path)
    assert isinstance(loaded, InputFingerprints)
    assert dict(loaded) == original
    assert loaded.get("entity:" + _hash("absent")) is None
    old = loaded.copy()
    changes = {
        "paragraph:" + _hash("1"): _hash("changed"),
        "relation:" + _hash("2"): _hash("2"),
        "custom:key": "new",
        "paragraph:" + _hash("new"): _hash("new"),
    }
    for key, value in changes.items():
        loaded[key] = value
    assert dict(old) == original
    assert len(loaded) == len(original | changes)
    loaded.write(path)
    assert path.read_text(encoding="utf-8") == json.dumps(original | changes, ensure_ascii=False, sort_keys=True)
    assert dict(InputFingerprints.read(path)) == original | changes


def test_input_fingerprints_legacy_and_corrupt_json(tmp_path: Path) -> None:
    path = tmp_path / "embedding_inputs.json"
    for raw in ("{}", '  {"z": "1", "a": "2"}', '{"x": "1", "x": "2"}', '{"b": "1", "a": "2"}'):
        path.write_text(raw, encoding="utf-8")
        assert dict(InputFingerprints.read(path)) == json.loads(raw)
    path.write_text('{"a": "b", "c": ', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        InputFingerprints.read(path)


@pytest.mark.parametrize("budget", [0, 8])
def test_vector_space_saves_only_snapshot_and_preserves_distinct_inputs(tmp_path: Path, budget: int) -> None:
    kernel = SDKMemoryKernel(
        plugin_root=tmp_path,
        config={"storage": {"data_dir": str(tmp_path)}, "embedding": {"paragraph_index_cache_mib": budget}},
    )
    service = kernel._vector_space_service
    paragraph_id = _hash("a b")
    service.record_input("paragraph", paragraph_id, "a  b")
    service._save_inputs()
    kernel._vector_space_inputs = service._read_inputs()
    assert isinstance(kernel._vector_space_inputs, InputFingerprints) == bool(budget)
    assert kernel._vector_space_inputs["paragraph:" + paragraph_id] == _hash("a  b")
    service.record_input("paragraph", paragraph_id, "a b")
    service.record_input("entity", "legacy", "实体")
    service._save_inputs()
    assert dict(service._read_inputs()) == {"paragraph:" + paragraph_id: paragraph_id, "entity:legacy": _hash("实体")}
