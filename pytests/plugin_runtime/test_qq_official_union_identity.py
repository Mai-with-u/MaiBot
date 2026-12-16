from contextlib import suppress
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, cast
from unittest.mock import AsyncMock, Mock

from maibot_sdk.context import PluginContext

import asyncio
import json
import time

import pytest
import pytest_asyncio

from src.plugins.built_in.qq_official_adapter import plugin as qq_plugin
from src.plugins.built_in.qq_official_adapter.codec import decode_message
from src.plugins.built_in.qq_official_adapter.identity_sync import UserProfile, text_fingerprint
from src.plugins.built_in.qq_official_adapter.plugin import QQOfficialAdapterPlugin
from src.plugins.built_in.qq_official_adapter.settings import AdapterSettings, GroupTarget, UserTarget
from src.plugins.built_in.qq_official_adapter.union_identity import UNION_IDENTITIES_FILE, UnionIdentities


def _settings(plugin: QQOfficialAdapterPlugin) -> AdapterSettings:
    config = plugin.config
    assert isinstance(config, AdapterSettings)
    return config


def _ctx(plugin: QQOfficialAdapterPlugin) -> SimpleNamespace:
    return cast(SimpleNamespace, plugin.ctx)


def _api_post(plugin: QQOfficialAdapterPlugin) -> AsyncMock:
    return cast(AsyncMock, plugin._api_post)


def _claim(plugin: QQOfficialAdapterPlugin) -> AsyncMock:
    return cast(AsyncMock, plugin._claim_passive_fields)


def _posted(plugin: QQOfficialAdapterPlugin) -> Any:
    call = _api_post(plugin).call_args
    assert call is not None
    return call


@pytest_asyncio.fixture
async def adapter(tmp_path: Path) -> AsyncIterator[QQOfficialAdapterPlugin]:
    plugin = QQOfficialAdapterPlugin()
    plugin._plugin_config_instance = AdapterSettings()
    _settings(plugin).qq_official.enable_mapping = True
    _settings(plugin).qq_official.app_id = "app"
    _settings(plugin).qq_official.unified_account_id = "999"
    plugin._unified_account_id = "999"
    plugin._account_id = "bot"
    plugin._id_map = {"group": {"group-a": "123", "group-b": "124"}, "user": {}}
    plugin._set_context(cast(PluginContext, SimpleNamespace(
        logger=Mock(), paths=SimpleNamespace(data_dir=tmp_path),
        gateway=SimpleNamespace(route_message=AsyncMock(return_value=True)), api=SimpleNamespace(call=AsyncMock()),
    )))
    plugin._build_attachments = AsyncMock(return_value=([], [], False, False))
    plugin._get_group_name = AsyncMock(return_value="测试群")
    plugin._api_post = AsyncMock(return_value={"id": "sent"})
    plugin._claim_passive_fields = AsyncMock(return_value={"msg_id": "incoming", "msg_seq": 1})
    plugin._union_identities = UnionIdentities().updated("app", "group-a", "member-a", "union-user")
    plugin._ready = True
    plugin._inbound_ready.set()
    try:
        yield plugin
    finally:
        task = plugin._union_persist_task
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def incoming(group: bool = True, **author: Any) -> Dict[str, Any]:
    return {"id": "incoming", "timestamp": "2026-11-16T20:00:00+08:00", "content": "这是一条足够长且有不同字符的正文",
            "group_openid": "group-a", "author": {
                "member_openid" if group else "user_openid": "member-a" if group else "private-openid",
                "union_openid": "union-user", "username": "官方昵称", **author,
            }}


