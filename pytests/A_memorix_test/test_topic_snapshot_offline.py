"""离线话题快照与在线检索的兼容性。所有输入都来自临时目录。"""

from mmap import mmap
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Optional
from unittest.mock import Mock
import asyncio
import hashlib
import json
import shutil
import sqlite3

import numpy as np
import pytest

from pytests.A_memorix_test.topic_graph_fixture import _build_multi_topic_fixture
from src.A_memorix.core.retrieval import TopicGraphConfig, TopicGraphRetriever, topic_graph_workspace
from src.A_memorix.core.retrieval.topic_graph_retriever import GraphSnapshot, TopicImportanceSolver
from src.A_memorix.core.retrieval.topic_graph_snapshot import TopicGraphSnapshot, _json_sql_scalar
from src.A_memorix.core.storage import GraphStore, MetadataStore, VectorStore
from src.A_memorix.scripts.topic_snapshot import run_snapshot


def test_sql_signature_encoding_matches_original_json() -> None:
    values = (
        None,
        -(2**63),
        2**63 - 1,
        -0.0,
        1e-8,
        1e25,
        5e-324,
        float("inf"),
        float("-inf"),
        float("nan"),
        '中文🙂 "\\\n\t\x00',
        "长文本" * 32768,
    )
    actual = "[" + ",".join(map(_json_sql_scalar, values)) + "]"
    assert actual.encode() == json.dumps(values, separators=(",", ":"), ensure_ascii=False).encode()


def _prepare(root: Path, dual: bool, *, space_id: Optional[str] = None) -> None:
    _, paragraphs, graph_vectors, graph, metadata, _ = asyncio.run(_build_multi_topic_fixture(root / "fixture"))
    metadata.close()
    shutil.copytree(root / "fixture" / "meta", root / "metadata")
    graph.save(root / "graph")
    fingerprint = {"hash": "fixture-64", "dimension": 64}
    vectors = root / "vectors"
    if space_id is not None:
        vectors = vectors / "spaces" / space_id
    if dual:
        for store, name in ((paragraphs, "paragraph"), (graph_vectors, "graph")):
            store.save(embedding_fingerprint=fingerprint)
            assert store.data_dir is not None
            shutil.copytree(store.data_dir, vectors / name)
        manifest = {"status": "ready", "dimension": 64, "embedding_fingerprint": fingerprint}
        (vectors / "dual_ready.json").write_text(json.dumps(manifest), encoding="utf-8")
    else:
        single = VectorStore(dimension=64, data_dir=vectors)
        for store in (paragraphs, graph_vectors):
            for batch in store.iter_vectors_by_ids(sorted(store._known_hashes), batch_size=64):
                single.add(np.stack(list(batch.values())), list(batch))
        single.save(embedding_fingerprint=fingerprint)


def _file_hashes(root: Path) -> Dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("dual", [True, False])
def test_offline_snapshot_matches_online_solver_across_window_sizes_and_data_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dual: bool,
) -> None:
    builder = tmp_path / "builder"
    target = tmp_path / "target"
    _prepare(builder, dual)
    before = _file_hashes(builder)
    report = run_snapshot(builder, build=True, dual=dual, window_size=6)
    assert report["verified"] and report["paragraphs"] > 0 and report["topics"] > 0
    path = Path(report["path"])
    after = _file_hashes(builder)
    del after[str(path.relative_to(builder))]
    assert before == after
    shutil.copytree(builder, target)
    before = _file_hashes(target)
    assert run_snapshot(target, build=False, dual=dual, window_size=20)["verified"]
    assert _file_hashes(target) == before

    vectors = target / "vectors"
    paragraphs = VectorStore(dimension=64, data_dir=vectors / "paragraph" if dual else vectors)
    paragraphs.load()
    if dual:
        graph_vectors = VectorStore(dimension=64, data_dir=vectors / "graph")
        graph_vectors.load()
    else:
        graph_vectors = paragraphs
    graph = GraphStore(data_dir=target / "graph")
    graph.load()
    metadata = MetadataStore(data_dir=target / "metadata")
    metadata.connect()

    def retriever(snapshot: bool) -> TopicGraphRetriever:
        return TopicGraphRetriever(
            paragraph_vector_store=paragraphs,
            graph_vector_store=graph_vectors,
            graph_store=graph,
            metadata_store=metadata,
            embedding_manager=Mock(),
            config=TopicGraphConfig(max_recent_messages=37, topic_index_snapshot=snapshot),
        )

    try:
        reference = retriever(False).ensure_index_sync()
        restored = retriever(True)
        monkeypatch.setattr(restored.solver, "build_index", lambda **kw: pytest.fail("不应在部署端全量求解"))
        actual = restored.ensure_index_sync()
        assert actual.topic_summaries == reference.topic_summaries
        assert actual.paragraph_topic_importance.tobytes() == reference.paragraph_topic_importance.tobytes()
        assert actual.topic_query_centroids.tobytes() == reference.topic_query_centroids.tobytes()
        # 求解参数改变必须拒绝旧快照。
        changed = retriever(True)
        changed.config.csls_debias_weight += 0.1
        changed.ensure_index_sync()
        assert (target / "metadata" / path.name).read_bytes() != path.read_bytes()
    finally:
        metadata.close()


