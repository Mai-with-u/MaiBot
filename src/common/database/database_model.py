from datetime import datetime
from enum import Enum
from typing import Optional, cast
from uuid import uuid4

from sqlalchemy import Boolean, Column, DateTime, Enum as SQLEnum, Float, Index, Integer, String, Table, Text, UniqueConstraint, event, inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Mapper
from sqlmodel import Field, LargeBinary, Relationship, SQLModel

import json

from src.common.database.chat_migration_models import copies, jobs  # noqa: F401 -- 注册迁移账本
from src.common.database.sharing_models import SharingGroup, SharingGroupMember, SharingGroupCapability, SharingGroupRule, SharingGroupMigration  # noqa: F401
from src.files.models import FileAsset, FileBinding, FileParse  # noqa: F401 -- 注册文件服务模型


class WebUIHelpSession(SQLModel, table=True):
    __tablename__ = "webui_help_sessions"  # type: ignore

    id: str = Field(primary_key=True)
    title: str
    updated_at: float = Field(index=True)


class WebUIHelpTurn(SQLModel, table=True):
    __tablename__ = "webui_help_turns"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(foreign_key="webui_help_sessions.id", index=True)
    question: str
    reply_json: Optional[str] = None
    error: str = ""


class ImageType(str, Enum):
    EMOJI = "emoji"
    IMAGE = "image"


class ModifiedBy(str, Enum):
    AI = "AI"
    USER = "USER"


class JargonCreatedBy(str, Enum):
    AI = "AI"
    MANUAL = "MANUAL"


class Messages(SQLModel, table=True):
    __tablename__ = "mai_messages"  # type: ignore
    __table_args__ = (
        Index("ix_mai_messages_platform_message_id", "platform", "message_id"),
        Index("ix_mai_messages_session_id_timestamp", "session_id", "timestamp"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    # 消息元数据
    message_id: str = Field(index=True, max_length=255)  # 消息id
    timestamp: datetime = Field(sa_column=Column(DateTime))  # 上游消息时间，保留原始精度
    received_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True, index=True))
    # 主程序实际接收时间，保留微秒；旧消息与出站消息不补造接收时间。
    platform: str = Field(max_length=100)  # 顶层平台字段
    account_id: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 机器人账号归属
    scope: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 路由作用域
    # 消息发送者信息
    user_id: str = Field(index=True, max_length=255)  # 发送者用户id
    user_nickname: str = Field(index=True, max_length=255)  # 发送者昵称
    user_cardname: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 发送者备注名
    # 群聊信息（如果有）
    group_id: Optional[str] = Field(index=True, default=None, max_length=255, nullable=True)  # 群组id
    group_name: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 群组名称
    # 被提及/at字段
    is_mentioned: bool = Field(default=False)  # 被提及
    is_at: bool = Field(default=False)  # 被at

    # 消息内部元数据
    session_id: str = Field(max_length=255)  # 聊天会话id
    reply_to: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 回复的消息id
    is_emoji: bool = Field(default=False)  # 是否为表情包消息
    is_picture: bool = Field(default=False)  # 是否为图片消息
    is_command: bool = Field(default=False)  # 是否为命令
    is_notify: bool = Field(default=False)  # 是否为通知消息

    # 消息内容
    raw_content: bytes = Field(sa_column=Column(LargeBinary))  # msgpack后的原始消息内容
    processed_plain_text: Optional[str] = Field(default=None)  # 平面化处理后的纯文本消息

    # 其他配置
    additional_config: Optional[str] = Field(default=None)  # 额外配置，JSON格式存储
    reply_frequency: Optional[float] = Field(default=None, sa_column=Column(Float, nullable=True))
    # 消息发生时当前会话的生效回复频率；无法解析时为空


class ModelTaskUsage(SQLModel, table=True):
    """模型任务的分钟级调用汇总，包含失败尝试，不保存请求内容。"""

    __tablename__ = "model_task_usage"  # type: ignore

    # 与历史数据及统计查询保持本地无时区时间，避免依赖 SQLModel 的默认 UTC 类型。
    bucket_time: datetime = Field(primary_key=True, sa_type=DateTime(timezone=False))
    task_name: str = Field(primary_key=True, max_length=100)
    model_name: str = Field(primary_key=True, max_length=255)
    model_identifier: str = Field(primary_key=True, max_length=255)
    provider_name: str = Field(primary_key=True, max_length=255)
    request_count: int = Field(default=0)
    failure_count: int = Field(default=0)
    success_duration: float = Field(default=0.0)


