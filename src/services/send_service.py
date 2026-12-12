"""
发送服务模块。

统一封装内部模块的出站消息发送逻辑：

1. 内部模块统一调用本模块。
2. send service 只负责构造和预处理消息。
3. 具体走插件链还是 legacy 旧链，由 Platform IO 内部统一决策。
"""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from inspect import isawaitable
from typing import Any, Dict, Iterator, List, Optional
from uuid import uuid4

import asyncio
import base64
import hashlib
import time

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.chat_manager import chat_manager as _chat_manager
from src.chat.message_receive.message import SessionMessage
from src.chat.utils.utils import calculate_typing_time, get_bot_account
from src.common.data_models.mai_message_data_model import GroupInfo, MaiMessage, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    AtComponent,
    DictComponent,
    EmojiComponent,
    FileComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)
from src.common.logger import get_logger
from src.common.utils.utils_message import MessageUtils
from src.config.config import global_config
from src.platform_io import DeliveryBatch, DriverKind, get_platform_io_manager
from src.platform_io.route_key_factory import RouteKeyFactory
from src.plugin_runtime.hook_payloads import deserialize_session_message, serialize_session_message
from src.plugin_runtime.hook_schema_utils import build_object_schema
from src.plugin_runtime.host.hook_dispatcher import (
    HookAbortedError,
    HookDispatchResult,
    query_runtime_hook_handlers,
)
from src.plugin_runtime.host.hook_spec_registry import HookSpec, HookSpecRegistry

logger = get_logger("send_service")


def register_send_service_hook_specs(registry: HookSpecRegistry) -> List[HookSpec]:
    """注册发送服务内置 Hook 规格。

    Args:
        registry: 目标 Hook 规格注册中心。

    Returns:
        List[HookSpec]: 实际注册的 Hook 规格列表。
    """

    return registry.register_hook_specs(
        [
            HookSpec(
                name="send_service.after_build_message",
                description="在出站 SessionMessage 构建完成后触发，可改写消息体或取消发送。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "待发送消息的序列化 SessionMessage。",
                        },
                        "stream_id": {
                            "type": "string",
                            "description": "目标会话 ID。",
                        },
                        "processed_plain_text": {
                            "type": "string",
                            "description": "可选的预处理纯文本内容。",
                        },
                        "typing": {
                            "type": "boolean",
                            "description": "是否模拟打字。",
                        },
                        "set_reply": {
                            "type": "boolean",
                            "description": "是否附带引用回复。",
                        },
                        "storage_message": {
                            "type": "boolean",
                            "description": "发送成功后是否写库。",
                        },
                        "show_log": {
                            "type": "boolean",
                            "description": "是否输出发送日志。",
                        },
                    },
                    required=[
                        "message",
                        "stream_id",
                        "processed_plain_text",
                        "typing",
                        "set_reply",
                        "storage_message",
                        "show_log",
                    ],
                ),
                default_timeout_ms=5000,
                allow_abort=True,
                allow_kwargs_mutation=True,
            ),
            HookSpec(
                name="send_service.before_send",
                description="在真正调用 Platform IO 发送前触发，可改写消息或取消本次发送。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "待发送消息的序列化 SessionMessage。",
                        },
                        "typing": {
                            "type": "boolean",
                            "description": "是否模拟打字。",
                        },
                        "set_reply": {
                            "type": "boolean",
                            "description": "是否附带引用回复。",
                        },
                        "reply_message_id": {
                            "type": "string",
                            "description": "被引用消息 ID。",
                        },
                        "storage_message": {
                            "type": "boolean",
                            "description": "发送成功后是否写库。",
                        },
                        "show_log": {
                            "type": "boolean",
                            "description": "是否输出发送日志。",
                        },
                    },
                    required=["message", "typing", "set_reply", "storage_message", "show_log"],
                ),
                default_timeout_ms=5000,
                allow_abort=True,
                allow_kwargs_mutation=True,
            ),
            HookSpec(
                name="send_service.after_send",
                description="在发送流程结束后触发，用于观察最终发送结果。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "本次发送消息的序列化 SessionMessage。",
                        },
                        "sent": {
                            "type": "boolean",
                            "description": "本次发送是否成功。",
                        },
                        "typing": {
                            "type": "boolean",
                            "description": "是否模拟打字。",
                        },
                        "set_reply": {
                            "type": "boolean",
                            "description": "是否附带引用回复。",
                        },
                        "reply_message_id": {
                            "type": "string",
                            "description": "被引用消息 ID。",
                        },
                        "storage_message": {
                            "type": "boolean",
                            "description": "发送成功后是否写库。",
                        },
                        "show_log": {
                            "type": "boolean",
                            "description": "是否输出发送日志。",
                        },
                    },
                    required=["message", "sent", "typing", "set_reply", "storage_message", "show_log"],
                ),
                default_timeout_ms=5000,
                allow_abort=False,
                allow_kwargs_mutation=False,
            ),
        ]
    )


def _get_runtime_manager() -> Any:
    """获取插件运行时管理器。

    Returns:
        Any: 插件运行时管理器单例。
    """

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    return get_plugin_runtime_manager()


def _coerce_bool(value: Any, default: bool) -> bool:
    """将任意值安全转换为布尔值。

    Args:
        value: 待转换的值。
        default: 当值为空时使用的默认值。

    Returns:
        bool: 转换后的布尔值。
    """

    if value is None:
        return default
    return bool(value)


