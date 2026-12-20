from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, cast
from unittest.mock import AsyncMock

import asyncio
import json
import threading

import pytest
import tomlkit

from src.A_memorix.host_service import AMemorixHostService, _backup_config_file
from src.common.runtime_loop import get_main_loop, set_main_loop
from src.config.official_configs import (
    AMemorixConfig,
    AMemorixMemoryEvolutionConfig,
    AMemorixThresholdConfig,
)


class _FakeConfigManager:
    def __init__(self, reload_results: List[bool]) -> None:
        self.reload_results = list(reload_results)
        self.reload_calls: List[Optional[Sequence[str]]] = []

    async def reload_config(
        self,
        changed_scopes: Optional[Sequence[str]] = None,
        *,
        suppression_token: Optional[str] = None,
    ) -> bool:
        self.reload_calls.append(changed_scopes)
        if not self.reload_results:
            raise AssertionError("reload_config 调用次数超出预期")
        return self.reload_results.pop(0)


def _write_initial_config(path: Path) -> bytes:
    content = (
        '# 保留主配置注释\n'
        '[inner]\n'
        'version = "8.14.33"\n'
        '\n'
        '[a_memorix.memory]\n'
        'half_life_hours = 24.0\n'
        'prune_threshold = 0.1\n'
        'revive_threshold = 0.15\n'
        '\n'
        '[a_memorix.web.import]\n'
        'enabled = true\n'
    ).encode("utf-8")
    path.write_bytes(content)
    return content


def _prepare_service(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reload_results: List[bool],
) -> Tuple[AMemorixHostService, Path, _FakeConfigManager, bytes]:
    config_path = tmp_path / "bot_config.toml"
    original_content = _write_initial_config(config_path)
    config_manager = _FakeConfigManager(reload_results)
    service = AMemorixHostService()
    monkeypatch.setattr(service, "reload", AsyncMock())
    monkeypatch.setattr("src.A_memorix.host_service._get_bot_config_path", lambda: config_path)
    monkeypatch.setattr("src.A_memorix.host_service._get_config_manager", lambda: config_manager)
    return service, config_path, config_manager, original_content


@pytest.mark.asyncio
async def test_structured_config_validation_happens_before_backup_and_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, original_content = _prepare_service(monkeypatch, tmp_path, [True])

    with pytest.raises(ValueError, match="half_life_hours"):
        await service.update_config({"memory": {"half_life_hours": 0}})

    assert config_path.read_bytes() == original_content
    assert config_manager.reload_calls == []
    assert list(tmp_path.glob("bot_config.toml.backup.*")) == []


@pytest.mark.asyncio
async def test_raw_config_validation_happens_before_backup_and_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, original_content = _prepare_service(monkeypatch, tmp_path, [True])

    with pytest.raises(ValueError, match="revive_threshold"):
        await service.update_raw_config(
            "[a_memorix.memory]\nprune_threshold = 0.2\nrevive_threshold = 0.15\n"
        )

    assert config_path.read_bytes() == original_content
    assert config_manager.reload_calls == []
    assert list(tmp_path.glob("bot_config.toml.backup.*")) == []


@pytest.mark.asyncio
async def test_config_reload_failure_restores_original_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, original_content = _prepare_service(monkeypatch, tmp_path, [False, True])

    with pytest.raises(RuntimeError, match="已恢复写入前的配置"):
        await service.update_config({"plugin": {"enabled": False}})

    assert config_path.read_bytes() == original_content
    assert config_manager.reload_calls == [("bot",), ("bot",)]
    cast(AsyncMock, service.reload).assert_awaited_once()


