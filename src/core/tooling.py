"""统一工具抽象。

该模块定义主程序内部统一使用的工具声明、调用与执行结果模型，
用于收敛插件 Tool、MaiSaka 内置 Tool 与 MCP Tool。
"""

from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Any, Callable, Dict, List, Literal, Mapping, NamedTuple, Optional, Protocol, Set, Tuple, runtime_checkable
import json
import re

from src.common.logger import get_logger
from src.llm_models.payload_content.tool_option import ToolDefinitionInput

logger = get_logger("core.tooling")


def _resolve_json_pointer(root: Dict[str, Any], reference: str) -> Dict[str, Any] | None:
    """安全解析文档内 JSON Pointer（仅支持 `#` 与 `#/...` 对象/数组路径）。"""
    if reference == "#":
        return root
    if not reference.startswith("#/"):
        return None

    target: Any = root
    for raw_part in reference[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(target, Mapping):
            if part not in target:
                return None
            target = target[part]
        elif isinstance(target, list):
            if not (part == "0" or (part.isascii() and part.isdigit() and not part.startswith("0"))):
                return None
            index = int(part)
            if index >= len(target):
                return None
            target = target[index]
        else:
            return None
    return target if isinstance(target, dict) else None


def filter_tool_arguments(arguments: Dict[str, Any], schema: Dict[str, Any] | None) -> Dict[str, Any]:
    """只保留工具声明的参数；参数值本身（正文、字典等）保持原样。"""

    root = schema or {}
    if not isinstance(root, dict):
        return {}

    def declares(name: str, node: Dict[str, Any], active_refs: Set[str], active_nodes: Set[int]) -> bool:
        node_id = id(node)
        if node_id in active_nodes:
            return False
        active_nodes.add(node_id)
        try:
            reference = node.get("$ref")
            if isinstance(reference, str) and reference not in active_refs:
                target = _resolve_json_pointer(root, reference)
                if target is not None:
                    active_refs.add(reference)
                    try:
                        if declares(name, target, active_refs, active_nodes):
                            return True
                    finally:
                        active_refs.discard(reference)

            properties = node.get("properties")
            if isinstance(properties, Mapping) and name in properties:
                return True

            pattern_properties = node.get("patternProperties")
            if isinstance(pattern_properties, Mapping) and any(
                re.search(pattern, name) for pattern in pattern_properties
            ):
                return True

            additional = node.get("additionalProperties", False)
            if additional is True or isinstance(additional, dict):
                return True

            for keyword in ("allOf", "anyOf", "oneOf"):
                branches = node.get(keyword)
                if not isinstance(branches, list):
                    continue
                for branch in branches:
                    if isinstance(branch, dict) and declares(name, branch, active_refs, active_nodes):
                        return True
            return False
        finally:
            active_nodes.discard(node_id)

    return {name: value for name, value in arguments.items() if declares(name, root, set(), set())}


def normalize_tool_description(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """在工具输入边界统一描述字段，后续链路只使用 description。"""
    normalized = dict(metadata)
    descriptions = [
        normalized.get("description"),
        normalized.pop("brief_description", None),
        normalized.pop("detailed_description", None),
    ]
    normalized["description"] = next((value.strip() for value in descriptions if value and value.strip()), "")
    return normalized


@dataclass(slots=True)
class ToolIcon:
    """统一工具图标信息。"""

    src: str
    mime_type: str = ""
    sizes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ToolAnnotation:
    """统一工具注解信息。"""

    audience: list[str] = field(default_factory=list)
    priority: float | None = None
    title: str = ""
    read_only: bool | None = None
    destructive: bool | None = None
    idempotent: bool | None = None
    open_world: bool | None = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolContentItem:
    """统一工具内容项。"""

    content_type: Literal["text", "image", "audio", "resource_link", "resource", "binary", "unknown"]
    text: str = ""
    data: str = ""
    mime_type: str = ""
    uri: str = ""
    name: str = ""
    description: str = ""
    annotation: ToolAnnotation | None = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def build_history_text(self) -> str:
        """生成适合写入历史消息的文本摘要。

        Returns:
            str: 当前内容项对应的历史摘要文本。
        """

        if self.content_type == "text" and self.text.strip():
            return self.text.strip()
        if self.content_type == "image":
            return f"[图片内容 {self.mime_type or 'unknown'}]"
        if self.content_type == "audio":
            return f"[音频内容 {self.mime_type or 'unknown'}]"
        if self.content_type == "resource_link":
            label = self.name or self.uri or "资源链接"
            return f"[资源链接] {label}"
        if self.content_type == "resource":
            if self.text.strip():
                return self.text.strip()
            label = self.name or self.uri or "嵌入资源"
            return f"[嵌入资源] {label}"
        if self.content_type == "binary":
            return f"[二进制内容 {self.mime_type or 'unknown'}]"
        return f"[{self.content_type} 内容]"


class ToolIdentity(NamedTuple):
    """工具的真实来源，与同名冲突时分配给模型的别名无关。"""

    provider: str
    original_name: str
    plugin_id: str
    server_name: str


@dataclass(init=False, slots=True)
class ToolSpec:
    """统一工具声明。"""

    name: str
    description: str
    title: str = ""
    parameters_schema: Dict[str, Any] | None = None
    output_schema: Dict[str, Any] | None = None
    provider_name: str = ""
    provider_type: str = ""
    enabled: bool = True
    icons: list[ToolIcon] = field(default_factory=list)
    annotation: ToolAnnotation | None = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __init__(
        self,
        *,
        name: str,
        description: str = "",
        title: str = "",
        parameters_schema: Dict[str, Any] | None = None,
        output_schema: Dict[str, Any] | None = None,
        provider_name: str = "",
        provider_type: str = "",
        enabled: bool = True,
        icons: list[ToolIcon] | None = None,
        annotation: ToolAnnotation | None = None,
        metadata: Dict[str, Any] | None = None,
        brief_description: str = "",
        detailed_description: str = "",
    ) -> None:
        """初始化工具声明，并在输入边界统一描述字段。"""

        self.name = name
        self.description = normalize_tool_description({
            "description": description,
            "brief_description": brief_description,
            "detailed_description": detailed_description,
        })["description"]
        self.title = title
        self.parameters_schema = parameters_schema
        self.output_schema = output_schema
        self.provider_name = provider_name
        self.provider_type = provider_type
        self.enabled = enabled
        self.icons = list(icons or [])
        self.annotation = annotation
        self.metadata = dict(metadata or {})

    @property
    def identity(self) -> ToolIdentity:
        return ToolIdentity(
            self.metadata.get("registry_provider_name", self.provider_name),
            self.metadata.get("registry_original_name", self.name),
            str(self.metadata.get("plugin_id", "")),
            str(self.metadata.get("server_name", "")),
        )

    def build_llm_description(self) -> str:
        """构建供 LLM 使用的描述文本。

        Returns:
            str: 合并后的单段工具描述。
        """

        return self.description.strip()

    def to_llm_definition(self) -> ToolDefinitionInput:
        """转换为统一的 LLM 工具定义。

        Returns:
            ToolDefinitionInput: 可直接交给模型层的工具定义。
        """

        definition: Dict[str, Any] = {
            "name": self.name,
            "description": self.build_llm_description(),
        }
        if self.parameters_schema is not None:
            definition["parameters_schema"] = deepcopy(self.parameters_schema)
        return definition


@dataclass(slots=True)
class ToolInvocation:
    """统一工具调用请求。"""

    tool_name: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    call_id: str = ""
    session_id: str = ""
    stream_id: str = ""
    reasoning: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolExecutionContext:
    """统一工具执行上下文。"""

    session_id: str = ""
    stream_id: str = ""
    reasoning: str = ""
    is_group_chat: bool | None = None
    group_id: str = ""
    user_id: str = ""
    platform: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    is_focus: bool = False
    # Planner 请求期间保存当时可见的目录，包括仅出现在按需工具列表中的声明。
    planned_tools: Optional[Mapping[str, ToolSpec]] = None

    def matches_planned_tool(self, spec: ToolSpec, call_id: str) -> bool:
        """直接调用按当前目录解析，模型决策只能使用其请求时的工具来源。"""
        if self.planned_tools is None:
            return True
        planned = self.planned_tools.get(spec.name)
        if planned is not None and planned.identity == spec.identity:
            return True
        logger.warning(
            "工具来源或可用范围已变化: tool=%s call_id=%s planned=%s current=%s",
            spec.name, call_id, planned.identity if planned else None, spec.identity,
        )
        return False


@dataclass(slots=True)
class ToolAvailabilityContext:
    """工具暴露可用性判断上下文。"""

    session_id: str = ""
    stream_id: str = ""
    is_group_chat: bool | None = None
    group_id: str = ""
    user_id: str = ""
    platform: str = ""
    is_focus: bool = False


@dataclass(slots=True)
class ToolExecutionResult:
    """统一工具执行结果。"""

    tool_name: str
    success: bool
    content: str = ""
    error_message: str = ""
    structured_content: Any = None
    content_items: list[ToolContentItem] = field(default_factory=list)
    post_history_messages: list[Any] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    stop_after_execution: bool = False

    def get_history_content(self) -> str:
        """获取适合写入对话历史的结果文本。

        Returns:
            str: 优先使用文本内容，其次使用错误信息。
        """

        if self.content.strip():
            return self.content.strip()
        if self.content_items:
            parts = [item.build_history_text() for item in self.content_items if item.build_history_text().strip()]
            if parts:
                return "\n".join(parts).strip()
        if self.structured_content is not None:
            if isinstance(self.structured_content, str):
                return self.structured_content.strip()
            try:
                return json.dumps(self.structured_content, ensure_ascii=False)
            except (TypeError, ValueError):
                return str(self.structured_content).strip()
        return self.error_message.strip()


@runtime_checkable
class ToolProvider(Protocol):
    """统一工具提供者协议。"""

    provider_name: str
    provider_type: str

    async def list_tools(
        self,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> list[ToolSpec]:
        """列出当前 Provider 暴露的全部工具。"""
        ...

    async def invoke(
        self,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> ToolExecutionResult:
        """执行指定工具调用。"""
        ...

    async def close(self) -> None:
        """释放 Provider 资源。"""
        ...


class ToolRegistry:
    """统一工具注册表。"""

    def __init__(
        self,
        blocked_tools: Optional[Callable[[Optional[ToolAvailabilityContext]], Set[Tuple[str, str]]]] = None,
    ) -> None:
        """初始化统一工具注册表。"""

        self._providers: list[ToolProvider] = []
        self._blocked_tools = blocked_tools

    def register_provider(self, provider: ToolProvider) -> None:
        """注册一个工具提供者。

        Args:
            provider: 待注册的工具提供者。
        """

        self._providers = [item for item in self._providers if item.provider_name != provider.provider_name]
        self._providers.append(provider)

    def unregister_provider(self, provider_name: str) -> None:
        """注销指定名称的工具提供者。

        Args:
            provider_name: 待移除的 Provider 名称。
        """

        self._providers = [item for item in self._providers if item.provider_name != provider_name]

    async def list_tools_with_blocked(
        self,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> Tuple[list[ToolSpec], Set[str]]:
        """在单次路由构建中同时返回可用工具列表与被禁用路由名称集合。"""

        routes = await self._list_routes(context)
        blocked_names = self._blocked_route_names(routes, self._get_blocked_tool_keys(context))
        specs = [spec for name, (_, spec) in routes.items() if name not in blocked_names]
        return specs, blocked_names

    async def list_tools(
        self,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> list[ToolSpec]:
        """按 Provider 顺序列出工具，重名项添加来源前缀并保留原始入口。

        Returns:
            list[ToolSpec]: 名称唯一的工具列表。
        """

        specs, _ = await self.list_tools_with_blocked(context)
        return specs

    async def resolve_tool(
        self,
        tool_name: str,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> Tuple[Optional[ToolSpec], bool]:
        """单次解析指定工具声明，同时返回是否被当前上下文禁用。"""

        routes = await self._list_routes(context)
        route = routes.get(tool_name)
        if route is None:
            return None, False
        provider, spec = route
        blocked_keys = self._get_blocked_tool_keys(context)
        if blocked_keys and (provider.provider_name, spec.metadata["registry_original_name"]) in blocked_keys:
            return None, True
        return spec, False

    def _get_blocked_tool_keys(self, context: Optional[ToolAvailabilityContext]) -> Set[Tuple[str, str]]:
        return self._blocked_tools(context) if self._blocked_tools is not None else set()

    @staticmethod
    def _blocked_route_names(
        routes: Dict[str, Tuple[ToolProvider, ToolSpec]], keys: Set[Tuple[str, str]]
    ) -> Set[str]:
        if not keys:
            return set()
        # 命名后再过滤，避免禁用时让同名的其他来源接替原有调用入口。
        return {
            name for name, (provider, spec) in routes.items()
            if (provider.provider_name, spec.metadata["registry_original_name"]) in keys
        }

    async def get_blocked_tool_names(self, context: Optional[ToolAvailabilityContext] = None) -> Set[str]:
        """返回当前被禁用的工具路由名称。"""
        blocked_keys = self._get_blocked_tool_keys(context)
        if not blocked_keys:
            return set()
        routes = await self._list_routes(context)
        return self._blocked_route_names(routes, blocked_keys)

    async def _list_routes(
        self,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> Dict[str, Tuple[ToolProvider, ToolSpec]]:
        """声明与执行共用名称分配规则，不修改 Provider 持有的原始声明。"""
        entries: List[Tuple[ToolProvider, ToolSpec]] = []
        for provider in self._providers:
            entries.extend((provider, spec) for spec in await provider.list_tools(context) if spec.enabled)
        return self._build_routes(entries)

    def _build_routes(
        self,
        entries: List[Tuple[ToolProvider, ToolSpec]],
    ) -> Dict[str, Tuple[ToolProvider, ToolSpec]]:
        """按来源分配唯一名称，并对 spec 与 metadata 做浅拷贝以防污染原始声明。"""

        reserved_names = {spec.name for _, spec in entries}
        routes: Dict[str, Tuple[ToolProvider, ToolSpec]] = {}
        for provider, original in entries:
            name = original.name
            spec = copy(original)
            spec.metadata = {
                **original.metadata,
                "registry_provider_name": provider.provider_name,
                "registry_original_name": name,
            }
            if name in routes:
                source = str(
                    spec.metadata.get("server_name") or spec.metadata.get("plugin_id") or provider.provider_name
                )
                prefix = f"{provider.provider_type}_{source}" if source != provider.provider_type else source
                candidate = re.sub(r"[^a-zA-Z0-9_-]", "_", f"{prefix}_{name}")
                if len(candidate) > 64 or candidate in routes or candidate in reserved_names:
                    digest = sha256(f"{provider.provider_name}:{source}:{name}".encode()).hexdigest()[:12]
                    candidate = f"{candidate[:51]}_{digest}"
                if candidate in routes or candidate in reserved_names:
                    raise ValueError(f"工具来源重复，无法分配唯一名称：{provider.provider_name}/{source}/{name}")
                spec.name = candidate
            routes[spec.name] = (provider, spec)
        return routes

    async def get_tool_spec(
        self,
        tool_name: str,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> Optional[ToolSpec]:
        """查询指定工具声明。

        Args:
            tool_name: 工具名称。

        Returns:
            Optional[ToolSpec]: 匹配到的工具声明。
        """

        spec, _ = await self.resolve_tool(tool_name, context)
        return spec

    async def has_tool(
        self,
        tool_name: str,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> bool:
        """判断指定工具是否存在。

        Args:
            tool_name: 工具名称。

        Returns:
            bool: 是否存在。
        """

        return await self.get_tool_spec(tool_name, context) is not None

    async def get_llm_definitions(
        self,
        context: Optional[ToolAvailabilityContext] = None,
    ) -> list[ToolDefinitionInput]:
        """获取供 LLM 使用的工具定义列表。

        Returns:
            list[ToolDefinitionInput]: 统一工具定义列表。
        """

        return [spec.to_llm_definition() for spec in await self.list_tools(context)]

    async def invoke(
        self,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> ToolExecutionResult:
        """执行一次工具调用。

        Args:
            invocation: 工具调用请求。
            context: 执行上下文。

        Returns:
            ToolExecutionResult: 工具执行结果。
        """

        availability_context: ToolAvailabilityContext | None = None
        if context is not None:
            availability_context = ToolAvailabilityContext(
                session_id=context.session_id,
                stream_id=context.stream_id,
                is_group_chat=context.is_group_chat,
                group_id=context.group_id,
                user_id=context.user_id,
                platform=context.platform,
                is_focus=context.is_focus,
            )

        route = (await self._list_routes(availability_context)).get(invocation.tool_name)
        if route is not None:
            provider, spec = route
            original_name = spec.metadata["registry_original_name"]
            if context is not None and not context.matches_planned_tool(spec, invocation.call_id):
                return ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message=f"工具 {invocation.tool_name} 的来源或可用范围已变化，请重新查询工具。",
                )
            if (provider.provider_name, original_name) in self._get_blocked_tool_keys(availability_context):
                return ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message=f"工具已被插件在当前会话禁用：{invocation.tool_name}",
                )
            try:
                invocation.arguments = filter_tool_arguments(invocation.arguments, spec.parameters_schema)
                metadata = dict(invocation.metadata)
                if provider.provider_type == "mcp":
                    # 服务器选择来自注册表，不接受调用方伪造的路由元数据。
                    metadata["mcp_server_name"] = spec.metadata["server_name"]
                native_invocation = replace(
                    invocation,
                    tool_name=original_name,
                    metadata=metadata,
                )
                result = await provider.invoke(native_invocation, context)
                return replace(result, tool_name=invocation.tool_name)
            except Exception as exc:
                logger.exception(
                    f"工具调用异常: tool={invocation.tool_name} provider={provider.provider_name}",
                )
                error_message = str(exc).strip()
                if error_message:
                    error_message = f"工具 {invocation.tool_name} 调用失败：{exc.__class__.__name__}: {error_message}"
                else:
                    error_message = f"工具 {invocation.tool_name} 调用失败：{exc.__class__.__name__}"
                return ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message=error_message,
                )

        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=False,
            error_message=f"未找到工具：{invocation.tool_name}",
        )

    async def close(self) -> None:
        """关闭全部 Provider。"""

        for provider in self._providers:
            await provider.close()
