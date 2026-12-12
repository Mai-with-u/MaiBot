from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.cli import bot_console as bot_console_module
from src.cli.bot_console import BotConsole
from src.host import console as host_console_module
from src.host.console import HostConsole
from src.host.supervisor import BotSupervisor


class NoConsoleScreenBufferError(Exception):
    """模拟 Windows 无原生控制台屏幕缓冲区时 prompt_toolkit 抛出的异常。"""


def _write_enabled_bot_config(bot_dir: Path) -> None:
    config_dir = bot_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "bot_config.toml").write_text("[debug]\nenable_console_input = true\n", encoding="utf-8")


@pytest.mark.asyncio
async def test_host_console_disables_input_gracefully_when_windows_console_missing_on_init(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_enabled_bot_config(tmp_path)
    supervisor = SimpleNamespace(
        statuses=AsyncMock(
            return_value=[
                {
                    "bot_id": "bot-1",
                    "name": "Mai",
                    "status": "running",
                    "initialization": "initialized",
                    "directory": str(tmp_path),
                }
            ]
        )
    )
    stopping = asyncio.Event()
    monkeypatch.setattr(host_console_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(
        host_console_module,
        "PromptSession",
        Mock(side_effect=NoConsoleScreenBufferError("No Windows console found. Are you running cmd.exe?")),
    )

    host_console = HostConsole(cast(BotSupervisor, supervisor), stopping)
    await host_console.run()

    assert not stopping.is_set()
    err = capsys.readouterr().err
    assert "未检测到可用的 Windows 控制台缓冲区" in err


@pytest.mark.asyncio
async def test_host_console_disables_input_gracefully_when_windows_console_missing_on_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_enabled_bot_config(tmp_path)
    supervisor = SimpleNamespace(
        statuses=AsyncMock(
            return_value=[
                {
                    "bot_id": "bot-1",
                    "name": "Mai",
                    "status": "running",
                    "initialization": "initialized",
                    "directory": str(tmp_path),
                }
            ]
        )
    )
    stopping = asyncio.Event()
    fake_session = SimpleNamespace(
        default_buffer=SimpleNamespace(text=""),
        app=SimpleNamespace(invalidate=Mock()),
        prompt_async=AsyncMock(side_effect=NoConsoleScreenBufferError("No Windows console found.")),
    )
    monkeypatch.setattr(host_console_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(host_console_module, "patch_stdout", lambda **_kw: nullcontext())
    monkeypatch.setattr(host_console_module, "PromptSession", Mock(return_value=fake_session))

    host_console = HostConsole(cast(BotSupervisor, supervisor), stopping)
    await host_console.run()

    assert not stopping.is_set()
    err = capsys.readouterr().err
    assert "未检测到可用的 Windows 控制台缓冲区" in err


@pytest.mark.asyncio
async def test_host_console_reraises_unrelated_prompt_session_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_enabled_bot_config(tmp_path)
    supervisor = SimpleNamespace(
        statuses=AsyncMock(
            return_value=[
                {
                    "bot_id": "bot-1",
                    "name": "Mai",
                    "status": "running",
                    "initialization": "initialized",
                    "directory": str(tmp_path),
                }
            ]
        )
    )
    monkeypatch.setattr(host_console_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(host_console_module, "PromptSession", Mock(side_effect=RuntimeError("unexpected failure")))

    host_console = HostConsole(cast(BotSupervisor, supervisor), asyncio.Event())
    with pytest.raises(RuntimeError, match="unexpected failure"):
        await host_console.run()


@pytest.mark.asyncio
async def test_bot_console_skips_non_tty_and_handles_missing_windows_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot_console = BotConsole()
    start_mock = AsyncMock()
    close_mock = AsyncMock()
    monkeypatch.setattr(bot_console, "start", start_mock)
    monkeypatch.setattr(bot_console, "close", close_mock)

    # Non-TTY stdin returns immediately without initializing PromptSession.
    prompt_ctor = Mock(side_effect=AssertionError("non-TTY should not instantiate PromptSession"))
    monkeypatch.setattr(bot_console_module.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    monkeypatch.setattr(bot_console_module, "PromptSession", prompt_ctor)
    await bot_console.run()
    prompt_ctor.assert_not_called()
    start_mock.assert_not_awaited()

    # TTY stdin without Win32 console screen buffer degrades cleanly on init.
    monkeypatch.setattr(bot_console_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(
        bot_console_module,
        "PromptSession",
        Mock(side_effect=NoConsoleScreenBufferError("No Windows console found.")),
    )
    await bot_console.run()
    start_mock.assert_not_awaited()
    close_mock.assert_not_awaited()

    # TTY stdin raising NoConsoleScreenBufferError during prompt_async closes output driver cleanly.
    fake_prompt = SimpleNamespace(
        prompt_async=AsyncMock(side_effect=NoConsoleScreenBufferError("No Windows console found."))
    )
    monkeypatch.setattr(bot_console_module, "patch_stdout", lambda **_kw: nullcontext())
    monkeypatch.setattr(bot_console_module, "PromptSession", Mock(return_value=fake_prompt))
    monkeypatch.setattr(bot_console, "_show_banner", Mock())
    await bot_console.run()
    start_mock.assert_awaited_once()
    close_mock.assert_awaited_once()
