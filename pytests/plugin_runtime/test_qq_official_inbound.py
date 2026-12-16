"""QQ 官方网关并发接收、重连及 Host 确认。"""

from datetime import datetime, timezone
from maibot_sdk.context import PluginContext
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, List, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import json

import pytest
import pytest_asyncio

from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugins.built_in.qq_official_adapter import plugin
from src.plugins.built_in.qq_official_adapter.settings import AdapterSettings

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def adapter() -> AsyncIterator[plugin.QQOfficialAdapterPlugin]:
    bot = plugin.QQOfficialAdapterPlugin()
    bot._plugin_config_instance = AdapterSettings()
    bot._account_id = "bot"
    gateway = SimpleNamespace(route_message=AsyncMock(return_value=True), update_state=AsyncMock(return_value=True))
    bot._set_context(cast(PluginContext, SimpleNamespace(logger=Mock(), gateway=gateway)))
    await bot._set_ready(True)
    try:
        yield bot
    finally:
        await bot._stop()


def _frame(seq: int, message_id: str) -> Dict[str, Any]:
    return {
        "op": 0, "s": seq, "t": "C2C_MESSAGE_CREATE",
        "d": {
            "id": message_id, "timestamp": datetime.now(timezone.utc).isoformat(),
            "author": {"user_openid": "user"}, "content": "hello",
        },
    }


async def test_confirmations_do_not_block_other_messages_or_offline_state(adapter):
    routed = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def route(*, external_message_id: str, **kwargs: Any) -> bool:
        calls.append(external_message_id)
        if len(calls) == 2:
            routed.set()
        await finish.wait()
        return True

    adapter.ctx.gateway.route_message.side_effect = route
    await adapter._handle_gateway_payload(_frame(1, "a"))
    await adapter._handle_gateway_payload(_frame(2, "b"))
    await adapter._handle_gateway_payload(_frame(3, "a"))
    async with asyncio.timeout(2):
        await routed.wait()
        await adapter._set_ready(False)
        assert calls == ["a", "b"]
        assert adapter._seq == 3
        finish.set()
        await asyncio.gather(*adapter._dispatch_tasks.values())
    assert not adapter._dispatch_tasks


async def test_equal_platform_ids_in_distinct_chats_are_independent(adapter):
    frames = [_frame(i, "42") for i in range(4)]
    frames[1]["d"]["author"]["user_openid"] = "other"
    for frame, group in zip(frames[2:], ("user", "group-2"), strict=True):
        frame["t"] = "GROUP_MESSAGE_CREATE"
        frame["d"].update(group_openid=group, group_name="群")
    for frame in frames:
        await adapter._handle_gateway_payload(frame)
    assert len(adapter._dispatch_tasks) == 4
    await asyncio.gather(*adapter._dispatch_tasks.values())
    calls = adapter.ctx.gateway.route_message.await_args_list
    assert {tuple(json.loads(call.kwargs["dedupe_key"])) for call in calls} == {
        ("bot", "private", "user", "42"),
        ("bot", "private", "other", "42"),
        ("bot", "group", "user", "42"),
        ("bot", "group", "group-2", "42"),
    }
    assert all(call.kwargs["external_message_id"] == "42" for call in calls)


async def test_quoted_inbound_and_outbound_ids_stay_in_the_original_group(adapter):
    for seq, group in enumerate(("a", "b"), start=1):
        frame = _frame(seq, "42")
        frame["t"] = "GROUP_MESSAGE_CREATE"
        frame["d"].update(group_openid=group, group_name="群", message_scene={"ext": [f"msg_idx=ref-{group}"]})
        await adapter._handle_gateway_payload(frame)
        await asyncio.gather(*adapter._dispatch_tasks.values())

    adapter._api_post = AsyncMock()
    for group in ("a", "b"):
        adapter._api_post.return_value = {"id": "sent", "ext_info": {"ref_idx": f"sent-{group}"}}
        result = await adapter.handle_qq_official_gateway({
            "message_info": {"group_info": {"group_id": group}},
            "raw_message": [
                {"type": "reply", "data": {"target_message_id": "42"}},
                {"type": "text", "data": "回复"},
            ],
        })
        assert result["success"]
        post = adapter._api_post.await_args
        assert post is not None and post.args[1]["message_reference"] == {"message_id": f"ref-{group}"}

    for group in ("a", "b"):
        scope = ("bot", "group", group)
        assert adapter._lookup_message_id(f"ref-{group}", scope) == "42"
        assert adapter._lookup_message_id(f"sent-{group}", scope) == "sent"
    assert adapter._lookup_message_id("sent-b", ("bot", "group", "a")) == ""


