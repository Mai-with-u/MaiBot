"""图快照损坏时从权威元数据重建，权限和写入错误仍然暴露。"""

from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.A_memorix.core.runtime import sdk_memory_kernel as kernel_module
from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services.memory_maintenance_service import MemoryMaintenanceService
from src.A_memorix.core.storage.graph_store import GraphStore
from src.A_memorix.core.storage.metadata_store import MetadataStore


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "damage",
    ["empty", "truncated", "missing_matrix", "missing_metadata", "invalid_json", "pointer_only", "healthy"],
)
async def test_startup_recovers_graph_from_metadata(tmp_path, monkeypatch, damage):
    metadata = MetadataStore(data_dir=tmp_path / "metadata")
    metadata.connect()
    relation_hash = metadata.add_relation("甲", "喜欢", "绿茶")
    metadata.close()
    graph_dir = tmp_path / "graph"
    graph = GraphStore(data_dir=graph_dir)
    graph.add_edges([("过时节点", "过时目标")], relation_hashes=["obsolete"])
    graph.save()
    metadata_path, matrix_path, _ = graph._resolve_snapshot_paths(graph_dir)
    if damage == "empty":
        matrix_path.write_bytes(b"")
    elif damage == "truncated":
        matrix_path.write_bytes(matrix_path.read_bytes()[:30])
    elif damage == "missing_matrix":
        matrix_path.unlink()
    elif damage == "missing_metadata":
        metadata_path.unlink()
    elif damage == "invalid_json":
        metadata_path.write_text("{", encoding="utf-8")
    elif damage == "pointer_only":
        (graph_dir / "graph_metadata.json").unlink()
        matrix_path.write_bytes(b"")
    original_files = {p.relative_to(graph_dir): p.read_bytes() for p in graph_dir.rglob("*") if p.is_file()}
    assert GraphStore(data_dir=graph_dir).has_data()

    kernel = SDKMemoryKernel(
        plugin_root=tmp_path,
        config={
            "storage": {"data_dir": str(tmp_path)},
            "embedding": {"dimension": 4},
            "image_memory": {"enabled": False},
            "retrieval": {"sparse": {"enabled": False}, "vector_pools": {"mode": "single"}},
        },
    )
    monkeypatch.setattr(
        kernel_module,
        "create_embedding_api_adapter",
        lambda **kwargs: SimpleNamespace(
            default_dimension=4,
            get_embedding_fingerprint=lambda **kwargs: {"hash": "test", "dimension": 4, "source": "observed"},
        ),
    )
    monkeypatch.setattr(kernel, "_start_background_tasks", AsyncMock())
    loop_thread = get_ident()
    worker_threads = []
    reconcile = MemoryMaintenanceService._reconcile_relation_graph_projection_jobs

    def record_thread(service, **kwargs):
        worker_threads.append(get_ident())
        return reconcile(service, **kwargs)

    monkeypatch.setattr(MemoryMaintenanceService, "_reconcile_relation_graph_projection_jobs", record_thread)
    try:
        await kernel.initialize()
        assert kernel._runtime_capabilities["graph"] is True
        assert kernel.graph_store is not None
        assert relation_hash in kernel.graph_store.get_relation_hashes_for_edge("甲", "绿茶")
        assert "过时节点" not in kernel.graph_store.get_nodes()
        saved = GraphStore(data_dir=graph_dir)
        saved.load()
        assert relation_hash in saved.get_relation_hashes_for_edge("甲", "绿茶")
        backups = list(tmp_path.glob("graph.corrupt-*"))
        if damage == "healthy":
            assert backups == []
        else:
            assert len(backups) == 1
            assert {
                p.relative_to(backups[0]): p.read_bytes() for p in backups[0].rglob("*") if p.is_file()
            } == original_files
        assert worker_threads and all(thread != loop_thread for thread in worker_threads)
    finally:
        await kernel.shutdown()