@pytest.mark.asyncio
async def test_valid_partial_config_update_preserves_other_sections(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, _ = _prepare_service(monkeypatch, tmp_path, [True])

    result = await service.update_config({"plugin": {"enabled": False}})

    saved = tomlkit.loads(config_path.read_text(encoding="utf-8"))
    assert result["success"] is True
    assert saved["inner"]["version"] == "8.14.33"
    assert saved["a_memorix"]["plugin"]["enabled"] is False
    assert saved["a_memorix"]["memory"]["half_life_hours"] == 24.0
    assert saved["a_memorix"]["web"]["import"]["enabled"] is True
    assert config_manager.reload_calls == [("bot",)]
    cast(AsyncMock, service.reload).assert_awaited_once()


@pytest.mark.asyncio
async def test_raw_config_update_replaces_a_memorix_section(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, _ = _prepare_service(monkeypatch, tmp_path, [True])

    result = await service.update_raw_config("[a_memorix.plugin]\nenabled = false\n")

    saved = tomlkit.loads(config_path.read_text(encoding="utf-8"))
    assert result["success"] is True
    assert saved["inner"]["version"] == "8.14.33"
    assert saved["a_memorix"]["plugin"]["enabled"] is False
    assert "memory" not in saved["a_memorix"]
    assert "web" not in saved["a_memorix"]
    assert config_manager.reload_calls == [("bot",)]
    cast(AsyncMock, service.reload).assert_awaited_once()


@pytest.mark.asyncio
async def test_host_reload_failure_restores_original_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, original_content = _prepare_service(monkeypatch, tmp_path, [True, True])
    monkeypatch.setattr(service, "reload", AsyncMock(side_effect=[RuntimeError("reload failed"), None]))

    with pytest.raises(RuntimeError, match="已恢复写入前的配置"):
        await service.update_config({"plugin": {"enabled": False}})

    assert config_path.read_bytes() == original_content
    assert config_manager.reload_calls == [("bot",), ("bot",)]
    assert cast(AsyncMock, service.reload).await_count == 2


@pytest.mark.asyncio
async def test_external_config_overwrite_is_reported_without_rollback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, original_content = _prepare_service(monkeypatch, tmp_path, [])

    async def overwrite_during_reload(
        changed_scopes: Optional[Sequence[str]] = None,
        *,
        suppression_token: Optional[str] = None,
    ) -> bool:
        config_manager.reload_calls.append(changed_scopes)
        config_path.write_bytes(original_content)
        return True

    monkeypatch.setattr(config_manager, "reload_config", overwrite_during_reload)

    with pytest.raises(RuntimeError, match="被其他写入覆盖"):
        await service.update_config({"plugin": {"enabled": False}})

    assert config_path.read_bytes() == original_content
    assert config_manager.reload_calls == [("bot",), ("bot",)]
    cast(AsyncMock, service.reload).assert_awaited_once()


@pytest.mark.asyncio
async def test_reload_failure_does_not_overwrite_external_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, config_path, config_manager, original_content = _prepare_service(monkeypatch, tmp_path, [])
    external_content = original_content.replace(b"half_life_hours = 24.0", b"half_life_hours = 48.0")

    async def overwrite_then_reload(
        changed_scopes: Optional[Sequence[str]] = None,
        *,
        suppression_token: Optional[str] = None,
    ) -> bool:
        config_manager.reload_calls.append(changed_scopes)
        if len(config_manager.reload_calls) == 1:
            config_path.write_bytes(external_content)
            return False
        return True

    monkeypatch.setattr(config_manager, "reload_config", overwrite_then_reload)

    with pytest.raises(RuntimeError, match="检测到其他写入"):
        await service.update_config({"plugin": {"enabled": False}})

    assert config_path.read_bytes() == external_content
    assert config_manager.reload_calls == [("bot",), ("bot",)]
    cast(AsyncMock, service.reload).assert_awaited_once()


@pytest.mark.asyncio
async def test_reload_callback_suppression_uses_explicit_token_across_tasks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, _, config_manager, _ = _prepare_service(monkeypatch, tmp_path, [])
    reload_started = asyncio.Event()
    allow_reload_to_finish = asyncio.Event()

    async def blocking_reload(
        changed_scopes: Optional[Sequence[str]] = None,
        *,
        suppression_token: Optional[str] = None,
    ) -> bool:
        config_manager.reload_calls.append(changed_scopes)
        # 模拟跨任务/跨循环派发回调，显式传递 suppression_token 仍能精准抑制自身回调。
        await asyncio.create_task(
            service.on_config_reload(changed_scopes, suppression_token=suppression_token)
        )
        reload_started.set()
        await allow_reload_to_finish.wait()
        return True

    monkeypatch.setattr(config_manager, "reload_config", blocking_reload)
    reload_task = asyncio.create_task(service._reload_config_manager(config_manager))
    await reload_started.wait()

    await service.on_config_reload(("bot",))
    allow_reload_to_finish.set()

    assert await reload_task is True
    cast(AsyncMock, service.reload).assert_awaited_once()


def test_config_backups_are_unique_and_keep_their_original_content(tmp_path: Path) -> None:
    config_path = tmp_path / "bot_config.toml"
    config_path.write_bytes(b"first")
    first_backup = _backup_config_file(config_path)
    config_path.write_bytes(b"second")
    second_backup = _backup_config_file(config_path)

    assert first_backup is not None
    assert second_backup is not None
    assert first_backup != second_backup
    assert first_backup.read_bytes() == b"first"
    assert second_backup.read_bytes() == b"second"


def test_atomic_replace_does_not_commit_when_permission_update_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "bot_config.toml"
    config_path.write_bytes(b"original")

    def fail_chmod(path: Path, mode: int) -> None:
        raise PermissionError("chmod failed")

    monkeypatch.setattr("src.A_memorix.host_service.os.chmod", fail_chmod)

    with pytest.raises(PermissionError, match="chmod failed"):
        AMemorixHostService._replace_config_file(config_path, b"candidate")

    assert config_path.read_bytes() == b"original"
    assert list(tmp_path.glob(".bot_config.toml.*.tmp")) == []


def test_static_config_schema_uses_source_attempt_budget_contract() -> None:
    project_root = Path(__file__).resolve().parents[2]
    schema = json.loads((project_root / "src" / "A_memorix" / "config_schema.json").read_text(encoding="utf-8"))
    field = schema["sections"]["episode"]["fields"]["source_max_retry"]

    assert field["min"] == 1
    assert field["label"] == "来源任务最大尝试次数"
    assert "包含首次尝试" in field["description"]


def test_config_contract_rejects_crossed_threshold_ranges() -> None:
    with pytest.raises(ValueError, match="min_threshold 必须小于 max_threshold"):
        AMemorixConfig(
            threshold=cast(AMemorixThresholdConfig, {"min_threshold": 0.9, "max_threshold": 0.5})
        )

    with pytest.raises(ValueError, match="revive_threshold 必须大于 prune_threshold"):
        AMemorixConfig(
            memory=cast(AMemorixMemoryEvolutionConfig, {"prune_threshold": 0.4, "revive_threshold": 0.2})
        )


def test_static_memory_schema_matches_exclusive_config_bounds() -> None:
    project_root = Path(__file__).resolve().parents[2]
    schema = json.loads((project_root / "src" / "A_memorix" / "config_schema.json").read_text(encoding="utf-8"))
    fields = schema["sections"]["memory"]["fields"]

    assert fields["prune_threshold"]["min"] == 0.01
    assert fields["prune_threshold"]["max"] == 0.99
    assert fields["revive_threshold"]["min"] == 0.01
    assert fields["revive_threshold"]["max"] == 1


@pytest.mark.asyncio
async def test_lifecycle_and_config_update_converge_to_main_loop_and_offload_disk_io(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    service, _, config_manager, _ = _prepare_service(monkeypatch, tmp_path, [True, True])
    main_loop = asyncio.get_running_loop()
    main_thread_id = threading.get_ident()
    previous_loop = get_main_loop()

    observed_reload_loops: list[asyncio.AbstractEventLoop] = []
    observed_replace_threads: list[int] = []
    observed_lifecycle_loops: list[tuple[str, asyncio.AbstractEventLoop]] = []

    orig_replace = AMemorixHostService._replace_config_file

    def tracked_replace(path: Path, content: bytes) -> None:
        observed_replace_threads.append(threading.get_ident())
        orig_replace(path, content)

    async def tracked_reload_config(
        changed_scopes: Optional[Sequence[str]] = None,
        *,
        suppression_token: Optional[str] = None,
    ) -> bool:
        observed_reload_loops.append(asyncio.get_running_loop())
        config_manager.reload_calls.append(changed_scopes)
        return config_manager.reload_results.pop(0)

    async def tracked_ensure_startup() -> None:
        observed_lifecycle_loops.append(("ensure_startup", asyncio.get_running_loop()))

    async def tracked_shutdown_locked() -> None:
        observed_lifecycle_loops.append(("shutdown", asyncio.get_running_loop()))

    monkeypatch.setattr(AMemorixHostService, "_replace_config_file", staticmethod(tracked_replace))
    monkeypatch.setattr(config_manager, "reload_config", tracked_reload_config)
    monkeypatch.setattr(service, "_ensure_startup_task", tracked_ensure_startup)
    monkeypatch.setattr(service, "_shutdown_locked", tracked_shutdown_locked)
    monkeypatch.setattr(service, "is_enabled", lambda: True)

    set_main_loop(main_loop)
    try:
        errors: list[BaseException] = []

        def run_from_webui_thread() -> None:
            worker_loop = asyncio.new_event_loop()
            try:
                worker_loop.run_until_complete(service.update_config({"plugin": {"enabled": False}}))
                worker_loop.run_until_complete(service.update_raw_config("[a_memorix.plugin]\nenabled = true\n"))
                worker_loop.run_until_complete(service.start())
                worker_loop.run_until_complete(service.stop())
            except BaseException as exc:
                errors.append(exc)
            finally:
                worker_loop.close()

        thread = threading.Thread(target=run_from_webui_thread)
        thread.start()
        while thread.is_alive():
            await asyncio.sleep(0.01)
        thread.join()

        assert not errors
        assert observed_reload_loops == [main_loop, main_loop]
        assert all(tid != main_thread_id for tid in observed_replace_threads)
        assert observed_lifecycle_loops == [("ensure_startup", main_loop), ("shutdown", main_loop)]
    finally:
        set_main_loop(previous_loop)


@pytest.mark.asyncio
async def test_reload_and_stop_drain_inflight_invokes_before_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoke_entered = asyncio.Event()
    release_invoke = asyncio.Event()
    events: list[str] = []

    class _SlowInvokeKernel:
        async def search_memory(self, request: Any) -> dict[str, Any]:
            events.append("invoke_started")
            invoke_entered.set()
            await release_invoke.wait()
            events.append("invoke_finished")
            return {"summary": "ok", "hits": []}

        async def shutdown(self) -> None:
            events.append("kernel_shutdown")

    service = AMemorixHostService()
    kernel = _SlowInvokeKernel()
    service._kernel = kernel  # type: ignore[assignment]
    service._runtime_state = "ready"
    monkeypatch.setattr(service, "is_enabled", lambda: True)
    monkeypatch.setattr(service, "_read_config", lambda: {"plugin": {"enabled": False}})
    monkeypatch.setattr("src.A_memorix.host_service.resolve_scope", lambda chat_id, cap: ({chat_id}, False))

    inflight = asyncio.create_task(service.invoke("search_memory", {"query": "test", "chat_id": "c1"}))
    await invoke_entered.wait()

    reload_task = asyncio.create_task(service.reload())
    await asyncio.sleep(0)
    assert events == ["invoke_started"]

    # 停机排空期间新到 invoke 应直接拒绝而不触发内核或重启
    rejected = await service.invoke("ingest_text", {"external_id": "new-during-stop", "text": "x"})
    assert rejected["success"] is False
    assert rejected["reason"] == "a_memorix_stopping"

    release_invoke.set()
    result = await inflight
    await reload_task

    assert result["summary"] == "ok"
    assert events == ["invoke_started", "invoke_finished", "kernel_shutdown"]
    assert service._kernel is None
    assert service._runtime_state == "stopped"


@pytest.mark.asyncio
async def test_startup_queue_compacts_active_records_and_dead_letters_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _MixedKernel:
        def __init__(self) -> None:
            self.fail_transient = True

        async def ingest_text(self, **kwargs) -> dict[str, Any]:
            ext_id = str(kwargs.get("external_id", ""))
            if ext_id == "permanent-bad":
                raise ValueError("invalid payload")
            if ext_id == "transient-bad" and self.fail_transient:
                return {"success": False, "detail": "temporary busy"}
            return {"success": True, "stored_ids": [ext_id]}

        async def image_memory(self, *, action: str, **kwargs) -> dict[str, Any]:
            return {"success": True}

    service = AMemorixHostService()
    monkeypatch.setattr(service, "_read_config", lambda: {"storage": {"data_dir": str(tmp_path)}})
    queue_path = tmp_path / "startup_write_queue.jsonl"
    queue_path.write_text(
        "not-json\n"
        + "\n".join(
            json.dumps(record, ensure_ascii=False)
            for record in (
                {
                    "record_id": "done-ok",
                    "component_name": "image_memory",
                    "payload": {"action": "ingest", "image_base64": "A" * 4096},
                    "created_at": 1.0,
                },
                {
                    "record_id": "unknown-rec",
                    "component_name": "unknown",
                    "payload": {},
                    "created_at": 2.0,
                },
                {
                    "record_id": "perm-rec",
                    "component_name": "ingest_text",
                    "payload": {"external_id": "permanent-bad"},
                    "created_at": 3.0,
                },
                {
                    "record_id": "retry-rec",
                    "component_name": "ingest_text",
                    "payload": {"external_id": "transient-bad"},
                    "created_at": 4.0,
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )

    kernel = _MixedKernel()
    await service._ensure_startup_queue_cache()
    assert service._startup_queue_pending_count == 3

    read_calls = 0
    orig_pending = service._startup_queue_pending_records

    def count_reads() -> list[dict[str, Any]]:
        nonlocal read_calls
        read_calls += 1
        return orig_pending()

    monkeypatch.setattr(service, "_startup_queue_pending_records", count_reads)

    # 第 1 次回放：已命中缓存不再重读；done-ok 移出，perm-rec 立即死信，retry-rec 保留为 attempts=1
    await service._replay_startup_write_queue(kernel)  # type: ignore[arg-type]
    assert read_calls == 0

    active_rows = [json.loads(line) for line in queue_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["record_id"] for row in active_rows] == ["retry-rec"]
    assert active_rows[0]["attempts"] == 1
    assert service._startup_queue_pending_count == 1

    dead_rows = [
        json.loads(line)
        for line in (tmp_path / "startup_write_queue.dead_letter.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["record_id"] for row in dead_rows] == ["perm-rec"]
    assert dead_rows[0]["permanent"] is True

    # 第 2、3 次继续失败后，retry-rec 也移入死信并清空活跃队列
    await service._replay_startup_write_queue(kernel)  # type: ignore[arg-type]
    await service._replay_startup_write_queue(kernel)  # type: ignore[arg-type]

    assert queue_path.read_text(encoding="utf-8") == ""
    assert service._startup_queue_pending_count == 0
    dead_rows = [
        json.loads(line)
        for line in (tmp_path / "startup_write_queue.dead_letter.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["record_id"] for row in dead_rows] == ["perm-rec", "retry-rec"]
    assert dead_rows[1]["attempts"] == 3
    assert dead_rows[1]["permanent"] is False


@pytest.mark.asyncio
async def test_real_config_manager_reload_suppression_across_worker_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from src.config.config import CONFIG_VERSION, MODEL_CONFIG_VERSION, ConfigManager

    monkeypatch.delenv("MAIBOT_SHARED_MODEL_CATALOG", raising=False)
    monkeypatch.setattr("src.config.config.should_apply_legacy_migration", lambda _: False)
    monkeypatch.setattr("src.common.logger.apply_log_retention", lambda _policy: None)

    config_manager = ConfigManager()
    config_manager.bot_config_path = tmp_path / "bot_config.toml"
    config_manager.model_config_path = tmp_path / "model_config.toml"
    config_manager.bot_config_path.write_text(f'[inner]\nversion = "{CONFIG_VERSION}"\n', encoding="utf-8")
    config_manager.model_config_path.write_text(f'[inner]\nversion = "{MODEL_CONFIG_VERSION}"\n', encoding="utf-8")
    config_manager.initialize()

    service = AMemorixHostService()
    reload_mock = AsyncMock()
    monkeypatch.setattr(service, "reload", reload_mock)
    monkeypatch.setattr("src.A_memorix.host_service._get_bot_config_path", lambda: config_manager.bot_config_path)
    monkeypatch.setattr("src.A_memorix.host_service._get_config_manager", lambda: config_manager)
    service.register_config_reload_callback()

    main_loop = asyncio.get_running_loop()
    previous_loop = get_main_loop()
    set_main_loop(main_loop)
    try:
        errors: list[BaseException] = []

        def save_from_webui_thread() -> None:
            worker_loop = asyncio.new_event_loop()
            try:
                worker_loop.run_until_complete(service.update_config({"plugin": {"enabled": False}}))
            except BaseException as exc:
                errors.append(exc)
            finally:
                worker_loop.close()

        thread = threading.Thread(target=save_from_webui_thread)
        thread.start()
        while thread.is_alive():
            await asyncio.sleep(0.01)
        thread.join()

        assert not errors
        # update_config 抑制了自身的 on_config_reload 回调，只在 _reload_stable_config 中显式 reload 一次
        assert reload_mock.await_count == 1

        # 外部正常触发 ConfigManager.reload_config（无抑制令牌）应触发 on_config_reload -> service.reload()
        assert await config_manager.reload_config(changed_scopes=("bot",), changed_sections=("a_memorix",)) is True
        assert reload_mock.await_count == 2
    finally:
        set_main_loop(previous_loop)


@pytest.mark.asyncio
async def test_drain_active_invokes_timeout_proceeds_to_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invoke_entered = asyncio.Event()
    release_invoke = asyncio.Event()
    events: list[str] = []
    warnings: list[str] = []

    class _StuckKernel:
        async def search_memory(self, request: Any) -> dict[str, Any]:
            invoke_entered.set()
            await release_invoke.wait()
            return {"summary": "late", "hits": []}

        async def shutdown(self) -> None:
            events.append("kernel_shutdown")

    service = AMemorixHostService()
    service._kernel = _StuckKernel()  # type: ignore[assignment]
    service._runtime_state = "ready"
    monkeypatch.setattr(service, "is_enabled", lambda: True)
    monkeypatch.setattr("src.A_memorix.host_service.resolve_scope", lambda chat_id, cap: ({chat_id}, False))
    monkeypatch.setattr("src.A_memorix.host_service.logger.warning", warnings.append)

    orig_drain = service._drain_active_invokes
    monkeypatch.setattr(service, "_drain_active_invokes", lambda: orig_drain(timeout_s=0.02))

    inflight = asyncio.create_task(service.invoke("search_memory", {"query": "stuck", "chat_id": "c1"}))
    await invoke_entered.wait()

    await service.stop()

    assert events == ["kernel_shutdown"]
    assert service._kernel is None
    assert service._runtime_state == "stopped"
    assert any("1" in msg for msg in warnings)

    release_invoke.set()
    await inflight
    assert service._active_invoke_count == 0


def test_is_stopping_distinguishes_stopping_from_stopped() -> None:
    service = AMemorixHostService()
    assert service._runtime_state == "stopped"
    assert service.is_stopping() is False

    service._runtime_state = "ready"
    assert service.is_stopping() is False

    service._shutting_down = True
    assert service.is_stopping() is True

    service._shutting_down = False
    service._runtime_state = "stopping"
    assert service.is_stopping() is True


@pytest.mark.asyncio
async def test_reload_clears_shutting_down_before_ensure_startup_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AMemorixHostService()
    observed_states: list[tuple[bool, bool]] = []

    async def inspect_startup_task() -> None:
        observed_states.append((service._shutting_down, service.is_stopping()))

    monkeypatch.setattr(service, "_read_config", lambda: {"plugin": {"enabled": True}})
    monkeypatch.setattr(service, "_ensure_startup_task", inspect_startup_task)

    await service.reload()

    assert observed_states == [(False, False)]
    assert service._shutting_down is False


@pytest.mark.asyncio
async def test_startup_kernel_task_clears_queue_cache_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = AMemorixHostService()
    service._startup_queue_pending_cache = [{"record_id": "stale"}]
    service._startup_queue_cache_loaded = True
    service._runtime_state = "starting"
    monkeypatch.setattr(service, "_read_config", lambda: {"plugin": {"enabled": False}})

    await service._startup_kernel_task()

    assert service._startup_queue_pending_cache is None
    assert service._startup_queue_cache_loaded is False
    assert service._runtime_state == "stopped"


@pytest.mark.asyncio
async def test_startup_queue_json_decode_error_retries_and_empty_rewrite_skips_io(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _DecodeErrorKernel:
        async def ingest_text(self, **kwargs) -> dict[str, Any]:
            ext_id = str(kwargs.get("external_id", ""))
            if ext_id == "json-glitch":
                raise json.JSONDecodeError("bad gateway html", "<html>502</html>", 0)
            if ext_id == "missing-key":
                raise KeyError("missing_field")
            return {"success": True, "stored_ids": [ext_id]}

    service = AMemorixHostService()
    monkeypatch.setattr(service, "_read_config", lambda: {"storage": {"data_dir": str(tmp_path)}})
    queue_path = tmp_path / "startup_write_queue.jsonl"
    queue_path.write_text(
        "\n".join(
            json.dumps(record, ensure_ascii=False)
            for record in (
                {
                    "record_id": "json-rec",
                    "component_name": "ingest_text",
                    "payload": {"external_id": "json-glitch"},
                    "created_at": 1.0,
                },
                {
                    "record_id": "key-rec",
                    "component_name": "ingest_text",
                    "payload": {"external_id": "missing-key"},
                    "created_at": 2.0,
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )

    replace_calls: list[Tuple[Path, Path]] = []
    from src.common.atomic_file import replace_file as real_replace_file

    def tracked_replace_file(source: Path, target: Path) -> None:
        replace_calls.append((source, target))
        real_replace_file(source, target)

    monkeypatch.setattr("src.A_memorix.host_service.replace_file", tracked_replace_file)

    await service._replay_startup_write_queue(_DecodeErrorKernel())  # type: ignore[arg-type]

    # json.JSONDecodeError 应按瞬时错误保留重试，KeyError 作为 LookupError 立即移入死信
    active_rows = [json.loads(line) for line in queue_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["record_id"] for row in active_rows] == ["json-rec"]
    assert active_rows[0]["attempts"] == 1

    dead_rows = [
        json.loads(line)
        for line in (tmp_path / "startup_write_queue.dead_letter.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["record_id"] for row in dead_rows] == ["key-rec"]
    assert dead_rows[0]["permanent"] is True
    assert len(replace_calls) == 1

    # 空文件再次空写应直接跳过，不触发文件替换与目录刷盘
    empty_path = tmp_path / "empty_queue.jsonl"
    empty_path.write_bytes(b"")
    service._rewrite_jsonl_sync(empty_path, [])
    assert len(replace_calls) == 1