async def _invoke_send_hook(
    hook_name: str,
    message: SessionMessage,
    **kwargs: Any,
) -> tuple[HookDispatchResult, SessionMessage]:
    """触发携带出站消息的命名 Hook。

    Args:
        hook_name: 目标 Hook 名称。
        message: 当前待发送消息。
        **kwargs: 需要附带的额外参数。

    Returns:
        tuple[HookDispatchResult, SessionMessage]: Hook 聚合结果以及可能被改写后的消息对象。
    """

    runtime_manager = _get_runtime_manager()
    has_handlers = query_runtime_hook_handlers(runtime_manager, hook_name)
    needs_pet_push = hook_name == "send_service.after_send" and bool(kwargs.get("sent"))
    if not has_handlers and not needs_pet_push:
        return HookDispatchResult(hook_name=hook_name), message

    serialized_message = serialize_session_message(message)
    if needs_pet_push:
        from src.common.runtime_loop import run_on_main_loop
        from src.desktop_pet.service import desktop_pet_service

        await run_on_main_loop(desktop_pet_service.notify_reply(serialized_message))
    if not has_handlers:
        return HookDispatchResult(hook_name=hook_name), message

    hook_result = await runtime_manager.invoke_hook(
        hook_name,
        message=serialized_message,
        **kwargs,
    )
    mutated_message = message
    raw_message = hook_result.kwargs.get("message")
    try:
        modified = bool(hook_result.modified)
    except AttributeError:
        modified = False
    if modified and hook_name != "send_service.after_send" and raw_message is not None:
        try:
            mutated_message = deserialize_session_message(raw_message)
        except Exception as exc:
            logger.warning(f"Hook {hook_name} 返回的 message 无法反序列化，已忽略: {exc}")
    return hook_result, mutated_message


def _inherit_platform_io_route_metadata(target_stream: BotChatSession) -> Dict[str, object]:
    """从目标会话继承 Platform IO 路由元数据。

    Args:
        target_stream: 当前消息要发送到的会话对象。

    Returns:
        Dict[str, object]: 可安全透传到出站消息 ``additional_config`` 中的
        路由辅助字段。
    """
    inherited_metadata: Dict[str, object] = {}

    context_message = target_stream.context.message if target_stream.context else None
    if context_message is not None:
        additional_config = context_message.message_info.additional_config
        if isinstance(additional_config, dict):
            for key in (*RouteKeyFactory.ACCOUNT_ID_KEYS, *RouteKeyFactory.SCOPE_KEYS):
                value = additional_config.get(key)
                if value is None:
                    continue
                normalized_value = str(value).strip()
                if normalized_value:
                    inherited_metadata[key] = value

    # 账号和作用域通过出站消息正式字段继承，不再写入 additional_config。
    # 暂时保留旧上下文元数据的透传以兼容尚未迁移的适配器，下个版本移除。

    if target_stream.group_id and (normalized_group_id := str(target_stream.group_id).strip()):
        inherited_metadata["platform_io_target_group_id"] = normalized_group_id

    if target_stream.user_id and (normalized_user_id := str(target_stream.user_id).strip()):
        from src.person_info.identity import resolve_private_transport_user

        inherited_metadata["platform_io_target_user_id"] = resolve_private_transport_user(
            target_stream.platform, normalized_user_id, target_stream.account_id, target_stream.scope,
        )

    return inherited_metadata


def _build_binary_component_from_base64(component_type: str, raw_data: str) -> StandardMessageComponents:
    """根据 Base64 数据构造二进制消息组件。

    Args:
        component_type: 组件类型名称。
        raw_data: Base64 编码后的二进制数据。

    Returns:
        StandardMessageComponents: 转换后的内部消息组件。

    Raises:
        ValueError: 当组件类型不受支持时抛出。
    """
    binary_data = base64.b64decode(raw_data)
    binary_hash = hashlib.sha256(binary_data).hexdigest()

    if component_type == "image":
        return ImageComponent(binary_hash=binary_hash, binary_data=binary_data)
    if component_type == "emoji":
        return EmojiComponent(binary_hash=binary_hash, binary_data=binary_data)
    if component_type == "voice":
        return VoiceComponent(binary_hash=binary_hash, binary_data=binary_data)
    raise ValueError(f"不支持的二进制组件类型: {component_type}")


def _build_message_sequence_from_custom_message(
    message_type: str,
    content: str | Dict[str, Any],
) -> MessageSequence:
    """根据自定义消息类型构造内部消息组件序列。

    Args:
        message_type: 自定义消息类型。
        content: 自定义消息内容。

    Returns:
        MessageSequence: 转换后的消息组件序列。
    """
    normalized_type = message_type.strip().lower()

    if normalized_type == "text":
        return MessageSequence(components=[TextComponent(text=str(content))])

    if normalized_type in {"image", "emoji", "voice"}:
        return MessageSequence(components=[_build_binary_component_from_base64(normalized_type, str(content))])

    if normalized_type == "at":
        return MessageSequence(components=[AtComponent(target_user_id=str(content))])

    if normalized_type == "reply":
        return MessageSequence(components=[ReplyComponent(target_message_id=str(content))])

    if normalized_type == "file" and isinstance(content, dict):
        return MessageSequence(components=[FileComponent.from_payload(deepcopy(content))])

    if normalized_type == "dict" and isinstance(content, dict):
        return MessageSequence(components=[DictComponent(data=deepcopy(content))])

    return MessageSequence(
        components=[
            DictComponent(
                data={
                    "type": normalized_type,
                    "data": deepcopy(content),
                }
            )
        ]
    )


def _clone_message_sequence(message_sequence: MessageSequence) -> MessageSequence:
    """复制消息组件序列，避免原对象被发送流程修改。

    Args:
        message_sequence: 原始消息组件序列。

    Returns:
        MessageSequence: 深拷贝后的消息组件序列。
    """
    return deepcopy(message_sequence)


def _detect_outbound_message_flags(message_sequence: MessageSequence) -> Dict[str, bool]:
    """根据消息组件序列推断出站消息标记。

    Args:
        message_sequence: 待发送的消息组件序列。

    Returns:
        Dict[str, bool]: 包含 ``is_emoji``、``is_picture``、``is_command`` 的标记字典。
    """
    if len(message_sequence.components) != 1:
        return {
            "is_emoji": False,
            "is_picture": False,
            "is_command": False,
        }

    component = message_sequence.components[0]
    is_command = False
    if isinstance(component, DictComponent) and isinstance(component.data, dict):
        is_command = str(component.data.get("type") or "").strip().lower() == "command"

    return {
        "is_emoji": isinstance(component, EmojiComponent),
        "is_picture": isinstance(component, ImageComponent),
        "is_command": is_command,
    }


