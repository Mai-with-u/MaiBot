"""提供 Platform IO 的插件消息网关驱动实现。"""

from typing import TYPE_CHECKING, Any, Dict, List, Optional

import asyncio

from src.platform_io.drivers.base import PlatformIODriver
from src.platform_io.types import DeliveryReceipt, DeliveryStatus, DriverDescriptor, DriverKind, RouteKey
from src.plugin_runtime.host.component_timeout import resolve_component_rpc_timeout_ms

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage
    from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
    from src.plugin_runtime.protocol.envelope import Envelope


def _message_has_binary_media(message: "SessionMessage") -> bool:
    """图片、表情或语音带有原始字节时，序列化会做大块 Base64。"""
    from src.common.data_models.message_component_data_model import (
        EmojiComponent,
        ForwardNodeComponent,
        ImageComponent,
        VoiceComponent,
    )

    pending: List[Any] = list(message.raw_message.components)
    while pending:
        component = pending.pop()
        if isinstance(component, (ImageComponent, EmojiComponent, VoiceComponent)) and component.binary_data:
            return True
        if isinstance(component, ForwardNodeComponent):
            for node in component.forward_components:
                pending.extend(node.content)
    return False


class PluginPlatformDriver(PlatformIODriver):
    """面向插件消息网关链路的 Platform IO 驱动。"""

    def __init__(
        self,
        driver_id: str,
        platform: str,
        supervisor: "PluginRunnerSupervisor",
        component_name: str,
        *,
        supports_send: bool,
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
        plugin_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """初始化一个插件消息网关驱动。

        Args:
            driver_id: Broker 内的唯一驱动 ID。
            platform: 该消息网关负责的平台名称。
            supervisor: 持有该插件的 Supervisor。
            component_name: 出站时要调用的网关组件名称。
            supports_send: 当前驱动是否具备出站能力。
            account_id: 可选的账号 ID 或 self ID。
            scope: 可选的额外路由作用域。
            plugin_id: 拥有该实现的插件 ID。
            metadata: 可选的额外驱动元数据。
        """

        descriptor = DriverDescriptor(
            driver_id=driver_id,
            kind=DriverKind.PLUGIN,
            platform=platform,
            account_id=account_id,
            scope=scope,
            plugin_id=plugin_id,
            metadata=metadata or {},
        )
        super().__init__(descriptor)
        self._supervisor = supervisor
        self._component_name = component_name
        self._supports_send = supports_send
        self._timeout_ms = resolve_component_rpc_timeout_ms((metadata or {}).get("timeout_ms", 0))

    async def send_message(
        self,
        message: "SessionMessage",
        route_key: RouteKey,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DeliveryReceipt:
        """通过插件消息网关发送消息。

        Args:
            message: 要投递的内部会话消息。
            route_key: Broker 为本次投递选择的路由键。
            metadata: 可选的发送元数据。

        Returns:
            DeliveryReceipt: 规范化后的发送回执。
        """

        if not self._supports_send:
            return DeliveryReceipt(
                internal_message_id=message.message_id,
                route_key=route_key,
                status=DeliveryStatus.FAILED,
                driver_id=self.driver_id,
                driver_kind=self.descriptor.kind,
                error="当前消息网关仅支持接收，不支持发送",
            )

        from src.plugin_runtime.host.message_utils import PluginMessageUtils

        plugin_id = self.descriptor.plugin_id or ""
        if not plugin_id:
            return DeliveryReceipt(
                internal_message_id=message.message_id,
                route_key=route_key,
                status=DeliveryStatus.FAILED,
                driver_id=self.driver_id,
                driver_kind=self.descriptor.kind,
                error="插件消息网关驱动缺少 plugin_id",
            )

        try:
            if _message_has_binary_media(message):
                message_dict = await asyncio.to_thread(PluginMessageUtils._session_message_to_dict, message)
            else:
                message_dict = PluginMessageUtils._session_message_to_dict(message)
            from src.files.service import disk_call, get_file_service

            pending_segments = list(message_dict.get("raw_message", []))
            while pending_segments:
                segment = pending_segments.pop()
                if segment.get("type") == "forward" and isinstance(segment.get("data"), list):
                    for node in segment["data"]:
                        pending_segments.extend(node.get("content", []))
                if segment.get("type") == "file" and isinstance(segment.get("data"), dict):
                    data = segment["data"]
                    if data.get("file_ref"):
                        service = get_file_service()
                        await service.ensure(data["file_ref"], message.session_id)
                        data["url"] = await disk_call(service.download_url, data["file_ref"], message.session_id)
            response = await self._supervisor.invoke_message_gateway(
                plugin_id=plugin_id,
                component_name=self._component_name,
                args={
                    "message": message_dict,
                    "route": {
                        "platform": route_key.platform,
                        "account_id": route_key.account_id,
                        "scope": route_key.scope,
                    },
                    "metadata": metadata or {},
                },
                timeout_ms=self._timeout_ms,
            )
        except Exception as exc:
            return DeliveryReceipt(
                internal_message_id=message.message_id,
                route_key=route_key,
                status=DeliveryStatus.FAILED,
                driver_id=self.driver_id,
                driver_kind=self.descriptor.kind,
                error=str(exc),
            )

        return self._build_receipt(message.message_id, route_key, response)

    def _build_receipt(self, internal_message_id: str, route_key: RouteKey, response: "Envelope") -> DeliveryReceipt:
        """将网关调用响应归一化为出站回执。

        Args:
            internal_message_id: 内部消息 ID。
            route_key: 本次投递的路由键。
            response: Supervisor 返回的 RPC 响应对象。

        Returns:
            DeliveryReceipt: 标准化后的出站回执。
        """

        # RPC 调用成功仅表示网关已返回，还要检查网关自身的投递结果。
        payload = response.payload
        result = payload.get("result")
        error: Optional[str] = None
        external_message_id: Optional[str] = None
        metadata: Dict[str, Any] = {}
        if response.error is not None:
            error = str(response.error.get("message", "消息网关发送失败"))
        elif not payload.get("success"):
            error = str(payload.get("result", "消息网关发送失败"))
        elif result is False:
            error = "消息网关返回 False"
        elif isinstance(result, dict):
            raw_metadata = result.get("metadata")
            if isinstance(raw_metadata, dict):
                metadata = raw_metadata
            if result.get("success") is False:
                error = str(result.get("error", "消息网关发送失败"))
            else:
                external_message_id = str(result.get("external_message_id") or result.get("message_id") or "") or None
        elif isinstance(result, str):
            external_message_id = result.strip() or None

        return DeliveryReceipt(
            internal_message_id=internal_message_id,
            route_key=route_key,
            status=DeliveryStatus.FAILED if error is not None else DeliveryStatus.SENT,
            driver_id=self.driver_id,
            driver_kind=self.descriptor.kind,
            external_message_id=external_message_id,
            error=error,
            metadata=metadata,
        )
