"""年度报告响应 Schema 定义。"""

from pydantic import BaseModel, Field
from typing import List, Literal, Optional

ReportTier = Literal["empty", "starter", "light", "full"]
ModuleStatus = Literal["ok", "empty", "disabled", "error"]
PersonaScoreKey = Literal["chatty", "night_owl", "meme", "bond"]


class BotProfile(BaseModel):
    """Bot 基础档案摘要，不暴露原始账号 ID。"""

    nickname: str
    avatar_url: Optional[str] = None
    platforms: List[str] = Field(default_factory=list)


class YearSummaryItem(BaseModel):
    """单个年份的消息分级摘要。"""

    year: int
    tier: ReportTier
    real_messages: int = 0
    local_messages: int = 0


class AnnualReportMetaResponse(BaseModel):
    """年度报告元信息响应。"""

    available_years: List[int] = Field(default_factory=list)
    default_year: int
    cached_years: List[int] = Field(default_factory=list)
    bot_profile: BotProfile
    year_summaries: List[YearSummaryItem] = Field(default_factory=list)


class DataCoverage(BaseModel):
    """年度数据实际覆盖区间与可用性标记。"""

    messages_start: Optional[str] = None
    messages_end: Optional[str] = None
    excluded_local_messages: int = 0
    has_real_messages: bool = False
    has_cost_config: bool = False
    jargon_records_since: Optional[str] = None
    cache_metrics_since: Optional[str] = None
    tool_records_since: Optional[str] = None


class DailyHeatmapItem(BaseModel):
    """单日消息计数。"""

    date: str
    count: int


class MessageHighlight(BaseModel):
    """年度里程碑消息摘要。"""

    timestamp: str
    session_name: str
    snippet: str
    is_bot: bool


class OverviewSection(BaseModel):
    """年度消息总览与活跃连续天数。"""

    total_messages: int = 0
    bot_replies: int = 0
    user_messages: int = 0
    bot_chars: int = 0
    active_days: int = 0
    max_streak_days: int = 0
    max_streak_start: Optional[str] = None
    max_streak_end: Optional[str] = None
    online_hours: float = 0.0
    monthly_counts: List[int] = Field(default_factory=lambda: [0] * 12)
    daily_heatmap: List[DailyHeatmapItem] = Field(default_factory=list)
    peak_month: Optional[int] = None
    peak_month_count: int = 0
    busiest_day: Optional[str] = None
    busiest_day_count: int = 0
    first_message: Optional[MessageHighlight] = None
    last_message: Optional[MessageHighlight] = None


class MidnightMoment(BaseModel):
    """深夜对话高光时刻。"""

    time_str: str
    date_str: str
    session_name: str
    person_name: str


class RhythmSection(BaseModel):
    """24 小时与星期作息节律。"""

    hourly_distribution: List[int] = Field(default_factory=lambda: [0] * 24)
    weekday_distribution: List[int] = Field(default_factory=lambda: [0] * 7)
    peak_hour: int = 0
    peak_weekday: int = 0
    weekend_delta_pct: float = 0.0
    midnight_count: int = 0
    latest_midnight_moment: Optional[MidnightMoment] = None


class TopChatItem(BaseModel):
    """群聊或私聊排行条目。"""

    name: str
    platform: str
    message_count: int
    bot_reply_count: int


class TopFriendItem(BaseModel):
    """跨平台挚友排行条目。"""

    name: str
    platforms: List[str] = Field(default_factory=list)
    interaction_count: int


class NicknameChangerItem(BaseModel):
    """年度百变群名片人物。"""

    name: str
    alias_count: int


class SocialSection(BaseModel):
    """社交主场与好友互动。"""

    total_groups: int = 0
    total_private_chats: int = 0
    active_platforms: List[str] = Field(default_factory=list)
    new_friends_count: int = 0
    top_groups: List[TopChatItem] = Field(default_factory=list)
    top_private_chats: List[TopChatItem] = Field(default_factory=list)
    top_friends: List[TopFriendItem] = Field(default_factory=list)
    top_nickname_changer: Optional[NicknameChangerItem] = None


class TopEmojiItem(BaseModel):
    """Bot 年度高频发送表情。"""

    image_id: int
    description: str
    count: int
    image_url: str


class EmojisSection(BaseModel):
    """表情包与视觉理解模块。"""

    status: ModuleStatus = "empty"
    error_detail: Optional[str] = None
    seen_images_count: int = 0
    library_total: int = 0
    top_emojis: List[TopEmojiItem] = Field(default_factory=list)