def _describe_message_sequence(message_sequence: MessageSequence) -> str:
    """生成消息组件序列的简短描述文本。

    Args:
        message_sequence: 待描述的消息组件序列。

    Returns:
        str: 适用于日志的简短类型描述。
    """
    if len(message_sequence.components) != 1:
        return "message_sequence"

    component = message_sequence.components[0]
    if isinstance(component, DictComponent) and isinstance(component.data, dict):
        custom_type = str(component.data.get("type") or "").strip()
        return custom_type or "dict"

    if isinstance(component, TextComponent):
        return component.format_name

    if isinstance(component, ImageComponent):
        return component.format_name

    if isinstance(component, EmojiComponent):
        return component.format_name

    if isinstance(component, VoiceComponent):
        return component.format_name

    if isinstance(component, FileComponent):
        return component.format_name

    if isinstance(component, AtComponent):
        return component.format_name

    if isinstance(component, ReplyComponent):
        return component.format_name

    if isinstance(component, ForwardNodeComponent):
        return component.format_name

    return "unknown"


def _build_processed_plain_text(message: SessionMessage) -> str:
    """为出站消息构造轻量纯文本摘要。

    Args:
        message: 待发送的内部消息对象。

    Returns:
        str: 适用于日志与打字时长估算的纯文本摘要。
    """
    processed_parts: List[str] = []
    for component in message.raw_message.components:
        if isinstance(component, TextComponent):
            processed_parts.append(component.text)
            continue

        if isinstance(component, ImageComponent):
            processed_parts.append(component.content.strip() or "[图片]")
            continue

        if isinstance(component, EmojiComponent):
            processed_parts.append(component.content.strip() or "[表情]")
            continue

        if isinstance(component, VoiceComponent):
            processed_parts.append(component.content.strip() or "[语音]")
            continue

        if isinstance(component, FileComponent):
            processed_parts.append(component.to_plain_text())
            continue

        if isinstance(component, AtComponent):
            at_target = component.target_user_cardname or component.target_user_nickname or component.target_user_id
            processed_parts.append(f"@{at_target}")
            continue

        if isinstance(component, ReplyComponent):
            processed_parts.append(component.target_message_content or "[回复消息]")
            continue

        if isinstance(component, DictComponent):
            raw_type = component.data.get("type") if isinstance(component.data, dict) else None
            if isinstance(raw_type, str) and raw_type.strip():
                processed_parts.append(f"[{raw_type.strip()}消息]")
            else:
                processed_parts.append("[自定义消息]")
            continue

    return " ".join(part for part in processed_parts if part)


def _build_outbound_log_preview(message: SessionMessage, max_length: int = 160) -> str:
    """构造出站消息的日志预览文本。

    Args:
        message: 待发送的内部消息对象。
        max_length: 预览文本最大长度。

    Returns:
        str: 适用于日志展示的消息摘要。
    """
    preview_text = (message.processed_plain_text or "").strip()
    if not preview_text:
        preview_text = f"[{_describe_message_sequence(message.raw_message)}]"

    normalized_preview = " ".join(preview_text.split())
    if len(normalized_preview) <= max_length:
        return normalized_preview
    return f"{normalized_preview[:max_length]}..."


def _build_outbound_session_message(
    message_sequence: MessageSequence,
    stream_id: str,
    processed_plain_text: str = "",
    reply_message: Optional[MaiMessage] = None,
    selected_expressions: Optional[List[int]] = None,
) -> Optional[SessionMessage]:
    """根据目标会话构建待发送的内部消息对象。

    Args:
        message_sequence: 待发送的消息组件序列。
        stream_id: 目标会话 ID。
        processed_plain_text: 可选的预处理纯文本内容。
        reply_message: 被回复的锚点消息。
        selected_expressions: 可选的表情候选索引列表。

    Returns:
        Optional[SessionMessage]: 构建成功时返回内部消息对象；若目标会话或
        机器人账号不存在，则返回 ``None``。
    """
    target_stream = _chat_manager.get_session_by_session_id(stream_id)
    if target_stream is None:
        logger.error(f"[SendService] 未找到聊天流: {stream_id}")
        return None

    effective_account_id = str(target_stream.account_id or "").strip() or None
    effective_scope = str(target_stream.scope or "").strip() or None
    if effective_account_id is None or effective_scope is None:
        target_id = str((target_stream.group_id if target_stream.is_group_session else target_stream.user_id) or "").strip()
        if target_id:
            normalized_platform = str(target_stream.platform or "").strip().lower()
            matching_routes = {
                (
                    str(candidate.account_id).strip(),
                    str(candidate.scope or "").strip() or None,
                )
                for candidate in _chat_manager.sessions.values()
                if str(candidate.platform or "").strip().lower() == normalized_platform
                and candidate.is_group_session == target_stream.is_group_session
                and str((candidate.group_id if candidate.is_group_session else candidate.user_id) or "").strip()
                == target_id
                and str(candidate.account_id or "").strip()
                and (effective_account_id is None or str(candidate.account_id).strip() == effective_account_id)
                and (effective_scope is None or (str(candidate.scope or "").strip() or None) == effective_scope)
            }
            if len(matching_routes) == 1:
                matched_account, matched_scope = next(iter(matching_routes))
                effective_account_id = effective_account_id or matched_account
                effective_scope = effective_scope if effective_scope is not None else matched_scope
            elif len(matching_routes) > 1 and effective_account_id is None:
                logger.error(
                    f"[SendService] 聊天流 {stream_id} 缺少 account_id，且同目标存在多个账号会话，拒绝猜测发送身份"
                )
                return None

    bot_user_id = get_bot_account(target_stream.platform, effective_account_id)
    if not bot_user_id:
        logger.error(f"[SendService] 平台 {target_stream.platform} 未配置机器人账号，无法发送消息")
        return None

    current_time = time.time()
    # 适配器的异步回送可能只有临时 ID，同一毫秒发送的多条消息也要能独立定位。
    message_id = f"send_api_{uuid4().hex}"
    anchor_message = reply_message.deepcopy() if reply_message is not None else None

    group_info: Optional[GroupInfo] = None
    if target_stream.group_id:
        group_name = str(target_stream.group_name or "").strip()
        if (
            not group_name
            and target_stream.context
            and target_stream.context.message
            and target_stream.context.message.message_info.group_info
        ):
            group_name = target_stream.context.message.message_info.group_info.group_name
        # 群名仅用于显示；官方适配器可能不提供群名，仍须保留群 ID 以按群聊发送。
        group_info = GroupInfo(
            group_id=target_stream.group_id,
            group_name=group_name,
        )

    additional_config: Dict[str, object] = _inherit_platform_io_route_metadata(target_stream)
    if selected_expressions is not None:
        additional_config["selected_expressions"] = selected_expressions

    outbound_message = SessionMessage(
        message_id=message_id,
        timestamp=datetime.fromtimestamp(current_time),
        platform=target_stream.platform,
    )
    outbound_message.account_id = bot_user_id
    outbound_message.scope = effective_scope
    outbound_message.message_info = MessageInfo(
        user_info=UserInfo(
            user_id=bot_user_id,
            user_nickname=global_config.bot.nickname,
        ),
        group_info=group_info,
        additional_config=additional_config,
    )
    outbound_message.raw_message = _clone_message_sequence(message_sequence)
    outbound_message.session_id = target_stream.session_id
    outbound_message.processed_plain_text = processed_plain_text.strip() or _build_processed_plain_text(
        outbound_message
    )
    outbound_message.reply_to = anchor_message.message_id if anchor_message is not None else None
    message_flags = _detect_outbound_message_flags(outbound_message.raw_message)
    outbound_message.is_emoji = message_flags["is_emoji"]
    outbound_message.is_picture = message_flags["is_picture"]
    outbound_message.is_command = message_flags["is_command"]
    outbound_message.initialized = True
    return outbound_message


