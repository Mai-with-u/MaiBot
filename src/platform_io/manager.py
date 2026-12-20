"""提供 Platform IO 层的中心 Broker 管理器。"""

from contextvars import copy_context
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Dict, List, Optional, Sequence, Set, Tuple

import asyncio

from src.common.logger import get_logger
from src.core.local_operator import LOCAL_PLATFORM_BOT_IDS
from src.platform_io.drivers.base import PlatformIODriver

from .adapter_policy import AdapterIdentity, AdapterPolicyResult, get_adapter_policy_manager
from .dedupe import InboundDelivery, MessageDeduplicator, current_delivery
from .registry import DriverRegistry
from .route_key_factory import RouteKeyFactory
from .routing import RouteTable
from .types import (
    DeliveryBatch,
    DeliveryReceipt,
    DeliveryStatus,
    DriverKind,
    InboundMessageEnvelope,
    RouteBinding,
    RouteKey,
)

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage

logger = get_logger("platform_io.manager")

InboundDispatcher = Callable[[InboundMessageEnvelope], Coroutine[Any, Any, None]]


class InboundBusyError(RuntimeError):
    """入站消息尚未完成接收，驱动应保留进度并稍后重投。"""


class PlatformIOManager:
    """统一协调平台消息 IO 的路由、去重与状态跟踪。

    与旧实现不同，这个管理器不再负责“多条链路谁该接管平台”的裁决，
    只维护发送表和接收表两张轻量路由表：

    - 发送时：解析所有命中的发送绑定，逐条检查适配器名单并投递允许的链路。
    - 接收时：只校验当前驱动是否已登记为可接收链路，然后全部放行给上层。
    - 去重时：仅对单条链路做技术性重放抑制，不做跨链路语义去重。
    """

    def __init__(self, *, max_inbound_tasks: int = 64) -> None:
        """初始化 Broker 管理器及其内存状态。"""
        if max_inbound_tasks < 1:
            raise ValueError("max_inbound_tasks 必须大于 0")
        self._driver_registry = DriverRegistry()
        self._send_route_table = RouteTable()
        self._receive_route_table = RouteTable()
        self._legacy_send_drivers: Dict[str, PlatformIODriver] = {}
        self._legacy_drivers_synced = False
        self._reload_callback_registered = False
        self._deduplicator = MessageDeduplicator()
        self._in_flight_sends: Set[Tuple[str, str]] = set()
        self._inbound_dispatcher: Optional[InboundDispatcher] = None
        self._max_inbound_tasks = max_inbound_tasks
        self._inbound_dispatch_tasks: Dict[asyncio.Task[None], InboundDelivery] = {}
        self._inbound_pending_keys: Dict[str, InboundDelivery] = {}
        self._stopping = False
        self._started = False

    @property
    def is_started(self) -> bool:
        """返回 Broker 当前是否已进入运行态。

        Returns:
            bool: 若 Broker 已启动则返回 ``True``。
        """
        return self._started

    async def start(self) -> None:
        """启动 Broker，并依次启动当前已注册的全部驱动。

        Raises:
            Exception: 当某个驱动启动失败时，异常会继续上抛；已成功启动的驱动
                会被自动回滚停止。
        """
        if self._started:
            return

        started_drivers: List[PlatformIODriver] = []
        try:
            for driver in self._driver_registry.list():
                await driver.start()
                started_drivers.append(driver)
        except Exception:
            for driver in reversed(started_drivers):
                try:
                    await driver.stop()
                except Exception:
                    logger.exception(f"回滚驱动停止失败: driver_id={driver.driver_id}")
            raise

        self._started = True
        self._stopping = False

    async def ensure_send_pipeline_ready(self) -> None:
        """确保出站发送管线已准备就绪。

        仅在启动准备或配置热重载时同步 legacy fallback driver，避免每次出站重复重建驱动集合。
        send service 应只调用这一层准备入口，而不是自行判断旧链或插件链。
        """
        self._register_config_reload_callback()
        if not self._legacy_drivers_synced:
            await self._sync_legacy_send_drivers()
        if not self._started:
            await self.start()

    async def stop(self) -> None:
        """停止 Broker，并按逆序停止全部已注册驱动。

        停止完成后，会同步清空仅对当前运行周期有效的去重缓存和出站跟踪状态，
        避免下一次启动时继续沿用上一个运行周期的瞬时内存数据。

        Raises:
            RuntimeError: 当一个或多个驱动停止失败时抛出汇总异常。
        """
        from .avatar import avatar_service

        self._stopping = True
        try:
            stop_errors: List[str] = []
            drivers = self._driver_registry.list() if self._started else []
            for driver in reversed(drivers):
                try:
                    await driver.stop()
                except Exception as exc:
                    stop_errors.append(f"{driver.driver_id}: {exc}")
                    logger.exception(f"驱动停止失败: driver_id={driver.driver_id}")

            self._started = False
            self._legacy_drivers_synced = False
            self._unregister_config_reload_callback()
            if self._inbound_dispatch_tasks:
                for task in list(self._inbound_dispatch_tasks):
                    task.cancel()
                await asyncio.gather(*self._inbound_dispatch_tasks, return_exceptions=True)
            self._deduplicator.clear()
            self._in_flight_sends.clear()
            if stop_errors:
                raise RuntimeError(f"部分驱动停止失败: {'; '.join(stop_errors)}")
        finally:
            await avatar_service.aclose()

    async def add_driver(self, driver: PlatformIODriver) -> None:
        """向运行中的 Broker 注册并启动一个驱动。

        如果 Broker 尚未启动，则该方法等价于 ``register_driver()``。

        Args:
            driver: 要添加的驱动实例。

        Raises:
            Exception: 当驱动启动失败时，注册会自动回滚，异常继续上抛。
        """
        self._register_driver_internal(driver)
        if not self._started:
            return

        try:
            await driver.start()
        except Exception:
            self._unregister_driver_internal(driver.driver_id)
            raise

    async def remove_driver(self, driver_id: str) -> Optional[PlatformIODriver]:
        """从运行中的 Broker 停止并移除一个驱动。

        如果 Broker 尚未启动，则该方法等价于 ``unregister_driver()``。

        Args:
            driver_id: 要移除的驱动 ID。

        Returns:
            Optional[PlatformIODriver]: 若驱动存在，则返回被移除的驱动实例。

        Raises:
            Exception: 当 Broker 运行中且驱动停止失败时，异常会继续上抛。
        """
        if not self._started:
            return self.unregister_driver(driver_id)

        driver = self._driver_registry.get(driver_id)
        if driver is None:
            return None

        await driver.stop()
        return self._unregister_driver_internal(driver_id)

    @property
    def driver_registry(self) -> DriverRegistry:
        """返回管理器持有的驱动注册表。

        Returns:
            DriverRegistry: 用于保存全部已注册驱动的注册表。
        """
        return self._driver_registry

    @property
    def send_route_table(self) -> RouteTable:
        """返回发送路由表。"""

        return self._send_route_table

    @property
    def receive_route_table(self) -> RouteTable:
        """返回接收路由表。"""

        return self._receive_route_table

    @property
    def deduplicator(self) -> MessageDeduplicator:
        """返回管理器持有的入站去重器。

        Returns:
            MessageDeduplicator: 用于抑制重复入站的去重器。
        """
        return self._deduplicator

    def set_inbound_dispatcher(self, dispatcher: InboundDispatcher) -> None:
        """设置统一的入站分发回调。

        Args:
            dispatcher: 接收已通过 Broker 审核的入站封装，并继续送入
                Core 下一处理阶段的异步回调。
        """

        self._inbound_dispatcher = dispatcher

    def clear_inbound_dispatcher(self) -> None:
        """清除当前的入站分发回调。"""
        self._inbound_dispatcher = None

    @property
    def has_inbound_dispatcher(self) -> bool:
        """返回当前是否已经配置入站分发回调。

        Returns:
            bool: 若已经配置入站分发回调则返回 ``True``。
        """
        return self._inbound_dispatcher is not None

    def register_driver(self, driver: PlatformIODriver) -> None:
        """注册驱动，并把它的入站回调挂到 Broker。

        Args:
            driver: 要注册的驱动实例。

        Raises:
            RuntimeError: 当 Broker 已经处于运行态时抛出。此时应改用
                ``add_driver()`` 以保证驱动生命周期和注册状态一致。
        """
        if self._started:
            raise RuntimeError("Broker 运行中不允许直接 register_driver，请改用 add_driver()")

        self._register_driver_internal(driver)

    def _register_driver_internal(self, driver: PlatformIODriver) -> None:
        """执行不带运行态限制的内部驱动注册。

        Args:
            driver: 要注册的驱动实例。
        """
        self._driver_registry.register(driver)

    def unregister_driver(self, driver_id: str) -> Optional[PlatformIODriver]:
        """从 Broker 注销一个驱动。

        Args:
            driver_id: 要移除的驱动 ID。

        Returns:
            Optional[PlatformIODriver]: 若驱动存在，则返回被移除的驱动实例。

        Raises:
            RuntimeError: 当 Broker 已经处于运行态时抛出。此时应改用
                ``remove_driver()``，避免驱动停止与路由解绑脱节。
        """
        if self._started:
            raise RuntimeError("Broker 运行中不允许直接 unregister_driver，请改用 remove_driver()")

        return self._unregister_driver_internal(driver_id)

    def _unregister_driver_internal(self, driver_id: str) -> Optional[PlatformIODriver]:
        """执行不带运行态限制的内部驱动注销。

        Args:
            driver_id: 要移除的驱动 ID。

        Returns:
            Optional[PlatformIODriver]: 若驱动存在，则返回被移除的驱动实例。
        """
        removed_driver = self._driver_registry.unregister(driver_id)
        if removed_driver is None:
            return None

        self._send_route_table.remove_bindings_by_driver(driver_id)
        self._receive_route_table.remove_bindings_by_driver(driver_id)
        self._legacy_send_drivers = {
            platform: driver
            for platform, driver in self._legacy_send_drivers.items()
            if driver.driver_id != driver_id
        }
        return removed_driver

    def _register_config_reload_callback(self) -> None:
        """注册 bot 配置热重载回调以同步 legacy fallback driver。"""
        if self._reload_callback_registered:
            return
        from src.config.config import config_manager

        config_manager.register_reload_callback(self._on_config_reload, sections=("bot",))
        self._reload_callback_registered = True

    def _unregister_config_reload_callback(self) -> None:
        """注销 bot 配置热重载回调。"""
        if not self._reload_callback_registered:
            return
        from src.config.config import config_manager

        config_manager.unregister_reload_callback(self._on_config_reload)
        self._reload_callback_registered = False

    async def _on_config_reload(self, changed_scopes: Optional[Sequence[str]] = None) -> None:
        """在 bot 配置热重载后重新同步 legacy fallback driver。"""
        normalized_scopes = {str(scope).strip().lower() for scope in changed_scopes or ("bot",)}
        if "bot" not in normalized_scopes:
            return
        await self._sync_legacy_send_drivers()

    async def _sync_legacy_send_drivers(self) -> None:
        """根据当前配置同步 legacy fallback driver。"""
        from src.chat.utils.utils import get_configured_bot_accounts
        from src.platform_io.drivers.legacy_driver import LegacyPlatformDriver
        from src.services.bot_account_service import WEBUI_BOT_USER_ID

        desired_accounts = {
            platform: account_id
            for platform, account_id in get_configured_bot_accounts().items()
            if platform not in LOCAL_PLATFORM_BOT_IDS
        }
        # WebUI 不依赖外部适配器配置，但仍通过 legacy driver 进入其 WebSocket 广播链路。
        desired_accounts["webui"] = WEBUI_BOT_USER_ID
        desired_accounts["internal"] = WEBUI_BOT_USER_ID
        desired_platforms = set(desired_accounts.keys())
        current_platforms = set(self._legacy_send_drivers.keys())

        for platform in sorted(current_platforms - desired_platforms):
            await self._remove_legacy_send_driver(platform)

        for platform, account_id in desired_accounts.items():
            existing_driver = self._legacy_send_drivers.get(platform)
            if existing_driver is not None and existing_driver.descriptor.account_id == account_id:
                continue

            if existing_driver is not None:
                await self._remove_legacy_send_driver(platform)

            driver = LegacyPlatformDriver(
                driver_id=f"legacy.send.{platform}",
                platform=platform,
                account_id=account_id,
            )
            if self._started:
                await self.add_driver(driver)
            else:
                self.register_driver(driver)
            self._legacy_send_drivers[platform] = driver
        self._legacy_drivers_synced = True

    async def _remove_legacy_send_driver(self, platform: str) -> None:
        """移除指定平台的 legacy fallback driver。

        Args:
            platform: 要移除的目标平台。
        """
        driver = self._legacy_send_drivers.get(platform)
        if driver is None:
            return

        if self._started:
            await self.remove_driver(driver.driver_id)
        else:
            self.unregister_driver(driver.driver_id)
        self._legacy_send_drivers.pop(platform, None)

    def bind_send_route(self, binding: RouteBinding) -> None:
        """为某个路由键绑定发送驱动。

        Args:
            binding: 要保存的路由绑定。

        Raises:
            ValueError: 当绑定引用了不存在的驱动，或者绑定与驱动描述不一致时抛出。
        """
        driver = self._driver_registry.get(binding.driver_id)
        if driver is None:
            raise ValueError(f"驱动 {binding.driver_id} 未注册，无法绑定路由")

        self._validate_binding_against_driver(binding, driver)
        self._send_route_table.bind(binding)

    def bind_receive_route(self, binding: RouteBinding) -> None:
        """为某个路由键绑定接收驱动。

        Args:
            binding: 要保存的路由绑定。

        Raises:
            ValueError: 当绑定引用了不存在的驱动，或者绑定与驱动描述不一致时抛出。
        """
        driver = self._driver_registry.get(binding.driver_id)
        if driver is None:
            raise ValueError(f"驱动 {binding.driver_id} 未注册，无法绑定路由")

        self._validate_binding_against_driver(binding, driver)
        self._receive_route_table.bind(binding)

    def unbind_send_route(self, route_key: RouteKey, driver_id: Optional[str] = None) -> None:
        """移除发送路由绑定。

        Args:
            route_key: 要移除绑定的路由键。
            driver_id: 可选的特定驱动 ID。
        """

        self._send_route_table.unbind(route_key, driver_id)

    def unbind_receive_route(self, route_key: RouteKey, driver_id: Optional[str] = None) -> None:
        """移除接收路由绑定。

        Args:
            route_key: 要移除绑定的路由键。
            driver_id: 可选的特定驱动 ID。
        """

        self._receive_route_table.unbind(route_key, driver_id)

    def resolve_drivers(self, route_key: RouteKey) -> List[PlatformIODriver]:
        """解析某个路由键当前命中的全部发送驱动。

        Args:
            route_key: 要解析的路由键。

        Returns:
            List[PlatformIODriver]: 当前命中的全部发送驱动。
        """

        if route_key.rejected:
            return []

        drivers: List[PlatformIODriver] = []
        seen_driver_ids: set[str] = set()
        for binding in self._send_route_table.resolve_bindings(route_key):
            driver = self._driver_registry.get(binding.driver_id)
            if driver is not None and driver.driver_id not in seen_driver_ids:
                drivers.append(driver)
                seen_driver_ids.add(driver.driver_id)

        # 精确路由绑定始终优先；legacy 只在没有任何显式驱动时作为平台级后备。
        if drivers:
            return drivers

        # 已指定明确 account_id 但缺少 scope 时，若该账号在发送表下仅绑定了唯一作用域，直接命中该驱动。
        if route_key.account_id is not None and route_key.scope is None:
            scoped_bindings = [
                binding
                for binding in self._send_route_table.list_bindings()
                if binding.route_key.platform == route_key.platform
                and binding.route_key.account_id == route_key.account_id
                and self._driver_registry.get(binding.driver_id) is not None
            ]
            distinct_scopes = {binding.route_key.scope for binding in scoped_bindings}
            if len(distinct_scopes) == 1:
                for binding in scoped_bindings:
                    driver = self._driver_registry.get(binding.driver_id)
                    if driver is not None and driver.driver_id not in seen_driver_ids:
                        drivers.append(driver)
                        seen_driver_ids.add(driver.driver_id)
                return drivers
            if len(distinct_scopes) > 1:
                logger.warning(
                    f"平台 {route_key.platform} 的账号 {route_key.account_id} 存在多个作用域发送路由，"
                    f"缺少明确 scope 时拒绝猜测: scopes={sorted(str(item or '') for item in distinct_scopes)}"
                )
                return []

        platform_bindings: List[RouteBinding] = []
        distinct_routes: set[RouteKey] = set()
        if route_key.account_id is None:
            platform_bindings = [
                binding
                for binding in self._send_route_table.list_bindings()
                if binding.route_key.platform == route_key.platform
                and (route_key.scope is None or binding.route_key.scope == route_key.scope)
                and self._driver_registry.get(binding.driver_id) is not None
            ]
            distinct_routes = {binding.route_key for binding in platform_bindings}
            if len(distinct_routes) > 1:
                logger.warning(
                    f"平台 {route_key.platform} 存在多个账号或作用域发送路由，缺少 account_id 时拒绝猜测: "
                    f"route={route_key}"
                )
                return []
            # 主动出站消息缺少 account_id 时，若该平台（及可选 scope）仅存在唯一发送路由，优先于 legacy 使用。
            if len(distinct_routes) == 1:
                for binding in platform_bindings:
                    driver = self._driver_registry.get(binding.driver_id)
                    if driver is not None and driver.driver_id not in seen_driver_ids:
                        drivers.append(driver)
                        seen_driver_ids.add(driver.driver_id)
                return drivers

        fallback_driver = self._legacy_send_drivers.get(route_key.platform)
        if fallback_driver is not None:
            descriptor = fallback_driver.descriptor
            account_matches = descriptor.account_id is None or route_key.account_id in (None, descriptor.account_id)
            scope_matches = descriptor.scope is None or route_key.scope in (None, descriptor.scope)
            if account_matches and scope_matches and fallback_driver.driver_id not in seen_driver_ids:
                drivers.append(fallback_driver)
                return drivers

        return drivers

    def resolve_outbound_route_key(self, message: "SessionMessage") -> RouteKey:
        """解析出站消息路由键；缺少归属时优先从唯一真实会话回填，再尝试唯一在线插件发送路由。"""
        route_key = self.build_route_key_from_message(message)
        if route_key.account_id is not None and route_key.scope is not None:
            return route_key

        from src.chat.message_receive.chat_manager import chat_manager

        account_id = route_key.account_id
        scope = route_key.scope

        session_id = str(message.session_id or "").strip()
        if session_id:
            session = chat_manager.get_session_by_session_id(session_id)
            if session is not None and session.platform == route_key.platform:
                session_account = str(session.account_id or "").strip() or None
                session_scope = str(session.scope or "").strip() or None
                if account_id is None and session_account is not None:
                    account_id = session_account
                if scope is None and session_scope is not None and (
                    account_id is None or session_account in (None, account_id)
                ):
                    scope = session_scope

        if account_id is None or scope is None:
            group_info = message.message_info.group_info
            additional_config = message.message_info.additional_config or {}
            if group_info is not None and str(group_info.group_id or "").strip():
                is_group = True
                target_id = str(group_info.group_id).strip()
            elif target_group := str(additional_config.get("platform_io_target_group_id") or "").strip():
                is_group = True
                target_id = target_group
            else:
                is_group = False
                target_id = str(additional_config.get("platform_io_target_user_id") or "").strip()

            account_id, scope, ambiguous = chat_manager.resolve_unique_outbound_route(
                platform=route_key.platform,
                target_id=target_id,
                is_group=is_group,
                account_id=account_id,
                scope=scope,
            )
            if ambiguous:
                chat_type = "group" if is_group else "private"
                logger.warning(
                    f"目标 {route_key.platform}:{chat_type}:{target_id} 存在多个聊天流归属，"
                    "缺少 account_id 时拒绝猜测出站路由"
                )
                return RouteKey(platform=route_key.platform, account_id=None, scope=scope, rejected=True)

        # 若仍缺少归属，优先对齐唯一在线插件发送网关，避免被旧版备用 legacy 驱动遮蔽。
        if account_id is None or scope is None:
            plugin_routes = {
                binding.route_key
                for binding in self._send_route_table.list_bindings()
                if binding.route_key.platform == route_key.platform
                and (account_id is None or binding.route_key.account_id == account_id)
                and (scope is None or binding.route_key.scope == scope)
                and (driver := self._driver_registry.get(binding.driver_id)) is not None
                and driver.descriptor.kind == DriverKind.PLUGIN
            }
            if len(plugin_routes) == 1:
                unique_plugin_route = next(iter(plugin_routes))
                account_id = account_id or unique_plugin_route.account_id
                scope = scope if scope is not None else unique_plugin_route.scope

        resolved = RouteKey(platform=route_key.platform, account_id=account_id, scope=scope)
        if not message.account_id and resolved.account_id:
            message.account_id = resolved.account_id
        if not message.scope and resolved.scope:
            message.scope = resolved.scope
        return resolved

    @staticmethod
    def build_route_key_from_message(message: "SessionMessage") -> RouteKey:
        """根据 ``SessionMessage`` 构造路由键。

        Args:
            message: 内部会话消息对象。

        Returns:
            RouteKey: 由消息内容提取出的规范化路由键。
        """
        return RouteKeyFactory.from_session_message(message)

    async def accept_inbound(self, envelope: InboundMessageEnvelope) -> bool:
        """处理一条由驱动上报的入站封装。

        Args:
            envelope: 由传输驱动产出的入站封装。

        Returns:
            bool: 消息已入库、已交给命令执行器或已正常处理时返回 ``True``，
            重复投递已确认的消息时返回 ``False``。两种结果均可推进接收进度。

        Raises:
            InboundBusyError: 暂时无法接收或在确认前分发失败，需保留进度。
        """

        # 在后台分发和媒体处理之前记录；RPC 入口已计时的消息沿用同一时刻。
        if envelope.received_at is None:
            envelope.received_at = datetime.now()
        if envelope.session_message is not None:
            envelope.session_message.received_at = envelope.received_at

        if self._stopping:
            raise InboundBusyError("Platform IO 正在停止")
        if self._inbound_dispatcher is None:
            raise InboundBusyError("入站分发器尚未就绪")
        if not self._receive_route_table.has_binding_for_driver(envelope.route_key, envelope.driver_id):
            raise InboundBusyError(f"接收路由尚未就绪: route={envelope.route_key} driver={envelope.driver_id}")

        dedupe_key = self._build_inbound_dedupe_key(envelope)
        if dedupe_key is not None:
            pending = self._inbound_pending_keys.get(dedupe_key)
            if pending is not None:
                # RPC 超时后重投可能与旧事务重叠。旧事务失败时两次投递都不能确认。
                await self._wait_for_inbound(pending)
                return False
            if self._deduplicator.has_seen(dedupe_key):
                return False
        if len(self._inbound_dispatch_tasks) >= self._max_inbound_tasks:
            raise InboundBusyError(f"入站任务已达到上限 {self._max_inbound_tasks}，请稍后重投")

        # 从容量检查到登记任务不让出事件循环。在途键不受已完成记录的 TTL 或容量淘汰影响。
        delivery = InboundDelivery(dedupe_key)
        context = copy_context()
        context.run(current_delivery.set, delivery)
        task = asyncio.create_task(self._inbound_dispatcher(envelope), context=context)
        self._inbound_dispatch_tasks[task] = delivery
        if dedupe_key is not None:
            self._inbound_pending_keys[dedupe_key] = delivery
        task.add_done_callback(self._handle_inbound_dispatch_done)
        await self._wait_for_inbound(delivery)
        return True

    @staticmethod
    async def _wait_for_inbound(delivery: InboundDelivery) -> None:
        """RPC 调用方取消等待不影响正在提交的事务或其他等待者。"""
        await delivery.settled.wait()
        if not delivery.consumed:
            raise InboundBusyError(f"入站消息在确认前处理失败，请稍后重投: dedupe_key={delivery.key}")

    def _handle_inbound_dispatch_done(self, task: asyncio.Task[None]) -> None:
        """回收入站后台任务，并记录业务处理异常。

        Args:
            task: 已结束的入站分发任务。
        """
        delivery = self._inbound_dispatch_tasks.pop(task)
        if not task.cancelled() and task.exception() is None:
            # 过滤、Hook 拦截等无写库路径以正常返回为终点。
            delivery.confirm()
        else:
            delivery.settled.set()
        if delivery.key is not None:
            del self._inbound_pending_keys[delivery.key]
            if delivery.consumed:
                self._deduplicator.mark_seen(delivery.key)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception(f"Platform IO 入站消息后台分发失败: dedupe_key={delivery.key} consumed={delivery.consumed}")

    async def send_message(
        self,
        message: "SessionMessage",
        route_key: RouteKey,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DeliveryBatch:
        """通过 Broker 选中的全部发送驱动广播一条消息。

        Args:
            message: 要投递的内部会话消息。
            route_key: 本次出站投递选择的路由键。
            metadata: 可选的额外 Broker 侧元数据。

        Returns:
            DeliveryBatch: 规范化后的批量出站回执。
        """
        drivers = self.resolve_drivers(route_key)
        if not drivers:
            if route_key.rejected:
                logger.warning(
                    f"Platform IO 出站路由存在歧义，已阻断投递: route={route_key} message_id={message.message_id}"
                )
            else:
                logger.warning(
                    f"Platform IO 未找到可用发送驱动，消息未投递: route={route_key} message_id={message.message_id}"
                )
            return DeliveryBatch(internal_message_id=message.message_id, route_key=route_key)

        receipts: List[DeliveryReceipt] = []
        group_info = message.message_info.group_info
        chat_type = "group" if group_info is not None else "private"
        # 出站 user_info 是机器人自身，私聊目标必须与传输层的接收者字段一致。
        additional_config = message.message_info.additional_config or {}
        target_id = (
            group_info.group_id
            if group_info is not None
            else str(additional_config.get("platform_io_target_user_id") or "").strip()
        )
        for driver in drivers:
            policy_result = await self.evaluate_target_policy(driver, route_key, chat_type, target_id)
            if not policy_result.allowed:
                logger.info(
                    f"适配器策略拒绝出站消息: driver={driver.driver_id} chat_type={chat_type} "
                    f"target_id={target_id} source={policy_result.source} reason={policy_result.reason}"
                )
                receipts.append(
                    DeliveryReceipt(
                        internal_message_id=message.message_id,
                        route_key=route_key,
                        status=DeliveryStatus.DROPPED,
                        driver_id=driver.driver_id,
                        driver_kind=driver.descriptor.kind,
                        error=f"adapter_policy: {policy_result.reason}",
                        metadata={"adapter_policy": policy_result.to_dict()},
                    )
                )
                continue
            send_key = (message.message_id, driver.driver_id)
            if send_key in self._in_flight_sends:
                receipts.append(
                    DeliveryReceipt(
                        internal_message_id=message.message_id,
                        route_key=route_key,
                        status=DeliveryStatus.FAILED,
                        driver_id=driver.driver_id,
                        driver_kind=driver.descriptor.kind,
                        error=f"消息 {message.message_id} 正在驱动 {driver.driver_id} 中发送，请勿重复提交",
                    )
                )
                continue

            self._in_flight_sends.add(send_key)
            try:
                receipt = await driver.send_message(message=message, route_key=route_key, metadata=metadata)
            except Exception as exc:
                logger.exception(
                    f"Platform IO 驱动发送消息异常: driver={driver.driver_id} "
                    f"route={route_key} message_id={message.message_id}"
                )
                detail = str(exc).strip()
                error_text = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
                receipt = DeliveryReceipt(
                    internal_message_id=message.message_id,
                    route_key=route_key,
                    status=DeliveryStatus.FAILED,
                    driver_id=driver.driver_id,
                    driver_kind=driver.descriptor.kind,
                    error=error_text,
                )
            finally:
                self._in_flight_sends.discard(send_key)
            receipts.append(receipt)

        return DeliveryBatch(
            internal_message_id=message.message_id,
            route_key=route_key,
            receipts=receipts,
        )

    async def evaluate_target_policy(
        self,
        driver: PlatformIODriver,
        route_key: RouteKey,
        chat_type: str,
        target_id: str,
    ) -> AdapterPolicyResult:
        """按实际投递驱动的完整身份检查目标，将策略文件 stat 与 TOML 变更重读下沉到工作线程。"""
        descriptor = driver.descriptor
        identity = AdapterIdentity(
            adapter_id=driver.driver_id,
            plugin_id=descriptor.plugin_id or "",
            gateway_name=str(descriptor.metadata.get("gateway_name", "")),
            platform=route_key.platform,
            account_id=route_key.account_id or descriptor.account_id,
            scope=route_key.scope or descriptor.scope,
        )
        return await get_adapter_policy_manager().evaluate_async(identity, chat_type=chat_type, target_id=target_id)

    async def is_target_allowed(self, route_key: RouteKey, *, chat_type: str, target_id: str) -> bool:
        """会话有任一允许的发送链路时可调度，各条出站链路仍须独立检查。"""
        drivers = self.resolve_drivers(route_key)
        for driver in drivers:
            result = await self.evaluate_target_policy(driver, route_key, chat_type, target_id)
            if result.allowed:
                return True
        return False

    @staticmethod
    def _build_inbound_dedupe_key(envelope: InboundMessageEnvelope) -> Optional[str]:
        """构造用于入站抑制的去重键。

        Args:
            envelope: 当前正在处理的入站封装。

        Returns:
            Optional[str]: 若可以构造稳定去重键则返回该键，否则返回 ``None``。

        Notes:
            这里仅接受上游显式提供的稳定消息身份，例如 ``dedupe_key``、
            平台侧 ``external_message_id`` 或已经完成规范化的
            ``session_message.message_id``。Broker 不再根据 ``payload`` 内容
            猜测语义去重键，避免把“短时间内两条内容刚好完全相同”的合法消息
            误判为重复入站。
        """
        raw_dedupe_key = envelope.dedupe_key or envelope.external_message_id
        if raw_dedupe_key is None and envelope.session_message is not None:
            raw_dedupe_key = envelope.session_message.message_id
        if raw_dedupe_key is None:
            return None

        normalized_dedupe_key = str(raw_dedupe_key).strip()
        if not normalized_dedupe_key:
            return None

        return f"{envelope.driver_id}:{normalized_dedupe_key}"

    @staticmethod
    def _validate_binding_against_driver(binding: RouteBinding, driver: PlatformIODriver) -> None:
        """校验路由绑定与驱动描述是否一致。

        Args:
            binding: 待校验的路由绑定。
            driver: 被绑定的驱动实例。

        Raises:
            ValueError: 当绑定类型、平台或更细粒度路由维度与驱动描述冲突时抛出。
        """
        descriptor = driver.descriptor
        if binding.driver_kind != descriptor.kind:
            raise ValueError(
                f"路由绑定的 driver_kind={binding.driver_kind} 与驱动 {driver.driver_id} 的类型 "
                f"{descriptor.kind} 不一致"
            )

        if binding.route_key.platform != descriptor.platform:
            raise ValueError(
                f"路由绑定的平台 {binding.route_key.platform} 与驱动 {driver.driver_id} 的平台 "
                f"{descriptor.platform} 不一致"
            )

        if descriptor.account_id is not None and binding.route_key.account_id not in (None, descriptor.account_id):
            raise ValueError(
                f"路由绑定的 account_id={binding.route_key.account_id} 与驱动 {driver.driver_id} 的 "
                f"account_id={descriptor.account_id} 冲突"
            )

        if descriptor.scope is not None and binding.route_key.scope not in (None, descriptor.scope):
            raise ValueError(
                f"路由绑定的 scope={binding.route_key.scope} 与驱动 {driver.driver_id} 的 "
                f"scope={descriptor.scope} 冲突"
            )


_platform_io_manager: Optional[PlatformIOManager] = None


def get_platform_io_manager() -> PlatformIOManager:
    """返回全局 ``PlatformIOManager`` 单例。

    Returns:
        PlatformIOManager: 进程级共享的 Broker 管理器实例。
    """

    global _platform_io_manager
    if _platform_io_manager is None:
        _platform_io_manager = PlatformIOManager()
    return _platform_io_manager
