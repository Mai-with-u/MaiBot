"""插件 LLM 能力的任务与模型参数路由回归测试。"""

from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.config.model_configs import ModelTaskConfig, TaskConfig
from src.plugin_runtime.capabilities.core import RuntimeCoreCapabilityMixin
from src.services import embedding_service, llm_service, service_task_resolver


def test_task_resolver_lists_only_model_tasks_in_name_order(monkeypatch: pytest.MonkeyPatch) -> None:
    tasks = ModelTaskConfig()
    monkeypatch.setattr(
        service_task_resolver.config_manager, "get_model_config", lambda: SimpleNamespace(model_task_config=tasks)
    )
    models = service_task_resolver.get_available_models()
    assert list(models) == sorted(
        name for name, field in ModelTaskConfig.model_fields.items() if field.annotation is TaskConfig
    )
    assert models["planner"] is tasks.planner
    assert service_task_resolver.resolve_task_name() == next(iter(models))
    assert service_task_resolver.resolve_task_name("emoji") == "planner"
    with pytest.raises(ValueError, match="web_search"):
        service_task_resolver.resolve_task_name("web_search")


def test_task_resolver_propagates_config_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_read() -> None:
        raise RuntimeError("模型配置尚未初始化")

    monkeypatch.setattr(service_task_resolver.config_manager, "get_model_config", fail_read)
    with pytest.raises(RuntimeError, match="模型配置尚未初始化"):
        service_task_resolver.resolve_task_name("planner")


@pytest.fixture
def read_config(monkeypatch: pytest.MonkeyPatch) -> Mock:
    read = Mock(return_value=SimpleNamespace(model_task_config=ModelTaskConfig()))
    monkeypatch.setattr(service_task_resolver.config_manager, "get_model_config", read)
    return read


@pytest.fixture
def captured_requests(monkeypatch: pytest.MonkeyPatch, read_config: Mock) -> List[SimpleNamespace]:
    """保留服务客户端的真实任务解析，只替换模型调用。"""
    requests: List[SimpleNamespace] = []

    class FakeOrchestrator:
        def __init__(self, task_name: str, **kwargs: Any) -> None:
            self.task_name = task_name

        async def generate_response_with_context_async(self, **kwargs: Any) -> LLMResponseResult:
            requests.append(
                SimpleNamespace(task_name=self.task_name, model_name=kwargs["model_name"], tool_options=kwargs["tools"])
            )
            return LLMResponseResult.from_portable_output(response="ok")

    monkeypatch.setattr(llm_service, "LLMOrchestrator", FakeOrchestrator)
    return requests


@pytest.mark.asyncio
async def test_default_generation_uses_explicit_utils_task(captured_requests: List[SimpleNamespace]) -> None:
    """默认文本生成不应受任务枚举顺序影响而落入 embedding。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate("demo.plugin", "llm.generate", {"prompt": "hi"})

    assert result["success"] is True
    assert captured_requests[0].task_name == "utils"
    assert captured_requests[0].model_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field_name", ["model", "model_name"])
async def test_explicit_model_reaches_service_layer(field_name: str, captured_requests: List[SimpleNamespace]) -> None:
    """新旧模型字段都应支持直选具体模型。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate",
        {"prompt": "hi", field_name: "deepseek-v4-flash"},
    )

    assert result["success"] is True
    assert captured_requests[0].task_name == "utils"
    assert captured_requests[0].model_name == "deepseek-v4-flash"


@pytest.mark.asyncio
async def test_legacy_model_task_alias_remains_compatible(captured_requests: List[SimpleNamespace]) -> None:
    """旧 SDK 未发送 task_name 时，model 命中任务名仍按任务路由。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate",
        {"prompt": "hi", "model": "replyer"},
    )

    assert result["success"] is True
    assert captured_requests[0].task_name == "replyer"
    assert captured_requests[0].model_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field_name", ["task_name", "model"])
@pytest.mark.parametrize("with_tools", [False, True])
async def test_retired_emoji_task_routes_to_planner(
    field_name: str, with_tools: bool, captured_requests: List[SimpleNamespace]
) -> None:
    """新旧 SDK 的 emoji 任务在普通生成和工具生成中统一使用 planner。"""
    manager = RuntimeCoreCapabilityMixin()
    args = {"prompt": "hi", field_name: "emoji"}
    capability = "llm.generate_with_tools" if with_tools else "llm.generate"
    result = await manager._cap_llm_generate("demo.plugin", capability, args)

    assert result["success"] is True
    assert captured_requests[0].task_name == "planner"
    assert captured_requests[0].model_name is None


@pytest.mark.asyncio
async def test_explicit_task_disambiguates_colliding_model_name(captured_requests: List[SimpleNamespace]) -> None:
    """新版协议中即使模型与任务同名，model 也应表示具体模型。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate",
        {"prompt": "hi", "task_name": "utils", "model": "replyer"},
    )

    assert result["success"] is True
    assert captured_requests[0].task_name == "utils"
    assert captured_requests[0].model_name == "replyer"