def _build_reply_component(reply_message_id: str, reply_message: Optional[MaiMessage]) -> ReplyComponent:
    """根据被引用消息构造包含预览信息的回复组件。"""
    if reply_message is None or reply_message.message_id != reply_message_id:
        return ReplyComponent(target_message_id=reply_message_id)

    user_info = reply_message.message_info.user_info
    return ReplyComponent(
        target_message_id=reply_message_id,
        target_message_content=reply_message.processed_plain_text or "",
        target_message_sender_id=user_info.user_id,
        target_message_sender_nickname=user_info.user_nickname,
        target_message_sender_cardname=user_info.user_cardname,
    )


def _fill_reply_component(component: ReplyComponent, reply_message: Optional[MaiMessage]) -> None:
    """补齐已存在回复组件中的目标消息预览信息。"""
    if reply_message is None or reply_message.message_id != component.target_message_id:
        return

    user_info = reply_message.message_info.user_info
    if not component.target_message_content:
        component.target_message_content = reply_message.processed_plain_text or ""
    if not component.target_message_sender_id:
        component.target_message_sender_id = user_info.user_id
    if not component.target_message_sender_nickname:
        component.target_message_sender_nickname = user_info.user_nickname
    if not component.target_message_sender_cardname:
        component.target_message_sender_cardname = user_info.user_cardname


def _ensure_reply_component(
    message: SessionMessage,
    reply_message_id: str,
    reply_message: Optional[MaiMessage] = None,
) -> None:
    """为消息补充回复组件。

    Args:
        message: 待发送的内部消息对象。
        reply_message_id: 被引用消息的 ID。
    """
    if message.raw_message.components:
        first_component = message.raw_message.components[0]
        if isinstance(first_component, ReplyComponent) and first_component.target_message_id == reply_message_id:
            _fill_reply_component(first_component, reply_message)
            return

    message.raw_message.components.insert(0, _build_reply_component(reply_message_id, reply_message))


async def _prepare_message_for_platform_io(
    message: SessionMessage,
    *,
    typing: bool,
    set_reply: bool,
    reply_message_id: Optional[str],
    reply_message: Optional[MaiMessage] = None,
) -> None:
    """为 Platform IO 发送链预处理消息。

    Args:
        message: 待发送的内部消息对象。
        typing: 是否模拟打字等待。
        set_reply: 是否构建引用回复组件。
        reply_message_id: 被引用消息的 ID。

    Raises:
        ValueError: 当要求设置引用回复但缺少 ``reply_message_id`` 时抛出。
    """
    if set_reply:
        if not reply_message_id:
            raise ValueError("set_reply=True 时必须提供 reply_message_id")
        _ensure_reply_component(message, reply_message_id, reply_message)

    if set_reply or not message.processed_plain_text:
        message.processed_plain_text = _build_processed_plain_text(message)
    from src.files.service import disk_call, get_file_service

    # 所有出站驱动共用归属检查，包括 WebUI、本地驱动和转发节点。
    pending = list(message.raw_message.components)
    while pending:
        component = pending.pop()
        if isinstance(component, ForwardNodeComponent):
            for node in component.forward_components:
                pending.extend(node.content)
        elif isinstance(component, FileComponent) and component.file_ref:
            file_service = get_file_service()
            file_service.require_enabled()
            asset = await disk_call(file_service.store.get, component.file_ref, message.session_id)
            component.name, component.size, component.mime_type = asset.name, str(asset.size), asset.mime_type
            component.url, component.base64_data = "", ""
    if typing:
        # 纯图片分段与表情包一样使用固定等待，避免按图片描述长度模拟打字。
        components = message.raw_message.components
        is_image = any(isinstance(component, ImageComponent) for component in components) and not any(
            isinstance(component, TextComponent) and component.text.strip() for component in components
        )
        typing_time = calculate_typing_time(
            input_string=message.processed_plain_text or "",
            is_emoji=message.is_emoji,
            is_image=is_image,
        )
        await asyncio.sleep(typing_time)


