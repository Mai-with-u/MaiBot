"""聊天消息入口与主链路调度。"""

from asyncio import to_thread
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, Tuple

import traceback

from maim_message import MessageBase

from src.chat.heart_flow.heartflow_manager import heartflow_manager
from src.chat.heart_flow.heartflow_message_processor import HeartFCMessageReceiver, store_inbound_message
from src.common.data_models.message_component_data_model import AtComponent
from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.common.utils.utils_message import MessageUtils
from src.config.config import global_config
from src.core.bot_mute import bot_mute_manager
from src.core.chat_pause import chat_pause_state
from src.core.commands.plugin_management import PluginManagementCommand, match_pm_command
from src.core.commands.pm_aliases import PM_COMMAND_ID
from src.core.local_operator import (
    has_command_permission,
    has_plugin_management_permission,
    is_local_operator,
    is_plugin_relayed,
)
from src.core.plugin_usage import can_use_plugin
from src.maisaka.context.clear_context import (
    CLEAR_CONTEXT_COMMAND,
    is_clear_context_command,
    mark_clear_context_command,
)
from src.platform_io.dedupe import InboundDelivery, current_delivery, mark_inbound_consumed
from src.platform_io.route_key_factory import RouteKeyFactory
from src.plugin_runtime.component_query import component_query_service
from src.plugin_runtime.hook_payloads import deserialize_session_message, serialize_session_message
from src.plugin_runtime.hook_schema_utils import build_object_schema
from src.plugin_runtime.host.hook_dispatcher import HookAbortedError, HookDispatchResult
from src.plugin_runtime.host.hook_spec_registry import HookSpec, HookSpecRegistry
from src.plugin_runtime.host.message_utils import PluginMessageUtils

from .chat_manager import chat_manager
from .image_receive_compressor import process_received_images_in_message
from .message import SessionMessage, get_command_text

if TYPE_CHECKING:
    from src.plugin_runtime.integration import PluginRuntimeManager

logger = get_logger("chat")

# 内置 /clear 命令在命令管理中的 ID
CLEAR_COMMAND_ID = "core.clear"


@dataclass(frozen=True, slots=True)
class _ResolvedInboundCommand:
    """入站消息单次解析命中的未停用命令。"""

    kind: Literal["adapter_lifecycle", "clear_context", "pm", "plugin"]
    command_text: str
    is_local_operator: bool = False
    pm_command: Optional[str] = None
    plugin_command_result: Optional[Tuple[Any, Dict[str, Any], Any]] = None


def is_command_disabled(command_id: str) -> bool:
    """判断命令是否在命令管理页被停用。

    Args:
        command_id: 命令完整 ID，格式为 ``plugin_id.command_name``，内置命令为 ``core.clear``。

    Returns:
        bool: 命令是否已被停用。
    """

    return command_id in global_config.plugin.disabled_commands


def is_command_target_allowed(message: SessionMessage) -> bool:
    """含 @ 的命令须指向当前接收账号；无 @ 或未开启限制时正常匹配。"""
    if not global_config.plugin.command_require_self_mention:
        return True
    mentions = [component for component in message.raw_message.components if isinstance(component, AtComponent)]
    # 只检查本条消息的结构化提及，不将文本 @、引用或转发内容视为命令接收对象。
    return not mentions or any(component.target_user_id == message.account_id for component in mentions)


def register_chat_hook_specs(registry: HookSpecRegistry) -> List[HookSpec]:
    """注册聊天消息主链内置 Hook 规格。

    Args:
        registry: 目标 Hook 规格注册中心。

    Returns:
        List[HookSpec]: 实际注册的 Hook 规格列表。
    """

    return registry.register_hook_specs(
        [
            HookSpec(
                name="chat.receive.before_process",
                description="在入站消息执行 `SessionMessage.process()` 之前触发，可拦截或改写消息。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "当前入站消息的序列化 SessionMessage。",
                        },
                    },
                    required=["message"],
                ),
                default_timeout_ms=0,
                allow_abort=True,
                allow_kwargs_mutation=True,
            ),
            HookSpec(
                name="chat.receive.after_process",
                description="在入站消息完成轻量预处理后触发，可改写文本、消息体或中止后续链路。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "已完成 `process()` 的序列化 SessionMessage。",
                        },
                    },
                    required=["message"],
                ),
                default_timeout_ms=0,
                allow_abort=True,
                allow_kwargs_mutation=True,
            ),
            HookSpec(
                name="chat.command.before_execute",
                description="在命令匹配成功、实际执行前触发，可拦截命令或改写命令上下文。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "当前命令消息的序列化 SessionMessage。",
                        },
                        "command_name": {
                            "type": "string",
                            "description": "命中的命令名称。",
                        },
                        "plugin_id": {
                            "type": "string",
                            "description": "命令所属插件 ID。",
                        },
                        "matched_groups": {
                            "type": "object",
                            "description": "命令正则命名捕获结果。",
                        },
                    },
                    required=["message", "command_name", "plugin_id", "matched_groups"],
                ),
                default_timeout_ms=0,
                allow_abort=True,
                allow_kwargs_mutation=True,
            ),
            HookSpec(
                name="chat.command.after_execute",
                description="在命令执行结束后触发，可调整返回文本和是否继续主链处理。",
                parameters_schema=build_object_schema(
                    {
                        "message": {
                            "type": "object",
                            "description": "当前命令消息的序列化 SessionMessage。",
                        },
                        "command_name": {
                            "type": "string",
                            "description": "命令名称。",
                        },
                        "plugin_id": {
                            "type": "string",
                            "description": "命令所属插件 ID。",
                        },
                        "matched_groups": {
                            "type": "object",
                            "description": "命令正则命名捕获结果。",
                        },
                        "success": {
                            "type": "boolean",
                            "description": "命令执行是否成功。",
                        },
                        "response": {
                            "type": "string",
                            "description": "命令返回文本。",
                        },
                        "intercept_message_level": {
                            "type": "integer",
                            "description": "命令拦截等级。",
                        },
                        "continue_process": {
                            "type": "boolean",
                            "description": "命令执行后是否继续后续消息处理。",
                        },
                    },
                    required=[
                        "message",
                        "command_name",
                        "plugin_id",
                        "matched_groups",
                        "success",
                        "intercept_message_level",
                        "continue_process",
                    ],
                ),
                default_timeout_ms=0,
                allow_abort=False,
                allow_kwargs_mutation=True,
            ),
        ]
    )