async def test_full_queue_keeps_resume_cursor_until_redelivery(adapter, monkeypatch):
    monkeypatch.setattr(plugin, "MAX_PENDING_DISPATCHES", 1)
    monkeypatch.setattr(plugin, "DISPATCH_WAIT_SEC", 0.01)
    finish = asyncio.Event()

    async def route(**kwargs: Any) -> bool:
        await finish.wait()
        return True

    adapter.ctx.gateway.route_message.side_effect = route
    await adapter._handle_gateway_payload(_frame(1, "a"))
    with pytest.raises(TimeoutError, match="保留恢复游标"):
        await adapter._handle_gateway_payload(_frame(2, "b"))
    assert adapter._seq == 1
    assert len(adapter._dispatch_tasks) == 1
    finish.set()
    # 恢复时原任务仍占着最后一个名额，空位释放后继续接管。
    await adapter._handle_gateway_payload(_frame(2, "b"))
    assert adapter._seq == 2
    await asyncio.gather(*adapter._dispatch_tasks.values())
    assert adapter.ctx.gateway.route_message.await_count == 2


async def test_pressure_waits_for_reconnection_and_reuses_original_key(adapter):
    gateway = adapter.ctx.gateway
    offline = asyncio.Event()

    async def route(**kwargs: Any) -> bool:
        if gateway.route_message.await_count == 1:
            await adapter._set_ready(False)
            offline.set()
            raise RPCError(ErrorCode.E_BACK_PRESSURE)
        assert adapter._ready
        return True

    gateway.route_message.side_effect = route
    await adapter._handle_gateway_payload(_frame(1, "a"))
    async with asyncio.timeout(2):
        await offline.wait()
        await adapter._set_ready(True)
        await asyncio.gather(*adapter._dispatch_tasks.values())
    keys = [call.kwargs["dedupe_key"] for call in gateway.route_message.await_args_list]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert ("private", "user", "a") in adapter._replies


async def test_timeout_then_host_duplicate_preserves_reply_context(adapter):
    adapter.ctx.gateway.route_message.side_effect = [RPCError(ErrorCode.E_TIMEOUT), False]
    await adapter._handle_gateway_payload(_frame(1, "a"))
    await asyncio.gather(*adapter._dispatch_tasks.values())
    assert ("private", "user", "a") in adapter._replies


async def test_host_policy_filter_does_not_retry_or_keep_reply_context(adapter):
    adapter.ctx.gateway.route_message.return_value = False
    await adapter._handle_gateway_payload(_frame(1, "a"))
    await asyncio.gather(*adapter._dispatch_tasks.values())
    adapter.ctx.gateway.route_message.assert_awaited_once()
    assert not adapter._replies


async def test_sustained_back_pressure_keeps_one_delivery_until_confirmation(adapter, monkeypatch):
    delays = []

    async def backoff(delay: float) -> None:
        delays.append(delay)
        assert len(adapter._dispatch_tasks) == 1

    monkeypatch.setattr(plugin.asyncio, "sleep", backoff)
    route = adapter.ctx.gateway.route_message
    route.side_effect = [RPCError(ErrorCode.E_BACK_PRESSURE) for _ in range(200)] + [True]
    await adapter._handle_gateway_payload(_frame(1, "a"))
    await asyncio.gather(*adapter._dispatch_tasks.values())
    assert sum(delays) > 180
    assert max(delays) == adapter.config.advanced.reconnect_delay_sec
    assert len({call.kwargs["dedupe_key"] for call in route.await_args_list}) == 1
    assert not adapter._dispatch_tasks
    assert ("private", "user", "a") in adapter._replies


async def test_nonretryable_error_propagates_and_releases_reply_context(adapter):
    adapter.ctx.gateway.route_message.side_effect = RPCError(ErrorCode.E_BAD_PAYLOAD)
    await adapter._handle_gateway_payload(_frame(1, "a"))
    with pytest.raises(RPCError, match="E_BAD_PAYLOAD"):
        await asyncio.gather(*adapter._dispatch_tasks.values())
    assert adapter.ctx.gateway.route_message.await_count == 1
    assert not adapter._replies


