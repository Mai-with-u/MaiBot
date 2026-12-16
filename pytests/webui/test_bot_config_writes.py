"""聊天流规则与配置编辑器共用同一份 bot_config.toml。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import asyncio
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
import tomlkit

from src.common.database.database_model import ChatSession
from src.config.official_configs import ExtraPromptItem
from src.webui.routers import config
from src.webui.routers.chat import routes
from src.webui.utils import toml_utils


@pytest.fixture
def bot_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "bot_config.toml"
    path.write_text(
        """[chat.reply_style]
chat_prompts = [
    {},
    {platform = "qq", item_id = "1", prompt = "A"},
    {platform = "qq", item_id = "1", rule_type = "group", prompt = "B"},
    {platform = "qq", item_id = "2", rule_type = "group", prompt = "C"},
]
[personality]
personality = "原人设" # 保留备注
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(routes, "BOT_CONFIG_PATH", path)
    monkeypatch.setattr(config, "shared_settings_path", lambda: None)
    style = SimpleNamespace(group_chat_prompt="群聊", chat_prompts=[ExtraPromptItem(**item) for item in _prompts(path)])
    monkeypatch.setattr(routes, "global_config", SimpleNamespace(chat=SimpleNamespace(reply_style=style)))
    return path


def _group(item_id: str = "1") -> ChatSession:
    return ChatSession(session_id=f"group-{item_id}", platform="qq", group_id=item_id, user_id=None)


def _prompts(path: Path) -> list:
    return tomlkit.loads(path.read_text(encoding="utf-8")).unwrap()["chat"]["reply_style"]["chat_prompts"]


@pytest.mark.parametrize("delete", [False, True])
def test_prompt_uses_original_position_and_preserves_other_entries(bot_config, delete):
    group = _group()
    detail = routes._get_chat_prompt_details(group)
    assert [item["index"] for item in detail["chat_prompts"]] == [1, 2]
    original = bot_config.read_text(encoding="utf-8")
    bot_config.write_text(original.replace('prompt = "C"', 'prompt = "C", custom = "保留"'), encoding="utf-8")
    expected = _prompts(bot_config)
    if delete:
        routes._remove_chat_prompt_rule(group, 1, detail["revision"])
        del expected[1]
    else:
        routes._write_chat_prompt_rule(group, 1, routes.ChatPromptUpdateRequest(prompt="新 A", revision=detail["revision"]))
        expected[1]["prompt"] = "新 A"
    assert _prompts(bot_config) == expected
    assert "# 保留备注" in bot_config.read_text(encoding="utf-8")


@pytest.mark.parametrize("delete", [False, True])
def test_prompt_rejects_stale_index_even_when_same_group_moves_into_slot(bot_config, delete):
    group = _group()
    revision = routes._get_chat_prompt_details(group)["revision"]
    routes._remove_chat_prompt_rule(group, 1, revision)
    current = bot_config.read_bytes()
    with pytest.raises(HTTPException) as caught:
        if delete:
            routes._remove_chat_prompt_rule(group, 1, revision)
        else:
            routes._write_chat_prompt_rule(group, 1, routes.ChatPromptUpdateRequest(prompt="新 A", revision=revision))
    assert caught.value.status_code == 409
    assert bot_config.read_bytes() == current


def test_prompt_rejects_foreign_index_and_invalid_list(bot_config):
    group = _group()
    revision = routes._get_chat_prompt_details(group)["revision"]
    with pytest.raises(HTTPException) as caught:
        routes._remove_chat_prompt_rule(group, 3, revision)
    assert caught.value.status_code == 404
    invalid = '[chat.reply_style]\nchat_prompts = "bad"\n'
    bot_config.write_text(invalid, encoding="utf-8")
    with pytest.raises(HTTPException) as caught:
        routes._write_chat_prompt_rule(group, None, routes.ChatPromptUpdateRequest(prompt="新规则"))
    assert caught.value.status_code == 400
    assert bot_config.read_text(encoding="utf-8") == invalid


