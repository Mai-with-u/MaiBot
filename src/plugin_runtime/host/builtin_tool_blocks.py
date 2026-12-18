"""插件为 MaiSaka 内置工具设置的运行时禁用规则。"""

from typing import Dict, List, Literal, Optional, Set

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from src.core.tooling import ToolAvailabilityContext
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError


class BuiltinToolBlockScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: Optional[str] = None
    chat_type: Optional[Literal["group", "private"]] = None
    session_id: Optional[str] = None

    @field_validator("platform", "session_id")
    @classmethod
    def normalize_value(cls, value: Optional[str]) -> str:
        if value is None or not value.strip():
            raise ValueError("平台和会话 ID 必须为非空字符串")
        return value.strip()

    @field_validator("chat_type")
    @classmethod
    def require_chat_type(cls, value: Optional[Literal["group", "private"]]) -> Literal["group", "private"]:
        if value is None:
            raise ValueError("聊天类型必须为 group 或 private")
        return value

    @model_validator(mode="after")
    def require_selector(self) -> "BuiltinToolBlockScope":
        if self.platform is None and self.chat_type is None and self.session_id is None:
            raise ValueError('至少指定一个范围条件，或使用 scope="global"')
        return self

    def matches(self, context: Optional[ToolAvailabilityContext]) -> bool:
        if context is None:
            return False
        group_chat = None if self.chat_type is None else self.chat_type == "group"
        return (
            (self.platform is None or self.platform.lower() == context.platform.strip().lower())
            and (group_chat is None or group_chat is context.is_group_chat)
            and (self.session_id is None or self.session_id == context.session_id)
        )


class BuiltinToolBlockRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    rule_id: str = Field(min_length=1, max_length=128)


class RemoveBuiltinToolBlockRequest(BuiltinToolBlockRequest):
    action: Literal["remove"]


class SetBuiltinToolBlockRequest(BuiltinToolBlockRequest):
    action: Literal["set"]
    scope: BuiltinToolBlockScope | Literal["global"]
    tool_names: List[str] = Field(min_length=1)

    @classmethod
    def parse(cls, args: Dict[str, object]) -> "SetBuiltinToolBlockRequest":
        from src.maisaka.builtin_tool import BUILTIN_TOOL_ENTRIES

        try:
            request = cls.model_validate(args)
        except ValidationError as exc:
            raise RPCError(ErrorCode.E_BAD_PAYLOAD, str(exc)) from exc
        unknown = set(request.tool_names).difference(entry.name for entry in BUILTIN_TOOL_ENTRIES)
        if unknown:
            names = ", ".join(repr(name) for name in sorted(unknown))
            raise RPCError(ErrorCode.E_BAD_PAYLOAD, f"未知的 MaiSaka 内置工具：{names}")
        return request


class BuiltinToolBlocks:
    """保存一个 Runner 中的插件规则，按插件和规则 ID 隔离。"""

    def __init__(self) -> None:
        self._rules: Dict[str, Dict[str, SetBuiltinToolBlockRequest]] = {}

    def set(self, plugin_id: str, rule: SetBuiltinToolBlockRequest) -> None:
        self._rules.setdefault(plugin_id, {})[rule.rule_id] = rule

    def remove(self, plugin_id: str, rule_id: str) -> None:
        rules = self._rules.get(plugin_id)
        if rules is not None:
            rules.pop(rule_id, None)
            if not rules:
                self.remove_plugin(plugin_id)

    def remove_plugin(self, plugin_id: str) -> None:
        self._rules.pop(plugin_id, None)

    def clear(self) -> None:
        self._rules.clear()

    def active_tools(
        self, plugin_ids: Set[str], context: Optional[ToolAvailabilityContext]
    ) -> Set[str]:
        return {
            name
            for plugin_id in plugin_ids
            for rule in self._rules.get(plugin_id, {}).values()
            if rule.scope == "global" or rule.scope.matches(context)
            for name in rule.tool_names
        }

    def __bool__(self) -> bool:
        return bool(self._rules)
