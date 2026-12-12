import pytest

from src.chat.utils.utils import process_llm_response
from src.config.config import global_config


@pytest.mark.parametrize("kaomoji_protection", [False, True])
def test_remove_bracket_content_preserves_math_parentheses_before_chinese(
    monkeypatch: pytest.MonkeyPatch,
    kaomoji_protection: bool,
) -> None:
    monkeypatch.setattr(global_config.response_post_process, "enable_response_post_process", True)
    monkeypatch.setattr(global_config.response_post_process, "remove_bracket_content", True)
    monkeypatch.setattr(global_config.response_splitter, "enable_kaomoji_protection", kaomoji_protection)

    assert process_llm_response("移项变成(a-1)(b-1)=1，令x=a-1", enable_splitter=False) == [
        "移项变成(a-1)(b-1)=1，令x=a-1"
    ]
    assert process_llm_response(
        "原式代进去变(x+1)²/x+(y+1)²/y，展开是x+2+1/x",
        enable_splitter=False,
    ) == ["原式代进去变(x+1)²/x+(y+1)²/y，展开是x+2+1/x"]
    assert process_llm_response("f(x)=2x+1，当x=1时f(1)=3", enable_splitter=False) == [
        "f(x)=2x+1，当x=1时f(1)=3"
    ]


@pytest.mark.parametrize("kaomoji_protection", [False, True])
def test_remove_bracket_content_strips_only_chinese_brackets_on_mixed_line(
    monkeypatch: pytest.MonkeyPatch,
    kaomoji_protection: bool,
) -> None:
    monkeypatch.setattr(global_config.response_post_process, "enable_response_post_process", True)
    monkeypatch.setattr(global_config.response_post_process, "remove_bracket_content", True)
    monkeypatch.setattr(global_config.response_splitter, "enable_kaomoji_protection", kaomoji_protection)

    assert process_llm_response("(a-1) = 0 (移项得)", enable_splitter=False) == ["(a-1) = 0 "]
    assert process_llm_response(
        "[1] f(x)=(x+1)(x-1)（平方差公式）",
        enable_splitter=False,
    ) == ["[1] f(x)=(x+1)(x-1)"]
    assert process_llm_response("你好呀（微笑）[思考](小声说)", enable_splitter=False) == ["你好呀"]
    assert process_llm_response("嗯嗯（小声说（大概））", enable_splitter=False) == ["嗯嗯"]
    assert process_llm_response("（沉默）", enable_splitter=False) == ["呃呃"]


def test_remove_bracket_content_preserves_kaomoji_with_protection_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(global_config.response_post_process, "enable_response_post_process", True)
    monkeypatch.setattr(global_config.response_post_process, "remove_bracket_content", True)
    monkeypatch.setattr(global_config.response_splitter, "enable_kaomoji_protection", True)

    assert process_llm_response("算出来是(x+1)啦 (≧▽≦)（开心）", enable_splitter=False) == [
        "算出来是(x+1)啦 (≧▽≦)"
    ]
