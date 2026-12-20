from collections import Counter, OrderedDict
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Dict, Iterator, List, Optional, Set, Tuple

import asyncio
import threading

from sqlalchemy import or_
from sqlmodel import col, select

from src.common.async_work import run_sync_work
from src.common.data_models.chat_session_data_model import MaiChatSession
from src.common.database.database import get_db_session
from src.common.database.database_model import ChatSession
from src.common.logger import get_logger
from src.common.utils.utils_session import SessionUtils
from src.platform_io.route_key_factory import RouteKeyFactory

if TYPE_CHECKING:
    from .message import SessionMessage

logger = get_logger("chat_manager")

MAX_LAST_MESSAGES = 512
_PERSISTED_SESSION_FIELDS = frozenset(
    {
        "account_id",
        "created_timestamp",
        "group_id",
        "group_name",
        "last_active_timestamp",
        "platform",
        "scope",
        "user_cardname",
        "user_id",
        "user_nickname",
    }
)


class SessionContext:
    """会话上下文"""

    def __init__(self, message: "SessionMessage"):
        self.message = message


class BotChatSession(MaiChatSession):
    def __init__(
        self,
        session_id: str,
        platform: str,
        user_id: Optional[str] = None,
        user_nickname: Optional[str] = None,
        user_cardname: Optional[str] = None,
        group_id: Optional[str] = None,
        group_name: Optional[str] = None,
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
        created_timestamp: Optional[datetime] = None,
        last_active_timestamp: Optional[datetime] = None,
    ):
        self.context: Optional[SessionContext] = None

        super().__init__(
            session_id=session_id,
            platform=platform,
            user_id=user_id,
            user_nickname=user_nickname,
            user_cardname=user_cardname,
            group_id=group_id,
            group_name=group_name,
            account_id=account_id,
            scope=scope,
            created_timestamp=created_timestamp,
            last_active_timestamp=last_active_timestamp,
        )

    def update_active_time(self):
        """更新最后活跃时间"""
        self.last_active_timestamp = datetime.now()

    def set_context(self, message: "SessionMessage"):
        """设置会话上下文"""
        self.context = SessionContext(message=message)

    def __setattr__(self, name: str, value: object) -> None:
        """已注册会话的落盘字段变化记入脏集合，构造和加载阶段不标脏。"""

        object.__setattr__(self, name, value)
        if name not in _PERSISTED_SESSION_FIELDS:
            return
        session_id = self.__dict__.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        with chat_manager._state_lock:
            if chat_manager.sessions.get(session_id) is self:
                chat_manager._mark_dirty_locked(session_id)


