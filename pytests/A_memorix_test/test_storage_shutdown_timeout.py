"""阻塞写入时关闭有界失败，资源只在写入线程退出后释放。"""

from collections import deque
from types import SimpleNamespace
from typing import cast

import asyncio
import threading

import pytest

from src.A_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from src.A_memorix.core.runtime.services import background_task_service
from src.A_memorix.core.runtime.services.background_task_service import MemoryBackgroundTaskService
from src.A_memorix.core.runtime.services.runtime_dependency_service import MemoryRuntimeDependencyService
from src.A_memorix.core.runtime.services.runtime_lifecycle_service import MemoryRuntimeLifecycleService
from src.A_memorix.core.runtime.services.vector_runtime_service import MemoryVectorRuntimeService
from src.A_memorix.core.runtime.services.vector_space_service import MemoryVectorSpaceService
from src.A_memorix.core.utils import async_work
from src.A_memorix.core.utils.retrieval_tuning_manager import RetrievalTuningManager
from src.A_memorix.core.utils.web_import_manager import ImportTaskManager


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["background", "import", "tuning"])
async def test_blocked_write_keeps_resources_until_shutdown_retry(monkeypatch, kind):
    monkeypatch.setattr(async_work, "TASK_STOP_TIMEOUT_SECONDS", 0.02)
    started, release = threading.Event(), threading.Event()
    lock = asyncio.Lock()
    closed = []

    def write():
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test write was not released")

    async def run():
        async with lock:
            if kind == "background":
                service = MemoryVectorSpaceService(cast(SDKMemoryKernel, SimpleNamespace()))
                await service.run_io(write)
            else:
                await async_work.cancellation_safe_to_thread(write)

    worker = asyncio.create_task(run(), name="blocked-storage-write")
    kernel = None
    manager = None
    try:
        assert await asyncio.to_thread(started.wait, 1)
        if kind == "background":
            kernel = SimpleNamespace(
                _background_lock=asyncio.Lock(),
                _background_tasks={"write": worker},
                import_task_manager=None,
                retrieval_tuning_manager=None,
                _close_runtime=lambda: closed.append(True),
            )
            typed_kernel = cast(SDKMemoryKernel, kernel)
            kernel._stop_background_tasks = MemoryBackgroundTaskService(typed_kernel)._stop_background_tasks
            shutdown = MemoryRuntimeLifecycleService(typed_kernel)._shutdown_serialized
        elif kind == "import":
            manager = object.__new__(ImportTaskManager)
            manager._lock = asyncio.Lock()
            manager._tasks = {}
            manager._queue = deque()
            manager._worker_task = worker
            manager._cleanup_temp_root = lambda: closed.append(True)
            shutdown = manager.shutdown
        else:
            manager = object.__new__(RetrievalTuningManager)
            manager._worker_task = worker
            shutdown = manager.shutdown

        for _ in range(2):
            with pytest.raises(RuntimeError, match="blocked-storage-write"):
                await asyncio.wait_for(shutdown(), timeout=1)
            assert lock.locked()
            assert not worker.done()
            assert not closed
            if kind == "background":
                if kernel is None:
                    raise RuntimeError("kernel 未初始化")
                assert kernel._background_tasks["write"] is worker
            else:
                if manager is None:
                    raise RuntimeError("manager 未初始化")
                assert manager._worker_task is worker

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert not lock.locked()
        await shutdown()
        if kind in {"background", "import"}:
            assert closed == [True]
    finally:
        release.set()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_consumes_completed_task_errors():
    async def fail():
        raise OSError("storage failed")

    worker = asyncio.create_task(fail())
    await asyncio.sleep(0)
    await async_work.cancel_and_wait_for_tasks([worker], operation="test")
    await async_work.cancel_and_wait_for_tasks([], operation="test")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["auto_save", "trained_store_save"])