class ModelUsage(SQLModel, table=True):
    __tablename__ = "llm_usage"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    # 模型相关信息
    model_name: str = Field(index=True, max_length=255)  # 模型实际名称（供应商名称）
    model_assign_name: Optional[str] = Field(index=True, default=None, max_length=255)  # 模型分配名称（用户自定义名称）
    model_api_provider_name: str = Field(index=True, max_length=255)  # 模型API供应商名称

    # 请求相关信息
    session_id: str = Field(default="", index=True, max_length=255)  # 对应真实聊天流；非聊天上下文为空字符串
    task_name: Optional[str] = Field(default=None, index=True, max_length=100, nullable=True)  # 模型任务配置名称
    request_type: str = Field(max_length=50)  # 内部请求类型，记录哪种模块使用了此模型
    time_cost: float = Field(sa_column=Column(Float))  # 本次请求耗时，单位秒
    timestamp: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))  # 请求时间戳

    # Token使用情况
    prompt_tokens: int  # 提示词令牌数
    completion_tokens: int  # 完成词令牌数
    total_tokens: int  # 总令牌数
    prompt_cache_enabled: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="0"),
    )  # 本次请求发生时是否启用了模型输入缓存计费
    prompt_cache_hit_tokens: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default="0"),
    )  # prompt cache 命中令牌数
    prompt_cache_miss_tokens: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, server_default="0"),
    )  # prompt cache 未命中令牌数
    cost: float  # 本次请求的费用，单位元


class Images(SQLModel, table=True):
    """用于同时存储表情包和图片的数据库模型。"""

    __tablename__ = "images"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    # 元信息
    image_hash: str = Field(index=True, max_length=255)  # 图片哈希，使用sha256哈希值，亦作为图片唯一ID
    description: str  # 图片的描述
    full_path: str = Field(max_length=1024)  # 项目内相对路径 (包括文件名)
    image_type: ImageType = Field(sa_column=Column(SQLEnum(ImageType)), default=ImageType.EMOJI)
    """图片类型，例如 'emoji' 或 'image'"""

    query_count: int = Field(default=0)  # 被查询次数
    is_registered: bool = Field(default=False)  # 是否已经注册
    is_banned: bool = Field(default=False)  # 被手动禁用

    is_locked: bool = Field(default=False, sa_column_kwargs={"server_default": "0"})  # 禁止自动替换

    no_file_flag: bool = Field(default=False)  # 原件缺失时仍可保留描述和禁用状态
    file_missing_since: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )  # 表情包原件删除或首次确认缺失的时间

    record_time: datetime = Field(
        default_factory=datetime.now, sa_column=Column(DateTime, index=True)
    )  # 记录时间（数据库记录被创建的时间）
    register_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )  # 注册时间（被注册为可用表情包的时间）
    last_used_time: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))  # 上次使用时间

    vlm_processed: bool = Field(default=False)  # 是否已经过VLM处理

    def mark_file_missing(self, since: datetime) -> None:
        """原件缺失时开始计算描述保留期。"""
        self.no_file_flag = True
        self.file_missing_since = since

    def mark_file_present(self) -> None:
        """原件恢复后结束本次缺失计时。"""
        self.no_file_flag = False
        self.file_missing_since = None


class ToolRecord(SQLModel, table=True):
    """存储工具调用记录"""

    __tablename__ = "tool_records"  # type: ignore
    __table_args__ = (
        Index("ix_tool_records_session_timestamp", "session_id", "timestamp"),
        Index("ix_tool_records_tool_name_timestamp", "tool_name", "timestamp"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    # 元信息
    tool_id: str = Field(index=True, max_length=255)  # 工具调用ID
    timestamp: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))  # 记录时间戳
    session_id: str = Field(max_length=255)  # 对应的 ChatSession session_id

    # 调用信息
    tool_name: str = Field(max_length=255)  # 工具名称
    tool_reasoning: Optional[str] = Field(default=None)  # 工具调用推理过程
    tool_data: Optional[str] = Field(default=None)  # 工具数据，JSON格式存储


