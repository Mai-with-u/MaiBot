"""定义 Platform IO 传输驱动的基础抽象协议。"""

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Dict, Optional

from src.platform_io.types import DeliveryReceipt, DriverDescriptor, RouteKey

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage


class PlatformIODriver(ABC):
    """定义所有 Platform IO 驱动都必须实现的最小契约。

    当前实现故意保持接口很小，让中间层可以先落地，再逐步把 legacy
    与 plugin 路径的真实收发能力迁入这套协议之下。
    """

    def __init__(self, descriptor: DriverDescriptor) -> None:
        """使用驱动描述对象初始化驱动。

        Args:
            descriptor: 注册到 Broker 中的静态驱动元数据。
        """
        self._descriptor = descriptor

    @property
    def descriptor(self) -> DriverDescriptor:
        """返回当前驱动的描述对象。

        Returns:
            DriverDescriptor: 当前驱动实例对应的描述对象。
        """
        return self._descriptor

    @property
    def driver_id(self) -> str:
        """返回驱动标识。

        Returns:
            str: 当前驱动的唯一 ID。
        """
        return self._descriptor.driver_id

    async def start(self) -> None:
        """启动驱动生命周期。

        子类后续若需要初始化逻辑，可以覆盖这个钩子。
        """
        return None

    async def stop(self) -> None:
        """停止驱动生命周期。

        子类后续若需要清理逻辑，可以覆盖这个钩子。
        """
        return None

    @abstractmethod
    async def send_message(
        self,
        message: "SessionMessage",
        route_key: RouteKey,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DeliveryReceipt:
        """通过具体驱动发送一条消息。

        Args:
            message: 要投递的内部会话消息。
            route_key: Broker 为本次投递选中的路由键。
            metadata: 本次出站投递可选的 Broker 侧元数据。

        Returns:
            DeliveryReceipt: 规范化后的投递结果。
        """