@pytest.mark.asyncio
async def test_identity_persistence_and_scene_specific_routes(adapter: QQOfficialAdapterPlugin) -> None:
    adapter._id_map["user"]["member-a"] = "456"
    await adapter._receive_message("GROUP_MESSAGE_CREATE", incoming(), account_id="bot", bot_name="麦麦")
    info = _ctx(adapter).gateway.route_message.call_args.kwargs["message"]["message_info"]
    assert info["user_info"]["user_id"] == "456"
    assert info["additional_config"]["qq_official_user_openid"] == "member-a"
    assert adapter._group_user_map("group-a") == {"member-a": "456"}
    assert adapter._resolve_member_openid("union-user", None, "group-a") == "member-a"
    assert adapter._resolve_member_openid("union-user", None, "group-b") == ""
    assert adapter._resolve_user_openid("union-user") == ""
    assert adapter._resolve_user_openid("member-a") == ""
    await adapter._receive_message("C2C_MESSAGE_CREATE", incoming(False), account_id="bot", bot_name="麦麦")
    assert adapter._resolve_user_openid("union-user") == "private-openid"
    assert adapter._resolve_user_openid("456") == "private-openid"
    assert adapter._resolve_user_openid("member-a") == "private-openid"
    assert adapter._resolve_member_openid("union-user", None, "group-a") == "member-a"
    assert adapter._resolve_member_openid("private-openid", None, "group-a") == "member-a"
    await adapter._await_union_persist()
    restored = UnionIdentities.load(_ctx(adapter).paths.data_dir / UNION_IDENTITIES_FILE)
    assert restored.reverse_map("app", "group-a") == {"union-user": "member-a"}
    assert restored.reverse_map("app") == {"union-user": "private-openid"}
    assert {row["source"] for row in restored.relations()} == {"member-a", "private-openid", "456"}
    _settings(adapter).qq_official.app_id = "another-app"
    assert adapter._group_user_map("group-a") == {"member-a": "456"}


@pytest.mark.asyncio
async def test_private_reply_claims_union_window_and_sends_c2c_openid(adapter: QQOfficialAdapterPlugin) -> None:
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    outbound = {"message_info": {"group_info": None, "additional_config": {"platform_io_target_user_id": "union-user"}},
                "raw_message": [{"type": "text", "data": "回复正文"}], "reply_to": "incoming"}
    assert (await adapter.handle_qq_official_gateway(outbound))["success"] is False
    _api_post(adapter).assert_not_awaited()
    await adapter._record_union_identity("", "private-openid", "union-user")
    result = await adapter.handle_qq_official_gateway(outbound)
    assert result["success"] is True
    _claim(adapter).assert_awaited_with("private", "private-openid", "incoming")
    assert _posted(adapter).args[0] == "/v2/users/private-openid/messages"


@pytest.mark.asyncio
async def test_group_mentions_and_management_keep_legacy_qq_protection(adapter: QQOfficialAdapterPlugin) -> None:
    adapter._id_map["user"]["member-a"] = "456"
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    await adapter._record_union_identity("group-b", "member-b", "union-user")
    _settings(adapter).mute.admin_users = cast(List[UserTarget], ["456"])
    assert (await adapter.api_set_group_ban("123", "union-user", 60))["success"] is False
    _api_post(adapter).assert_not_awaited()
    _settings(adapter).mute.admin_users = []
    assert (await adapter.api_set_group_ban("124", "union-user", 60))["success"] is True
    assert _posted(adapter).args[1]["members"][0]["member_openid"] == "member-b"
    message = {"message_info": {"group_info": {"group_id": "123"}, "additional_config": {}},
               "raw_message": [{"type": "at", "data": {"target_user_id": "union-user"}}, {"type": "text", "data": "你好"}],
               "reply_to": "incoming"}
    assert (await adapter.handle_qq_official_gateway(message))["success"] is True
    assert 'id="member-a"' in _posted(adapter).args[1]["markdown"]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enable_mapping", [False, True])