class MaisakaMonitorEventRecord(SQLModel, table=True):
    """麦麦观察事件账本。"""

    __tablename__ = "maisaka_monitor_events"  # type: ignore
    __table_args__ = (
        Index("ix_maisaka_monitor_events_session_event", "session_id", "event_id"),
        Index("ix_maisaka_monitor_events_type_event", "event_type", "event_id"),
        Index("ix_maisaka_monitor_events_timestamp", "timestamp"),
        Index("ix_maisaka_monitor_events_created_at", "created_at"),
    )

    event_id: Optional[int] = Field(default=None, primary_key=True)
    event_type: str = Field(max_length=100)
    session_id: str = Field(default="", max_length=255)
    timestamp: float = Field(sa_column=Column(Float, nullable=False))
    schema_version: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    payload_json: str = Field(sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime))




class OneTimeMaintenanceTask(SQLModel, table=True):
    """一次性数据库维护任务状态。"""

    __tablename__ = "one_time_maintenance_tasks"  # type: ignore

    task_name: str = Field(primary_key=True, max_length=100)
    phase: str = Field(max_length=50)
    status: str = Field(max_length=50)
    cursor_id: int = Field(default=0)
    stats_json: str = Field(default="{}", sa_column=Column(Text, nullable=False))
    last_error: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    completed_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    updated_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))


class StatisticsAggregationCursor(SQLModel, table=True):
    """统计汇总增量游标。"""

    __tablename__ = "statistics_aggregation_cursors"  # type: ignore

    source_name: str = Field(primary_key=True, max_length=100)
    last_processed_id: int = Field(default=0)
    updated_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))


class StatisticsMessageHourly(SQLModel, table=True):
    """按小时聚合的消息统计。"""

    __tablename__ = "statistics_message_hourly"  # type: ignore
    __table_args__ = (
        UniqueConstraint("bucket_time", "chat_id", name="uq_statistics_message_hourly_bucket_chat"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_column=Column(DateTime, nullable=False))
    chat_id: str = Field(max_length=255)
    chat_name: str = Field(max_length=255)
    chat_type: str = Field(max_length=20)
    message_count: int = Field(default=0)
    latest_timestamp: datetime = Field(sa_column=Column(DateTime, nullable=False))


class StatisticsToolHourly(SQLModel, table=True):
    """按小时聚合的工具调用统计。"""

    __tablename__ = "statistics_tool_hourly"  # type: ignore
    __table_args__ = (
        UniqueConstraint("bucket_time", "tool_name", name="uq_statistics_tool_hourly_bucket_tool"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_column=Column(DateTime, nullable=False))
    tool_name: str = Field(max_length=255)
    call_count: int = Field(default=0)


class StatisticsModelHourly(SQLModel, table=True):
    """按小时聚合的模型调用统计。"""

    __tablename__ = "statistics_model_hourly"  # type: ignore
    __table_args__ = (
        UniqueConstraint(
            "bucket_time",
            "request_type",
            "model_name",
            "provider_name",
            name="uq_statistics_model_hourly_bucket_request_model_provider",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_column=Column(DateTime, nullable=False))
    request_type: str = Field(max_length=100)
    module_name: str = Field(max_length=100)
    provider_name: str = Field(max_length=255)
    model_name: str = Field(max_length=255)
    request_count: int = Field(default=0)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    cost: float = Field(default=0.0)
    time_cost_sum: float = Field(default=0.0)
    time_cost_sq_sum: float = Field(default=0.0)


class StatisticsUsageHourly(SQLModel, table=True):
    """按小时、按全部统计维度汇总的模型调用；口径与逐条统计完全一致，可替代 30 天明细扫描。

    维度值写入前已按统计规则归一化（空值归为 unknown / 未记录），
    缓存 token 已逐条归一化，耗时只累计大于 0 的有效耗时。
    """

    __tablename__ = "statistics_usage_hourly"  # type: ignore
    __table_args__ = (
        UniqueConstraint(
            "bucket_time",
            "request_type",
            "provider_name",
            "model_name",
            "task_name",
            "session_id",
            name="uq_statistics_usage_hourly_dimensions",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_column=Column(DateTime, nullable=False))
    request_type: str = Field(max_length=100)
    provider_name: str = Field(max_length=255)
    model_name: str = Field(max_length=255)
    task_name: str = Field(max_length=100)
    session_id: str = Field(default="", max_length=255)
    request_count: int = Field(default=0)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    cache_hit_tokens: int = Field(default=0)
    cache_miss_tokens: int = Field(default=0)
    cost: float = Field(default=0.0)
    duration_count: int = Field(default=0)
    duration_sum: float = Field(default=0.0)
    duration_sum_sq: float = Field(default=0.0)
    response_time_count: int = Field(default=0)
    response_time_sum: float = Field(default=0.0)


class HighFrequencyTerm(SQLModel, table=True):
    """高频词/词组词库。"""

    __tablename__ = "high_frequency_terms"  # type: ignore
    __table_args__ = (
        UniqueConstraint("chat_id", "term", name="uq_high_frequency_terms_chat_term"),
        Index("ix_high_frequency_terms_chat_rank", "chat_id", "rank"),
        Index("ix_high_frequency_terms_updated_at", "updated_at"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    chat_id: str = Field(max_length=255)
    term: str = Field(sa_column=Column(Text, nullable=False))
    rank: int = Field(default=0)
    occurrence_count: int = Field(default=0)
    message_count: int = Field(default=0)
    frequency: float = Field(default=0.0)
    message_frequency: float = Field(default=0.0)
    created_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, nullable=False))
    updated_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, nullable=False))


class OnlineTime(SQLModel, table=True):
    """
    用于存储在线时长记录的模型。
    """

    __tablename__ = "online_time"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    timestamp: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))  # 时间戳
    duration_minutes: int = Field()  # 时长，单位秒
    start_timestamp: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime))  # 上线时间
    end_timestamp: datetime = Field(sa_column=Column(DateTime))  # 下线时间