@contextmanager
def _post_delivery_step(message: SessionMessage, step: str) -> Iterator[None]:
    """平台已确认送达，各后续步骤独立报告错误并保留送达回执。"""
    try:
        yield
    except Exception:
        message.post_delivery_errors += (step,)
        logger.exception(
            f"[SendService] 消息已送达，后续处理失败: step={step} "
            f"session_id={message.session_id} message_id={message.message_id}"
        )


async def _store_sent_message(message: SessionMessage) -> None:
    """将已成功发送的消息写入数据库。

    Args:
        message: 已成功发送的内部消息对象。
    """
    await MessageUtils.store_message_to_db_async(message)


async def _apply_successful_delivery_receipt(message: SessionMessage, delivery_batch: DeliveryBatch) -> None:
    """将成功回执中的平台消息 ID 回填到内部消息。

    Args:
        message: 已发送成功的内部消息对象。
        delivery_batch: Platform IO 返回的批量回执。
    """
    message.platform_message_id = None
    if not delivery_batch.sent_receipts:
        return

    original_message_id = str(message.message_id or "").strip()
    external_message_id = str(delivery_batch.sent_receipts[0].external_message_id or "").strip()
    if not external_message_id:
        return

    message.platform_message_id = external_message_id
    if external_message_id == original_message_id:
        return

    message.message_id = external_message_id


async def _dispatch_adapter_callbacks(delivery_batch: DeliveryBatch) -> None:
    """分发适配器随成功回执返回的自定义回调。

    Args:
        delivery_batch: Platform IO 返回的批量回执。
    """
    from src.common.message_server import api as message_server_api

    server = message_server_api.global_api
    if server is None:
        return

    for receipt in delivery_batch.sent_receipts:
        raw_callbacks = receipt.metadata.get("adapter_callbacks")
        if not isinstance(raw_callbacks, list):
            continue

        for raw_callback in raw_callbacks:
            if not isinstance(raw_callback, dict):
                continue

            callback_name = str(raw_callback.get("name") or "").strip()
            payload = raw_callback.get("payload")
            if not callback_name or not isinstance(payload, dict):
                continue

            for handler in server.custom_message_handlers.get(callback_name, []):
                result = handler(payload)
                if isawaitable(result):
                    await result


async def _notify_memory_automation_on_message_sent(message: SessionMessage) -> None:
    """在发送成功后通知长期记忆自动化服务。

    Args:
        message: 已成功发送的内部消息对象。
    """
    from src.services.memory_flow_service import memory_automation_service

    await memory_automation_service.on_message_sent(message)


def _record_sent_emoji_usage(message: SessionMessage) -> None:
    """在消息真实发送成功后记录其中表情包的使用次数。"""

    emoji_hashes = [
        component.binary_hash.strip()
        for component in message.raw_message.components
        if isinstance(component, EmojiComponent) and component.binary_hash.strip()
    ]
    if not emoji_hashes:
        return

    from src.emoji_system.emoji_manager import emoji_manager

    for emoji_hash in emoji_hashes:
        emoji_manager.update_emoji_usage_by_hash(emoji_hash, log_missing=False)


def _sync_sent_message_to_maisaka_history(
    message: SessionMessage,
    *,
    source_kind: str,
) -> None:
    """将已发送成功的消息同步到当前会话对应的 Maisaka 历史。"""

    session_id = str(message.session_id or "").strip()
    if not session_id:
        return

    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    runtime = heartflow_manager.heartflow_chat_list.get(session_id)
    if runtime is None:
        return
    if not runtime.append_sent_message_to_chat_history(message, source_kind=source_kind):
        raise RuntimeError("同步已发送消息到 Maisaka 历史失败")


def _log_platform_io_failures(delivery_batch: DeliveryBatch) -> None:
    """输出 Platform IO 批量发送失败详情。

    Args:
        delivery_batch: Platform IO 返回的批量回执。
    """
    failed_details = (
        "; ".join(
            f"driver={receipt.driver_id} status={receipt.status} error={receipt.error}"
            for receipt in delivery_batch.failed_receipts
        )
        or "未命中任何发送路由"
    )
    logger.warning(f"[SendService] Platform IO 发送失败: platform={delivery_batch.route_key.platform} {failed_details}")


