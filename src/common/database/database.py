from contextlib import contextmanager
from time import perf_counter
from typing import Dict, Generator, Optional, Set, Tuple, TYPE_CHECKING

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, Session, create_engine

import sqlite3
import threading

from src.common.paths import get_instance_root
from src.common.database.migrations import create_database_migration_bootstrapper
from src.common.logger import get_logger

if TYPE_CHECKING:
    from sqlite3 import Connection as SQLite3Connection

logger = get_logger("database")


# 定义数据库文件路径
ROOT_PATH = get_instance_root()
_DB_DIR = ROOT_PATH / "data"
_DB_FILE = _DB_DIR / "MaiBot.db"

# 确保数据库目录存在
_DB_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_URL = f"sqlite:///{_DB_FILE}"


@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection: "SQLite3Connection", connection_record):
    """
    为每个新的数据库连接设置 SQLite PRAGMA。
    """
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=15000")
    cursor.execute("PRAGMA cache_size=-16000")  # 16MB × max 8 conns = 128MB 上限
    cursor.execute("PRAGMA temp_store=MEMORY")
    cursor.execute("PRAGMA mmap_size=268435456")  # 256MB OS 共享只读映射
    cursor.close()


# 连接数据库
engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False, "timeout": 15.0},
    pool_size=4,
    max_overflow=4,
    pool_pre_ping=False,
)

# 创建会话工厂（使用 sqlmodel.Session）
# 说明: 设置 expire_on_commit=False，避免在 with get_db_session() 块自动 commit 时，
# 已加载到内存中的 ORM 实例属性被标记为过期。否则会话关闭后实例进入 detached 状态，
# 任何属性访问都会触发刷新而抛出
# "Instance ... is not bound to a Session; attribute refresh operation cannot proceed".
# 跨会话使用的关联需要预加载；PersonInfo.individual 使用 joined 加载，避免会话关闭后再发起查询。
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
    class_=Session,
    expire_on_commit=False,
)
_migration_bootstrapper = create_database_migration_bootstrapper(engine)

_db_initialized = False
_runtime_indexes_ensured = False
_db_initialize_lock = threading.Lock()

_DEFAULT_BUSY_TIMEOUT_MS = 15000
_INDEX_BUSY_TIMEOUT_MS = 30000

_OBSOLETE_PERFORMANCE_INDEXES = (
    "ix_mai_messages_session_id",
    "ix_tool_records_session_id",
    "ix_tool_records_tool_name",
    "ix_jargons_content",
)

_RUNTIME_PERFORMANCE_INDEXES: Tuple[Tuple[str, str, str], ...] = (
    (
        "ix_jargons_status_count_id",
        "jargons",
        "CREATE INDEX IF NOT EXISTS ix_jargons_status_count_id "
        "ON jargons (is_jargon, count DESC, id DESC)",
    ),
    (
        "ix_jargons_global_count_id",
        "jargons",
        "CREATE INDEX IF NOT EXISTS ix_jargons_global_count_id "
        "ON jargons (is_global, count DESC, id DESC)",
    ),
    (
        "ix_jargons_complete_count_id",
        "jargons",
        "CREATE INDEX IF NOT EXISTS ix_jargons_complete_count_id "
        "ON jargons (is_complete, count DESC, id DESC)",
    ),
    # WebUI 按聊天流取最新一条消息（聊天流列表、时间线等）依赖该组合索引；
    # 只有 session_id 单列索引时，每组取 max(timestamp) 仍要扫全部行
    (
        "ix_mai_messages_session_id_timestamp",
        "mai_messages",
        "CREATE INDEX IF NOT EXISTS ix_mai_messages_session_id_timestamp "
        "ON mai_messages (session_id, timestamp)",
    ),
    # 统计优先使用实际接收时间，历史及出站消息使用上游时间。
    # 单列时间索引无法用于 COALESCE 的范围查询，需与统计查询匹配的表达式索引。
    (
        "ix_mai_messages_statistics_time",
        "mai_messages",
        "CREATE INDEX IF NOT EXISTS ix_mai_messages_statistics_time "
        "ON mai_messages (COALESCE(received_at, timestamp))",
    ),
    # 回复计数先匹配工具名，再按时间范围读取，避免扫描该工具的全部历史调用。
    (
        "ix_tool_records_tool_name_timestamp",
        "tool_records",
        "CREATE INDEX IF NOT EXISTS ix_tool_records_tool_name_timestamp "
        "ON tool_records (tool_name, timestamp)",
    ),
    (
        "ix_mai_messages_reply_to",
        "mai_messages",
        "CREATE INDEX IF NOT EXISTS ix_mai_messages_reply_to "
        "ON mai_messages (reply_to) WHERE reply_to IS NOT NULL",
    ),
    (
        "ix_mai_messages_timestamp",
        "mai_messages",
        "CREATE INDEX IF NOT EXISTS ix_mai_messages_timestamp ON mai_messages (timestamp)",
    ),
    (
        "ix_mai_messages_session_received_at",
        "mai_messages",
        "CREATE INDEX IF NOT EXISTS ix_mai_messages_session_received_at "
        "ON mai_messages (session_id, received_at) WHERE received_at IS NOT NULL",
    ),
    (
        "ix_mai_messages_session_ts_non_notice",
        "mai_messages",
        "CREATE INDEX IF NOT EXISTS ix_mai_messages_session_ts_non_notice "
        "ON mai_messages (session_id, timestamp) WHERE message_id != 'notice'",
    ),
    (
        "ix_expressions_session_id_style",
        "expressions",
        "CREATE INDEX IF NOT EXISTS ix_expressions_session_id_style ON expressions (session_id, style)",
    ),
    (
        "ix_tool_records_session_timestamp",
        "tool_records",
        "CREATE INDEX IF NOT EXISTS ix_tool_records_session_timestamp "
        "ON tool_records (session_id, timestamp)",
    ),
    (
        "ix_online_time_end_timestamp",
        "online_time",
        "CREATE INDEX IF NOT EXISTS ix_online_time_end_timestamp ON online_time (end_timestamp)",
    ),
    (
        "ix_individuals_display_name",
        "individuals",
        "CREATE INDEX IF NOT EXISTS ix_individuals_display_name ON individuals (display_name)",
    ),
    (
        "ix_jargon_learning_records_scope",
        "jargon_learning_records",
        "CREATE INDEX IF NOT EXISTS ix_jargon_learning_records_scope "
        "ON jargon_learning_records (scope_kind, scope_id)",
    ),
    (
        "ix_jargon_learning_records_session",
        "jargon_learning_records",
        "CREATE INDEX IF NOT EXISTS ix_jargon_learning_records_session "
        "ON jargon_learning_records (session_id)",
    ),
)