class Expression(SQLModel, table=True):
    """用于存储表达方式的模型"""

    __tablename__ = "expressions"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    situation: str = Field(index=True, max_length=255)  # 情景
    style: str = Field(index=True, max_length=255)  # 风格

    # context: str  # 上下文
    # up_content: str

    content_list: str  # 内容列表，JSON格式存储
    count: int = Field(default=0)  # 使用次数
    last_active_time: datetime = Field(
        default_factory=datetime.now, sa_column=Column(DateTime, index=True)
    )  # 上次使用时间
    create_time: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime))  # 创建时间
    session_id: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 会话ID，区分是否为全局表达方式

    checked: bool = Field(default=False)  # 是否已经通过人工审核
    modified_by: Optional[ModifiedBy] = Field(
        default=None, sa_column=Column(SQLEnum(ModifiedBy), nullable=True)
    )  # 最后修改者，标记用户或AI，为空表示暂无修改来源


class Jargon(SQLModel, table=True):
    """存黑话的模型"""

    __tablename__ = "jargons"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    scope_kind: str = Field(default="chat")
    scope_id: str = Field(default="")
    baseline_id: Optional[int] = None
    contributing_chats: Optional[str] = None  # 组词条的贡献聊天和合入前持有该词的聊天，JSON 数组
    archived: bool = Field(default=False)
    revision: int = Field(default=0)
    __table_args__ = (
        Index("ix_jargon_snapshot_term", "scope_id", text("lower(trim(content))"),
              sqlite_where=text("scope_kind = 'snapshot'")),
        Index("ix_jargon_term", text("lower(trim(content))")),
        Index("ux_jargon_active_scope", "scope_kind", "scope_id", text("lower(trim(content))"),
              unique=True, sqlite_where=text("archived = 0")),
    )

    content: str = Field(max_length=255)  # 黑话内容
    evidence_messages: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )  # 黑话证据消息引用，格式为[[{"platform": "...", "message_id": "..."}]]

    meaning: str = Field(sa_column=Column(Text, nullable=False))  # 黑话含义
    session_id_dict: str = Field(
        default=r"{}", sa_column=Column(Text, nullable=False)
    )  # 会话ID列表，格式为{"session_id": session_count, ...}

    count: int = Field(default=0)  # 使用次数
    is_jargon: Optional[bool] = Field(default=None)  # None 待推断，True 是黑话，False 已判定为非黑话
    is_complete: bool = Field(default=False)  # 是否为已经完成全部推断（count > 100后不再推断）
    allow_update: bool = Field(default=True, sa_column_kwargs={"server_default": "1"})
    is_global: bool = Field(default=False)  # 是否为全局黑话（独立于session_id_dict）
    last_inference_count: int = Field(default=0)  # 上一次进行推断时的count值，用于判断是否需要重新推断
    created_by: JargonCreatedBy = Field(
        default=JargonCreatedBy.AI,
        sa_column=Column(String(6), nullable=False),
    )  # 创建来源，AI 表示自动学习，MANUAL 表示手动创建
    created_timestamp: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))
    updated_timestamp: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True))


