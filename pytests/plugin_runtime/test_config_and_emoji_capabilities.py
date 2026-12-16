"""插件配置默认读取与表情语义匹配回归测试。"""

from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import base64

import pytest

from src.common.data_models.image_data_model import MaiEmoji
from src.emoji_system.emoji_manager import emoji_manager
from src.plugin_runtime.capabilities import data as data_module
from src.plugin_runtime.capabilities.components import RuntimeComponentCapabilityMixin
from src.plugin_runtime.capabilities.core import RuntimeCoreCapabilityMixin
from src.plugin_runtime.capabilities.data import RuntimeDataCapabilityMixin

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_CALLER_PLUGIN_ID = "caller.plugin"
_PLUGIN_CONFIG = {"enabled": True}


def _install_plugin_config_stub(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    queried: List[str] = []

    def fake_get_plugin_config(plugin_name: str) -> Dict[str, Any] | None:
        queried.append(plugin_name)
        if plugin_name != _CALLER_PLUGIN_ID:
            return None
        return dict(_PLUGIN_CONFIG)

    monkeypatch.setattr(
        "src.plugin_runtime.component_query.component_query_service.get_plugin_config",
        fake_get_plugin_config,
    )
    return queried


@pytest.mark.asyncio
async def test_cap_config_get_plugin_defaults_to_caller_when_none_or_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queried = _install_plugin_config_stub(monkeypatch)
    manager = RuntimeCoreCapabilityMixin()

    for args in ({"plugin_name": None}, {"plugin_name": ""}, {}):
        queried.clear()
        result = await manager._cap_config_get_plugin(_CALLER_PLUGIN_ID, "config.get_plugin", args)
        assert queried == [_CALLER_PLUGIN_ID]
        assert "None" not in queried
        assert result == {"success": True, "value": _PLUGIN_CONFIG}


@pytest.mark.asyncio
async def test_cap_config_get_all_defaults_to_caller_when_none(monkeypatch: pytest.MonkeyPatch) -> None:
    queried = _install_plugin_config_stub(monkeypatch)
    manager = RuntimeCoreCapabilityMixin()

    for args in ({"plugin_name": None}, {"plugin_name": ""}, {}):
        queried.clear()
        result = await manager._cap_config_get_all(_CALLER_PLUGIN_ID, "config.get_all", args)
        assert queried == [_CALLER_PLUGIN_ID]
        assert "None" not in queried
        assert result == {"success": True, "value": _PLUGIN_CONFIG}


@pytest.mark.asyncio
async def test_cap_emoji_get_by_description_uses_semantic_match_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "happy.png"
    image_path.write_bytes(_PNG_BYTES)
    emoji = MaiEmoji(image_path)
    emoji.description = "开心,比耶"
    emoji.file_hash = "hash-happy"
    match_calls: List[tuple[str, str, str]] = []
    hash_calls: List[str] = []
    distance_calls: List[str] = []

    async def fake_match(emotion: str, session_id: str, *, content: str = "") -> str:
        match_calls.append((emotion, session_id, content))
        return "hash-happy"

    def fake_get_by_hash(emoji_hash: str) -> MaiEmoji:
        hash_calls.append(emoji_hash)
        return emoji

    async def fake_get_for_emotion(emotion_label: str) -> None:
        distance_calls.append(emotion_label)
        return None

    monkeypatch.setattr("src.emoji_system.semantic_match.match_emoji_description", fake_match)
    monkeypatch.setattr(emoji_manager, "get_emoji_by_hash", fake_get_by_hash)
    monkeypatch.setattr(emoji_manager, "get_emoji_for_emotion", fake_get_for_emotion)
    monkeypatch.setattr(
        "src.common.utils.image_path.resolve_stored_image_path",
        lambda stored_path: Path(stored_path),
    )
    manager = RuntimeDataCapabilityMixin()
    expected = {
        "success": True,
        "emoji": {
            "base64": base64.b64encode(_PNG_BYTES).decode("utf-8"),
            "description": "开心,比耶",
            "emotion": "开心",
        },
    }

    by_axes = await manager._cap_emoji_get_by_description(
        "emoji.plugin",
        "emoji.get_by_description",
        {"emotion": "开心", "content": "比耶"},
    )
    by_description = await manager._cap_emoji_get_by_description(
        "emoji.plugin",
        "emoji.get_by_description",
        {"description": "开心"},
    )

    assert by_axes == expected
    assert by_description == expected
    assert match_calls == [("开心", "", "比耶"), ("开心", "", "")]
    assert hash_calls == ["hash-happy", "hash-happy"]
    assert distance_calls == []


@pytest.mark.asyncio
async def test_get_emoji_for_emotion_returns_none_when_all_similarities_zero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "unrelated.png"
    image_path.write_bytes(_PNG_BYTES)
    worried = MaiEmoji(image_path)
    worried.file_hash = "hash-worried"
    worried.description = "担忧"
    emoji_manager._cache_normalized_emotions(worried)
    wronged = MaiEmoji(image_path)
    wronged.file_hash = "hash-wronged"
    wronged.description = "委屈"
    emoji_manager._cache_normalized_emotions(wronged)
    monkeypatch.setattr(
        emoji_manager,
        "_emoji_by_hash",
        {worried.file_hash: worried, wronged.file_hash: wronged},
    )

    result = await emoji_manager.get_emoji_for_emotion("开心")

    assert result is None


@pytest.mark.asyncio
async def test_cap_emoji_register_unlinks_temp_file_on_non_registered_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    created_paths: List[Path] = []
    counter = 0

    def next_temp_path() -> Path:
        nonlocal counter
        counter += 1
        path = tmp_path / f"temp_{counter}.png"
        created_paths.append(path)
        return path

    monkeypatch.setattr(RuntimeDataCapabilityMixin, "_build_emoji_temp_path", staticmethod(next_temp_path))
    monkeypatch.setattr("src.common.utils.utils_image.ImageUtils.base64_to_image", lambda _b64, path: bool(Path(path).write_bytes(_PNG_BYTES)))
    manager = RuntimeDataCapabilityMixin()
    b64 = base64.b64encode(_PNG_BYTES).decode("ascii")

    for outcome in ("failed", "skipped"):
        monkeypatch.setattr(emoji_manager, "register_emoji_by_filename", AsyncMock(return_value=outcome))
        resp = await manager._cap_emoji_register("emoji.plugin", "emoji.register", {"emoji_base64": b64})
        assert resp["success"] is (outcome == "skipped")
        assert not created_paths[-1].exists()

    monkeypatch.setattr(emoji_manager, "register_emoji_by_filename", AsyncMock(side_effect=RuntimeError("db down")))
    err_resp = await manager._cap_emoji_register("emoji.plugin", "emoji.register", {"emoji_base64": b64})
    assert err_resp["success"] is False
    assert not created_paths[-1].exists()


@pytest.mark.asyncio
async def test_cap_emoji_get_all_respects_frame_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    emojis: List[MaiEmoji] = []
    for idx in range(3):
        p = tmp_path / f"e_{idx}.png"
        p.write_bytes(_PNG_BYTES)
        emoji = MaiEmoji(p)
        emoji.file_hash = f"hash-{idx}"
        emoji.description = "开心"
        emojis.append(emoji)

    monkeypatch.setattr(emoji_manager, "_emoji_by_hash", {e.file_hash: e for e in emojis})
    monkeypatch.setattr(
        "src.common.utils.image_path.resolve_stored_image_path",
        lambda stored_path: Path(stored_path),
    )
    monkeypatch.setattr(data_module, "_EMOJI_GET_ALL_FRAME_BUDGET_BYTES", 520)

    manager = RuntimeDataCapabilityMixin()
    result = await manager._cap_emoji_get_all("emoji.plugin", "emoji.get_all", {"include_bytes": True})
    assert result["success"] is True
    assert result.get("truncated") is True
    assert len(result["emojis"]) < 3


@pytest.mark.asyncio
async def test_update_plugin_config_value_delegates_to_apply_plugin_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    plugin_dir = tmp_path / "demo"
    plugin_dir.mkdir()
    config_path = plugin_dir / "config.toml"
    config_path.write_text('[plugin]\nenabled = true\nname = "old"\n', encoding="utf-8")

    applied_calls: List[str] = []

    class _Manager(RuntimeComponentCapabilityMixin):
        def _get_supervisor_for_plugin(self, plugin_id: str) -> Any:
            return object()

        def _get_plugin_path_for_supervisor(self, _sv: Any, _pid: str, _cache: Any = None) -> Path:
            return plugin_dir

        @staticmethod
        def _resolve_plugin_config_path(_pid: str, path: Path) -> Path:
            return path / "config.toml"

        async def validate_plugin_config(self, _pid: str, config_data: Dict[str, Any]) -> Dict[str, Any]:
            return config_data

        async def apply_plugin_config(self, plugin_id: str, write_config=None) -> str:
            applied_calls.append(plugin_id)
            if write_config is not None:
                await write_config()
            return "success"

    manager = _Manager()
    result = await manager.update_plugin_config_value("test.demo", "plugin.name", "new")
    assert result == {"success": True, "plugin_name": "test.demo", "key": "plugin.name", "hot_updated": True}
    assert applied_calls == ["test.demo"]
    assert 'name = "new"' in config_path.read_text(encoding="utf-8")