async def test_silent_sync_associates_qq_without_replacing_union(
    adapter: QQOfficialAdapterPlugin, monkeypatch: pytest.MonkeyPatch, enable_mapping: bool,
) -> None:
    _settings(adapter).qq_official.enable_mapping = enable_mapping
    base = datetime.fromisoformat(incoming()["timestamp"]).timestamp()
    clock = {"monotonic": 200.0}
    monkeypatch.setattr("time.time", lambda: base + 10)
    monkeypatch.setattr("time.monotonic", lambda: clock["monotonic"])
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    scope = adapter._identity_scope("group-a", "member-a")
    remote = []
    for index in range(3):
        message = {"message_id": f"message-{index}", "timestamp": base + index,
                   "raw_message": [{"type": "text", "data": f"这是第 {index} 条用于匹配的不同内容消息"}]}
        adapter._identity_sync.observe(scope, message)
        remote.append({"key": f"remote-{index}", "account_id": "999", "group_id": "123", "user_id": "456",
                       "timestamp": base + index, "fingerprint": text_fingerprint(message["raw_message"]),
                       "nickname": "SL昵称", "cardname": "SL名片"})
    clock["monotonic"] += 6
    _ctx(adapter).api.call.return_value = {"protocol": 1, "observations": remote}
    await adapter._sync_identities_once()
    profile = adapter._identity_sync.get_profile(scope)
    assert profile is not None and profile.user_id == "456"
    assert adapter._group_user_map("group-a").get("member-a", "member-a") == ("456" if enable_mapping else "member-a")
    assert adapter._union_identities.legacy_qq_ids("app", "union-user") == ["456"]
    data = incoming()
    del data["author"]["username"]
    await adapter._receive_message("GROUP_MESSAGE_CREATE", data, account_id="bot", bot_name="麦麦")
    info = _ctx(adapter).gateway.route_message.call_args.kwargs["message"]["message_info"]
    assert info["user_info"] == {"user_id": "456" if enable_mapping else "member-a", "user_nickname": "SL昵称", "user_cardname": "SL名片"}
    expected_group = "123" if enable_mapping else "group-a"
    assert info["group_info"]["group_id"] == expected_group
    assert info["additional_config"]["platform_io_target_group_id"] == expected_group


def test_conflicting_raw_identity_is_not_overwritten(tmp_path: Path) -> None:
    identities = UnionIdentities().updated("app", "group", "raw", "union-a", qq_id="456", qq_source="manual")
    identities = identities.updated("app", "other-group", "other-raw", "union-b", qq_id="456", qq_source="manual")
    identities.save(tmp_path / "identities.json")
    assert all(row["conflict"] for row in identities.relations() if row["source"] == "456")
    with pytest.raises(ValueError, match="冲突"):
        identities.updated("app", "group", "raw", "union-b")
    assert UnionIdentities.load(tmp_path / "identities.json").user_map("app", "group") == {"raw": "union-a"}


@pytest.mark.asyncio
async def test_manual_qq_disagreement_does_not_use_wrong_silent_profile(adapter: QQOfficialAdapterPlugin) -> None:
    adapter._id_map["user"]["member-a"] = "456"
    scope = adapter._identity_scope("group-a", "member-a")
    adapter._identity_sync.profiles[scope] = UserProfile(scope, "789", "另一个用户", "不应采用的名片", time.time(), time.time())
    data = incoming()
    del data["author"]["username"]
    await adapter._receive_message("GROUP_MESSAGE_CREATE", data, account_id="bot", bot_name="麦麦")
    user = _ctx(adapter).gateway.route_message.call_args.kwargs["message"]["message_info"]["user_info"]
    assert user == {"user_id": "456", "user_nickname": "456"}
    assert adapter._union_identities.legacy_qq_ids("app", "union-user") == ["456"]


def test_one_union_with_different_qq_numbers_is_a_migration_conflict() -> None:
    identities = UnionIdentities().updated("app", "a", "raw-a", "union", qq_id="456", qq_source="manual")
    identities = identities.updated("app", "b", "raw-b", "union", qq_id="789", qq_source="silent")
    assert {row["source"] for row in identities.relations() if row["conflict"]} == {"456", "789"}


@pytest.mark.asyncio
@pytest.mark.parametrize("enable_mapping", [False, True])
async def test_observed_union_never_switches_existing_qq_or_openid(adapter: QQOfficialAdapterPlugin, enable_mapping: bool) -> None:
    adapter._union_identities = UnionIdentities()
    _settings(adapter).qq_official.enable_mapping = enable_mapping
    adapter._id_map["user"]["member-a"] = "456"
    await adapter._receive_message("GROUP_MESSAGE_CREATE", incoming(), account_id="bot", bot_name="麦麦")
    message = _ctx(adapter).gateway.route_message.call_args.kwargs["message"]
    assert message["message_info"]["user_info"]["user_id"] == ("456" if enable_mapping else "member-a")
    await adapter._receive_message("C2C_MESSAGE_CREATE", incoming(False), account_id="bot", bot_name="麦麦")
    message = _ctx(adapter).gateway.route_message.call_args.kwargs["message"]
    assert message["message_info"]["user_info"]["user_id"] == "private-openid"
    assert adapter._id_map["user"] == {"member-a": "456"}


