from contextlib import contextmanager, nullcontext
from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import AsyncMock, Mock

from PIL import Image
from sqlmodel import SQLModel, Session, create_engine, select

import asyncio

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.image_data_model import MaiEmoji
from src.common.data_models.message_component_data_model import (
    EmojiComponent,
    ForwardComponent,
    ForwardNodeComponent,
    MessageSequence,
    TextComponent,
)
from src.common.database.database_model import Images
from src.emoji_system import emoji_manager as emoji_module
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


def _message(emoji: EmojiComponent, forwarded: bool = False) -> SessionMessage:
    message = SessionMessage(message_id="incoming", platform="test", timestamp=datetime.now())
    message.session_id = "test-session"
    component = ForwardNodeComponent([ForwardComponent("甲", "node", [emoji])]) if forwarded else emoji
    message.raw_message = MessageSequence([TextComponent("正文"), component])
    return message


@pytest.fixture
def cached_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MaiEmoji:
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)
    path = tmp_path / "saved.png"
    path.touch()
    return MaiEmoji(path)


@pytest.fixture
def cache_hook(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    manager = emoji_module.emoji_manager
    monkeypatch.setattr(manager, "_emoji_by_hash", {})
    monkeypatch.setattr(manager, "_read_emoji_description_record", lambda key: None)
    hook = AsyncMock(return_value=HookDispatchResult(hook_name="emoji.receive.before_cache"))
    monkeypatch.setattr(emoji_module, "_get_runtime_manager", lambda: SimpleNamespace(invoke_hook=hook))
    return hook


@pytest.mark.asyncio
@pytest.mark.parametrize("forwarded", [False, True])
@pytest.mark.parametrize("source", ["new", "memory", "database"])
async def test_save_failure_preserves_original_and_rejects_partial_message(
    monkeypatch: pytest.MonkeyPatch, cache_hook: AsyncMock, cached_file: MaiEmoji, forwarded: bool, source: str
) -> None:
    manager = emoji_module.emoji_manager
    emoji = EmojiComponent(binary_data=b"original")
    message = _message(emoji, forwarded)
    if source == "memory":
        cached_file.full_path.unlink()
        manager._emoji_by_hash[emoji.binary_hash] = cached_file
    elif source == "database":
        monkeypatch.setattr(manager, "_read_emoji_description_record", lambda key: ("旧描述", True, False))
    save = AsyncMock(side_effect=OSError("disk full"))
    monkeypatch.setattr(manager, "ensure_emoji_saved", save)

    with pytest.raises(OSError, match="disk full"):
        await message.process(enable_heavy_media_analysis=False)

    save.assert_awaited_once()
    assert emoji.binary_data == b"original"
    assert emoji.content == ""
    assert message.processed_plain_text is None


@pytest.mark.asyncio
async def test_cache_lookup_failure_does_not_start_a_new_write(
    monkeypatch: pytest.MonkeyPatch, cache_hook: AsyncMock
) -> None:
    manager = emoji_module.emoji_manager
    monkeypatch.setattr(manager, "_read_emoji_description_record", Mock(side_effect=RuntimeError("db offline")))
    save = AsyncMock()
    monkeypatch.setattr(manager, "ensure_emoji_saved", save)
    emoji = EmojiComponent(binary_data=b"original")
    with pytest.raises(RuntimeError, match="db offline"):
        await _message(emoji).process()
    assert emoji.binary_data == b"original"
    cache_hook.assert_not_awaited()
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_emoji_config_read_error_is_not_an_empty_model_list(
    monkeypatch: pytest.MonkeyPatch, cached_file: MaiEmoji
) -> None:
    monkeypatch.setattr(emoji_module.config_manager, "get_model_config", Mock(side_effect=RuntimeError("配置未初始化")))
    with pytest.raises(RuntimeError, match="配置未初始化"):
        await emoji_module.emoji_manager.build_emoji_description(cached_file)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["oversize", "aborted", "no_model", "background", "recognition_failed", "pending"])
