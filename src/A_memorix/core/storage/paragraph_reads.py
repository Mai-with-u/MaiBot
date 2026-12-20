"""用同库事务内的变更计数复用段落读取结果。"""

from collections import OrderedDict
from threading import Lock
from typing import Callable, FrozenSet, Optional, Tuple

import sqlite3


# 空字符串表示仍需按原规则检查的候选。只为单一、无歧义的聊天标识缩小范围。
# 多会话、转义字段、重复键、全局来源和历史格式必须保留在候选集合里。
SCOPE_BUCKET = """
    CASE
        WHEN metadata IS NULL OR metadata IN ('', '{}') THEN
            CASE WHEN substr(source, 1, 13) = 'chat_summary:' THEN substr(source, 14)
                 WHEN substr(source, 1, 11) = 'web_import:' THEN '' END
        WHEN typeof(metadata) <> 'text' OR NOT json_valid(metadata) THEN ''
        WHEN instr(metadata, char(92)) OR instr(lower(metadata), 'global')
          OR instr(metadata, '"chat_ids"') OR instr(metadata, '"session_id"')
          OR instr(metadata, '"session_ids"') OR instr(metadata, '"stream_id"')
          OR instr(metadata, '"stream_ids"') THEN ''
        WHEN json_type(metadata, '$.chat_id') = 'text'
          AND json_extract(metadata, '$.chat_id') NOT GLOB '*[^a-zA-Z0-9_:-]*'
          AND length(metadata) - length(replace(metadata, '"chat_id"', '')) = 9
        THEN json_extract(metadata, '$.chat_id')
        ELSE ''
    END
"""


class ParagraphReads:
    """只缓存可见段落和统计值。关系、实体和事件的可见性仍按当前数据库读取。"""

    _MAX_SCOPES = 8
    _MAX_PARAGRAPH_IDS = 32768

    @staticmethod
    def ensure_scope_index(conn: sqlite3.Connection) -> None:
        """首次为旧库建索引时允许 SQLite 将排序段写到临时文件。仅在新连接初始化时调用。"""
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_paragraphs_scope_bucket'"
        ).fetchone():
            return
        temp_store = int(conn.execute("PRAGMA temp_store").fetchone()[0])
        conn.execute("PRAGMA temp_store=FILE")
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_paragraphs_scope_bucket ON paragraphs(({SCOPE_BUCKET}))")
        finally:
            conn.execute(f"PRAGMA temp_store={temp_store}")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._lock = Lock()
        self._scopes: OrderedDict[FrozenSet[str], FrozenSet[str]] = OrderedDict()
        self._scope_revision = -1
        self._stats: Optional[Tuple[int, Tuple[int, float]]] = None
        # 计数与写入同时提交、回滚，所有线程和其他 SQLite 连接都能看到相同的版本。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS paragraph_read_versions (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                scope INTEGER NOT NULL,
                stats INTEGER NOT NULL
            )
        """)
        if conn.execute("SELECT 1 FROM paragraph_read_versions WHERE id = 1").fetchone() is None:
            conn.execute("INSERT OR IGNORE INTO paragraph_read_versions VALUES (1, 0, 0)")
        for suffix, event, changes in (
            ("insert", "INSERT", "scope = scope + 1, stats = stats + 1"),
            ("delete", "DELETE", "scope = scope + 1, stats = stats + 1"),
            ("scope", "UPDATE OF hash, source, metadata, is_deleted", "scope = scope + 1"),
            ("stats", "UPDATE OF updated_at, is_deleted", "stats = stats + 1"),
        ):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS paragraph_read_{suffix}
                AFTER {event} ON paragraphs
                BEGIN
                    UPDATE paragraph_read_versions SET {changes} WHERE id = 1;
                END
            """)

    def visible_ids(
        self,
        conn: sqlite3.Connection,
        chats: FrozenSet[str],
        read: Callable[[], FrozenSet[str]],
    ) -> FrozenSet[str]:
        # 未提交的版本可能回滚，不能将其结果发布到其他连接。
        if conn.in_transaction or len(chats) > 128:
            return read()
        revision = conn.execute("SELECT scope FROM paragraph_read_versions WHERE id = 1").fetchone()[0]
        with self._lock:
            if revision == self._scope_revision and chats in self._scopes:
                self._scopes.move_to_end(chats)
                return self._scopes[chats]
        ids = read()
        # 所有会话共用哈希预算，大群可使用小群尚未占用的容量。
        if len(ids) <= self._MAX_PARAGRAPH_IDS:
            with self._lock:
                if revision > self._scope_revision:
                    self._scopes.clear()
                    self._scope_revision = revision
                if revision == self._scope_revision:
                    self._scopes[chats] = ids
                    self._scopes.move_to_end(chats)
                    while (
                        len(self._scopes) > self._MAX_SCOPES
                        or sum(map(len, self._scopes.values())) > self._MAX_PARAGRAPH_IDS
                    ):
                        self._scopes.popitem(last=False)
        return ids

    def stats(
        self,
        conn: sqlite3.Connection,
        read: Callable[[], Tuple[int, float]],
    ) -> Tuple[int, float]:
        if conn.in_transaction:
            return read()
        revision = conn.execute("SELECT stats FROM paragraph_read_versions WHERE id = 1").fetchone()[0]
        with self._lock:
            if self._stats is not None and self._stats[0] == revision:
                return self._stats[1]
        result = read()
        with self._lock:
            self._stats = revision, result
        return result