def test_prompt_rejects_unversioned_edits_without_changing_file(bot_config):
    original = bot_config.read_bytes()
    with pytest.raises(HTTPException) as caught:
        routes._write_chat_prompt_rule(_group(), 1, routes.ChatPromptUpdateRequest(prompt="新 A"))
    assert caught.value.status_code == 409
    with pytest.raises(HTTPException) as caught:
        routes._remove_chat_prompt_rule(_group(), 1, None)
    assert caught.value.status_code == 409
    assert bot_config.read_bytes() == original


def test_append_prompt_to_final_array_table_without_trailing_newline(bot_config):
    bot_config.write_text(
        '[[chat.reply_style.chat_prompts]]\nplatform="qq"\nitem_id="1"\nprompt="A"', encoding="utf-8"
    )
    routes._write_chat_prompt_rule(_group(), None, routes.ChatPromptUpdateRequest(prompt="B"))
    assert [item["prompt"] for item in _prompts(bot_config)] == ["A", "B"]


@pytest.mark.parametrize("second_writer", ["prompt", "section"])
def test_concurrent_chat_and_config_edits_keep_both_changes(bot_config, monkeypatch, second_writer):
    first_writing, release, second_started, second_writing = Event(), Event(), Event(), Event()
    write = toml_utils.write_private

    def hold_first_write(path, content):
        if first_writing.is_set():
            second_writing.set()
        else:
            first_writing.set()
            assert release.wait(5)
        write(path, content)

    def save_second():
        second_started.set()
        if second_writer == "prompt":
            routes._write_chat_prompt_rule(_group("2"), None, routes.ChatPromptUpdateRequest(prompt="另一个群"))
        else:
            asyncio.run(config.update_bot_config_section("personality", {"personality": "新人设"}))

    monkeypatch.setattr(toml_utils, "write_private", hold_first_write)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(routes._write_chat_prompt_rule, _group(), None, routes.ChatPromptUpdateRequest(prompt="新规则"))
        try:
            assert first_writing.wait(5)
            second = pool.submit(save_second)
            assert second_started.wait(5)
            assert not second_writing.wait(0.2)
        finally:
            release.set()
        first.result()
        second.result()

    assert _prompts(bot_config)[4]["prompt"] == "新规则"
    if second_writer == "prompt":
        assert _prompts(bot_config)[5]["prompt"] == "另一个群"
    else:
        assert config.get_bot_config()["config"]["personality"]["personality"] == "新人设"


def test_config_editors_reject_stale_snapshots_and_return_updated_revisions(bot_config):
    original = config.get_bot_config()
    raw = config.get_bot_config_raw()
    old = original["revisions"]
    routes._write_chat_prompt_rule(_group(), None, routes.ChatPromptUpdateRequest(prompt="新规则"))
    current = bot_config.read_bytes()
    for stale_write in (
        lambda: asyncio.run(
            config.update_bot_config_section("chat", original["config"]["chat"].unwrap(), old["chat"])
        ),
        lambda: config.update_bot_config({**original["config"].unwrap(), "_section_revisions": old}),
        lambda: config.update_bot_config_raw(raw["content"], raw["revision"]),
    ):
        with pytest.raises(HTTPException) as caught:
            stale_write()
        assert caught.value.status_code == 409
        assert bot_config.read_bytes() == current

    # 另一个分区的旧页面仍可编辑自己的内容。
    first = asyncio.run(config.update_bot_config_section("personality", {"personality": "第一次"}, old["personality"]))
    second = asyncio.run(config.update_bot_config_section("personality", {"personality": "第二次"}, first["revision"]))
    updated = config.get_bot_config()
    assert second["revision"] == updated["revisions"]["personality"]
    saved = config.update_bot_config({**updated["config"].unwrap(), "_section_revisions": updated["revisions"]})
    assert saved["revisions"] == config.get_bot_config()["revisions"]
    assert _prompts(bot_config)[4]["prompt"] == "新规则"
    raw = config.get_bot_config_raw()
    result = config.update_bot_config_raw(raw["content"].replace("第二次", "第三次"), raw["revision"])
    assert result["revision"] == config.get_bot_config_raw()["revision"]
