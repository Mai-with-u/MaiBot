"""分句规则回归测试：中文与字母数字之间的空格不应成为切分点。

模型输出“背 20 个单词”“用 H.265 编码”“不接 WAN”这类中英混排文本时，
旧规则会把“20 个”“1200 帧”“接 WAN”从空格处切成两条消息。修复后在中文与
字母数字相邻的空格处不再切分。

断言方式：受保护短语内部的空格全部属于豁免名单，且短语内没有其他分隔符；
同时通过 autouse fixture 固定 `random.random` 禁用概率合并，避免错误切分被随机拼回
而掩盖回归，确保短语整体落在同一分段中的断言具有确定性。
"""

from __future__ import annotations

import pytest

from src.chat.utils.utils import _split_into_sentence_segments

REPLY_WITH_QUANTITY = (
    "今天任务有点重：背 20 个单词，写 2 篇阅读，再预习 3 课，估计要到晚上才能全部弄完，你们有什么高效背单词的办法吗。"
)
REPLY_WITH_CODE_NAME = (
    "视频导出卡在最后一步了，用 H.265 编码渲了 1200 帧还没完，电脑风扇一直狂转，再不行我就换个方案了。"
)
REPLY_WITH_LINK = (
    "这篇配置文档写得挺清楚，https://example.com/docs/987654321 打开后照着第二章一步一步配就行，有不懂的再问我。"
)
REPLY_WITH_QUOTE = "“收到，下午把那两个 NAS 问题一起处理” “不过这台机器的存储口应该不接 WAN”先进机房确认一下再说。"
REPLY_WITH_ENGLISH_NAME = "Taylor Swift 的演唱会门票还剩 2 张，要的抓紧，我这边先垫了 3 张。"


@pytest.fixture(autouse=True)
def _disable_random_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定随机数禁用概率合并，避免错误切分被随机拼回而掩盖回归。"""
    monkeypatch.setattr("src.chat.utils.utils.random.random", lambda: 0.99)


def _segments_contain(segments: list[tuple[str, str]], phrase: str) -> bool:
    """受保护短语是否完整出现在某个分段里（短语内部无切分点，必须整体落在一段）。"""
    return any(phrase in text for text, _sep in segments)


def test_quantity_phrases_stay_whole() -> None:
    """数量短语（“20 个单词”“2 篇阅读”“3 课”）不再被空格切开。"""
    segments = _split_into_sentence_segments(REPLY_WITH_QUANTITY)
    assert _segments_contain(segments, "20 个单词")
    assert _segments_contain(segments, "2 篇阅读")
    assert _segments_contain(segments, "预习 3 课")


def test_code_name_and_unit_stay_whole() -> None:
    """代号、单位与相邻中文的混排空格不再切开（“用 H.265 编码”“1200 帧”）。"""
    segments = _split_into_sentence_segments(REPLY_WITH_CODE_NAME)
    assert _segments_contain(segments, "用 H.265 编码")
    assert _segments_contain(segments, "1200 帧还没完")


def test_link_trailing_digit_stays_whole() -> None:
    """以数字结尾的链接与后续汉字之间的空格不再切开（跨越“987654321 打开”边界）。"""
    segments = _split_into_sentence_segments(REPLY_WITH_LINK)
    assert _segments_contain(segments, "example.com/docs/987654321 打开")


def test_english_name_with_space_stays_whole() -> None:
    """英文名内部的空格（字母-字母）与数量短语（“2 张”“3 张”）都不切开。"""
    segments = _split_into_sentence_segments(REPLY_WITH_ENGLISH_NAME)
    assert _segments_contain(segments, "Taylor Swift 的演唱会门票还剩 2 张")
    assert _segments_contain(segments, "我这边先垫了 3 张")


def test_quote_reply_english_code_name_not_split() -> None:
    """“那两个 NAS 问题”“应该不接 WAN”这类英文代号前后都是中文的混排不再切开。"""
    segments = _split_into_sentence_segments(REPLY_WITH_QUOTE)
    assert _segments_contain(segments, "那两个 NAS 问题")
    assert _segments_contain(segments, "应该不接 WAN")


def test_punctuation_split_still_works() -> None:
    """句号切分边界本身生效：由模块 fixture 禁用随机合并，逐段精确断言。"""
    segments = _split_into_sentence_segments("今天不错。明天继续。AE2 的 obtain 推进 1200 刻没进展")
    assert [(text, sep) for text, sep in segments] == [
        ("今天不错", "。"),
        ("明天继续", "。"),
        ("AE2 的 obtain 推进 1200 刻没进展", ""),
    ]
