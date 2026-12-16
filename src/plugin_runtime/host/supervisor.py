from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set, Tuple

from pydantic import ValidationError
import asyncio
import contextlib
import json
import os
import time

from src.common.paths import get_instance_root
from src.common.python_process import python_environment, python_executable
from src.common.logger import get_logger
from src.common.shutdown import is_shutdown_requested
from src.config.config import global_config
from src.platform_io import (
    AdapterIdentity,
    DriverKind,
    InboundMessageEnvelope,
    RouteBinding,
    RouteKey,
    get_adapter_policy_manager,
    get_platform_io_manager,
)
from src.platform_io.drivers import PluginPlatformDriver
from src.platform_io.manager import InboundBusyError
from src.platform_io.route_key_factory import RouteKeyFactory
from src.plugin_runtime import (
    ENV_BLOCKED_PLUGIN_REASONS,
    ENV_EXTERNAL_PLUGIN_IDS,
    ENV_FORCE_PLUGIN_COMPATIBILITY,
    ENV_HOST_PID,
    ENV_HOST_VERSION,
    ENV_IPC_ADDRESS,
    ENV_LOCAL_PLUGIN_SDK_PATH,
    ENV_PLUGIN_DIRS,
    ENV_PLUGIN_TYPE_FILTER,
    ENV_RUNNER_GROUP,
    ENV_SESSION_TOKEN,
    ENV_TRUSTED_PLUGIN_DIRS,
    detect_host_application_version,
)
from src.plugin_runtime.compat_policy import (
    build_force_plugin_compatibility_env,
    is_force_plugin_compatibility_enabled,
)
from src.plugin_runtime.desktop_pet_buttons import DesktopPetButtonSnapshot
from src.plugin_runtime.local_sdk import build_pythonpath_with_local_sdk
from src.plugin_runtime.protocol.envelope import (
    BootstrapPluginPayload,
    ComponentDeclaration,
    ConfigReloadScope,
    ConfigUpdatedPayload,
    Envelope,
    HealthPayload,
    InspectPluginConfigPayload,
    InspectPluginConfigResultPayload,
    LLMProviderInvokePayload,
    MessageGatewayStateUpdatePayload,
    MessageGatewayStateUpdateResultPayload,
    ReceiveExternalMessageResultPayload,
    RegisterPluginPayload,
    ReloadPluginsPayload,
    ReloadPluginsResultPayload,
    RouteMessagePayload,
    RunnerReadyPayload,
    RunnerStartupProgressPayload,
    ShutdownPayload,
    UnloadPluginsPayload,
    UnloadPluginsResultPayload,
    UnregisterPluginPayload,
    ValidatePluginConfigPayload,
    ValidatePluginConfigResultPayload,
)
from src.plugin_runtime.protocol.codec import MsgPackCodec
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugin_runtime.transport.factory import create_transport_server
from src.plugin_runtime.webui_schema import WebUIExtension, replace_webui_documents
from src.services.bot_account_service import (
    BOT_ACCOUNT_SOURCE_READY,
    AdapterAccountIdentity,
    record_adapter_account,
)

from .authorization import AuthorizationManager
from .api_registry import APIRegistry
from .builtin_tool_blocks import (
    BuiltinToolBlockScope,
    BuiltinToolBlocks,
    RemoveBuiltinToolBlockRequest,
    SetBuiltinToolBlockRequest,
)
from .capability_service import CapabilityService
from .circuit_breaker import get_plugin_circuit_breaker
from .component_registry import ComponentRegistry
from .event_dispatcher import EventDispatcher
from .hook_spec_registry import HookSpecRegistry
from .logger_bridge import RunnerLogBridge
from .message_utils import PluginMessageUtils
from .rpc_server import RPCServer
from .status_badges import RuntimeStatusBadges

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage
    from src.core.tooling import ToolAvailabilityContext
    from .message_utils import MessageDict

_PROJECT_ROOT = get_instance_root()
_RUNNER_DEBUG_FILE_PATH = _PROJECT_ROOT / "logs" / "plugin_runtime_debug" / "runner_rpc_debug.jsonl"
_RUNNER_RPC_DEBUG_ENV = "MAIBOT_RUNNER_RPC_DEBUG"
_RUNNER_RPC_DEBUG_MAX_BYTES = 10 * 1024 * 1024
_RUNTIME_GROUP_LOGGER_NAMES: Dict[str, str] = {
    "builtin": "plugin_runtime.group.core",
    "third_party": "plugin_runtime.group.extension",
}


def _runner_rpc_debug_enabled() -> bool:
    return os.getenv(_RUNNER_RPC_DEBUG_ENV, "").strip() == "1"


def _rotate_debug_file(path: Path) -> None:
    if not path.exists() or path.stat().st_size < _RUNNER_RPC_DEBUG_MAX_BYTES:
        return
    rotated = path.with_name(path.name + ".1")
    if rotated.exists():
        rotated.unlink()
    path.replace(rotated)


@dataclass(slots=True)
class _MessageGatewayRuntimeState:
    """保存消息网关当前的运行时连接状态。"""

    ready: bool = False
    platform: Optional[str] = None
    account_id: Optional[str] = None
    scope: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


