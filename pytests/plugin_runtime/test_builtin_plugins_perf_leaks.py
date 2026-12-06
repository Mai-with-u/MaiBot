"""内置插件热路径：同音词查询、Telegram 连接、非 TG Hook 与 Runner 状态上限。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, cast
from unittest.mock import AsyncMock, Mock

from maibot_sdk.context import PluginContext

import signal
import sqlite3
import time

import pytest

from src.plugin_runtime.protocol.envelope import Envelope, MessageType
from src.plugin_runtime.runner.plugin_loader import PluginLoader
from src.plugin_runtime.runner.runner_main import PluginRunner
from src.plugins.built_in.chinese_typo.typo_generator import ChineseTypoGenerator
from src.plugins.built_in.telegram_adapter.api import TelegramClient
from src.plugins.built_in.telegram_adapter.plugin import TelegramAdapterPlugin
from src.plugins.built_in.telegram_adapter.storage import AdapterStore


def test_chinese_typo_homophones_stay_under_50ms() -> None:
    generator = ChineseTypoGenerator()
    words = ("不可思议", "人工智能助手", "丰富多彩")

    def _expire(_signum: int, _frame: object) -> None:
        raise TimeoutError("同音词查询超过 2 秒")

    signal.signal(signal.SIGALRM, _expire)
    signal.setitimer(signal.ITIMER_REAL, 2.0)
    try:
        started = time.perf_counter()
        results = {word: generator._get_word_homophones(word) for word in words}
        elapsed = time.perf_counter() - started
    except TimeoutError:
        pytest.fail("4 字/5 字以上同音词查询超过 2 秒，仍在做笛卡尔积")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)

    assert elapsed < 0.05, elapsed
    for word, homophones in results.items():
        assert isinstance(homophones, list)
        assert word not in homophones
        origin = ChineseTypoGenerator._get_word_pinyin(word)
        for candidate in homophones:
            assert ChineseTypoGenerator._get_word_pinyin(candidate) == origin
    assert "丰富多采" in results["丰富多彩"]


def test_telegram_store_reuses_one_connection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    connections: List[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def _connect(path: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = real_connect(path, *args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(
        "src.plugins.built_in.telegram_adapter.storage.sqlite3.connect",
        _connect,
    )
    store = AdapterStore(tmp_path / "telegram.sqlite3")
    store._initialize()
    for index in range(100):
        message_id = str(index)
        store._save_message_group("bot", message_id, {"group_id": "g", "group_name": "群"})
        loaded = store._message_group("bot", message_id)
        assert loaded is not None and loaded["group_id"] == "g"
        store._save_offset("bot", index)
        assert store._offset("bot") == index
    assert len(connections) == 1
    assert store._db is connections[0]
    connection = connections[0]
    store.close()
    assert store._db is None
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")


@pytest.mark.asyncio
async def test_non_telegram_reply_hook_skips_stream_query() -> None:
    plugin = TelegramAdapterPlugin()
    plugin._ready = True
    plugin._client = cast(Optional[TelegramClient], object())
    plugin._account_id = "bot"
    streams = AsyncMock(return_value=[])
    plugin._set_context(cast(PluginContext, SimpleNamespace(
        logger=Mock(),
        chat=SimpleNamespace(get_all_streams=streams),
        paths=SimpleNamespace(data_dir=Path("/tmp")),
    )))
    assert (await plugin.on_reply_generation(session_id="qq-session", platform="qq"))["action"] == "continue"
    assert (await plugin.on_reply_generation(session_id="webui-private"))["action"] == "continue"
    streams.assert_not_awaited()


class _PetButtonProvider:
    desktop_pet_buttons = [{"id": "volume", "label": "音量", "icon": "volume"}]

    async def get_desktop_pet_button_states(self) -> Dict[str, Dict[str, object]]:
        return {"volume": {"visible": True, "disabled": False, "text": "1%"}}

    async def on_desktop_pet_button_click(self, button_id: str) -> None:
        del button_id


def _button_request(button_id: Optional[str] = "volume") -> Envelope:
    return Envelope(
        request_id=1,
        message_type=MessageType.REQUEST,
        plugin_id="test.pet",
        method="plugin.desktop_pet_buttons",
        payload={"button_id": button_id},
        timeout_ms=10000,
    )


@pytest.mark.asyncio
async def test_runner_skips_debug_log_and_drops_button_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    debug_file = tmp_path / "logs" / "runner_rpc_debug.jsonl"
    monkeypatch.delenv("MAIBOT_RUNNER_RPC_DEBUG", raising=False)
    monkeypatch.setattr(PluginRunner, "_debug_file_path", staticmethod(lambda: debug_file))
    runner = PluginRunner("unused", "test", [])
    envelope = Envelope(
        request_id=7,
        message_type=MessageType.REQUEST,
        method="plugin.health",
        payload={},
        timeout_ms=1000,
    )
    for _ in range(3):
        response = await runner._handle_health(envelope)
        assert response.error is None
    assert not debug_file.exists()

    provider = _PetButtonProvider()
    meta = SimpleNamespace(instance=provider, config_error="")
    runner._loader = cast(
        PluginLoader, SimpleNamespace(get_plugin=lambda plugin_id: meta if plugin_id == "test.pet" else None),
    )
    ghost = await runner._handle_desktop_pet_buttons(_button_request("ghost"))
    assert ghost.error
    assert ("test.pet", "ghost") not in runner._desktop_pet_button_locks
    clicked = await runner._handle_desktop_pet_buttons(_button_request("volume"))
    assert clicked.error is None
    assert ("test.pet", "volume") in runner._desktop_pet_button_locks
    await runner._unregister_plugin("test.pet", reason="button_removed")
    assert ("test.pet", "volume") not in runner._desktop_pet_button_locks
