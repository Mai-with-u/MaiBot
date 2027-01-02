"""年度报告后端接口与服务单元测试。"""

from contextlib import contextmanager
from datetime import date, datetime
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pathlib import Path
from sqlalchemy import Table
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple, cast

import concurrent.futures
import inspect
import json
import msgpack
import os
import pytest
import sqlite3
import threading
import time

from src.common.database.chat_migration_models import copies as chat_migration_copies
from src.common.database.database_model import (
    ChatSession,
    Expression,
    Images,
    ImageType,
    Individual,
    Jargon,
    JargonLearningRecord,
    ModelUsage,
    OnlineTime,
    PersonInfo,
    StatisticsAggregationCursor,
    StatisticsToolHourly,
    StatisticsUsageHourly,
    ToolRecord,
)
from src.config.model_configs import ModelInfo


def _model_table(model: type[SQLModel]) -> Table:
    """获取 SQLModel 表对象，避免 Pyright 误报 __table__ 属性缺失。"""
    return cast(Table, cast(Any, model).__table__)


class _ReadOnlyMemoryStore:
    """仅支持只读 SELECT 的本地 SQLite MemoryMetadataStore 测试替身。"""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.queries: List[str] = []
        self.conn.executescript(
            """
            CREATE TABLE episodes (
                episode_id TEXT PRIMARY KEY,
                source TEXT,
                title TEXT NOT NULL,
                summary TEXT NOT NULL,
                event_time_start REAL,
                event_time_end REAL,
                paragraph_count INTEGER DEFAULT 0,
                llm_confidence REAL DEFAULT 0.0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE relations (
                hash TEXT PRIMARY KEY,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                object TEXT NOT NULL,
                confidence REAL DEFAULT 1.0,
                access_count INTEGER DEFAULT 0,
                reinforcement_count INTEGER DEFAULT 0,
                retention_strength REAL NOT NULL DEFAULT 1.0,
                is_pinned BOOLEAN DEFAULT 0,
                is_permanent BOOLEAN DEFAULT 0,
                is_inactive BOOLEAN DEFAULT 0,
                created_at REAL,
                last_reinforced REAL
            );
            """
        )

    def query(self, sql: str, params: Optional[Tuple[Any, ...]] = None) -> List[Dict[str, Any]]:
        normalized = sql.strip().upper()
        if not normalized.startswith("SELECT"):
            raise AssertionError(f"严禁在年度报告中执行非只读 SQL: {sql}")
        self.queries.append(sql)
        cur = self.conn.cursor()
        if params:
            cur.execute(sql, params)
        else:
            cur.execute(sql)
        return [dict(row) for row in cur.fetchall()]

    def close(self) -> None:
        self.conn.close()


class _FakeConfig:
    """最小化测试配置对象。"""

    def __init__(
        self,
        *,
        nickname: str = "麦麦",
        alias_names: Optional[List[str]] = None,
        platform: str = "qq",
        a_memorix_enabled: bool = True,
        pet_enabled: bool = False,
        pet_skin_id: str = "builtin",
        personality: str = "毒舌但护短的傲娇女生，嘴硬心软",
        behavior_style: str = "熟悉的人面前话很多，平时观察大家动静",
        reply_style: str = "口语化、自然接梗、偶尔吐槽",
        selected_profile: str = "傲娇日常版",
    ) -> None:
        self.bot = SimpleNamespace(
            nickname=nickname,
            alias_names=alias_names if alias_names is not None else ["小麦"],
            platform=platform,
        )
        self.personality = SimpleNamespace(
            personality=personality,
            behavior_style=behavior_style,
            reply_style=reply_style,
            selected_profile=selected_profile,
        )
        self.a_memorix = SimpleNamespace(plugin=SimpleNamespace(enabled=a_memorix_enabled))
        self.desktop_pet = SimpleNamespace(enabled=pet_enabled, skin_id=pet_skin_id)


@pytest.fixture(scope="module", autouse=True)
def _bootstrap_isolated_instance(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """在首次导入配置与数据库模块前绑定隔离实例目录，模块结束后恢复环境变量。"""
    bootstrap_dir = tmp_path_factory.mktemp("annual_report_bootstrap")
    previous_dir = os.environ.get("MAIBOT_INSTANCE_DIR")
    os.environ["MAIBOT_INSTANCE_DIR"] = str(bootstrap_dir)
    try:
        yield bootstrap_dir
    finally:
        if previous_dir is None:
            os.environ.pop("MAIBOT_INSTANCE_DIR", None)
        else:
            os.environ["MAIBOT_INSTANCE_DIR"] = previous_dir


@pytest.fixture
def isolated_annual_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Tuple[Engine, Path, TestClient]]:
    """搭建隔离的内存 SQLite、实例目录与 FastAPI TestClient。"""
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))

    from src.learners import expression_review_store
    from src.services import annual_report_service
    from src.webui.routers import annual_report as annual_report_router_module
    from src.webui.routers import avatar as avatar_router_module
    from src.webui.routers import memory as memory_router_module

    annual_report_service._clear_runtime_caches()

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(
        engine,
        tables=[
            _model_table(ChatSession),
            _model_table(Expression),
            _model_table(Images),
            _model_table(Individual),
            _model_table(Jargon),
            _model_table(JargonLearningRecord),
            _model_table(ModelUsage),
            _model_table(OnlineTime),
            _model_table(PersonInfo),
            _model_table(StatisticsAggregationCursor),
            _model_table(StatisticsToolHourly),
            _model_table(StatisticsUsageHourly),
            _model_table(ToolRecord),
            chat_migration_copies,
        ],
    )
    # 同步添加 Messages 表并确保运行期表达式索引结构就绪
    from src.common.database.database_model import Messages

    SQLModel.metadata.create_all(engine, tables=[_model_table(Messages)])
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_mai_messages_statistics_time "
            "ON mai_messages (COALESCE(received_at, timestamp))"
        )

    @contextmanager
    def db_session(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(annual_report_service, "get_db_session", db_session)
    monkeypatch.setattr(annual_report_service, "_get_global_config", lambda: _FakeConfig())
    monkeypatch.setattr(annual_report_service, "_get_model_config", lambda: None)
    monkeypatch.setattr(
        annual_report_service.bot_account_service,
        "get_all_bot_account_pairs",
        lambda: {("qq", "999999"), ("internal", "self"), ("webui", "self")},
    )
    monkeypatch.setattr(
        annual_report_service.chat_manager,
        "get_session_name",
        lambda _sid: None,
    )
    monkeypatch.setattr(
        annual_report_service.desktop_pet_service,
        "status",
        lambda: {"enabled": False, "skin_id": "builtin"},
    )
    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: None)
    monkeypatch.setattr(
        avatar_router_module,
        "AVATAR_CACHE_ROOT",
        (tmp_path / "data" / "avatar").resolve(),
    )
    monkeypatch.setattr(
        expression_review_store,
        "REVIEW_LOG_PATH",
        tmp_path / "logs" / "expression_review" / "review_logs.json",
    )
    monkeypatch.setattr(
        expression_review_store,
        "REVIEW_LOG_JSONL_PATH",
        tmp_path / "logs" / "expression_review" / "review_logs.jsonl",
    )

    app = FastAPI()
    app.include_router(annual_report_router_module.router, prefix="/api/webui")
    with TestClient(app) as client:
        yield engine, tmp_path, client

    annual_report_service._clear_runtime_caches()
    engine.dispose()


