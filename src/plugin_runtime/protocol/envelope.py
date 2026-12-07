"""RPC Envelope 消息模型。

定义 Host 与 Runner 之间所有 RPC 消息的统一信封格式。
使用 Pydantic 进行 Schema 定义与校验。
"""

from enum import Enum
from typing import Any, Dict, List, Literal, Optional

import logging as stdlib_logging
import time

from pydantic import BaseModel, Field, field_validator, model_validator

from src.plugin_runtime.desktop_pet_buttons import DesktopPetButton
from src.plugin_runtime.provider_formats import ProviderFormats
from src.plugin_runtime.webui_schema import WebUIExtension


# ====== 协议常量 ======
PROTOCOL_VERSION = "1.0.0"
# 建议的 SDK 版本范围（Host 握手时超出范围仅警告，不拒绝连接）
MIN_SDK_VERSION = "1.0.0"
MAX_SDK_VERSION = "2.99.99"


# ====== 消息类型 ======
class MessageType(str, Enum):
    """RPC 消息类型"""

    REQUEST = "request"
    RESPONSE = "response"
    BROADCAST = "broadcast"


class ConfigReloadScope(str, Enum):
    """配置热重载范围。"""

    SELF = "self"
    BOT = "bot"
    MODEL = "model"


# ====== 请求 ID 生成器 ======
class RequestIdGenerator:
    """单调递增 int64 请求 ID 生成器。"""

    def __init__(self, start: int = 1) -> None:
        """初始化请求 ID 生成器。

        Args:
            start: 起始请求 ID。
        """
        self._counter = start

    async def next(self) -> int:
        """返回下一个请求 ID。

        Returns:
            int: 下一个可用的请求 ID。
        """

        current = self._counter
        self._counter += 1
        return current


# ====== Envelope 模型 ======
class Envelope(BaseModel):
    """RPC 统一消息封装。

    所有 Host <-> Runner 消息均封装为此格式。
    序列化流程：Envelope -> .model_dump() -> MsgPack encode
    反序列化流程：MsgPack decode -> Envelope.model_validate(data)
    """

    protocol_version: str = Field(default=PROTOCOL_VERSION, description="协议版本")
    """协议版本"""
    request_id: int = Field(strict=True, description="单调递增请求 ID")
    """单调递增请求 ID"""
    message_type: MessageType = Field(description="消息类型")
    """消息类型"""
    method: str = Field(default="", description="RPC 方法名")
    """RPC 方法名"""
    plugin_id: str = Field(default="", description="目标插件 ID")
    """目标插件 ID"""
    timestamp_ms: int = Field(
        default_factory=lambda: int(time.time() * 1000),
        strict=True,
        description="发送时间戳 (ms)",
    )
    """发送时间戳 (ms)"""
    timeout_ms: int = Field(default=30000, strict=True, description="相对超时 (ms)")
    """相对超时 (ms)"""
    payload: Dict[str, Any] = Field(default_factory=dict, description="业务数据")
    """业务数据"""
    error: Optional[Dict[str, Any]] = Field(default=None, description="错误信息 (仅 response)")
    """错误信息 (仅 response)"""

    def is_request(self) -> bool:
        """判断当前信封是否为请求消息。

        Returns:
            bool: 当前消息类型是否为 ``REQUEST``。
        """

        return self.message_type == MessageType.REQUEST

    def is_response(self) -> bool:
        """判断当前信封是否为响应消息。

        Returns:
            bool: 当前消息类型是否为 ``RESPONSE``。
        """

        return self.message_type == MessageType.RESPONSE

    def is_broadcast(self) -> bool:
        """判断当前信封是否为广播消息。

        Returns:
            bool: 当前消息类型是否为 ``BROADCAST``。
        """

        return self.message_type == MessageType.BROADCAST

    def make_response(
        self, payload: Optional[Dict[str, Any]] = None, error: Optional[Dict[str, Any]] = None
    ) -> "Envelope":
        """基于当前请求创建对应的响应信封。

        Args:
            payload: 响应业务载荷。
            error: 响应错误信息。

        Returns:
            Envelope: 对应的响应信封。
        """
        return Envelope(
            protocol_version=self.protocol_version,
            request_id=self.request_id,
            message_type=MessageType.RESPONSE,
            method=self.method,
            plugin_id=self.plugin_id,
            payload=payload or {},
            error=error,
        )

    def make_error_response(self, code: str, message: str = "", details: Optional[Dict[str, Any]] = None) -> "Envelope":
        """基于当前请求创建错误响应。

        Args:
            code: 错误码。
            message: 错误描述。
            details: 详细错误信息。

        Returns:
            Envelope: 错误响应信封。
        """
        return self.make_response(
            error={
                "code": code,
                "message": message,
                "details": details or {},
            }
        )