class PluginRunnerSupervisor:
    """插件 Runner 监督器。

    负责 Host 侧与单个 Runner 子进程之间的生命周期、内部 RPC、
    健康检查和插件级重载协调。
    """

    def __init__(
        self,
        plugin_dirs: Optional[List[Path]] = None,
        group_name: str = "third_party",
        hook_spec_registry: Optional[HookSpecRegistry] = None,
        socket_path: Optional[str] = None,
        plugin_type_filter: str = "",
        trusted_plugin_dirs: Optional[List[Path]] = None,
        health_check_interval_sec: Optional[float] = None,
        max_restart_attempts: Optional[int] = None,
        runner_spawn_timeout_sec: Optional[float] = None,
        status_changed_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        """初始化 Supervisor。

        Args:
            plugin_dirs: 由当前 Runner 负责加载的插件目录列表。
            group_name: 当前 Supervisor 所属运行时分组名称。
            hook_spec_registry: 可选的共享 Hook 规格注册中心。
            socket_path: 自定义 IPC 地址；留空时由传输层自动生成。
            plugin_type_filter: Runner 侧插件类型过滤模式。
            trusted_plugin_dirs: 在过滤模式下始终由当前 Runner 加载的插件根目录。
            health_check_interval_sec: 健康检查间隔，单位秒。
            max_restart_attempts: 自动重启 Runner 的最大次数。
            runner_spawn_timeout_sec: 等待 Runner 建连并就绪的超时时间，单位秒。
            status_changed_callback: 注册、卸载及进程状态变化时通知管理器。
        """
        self._status_changed_callback = status_changed_callback
        runtime_config = global_config.plugin_runtime
        self._group_name: str = str(group_name or "third_party").strip() or "third_party"
        self._logger_name = _RUNTIME_GROUP_LOGGER_NAMES.get(
            self._group_name,
            f"plugin_runtime.group.{self._group_name}",
        )
        self._logger = get_logger(self._logger_name)
        self._plugin_dirs: List[Path] = plugin_dirs or []
        self._plugin_type_filter: str = str(plugin_type_filter or "").strip()
        self._trusted_plugin_dirs: List[Path] = trusted_plugin_dirs or []
        self._host_version: str = detect_host_application_version(_PROJECT_ROOT)
        self._health_interval: float = (
            runtime_config.health_check_interval_sec if health_check_interval_sec is None else health_check_interval_sec
        )
        self._runner_spawn_timeout: float = (
            runtime_config.runner_spawn_timeout_sec if runner_spawn_timeout_sec is None else runner_spawn_timeout_sec
        )
        self._max_restart_attempts: int = (
            runtime_config.max_restart_attempts if max_restart_attempts is None else max_restart_attempts
        )

        self._transport = create_transport_server(socket_path=socket_path)
        self._authorization = AuthorizationManager()
        self._capability_service = CapabilityService(self._authorization)
        self._api_registry = APIRegistry()
        self._component_registry = ComponentRegistry(hook_spec_registry=hook_spec_registry)
        self._event_dispatcher = EventDispatcher(self._component_registry)
        self._log_bridge = RunnerLogBridge(runtime_logger_name=self._logger_name)

        codec = MsgPackCodec()
        self._rpc_server = RPCServer(
            transport=self._transport,
            codec=codec,
            host_version=self._host_version,
            logger_name=self._logger_name,
            connection_lost_callback=self._handle_usage_connection_lost,
        )

        self._runner_process: Optional[asyncio.subprocess.Process] = None
        self._registered_plugins: Dict[str, RegisterPluginPayload] = {}
        self._builtin_tool_blocks = BuiltinToolBlocks()
        # 注册早于 on_load 完成；只在 Runner 确认加载成功后才开始累计使用时长。
        self._usage_loaded_plugin_ids: Set[str] = set()
        self._message_gateway_states: Dict[str, Dict[str, _MessageGatewayRuntimeState]] = {}
        self._gateway_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
        self.runtime_status_badges = RuntimeStatusBadges(self._notify_status_changed)
        self._external_available_plugins: Dict[str, str] = {}
        self._blocked_plugin_reasons: Dict[str, str] = {}
        self._runner_ready_events: asyncio.Event = asyncio.Event()
        self._runner_load_result: RunnerReadyPayload = RunnerReadyPayload()
        self._startup_pending_plugins: Set[str] = set()
        self._startup_started_at: Optional[float] = None
        self._startup_failure_reason: str = ""
        # 恢复目标属于整个重试周期，不随单轮 Runner 注册状态清理而丢失。
        self._plugin_recovery_targets: Set[str] = set()
        self._plugin_recovery_attempts: Dict[str, int] = {}
        self._health_task: Optional[asyncio.Task[None]] = None
        self._stderr_drain_task: Optional[asyncio.Task[None]] = None
        self._restart_count: int = 0
        self._running: bool = False
        self._stop_pending = False

        self._register_internal_methods()

    @property
    def authorization_manager(self) -> AuthorizationManager:
        """返回授权管理器。"""
        return self._authorization

    @property
    def group_name(self) -> str:
        """返回当前 Supervisor 的运行时分组名称。"""

        return self._group_name

    @property
    def is_runner_spawned(self) -> bool:
        """返回当前 Supervisor 的 Runner 子进程是否已经拉起。"""

        return self._runner_process is not None

    @property
    def capability_service(self) -> CapabilityService:
        """返回能力服务。"""
        return self._capability_service

    @property
    def api_registry(self) -> APIRegistry:
        """返回 API 专用注册表。"""
        return self._api_registry

    @property
    def component_registry(self) -> ComponentRegistry:
        """返回组件注册表。"""
        return self._component_registry

    @property
    def event_dispatcher(self) -> EventDispatcher:
        """返回事件分发器。"""
        return self._event_dispatcher

    @property
    def rpc_server(self) -> RPCServer:
        """返回底层 RPC 服务端。"""
        return self._rpc_server

    def _ensure_accepting_runner_rpc(self) -> None:
        """确保当前 Supervisor 仍可接受新的 Runner RPC。"""

        if not self._running or is_shutdown_requested():
            raise RPCError(ErrorCode.E_SHUTTING_DOWN, "插件运行时正在关停，已拒绝新的 Runner RPC")

    @staticmethod
    def _debug_file_path() -> Path:
        """返回插件运行时独立诊断文件路径。"""

        return _RUNNER_DEBUG_FILE_PATH.resolve()

    def _write_debug_event_sync(self, event: str, payload: Dict[str, Any]) -> None:
        """将 Host 侧插件运行时诊断事件写入独立 JSONL 文件（仅在 MAIBOT_RUNNER_RPC_DEBUG=1 时开启并按 10MB 轮转）。"""
        if not _runner_rpc_debug_enabled():
            return
        record = {
            "event": event,
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "timestamp_epoch": time.time(),
            "pid": os.getpid(),
            "supervisor_group": self._group_name,
            **payload,
        }
        try:
            debug_file = self._debug_file_path()
            debug_file.parent.mkdir(parents=True, exist_ok=True)
            _rotate_debug_file(debug_file)
            with open(debug_file, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception as exc:
            self._logger.warning(f"写入插件运行时 Host 诊断文件失败: {exc}")

    async def _write_debug_event(self, event: str, payload: Dict[str, Any]) -> None:
        """异步写入 Host 侧插件运行时诊断事件。"""
        if not _runner_rpc_debug_enabled():
            return
        await asyncio.to_thread(self._write_debug_event_sync, event, payload)

    def set_external_available_plugins(self, plugin_versions: Dict[str, str]) -> None:
        """设置当前 Runner 启动/重载时可视为已满足的外部依赖版本映射。

        Args:
            plugin_versions: 外部插件版本映射，键为插件 ID，值为插件版本。
        """
        self._external_available_plugins = {
            str(plugin_id or "").strip(): str(plugin_version or "").strip()
            for plugin_id, plugin_version in plugin_versions.items()
            if str(plugin_id or "").strip() and str(plugin_version or "").strip()
        }

    def get_loaded_plugin_ids(self) -> List[str]:
        """返回当前 Supervisor 已注册的插件 ID 列表。"""

        return sorted(self._registered_plugins.keys())

    def _has_live_runner(self) -> bool:
        process = self._runner_process
        return self._running and process is not None and process.returncode is None and self._rpc_server.is_connected

    @property
    def is_ready(self) -> bool:
        """本轮插件加载已完成，且 Runner 进程和 RPC 连接仍可用。"""
        return self._has_live_runner() and self._runner_ready_events.is_set()

    def get_usage_active_plugin_ids(self) -> Set[str]:
        """返回当前真正完成加载且 Runner 仍存活、连接正常的插件。"""
        if not self._has_live_runner():
            return set()
        return {
            plugin_id for plugin_id in self._usage_loaded_plugin_ids
            if (registration := self._registered_plugins.get(plugin_id)) is not None and not registration.config_error
        }

    def _handle_usage_connection_lost(self) -> None:
        """断连时立即停止累计，避免把等待健康检查和重启的间隔算作使用时长。"""
        self._usage_loaded_plugin_ids.clear()
        self._builtin_tool_blocks.clear()
        self.runtime_status_badges.clear()
        self._notify_status_changed()

    def get_blocked_builtin_tools(self, context: Optional["ToolAvailabilityContext"]) -> Set[str]:
        """查询已完成加载的插件在当前会话禁用的内置工具。"""
        if not self._builtin_tool_blocks:
            return set()
        return self._builtin_tool_blocks.active_tools(self.get_usage_active_plugin_ids(), context)

    async def manage_builtin_tool_blocks(self, plugin_id: str, capability: str, args: Dict[str, Any]) -> None:
        """通过能力服务更新调用插件自己的规则。"""
        del capability
        registration = self._registered_plugins.get(plugin_id)
        if registration is None or registration.config_error:
            raise RPCError(ErrorCode.E_PLUGIN_NOT_FOUND, f"插件 {plugin_id} 尚未注册业务组件")

        action = args.get("action")
        if action == "remove":
            try:
                request = RemoveBuiltinToolBlockRequest.model_validate(args)
            except ValidationError as exc:
                raise RPCError(ErrorCode.E_BAD_PAYLOAD, str(exc)) from exc
            self._builtin_tool_blocks.remove(plugin_id, request.rule_id)
            return
        if action != "set":
            raise RPCError(ErrorCode.E_BAD_PAYLOAD, "内置工具规则操作必须为 set 或 remove")

        rule = SetBuiltinToolBlockRequest.parse(args)
        if isinstance(rule.scope, BuiltinToolBlockScope) and rule.scope.session_id is not None:
            from src.chat.message_receive.chat_manager import chat_manager

            session_id = rule.scope.session_id
            token = self._authorization.get_token(plugin_id)
            session = await asyncio.to_thread(chat_manager.get_existing_session_by_session_id, session_id)
            if session is None:
                raise RPCError(ErrorCode.E_BAD_PAYLOAD, f"未找到会话：{session_id}")
            if (
                self._registered_plugins.get(plugin_id) is not registration
                or self._authorization.get_token(plugin_id) is not token
                or not self._rpc_server.is_connected
            ):
                raise RPCError(ErrorCode.E_PLUGIN_NOT_FOUND, f"插件 {plugin_id} 已卸载或断开连接")
        self._builtin_tool_blocks.set(plugin_id, rule)

    def get_plugin_config_error(self, plugin_id: str) -> str:
        """返回已加载插件的配置错误；非空时业务组件未注册。"""
        registration = self._registered_plugins.get(plugin_id)
        return registration.config_error if registration is not None else ""

    def get_loaded_plugin_ids_by_type(self, plugin_type: str) -> List[str]:
        """返回指定 Manifest 类型的已加载插件 ID。"""

        normalized_type = str(plugin_type).strip().lower()
        return sorted(
            plugin_id
            for plugin_id, registration in self._registered_plugins.items()
            if not registration.config_error
            and str(registration.plugin_type or "extension").strip().lower() == normalized_type
        )

    def get_loaded_plugin_versions(self) -> Dict[str, str]:
        """返回当前 Supervisor 已完成初始化的可用插件版本映射。

        Returns:
            Dict[str, str]: 可用插件版本映射，键为插件 ID，值为插件版本。
        """
        loaded_plugins = set(self._runner_load_result.loaded_plugins)
        return {
            plugin_id: registration.plugin_version
            for plugin_id, registration in self._registered_plugins.items()
            if plugin_id in loaded_plugins and not registration.config_error
        }

    def _notify_status_changed(self) -> None:
        if self._status_changed_callback is not None:
            self._status_changed_callback()

    def get_plugin_load_statuses(self) -> Dict[str, str]:
        """从 Runner 最近上报的结果派生状态，注册本身不代表加载成功。"""

        statuses: Dict[str, str] = {}
        for plugin_id in self._runner_load_result.loaded_plugins:
            statuses[plugin_id] = "success"
        for plugin_id in self._runner_load_result.failed_plugins:
            statuses[plugin_id] = "failed"
        for plugin_id in self._runner_load_result.inactive_plugins:
            statuses.setdefault(plugin_id, "inactive")
        for plugin_id in self._registered_plugins:
            statuses.setdefault(plugin_id, "loading")
        if self.is_loading:
            for plugin_id in self._startup_pending_plugins:
                statuses[plugin_id] = "loading"
            loading_status = self.startup_load_status
            statuses = {pid: loading_status if status == "loading" else status for pid, status in statuses.items()}
        for plugin_id, registration in self._registered_plugins.items():
            if registration.config_error:
                statuses[plugin_id] = "failed"
        return statuses

    def get_plugin_load_failure_reasons(self) -> Dict[str, str]:
        """返回 Runner 最近一次上报的插件加载失败原因。"""

        reasons = dict(self._runner_load_result.failed_plugin_reasons)
        for plugin_id, registration in self._registered_plugins.items():
            if registration.config_error:
                reasons[plugin_id] = registration.config_error
        for plugin_id, status in self.get_plugin_load_statuses().items():
            if status == "timed_out":
                reasons[plugin_id] = self.startup_load_reason
        return reasons

    @property
    def startup_load_status(self) -> str:
        """为尚未出现在注册表中的插件提供本组的启动状态。"""
        if self._startup_failure_reason:
            return "failed"
        if not self.is_loading:
            return "not_loaded"
        started_at = self._startup_started_at
        if started_at is not None and time.monotonic() - started_at >= self._runner_spawn_timeout:
            return "timed_out"
        return "loading"

    @property
    def startup_load_reason(self) -> str:
        """返回本组启动失败或持续等待的具体原因。"""
        if self._startup_failure_reason:
            return self._startup_failure_reason
        started_at = self._startup_started_at
        if started_at is not None and self.startup_load_status == "timed_out":
            elapsed = time.monotonic() - started_at
            return (
                f"本组插件加载已等待 {elapsed:.1f} 秒，超过 {self._runner_spawn_timeout:g} 秒的等待阈值；"
                "尚未完成的插件仍在后台加载，Runner 未被停止。"
            )
        return ""

    def _apply_plugin_reload_result(
        self,
        reloaded_plugins: List[str],
        inactive_plugins: List[str],
        explicitly_disabled_plugins: List[str],
        failed_plugins: Dict[str, str],
    ) -> None:
        """把插件重载结果合并到最近一次加载状态中。"""

        loaded_set = set(self._runner_load_result.loaded_plugins)
        failed_set = set(self._runner_load_result.failed_plugins)
        inactive_set = set(self._runner_load_result.inactive_plugins)
        disabled_set = set(self._runner_load_result.explicitly_disabled_plugins)
        failure_reasons = dict(self._runner_load_result.failed_plugin_reasons)

        for plugin_id in reloaded_plugins:
            loaded_set.add(plugin_id)
            failed_set.discard(plugin_id)
            inactive_set.discard(plugin_id)
            disabled_set.discard(plugin_id)
            failure_reasons.pop(plugin_id, None)

        for plugin_id in inactive_plugins:
            inactive_set.add(plugin_id)
            loaded_set.discard(plugin_id)
            failed_set.discard(plugin_id)
            disabled_set.discard(plugin_id)
            failure_reasons.pop(plugin_id, None)

        for plugin_id, reason in failed_plugins.items():
            failed_set.add(plugin_id)
            loaded_set.discard(plugin_id)
            inactive_set.discard(plugin_id)
            disabled_set.discard(plugin_id)
            failure_reasons[plugin_id] = reason

        disabled_set.update(explicitly_disabled_plugins)
        self._plugin_recovery_targets.difference_update(explicitly_disabled_plugins)
        self._usage_loaded_plugin_ids.update(reloaded_plugins)
        self._usage_loaded_plugin_ids.difference_update(inactive_plugins, explicitly_disabled_plugins, failed_plugins)

        self._runner_load_result = RunnerReadyPayload(
            loaded_plugins=sorted(loaded_set),
            failed_plugins=sorted(failed_set),
            failed_plugin_reasons=failure_reasons,
            inactive_plugins=sorted(inactive_set),
            explicitly_disabled_plugins=sorted(disabled_set),
        )

        self._notify_status_changed()

    def _apply_plugin_unload_result(self, unloaded_plugins: List[str]) -> None:
        """从最近一次 Runner 加载状态中移除已卸载插件。"""

        unloaded_set = set(unloaded_plugins)
        for plugin_id in unloaded_set:
            self.runtime_status_badges.remove(plugin_id)
        get_plugin_circuit_breaker().reset_plugins(unloaded_set)
        self._usage_loaded_plugin_ids.difference_update(unloaded_set)
        self._plugin_recovery_targets.difference_update(unloaded_set)
        self._runner_load_result = RunnerReadyPayload(
            loaded_plugins=sorted(set(self._runner_load_result.loaded_plugins) - unloaded_set),
            failed_plugins=sorted(set(self._runner_load_result.failed_plugins) - unloaded_set),
            failed_plugin_reasons={
                plugin_id: reason
                for plugin_id, reason in self._runner_load_result.failed_plugin_reasons.items()
                if plugin_id not in unloaded_set
            },
            inactive_plugins=sorted(set(self._runner_load_result.inactive_plugins) - unloaded_set),
            explicitly_disabled_plugins=sorted(
                set(self._runner_load_result.explicitly_disabled_plugins) - unloaded_set
            ),
        )

        self._notify_status_changed()

    @property
    def is_loading(self) -> bool:
        """返回当前 Runner 是否仍处于插件加载阶段。"""

        return self._running and not self._startup_failure_reason and not self._runner_ready_events.is_set()

    def set_blocked_plugin_reasons(self, blocked_plugin_reasons: Dict[str, str]) -> None:
        """设置当前 Runner 启动时应拒绝加载的插件列表。

        Args:
            blocked_plugin_reasons: 需要拒绝加载的插件及原因映射。
        """

        self._blocked_plugin_reasons = {
            str(plugin_id or "").strip(): str(reason or "").strip()
            for plugin_id, reason in blocked_plugin_reasons.items()
            if str(plugin_id or "").strip() and str(reason or "").strip()
        }

    @staticmethod
    def _normalize_reload_plugin_ids(plugin_ids: Optional[List[str] | str]) -> List[str]:
        """规范化批量重载入参。

        Args:
            plugin_ids: 原始插件 ID 列表或单个插件 ID。

        Returns:
            List[str]: 去重且去空白后的插件 ID 列表。
        """

        raw_plugin_ids: List[str]
        if plugin_ids is None:
            raw_plugin_ids = []
        elif isinstance(plugin_ids, str):
            raw_plugin_ids = [plugin_ids]
        else:
            raw_plugin_ids = list(plugin_ids)

        normalized_plugin_ids: List[str] = []
        seen_plugin_ids: set[str] = set()
        for plugin_id in raw_plugin_ids:
            normalized_plugin_id = str(plugin_id or "").strip()
            if not normalized_plugin_id or normalized_plugin_id in seen_plugin_ids:
                continue
            seen_plugin_ids.add(normalized_plugin_id)
            normalized_plugin_ids.append(normalized_plugin_id)
        return normalized_plugin_ids

    async def dispatch_event(
        self,
        event_type: str,
        message: Optional["MessageDict"] = None,
        extra_args: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Optional["MessageDict"]]:
        """分发事件到已注册的事件处理器。

        Args:
            event_type: 事件类型。
            message: 可选的标准消息字典。
            extra_args: 附加参数。

        Returns:
            Tuple[bool, Optional[MessageDict]]: 是否继续处理，以及插件可能修改后的消息字典。
        """
        return await self._event_dispatcher.dispatch_event(event_type, self, message, extra_args)

    @staticmethod
    def _summarize_plugin_ids(plugin_ids: List[str]) -> str:
        """将插件 ID 列表压缩为适合单行启动日志的摘要。"""

        if not plugin_ids:
            return "0"

        visible_plugin_ids = plugin_ids[:5]
        visible_text = ", ".join(visible_plugin_ids)
        if len(plugin_ids) > len(visible_plugin_ids):
            visible_text = f"{visible_text} 等 {len(plugin_ids)} 个"
        return f"{len(plugin_ids)}（{visible_text}）"

    def _log_startup_summary(self) -> None:
        """用一条日志汇总当前插件运行环境的启动结果。"""

        if self._runner_process is None:
            raise RuntimeError("Runner 子进程尚未创建，无法记录启动摘要")

        pid = self._runner_process.pid
        rpc_address = self._transport.get_address()
        payload = self._runner_load_result
        self._logger.info(
            "已启动："
            f"pid={pid}，RPC={rpc_address}，"
            f"已加载={self._summarize_plugin_ids(payload.loaded_plugins)}，"
            f"失败={self._summarize_plugin_ids(payload.failed_plugins)}，"
            f"未激活={self._summarize_plugin_ids(payload.inactive_plugins)}"
        )

    async def start(self) -> None:
        """启动 Supervisor。"""
        if self._running:
            self._logger.warning("运行环境已在运行，跳过重复启动")
            return
        if self._stop_pending:
            await self.stop()

        self._running = True
        self._restart_count = 0
        self._plugin_recovery_targets.clear()
        self._plugin_recovery_attempts.clear()
        self._clear_runner_state()
        try:
            await self._rpc_server.start()
            await self._spawn_runner()

            # 只有 runner.ready 才表示本轮加载结束；加载超时只更新状态并继续等待，
            # 不能关闭仍在工作的 Runner，也不能提前启动配置监听。
            await self._wait_for_runner_connection(timeout_sec=self._runner_spawn_timeout)
            await self._wait_for_runner_ready()
        except (Exception, asyncio.CancelledError) as exc:
            await self.stop(reason="startup_failed")
            if not isinstance(exc, asyncio.CancelledError):
                self._startup_failure_reason = f"{type(exc).__name__}: {exc}"
                self._notify_status_changed()
            raise

        self._health_task = asyncio.create_task(self._health_check_loop(), name="PluginRunnerSupervisor.health")
        self._log_startup_summary()

    async def stop(self, *, reason: str = "host_stop") -> None:
        """停止 Supervisor。"""
        if not self._running and not self._stop_pending:
            return

        self._running = False
        self._stop_pending = True
        # 依次停止分发、Runner、RPC。前一步失败时仍清理其余资源，并保留重试状态。
        async with contextlib.AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self._rpc_server.stop)
            cleanup.push_async_callback(self._shutdown_runner, reason=reason)
            cleanup.push_async_callback(self._event_dispatcher.stop)
            self._usage_loaded_plugin_ids.clear()
            self._notify_status_changed()
            self._plugin_recovery_targets.clear()
            self._plugin_recovery_attempts.clear()
            self._rpc_server.abort_pending_requests("PluginRunnerSupervisor 正在停止")

            if self._health_task is not None:
                health_task, self._health_task = self._health_task, None
                health_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await health_task
        self._clear_runner_state()
        self._stop_pending = False
        self._logger.info("已停止")

    async def invoke_plugin(
        self,
        method: str,
        plugin_id: str,
        component_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 30000,
    ) -> Envelope:
        """调用 Runner 内的插件组件。

        Args:
            method: RPC 方法名。
            plugin_id: 目标插件 ID。
            component_name: 组件名。
            args: 调用参数。
            timeout_ms: RPC 超时时间，单位毫秒。

        Returns:
            Envelope: RPC 响应信封。
        """
        self._ensure_accepting_runner_rpc()
        return await self._rpc_server.send_request(
            method,
            plugin_id,
            {"component_name": component_name, "args": args or {}},
            timeout_ms,
        )

    async def invoke_message_gateway(
        self,
        plugin_id: str,
        component_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 30000,
    ) -> Envelope:
        """调用插件声明的消息网关方法。

        Args:
            plugin_id: 目标插件 ID。
            component_name: 消息网关组件名称。
            args: 传递给网关方法的关键字参数。
            timeout_ms: RPC 超时时间，单位毫秒。

        Returns:
            Envelope: Runner 返回的响应信封。
        """

        return await self.invoke_plugin(
            method="plugin.invoke_message_gateway",
            plugin_id=plugin_id,
            component_name=component_name,
            args=args,
            timeout_ms=timeout_ms,
        )

    async def invoke_llm_provider(
        self,
        plugin_id: str,
        client_type: str,
        operation: str,
        request: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 30000,
    ) -> Envelope:
        """调用插件声明的 LLM Provider。

        Args:
            plugin_id: 目标插件 ID。
            client_type: 目标客户端类型。
            operation: 请求操作类型。
            request: 已序列化的 LLM 请求。
            timeout_ms: RPC 超时时间，单位毫秒。

        Returns:
            Envelope: Runner 返回的响应信封。
        """
        self._ensure_accepting_runner_rpc()
        payload = LLMProviderInvokePayload(
            client_type=client_type,
            operation=operation,
            request=request or {},
        )
        return await self._rpc_server.send_request(
            "plugin.invoke_llm_provider",
            plugin_id=plugin_id,
            payload=payload.model_dump(),
            timeout_ms=timeout_ms,
        )

    async def invoke_api(
        self,
        plugin_id: str,
        component_name: str,
        args: Optional[Dict[str, Any]] = None,
        timeout_ms: int = 30000,
    ) -> Envelope:
        """调用插件声明的 API 方法。

        Args:
            plugin_id: 目标插件 ID。
            component_name: API 组件名称。
            args: 传递给 API 方法的关键字参数。
            timeout_ms: RPC 超时时间，单位毫秒。

        Returns:
            Envelope: Runner 返回的响应信封。
        """

        return await self.invoke_plugin(
            method="plugin.invoke_api",
            plugin_id=plugin_id,
            component_name=component_name,
            args=args,
            timeout_ms=timeout_ms,
        )

    async def reload_plugin(
        self,
        plugin_id: str,
        reason: str = "manual",
        external_available_plugins: Optional[Dict[str, str]] = None,
    ) -> bool:
        """按插件 ID 触发精确重载（统一走 ``plugin.reload_batch`` 协议）。

        Args:
            plugin_id: 目标插件 ID。
            reason: 重载原因。
            external_available_plugins: 视为已满足的外部依赖插件版本映射。

        Returns:
            bool: 是否重载成功。
        """
        return await self.reload_plugins(
            [plugin_id],
            reason=reason,
            external_available_plugins=external_available_plugins,
        )

    async def reload_plugins(
        self,
        plugin_ids: Optional[List[str] | str] = None,
        reason: str = "manual",
        external_available_plugins: Optional[Dict[str, str]] = None,
    ) -> bool:
        """批量重载插件。

        Args:
            plugin_ids: 目标插件 ID 列表；为空时重载当前已注册的全部插件。
            reason: 重载原因。
            external_available_plugins: 视为已满足的外部依赖插件版本映射。

        Returns:
            bool: 是否全部重载成功。
        """
        if is_shutdown_requested():
            self._logger.info("插件批量重载请求已跳过：主程序正在关停")
            return False

        ordered_plugin_ids = self._normalize_reload_plugin_ids(plugin_ids)
        if not ordered_plugin_ids:
            ordered_plugin_ids = list(self._registered_plugins.keys())
        if not ordered_plugin_ids:
            return True

        try:
            response = await self._rpc_server.send_request(
                "plugin.reload_batch",
                payload=ReloadPluginsPayload(
                    plugin_ids=ordered_plugin_ids,
                    reason=reason,
                    external_available_plugins=external_available_plugins or self._external_available_plugins,
                ).model_dump(),
                timeout_ms=max(int(self._runner_spawn_timeout * 1000), 10000),
            )
        except Exception as exc:
            self._logger.error(f"插件批量重载请求失败: {exc}")
            return False

        result = ReloadPluginsResultPayload.model_validate(response.payload)
        self._apply_plugin_reload_result(
            reloaded_plugins=result.reloaded_plugins,
            inactive_plugins=result.inactive_plugins,
            explicitly_disabled_plugins=result.explicitly_disabled_plugins,
            failed_plugins=result.failed_plugins,
        )
        if not result.success:
            self._logger.warning(f"插件批量重载失败: {result.failed_plugins}")
        return result.success

    async def unload_plugins(
        self,
        plugin_ids: List[str],
        reason: str = "manual",
    ) -> UnloadPluginsResultPayload:
        """批量卸载指定插件，并返回 Runner 的结构化结果。"""

        if is_shutdown_requested():
            return UnloadPluginsResultPayload(
                success=False,
                requested_plugin_ids=list(plugin_ids),
                failed_plugins={plugin_id: "主程序正在关停" for plugin_id in plugin_ids},
            )

        response = await self._rpc_server.send_request(
            "plugin.unload_batch",
            payload=UnloadPluginsPayload(plugin_ids=plugin_ids, reason=reason).model_dump(),
            timeout_ms=max(int(self._runner_spawn_timeout * 1000), 10000),
        )
        result = UnloadPluginsResultPayload.model_validate(response.payload)
        self._apply_plugin_unload_result(result.unloaded_plugins)
        if not result.success:
            self._logger.warning(f"插件批量卸载失败: {result.failed_plugins}")
        return result

    async def notify_plugin_config_updated(
        self,
        plugin_id: str,
        config_data: Optional[Dict[str, Any]] = None,
        config_version: str = "",
        config_scope: str | ConfigReloadScope = "self",
    ) -> bool:
        """向 Runner 推送插件配置更新。

        Args:
            plugin_id: 目标插件 ID。
            config_data: 配置内容。
            config_version: 配置版本号。
            config_scope: 配置变更范围。

        Returns:
            bool: 请求是否成功送达并被 Runner 接受。
        """
        if is_shutdown_requested():
            self._logger.info(f"插件 {plugin_id} 配置更新通知已跳过：主程序正在关停")
            return False

        try:
            normalized_scope = ConfigReloadScope(config_scope)
        except ValueError:
            self._logger.warning(f"插件 {plugin_id} 配置更新通知失败: 非法的 config_scope={config_scope}")
            return False

        payload = ConfigUpdatedPayload(
            plugin_id=plugin_id,
            config_scope=normalized_scope,
            config_version=config_version,
            config_data=config_data or {},
        )
        try:
            response = await self._rpc_server.send_request(
                "plugin.config_updated",
                plugin_id=plugin_id,
                payload=payload.model_dump(),
                timeout_ms=10000,
            )
        except Exception as exc:
            self._logger.warning(f"插件 {plugin_id} 配置更新通知失败: {exc}")
            return False

        return bool(response.payload.get("acknowledged", False))

    async def validate_plugin_config(self, plugin_id: str, config_data: Dict[str, Any]) -> Dict[str, Any]:
        """请求 Runner 使用插件自身配置模型校验配置。

        Args:
            plugin_id: 目标插件 ID。
            config_data: 待校验的配置内容。

        Returns:
            Dict[str, Any]: 插件模型归一化后的配置字典。

        Raises:
            ValueError: 插件拒绝该配置或校验失败时抛出。
        """
        self._ensure_accepting_runner_rpc()

        payload = ValidatePluginConfigPayload(config_data=config_data)
        try:
            response = await self._rpc_server.send_request(
                "plugin.validate_config",
                plugin_id=plugin_id,
                payload=payload.model_dump(),
                timeout_ms=10000,
            )
        except Exception as exc:
            raise ValueError(f"插件配置校验请求失败: {exc}") from exc

        result = ValidatePluginConfigResultPayload.model_validate(response.payload)
        if not result.success:
            raise ValueError("插件配置校验失败")
        return dict(result.normalized_config)

    async def config_widgets(self, plugin_id: str, action_id: Optional[str] = None) -> Dict[str, Any]:
        """读取配置页控件或执行声明的按钮，不写入配置。"""
        self._ensure_accepting_runner_rpc()
        try:
            response = await self._rpc_server.send_request(
                "plugin.config_widgets", plugin_id=plugin_id,
                payload={"action_id": action_id}, timeout_ms=10000,
            )
        except RPCError as exc:
            raise ValueError(exc.message or "配置页运行时请求失败") from exc
        return response.payload

    def get_desktop_pet_button_plugins(self) -> Dict[str, Any]:
        """直接使用注册表生命周期；插件卸载或 Runner 退出后贡献立即消失。"""
        return {
            plugin_id: {"name": registration.display_name, "buttons": [button.model_dump() for button in registration.desktop_pet_buttons]}
            for plugin_id, registration in self._registered_plugins.items()
            if registration.desktop_pet_buttons and not registration.config_error
        }

    async def desktop_pet_buttons(
        self, plugin_id: str, button_id: Optional[str] = None, action_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._ensure_accepting_runner_rpc()
        registration = self._registered_plugins.get(plugin_id)
        if registration is None or not registration.desktop_pet_buttons:
            raise ValueError("插件未注册桌宠按钮")
        if button_id is not None and button_id not in {button.id for button in registration.desktop_pet_buttons}:
            raise ValueError("未声明的桌宠按钮")
        try:
            response = await self._rpc_server.send_request(
                "plugin.desktop_pet_buttons", plugin_id=plugin_id,
                payload={"button_id": button_id, "action_id": action_id}, timeout_ms=10000 if button_id else 4000,
            )
        except RPCError as exc:
            raise ValueError(exc.message or "桌宠按钮请求失败") from exc
        if self._registered_plugins.get(plugin_id) is not registration:
            raise ValueError("插件已发生卸载或重载，请重试")
        snapshot = DesktopPetButtonSnapshot.model_validate(response.payload)
        if snapshot.buttons != registration.desktop_pet_buttons:
            raise ValueError("桌宠按钮声明发生变化，请重载插件")
        return snapshot.model_dump()

    async def inspect_plugin_config(
        self,
        plugin_id: str,
        config_data: Optional[Dict[str, Any]] = None,
        *,
        use_provided_config: bool = False,
    ) -> InspectPluginConfigResultPayload:
        """请求 Runner 解析插件配置元数据。

        Args:
            plugin_id: 目标插件 ID。
            config_data: 可选的配置内容。
            use_provided_config: 是否优先使用传入配置而不是磁盘配置。

        Returns:
            InspectPluginConfigResultPayload: 插件配置解析结果。

        Raises:
            ValueError: Runner 无法解析插件或返回了错误响应时抛出。
        """
        self._ensure_accepting_runner_rpc()

        payload = InspectPluginConfigPayload(
            config_data=config_data or {},
            use_provided_config=use_provided_config,
        )
        try:
            response = await self._rpc_server.send_request(
                "plugin.inspect_config",
                plugin_id=plugin_id,
                payload=payload.model_dump(),
                timeout_ms=10000,
            )
        except Exception as exc:
            raise ValueError(f"插件配置解析请求失败: {exc}") from exc

        result = InspectPluginConfigResultPayload.model_validate(response.payload)
        if not result.success:
            raise ValueError("插件配置解析失败")
        return result

    def get_config_reload_subscribers(self, scope: str) -> List[str]:
        """返回订阅指定全局配置广播的插件列表。

        Args:
            scope: 配置变更范围，仅支持 ``bot`` 或 ``model``。

        Returns:
            List[str]: 已声明订阅该范围的插件 ID 列表。
        """

        return [
            plugin_id
            for plugin_id, registration in self._registered_plugins.items()
            if scope in registration.config_reload_subscriptions
        ]

    async def _wait_for_runner_connection(self, timeout_sec: float) -> None:
        """等待 Runner 建立 RPC 连接。

        Args:
            timeout_sec: 超时时间，单位秒。

        Raises:
            TimeoutError: 在超时时间内 Runner 未完成连接。
        """

        async def wait_for_connection() -> None:
            """轮询等待 RPC 连接建立。"""
            while True:
                if self._rpc_server.is_connected:
                    return

                if not self._running:
                    raise RuntimeError("Supervisor 已停止，等待 Runner 连接已取消")

                if failure_reason := self._get_runner_startup_failure_reason():
                    raise RuntimeError(f"等待 Runner 连接失败: {failure_reason}")

                await asyncio.sleep(0.1)

        try:
            await asyncio.wait_for(wait_for_connection(), timeout=timeout_sec)
            self._logger.debug("Runner 已连接到 RPC Server")
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"等待 Runner 连接超时（{timeout_sec}s）") from exc

    async def _wait_for_runner_ready(self) -> RunnerReadyPayload:
        """等待本轮加载结束，按等待阈值报告进度；真实进程/连接故障直接报错。"""
        if self._runner_spawn_timeout <= 0:
            raise ValueError("Runner 启动等待阈值必须大于 0")
        self._startup_started_at = time.monotonic()
        next_warning_at = self._startup_started_at + self._runner_spawn_timeout
        while True:
            if not self._running:
                raise RuntimeError("Supervisor 已停止，等待 Runner 就绪已取消")
            if failure_reason := self._get_runner_startup_failure_reason():
                raise RuntimeError(f"等待 Runner 就绪失败: {failure_reason}")
            if not self._rpc_server.is_connected:
                raise RuntimeError("等待 Runner 就绪失败: Runner RPC 连接已断开")
            if self._runner_ready_events.is_set():
                self._startup_started_at = None
                self._logger.debug("Runner 已完成初始化并上报就绪")
                return self._runner_load_result
            now = time.monotonic()
            if now >= next_warning_at:
                self._logger.warning(self.startup_load_reason)
                self._notify_status_changed()
                next_warning_at = now + self._runner_spawn_timeout
            await asyncio.sleep(min(0.1, self._runner_spawn_timeout))

    def _register_internal_methods(self) -> None:
        """注册 Host 侧内部 RPC 方法。"""
        self._rpc_server.register_method("cap.call", self._capability_service.handle_capability_request)
        self._rpc_server.register_method("host.route_message", self._handle_route_message)
        self._rpc_server.register_method("host.update_message_gateway_state", self._handle_update_message_gateway_state)
        self._rpc_server.register_method("plugin.bootstrap", self._handle_bootstrap_plugin)
        self._rpc_server.register_method("plugin.register_components", self._handle_register_plugin)
        self._rpc_server.register_method("plugin.unregister", self._handle_unregister_plugin)
        self._rpc_server.register_method("runner.log_batch", self._log_bridge.handle_log_batch)
        self._rpc_server.register_method("runner.ready", self._handle_runner_ready)
        self._rpc_server.register_method("runner.startup_progress", self._handle_startup_progress)

    @staticmethod
    def _build_granted_capabilities(payload: BootstrapPluginPayload | RegisterPluginPayload) -> List[str]:
        """规范化插件声明的能力列表。"""

        return [
            str(capability or "").strip()
            for capability in payload.capabilities_required
            if str(capability or "").strip()
        ]

    async def _handle_bootstrap_plugin(self, envelope: Envelope) -> Envelope:
        """处理插件 bootstrap 请求。

        Args:
            envelope: RPC 请求信封。

        Returns:
            Envelope: RPC 响应信封。
        """
        try:
            payload = BootstrapPluginPayload.model_validate(envelope.payload)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        granted_capabilities = self._build_granted_capabilities(payload)
        if granted_capabilities:
            self._authorization.register_plugin(payload.plugin_id, granted_capabilities)
        else:
            self._authorization.revoke_permission_token(payload.plugin_id)

        return envelope.make_response(payload={"accepted": True, "plugin_id": payload.plugin_id})

    async def _handle_register_plugin(self, envelope: Envelope) -> Envelope:
        """处理插件组件注册请求（全量预校验后清理旧网关驱动，再无 await 原子提交）。

        Args:
            envelope: RPC 请求信封。

        Returns:
            Envelope: RPC 响应信封。
        """
        try:
            payload = RegisterPluginPayload.model_validate(envelope.payload)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        granted_capabilities = self._build_granted_capabilities(payload)
        runtime_components, api_components = self._split_component_declarations(payload.components)
        if payload.webui is not None:
            # WebUI 只能绑定本次注册中明确存在的静态 API，不能借短名解析到其它插件。
            declared_apis = {
                (component.name, str(component.metadata.get("version", "1")))
                for component in api_components
                if component.metadata.get("enabled", True) and not component.metadata.get("dynamic", False)
            }
            for page in payload.webui.pages:
                for binding in [*page.queries.values(), *page.actions.values()]:
                    if (binding.api, binding.version) not in declared_apis:
                        return envelope.make_error_response(
                            ErrorCode.E_BAD_PAYLOAD.value,
                            f"WebUI 页面 {page.id} 引用了未注册的静态 API: {binding.api}@{binding.version}",
                        )

        should_sync_llm_providers = bool(payload.llm_providers) or payload.plugin_id in self._registered_plugins
        prepared_provider_registrations: List[Any] = []
        if should_sync_llm_providers:
            from src.llm_models.model_client.base_client import ClientProviderRegistration, client_registry
            from src.llm_models.model_client.plugin_client import PluginLLMClient

            try:
                client_registry.validate_plugin_provider_replacement(
                    payload.plugin_id,
                    [provider.client_type for provider in payload.llm_providers],
                )
            except Exception as exc:
                self._logger.error(f"插件 {payload.plugin_id} LLM Provider 注册校验失败: {exc}")
                return envelope.make_error_response(
                    ErrorCode.E_BAD_PAYLOAD.value,
                    str(exc),
                    details={
                        "plugin_id": payload.plugin_id,
                        "llm_provider_count": len(payload.llm_providers),
                    },
                )
            prepared_provider_registrations = [
                ClientProviderRegistration(
                    client_type=provider.client_type,
                    factory=partial(
                        PluginLLMClient,
                        supervisor=self,
                        plugin_id=payload.plugin_id,
                        client_type=provider.client_type,
                        formats=provider.formats,
                    ),
                    owner_plugin_id=payload.plugin_id,
                    version=provider.version,
                    description=provider.description or provider.name,
                    formats=provider.formats,
                )
                for provider in payload.llm_providers
            ]

        try:
            prepared_components = self._component_registry.prepare_plugin_components(
                payload.plugin_id,
                runtime_components,
            )
            prepared_apis = self._api_registry.prepare_plugin_apis(payload.plugin_id, api_components)
        except Exception as exc:
            self._logger.error(f"插件 {payload.plugin_id} 组件注册失败: {exc}")
            return envelope.make_error_response(
                ErrorCode.E_BAD_PAYLOAD.value,
                str(exc),
                details={
                    "plugin_id": payload.plugin_id,
                    "component_count": len(runtime_components),
                },
            )

        was_running = self._running
        await self._unregister_all_message_gateway_drivers_for_plugin(payload.plugin_id)
        if (was_running and not self._running) or self._stop_pending or is_shutdown_requested():
            return envelope.make_error_response(
                ErrorCode.E_SHUTTING_DOWN.value,
                f"Supervisor 正在停止，拒绝完成插件 {payload.plugin_id} 注册",
            )

        # 原子提交阶段：先校验提交全局 LLM Provider，再同步切换各宿主注册表，中间无任何 await
        if bool(payload.llm_providers) or payload.plugin_id in self._registered_plugins:
            from src.llm_models.model_client.base_client import client_registry

            try:
                client_registry.replace_plugin_providers(
                    payload.plugin_id,
                    prepared_provider_registrations,
                )
            except Exception as exc:
                self._logger.error(f"插件 {payload.plugin_id} LLM Provider 提交失败: {exc}")
                return envelope.make_error_response(
                    ErrorCode.E_BAD_PAYLOAD.value,
                    str(exc),
                    details={
                        "plugin_id": payload.plugin_id,
                        "llm_provider_count": len(payload.llm_providers),
                    },
                )

        if granted_capabilities:
            self._authorization.register_plugin(payload.plugin_id, granted_capabilities)
        else:
            self._authorization.revoke_permission_token(payload.plugin_id)

        registered_count = self._component_registry.commit_plugin_components(
            payload.plugin_id,
            prepared_components,
        )
        registered_api_count = self._api_registry.commit_plugin_apis(payload.plugin_id, prepared_apis)
        self._registered_plugins[payload.plugin_id] = payload
        self._message_gateway_states[payload.plugin_id] = {}
        get_plugin_circuit_breaker().reset_plugin(payload.plugin_id)
        self._notify_status_changed()

        return envelope.make_response(
            payload={
                "accepted": True,
                "plugin_id": payload.plugin_id,
                "registered_components": registered_count,
                "registered_apis": registered_api_count,
                "message_gateways": len(
                    self._component_registry.get_message_gateways(plugin_id=payload.plugin_id, enabled_only=False)
                ),
                "llm_providers": len(payload.llm_providers),
            }
        )

    async def _handle_unregister_plugin(self, envelope: Envelope) -> Envelope:
        """处理插件注销请求。

        Args:
            envelope: RPC 请求信封。

        Returns:
            Envelope: RPC 响应信封。
        """
        try:
            payload = UnregisterPluginPayload.model_validate(envelope.payload)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        removed_components = self._component_registry.remove_components_by_plugin(payload.plugin_id)
        removed_apis = self._api_registry.remove_apis_by_plugin(payload.plugin_id)
        registration = self._registered_plugins.get(payload.plugin_id)
        removed_llm_providers = 0
        if registration is not None and registration.llm_providers:
            from src.llm_models.model_client.base_client import client_registry

            removed_llm_providers = client_registry.unregister_plugin_providers(payload.plugin_id)
        self._authorization.revoke_permission_token(payload.plugin_id)
        removed_registration = self._registered_plugins.pop(payload.plugin_id, None) is not None
        self._usage_loaded_plugin_ids.discard(payload.plugin_id)
        self._builtin_tool_blocks.remove_plugin(payload.plugin_id)
        self._message_gateway_states.pop(payload.plugin_id, None)
        self.runtime_status_badges.remove(payload.plugin_id)
        get_plugin_circuit_breaker().reset_plugin(payload.plugin_id)
        await self._unregister_all_message_gateway_drivers_for_plugin(payload.plugin_id)
        self._prune_gateway_locks(plugin_id=payload.plugin_id)
        self._notify_status_changed()

        return envelope.make_response(
            payload={
                "accepted": True,
                "plugin_id": payload.plugin_id,
                "reason": payload.reason,
                "removed_components": removed_components,
                "removed_apis": removed_apis,
                "removed_llm_providers": removed_llm_providers,
                "removed_registration": removed_registration,
            }
        )

    async def reload_webui_documents(self, plugin_id: str) -> None:
        """刷新页面文档，保持已注册 API 绑定和插件实例不变。"""
        registration = self._registered_plugins.get(plugin_id)
        if registration is None or registration.webui is None:
            raise ValueError("插件 WebUI 已下线")
        try:
            response = await self._rpc_server.send_request(
                "plugin.webui.reload_documents", plugin_id=plugin_id, timeout_ms=10000,
            )
        except RPCError as exc:
            raise ValueError(exc.message or "页面文件读取失败") from exc
        if self._registered_plugins.get(plugin_id) is not registration:
            raise ValueError("插件已发生重载，请重试")
        original = registration.webui
        # Runner 返回值仍是不可信输入；重新校验完整快照后一次性替换。
        updated = await asyncio.to_thread(replace_webui_documents, original, response.payload)
        if self._registered_plugins.get(plugin_id) is not registration or registration.webui is not original:
            raise ValueError("插件页面已发生重载，请重试")
        registration.webui = updated

    def get_webui_extensions(self) -> Dict[str, WebUIExtension]:
        """读取当前已注册插件的 WebUI 声明；卸载和重载沿用注册表生命周期。"""
        return {
            registration.plugin_id: registration.webui
            for registration in list(self._registered_plugins.values())
            if registration.webui is not None
        }

    @staticmethod
    def _is_api_component(component: ComponentDeclaration) -> bool:
        """判断组件声明是否属于 API。

        Args:
            component: 强类型组件声明对象。

        Returns:
            bool: 是否为 API 组件。
        """

        return component.component_type.strip().upper() == "API"

    def _split_component_declarations(
        self,
        components: List[ComponentDeclaration],
    ) -> Tuple[List[ComponentDeclaration], List[ComponentDeclaration]]:
        """拆分通用组件声明和 API 声明。

        Args:
            components: Runner 上报的强类型组件声明列表。

        Returns:
            Tuple[List[ComponentDeclaration], List[ComponentDeclaration]]:
                第一个列表为需要进入通用组件表的声明，
                第二个列表为需要进入 API 专用表的声明。
        """

        runtime_components: List[ComponentDeclaration] = []
        api_components: List[ComponentDeclaration] = []
        for component in components:
            if self._is_api_component(component):
                api_components.append(component)
            else:
                runtime_components.append(component)
        return runtime_components, api_components

    @staticmethod
    def _build_message_gateway_driver_id(plugin_id: str, gateway_name: str) -> str:
        """构造消息网关驱动 ID。

        Args:
            plugin_id: 插件 ID。
            gateway_name: 网关组件名称。

        Returns:
            str: 对应 Platform IO 中的驱动 ID。
        """

        return f"gateway:{plugin_id}:{gateway_name}"

    @staticmethod
    def _normalize_runtime_route_value(value: str) -> Optional[str]:
        """规范化运行时路由字段。

        Args:
            value: 待规范化的原始字符串。

        Returns:
            Optional[str]: 规范化后非空则返回字符串，否则返回 ``None``。
        """

        normalized_value = str(value or "").strip()
        return normalized_value or None

    def _resolve_message_gateway_entry(
        self,
        plugin_id: str,
        gateway_name: str,
    ) -> Optional[Any]:
        """解析指定插件的消息网关组件。

        Args:
            plugin_id: 插件 ID。
            gateway_name: 网关组件名称；为空时按兼容规则推断。

        Returns:
            Optional[Any]: 匹配到的消息网关组件条目。
        """

        if gateway_name:
            return self._component_registry.get_message_gateway(
                plugin_id=plugin_id,
                name=gateway_name,
                enabled_only=False,
            )

        gateways = self._component_registry.get_message_gateways(plugin_id=plugin_id, enabled_only=False)
        return gateways[0] if len(gateways) == 1 else None

    async def _register_message_gateway_driver(
        self,
        plugin_id: str,
        gateway_entry: Any,
        route_key: RouteKey,
        protocol: Optional[str] = None,
    ) -> None:
        """为消息网关注册驱动并绑定发送/接收路由。

        Args:
            plugin_id: 插件 ID。
            gateway_entry: 消息网关组件条目。
            route_key: 当前链路对应的路由键。
            protocol: 当前连接上报的协议或实现名称；未提供时使用网关声明。
        """

        await self._unregister_message_gateway_driver(plugin_id, gateway_entry.name)

        registration = self._registered_plugins.get(plugin_id)
        plugin_type = registration.plugin_type.strip() if registration is not None else ""
        platform_io_manager = get_platform_io_manager()
        driver = PluginPlatformDriver(
            driver_id=self._build_message_gateway_driver_id(plugin_id, gateway_entry.name),
            platform=route_key.platform,
            account_id=route_key.account_id,
            scope=route_key.scope,
            plugin_id=plugin_id,
            component_name=gateway_entry.name,
            supports_send=bool(gateway_entry.supports_send),
            supervisor=self,
            metadata={
                "route_type": gateway_entry.route_type,
                "plugin_type": plugin_type,
                **gateway_entry.metadata,
                "protocol": gateway_entry.protocol if protocol is None else protocol,
            },
        )

        try:
            if platform_io_manager.is_started:
                await platform_io_manager.add_driver(driver)
            else:
                platform_io_manager.register_driver(driver)
        except Exception:
            with contextlib.suppress(Exception):
                if platform_io_manager.is_started:
                    await platform_io_manager.remove_driver(driver.driver_id)
                else:
                    platform_io_manager.unregister_driver(driver.driver_id)
            raise

        binding_metadata = {
            "plugin_id": plugin_id,
            "gateway_name": gateway_entry.name,
            "route_type": gateway_entry.route_type,
            "plugin_type": plugin_type,
            **gateway_entry.metadata,
            "protocol": gateway_entry.protocol if protocol is None else protocol,
        }
        binding = RouteBinding(
            route_key=route_key,
            driver_id=driver.driver_id,
            driver_kind=DriverKind.PLUGIN,
            metadata=binding_metadata,
        )
        if gateway_entry.supports_send:
            platform_io_manager.bind_send_route(binding)
        if gateway_entry.supports_receive:
            platform_io_manager.bind_receive_route(binding)

    async def _unregister_message_gateway_driver(self, plugin_id: str, gateway_name: str) -> None:
        """从 Platform IO 注销单个消息网关驱动。

        Args:
            plugin_id: 插件 ID。
            gateway_name: 网关组件名称。
        """

        platform_io_manager = get_platform_io_manager()
        driver_id = self._build_message_gateway_driver_id(plugin_id, gateway_name)
        platform_io_manager.send_route_table.remove_bindings_by_driver(driver_id)
        platform_io_manager.receive_route_table.remove_bindings_by_driver(driver_id)

        with contextlib.suppress(Exception):
            if platform_io_manager.is_started:
                await platform_io_manager.remove_driver(driver_id)
            else:
                platform_io_manager.unregister_driver(driver_id)

    def _get_gateway_lock(self, plugin_id: str, gateway_name: str) -> asyncio.Lock:
        """获取按插件与网关名隔离的异步状态锁。"""
        key = (plugin_id, gateway_name)
        lock = self._gateway_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._gateway_locks[key] = lock
        return lock

    def _prune_gateway_locks(self, plugin_id: Optional[str] = None) -> None:
        """清理不再处于锁定状态的网关锁，避免长期运行后积压键。"""
        for key in list(self._gateway_locks.keys()):
            if plugin_id is not None and key[0] != plugin_id:
                continue
            if not self._gateway_locks[key].locked():
                self._gateway_locks.pop(key, None)

    def _is_gateway_registration_current(
        self,
        plugin_id: str,
        gateway_name: str,
        expected_registration: Optional[RegisterPluginPayload],
        expected_gateway_entry: Any,
        was_running: bool,
    ) -> bool:
        """在异步恢复点后复核插件和网关注册身份是否仍然有效且未发生替换。"""
        if (was_running and not self._running) or self._stop_pending or is_shutdown_requested():
            return False
        if self._registered_plugins.get(plugin_id) is not expected_registration:
            return False
        return self._resolve_message_gateway_entry(plugin_id, gateway_name) is expected_gateway_entry

    async def _unregister_all_message_gateway_drivers_for_plugin(self, plugin_id: str) -> None:
        """按网关锁串行注销指定插件关联的全部消息网关驱动。

        Args:
            plugin_id: 插件 ID。
        """

        gateway_names: Set[str] = set(self._message_gateway_states.get(plugin_id, {}).keys())
        gateway_names.update(
            entry.name
            for entry in self._component_registry.get_message_gateways(plugin_id=plugin_id, enabled_only=False)
        )
        gateway_names.update(
            gateway_name for lock_plugin_id, gateway_name in list(self._gateway_locks.keys()) if lock_plugin_id == plugin_id
        )
        for gateway_name in sorted(gateway_names):
            async with self._get_gateway_lock(plugin_id, gateway_name):
                await self._unregister_message_gateway_driver(plugin_id, gateway_name)

    async def _unregister_all_message_gateway_drivers(self) -> None:
        """注销当前 Supervisor 已知全部插件的消息网关驱动。"""
        plugin_ids: Set[str] = set(self._message_gateway_states.keys()) | set(self._registered_plugins.keys())
        plugin_ids.update(plugin_id for plugin_id, _ in list(self._gateway_locks.keys()))
        for plugin_id in sorted(plugin_ids):
            await self._unregister_all_message_gateway_drivers_for_plugin(plugin_id)

    def _build_message_gateway_route_key(
        self,
        gateway_entry: Any,
        payload: MessageGatewayStateUpdatePayload,
    ) -> RouteKey:
        """根据消息网关运行时状态构造路由键。

        Args:
            gateway_entry: 消息网关组件条目。
            payload: 网关上报的运行时状态。

        Returns:
            RouteKey: 当前链路对应的路由键。

        Raises:
            ValueError: 当平台信息缺失时抛出。
        """

        if not (platform := str(payload.platform or gateway_entry.platform or "").strip()):
            raise ValueError(f"消息网关 {gateway_entry.full_name} 未提供有效的平台名称")

        return RouteKey(
            platform=platform,
            account_id=self._normalize_runtime_route_value(payload.account_id) or gateway_entry.account_id or None,
            scope=self._normalize_runtime_route_value(payload.scope) or gateway_entry.scope or None,
        )

    def _apply_message_gateway_state(
        self,
        plugin_id: str,
        gateway_entry: Any,
        payload: MessageGatewayStateUpdatePayload,
    ) -> Tuple[_MessageGatewayRuntimeState, Dict[str, Any]]:
        """应用消息网关运行时状态，并同步 Platform IO 路由。

        Args:
            plugin_id: 插件 ID。
            gateway_entry: 消息网关组件条目。
            payload: 网关上报的运行时状态。

        Returns:
            Tuple[_MessageGatewayRuntimeState, Dict[str, Any]]: 更新后的状态与路由键字典。
        """

        plugin_states = self._message_gateway_states.setdefault(plugin_id, {})
        if not payload.ready:
            runtime_state = _MessageGatewayRuntimeState(
                ready=False,
                platform=self._normalize_runtime_route_value(payload.platform) or gateway_entry.platform or None,
                account_id=self._normalize_runtime_route_value(payload.account_id) or gateway_entry.account_id or None,
                scope=self._normalize_runtime_route_value(payload.scope) or gateway_entry.scope or None,
                metadata=dict(payload.metadata),
            )
            plugin_states[gateway_entry.name] = runtime_state
            return runtime_state, {}

        route_key = self._build_message_gateway_route_key(gateway_entry, payload)
        runtime_state = _MessageGatewayRuntimeState(
            ready=True,
            platform=route_key.platform,
            account_id=route_key.account_id,
            scope=route_key.scope,
            metadata=dict(payload.metadata),
        )
        plugin_states[gateway_entry.name] = runtime_state
        return runtime_state, {
            "platform": route_key.platform,
            "account_id": route_key.account_id,
            "scope": route_key.scope,
        }

    @staticmethod
    def _attach_inbound_route_metadata(
        session_message: "SessionMessage",
        route_key: RouteKey,
        route_metadata: Dict[str, Any],
    ) -> None:
        """将已校验的入站归属写入消息正式字段，其他元数据独立透传。

        Args:
            session_message: 已构造好的内部消息对象。
            route_key: Host 为该消息解析出的标准路由键。
            route_metadata: 插件通过 RPC 补充的原始路由辅助元数据。
        """

        session_message.platform = route_key.platform
        session_message.account_id = route_key.account_id
        session_message.scope = route_key.scope
        additional_config = session_message.message_info.additional_config
        if not isinstance(additional_config, dict):
            additional_config = {}
            session_message.message_info.additional_config = additional_config

        for key, value in route_metadata.items():
            if key in {"platform", *RouteKeyFactory.ACCOUNT_ID_KEYS, *RouteKeyFactory.SCOPE_KEYS, "scope"}:
                continue
            if value is None:
                continue
            normalized_value = str(value).strip()
            if normalized_value:
                additional_config[key] = value

    def _build_inbound_route_key(
        self,
        gateway_entry: Any,
        runtime_state: _MessageGatewayRuntimeState,
        message: Dict[str, Any],
        route_metadata: Dict[str, Any],
    ) -> RouteKey:
        """为入站消息构造归一路由键。

        Args:
            gateway_entry: 接收消息的网关组件条目。
            runtime_state: 当前网关的运行时状态。
            message: 标准消息字典。
            route_metadata: 插件补充的路由辅助元数据。

        Returns:
            RouteKey: 供 Platform IO 使用的规范化路由键。
        """

        declared_route = RouteKey(
            platform=runtime_state.platform or gateway_entry.platform,
            account_id=runtime_state.account_id,
            scope=runtime_state.scope,
        )
        route_key = RouteKeyFactory.from_message_dict(message, legacy_metadata=route_metadata)
        if "account_id" not in message:
            # 暂时兼容旧适配器未在消息中携带归属的情况；下个版本移除此路径。
            route_key = RouteKey(
                platform=route_key.platform,
                account_id=route_key.account_id or declared_route.account_id,
                scope=route_key.scope or declared_route.scope,
            )
        if not route_key.account_id:
            raise ValueError("入站消息缺少明确的 account_id 归属")
        # 消息只能选择所属网关已声明的路由，不能创建账号或覆盖网关平台、账号及作用域。
        if route_key != declared_route:
            raise ValueError(
                f"消息归属未由网关 {gateway_entry.full_name} 声明: message={route_key}, declared={declared_route}"
            )
        return route_key

    @staticmethod
    def _resolve_policy_target(message: Dict[str, Any]) -> tuple[str, str]:
        """从标准消息字典解析群聊/私聊策略目标。"""

        group_id = str(message.get("group_id") or "").strip()
        message_info = message.get("message_info")
        if not group_id and isinstance(message_info, dict):
            group_info = message_info.get("group_info")
            if isinstance(group_info, dict):
                group_id = str(group_info.get("group_id") or "").strip()
        if group_id:
            return "group", group_id

        user_id = str(message.get("user_id") or "").strip()
        user_info = message.get("user_info")
        if not user_id and isinstance(message_info, dict):
            user_info = message_info.get("user_info")
        if not user_id and isinstance(user_info, dict):
            user_id = str(user_info.get("user_id") or "").strip()
        return "private", user_id

    def _evaluate_inbound_adapter_policy(
        self,
        plugin_id: str,
        gateway_entry: Any,
        route_key: RouteKey,
        message: Dict[str, Any],
    ) -> Dict[str, Any]:
        """执行统一适配器入站名单策略。"""

        chat_type, target_id = self._resolve_policy_target(message)
        result = get_adapter_policy_manager().evaluate(
            AdapterIdentity(
                adapter_id=self._build_message_gateway_driver_id(plugin_id, gateway_entry.name),
                plugin_id=plugin_id,
                gateway_name=gateway_entry.name,
                platform=route_key.platform,
                account_id=route_key.account_id,
                scope=route_key.scope,
            ),
            chat_type=chat_type,
            target_id=target_id,
        )
        return result.to_dict()

    async def _handle_update_message_gateway_state(self, envelope: Envelope) -> Envelope:
        """处理消息网关上报的运行时状态更新。

        Args:
            envelope: RPC 请求信封。

        Returns:
            Envelope: 状态更新处理结果。
        """

        try:
            payload = MessageGatewayStateUpdatePayload.model_validate(envelope.payload)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        gateway_entry = self._resolve_message_gateway_entry(envelope.plugin_id, payload.gateway_name)
        if gateway_entry is None:
            return envelope.make_error_response(
                ErrorCode.E_METHOD_NOT_ALLOWED.value,
                f"插件 {envelope.plugin_id} 未声明消息网关 {payload.gateway_name or '<auto>'}",
            )

        gateway_lock = self._get_gateway_lock(envelope.plugin_id, gateway_entry.name)
        try:
            async with gateway_lock:
                was_running = self._running
                expected_registration = self._registered_plugins.get(envelope.plugin_id)
                current_entry = self._resolve_message_gateway_entry(envelope.plugin_id, gateway_entry.name)
                if current_entry is None:
                    return envelope.make_error_response(
                        ErrorCode.E_METHOD_NOT_ALLOWED.value,
                        f"插件 {envelope.plugin_id} 未声明消息网关 {gateway_entry.name}",
                    )

                if payload.ready:
                    protocol = payload.metadata.get("protocol")
                    if "protocol" in payload.metadata and not isinstance(protocol, str):
                        raise ValueError("消息网关运行时 protocol 必须是字符串")
                    route_key = self._build_message_gateway_route_key(current_entry, payload)
                    if route_key.account_id:
                        await asyncio.to_thread(
                            record_adapter_account,
                            AdapterAccountIdentity(
                                platform=route_key.platform,
                                account_id=route_key.account_id,
                                adapter_id=self._build_message_gateway_driver_id(
                                    envelope.plugin_id, current_entry.name
                                ),
                                plugin_id=envelope.plugin_id,
                                gateway_name=current_entry.name,
                            ),
                            BOT_ACCOUNT_SOURCE_READY,
                        )
                        if not self._is_gateway_registration_current(
                            envelope.plugin_id,
                            current_entry.name,
                            expected_registration,
                            current_entry,
                            was_running,
                        ):
                            return envelope.make_error_response(
                                ErrorCode.E_SHUTTING_DOWN.value,
                                f"插件 {envelope.plugin_id} 消息网关 {current_entry.name} 注册状态已变更，放弃驱动挂载",
                            )
                    await self._register_message_gateway_driver(
                        envelope.plugin_id, current_entry, route_key, protocol=protocol
                    )
                    if not self._is_gateway_registration_current(
                        envelope.plugin_id,
                        current_entry.name,
                        expected_registration,
                        current_entry,
                        was_running,
                    ):
                        await self._unregister_message_gateway_driver(envelope.plugin_id, current_entry.name)
                        return envelope.make_error_response(
                            ErrorCode.E_SHUTTING_DOWN.value,
                            f"插件 {envelope.plugin_id} 消息网关 {current_entry.name} 在挂接驱动期间已卸载，已回滚驱动",
                        )
                else:
                    await self._unregister_message_gateway_driver(envelope.plugin_id, current_entry.name)
                    if not self._is_gateway_registration_current(
                        envelope.plugin_id,
                        current_entry.name,
                        expected_registration,
                        current_entry,
                        was_running,
                    ):
                        return envelope.make_error_response(
                            ErrorCode.E_SHUTTING_DOWN.value,
                            f"插件 {envelope.plugin_id} 消息网关 {current_entry.name} 注册状态已变更",
                        )

                runtime_state, route_key_dict = self._apply_message_gateway_state(
                    plugin_id=envelope.plugin_id,
                    gateway_entry=current_entry,
                    payload=payload,
                )
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        response = MessageGatewayStateUpdateResultPayload(
            accepted=True,
            ready=runtime_state.ready,
            route_key=route_key_dict,
        )
        return envelope.make_response(payload=response.model_dump())

    async def _handle_route_message(self, envelope: Envelope) -> Envelope:
        """处理消息网关上报的外部入站消息。

        Args:
            envelope: RPC 请求信封。

        Returns:
            Envelope: 注入结果响应。
        """

        received_at = datetime.now()
        try:
            payload = RouteMessagePayload.model_validate(envelope.payload)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        gateway_entry = self._resolve_message_gateway_entry(envelope.plugin_id, payload.gateway_name)
        if gateway_entry is None or not bool(gateway_entry.supports_receive):
            return envelope.make_error_response(
                ErrorCode.E_METHOD_NOT_ALLOWED.value,
                f"插件 {envelope.plugin_id} 未声明可接收的消息网关 {payload.gateway_name}",
            )

        runtime_state = self._message_gateway_states.get(envelope.plugin_id, {}).get(
            gateway_entry.name,
            _MessageGatewayRuntimeState(),
        )
        if not runtime_state.ready:
            return envelope.make_error_response(
                ErrorCode.E_BACK_PRESSURE.value,
                f"消息网关 {gateway_entry.full_name} 尚未就绪，不能注入外部消息",
            )

        try:
            route_key = self._build_inbound_route_key(
                gateway_entry=gateway_entry,
                runtime_state=runtime_state,
                message=payload.message,
                route_metadata=payload.route_metadata,
            )
            policy_result = self._evaluate_inbound_adapter_policy(
                envelope.plugin_id,
                gateway_entry,
                route_key,
                payload.message,
            )
            if policy_result.get("configured") and not policy_result.get("allowed"):
                response = ReceiveExternalMessageResultPayload(
                    accepted=False,
                    route_key={
                        "platform": route_key.platform,
                        "account_id": route_key.account_id,
                        "scope": route_key.scope,
                        "policy": policy_result,
                    },
                )
                return envelope.make_response(payload=response.model_dump())
            # 身份发现仅由网关就绪声明完成，入站消息不会新增机器人账号。
            payload.message["account_id"] = route_key.account_id
            payload.message["scope"] = route_key.scope
            session_message = PluginMessageUtils._build_session_message_from_dict(payload.message)
            session_message.received_at = received_at
            self._attach_inbound_route_metadata(session_message, route_key, payload.route_metadata)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        platform_io_manager = get_platform_io_manager()
        inbound = InboundMessageEnvelope(
            route_key=route_key,
            driver_id=self._build_message_gateway_driver_id(envelope.plugin_id, gateway_entry.name),
            driver_kind=DriverKind.PLUGIN,
            external_message_id=payload.external_message_id or str(payload.message.get("message_id") or "") or None,
            dedupe_key=payload.dedupe_key or None,
            session_message=session_message,
            received_at=received_at,
            payload=payload.message,
            metadata={
                "plugin_id": envelope.plugin_id,
                "gateway_name": gateway_entry.name,
                **payload.route_metadata,
                "protocol": runtime_state.metadata.get("protocol", gateway_entry.protocol),
            },
        )
        try:
            accepted = await platform_io_manager.accept_inbound(inbound)
        except InboundBusyError as exc:
            return envelope.make_error_response(ErrorCode.E_BACK_PRESSURE.value, str(exc))
        response = ReceiveExternalMessageResultPayload(
            accepted=accepted,
            route_key={
                "platform": route_key.platform,
                "account_id": route_key.account_id,
                "scope": route_key.scope,
            },
        )
        return envelope.make_response(payload=response.model_dump())

    async def _handle_startup_progress(self, envelope: Envelope) -> Envelope:
        """整轮完成前发布逐插件结果；最终 ready 后不接受迟到的进度覆盖。"""
        payload = RunnerStartupProgressPayload.model_validate(envelope.payload)
        if not self._running or self._runner_ready_events.is_set() or self._startup_failure_reason:
            return envelope.make_response(payload={"accepted": False})
        self._runner_load_result = payload.completed_result()
        self._startup_pending_plugins = set(payload.loading_plugins)
        self._usage_loaded_plugin_ids = set(payload.loaded_plugins)
        self._notify_status_changed()
        return envelope.make_response(payload={"accepted": True})

    async def _handle_runner_ready(self, envelope: Envelope) -> Envelope:
        """处理 Runner 就绪通知。

        Args:
            envelope: RPC 请求信封。

        Returns:
            Envelope: RPC 响应信封。
        """
        try:
            payload = RunnerReadyPayload.model_validate(envelope.payload)
        except Exception as exc:
            return envelope.make_error_response(ErrorCode.E_BAD_PAYLOAD.value, str(exc))

        if not self._running or self._startup_failure_reason:
            return envelope.make_response(payload={"accepted": False})
        self._runner_load_result = payload
        self._usage_loaded_plugin_ids = set(payload.loaded_plugins)
        if payload.failed_plugins:
            failed_details = [
                f"{plugin_id}: {payload.failed_plugin_reasons.get(plugin_id, '未知原因')}"
                for plugin_id in payload.failed_plugins
            ]
            self._logger.error(f"插件注册失败: {'; '.join(failed_details)}")
        self._logger.debug(
            "Runner 插件初始化完成: "
            f"loaded={len(payload.loaded_plugins)} failed={len(payload.failed_plugins)} inactive={len(payload.inactive_plugins)}"
        )
        self._runner_ready_events.set()
        self._startup_started_at = None
        self._startup_pending_plugins.clear()
        self._notify_status_changed()
        return envelope.make_response(payload={"accepted": True})

    def _build_runner_environment(self) -> Dict[str, str]:
        """构建拉起 Runner 所需的环境变量。

        Returns:
            Dict[str, str]: 传递给 Runner 进程的环境变量映射。
        """
        return {
            ENV_BLOCKED_PLUGIN_REASONS: json.dumps(self._blocked_plugin_reasons, ensure_ascii=False),
            ENV_EXTERNAL_PLUGIN_IDS: json.dumps(self._external_available_plugins, ensure_ascii=False),
            ENV_FORCE_PLUGIN_COMPATIBILITY: build_force_plugin_compatibility_env(
                is_force_plugin_compatibility_enabled()
            ),
            ENV_HOST_VERSION: self._host_version,
            ENV_HOST_PID: str(os.getpid()),
            ENV_IPC_ADDRESS: self._transport.get_address(),
            ENV_PLUGIN_DIRS: os.pathsep.join(str(path) for path in self._plugin_dirs),
            ENV_PLUGIN_TYPE_FILTER: self._plugin_type_filter,
            ENV_RUNNER_GROUP: self._group_name,
            ENV_SESSION_TOKEN: self._rpc_server.session_token,
            ENV_TRUSTED_PLUGIN_DIRS: os.pathsep.join(str(path) for path in self._trusted_plugin_dirs),
        }

    async def _spawn_runner(self) -> None:
        """拉起 Runner 子进程。"""
        if self._runner_process is not None and self._runner_process.returncode is None:
            self._logger.warning("Runner 已在运行，跳过重复拉起")
            return

        self._clear_runner_state()

        env = os.environ.copy()
        env.update(self._build_runner_environment())
        local_sdk_pythonpath = build_pythonpath_with_local_sdk(env)
        if local_sdk_pythonpath is not None:
            env["PYTHONPATH"] = local_sdk_pythonpath
            self._logger.info(f"Runner 将优先使用本地插件 SDK: {env.get(ENV_LOCAL_PLUGIN_SDK_PATH)}")

        spawn_started_at = time.monotonic()
        self._logger.info("开始拉起 Runner 子进程")
        self._runner_process = await asyncio.create_subprocess_exec(
            python_executable(),
            "-m",
            "src.plugin_runtime.runner.runner_main",
            env=python_environment(env),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

        if self._runner_process.stderr is not None:
            self._stderr_drain_task = asyncio.create_task(
                self._drain_runner_stderr(self._runner_process.stderr),
                name="PluginRunnerSupervisor.stderr",
            )

        self._logger.info(
            f"Runner 已拉起，pid={self._runner_process.pid} "
            f"耗时={time.monotonic() - spawn_started_at:.3f}s returncode={self._runner_process.returncode}"
        )

    async def _drain_runner_stderr(self, stream: asyncio.StreamReader) -> None:
        """持续排空 Runner 的 stderr。

        Args:
            stream: Runner 的 stderr 流。
        """
        try:
            while True:
                line = await stream.readline()
                if not line:
                    return
                if message := line.decode("utf-8", errors="replace").rstrip():
                    self._logger.warning(f"[runner-stderr] {message}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._logger.warning(f"排空 Runner stderr 失败: {exc}")

    async def _shutdown_runner(self, reason: str = "normal") -> None:
        """优雅关闭 Runner 子进程。

        Args:
            reason: 关停原因。
        """
        self._usage_loaded_plugin_ids.clear()
        self._notify_status_changed()
        process = self._runner_process
        if process is None:
            return

        shutdown_requested = is_shutdown_requested()
        drain_timeout_ms = 1500 if shutdown_requested else ShutdownPayload().drain_timeout_ms
        terminate_timeout_sec = 2.0 if shutdown_requested else 5.0
        kill_timeout_sec = 1.0 if shutdown_requested else 5.0
        payload = ShutdownPayload(reason=reason, drain_timeout_ms=drain_timeout_ms)
        self._logger.debug(f"准备关闭 Runner: reason={reason}")

        if process.returncode is None and self._rpc_server.is_connected:
            try:
                await self._rpc_server.send_request(
                    "plugin.prepare_shutdown",
                    payload=payload.model_dump(),
                    timeout_ms=payload.drain_timeout_ms,
                )
            except Exception as exc:
                self._logger.warning(f"Runner prepare_shutdown 请求失败: reason={reason} error={exc}")
                await self._write_debug_event(
                    "host_prepare_shutdown_failed",
                    {
                        "reason": reason,
                        "error": str(exc),
                        "pending_requests": self._rpc_server.get_pending_request_snapshot(),
                    },
                )
            try:
                await self._rpc_server.send_request(
                    "plugin.shutdown",
                    payload=payload.model_dump(),
                    timeout_ms=payload.drain_timeout_ms,
                )
            except Exception as exc:
                self._logger.warning(f"Runner shutdown 请求失败: reason={reason} error={exc}")
                await self._write_debug_event(
                    "host_shutdown_failed",
                    {
                        "reason": reason,
                        "error": str(exc),
                        "pending_requests": self._rpc_server.get_pending_request_snapshot(),
                    },
                )

        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=max(payload.drain_timeout_ms / 1000.0, 1.0))
            except asyncio.TimeoutError:
                self._logger.warning("Runner 优雅退出超时，尝试 terminate")
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=terminate_timeout_sec)
                except asyncio.TimeoutError:
                    self._logger.warning("Runner terminate 超时，尝试 kill")
                    process.kill()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=kill_timeout_sec)
                    except asyncio.TimeoutError as exc:
                        raise RuntimeError(f"Runner 退出未确认: pid={process.pid} reason={reason}") from exc

        self._logger.info(f"Runner 退出: pid={process.pid} returncode={process.returncode} reason={reason}")

        if self._stderr_drain_task is not None:
            # 已退出进程的 stderr 可能仍有缓冲；立即 cancel 会丢失最关键的异常堆栈。
            try:
                await asyncio.wait_for(self._stderr_drain_task, timeout=1.0)
            except asyncio.TimeoutError:
                self._logger.warning("Runner 已退出，但等待 stderr 排空超时")
            finally:
                self._stderr_drain_task = None

        await self._unregister_all_message_gateway_drivers()
        self._clear_runner_state()
        self._runner_process = None

    async def _health_check_loop(self) -> None:
        """周期性检查 Runner 健康状态，并在必要时重启。"""
        timeout_ms = max(int(self._health_interval * 1000), 1000)

        while self._running:
            try:
                await asyncio.sleep(self._health_interval)
            except asyncio.CancelledError:
                return

            if not self._running:
                return
            if is_shutdown_requested():
                return

            process = self._runner_process
            if process is None or process.returncode is not None:
                reason = "runner_process_exited" if process is not None else "runner_process_missing"
                restarted = await self._restart_runner(reason=reason)
                if not restarted:
                    if self._should_keep_health_loop_after_restart_failure():
                        continue
                    return
                continue

            try:
                health = await self._request_runner_health(timeout_ms)
                restart_reason: Optional[str] = None
                if not health.healthy:
                    restart_reason = "health_check_unhealthy"
                else:
                    await self._recover_missing_plugins(health.loaded_plugins)
                if restart_reason is not None:
                    restarted = await self._restart_runner(reason=restart_reason)
                    if not restarted:
                        if self._should_keep_health_loop_after_restart_failure():
                            continue
                        return
            except asyncio.CancelledError:
                return
            except (RPCError, Exception) as exc:
                self._logger.warning(f"Runner 健康检查失败: {exc}")
                await self._write_debug_event(
                    "host_health_check_failed",
                    {
                        "reason": "health_check_failed",
                        "error": str(exc),
                        "pending_requests": self._rpc_server.get_pending_request_snapshot(),
                    },
                )
                restarted = await self._restart_runner(reason="health_check_failed")
                if not restarted:
                    if self._should_keep_health_loop_after_restart_failure():
                        continue
                    return

    async def _request_runner_health(self, timeout_ms: int) -> HealthPayload:
        """请求 Runner 健康状态，并对宿主失速造成的超时做一次快速复核。

        Host 事件循环被同步任务阻塞时，RPC 响应处理和超时回调会在恢复后竞争
        调度。首次超时后立即复核，可以区分瞬时的宿主失速与持续的 Runner 故障，
        避免直接误杀仍然存活的 Runner。

        Args:
            timeout_ms: 首次健康检查的超时时间，单位毫秒。

        Returns:
            HealthPayload: Runner 返回的健康状态。
        """
        try:
            response = await self._rpc_server.send_request("plugin.health", timeout_ms=timeout_ms)
        except RPCError as exc:
            if exc.code is not ErrorCode.E_TIMEOUT:
                raise

            retry_timeout_ms = min(timeout_ms, 5000)
            self._logger.warning(
                "Runner 健康检查超时，使用 %sms 快速复核以排除 Host 事件循环失速",
                retry_timeout_ms,
            )
            response = await self._rpc_server.send_request("plugin.health", timeout_ms=retry_timeout_ms)

        return HealthPayload.model_validate(response.payload)

    def _should_keep_health_loop_after_restart_failure(self) -> bool:
        """判断重启失败后健康检查循环是否应继续等待下一次尝试。"""
        if not self._running or is_shutdown_requested():
            return False
        if self._runner_process is not None and self._runner_process.returncode is None:
            # 进程已恢复，插件级失败交给健康检查单独重试。
            return True
        if self._restart_count >= self._max_restart_attempts:
            return False
        self._logger.warning(
            "Runner 本次重启未成功，将等待下一轮健康检查继续尝试: attempts=%s/%s",
            self._restart_count,
            self._max_restart_attempts,
        )
        return True

    def _get_missing_recovery_plugins(self, loaded_plugin_ids: List[str]) -> List[str]:
        """同时核对 Runner 加载结果与 Host 注册事实。"""
        restored_plugins = set(loaded_plugin_ids) & set(self.get_loaded_plugin_ids())
        return sorted(self._plugin_recovery_targets - restored_plugins)

    def _validate_plugin_recovery(self, payload: RunnerReadyPayload) -> bool:
        """初始化完成不代表恢复成功；主动禁用的插件不应自动恢复。"""
        self._plugin_recovery_targets.difference_update(payload.explicitly_disabled_plugins)
        missing_plugins = self._get_missing_recovery_plugins(payload.loaded_plugins)
        if missing_plugins:
            failure_details = "; ".join(
                f"{plugin_id}: {payload.failed_plugin_reasons.get(plugin_id, '未完成加载或注册')}"
                for plugin_id in missing_plugins
            )
            self._logger.warning(f"Runner 进程已恢复，原有插件仍待恢复: {failure_details}")
            return False
        return True

    async def _recover_missing_plugins(self, loaded_plugin_ids: List[str]) -> None:
        """按插件分别计数，只恢复缺失项；达到上限也保留正常插件与健康监督。"""
        missing_plugins = set(self._get_missing_recovery_plugins(loaded_plugin_ids))
        self._plugin_recovery_targets.intersection_update(missing_plugins)
        for plugin_id in list(self._plugin_recovery_attempts):
            if plugin_id not in missing_plugins:
                del self._plugin_recovery_attempts[plugin_id]
        retry_plugins = sorted(
            plugin_id
            for plugin_id in missing_plugins
            if self._plugin_recovery_attempts.get(plugin_id, 0) < self._max_restart_attempts
        )
        if not retry_plugins or not self._running or is_shutdown_requested():
            return

        for plugin_id in retry_plugins:
            self._plugin_recovery_attempts[plugin_id] = self._plugin_recovery_attempts.get(plugin_id, 0) + 1
        try:
            response = await self._rpc_server.send_request(
                "plugin.recover",
                payload=ReloadPluginsPayload(
                    plugin_ids=retry_plugins,
                    reason="automatic_recovery",
                    external_available_plugins=self._external_available_plugins,
                ).model_dump(),
                timeout_ms=max(int(self._runner_spawn_timeout * 1000), 10000),
            )
            result = ReloadPluginsResultPayload.model_validate(response.payload)
            self._apply_plugin_reload_result(
                reloaded_plugins=result.reloaded_plugins,
                inactive_plugins=result.inactive_plugins,
                explicitly_disabled_plugins=result.explicitly_disabled_plugins,
                failed_plugins=result.failed_plugins,
            )
        except Exception as exc:
            # 插件恢复 RPC 失败不直接认定进程故障，下一轮健康检查负责判断。
            if isinstance(exc, RPCError) and exc.code is ErrorCode.E_RELOAD_IN_PROGRESS:
                # 被已有重载任务拒绝时并未尝试加载，不消耗插件的恢复预算。
                for plugin_id in retry_plugins:
                    if plugin_id in self._plugin_recovery_attempts:
                        self._plugin_recovery_attempts[plugin_id] -= 1
                return
            self._logger.error(f"插件自动恢复请求失败: {exc}", exc_info=True)

        remaining = set(self._get_missing_recovery_plugins(self._runner_load_result.loaded_plugins))
        self._plugin_recovery_targets.intersection_update(remaining)
        for plugin_id in retry_plugins:
            if not self._running or is_shutdown_requested():
                return
            if plugin_id not in self._plugin_recovery_targets:
                self._plugin_recovery_attempts.pop(plugin_id, None)
                self._logger.info(f"插件自动恢复完成或已主动禁用: {plugin_id}")
            elif self._plugin_recovery_attempts[plugin_id] >= self._max_restart_attempts:
                self._logger.error(f"插件 {plugin_id} 自动恢复次数已达上限，停止重试；其他插件继续运行")
            else:
                self._logger.warning(f"插件 {plugin_id} 尚未恢复，将在下一轮健康检查重试")

    async def _restart_runner(self, reason: str) -> bool:
        """在 Runner 异常时执行整进程级重启。

        Args:
            reason: 触发重启的原因。

        Returns:
            bool: 是否重启成功。
        """
        if not self._running:
            return False
        if is_shutdown_requested():
            self._logger.info(f"已进入关停流程，跳过 Runner 自动重启: reason={reason}")
            return False

        if self._restart_count >= self._max_restart_attempts:
            self._logger.error(f"Runner 自动重启次数已达上限，停止重启并清理状态。reason={reason}")
            try:
                await self._shutdown_runner(reason=f"restart_budget_exhausted:{reason}")
            except Exception as exc:
                self._logger.error(f"重启上限收尾关闭 Runner 失败: {exc}", exc_info=True)
            await self._unregister_all_message_gateway_drivers()
            self._clear_runner_state()
            self._startup_failure_reason = f"Runner 自动重启次数已达上限: {reason}"
            self._notify_status_changed()
            return False

        self._plugin_recovery_targets.update(
            set(self.get_loaded_plugin_ids()) & set(self._runner_load_result.loaded_plugins)
        )

        self._restart_count += 1
        self._logger.warning(f"准备重启 Runner，第 {self._restart_count} 次，reason={reason}")

        try:
            await self._shutdown_runner(reason=reason)
        except Exception as exc:
            await self._unregister_all_message_gateway_drivers()
            self._clear_runner_state()
            self._startup_failure_reason = f"{type(exc).__name__}: {exc}"
            self._notify_status_changed()
            self._logger.error(f"关闭旧 Runner 失败，终止本轮重启: {exc}", exc_info=True)
            return False

        if not self._running or is_shutdown_requested():
            self._logger.info(f"关停流程已开始，取消 Runner 重启: reason={reason}")
            return False

        try:
            await self._spawn_runner()
            await self._wait_for_runner_connection(timeout_sec=self._runner_spawn_timeout)
            if not self._running or is_shutdown_requested():
                await self._shutdown_runner(reason="restart_cancelled")
                return False
            payload = await self._wait_for_runner_ready()
            if not self._running or is_shutdown_requested():
                await self._shutdown_runner(reason="restart_cancelled")
                return False
            recovered = self._validate_plugin_recovery(payload)
        except Exception as exc:
            try:
                await self._shutdown_runner(reason="restart_failed")
            except Exception as shutdown_exc:
                self._logger.error(f"Runner 重启失败后清理异常: {shutdown_exc}", exc_info=True)
                await self._unregister_all_message_gateway_drivers()
                self._clear_runner_state()
            self._startup_failure_reason = f"{type(exc).__name__}: {exc}"
            self._notify_status_changed()
            self._logger.error(f"Runner 重启失败: {exc}", exc_info=True)
            return False

        self._restart_count = 0
        if recovered:
            self._plugin_recovery_targets.clear()
            self._plugin_recovery_attempts.clear()
            self._logger.info("Runner 及原有插件已恢复")
        return recovered

    def _clear_runner_state(self) -> None:
        """清理单轮 Runner 注册状态，保留尚未完成的插件恢复目标。"""
        owned_plugin_ids: Set[str] = (
            set(self._registered_plugins.keys())
            | set(self._usage_loaded_plugin_ids)
            | set(self._runner_load_result.loaded_plugins)
            | set(self._runner_load_result.failed_plugins)
            | set(self._message_gateway_states.keys())
        )
        get_plugin_circuit_breaker().reset_plugins(owned_plugin_ids)
        if any(registration.llm_providers for registration in self._registered_plugins.values()):
            from src.llm_models.model_client.base_client import client_registry

            for plugin_id, registration in list(self._registered_plugins.items()):
                if registration.llm_providers:
                    client_registry.unregister_plugin_providers(plugin_id)
        self._authorization.clear()
        self._api_registry.clear()
        self._component_registry.clear()
        self._registered_plugins.clear()
        self._usage_loaded_plugin_ids.clear()
        self._builtin_tool_blocks.clear()
        self._message_gateway_states.clear()
        self._prune_gateway_locks()
        self.runtime_status_badges.clear()
        self._runner_ready_events = asyncio.Event()
        self._runner_load_result = RunnerReadyPayload()
        self._startup_pending_plugins.clear()
        self._startup_started_at = None
        self._startup_failure_reason = ""
        self._notify_status_changed()
        self._rpc_server.clear_handshake_state()

    def _get_runner_startup_failure_reason(self) -> Optional[str]:
        """获取 Runner 在启动阶段已经暴露出的失败原因。

        Returns:
            Optional[str]: 若已检测到失败则返回失败原因，否则返回 ``None``。
        """
        if handshake_reason := self._rpc_server.last_handshake_rejection_reason:
            return f"握手被拒绝: {handshake_reason}"

        process = self._runner_process
        if process is None:
            return "Runner 进程不存在"

        if process.returncode is not None:
            return f"Runner 进程已退出，退出码 {process.returncode}"

        return None


PluginSupervisor = PluginRunnerSupervisor
