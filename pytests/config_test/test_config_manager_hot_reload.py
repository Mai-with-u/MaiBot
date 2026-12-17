from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from watchfiles import Change

import asyncio
import os
import pytest
import threading
import tomlkit

from src.common.runtime_loop import get_main_loop, set_main_loop
from src.config.config import CONFIG_VERSION, MODEL_CONFIG_VERSION, ConfigManager
from src.config.file_watcher import FileChange, FileWatcher, FileWatcherStats
from src.config.shared_models import CATALOG_VERSION
from src.config.shared_settings import RETENTION_DEFAULTS, shared_settings_path


def _bot_config(style: int) -> str:
    return f'[inner]\nversion = "{CONFIG_VERSION}"\n[webui]\nwebui_style = {style}\n'


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConfigManager:
    monkeypatch.delenv("MAIBOT_SHARED_MODEL_CATALOG", raising=False)
    monkeypatch.setattr("src.config.config.should_apply_legacy_migration", lambda _: False)
    monkeypatch.setattr("src.common.logger.apply_log_retention", Mock())
    instance = ConfigManager()
    instance.bot_config_path = tmp_path / "bot_config.toml"
    instance.model_config_path = tmp_path / "model_config.toml"
    instance.bot_config_path.write_text(_bot_config(1), encoding="utf-8")
    instance.model_config_path.write_text(f'[inner]\nversion = "{MODEL_CONFIG_VERSION}"\n', encoding="utf-8")
    instance.initialize()
    return instance


@pytest.mark.asyncio
async def test_file_changes_apply_every_new_snapshot_even_on_low_uptime(manager, monkeypatch):
    notified = []
    manager.register_reload_callback(notified.append)
    bot_event = [FileChange(Change.modified, manager.bot_config_path)]
    model_event = [FileChange(Change.modified, manager.model_config_path)]
    with monkeypatch.context() as mp:
        mp.setattr(asyncio.get_running_loop(), "time", lambda: 0.1)
        await manager._handle_file_changes(bot_event)
        manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")
        await manager._handle_file_changes(bot_event)
        await manager._handle_file_changes(bot_event)
        manager.model_config_path.write_text(
            f'[inner]\nversion = "{MODEL_CONFIG_VERSION}"\n[model_task_config.replyer]\nmodel_list = ["new"]\n',
            encoding="utf-8",
        )
        await manager._handle_file_changes(model_event)
        manager.bot_config_path.write_text(_bot_config(0), encoding="utf-8")
        await manager._handle_file_changes(bot_event)

    assert notified == [("bot",), ("model",), ("bot",)]
    assert manager.get_global_config().webui.webui_style == 0
    assert manager.get_model_config().model_task_config.replyer.model_list == ["new"]


@pytest.mark.asyncio
async def test_queued_file_reload_rechecks_loaded_content_inside_lock(manager):
    manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")
    changes = [FileChange(Change.modified, manager.bot_config_path)]
    await asyncio.gather(manager._handle_file_changes(changes), manager._handle_file_changes(changes))
    assert manager.reload_revision == 1


@pytest.mark.asyncio
async def test_reload_uses_parsed_content_when_newer_file_arrives_before_publish(manager, monkeypatch):
    manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")

    def edit_during_reload(_policy):
        manager.bot_config_path.write_text(_bot_config(0), encoding="utf-8")

    monkeypatch.setattr("src.common.logger.apply_log_retention", edit_during_reload)
    assert await manager.reload_config(["bot"])
    assert manager.get_global_config().webui.webui_style == 2
    assert not manager._config_files_match_loaded_fingerprints(["bot"])
    assert await manager.reload_config(["bot"], skip_if_unchanged=True)
    assert manager.get_global_config().webui.webui_style == 0


@pytest.mark.asyncio
async def test_upgrade_fingerprints_rewritten_content(manager):
    manager.model_config_path.write_text('models = []\n[inner]\nversion = "1.17.16"\n', encoding="utf-8")
    assert await manager.reload_config(["model"])
    assert manager._config_files_match_loaded_fingerprints(["model"])
    assert (
        tomlkit.loads(manager.model_config_path.read_text(encoding="utf-8"))["inner"]["version"] == MODEL_CONFIG_VERSION
    )
    assert await manager.reload_config(["model"], skip_if_unchanged=True)
    assert manager.reload_revision == 1


