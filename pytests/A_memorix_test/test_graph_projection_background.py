"""验证图通道失效、真实图投影及后台错误诊断。"""

from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.A_memorix.core.runtime import sdk_memory_kernel as kernel_module
from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services.delete_admin_service import MemoryDeleteAdminService
from src.A_memorix.core.runtime.services.memory_maintenance_service import MemoryMaintenanceService
from src.A_memorix.core.storage.graph_store import GraphStore
from src.A_memorix.core.storage.metadata_store import MetadataStore


async def run_cleanup_once(kernel, monkeypatch):
    sleeps = 0

    async def sleep(seconds):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            kernel._background_stopping = True

    cleanup = AsyncMock(return_value={"failed": 0})
    monkeypatch.setattr(kernel, "_sleep_background", sleep)
    monkeypatch.setattr(MemoryDeleteAdminService, "process_pending_storage_cleanup_jobs", cleanup)
    kernel._background_stopping = False
    await kernel._background_task_service._storage_cleanup_loop()
    cleanup.assert_awaited_once_with(limit=100)


@pytest.mark.asyncio
async def test_failed_graph_load_does_not_repeat_empty_projection_assertions(tmp_path, monkeypatch, caplog):
    graph = GraphStore(data_dir=tmp_path / "graph")
    graph.add_edges([("甲", "绿茶")], relation_hashes=["relation"])
    graph.save()

    def fail_load(self):
        raise PermissionError("test graph read permission failure")

    monkeypatch.setattr(GraphStore, "load", fail_load)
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
    try:
        await kernel.initialize()
        assert kernel.graph_store is None
        assert kernel._runtime_capabilities["graph"] is False
        startup_errors = [record for record in caplog.records if "图谱通道初始化失败" in record.getMessage()]
        assert startup_errors and startup_errors[0].exc_info is not None
        caplog.clear()

        await run_cleanup_once(kernel, monkeypatch)

        assert not any("relation graph projection loop" in record.getMessage() for record in caplog.records)
    finally:
        await kernel.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_projection_runs_outside_event_loop_and_preserves_failures(tmp_path, monkeypatch, caplog, save_fails):
    kernel = SDKMemoryKernel(plugin_root=tmp_path, config={})
    kernel.metadata_store = MetadataStore(data_dir=tmp_path / "metadata")
    kernel.metadata_store.connect()
    kernel.graph_store = GraphStore(data_dir=tmp_path / "graph")
    relation_hash = kernel.metadata_store.add_relation("甲", "喜欢", "绿茶")
    kernel.metadata_store.reenqueue_authoritative_relation_graph_projection_jobs([{"relation_hash": relation_hash}])
    loop_thread = get_ident()
    worker_threads = []
    reconcile = MemoryMaintenanceService._reconcile_relation_graph_projection_jobs

    def record_thread(service, **kwargs):
        worker_threads.append(get_ident())
        return reconcile(service, **kwargs)

    monkeypatch.setattr(MemoryMaintenanceService, "_reconcile_relation_graph_projection_jobs", record_thread)
    if save_fails:

        def fail_save():
            raise OSError("test graph snapshot write failure")

        monkeypatch.setattr(kernel.graph_store, "save", fail_save)
    try:
        await run_cleanup_once(kernel, monkeypatch)

        assert worker_threads and all(thread != loop_thread for thread in worker_threads)
        if save_fails:
            errors = [record for record in caplog.records if "relation graph projection loop" in record.getMessage()]
            assert len(errors) == 1 and errors[0].exc_info is not None
            jobs = kernel.metadata_store.query("SELECT last_error FROM relation_graph_projection_jobs")
            assert jobs == [{"last_error": "test graph snapshot write failure"}]
        else:
            assert kernel.metadata_store.query("SELECT * FROM relation_graph_projection_jobs") == []
            saved = GraphStore(data_dir=tmp_path / "graph")
            saved.load()
            assert relation_hash in saved.get_relation_hashes_for_edge("甲", "绿茶")
    finally:
        kernel.metadata_store.close()