def _make_message(
    *,
    message_id: str,
    timestamp: datetime,
    received_at: Optional[datetime] = None,
    platform: str = "qq",
    user_id: str = "u1",
    user_nickname: str = "小七",
    user_cardname: Optional[str] = None,
    group_id: Optional[str] = None,
    group_name: Optional[str] = None,
    session_id: str = "sess_1",
    text_content: str = "hello",
    is_emoji: bool = False,
    is_command: bool = False,
    is_notify: bool = False,
    raw_content: bytes = b"",
) -> Any:
    from src.common.database.database_model import Messages

    return Messages(
        message_id=message_id,
        timestamp=timestamp,
        received_at=received_at,
        platform=platform,
        user_id=user_id,
        user_nickname=user_nickname,
        user_cardname=user_cardname,
        group_id=group_id,
        group_name=group_name,
        session_id=session_id,
        is_emoji=is_emoji,
        is_command=is_command,
        is_notify=is_notify,
        raw_content=raw_content,
        processed_plain_text=text_content,
    )


def test_router_handlers_are_plain_def_and_mounted_in_routes() -> None:
    """路由必须全部为同步 def 且挂载到主 WebUI 路由中。"""
    from src.webui.routers import annual_report as annual_report_router_module
    from src.webui.routes import router as webui_main_router

    assert not inspect.iscoroutinefunction(annual_report_router_module.get_annual_report_meta_endpoint)
    assert not inspect.iscoroutinefunction(annual_report_router_module.get_annual_report_endpoint)

    app = FastAPI()
    app.include_router(webui_main_router)
    openapi_paths = set(app.openapi()["paths"].keys())
    assert "/api/webui/annual-report/meta" in openapi_paths
    assert "/api/webui/annual-report/{year}" in openapi_paths


