"""Focus 工具声明与路由：模型显式指定会话，原 Provider 继续接收原生参数。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from jsonschema import ValidationError, validate

import asyncio
import json

from src.config.config import global_config
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolIdentity,
    ToolInvocation,
    ToolSpec,
)
from src.llm_models.payload_content.tool_option import ToolDefinitionInput
from src.maisaka.builtin_tool import get_builtin_tool_visibility, is_builtin_tool_in_action_stage

if TYPE_CHECKING:
    from src.maisaka.runtime import MaisakaHeartFlowChatting
    from .group_runtime import FocusGroupRuntime


def availability_context(runtime: MaisakaHeartFlowChatting) -> ToolAvailabilityContext:
    stream = runtime.chat_stream
    return ToolAvailabilityContext(
        session_id=runtime.session_id,
        stream_id=runtime.session_id,
        is_group_chat=stream.is_group_session,
        group_id=stream.group_id or "",
        user_id=stream.user_id or "",
        platform=stream.platform,
        is_focus=True,
    )


def execution_context(runtime: MaisakaHeartFlowChatting, reasoning: str) -> ToolExecutionContext:
    scope = availability_context(runtime)
    return ToolExecutionContext(
        session_id=scope.session_id,
        stream_id=scope.stream_id,
        reasoning=reasoning,
        is_group_chat=scope.is_group_chat,
        group_id=scope.group_id,
        user_id=scope.user_id,
        platform=scope.platform,
        is_focus=True,
    )


def _prefix_local_refs(value: Any, prefix: str) -> Any:
    """包装参数或合并定义时同步移动本地引用，避免 $defs 指向另一会话的 schema。"""
    if isinstance(value, list):
        return [_prefix_local_refs(item, prefix) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        key: prefix + item[1:]
        if key == "$ref" and isinstance(item, str) and item.startswith("#/")
        else _prefix_local_refs(item, prefix)
        for key, item in value.items()
    }


def routed_schema(spec: ToolSpec, session_id: str) -> Dict[str, Any]:
    native_schema = deepcopy(spec.parameters_schema or {"type": "object", "properties": {}})
    # MCP/插件可能本来就有名为 session_id 的业务参数；使用容器保留它的原义。
    if "session_id" in native_schema.get("properties", {}):
        schema: Dict[str, Any] = {
            "type": "object",
            "properties": {"tool_arguments": _prefix_local_refs(native_schema, "#/properties/tool_arguments")},
            "required": ["tool_arguments"],
            "additionalProperties": False,
        }
    else:
        schema = native_schema
    schema.setdefault("properties", {})["session_id"] = {
        "type": "string",
        "enum": [session_id],
        "description": "目标聊天的真实 session_id；必须从共享组会话列表或消息来源中选择。",
    }
    schema["required"] = list(dict.fromkeys([*schema.get("required", []), "session_id"]))
    return schema


@dataclass
class FocusToolRoute:
    spec: ToolSpec
    variants: Dict[str, ToolSpec]


class FocusToolRouter:
    def __init__(self, group: FocusGroupRuntime) -> None:
        self.group = group
        self.routes: Dict[str, FocusToolRoute] = {}

    async def refresh(self) -> List[ToolSpec]:
        """合并各会话的工具，保留权限差异与同名工具的来源身份。"""
        identities: Dict[ToolIdentity, str] = {}
        routes: Dict[str, FocusToolRoute] = {}
        for session_id, runtime in list(self.group.members.items()):
            if not self.group.is_member_valid(runtime):
                continue
            specs = await runtime._tool_registry.list_tools(availability_context(runtime))
            for original in specs:
                if original.provider_name == "maisaka_builtin" and not is_builtin_tool_in_action_stage(original):
                    continue
                identity = original.identity
                name = identities.get(identity)
                if name is None:
                    name = original.name
                    if name in routes:
                        suffix = sha256(json.dumps(identity).encode()).hexdigest()[:12]
                        name = f"{name[:51]}_{suffix}"
                    identities[identity] = name
                    spec = deepcopy(original)
                    spec.name = name
                    routes[name] = FocusToolRoute(spec, {})
                routes[name].variants[session_id] = original
        self.routes = routes
        for route in routes.values():
            variants = [routed_schema(spec, session_id) for session_id, spec in route.variants.items()]
            native_schemas = [spec.parameters_schema for spec in route.variants.values()]
            if all(schema == native_schemas[0] for schema in native_schemas):
                route.spec.parameters_schema = variants[0]
                route.spec.parameters_schema["properties"]["session_id"]["enum"] = sorted(route.variants)
            else:
                # 对模型展示参数并集，执行时仍按目标会话严格校验。
                # 保持工具根层为普通 object；嵌套引用按变体隔离，避免定义同名覆盖。
                properties: Dict[str, List[Dict[str, Any]]] = {}
                definitions = {}
                for index, variant in enumerate(variants):
                    name = f"session_variant_{index}"
                    scoped = _prefix_local_refs(variant, f"#/$defs/{name}")
                    definitions[name] = scoped
                    for key, value in scoped.get("properties", {}).items():
                        if value not in properties.setdefault(key, []):
                            properties[key].append(value)
                schema = {
                    "type": "object",
                    "required": [
                        name
                        for name in variants[0]["required"]
                        if all(name in variant["required"] for variant in variants)
                    ],
                    "$defs": definitions,
                    "properties": {
                        key: values[0] if len(values) == 1 else {"anyOf": values} for key, values in properties.items()
                    },
                }
                schema["properties"]["session_id"] = {"type": "string", "enum": sorted(route.variants)}
                route.spec.parameters_schema = schema
        for session_id, runtime in self.group.members.items():
            runtime.update_deferred_tool_specs(
                [
                    route.spec
                    for route in routes.values()
                    if session_id in route.variants and not self.is_default_visible(route.spec)
                ]
            )
        return [route.spec for route in routes.values()]

    @staticmethod
    def is_default_visible(spec: ToolSpec) -> bool:
        if spec.provider_name == "maisaka_builtin":
            return is_builtin_tool_in_action_stage(spec) and get_builtin_tool_visibility(spec) == "visible"
        return spec.metadata.get("visibility") == "visible"

    def knowledge_chat_ids(self) -> List[str]:
        """只向 Planner 提供当前可使用内置知识检索的会话目录。"""
        return sorted(
            {
                sid
                for route in self.routes.values()
                for sid, spec in route.variants.items()
                if spec.enabled
                and spec.provider_name == "maisaka_builtin"
                and spec.name == "query_memory"
                and sid in self.group.members
                and self.group.is_member_valid(self.group.members[sid])
            }
        )

    def _visible_routes(self) -> List[FocusToolRoute]:
        load_all = global_config.capabilities.load_all_tools
        discovered_names = set()
        if not load_all and global_config.capabilities.tool_search_inject_top_level:
            for runtime in self.group.members.values():
                discovered_names.update(runtime.discovered_tool_names)
        return [
            route
            for route in self.routes.values()
            if load_all or self.is_default_visible(route.spec) or route.spec.name in discovered_names
        ]

    def definitions(self) -> List[ToolDefinitionInput]:
        return [route.spec.to_llm_definition() for route in self._visible_routes()]

    def provider_types(self) -> List[str]:
        return [route.spec.provider_type for route in self._visible_routes()]

    def deferred_notice(self) -> str:
        if global_config.capabilities.load_all_tools:
            return ""
        session_ids = {sid for sid, runtime in self.group.members.items() if self.group.is_member_valid(runtime)}
        lines = [
            f"- {name}: {route.spec.description}"
            + (f" (session_ids={','.join(route.variants)})" if set(route.variants) != session_ids else "")
            for name, route in self.routes.items()
            if not self.is_default_visible(route.spec)
        ]
        return "<deferred_tools>\n" + "\n".join(lines) + "\n</deferred_tools>" if lines else ""

    async def invoke(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        call_id: str,
        reasoning: str,
    ) -> Tuple[ToolInvocation, ToolExecutionResult, Optional[MaisakaHeartFlowChatting], Optional[ToolSpec]]:
        session_id = arguments.get("session_id")
        invocation = ToolInvocation(
            tool_name=tool_name,
            arguments=dict(arguments),
            call_id=call_id,
            session_id=session_id if isinstance(session_id, str) else "",
            stream_id=session_id if isinstance(session_id, str) else "",
            reasoning=reasoning,
        )

        def failure(reason: str):
            return invocation, ToolExecutionResult(tool_name=tool_name, success=False, error_message=reason), None, None

        if not isinstance(session_id, str) or not session_id.strip():
            return failure("每个 Focus 工具调用必须填写非空 session_id。")
        runtime = self.group.members.get(session_id)
        if runtime is None or not self.group.is_member_valid(runtime):
            return failure(f"session_id={session_id} 不属于当前有效共享组，不能执行工具。")
        routes = self.routes
        route = routes.get(tool_name)
        original = route.variants.get(session_id) if route is not None else None
        if original is None:
            return failure(f"工具 {tool_name} 在目标聊天不可用，请先使用 tool_search 查询。")
        if "session_id" in (original.parameters_schema or {}).get("properties", {}):
            extra_keys = set(arguments) - {"session_id", "tool_arguments"}
            raw_tool_arguments = arguments.get("tool_arguments")
            if extra_keys or not isinstance(raw_tool_arguments, dict):
                return failure("工具参数不符合目标聊天的声明：请通过 tool_arguments 对象传递业务参数。")
            native_arguments = dict(raw_tool_arguments)
        else:
            native_arguments = {key: value for key, value in arguments.items() if key != "session_id"}
        scope = availability_context(runtime)
        current = await runtime._tool_registry.get_tool_spec(original.name, scope)
        if current is None and original.name in await runtime._tool_registry.get_blocked_tool_names(scope):
            return failure(f"工具已被插件在当前会话禁用：{tool_name}")
        if current is None or current.identity != original.identity:
            return failure("工具来源或目标权限已经变化，请重新查询工具。")
        native_arguments = runtime.expand_message_id_aliases(native_arguments)
        try:
            await asyncio.to_thread(validate, native_arguments, current.parameters_schema or {"type": "object"})
        except ValidationError as exc:
            return failure(f"工具参数不符合目标聊天的声明：{exc.message}")
        invocation.arguments = native_arguments
        invocation.metadata["focus_scope_id"] = self.group.scope_id
        native = ToolInvocation(
            tool_name=original.name,
            arguments=native_arguments,
            call_id=call_id,
            session_id=session_id,
            stream_id=session_id,
            reasoning=reasoning,
            metadata=dict(invocation.metadata),
        )
        # 校验参数期间目录仍可能变化，注册表分发前再次核对目标聊天中的工具来源。
        context = execution_context(runtime, reasoning)
        # 同组各聊天的同名工具可能对应不同来源，子代理授权使用组内展示名。
        planned_tools = {
            name: entry.variants[session_id] for name, entry in routes.items() if session_id in entry.variants
        }
        planned_tools[original.name] = original
        context.planned_tools = planned_tools
        result = await runtime._tool_registry.invoke(native, context)
        result.tool_name = tool_name
        result.metadata["session_id"] = session_id
        return invocation, result, runtime, original