async def test_active_stop_cancels_pending_delivery(adapter):
    started = asyncio.Event()

    async def route(**kwargs: Any) -> bool:
        started.set()
        raise RPCError(ErrorCode.E_BACK_PRESSURE)

    adapter.ctx.gateway.route_message.side_effect = route
    await adapter._handle_gateway_payload(_frame(1, "a"))
    task, = adapter._dispatch_tasks.values()
    async with asyncio.timeout(2):
        await started.wait()
        await adapter._stop()
    assert task.cancelled()
    assert not adapter._dispatch_tasks
    assert not adapter._replies


async def test_api_request_401_invalidates_and_refreshes_token_with_monotonic_lock(
    adapter: plugin.QQOfficialAdapterPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monotonic_now = 100.0
    monkeypatch.setattr(plugin.time, "monotonic", lambda: monotonic_now)

    class _FakeResponse:
        def __init__(self, status: int, text: str, payload: Any = None) -> None:
            self.status = status
            self._text = text
            self._payload = payload

        async def __aenter__(self) -> "_FakeResponse":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def text(self) -> str:
            return self._text

        async def json(self) -> Any:
            return self._payload

    tokens_issued = 0
    get_tokens: List[str] = []

    def fake_post(url: str, **kwargs: Any) -> _FakeResponse:
        nonlocal tokens_issued
        tokens_issued += 1
        return _FakeResponse(200, "{}", {"access_token": f"tok-{tokens_issued}", "expires_in": 7200})

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        get_tokens.append(kwargs["headers"]["Authorization"])
        if len(get_tokens) == 1:
            return _FakeResponse(401, '{"message":"unauthorized"}')
        return _FakeResponse(200, '{"ok":true}')

    adapter._plugin_config_instance.qq_official.app_id = "app"
    adapter._plugin_config_instance.qq_official.app_secret = "secret"
    adapter._session = cast(Any, SimpleNamespace(closed=False, post=fake_post, get=fake_get))
    adapter._access_token = "stale-tok"
    adapter._token_expires_at = 5000.0

    status, result, _ = await adapter._api_request("GET", "/users/@me")
    assert status == 200
    assert result == {"ok": True}
    assert get_tokens == ["QQBot stale-tok", "QQBot tok-1"]
    assert adapter._access_token == "tok-1"


async def test_on_config_update_skips_reconnect_for_mapping_toggle(
    adapter: plugin.QQOfficialAdapterPlugin, monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter._plugin_config_instance.plugin.enabled = True
    adapter._plugin_config_instance.qq_official.app_id = "app"
    adapter._plugin_config_instance.qq_official.app_secret = "secret"
    adapter._replies[("private", "user", "m1")] = (100.0, 1)
    gate = asyncio.Event()
    adapter._worker = asyncio.create_task(gate.wait())
    stop_calls = 0
    start_calls = 0

    async def fake_stop() -> None:
        nonlocal stop_calls
        stop_calls += 1

    def fake_start() -> None:
        nonlocal start_calls
        start_calls += 1

    monkeypatch.setattr(adapter, "_stop", fake_stop)
    monkeypatch.setattr(adapter, "_start", fake_start)
    monkeypatch.setattr(adapter, "_sync_tool_states", AsyncMock())

    updated = adapter.config.model_dump()
    updated["qq_official"]["enable_mapping"] = True
    await adapter.on_config_update("self", updated, "1")
    assert stop_calls == 0
    assert start_calls == 0
    assert ("private", "user", "m1") in adapter._replies

    updated_creds = adapter.config.model_dump()
    updated_creds["qq_official"]["app_secret"] = "new-secret"
    await adapter.on_config_update("self", updated_creds, "2")
    assert stop_calls == 1
    assert start_calls == 1

    gate.set()
    await adapter._worker


async def test_ref_idx_reverse_map_lookup_and_eviction(adapter: plugin.QQOfficialAdapterPlugin) -> None:
    scope = ("bot", "group", "g1")
    adapter._store_ref_idx("msg-1", "ref-1", received_at=1000.0, scope=scope)
    assert adapter._lookup_message_id("ref-1", scope) == ""
    adapter._store_ref_idx("msg-2", "ref-2", scope=scope)
    assert adapter._lookup_message_id("ref-2", scope) == "msg-2"
    adapter._store_ref_idx("msg-2", "ref-2b", scope=scope)
    assert adapter._lookup_message_id("ref-2", scope) == ""
    assert adapter._lookup_message_id("ref-2b", scope) == "msg-2"