class ChatBot:
    """聊天机器人入口协调器。"""

    def __init__(self) -> None:
        """初始化聊天机器人入口。"""

        self.heartflow_message_receiver = HeartFCMessageReceiver()

    @staticmethod
    def _get_runtime_manager() -> "PluginRuntimeManager":
        """获取插件运行时管理器。

        Returns:
            PluginRuntimeManager: 插件运行时管理器单例。
        """

        from src.plugin_runtime.integration import get_plugin_runtime_manager

        return get_plugin_runtime_manager()

    @staticmethod
    def _coerce_int(value: Any, default: int) -> int:
        """将任意值安全转换为整数。

        Args:
            value: 待转换的值。
            default: 转换失败时的默认值。

        Returns:
            int: 转换后的整数结果。
        """

        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    async def _invoke_message_hook(
        self,
        hook_name: str,
        message: SessionMessage,
        **kwargs: Any,
    ) -> tuple[HookDispatchResult, SessionMessage]:
        """触发携带会话消息的命名 Hook。

        Args:
            hook_name: 目标 Hook 名称。
            message: 当前会话消息。
            **kwargs: 需要附带传递的额外参数。

        Returns:
            tuple[HookDispatchResult, SessionMessage]: Hook 聚合结果以及可能被改写后的消息对象。
        """

        runtime_manager = self._get_runtime_manager()
        if not runtime_manager.has_hook_handlers(hook_name):
            return HookDispatchResult(hook_name=hook_name), message

        if hook_name == "chat.receive.after_process":
            serialized_message = dict(PluginMessageUtils._session_message_to_dict(message, include_binary_data=False))
        else:
            serialized_message = serialize_session_message(message)
        hook_result = await runtime_manager.invoke_hook(
            hook_name,
            message=serialized_message,
            **kwargs,
        )
        raw_message = hook_result.kwargs.get("message", serialized_message)
        if not hook_result.modified or hook_result.aborted or raw_message == serialized_message:
            return hook_result, message
        mutated_message = deserialize_session_message(raw_message)
        # Hook 可以修改消息内容，但主程序的接收时刻始终沿用入口记录。
        mutated_message.received_at = message.received_at
        mutated_message.file_source = message.file_source
        return hook_result, mutated_message

    async def _process_commands(
        self,
        message: SessionMessage,
        pm_command: Optional[str] = None,
        *,
        pre_resolved: Optional[_ResolvedInboundCommand] = None,
    ) -> Tuple[bool, Optional[str], bool]:
        """分发本体管理命令和插件命令。

        Args:
            message: 当前待处理的会话消息。
            pm_command: 已匹配并展开别名的本体管理命令。
            pre_resolved: 已在入站阶段单次解析完成的未停用命令结果。

        Returns:
            Tuple[bool, Optional[str], bool]: ``(是否命中命令, 命令响应文本, 是否继续后续处理)``。
        """
        try:
            command_result: Optional[Tuple[Any, Dict[str, Any], Any]] = None
            if pre_resolved is not None:
                pm_command = pre_resolved.pm_command
                command_result = pre_resolved.plugin_command_result
            else:
                if not is_command_target_allowed(message):
                    return False, None, True
                if not message.processed_plain_text:
                    return False, None, True  # 没有文本内容，继续处理消息
                text = get_command_text(message)
                # 本体命令与插件命令共用权限校验、执行钩子和结果处理。
                command_result = None if pm_command else component_query_service.find_command_by_text(text)

            if pm_command or command_result:
                command_executor = None
                if pm_command:
                    plugin_name, command_name = PM_COMMAND_ID.rsplit(".", 1)
                    matched_groups = {"manage_command": pm_command}
                    permission = "operator"
                elif command_result is not None:
                    command_executor, matched_groups, command_info = command_result
                    plugin_name = command_info.plugin_name
                    command_name = command_info.name
                    permission = command_info.permission
                else:
                    return False, None, True
                command_id = f"{plugin_name}.{command_name}"
                if pre_resolved is None and is_command_disabled(command_id):
                    logger.info(f"命令 {plugin_name}.{command_name} 已在命令管理中停用，按普通消息处理")
                    return False, None, True

                usage_allowed = pm_command is not None or can_use_plugin(
                    plugin_name,
                    platform=message.platform,
                    user_id=message.message_info.user_info.user_id,
                    session_id=message.session_id,
                )
                if not usage_allowed or (
                    permission == "operator" and not has_command_permission(
                        command_id,
                        message.platform,
                        message.message_info.user_info.user_id,
                        message.session_id,
                        global_config.plugin.permission,
                        global_config.plugin.command_permissions,
                        local_operator=is_local_operator(
                            message.platform,
                            message.message_info.additional_config,
                        ),
                        relayed_by_plugin=is_plugin_relayed(message.message_info.additional_config),
                    )
                ):
                    self._mark_command_message(message, intercept_message_level=1)
                    # 与其他插件命令共用结果处理入口，在那里统一存储，避免权限拒绝时重复入库。
                    if not global_config.plugin.silent_permission_denied:
                        from src.services.send_service import text_to_stream

                        mark_inbound_consumed()
                        await text_to_stream("你没有权限使用此命令。", message.session_id, storage_message=False)
                    return True, "没有权限", False

                message.is_command = True
                before_result, message = await self._invoke_message_hook(
                    "chat.command.before_execute",
                    message,
                    command_name=command_name,
                    plugin_id=plugin_name,
                    matched_groups=dict(matched_groups),
                )
                if before_result.aborted:
                    logger.info(f"命令 {command_name} 跳过执行：{HookAbortedError(before_result)}")
                    return True, None, False

                hook_kwargs = before_result.kwargs
                command_name = str(hook_kwargs.get("command_name", command_name) or command_name)
                plugin_name = str(hook_kwargs.get("plugin_id", plugin_name) or plugin_name)
                matched_groups = (
                    dict(hook_kwargs["matched_groups"])
                    if isinstance(hook_kwargs.get("matched_groups"), dict)
                    else dict(matched_groups)
                )

                try:
                    if pm_command:
                        mark_inbound_consumed()
                        success, response, intercept_message_level = await PluginManagementCommand().execute(
                            matched_groups.get("manage_command", pm_command), message.session_id
                        )
                    elif command_executor is not None:
                        # 获取插件配置后调用插件命令执行器。
                        plugin_config = component_query_service.get_plugin_config(plugin_name)
                        mark_inbound_consumed()
                        success, response, intercept_message_level = await command_executor(
                            message=message,
                            plugin_config=plugin_config,
                            matched_groups=matched_groups,
                        )
                    else:
                        raise RuntimeError("命令执行器缺失")
                    continue_process = not bool(intercept_message_level)
                except Exception as exc:
                    logger.error(f"执行命令时出错: {command_name} - {exc}")
                    logger.error(traceback.format_exc())
                    success = False
                    response = str(exc)
                    intercept_message_level = 1
                    continue_process = False

                after_result, message = await self._invoke_message_hook(
                    "chat.command.after_execute",
                    message,
                    command_name=command_name,
                    plugin_id=plugin_name,
                    matched_groups=dict(matched_groups),
                    success=success,
                    response=response,
                    intercept_message_level=intercept_message_level,
                    continue_process=continue_process,
                )
                after_kwargs = after_result.kwargs
                success = bool(after_kwargs.get("success", success))
                raw_response = after_kwargs.get("response", response)
                response = None if raw_response is None else str(raw_response)
                intercept_message_level = self._coerce_int(
                    after_kwargs.get("intercept_message_level", intercept_message_level),
                    intercept_message_level,
                )
                continue_process = bool(after_kwargs.get("continue_process", continue_process))
                self._mark_command_message(message, intercept_message_level)

                if success:
                    logger.info(f"命令执行成功: {command_name} (拦截等级: {intercept_message_level})")
                else:
                    logger.warning(f"命令执行失败: {command_name} - {response}")

                return True, response, continue_process

            return False, None, True

        except Exception as exc:
            exc.add_note(f"处理命令失败: message_id={message.message_id}")
            raise

    @staticmethod
    def _is_adapter_lifecycle_command_text(command_text: str) -> bool:
        parts = command_text.split()
        return parts[:1] in [["/offline"], ["/online"]] or parts == ["/list", "chat"]

    @staticmethod
    def _is_clear_context_command_text(command_text: str, message_is_local_operator: bool) -> bool:
        if message_is_local_operator:
            return command_text == CLEAR_CONTEXT_COMMAND or command_text.startswith(f"{CLEAR_CONTEXT_COMMAND} ")
        return is_clear_context_command(command_text) and not is_command_disabled(CLEAR_COMMAND_ID)

    @staticmethod
    def _match_enabled_plugin_command(command_text: str) -> Optional[Tuple[Any, Dict[str, Any], Any]]:
        if not command_text:
            return None
        command_result = component_query_service.find_command_by_text(command_text)
        if command_result is None:
            return None
        _, _, command_info = command_result
        if is_command_disabled(f"{command_info.plugin_name}.{command_info.name}"):
            logger.info(f"命令 {command_info.plugin_name}.{command_info.name} 已在命令管理中停用，按普通消息处理")
            return None
        return command_result

    @classmethod
    def _is_command_candidate(cls, message: SessionMessage) -> bool:
        """判断消息是否会进入内置或插件命令链。"""

        if not is_command_target_allowed(message):
            return False
        command_text = get_command_text(message)
        if cls._is_adapter_lifecycle_command_text(command_text):
            return True

        message_is_local_operator = is_local_operator(
            message.platform,
            message.message_info.additional_config,
        )
        if cls._is_clear_context_command_text(command_text, message_is_local_operator):
            return True

        return cls._match_enabled_plugin_command(command_text) is not None

    async def _resolve_inbound_command(self, message: SessionMessage) -> Optional[_ResolvedInboundCommand]:
        """单次解析入站消息命中的未停用内置或插件命令。"""

        if not is_command_target_allowed(message):
            return None
        command_text = get_command_text(message)
        if not command_text:
            return None

        message_is_local_operator = is_local_operator(
            message.platform,
            message.message_info.additional_config,
        )
        if self._is_adapter_lifecycle_command_text(command_text):
            return _ResolvedInboundCommand(
                kind="adapter_lifecycle",
                command_text=command_text,
                is_local_operator=message_is_local_operator,
            )
        if self._is_clear_context_command_text(command_text, message_is_local_operator):
            return _ResolvedInboundCommand(
                kind="clear_context",
                command_text=command_text,
                is_local_operator=message_is_local_operator,
            )
        pm_command = await match_pm_command(command_text)
        if pm_command is not None:
            return _ResolvedInboundCommand(
                kind="pm",
                command_text=command_text,
                pm_command=pm_command,
            )
        plugin_command_result = self._match_enabled_plugin_command(command_text)
        if plugin_command_result is not None:
            return _ResolvedInboundCommand(
                kind="plugin",
                command_text=command_text,
                plugin_command_result=plugin_command_result,
            )
        return None

    async def _process_clear_context_command(self, message: SessionMessage) -> bool:
        """处理内置 ``/clear`` 指令并清空当前聊天流的 Maisaka 上下文。"""

        if not is_command_target_allowed(message):
            return False
        message_is_local_operator = is_local_operator(
            message.platform,
            message.message_info.additional_config,
        )
        command_text = get_command_text(message)
        if not self._is_clear_context_command_text(command_text, message_is_local_operator):
            return False
        return await self._execute_clear_context_command(
            message,
            command_text=command_text,
            message_is_local_operator=message_is_local_operator,
        )

    async def _execute_clear_context_command(
        self,
        message: SessionMessage,
        *,
        command_text: str,
        message_is_local_operator: bool,
    ) -> bool:
        """执行已解析的内置 ``/clear`` 指令。"""

        if not has_command_permission(
            "core.clear",
            message.platform,
            message.message_info.user_info.user_id,
            message.session_id,
            global_config.plugin.permission,
            global_config.plugin.command_permissions,
            local_operator=message_is_local_operator,
            relayed_by_plugin=is_plugin_relayed(message.message_info.additional_config),
        ):
            self._mark_command_message(message, intercept_message_level=1)
            await self._store_intercepted_command_message(message)
            if not global_config.plugin.silent_permission_denied:
                from src.services.send_service import text_to_stream

                await text_to_stream("你没有权限使用此命令。", message.session_id, storage_message=False)
            return True

        from src.services.send_service import text_to_stream

        if message_is_local_operator:
            target_name = command_text[len(CLEAR_CONTEXT_COMMAND) :].strip()
            if not target_name:
                self._mark_command_message(message, intercept_message_level=1)
                await self._store_intercepted_command_message(message)
                await text_to_stream(
                    "控制台中的 /clear 必须指定聊天名，请输入 /clear 后按 Tab 选择。",
                    message.session_id,
                    storage_message=False,
                )
                return True

            session_options = chat_manager.get_named_session_options(
                excluded_platforms={message.platform},
            )
            target_session_id = session_options.get(target_name)
            if target_session_id is None:
                self._mark_command_message(message, intercept_message_level=1)
                await self._store_intercepted_command_message(message)
                await text_to_stream(
                    f"未找到聊天“{target_name}”，请输入 /clear 后按 Tab 选择。",
                    message.session_id,
                    storage_message=False,
                )
                return True

            marker_message = deepcopy(message)
            marker_message.session_id = target_session_id
            marker_message.processed_plain_text = CLEAR_CONTEXT_COMMAND
            mark_clear_context_command(marker_message)
            await store_inbound_message(marker_message)
            had_runtime = await self._clear_chat_history_with_failure_notice(
                target_session_id=target_session_id,
                notice_session_id=message.session_id,
                failure_notice=f"清空“{target_name}”的 Maisaka 历史上下文失败，请查看日志。",
            )
            sent = await text_to_stream(
                f"已清空“{target_name}”的 Maisaka 历史上下文。",
                message.session_id,
                storage_message=False,
            )
            if not sent:
                logger.warning(
                    f"目标聊天上下文已清空，但控制台确认消息发送失败: "
                    f"target_session_id={target_session_id}"
                )
            logger.info(
                f"已通过控制台 /clear 清空 Maisaka 历史上下文: "
                f"chat_name={target_name} session_id={target_session_id} 运行时是否存在={had_runtime}"
            )
            return True

        mark_clear_context_command(message)
        await store_inbound_message(message)
        had_runtime = await self._clear_chat_history_with_failure_notice(
            target_session_id=message.session_id,
            notice_session_id=message.session_id,
            failure_notice="清空上下文失败，请查看日志。",
        )

        sent = await text_to_stream(
            "我暂时失忆了",
            message.session_id,
            storage_message=False,
        )
        if not sent:
            logger.warning(f"Maisaka 历史上下文已清空，但确认消息发送失败: session_id={message.session_id}")
        logger.info(
            f"已通过 /clear 清空 Maisaka 历史上下文: "
            f"session_id={message.session_id} 运行时是否存在={had_runtime}"
        )
        return True

    @staticmethod
    async def _clear_chat_history_with_failure_notice(
        *,
        target_session_id: str,
        notice_session_id: str,
        failure_notice: str,
    ) -> bool:
        """执行会话上下文清理；若失败则尽力发送明确提示并继续向上抛出异常。"""

        from src.services.send_service import text_to_stream

        try:
            return await heartflow_manager.clear_chat_history_context(target_session_id)
        except Exception:
            try:
                sent = await text_to_stream(failure_notice, notice_session_id, storage_message=False)
                if not sent:
                    logger.warning(
                        f"清空历史上下文失败，且失败提示发送未成功: "
                        f"target_session_id={target_session_id} notice_session_id={notice_session_id}"
                    )
            except Exception as notify_exc:
                logger.warning(
                    f"清空历史上下文失败，发送失败提示时再次出错: "
                    f"target_session_id={target_session_id} error={notify_exc}"
                )
            raise

    async def _process_adapter_lifecycle_command(self, message: SessionMessage) -> bool:
        """处理管理员的适配器上下线、聊天暂停与聊天流列表指令。"""

        if not is_command_target_allowed(message):
            return False
        command = get_command_text(message)
        if not self._is_adapter_lifecycle_command_text(command):
            return False
        message_is_local_operator = is_local_operator(
            message.platform,
            message.message_info.additional_config,
        )
        return await self._execute_adapter_lifecycle_command(
            message,
            command=command,
            message_is_local_operator=message_is_local_operator,
        )

    async def _execute_adapter_lifecycle_command(
        self,
        message: SessionMessage,
        *,
        command: str,
        message_is_local_operator: bool,
    ) -> bool:
        """执行已解析的管理员适配器与聊天暂停指令。"""

        parts = command.split()
        from src.services.send_service import text_to_stream
        if not has_plugin_management_permission(
            message.platform,
            message.message_info.user_info.user_id,
            global_config.plugin.permission,
            local_operator=message_is_local_operator,
            relayed_by_plugin=is_plugin_relayed(message.message_info.additional_config),
        ):
            self._mark_command_message(message, intercept_message_level=1)
            await self._store_intercepted_command_message(message)

            if not global_config.plugin.silent_permission_denied:
                await text_to_stream(
                    "你没有权限使用聊天与适配器管理命令。",
                    message.session_id,
                    storage_message=False,
                )
            logger.warning(
                f"已拒绝未授权的适配器管理指令: "
                f"platform={message.platform} user_id={message.message_info.user_info.user_id} command={command}"
            )
            return True

        self._mark_command_message(message, intercept_message_level=1)
        await self._store_intercepted_command_message(message)

        if parts == ["/list", "chat"]:
            # 活跃以当前心流实例为准；暂停或禁言静默会移除实例，因此同时保留这些群聊。
            sessions = sorted(
                (
                    session for session in list(chat_manager.sessions.values())
                    if session.is_group_session and (
                        session.session_id in heartflow_manager.heartflow_chat_list
                        or chat_pause_state.is_paused(session.session_id, True)
                        or bot_mute_manager.is_muted(session.session_id)
                    )
                ),
                key=lambda session: (session.platform, session.session_id),
            )
            lines = [f"活跃及已暂停/禁言静默的群聊共 {len(sessions)} 个："]
            for session in sessions:
                name = chat_manager.get_session_name(session.session_id) or session.group_id or session.user_id
                kind = "群聊" if session.is_group_session else "私聊"
                if chat_pause_state.is_paused(session.session_id, session.is_group_session):
                    status = "已暂停"
                elif bot_mute_manager.is_muted(session.session_id):
                    status = "禁言静默"
                else:
                    status = "未暂停"
                lines.append(f"{name} [{session.platform} / {kind} / {status}]\nID: {session.session_id}")
            # 分批发送，避免聊天流较多时超出平台单条消息限制。
            for start in range(0, len(lines), 10):
                if not await text_to_stream("\n\n".join(lines[start:start + 10]), message.session_id, storage_message=False):
                    logger.warning(f"聊天流列表发送失败: session_id={message.session_id}")
                    break
            return True

        if len(parts) > 1:
            if len(parts) != 2:
                response = "用法：/offline group|private|<聊天流ID>；/online group|private|<聊天流ID>；/list chat"
            else:
                target = parts[1]
                paused = parts[0] == "/offline"
                session = chat_manager.get_session_by_session_id(target) if target not in {"group", "private"} else None
                if target not in {"group", "private"} and session is None:
                    response = "未找到该聊天流，请通过 /list chat 获取完整聊天流 ID（不是群号或用户号）。"
                else:
                    if session is not None:
                        chat_pause_state.set_session(session.session_id, session.is_group_session, paused)
                        name = chat_manager.get_session_name(session.session_id) or session.session_id
                    else:
                        chat_pause_state.set_type(target == "group", paused)
                        name = "全部群聊" if target == "group" else "全部私聊"
                    if paused:
                        await heartflow_manager.stop_paused_chats()
                    response = f"已{'暂停' if paused else '解除暂停'} {name} 的聊天回复。管理命令仍可用；重启后暂停状态解除。"
                    if not paused:
                        if session is not None and bot_mute_manager.is_muted(session.session_id):
                            response += "当前仍处于禁言静默，禁言解除后恢复回复。"
                        else:
                            response += "实际回复仍遵循原有配置。"
            await text_to_stream(response, message.session_id, storage_message=False)
            return True

        command = parts[0]
        remote_offline_command = command == "/offline" and not message_is_local_operator
        if remote_offline_command:
            sent = await text_to_stream(
                "正在关闭全部适配器插件；操作结果将记录在主程序日志中。恢复适配器请使用本地控制台 /online。",
                message.session_id,
                storage_message=False,
            )
            if not sent:
                logger.warning(
                    f"适配器关闭前确认消息发送失败，已取消执行: session_id={message.session_id}"
                )
                return True

        runtime_manager = self._get_runtime_manager()
        if command == "/offline":
            result = await runtime_manager.take_adapters_offline()
            if result.changed_plugin_ids:
                response = f"已关闭适配器插件：{', '.join(result.changed_plugin_ids)}。"
            elif result.failed_plugins:
                response = "适配器插件关闭失败。"
            elif result.pending_plugin_ids:
                response = "适配器插件已处于离线状态。"
            else:
                response = "当前没有已加载的适配器插件。"
        else:
            result = await runtime_manager.bring_adapters_online()
            if result.changed_plugin_ids:
                response = f"已恢复适配器插件：{', '.join(result.changed_plugin_ids)}。"
            elif result.failed_plugins:
                response = "适配器插件恢复失败。"
            else:
                response = "当前没有等待恢复的适配器插件。"

        if result.failed_plugins:
            failure_details = "；".join(
                f"{plugin_id}: {reason}"
                for plugin_id, reason in sorted(result.failed_plugins.items())
            )
            response = f"{response} 失败详情：{failure_details}"

        if not remote_offline_command:
            sent = await text_to_stream(
                response,
                message.session_id,
                storage_message=False,
            )
            if not sent:
                logger.warning(f"适配器运行状态已变更，但确认消息发送失败: session_id={message.session_id}")
        logger.info(
            f"已执行适配器管理指令 {command}: "
            f"source={'local_console' if message_is_local_operator else message.platform} result={response}"
        )
        return True

    @staticmethod
    def _mark_command_message(message: SessionMessage, intercept_message_level: int) -> None:
        """标记消息已经被命令链消费。

        Args:
            message: 待标记的会话消息。
            intercept_message_level: 命令设置的拦截级别。
        """

        message.is_command = True
        message.message_info.additional_config["intercept_message_level"] = intercept_message_level

    @staticmethod
    async def _store_intercepted_command_message(message: SessionMessage) -> None:
        """将被命令链拦截的消息写入数据库。

        Args:
            message: 已完成命令处理的会话消息。
        """

        await store_inbound_message(message)

    async def _handle_command_processing_result(
        self,
        message: SessionMessage,
        cmd_result: Optional[str],
        continue_process: bool,
    ) -> bool:
        """处理命令链结果并决定是否终止主消息链。

        Args:
            message: 当前命令消息。
            cmd_result: 命令响应文本。
            continue_process: 是否继续后续主链处理。

        Returns:
            bool: ``True`` 表示已经终止后续主链。
        """

        if continue_process:
            return False

        await self._store_intercepted_command_message(message)
        logger.info(f"命令处理完成，跳过后续消息处理: {cmd_result}")
        return True

    async def echo_message_process(self, raw_data: Dict[str, Any]) -> None:
        """处理消息回送 ID 对应关系。

        Args:
            raw_data: 平台适配器上报的原始回送载荷。
        """

        message_data: Dict[str, Any] = raw_data.get("content", {})
        if not message_data:
            return
        message_type = message_data.get("type")
        if message_type != "echo":
            return
        mmc_message_id = message_data.get("echo")
        actual_message_id = message_data.get("actual_id")
        normalized_mmc_message_id = str(mmc_message_id or "").strip()
        normalized_actual_message_id = str(actual_message_id or "").strip()
        if not normalized_mmc_message_id or not normalized_actual_message_id:
            return

        updated = await MessageUtils.update_message_id_async(
            old_message_id=normalized_mmc_message_id,
            new_message_id=normalized_actual_message_id,
        )
        if updated:
            logger.debug(f"收到回送消息ID: {normalized_mmc_message_id} -> {normalized_actual_message_id}")
            return

        logger.debug(
            f"收到回送消息 ID，但未找到可回填的本地消息: {normalized_mmc_message_id} -> {normalized_actual_message_id}"
        )

    async def message_process(self, message_data: Dict[str, Any]) -> None:
        """处理统一格式的入站消息字典。

        Args:
            message_data: 适配器整理后的统一消息字典。
        """
        received_at = datetime.now()

        if not isinstance(message_data, dict):
            logger.error(f"预处理消息失败: 入站消息必须为 dict，实际类型为 {type(message_data).__name__}")
            return

        message_info = message_data.get("message_info")
        if not isinstance(message_info, dict):
            keys_summary = sorted(str(key) for key in message_data.keys())
            logger.error(
                "预处理消息失败: 入站消息缺少有效的 message_info 字典，"
                f"keys={keys_summary}, message_info_type={type(message_info).__name__}"
            )
            return

        group_info = message_info.get("group_info")
        if isinstance(group_info, dict) and group_info.get("group_id") is not None:
            group_info["group_id"] = str(group_info["group_id"])
        user_info = message_info.get("user_info")
        if isinstance(user_info, dict) and user_info.get("user_id") is not None:
            user_info["user_id"] = str(user_info["user_id"])
        # print(message_data)
        # logger.debug(str(message_data))
        maim_raw_message = MessageBase.from_dict(message_data)
        # MessageBase 不保留顶层归属字段，必须从原始字典解析并传入内部消息。
        route_key = RouteKeyFactory.from_message_dict(
            {**message_data, "platform": maim_raw_message.message_info.platform}
        )
        message = SessionMessage.from_maim_message(
            maim_raw_message, route_key=route_key, received_at=received_at
        )

        # 字典入口可能由另一次分发中的插件调用，每条消息单独记录提交状态。
        delivery = InboundDelivery(key=None)
        token = current_delivery.set(delivery)
        try:
            await self.receive_message(message)
        except Exception as exc:
            if delivery.consumed:
                raise RuntimeError(f"消息 {message.message_id} 已接收，后续处理失败，请勿重复发送：{exc}") from exc
            raise
        finally:
            current_delivery.reset(token)

    async def receive_message(self, message: SessionMessage) -> None:
        await run_on_main_loop(self._receive_with_migration_gate(message))

    async def _receive_with_migration_gate(self, message: SessionMessage) -> None:
        """迁移期间等待该聊天流恢复，消息仍由原入站协程持有。"""
        from src.person_info.identity import normalize_message_identity
        from src.services.chat_migration_gate import chat_migration_gate

        try:
            await bot_mute_manager.start()
        except Exception as exc:
            logger.warning(f"启动机器人禁言静默状态失败: {exc}")
        await to_thread(normalize_message_identity, message)
        session_id = chat_manager.resolve_inbound_session_id(message)
        message.session_id = session_id
        async with chat_migration_gate.activity(session_id):
            await self._receive_message(message)

    async def _receive_message(self, message: SessionMessage) -> None:
        """处理单条入站会话消息。

        Args:
            message: 待处理的会话消息。
        """

        if message.received_at is None:
            message.received_at = datetime.now()
        try:
            if not message.session_id:
                message.session_id = chat_manager.resolve_inbound_session_id(message)

            image_process_report = await to_thread(
                process_received_images_in_message,
                message.raw_message.components,
            )
            if image_process_report.compressed_count or image_process_report.discarded_count:
                image_process_details = []
                if image_process_report.compressed_count:
                    image_process_details.append(
                        f"压缩 {image_process_report.compressed_count} 张，"
                        f"{image_process_report.original_bytes / 1024:.1f}KB -> "
                        f"{image_process_report.compressed_bytes / 1024:.1f}KB"
                    )
                if image_process_report.discarded_count:
                    image_process_details.append(
                        f"丢弃 {image_process_report.discarded_count} 张，"
                        f"{image_process_report.discarded_bytes / 1024:.1f}KB"
                    )
                logger.info(
                    f"消息 {message.message_id} 入站过大图片处理完成: "
                    f"{'；'.join(image_process_details)}"
                )

            before_process_result, message = await self._invoke_message_hook(
                "chat.receive.before_process",
                message,
            )
            if before_process_result.aborted:
                logger.info(f"消息 {message.message_id} 在预处理前中止：{HookAbortedError(before_process_result)}")
                return

            # 处理消息内容，识别表情包等二进制数据并转化为文本描述。
            # 如果 Maisaka 需要直接消费图片，会在后续构建 prompt 时按需回填图片二进制数据，
            # 这里不再复制整条原始消息。
            # 入站主链优先保证消息尽快入队，避免图片、表情包、语音分析阻塞适配器超时。
            await message.process(
                enable_heavy_media_analysis=False,
                enable_voice_transcription=global_config.voice.enable_asr,
            )
            after_process_result, message = await self._invoke_message_hook(
                "chat.receive.after_process",
                message,
            )
            if after_process_result.aborted:
                logger.info(f"消息 {message.message_id} 在预处理后中止：{HookAbortedError(after_process_result)}")
                return

            # 机器人自身被禁言或群全体禁言时，记录该会话的禁言静默状态；
            # 消息仍走后续入库链路，禁言解除或到期后自动恢复。
            try:
                await bot_mute_manager.on_message(message)
            except Exception as exc:
                logger.warning(f"处理机器人禁言状态事件失败: {exc}")

            group_info = message.message_info.group_info
            user_info = message.message_info.user_info

            # 已注册且未停用的命令优先进入命令链；普通消息仍需先通过聊天过滤。
            text = message.processed_plain_text or ""
            resolved_command = await self._resolve_inbound_command(message)
            if resolved_command is None:
                is_banned, word = MessageUtils.check_ban_words(text)
                if is_banned:
                    chat_name = group_info.group_name if group_info else "私聊"
                    logger.info(f"[{chat_name}]{user_info.user_nickname}:{text}")
                    logger.info(f"[过滤词识别]消息中含有{word}，filtered")
                    return
                is_banned_regex, pattern = MessageUtils.check_ban_regex(text)
                if is_banned_regex:
                    chat_name = group_info.group_name if group_info else "私聊"
                    logger.info(f"[{chat_name}]{user_info.user_nickname}:{text}")
                    logger.info(f"[正则表达式过滤]消息匹配到{pattern}，filtered")
                    return

            # Hook 处理后按正式路由一次完成消息注册和会话创建。
            await chat_manager.register_and_get_session(message)

            platform = message.platform
            user_id = user_info.user_id

            from src.desktop_pet.service import desktop_pet_service

            desktop_pet_service.notify_user_message(platform, user_id, is_group=group_info is not None)

            from src.files.service import get_file_service

            await get_file_service().ingest(message)

            if resolved_command is not None:
                if resolved_command.kind == "adapter_lifecycle":
                    await self._execute_adapter_lifecycle_command(
                        message,
                        command=resolved_command.command_text,
                        message_is_local_operator=resolved_command.is_local_operator,
                    )
                    return

                # 调试用内置指令需要先写入持久化清理边界，再停止当前运行时，
                # 避免并发消息或进程重启重新带回清理前的短期上下文。
                if resolved_command.kind == "clear_context":
                    await self._execute_clear_context_command(
                        message,
                        command_text=resolved_command.command_text,
                        message_is_local_operator=resolved_command.is_local_operator,
                    )
                    return

                # 命令处理 - 分发本体管理命令及插件注册的命令。
                # 命令处理器内部自行决定是否回复消息，这里只负责流程分发与拦截。
                is_command, cmd_result, continue_process = await self._process_commands(
                    message,
                    pre_resolved=resolved_command,
                )

                # 如果是命令且不需要继续处理，则直接返回，避免落入 HeartFlow / MaiSaka。
                if is_command and await self._handle_command_processing_result(message, cmd_result, continue_process):
                    return

            chat_kind = "私聊" if group_info is None else "群聊"
            logger.debug(f"[{chat_kind}]检测到{chat_kind}消息，路由到 Maisaka")
            await self.heartflow_message_receiver.process_message(message)

        except Exception as exc:
            exc.add_note(f"预处理消息失败: message_id={message.message_id}")
            raise


# 创建全局ChatBot实例
chat_bot = ChatBot()
