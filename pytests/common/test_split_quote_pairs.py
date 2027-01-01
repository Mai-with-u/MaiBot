"""分句引号保护回归测试：中文成对引号闭合后应恢复句子切分。"""

from __future__ import annotations

import pytest

from src.chat.utils.utils import _split_into_sentence_segments


@pytest.fixture(autouse=True)
def _disable_random_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    """固定随机数禁用概率合并，确保切分断言确定。"""
    monkeypatch.setattr("src.chat.utils.utils.random.random", lambda: 0.99)


def test_curly_double_quotes_close_before_following_sentence() -> None:
    segments = _split_into_sentence_segments("他说：“今天天气真好，适合出门”。我们下午再出发，别着急。")
    assert segments == [
        ("他说：“今天天气真好，适合出门”", "。"),
        ("我们下午再出发", "，"),
        ("别着急", "。"),
    ]


def test_curly_single_quotes_close_before_following_clause() -> None:
    segments = _split_into_sentence_segments("小明说‘别急，慢慢来’，然后开始整理桌面。")
    assert segments == [
        ("小明说‘别急，慢慢来’", "，"),
        ("然后开始整理桌面", "。"),
    ]


def test_movie_title_keeps_its_comma() -> None:
    segments = _split_into_sentence_segments("我推荐《你好，李焕英》。你看过吗？")
    assert segments == [("我推荐《你好，李焕英》", "。"), ("你看过吗？", "")]


def test_nested_book_titles_keep_outer_comma() -> None:
    assert _split_into_sentence_segments("《有关“《电影》影评，推荐”的文章》。后续句子。") == [
        ("《有关“《电影》影评，推荐”的文章》", "。"),
        ("后续句子", "。"),
    ]
    assert _split_into_sentence_segments("《关于《你好，李焕英》的影评，值得看》。后续句子。") == [
        ("《关于《你好，李焕英》的影评，值得看》", "。"),
        ("后续句子", "。"),
    ]


def test_corner_brackets_close_before_following_sentence() -> None:
    segments = _split_into_sentence_segments("书名是「解题方法，进阶篇」。下一本叫『复习指南，第二版』，先记着。")
    assert segments == [
        ("书名是「解题方法，进阶篇」", "。"),
        ("下一本叫『复习指南，第二版』", "，"),
        ("先记着", "。"),
    ]


def test_multiple_curly_quote_pairs_each_protect_their_own_content() -> None:
    segments = _split_into_sentence_segments("第一句是“先吃饭，别饿着”。第二句是“再复习，别熬夜”，记住了吗。")
    assert segments == [
        ("第一句是“先吃饭，别饿着”", "。"),
        ("第二句是“再复习，别熬夜”", "，"),
        ("记住了吗", "。"),
    ]


def test_apostrophe_inside_double_quotes_does_not_close_quote_early() -> None:
    segments = _split_into_sentence_segments("He said \"don't worry, it's fine\" calmly, then left.")
    assert segments == [
        ("He said", " "),
        ("\"don't worry, it's fine\"", " "),
        ("calmly", ","),
        ("then left.", ""),
    ]


def test_unclosed_quote_remains_conservative_and_skips_inner_separators() -> None:
    segments = _split_into_sentence_segments("他说：“今天天气真好，我们下午再出发")
    assert segments == [("他说：“今天天气真好，我们下午再出发", "")]


def test_word_apostrophe_before_double_quotes_does_not_invert_quote_state() -> None:
    segments = _split_into_sentence_segments('Don\'t say "it\'s fine", 然后停一下。再继续。')
    assert segments == [
        ("Don't say", " "),
        ('"it\'s fine"', ","),
        ("然后停一下", "。"),
        ("再继续", "。"),
    ]


def test_curly_apostrophe_inside_curly_single_quotes_does_not_close_early() -> None:
    segments = _split_into_sentence_segments("她说：‘Don’t worry, it’s fine’，然后离开。")
    assert segments == [
        ("她说：‘Don’t worry, it’s fine’", "，"),
        ("然后离开", "。"),
    ]


def test_ascii_apostrophe_inside_ascii_single_quotes_does_not_close_early() -> None:
    segments = _split_into_sentence_segments("She said 'don't worry, it's fine', then left.")
    assert segments == [
        ("She said", " "),
        ("'don't worry, it's fine'", ","),
        ("then left.", ""),
    ]
