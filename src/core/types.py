from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict

import copy


# 组件类型枚举
class ComponentType(Enum):
    """Host 内部使用的组件类型枚举。"""

    COMMAND = "command"  # 命令组件
    TOOL = "tool"  # 工具组件

    def __str__(self) -> str:
        """返回枚举值字符串。

        Returns:
            str: 当前组件类型对应的字符串值。
        """
        return self.value


# 事件类型枚举
class EventType(Enum):
    """事件类型枚举。"""

    ON_START = "on_start"  # 启动事件，用于调用按时任务
    ON_STOP = "on_stop"  # 停止事件，用于调用按时任务
    ON_MESSAGE_PRE_PROCESS = "on_message_pre_process"
    ON_MESSAGE = "on_message"
    ON_PLAN = "on_plan"
    POST_LLM = "post_llm"
    AFTER_LLM = "after_llm"
    POST_SEND_PRE_PROCESS = "post_send_pre_process"
    POST_SEND = "post_send"
    AFTER_SEND = "after_send"
    UNKNOWN = "unknown"  # 未知事件类型

    def __str__(self) -> str:
        """返回枚举值字符串。

        Returns:
            str: 当前事件类型对应的字符串值。
        """
        return self.value


@dataclass(slots=True)
class ComponentInfo:
    """Host 内部使用的组件信息快照。"""

    name: str
    """组件名称。"""

    description: str = ""
    """组件描述。"""

    enabled: bool = True
    """组件是否启用。"""

    plugin_name: str = ""
    """所属插件 ID。"""

    component_type: ComponentType = field(init=False)
    """组件类型。"""


@dataclass(slots=True)
class CommandInfo(ComponentInfo):
    """供命令处理链使用的命令信息快照。"""

    permission: str = "public"
    """命令权限级别；public 为公开，operator 为受保护。"""

    component_type: ComponentType = field(init=False, default=ComponentType.COMMAND)
    """组件类型。"""


@dataclass(slots=True)
class ToolInfo(ComponentInfo):
    """供工具执行链使用的工具信息快照。"""

    parameters_schema: Dict[str, Any] | None = None
    """对象级工具参数 Schema。"""

    component_type: ComponentType = field(init=False, default=ComponentType.TOOL)
    """组件类型。"""

    def get_llm_definition(self) -> Dict[str, Any]:
        """生成供 LLM 使用的规范化工具定义。

        Returns:
            Dict[str, Any]: 统一工具定义字典。
        """
        definition: Dict[str, Any] = {
            "name": self.name,
            "description": self.description,
        }
        if self.parameters_schema is not None:
            definition["parameters_schema"] = copy.deepcopy(self.parameters_schema)
        return definition
