from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Sequence, Set, Tuple

import asyncio
import base64
import json
import os
import stat
import time
import uuid

import tomlkit

from src.common.atomic_file import replace_file, sync_directory
from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.config.image_memory import is_image_embedding_configured
from src.config.official_configs import AMemorixConfig
from src.services.sharing_group_service import resolve_scope
from src.webui.utils.toml_utils import _update_toml_doc

from .core.runtime.admin_contracts import (
    AdminContractError,
    dispatch_admin_command,
    is_admin_component,
    parse_admin_command,
)
from .paths import default_data_dir, repo_root, resolve_repo_path, schema_path
from .runtime_registry import set_runtime_kernel

if TYPE_CHECKING:
    from src.services.recent_chat_memory import RecentChatMemorySearch
    from .core.runtime.sdk_memory_kernel import SDKMemoryKernel

logger = get_logger("a_memorix.host_service")

_INTERNAL_CONFIG_FIELDS = {"field_docs", "_validate_any", "suppress_any_warning"}
_STARTUP_QUEUE_MAX_ATTEMPTS = 3
_VALID_STARTUP_QUEUE_COMPONENTS = frozenset(
    {"ingest_summary", "ingest_text", "image_memory", "memory_profile_admin"}
)
_PERMANENT_STARTUP_QUEUE_ERRORS = (ValueError, TypeError, LookupError)


def _get_config_manager():
    from src.config.config import config_manager

    return config_manager


def _get_bot_config_path() -> Path:
    from src.config.config import BOT_CONFIG_PATH

    return BOT_CONFIG_PATH