def test_empty_database_returns_clean_empty_tier(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空数据库时返回合法的 empty 分级与兜底 2026 年份元信息。"""
    from src.services import annual_report_service

    _engine, _tmp_path, client = isolated_annual_env
    monkeypatch.setattr(annual_report_service, "_current_date", lambda: date(2027, 1, 2))

    meta_resp = client.get("/api/webui/annual-report/meta")
    assert meta_resp.status_code == 200
    meta = meta_resp.json()
    assert meta["available_years"] == [2026]
    assert meta["default_year"] == 2026
    assert meta["cached_years"] == []
    assert meta["bot_profile"]["nickname"] == "麦麦"
    assert meta["year_summaries"] == [{"year": 2026, "tier": "empty", "real_messages": 0, "local_messages": 0}]

    report_resp = client.get("/api/webui/annual-report/2026")
    assert report_resp.status_code == 200
    data = report_resp.json()
    assert data["year"] == 2026
    assert data["from_cache"] is False
    assert data["tier"] == "empty"
    assert data["overview"]["total_messages"] == 0
    assert data["overview"]["peak_month"] is None
    assert data["overview"]["busiest_day"] is None
    assert data["overview"]["first_message"] is None
    assert data["rhythm"]["peak_hour"] == 0
    assert data["rhythm"]["peak_weekday"] == 0
    assert data["rhythm"]["latest_midnight_moment"] is None
    assert data["soul"]["emojis"]["status"] == "empty"
    assert data["soul"]["jargons"]["status"] == "empty"
    assert data["soul"]["expressions"]["status"] == "empty"
    assert data["soul"]["memories"]["status"] == "disabled"
    assert data["compute"]["status"] == "empty"
    assert data["compute"]["estimated_cost"] is None
    assert data["compute"]["eco"]["status"] == "empty"
    assert [s["key"] for s in data["persona"]["scores"]] == ["chatty", "night_owl", "meme", "bond"]

    # 非法年份走参数校验
    assert client.get("/api/webui/annual-report/1999").status_code == 422


def test_year_boundaries_dedupe_local_exclusion_and_private_grouping(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验半开时间边界、COALESCE(received_at,timestamp)、迁移去重、本地流隔离、私聊归属与跨平台挚友合并。"""
    from src.services import annual_report_service

    engine, _tmp_path, client = isolated_annual_env
    session_names = {
        "group_sess_1": "麦麦茶话会",
        "priv_sess_1": "阿哲的私聊",
    }
    monkeypatch.setattr(
        annual_report_service.chat_manager,
        "get_session_name",
        lambda sid: session_names.get(sid),
    )
    monkeypatch.setattr(annual_report_service, "_current_date", lambda: date(2027, 1, 2))

    with Session(engine) as session:
        session.add(
            ChatSession(
                session_id="group_sess_1",
                platform="qq",
                user_id=None,
                group_id="g100",
                group_name="麦麦茶话会",
            )
        )
        session.add(
            ChatSession(
                session_id="priv_sess_1",
                platform="qq",
                user_id="u_azhe",
                user_nickname="阿哲",
            )
        )
        ind = Individual(individual_id="ind_xiaoqi", display_name="小七", is_known=True)
        session.add(ind)
        session.flush()
        session.add(
            PersonInfo(
                person_id="p_qq_xiaoqi",
                individual_id="ind_xiaoqi",
                platform="qq",
                user_id="u_xiaoqi_qq",
                user_nickname="QQ小七",
                group_cardname=json.dumps(
                    [
                        {"group_id": "g100", "group_cardname": "马甲A"},
                        {"group_id": "g101", "group_cardname": "马甲B"},
                    ],
                    ensure_ascii=False,
                ),
                first_known_time=datetime(2026, 3, 1, 10, 0, 0),
            )
        )
        session.add(
            PersonInfo(
                person_id="p_dc_xiaoqi",
                individual_id="ind_xiaoqi",
                platform="discord",
                user_id="u_xiaoqi_dc",
                user_nickname="DC小七",
                first_known_time=datetime(2026, 4, 1, 10, 0, 0),
            )
        )

        # 跨年与精确半开区间边界
        m_prev_year = _make_message(
            message_id="prev_1",
            timestamp=datetime(2025, 12, 31, 23, 59, 59, 999999),
            session_id="group_sess_1",
            group_id="g100",
            group_name="麦麦茶话会",
            user_id="u_xiaoqi_qq",
        )
        m_next_year = _make_message(
            message_id="next_1",
            timestamp=datetime(2027, 1, 1, 0, 0, 0),
            session_id="group_sess_1",
            group_id="g100",
            group_name="麦麦茶话会",
            user_id="u_xiaoqi_qq",
        )
        # notice 消息必须排除
        m_notice = _make_message(
            message_id="notice",
            timestamp=datetime(2026, 2, 1, 12, 0, 0),
            session_id="group_sess_1",
            group_id="g100",
            user_id="u_xiaoqi_qq",
        )
        # received_at 落在 2026（即使 timestamp 在 2025）应被计入 2026
        m_coalesce = _make_message(
            message_id="coalesce_1",
            timestamp=datetime(2025, 12, 31, 23, 50, 0),
            received_at=datetime(2026, 1, 1, 0, 0, 0),
            session_id="group_sess_1",
            group_id="g100",
            group_name="麦麦茶话会",
            user_id="u_xiaoqi_qq",
            user_nickname="QQ小七",
            text_content="新年第一句",
        )
        # 同一个人跨平台发言
        m_discord = _make_message(
            message_id="dc_1",
            timestamp=datetime(2026, 1, 2, 3, 17, 0),
            platform="discord",
            session_id="group_sess_2",
            group_id="g200",
            group_name="深夜频道",
            user_id="u_xiaoqi_dc",
            user_nickname="DC小七",
            text_content="深夜打卡",
        )
        # 私聊用户发言与 Bot 出站回复（user_id=bot, group_id=None, 同 session_id）
        m_priv_user = _make_message(
            message_id="priv_u1",
            timestamp=datetime(2026, 1, 3, 21, 0, 0),
            platform="qq",
            session_id="priv_sess_1",
            user_id="u_azhe",
            user_nickname="阿哲",
            text_content="在吗",
        )
        m_priv_bot = _make_message(
            message_id="priv_b1",
            timestamp=datetime(2026, 1, 3, 21, 1, 0),
            platform="qq",
            session_id="priv_sess_1",
            user_id="999999",
            user_nickname="麦麦",
            text_content="在呀！有什么想聊的",
        )
        # 迁移复制行（应被排除）
        m_migrated_dup = _make_message(
            message_id="dup_1",
            timestamp=datetime(2026, 1, 3, 21, 2, 0),
            platform="qq",
            session_id="priv_sess_1",
            user_id="u_azhe",
            text_content="重复复制行",
        )
        # 本地调试流消息
        m_local_webui = _make_message(
            message_id="local_1",
            timestamp=datetime(2026, 1, 4, 15, 0, 0),
            platform="webui",
            session_id="webui_s1",
            user_id="owner",
            user_nickname="主人",
            text_content="本地测试",
        )
        m_local_virtual = _make_message(
            message_id="local_2",
            timestamp=datetime(2026, 1, 4, 15, 5, 0),
            platform="qq",
            group_id="webui_virtual_group_9",
            session_id="virtual_s1",
            user_id="owner",
            text_content="虚拟群测试",
        )

        session.add_all(
            [
                m_prev_year,
                m_next_year,
                m_notice,
                m_coalesce,
                m_discord,
                m_priv_user,
                m_priv_bot,
                m_migrated_dup,
                m_local_webui,
                m_local_virtual,
            ]
        )
        session.flush()
        assert m_migrated_dup.id is not None
        session.execute(
            chat_migration_copies.insert().values(
                table_name="mai_messages",
                origin="old",
                target="new",
                target_key=str(m_migrated_dup.id),
            )
        )

        # 在线时长：跨 2025/2026 边界且存在重叠区间
        session.add_all(
            [
                OnlineTime(
                    timestamp=datetime(2026, 1, 1, 2, 0, 0),
                    duration_minutes=5,
                    start_timestamp=datetime(2025, 12, 31, 22, 0, 0),
                    end_timestamp=datetime(2026, 1, 1, 2, 0, 0),
                ),
                OnlineTime(
                    timestamp=datetime(2026, 1, 1, 4, 0, 0),
                    duration_minutes=5,
                    start_timestamp=datetime(2026, 1, 1, 1, 0, 0),
                    end_timestamp=datetime(2026, 1, 1, 4, 0, 0),
                ),
            ]
        )
        session.commit()

    # 1) meta 检查多年度统计与分级（2027-01 默认展示刚结束的 2026，同时保留 2027 可手动切换）
    meta = client.get("/api/webui/annual-report/meta").json()
    assert meta["available_years"] == [2027, 2026, 2025]
    assert meta["default_year"] == 2026
    summary_2026 = next(item for item in meta["year_summaries"] if item["year"] == 2026)
    assert summary_2026 == {"year": 2026, "tier": "starter", "real_messages": 4, "local_messages": 2}

    # 2) 默认 include_local=false
    rep = client.get("/api/webui/annual-report/2026").json()
    assert rep["tier"] == "starter"
    assert rep["data_coverage"]["excluded_local_messages"] == 2
    assert rep["data_coverage"]["has_real_messages"] is True
    assert rep["overview"]["total_messages"] == 4
    assert rep["overview"]["bot_replies"] == 1
    assert rep["overview"]["user_messages"] == 3
    assert rep["overview"]["bot_chars"] == len("在呀！有什么想聊的")
    assert rep["overview"]["active_days"] == 3
    assert rep["overview"]["max_streak_days"] == 3
    assert rep["overview"]["max_streak_start"] == "2026-01-01"
    assert rep["overview"]["max_streak_end"] == "2026-01-03"
    assert rep["overview"]["online_hours"] == 4.0
    assert rep["overview"]["first_message"]["snippet"] == "新年第一句"
    assert rep["overview"]["first_message"]["session_name"] == "麦麦茶话会"

    # 深夜时刻与绝不输出 raw session_id / user_id
    assert rep["rhythm"]["midnight_count"] == 2
    assert rep["rhythm"]["latest_midnight_moment"]["time_str"] == "03:17"
    assert rep["rhythm"]["latest_midnight_moment"]["person_name"] == "小七"

    # 社交：私聊按 session_id 合并用户+Bot，跨平台好友合并 QQ+Discord
    assert rep["social"]["total_groups"] == 2
    assert rep["social"]["total_private_chats"] == 1
    assert rep["social"]["top_private_chats"][0]["name"] == "阿哲的私聊"
    assert rep["social"]["top_private_chats"][0]["message_count"] == 2
    assert rep["social"]["top_private_chats"][0]["bot_reply_count"] == 1
    assert rep["social"]["new_friends_count"] == 1  # 同一个 individual_id 去重
    assert rep["social"]["top_friends"][0]["name"] == "小七"
    assert rep["social"]["top_friends"][0]["platforms"] == ["discord", "qq"]
    assert rep["social"]["top_friends"][0]["interaction_count"] == 2
    assert rep["social"]["top_nickname_changer"] == {"name": "小七", "alias_count": 2}

    serialized_without_avatar = json.dumps(
        {key: value for key, value in rep.items() if key != "bot_avatar_url"},
        ensure_ascii=False,
    )
    assert "priv_sess_1" not in serialized_without_avatar
    assert "u_xiaoqi_qq" not in serialized_without_avatar
    assert "u_azhe" not in serialized_without_avatar
    assert "999999" not in serialized_without_avatar

    # 3) include_local=true 包含本地调试流
    rep_local = client.get("/api/webui/annual-report/2026?include_local=true").json()
    assert rep_local["overview"]["total_messages"] == 6
    assert rep_local["data_coverage"]["excluded_local_messages"] == 0


def test_only_local_messages_yields_empty_until_include_local_true(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
) -> None:
    """仅有本地消息时默认报告呈 empty 并提示 excluded_local_messages，切开关后可见。"""
    engine, _tmp_path, client = isolated_annual_env
    with Session(engine) as session:
        session.add(
            _make_message(
                message_id="only_local_1",
                timestamp=datetime(2026, 5, 1, 10, 0, 0),
                platform="webui",
                session_id="webui_chat",
                user_id="owner",
                user_nickname="主人",
                text_content="网页试聊",
            )
        )
        session.commit()

    rep_default = client.get("/api/webui/annual-report/2026").json()
    assert rep_default["tier"] == "empty"
    assert rep_default["data_coverage"]["has_real_messages"] is False
    assert rep_default["data_coverage"]["excluded_local_messages"] == 1
    assert rep_default["overview"]["total_messages"] == 0

    rep_local = client.get("/api/webui/annual-report/2026?include_local=true").json()
    assert rep_local["tier"] == "starter"
    assert rep_local["overview"]["total_messages"] == 1


def test_soul_emojis_jargons_expressions_and_a_memorix_readonly(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证表情包 msgpack 解包、黑话过滤 archived/snapshot、坏 UTF-8 表达容错、以及 A_memorix 纯只读聚合。"""
    from src.learners import expression_review_store
    from src.services import annual_report_service
    from src.webui.routers import memory as memory_router_module

    engine, tmp_path, client = isolated_annual_env
    store = _ReadOnlyMemoryStore()
    try:
        store.conn.executemany(
            """
            INSERT INTO episodes (episode_id, source, title, summary, event_time_start, event_time_end, paragraph_count, llm_confidence, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "ep_spr",
                    "chat_summary:g1",
                    "春日野餐",
                    "去公园晒太阳",
                    datetime(2026, 4, 10).timestamp(),
                    datetime(2026, 4, 10).timestamp(),
                    5,
                    0.9,
                    datetime(2026, 4, 10).timestamp(),
                    datetime(2026, 4, 10).timestamp(),
                ),
                (
                    "ep_win",
                    "chat_summary:g1",
                    "跨年倒数",
                    "群里刷屏守岁",
                    datetime(2026, 12, 31).timestamp(),
                    datetime(2026, 12, 31).timestamp(),
                    8,
                    0.95,
                    datetime(2026, 12, 31).timestamp(),
                    datetime(2026, 12, 31).timestamp(),
                ),
            ],
        )
        store.conn.execute(
            """
            INSERT INTO relations (hash, subject, predicate, object, confidence, access_count, reinforcement_count, retention_strength, is_pinned, is_permanent, is_inactive, created_at, last_reinforced)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "rel_1",
                "小七",
                "喜欢",
                "冰美式",
                0.95,
                10,
                6,
                0.9,
                1,
                0,
                0,
                datetime(2026, 5, 1).timestamp(),
                datetime(2026, 9, 1).timestamp(),
            ),
        )
        store.conn.execute(
            """
            INSERT INTO relations (hash, subject, predicate, object, confidence, access_count, reinforcement_count, retention_strength, is_pinned, is_permanent, is_inactive, created_at, last_reinforced)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "rel_inactive",
                "已遗忘",
                "应该",
                "不显示",
                0.9,
                1,
                1,
                0.5,
                0,
                0,
                1,
                datetime(2026, 5, 1).timestamp(),
                datetime(2026, 9, 1).timestamp(),
            ),
        )
        store.conn.commit()
        monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: store)

        monkeypatch.setattr(
            annual_report_service.chat_manager,
            "get_session_name",
            lambda sid: "造梗大群" if sid == "g_meme" else None,
        )

        # 写入近期审核日志彩蛋
        jsonl_path = expression_review_store.REVIEW_LOG_JSONL_PATH
        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        jsonl_path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "id": "rev1",
                            "event": "ai_review",
                            "created_at": "2026-12-01T12:00:00+08:00",
                            "session_id": "g_meme",
                            "passed": False,
                            "reason": "太怪了",
                            "situation": "怪情景",
                            "style": "怪话",
                            "source": "auto",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "id": "man1",
                            "event": "manual_rescue",
                            "created_at": "2026-12-01T13:00:00+08:00",
                            "review_log_id": "rev1",
                            "expression_id": 1,
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        with Session(engine) as session:
            # 表情包：Images.query_count=999 不能冒充 2026 发送次数
            emoji_img = Images(
                image_hash="hash_cat_1",
                description="偷笑猫猫",
                full_path="data/emoji/cat.png",
                image_type=ImageType.EMOJI,
                query_count=999,
                is_registered=True,
                is_banned=False,
                vlm_processed=True,
                record_time=datetime(2026, 5, 2, 12, 0, 0),
            )
            seen_photo = Images(
                image_hash="hash_photo_1",
                description="风景图",
                full_path="data/images/pic.png",
                image_type=ImageType.IMAGE,
                vlm_processed=True,
                record_time=datetime(2026, 6, 1, 12, 0, 0),
            )
            session.add_all([emoji_img, seen_photo])
            session.flush()

            valid_emoji_raw = msgpack.packb([{"type": "emoji", "data": "[表情包]", "hash": "hash_cat_1"}])
            legacy_no_hash_raw = msgpack.packb([{"type": "emoji", "data": "[表情包]"}])
            assert isinstance(valid_emoji_raw, bytes)
            assert isinstance(legacy_no_hash_raw, bytes)
            session.add_all(
                [
                    _make_message(
                        message_id="em_1",
                        timestamp=datetime(2026, 5, 3, 12, 0, 0),
                        user_id="999999",
                        session_id="g_meme",
                        is_emoji=True,
                        raw_content=valid_emoji_raw,
                    ),
                    _make_message(
                        message_id="em_2",
                        timestamp=datetime(2026, 5, 4, 12, 0, 0),
                        user_id="999999",
                        session_id="g_meme",
                        is_emoji=True,
                        raw_content=valid_emoji_raw,
                    ),
                    _make_message(
                        message_id="em_legacy",
                        timestamp=datetime(2026, 5, 5, 12, 0, 0),
                        user_id="999999",
                        session_id="g_meme",
                        is_emoji=True,
                        raw_content=legacy_no_hash_raw,
                    ),
                ]
            )

            # 黑话：排除 archived=1 和 scope_kind='snapshot'
            session.add_all(
                [
                    Jargon(
                        content="赛博榨菜",
                        meaning="下饭聊天内容",
                        count=42,
                        is_jargon=True,
                        scope_kind="chat",
                        scope_id="g_meme",
                        session_id_dict=json.dumps({"g_meme": 42}),
                        archived=False,
                        created_timestamp=datetime(2026, 6, 1),
                        updated_timestamp=datetime(2026, 12, 1),
                    ),
                    Jargon(
                        content="已归档老梗",
                        meaning="不应该出现",
                        count=999,
                        is_jargon=True,
                        scope_kind="chat",
                        scope_id="g_meme",
                        archived=True,
                        created_timestamp=datetime(2026, 6, 1),
                        updated_timestamp=datetime(2026, 12, 1),
                    ),
                    Jargon(
                        content="退组快照梗",
                        meaning="不应该出现",
                        count=888,
                        is_jargon=True,
                        scope_kind="snapshot",
                        scope_id="g_meme",
                        archived=False,
                        created_timestamp=datetime(2026, 6, 1),
                        updated_timestamp=datetime(2026, 12, 1),
                    ),
                    JargonLearningRecord(
                        content="赛博榨菜",
                        session_id="g_meme",
                        scope_kind="chat",
                        scope_id="g_meme",
                        excerpt="私密原话片段绝对不导出",
                        recorded_at=datetime(2026, 11, 29, 8, 0, 0),
                    ),
                ]
            )

            # 表达方式：含一条正常记录 + 一条坏 UTF-8 BLOB session_id 记录
            session.add(
                Expression(
                    situation="群聊冷场",
                    style="抖机灵接话",
                    content_list="[]",
                    count=18,
                    create_time=datetime(2026, 7, 1),
                    last_active_time=datetime(2026, 10, 1),
                    session_id="g_meme",
                )
            )
            session.commit()
            session.connection().exec_driver_sql(
                "INSERT INTO expressions (situation, style, content_list, count, last_active_time, create_time, session_id, checked) "
                "VALUES (?, ?, '[]', 99, '2026-10-02 00:00:00', '2026-10-02 00:00:00', X'FFFE', 0)",
                ("坏编码情景", "坏编码风格"),
            )
            session.commit()

        rep = client.get("/api/webui/annual-report/2026").json()

        # 表情验证
        emojis = rep["soul"]["emojis"]
        assert emojis["status"] == "ok"
        assert emojis["seen_images_count"] == 2
        assert emojis["library_total"] == 1
        assert len(emojis["top_emojis"]) == 1
        assert emojis["top_emojis"][0]["count"] == 2  # 真实发送 2 次，而非 query_count 999
        assert emojis["top_emojis"][0]["image_url"].endswith("/thumbnail?original=true")

        # 黑话验证
        jargons = rep["soul"]["jargons"]
        assert jargons["status"] == "ok"
        assert jargons["total_active"] == 1
        assert jargons["top_jargons"] == [{"word": "赛博榨菜", "count": 42, "meaning": "下饭聊天内容"}]
        assert jargons["top_jargon_group"] == {"name": "造梗大群", "count": 42}
        assert rep["data_coverage"]["jargon_records_since"] == "2026-11-29"
        assert "2026-11-29" in jargons["coverage_note"]
        assert "私密原话片段绝对不导出" not in json.dumps(rep, ensure_ascii=False)

        # 表达习惯验证（坏 UTF-8 BLOB 被安全排除）
        expressions = rep["soul"]["expressions"]
        assert expressions["status"] == "ok"
        assert expressions["total_active"] == 1
        assert expressions["top_expressions"] == [{"situation": "群聊冷场", "style": "抖机灵接话", "count": 18}]
        assert expressions["recent_review_egg"] == {"blocked": 1, "rescued": 1}

        # A_memorix 只读聚合验证
        memories = rep["soul"]["memories"]
        assert memories["status"] == "ok"
        assert memories["episodes_count"] == 2
        assert memories["relations_count"] == 1
        assert len(memories["seasonal_moments"]) == 2
        assert memories["top_bonds"][0]["label"] == "小七 · 喜欢 · 冰美式"
        assert 0 <= memories["top_bonds"][0]["score"] <= 100
        assert len(store.queries) >= 4
    finally:
        store.close()


