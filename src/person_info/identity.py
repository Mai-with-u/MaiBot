"""已确认的人物身份别名；与在线迁移事务一同提交，运行时读取最新版本。"""

from contextlib import closing
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

import hashlib
import json
import sqlite3
import threading
import time

from src.common.paths import get_instance_root

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage


# 查找表挂在实例属性上，不能放进字典键，否则迁移 JSON 哈希会变化。
class AliasMap(dict):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.person_id_reverse: Dict[str, Tuple[str, str]] = {}
        self.private_route_index: Dict[Tuple[str, str, str, str], str] = {}


_alias_cache_lock = threading.Lock()
_alias_cache_value: Optional[AliasMap] = None
_alias_cache_db_path: Optional[Path] = None
_alias_cache_path: Optional[Path] = None
_alias_cache_loaded_at: float = 0.0
_alias_cache_signature: Optional[Tuple[Optional[int], Optional[int], Optional[int]]] = None
_ALIAS_CACHE_REFRESH_SECONDS = 2.0


def invalidate_alias_cache() -> None:
    """丢弃进程内别名缓存，下次解析重新读取。"""
    global _alias_cache_value, _alias_cache_db_path, _alias_cache_path, _alias_cache_loaded_at, _alias_cache_signature
    with _alias_cache_lock:
        _alias_cache_value = None
        _alias_cache_db_path = None
        _alias_cache_path = None
        _alias_cache_loaded_at = 0.0
        _alias_cache_signature = None


def alias_cache_loaded() -> bool:
    """别名表已在内存中时，解析不会打开 SQLite。"""
    with _alias_cache_lock:
        return _alias_cache_value is not None


def person_id_for(platform: str, user_id: str) -> str:
    """生成兼容历史数据的关联键。人物 ID 不提供身份认证或匿名化保证。"""
    normalized_platform = platform.split("-")[1] if "-" in platform else platform
    return hashlib.md5(f"{normalized_platform}_{user_id}".encode("utf-8"), usedforsecurity=False).hexdigest()


def _file_mtime_ns(target: Path) -> Optional[int]:
    try:
        return target.stat().st_mtime_ns
    except OSError:
        return None


def _alias_source_signature(path: Path, database: Path) -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """同时追踪主库、WAL 日志和回退 JSON 的修改时间，防止 WAL 未 checkpoint 或纯文件模式下漏刷新。"""
    wal_path = database.with_name(database.name + "-wal")
    return (_file_mtime_ns(database), _file_mtime_ns(wal_path), _file_mtime_ns(path))


def read_aliases_snapshot(path: Path, conn: Optional[sqlite3.Connection]) -> AliasMap:
    """读取当前主库事务中的别名，首次迁移前沿用实例的 JSON 别名。"""
    if conn is not None and conn.execute(
        "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='person_identity_state'"
    ).fetchone():
        row = conn.execute("SELECT payload FROM main.person_identity_state WHERE id=1").fetchone()
        if row is not None:
            return _decode_aliases(row[0])
    raw = path.read_text(encoding="utf-8") if path.exists() else '{"version":1,"aliases":{},"private_routes":[]}'
    return _decode_aliases(raw)


def _read_aliases(path: Path, database: Path) -> AliasMap:
    if database.exists():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            return read_aliases_snapshot(path, conn)
    return read_aliases_snapshot(path, None)


def load_aliases(path: Path) -> AliasMap:
    global _alias_cache_value, _alias_cache_db_path, _alias_cache_path, _alias_cache_loaded_at, _alias_cache_signature
    resolved_path = path.resolve()
    database = (resolved_path.parent / "MaiBot.db").resolve()
    now = time.monotonic()
    with _alias_cache_lock:
        cached = _alias_cache_value
        if cached is not None and _alias_cache_db_path == database and _alias_cache_path == resolved_path:
            if now - _alias_cache_loaded_at < _ALIAS_CACHE_REFRESH_SECONDS:
                return cached
            if _alias_source_signature(resolved_path, database) == _alias_cache_signature:
                _alias_cache_loaded_at = now
                return cached
        loaded = _read_aliases(resolved_path, database)
        _alias_cache_value = loaded
        _alias_cache_db_path = database
        _alias_cache_path = resolved_path
        _alias_cache_loaded_at = now
        _alias_cache_signature = _alias_source_signature(resolved_path, database)
        return loaded


