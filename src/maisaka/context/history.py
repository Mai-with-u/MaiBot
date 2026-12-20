"""Maisaka 历史消息处理辅助工具。"""

from typing import TYPE_CHECKING, List, cast

from src.common.data_models.message_component_data_model import (
    MessageSequence,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
)
from src.llm_models.payload_content.context_item import ContextItem, FunctionCallItem, RoleType
from src.llm_models.payload_content.context_protocol import analyze_context_item_relations
from src.maisaka.context.message_adapter import (
    build_visible_text_from_sequence,
    clone_message_sequence,
    format_speaker_content,
)
from .messages import LLMContextMessage, ModelOutputContextMessage, ToolResultMediaMessage, ToolResultMessage

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage



def build_prefixed_message_sequence(
    source_sequence: MessageSequence,
    planner_prefix: str,
) -> MessageSequence:
    """基于原始消息序列构造带规划器前缀的新序列。"""

    planner_components: List[StandardMessageComponents] = []
    for component in clone_message_sequence(source_sequence).components:
        if not isinstance(component, ReplyComponent):
            planner_components.append(component)
    if planner_components and isinstance(planner_components[0], TextComponent):
        planner_components[0].text = f"{planner_prefix}{planner_components[0].text}"
    else:
        planner_components.insert(0, TextComponent(planner_prefix))
    return MessageSequence(planner_components)


def build_session_message_visible_text(
    message: "SessionMessage",
    source_sequence: MessageSequence | None = None,
    *,
    include_reply_components: bool = True,
) -> str:
    """将真实会话消息转换为 Maisaka 可见文本。"""

    normalized_sequence = source_sequence if source_sequence is not None else message.raw_message
    user_info = message.message_info.user_info
    speaker_name = user_info.user_cardname or user_info.user_nickname or user_info.user_id
    visible_message_id = None if message.is_notify else message.message_id

    visible_sequence = MessageSequence([])
    visible_sequence.text(
        format_speaker_content(
            speaker_name,
            "",
            message.timestamp,
            visible_message_id,
        )
    )
    for component in clone_message_sequence(normalized_sequence).components:
        if not include_reply_components and isinstance(component, ReplyComponent):
            continue
        visible_sequence.components.append(component)
    return build_visible_text_from_sequence(visible_sequence).strip()


def normalize_tool_call_result_pairs(
    chat_history: list[LLMContextMessage],
    *,
    pending_call_ids: set[str] | None = None,
) -> tuple[list[LLMContextMessage], dict[str, int]]:
    """统一排序并清理工具调用与工具结果，保证发送给模型的工具协议配对完整。"""

    if not chat_history:
        return chat_history, {
            "removed_messages": 0,
            "moved_tool_results": 0,
        }

    ordered_history, moved_tool_result_count = normalize_tool_result_order(chat_history)
    report = analyze_context_item_relations(
        _build_tool_relation_items(ordered_history),
        pending_call_ids=pending_call_ids or (),
    )

    invalid_turn_ids = set(report.invalid_turn_ids)
    invalid_call_ids = (
        set(report.orphan_output_call_ids)
        | set(report.unanswered_call_ids)
        | set(report.duplicate_call_ids)
        | set(report.duplicate_output_call_ids)
        | set(report.misplaced_output_call_ids)
        | set(report.mismatched_turn_call_ids)
    )
    duplicate_item_ids = set(report.duplicate_item_ids)
    has_protocol_issues = bool(invalid_turn_ids or invalid_call_ids or duplicate_item_ids)

    surviving_call_ids: set[str] = set()
    has_tool_result_media = False
    filtered_history: list[LLMContextMessage]

    if not has_protocol_issues:
        for message in ordered_history:
            if isinstance(message, ModelOutputContextMessage) and isinstance(message.output_item, FunctionCallItem):
                call_id = message.output_item.tool_call.call_id
                if call_id:
                    surviving_call_ids.add(call_id)
            elif isinstance(message, ToolResultMediaMessage):
                has_tool_result_media = True
        if not has_tool_result_media:
            return ordered_history, {
                "removed_messages": 0,
                "moved_tool_results": moved_tool_result_count,
            }
        filtered_history = [
            message
            for message in ordered_history
            if not (isinstance(message, ToolResultMediaMessage) and message.tool_call_id not in surviving_call_ids)
        ]
    else:
        filtered_history = []
        for message in ordered_history:
            if get_logical_turn_id(message) in invalid_turn_ids:
                continue
            if isinstance(message, ToolResultMessage):
                if message.tool_call_id in invalid_call_ids:
                    continue
            elif isinstance(message, ModelOutputContextMessage):
                if isinstance(message.output_item, FunctionCallItem):
                    call_id = message.output_item.tool_call.call_id
                    if call_id in invalid_call_ids:
                        continue
                    if call_id:
                        surviving_call_ids.add(call_id)
                elif message.output_item.meta.item_id in duplicate_item_ids:
                    continue
            elif isinstance(message, ToolResultMediaMessage):
                has_tool_result_media = True
            filtered_history.append(message)

        if has_tool_result_media:
            filtered_history = [
                message
                for message in filtered_history
                if not (isinstance(message, ToolResultMediaMessage) and message.tool_call_id not in surviving_call_ids)
            ]

    return filtered_history, {
        "removed_messages": len(ordered_history) - len(filtered_history),
        "moved_tool_results": moved_tool_result_count,
    }