@pytest.mark.parametrize("dual", [True, False])
def test_scratch_snapshot_is_byte_identical_and_releases_the_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dual: bool,
) -> None:
    builder = tmp_path / "builder"
    _prepare(builder, dual)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    baseline = run_snapshot(builder, build=True, dual=dual)
    expected = _file_hashes(builder)
    allocate = topic_graph_workspace.scratch_matrix
    allocations = []

    def record_allocation(directory, shape):
        assert directory == scratch
        matrix = allocate(directory, shape)
        assert matrix.flags.c_contiguous and matrix.dtype == np.float32
        assert isinstance(matrix.base, mmap)
        allocations.append(shape)
        return matrix

    monkeypatch.setattr(topic_graph_workspace, "scratch_matrix", record_allocation)
    report = run_snapshot(builder, build=True, dual=dual, scratch_dir=scratch)
    assert allocations[0] == (baseline["paragraphs"], baseline["dimension"])
    assert len(allocations) == 3
    assert all(rows > 0 and width == baseline["dimension"] for rows, width in allocations)
    assert report == baseline
    assert _file_hashes(builder) == expected
    assert not list(scratch.iterdir())
    assert run_snapshot(builder, build=False, dual=dual)["verified"]


def test_scratch_rejects_invalid_budget_or_directory_without_replacing_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(tmp_path, True)
    path = Path(run_snapshot(tmp_path, build=True, dual=True)["path"])
    stamp = path.stat()
    expected = _file_hashes(tmp_path)
    with pytest.raises(NotADirectoryError):
        run_snapshot(tmp_path, build=True, dual=True, scratch_dir=path)
    with pytest.raises(ValueError, match="仅构建"):
        run_snapshot(tmp_path, build=False, dual=True, scratch_dir=tmp_path)
    with pytest.raises(ValueError, match="超过指定预算"):
        run_snapshot(tmp_path, build=True, dual=True, scratch_dir=tmp_path, max_matrix_mib=0)
    monkeypatch.setattr(topic_graph_workspace, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(OSError, match="可用空间不足"):
        run_snapshot(tmp_path, build=True, dual=True, scratch_dir=tmp_path)
    assert path.stat().st_ino == stamp.st_ino
    assert _file_hashes(tmp_path) == expected
    assert not list(path.parent.glob(".topic-build-*"))


@pytest.mark.parametrize("dual", [True, False])
def test_offline_snapshot_follows_active_model_and_rejects_mismatched_catalog(tmp_path: Path, dual: bool) -> None:
    vectors = tmp_path / "vectors"
    fingerprint = {"hash": "fixture-64", "dimension": 64}
    space_id = hashlib.sha256(fingerprint["hash"].encode()).hexdigest()
    selected = vectors / "spaces" / space_id
    _prepare(tmp_path, dual, space_id=space_id)
    active = vectors / "active.json"
    active.write_text(json.dumps({"space_id": space_id}), encoding="utf-8")
    info = {"space_id": space_id, "embedding_fingerprint": fingerprint}
    (selected / "space.json").write_text(json.dumps(info), encoding="utf-8")
    assert run_snapshot(tmp_path, build=True, dual=dual)["verified"]
    assert run_snapshot(tmp_path, build=False, dual=dual)["verified"]
    fingerprint["hash"] = "another-model"
    (selected / "space.json").write_text(json.dumps(info), encoding="utf-8")
    with pytest.raises(ValueError, match="模型指纹不一致"):
        run_snapshot(tmp_path, build=False, dual=dual)
    active.write_text(json.dumps({"space_id": "../"}), encoding="utf-8")
    with pytest.raises(ValueError, match="标识无效"):
        run_snapshot(tmp_path, build=False, dual=dual)


def test_offline_verify_never_builds_or_repairs_invalid_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare(tmp_path, dual=True)
    with pytest.raises(FileNotFoundError):
        run_snapshot(tmp_path, build=False, dual=True)
    path = Path(run_snapshot(tmp_path, build=True, dual=True)["path"])
    original = path.read_bytes()
    monkeypatch.setattr(TopicImportanceSolver, "build_index", lambda *args, **kw: pytest.fail("校验不能触发求解"))
    with pytest.raises(ValueError, match="超过指定预算"):
        run_snapshot(tmp_path, build=True, dual=True, max_matrix_mib=0)
    journal = tmp_path / "vectors" / "paragraph" / "vectors_append.json"
    journal.write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="未完成的事务"):
        run_snapshot(tmp_path, build=False, dual=True)
    assert journal.read_text(encoding="utf-8") == "{}"
    journal.unlink()
    with sqlite3.connect(tmp_path / "metadata" / "metadata.db") as conn:
        conn.execute("UPDATE paragraphs SET content = 'changed'")
    conn.close()
    with pytest.raises(ValueError, match="无法复用"):
        run_snapshot(tmp_path, build=False, dual=True)
    assert path.read_bytes() == original


