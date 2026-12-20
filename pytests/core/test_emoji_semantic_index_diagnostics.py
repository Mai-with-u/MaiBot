from types import SimpleNamespace
from typing import List

from pydantic import ValidationError
import pytest

from src.emoji_system import semantic_match


@pytest.mark.asyncio
async def test_index_emoji_logs_warning_with_response_preview_on_invalid_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: List[str] = []

    async def fake_analyze(emoji: object, prompt_name: str) -> str:
        del emoji, prompt_name
        return "抱歉，我无法按 JSON 输出\n这是非结构化说明"

    monkeypatch.setattr(semantic_match, "get_emoji_tags", lambda file_hash: None)
    monkeypatch.setattr(semantic_match.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(semantic_match.emoji_manager, "analyze_emoji_image", fake_analyze)
    monkeypatch.setattr(semantic_match.logger, "warning", lambda msg, *args, **kwargs: warnings.append(str(msg)))

    emoji = SimpleNamespace(file_hash="emoji-hash-123")
    with pytest.raises(ValidationError):
        await semantic_match._index_emoji(emoji, None)  # type: ignore[arg-type]

    assert len(warnings) == 1
    assert "emoji-hash-123" in warnings[0]
    assert "抱歉，我无法按 JSON 输出" in warnings[0]