@pytest.mark.asyncio
async def test_explicit_task_uses_task_selection_strategy(
    captured_requests: List[SimpleNamespace], read_config: Mock
) -> None:
    """只传 task_name 时应使用对应任务的模型选择策略。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate",
        {"prompt": "hi", "task_name": "planner"},
    )

    assert result["success"] is True
    read_config.assert_called_once_with()
    assert captured_requests[0].task_name == "planner"
    assert captured_requests[0].model_name is None


@pytest.mark.asyncio
async def test_conflicting_model_fields_are_rejected(captured_requests: List[SimpleNamespace]) -> None:
    """两个模型字段不一致时应暴露调用错误。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate",
        {"prompt": "hi", "model": "deepseek-v4-flash", "model_name": "glm-5.2"},
    )

    assert result["success"] is False
    assert "不能指定不同的模型" in result["error"]
    assert captured_requests == []


@pytest.mark.asyncio
async def test_unknown_explicit_task_is_rejected(captured_requests: List[SimpleNamespace]) -> None:
    """显式任务名拼写错误时不应静默回退。"""
    manager = RuntimeCoreCapabilityMixin()

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate",
        {"prompt": "hi", "task_name": "unknown"},
    )

    assert result["success"] is False
    assert "未找到名为 `unknown` 的模型配置" in result["error"]
    assert captured_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tools_key", ["tools", "tool_options"])
async def test_generate_with_tools_uses_same_route(tools_key: str, captured_requests: List[SimpleNamespace]) -> None:
    """带工具生成应复用相同的任务和模型语义。"""
    manager = RuntimeCoreCapabilityMixin()
    tool = {"type": "function", "function": {"name": "ping"}}

    result = await manager._cap_llm_generate(
        "demo.plugin",
        "llm.generate_with_tools",
        {"prompt": "hi", "task_name": "planner", "model_name": "glm-5.2", tools_key: [tool]},
    )

    assert result["success"] is True
    assert captured_requests[0].task_name == "planner"
    assert captured_requests[0].model_name == "glm-5.2"
    assert captured_requests[0].tool_options == [tool]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"model_name": "replyer"}, {"task_name": "utils", "model": "replyer"}])
async def test_explicit_routes_resolve_once(
    args: Dict[str, Any], captured_requests: List[SimpleNamespace], read_config: Mock
) -> None:
    manager = RuntimeCoreCapabilityMixin()
    result = await manager._cap_llm_generate(
        "demo.plugin", "llm.generate_with_tools", {"prompt": "hi", "tools": [], **args}
    )
    assert result["success"] is True
    assert captured_requests[0].model_name == "replyer"
    assert captured_requests[0].tool_options == []
    read_config.assert_called_once_with()


@pytest.mark.asyncio
async def test_embedding_and_voice_resolve_once(monkeypatch: pytest.MonkeyPatch, read_config: Mock) -> None:
    manager = RuntimeCoreCapabilityMixin()

    async def embed(_input: str, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(embedding=[1.0], model_name="demo", model_identifier="demo", api_provider="demo")

    async def voice(_audio: str, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(text="你好")

    client = Mock(return_value=SimpleNamespace(get_embedding=embed, generate_response_for_voice=voice))
    monkeypatch.setattr(embedding_service, "LLMOrchestrator", client)
    monkeypatch.setattr(llm_service, "LLMOrchestrator", client)
    result = await manager._cap_llm_embed("demo.plugin", "llm.embed", {"text": "hi"})
    assert result["embedding"] == [1.0]
    assert client.call_args.kwargs["task_name"] == "embedding"
    read_config.assert_called_once_with()

    read_config.reset_mock()
    result = await manager._cap_llm_transcribe_audio("demo.plugin", "llm.transcribe_audio", {"audio_base64": "YWJj"})
    assert result["text"] == "你好"
    assert client.call_args.kwargs["task_name"] == "voice"
    read_config.assert_called_once_with()
