"""聊天流列表按已有索引定位最新消息，浅历史与长历史使用同一条查询。"""

from datetime import datetime, timedelta
from threading import RLock
from types import SimpleNamespace
from typing import Any, List, cast

from sqlalchemy import create_engine, event
from sqlmodel import SQLModel, Session
import sqlite3

from src.chat.message_receive.chat_manager import ChatManager
from src.common.database.database_model import Messages
from src.services.sharing_group_service import GLOBAL_SHARING_RULE as SERVICE_GLOBAL_SHARING_RULE
from src.webui.services.chat_display_resolver import (
    GLOBAL_SHARING_RULE as RESOLVER_GLOBAL_SHARING_RULE,
    batch_latest_message_display_names,
    batch_latest_message_identities,
    batch_latest_message_times,
    latest_message_display_name,
)


def test_latest_message_queries_use_index_and_resolve_ties() -> None:
    engine = create_engine("sqlite://")
    messages = SQLModel.metadata.tables["mai_messages"]
    messages.create(engine)
    latest = datetime(2026, 1, 1, 0, 0, 0, 123456)
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE INDEX latest ON mai_messages(session_id, timestamp)")
        connection.execute(
            messages.insert(),
            [
                dict(
                    message_id=str(i),
                    timestamp=latest - timedelta(seconds=5000 - i),
                    session_id="群",
                    platform="test",
                    user_id="user",
                    user_nickname="旧名称",
                    raw_content=b"",
                )
                for i in range(5000)
            ],
        )
    with Session(engine) as session:
        for sid, name, group_id in (("群", "一", "g"), ("群", "二", "g"), ("私聊", "甲", None), ("私聊", "", None)):
            session.add(
                Messages(
                    message_id=f"{sid}-{name}",
                    timestamp=latest,
                    session_id=sid,
                    platform="test",
                    user_id="user" if name else "",
                    user_nickname=name,
                    group_id=group_id,
                    group_name=name if group_id else None,
                    raw_content=b"",
                )
            )
        session.commit()
        sql: List[str] = []
        event.listen(engine, "before_cursor_execute", lambda conn, cursor, stmt, *args: sql.append(stmt))
        for query in (batch_latest_message_times, batch_latest_message_identities, batch_latest_message_display_names):
            assert query(["", None], session) == {}
        assert not sql
        ids = ["群", "私聊", "群", "缺失", "", None]
        # 使用 SQLite 指令计数验证不会遍历 5000 条历史，避免按机器速度设耗时阈值。
        ticks: List[int] = []
        db = session.connection().connection.driver_connection
        assert isinstance(db, sqlite3.Connection)
        db.set_progress_handler(lambda: ticks.append(1), 1000)
        try:
            assert batch_latest_message_times(ids, session) == {"群": latest, "私聊": latest}
            identities = batch_latest_message_identities(ids, session)
            assert set(identities) == {"群", "私聊"}
            assert identities["群"]["group_name"] == "二"
            assert batch_latest_message_display_names(ids, session) == {"群": "二", "私聊": "甲的私聊"}
            assert latest_message_display_name("群", session) == "二"
        finally:
            db.set_progress_handler(None, 0)
        assert len(sql) == 4
        assert not ticks
    engine.dispose()


def test_chat_manager_and_resolver_share_private_name_priority_and_global_rule() -> None:
    assert RESOLVER_GLOBAL_SHARING_RULE is SERVICE_GLOBAL_SHARING_RULE

    manager = object.__new__(ChatManager)
    manager._state_lock = RLock()
    manager.sessions = cast(
        Any,
        {
            "p-card": SimpleNamespace(
                is_group_session=False,
                user_cardname="群名片",
                user_nickname="昵称",
                context=None,
            ),
            "p-nick": SimpleNamespace(
                is_group_session=False,
                user_cardname=None,
                user_nickname="昵称",
                context=None,
            ),
            "p-msg": SimpleNamespace(
                is_group_session=False,
                user_cardname="",
                user_nickname="",
                context=SimpleNamespace(
                    message=SimpleNamespace(
                        message_info=SimpleNamespace(
                            user_info=SimpleNamespace(user_cardname="消息名片", user_nickname="消息昵称")
                        )
                    )
                ),
            ),
        },
    )

    assert manager.get_session_name("p-card") == "群名片的私聊"
    assert manager.get_session_name("p-nick") == "昵称的私聊"
    assert manager.get_session_name("p-msg") == "消息名片的私聊"
