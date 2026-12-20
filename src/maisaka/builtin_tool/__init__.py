"""Maisaka 内置工具聚合入口。"""

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Dict, List, Literal, Optional, Set

from src.config.config import global_config, model_config
from src.config.image_memory import is_image_memory_enabled
from src.core.tooling import ToolAvailabilityContext, ToolExecutionContext, ToolExecutionResult, ToolInvocation, ToolSpec
from src.llm_models.payload_content.tool_option import ToolDefinitionInput

from .context import BuiltinToolRuntimeContext
from .query_memory import get_tool_spec as get_query_memory_tool_spec
from .query_memory import handle_tool as handle_query_memory_tool
from .query_image_memory import get_tool_spec as get_query_image_memory_tool_spec
from .query_image_memory import handle_tool as handle_query_image_memory_tool
from .query_person_profile import get_tool_spec as get_query_person_profile_tool_spec
from .query_person_profile import handle_tool as handle_query_person_profile_tool
from .read_tool_result import get_tool_spec as get_read_tool_result_tool_spec
from .read_tool_result import handle_tool as handle_read_tool_result_tool
from .reply import get_tool_spec as get_reply_tool_spec
from .reply import handle_tool as handle_reply_tool
from .schedule import get_tool_spec as get_schedule_tool_spec
from .schedule import handle_tool as handle_schedule_tool
from .subagent import get_status_tool_spec as get_subagent_status_tool_spec
from .subagent import get_stop_tool_spec as get_subagent_stop_tool_spec
from .subagent import get_tool_spec as get_subagent_tool_spec
from .subagent import handle_status_tool as handle_subagent_status_tool
from .subagent import handle_stop_tool as handle_subagent_stop_tool
from .subagent import handle_tool as handle_subagent_tool
from .tool_search import get_tool_spec as get_tool_search_tool_spec
from .tool_search import handle_tool as handle_tool_search_tool
from .view_forward_message import get_tool_spec as get_view_forward_message_tool_spec
from .view_forward_message import handle_tool as handle_view_forward_message_tool
from .wait import get_tool_spec as get_wait_tool_spec
from .wait import handle_tool as handle_wait_tool

BuiltinToolHandler = Callable[[ToolInvocation, Optional[ToolExecutionContext]], Awaitable[ToolExecutionResult]]
BuiltinToolRawHandler = Callable[
    [BuiltinToolRuntimeContext, ToolInvocation, Optional[ToolExecutionContext]],
    Awaitable[ToolExecutionResult],
]
BuiltinToolVisibility = Literal["visible", "deferred"]


@dataclass(frozen=True)
class BuiltinToolEntry:
    """内置工具目录项，集中声明工具与默认可见性。"""

    name: str
    get_spec: Callable[[], ToolSpec]
    handle_tool: BuiltinToolRawHandler
    visibility: BuiltinToolVisibility = "visible"

    def build_spec(self, context: Optional[ToolAvailabilityContext] = None) -> ToolSpec:
        """生成带统一可见性元数据的工具声明。"""

        if self.name == "reply":
            tool_spec = get_reply_tool_spec(context)
        elif self.name == "schedule":
            tool_spec = get_schedule_tool_spec(context)
        else:
            tool_spec = self.get_spec()
        tool_spec = deepcopy(tool_spec)
        tool_spec.metadata["visibility"] = self.visibility
        return tool_spec


def _get_query_memory_tool_spec() -> ToolSpec:
    """根据配置生成 query_memory 工具声明。"""

    return get_query_memory_tool_spec(
        enabled=bool(
            global_config.a_memorix.plugin.enabled and global_config.a_memorix.integration.enable_memory_query_tool
        )
    )


def _get_query_person_profile_tool_spec() -> ToolSpec:
    """根据配置生成 query_person_profile 工具声明。"""

    return get_query_person_profile_tool_spec(
        enabled=bool(
            global_config.a_memorix.plugin.enabled
            and global_config.a_memorix.integration.enable_person_profile_query_tool
        )
    )


def _get_query_image_memory_tool_spec() -> ToolSpec:
    return get_query_image_memory_tool_spec(enabled=is_image_memory_enabled())


