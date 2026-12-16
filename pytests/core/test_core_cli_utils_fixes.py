"""覆盖核心命令、Tooling、MainSystem 任务隔离、TOML/图片/存储工具的定向回归测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

import asyncio
import base64
import importlib
import io
import logging
import subprocess
import sys

from PIL import Image as PILImage, ImageOps as PILImageOps
import pytest
import tomlkit

from src.cli.bot_console import BotConsole
from src.common.utils import toml_utils as common_toml_utils
from src.common.utils.toml_utils import BOT_CONFIG_SKIP_PATHS, _update_toml_doc, save_toml_with_format
from src.common.utils.utils_image import ImageUtils
from src.common.utils.utils_message import MessageUtils
from src.core import types as core_types
from src.core.commands import plugin_management, pm_aliases
from src.core.commands.plugin_management import PluginManagementCommand
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolInvocation,
    ToolRegistry,
    ToolSpec,
    filter_tool_arguments,
)
import src.main as main_module
from src.main import MainSystem, run_isolated_task
from src.manager.local_store_manager import LocalStoreManager
from src.plugin_runtime.host.component_registry import ComponentTypes
from src.webui.utils import toml_utils as webui_toml_utils


@pytest.mark.asyncio
async def test_pm_component_list_type_handles_enum_and_case_insensitivity(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_texts: List[str] = []

    async def fake_text(text: str, _stream_id: str) -> bool:
        sent_texts.append(text)
        return True

    toggles: List[tuple[str, str, bool, str]] = []

    def fake_toggle(**kwargs: Any) -> Dict[str, Any]:
        toggles.append((kwargs["name"], kwargs["component_type"], kwargs["enabled"], kwargs["scope"]))
        return {"success": True}

    fake_manager = SimpleNamespace(
        get_all_plugins_info=lambda: {
            "success": True,
            "plugins": {
                "builtin.demo": {
                    "components": [
                        {"name": "ping", "type": ComponentTypes.COMMAND, "enabled": True},
                        {"name": "search", "type": ComponentTypes.TOOL, "enabled": False},
                    ]
                }
            },
        },
        toggle_component_enabled=fake_toggle,
    )
    monkeypatch.setattr(plugin_management, "text_to_stream", fake_text)
    monkeypatch.setattr(plugin_management, "get_plugin_runtime_manager", lambda: fake_manager)

    cmd = PluginManagementCommand()
    await cmd.execute("/pm component list type command", "s-1")
    await cmd.execute("/pm component list type TOOL", "s-1")
    await cmd.execute("/pm component enable global ping COMMAND", "s-1")

    assert sent_texts[0] == "注册的 command 组件: ping (COMMAND)"
    assert sent_texts[1] == "注册的 tool 组件: search (TOOL)"
    assert toggles == [("ping", "command", True, "global")]


def test_filter_tool_arguments_handles_recursive_refs_and_array_pointers() -> None:
    schema: Dict[str, Any] = {
        "$defs": {
            "Filter": {
                "anyOf": [
                    {"type": "object", "properties": {"field": {"type": "string"}}},
                    {"$ref": "#/$defs/Filter"},
                ]
            },
            "Dangling": {"$ref": "#/$defs/Missing"},
            "BadArray": {"$ref": "#/anyOf/bad"},
        },
        "anyOf": [
            {"type": "object", "properties": {"from_array": {"type": "string"}}},
            {"$ref": "#/$defs/Filter"},
            {"$ref": "#/$defs/Dangling"},
            {"$ref": "#/$defs/BadArray"},
            {"$ref": "#/anyOf/0"},
            {"$ref": "#/anyOf/99"},
        ],
    }

    filtered = filter_tool_arguments({"field": "name", "from_array": "ok", "extra": 1}, schema)
    assert filtered == {"field": "name", "from_array": "ok"}


@pytest.mark.asyncio
async def test_tool_registry_resolve_tool_single_pass_and_invoke_isolates_schema_error() -> None:
    class _CountingProvider:
        provider_name = "demo_mcp"
        provider_type = "mcp"

        def __init__(self) -> None:
            self.list_calls = 0
            self.specs = [
                ToolSpec(
                    name="good",
                    provider_name=self.provider_name,
                    provider_type=self.provider_type,
                    parameters_schema={"type": "object", "properties": {"q": {"type": "string"}}},
                    metadata={"server_name": "srv"},
                ),
                ToolSpec(
                    name="blocked_one",
                    provider_name=self.provider_name,
                    provider_type=self.provider_type,
                    metadata={"server_name": "srv"},
                ),
                ToolSpec(
                    name="bad_regex",
                    provider_name=self.provider_name,
                    provider_type=self.provider_type,
                    parameters_schema={"patternProperties": {"[invalid": {"type": "string"}}},
                    metadata={"server_name": "srv"},
                ),
            ]

        async def list_tools(self, context: Optional[ToolAvailabilityContext] = None) -> List[ToolSpec]:
            del context
            self.list_calls += 1
            return list(self.specs)

        async def invoke(
            self, invocation: ToolInvocation, context: Optional[ToolExecutionContext] = None
        ) -> Any:
            del invocation, context
            raise AssertionError("不应进入 invoke")

        async def close(self) -> None:
            return None

    provider = _CountingProvider()
    registry = ToolRegistry(blocked_tools=lambda _ctx: {("demo_mcp", "blocked_one")})
    registry.register_provider(provider)

    spec, is_blocked = await registry.resolve_tool("good")
    assert spec is not None and spec.name == "good" and is_blocked is False
    assert provider.list_calls == 1

    blocked_spec, is_blocked = await registry.resolve_tool("blocked_one")
    assert blocked_spec is None and is_blocked is True
    assert provider.list_calls == 2

    missing_spec, is_blocked = await registry.resolve_tool("nope")
    assert missing_spec is None and is_blocked is False
    assert provider.list_calls == 3

    specs, blocked_names = await registry.list_tools_with_blocked()
    assert [s.name for s in specs] == ["good", "bad_regex"]
    assert blocked_names == {"blocked_one"}
    assert provider.list_calls == 4

    result = await registry.invoke(ToolInvocation(tool_name="bad_regex", arguments={"a": 1}))
    assert result.success is False
    assert "bad_regex" in result.error_message


@pytest.mark.asyncio
async def test_schedule_tasks_isolates_background_exception_and_propagates_cancel(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        await run_isolated_task("failing", AsyncMock(side_effect=RuntimeError("boom"))())
    assert "failing" in caplog.text

    cancelled_task = asyncio.create_task(run_isolated_task("cancel", asyncio.sleep(10)))
    await asyncio.sleep(0)
    cancelled_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_task

    ran: List[str] = []

    async def ok_task(name: str) -> None:
        ran.append(name)

    async def boom_maintenance() -> None:
        ran.append("emoji:fail")
        raise RuntimeError("transient db lock")

    monkeypatch.setattr(main_module, "run_periodic", lambda name, *_a, **_kw: ok_task(name))
    monkeypatch.setattr("src.emoji_system.emoji_manager.emoji_manager.periodic_emoji_maintenance", boom_maintenance)
    monkeypatch.setattr("src.emoji_system.emoji_cache_cleanup.periodic_emoji_cache_cleanup", lambda: ok_task("eclean"))
    monkeypatch.setattr("src.chat.image_system.image_cache_cleanup.periodic_image_cache_cleanup", lambda: ok_task("iclean"))
    monkeypatch.setattr("src.files.service.periodic_file_cleanup", lambda: ok_task("fclean"))
    monkeypatch.setattr("src.learners.jargon_miner.periodically_replay_deferred_learning", lambda: ok_task("jargon"))
    monkeypatch.setattr(
        "src.services.image_path_maintenance_service.should_schedule_image_path_maintenance_background",
        lambda: False,
    )
    monkeypatch.setattr("src.maisaka.display.prompt_preview_logger.PromptPreviewLogger.start", lambda: None)

    system = MainSystem()
    await system.schedule_tasks()
    assert "emoji:fail" in ran
    assert "eclean" in ran and "fclean" in ran


def test_normalize_image_skips_exif_transpose_for_large_images(monkeypatch: pytest.MonkeyPatch) -> None:
    large_buf = io.BytesIO()
    PILImage.new("RGB", (128, 96), (10, 20, 30)).save(large_buf, format="PNG")
    large_b64 = base64.b64encode(large_buf.getvalue()).decode("ascii")

    monkeypatch.setattr(
        PILImageOps,
        "exif_transpose",
        lambda *_a, **_kw: pytest.fail("大图不应调用 exif_transpose"),
    )
    out_b64, out_fmt, resized = ImageUtils.normalize_image_base64_for_model(large_b64, "png")
    assert (out_b64, out_fmt, resized) == (large_b64, "png", False)

    monkeypatch.undo()
    small_buf = io.BytesIO()
    PILImage.new("RGB", (16, 16), (10, 20, 30)).save(small_buf, format="PNG")
    small_b64 = base64.b64encode(small_buf.getvalue()).decode("ascii")
    up_b64, up_fmt, up_resized = ImageUtils.normalize_image_base64_for_model(small_b64, "png")
    assert up_resized is True
    assert up_fmt == "png"
    with PILImage.open(io.BytesIO(base64.b64decode(up_b64))) as img:
        assert img.size == (64, 64)


def test_pm_aliases_cache_uses_tomllib_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))
    pm_aliases._ALIAS_CACHE = None

    read_calls = 0
    real_load = pm_aliases.tomllib.load

    def counting_load(fh: Any) -> Dict[str, Any]:
        nonlocal read_calls
        read_calls += 1
        return real_load(fh)

    monkeypatch.setattr(pm_aliases.tomllib, "load", counting_load)

    assert pm_aliases.resolve_alias("/插件管理 help") == "/pm help"
    assert pm_aliases.resolve_alias("/unknown") == "/unknown"
    assert read_calls == 0

    path = tmp_path / "config" / "commands" / "pm.toml"
    path.parent.mkdir(parents=True)
    path.write_text('[aliases.shortcuts]\n"/快查" = "/pm plugin list"\n', encoding="utf-8")

    assert pm_aliases.resolve_alias("/快查") == "/pm plugin list"
    assert pm_aliases.resolve_alias("/快查") == "/pm plugin list"
    assert read_calls == 1

    path.write_text('[aliases.shortcuts]\n"/快查" = "/pm cmd"\n"/重载" = "/pm plugin reload"\n', encoding="utf-8")
    assert pm_aliases.resolve_alias("/快查") == "/pm cmd"
    assert pm_aliases.resolve_alias("/重载 demo") == "/pm plugin reload demo"
    assert read_calls == 2


def test_pm_aliases_import_does_not_pull_fastapi_or_webui() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, src.core.commands.pm_aliases; "
                "assert 'fastapi' not in sys.modules; "
                "assert not any(m.startswith('src.webui') for m in sys.modules)"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_toml_utils_replace_paths_and_skip_paths(tmp_path: Path) -> None:
    assert webui_toml_utils.save_toml_with_format is common_toml_utils.save_toml_with_format
    assert webui_toml_utils._update_toml_doc is common_toml_utils._update_toml_doc

    toml_path = tmp_path / "config.toml"
    toml_path.write_text(
        """[inner]