@lru_cache(maxsize=16)
def _decode_aliases(raw: str) -> AliasMap:
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("aliases"), dict):
        raise ValueError("人物身份别名文件必须为平台到用户映射的对象")
    person_id_reverse: Dict[str, Tuple[str, str]] = {}
    for platform, mappings in value["aliases"].items():
        if not isinstance(platform, str) or not isinstance(mappings, dict):
            raise ValueError("人物身份别名文件结构错误")
        for source, target in mappings.items():
            if not isinstance(source, str) or not isinstance(target, str) or not source or not target:
                raise ValueError("人物身份别名必须包含非空字符串 ID")
            canonical = resolve_alias(mappings, source)
            mapped = person_id_for(platform, source)
            if mapped not in person_id_reverse:
                person_id_reverse[mapped] = (platform, canonical)
    routes = value.get("private_routes")
    if not isinstance(routes, list):
        raise ValueError("人物私聊路由必须为数组")
    seen = set()
    private_route_index: Dict[Tuple[str, str, str, str], str] = {}
    for route in routes:
        if not isinstance(route, dict) or any(not isinstance(route.get(key), str) or not route[key]
                                              for key in ("platform", "user_id", "transport_user_id")):
            raise ValueError("人物私聊路由缺少平台或用户 ID")
        if any(route.get(key) is not None and not isinstance(route[key], str) for key in ("account_id", "scope")):
            raise ValueError("人物私聊路由的账号及作用域必须为字符串或空值")
        key = (route["platform"], route["user_id"], route.get("account_id") or "", route.get("scope") or "")
        if key in seen:
            raise ValueError("人物私聊路由重复")
        seen.add(key)
        private_route_index[key] = route["transport_user_id"]
    transports = value.get("user_transports", {})
    if not isinstance(transports, dict):
        raise ValueError("人物默认发送目标必须为平台映射")
    for platform, users in transports.items():
        if not isinstance(platform, str) or not isinstance(users, dict) or any(
            not isinstance(user, str) or not user or not isinstance(physical, str) or not physical
            for user, physical in users.items()
        ):
            raise ValueError("人物默认发送目标格式错误")
    state = AliasMap(value)
    state.person_id_reverse = person_id_reverse
    state.private_route_index = private_route_index
    return state


def resolve_alias(mappings: Dict[str, str], user_id: str) -> str:
    visited = set()
    while user_id in mappings:
        if user_id in visited:
            raise ValueError("人物身份别名存在循环")
        visited.add(user_id)
        user_id = mappings[user_id]
    return user_id


def resolve_user_id(platform: str, user_id: str) -> str:
    mappings = load_aliases(get_instance_root() / "data" / "person_identity_aliases.json")["aliases"]
    return resolve_alias(mappings.get(platform, {}), user_id)


def resolve_person_id(person_id: str) -> str:
    state = load_aliases(get_instance_root() / "data" / "person_identity_aliases.json")
    located = state.person_id_reverse.get(person_id)
    if located is None:
        return person_id
    platform, user_id = located
    return person_id_for(platform, user_id)


def resolve_private_transport_user(platform: str, user_id: str, account_id: Optional[str], scope: Optional[str]) -> str:
    state = load_aliases(get_instance_root() / "data" / "person_identity_aliases.json")
    key = (platform, user_id, account_id or "", scope or "")
    if key in state.private_route_index:
        return state.private_route_index[key]
    return state.get("user_transports", {}).get(platform, {}).get(user_id, user_id)


def normalize_message_identity(message: "SessionMessage") -> None:
    """在会话注册前归一发送者和结构化引用，保留实际平台接收者。由线程池调用。"""
    from src.common.data_models.message_component_data_model import AtComponent, ForwardNodeComponent, ReplyComponent

    user = message.message_info.user_info
    original = user.user_id
    user.user_id = resolve_user_id(message.platform, original)
    if user.user_id != original:
        config = message.message_info.additional_config
        config["identity_original_user_id"] = original
        config["identity_canonical_user_id"] = user.user_id

    def rewrite(components: List[Any]) -> None:
        for component in components:
            if isinstance(component, AtComponent):
                component.target_user_id = resolve_user_id(message.platform, component.target_user_id)
            elif isinstance(component, ReplyComponent) and component.target_message_sender_id:
                component.target_message_sender_id = resolve_user_id(message.platform, component.target_message_sender_id)
            elif isinstance(component, ForwardNodeComponent):
                for node in component.forward_components:
                    if node.user_id:
                        node.user_id = resolve_user_id(message.platform, node.user_id)
                    rewrite(node.content)
    rewrite(message.raw_message.components)
