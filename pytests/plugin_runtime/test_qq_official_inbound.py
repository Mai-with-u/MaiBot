"""QQ 官方网关并发接收、重连及 Host 确认。"""

from datetime import datetime, timezone
from maibot_sdk.context import PluginContext
from types import SimpleNamespace
from typing import Any, AsyncIterator, Dict, cast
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