version = "1.2.3"

[log]
# 保留注释
library_log_levels = {aiohttp = "WARNING", PIL = "WARNING"}

[plugin.command_permissions."core.pm"]
allow_users = ["qq:1"]

[other]
keep = true

[plugin.command_permissions."extra.cmd"]
allow_users = ["qq:2"]

[api]
version = "v1"
""",
        encoding="utf-8",
    )

    payload = {
        "inner": {"version": "9.9.9"},
        "log": {"library_log_levels": {"aiohttp": "ERROR"}},
        "plugin": {"command_permissions": {"core.pm": {"allow_users": ["qq:9"]}}},
        "api": {"version": "v2"},
    }
    save_toml_with_format(
        payload,
        str(toml_path),
        replace_paths={("log", "library_log_levels"), ("plugin", "command_permissions")},
        skip_paths=BOT_CONFIG_SKIP_PATHS,
    )
    parsed = tomlkit.loads(toml_path.read_text(encoding="utf-8")).unwrap()
    assert parsed["inner"]["version"] == "1.2.3"
    assert parsed["api"]["version"] == "v2"
    assert parsed["log"]["library_log_levels"] == {"aiohttp": "ERROR"}
    assert parsed["plugin"]["command_permissions"] == {"core.pm": {"allow_users": ["qq:9"]}}
    assert parsed["other"]["keep"] is True
    assert "# 保留注释" in toml_path.read_text(encoding="utf-8")

    # 清空 OutOfOrderTableProxy 不会触发 tomlkit IndexError
    doc = tomlkit.parse(toml_path.read_text(encoding="utf-8"))
    _update_toml_doc(
        doc,
        {"plugin": {"command_permissions": {}}},
        replace_paths={("plugin", "command_permissions")},
    )
    assert doc.unwrap()["plugin"]["command_permissions"] == {}


def test_local_store_manager_lazy_instance_root_and_dirty_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    bot_root = tmp_path / "bot_instance"
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(bot_root))

    manager = LocalStoreManager()
    assert not (tmp_path / "data" / "local_store.json").exists()
    assert not (bot_root / "data" / "local_store.json").exists()

    writes = 0
    orig_write = manager._write_store_atomically

    def count_write(file_path: Path, store: dict[str, Any]) -> None:
        nonlocal writes
        writes += 1
        orig_write(file_path, store)

    monkeypatch.setattr(manager, "_write_store_atomically", count_write)
    manager.flush()
    assert writes == 0

    manager["key"] = "val"
    assert writes == 1  # 首次访问创建实例目录文件
    assert Path(manager.file_path) == bot_root / "data" / "local_store.json"
    assert not (tmp_path / "data" / "local_store.json").exists()

    manager.flush()
    manager.flush()
    assert writes == 2  # 仅首次脏刷盘写盘，第二次无脏标记跳过


def test_dead_code_removed_and_bot_console_completions_aligned() -> None:
    assert not hasattr(core_types, "EventType")
    assert not hasattr(MessageUtils, "build_readable_message")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("src.common.utils.utils_person")

    completions = BotConsole.completions()
    assert "/pm cmd" in completions
    assert "/pm cmd help" in completions
    assert "/pm cmd pic" in completions
    assert "/pm plugin unload" not in completions
    assert "/pm component enable local" not in completions
    assert "/pm component disable local" not in completions
