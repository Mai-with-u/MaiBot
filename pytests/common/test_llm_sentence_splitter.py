from types import SimpleNamespace

import json

import pytest

from src.chat.utils import llm_sentence_splitter
from src.chat.utils.llm_sentence_splitter import _SPLITTER_PROMPT, split_text_with_llm


def _install_fake_llm(monkeypatch: pytest.MonkeyPatch, payload: str) -> None:
    """注入固定的模型返回，测试不依赖真实模型。"""

    async def generate_response(prompt: str) -> SimpleNamespace:
        del prompt
        return SimpleNamespace(response=payload)

    def client(*args, **kwargs) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(generate_response=generate_response)

    monkeypatch.setattr(llm_sentence_splitter, "LLMServiceClient", client)


def test_splitter_prompt_defers_trailing_comma_handling_to_program() -> None:
    # 旧提示词「不要在(在)结尾留逗号」诱导模型提前删除逗号，破坏保真校验（#2184）。
    assert "在结尾留逗号" not in _SPLITTER_PROMPT
    assert "标点保留在前一段末尾" in _SPLITTER_PROMPT
    assert "段尾逗号由程序" in _SPLITTER_PROMPT


@pytest.mark.asyncio
async def test_split_text_with_llm_accepts_segments_keeping_trailing_commas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "今天去上课了，然后回来睡觉，中午吃了面，下午写代码，晚上打游戏。"
    payload = json.dumps(["今天去上课了，", "然后回来睡觉，", "中午吃了面，", "下午写代码，", "晚上打游戏。"])
    _install_fake_llm(monkeypatch, payload)

    # 模型按提示保留逗号切段时，保真校验通过，段尾逗号由程序分离进分隔符。
    assert await split_text_with_llm(text) == [
        ("今天去上课了", "，"),
        ("然后回来睡觉", "，"),
        ("中午吃了面", "，"),
        ("下午写代码", "，"),
        ("晚上打游戏。", ""),
    ]


@pytest.mark.asyncio
async def test_split_text_with_llm_rejects_comma_dropped_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "今天去上课了，然后回来睡觉，中午吃了面，下午写代码，晚上打游戏。"
    payload = json.dumps(["今天去上课了", "然后回来睡觉", "中午吃了面", "下午写代码", "晚上打游戏。"])
    _install_fake_llm(monkeypatch, payload)

    # 模型删掉逗号会直接触发保真校验失败，这正是提示词不能诱导删逗号的原因。
    with pytest.raises(ValueError, match="未完整保留原文"):
        await split_text_with_llm(text)
