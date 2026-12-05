"""群聊查看频率标签应展示平方后的实际查看概率。"""

from src.webui.routers.chat.routes import _format_frequency


def test_format_frequency_reports_squared_view_probability() -> None:
    assert _format_frequency(0.5) == "0.50（查看概率 25.0%）"
    assert _format_frequency(0.8) == "0.80（查看概率 64.0%）"
    assert _format_frequency(1.5) == "1.50（查看概率 100.0%）"
