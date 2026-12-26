"""回复正文整行剥离模型自编的表情包标签文本（#2186）。"""

from typing import Tuple

import pytest

from src.maisaka.builtin_tool.reply import _strip_model_emoji_label_lines


@pytest.mark.parametrize(
    "reply_text,expected",
    [
        ("[表情包: 傲娇,捂耳]", ("", 1)),
        ("[表情包]", ("", 1)),
        ("[表情包:]", ("", 1)),
        ("  [表情包: 开心]  ", ("", 1)),
        ("好呀\n[表情包: 开心]\n哈哈", ("好呀\n哈哈", 1)),
        ("[表情包]\n[表情包: 开心]", ("", 2)),
        ("好呀[表情包: 开心]", ("好呀[表情包: 开心]", 0)),
        ("[表情包: 开心]好呀", ("[表情包: 开心]好呀", 0)),
        ("[表情包3: 带编号的描述]", ("[表情包3: 带编号的描述]", 0)),
        ("[图片: 猫]", ("[图片: 猫]", 0)),
        ("今天天气不错", ("今天天气不错", 0)),
        ("(≧▽≦)", ("(≧▽≦)", 0)),
    ],
)
def test_strip_model_emoji_label_lines(reply_text: str, expected: Tuple[str, int]) -> None:
    """整行恰是表情包标签的文本行被剥离，部分包含标签的行原样保留。"""

    assert _strip_model_emoji_label_lines(reply_text) == expected


def test_strip_model_emoji_label_lines_keeps_partial_lines_untouched() -> None:
    """混合文本只剥整行标签，其余行（含部分标签）内容与顺序不变。"""

    reply_text = "好呀\n[表情包: 开心]\n明天见\n[表情包]"
    stripped_text, stripped_line_count = _strip_model_emoji_label_lines(reply_text)

    assert stripped_text == "好呀\n明天见"
    assert stripped_line_count == 2
    # 未命中时原文原样返回（含换行与空白细节）
    assert _strip_model_emoji_label_lines("好呀\n明天见") == ("好呀\n明天见", 0)


def test_strip_model_emoji_label_lines_handles_blank_lines() -> None:
    """空白行不是标签，保留在原位，不参与剥离计数。"""

    reply_text = "\n[表情包: 开心]\n\n好呀"
    stripped_text, stripped_line_count = _strip_model_emoji_label_lines(reply_text)

    assert stripped_text == "\n\n好呀"
    assert stripped_line_count == 1