def test_offline_readback_failure_preserves_previous_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(tmp_path, dual=True)
    target = Path(run_snapshot(tmp_path, build=True, dual=True)["path"])
    stamp = target.stat()
    before = target.read_bytes()
    monkeypatch.setattr(TopicGraphSnapshot, "load", lambda self, key: None)
    with pytest.raises(ValueError, match="无法复用"):
        run_snapshot(tmp_path, build=True, dual=True)
    assert target.stat().st_ino == stamp.st_ino
    assert target.read_bytes() == before
    assert not list(target.parent.glob(".topic-build-*"))


def test_legacy_signature_and_late_source_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, ps, gs, graph, ms, _ = asyncio.run(_build_multi_topic_fixture(tmp_path))
    solver = TopicImportanceSolver(TopicGraphConfig(topic_index_snapshot=True))
    assert graph._adjacency is not None
    view = GraphSnapshot(graph._nodes, graph._adjacency.tocsr(), 1, 1)
    try:
        index = solver.build_index(
            paragraph_vector_store=ps,
            graph_vector_store=gs,
            graph_snapshot=view,
            metadata_store=ms,
            cache_key=(),
        )
        snapshot = TopicGraphSnapshot(paragraphs=ps, graph_vectors=gs, graph=view, metadata=ms, solver=solver)
        with monkeypatch.context() as patch:
            patch.setattr(snapshot, "_signature", snapshot._legacy_signature)
            assert snapshot.save(index)
        assert snapshot.load(()) is not None
        original = snapshot.path.read_bytes()
        save = np.savez

        def mutate(*args, **kwargs) -> None:
            save(*args, **kwargs)
            ms.add_paragraph(content="发布前输入变更", source="snapshot")

        monkeypatch.setattr(np, "savez", mutate)
        assert not snapshot.save(index)
        assert snapshot.path.read_bytes() == original
        assert not list(snapshot.path.parent.glob(".topic-*"))
    finally:
        ms.close()
