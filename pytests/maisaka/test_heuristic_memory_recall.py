from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.maisaka.memory import heuristic_injector as recall


@pytest.fixture
def injector(monkeypatch):
    config = recall.global_config.a_memorix
    monkeypatch.setattr(config.plugin, "enabled", True)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_enabled", True)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_window_size", 1)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_min_interval_seconds", 30)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_min_new_messages", 2)
    session = SimpleNamespace(session_id="chat", is_group_session=False)
    monkeypatch.setattr(recall.chat_manager, "get_session_by_session_id", lambda _: session)
    monkeypatch.setattr(recall, "time", lambda: 100)
    instance = recall.HeuristicMemoryInjector()
    monkeypatch.setattr(instance, "_build_chat_impression", AsyncMock(return_value="印象"))
    monkeypatch.setattr(instance, "_search_related_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(instance, "_collect_active_person_ids", lambda messages: set())
    return instance


@pytest.mark.asyncio
async def test_disabled_memory_skips_history_and_evicts_cached_reference(monkeypatch, injector):
    monkeypatch.setattr(recall.global_config.a_memorix.plugin, "enabled", False)
    count = Mock()
    monkeypatch.setattr(recall, "count_messages", count)
    injector._states["chat"] = recall.HeuristicMemoryRecallState(cached_reference="旧资料", cache_expires_at=150)

    assert await injector.build_injection_message(session_id="chat") == ""
    assert "chat" not in injector._states
    count.assert_not_called()
    injector._build_chat_impression.assert_not_awaited()


@pytest.mark.asyncio
async def test_recall_cooldown_skips_count_then_enforces_message_threshold(monkeypatch, injector):
    count = Mock(side_effect=[11, 12])
    history = Mock(return_value=[SimpleNamespace()])
    monkeypatch.setattr(recall, "count_messages", count)
    monkeypatch.setattr(recall, "find_messages", history)
    state = recall.HeuristicMemoryRecallState(last_message_count=10, last_recall_at=71)
    injector._states["chat"] = state
    await injector.build_injection_message(session_id="chat")
    count.assert_not_called()

    state.last_recall_at = 70
    await injector.build_injection_message(session_id="chat")
    count.assert_called_once_with(session_id="chat")
    history.assert_not_called()
    await injector.build_injection_message(session_id="chat")
    injector._build_chat_impression.assert_awaited_once()
    assert state.last_message_count == 12


@pytest.mark.asyncio
async def test_disabling_memory_during_history_read_prevents_model_request(monkeypatch, injector):
    def read_history(**kwargs):
        monkeypatch.setattr(recall.global_config.a_memorix.plugin, "enabled", False)
        return [SimpleNamespace()]

    monkeypatch.setattr(recall, "count_messages", lambda **kwargs: 10)
    monkeypatch.setattr(recall, "find_messages", read_history)
    assert await injector.build_injection_message(session_id="chat") == ""
    injector._build_chat_impression.assert_not_awaited()


@pytest.mark.asyncio
async def test_memory_injectors_offload_sync_db_and_prompt_load_to_worker_threads(monkeypatch):
    import threading
    from src.maisaka.memory import person_profile as profile_module

    main_tid = threading.get_ident()
    observed_threads: list[tuple[str, int]] = []

    monkeypatch.setattr(profile_module.global_config.a_memorix.plugin, "enabled", True)
    monkeypatch.setattr(profile_module.global_config.a_memorix.integration, "enable_person_profile_injection", True)

    def fake_collect_candidates(*_args, **_kwargs):
        observed_threads.append(("collect_candidates", threading.get_ident()))
        return []

    monkeypatch.setattr(profile_module, "collect_person_profile_candidates", fake_collect_candidates)
    messages = await profile_module.build_person_profile_injection_messages(
        anchor_message=SimpleNamespace(processed_plain_text="你好"),
    )
    assert messages == []

    config = recall.global_config.a_memorix
    monkeypatch.setattr(config.plugin, "enabled", True)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_enabled", True)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_window_size", 1)
    monkeypatch.setattr(config.integration, "heuristic_memory_recall_min_new_messages", 1)
    session = SimpleNamespace(
        session_id="private-chat",
        is_group_session=False,
        platform="qq",
        group_id="",
        user_id="u1",
    )
    monkeypatch.setattr(recall.chat_manager, "get_session_by_session_id", lambda _: session)
    monkeypatch.setattr(recall.chat_manager, "get_session_name", lambda _: "私聊用户")
    monkeypatch.setattr(recall, "count_messages", lambda **_kw: 5)
    monkeypatch.setattr(
        recall,
        "find_messages",
        lambda **_kw: [
            SimpleNamespace(
                processed_plain_text="你好",
                message_info=SimpleNamespace(
                    user_info=SimpleNamespace(user_cardname="", user_nickname="Alice", user_id="u1")
                ),
            )
        ],
    )
    monkeypatch.setattr(
        recall,
        "load_prompt",
        lambda *_args, **_kwargs: (observed_threads.append(("load_prompt", threading.get_ident())) or "prompt"),
    )

    instance = recall.HeuristicMemoryInjector()
    monkeypatch.setattr(
        instance,
        "_collect_active_person_ids",
        lambda _msgs: (observed_threads.append(("collect_active", threading.get_ident())) or set()),
    )
    monkeypatch.setattr(
        instance,
        "_impression_client",
        SimpleNamespace(generate_response=AsyncMock(return_value=SimpleNamespace(response=""))),
    )

    assert await instance.build_injection_message(session_id="private-chat") == ""
    assert [name for name, _tid in observed_threads] == ["collect_candidates", "collect_active", "load_prompt"]
    assert all(tid != main_tid for _name, tid in observed_threads)