def _is_sqlite_lock_error(exc: OperationalError) -> bool:
    """判断 OperationalError 是否为 SQLite 锁占用冲突。"""
    orig = exc.orig
    if isinstance(orig, sqlite3.OperationalError) and orig.sqlite_errorname in {"SQLITE_BUSY", "SQLITE_LOCKED"}:
        return True
    message = str(orig or exc).lower()
    return "database is locked" in message or "database table is locked" in message


def _is_missing_table_error(exc: OperationalError) -> bool:
    """判断 OperationalError 是否由目标表缺失引起。"""
    message = str(exc.orig or exc).lower()
    return "no such table" in message


def _collect_pending_index_changes() -> Tuple[Tuple[str, ...], Tuple[Tuple[str, str, str], ...]]:
    """只读检查 sqlite_master，计算需要删除、重建或补建的运行期索引。"""
    with engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'index')"
        ).all()

    existing_tables: Set[str] = set()
    existing_indexes: Dict[str, Optional[str]] = {}
    for entry_type, name, sql_text in rows:
        if entry_type == "table":
            existing_tables.add(str(name))
        elif entry_type == "index":
            existing_indexes[str(name)] = str(sql_text) if sql_text is not None else None

    indexes_to_drop = [
        name for name in _OBSOLETE_PERFORMANCE_INDEXES if name in existing_indexes
    ]
    # 旧库的 (session_id, timestamp DESC) 不会被 IF NOT EXISTS 覆盖，含 DESC 时才删掉重建。
    existing_session_ts_sql = existing_indexes.get("ix_mai_messages_session_id_timestamp") or ""
    rebuild_session_ts = "DESC" in existing_session_ts_sql
    if rebuild_session_ts:
        indexes_to_drop.append("ix_mai_messages_session_id_timestamp")

    statements_to_create = []
    for index_name, table_name, statement in _RUNTIME_PERFORMANCE_INDEXES:
        if table_name not in existing_tables:
            logger.warning(f"跳过运行期性能索引 {index_name}：目标表 {table_name} 不存在")
            continue
        if index_name not in existing_indexes or (
            index_name == "ix_mai_messages_session_id_timestamp" and rebuild_session_ts
        ):
            statements_to_create.append((index_name, table_name, statement))

    return tuple(indexes_to_drop), tuple(statements_to_create)


