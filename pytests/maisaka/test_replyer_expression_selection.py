from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from src.chat.replyer.maisaka_expression_selector import (
    MaisakaExpressionSelectionResult,
    MaisakaExpressionSelector,
    expression_vector_index,
)
from src.chat.replyer.maisaka_generator_base import BaseMaisakaReplyGenerator, maisaka_expression_selector
from src.common.utils.utils_config import ExpressionConfigUtils
from src.config.config import global_config, model_config
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


@pytest.mark.asyncio
async def test_reply_context_preserves_expression_selection(monkeypatch) -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    monkeypatch.setattr(generator, "_resolve_session_id", lambda stream_id: stream_id)
    selection = MaisakaExpressionSelectionResult(
        expression_habits="测试表达", selected_expression_ids=[1],
    )
    select_for_reply = AsyncMock(return_value=selection)
    monkeypatch.setattr(maisaka_expression_selector, "select_for_reply", select_for_reply)
    runner = AsyncMock(return_value='{"selected_ids":[1]}')

    result = await generator._build_reply_context(
        chat_history=[], reply_message=None, reply_reason="测试回复",
        stream_id="test-session", sub_agent_runner=runner,
    )

    select_for_reply.assert_awaited_once()
    assert select_for_reply.call_args.kwargs["sub_agent_runner"] is runner
    assert result.expression_habits == "测试表达"
    assert result.selected_expression_ids == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("fine", [False, True], ids=["fast", "fine"])