def collect_tool_turn_anchor_indices(
    chat_history: list[LLMContextMessage],
    logical_turn_ids: set[str],
) -> dict[str, int]:
    """定位每个工具轮次之前最近的 user 上下文索引。"""

    first_turn_index_by_id: dict[str, int] = {}
    nearest_user_before: list[int | None] = []
    nearest_user_index: int | None = None
    for index, message in enumerate(chat_history):
        nearest_user_before.append(nearest_user_index)
        logical_turn_id = get_logical_turn_id(message)
        if logical_turn_id in logical_turn_ids and logical_turn_id not in first_turn_index_by_id:
            first_turn_index_by_id[logical_turn_id] = index
        if message.role == RoleType.User.value:
            nearest_user_index = index

    anchor_index_by_turn_id: dict[str, int] = {}
    for logical_turn_id, first_turn_index in first_turn_index_by_id.items():
        anchor_index = nearest_user_before[first_turn_index]
        if anchor_index is not None:
            anchor_index_by_turn_id[logical_turn_id] = anchor_index
    return anchor_index_by_turn_id


def _build_tool_relation_items(chat_history: list[LLMContextMessage]) -> list[ContextItem]:
    """把历史中的模型输出与工具结果映射为共享关系内核输入。"""

    relation_items: list[ContextItem] = []
    for message in chat_history:
        if isinstance(message, ModelOutputContextMessage):
            relation_items.append(message.output_item)
        elif isinstance(message, ToolResultMessage):
            relation_items.append(message.to_context_item(enable_visual_message=False))
    return relation_items


def get_logical_turn_id(message: LLMContextMessage) -> str | None:
    """读取模型输出或工具结果所属的逻辑工具轮次。"""

    if isinstance(message, ModelOutputContextMessage):
        return message.output_item.meta.logical_turn_id
    if isinstance(message, ToolResultMessage):
        return message.logical_turn_id
    return None


def normalize_tool_result_order(
    chat_history: list[LLMContextMessage],
) -> tuple[list[LLMContextMessage], int]:
    """把被其他消息隔开的 tool 结果移动到对应 assistant tool_calls 后面。"""

    if not chat_history:
        return chat_history, 0

    consumed_indexes: set[int] = set()
    normalized_history: list[LLMContextMessage] = []
    moved_count = 0
    result_indexes: dict[str, list[int]] = {}
    for index, message in enumerate(chat_history):
        if isinstance(message, ToolResultMessage) and message.tool_call_id:
            result_indexes.setdefault(message.tool_call_id, []).append(index)

    index = 0
    while index < len(chat_history):
        if index in consumed_indexes:
            index += 1
            continue

        message = chat_history[index]
        if not isinstance(message, ModelOutputContextMessage):
            normalized_history.append(message)
            index += 1
            continue

        output_indexes: list[int] = []
        cursor = index
        while cursor < len(chat_history) and isinstance(chat_history[cursor], ModelOutputContextMessage):
            if cursor not in consumed_indexes:
                output_indexes.append(cursor)
            cursor += 1

        output_messages = [cast(ModelOutputContextMessage, chat_history[output_index]) for output_index in output_indexes]
        for output_index, output_message in zip(output_indexes, output_messages, strict=True):
            consumed_indexes.add(output_index)
            normalized_history.append(output_message)

        tool_calls = [
            tool_call
            for output_message in output_messages
            for tool_call in output_message.tool_call_refs
        ]
        appended_tool_result_count = 0
        for tool_call in tool_calls:
            tool_call_id = tool_call.call_id.strip()
            if not tool_call_id:
                continue

            matching_index = next(
                (
                    candidate
                    for candidate in result_indexes.get(tool_call_id, [])
                    if candidate >= output_indexes[0] + 1 and candidate not in consumed_indexes
                ),
                None,
            )
            if matching_index is None:
                continue

            consumed_indexes.add(matching_index)
            normalized_history.append(chat_history[matching_index])
            expected_index = output_indexes[0] + len(output_indexes) + appended_tool_result_count
            if matching_index != expected_index:
                moved_count += 1
            appended_tool_result_count += 1
        index = cursor

    if moved_count <= 0:
        return chat_history, 0
    return normalized_history, moved_count