@pytest.mark.parametrize("union", [None, "", " ", "union-user"])
def test_legacy_decoder_preserves_qq_mapping_without_requiring_union(union: Any) -> None:
    message, _, _ = decode_message("GROUP_MESSAGE_CREATE", incoming(union_openid=union), "bot",
                                   id_map={"user": {"member-a": "456"}})
    assert message["message_info"]["user_info"]["user_id"] == "456"


@pytest.mark.asyncio
async def test_late_silent_conflict_revokes_qq_evidence_but_preserves_union(adapter: QQOfficialAdapterPlugin) -> None:
    scope = adapter._identity_scope("group-a", "member-a")
    profile = UserProfile(scope, "456", "昵称", "名片", time.time(), time.time())
    adapter._identity_sync.profiles[scope] = profile
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    assert adapter._union_identities.legacy_qq_ids("app", "union-user") == ["456"]
    profile.conflict = True
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    assert adapter._union_identities.legacy_qq_ids("app", "union-user") == []
    assert adapter._group_user_map("group-a").get("member-a", "member-a") == "member-a"


@pytest.mark.asyncio
@pytest.mark.parametrize("protected_id,blocked", [("456", False), ("union-user", False), ("member-a", True)])
async def test_openid_mode_protection_only_matches_openid(
    adapter: QQOfficialAdapterPlugin, protected_id: str, blocked: bool,
) -> None:
    _settings(adapter).qq_official.enable_mapping = False
    adapter._id_map["user"]["member-a"] = "456"
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    # 即使操作参数来自旧 QQ 号身份，也只能使用解析出的 OpenID 匹配保护名单。
    assert adapter._member_identity_ids("group-a", "member-a", "456") == {"member-a"}
    _settings(adapter).mute.admin_users = cast(List[UserTarget], [protected_id])
    result = await adapter.api_set_group_ban("123", "member-a", 60)
    assert result["success"] is not blocked
    if blocked:
        _api_post(adapter).assert_not_awaited()
    else:
        _api_post(adapter).assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,deleted", [("group", "group-a"), ("user", "member-a")])
async def test_delete_binding_clears_persisted_related_identities(
    adapter: QQOfficialAdapterPlugin, kind: str, deleted: str,
) -> None:
    adapter._stop = AsyncMock()
    adapter._id_map["user"] = {"member-a": "456", "keep": "789"}
    scope = adapter._identity_scope("group-a", "member-a")
    adapter._identity_sync.profiles[scope] = UserProfile(scope, "456", "昵称", "名片", time.time(), time.time())
    await adapter._record_union_identity("group-a", "member-a", "union-user")
    await adapter.webui_delete_bindings(kind, json.dumps([deleted]))
    adapter._stop.assert_awaited_once()
    assert deleted not in adapter._id_map[kind]
    assert adapter._id_map["user"]["keep"] == "789"
    assert scope not in adapter._identity_sync.profiles
    assert not adapter._union_identities.bindings
    restored = UnionIdentities.load(_ctx(adapter).paths.data_dir / UNION_IDENTITIES_FILE)
    assert not restored.bindings
    assert json.loads((_ctx(adapter).paths.data_dir / "auto_user_profiles.json").read_text(encoding="utf-8")) == []
    stored = json.loads((_ctx(adapter).paths.data_dir / "id_map.json").read_text(encoding="utf-8"))
    assert deleted not in stored[kind]
    assert not (_ctx(adapter).paths.data_dir / "binding_delete_pending.json").exists()