async def test_emoji_placeholder_obeys_cache_and_recognition_policy(
    monkeypatch: pytest.MonkeyPatch, cache_hook: AsyncMock, policy: str, cached_file: MaiEmoji
) -> None:
    manager = emoji_module.emoji_manager
    if policy == "pending":
        monkeypatch.setattr(manager, "_read_emoji_description_record", lambda key: ("", False, True))
    monkeypatch.setattr(emoji_module, "_is_collected_emoji_size_allowed", lambda size: policy != "oversize")
    vlm = emoji_module.config_manager.get_model_config().model_task_config.vlm
    monkeypatch.setattr(vlm, "model_list", [] if policy == "no_model" else ["test"])
    cache_hook.return_value.aborted = policy == "aborted"
    save = AsyncMock(return_value=cached_file)
    build = AsyncMock(return_value=(False, cached_file))
    monkeypatch.setattr(manager, "ensure_emoji_saved", save)
    monkeypatch.setattr(manager, "_pending_description_tasks", {})
    monkeypatch.setattr(manager, "build_emoji_description", build)
    emoji = EmojiComponent(binary_data=b"original")
    cached_file.file_hash = emoji.binary_hash
    message = _message(emoji)

    await message.process(enable_heavy_media_analysis=policy == "recognition_failed")
    await asyncio.gather(*manager._pending_description_tasks.values())

    assert message.processed_plain_text == "正文 [表情包]"
    assert not emoji.binary_data
    assert save.await_count == (0 if policy in ("oversize", "aborted", "pending") else 1)
    assert cache_hook.await_count == (0 if policy in ("oversize", "pending") else 1)
    if policy in ("background", "recognition_failed"):
        build.assert_awaited_once_with(cached_file, session_id=message.session_id)
    else:
        build.assert_not_awaited()


@pytest.mark.asyncio
async def test_description_write_error_propagates_or_logs_once_per_pending_hash(
    monkeypatch: pytest.MonkeyPatch, cached_file: MaiEmoji
) -> None:
    manager = emoji_module.emoji_manager
    cached_file.file_hash = "same-hash"
    build = AsyncMock(return_value=(True, cached_file))
    session = Mock()
    session.exec.side_effect = RuntimeError("db offline")
    failure = Mock()
    monkeypatch.setattr(manager, "build_emoji_description", build)
    monkeypatch.setattr(manager, "_pending_description_tasks", {})
    monkeypatch.setattr(emoji_module, "get_db_session", lambda: nullcontext(session))
    monkeypatch.setattr(emoji_module.logger, "exception", failure)

    with pytest.raises(RuntimeError, match="db offline"):
        await manager._build_and_cache_emoji_description(cached_file, session_id="sync")
    failure.assert_not_called()

    build.reset_mock()
    manager._schedule_description_build(cached_file, session_id="first")
    manager._schedule_description_build(cached_file, session_id="second")
    with pytest.raises(RuntimeError, match="db offline"):
        await manager._pending_description_tasks[cached_file.file_hash]
    build.assert_awaited_once_with(cached_file, session_id="first")
    failure.assert_called_once()
    assert not manager._pending_description_tasks


@pytest.mark.asyncio
async def test_restore_missing_file_keeps_existing_description(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(emoji_module, "EMOJI_DIR", tmp_path)
    monkeypatch.setattr(emoji_module.emoji_manager, "_emoji_by_hash", {})
    buffer = BytesIO()
    Image.new("RGB", (1, 1)).save(buffer, format="PNG")
    emoji = EmojiComponent(binary_data=buffer.getvalue())
    engine = create_engine(f"sqlite:///{tmp_path / 'emoji.db'}")
    SQLModel.metadata.create_all(engine, tables=[SQLModel.metadata.tables["images"]])

    @contextmanager
    def session_scope(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(emoji_module, "get_db_session", session_scope)
    with session_scope() as session:
        session.add(Images(
            image_hash=emoji.binary_hash, description="微笑", full_path="", no_file_flag=True,
            file_missing_since=datetime(2026, 1, 1), is_banned=True,
        ))
    message = _message(emoji)
    await message.process(enable_heavy_media_analysis=False)
    assert message.processed_plain_text == "正文 [表情包: 微笑]"
    assert not emoji.binary_data
    with session_scope() as session:
        record = session.exec(select(Images)).one()
        assert not record.no_file_flag
        assert record.file_missing_since is None
        assert record.is_banned
        assert record.description == "微笑"
        assert (tmp_path / record.full_path).read_bytes() == buffer.getvalue()
    engine.dispose()


@pytest.mark.asyncio
async def test_multiple_component_failures_are_reported_together(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _message(EmojiComponent(binary_data=b"original"))
    process = AsyncMock(side_effect=[OSError("disk full"), RuntimeError("db offline")])
    monkeypatch.setattr(message, "process_single_component", process)
    with pytest.raises(ExceptionGroup) as raised:
        await message.process()
    assert [str(error) for error in raised.value.exceptions] == ["disk full", "db offline"]
    assert message.processed_plain_text is None


@pytest.mark.asyncio
async def test_cancelled_forward_component_cancels_message(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _message(EmojiComponent(binary_data=b"original"), forwarded=True)
    monkeypatch.setattr(message, "process_emoji_component", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await message.process()
    assert message.processed_plain_text is None