BUILTIN_TOOL_ENTRIES: List[BuiltinToolEntry] = [
    BuiltinToolEntry("wait", get_wait_tool_spec, handle_wait_tool),
    BuiltinToolEntry("reply", get_reply_tool_spec, handle_reply_tool),
    BuiltinToolEntry("schedule", get_schedule_tool_spec, handle_schedule_tool),
    BuiltinToolEntry(
        "view_forward_message",
        get_view_forward_message_tool_spec,
        handle_view_forward_message_tool,
        visibility="deferred",
    ),
    BuiltinToolEntry("query_memory", _get_query_memory_tool_spec, handle_query_memory_tool),
    BuiltinToolEntry("query_image_memory", _get_query_image_memory_tool_spec, handle_query_image_memory_tool),
    BuiltinToolEntry("query_person_profile", _get_query_person_profile_tool_spec, handle_query_person_profile_tool),
    BuiltinToolEntry("tool_search", get_tool_search_tool_spec, handle_tool_search_tool),
    BuiltinToolEntry("subagent", get_subagent_tool_spec, handle_subagent_tool),
    BuiltinToolEntry("subagent_status", get_subagent_status_tool_spec, handle_subagent_status_tool),
    BuiltinToolEntry("subagent_stop", get_subagent_stop_tool_spec, handle_subagent_stop_tool),
    BuiltinToolEntry("read_tool_result", get_read_tool_result_tool_spec, handle_read_tool_result_tool),
]


def _get_builtin_tool_entries(
    *,
    visibility: Optional[BuiltinToolVisibility] = None,
) -> List[BuiltinToolEntry]:
    """按配置与可见性筛选内置工具目录项。"""

    entries = [entry for entry in BUILTIN_TOOL_ENTRIES if _is_builtin_tool_enabled_by_config(entry)]
    if visibility is not None:
        entries = [entry for entry in entries if entry.visibility == visibility]
    return entries


def _is_builtin_tool_enabled_by_config(entry: BuiltinToolEntry) -> bool:
    """根据全局配置判断内置工具是否应暴露。"""

    if entry.name in {"subagent", "subagent_status", "subagent_stop"}:
        return global_config.capabilities.planner_subagent
    if entry.name == "read_tool_result":
        # 记忆预览、长结果整理和统一联网工具都会暂存原文，需要保留回查入口。
        return (
            global_config.capabilities.tool_result_condense
            or bool(model_config.model_task_config.web_search.model_list)
            or (global_config.a_memorix.plugin.enabled and global_config.a_memorix.integration.enable_memory_query_tool)
        )
    return True


def get_builtin_tool_visibility(tool_spec: ToolSpec) -> BuiltinToolVisibility:
    """读取工具声明里的可见性。"""

    if str(tool_spec.metadata.get("visibility") or "").strip() == "deferred":
        return "deferred"
    return "visible"


def is_builtin_tool_in_action_stage(tool_spec: ToolSpec, *, passive_replyer: bool = False) -> bool:
    """判断内置工具是否属于当前模式的 Planner 工具集。"""

    return not (passive_replyer and tool_spec.name == "reply")


def get_all_builtin_tool_specs(context: Optional[ToolAvailabilityContext] = None) -> List[ToolSpec]:
    """获取全部内置工具声明。"""

    return [entry.build_spec(context) for entry in _get_builtin_tool_entries()]


def get_blocked_builtin_tools(context: Optional[ToolAvailabilityContext]) -> Set[str]:
    """获取插件在当前会话禁用的 MaiSaka 内置工具名称。"""
    from src.plugin_runtime.integration import get_plugin_runtime_manager

    return get_plugin_runtime_manager().get_blocked_builtin_tools(context)


def get_builtin_tools(
    context: Optional[ToolAvailabilityContext] = None, *, passive_replyer: bool = False,
) -> List[ToolDefinitionInput]:
    """获取默认暴露给模型层的内置工具定义。"""

    blocked_tools = get_blocked_builtin_tools(context)
    tool_specs = [
        entry.build_spec(context)
        for entry in _get_builtin_tool_entries(visibility="visible")
        if entry.name not in blocked_tools
    ]
    return [
        tool_spec.to_llm_definition() for tool_spec in tool_specs
        if tool_spec.enabled and is_builtin_tool_in_action_stage(tool_spec, passive_replyer=passive_replyer)
    ]


def build_builtin_tool_handlers(tool_ctx: BuiltinToolRuntimeContext) -> Dict[str, BuiltinToolHandler]:
    """构建内置工具处理器映射。"""

    return {
        entry.name: lambda invocation, context=None, entry=entry: entry.handle_tool(tool_ctx, invocation, context)
        for entry in BUILTIN_TOOL_ENTRIES
    }