@pytest.mark.asyncio
@pytest.mark.parametrize("managed,limit", [(False, 5), (True, 50)])
async def test_group_and_private_replies_share_original_window(
    adapter: QQOfficialAdapterPlugin, managed: bool, limit: int
) -> None:
    del adapter._claim_passive_fields  # 使用真实凭证分配逻辑。
    if managed:
        _settings(adapter).qq_official.developer_admin_groups = [GroupTarget(id="123")]
    await adapter._record_union_identity("", "private-openid", "union-user")
    event = incoming()
    event["timestamp"] = datetime.fromtimestamp(time.time() - 3500).astimezone().isoformat()
    await adapter._receive_message("GROUP_MESSAGE_CREATE", event, account_id="bot", bot_name="麦麦")
    source = dict(_ctx(adapter).gateway.route_message.call_args.kwargs["message"], session_id="stream")
    _ctx(adapter).message = SimpleNamespace(get_by_id=AsyncMock(return_value=source))
    group_result = await adapter.handle_qq_official_gateway({
        "message_info": {"group_info": {"group_id": "123"}},
        "raw_message": [{"type": "text", "data": "群内回复"}], "reply_to": "incoming",
    })
    assert group_result["success"]
    assert _posted(adapter).args[1]["msg_seq"] == 1
    results = await asyncio.gather(*(
        adapter._claim_passive_fields("group", "group-a", "incoming")
        for _ in range(limit)
    ))
    claimed = [item for item in results if item]
    assert len(claimed) == limit - 1
    assert sorted(item["msg_seq"] for item in claimed) == list(range(2, limit + 1))
    assert all(item["msg_id"] == "incoming" for item in claimed)


@pytest.mark.asyncio
async def test_private_group_reply_requires_current_stream_and_live_credential(adapter: QQOfficialAdapterPlugin) -> None:
    del adapter._claim_passive_fields
    event = incoming()
    event["timestamp"] = datetime.fromtimestamp(time.time() - 3601).astimezone().isoformat()
    await adapter._receive_message("GROUP_MESSAGE_CREATE", event, account_id="bot", bot_name="麦麦")
    for group_openid in ("group-a", "group-b"):
        assert await adapter._claim_passive_fields("group", group_openid, "incoming") == {}
    _api_post(adapter).assert_not_awaited()


@pytest.mark.asyncio
async def test_union_persist_returns_immediately_and_flushes_on_event(
    adapter: QQOfficialAdapterPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qq_plugin, "UNION_SAVE_DEBOUNCE_SEC", 10.0)
    monkeypatch.setattr("time.monotonic", lambda: 100.0)
    started = time.perf_counter()
    await adapter._record_union_identity("", "private-openid", "union-user")
    elapsed = time.perf_counter() - started
    assert elapsed < 0.2
    assert adapter._union_persist_task is not None and not adapter._union_persist_task.done()
    async with asyncio.timeout(1):
        await adapter._await_union_persist()
    restored = UnionIdentities.load(_ctx(adapter).paths.data_dir / UNION_IDENTITIES_FILE)
    assert restored.reverse_map("app") == {"union-user": "private-openid"}


@pytest.mark.asyncio
async def test_outbound_reuses_reverse_map_and_webui_mappings_index(
    adapter: QQOfficialAdapterPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await adapter._record_union_identity("", "private-openid", "union-user")
    reverse_calls = 0
    original_reverse = adapter._reverse_user_map

    def _counting_reverse(group_openid: str = "") -> Dict[str, str]:
        nonlocal reverse_calls
        reverse_calls += 1
        return original_reverse(group_openid)

    monkeypatch.setattr(adapter, "_reverse_user_map", _counting_reverse)
    outbound = {
        "message_info": {"group_info": None, "additional_config": {"platform_io_target_user_id": "union-user"}},
        "raw_message": [{"type": "text", "data": "回复正文"}],
        "reply_to": "incoming",
    }
    assert (await adapter.handle_qq_official_gateway(outbound))["success"] is True
    assert reverse_calls == 1
    mappings = await adapter.webui_mappings()
    assert any(row["union_openid"] == "union-user" and row["openid"] == "private-openid" for row in mappings["user"])
