"""聊天流查看频率标签、编辑与批量目标解析。"""

from fastapi import HTTPException
from pathlib import Path

import pytest
import tomllib

from src.common.database.database_model import ChatSession
from src.webui.routers.chat import routes
from src.webui.routers.chat.routes import _format_frequency


def test_format_frequency_reports_squared_view_probability() -> None:
    assert _format_frequency(0.5) == "0.50（查看概率 25.0%）"
    assert _format_frequency(0.8) == "0.80（查看概率 64.0%）"
    assert _format_frequency(1.5) == "1.50（查看概率 100.0%）"


@pytest.fixture
def frequency_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "bot.toml"
    path.write_text("[chat.reply_timing]\n", encoding="utf-8")
    monkeypatch.setattr(routes, "BOT_CONFIG_PATH", path)
    for time in ("00:00-23:59", "08:00-12:00"):
        _write_rule(None, time, 0.2)
    return path


def _write_rule(previous: str | None, time: str, value: float) -> None:
    routes._write_chat_talk_frequency_rule(
        ChatSession(session_id="group", platform="qq", group_id="123", user_id=None),
        routes.TalkFrequencyUpdateRequest(previous_time=previous, time=time, value=value),
    )


@pytest.mark.parametrize(
    ("previous", "time"),
    [(None, "00:00-23:59"), ("08:00-12:00", "00:00-23:59"), ("10:00-12:00", "11:00-12:00")],
)
def test_frequency_conflict_preserves_existing_rules(
    frequency_config: Path, previous: str | None, time: str
) -> None:
    before = frequency_config.read_bytes()
    with pytest.raises(HTTPException) as raised:
        _write_rule(previous, time, 1)
    assert raised.value.status_code == 409
    assert frequency_config.read_bytes() == before


def test_frequency_rename_replaces_only_the_original_time(frequency_config: Path) -> None:
    _write_rule("08:00-12:00", "09:00-11:00", 0.5)
    _write_rule("09:00-11:00", "09:00-11:00", 0.7)
    timing = tomllib.loads(frequency_config.read_text(encoding="utf-8"))["chat"]["reply_timing"]
    rules = timing["talk_rule_groups"]["groups"][0]["rules"]
    assert [(rule["time"], rule["value"]) for rule in rules] == [("00:00-23:59", 0.2), ("09:00-11:00", 0.7)]


def test_resolve_chat_targets_preserves_order_across_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    targets = [routes.ChatTargetResolveItem(platform="qq", item_id=str(index)) for index in range(201)]
    monkeypatch.setattr(routes, "_resolve_chat_targets", lambda batch: [target.item_id for target in batch])
    response = routes.resolve_chat_targets(routes.ChatTargetResolveBatchRequest(targets=targets))
    assert response["results"] == [target.item_id for target in targets]