@event.listens_for(Jargon, "before_insert")
def assign_jargon_scope(mapper: Mapper, connection: Connection, row: Jargon) -> None:
    if row.is_global:
        row.scope_kind, row.scope_id = "global", ""
    elif row.scope_kind == "chat" and not row.scope_id:
        sessions = json.loads(row.session_id_dict)
        if len(sessions) != 1:
            raise ValueError("聊天释义必须属于一个聊天")
        row.scope_id = next(iter(sessions))


class JargonSnapshotMember(SQLModel, table=True):
    """退组时为一个聊天预留的逻辑词条 ID 区间；退出引用后仍保留区间以免复用。"""

    __tablename__ = "jargon_snapshot_members"  # type: ignore[reportAssignmentType]
    end_id: int = Field(primary_key=True, sa_column_kwargs={"autoincrement": False})
    shift: int
    snapshot: str = Field(index=True)
    chat: Optional[str] = Field(default=None, unique=True)


class JargonLearningRecord(SQLModel, table=True):
    __tablename__ = "jargon_learning_records"  # type: ignore[reportAssignmentType]
    id: Optional[int] = Field(default=None, primary_key=True)
    content: str
    session_id: Optional[str] = None
    scope_kind: str
    scope_id: str
    evidence: Optional[str] = None
    excerpt: str = ""
    recorded_at: Optional[datetime] = Field(default=None, sa_type=DateTime)


class JargonDeferredLearning(SQLModel, table=True):
    """冲突期间的学习记录，完成归属和推断检查后移出队列。"""

    __tablename__ = "jargon_deferred_learning"  # type: ignore[reportAssignmentType]
    record_id: int = Field(primary_key=True, foreign_key="jargon_learning_records.id", ondelete="CASCADE")
    source_session_id: str = Field(index=True)
    needs_dispatch: bool = True


class JargonEvidenceLink(SQLModel, table=True):
    __tablename__ = "jargon_evidence_links"  # type: ignore[reportAssignmentType]
    jargon_id: int = Field(primary_key=True, foreign_key="jargons.id")
    record_id: int = Field(primary_key=True, foreign_key="jargon_learning_records.id", index=True)


class BinaryData(SQLModel, table=True):
    """存储二进制数据的模型"""

    __tablename__ = "binary_data"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    data_hash: str = Field(index=True, max_length=255)  # 数据哈希，使用sha256哈希值，亦作为数据唯一ID
    full_path: str = Field(max_length=1024)  # 文件的完整路径 (包括文件名)


class Individual(SQLModel, table=True):
    """跨平台统一个体；平台账号通过 PersonInfo 归属于个体。"""

    __tablename__ = "individuals"  # type: ignore[reportAssignmentType]

    individual_id: str = Field(default_factory=lambda: uuid4().hex, primary_key=True)
    display_name: str
    is_known: bool = False
    profile_sources_json: str = "[]"
    created_at: datetime = Field(default_factory=datetime.now, sa_type=DateTime)


class IndividualMergeEvent(SQLModel, table=True):
    """手动合并的成员归属快照，保留被合并个体的历史 ID。"""

    __tablename__ = "individual_merge_events"  # type: ignore[reportAssignmentType]

    id: Optional[int] = Field(default=None, primary_key=True)
    target_individual_id: str = Field(index=True)
    members_json: str
    profiles_json: str = "{}"
    created_at: datetime = Field(default_factory=datetime.now, sa_type=DateTime)