class TopJargonGroup(BaseModel):
    """年度黑话高产群聊。"""

    name: str
    count: int


class TopJargonItem(BaseModel):
    """高频黑话词条。"""

    word: str
    count: int
    meaning: str


class JargonsSection(BaseModel):
    """黑话词典模块。"""

    status: ModuleStatus = "empty"
    error_detail: Optional[str] = None
    total_active: int = 0
    top_jargon_group: Optional[TopJargonGroup] = None
    top_jargons: List[TopJargonItem] = Field(default_factory=list)
    coverage_note: str = ""


class TopExpressionItem(BaseModel):
    """高频表达习惯。"""

    situation: str
    style: str
    count: int


class ReviewEgg(BaseModel):
    """近期表达审核彩蛋计数。"""

    blocked: int
    rescued: int


class ExpressionsSection(BaseModel):
    """表达习惯学习模块。"""

    status: ModuleStatus = "empty"
    error_detail: Optional[str] = None
    total_active: int = 0
    top_expressions: List[TopExpressionItem] = Field(default_factory=list)
    recent_review_egg: Optional[ReviewEgg] = None


class SeasonalMoment(BaseModel):
    """四季记忆片段。"""

    date: str
    title: str
    summary: str


class BondItem(BaseModel):
    """高频强化记忆羁绊。"""

    label: str
    score: float


class MemoriesSection(BaseModel):
    """长期记忆胶囊模块。"""

    status: ModuleStatus = "empty"
    error_detail: Optional[str] = None
    episodes_count: int = 0
    relations_count: int = 0
    seasonal_moments: List[SeasonalMoment] = Field(default_factory=list)
    top_bonds: List[BondItem] = Field(default_factory=list)


class SoulSection(BaseModel):
    """灵魂印记聚合模块。"""

    emojis: EmojisSection
    jargons: JargonsSection
    expressions: ExpressionsSection
    memories: MemoriesSection


class ComputeModelItem(BaseModel):
    """模型算力分布条目。"""

    name: str
    tokens: int
    pct: float


class EcoToolItem(BaseModel):
    """高频工具分布条目。"""

    name: str
    count: int
    pct: float


class EcoSection(BaseModel):
    """工具、日程与桌宠生态足迹。"""

    status: ModuleStatus = "empty"
    error_detail: Optional[str] = None
    total_calls: int = 0
    success_rate: Optional[float] = None
    top_tools: List[EcoToolItem] = Field(default_factory=list)
    schedules_count: int = 0
    pet_skin: Optional[str] = None
    pet_explorations: int = 0
    pet_screen_peeks: int = 0
    coverage_note: str = ""


class ComputeSection(BaseModel):
    """算力与生态足迹模块。"""

    status: ModuleStatus = "empty"
    error_detail: Optional[str] = None
    total_tokens: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_saved_tokens: int = 0
    cache_hit_rate: Optional[float] = None
    estimated_cost: Optional[float] = None
    models: List[ComputeModelItem] = Field(default_factory=list)
    eco: EcoSection


class PersonaScoreItem(BaseModel):
    """年度画像雷达维度。"""

    key: PersonaScoreKey
    label: str
    value: int


class PersonaSection(BaseModel):
    """本地确定性年度人格画像与寄语。"""

    title: str
    badge: str
    portrait: str
    book_equivalence: str
    cache_equivalence: str
    scores: List[PersonaScoreItem] = Field(default_factory=list)
    letter_concise: str
    letter_concise_masked: str
    letter_warm: str
    letter_warm_masked: str


class AnnualReportResponse(BaseModel):
    """年度报告完整响应。"""

    year: int
    generated_at: str
    from_cache: bool
    include_local: bool
    tier: ReportTier
    bot_name: str
    bot_avatar_url: Optional[str] = None
    data_coverage: DataCoverage
    overview: OverviewSection
    rhythm: RhythmSection
    social: SocialSection
    soul: SoulSection
    compute: ComputeSection
    persona: PersonaSection


class AnnualOwnerMessageRequest(BaseModel):
    """实时生成 Bot 年度主人寄语请求。"""

    locale: str = Field(default="zh-CN", max_length=32)
    vow: Optional[str] = Field(default=None, max_length=120)


class AnnualOwnerMessageResponse(BaseModel):
    """Bot 结合自身人格实时生成的年度寄语响应。"""

    year: int
    bot_name: str
    content: str
    model_name: str = ""
    personality_hint: str = ""
    generated_at: str
