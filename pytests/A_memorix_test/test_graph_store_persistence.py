from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import json
import os
import sqlite3
import time

import pytest

try:
    from src.A_memorix.core.storage.graph_store import GraphStore
except SystemExit as exc:
    pytest.skip(
        f"config initialization exited during import: {exc}",
        allow_module_level=True,
    )


def _build_empty_graph_metadata() -> dict:
    return {
        "nodes": [],
        "node_to_idx": {},
        "node_attrs": {},
        "matrix_format": "csr",
        "total_nodes_added": 0,
        "total_edges_added": 0,
        "total_nodes_deleted": 0,
        "total_edges_deleted": 0,
        "schema_version": 1,
    }


def test_graph_store_clear_save_removes_stale_adjacency(tmp_path: Path) -> None:
    data_dir = tmp_path / "graph_data"
    store = GraphStore(data_dir=data_dir)
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])
    store.save()

    matrix_path = data_dir / "graph_adjacency.npz"
    assert matrix_path.exists()

    store.clear()
    store.save()

    assert not matrix_path.exists()


def test_graph_store_load_resets_stale_adjacency_when_metadata_is_empty(tmp_path: Path) -> None:
    data_dir = tmp_path / "graph_data"
    store = GraphStore(data_dir=data_dir)
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])
    store.save()

    pointer = json.loads((data_dir / "graph_snapshot.json").read_text(encoding="utf-8"))
    metadata_path = data_dir / "graph_snapshots" / pointer["generation"] / "graph_metadata.json"
    metadata_path.write_text(json.dumps(_build_empty_graph_metadata()), encoding="utf-8")

    reloaded = GraphStore(data_dir=data_dir)
    reloaded.load()

    assert reloaded.num_nodes == 0
    assert reloaded.num_edges == 0
    assert reloaded.get_nodes() == []


def test_graph_store_load_clears_stale_edge_hash_map_when_metadata_is_empty(tmp_path: Path) -> None:
    data_dir = tmp_path / "graph_data"
    store = GraphStore(data_dir=data_dir)
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])
    store.save()

    store.clear()
    store.save()

    reloaded = GraphStore(data_dir=data_dir)
    reloaded.load()

    assert reloaded.has_edge_hash_map() is False


def test_graph_store_save_uses_sqlite_edge_map_when_metadata_db_exists(tmp_path: Path) -> None:
    data_dir = tmp_path / "graph"
    db_path = tmp_path / "metadata" / "metadata.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(str(db_path)).close()

    store = GraphStore(data_dir=data_dir)
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])
    store.save()

    graph_metadata = json.loads((data_dir / "graph_metadata.json").read_text(encoding="utf-8"))
    assert "edge_hash_map" not in graph_metadata

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT src_idx, dst_idx, relation_hash FROM graph_edge_relation_map").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0][2] == "rel-1"


def test_graph_store_rejects_relation_hash_length_mismatch_before_mutation(tmp_path: Path) -> None:
    store = GraphStore(data_dir=tmp_path / "graph")

    with pytest.raises(ValueError, match="关系哈希数量不匹配"):
        store.add_edges([("Alice", "Bob"), ("Bob", "Carol")], relation_hashes=["rel-1"])

    assert store.num_nodes == 0
    assert store.num_edges == 0


def test_graph_store_incremental_add_invalidates_transpose_and_saliency(tmp_path: Path) -> None:
    store = GraphStore(data_dir=tmp_path / "graph")
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])
    store._ensure_adjacency_T()
    store.get_saliency_scores()
    assert store._adjacency_T is not None
    assert store._saliency_cache is not None

    with store.batch_update():
        store.add_edges([("Carol", "Alice")], relation_hashes=["rel-2"])
        assert store._adjacency_dirty is True
        assert store._saliency_cache is None

    assert "Carol" in store.get_in_neighbors("Alice")


def test_graph_store_low_weight_edges_keep_csc_coordinates_aligned(tmp_path: Path) -> None:
    store = GraphStore(matrix_format="csc", data_dir=tmp_path / "graph")
    store.add_edges(
        [("Alice", "Bob"), ("Carol", "Alice")],
        weights=[0.8, 0.05],
        relation_hashes=["rel-1", "rel-2"],
    )

    assert store.get_low_weight_edges(0.1) == [("Carol", "Alice")]


def test_graph_store_failed_mirror_save_does_not_activate_partial_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "graph"
    store = GraphStore(data_dir=data_dir)
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])
    store.save()
    active_before = json.loads((data_dir / "graph_snapshot.json").read_text(encoding="utf-8"))["generation"]

    store.add_edges([("Bob", "Carol")], relation_hashes=["rel-2"])

    def fail_edge_map(_data_dir: Path, _edge_hash_map: dict) -> bool:
        raise sqlite3.OperationalError("forced edge map failure")

    monkeypatch.setattr(store, "_save_edge_hash_map", fail_edge_map)
    with pytest.raises(sqlite3.OperationalError, match="forced edge map failure"):
        store.save()

    active_after = json.loads((data_dir / "graph_snapshot.json").read_text(encoding="utf-8"))["generation"]
    reloaded = GraphStore(data_dir=data_dir)
    reloaded.load()

    assert active_after == active_before
    assert reloaded.num_edges == 1


