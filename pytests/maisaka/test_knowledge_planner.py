from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.common.i18n import use_locale
from src.common.prompt_i18n import load_prompt
from src.maisaka.builtin_tool import query_memory
from src.maisaka.chat_loop_service import MaisakaChatLoopService
from src.services.memory_service import MemoryHit, MemorySearchResult


@pytest.mark.asyncio
async def test_private_knowledge_query_does_not_resolve_current_person(monkeypatch):
    resolve = AsyncMock(side_effect=AssertionError("人物解析不应执行"))
    monkeypatch.setattr(query_memory, "_resolve_person_id", resolve)
    search = AsyncMock(return_value=MemorySearchResult(
        purpose="knowledge", retrieval_status="candidates", evidence_assessment="unverified",
        hits=[MemoryHit(content="林舟是船长", evidence_id="K1", provenance=[{"name": "蓝舟", "version": "2"}])],
    ))
    monkeypatch.setattr(query_memory.memory_service, "search", search)
    runtime = SimpleNamespace(session_id="real", log_prefix="test", chat_stream=SimpleNamespace(
        platform="qq", user_id="current-user", group_id="",
    ))
    context = SimpleNamespace(runtime=runtime, build_success_result=lambda name, content, **kw: {"content": content, **kw})
    invocation = SimpleNamespace(tool_name="query_memory", arguments={
        "purpose": "knowledge", "query": "林舟的身份", "installation_ids": ["p"],
    })
    response = await query_memory.handle_tool(context, invocation)
    resolve.assert_not_awaited()
    assert search.call_count == 1
    assert search.call_args.kwargs["person_id"] == ""
    assert search.call_args.kwargs["purpose"] == "knowledge"
    assert search.call_args.kwargs["installation_ids"] == ["p"]
    assert search.call_args.kwargs["limit"] == 5
    assert "待核验" in response["content"] and "来源" in response["content"]
    assert response["metadata"] == {}
    reference = response["content"]
    assert "K1" in reference and "蓝舟" in reference and "2" in reference


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [
    {"mode": "episode"}, {"person_name": "林舟"}, {"time_start": "2026/01/01"},
    {"respect_filter": False}, {"installation_ids": "p"}, {"purpose": "bad"},
    {"limit": 0}, {"limit": 21}, {"limit": -1},
])
async def test_invalid_knowledge_parameters_fail_before_search(monkeypatch, extra):
    search = AsyncMock()
    monkeypatch.setattr(query_memory.memory_service, "search", search)
    context = SimpleNamespace(runtime=SimpleNamespace(chat_stream=SimpleNamespace()),
                              build_failure_result=lambda name, error: {"error": error})
    invocation = SimpleNamespace(tool_name="query_memory", arguments={"purpose": "knowledge", "query": "q", **extra})
    assert "error" in await query_memory.handle_tool(context, invocation)
    search.assert_not_awaited()


@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
@pytest.mark.parametrize("prompt_name", ["maisaka_chat", "maisaka_chat_focus", "maisaka_chat_passive"])
def test_all_planner_modes_receive_knowledge_rules(locale, prompt_name):
    service = MaisakaChatLoopService(is_group_chat=True)
    with use_locale(locale):
        context = service.build_prompt_template_context()
        prompt = load_prompt(prompt_name, **context)
        assert "purpose=knowledge" in prompt
        assert "purpose=memory" in prompt
        assert "installation_ids" in prompt


@pytest.mark.asyncio
async def test_catalog_is_refreshed_between_requests_and_has_no_cross_chat_cache(monkeypatch):
    service = MaisakaChatLoopService()
    catalog = AsyncMock(side_effect=[
        {"success": True, "items": [{"name": "v1"}]},
        {"success": True, "items": [{"name": "v2"}]},
        {"success": True, "items": []},
    ])
    monkeypatch.setattr("src.maisaka.chat_loop_service.memory_service.knowledge_catalog", catalog)
    first = await service._build_knowledge_catalog_message(["a", "a"])
    second = await service._build_knowledge_catalog_message(["a", "b"])
    assert "v1" in first and "v1" not in second and "v2" in second
    assert [call.args[0] for call in catalog.call_args_list] == ["a", "a", "b"]