def test_compute_cost_config_eco_and_error_propagation(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证未配置价格时隐藏 estimated_cost、工具/日程/桌宠生态汇总、以及子模块显式报错且不缓存。"""
    from src.services import annual_report_service
    from src.services.statistics_usage_hourly import CURSOR_SOURCE
    from src.webui.routers import memory as memory_router_module

    engine, tmp_path, client = isolated_annual_env

    # 写日程与桌宠探索文件
    sched_dir = tmp_path / "data" / "schedules"
    sched_dir.mkdir(parents=True, exist_ok=True)
    (sched_dir / "g1.json").write_text(
        json.dumps(
            [
                {
                    "id": "todo_1",
                    "session_id": "g1",
                    "text": "私密日程内容不透出",
                    "created_at": datetime(2026, 11, 20).timestamp(),
                    "status": "completed",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    pet_dir = tmp_path / "data" / "desktop_pet"
    pet_dir.mkdir(parents=True, exist_ok=True)
    (pet_dir / "exploration_tasks.json").write_text(
        json.dumps(
            [
                {
                    "id": "exp_1",
                    "session_id": "g1",
                    "goal": "私密探索目标不透出",
                    "status": "completed",
                    "created_at": datetime(2026, 11, 25).timestamp(),
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        annual_report_service.desktop_pet_service,
        "status",
        lambda: {"enabled": True, "skin_id": "builtin"},
    )

    with Session(engine) as session:
        session.add(StatisticsAggregationCursor(source_name=CURSOR_SOURCE, last_processed_id=1))
        session.add(
            StatisticsUsageHourly(
                bucket_time=datetime(2026, 6, 1, 10, 0, 0),
                request_type="replyer",
                provider_name="openai",
                model_name="free-model",
                task_name="replyer",
                session_id="g1",
                request_count=3,
                prompt_tokens=600,
                completion_tokens=400,
                cache_hit_tokens=300,
                cache_miss_tokens=300,
                cost=0.0,
            )
        )
        t_ok = ToolRecord(
            tool_id="t1",
            timestamp=datetime(2026, 6, 20, 12, 0, 0),
            session_id="g1",
            tool_name="query_memory",
            tool_data=json.dumps({"success": True}),
        )
        t_peek = ToolRecord(
            tool_id="t2",
            timestamp=datetime(2026, 6, 21, 12, 0, 0),
            session_id="g1",
            tool_name="desktop_pet_screen",
            tool_data=json.dumps({"success": False}),
        )
        t_dup = ToolRecord(
            tool_id="t3",
            timestamp=datetime(2026, 6, 21, 12, 5, 0),
            session_id="g1",
            tool_name="query_memory",
            tool_data=json.dumps({"success": True}),
        )
        session.add_all([t_ok, t_peek, t_dup])
        session.flush()
        assert t_dup.id is not None
        session.execute(
            chat_migration_copies.insert().values(
                table_name="tool_records",
                origin="old",
                target="new",
                target_key=str(t_dup.id),
            )
        )
        session.commit()

    # 1) 未配置单价且 cost=0：has_cost_config=False, estimated_cost=None
    rep_no_price = client.get("/api/webui/annual-report/2026").json()
    assert rep_no_price["data_coverage"]["has_cost_config"] is False
    assert rep_no_price["data_coverage"]["cache_metrics_since"] == "2026-06-01"
    assert rep_no_price["data_coverage"]["tool_records_since"] == "2026-06-20"
    assert rep_no_price["compute"]["status"] == "ok"
    assert rep_no_price["compute"]["total_tokens"] == 1000
    assert rep_no_price["compute"]["cache_saved_tokens"] == 300
    assert rep_no_price["compute"]["cache_hit_rate"] == 50.0
    assert rep_no_price["compute"]["estimated_cost"] is None
    assert rep_no_price["compute"]["eco"]["status"] == "ok"
    assert rep_no_price["compute"]["eco"]["total_calls"] == 2  # 去除了迁移重复行
    assert rep_no_price["compute"]["eco"]["success_rate"] == 50.0
    assert rep_no_price["compute"]["eco"]["schedules_count"] == 1
    assert rep_no_price["compute"]["eco"]["pet_explorations"] == 1
    assert rep_no_price["compute"]["eco"]["pet_screen_peeks"] == 1
    assert rep_no_price["compute"]["eco"]["pet_skin"] == "麦麦（内置）"
    assert "私密日程内容不透出" not in json.dumps(rep_no_price, ensure_ascii=False)
    assert "私密探索目标不透出" not in json.dumps(rep_no_price, ensure_ascii=False)

    # 2) 配置了非零单价后 refresh=true：has_cost_config=True, estimated_cost=0.0
    fake_model_cfg = SimpleNamespace(
        models=[
            ModelInfo(
                model_type="llm",
                model_identifier="gpt-4o",
                name="free-model",
                api_provider="openai",
                price_in=1.0,
                price_out=2.0,
            )
        ]
    )
    monkeypatch.setattr(annual_report_service, "_get_model_config", lambda: fake_model_cfg)
    rep_with_price = client.get("/api/webui/annual-report/2026?refresh=true").json()
    assert rep_with_price["data_coverage"]["has_cost_config"] is True
    assert rep_with_price["compute"]["estimated_cost"] == 0.0

    # 3) A_memorix 抛错时必须显式暴露 error + error_detail 且不落盘缓存
    class _BrokenStore:
        def query(self, _sql: str, _params: Any = None) -> List[Dict[str, Any]]:
            raise RuntimeError("metadata.db 损坏")

    monkeypatch.setattr(memory_router_module, "_get_memory_metadata_store", lambda: _BrokenStore())
    cache_path = tmp_path / "data" / "statistics" / "annual_report_2026.json"
    cache_path.unlink(missing_ok=True)
    rep_err = client.get("/api/webui/annual-report/2026?refresh=true").json()
    assert rep_err["soul"]["memories"]["status"] == "error"
    assert "metadata.db 损坏" in rep_err["soul"]["memories"]["error_detail"]
    assert not cache_path.exists()
    # 4) 坏日程 JSON 必须显式置 eco.status == "error"（不吞错）
    (sched_dir / "broken.json").write_text("{broken json", encoding="utf-8")
    rep_sched_err = client.get("/api/webui/annual-report/2026?refresh=true").json()
    assert rep_sched_err["compute"]["eco"]["status"] == "error"
    assert rep_sched_err["compute"]["eco"]["error_detail"] is not None
    (sched_dir / "broken.json").unlink()


def test_llm_usage_fallback_and_dedupe_when_hourly_not_ready(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
) -> None:
    """当小时汇总游标未追平时，直接查 llm_usage 并排除 chat_migration_copies 重复行。"""
    engine, _tmp_path, client = isolated_annual_env
    with Session(engine) as session:
        u1 = ModelUsage(
            model_name="deepseek-chat",
            model_assign_name="主力模型",
            model_api_provider_name="ds",
            session_id="g1",
            request_type="replyer",
            time_cost=1.2,
            timestamp=datetime(2026, 8, 1, 12, 0, 0),
            prompt_tokens=1000,
            completion_tokens=500,
            total_tokens=1500,
            prompt_cache_enabled=True,
            prompt_cache_hit_tokens=400,
            prompt_cache_miss_tokens=600,
            cost=0.15,
        )
        u_dup = ModelUsage(
            model_name="deepseek-chat",
            model_assign_name="主力模型",
            model_api_provider_name="ds",
            session_id="g1",
            request_type="replyer",
            time_cost=1.0,
            timestamp=datetime(2026, 8, 1, 12, 5, 0),
            prompt_tokens=9999,
            completion_tokens=9999,
            total_tokens=19998,
            prompt_cache_enabled=True,
            prompt_cache_hit_tokens=9999,
            prompt_cache_miss_tokens=0,
            cost=9.99,
        )
        session.add_all([u1, u_dup])
        session.flush()
        assert u_dup.id is not None
        session.execute(
            chat_migration_copies.insert().values(
                table_name="llm_usage",
                origin="old",
                target="new",
                target_key=str(u_dup.id),
            )
        )
        session.commit()

    rep = client.get("/api/webui/annual-report/2026").json()
    compute = rep["compute"]
    assert compute["status"] == "ok"
    assert compute["total_tokens"] == 1500
    assert compute["prompt_tokens"] == 1000
    assert compute["completion_tokens"] == 500
    assert compute["cache_saved_tokens"] == 400
    assert compute["cache_hit_rate"] == 40.0
    assert compute["estimated_cost"] == 0.15
    assert compute["models"] == [{"name": "主力模型", "tokens": 1500, "pct": 100.0}]
    assert rep["data_coverage"]["has_cost_config"] is True
    assert rep["data_coverage"]["cache_metrics_since"] == "2026-08-01"


def test_single_flight_and_disk_cache_behavior(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证每年度磁盘缓存命中、refresh 绕过缓存、以及并发请求的 per-year 单飞锁。"""
    from src.services import annual_report_service

    _engine, tmp_path, client = isolated_annual_env

    call_count = 0
    call_lock = threading.Lock()
    entered_event = threading.Event()
    release_event = threading.Event()
    original_compute = annual_report_service._compute_annual_report

    def slow_compute(*, year: int, include_local: bool):
        nonlocal call_count
        with call_lock:
            call_count += 1
        entered_event.set()
        assert release_event.wait(timeout=5.0)
        return original_compute(year=year, include_local=include_local)

    monkeypatch.setattr(annual_report_service, "_compute_annual_report", slow_compute)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fut1 = pool.submit(annual_report_service.get_annual_report, 2026)
        assert entered_event.wait(timeout=5.0)
        fut2 = pool.submit(annual_report_service.get_annual_report, 2026)
        time.sleep(0.05)
        release_event.set()
        res1 = fut1.result(timeout=5.0)
        res2 = fut2.result(timeout=5.0)

    assert call_count == 1
    assert {res1.from_cache, res2.from_cache} == {False, True}

    cache_file = tmp_path / "data" / "statistics" / "annual_report_2026.json"
    assert cache_file.is_file()

    # /meta 应反映缓存年份
    meta = client.get("/api/webui/annual-report/meta").json()
    assert 2026 in meta["cached_years"]

    # 第三次常规请求应直接命中缓存，不再调用 _compute_annual_report
    res3 = client.get("/api/webui/annual-report/2026").json()
    assert res3["from_cache"] is True
    assert call_count == 1

    # refresh=true 必须绕过缓存并重新计算
    res_refresh = client.get("/api/webui/annual-report/2026?refresh=true").json()
    assert res_refresh["from_cache"] is False
    assert call_count == 2

    # include_local=true 使用独立缓存文件
    res_local = client.get("/api/webui/annual-report/2026?include_local=true").json()
    assert res_local["from_cache"] is False
    assert call_count == 3
    assert (tmp_path / "data" / "statistics" / "annual_report_2026_local.json").is_file()
    res_local_cached = client.get("/api/webui/annual-report/2026?include_local=true").json()
    assert res_local_cached["from_cache"] is True
    assert call_count == 3


def test_tool_hourly_fallback_and_persona_free_of_dev_jargon(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
) -> None:
    """当 tool_records 为空时回退 statistics_tool_hourly，且 persona 文案不含开发术语。"""
    engine, _tmp_path, client = isolated_annual_env
    with Session(engine) as session:
        session.add(
            StatisticsToolHourly(
                bucket_time=datetime(2026, 4, 1, 10, 0, 0),
                tool_name="web_search",
                call_count=7,
            )
        )
        session.add(
            _make_message(
                message_id="p_msg_1",
                timestamp=datetime(2026, 4, 1, 10, 1, 0),
                session_id="s_clean",
                group_id="g_clean",
                group_name="日常群",
                user_id="u_clean",
                user_nickname="小明",
                text_content="早安",
            )
        )
        session.commit()

    rep = client.get("/api/webui/annual-report/2026").json()
    eco = rep["compute"]["eco"]
    assert eco["status"] == "ok"
    assert eco["total_calls"] == 7
    assert eco["success_rate"] is None
    assert eco["top_tools"] == [{"name": "web_search", "count": 7, "pct": 100.0}]

    persona_blob = json.dumps(rep["persona"], ensure_ascii=False)
    for forbidden in ("chat_manager", "SQLite", "A_memorix", "Prompt Cache", "Tier", "LLM", "VLM", "tool_records"):
        assert forbidden not in persona_blob


def test_tier_classification_thresholds() -> None:
    """校验消息数量分级阈值。"""
    from src.services import annual_report_service

    assert annual_report_service._classify_tier(0) == "empty"
    assert annual_report_service._classify_tier(1) == "starter"
    assert annual_report_service._classify_tier(4999) == "starter"
    assert annual_report_service._classify_tier(5000) == "light"
    assert annual_report_service._classify_tier(49999) == "light"
    assert annual_report_service._classify_tier(50000) == "full"


def test_owner_message_prompts_and_live_generation(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验三语主人寄语 Prompt 加载、人格注入、未配置 replyer 报错以及空响应报错。"""
    from src.common.prompt_i18n import load_prompt
    from src.services import annual_report_service

    engine, _tmp_path, client = isolated_annual_env

    for prompt_locale in ("zh-CN", "en-US", "ja-JP"):
        rendered = load_prompt(
            "webui_annual_owner_message",
            locale=prompt_locale,
            bot_name="墨白灵",
            alias_names="小白",
            year=2026,
            personality="嘴硬心软",
            behavior_style="喜欢夜聊",
            reply_style="短句吐槽",
        )
        assert "墨白灵" in rendered
        assert "2026" in rendered

    with Session(engine) as session:
        session.add(
            _make_message(
                message_id="owner_msg_1",
                timestamp=datetime(2026, 6, 1, 23, 30, 0),
                session_id="g_owner",
                group_id="g_owner",
                group_name="核心小群",
                user_id="u_owner",
                user_nickname="主人",
                text_content="今年继续冲",
            )
        )
        session.commit()

    # 1) 未配置 replyer 模型时必须返回 400（禁止静默兜底）
    no_model_resp = client.post("/api/webui/annual-report/2026/owner-message", json={"locale": "zh"})
    assert no_model_resp.status_code == 400
    assert "replyer" in no_model_resp.json()["detail"]

    # 2) 配置 replyer 模型后正确传入 PersonalityConfig 与年度数据
    fake_model_cfg = SimpleNamespace(
        models=[],
        model_task_config=SimpleNamespace(replyer=SimpleNamespace(model_list=["deepseek-chat"])),
    )
    monkeypatch.setattr(annual_report_service, "_get_model_config", lambda: fake_model_cfg)
    monkeypatch.setattr(
        annual_report_service,
        "_get_global_config",
        lambda: _FakeConfig(nickname="墨白灵", personality="冷面吐槽但默默记着一切"),
    )

    captured_messages: List[Any] = []

    class _FakeLLMClient:
        async def generate_response_with_context(self, context_factory: Any, options: Any = None) -> Any:
            captured_messages.extend(context_factory(None))
            return SimpleNamespace(
                response="哼，算你2026年还记得常来聊天。明年也别指望我主动催你早睡啊。",
                reasoning="",
                model_name="deepseek-chat",
                tool_calls=None,
                output_items=(),
            )

    monkeypatch.setattr(annual_report_service, "_create_owner_message_llm_client", lambda: _FakeLLMClient())

    ok_resp = client.post(
        "/api/webui/annual-report/2026/owner-message",
        json={"locale": "zh-CN", "vow": "明年少熬夜"},
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["year"] == 2026
    assert body["bot_name"] == "墨白灵"
    assert body["model_name"] == "deepseek-chat"
    assert body["personality_hint"] == "傲娇日常版"
    assert "2026" in body["content"]

    sys_text = captured_messages[0].parts[0].text
    user_text = captured_messages[1].parts[0].text
    assert "冷面吐槽但默默记着一切" in sys_text
    assert "明年少熬夜" in user_text

    # 3) 仅返回 reasoning / 空正文时必须显式报 502 错误
    class _EmptyContentClient:
        async def generate_response_with_context(self, context_factory: Any, options: Any = None) -> Any:
            return SimpleNamespace(
                response="   ",
                reasoning="thinking only",
                model_name="r1",
                tool_calls=None,
                output_items=(),
            )

    monkeypatch.setattr(annual_report_service, "_create_owner_message_llm_client", lambda: _EmptyContentClient())
    err_resp = client.post("/api/webui/annual-report/2026/owner-message", json={"locale": "zh-CN"})
    assert err_resp.status_code == 502
    assert "思考内容" in err_resp.json()["detail"]


def test_owner_message_memory_tool_calling_loop(
    isolated_annual_env: Tuple[Engine, Path, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开启记忆系统时应暴露记忆检索工具，并在模型触发工具调用后回填记忆再生成寄语。"""
    from src.llm_models.payload_content.context_item import (
        ContextItemMeta,
        ContextToolCall,
        FunctionCallItem,
        FunctionCallOutputItem,
    )
    from src.llm_models.payload_content.tool_option import ToolCall
    from src.services import annual_report_service
    from src.services.memory_service import MemoryHit, MemorySearchResult
    from src.webui.routers import memory as memory_router

    engine, _tmp_path, client = isolated_annual_env
    store = _ReadOnlyMemoryStore()
    store.conn.execute(
        """
        INSERT INTO episodes (episode_id, source, title, summary, event_time_start, event_time_end, paragraph_count, llm_confidence, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "ep_summer",
            "chat_summary:g_mem",
            "夏夜冰美式",
            "凌晨两点还和主人一起排查接口细节",
            datetime(2026, 7, 15, 2, 0).timestamp(),
            datetime(2026, 7, 15, 2, 30).timestamp(),
            6,
            0.96,
            datetime(2026, 7, 15, 2, 30).timestamp(),
            datetime(2026, 7, 15, 2, 30).timestamp(),
        ),
    )
    store.conn.execute(
        """
        INSERT INTO relations (hash, subject, predicate, object, confidence, access_count, reinforcement_count, retention_strength, is_pinned, is_permanent, is_inactive, created_at, last_reinforced)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "rel_owner",
            "主人",
            "偏好",
            "冰美式",
            0.95,
            8,
            5,
            0.9,
            1,
            0,
            0,
            datetime(2026, 7, 1).timestamp(),
            datetime(2026, 10, 1).timestamp(),
        ),
    )
    store.conn.commit()

    monkeypatch.setattr(memory_router, "_get_memory_metadata_store", lambda: store)
    monkeypatch.setattr(annual_report_service.a_memorix_host_service, "is_enabled", lambda: True)
    monkeypatch.setattr(annual_report_service.a_memorix_host_service, "is_stopping", lambda: False)

    with Session(engine) as session:
        session.add(
            _make_message(
                message_id="mem_owner_msg_1",
                timestamp=datetime(2026, 7, 15, 2, 5, 0),
                session_id="g_mem",
                group_id="g_mem",
                group_name="深夜测试群",
                user_id="u_owner",
                user_nickname="主人",
                text_content="冰美式续命",
            )
        )
        session.commit()

    fake_model_cfg = SimpleNamespace(
        models=[],
        model_task_config=SimpleNamespace(replyer=SimpleNamespace(model_list=["deepseek-chat"])),
    )
    monkeypatch.setattr(annual_report_service, "_get_model_config", lambda: fake_model_cfg)
    monkeypatch.setattr(
        annual_report_service,
        "_get_global_config",
        lambda: _FakeConfig(nickname="墨白灵", a_memorix_enabled=True),
    )

    search_calls: List[Dict[str, Any]] = []
    profile_calls: List[Dict[str, Any]] = []

    async def fake_search(query: str, **kwargs: Any) -> MemorySearchResult:
        search_calls.append({"query": query, **kwargs})
        return MemorySearchResult(
            summary="回忆起夏夜凌晨两点和主人喝冰美式排查问题的经历",
            hits=[MemoryHit(content="2026年7月凌晨两点主人请大家喝冰美式继续肝代码。", score=0.95)],
            success=True,
        )

    async def fake_profile_admin(**kwargs: Any) -> Dict[str, Any]:
        profile_calls.append(kwargs)
        if kwargs.get("action") == "resolve_identity":
            return {"success": True, "person_id": "p_owner"}
        return {
            "success": True,
            "person_name": "主人",
            "profile_text": "深夜常在群里一起折腾项目，喜欢冰美式。",
        }

    monkeypatch.setattr(annual_report_service.memory_service, "search", fake_search)
    monkeypatch.setattr(annual_report_service.memory_service, "profile_admin", fake_profile_admin)

    round_snapshots: List[Tuple[List[Any], Optional[List[str]]]] = []

    class _ToolCallingLLMClient:
        def __init__(self) -> None:
            self.round_num = 0

        async def generate_response_with_context(self, context_factory: Any, options: Any = None) -> Any:
            self.round_num += 1
            items = context_factory(None)
            tool_names = [opt.name for opt in options.tool_options] if options and options.tool_options else None
            round_snapshots.append((list(items), tool_names))

            if self.round_num == 1:
                tc_mem = ToolCall(
                    call_id="call_mem_1", func_name="query_memory", args={"query": "冰美式", "mode": "search"}
                )
                tc_prof = ToolCall(
                    call_id="call_prof_1", func_name="query_person_profile", args={"person_name": "主人"}
                )
                fc_items = (
                    FunctionCallItem(
                        meta=ContextItemMeta.create(logical_turn_id="turn_mem_1"),
                        tool_call=ContextToolCall(
                            call_id="call_mem_1",
                            func_name="query_memory",
                            args_json=json.dumps({"query": "冰美式", "mode": "search"}, ensure_ascii=False).encode(
                                "utf-8"
                            ),
                        ),
                    ),
                    FunctionCallItem(
                        meta=ContextItemMeta.create(logical_turn_id="turn_mem_1"),
                        tool_call=ContextToolCall(
                            call_id="call_prof_1",
                            func_name="query_person_profile",
                            args_json=json.dumps({"person_name": "主人"}, ensure_ascii=False).encode("utf-8"),
                        ),
                    ),
                )
                return SimpleNamespace(
                    response="",
                    reasoning="",
                    model_name="deepseek-chat",
                    tool_calls=[tc_mem, tc_prof],
                    output_items=fc_items,
                )

            return SimpleNamespace(
                response="还记得七月凌晨两点一起喝冰美式肝代码的那个晚上吗？2027 年也要继续叫我啊。",
                reasoning="",
                model_name="deepseek-chat",
                tool_calls=None,
                output_items=(),
            )

    monkeypatch.setattr(annual_report_service, "_create_owner_message_llm_client", lambda: _ToolCallingLLMClient())

    resp = client.post("/api/webui/annual-report/2026/owner-message", json={"locale": "zh-CN"})
    assert resp.status_code == 200
    assert "冰美式" in resp.json()["content"]

    assert len(round_snapshots) == 2
    assert round_snapshots[0][1] == ["query_memory", "query_person_profile"]
    round1_user_payload = json.loads(round_snapshots[0][0][1].parts[0].text)
    assert round1_user_payload["highlights"]["seasonal_memories"][0]["date"] == "2026-07-15"
    assert "凌晨两点还和主人一起排查接口细节" in round1_user_payload["highlights"]["seasonal_memories"][0]["summary"]
    assert round1_user_payload["highlights"]["top_bonds"] == ["主人 · 偏好 · 冰美式"]

    assert len(search_calls) == 1
    assert search_calls[0]["query"] == "冰美式"
    assert len(profile_calls) == 1
    assert profile_calls[0]["person_keyword"] == "主人"

    round2_items = round_snapshots[1][0]
    tool_outputs = [item for item in round2_items if isinstance(item, FunctionCallOutputItem)]
    assert len(tool_outputs) == 2
    assert "主人请大家喝冰美式" in tool_outputs[0].output
    assert "喜欢冰美式" in tool_outputs[1].output

    store.close()


def test_select_default_year_prefers_completed_year_over_new_year() -> None:
    """跨年后 1–11 月优先展示刚结束的上一年，12 月切换到当年，并兼容仅当年开服的新 Bot。"""
    from src.services import annual_report_service
    from src.webui.schemas.annual_report import YearSummaryItem

    def item(year: int, real_messages: int, local_messages: int = 0) -> YearSummaryItem:
        return YearSummaryItem(
            year=year,
            tier=annual_report_service._classify_tier(real_messages),
            real_messages=real_messages,
            local_messages=local_messages,
        )

    assert (
        annual_report_service._select_default_year(
            [item(2027, 12), item(2026, 10000), item(2025, 500)],
            today=date(2027, 1, 2),
        )
        == 2026
    )
    assert (
        annual_report_service._select_default_year(
            [item(2027, 25)],
            today=date(2027, 1, 2),
        )
        == 2027
    )
    assert (
        annual_report_service._select_default_year(
            [item(2027, 5), item(2026, 10000), item(2025, 500)],
            today=date(2026, 12, 20),
        )
        == 2026
    )
    assert (
        annual_report_service._select_default_year(
            [item(2027, 8000), item(2026, 10000)],
            today=date(2027, 12, 20),
        )
        == 2027
    )
    assert (
        annual_report_service._select_default_year(
            [item(2099, 5), item(2026, 100)],
            today=date(2027, 1, 2),
        )
        == 2026
    )
    assert (
        annual_report_service._select_default_year(
            [item(2027, 0, local_messages=10), item(2026, 50)],
            today=date(2027, 1, 2),
        )
        == 2026
    )
    assert annual_report_service._resolve_preferred_report_year(date(2026, 4, 15)) == 2026