# ====== 握手请求与响应 ======
class HelloPayload(BaseModel):
    """runner.hello 握手请求 payload"""

    runner_id: str = Field(description="Runner 进程唯一标识")
    """Runner 进程唯一标识"""
    sdk_version: str = Field(description="SDK 版本号")
    """SDK 版本号"""
    session_token: str = Field(description="一次性会话令牌")
    """一次性会话令牌"""


class HelloResponsePayload(BaseModel):
    """runner.hello 握手响应 payload"""

    accepted: bool = Field(description="是否接受连接")
    """是否接受连接"""
    host_version: str = Field(default="", description="Host 版本号")
    """Host 版本号"""
    reason: str = Field(default="", description="拒绝原因 (若 accepted=False)")
    """拒绝原因 (若 `accepted`=`False`)"""


# ====== 组件注册消息 ======
ComponentChatScope = Literal["all", "group", "private"]


class ComponentDeclaration(BaseModel):
    """单个组件声明"""

    name: str = Field(description="组件名称")
    """组件名称"""
    component_type: str = Field(
        description="组件类型：COMMAND/TOOL/EVENT_HANDLER/HOOK_HANDLER/MESSAGE_GATEWAY/HOME_CARD/REPLY_EXTENSION"
    )
    """组件协议类型，包括随 reply 注册参数与消息处理器的 REPLY_EXTENSION。"""
    plugin_id: str = Field(description="所属插件 ID")
    """所属插件 ID"""
    platforms: List[str] = Field(default_factory=list, description="适用平台，空列表表示不限平台")
    chat_scope: ComponentChatScope = Field(default="all", description="组件适用聊天类型：all/group/private")
    """组件适用聊天类型。"""
    allowed_session: List[str] = Field(default_factory=list, description="允许暴露该组件的会话 ID 或平台作用域 ID")
    """允许暴露该组件的具体会话。空列表表示不限制。"""
    metadata: Dict[str, Any] = Field(default_factory=dict, description="组件元数据")
    """组件元数据"""

    @field_validator("platforms", mode="before")
    @classmethod
    def normalize_platforms(cls, value: Any) -> List[str]:
        if value is None:
            return []
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError("platforms 必须是非空平台名称字符串或字符串列表")
        return list(dict.fromkeys(item.strip().lower() for item in value))

    @field_validator("chat_scope", mode="before")
    @classmethod
    def normalize_chat_scope(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("allowed_session", mode="before")
    @classmethod
    def normalize_allowed_session(cls, value: Any) -> List[str]:
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError("allowed_session 必须是非空会话标识的字符串列表")
        return list(dict.fromkeys(item.strip() for item in value))


class LLMProviderDeclaration(BaseModel):
    """单个 LLM Provider 声明。"""

    formats: ProviderFormats = Field(default_factory=ProviderFormats)

    client_type: str = Field(description="客户端类型标识，对应模型配置中的 api_providers[].client_type")
    """客户端类型标识。"""
    name: str = Field(default="", description="Provider 展示名称")
    """Provider 展示名称。"""
    description: str = Field(default="", description="Provider 描述")
    """Provider 描述。"""
    version: str = Field(default="1.0.0", description="Provider 实现版本")
    """Provider 实现版本。"""
    metadata: Dict[str, Any] = Field(default_factory=dict, description="Provider 元数据")
    """Provider 元数据。"""


class RegisterPluginPayload(BaseModel):
    """插件组件注册请求载荷。

    该模型同时用于 ``plugin.register_components`` 与兼容旧命名的
    ``plugin.register_plugin`` 请求。
    """

    plugin_id: str = Field(description="插件 ID")
    """插件 ID"""
    display_name: str = Field(default="", description="插件清单中的可读名称")
    webui: Optional[WebUIExtension] = None
    """可选的声明式 WebUI 扩展，随插件注册和卸载同步。"""
    plugin_version: str = Field(default="1.0.0", description="插件版本")
    """插件版本"""
    plugin_type: str = Field(default="extension", description="插件类型")
    """插件类型"""
    components: List[ComponentDeclaration] = Field(default_factory=list, description="组件列表")
    """组件列表"""
    llm_providers: List[LLMProviderDeclaration] = Field(default_factory=list, description="LLM Provider 声明列表")
    """LLM Provider 声明列表。"""
    capabilities_required: List[str] = Field(default_factory=list, description="所需能力列表")
    """所需能力列表"""
    dependencies: List[str] = Field(default_factory=list, description="插件级依赖插件 ID 列表")
    """插件级依赖插件 ID 列表"""
    config_reload_subscriptions: List[str] = Field(default_factory=list, description="订阅的全局配置热重载范围")
    """订阅的全局配置热重载范围"""
    default_config: Dict[str, Any] = Field(default_factory=dict, description="插件默认配置")
    """插件默认配置"""
    config_schema: Dict[str, Any] = Field(default_factory=dict, description="插件配置 Schema")
    """插件配置 Schema"""
    config_error: str = Field(default="", description="配置错误；非空时仅加载配置管理，不启用业务")
    desktop_pet_buttons: List[DesktopPetButton] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_desktop_pet_buttons(self) -> "RegisterPluginPayload":
        ids = [button.id for button in self.desktop_pet_buttons]
        if len(ids) != len(set(ids)):
            raise ValueError("桌宠按钮 ID 重复")
        if self.config_error and self.desktop_pet_buttons:
            raise ValueError("配置错误的插件不能注册桌宠按钮")
        return self


class RegisterPluginResultPayload(BaseModel):
    """plugin.register_components 响应，accepted 必须由 Host 明确给出。"""

    accepted: bool = Field(strict=True, description="Host 是否接受本次插件注册")
    reason: Optional[str] = Field(default=None, description="拒绝注册时的具体原因")


class BootstrapPluginPayload(BaseModel):
    """plugin.bootstrap 请求 payload"""

    plugin_id: str = Field(description="插件 ID")
    """插件 ID"""
    plugin_version: str = Field(default="1.0.0", description="插件版本")
    """插件版本"""
    plugin_type: str = Field(default="extension", description="插件类型")
    """插件类型"""
    capabilities_required: List[str] = Field(default_factory=list, description="所需能力列表")
    """所需能力列表"""


# ====== 插件调用请求和响应 ======
class InvokePayload(BaseModel):
    """plugin.invoke.* 请求 payload"""

    component_name: str = Field(description="要调用的组件名称")
    """要调用的组件名称"""
    args: Dict[str, Any] = Field(default_factory=dict, description="调用参数")
    """调用参数"""


class InvokeResultPayload(BaseModel):
    """plugin.invoke.* 响应 payload"""

    success: bool = Field(description="是否成功")
    """是否成功"""
    result: Any = Field(default=None, description="返回值")
    """返回值"""


class LLMProviderInvokePayload(BaseModel):
    """plugin.invoke_llm_provider 请求 payload。"""

    client_type: str = Field(description="目标 LLM Provider 客户端类型")
    """目标 LLM Provider 客户端类型。"""
    operation: str = Field(description="请求操作类型")
    """请求操作类型，如 response、embedding、audio_transcription。"""
    request: Dict[str, Any] = Field(default_factory=dict, description="已序列化的 LLM 请求")
    """已序列化的 LLM 请求。"""


# ====== 能力调用消息 ======
class CapabilityRequestPayload(BaseModel):
    """cap.* 请求 payload（插件 -> Host 能力调用）"""

    capability: str = Field(description="能力名称，如 send.text, db.query")
    """能力名称，如 send.text, db.query"""
    args: Dict[str, Any] = Field(default_factory=dict, description="调用参数")
    """调用参数"""


class CapabilityResponsePayload(BaseModel):
    """cap.* 响应 payload"""

    success: bool = Field(description="是否成功")
    """是否成功"""
    result: Any = Field(default=None, description="返回值")
    """返回值"""


# ====== 健康检查 ======
class HealthPayload(BaseModel):
    """plugin.health 响应 payload"""

    healthy: bool = Field(description="是否健康")
    """是否健康"""
    loaded_plugins: List[str] = Field(default_factory=list, description="已加载的插件列表")
    """已加载的插件列表"""
    uptime_ms: int = Field(default=0, description="运行时长 (ms)")
    """运行时长 (ms)"""


class RunnerReadyPayload(BaseModel):
    """runner.ready 请求 payload"""

    loaded_plugins: List[str] = Field(default_factory=list, description="已完成初始化的插件列表")
    """已完成初始化的插件列表"""
    failed_plugins: List[str] = Field(default_factory=list, description="初始化失败的插件列表")
    """初始化失败的插件列表"""
    failed_plugin_reasons: Dict[str, str] = Field(default_factory=dict, description="初始化失败的插件及原因")
    """初始化失败的插件及原因"""
    inactive_plugins: List[str] = Field(default_factory=list, description="当前因禁用或依赖不可用而未激活的插件列表")
    """当前因禁用或依赖不可用而未激活的插件列表"""
    explicitly_disabled_plugins: List[str] = Field(
        default_factory=list, description="仅因插件自身配置禁用而未激活的插件列表"
    )
    """仅因插件自身配置禁用而未激活的插件列表，不包含依赖阻塞"""


class RunnerStartupProgressPayload(RunnerReadyPayload):
    """runner.startup_progress 广播：本轮已完成结果和仍在等待的插件。"""

    loading_plugins: List[str] = Field(default_factory=list, description="尚未完成初始化的插件列表")

    def completed_result(self) -> RunnerReadyPayload:
        """提取已完成的插件结果，进度和最终就绪使用同一份结果结构。"""
        return RunnerReadyPayload(
            loaded_plugins=self.loaded_plugins,
            failed_plugins=self.failed_plugins,
            failed_plugin_reasons=self.failed_plugin_reasons,
            inactive_plugins=self.inactive_plugins,
            explicitly_disabled_plugins=self.explicitly_disabled_plugins,
        )


# ====== 配置更新 ======
class ConfigUpdatedPayload(BaseModel):
    """plugin.config_updated 事件 payload"""

    plugin_id: str = Field(description="插件 ID")
    """插件 ID"""
    config_scope: ConfigReloadScope = Field(description="配置变更范围")
    """配置变更范围"""
    config_version: str = Field(description="新配置版本")
    """新配置版本"""
    config_data: Dict[str, Any] = Field(default_factory=dict, description="配置内容")
    """配置内容"""


class ValidatePluginConfigPayload(BaseModel):
    """plugin.validate_config 请求 payload。"""

    config_data: Dict[str, Any] = Field(default_factory=dict, description="待校验的配置内容")
    """待校验的配置内容"""


class InspectPluginConfigPayload(BaseModel):
    """plugin.inspect_config 请求 payload。"""

    config_data: Dict[str, Any] = Field(default_factory=dict, description="可选的配置内容")
    """可选的配置内容"""
    use_provided_config: bool = Field(default=False, description="是否优先使用请求中携带的配置内容")
    """是否优先使用请求中携带的配置内容"""


class InspectPluginConfigResultPayload(BaseModel):
    """plugin.inspect_config 响应 payload。"""

    success: bool = Field(description="是否解析成功")
    """是否解析成功"""
    config_error: str = Field(default="", description="配置解析或校验的具体错误")
    default_config: Dict[str, Any] = Field(default_factory=dict, description="插件默认配置")
    """插件默认配置"""
    config_schema: Dict[str, Any] = Field(default_factory=dict, description="插件配置 Schema")
    """插件配置 Schema"""
    normalized_config: Dict[str, Any] = Field(default_factory=dict, description="归一化后的配置内容")
    """归一化后的配置内容"""
    changed: bool = Field(default=False, description="是否在归一化过程中自动补齐或修正了配置")
    """是否在归一化过程中自动补齐或修正了配置"""
    enabled: bool = Field(default=True, description="插件在当前配置下是否应被视为启用")
    """插件在当前配置下是否应被视为启用"""


class ValidatePluginConfigResultPayload(BaseModel):
    """plugin.validate_config 响应 payload。"""

    success: bool = Field(description="是否校验成功")
    """是否校验成功"""
    normalized_config: Dict[str, Any] = Field(default_factory=dict, description="校验后的规范化配置")
    """校验后的规范化配置"""
    changed: bool = Field(default=False, description="是否在校验过程中自动补齐或归一化")
    """是否在校验过程中自动补齐或归一化"""


# ====== 关停 ======
class ShutdownPayload(BaseModel):
    """plugin.shutdown / plugin.prepare_shutdown payload"""

    reason: str = Field(default="normal", description="关停原因")
    """关停原因"""
    drain_timeout_ms: int = Field(default=5000, description="排空超时 (ms)")
    """排空超时 (ms)"""


class UnregisterPluginPayload(BaseModel):
    """插件注销请求载荷。"""

    plugin_id: str = Field(description="插件 ID")
    """插件 ID"""
    reason: str = Field(default="manual", description="注销原因")
    """注销原因"""


class UnloadPluginsPayload(BaseModel):
    """批量卸载插件请求载荷。"""

    plugin_ids: List[str] = Field(default_factory=list, description="目标插件 ID 列表")
    """目标插件 ID 列表"""
    reason: str = Field(default="manual", description="卸载原因")
    """卸载原因"""


class UnloadPluginsResultPayload(BaseModel):
    """批量卸载插件结果载荷。"""

    success: bool = Field(description="请求的插件是否全部卸载成功")
    """请求的插件是否全部卸载成功"""
    requested_plugin_ids: List[str] = Field(default_factory=list, description="请求卸载的插件 ID")
    """请求卸载的插件 ID"""
    unloaded_plugins: List[str] = Field(default_factory=list, description="已卸载的插件 ID")
    """已卸载的插件 ID"""
    failed_plugins: Dict[str, str] = Field(default_factory=dict, description="卸载失败原因")
    """卸载失败原因"""


class ReloadPluginPayload(BaseModel):
    """插件重载请求载荷。"""

    plugin_id: str = Field(description="目标插件 ID")
    """目标插件 ID"""
    reason: str = Field(default="manual", description="重载原因")
    """重载原因"""
    external_available_plugins: Dict[str, str] = Field(
        default_factory=dict,
        description="可视为已满足的外部依赖插件版本映射",
    )
    """可视为已满足的外部依赖插件版本映射"""


class ReloadPluginsPayload(BaseModel):
    """批量插件重载请求载荷。"""

    plugin_ids: List[str] = Field(default_factory=list, description="目标插件 ID 列表")
    """目标插件 ID 列表"""
    reason: str = Field(default="manual", description="重载原因")
    """重载原因"""
    external_available_plugins: Dict[str, str] = Field(
        default_factory=dict,
        description="可视为已满足的外部依赖插件版本映射",
    )
    """可视为已满足的外部依赖插件版本映射"""


class ReloadPluginResultPayload(BaseModel):
    """插件重载结果载荷。"""

    success: bool = Field(description="是否重载成功")
    """是否重载成功"""
    requested_plugin_id: str = Field(description="请求重载的插件 ID")
    """请求重载的插件 ID"""
    reloaded_plugins: List[str] = Field(default_factory=list, description="成功完成重载的插件列表")
    """成功完成重载的插件列表"""
    unloaded_plugins: List[str] = Field(default_factory=list, description="本次已卸载的插件列表")
    """本次已卸载的插件列表"""
    inactive_plugins: List[str] = Field(default_factory=list, description="本次处于未激活状态的插件列表")
    """本次处于未激活状态的插件列表"""
    explicitly_disabled_plugins: List[str] = Field(
        default_factory=list, description="仅因插件自身配置禁用而未激活的插件列表"
    )
    """仅因插件自身配置禁用而未激活的插件列表，不包含依赖阻塞"""
    failed_plugins: Dict[str, str] = Field(default_factory=dict, description="重载失败的插件及原因")
    """重载失败的插件及原因"""


class ReloadPluginsResultPayload(BaseModel):
    """批量插件重载结果载荷。"""

    success: bool = Field(description="是否重载成功")
    """是否重载成功"""
    requested_plugin_ids: List[str] = Field(default_factory=list, description="请求重载的插件 ID 列表")
    """请求重载的插件 ID 列表"""
    reloaded_plugins: List[str] = Field(default_factory=list, description="成功完成重载的插件列表")
    """成功完成重载的插件列表"""
    unloaded_plugins: List[str] = Field(default_factory=list, description="本次已卸载的插件列表")
    """本次已卸载的插件列表"""
    inactive_plugins: List[str] = Field(default_factory=list, description="本次处于未激活状态的插件列表")
    """本次处于未激活状态的插件列表"""
    explicitly_disabled_plugins: List[str] = Field(
        default_factory=list, description="仅因插件自身配置禁用而未激活的插件列表"
    )
    """仅因插件自身配置禁用而未激活的插件列表，不包含依赖阻塞"""
    failed_plugins: Dict[str, str] = Field(default_factory=dict, description="重载失败的插件及原因")
    """重载失败的插件及原因"""


class MessageGatewayStateUpdatePayload(BaseModel):
    """消息网关运行时状态更新载荷。"""

    gateway_name: str = Field(description="消息网关组件名称")
    """消息网关组件名称"""
    ready: bool = Field(description="当前链路是否已经就绪")
    """当前链路是否已经就绪"""
    platform: str = Field(default="", description="当前链路负责的平台名称")
    """当前链路负责的平台名称"""
    account_id: str = Field(default="", description="当前链路对应的账号 ID 或 self_id")
    """当前链路对应的账号 ID 或 self_id"""
    scope: str = Field(default="", description="当前链路对应的可选路由作用域")
    """当前链路对应的可选路由作用域"""
    metadata: Dict[str, Any] = Field(default_factory=dict, description="可选的运行时状态元数据")
    """可选的运行时状态元数据"""


class MessageGatewayStateUpdateResultPayload(BaseModel):
    """消息网关运行时状态更新结果载荷。"""

    accepted: bool = Field(description="Host 是否接受了本次状态更新")
    """Host 是否接受了本次状态更新"""
    ready: bool = Field(description="Host 记录的当前就绪状态")
    """Host 记录的当前就绪状态"""
    route_key: Dict[str, Any] = Field(default_factory=dict, description="当前生效的路由键")
    """当前生效的路由键"""


class RouteMessagePayload(BaseModel):
    """消息网关向 Host 路由外部消息的请求载荷。"""

    gateway_name: str = Field(description="接收消息的网关组件名称")
    """接收消息的网关组件名称"""
    message: Dict[str, Any] = Field(description="符合 MessageDict 结构的标准消息字典")
    """符合 MessageDict 结构的标准消息字典"""
    route_metadata: Dict[str, Any] = Field(default_factory=dict, description="可选的路由辅助元数据")
    """可选的路由辅助元数据"""
    external_message_id: str = Field(default="", description="可选的外部平台消息 ID")
    """可选的外部平台消息 ID"""
    dedupe_key: str = Field(default="", description="可选的显式去重键")
    """可选的显式去重键"""


class ReceiveExternalMessageResultPayload(BaseModel):
    """外部消息注入结果载荷。"""

    accepted: bool = Field(description="Host 是否接受了本次消息注入")
    """Host 是否接受了本次消息注入"""
    route_key: Dict[str, Any] = Field(default_factory=dict, description="本次消息使用的归一路由键")
    """本次消息使用的归一路由键"""


RegisterPluginPayload.model_rebuild()


# ====== 日志传输 ======


class LogEntry(BaseModel):
    """单条日志记录（Runner → Host 传输格式）"""

    timestamp_ms: int = Field(description="日志时间戳，Unix epoch 毫秒")
    """日志时间戳，Unix epoch 毫秒"""
    level: int = Field(description="stdlib logging 整数级别：10=DEBUG, 20=INFO, 30=WARNING, 40=ERROR, 50=CRITICAL")
    """stdlib logging 整数级别：10=DEBUG, 20=INFO, 30=WARNING, 40=ERROR, 50=CRITICAL"""
    logger_name: str = Field(description="Logger 名称，如 plugin.my_plugin.submodule")
    """Logger 名称，如 plugin.my_plugin.submodule"""
    message: str = Field(description="经 Formatter 格式化后的完整日志消息（含 exc_info 文本）")
    """经 Formatter 格式化后的完整日志消息（含 exc_info 文本）"""
    exception_text: str = Field(
        default="",
        description="原始异常摘要（exc_text），供结构化消费；已嵌入 message 中",
    )
    """原始异常摘要（exc_text），供结构化消费；已嵌入 message 中"""
    log_color_in_hex: Optional[str] = Field(default=None, description="日志颜色的十六进制字符串（如 #RRGGBB）")

    @property
    def levelname(self) -> str:
        """返回对应的 stdlib logging 级别名称（如 'INFO'）。"""
        return stdlib_logging.getLevelName(self.level)


class LogBatchPayload(BaseModel):
    """runner.log_batch 事件 payload：Runner 端向 Host 批量推送日志记录"""

    entries: List[LogEntry] = Field(description="本批次日志记录列表，按时间升序排列")
    """本批次日志记录列表，按时间升序排列"""