@pytest.mark.asyncio
async def test_shared_file_fingerprints_follow_loaded_settings_and_catalog(manager, tmp_path, monkeypatch):
    catalog = tmp_path / "model_catalog.toml"
    settings = tmp_path / "config.toml"
    monkeypatch.setenv("MAIBOT_SHARED_MODEL_CATALOG", str(catalog))

    def write_shared(style: int):
        policy = {"retention": RETENTION_DEFAULTS, "webui": {"webui_style": style, "enforce_public_outbound_url": True}}
        settings.write_text(tomlkit.dumps(policy), encoding="utf-8")
        catalog.write_text(f'[inner]\nversion = "{CATALOG_VERSION}"\n# revision {style}\n', encoding="utf-8")

    write_shared(2)
    monkeypatch.setattr("src.common.logger.apply_log_retention", lambda _: write_shared(0))
    assert await manager.reload_config()
    assert manager.get_global_config().webui.webui_style == 2
    assert not manager._config_files_match_loaded_fingerprints(["bot"])
    assert not manager._config_files_match_loaded_fingerprints(["model"])
    assert await manager.reload_config(skip_if_unchanged=True)
    assert manager.get_global_config().webui.webui_style == 0
    assert manager._config_files_match_loaded_fingerprints(["bot", "model"])


@pytest.mark.asyncio
async def test_explicit_notification_includes_other_pending_saves(manager):
    manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")
    notified_webui = Mock()
    notified_reply = Mock()
    manager.register_reload_callback(notified_webui, sections=("webui",))
    manager.register_reload_callback(notified_reply, sections=("chat.reply_style",))

    assert await manager.reload_config(["bot"], changed_sections=["chat.reply_style"])
    assert await manager.reload_config(["bot"], skip_if_unchanged=True)
    notified_webui.assert_called_once_with(("bot",))
    notified_reply.assert_called_once_with(("bot",))


@pytest.mark.asyncio
async def test_callback_failure_retries_only_pending_notifications(manager):
    manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")
    failed = AsyncMock(side_effect=[RuntimeError("injected"), False, None])
    successful = Mock()
    manager.register_reload_callback(failed, sections=("webui",))
    manager.register_reload_callback(successful)

    assert not await manager.reload_config(["bot"])
    assert not await manager.reload_config(["bot"], skip_if_unchanged=True)
    assert await manager.reload_config(["bot"], skip_if_unchanged=True)
    assert await manager.reload_config(["bot"], skip_if_unchanged=True)
    assert manager.reload_revision == 1
    assert failed.await_count == 3
    successful.assert_called_once_with(("bot",))


@pytest.mark.asyncio
async def test_watcher_timeout_preserves_unfinished_callbacks_and_next_edit(manager):
    started = asyncio.Event()
    completed = Mock()

    async def interrupt_once():
        if not started.is_set():
            started.set()
            await asyncio.Event().wait()

    manager.register_reload_callback(interrupt_once)
    manager.register_reload_callback(completed)
    watcher = FileWatcher([manager.bot_config_path], callback_timeout_s=0.1, callback_cooldown_s=0)
    watcher.subscribe(manager._handle_file_changes)
    event = [FileChange(Change.modified, manager.bot_config_path)]
    manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")
    await watcher._dispatch_changes(event)
    assert started.is_set() and watcher.stats.callbacks_timed_out == 1
    completed.assert_not_called()
    await watcher._dispatch_changes(event)
    assert watcher.stats.callbacks_succeeded == 1
    completed.assert_called_once_with(("bot",))


@pytest.mark.asyncio
async def test_file_change_failures_do_not_hide_next_valid_edit(manager):
    watcher = FileWatcher([manager.bot_config_path], callback_cooldown_s=0)
    watcher.subscribe(manager._handle_file_changes)
    event = [FileChange(Change.modified, manager.bot_config_path)]
    manager.bot_config_path.write_text("[broken", encoding="utf-8")
    for _ in range(3):
        await watcher._dispatch_changes(event)
    assert watcher.stats.callbacks_failed == 3
    assert manager.get_global_config().webui.webui_style == 1
    manager.bot_config_path.write_text(_bot_config(2), encoding="utf-8")
    await watcher._dispatch_changes(event)
    assert manager.get_global_config().webui.webui_style == 2


@pytest.mark.asyncio
async def test_handle_file_changes_empty_skips_reload(manager):
    await manager._handle_file_changes([])
    assert manager.reload_revision == 0


class _FakeWatcher:
    def __init__(self):
        self.unsubscribe_called_with: str | None = None
        self.stop_called = False
        self.stats = FileWatcherStats(
            batches_seen=1,
            changes_seen=2,
            callbacks_succeeded=3,
            callbacks_failed=4,
            callbacks_timed_out=5,
            callbacks_skipped_cooldown=6,
            restart_count=7,
        )

    def unsubscribe(self, subscription_id: str) -> bool:
        self.unsubscribe_called_with = subscription_id
        return True

    async def stop(self) -> None:
        self.stop_called = True


