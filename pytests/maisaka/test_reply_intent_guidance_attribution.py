"""回复意图引导模板必须声明归属，避免 Replyer 把 Planner 草稿当成对方发言。"""

import pytest

from src.common.i18n import use_locale
from src.common.prompt_i18n import extract_prompt_placeholders, load_prompt, load_prompt_template

TEMPLATE_NAME = "reply_intent_guidance"
ATTRIBUTION_KEYWORDS = {
    "zh-CN": "你自己",
    "en-US": "your own",
    "ja-JP": "あなた自身",
}


@pytest.mark.parametrize("locale", ["zh-CN", "en-US", "ja-JP"])
def test_reply_intent_guidance_declares_attribution_and_keeps_placeholder(locale: str) -> None:
    template = load_prompt_template(TEMPLATE_NAME, locale=locale, include_custom=False)
    assert template.locale == locale
    # 模板变量仍然只有 reply_intent，不引入新占位符。
    assert extract_prompt_placeholders(template.template) == {"reply_intent"}
    assert ATTRIBUTION_KEYWORDS[locale] in template.template

    # 渲染链路与生产一致：经当前 locale 解析并填充 reply_intent。
    intent = "（挠头）追问对方刚才那句话是什么意思"
    with use_locale(locale):
        rendered = load_prompt(TEMPLATE_NAME, reply_intent=intent)
    assert ATTRIBUTION_KEYWORDS[locale] in rendered
    assert intent in rendered

    # 保持「说明行 + {reply_intent}」结构：首行是说明，占位符独占末行，
    # 不被任何引号包裹，否则与被引用的他人发言视觉同构。
    lines = template.template.splitlines()
    assert lines[0].strip()
    assert lines[-1].strip() == "{reply_intent}"

    if locale == "zh-CN":
        assert "\u201c" not in template.template
        assert "\u201d" not in template.template
