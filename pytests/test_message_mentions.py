from datetime import datetime
from pathlib import Path
from typing import Any, List, Tuple

from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine

import threading
import time

import pytest

from src.chat.message_receive import message as message_module
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    AtComponent,
    ForwardComponent,
    ForwardNodeComponent,
    MessageSequence,
)
from src.common.database.database_model import PersonInfo
from src.config.config import global_config
from src.maisaka.scenes.base import MentionContext, detect_text_mention
from src.services import bot_account_service


@pytest.mark.asyncio
async def test_mentions_share_one_query_with_forwarded_nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'mentions.db'}")
    SQLModel.metadata.create_all(
        engine, tables=[SQLModel.metadata.tables[name] for name in ("individuals", "person_info")]
    )
    with Session(engine) as session:
        session.add_all(
            [
                PersonInfo(
                    person_id="qq-a",
                    platform="qq",
                    user_id="a",
                    user_nickname="昵称甲",
                    group_cardname='[{"group_id":"g2","group_cardname":"别群"},{"group_id":"g1","group_cardname":"名片甲"}]',
                ),
                PersonInfo(person_id="qq-b", platform="qq", user_id="b", user_nickname="昵称乙"),
                PersonInfo(person_id="other-a", platform="other", user_id="a", user_nickname="其他平台"),
            ]
        )
        session.commit()

    queries: List[Tuple[int, Any]] = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_query(conn, cursor, statement, parameters, context, executemany) -> None:
        queries.append((threading.get_ident(), parameters))

    monkeypatch.setattr(message_module, "get_db_session", lambda auto_commit: Session(engine))
    monkeypatch.setattr(global_config.bot, "nickname", "机器人")
    monkeypatch.setattr(bot_account_service, "is_bot_self", lambda platform, user_id: user_id == "bot")
    message = SessionMessage(message_id="m1", platform="adapter-qq", timestamp=datetime.now())
    message.message_info = MessageInfo(user_info=UserInfo("sender", "发送者"), group_info=GroupInfo("g1", "群"))
    first = AtComponent("a")
    duplicate = AtComponent("a")
    bot = AtComponent("bot")
    message.raw_message = MessageSequence(
        [
            first,
            AtComponent("known", target_user_cardname="已知"),
            bot,
            AtComponent("unknown"),
            ForwardNodeComponent(
                [ForwardComponent("节点", "m2", [duplicate, AtComponent("b"), AtComponent("unknown")])]
            ),
        ]
    )
    await message.process()

    assert len(queries) == 1
    assert queries[0][0] != threading.get_ident()
    assert queries[0][1] == ("qq", "a", "unknown", "b")
    assert message.processed_plain_text is not None
    assert message.processed_plain_text.startswith("@名片甲 @已知 @机器人 @unknown")
    assert "【节点】: @名片甲 @昵称乙 @unknown" in message.processed_plain_text
    assert first.target_user_nickname == duplicate.target_user_nickname == "昵称甲"
    assert bot.uses_configured_bot_nickname
    message.message_info.group_info = None
    assert await message.process_at_component(AtComponent("a")) == "@昵称甲"
    engine.dispose()


@pytest.mark.asyncio
async def test_mentions_only_query_missing_people_and_propagate_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(auto_commit: bool) -> None:
        raise RuntimeError("person lookup failed")

    monkeypatch.setattr(message_module, "get_db_session", unavailable)
    monkeypatch.setattr(global_config.bot, "nickname", "机器人")
    monkeypatch.setattr(bot_account_service, "is_bot_self", lambda platform, user_id: user_id == "bot")
    message = SessionMessage(message_id="m1", platform="qq", timestamp=datetime.now())
    message.message_info = MessageInfo(user_info=UserInfo("sender", "发送者"))
    message.raw_message = MessageSequence([AtComponent("known", target_user_nickname="已知"), AtComponent("bot")])
    await message.process()
    assert message.processed_plain_text == "@已知 @机器人"

    message.raw_message = MessageSequence([AtComponent("missing")])
    with pytest.raises(RuntimeError, match="person lookup failed"):
        await message.process()


def test_detect_text_mention_formats_and_avoids_redos() -> None:
    assert detect_text_mention(
        MentionContext(
            text="[回复 张三(你)：今天去哪]，说：晚上好",
            platform="qq",
            current_accounts=[],
            keywords=[],
        ),
        False,
    )
    assert detect_text_mention(
        MentionContext(
            text="[回复 张三（你）：今天去哪]，说：晚上好",
            platform="qq",
            current_accounts=[],
            keywords=[],
        ),
        False,
    )
    assert detect_text_mention(
        MentionContext(
            text="[回复 张三(12345)：你好]，说：收到",
            platform="qq",
            current_accounts=["12345"],
            keywords=[],
        ),
        False,
    )
    assert detect_text_mention(
        MentionContext(
            text="[回复<张三:12345>：你好]，说：收到",
            platform="qq",
            current_accounts=["12345"],
            keywords=[],
        ),
        False,
    )
    assert not detect_text_mention(
        MentionContext(
            text="@小助手（12345） @<小助手:12345> [回复 小助手(12345)：小助手]，说：没事",
            platform="qq",
            current_accounts=["99999"],
            keywords=["小助手"],
        ),
        False,
    )
    assert detect_text_mention(
        MentionContext(
            text="@别人（12345） 请问小助手在吗",
            platform="qq",
            current_accounts=["99999"],
            keywords=["小助手"],
        ),
        False,
    )
    assert detect_text_mention(
        MentionContext(
            text="[回复 张三(12345)：[图片：一只猫]]，说：真可爱",
            platform="qq",
            current_accounts=["12345"],
            keywords=[],
        ),
        False,
    )
    assert not detect_text_mention(
        MentionContext(
            text="[回复 李四(99999)：[图片：麦麦的立绘]]，说：好看",
            platform="qq",
            current_accounts=["12345"],
            keywords=["麦麦"],
        ),
        False,
    )
    assert detect_text_mention(
        MentionContext(
            text="[回复 [Bot]麦麦(你)：今天去哪]，说：晚上好",
            platform="qq",
            current_accounts=[],
            keywords=[],
        ),
        False,
    )

    for payload in (
        "[回复 a(1)：" * 500,
        "[回复 a(2)：" * 350 + "x]，y]，说：",
        "[回复 invalid " * 500 + "]，说：",
        "[回复<" * 500 + "a:2>：x]，说：",
        "@<a:1" * 500,
        "@a" * 500,
    ):
        started = time.perf_counter()
        assert not detect_text_mention(
            MentionContext(
                text=payload,
                platform="qq",
                current_accounts=["1", "999"],
                keywords=["麦麦"],
            ),
            False,
        )
        assert time.perf_counter() - started < 0.2

    started = time.perf_counter()
    assert detect_text_mention(
        MentionContext(
            text="[回复 a(1)：" * 350 + "x]，y]，说：",
            platform="qq",
            current_accounts=["1", "999"],
            keywords=["麦麦"],
        ),
        False,
    )
    assert time.perf_counter() - started < 0.2