async def test_inflight_save_does_not_block_loop_or_release_locks_on_cancel(operation):
    started, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()

    def save(*args):
        assert threading.get_ident() != loop_thread
        started.set()
        assert release.wait(5)

    async def wake(_seconds):
        return

    kernel = SimpleNamespace(
        _background_stopping=False,
        _storage_cleanup_lock=asyncio.Lock(),
        _vector_rebuild_lock=asyncio.Lock(),
        _vector_space_write_lock=asyncio.Lock(),
        _vector_persist_blocked_until_rebuild=False,
        _cfg=lambda key, default: default,
        _dual_vector_pools_enabled=lambda: False,
        _sleep_background=wake,
        _persist=save,
        _save_vector_store=save,
        vector_store=SimpleNamespace(
            needs_training=lambda threshold: True, warmup_index=lambda **kw: {"trained": True}
        ),
    )
    typed_kernel = cast(SDKMemoryKernel, kernel)
    kernel._runtime_dependency_service = MemoryRuntimeDependencyService(typed_kernel)
    service = MemoryBackgroundTaskService(typed_kernel)
    if operation == "auto_save":
        run = service._auto_save_loop
        locks = [kernel._storage_cleanup_lock, kernel._vector_space_write_lock]
    else:
        run = service._train_runtime_vector_indexes_once
        locks = [kernel._vector_rebuild_lock]
    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert all(lock.locked() for lock in locks)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and all(not lock.locked() for lock in locks)


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_save", [False, True])
async def test_backfill_marks_done_only_after_durable_save(fail_save):
    entered, release = threading.Event(), threading.Event()
    events = []

    def persist():
        entered.set()
        assert release.wait(5)
        if fail_save:
            raise OSError("write failed")
        events.append("saved")

    async def encode(**kwargs):
        assert kwargs["items"] == []
        return 0, 0, "", [], []

    kernel = SimpleNamespace(
        _vector_space_write_lock=asyncio.Lock(),
        _storage_cleanup_lock=asyncio.Lock(),
        _persist=persist,
        _vector_rebuild_status=lambda: {},
        _paragraph_store=lambda: {"a"},
        _is_embedding_degraded=lambda: False,
        embedding_manager=object(),
        _encode_and_add_rebuild_vectors=encode,
        metadata_store=SimpleNamespace(
            fetch_paragraph_vector_backfill_batch=lambda **kw: [{"paragraph_hash": "a"}],
            get_paragraphs_by_hashes=lambda hashes: {},
            mark_paragraph_vector_backfill_done=lambda hashes: events.append("done"),
        ),
    )
    task = asyncio.create_task(
        MemoryVectorRuntimeService(cast(SDKMemoryKernel, kernel))._run_paragraph_backfill_once(limit=1, max_retry=1)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        if not fail_save:
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done() and not events and kernel._vector_space_write_lock.locked()
    finally:
        release.set()
    with pytest.raises(OSError if fail_save else asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert events == ([] if fail_save else ["saved", "done"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adaptive", "pressure", "expected_delay"),
    [
        (False, "continuous", 0),
        (True, "none", 0),
        (True, "late", 0.5),
        (True, "recent", 2),
        (True, "continuous", 5),
        (True, "shutdown", 0.5),
    ],
)
async def test_backfill_defers_only_before_claim_and_has_bounded_progress(
    monkeypatch, adaptive, pressure, expected_delay
):
    now = 100.0
    sleeps, claims = [], []
    store = SimpleNamespace(last_slow_search_lock_at=-float("inf"))
    store.has_search_pressure = lambda at, window: at - store.last_slow_search_lock_at < window
    monkeypatch.setattr(background_task_service, "time", SimpleNamespace(monotonic=lambda: now))

    async def sleep(seconds):
        nonlocal now
        sleeps.append(seconds)
        now += seconds
        if len(sleeps) == 1 and pressure == "late":
            now += 0.2
        if pressure in {"continuous", "shutdown"} or pressure == "recent" and len(sleeps) == 1:
            store.last_slow_search_lock_at = now
        if pressure == "shutdown" and len(sleeps) == 2:
            kernel._background_stopping = True

    async def claim(**kwargs):
        claims.append(kwargs)
        kernel._background_stopping = True

    kernel = SimpleNamespace(
        _background_stopping=False,
        _cfg=lambda key, default: adaptive,
        _paragraph_vector_backfill_enabled=lambda: True,
        _paragraph_vector_backfill_interval_seconds=lambda: 60,
        _paragraph_vector_backfill_batch_size=lambda: 64,
        _paragraph_vector_backfill_max_retry=lambda: 5,
        _is_embedding_degraded=lambda: False,
        _dual_vector_pools_enabled=lambda: False,
        vector_store=store,
        _sleep_background=sleep,
        _run_paragraph_backfill_once=claim,
    )
    await MemoryBackgroundTaskService(cast(SDKMemoryKernel, kernel))._paragraph_vector_backfill_loop()
    assert sleeps[0] == 60 and sum(sleeps[1:]) == expected_delay
    assert claims == ([] if pressure == "shutdown" else [{"limit": 64, "max_retry": 5, "trigger": "loop"}])


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["training", "legacy_copy"])
async def test_repeated_shutdown_keeps_actual_vector_workers_locked(monkeypatch, operation):
    monkeypatch.setattr(async_work, "TASK_STOP_TIMEOUT_SECONDS", 0.02)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    closed = []
    vector_lock = asyncio.Lock()

    def write(**kwargs):
        assert kwargs == ({"force_train": True} if operation == "training" else {"batch_size": 256})
        started.set()
        try:
            if not release.wait(timeout=5):
                raise TimeoutError("test vector worker was not released")
            return {"trained": True, "done": True}
        finally:
            finished.set()

    def close():
        assert finished.is_set()
        assert not vector_lock.locked()
        closed.append(True)

    kernel = SimpleNamespace(
        _background_lock=asyncio.Lock(),
        _background_tasks={},
        _background_stopping=False,
        _vector_persist_blocked_until_rebuild=False,
        _vector_rebuild_lock=vector_lock,
        _dual_vector_pools_enabled=lambda: False,
        _cfg=lambda key, default: default,
        vector_store=SimpleNamespace(needs_training=lambda threshold: True, warmup_index=write),
        _save_vector_store=lambda store: pytest.fail("cancelled training must not publish"),
        _legacy_vector_view=object(),
        _copy_legacy_vectors_once=write,
        _cleanup_vector_quarantine=lambda: pytest.fail("cancelled copy must not clean up"),
        import_task_manager=None,
        retrieval_tuning_manager=None,
        _close_runtime=close,
    )
    typed_kernel = cast(SDKMemoryKernel, kernel)
    service = MemoryBackgroundTaskService(typed_kernel)
    kernel._stop_background_tasks = service._stop_background_tasks
    shutdown = MemoryRuntimeLifecycleService(typed_kernel)._shutdown_serialized
    run = service._train_runtime_vector_indexes_once if operation == "training" else service._legacy_vector_copy_loop
    worker = asyncio.create_task(run(), name=f"actual-vector-{operation}")
    kernel._background_tasks[operation] = worker
    try:
        assert await asyncio.to_thread(started.wait, 1)
        for _ in range(2):
            with pytest.raises(RuntimeError, match=f"actual-vector-{operation}"):
                await asyncio.wait_for(shutdown(), timeout=1)
            assert vector_lock.locked()
            assert not worker.done()
            assert not finished.is_set()
            assert not closed
            assert kernel._background_tasks[operation] is worker

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert finished.is_set()
        assert not vector_lock.locked()
        await shutdown()
        assert closed == [True]
        assert kernel._background_tasks == {}
    finally:
        release.set()
        await asyncio.gather(worker, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 1)
