"""聊天流数据的归属列及迁移、删除范围。"""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ChatDataScope:
    table: str
    column: str
    label: str
    # 删除结果沿用 WebUI 的项目标识。独立管理的数据只参与迁移。
    delete_key: Optional[str]
    migrate: bool = True


# 表归属须显式声明，新增聊天流数据表时不得静默漏迁。
CHAT_DATA_SCOPES = (
    ChatDataScope("mai_messages", "session_id", "聊天消息", "messages"),
    ChatDataScope("tool_records", "session_id", "工具调用", "tool_records"),
    ChatDataScope("llm_usage", "session_id", "模型用量", None),
    ChatDataScope("maisaka_monitor_events", "session_id", "观察记录", "maisaka_monitor_events"),
    ChatDataScope("expressions", "session_id", "表达", "expressions"),
    ChatDataScope("file_bindings", "session_id", "附件绑定", "file_bindings"),
    ChatDataScope("statistics_usage_hourly", "session_id", "用量统计", None),
    ChatDataScope("high_frequency_terms", "chat_id", "词频", "high_frequency_terms"),
    ChatDataScope("sharing_group_members", "session_id", "相通组成员关系", None),
    ChatDataScope("maisaka_reply_effects", "session_id", "回复评估记录", None),
    ChatDataScope("learned_commands", "session_id", "学习的命令", None),
    # 消息小时统计按真实收发对象聚合，是实例历史统计，不属于聊天流副本。
    ChatDataScope("statistics_message_hourly", "chat_id", "消息统计", "statistics_message_hourly", migrate=False),
    ChatDataScope("chat_sessions", "session_id", "聊天流记录", "chat_sessions", migrate=False),
)

SCOPES = {entry.table: entry.column for entry in CHAT_DATA_SCOPES if entry.migrate}
EXCLUDED = {"jargon_learning_records", "webui_help_turns"} | {
    entry.table for entry in CHAT_DATA_SCOPES if not entry.migrate
}
LABELS = {entry.table: entry.label for entry in CHAT_DATA_SCOPES}
LABELS["jargons"] = "黑话"