async def _send_via_platform_io(
    message: SessionMessage,
    *,
    typing: bool,
    set_reply: bool,
    reply_message_id: Optional[str],
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool,
    show_log: bool,
    raise_on_hook_abort: bool = False,
) -> Optional[SessionMessage]:
    """通过 Platform IO 发送消息。

    Args:
        message: 待发送的内部消息对象。
        typing: 是否模拟打字等待。
        set_reply: 是否设置引用回复。
        reply_message_id: 被引用消息的 ID。
        storage_message: 发送成功后是否写入数据库。
        show_log: 是否输出发送成功日志。

    Returns:
        Optional[SessionMessage]: 平台确认送达后返回带回执的消息，未送达时返回 None。
    """
    before_send_result, message = await _invoke_send_hook(
        "send_service.before_send",
        message,
        typing=typing,
        set_reply=set_reply,
        reply_message_id=reply_message_id,
        storage_message=storage_message,
        show_log=show_log,
    )
    if before_send_result.aborted:
        logger.info(f"[SendService] 消息 {message.message_id} 在发送前被 Hook 中止")
        if raise_on_hook_abort:
            raise HookAbortedError(before_send_result)
        return None

    before_kwargs = before_send_result.kwargs
    typing = _coerce_bool(before_kwargs.get("typing"), typing)
    set_reply = _coerce_bool(before_kwargs.get("set_reply"), set_reply)
    storage_message = _coerce_bool(before_kwargs.get("storage_message"), storage_message)
    show_log = _coerce_bool(before_kwargs.get("show_log"), show_log)
    raw_reply_message_id = before_kwargs.get("reply_message_id", reply_message_id)
    reply_message_id = None if raw_reply_message_id in {None, ""} else str(raw_reply_message_id)

    platform_io_manager = get_platform_io_manager()
    try:
        await platform_io_manager.ensure_send_pipeline_ready()
    except Exception as exc:
        logger.error(f"[SendService] 准备 Platform IO 发送管线失败: {exc}", exc_info=True)
        return None

    try:
        route_key = platform_io_manager.resolve_outbound_route_key(message)
    except Exception as exc:
        logger.warning(f"[SendService] 根据消息构造 Platform IO 路由键失败: {exc}")
        return None

    try:
        await _prepare_message_for_platform_io(
            message,
            typing=typing,
            set_reply=set_reply,
            reply_message_id=reply_message_id,
            reply_message=reply_message,
        )
        delivery_batch = await platform_io_manager.send_message(
            message,
            route_key,
            metadata={"show_log": False},
        )
    except Exception as exc:
        logger.error(f"[SendService] Platform IO 发送异常: {exc}", exc_info=True)
        return None

    sent = delivery_batch.has_success
    if sent:
        message.post_delivery_errors = ()
        await _apply_successful_delivery_receipt(message, delivery_batch)
    after_send = _invoke_send_hook(
        "send_service.after_send",
        message,
        sent=sent,
        typing=typing,
        set_reply=set_reply,
        reply_message_id=reply_message_id,
        storage_message=storage_message,
        show_log=show_log,
    )
    if not sent:
        await after_send
        _log_platform_io_failures(delivery_batch)
        return None

    with _post_delivery_step(message, "after_send"):
        hook_result, _ = await after_send
        if hook_result.errors:
            raise RuntimeError("；".join(hook_result.errors))
    if any(isinstance(component, EmojiComponent) for component in message.raw_message.components):
        with _post_delivery_step(message, "emoji_usage"):
            await asyncio.to_thread(_record_sent_emoji_usage, message)
    if storage_message:
        with _post_delivery_step(message, "storage"):
            await _store_sent_message(message)
    # message_id_echo 会按内部 ID 更新已入库的记录。
    with _post_delivery_step(message, "adapter_callbacks"):
        await _dispatch_adapter_callbacks(delivery_batch)
    with _post_delivery_step(message, "memory"):
        await _notify_memory_automation_on_message_sent(message)
    with _post_delivery_step(message, "log"):
        should_log_delivery = show_log and any(
            receipt.driver_kind != DriverKind.LOCAL
            for receipt in delivery_batch.sent_receipts
        )
        if should_log_delivery:
            successful_driver_ids = [receipt.driver_id or "unknown" for receipt in delivery_batch.sent_receipts]
            logger.debug(
                f"投递成功 平台={route_key.platform} 驱动={', '.join(successful_driver_ids)}"
            )
            # 网关驱动 ID 形如 gateway:插件ID:网关名，INFO 只展示网关名。
            driver_names = ",".join(
                driver_id.rsplit(":", 1)[-1] if driver_id.startswith("gateway:") else driver_id
                for driver_id in successful_driver_ids
            )
            group_info = message.message_info.group_info
            user_info = message.message_info.user_info
            session_name = _chat_manager.get_session_name(message.session_id)
            if not session_name:
                session_name = (
                    group_info.group_name or group_info.group_id
                    if group_info is not None
                    else f"{user_info.user_nickname or user_info.user_id}的私聊"
                )
            logger.info(
                f"[{route_key.account_id or ''}:{route_key.platform}:{driver_names}] "
                f"[{session_name}] {global_config.bot.nickname}: {_build_outbound_log_preview(message)}"
            )
    return message


async def send_session_message_with_message(
    message: SessionMessage,
    *,
    typing: bool = False,
    set_reply: bool = False,
    reply_message_id: Optional[str] = None,
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool = True,
    show_log: bool = True,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
    raise_on_hook_abort: bool = False,
) -> Optional[SessionMessage]:
    """统一发送消息；raise_on_hook_abort 允许调用方接收带原因的 HookAbortedError。"""
    if not message.message_id:
        logger.error("[SendService] 消息缺少 message_id，无法发送")
        raise ValueError("消息缺少 message_id，无法发送")

    sent_message = await _send_via_platform_io(
        message,
        typing=typing,
        set_reply=set_reply,
        reply_message_id=reply_message_id,
        reply_message=reply_message,
        storage_message=storage_message,
        show_log=show_log,
        raise_on_hook_abort=raise_on_hook_abort,
    )
    if sent_message is not None and sync_to_maisaka_history:
        with _post_delivery_step(sent_message, "history"):
            _sync_sent_message_to_maisaka_history(sent_message, source_kind=maisaka_source_kind)
    return sent_message