def _to_builtin_data(obj: Any) -> Any:
    if hasattr(obj, "unwrap"):
        try:
            obj = obj.unwrap()
        except (AttributeError, TypeError, ValueError) as exc:
            logger.debug(f"配置值 unwrap 失败，保留原值: type={type(obj).__name__}, error={exc}")

    if isinstance(obj, dict):
        return {str(key): _to_builtin_data(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [_to_builtin_data(value) for value in obj]
    return obj


def _strip_internal_config_fields(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(key): _strip_internal_config_fields(value)
            for key, value in obj.items()
            if str(key) not in _INTERNAL_CONFIG_FIELDS
        }
    if isinstance(obj, list):
        return [_strip_internal_config_fields(value) for value in obj]
    return obj


def _backup_config_file(path: Path) -> Optional[Path]:
    if not path.exists():
        return None
    backup_name = f"{path.name}.backup.{datetime.now().strftime('%Y%m%d%H%M%S%f')}.{uuid.uuid4().hex}"
    backup_path = path.parent / backup_name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(backup_path, flags, 0o600), "wb") as handle:
            handle.write(path.read_bytes())
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(backup_path, stat.S_IMODE(path.stat().st_mode))
    except Exception:
        backup_path.unlink(missing_ok=True)
        raise
    return backup_path


class AMemorixHostService:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._config_update_lock = asyncio.Lock()
        self._queue_lock = asyncio.Lock()
        self._kernel: Optional[SDKMemoryKernel] = None
        self._recent_chat_search: Optional[RecentChatMemorySearch] = None
        self._recent_chat_tasks: Set[asyncio.Task] = set()
        self._startup_task: Optional[asyncio.Task] = None
        self._runtime_state = "stopped"
        self._shutting_down = False
        self._active_invoke_count = 0
        self._invokes_drained_event = asyncio.Event()
        self._invokes_drained_event.set()
        self._startup_error = ""
        self._startup_error_stage = ""
        self._startup_started_at: Optional[float] = None
        self._startup_finished_at: Optional[float] = None
        self._startup_queue_pending_count = 0
        self._startup_queue_pending_cache: Optional[list[Dict[str, Any]]] = None
        self._startup_queue_cache_loaded = False
        self._config_cache: Dict[str, Any] | None = None
        self._suppressed_reload_tokens: Set[str] = set()
        self._reload_callback_registered = False

    async def start(self) -> None:
        await run_on_main_loop(self._start_on_main_loop())

    async def _start_on_main_loop(self) -> None:
        async with self._lifecycle_lock:
            if not self.is_enabled():
                logger.info("A_Memorix 未启用，跳过长期记忆运行时初始化")
                return
            await self._ensure_startup_task()

    async def stop(self) -> None:
        await run_on_main_loop(self._stop_on_main_loop())

    async def _stop_on_main_loop(self) -> None:
        async with self._lifecycle_lock:
            self._shutting_down = True
            try:
                await self._drain_active_invokes()
                async with self._lock:
                    await self._shutdown_locked()
            finally:
                self._shutting_down = False

    async def reload(self) -> None:
        await run_on_main_loop(self._reload_on_main_loop())

    async def _reload_on_main_loop(self) -> None:
        async with self._lifecycle_lock:
            self._shutting_down = True
            try:
                await self._drain_active_invokes()
                async with self._lock:
                    await self._shutdown_locked()
                    self._shutting_down = False
                    self._config_cache = None
                    config = self._read_config()

                if self._is_enabled_config(config):
                    await self._ensure_startup_task()
                else:
                    logger.info("A_Memorix 配置为未启用，运行时保持关闭")
            finally:
                self._shutting_down = False

    def _begin_active_invoke(self) -> None:
        self._active_invoke_count += 1
        self._invokes_drained_event.clear()

    def _end_active_invoke(self) -> None:
        self._active_invoke_count = max(0, self._active_invoke_count - 1)
        if self._active_invoke_count == 0:
            self._invokes_drained_event.set()

    async def _drain_active_invokes(self, timeout_s: float = 5.0) -> None:
        if self._active_invoke_count <= 0:
            return
        try:
            await asyncio.wait_for(self._invokes_drained_event.wait(), timeout=timeout_s)
        except TimeoutError:
            logger.warning(
                f"A_Memorix 等待在途调用排空超时（{timeout_s:.1f}s），"
                f"仍有 {self._active_invoke_count} 个在途调用未结束，继续执行关闭"
            )

    def get_config_path(self) -> Path:
        return _get_bot_config_path()

    def get_schema_path(self) -> Path:
        return schema_path()

    def get_config_schema(self) -> Dict[str, Any]:
        path = self.get_schema_path()
        if not path.exists():
            return {
                "plugin_id": "a_memorix",
                "plugin_info": {
                    "name": "A_Memorix",
                    "version": "",
                    "description": "A_Memorix 配置结构",
                    "author": "A_Dawn",
                },
                "sections": {},
                "layout": {"type": "auto", "tabs": []},
            }

        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def get_config(self) -> Dict[str, Any]:
        return dict(self._read_config())

    def get_runtime_data_dir(self) -> Path:
        return self._runtime_data_dir()

    def is_enabled(self) -> bool:
        return self._is_enabled_config(self._read_config())

    def is_stopping(self) -> bool:
        return self._shutting_down or self._runtime_state == "stopping"

    @staticmethod
    def _is_enabled_config(config: Dict[str, Any]) -> bool:
        plugin_config = config.get("plugin") if isinstance(config, dict) else None
        if not isinstance(plugin_config, dict):
            return True
        return bool(plugin_config.get("enabled", True))

    def _build_default_config(self) -> Dict[str, Any]:
        return self._config_model_to_runtime_dict(AMemorixConfig())

    def get_raw_config_with_meta(self) -> Dict[str, Any]:
        config = self.get_config()
        default_config = self._build_default_config()
        raw_doc = tomlkit.document()
        raw_doc.add("a_memorix", config)
        return {
            "config": tomlkit.dumps(raw_doc),
            "exists": self.get_config_path().exists(),
            "using_default": config == default_config,
        }

    def get_raw_config(self) -> str:
        payload = self.get_raw_config_with_meta()
        return str(payload.get("config", "") or "")

    async def update_raw_config(self, raw_config: str) -> Dict[str, Any]:
        return await run_on_main_loop(self._update_raw_config_on_main_loop(raw_config))

    async def _update_raw_config_on_main_loop(self, raw_config: str) -> Dict[str, Any]:
        loaded = tomlkit.loads(raw_config)
        raw_payload = _to_builtin_data(loaded) if isinstance(loaded, dict) else {}
        config_payload = raw_payload.get("a_memorix") if isinstance(raw_payload.get("a_memorix"), dict) else raw_payload
        path, backup_path = await self._write_config_to_bot_config(config_payload, replace=True)
        return {
            "success": True,
            "message": "配置已保存",
            "backup_path": str(backup_path) if backup_path is not None else "",
            "config_path": str(path),
        }

    async def update_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        return await run_on_main_loop(self._update_config_on_main_loop(config))

    async def _update_config_on_main_loop(self, config: Dict[str, Any]) -> Dict[str, Any]:
        path, backup_path = await self._write_config_to_bot_config(config)
        return {
            "success": True,
            "message": "配置已保存",
            "backup_path": str(backup_path) if backup_path is not None else "",
            "config_path": str(path),
        }

    async def invoke(
        self,
        component_name: str,
        args: Dict[str, Any] | None = None,
        *,
        timeout_ms: Optional[int] = None,
    ) -> Any:
        """将跨线程管理请求统一投递到主循环，保证内核的异步锁有效。"""
        return await run_on_main_loop(self._invoke_on_runtime(component_name, args, timeout_ms=timeout_ms))

    async def _invoke_on_runtime(
        self, component_name: str, args: Dict[str, Any] | None = None,
        *, timeout_ms: Optional[int] = None,
    ) -> Any:
        from src.services.chat_migration_gate import chat_migration_gate

        payload = args or {}
        session_id = str(payload.get("chat_id") or payload.get("session_id") or "")
        if session_id and component_name != "memory_chat_migration":
            async with chat_migration_gate.activity(session_id):
                return await self._invoke_unguarded(component_name, args, timeout_ms=timeout_ms)
        return await self._invoke_unguarded(component_name, args, timeout_ms=timeout_ms)

    async def _invoke_unguarded(
        self,
        component_name: str,
        args: Dict[str, Any] | None = None,
        *,
        timeout_ms: Optional[int] = None,
    ) -> Any:
        """将 MaiBot 宿主请求路由到共享 A_Memorix 内核。

        本层负责启动状态、宿主参数适配、共享聊天范围、启动期写入排队和管理命令
        分发；检索、写入及维护操作的业务语义由内核服务负责。
        """
        if timeout_ms is not None and (
            not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or timeout_ms <= 0
        ):
            raise ValueError("timeout_ms 必须是正整数")
        if self._shutting_down:
            payload = args or {}
            if not self.is_enabled():
                return self._disabled_response(component_name)
            return await self._unavailable_response(component_name, payload)

        self._begin_active_invoke()
        try:
            if timeout_ms is None:
                return await self._invoke(component_name, args)
            try:
                async with asyncio.timeout(timeout_ms / 1000):
                    return await self._invoke(component_name, args)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"A_Memorix 调用超时: component={component_name}, timeout_ms={timeout_ms}"
                ) from exc
        finally:
            self._end_active_invoke()

    async def _invoke(self, component_name: str, args: Dict[str, Any] | None = None) -> Any:
        payload = args or {}
        if not self.is_enabled():
            return self._disabled_response(component_name)
        if self._shutting_down:
            return await self._unavailable_response(component_name, payload)
        kernel = self._kernel
        if kernel is None or self._runtime_state != "ready":
            if self._runtime_state == "stopped":
                await self._ensure_startup_task()
            return await self._unavailable_response(component_name, payload)

        if component_name == "memory_chat_migration":
            from .core.runtime.services.chat_migration_service import ChatMemoryMigration
            from src.services.chat_migration_gate import settled_thread

            service = ChatMemoryMigration(kernel.metadata_store)
            action = payload["action"]
            arguments = {key: value for key, value in payload.items() if key != "action"}
            if action == "snapshot":
                return await asyncio.to_thread(service.snapshot, **arguments)
            if action == "apply":
                return await settled_thread(service.apply, **arguments)
            if action == "restore":
                return await settled_thread(service.restore, **arguments)
            raise ValueError("未知记忆迁移动作")

        if component_name == "retrieve_recent_chat_context":
            from src.services.recent_chat_memory import RecentChatMemorySearch

            chat_id = payload["chat_id"]
            shared_ids = tuple(resolve_scope(chat_id, "memory")[0]) if payload["cross_chat"] else ()
            if self._recent_chat_search is None:
                self._recent_chat_search = RecentChatMemorySearch()
            task = asyncio.create_task(self._recent_chat_search.search(
                kernel, messages=payload["messages"], chat_id=chat_id, group_id=payload["group_id"],
                shared_chat_ids=shared_ids, window_size=payload["window_size"], limit=payload["limit"],
            ))
            self._recent_chat_tasks.add(task)
            try:
                return await task
            finally:
                self._recent_chat_tasks.discard(task)

        if component_name == "search_memory":
            from .core.runtime.sdk_memory_kernel import KernelSearchRequest

            chat_id = str(payload.get("chat_id", "") or "").strip()
            shared_ids, global_memory_sharing_enabled = resolve_scope(chat_id, "memory")
            purpose = str(payload.get("purpose", "memory"))
            limit = payload.get("limit", 5)
            if purpose == "knowledge" and (type(limit) is not int or not 1 <= limit <= 20):
                return {"success": False, "hits": [], "purpose": purpose,
                        "retrieval_status": "error", "error": "invalid_knowledge_limit"}
            installation_ids = payload.get("installation_ids", [])
            if not isinstance(installation_ids, (list, tuple)) or any(
                not isinstance(item, str) or not item.strip() for item in installation_ids
            ):
                return {"success": False, "hits": [], "purpose": purpose,
                        "retrieval_status": "error", "error": "invalid_installation_ids"}
            search_chat_id = "" if global_memory_sharing_enabled and purpose == "memory" else chat_id
            shared_chat_ids = ()
            if not global_memory_sharing_enabled or purpose == "knowledge":
                shared_chat_ids = tuple(shared_ids)

            return await kernel.search_memory(
                KernelSearchRequest(
                    query=str(payload.get("query", "") or ""),
                    limit=int(payload.get("limit", 5) or 5),
                    mode=str(payload.get("mode", "search") or "search"),
                    chat_id=search_chat_id,
                    shared_chat_ids=shared_chat_ids,
                    purpose=purpose, installation_ids=tuple(installation_ids),
                    person_id=str(payload.get("person_id", "") or ""),
                    time_start=payload.get("time_start"),
                    time_end=payload.get("time_end"),
                    respect_filter=bool(payload.get("respect_filter", True)),
                    user_id=str(payload.get("user_id", "") or "").strip(),
                    group_id=str(payload.get("group_id", "") or "").strip(),
                )
            )

        if component_name == "enqueue_feedback_task":
            return await kernel.enqueue_feedback_task(
                query_tool_id=str(payload.get("query_tool_id", "") or ""),
                session_id=str(payload.get("session_id", "") or ""),
                query_timestamp=payload.get("query_timestamp"),
                structured_content=payload.get("structured_content")
                if isinstance(payload.get("structured_content"), dict)
                else {},
            )

        if component_name in {"ingest_summary", "ingest_text"}:
            return await self._dispatch_ingest_write(kernel, component_name, payload)

        if component_name == "get_person_profile":
            return await kernel.get_person_profile(
                person_id=str(payload.get("person_id", "") or ""),
                chat_id=str(payload.get("chat_id", "") or ""),
                limit=max(1, int(payload.get("limit", 10) or 10)),
            )

        if component_name == "maintain_memory":
            return await kernel.maintain_memory(
                action=str(payload.get("action", "") or ""),
                target=str(payload.get("target", "") or ""),
                hours=payload.get("hours"),
                reason=str(payload.get("reason", "") or ""),
                limit=max(1, int(payload.get("limit", 50) or 50)),
            )

        if component_name == "memory_stats":
            return kernel.memory_stats()

        if component_name == "image_memory":
            action = str(payload.get("action") or "").strip().lower()
            scoped_payload = dict(payload)
            if action in {"search", "get"} and "chat_ids" not in scoped_payload:
                chat_id = str(payload.get("chat_id") or "").strip()
                shared_ids, is_global = resolve_scope(chat_id, "memory")
                scoped_payload["chat_ids"] = None if is_global else sorted(shared_ids)
            scoped_payload.pop("action", None)
            return await kernel.image_memory(action=action, **scoped_payload)

        if component_name == "memory_bundle_admin" and str(payload.get("action") or "").strip().lower() == "catalog":
            chat_id = str(payload.get("chat_id", "")).strip()
            payload = {**payload, "chat_id": chat_id,
                       "shared_chat_ids": tuple(resolve_scope(chat_id, "memory")[0])}

        if is_admin_component(component_name):
            try:
                command = parse_admin_command(component_name, payload)
            except AdminContractError as exc:
                return exc.to_response()
            result = await dispatch_admin_command(kernel, command)
            if command.component_name == "memory_runtime_admin" and isinstance(result, dict):
                return {**result, **self._startup_status_payload()}
            return result

        raise RuntimeError(f"不支持的 A_Memorix 调用: {component_name}")

    async def _ensure_kernel(self) -> SDKMemoryKernel:
        async with self._lock:
            if self._kernel is None:
                raise RuntimeError(self._startup_error or "A_Memorix 正在初始化")
            return self._kernel

    async def _ensure_startup_task(self) -> None:
        await self._ensure_startup_queue_cache()
        async with self._lock:
            if self._kernel is not None and self._runtime_state == "ready":
                return
            if self._startup_task is not None and not self._startup_task.done():
                return
            self._runtime_state = "starting"
            self._startup_error = ""
            self._startup_error_stage = ""
            self._startup_started_at = time.time()
            self._startup_finished_at = None
            self._startup_task = asyncio.create_task(self._startup_kernel_task(), name="A_Memorix.host_startup")

    async def _startup_kernel_task(self) -> None:
        from .core.runtime.sdk_memory_kernel import SDKMemoryKernel

        kernel: Optional[SDKMemoryKernel] = None
        try:
            config = self._read_config()
            if not self._is_enabled_config(config):
                async with self._queue_lock, self._lock:
                    self._startup_queue_pending_cache = None
                    self._startup_queue_cache_loaded = False
                    self._runtime_state = "stopped"
                    self._startup_finished_at = time.time()
                return
            async with self._lock:
                self._runtime_state = "migrating"
                self._startup_error_stage = "startup_migration"
            kernel = SDKMemoryKernel(plugin_root=repo_root(), config=self._build_kernel_config(config))
            await kernel.initialize()
            # 等待启动期写入落盘后再发布就绪状态，避免回放快照漏掉正在入队的记录。
            async with self._queue_lock, self._lock:
                self._kernel = kernel
                self._runtime_state = "ready"
                self._startup_error = ""
                self._startup_error_stage = ""
                self._startup_finished_at = time.time()
                set_runtime_kernel(kernel)
            await self._replay_startup_write_queue(kernel)
            async with self._lock:
                if self._kernel is kernel and self._runtime_state == "ready":
                    self._startup_finished_at = time.time()
        except asyncio.CancelledError:
            if kernel is not None:
                shutdown = getattr(kernel, "shutdown", None)
                if callable(shutdown):
                    await shutdown()
                else:
                    kernel.close()
            if self._kernel is kernel:
                self._kernel = None
            self._startup_queue_pending_cache = None
            self._startup_queue_cache_loaded = False
            self._runtime_state = "stopped"
            self._startup_finished_at = time.time()
            set_runtime_kernel(None)
            raise
        except Exception as exc:
            if kernel is not None:
                shutdown = getattr(kernel, "shutdown", None)
                if callable(shutdown):
                    await shutdown()
                else:
                    kernel.close()
            set_runtime_kernel(None)
            async with self._lock:
                self._kernel = None
                self._startup_queue_pending_cache = None
                self._startup_queue_cache_loaded = False
                self._runtime_state = "failed"
                self._startup_error = str(exc)
                if not self._startup_error_stage:
                    self._startup_error_stage = "startup"
                self._startup_finished_at = time.time()
            logger.error(f"A_Memorix 后台初始化失败: {exc}", exc_info=True)

    @staticmethod
    def _build_kernel_config(config: Dict[str, Any]) -> Dict[str, Any]:
        """仅对运行时关闭缺少图片嵌入模型的图片记忆，保留用户配置。"""
        image_config = dict(config.get("image_memory", {}))
        image_config["enabled"] = image_config.get("enabled", True) and is_image_embedding_configured(
            image_config.get("task_name", "image_embedding")
        )
        return {**config, "image_memory": image_config}

    def _read_config(self) -> Dict[str, Any]:
        if self._config_cache is not None:
            return dict(self._config_cache)

        try:
            config_model = _get_config_manager().get_global_config().a_memorix
        except Exception as exc:
            logger.warning(f"读取 A_Memorix 主配置失败，使用默认值: {exc}")
            defaults = self._build_default_config()
            self._config_cache = defaults
            return dict(defaults)

        self._config_cache = self._config_model_to_runtime_dict(config_model)
        return dict(self._config_cache)

    def _runtime_data_dir(self) -> Path:
        config = self._read_config()
        storage_cfg = config.get("storage") if isinstance(config, dict) else {}
        data_dir = "./data"
        if isinstance(storage_cfg, dict):
            data_dir = str(storage_cfg.get("data_dir", data_dir) or data_dir)
        return resolve_repo_path(data_dir, fallback=default_data_dir())

    def _startup_queue_path(self) -> Path:
        return self._runtime_data_dir() / "startup_write_queue.jsonl"

    def _startup_queue_done_path(self) -> Path:
        return self._runtime_data_dir() / "startup_write_queue.done.jsonl"

    def _startup_queue_failed_path(self) -> Path:
        return self._runtime_data_dir() / "startup_write_queue.failed.jsonl"

    def _startup_queue_dead_letter_path(self) -> Path:
        return self._runtime_data_dir() / "startup_write_queue.dead_letter.jsonl"

    @staticmethod
    def _ensure_jsonl_append_boundary(path: Path) -> None:
        if not path.exists() or path.stat().st_size <= 0:
            return
        with path.open("rb+") as handle:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) == b"\n":
                return
            handle.seek(0, os.SEEK_END)
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _append_jsonl_sync(self, path: Path, payload: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        self._ensure_jsonl_append_boundary(path)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _rewrite_jsonl_sync(path: Path, rows: Sequence[Dict[str, Any]]) -> None:
        if not rows and (not path.exists() or path.stat().st_size == 0):
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        content = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows).encode("utf-8")
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(temp_path, flags, 0o600), "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(temp_path, path)
            sync_directory(path.parent)
        finally:
            temp_path.unlink(missing_ok=True)

    async def _append_jsonl(self, path: Path, payload: Dict[str, Any]) -> None:
        async with self._queue_lock:
            await asyncio.to_thread(self._append_jsonl_sync, path, payload)

    def _read_jsonl(self, path: Path) -> list[Dict[str, Any]]:
        if not path.exists():
            return []
        rows: list[Dict[str, Any]] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                token = line.strip()
                if not token:
                    continue
                try:
                    payload = json.loads(token)
                except Exception:
                    continue
                if isinstance(payload, dict):
                    rows.append(payload)
        return rows

    def _queue_done_ids(self) -> set[str]:
        return {
            str(item.get("record_id", "") or "").strip()
            for item in self._read_jsonl(self._startup_queue_done_path())
            if str(item.get("record_id", "") or "").strip()
        }

    def _queue_dead_letter_ids(self) -> set[str]:
        return {
            str(item.get("record_id", "") or "").strip()
            for item in self._read_jsonl(self._startup_queue_dead_letter_path())
            if str(item.get("record_id", "") or "").strip()
        }

    def _startup_queue_pending_records(self) -> list[Dict[str, Any]]:
        terminal_ids = self._queue_done_ids() | self._queue_dead_letter_ids()
        records = []
        seen_ids: set[str] = set()
        for item in self._read_jsonl(self._startup_queue_path()):
            record_id = str(item.get("record_id", "") or "").strip()
            component_name = str(item.get("component_name", "") or "").strip()
            if not record_id or record_id in terminal_ids or record_id in seen_ids:
                continue
            if component_name not in _VALID_STARTUP_QUEUE_COMPONENTS:
                continue
            seen_ids.add(record_id)
            records.append(item)
        records.sort(key=lambda item: float(item.get("created_at", 0.0) or 0.0))
        return records

    def _compact_startup_queue_sync(
        self,
        succeeded_ids: set[str],
        dead_lettered_ids: set[str],
        retry_updates: Dict[str, Dict[str, Any]],
    ) -> int:
        queue_path = self._startup_queue_path()
        if not queue_path.exists():
            return 0
        terminal_ids = self._queue_done_ids() | self._queue_dead_letter_ids() | succeeded_ids | dead_lettered_ids
        compacted: list[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for item in self._read_jsonl(queue_path):
            record_id = str(item.get("record_id", "") or "").strip()
            component_name = str(item.get("component_name", "") or "").strip()
            if not record_id or record_id in terminal_ids or record_id in seen_ids:
                continue
            if component_name not in _VALID_STARTUP_QUEUE_COMPONENTS:
                continue
            seen_ids.add(record_id)
            compacted.append(retry_updates.get(record_id, item))
        self._rewrite_jsonl_sync(queue_path, compacted)
        return len(compacted)

    async def _ensure_startup_queue_cache(self) -> None:
        if self._startup_queue_cache_loaded:
            return
        async with self._queue_lock:
            if self._startup_queue_cache_loaded:
                return
            records = await asyncio.to_thread(self._startup_queue_pending_records)
            self._startup_queue_pending_cache = records
            self._startup_queue_pending_count = len(records)
            self._startup_queue_cache_loaded = True

    def _startup_status_payload(self) -> Dict[str, Any]:
        memory_enabled = self.is_enabled()
        effective_state = "stopping" if self._shutting_down else self._runtime_state
        runtime_status: Dict[str, Any] = {}
        if self._kernel is not None and effective_state == "ready":
            runtime_status = self._kernel._runtime_capability_status()
        return {
            "enabled": memory_enabled,
            "memory_enabled": memory_enabled,
            "runtime_ready": bool(runtime_status.get("runtime_ready", effective_state == "ready")),
            "retrieval_ready": bool(runtime_status.get("retrieval_ready", False)),
            "degraded": bool(runtime_status.get("degraded", False)),
            "retrieval_mode": str(runtime_status.get("retrieval_mode", "unavailable")),
            "available_channels": list(runtime_status.get("available_channels", [])),
            "unavailable_channels": list(runtime_status.get("unavailable_channels", [])),
            "vector_health": dict(runtime_status.get("vector_health", {})),
            "startup_state": effective_state,
            "initializing": effective_state in {"starting", "migrating"},
            "initialization_failed": effective_state == "failed",
            "error_stage": self._startup_error_stage,
            "error": self._startup_error,
            "startup_started_at": self._startup_started_at,
            "startup_finished_at": self._startup_finished_at,
            "startup_queue_pending": self._startup_queue_pending_count,
            "data_dir": str(self._runtime_data_dir()),
        }

    async def _enqueue_startup_write(self, component_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        queued_payload = dict(payload)
        image_bytes = queued_payload.pop("image_bytes", None)
        if image_bytes is not None:
            if not isinstance(image_bytes, (bytes, bytearray, memoryview)):
                raise TypeError("启动队列中的 image_bytes 必须是字节数据")
            queued_payload["image_base64"] = base64.b64encode(bytes(image_bytes)).decode("ascii")
        record = {
            "record_id": uuid.uuid4().hex,
            "component_name": component_name,
            "payload": queued_payload,
            "created_at": time.time(),
            "attempts": 0,
        }
        async with self._queue_lock:
            # 等锁期间可能已经完成初始化，此时直接执行，不能写入已读取过的启动队列。
            if self._runtime_state in {"starting", "migrating"} and not self._shutting_down:
                await asyncio.to_thread(self._append_jsonl_sync, self._startup_queue_path(), record)
                if self._startup_queue_pending_cache is not None:
                    self._startup_queue_pending_cache.append(record)
                self._startup_queue_pending_count += 1
            else:
                record = None
        if record is None:
            return await self._invoke(component_name, payload)
        return {
            "success": True,
            "queued": True,
            "initializing": True,
            "reason": "a_memorix_initializing_queued",
            "record_id": record["record_id"],
            "stored_ids": [],
            "skipped_ids": [],
            "detail": "A_Memorix 正在初始化，写入已进入启动队列",
        }

    async def _unavailable_response(self, component_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        status = self._startup_status_payload()
        stopping = self.is_stopping()
        initializing = (not stopping) and bool(status.get("initializing"))
        failed = (not stopping) and bool(status.get("initialization_failed"))
        image_write = component_name == "image_memory" and str(payload.get("action") or "").strip().lower() in {
            "ingest",
            "describe",
        }
        identity_write = (
            component_name == "memory_profile_admin"
            and str(payload.get("action") or "").strip().lower() == "observe_identity"
        )
        if initializing and (component_name in {"ingest_summary", "ingest_text"} or image_write or identity_write):
            return await self._enqueue_startup_write(component_name, payload)

        if stopping:
            reason = "a_memorix_stopping"
            message = "A_Memorix 正在关闭或重载"
        elif initializing:
            reason = "a_memorix_initializing"
            message = "A_Memorix 正在初始化"
        else:
            reason = "a_memorix_initialization_failed"
            message = f"A_Memorix 初始化失败: {self._startup_error}"
        base = {
            "success": component_name == "memory_runtime_admin"
            or (not failed and component_name in {
                "search_memory", "retrieve_recent_chat_context", "get_person_profile", "memory_stats",
            }),
            "reason": reason,
            "message": message,
            **status,
        }
        if component_name in {"search_memory", "retrieve_recent_chat_context"}:
            return {**base, "summary": "", "hits": [], "filtered": False,
                    "purpose": str(payload.get("purpose", "memory")), "retrieval_status": "unavailable"}
        if component_name == "get_person_profile":
            return {**base, "summary": "", "traits": [], "evidence": []}
        if component_name == "memory_stats":
            return {**base, "paragraph_count": 0, "relation_count": 0, "episode_count": 0}
        if component_name == "image_memory":
            return {**base, "success": False, "hits": [], "error": message}
        if component_name == "memory_runtime_admin":
            return base
        if component_name in {"ingest_summary", "ingest_text"} or image_write:
            return {
                **base,
                "success": False,
                "queued": False,
                "stored_ids": [],
                "skipped_ids": [reason],
                "detail": message,
            }
        if component_name == "enqueue_feedback_task":
            return {**base, "queued": False}
        return {**base, "success": False, "error": message}

    async def _dispatch_ingest_write(
        self, kernel: SDKMemoryKernel, component_name: str, payload: Dict[str, Any]
    ) -> Any:
        if component_name == "memory_profile_admin":
            command = parse_admin_command(component_name, payload)
            if command.action != "observe_identity":
                raise ValueError(f"不支持的启动队列身份写入操作: {command.action}")
            return await dispatch_admin_command(kernel, command)
        if component_name == "ingest_summary":
            return await kernel.ingest_summary(
                external_id=str(payload.get("external_id", "") or ""),
                chat_id=str(payload.get("chat_id", "") or ""),
                text=str(payload.get("text", "") or ""),
                participants=list(payload.get("participants") or []),
                time_start=payload.get("time_start"),
                time_end=payload.get("time_end"),
                tags=list(payload.get("tags") or []),
                metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
                respect_filter=bool(payload.get("respect_filter", True)),
                user_id=str(payload.get("user_id", "") or "").strip(),
                group_id=str(payload.get("group_id", "") or "").strip(),
            )
        if component_name == "ingest_text":
            return await kernel.ingest_text(
                external_id=str(payload.get("external_id", "") or ""),
                source_type=str(payload.get("source_type", "") or ""),
                text=str(payload.get("text", "") or ""),
                chat_id=str(payload.get("chat_id", "") or ""),
                person_ids=list(payload.get("person_ids") or []),
                participants=list(payload.get("participants") or []),
                timestamp=payload.get("timestamp"),
                time_start=payload.get("time_start"),
                time_end=payload.get("time_end"),
                tags=list(payload.get("tags") or []),
                metadata=payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {},
                entities=list(payload.get("entities") or []),
                relations=list(payload.get("relations") or []),
                respect_filter=bool(payload.get("respect_filter", True)),
                user_id=str(payload.get("user_id", "") or "").strip(),
                group_id=str(payload.get("group_id", "") or "").strip(),
            )
        if component_name == "image_memory":
            action = str(payload.get("action") or "").strip().lower()
            if action not in {"ingest", "describe"}:
                raise ValueError(f"不支持的启动队列图片写入操作: {action}")
            image_payload = dict(payload)
            image_payload.pop("action", None)
            return await kernel.image_memory(action=action, **image_payload)
        raise ValueError(f"不支持的启动队列写入类型: {component_name}")

    async def _replay_startup_write_queue(self, kernel: SDKMemoryKernel) -> None:
        async with self._queue_lock:
            if self._startup_queue_cache_loaded and self._startup_queue_pending_cache is not None:
                records = sorted(
                    self._startup_queue_pending_cache,
                    key=lambda item: float(item.get("created_at", 0.0) or 0.0),
                )
                self._startup_queue_pending_cache = None
            else:
                records = await asyncio.to_thread(self._startup_queue_pending_records)
                self._startup_queue_pending_count = len(records)
                self._startup_queue_cache_loaded = True

            if not records:
                self._startup_queue_pending_count = await asyncio.to_thread(
                    self._compact_startup_queue_sync,
                    set(),
                    set(),
                    {},
                )
                return

        logger.info(f"A_Memorix 开始回放启动写入队列: pending={len(records)}")
        failure_counts: Dict[str, int] = {}
        succeeded_ids: set[str] = set()
        dead_lettered_ids: set[str] = set()
        retry_updates: Dict[str, Dict[str, Any]] = {}
        dead_letter_count = 0

        for record in records:
            record_id = str(record.get("record_id", "") or "").strip()
            component_name = str(record.get("component_name", "") or "").strip()
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            try:
                result = await self._dispatch_ingest_write(kernel, component_name, payload)
                if isinstance(result, dict) and result.get("success") is False:
                    raise RuntimeError(str(result.get("detail") or result.get("error") or result))
                await self._append_jsonl(
                    self._startup_queue_done_path(),
                    {
                        "record_id": record_id,
                        "component_name": component_name,
                        "finished_at": time.time(),
                        "result": result if isinstance(result, dict) else {},
                    },
                )
                succeeded_ids.add(record_id)
                self._startup_queue_pending_count = max(0, self._startup_queue_pending_count - 1)
            except Exception as exc:
                attempts = int(record.get("attempts", 0) or 0) + 1
                is_permanent = isinstance(exc, _PERMANENT_STARTUP_QUEUE_ERRORS) and not isinstance(
                    exc, json.JSONDecodeError
                )
                dead_lettered = is_permanent or attempts >= _STARTUP_QUEUE_MAX_ATTEMPTS
                error = str(exc)
                now = time.time()
                await self._append_jsonl(
                    self._startup_queue_failed_path(),
                    {
                        "record_id": record_id,
                        "component_name": component_name,
                        "failed_at": now,
                        "error": error,
                        "attempts": attempts,
                        "permanent": is_permanent,
                        "dead_lettered": dead_lettered,
                    },
                )
                if dead_lettered:
                    await self._append_jsonl(
                        self._startup_queue_dead_letter_path(),
                        {
                            **record,
                            "attempts": attempts,
                            "dead_lettered_at": now,
                            "permanent": is_permanent,
                            "error": error,
                        },
                    )
                    dead_lettered_ids.add(record_id)
                    dead_letter_count += 1
                    self._startup_queue_pending_count = max(0, self._startup_queue_pending_count - 1)
                else:
                    retry_updates[record_id] = {
                        **record,
                        "attempts": attempts,
                        "last_error": error,
                        "last_failed_at": now,
                    }
                failure_counts[error] = failure_counts.get(error, 0) + 1

        async with self._queue_lock:
            self._startup_queue_pending_count = await asyncio.to_thread(
                self._compact_startup_queue_sync,
                succeeded_ids,
                dead_lettered_ids,
                retry_updates,
            )

        if failure_counts:
            failed_count = sum(failure_counts.values())
            # 控制汇总长度，完整的逐条错误保留在失败记录文件中。
            reasons = sorted(failure_counts.items(), key=lambda item: item[1], reverse=True)
            summary = "；".join(f"{' '.join(error.split())[:120]}（{count} 条）" for error, count in reasons[:3])
            if len(reasons) > 3:
                summary += f"；另有 {len(reasons) - 3} 种原因"
            dead_letter_note = (
                f"，移入死信={dead_letter_count}（{self._startup_queue_dead_letter_path()}）"
                if dead_letter_count
                else ""
            )
            logger.warning(
                f"A_Memorix 启动队列回放完成: 成功={len(records) - failed_count}, 失败={failed_count}"
                f"{dead_letter_note}；原因: {summary}；详细记录: {self._startup_queue_failed_path()}"
            )

    @staticmethod
    def _config_model_to_runtime_dict(config_model: AMemorixConfig) -> Dict[str, Any]:
        payload = config_model.model_dump(mode="json")
        web_config = payload.get("web")
        if isinstance(web_config, dict) and "import_config" in web_config:
            web_config["import"] = web_config.pop("import_config")
        payload = _to_builtin_data(payload) if isinstance(payload, dict) else {}
        return _strip_internal_config_fields(payload) if isinstance(payload, dict) else {}

    @staticmethod
    def _runtime_dict_to_bot_config_dict(config: Dict[str, Any]) -> Dict[str, Any]:
        payload = _to_builtin_data(config)
        if not isinstance(payload, dict):
            return {}
        payload = _strip_internal_config_fields(payload)
        web_config = payload.get("web")
        if isinstance(web_config, dict) and "import_config" in web_config and "import" not in web_config:
            web_config["import"] = web_config.pop("import_config")
        return payload

    @staticmethod
    def _validate_bot_config_dict(config: Dict[str, Any]) -> None:
        payload = _to_builtin_data(config)
        if not isinstance(payload, dict):
            raise TypeError("A_Memorix 配置必须是对象")
        web_config = payload.get("web")
        if isinstance(web_config, dict) and "import" in web_config and "import_config" not in web_config:
            web_config["import_config"] = web_config.pop("import")
        AMemorixConfig.model_validate(payload)

    @staticmethod
    def _replace_config_file(path: Path, content: bytes) -> None:
        temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        target_mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            with os.fdopen(os.open(temp_path, flags, 0o600), "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, target_mode)
            os.replace(temp_path, path)
        finally:
            if temp_path.exists():
                temp_path.unlink()

    async def _write_config_to_bot_config(
        self,
        config: Dict[str, Any],
        *,
        replace: bool = False,
    ) -> Tuple[Path, Optional[Path]]:
        async with self._config_update_lock:
            return await self._write_config_to_bot_config_locked(config, replace=replace)

    def _prepare_and_write_bot_config_sync(
        self,
        path: Path,
        config: Dict[str, Any],
        replace: bool,
    ) -> Tuple[Optional[bytes], Dict[str, Any], bytes, Optional[Path]]:
        path.parent.mkdir(parents=True, exist_ok=True)
        original_content = path.read_bytes() if path.exists() else None
        if original_content is not None:
            doc = tomlkit.loads(original_content.decode("utf-8"))
        else:
            doc = tomlkit.document()

        bot_config_payload = self._runtime_dict_to_bot_config_dict(config)
        current = doc.get("a_memorix")
        if replace:
            doc["a_memorix"] = bot_config_payload
        elif isinstance(current, dict):
            _update_toml_doc(current, bot_config_payload)
        else:
            doc["a_memorix"] = bot_config_payload

        candidate = _to_builtin_data(doc.get("a_memorix", {}))
        if not isinstance(candidate, dict):
            raise TypeError("A_Memorix 配置必须是对象")
        self._validate_bot_config_dict(candidate)

        candidate_content = tomlkit.dumps(doc).encode("utf-8")
        backup_path = _backup_config_file(path)
        self._replace_config_file(path, candidate_content)
        return original_content, bot_config_payload, candidate_content, backup_path

    def _restore_config_file_if_unmodified_sync(
        self,
        path: Path,
        original_content: Optional[bytes],
        candidate_content: bytes,
    ) -> bool:
        current_content = self._read_file_content(path)
        restored_original = current_content == candidate_content
        if restored_original:
            if original_content is None:
                path.unlink(missing_ok=True)
            else:
                self._replace_config_file(path, original_content)
        return restored_original

    async def _write_config_to_bot_config_locked(
        self,
        config: Dict[str, Any],
        *,
        replace: bool = False,
    ) -> Tuple[Path, Optional[Path]]:
        path = self.get_config_path()
        original_content, bot_config_payload, candidate_content, backup_path = await asyncio.to_thread(
            self._prepare_and_write_bot_config_sync,
            path,
            config,
            replace,
        )

        config_manager = _get_config_manager()
        try:
            persisted_content = await self._reload_stable_config(path, config_manager)
        except Exception as exc:
            restored_original = await self._recover_after_failed_reload(
                path,
                original_content,
                candidate_content,
                config_manager,
            )
            if restored_original:
                raise RuntimeError("A_Memorix 配置重载失败，已恢复写入前的配置") from exc
            raise RuntimeError("A_Memorix 配置重载失败，检测到其他写入，已保留并重新加载当前配置") from exc

        persisted = await asyncio.to_thread(self._read_a_memorix_config, persisted_content)
        persisted_matches = persisted == bot_config_payload if replace else (
            isinstance(persisted, dict) and self._contains_config_patch(persisted, bot_config_payload)
        )
        if not persisted_matches:
            raise RuntimeError("A_Memorix 配置在保存期间被其他写入覆盖，已保留并重新加载当前配置")
        return path, backup_path

    @staticmethod
    def _read_file_content(path: Path) -> Optional[bytes]:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    @staticmethod
    def _read_a_memorix_config(content: Optional[bytes]) -> Optional[Dict[str, Any]]:
        if content is None:
            return None
        try:
            payload = _to_builtin_data(tomlkit.loads(content.decode("utf-8")).get("a_memorix", {}))
        except (UnicodeDecodeError, tomlkit.exceptions.ParseError):
            return None
        return payload if isinstance(payload, dict) else None

    async def _reload_config_manager(self, config_manager: Any) -> bool:
        suppression_token = uuid.uuid4().hex
        self._suppressed_reload_tokens.add(suppression_token)
        try:
            return bool(
                await config_manager.reload_config(
                    changed_scopes=("bot",),
                    suppression_token=suppression_token,
                )
            )
        finally:
            self._suppressed_reload_tokens.discard(suppression_token)

    async def _reload_stable_config(self, path: Path, config_manager: Any) -> Optional[bytes]:
        for _ in range(3):
            content_before_reload = await asyncio.to_thread(self._read_file_content, path)
            if not await self._reload_config_manager(config_manager):
                raise RuntimeError("配置管理器未能加载配置")
            content_after_reload = await asyncio.to_thread(self._read_file_content, path)
            if content_after_reload != content_before_reload:
                continue
            await self.reload()
            content_after_runtime_reload = await asyncio.to_thread(self._read_file_content, path)
            if content_after_runtime_reload == content_after_reload:
                return content_after_runtime_reload
        raise RuntimeError("配置在重载期间持续发生变化")

    @staticmethod
    def _contains_config_patch(actual: Dict[str, Any], expected: Dict[str, Any]) -> bool:
        for key, expected_value in expected.items():
            if key not in actual:
                return False
            actual_value = actual[key]
            if isinstance(expected_value, dict):
                if not isinstance(actual_value, dict) or not AMemorixHostService._contains_config_patch(
                    actual_value,
                    expected_value,
                ):
                    return False
            elif actual_value != expected_value:
                return False
        return True

    async def _recover_after_failed_reload(
        self,
        path: Path,
        original_content: Optional[bytes],
        candidate_content: bytes,
        config_manager: Any,
    ) -> bool:
        restored_original = await asyncio.to_thread(
            self._restore_config_file_if_unmodified_sync,
            path,
            original_content,
            candidate_content,
        )
        try:
            await self._reload_stable_config(path, config_manager)
        except Exception as exc:
            if restored_original:
                raise RuntimeError("已恢复原配置，但配置管理器或 A_Memorix 运行时仍无法重载") from exc
            raise RuntimeError("检测到其他配置写入，已保留当前文件，但无法完成运行时重载") from exc
        return restored_original

    def register_config_reload_callback(self) -> None:
        if self._reload_callback_registered:
            return
        # 运行时仅在启动时固化 a_memorix 配置节，其余配置节变更无需重启
        _get_config_manager().register_reload_callback(self.on_config_reload, sections=("a_memorix",))
        self._reload_callback_registered = True

    async def on_config_reload(
        self,
        changed_scopes: Sequence[str] | None = None,
        *,
        suppression_token: Optional[str] = None,
    ) -> None:
        normalized = {str(scope or "").strip().lower() for scope in (changed_scopes or [])}
        if normalized and "bot" not in normalized:
            return
        if suppression_token is not None and suppression_token in self._suppressed_reload_tokens:
            return
        await self.reload()

    @staticmethod
    def _disabled_response(component_name: str) -> Dict[str, Any]:
        reason = "a_memorix_disabled"
        message = "A_Memorix 未启用，请在长期记忆配置中开启后再使用。"

        if component_name in {"search_memory", "retrieve_recent_chat_context"}:
            return {
                "success": True,
                "disabled": True,
                "reason": reason,
                "retrieval_status": "unavailable",
                "summary": "",
                "hits": [],
                "filtered": False,
            }

        if component_name in {"ingest_summary", "ingest_text"}:
            return {
                "success": True,
                "disabled": True,
                "reason": reason,
                "stored_ids": [],
                "skipped_ids": [reason],
                "detail": reason,
            }

        if component_name == "get_person_profile":
            return {
                "success": True,
                "disabled": True,
                "reason": reason,
                "summary": "",
                "traits": [],
                "evidence": [],
            }

        if component_name == "memory_stats":
            return {
                "success": True,
                "enabled": False,
                "memory_enabled": False,
                "disabled": True,
                "reason": reason,
                "message": message,
                "paragraph_count": 0,
                "relation_count": 0,
                "episode_count": 0,
            }

        if component_name == "memory_runtime_admin":
            return {
                "success": True,
                "enabled": False,
                "memory_enabled": False,
                "disabled": True,
                "reason": reason,
                "message": message,
                "runtime_ready": False,
                "retrieval_ready": False,
                "degraded": False,
                "retrieval_mode": "disabled",
                "available_channels": [],
                "unavailable_channels": [],
                "vector_health": {"state": "disabled"},
                "embedding_degraded": False,
                "embedding_dimension": 0,
                "auto_save": False,
                "data_dir": "",
            }

        if component_name == "enqueue_feedback_task":
            return {
                "success": True,
                "queued": False,
                "disabled": True,
                "reason": reason,
            }

        return {
            "success": False,
            "enabled": False,
            "disabled": True,
            "reason": reason,
            "error": message,
        }

    async def _shutdown_locked(self) -> None:
        task = self._startup_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._startup_task = None
        self._startup_queue_pending_cache = None
        self._startup_queue_cache_loaded = False

        if self._kernel is not None:
            self._runtime_state = "stopping"
        if self._recent_chat_tasks:
            await asyncio.gather(*self._recent_chat_tasks, return_exceptions=True)
        self._recent_chat_search = None

        if self._kernel is None:
            self._runtime_state = "stopped"
            self._startup_finished_at = time.time()
            set_runtime_kernel(None)
            return
        shutdown = getattr(self._kernel, "shutdown", None)
        if callable(shutdown):
            await shutdown()
        else:
            self._kernel.close()
        self._kernel = None
        self._runtime_state = "stopped"
        self._startup_finished_at = time.time()
        set_runtime_kernel(None)


a_memorix_host_service = AMemorixHostService()
