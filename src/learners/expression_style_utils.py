from typing import Collection, Final


PROMPT_EXAMPLE_EXPRESSION_STYLES: Final[frozenset[str]] = frozenset(
    {
        "我嘞个xxxx",
        "对对对",
        "这么强！",
    }
)


def normalize_expression_style_for_learning(style: str, original_styles: Collection[str] = ()) -> str:
    """仅从模型或插件新增的风格中移除一次 prompt 示例带出的“使用”前缀。"""

    style = style.strip()
    if style in original_styles:
        return style
    return style.removeprefix("使用").strip()


def is_prompt_example_expression_style(style: str) -> bool:
    """判断表达风格是否是 prompt 示例内容泄漏。"""

    normalized_style = normalize_expression_style_for_learning(style)
    return normalized_style in PROMPT_EXAMPLE_EXPRESSION_STYLES
