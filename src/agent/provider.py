"""外接 Agent 传话、状态观测与任务生命周期控制工具。"""

from typing import Any, Dict, List, Optional

import asyncio
import json
import traceback

from src.core.local_operator import build_scoped_user_id, normalize_operator_permissions
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
)

from . import messaging
from .service import AgentService, agent_service

CHAT_TOOLS = {"agent_talk", "agent_status", "agent_cancel"}


def tool_specs(*, include_inbound_files: bool = True) -> List[ToolSpec]:
    talk_description = (
        "与独立 Agent 双向图文传话，并支持 Agent 向聊天回传文件。普通聊天 target 留空；"
        "Agent 回信填写 agent_chats 返回的真实 session_id。回执表示入队并触发 Planner，不代表已经向 IM 发言。"
        if include_inbound_files
        else "与独立 Agent 双向图文传话。普通聊天 target 留空；"
        "Agent 回信填写 agent_chats 返回的真实 session_id。回执表示入队并触发 Planner，不代表已经向 IM 发言。"
    )
    talk_properties: Dict[str, Any] = {
        "text": {
            "type": "string",
            "description": "传话正文；与 images/files 至少填写一项。"
            if include_inbound_files
            else "传话正文；与 images 至少填写一项。",
        },
        "target": {"type": "string"},
        "images": {
            "type": "array",
            "items": {"type": "string"},
            "description": "普通聊天填写当前带图消息 ID 或图片 hash；Agent 填工作目录图片路径。",
        },
    }
    if include_inbound_files:
        talk_properties["files"] = {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "仅 Agent 回传文件时填写：Agent 工作目录内的文件路径、data:<mime>;name=<文件名>;base64,..."
                "（单条及单次调用合计不超过 2 MiB）或公开 HTTP(S) 文件链接。"
                "附件仅登记到目标聊天，不会自动发送，需由聊天 Planner 调用 files_send 交付。"
            ),
        }
    definitions = [
        (
            "agent_talk",
            talk_description,
            talk_properties,
            [],
        ),
        (
            "agent_status",
            "查看 Agent 后端运行状态、当前聊天的在途任务、排队位置、待审批权限、最近工具活动与 ACP 计划步骤。",
            {},
            [],
        ),
        (
            "agent_cancel",
            "取消排队中或正在执行的外接 Agent 任务，不影响其他聊天。普通聊天仅可取消本聊天发起的任务；留空 task_id 时取消本聊天当前运行中的回合。",
            {
                "task_id": {"type": "string", "description": "要取消的任务 ID；留空时取消当前会话运行中的回合。"},
                "target": {"type": "string", "description": "仅 Agent 自身调用时可指定目标会话 scope_key。"},
            },
            [],
        ),
        (
            "agent_reset_session",
            "重置外部 ACP 会话上下文，使下一次任务重新建立全新外部会话。仅限 WebUI、受信任 Agent 或明确在 allow_users 中的私聊用户调用；群聊默认禁止通过对话重置。",
            {
                "target": {"type": "string", "description": "仅 Agent 自身调用时可指定目标会话 scope_key。"},
            },
            [],
        ),
        ("agent_chats", "列出已加载的真实聊天流及其名称和最近活跃时间。", {}, []),
        (
            "agent_recent",
            "读取真实聊天流历史，limit 默认 20，0 为全部。",
            {
                "target": {"type": "string"},
                "limit": {"type": "integer", "minimum": 0, "default": 20},
            },
            ["target"],
        ),
    ]
    return [
        ToolSpec(
            name=name,
            description=description,
            provider_name="agent",
            provider_type="builtin",
            parameters_schema={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            metadata={"visibility": "deferred"},
        )
        for name, description, properties, required in definitions
    ]


class AgentToolProvider:
    provider_name = "agent"
    provider_type = "builtin"

    def __init__(self, service: AgentService = agent_service) -> None:
        self.service = service

    def _allowed_chat(self, context: Optional[ToolAvailabilityContext | ToolExecutionContext]) -> bool:
        """按聊天类型检查白名单，Agent 自身会话始终放行。"""
        if context is not None and context.session_id and context.session_id == self.service.agent_id:
            return True
        users, groups = self.service.config.allow_users, self.service.config.allow_groups
        if not users and not groups:
            return True
        if context is None:
            return False
        if context.is_group_chat or context.group_id:
            target = build_scoped_user_id(context.platform, context.group_id)
            return bool(target) and target in normalize_operator_permissions(groups)
        target = build_scoped_user_id(context.platform, context.user_id)
        return bool(target) and target in normalize_operator_permissions(users)

    def _can_reset_session(self, context: Optional[ToolAvailabilityContext | ToolExecutionContext]) -> bool:
        """破坏性会话重置仅允许 Agent 自身受信任会话或明确在 allow_users 中的私聊用户；群聊默认禁用。"""
        if context is None:
            return False
        if context.session_id and context.session_id == self.service.agent_id:
            return True
        if context.is_group_chat or context.group_id:
            return False
        users = normalize_operator_permissions(self.service.config.allow_users)
        if not users:
            return False
        target = build_scoped_user_id(context.platform, context.user_id)
        return bool(target) and target in users

    async def list_tools(self, context: Optional[ToolAvailabilityContext] = None) -> List[ToolSpec]:
        if not self.service.config.enabled:
            return []
        if not self._allowed_chat(context):
            return []
        trusted = context is not None and context.session_id == self.service.agent_id
        can_reset = self._can_reset_session(context)
        tools = []
        for spec in tool_specs(include_inbound_files=trusted):
            if not trusted:
                if spec.name == "agent_reset_session":
                    if not can_reset:
                        continue
                elif spec.name not in CHAT_TOOLS:
                    continue
            if trusted:
                spec.metadata["visibility"] = "visible"
            tools.append(spec)
        return tools

    async def invoke(
        self,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> ToolExecutionResult:
        try:
            if context is None:
                raise PermissionError("Agent 工具需要可信执行上下文。")
            if not self._allowed_chat(context):
                raise PermissionError("当前聊天没有指挥外接 Agent 的权限。")
            self.service.require_agent()
            name, args = invocation.tool_name, invocation.arguments
            trusted = context.session_id == self.service.agent_id
            if name == "agent_reset_session":
                if not self._can_reset_session(context):
                    raise PermissionError("群聊或未显式授权的私聊不支持通过对话重置外部 Agent 会话，请在 WebUI 操作。")
            elif name not in CHAT_TOOLS:
                self.service.require_owner(context.session_id)
            result: Dict[str, Any]
            if name == "agent_talk":
                raw_text = args.get("text", "")
                if raw_text is None:
                    raw_text = ""
                if not isinstance(raw_text, str):
                    raise ValueError("text 必须为字符串。")
                raw_target = args.get("target", "")
                if raw_target is None:
                    raw_target = ""
                if not isinstance(raw_target, str):
                    raise ValueError("target 必须为字符串。")
                result = await messaging.tell(
                    self.service,
                    context.session_id,
                    raw_text,
                    raw_target,
                    args.get("images"),
                    args.get("files"),
                )
            elif name == "agent_status":
                result = self.service.status(chat_id=None if trusted else context.session_id)
            elif name == "agent_cancel":
                result = await self.service.cancel_task(
                    task_id=args.get("task_id", ""),
                    scope_key=args.get("target", "") if trusted else "",
                    caller_chat_id=None if trusted else context.session_id,
                )
            elif name == "agent_reset_session":
                result = await self.service.reset_session(
                    scope_key=args.get("target", "") if trusted else "",
                    caller_chat_id=None if trusted else context.session_id,
                )
            elif name == "agent_chats":
                result = {"chats": messaging.chats()}
            elif name == "agent_recent":
                result = await messaging.recent(args["target"], args.get("limit", 20))
            else:
                raise ValueError(f"未知 Agent 工具：{name}")
            return ToolExecutionResult(
                tool_name=name,
                success=result.get("success", True),
                content=await asyncio.to_thread(json.dumps, result, ensure_ascii=False),
                structured_content=result,
                error_message=result.get("error", ""),
            )
        except (OSError, RuntimeError, ValueError, KeyError, PermissionError):
            return ToolExecutionResult(
                tool_name=invocation.tool_name,
                success=False,
                error_message=traceback.format_exc(),
            )

    async def close(self) -> None:
        """关闭普通聊天不结束独立 Agent。"""