@pytest.mark.asyncio
async def test_stop_file_watcher_cleans_state():
    manager = ConfigManager()
    fake_watcher = _FakeWatcher()
    manager._file_watcher = fake_watcher  # type: ignore[assignment]
    manager._file_watcher_subscription_id = "sub-1"

    await manager.stop_file_watcher()

    assert fake_watcher.unsubscribe_called_with == "sub-1"
    assert fake_watcher.stop_called is True
    assert manager._file_watcher is None
    assert manager._file_watcher_subscription_id is None


def test_section_matches_by_dotted_prefix():
    assert ConfigManager._section_matches("chat", "chat.reply_timing")
    assert ConfigManager._section_matches("chat.reply_timing", "chat")
    assert ConfigManager._section_matches("a_memorix", "a_memorix")
    assert not ConfigManager._section_matches("webui", "chat")
    assert not ConfigManager._section_matches("cha", "chat")


def _make_reload_test_manager(monkeypatch: pytest.MonkeyPatch, new_global_config) -> ConfigManager:
    """构造不落盘的 ConfigManager，热重载直接换内存配置对象。"""

    from src.config.config import Config

    manager = ConfigManager()
    manager.global_config = Config()

    def fake_load(config_class, path, new_ver, override_repr=False):
        return (new_global_config if config_class is Config else SimpleNamespace(), False, "test")

    monkeypatch.setattr("src.config.config._load_config_snapshot", fake_load)
    return manager


@pytest.mark.asyncio
async def test_reload_config_notifies_section_callback_only_on_match(monkeypatch: pytest.MonkeyPatch):
    from src.config.config import Config

    new_config = Config()
    new_config.webui.webui_style = 1
    manager = _make_reload_test_manager(monkeypatch, new_config)

    notified_all: list[int] = []
    notified_webui: list[int] = []
    notified_a_memorix: list[int] = []

    async def cb_all():
        notified_all.append(1)

    async def cb_webui():
        notified_webui.append(1)

    async def cb_a_memorix():
        notified_a_memorix.append(1)

    manager.register_reload_callback(cb_all)
    manager.register_reload_callback(cb_webui, sections=("webui",))
    manager.register_reload_callback(cb_a_memorix, sections=("a_memorix",))

    assert await manager.reload_config(changed_scopes=["bot"]) is True

    # 自动 diff 识别出 webui 节变化：不限节的回调与 webui 回调被通知，a_memorix 回调跳过
    assert notified_all == [1]
    assert notified_webui == [1]
    assert notified_a_memorix == []


@pytest.mark.asyncio
async def test_reload_config_respects_explicit_changed_sections(monkeypatch: pytest.MonkeyPatch):
    from src.config.config import Config

    manager = _make_reload_test_manager(monkeypatch, Config())

    notified_all: list[int] = []
    notified_a_memorix: list[int] = []

    async def cb_all():
        notified_all.append(1)

    async def cb_a_memorix():
        notified_a_memorix.append(1)

    manager.register_reload_callback(cb_all)
    manager.register_reload_callback(cb_a_memorix, sections=("a_memorix",))

    assert await manager.reload_config(changed_scopes=["bot"], changed_sections=["chat.reply_timing"]) is True
    assert notified_all == [1]
    assert notified_a_memorix == []

    assert await manager.reload_config(changed_scopes=["bot"], changed_sections=["a_memorix"]) is True
    assert notified_a_memorix == [1]


@pytest.mark.asyncio
async def test_reload_config_auto_diff_without_change_skips_section_callbacks(
    monkeypatch: pytest.MonkeyPatch,
):
    from src.config.config import Config

    manager = _make_reload_test_manager(monkeypatch, Config())

    notified_all: list[int] = []
    notified_webui: list[int] = []

    async def cb_all():
        notified_all.append(1)

    async def cb_webui():
        notified_webui.append(1)

    manager.register_reload_callback(cb_all)
    manager.register_reload_callback(cb_webui, sections=("webui",))

    assert await manager.reload_config(changed_scopes=["bot"]) is True

    # 新旧配置无差异：节限定回调不通知，不限节回调保持原有行为
    assert notified_all == [1]
    assert notified_webui == []


@pytest.mark.asyncio
async def test_reload_config_model_scope_skips_bot_section_callbacks(monkeypatch: pytest.MonkeyPatch):
    from src.config.config import Config

    manager = _make_reload_test_manager(monkeypatch, Config())
    manager.model_config = SimpleNamespace(
        models=[], model_task_config=SimpleNamespace(replyer=SimpleNamespace(model_list=[]))
    )  # type: ignore[assignment]

    notified_all: list[int] = []
    notified_webui: list[int] = []

    async def cb_all():
        notified_all.append(1)

    async def cb_webui():
        notified_webui.append(1)

    manager.register_reload_callback(cb_all)
    manager.register_reload_callback(cb_webui, sections=("webui",))

    assert await manager.reload_config(changed_scopes=["model"]) is True

    assert notified_all == [1]
    assert notified_webui == []