async def test_expression_mode_controls_vector_and_llm_calls(monkeypatch, fine: bool) -> None:
    selector = MaisakaExpressionSelector()
    candidates = [
        {"id": index, "situation": f"情景{index}", "style": f"表达{index}", "count": index + 2}
        for index in range(12)
    ]
    monkeypatch.setattr(global_config.expression, "use_vector_expression", fine)
    monkeypatch.setattr(ExpressionConfigUtils, "get_expression_config_for_chat", lambda _: (True, True))
    monkeypatch.setattr(selector, "_load_all_expression_candidates", lambda session_id: candidates)
    monkeypatch.setattr(model_config.model_task_config.embedding, "model_list", ["embedding"])
    update_activity = Mock()
    monkeypatch.setattr(selector, "_update_last_active_time", update_activity)
    vector_select = AsyncMock(return_value=candidates[:8])
    monkeypatch.setattr(expression_vector_index, "select_candidates", vector_select)

    async def invoke_hook(name: str, **kwargs: Any) -> HookDispatchResult:
        return HookDispatchResult(name, kwargs)

    runtime = SimpleNamespace(has_hook_handlers=lambda _name: True, invoke_hook=invoke_hook)
    monkeypatch.setattr(selector, "_get_runtime_manager", lambda: runtime)
    runner = AsyncMock(return_value='{"selected_ids":[1,2,3,4,5,6]}')

    result = await selector.select_for_reply(
        session_id="test-session", chat_history=[], reply_message=None,
        reply_reason="测试回复", sub_agent_runner=runner,
    )

    if fine:
        vector_select.assert_awaited_once()
        runner.assert_awaited_once()
        assert result.selected_expression_ids == [1, 2, 3, 4, 5]
    else:
        vector_select.assert_not_awaited()
        runner.assert_not_awaited()
        assert 5 <= len(result.selected_expression_ids) <= 10
        assert len(set(result.selected_expression_ids)) == len(result.selected_expression_ids)
    assert result.expression_habits
    assert update_activity.call_args.args[0] == result.selected_expression_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["config", "embedding", "vector", "runner", "malformed", "empty_pool", "empty_selection", "no_runner"]
)
async def test_fine_selection_never_injects_unselected_candidates(monkeypatch, stage: str) -> None:
    selector = MaisakaExpressionSelector()
    candidates = [{"id": i, "situation": "测试", "style": str(i), "count": 1} for i in range(50)]
    config = Mock(return_value=(True, True))
    vector = AsyncMock(return_value=candidates)
    runner = AsyncMock(return_value="{}" if stage == "malformed" else '{"selected_ids":[]}')
    update_activity = Mock()
    monkeypatch.setattr(global_config.expression, "use_vector_expression", True)
    monkeypatch.setattr(ExpressionConfigUtils, "get_expression_config_for_chat", config)
    monkeypatch.setattr(
        model_config.model_task_config.embedding, "model_list", [] if stage == "embedding" else ["embedding"]
    )
    monkeypatch.setattr(selector, "_load_all_expression_candidates", lambda _: candidates)
    monkeypatch.setattr(selector, "_get_runtime_manager", lambda: SimpleNamespace(has_hook_handlers=lambda _: False))
    monkeypatch.setattr(selector, "_update_last_active_time", update_activity)
    monkeypatch.setattr(expression_vector_index, "select_candidates", vector)
    operations = {"config": config, "vector": vector, "runner": runner}
    if stage in operations:
        operations[stage].side_effect = TimeoutError(stage)
    if stage == "empty_pool":
        vector.return_value = []

    selection = selector.select_for_reply(
        session_id="test-session",
        chat_history=[],
        reply_message=None,
        reply_reason="测试",
        sub_agent_runner=None if stage == "no_runner" else runner,
    )
    if stage in operations:
        with pytest.raises(TimeoutError, match=stage):
            await selection
    elif stage in {"embedding", "malformed"}:
        with pytest.raises(ValueError, match="embedding" if stage == "embedding" else "selected_ids"):
            await selection
    else:
        assert await selection == MaisakaExpressionSelectionResult()
    if stage not in {"runner", "empty_selection", "malformed"}:
        runner.assert_not_awaited()
    update_activity.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_num, clear_field", [(0, None), (3, None), (3, "selected_expressions"), (3, "selected_expression_ids")]
)
async def test_expression_hooks_respect_limit_and_only_clean_new_styles(
    monkeypatch, max_num: int, clear_field: str | None
) -> None:
    selector = MaisakaExpressionSelector()
    session = MagicMock()
    styles = ["使用说明", "说明", "对对对", *(f"表达{i}" for i in range(8))]
    session.__enter__.return_value.exec.return_value.all.return_value = [
        (i, "原情景", style, 0) for i, style in enumerate(styles, 1)
    ]
    monkeypatch.setattr("src.chat.replyer.maisaka_expression_selector.get_db_session", lambda **_: session)
    monkeypatch.setattr(selector, "_resolve_expression_group_scope", lambda _: (set(), True))
    monkeypatch.setattr(ExpressionConfigUtils, "get_expression_config_for_chat", lambda _: (True, True))
    monkeypatch.setattr(selector, "_sample_legacy_expression_candidates", lambda candidates: candidates)
    monkeypatch.setattr(selector, "_record_selected_activity", AsyncMock())
    monkeypatch.setattr(global_config.expression, "use_vector_expression", False)

    async def invoke_hook(name: str, **kwargs: Any) -> HookDispatchResult:
        if name == "expression.select.before_select":
            first, second, third, *_ = kwargs["candidates"]
            kwargs["max_num"] = max_num
            kwargs["candidates"] = [second, dict(first, situation="改情景"), dict(third, style="使用使用技巧")]
        elif clear_field:
            kwargs[clear_field] = []
        else:
            kwargs["selected_expressions"] = [
                *kwargs["selected_expressions"],
                {"situation": "补充", "style": "使用使用指南"},
                {"situation": "示例", "style": "使用对对对"},
            ]
        return HookDispatchResult(name, kwargs, modified=True)

    runtime = SimpleNamespace(has_hook_handlers=lambda _name: True, invoke_hook=invoke_hook)
    monkeypatch.setattr(selector, "_get_runtime_manager", lambda: runtime)
    result = await selector.select_for_reply(
        session_id="test-session", chat_history=[], reply_message=None, reply_reason="测试回复", sub_agent_runner=None
    )

    if max_num == 0 or clear_field:
        assert result == MaisakaExpressionSelectionResult()
    else:
        assert result.selected_expression_ids == [2, 1, 4]
        assert [item["count"] for item in result.selected_expressions] == [0, 0, 0, 1]
        assert [item["style"] for item in result.selected_expressions] == ["说明", "使用说明", "使用技巧", "使用指南"]


@pytest.mark.asyncio
async def test_fast_reply_context_does_not_require_selector_runner(monkeypatch) -> None:
    generator = object.__new__(BaseMaisakaReplyGenerator)
    monkeypatch.setattr(global_config.expression, "use_vector_expression", False)
    monkeypatch.setattr(generator, "_resolve_session_id", lambda stream_id: stream_id)
    select_for_reply = AsyncMock(return_value=MaisakaExpressionSelectionResult(
        expression_habits="快速表达", selected_expression_ids=[1],
    ))
    monkeypatch.setattr(maisaka_expression_selector, "select_for_reply", select_for_reply)

    result = await generator._build_reply_context(
        chat_history=[], reply_message=None, reply_reason="测试回复",
        stream_id="test-session", sub_agent_runner=None,
    )

    select_for_reply.assert_awaited_once()
    assert result.expression_habits == "快速表达"