def ensure_runtime_performance_indexes() -> bool:
    """补齐不影响 schema 版本的运行期性能索引。

    Returns:
        bool: 全部待变更索引均已检查/建立时返回 ``True``；仅当遇到 SQLite 锁占用时
        记录告警并返回 ``False`` 以便后续初始化重试，其余 ``OperationalError`` 直接抛出。
    """

    index_start_time = perf_counter()
    completed_changes = 0
    total_changes = 0
    try:
        indexes_to_drop, statements_to_create = _collect_pending_index_changes()
        total_changes = len(indexes_to_drop) + len(statements_to_create)
        if total_changes == 0:
            logger.debug(
                f"数据库运行期性能索引无需变更，耗时={int((perf_counter() - index_start_time) * 1000)}ms"
            )
            return True

        with engine.begin() as connection:
            connection.exec_driver_sql(f"PRAGMA busy_timeout={_INDEX_BUSY_TIMEOUT_MS}")
            try:
                # 仅在确实需要变更索引时显式开启写事务，保证 DROP + CREATE 原子回滚。
                connection.exec_driver_sql("BEGIN IMMEDIATE")
                for index_name in indexes_to_drop:
                    connection.exec_driver_sql(f'DROP INDEX IF EXISTS "{index_name}"')
                    completed_changes += 1
                for index_name, _table_name, statement in statements_to_create:
                    statement_start_time = perf_counter()
                    try:
                        connection.exec_driver_sql(statement)
                    except OperationalError as exc:
                        if _is_missing_table_error(exc):
                            logger.warning(f"跳过运行期性能索引 {index_name}，目标表不存在: {exc}")
                            continue
                        raise
                    completed_changes += 1
                    logger.debug(
                        "数据库运行期性能索引已检查："
                        f"{index_name}，耗时={int((perf_counter() - statement_start_time) * 1000)}ms"
                    )
            finally:
                connection.exec_driver_sql(f"PRAGMA busy_timeout={_DEFAULT_BUSY_TIMEOUT_MS}")
    except OperationalError as exc:
        if _is_sqlite_lock_error(exc):
            logger.warning(
                "数据库运行期性能索引检查未完成，当前数据库被占用；"
                f"已完成 {completed_changes}/{total_changes} 项变更，"
                "将在下次数据库初始化时再次检查。"
                f" 错误={exc}"
            )
            return False
        raise
    logger.debug(f"数据库运行期性能索引检查完成，耗时={int((perf_counter() - index_start_time) * 1000)}ms")
    return True


def initialize_database() -> None:
    """初始化数据库连接、结构与启动期迁移。

    当前初始化流程遵循以下顺序：
        1. 确保数据库目录存在；
        2. 将 journal_mode 设为 WAL（写在数据库文件上，只执行一次）；
        3. 加载 SQLModel 模型定义；
        4. 执行已注册的启动期迁移；
        5. 兜底执行 ``create_all`` 确保当前模型定义已建表。
    """
    global _db_initialized, _runtime_indexes_ensured
    if _db_initialized and _runtime_indexes_ensured:
        return

    with _db_initialize_lock:
        if not _db_initialized:
            _DB_DIR.mkdir(parents=True, exist_ok=True)
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            import src.common.database.database_model  # noqa: F401

            migration_state = _migration_bootstrapper.prepare_database()
            logger.debug(
                "数据库迁移准备完成，"
                f" 当前版本={migration_state.resolved_version.version}，目标版本={migration_state.target_version}"
            )
            create_all_start_time = perf_counter()
            SQLModel.metadata.create_all(engine)
            logger.debug(f"数据库模型建表检查完成，耗时={int((perf_counter() - create_all_start_time) * 1000)}ms")
            _runtime_indexes_ensured = ensure_runtime_performance_indexes()
            finalize_start_time = perf_counter()
            _migration_bootstrapper.finalize_database(migration_state)
            logger.debug(f"数据库 schema 版本收尾完成，耗时={int((perf_counter() - finalize_start_time) * 1000)}ms")
            _db_initialized = True
        elif not _runtime_indexes_ensured:
            _runtime_indexes_ensured = ensure_runtime_performance_indexes()


@contextmanager
def get_db_session(auto_commit: bool = True) -> Generator[Session, None, None]:
    """
    获取数据库会话的上下文管理器 (推荐使用,自动提交)。

    Examples:
    ----
    .. code-block:: python
        # 方式1: 自动提交 (推荐 - 默认行为)
        with get_db_session() as session:
            user = User(name="张三", age=25)
            session.add(user)
            # 退出时自动 commit,无需手动调用

        # 方式2: 手动控制事务 (高级用法)
        with get_db_session(auto_commit=False) as session:
            user1 = User(name="张三", age=25)
            user2 = User(name="李四", age=30)
            session.add_all([user1, user2])
            session.commit()  # 手动提交

    Args:
        auto_commit (bool): 是否在退出上下文时自动提交（默认: True）。

    Yields:
        Session: SQLAlchemy 数据库会话

    注意:
        - 会话会在退出上下文时自动关闭
        - 如果发生异常，会自动回滚事务
        - auto_commit=True 时,成功执行完会自动提交
        - auto_commit=False 时,需要手动调用 session.commit()
    """
    initialize_database()
    session = SessionLocal()
    try:
        yield session
        if auto_commit:
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
