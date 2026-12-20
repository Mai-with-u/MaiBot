"""从原始消息组件读取类型和文字长度，避免把识图描述当作用户文字。"""

from typing import Set, Tuple

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import (
    BaseMessageComponentModel,
    DictComponent,
    TextComponent,
)


def get_message_shape(message: SessionMessage) -> Tuple[int, int]:
    components = message.raw_message.components
    names: Set[str] = set()
    for component in components:
        if isinstance(component, DictComponent):
            raw_type = component.data.get("type")
            if isinstance(raw_type, str) and raw_type:
                names.add(raw_type)
            continue
        if isinstance(component, BaseMessageComponentModel):
            names.add(component.format_name)
    text = "".join(component.text for component in components if isinstance(component, TextComponent)).strip()
    kind = (
        1
        if "image" in names
        else 2
        if "emoji" in names
        else 3
        if names & {"voice", "forward", "forward_node", "file", "video"}
        else 0
    )
    return kind, len(text)