def test_graph_mutation_during_snapshot_keeps_disk_mirrors_consistent(tmp_path, monkeypatch):
    data_dir = tmp_path / "graph"
    db = tmp_path / "metadata" / "metadata.db"
    db.parent.mkdir()
    db.touch()
    store = GraphStore(data_dir=data_dir)
    store.add_edges([("a", "b")], relation_hashes=["r1"])
    captured, release = Event(), Event()
    prepare = store._prepare_snapshot

    def hold_snapshot(*args):
        captured.set()
        assert release.wait(5)
        return prepare(*args)

    monkeypatch.setattr(store, "_prepare_snapshot", hold_snapshot)
    with ThreadPoolExecutor(2) as workers:
        saving = workers.submit(store.save)
        try:
            assert captured.wait(5)
            workers.submit(store.add_edges, [("b", "c")], relation_hashes=["r2"]).result(5)
        finally:
            release.set()
        saving.result(5)

    def check_saved(expected):
        reloaded = GraphStore(data_dir=data_dir)
        reloaded.load()
        assert reloaded.num_edges == len(expected)
        assert {h for _, _, hashes in reloaded.iter_edge_hash_entries() for h in hashes} == expected
        with sqlite3.connect(db) as conn:
            assert {r[0] for r in conn.execute("SELECT relation_hash FROM graph_edge_relation_map")} == expected
        generation = json.loads((data_dir / "graph_snapshot.json").read_text())["generation"]
        snapshot = data_dir / "graph_snapshots" / generation / "graph_adjacency.npz"
        assert snapshot.read_bytes() == (data_dir / "graph_adjacency.npz").read_bytes()

    check_saved({"r1"})
    store.save()
    check_saved({"r1", "r2"})


def test_graph_store_cleanup_failure_does_not_mask_activated_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "graph"
    store = GraphStore(data_dir=data_dir)
    store.add_edges([("Alice", "Bob")], relation_hashes=["rel-1"])

    def fail_cleanup(_data_dir: Path, _generation: str) -> None:
        raise OSError("forced cleanup failure")

    monkeypatch.setattr(store, "_cleanup_old_snapshots", fail_cleanup)

    store.save()

    reloaded = GraphStore(data_dir=data_dir)
    reloaded.load()
    assert reloaded.num_edges == 1


@pytest.mark.parametrize("on_startup", [True, False])
def test_only_expired_graph_temps_are_collected(tmp_path, on_startup):
    store = GraphStore(data_dir=tmp_path, snapshot_tmp_max_age_hours=2)
    root = tmp_path / "graph_snapshots"
    root.mkdir()
    old = time.time() - 3 * 3600
    expired = root / (".graph-" + "a" * 32 + ".tmp")
    busy = root / (".graph-" + "b" * 32 + ".tmp")
    fresh = root / (".graph-" + "c" * 32 + ".tmp")
    foreign = root / ".graph-manual.tmp"
    backup = root / "backup"
    for folder in (expired, busy, fresh, foreign, backup):
        folder.mkdir()
        child = folder / "graph_metadata.json"
        child.write_text("{}", encoding="utf8")
        if folder != busy:
            os.utime(child, (old, old))
        if folder != fresh:
            os.utime(folder, (old, old))
    if on_startup:
        store.cleanup_stale_snapshot_temps()
    else:
        store.save()
    assert not expired.exists()
    assert all(folder.exists() for folder in (busy, fresh, foreign, backup))


@pytest.mark.parametrize("retain", [1, 2, 4])
def test_graph_retention_includes_active_generation(tmp_path, retain):
    store = GraphStore(data_dir=tmp_path, snapshot_retention=retain)
    root = tmp_path / "graph_snapshots"
    for _ in range(6):
        store.save()
    active = json.loads((tmp_path / "graph_snapshot.json").read_text())["generation"]
    assert (root / active / "graph_metadata.json").is_file()
    assert len(list(root.iterdir())) == retain
    store.load()


@pytest.mark.parametrize("operation", ["get_neighbors", "compute_pagerank", "get_incident_relation_hashes"])
def test_graph_read_waits_for_writer(tmp_path: Path, operation: str) -> None:
    graph = GraphStore(data_dir=tmp_path)
    graph.add_edges([("a", "b")], relation_hashes=["ab"])
    started = Event()

    def read():
        started.set()
        if operation == "compute_pagerank":
            return graph.compute_pagerank()
        if operation == "get_neighbors":
            return graph.get_neighbors("a")
        return graph.get_incident_relation_hashes("a")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with graph._state_lock:
            future = pool.submit(read)
            assert started.wait(2)
            assert not future.done()
            graph.clear()
        assert not future.result(timeout=3)