class ChatManager:
    """聊天管理器，负责管理所有聊天会话"""

    def __init__(self) -> None:
        self.sessions: Dict[str, BotChatSession] = {}  # session_id -> BotChatSession
        self._state_lock = threading.RLock()
        self._session_creation_lock = threading.RLock()
        self._db_save_lock = threading.Lock()
        # 主循环会读取和淘汰最近消息，只与内存操作互斥，不能等落盘锁。
        self._last_message_lock = threading.Lock()
        self.last_messages: OrderedDict[str, "SessionMessage"] = OrderedDict()  # session_id -> SessionMessage
        self._dirty_session_ids: Set[str] = set()
        self._revision_seq: int = 0
        self._persisted_revisions: Dict[str, int] = {}

    def _next_revision_locked(self, session_id: str) -> int:
        self._revision_seq += 1
        return self._revision_seq

    def _mark_dirty_locked(self, session_id: str) -> int:
        self._dirty_session_ids.add(session_id)
        return self._next_revision_locked(session_id)

    @contextmanager
    def deleting_session(self, session_id: str) -> Iterator[None]:
        """工作线程先锁会话创建，再按保存顺序等待已开始的写入。内层删除事务提交后才注销会话。"""
        with self._session_creation_lock, self._db_save_lock:
            yield
            # 删除也占用一个版本。已经取出的快照和旧查询结果不能复活会话；
            # 后续入站重新登记同一 ID 时会取得更大的版本。
            with self._state_lock:
                self._persisted_revisions[session_id] = self._next_revision_locked(session_id)
                self._dirty_session_ids.discard(session_id)
                self.sessions.pop(session_id, None)
            self.evict_last_message(session_id)

    async def initialize(self) -> None:
        """初始化聊天管理器"""
        await self.load_all_sessions_from_db()
        with self._state_lock:
            session_count = len(self.sessions)
        logger.debug(f"已加载 {session_count} 个会话记录到内存中")

    async def get_or_create_session(
        self,
        platform: str,
        user_id: str,
        group_id: Optional[str] = None,
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> BotChatSession:
        """聊天和 WebUI 上传共用正式创建链路，数据库访问放在线程池。"""
        def create() -> BotChatSession:
            with self._session_creation_lock:
                return self._get_or_create_session(platform, user_id, group_id, account_id, scope)
        return await run_sync_work(create)

    async def open_session(
        self,
        *,
        platform: str,
        user_id: str = "",
        group_id: Optional[str] = None,
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> Tuple[BotChatSession, bool]:
        """按目标打开真实会话；未指定归属时只接受唯一确定的账号与作用域。"""
        from src.core.local_operator import LOCAL_PLATFORM_BOT_IDS

        platform = platform.strip().lower()
        account_id = self._normalize_route_value(account_id)
        scope = self._normalize_route_value(scope)
        local_platform = platform in {"internal", "webui", *LOCAL_PLATFORM_BOT_IDS}

        def open_target() -> Tuple[BotChatSession, bool]:
            with self._session_creation_lock:
                existing = self.resolve_sessions_by_target(
                    platform=platform, target_id=group_id or user_id,
                    chat_type="group" if group_id else "private",
                )
                # 外部平台的旧无账号流不能代表入站路由；保留原记录，但不再继续向它投递。
                candidates = [
                    session for session in existing
                    if (local_platform or session.account_id)
                    and (account_id is None or session.account_id == account_id)
                    and (scope is None or session.scope == scope)
                ]
                if len(candidates) > 1:
                    raise ValueError("目标存在多个聊天流，请明确指定 account_id 和 scope")
                if candidates:
                    candidates[0].update_active_time()
                    return candidates[0], False

                resolved_account, resolved_scope = account_id, scope
                if not local_platform:
                    resolved_account, resolved_scope = self._resolve_new_session_route(platform, account_id, scope)
                session = self._get_or_create_session(platform, user_id, group_id, resolved_account, resolved_scope)
                return session, session.session_id not in {item.session_id for item in existing}

        return await run_sync_work(open_target)

    @staticmethod
    def _resolve_new_session_route(
        platform: str, account_id: Optional[str], scope: Optional[str],
    ) -> Tuple[str, Optional[str]]:
        """新目标使用已确认的 Bot 身份，并继承该账号唯一的适配器作用域。"""
        from src.platform_io import DriverKind, get_platform_io_manager
        from src.services.bot_account_service import get_bot_accounts

        drivers = get_platform_io_manager().driver_registry.list(platform=platform)
        plugin_routes = [driver.descriptor.route_key for driver in drivers if driver.descriptor.kind == DriverKind.PLUGIN]
        plugin_accounts = {route.account_id for route in plugin_routes}
        # legacy 发送驱动是平台级后备，不代表同账号还存在一条无 scope 的入站路由。
        routes = plugin_routes + [
            driver.descriptor.route_key for driver in drivers
            if driver.descriptor.kind != DriverKind.PLUGIN
            and driver.descriptor.route_key.account_id not in plugin_accounts
        ]
        if account_id is None:
            accounts = get_bot_accounts(platform)
            if scope is not None:
                scoped_accounts = {route.account_id for route in routes if route.scope == scope}
                if scoped_accounts:
                    accounts = accounts.intersection(scoped_accounts)
            if not accounts:
                raise ValueError(f"平台 {platform} 缺少可确认的 Bot 账号，请指定 account_id")
            if len(accounts) > 1:
                raise ValueError(f"平台 {platform} 存在多个 Bot 账号，请指定 account_id")
            account_id = next(iter(accounts))
        if scope is None:
            scopes = {route.scope for route in routes if route.account_id == account_id}
            if len(scopes) > 1:
                raise ValueError(f"平台 {platform} 的账号 {account_id} 存在多个作用域，请指定 scope")
            if scopes:
                scope = next(iter(scopes))
        return account_id, scope

    def _get_or_create_session(
        self,
        platform: str,
        user_id: str,
        group_id: Optional[str] = None,
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
        *,
        message: Optional["SessionMessage"] = None,
    ) -> BotChatSession:
        """获取会话，如果不存在则创建一个新会话；一个封装方法。

        Args:
            platform: 平台
            user_id: 用户ID
            group_id: 群ID（如果是群聊）
            account_id: 平台账号 ID
            scope: 路由作用域
            message: 与本次会话登记使用同一条路由的入站消息
        Returns:
            return (BotChatSession) 会话对象
        Raises:
            Exception: 获取或创建会话时发生错误
        """
        session_id = SessionUtils.calculate_session_id(
            platform,
            user_id=user_id,
            group_id=group_id,
            account_id=account_id,
            scope=scope,
        )
        if message is not None:
            message.session_id = session_id
        last_message = message if message is not None else self._get_last_message(session_id)
        with self._state_lock:
            session = self.sessions.get(session_id)
        if session is not None:
            route_metadata_changed = self._apply_route_metadata(session, account_id=account_id, scope=scope)
            session.update_active_time()
            identity_changed = False
            if last_message is not None:
                identity_changed = self._update_session_identity(session, last_message)
            if route_metadata_changed or identity_changed:
                self._save_session(session)
        else:
            # 同一事务内完成查询、首次创建或身份更新。提交失败时不能让重投命中未落库的会话。
            with self._db_save_lock:
                try:
                    with get_db_session() as db_session:
                        row = db_session.exec(select(ChatSession).filter_by(session_id=session_id)).first()
                        if row is None:
                            session = BotChatSession(
                                session_id=session_id,
                                platform=platform,
                                user_id=user_id,
                                group_id=group_id,
                                account_id=account_id,
                                scope=scope,
                            )
                        else:
                            session = BotChatSession.from_db_instance(row)
                            self._apply_route_metadata(session, account_id=account_id, scope=scope)
                        if last_message is not None:
                            self._update_session_identity(session, last_message)
                        if message is not None:
                            session.update_active_time()
                        if row is None:
                            db_session.add(session.to_db_instance())
                        else:
                            self._copy_session_columns(row, session.to_db_instance())
                except Exception:
                    logger.exception(f"登记聊天流失败: session_id={session_id}")
                    raise
                with self._state_lock:
                    if existing := self.sessions.get(session_id):
                        if session_id in self._dirty_session_ids:
                            self._apply_route_metadata(existing, account_id=account_id, scope=scope)
                            if last_message is not None:
                                self._update_session_identity(existing, last_message)
                            if session.last_active_timestamp is not None and (
                                existing.last_active_timestamp is None
                                or session.last_active_timestamp > existing.last_active_timestamp
                            ):
                                existing.last_active_timestamp = session.last_active_timestamp
                        else:
                            self._sync_session_state(existing, session)
                            self._dirty_session_ids.discard(session_id)
                        session = existing
                    else:
                        self.sessions[session_id] = session
                    self._persisted_revisions[session_id] = self._next_revision_locked(session_id)

        if message is not None:
            self._remember_last_message(session_id, message)
        elif last_message is not None:
            session.set_context(last_message)
        return session

    @staticmethod
    def resolve_inbound_session_id(message: "SessionMessage") -> str:
        """按入站消息规范路由计算对应的聊天流 ID。"""
        route_key = RouteKeyFactory.from_session_message(message)
        group_info = message.message_info.group_info
        return SessionUtils.calculate_session_id(
            message.platform,
            user_id=message.message_info.user_info.user_id,
            group_id=group_info.group_id if group_info else None,
            account_id=route_key.account_id,
            scope=route_key.scope,
        )

    def resolve_unique_outbound_route(
        self,
        *,
        platform: str,
        target_id: str,
        is_group: bool,
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str], bool]:
        """从已注册会话中按目标反查唯一的 ``(account_id, scope)`` 归属。

        Returns:
            Tuple[Optional[str], Optional[str], bool]: ``(resolved_account_id, resolved_scope, ambiguous)``。
            当存在多个归属且入参未指定 ``account_id`` 时，``ambiguous`` 为 ``True``。
        """
        normalized_account_id = self._normalize_route_value(account_id)
        normalized_scope = self._normalize_route_value(scope)
        if normalized_account_id is not None and normalized_scope is not None:
            return normalized_account_id, normalized_scope, False

        normalized_platform = str(platform or "").strip().lower()
        normalized_target_id = str(target_id or "").strip()
        if not normalized_platform or not normalized_target_id:
            return normalized_account_id, normalized_scope, False

        with self._state_lock:
            sessions_snapshot = tuple(self.sessions.values())
        matching_routes: Set[Tuple[str, Optional[str]]] = set()
        for candidate in sessions_snapshot:
            if candidate.is_group_session != is_group:
                continue
            if str(candidate.platform or "").strip().lower() != normalized_platform:
                continue
            candidate_target_id = str(
                (candidate.group_id if is_group else candidate.user_id) or ""
            ).strip()
            if candidate_target_id != normalized_target_id:
                continue
            candidate_account_id = self._normalize_route_value(candidate.account_id)
            if candidate_account_id is None:
                continue
            candidate_scope = self._normalize_route_value(candidate.scope)
            if normalized_account_id is not None and candidate_account_id != normalized_account_id:
                continue
            if normalized_scope is not None and candidate_scope != normalized_scope:
                continue
            matching_routes.add((candidate_account_id, candidate_scope))

        if len(matching_routes) == 1:
            matched_account_id, matched_scope = next(iter(matching_routes))
            return (
                normalized_account_id or matched_account_id,
                normalized_scope if normalized_scope is not None else matched_scope,
                False,
            )
        if len(matching_routes) > 1 and normalized_account_id is None:
            return None, normalized_scope, True
        return normalized_account_id, normalized_scope, False

    async def register_and_get_session(self, message: "SessionMessage") -> BotChatSession:
        """在线程中完成会话登记和身份变更落盘，退出前等待写入结束。"""
        return await run_sync_work(self.register_message, message)

    def register_message(self, message: "SessionMessage") -> BotChatSession:
        """在同一次会话登记中更新最新消息和聊天流身份。"""
        platform = message.platform
        if not platform:
            raise ValueError("消息缺少平台信息")
        user_id = message.message_info.user_info.user_id
        group_id = message.message_info.group_info.group_id if message.message_info.group_info else None
        route_key = RouteKeyFactory.from_session_message(message)
        with self._session_creation_lock:
            return self._get_or_create_session(
                platform, user_id, group_id, route_key.account_id, route_key.scope, message=message,
            )

    @staticmethod
    def _normalize_identity_text(value: Optional[str]) -> Optional[str]:
        normalized_value = str(value or "").strip()
        return normalized_value or None

    def _update_session_identity(self, session: BotChatSession, message: "SessionMessage") -> bool:
        """用真实入站消息补齐聊天流展示身份，群聊不保存最近发言人的用户信息。"""
        changed = False
        group_info = message.message_info.group_info
        user_info = message.message_info.user_info
        if group_info is not None:
            # 群名为空表示适配器未知（显式语义），不覆盖聊天流已记录的名称
            group_name = self._normalize_identity_text(group_info.group_name)
            if group_name and session.group_name != group_name:
                session.group_name = group_name
                changed = True
            if session.user_id is not None:
                session.user_id = None
                changed = True
            if session.user_nickname is not None:
                session.user_nickname = None
                changed = True
            if session.user_cardname is not None:
                session.user_cardname = None
                changed = True
            return changed

        user_nickname = self._normalize_identity_text(user_info.user_nickname)
        user_cardname = self._normalize_identity_text(user_info.user_cardname)
        if user_nickname and session.user_nickname != user_nickname:
            session.user_nickname = user_nickname
            changed = True
        if user_cardname != session.user_cardname:
            session.user_cardname = user_cardname
            changed = True
        return changed

    async def load_all_sessions_from_db(self) -> None:
        """从数据库加载全部会话记录到内存中"""
        await run_sync_work(self._load_sessions_from_db)

    async def regularly_save_sessions(self, interval_seconds: int = 300):
        """定期将会话记录保存到数据库中

        Args:
            interval_seconds: 保存间隔时间，单位为秒，默认为300秒（5分钟）
        """
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await asyncio.to_thread(self.save_all_sessions)
            except Exception as e:
                logger.error(f"定期保存会话记录时发生错误: {e}")

    def save_all_sessions(self):
        """在单次事务中保存脏会话；按单调版本号阻止并发旧快照回退覆盖新状态。"""
        with self._state_lock:
            dirty_ids = list(self._dirty_session_ids)
            versioned_snapshots: List[Tuple[int, ChatSession]] = []
            for session_id in dirty_ids:
                session = self.sessions.get(session_id)
                if session is None:
                    self._dirty_session_ids.discard(session_id)
                    continue
                rev = self._next_revision_locked(session_id)
                self._dirty_session_ids.discard(session_id)
                versioned_snapshots.append((rev, session.to_db_instance()))
        if not versioned_snapshots:
            logger.debug("没有脏会话需要保存")
            return
        try:
            saved_count = self._save_versioned_snapshots(versioned_snapshots)
            logger.debug(f"共 {saved_count} 个脏会话已经保存到数据库中")
        except Exception as e:
            with self._state_lock:
                for rev, snapshot in versioned_snapshots:
                    if self._persisted_revisions.get(snapshot.session_id, 0) < rev:
                        self._dirty_session_ids.add(snapshot.session_id)
            logger.error(f"保存会话记录到数据库时发生错误: {e}")
            raise e

    def get_session_name(self, session_id: str) -> Optional[str]:
        """根据会话ID获取会话名称

        Args:
            session_id: 会话ID
        Returns:
            Optional[str]: 会话名称，如果无法获取则返回None
        """
        session = self.get_session_by_session_id(session_id)
        if not session:
            return None
        if session.is_group_session:
            if session.group_name:
                return session.group_name
            if session.context and session.context.message and session.context.message.message_info.group_info:
                return session.context.message.message_info.group_info.group_name
        elif private_name := (session.user_cardname or session.user_nickname):
            return f"{private_name}的私聊"
        elif session.context and session.context.message and session.context.message.message_info.user_info:
            user_info = session.context.message.message_info.user_info
            if private_name := (user_info.user_cardname or user_info.user_nickname):
                return f"{private_name}的私聊"
        return None

    def get_named_session_options(
        self,
        excluded_platforms: Optional[Set[str]] = None,
    ) -> Dict[str, str]:
        """返回可供交互选择的聊天名称与真实会话 ID 映射。

        同名聊天会附带平台和目标 ID；若平台目标仍相同，则继续附带会话 ID，
        确保每个展示名称只会指向一个真实聊天流。
        """

        normalized_excluded_platforms = {
            platform.strip()
            for platform in (excluded_platforms or set())
            if platform.strip()
        }
        with self._state_lock:
            sessions_snapshot = tuple(self.sessions.values())
        named_sessions: List[Tuple[str, BotChatSession]] = []
        for session in sessions_snapshot:
            if session.platform in normalized_excluded_platforms:
                continue
            session_name = self.get_session_name(session.session_id)
            if session_name:
                named_sessions.append((session_name, session))

        name_counts = Counter(session_name for session_name, _session in named_sessions)
        options: Dict[str, str] = {}
        for session_name, session in sorted(
            named_sessions,
            key=lambda item: (item[0], item[1].platform, item[1].session_id),
        ):
            label = session_name
            if name_counts[session_name] > 1:
                target_id = session.group_id if session.is_group_session else session.user_id
                label = f"{session_name} [{session.platform}:{target_id}]"
            if label in options:
                label = f"{label} [{session.session_id}]"
            options[label] = session.session_id

        return options

    def resolve_sessions_by_target(
        self,
        *,
        platform: str,
        target_id: str,
        chat_type: str,
    ) -> List[BotChatSession]:
        """按平台、目标 ID 与聊天类型解析已存在的真实聊天流。

        业务模块不应自行重新计算 session_id，因为真实会话 ID 可能包含
        account_id、scope 等路由元数据。该接口只返回已经注册或已入库的会话。
        """

        normalized_platform = str(platform or "").strip()
        normalized_target_id = str(target_id or "").strip()
        normalized_chat_type = str(chat_type or "").strip()
        if not normalized_platform or not normalized_target_id:
            return []

        if normalized_chat_type == "group":
            target_attr = "group_id"
        elif normalized_chat_type == "private":
            target_attr = "user_id"
        else:
            return []

        matched_sessions: Dict[str, BotChatSession] = {}
        try:
            with self._state_lock:
                read_revision = self._revision_seq
            with get_db_session() as db_session:
                statement = select(ChatSession).where(
                    ChatSession.platform == normalized_platform,
                    or_(
                        col(ChatSession.group_id) == normalized_target_id,
                        col(ChatSession.user_id) == normalized_target_id,
                    ),
                )
                rows = db_session.exec(statement).all()
            for db_instance in rows:
                if not self._db_row_matches_chat_type(
                    db_instance, chat_type=normalized_chat_type, target_id=normalized_target_id,
                ):
                    continue
                session = self._register_loaded_session(db_instance, read_revision)
                if session is not None and self._session_matches_target(
                    session, platform=normalized_platform, target_attr=target_attr, target_id=normalized_target_id,
                ):
                    matched_sessions[session.session_id] = session
        except Exception as e:
            logger.error(
                f"按目标解析聊天流失败: platform={normalized_platform} "
                f"target_id={normalized_target_id} chat_type={normalized_chat_type} error={e}"
            )
            raise

        return list(matched_sessions.values())

    def resolve_session_ids_by_target(
        self,
        *,
        platform: str,
        target_id: str,
        chat_type: str,
    ) -> set[str]:
        """按平台、目标 ID 与聊天类型解析已存在的真实聊天流 ID。"""

        return {
            session.session_id
            for session in self.resolve_sessions_by_target(
                platform=platform,
                target_id=target_id,
                chat_type=chat_type,
            )
        }

    def resolve_session_ids_by_rule(self, *, platform: str, target_id: str, chat_type: str) -> Set[str]:
        """按共享规则解析成员。仅配置规则中的 * 表示通配，消息路由仍按实际 ID 匹配。"""
        if not platform or not target_id or chat_type not in ("group", "private"):
            return set()
        if "*" not in (platform, target_id):
            return self.resolve_session_ids_by_target(platform=platform, target_id=target_id, chat_type=chat_type)

        is_group = chat_type == "group"
        target = col(ChatSession.group_id) if is_group else col(ChatSession.user_id)
        statement = select(ChatSession.session_id).where(target.is_not(None), target != "")
        if not is_group:
            # 旧群聊记录也可能带有发言者的 user_id，不能据此纳入私聊。
            statement = statement.where(or_(col(ChatSession.group_id).is_(None), col(ChatSession.group_id) == ""))
        if platform != "*":
            statement = statement.where(ChatSession.platform == platform)
        if target_id != "*":
            statement = statement.where(target == target_id)
        with get_db_session(auto_commit=False) as session:
            matched = set(session.exec(statement).all())
        with self._state_lock:
            sessions_snapshot = tuple(self.sessions.values())
        for chat in sessions_snapshot:
            if chat.is_group_session != is_group or platform not in ("*", chat.platform):
                continue
            if target_id in ("*", chat.group_id if is_group else chat.user_id):
                matched.add(chat.session_id)
        return matched

    @staticmethod
    def _db_row_matches_chat_type(db_instance: ChatSession, *, chat_type: str, target_id: str) -> bool:
        if chat_type == "group":
            return str(db_instance.group_id or "").strip() == target_id
        if chat_type == "private":
            if db_instance.group_id:
                return False
            return str(db_instance.user_id or "").strip() == target_id
        return False

    @staticmethod
    def _session_matches_target(
        session: BotChatSession,
        *,
        platform: str,
        target_attr: str,
        target_id: str,
    ) -> bool:
        if (target_attr == "group_id") != session.is_group_session:
            return False
        target_value = session.group_id if target_attr == "group_id" else session.user_id
        return (
            str(session.platform or "").strip() == platform
            and str(target_value or "").strip() == target_id
        )

    @staticmethod
    def _normalize_route_value(value: Optional[str]) -> Optional[str]:
        normalized_value = str(value or "").strip()
        return normalized_value or None

    @classmethod
    def _apply_route_metadata(
        cls,
        session: BotChatSession,
        *,
        account_id: Optional[str],
        scope: Optional[str],
    ) -> bool:
        changed = False
        normalized_account_id = cls._normalize_route_value(account_id)
        normalized_scope = cls._normalize_route_value(scope)

        if normalized_account_id and not cls._normalize_route_value(session.account_id):
            session.account_id = normalized_account_id
            changed = True
        if normalized_scope and not cls._normalize_route_value(session.scope):
            session.scope = normalized_scope
            changed = True
        return changed

    def get_session_by_session_id(self, session_id: str) -> Optional[BotChatSession]:
        """根据会话ID获取对应的会话

        Args:
            session_id: 会话ID
        Returns:
            Optional[BotChatSession]: 会话对象，如果不存在则返回None
        """
        with self._state_lock:
            return self.sessions.get(session_id)

    def get_existing_session_by_session_id(self, session_id: str) -> Optional[BotChatSession]:
        """根据会话 ID 获取已存在的真实会话，内存未命中时从数据库加载。"""

        normalized_session_id = str(session_id or "").strip()
        if not normalized_session_id:
            return None

        if session := self.get_session_by_session_id(normalized_session_id):
            return session

        try:
            with self._state_lock:
                read_revision = self._revision_seq
            with get_db_session() as db_session:
                statement = select(ChatSession).filter_by(session_id=normalized_session_id).limit(1)
                db_instance = db_session.exec(statement).first()
            if db_instance is None:
                return None
            return self._register_loaded_session(db_instance, read_revision)
        except Exception as exc:
            exc.add_note(f"从数据库获取已有会话失败: session_id={normalized_session_id}")
            raise

    def _register_loaded_session(self, row: ChatSession, read_revision: int) -> Optional[BotChatSession]:
        """查询先归还数据库连接，再登记结果，避免连接池与会话锁互相等待。"""
        with self._state_lock:
            if existing := self.sessions.get(row.session_id):
                return existing
            if self._persisted_revisions.get(row.session_id, 0) > read_revision:
                return None
            session = BotChatSession.from_db_instance(row)
            self.sessions[session.session_id] = session
            if last_message := self._get_last_message(session.session_id):
                session.set_context(last_message)
            self._dirty_session_ids.discard(session.session_id)
            return session

    def _load_sessions_from_db(self) -> None:
        """整批解析成功后再发布，保留并行启动期间已注册或更新的会话。"""
        with self._state_lock:
            read_revision = self._revision_seq
        with get_db_session(auto_commit=False) as session:
            rows = session.exec(select(ChatSession)).all()
        loaded: Dict[str, BotChatSession] = {}
        for row in rows:
            try:
                loaded[row.session_id] = BotChatSession.from_db_instance(row)
            except Exception as exc:
                exc.add_note(f"启动时加载会话失败: session_id={row.session_id}")
                raise

        with self._session_creation_lock, self._db_save_lock, self._state_lock:
            # 读取快照后被删除的会话不能重新登记。
            for session_id in self.sessions:
                loaded.pop(session_id, None)
            for session_id, revision in self._persisted_revisions.items():
                if revision > read_revision:
                    loaded.pop(session_id, None)
            with self._last_message_lock:
                for session_id, message in self.last_messages.items():
                    if chat := loaded.get(session_id):
                        chat.set_context(message)
            self.sessions.update(loaded)

    def _remember_last_message(self, session_id: str, message: "SessionMessage") -> None:
        evicted_session_ids: List[str] = []
        with self._last_message_lock:
            self.last_messages[session_id] = message
            self.last_messages.move_to_end(session_id)
            while len(self.last_messages) > MAX_LAST_MESSAGES:
                evicted_id, _ = self.last_messages.popitem(last=False)
                evicted_session_ids.append(evicted_id)
        with self._state_lock:
            if session := self.sessions.get(session_id):
                session.set_context(message)
            for evicted_id in evicted_session_ids:
                if evicted_session := self.sessions.get(evicted_id):
                    evicted_session.context = None

    def _get_last_message(self, session_id: str) -> Optional["SessionMessage"]:
        with self._last_message_lock:
            message = self.last_messages.get(session_id)
            if message is not None:
                self.last_messages.move_to_end(session_id)
            return message

    def evict_last_message(self, session_id: str) -> None:
        """删除一个会话的最近消息缓存。"""

        with self._last_message_lock:
            self.last_messages.pop(session_id, None)
        with self._state_lock:
            if session := self.sessions.get(session_id):
                session.context = None

    def _save_session(self, session: BotChatSession):
        """将会话记录保存到数据库"""
        with self._state_lock:
            if self.sessions.get(session.session_id) is not session:
                raise ValueError(f"不能保存已注销的会话实例: {session.session_id}")
            rev = self._next_revision_locked(session.session_id)
            self._dirty_session_ids.discard(session.session_id)
            snapshot = session.to_db_instance()
        try:
            self._save_versioned_snapshots([(rev, snapshot)])
        except Exception:
            with self._state_lock:
                if self._persisted_revisions.get(session.session_id, 0) < rev:
                    self._dirty_session_ids.add(session.session_id)
            raise

    def _save_versioned_snapshots(self, versioned_snapshots: List[Tuple[int, ChatSession]]) -> int:
        """串行执行快照落盘，跳过已被更新版本超越的陈旧快照。"""
        with self._db_save_lock:
            with self._state_lock:
                fresh_items = [
                    (rev, snapshot)
                    for rev, snapshot in versioned_snapshots
                    if rev >= self._persisted_revisions.get(snapshot.session_id, 0)
                ]
            if not fresh_items:
                return 0
            self._save_session_snapshots([snapshot for _rev, snapshot in fresh_items])
            with self._state_lock:
                for rev, snapshot in fresh_items:
                    if rev >= self._persisted_revisions.get(snapshot.session_id, 0):
                        self._persisted_revisions[snapshot.session_id] = rev
            return len(fresh_items)

    def _save_session_snapshots(self, snapshots: List[ChatSession]) -> None:
        """用分块批量 IN 查询与单次数据库事务写入多份会话快照。"""
        if not snapshots:
            return
        target_ids = [snapshot.session_id for snapshot in snapshots]
        with get_db_session() as db_session:
            existing_by_id: Dict[str, ChatSession] = {}
            for offset in range(0, len(target_ids), 500):
                chunk_ids = target_ids[offset : offset + 500]
                chunk_set = set(chunk_ids)
                statement = select(ChatSession).where(col(ChatSession.session_id).in_(chunk_ids))
                for row in db_session.exec(statement).all():
                    if row.session_id in chunk_set:
                        existing_by_id[row.session_id] = row
            for snapshot in snapshots:
                if result := existing_by_id.get(snapshot.session_id):
                    self._copy_session_columns(result, snapshot)
                    db_session.add(result)
                else:
                    db_session.add(snapshot)

    @staticmethod
    def _sync_session_state(target: BotChatSession, source: BotChatSession) -> None:
        target.created_timestamp = source.created_timestamp
        target.last_active_timestamp = source.last_active_timestamp
        target.user_id = source.user_id
        target.user_nickname = source.user_nickname
        target.user_cardname = source.user_cardname
        target.group_id = source.group_id
        target.group_name = source.group_name
        target.account_id = source.account_id
        target.scope = source.scope
        target.is_group_session = source.is_group_session

    @staticmethod
    def _copy_session_columns(result: ChatSession, snapshot: ChatSession) -> None:
        result.created_timestamp = snapshot.created_timestamp
        result.last_active_timestamp = snapshot.last_active_timestamp
        result.user_id = snapshot.user_id
        result.user_nickname = snapshot.user_nickname
        result.user_cardname = snapshot.user_cardname
        result.group_id = snapshot.group_id
        result.group_name = snapshot.group_name
        result.account_id = snapshot.account_id
        result.scope = snapshot.scope


chat_manager = ChatManager()