class PersonInfo(SQLModel, table=True):
    """存储个人信息的模型"""

    __tablename__ = "person_info"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    # 建档时的账号来源资料；当前人物资料统一读取 individual。
    is_known: bool = Field(default=False)  # 来源账号原认识状态
    person_id: str = Field(unique=True, index=True, max_length=255)  # 人员ID
    individual_id: str = Field(default_factory=lambda: uuid4().hex, foreign_key="individuals.individual_id", index=True)
    individual: Individual = Relationship(sa_relationship_kwargs={"lazy": "joined"})
    person_name: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 人员名称

    # 身份元数据
    platform: str = Field(index=True, max_length=100)  # 平台名称
    user_id: str = Field(index=True, max_length=255)  # 用户ID
    user_nickname: str = Field(index=True, max_length=255)  # 用户昵称
    group_cardname: Optional[str] = Field(
        default=None, nullable=True
    )  # 群昵称 (JSON, [{"group_id": str, "group_cardname": str}])

    # 认识次数和时间
    know_counts: int = Field(default=0)  # 认识次数
    first_known_time: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime, nullable=True)
    )  # 首次认识时间
    last_known_time: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))  # 最后认识时间


@event.listens_for(PersonInfo, "before_insert")
def create_person_individual(mapper: Mapper, connection: Connection, person: PersonInfo) -> None:
    """所有 ORM 建档入口都在同一事务内创建默认个体。"""
    table = cast(Table, inspect(Individual).local_table)
    existing = connection.execute(
        table.select().where(table.c.individual_id == person.individual_id)
    ).first()
    origin = {
        "individual_id": person.individual_id, "person_id": person.person_id,
        "platform": person.platform, "user_id": person.user_id,
        "display_name": person.person_name or person.user_nickname or person.user_id,
        "is_known": person.is_known,
    }
    if existing is None:
        connection.execute(table.insert().values(
            individual_id=person.individual_id,
            display_name=origin["display_name"],
            is_known=person.is_known,
            profile_sources_json=json.dumps([origin], ensure_ascii=False),
            created_at=datetime.now(),
        ))
    else:
        origins = json.loads(existing.profile_sources_json)
        origins.append(origin)
        connection.execute(table.update().where(table.c.individual_id == person.individual_id).values(
            profile_sources_json=json.dumps(origins, ensure_ascii=False),
        ))


class ChatSession(SQLModel, table=True):
    """存储聊天会话的模型"""

    __tablename__ = "chat_sessions"  # type: ignore

    id: Optional[int] = Field(default=None, primary_key=True)  # 自增主键

    session_id: str = Field(unique=True, index=True, max_length=255)  # 聊天会话ID

    created_timestamp: datetime = Field(
        default_factory=datetime.now, sa_column=Column(DateTime, index=True)
    )  # 创建时间
    last_active_timestamp: Optional[datetime] = Field(
        default_factory=datetime.now, sa_column=Column(DateTime, index=True)
    )  # 最后活跃时间

    # 身份元数据
    user_id: Optional[str] = Field(index=True, max_length=255, nullable=True)  # 用户ID
    user_nickname: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 私聊用户昵称
    user_cardname: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 私聊用户群名片/备注
    group_id: Optional[str] = Field(index=True, default=None, max_length=255, nullable=True)  # 群组id
    group_name: Optional[str] = Field(default=None, max_length=255, nullable=True)  # 群组名称
    platform: str = Field(index=True, max_length=100)  # 会话所在平台
    account_id: Optional[str] = Field(default=None, index=True, max_length=255, nullable=True)  # 平台账号 ID
    scope: Optional[str] = Field(default=None, index=True, max_length=255, nullable=True)  # 路由作用域


class BotPlatformAccount(SQLModel, table=True):
    """适配器实际上报的 Bot 平台账号。"""

    __tablename__ = "bot_platform_accounts"  # type: ignore
    __table_args__ = (
        UniqueConstraint("platform", "account_id", name="uq_bot_platform_accounts_platform_account"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    platform: str = Field(max_length=100)
    account_id: str = Field(index=True, max_length=255)
    disabled: bool = Field(default=False, index=True)
    first_seen_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, nullable=False))
    last_seen_at: datetime = Field(default_factory=datetime.now, sa_column=Column(DateTime, index=True, nullable=False))
    disabled_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    last_source: str = Field(default="", max_length=32)
    last_adapter_id: Optional[str] = Field(default=None, max_length=255, nullable=True)
    last_plugin_id: Optional[str] = Field(default=None, max_length=255, nullable=True)
    last_gateway_name: Optional[str] = Field(default=None, max_length=255, nullable=True)