async def send_session_message(
    message: SessionMessage,
    *,
    typing: bool = False,
    set_reply: bool = False,
    reply_message_id: Optional[str] = None,
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool = True,
    show_log: bool = True,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """统一发送一条内部消息。

    该方法是内部模块的统一发送入口：

    1. 构造并维护内部消息对象。
    2. 由 Platform IO 统一决定走插件链还是 legacy 旧链。
    3. send service 不再自行判断底层发送路径。

    Args:
        message: 待发送的内部消息对象。
        typing: 是否模拟打字等待。
        set_reply: 是否设置引用回复。
        reply_message_id: 被引用消息的 ID。
        storage_message: 发送成功后是否写入数据库。
        show_log: 是否输出发送日志。

    Returns:
        bool: 发送成功时返回 ``True``，否则返回 ``False``。
    """
    if not message.message_id:
        logger.error("[SendService] 消息缺少 message_id，无法发送")
        raise ValueError("消息缺少 message_id，无法发送")

    return (
        await send_session_message_with_message(
            message,
            typing=typing,
            set_reply=set_reply,
            reply_message_id=reply_message_id,
            reply_message=reply_message,
            storage_message=storage_message,
            show_log=show_log,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )


async def _send_to_target(
    message_sequence: MessageSequence,
    stream_id: str,
    processed_plain_text: str = "",
    typing: bool = False,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool = True,
    show_log: bool = True,
    selected_expressions: Optional[List[int]] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """向指定目标构建并发送消息，并返回是否发送成功。"""
    return (
        await _send_to_target_with_message(
            message_sequence=message_sequence,
            stream_id=stream_id,
            processed_plain_text=processed_plain_text,
            typing=typing,
            set_reply=set_reply,
            reply_message=reply_message,
            storage_message=storage_message,
            show_log=show_log,
            selected_expressions=selected_expressions,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )


async def _send_to_target_with_message(
    message_sequence: MessageSequence,
    stream_id: str,
    processed_plain_text: str = "",
    typing: bool = False,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool = True,
    show_log: bool = True,
    selected_expressions: Optional[List[int]] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
    raise_on_hook_abort: bool = False,
    *,
    quote_message: Optional[MaiMessage] = None,
) -> Optional[SessionMessage]:
    """向指定目标构建并发送消息。

    Args:
        message_sequence: 待发送的消息组件序列。
        stream_id: 目标会话 ID。
        processed_plain_text: 可选的预处理纯文本内容。
        typing: 是否显示输入中状态。
        set_reply: 是否在发送时附带引用回复。
        reply_message: 被回复的消息对象。
        storage_message: 是否将发送结果写入消息存储。
        show_log: 是否输出发送日志。
        selected_expressions: 可选的表情候选索引列表。
        raise_on_hook_abort: 为 True 时向调用方传递带原因的 Hook 中止。
        quote_message: 独立的显示引用目标；未指定时引用 reply_message，不改变被动回复锚点。

    Returns:
        Optional[SessionMessage]: 已送达的消息包含平台回执及后续失败步骤，未送达时返回 None。
    """
    try:
        reference_message = quote_message if quote_message is not None else reply_message
        if set_reply and reference_message is None:
            logger.warning("[SendService] 使用引用回复，但未提供回复消息")
            return None

        if show_log:
            logger.debug(f"[SendService] 发送{_describe_message_sequence(message_sequence)}消息到 {stream_id}")

        if _chat_manager.get_session_by_session_id(stream_id) is None:
            await asyncio.to_thread(_chat_manager.get_existing_session_by_session_id, stream_id)

        outbound_message = _build_outbound_session_message(
            message_sequence=message_sequence,
            stream_id=stream_id,
            processed_plain_text=processed_plain_text,
            reply_message=reply_message,
            selected_expressions=selected_expressions,
        )
        if outbound_message is None:
            return None

        after_build_result, outbound_message = await _invoke_send_hook(
            "send_service.after_build_message",
            outbound_message,
            stream_id=stream_id,
            processed_plain_text=processed_plain_text,
            typing=typing,
            set_reply=set_reply,
            storage_message=storage_message,
            show_log=show_log,
        )
        if after_build_result.aborted:
            logger.info(f"[SendService] 消息 {outbound_message.message_id} 在构建后被 Hook 中止")
            if raise_on_hook_abort:
                raise HookAbortedError(after_build_result)
            return None

        after_build_kwargs = after_build_result.kwargs
        typing = _coerce_bool(after_build_kwargs.get("typing"), typing)
        set_reply = _coerce_bool(after_build_kwargs.get("set_reply"), set_reply)
        storage_message = _coerce_bool(after_build_kwargs.get("storage_message"), storage_message)
        show_log = _coerce_bool(after_build_kwargs.get("show_log"), show_log)

        sent_message = await send_session_message_with_message(
            outbound_message,
            typing=typing,
            set_reply=set_reply,
            reply_message_id=reference_message.message_id if reference_message is not None else None,
            reply_message=reference_message,
            storage_message=storage_message,
            show_log=show_log,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
            raise_on_hook_abort=raise_on_hook_abort,
        )
        if sent_message is not None:
            logger.debug(f"[SendService] 成功发送消息到 {stream_id}")
            return sent_message

        logger.error("[SendService] 发送消息失败")
        return None
    except HookAbortedError:
        raise
    except Exception as exc:
        logger.exception(f"[SendService] 发送消息时出错: {exc}")
        return None


async def text_to_stream_with_message(
    text: str,
    stream_id: str,
    typing: bool = False,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool = True,
    selected_expressions: Optional[List[int]] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> Optional[SessionMessage]:
    """向指定流发送文本消息，并返回发送成功后的消息对象。"""
    return await _send_to_target_with_message(
        message_sequence=MessageSequence(components=[TextComponent(text=text)]),
        stream_id=stream_id,
        typing=typing,
        set_reply=set_reply,
        reply_message=reply_message,
        storage_message=storage_message,
        selected_expressions=selected_expressions,
        sync_to_maisaka_history=sync_to_maisaka_history,
        maisaka_source_kind=maisaka_source_kind,
    )


async def text_to_stream(
    text: str,
    stream_id: str,
    typing: bool = False,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    storage_message: bool = True,
    selected_expressions: Optional[List[int]] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """向指定流发送文本消息。

    Args:
        text: 要发送的文本内容。
        stream_id: 目标会话 ID。
        typing: 是否显示输入中状态。
        set_reply: 是否附带引用回复。
        reply_message: 被回复的消息对象。
        storage_message: 是否在发送成功后写入数据库。
        selected_expressions: 可选的表情候选索引列表。

    Returns:
        bool: 发送成功时返回 ``True``。
    """
    return (
        await text_to_stream_with_message(
            text=text,
            stream_id=stream_id,
            typing=typing,
            set_reply=set_reply,
            reply_message=reply_message,
            storage_message=storage_message,
            selected_expressions=selected_expressions,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )


async def emoji_to_stream_with_message(
    emoji_base64: str,
    stream_id: str,
    storage_message: bool = True,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
    raise_on_hook_abort: bool = False,
) -> Optional[SessionMessage]:
    """向指定流发送表情消息，并返回发送成功后的消息对象。"""
    return await _send_to_target_with_message(
        message_sequence=_build_message_sequence_from_custom_message("emoji", emoji_base64),
        stream_id=stream_id,
        typing=False,
        storage_message=storage_message,
        set_reply=set_reply,
        reply_message=reply_message,
        sync_to_maisaka_history=sync_to_maisaka_history,
        maisaka_source_kind=maisaka_source_kind,
        raise_on_hook_abort=raise_on_hook_abort,
    )


async def emoji_to_stream(
    emoji_base64: str,
    stream_id: str,
    storage_message: bool = True,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """向指定流发送表情消息。

    Args:
        emoji_base64: 表情图片的 Base64 内容。
        stream_id: 目标会话 ID。
        storage_message: 是否在发送成功后写入数据库。
        set_reply: 是否附带引用回复。
        reply_message: 被回复的消息对象。

    Returns:
        bool: 发送成功时返回 ``True``。
    """
    return (
        await emoji_to_stream_with_message(
            emoji_base64=emoji_base64,
            stream_id=stream_id,
            storage_message=storage_message,
            set_reply=set_reply,
            reply_message=reply_message,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )


async def image_to_stream_with_message(
    image_base64: str,
    stream_id: str,
    storage_message: bool = True,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> Optional[SessionMessage]:
    """向指定流发送图片消息，并返回发送成功后的消息对象。"""
    return await _send_to_target_with_message(
        message_sequence=_build_message_sequence_from_custom_message("image", image_base64),
        stream_id=stream_id,
        typing=False,
        storage_message=storage_message,
        set_reply=set_reply,
        reply_message=reply_message,
        sync_to_maisaka_history=sync_to_maisaka_history,
        maisaka_source_kind=maisaka_source_kind,
    )


async def image_to_stream(
    image_base64: str,
    stream_id: str,
    storage_message: bool = True,
    set_reply: bool = False,
    reply_message: Optional[MaiMessage] = None,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """向指定流发送图片消息。

    Args:
        image_base64: 图片的 Base64 内容。
        stream_id: 目标会话 ID。
        storage_message: 是否在发送成功后写入数据库。
        set_reply: 是否附带引用回复。
        reply_message: 被回复的消息对象。

    Returns:
        bool: 发送成功时返回 ``True``。
    """
    return (
        await image_to_stream_with_message(
            image_base64=image_base64,
            stream_id=stream_id,
            storage_message=storage_message,
            set_reply=set_reply,
            reply_message=reply_message,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )


async def custom_to_stream_with_message(
    message_type: str,
    content: str | Dict[str, Any],
    stream_id: str,
    processed_plain_text: str = "",
    typing: bool = False,
    reply_message: Optional[MaiMessage] = None,
    set_reply: bool = False,
    storage_message: bool = True,
    show_log: bool = True,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> Optional[SessionMessage]:
    """向指定流发送自定义类型消息，并返回发送成功后的消息对象。"""
    return await _send_to_target_with_message(
        message_sequence=_build_message_sequence_from_custom_message(message_type, content),
        stream_id=stream_id,
        processed_plain_text=processed_plain_text,
        typing=typing,
        reply_message=reply_message,
        set_reply=set_reply,
        storage_message=storage_message,
        show_log=show_log,
        sync_to_maisaka_history=sync_to_maisaka_history,
        maisaka_source_kind=maisaka_source_kind,
    )


async def custom_to_stream(
    message_type: str,
    content: str | Dict[str, Any],
    stream_id: str,
    processed_plain_text: str = "",
    typing: bool = False,
    reply_message: Optional[MaiMessage] = None,
    set_reply: bool = False,
    storage_message: bool = True,
    show_log: bool = True,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """向指定流发送自定义类型消息。

    Args:
        message_type: 自定义消息类型。
        content: 自定义消息内容。
        stream_id: 目标会话 ID。
        processed_plain_text: 可选的预处理纯文本内容。
        typing: 是否显示输入中状态。
        reply_message: 被回复的消息对象。
        set_reply: 是否附带引用回复。
        storage_message: 是否在发送成功后写入数据库。
        show_log: 是否输出发送日志。

    Returns:
        bool: 发送成功时返回 ``True``。
    """
    return (
        await custom_to_stream_with_message(
            message_type=message_type,
            content=content,
            stream_id=stream_id,
            processed_plain_text=processed_plain_text,
            typing=typing,
            reply_message=reply_message,
            set_reply=set_reply,
            storage_message=storage_message,
            show_log=show_log,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )


async def custom_reply_set_to_stream_with_message(
    reply_set: MessageSequence,
    stream_id: str,
    processed_plain_text: str = "",
    typing: bool = False,
    reply_message: Optional[MaiMessage] = None,
    set_reply: bool = False,
    storage_message: bool = True,
    show_log: bool = True,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> Optional[SessionMessage]:
    """向指定流发送消息组件序列，并返回发送成功后的消息对象。"""
    return await _send_to_target_with_message(
        message_sequence=reply_set,
        stream_id=stream_id,
        processed_plain_text=processed_plain_text,
        typing=typing,
        reply_message=reply_message,
        set_reply=set_reply,
        storage_message=storage_message,
        show_log=show_log,
        sync_to_maisaka_history=sync_to_maisaka_history,
        maisaka_source_kind=maisaka_source_kind,
    )


async def custom_reply_set_to_stream(
    reply_set: MessageSequence,
    stream_id: str,
    processed_plain_text: str = "",
    typing: bool = False,
    reply_message: Optional[MaiMessage] = None,
    set_reply: bool = False,
    storage_message: bool = True,
    show_log: bool = True,
    sync_to_maisaka_history: bool = False,
    maisaka_source_kind: str = "outbound_send",
) -> bool:
    """向指定流发送消息组件序列。

    Args:
        reply_set: 待发送的消息组件序列。
        stream_id: 目标会话 ID。
        processed_plain_text: 可选的预处理纯文本内容。
        typing: 是否显示输入中状态。
        reply_message: 被回复的消息对象。
        set_reply: 是否附带引用回复。
        storage_message: 是否在发送成功后写入数据库。
        show_log: 是否输出发送日志。

    Returns:
        bool: 发送成功时返回 ``True``。
    """
    return (
        await custom_reply_set_to_stream_with_message(
            reply_set=reply_set,
            stream_id=stream_id,
            processed_plain_text=processed_plain_text,
            typing=typing,
            reply_message=reply_message,
            set_reply=set_reply,
            storage_message=storage_message,
            show_log=show_log,
            sync_to_maisaka_history=sync_to_maisaka_history,
            maisaka_source_kind=maisaka_source_kind,
        )
        is not None
    )