def test_shared_settings_symlink_resolves_bot_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    real_settings = (real_dir / "config.toml").resolve()
    real_settings.write_text("", encoding="utf-8")
    link_dir = tmp_path / "link"
    try:
        os.symlink(real_dir, link_dir)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不支持创建目录软链接")

    monkeypatch.setenv("MAIBOT_SHARED_MODEL_CATALOG", str(link_dir / "model_catalog.toml"))
    resolved = shared_settings_path()
    assert resolved == real_settings
    assert ConfigManager._resolve_changed_scopes([FileChange(Change.modified, real_settings)]) == ("bot",)


@pytest.mark.asyncio
async def test_reload_config_converges_to_main_loop_and_forwards_suppression_token(
    manager: ConfigManager,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.config.config import Config

    main_loop = asyncio.get_running_loop()
    previous_loop = get_main_loop()
    observed_loops: list[asyncio.AbstractEventLoop] = []
    observed_tokens: list[tuple[tuple[str, ...], str | None]] = []

    def fake_load(config_class, path, new_ver, override_repr=False):
        return (Config() if config_class is Config else manager.get_model_config(), False, "test")

    async def cb_with_token(scopes, *, suppression_token=None):
        observed_loops.append(asyncio.get_running_loop())
        observed_tokens.append((tuple(scopes), suppression_token))

    monkeypatch.setattr("src.config.config._load_config_snapshot", fake_load)
    manager.register_reload_callback(cb_with_token)
    set_main_loop(main_loop)
    try:
        errors: list[BaseException] = []
        result_holder: list[bool] = []

        def run_from_worker_thread() -> None:
            worker_loop = asyncio.new_event_loop()
            try:
                result = worker_loop.run_until_complete(
                    manager.reload_config(["bot"], suppression_token="tok-123")
                )
                result_holder.append(result)
            except BaseException as exc:
                errors.append(exc)
            finally:
                worker_loop.close()

        thread = threading.Thread(target=run_from_worker_thread)
        thread.start()
        while thread.is_alive():
            await asyncio.sleep(0.01)
        thread.join()

        assert not errors
        assert result_holder == [True]
        assert observed_loops == [main_loop]
        assert observed_tokens == [(("bot",), "tok-123")]
    finally:
        set_main_loop(previous_loop)


def test_write_config_to_file_exposes_a_memorix_web_import_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.config.config import Config, write_config_to_file

    target = tmp_path / "bot_config.toml"
    cfg = Config()
    write_config_to_file(cfg, target, CONFIG_VERSION)
    written = tomlkit.loads(target.read_text(encoding="utf-8"))
    assert "import" in written["a_memorix"]["web"]
    assert "import_config" not in written["a_memorix"]["web"]

    def broken_table(_item, override_repr=False):
        return tomlkit.table()

    monkeypatch.setattr("src.config.config.recursive_parse_item_to_table", broken_table)
    with pytest.raises(KeyError):
        write_config_to_file(cfg, target, CONFIG_VERSION)


@pytest.mark.asyncio
async def test_suppression_token_only_callback_does_not_collide_with_scopes(
    monkeypatch: pytest.MonkeyPatch,
):
    from src.config.config import Config

    manager = _make_reload_test_manager(monkeypatch, Config())
    seen: list[tuple[str, object]] = []

    def cb_token_positional_or_kw(suppression_token=None):
        seen.append(("pos_or_kw", suppression_token))

    def cb_token_kw_only(*, suppression_token=None):
        seen.append(("kw_only", suppression_token))

    def cb_scopes_and_token(scopes, suppression_token=None):
        seen.append(("both", (tuple(scopes), suppression_token)))

    assert ConfigManager._callback_accepts_scopes(cb_token_positional_or_kw) is False
    assert ConfigManager._callback_accepts_suppression_token(cb_token_positional_or_kw) is True
    assert ConfigManager._callback_accepts_scopes(cb_token_kw_only) is False
    assert ConfigManager._callback_accepts_suppression_token(cb_token_kw_only) is True
    assert ConfigManager._callback_accepts_scopes(cb_scopes_and_token) is True
    assert ConfigManager._callback_accepts_suppression_token(cb_scopes_and_token) is True

    manager.register_reload_callback(cb_token_positional_or_kw)
    manager.register_reload_callback(cb_token_kw_only)
    manager.register_reload_callback(cb_scopes_and_token)

    assert await manager.reload_config(["bot"], suppression_token="tok-xyz") is True
    assert seen == [
        ("pos_or_kw", "tok-xyz"),
        ("kw_only", "tok-xyz"),
        ("both", (("bot",), "tok-xyz")),
    ]

