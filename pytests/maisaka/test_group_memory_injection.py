from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio

import pytest

from src.maisaka.memory import heuristic_injector as recall
from src.services.memory_service import MemoryHit, MemorySearchResult


@pytest.mark.asyncio
@pytest.mark.parametrize("is_group", [True, False])
async def test_recent_memory_refresh_dispatch_and_cache(monkeypatch, is_group):
    session = SimpleNamespace(session_id="stream", group_id="group", user_id="user", is_group_session=is_group)
    texts = [f"第{i}条消息" for i in range(20)]
    messages = [
        SimpleNamespace(
            platform="qq",
            processed_plain_text=text,
            message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="")),
            raw_message=SimpleNamespace(components=[]),
        )
        for text in texts
    ]
    config = recall.global_config.a_memorix.integration
    for name, value in {
        "heuristic_memory_recall_enabled": True,
        "heuristic_memory_recall_window_size": 20,
        "heuristic_memory_recall_limit": 3,
        "heuristic_memory_recall_cache_ttl_seconds": 300,
        "heuristic_memory_cross_chat_enabled": False,
    }.items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(recall.chat_manager, "get_session_by_session_id", lambda sid: session)
    monkeypatch.setattr(recall, "count_messages", lambda **kwargs: len(messages))
    monkeypatch.setattr(recall, "find_messages", lambda **kwargs: messages)
    injector = recall.HeuristicMemoryInjector()
    hit = MemoryHit(content="周五晚上集合", metadata={"chat_id": "stream"})
    topic = AsyncMock(return_value=MemorySearchResult(hits=[hit]))
    impression = AsyncMock(return_value="正在商量集合")
    search = AsyncMock(return_value=[hit])
    monkeypatch.setattr(recall.memory_service, "retrieve_recent_chat_context", topic)
    monkeypatch.setattr(injector, "_build_chat_impression", impression)
    monkeypatch.setattr(injector, "_search_related_memory", search)

    first, second = await asyncio.gather(*(injector.build_injection_message(session_id="stream") for _ in range(2)))

    assert hit.content in first
    assert second == first
    if is_group:
        topic.assert_awaited_once_with(
            messages=texts,
            chat_id="stream",
            group_id="group",
            window_size=20,
            limit=12,
            cross_chat=False,
        )
        impression.assert_not_awaited()
        search.assert_not_awaited()
    else:
        topic.assert_not_awaited()
        impression.assert_awaited_once()
        search.assert_awaited_once()
