"""外接 ACP Agent 多会话隔离、并发调度、任务/Plan 可观测性与单点控停测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import asyncio
import json
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from pytests.agent_test_helpers import _FakeMCPServer, _make_service
from src.agent import messaging
from src.agent.acp import ACPRequestError, resolve_resume_method, sanitize_acp_stderr
from src.agent.acp_agent import (
    AcpAgent,
    AgentCapacityDeferredError,
    AgentTurnError,
    _bound_tool_output,
    select_next_runnable_batch,
)
from src.agent.config import AgentConfig
from src.agent.history import AgentHistory
from src.agent.provider import AgentToolProvider
from src.agent.service import AgentService, _ActiveTurn
from src.agent.tracker import DIRECT_SCOPE_KEY, SHARED_SCOPE_KEY
from src.common.json_storage import write_json
from src.core.tooling import ToolExecutionContext, ToolInvocation
from src.llm_models.payload_content.context_item import ContextItemBuilder, RoleType
from src.webui.routers import agent as agent_router


class _FakeACPConnection:
    """可控的假 ACP 连接，支持多会话并发 prompt、原生 plan 通知、超时与取消验证。"""

    def __init__(
        self,
        update: Callable[[Dict[str, Any]], Awaitable[None]],
        *,
        capabilities: Optional[Dict[str, Any]] = None,
        prompt_handler: Optional[
            Callable[["_FakeACPConnection", str, List[Dict[str, Any]], asyncio.Event], Awaitable[Dict[str, Any]]]
        ] = None,
    ) -> None:
        self.update = update
        self.failure: Optional[Exception] = None
        self.process: Any = None
        self.capabilities = capabilities or {
            "mcpCapabilities": {"http": True},
            "promptCapabilities": {"image": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }
        self._prompt_handler = prompt_handler
        self._seq = 0
        self.opened: List[Tuple[str, Optional[str]]] = []
        self.closed_sessions: List[str] = []
        self.cancelled_sessions: List[str] = []
        self._cancel_events: Dict[str, asyncio.Event] = {}
        self.prompts: List[Tuple[str, List[Dict[str, Any]]]] = []
        self.closed = False

    async def initialize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.capabilities

    async def open_session(
        self,
        cwd: str,
        mount: Optional[Dict[str, Any]],
        session_id: Optional[str],
        timeout: Optional[float],
        *,
        resume_method: str = "resume",
    ) -> Dict[str, Any]:
        _ = (cwd, mount, timeout)
        if session_id:
            self.opened.append((resume_method, session_id))
            return {"sessionId": session_id}
        self._seq += 1
        sid = f"ext-sess-{self._seq}"
        self.opened.append(("new", sid))
        return {"sessionId": sid}

    async def select_model(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def notify(self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        _ = timeout
        if method == "session/cancel":
            sid = str(params["sessionId"])
            self.cancelled_sessions.append(sid)
            event = self._cancel_events.get(sid)
            if event is not None:
                event.set()

    async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        _ = timeout
        if method == "session/close":
            self.closed_sessions.append(str(params["sessionId"]))
            return {}
        if method == "session/prompt":
            sid = str(params["sessionId"])
            prompt = list(params["prompt"])
            self.prompts.append((sid, prompt))
            cancel_event = asyncio.Event()
            self._cancel_events[sid] = cancel_event
            try:
                if self._prompt_handler is not None:
                    return await self._prompt_handler(self, sid, prompt, cancel_event)
                await self.update(
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "messageId": f"msg-{len(self.prompts)}",
                            "content": {"type": "text", "text": f"done:{sid}"},
                        },
                    }
                )
                return {"stopReason": "end_turn"}
            finally:
                self._cancel_events.pop(sid, None)
        raise AssertionError(f"Unexpected method: {method}")

    async def close(self, timeout: float) -> None:
        _ = timeout
        self.closed = True


def _install_fake_transport(
    monkeypatch: pytest.MonkeyPatch,
    *,
    capabilities: Optional[Dict[str, Any]] = None,
    prompt_handler: Optional[
        Callable[[_FakeACPConnection, str, List[Dict[str, Any]], asyncio.Event], Awaitable[Dict[str, Any]]]
    ] = None,
) -> List[_FakeACPConnection]:
    created: List[_FakeACPConnection] = []

    def factory(update: Callable[[Dict[str, Any]], Awaitable[None]]) -> _FakeACPConnection:
        conn = _FakeACPConnection(update, capabilities=capabilities, prompt_handler=prompt_handler)
        created.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    return created


def test_select_next_runnable_batch_isolates_origins_and_skips_busy_scopes() -> None:
    inbox = [
        {"id": "a1", "reply_to": "chat_a"},
        {"id": "a2", "reply_to": "chat_a"},
        {"id": "b1", "reply_to": "chat_b"},
        {"id": "b2", "reply_to": "chat_b"},
        {"id": "a3", "reply_to": "chat_a"},
    ]

    first = select_next_runnable_batch(inbox, busy_scopes=set(), scope_resolver=lambda r: r or DIRECT_SCOPE_KEY)
    assert first is not None
    assert first[0] == "chat_a"
    assert [item["id"] for item in first[1]] == ["a1", "a2"]

    second = select_next_runnable_batch(inbox, busy_scopes={"chat_a"}, scope_resolver=lambda r: r or DIRECT_SCOPE_KEY)
    assert second is not None
    assert second[0] == "chat_b"
    assert [item["id"] for item in second[1]] == ["b1", "b2"]

    none_left = select_next_runnable_batch(
        inbox,
        busy_scopes={"chat_a", "chat_b"},
        scope_resolver=lambda r: r or DIRECT_SCOPE_KEY,
    )
    assert none_left is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["before_replace", "after_replace", "resume"])
async def test_enqueue_failure_cannot_run_or_reappear_after_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True))
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    conns = _install_fake_transport(monkeypatch)
    if failure == "resume":
        service.paused, service.error = True, "连接异常"
    attempted: List[str] = []

    def fail_once(path: Path, state: Dict[str, Any]) -> None:
        if not attempted:
            attempted.append(state["inbox"][-1]["id"])
            if failure == "before_replace":
                raise OSError("写入失败")
            write_json(path, state)
            if failure == "after_replace":
                raise OSError("目录同步失败")
            return
        write_json(path, state)

    def fail_runtime(path: Path, state: Dict[str, Any]) -> None:
        _ = (path, state)
        raise OSError("恢复运行状态失败")

    with monkeypatch.context() as patch:
        patch.setattr("src.agent.acp_agent.write_json", fail_once)
        patch.setattr("src.agent.service.write_json", fail_runtime)
        with pytest.raises(OSError, match="失败"):
            await agent.enqueue("只执行一次", reply_to="chat_a")
    assert agent.inbox == []
    assert agent.tracker.find_task(attempted[0]) is None
    assert service.paused == (failure == "resume")
    assert not service._wake.is_set()
    restored = AcpAgent(service)
    await restored.load()
    assert restored.inbox == []
    await agent.enqueue("只执行一次", reply_to="chat_a")
    await agent.run_turn()
    assert [part["text"] for part in conns[0].prompts[0][1]].count("只执行一次") == 1
    await agent.close()


@pytest.mark.asyncio
async def test_enqueue_cancel_during_write_keeps_concurrent_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True))
    agent = AcpAgent(service)
    await agent.load()
    previous = await agent.enqueue("先前任务", reply_to="chat_a")
    service._wake.clear()
    loop = asyncio.get_running_loop()
    writing = asyncio.Event()
    release = threading.Event()

    def blocked_write(path: Path, state: Dict[str, Any]) -> None:
        loop.call_soon_threadsafe(writing.set)
        assert release.wait(3)
        write_json(path, state)

    monkeypatch.setattr("src.agent.acp_agent.write_json", blocked_write)
    pending = asyncio.create_task(agent.enqueue("取消任务", reply_to="chat_b"))
    try:
        await asyncio.wait_for(writing.wait(), 2)
        assert agent.select_next_runnable_batch(busy_scopes={"chat_a"}) is None
        assert not service._wake.is_set()
        pending.cancel()
        following = asyncio.create_task(agent.enqueue("后续任务", reply_to="chat_c"))
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    next_id = await following
    restored = AcpAgent(service)
    await restored.load()
    assert [item["id"] for item in agent.inbox] == [previous, next_id]
    assert restored.inbox == agent.inbox
    assert service._wake.is_set()


@pytest.mark.asyncio
async def test_per_chat_isolation_and_lru_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, max_concurrent_turns=1)
    service = _make_service(
        tmp_path, monkeypatch, cfg, chat_names={"chat_a": "群 A", "chat_b": "群 B", "chat_c": "群 C"}
    )
    conns = _install_fake_transport(monkeypatch)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    await agent.enqueue("任务 A", reply_to="chat_a")
    await agent.enqueue("任务 B", reply_to="chat_b")
    await agent.run_turn()
    await agent.run_turn()

    assert len(conns) == 1
    conn = conns[0]
    assert conn.opened == [("new", "ext-sess-1"), ("new", "ext-sess-2")]
    assert conn.closed_sessions == []
    assert conn.prompts[0][1][0]["text"] == "POLICY_V1"
    assert conn.prompts[1][1][0]["text"] == "POLICY_V1"

    await agent.enqueue("任务 C", reply_to="chat_c")
    await agent.run_turn()
    assert conn.closed_sessions == ["ext-sess-1"]
    assert agent._open_session_id("chat_a") is None
    assert {scope for scope, _ in agent._open_session_items()} == {"chat_b", "chat_c"}

    await agent.close()


@pytest.mark.asyncio
async def test_non_resumable_agent_does_not_persist_stale_session_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    conns = _install_fake_transport(
        monkeypatch,
        capabilities={
            "mcpCapabilities": {"http": True},
            "promptCapabilities": {"image": False},
            "sessionCapabilities": {},
        },
    )

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.enqueue("第一轮", reply_to="chat_a")
    await agent.run_turn()
    assert conns[0].opened == [("new", "ext-sess-1")]
    await agent.close()

    agent2 = AcpAgent(service)
    await agent2.load()
    service.agent = agent2
    await agent2.enqueue("第二轮", reply_to="chat_a")
    await agent2.run_turn()
    assert conns[1].opened == [("new", "ext-sess-1")]
    await agent2.close()


@pytest.mark.asyncio
async def test_concurrent_multi_chat_turns_eliminate_head_of_line_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "长任务群", "chat_b": "私聊快任务"})

    both_started = asyncio.Event()
    release_a = asyncio.Event()
    active_sessions: List[str] = []
    finished_order: List[str] = []

    async def handler(
        conn: _FakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        _ = (conn, prompt, cancel_event)
        active_sessions.append(sid)
        if len(active_sessions) >= 2:
            both_started.set()
        if sid == "ext-sess-1":
            await asyncio.wait_for(both_started.wait(), timeout=3.0)
            await asyncio.wait_for(release_a.wait(), timeout=3.0)
        finished_order.append(sid)
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("慢任务 A1", reply_to="chat_a")
        await agent.enqueue("快任务 B1", reply_to="chat_b")

        await asyncio.wait_for(both_started.wait(), timeout=3.0)
        for _ in range(50):
            if service.status()["active_turns_count"] == 1:
                break
            await asyncio.sleep(0.02)
        assert finished_order == ["ext-sess-2"]
        assert service.status()["active_turns_count"] == 1

        release_a.set()
        for _ in range(50):
            if service.status()["active_turns_count"] == 0:
                break
            await asyncio.sleep(0.02)
        assert finished_order == ["ext-sess-2", "ext-sess-1"]
        assert service.status()["active_turns_count"] == 0
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_plan_updates_tool_tracking_and_privacy_scoped_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "群 A", "chat_b": "私密群 B"})

    started_a = asyncio.Event()
    release_a = asyncio.Event()

    async def handler(
        conn: _FakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        _ = (prompt, cancel_event)
        plan_payload = {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "plan",
                "entries": [
                    {"content": "拉取网页", "status": "completed", "priority": "high"},
                    {"content": "核对数据", "status": "in_progress"},
                ],
            },
        }
        await conn.update(plan_payload)
        await conn.update(plan_payload)
        await conn.update(
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "title": "web_fetch",
                    "status": "in_progress",
                    "rawInput": {"url": "https://example.com"},
                },
            }
        )
        if sid == "ext-sess-1":
            started_a.set()
            await asyncio.wait_for(release_a.wait(), timeout=3.0)
        await conn.update(
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "title": "web_fetch",
                    "status": "completed",
                    "rawOutput": {"ok": True},
                },
            }
        )
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("A 敏感调研", reply_to="chat_a")
        await asyncio.wait_for(started_a.wait(), timeout=3.0)

        full_status = service.status()
        assert full_status["agent_state"] == "tool"
        assert len(full_status["active_tasks"]) == 1
        assert full_status["active_tasks"][0]["active_tool"] == "web_fetch"
        assert full_status["active_tasks"][0]["chat_name"] == "群 A"
        assert len(full_status["sessions"][0]["plan"]) == 2

        provider = AgentToolProvider(service)
        b_res = await provider.invoke(
            ToolInvocation("agent_status", {}),
            ToolExecutionContext(session_id="chat_b", platform="qq", group_id="999", is_group_chat=True),
        )
        assert b_res.success
        b_payload = json.loads(b_res.content)
        assert b_payload["active_tasks"] == []
        assert b_payload["sessions"] == []

        a_res = await provider.invoke(
            ToolInvocation("agent_status", {}),
            ToolExecutionContext(session_id="chat_a", platform="qq", group_id="111", is_group_chat=True),
        )
        assert a_res.success
        a_payload = json.loads(a_res.content)
        assert len(a_payload["active_tasks"]) == 1
        assert a_payload["sessions"][0]["plan"][1]["content"] == "核对数据"

        release_a.set()
        for _ in range(50):
            if service.status()["active_turns_count"] == 0:
                break
            await asyncio.sleep(0.02)

        plan_events = [
            ev for ev in agent.history.events() if any(item.get("display_kind") == "plan" for item in ev["items"])
        ]
        assert len(plan_events) == 1
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_turn_timeout_cancels_single_turn_without_pausing_global_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_turn_timeout=0.15, acp_timeout=2.0)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "超时群", "chat_b": "正常群"})
    reported: List[Tuple[str, List[str], str]] = []

    async def fake_report_failure(svc: AgentService, target: str, task_ids: List[str], error: str) -> None:
        _ = svc
        reported.append((target, list(task_ids), error))

    monkeypatch.setattr(messaging, "report_failure", fake_report_failure)

    async def handler(
        conn: _FakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        _ = (conn, prompt)
        if sid == "ext-sess-1":
            await asyncio.wait_for(cancel_event.wait(), timeout=2.0)
            return {"stopReason": "cancelled"}
        return {"stopReason": "end_turn"}

    conns = _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        task_a = await agent.enqueue("卡死任务", reply_to="chat_a")
        for _ in range(50):
            if reported:
                break
            await asyncio.sleep(0.05)

        assert len(reported) == 1
        assert reported[0][0] == "chat_a"
        assert reported[0][1] == [task_a]
        assert "超时" in reported[0][2]
        assert not service.paused
        assert "ext-sess-1" in conns[0].cancelled_sessions

        task_b = await agent.enqueue("正常任务", reply_to="chat_b")
        for _ in range(50):
            recent = {t["task_id"]: t["status"] for t in service.status()["recent_tasks"]}
            if task_b in recent:
                break
            await asyncio.sleep(0.03)
        recent = {t["task_id"]: t["status"] for t in service.status()["recent_tasks"]}
        assert recent[task_a] == "timed_out"
        assert recent[task_b] == "completed"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_cancel_queued_and_running_tasks_with_ownership_and_reset_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2, acp_timeout=2.0)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "群 A", "chat_b": "群 B"})

    started_a = asyncio.Event()
    started_b = asyncio.Event()
    release_b = asyncio.Event()

    async def handler(
        conn: _FakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        _ = (conn, prompt)
        if sid == "ext-sess-1":
            started_a.set()
            await asyncio.wait_for(cancel_event.wait(), timeout=2.0)
            return {"stopReason": "cancelled"}
        if sid == "ext-sess-2":
            started_b.set()
            await asyncio.wait_for(release_b.wait(), timeout=3.0)
            return {"stopReason": "end_turn"}
        return {"stopReason": "end_turn"}

    conns = _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        task_a1 = await agent.enqueue("A1 运行中", reply_to="chat_a")
        task_b1 = await agent.enqueue("B1 并发运行中", reply_to="chat_b")
        await asyncio.wait_for(started_a.wait(), timeout=3.0)
        await asyncio.wait_for(started_b.wait(), timeout=3.0)

        task_a2 = await agent.enqueue("A2 排队中", reply_to="chat_a")
        with pytest.raises(PermissionError):
            await service.cancel_task(task_id=task_a2, caller_chat_id="chat_b")
        with pytest.raises(PermissionError):
            await service.cancel_task(task_id=task_a1, caller_chat_id="chat_b")

        q_cancel = await service.cancel_task(task_id=task_a2, caller_chat_id="chat_a")
        assert q_cancel["cancelled"] is True
        assert q_cancel["stage"] == "queued"

        r_cancel = await service.cancel_task(caller_chat_id="chat_a")
        assert r_cancel["cancelled"] is True
        assert r_cancel["stage"] == "running"
        assert "ext-sess-1" in conns[0].cancelled_sessions
        assert not service.paused
        assert "chat_b" in service._active_turns

        with pytest.raises(PermissionError):
            await service.reset_session("chat_b", caller_chat_id="chat_a")
        reset_res = await service.reset_session(caller_chat_id="chat_a")
        assert reset_res["reset"] is True
        assert reset_res["previous_session_id"] == "ext-sess-1"
        assert "ext-sess-1" in conns[0].closed_sessions

        release_b.set()
        for _ in range(50):
            if service.status()["active_turns_count"] == 0:
                break
            await asyncio.sleep(0.02)
        recent = {t["task_id"]: t["status"] for t in service.status()["recent_tasks"]}
        assert recent[task_b1] == "completed"
        assert recent[task_a1] == "cancelled"
        assert recent[task_a2] == "cancelled"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_unacknowledged_cancel_detaches_runaway_scope_without_killing_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2, acp_timeout=0.1)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "失控群", "chat_b": "健康群"})

    started_a = asyncio.Event()
    started_b = asyncio.Event()
    release_b = asyncio.Event()

    async def handler(
        conn: _FakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        _ = (conn, prompt, cancel_event)
        if sid == "ext-sess-1":
            started_a.set()
            await asyncio.sleep(5.0)
            return {"stopReason": "end_turn"}
        started_b.set()
        await asyncio.wait_for(release_b.wait(), timeout=3.0)
        return {"stopReason": "end_turn"}

    conns = _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("A 忽略取消", reply_to="chat_a")
        task_b = await agent.enqueue("B 健康并发", reply_to="chat_b")
        await asyncio.wait_for(started_a.wait(), timeout=3.0)
        await asyncio.wait_for(started_b.wait(), timeout=3.0)

        await service.cancel_task(caller_chat_id="chat_a")
        assert not conns[0].closed
        assert agent._open_session_id("chat_a") is None
        assert "chat_b" in service._active_turns

        release_b.set()
        for _ in range(50):
            if service.status()["active_turns_count"] == 0:
                break
            await asyncio.sleep(0.02)
        recent = {t["task_id"]: t["status"] for t in service.status()["recent_tasks"]}
        assert recent[task_b] == "completed"
    finally:
        await service.stop()


def test_webui_agent_router_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "技术交流群"})

    agent = AcpAgent(service)
    agent.history.load()
    agent.tracker.register_queued("t-1", "chat_a", "chat_a", "测试任务")
    agent.inbox.append(
        {
            "id": "t-1",
            "time": "2026-12-09T10:00:00+08:00",
            "kind": "user",
            "reply_to": "chat_a",
            "scope_key": "chat_a",
            "chat_id": "chat_a",
            "items": [],
        }
    )
    service.agent = agent
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def passthrough_main_loop(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", passthrough_main_loop)
    monkeypatch.setattr(agent_router.chat_manager, "sessions", {"chat_a": SimpleNamespace(session_id="chat_a")})

    app = FastAPI()
    app.include_router(agent_router.router, prefix="/api/webui")
    client = TestClient(app)

    res_status = client.get("/api/webui/agent")
    assert res_status.status_code == 200
    body = res_status.json()
    assert body["session_scope"] == "per_chat"
    assert body["max_concurrent_turns"] == 2
    assert body["queued_tasks"][0]["chat_name"] == "技术交流群"

    res_events = client.get("/api/webui/agent/events?after=0")
    assert res_events.status_code == 200
    ev_body = res_events.json()
    assert ev_body["queued"][0]["chat_name"] == "技术交流群"
    assert ev_body["sessions"][0]["chat_name"] == "技术交流群"

    res_cancel = client.post("/api/webui/agent/cancel", json={"task_id": "t-1"})
    assert res_cancel.status_code == 200
    assert res_cancel.json()["cancelled"] is True
    assert res_cancel.json()["stage"] == "queued"

    res_reset = client.post("/api/webui/agent/sessions/reset", json={"scope_key": "chat_a"})
    assert res_reset.status_code == 200
    assert res_reset.json()["reset"] is True
    assert SHARED_SCOPE_KEY == "__shared__"


@pytest.mark.asyncio
async def test_session_load_replays_silently_without_duplicating_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仅声明 loadSession 的外部 Agent 通过 session/load 恢复，回放期内屏蔽历史消息重复入账。"""
    assert resolve_resume_method({"sessionCapabilities": {"resume": {}}, "loadSession": True}) == "resume"
    assert resolve_resume_method({"loadSession": True}) == "load"
    assert resolve_resume_method({}) is None

    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    service.agent = agent
    agent.backend_state["sessions"] = {"chat_load": {"session_id": "sess-load-1"}}

    opened_methods: List[str] = []

    class _LoadOnlyConn:
        failure: Optional[Exception] = None
        process: Any = None

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            _ = (cwd, mount, timeout)
            opened_methods.append(resume_method)
            await agent._update(
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "旧历史回放正文"},
                    },
                }
            )
            await agent._update(
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "plan_update",
                        "plan": {"type": "markdown", "content": "- [x] 已完成步骤\n- [ ] 待办步骤"},
                    },
                }
            )
            return {"modes": {"currentModeId": "default", "availableModes": []}}

        async def select_model(self, cfg: Any, session: Any, sid: str) -> None:
            _ = (cfg, session, sid)

    agent.connection = _LoadOnlyConn()  # type: ignore[assignment]
    agent._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    agent._remote_cwd = str(service.workspace)
    agent.capabilities = {"loadSession": True}

    _conn_load, sid = await agent.connect("chat_load")
    assert sid == "sess-load-1"
    assert opened_methods == ["load"]
    assert agent.history.events(0) == []
    snap = agent.tracker.snapshot(
        inbox=agent.inbox,
        scope_resolver=agent.scope_key_for,
        chat_name_resolver=lambda cid: cid,
    )
    assert len(snap["sessions"][0]["plan"]) == 2
    assert snap["sessions"][0]["plan"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_idle_watchdog_resets_on_activity_and_ignores_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """活跃度看门狗仅在收到真实进展事件时重置，纯 usage_update 静音超过阈值会触发取消。"""
    service = _make_service(
        tmp_path,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_turn_timeout=5.0, acp_idle_timeout=0.08),
    )
    agent = AcpAgent(service)
    service.agent = agent

    cancelled_sids: List[str] = []

    class _SilentMetaConn:
        failure: Optional[Exception] = None
        process: Any = None

        async def open_session(
            self, cwd: str, mount: Any, session_id: Optional[str], timeout: Optional[float], **kw: Any
        ) -> Dict[str, Any]:
            _ = (cwd, mount, session_id, timeout, kw)
            return {"sessionId": "sess-idle-1"}

        async def select_model(self, cfg: Any, session: Any, sid: str) -> None:
            _ = (cfg, session, sid)

        async def notify(self, method: str, params: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
            _ = timeout
            if method == "session/cancel":
                cancelled_sids.append(params["sessionId"])

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
            _ = timeout
            assert method == "session/prompt"
            sid = params["sessionId"]
            await asyncio.sleep(0.04)
            await agent._update(
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_thought_chunk",
                        "content": {"type": "text", "text": "正在检索…"},
                    },
                }
            )
            for _ in range(5):
                await asyncio.sleep(0.03)
                await agent._update(
                    {
                        "sessionId": sid,
                        "update": {"sessionUpdate": "usage_update", "usage": {"totalTokens": 1234}},
                    }
                )
            return {"stopReason": "end_turn"}

        async def close(self, timeout: float) -> None:
            _ = timeout

    agent.connection = _SilentMetaConn()  # type: ignore[assignment]
    agent._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    agent._remote_cwd = str(service.workspace)
    agent.capabilities = {"sessionCapabilities": {"resume": {}}}

    task_id = await agent.enqueue("慢任务", reply_to="chat_idle")
    with pytest.raises(Exception, match="连续无真实进展"):
        await agent.run_batch("chat_idle", list(agent.inbox))
    assert cancelled_sids == ["sess-idle-1"]
    rec = agent.tracker.find_task(task_id)
    assert rec is not None and rec.status == "timed_out"


@pytest.mark.asyncio
async def test_acp_v1_plan_thought_usage_tool_truncation_and_stderr_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 plan_update/plan_removed、agent_thought、usage_update、超大工具输出截断与 stderr 脱敏。"""
    redacted = sanitize_acp_stderr(
        "Authorization: Bearer abc123.def_456 sk-secretkey99999 /home/alice/project",
        home_dir="/home/alice",
    )
    assert "abc123" not in redacted
    assert "sk-secretkey99999" not in redacted
    assert "Bearer [redacted]" in redacted
    assert "~/project" in redacted

    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_v1", "ext-v1")
    agent.tracker.mark_running("chat_v1", "chat_v1", ["t-v1"], "ext-v1")

    await agent._update(
        {
            "sessionId": "ext-v1",
            "update": {
                "sessionUpdate": "agent_thought",
                "content": [{"type": "text", "text": "第一步分析日志"}],
            },
        }
    )
    await agent._update(
        {
            "sessionId": "ext-v1",
            "update": {
                "sessionUpdate": "usage_update",
                "usage": {"inputTokens": 300, "outputTokens": 120, "totalTokens": 420},
            },
        }
    )
    await agent._update(
        {
            "sessionId": "ext-v1",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-huge",
                "title": "read_file",
                "status": "completed",
                "rawOutput": {"text": "X" * 30000},
            },
        }
    )
    await agent._update(
        {
            "sessionId": "ext-v1",
            "update": {
                "sessionUpdate": "plan_update",
                "plan": {
                    "planId": "p1",
                    "type": "items",
                    "entries": [
                        {"content": "收集日志", "status": "completed"},
                        {"content": "定位根因", "status": "in_progress"},
                    ],
                },
            },
        }
    )

    snap = agent.tracker.snapshot(
        inbox=[],
        scope_resolver=lambda x: x,
        chat_name_resolver=lambda cid: cid,
    )
    sess = snap["sessions"][0]
    assert sess["last_thought"] == "第一步分析日志"
    assert sess["usage"] == {"total_tokens": 420, "input_tokens": 300, "output_tokens": 120}
    assert len(sess["plan"]) == 2
    tool_entry = [e for e in agent.history.events(0) if e["items"][0].get("display_kind") == "tool_result"][-1]
    assert "[truncated " in tool_entry["items"][0]["output"]
    assert len(tool_entry["items"][0]["output"].encode("utf-8")) <= 16384

    await agent._update({"sessionId": "ext-v1", "update": {"sessionUpdate": "plan_removed", "planId": "p1"}})
    snap2 = agent.tracker.snapshot(inbox=[], scope_resolver=lambda x: x, chat_name_resolver=lambda cid: cid)
    assert snap2["sessions"][0]["plan"] == []


@pytest.mark.asyncio
async def test_shared_and_desktop_modes_do_not_leak_cross_chat_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """shared 与 dsh_desktop 模式下普通聊天不得读到其他聊天的共享会话状态或全局错误。"""
    for mode_cfg in (
        AgentConfig(enabled=True, session_scope="shared"),
        AgentConfig(enabled=True, connection="dsh_desktop", session_scope="per_chat"),
    ):
        root = tmp_path / ("shared" if mode_cfg.connection != "dsh_desktop" else "desktop")
        service = _make_service(root, monkeypatch, mode_cfg, chat_names={"chat_a": "群 A", "chat_b": "私密群 B"})
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(
            conn: _FakeACPConnection,
            sid: str,
            prompt: List[Dict[str, Any]],
            cancel_event: asyncio.Event,
            _started: asyncio.Event = started,
            _release: asyncio.Event = release,
        ) -> Dict[str, Any]:
            _ = (prompt, cancel_event)
            await conn.update(
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "plan",
                        "entries": [{"content": "群 A 机密计划", "status": "in_progress"}],
                    },
                }
            )
            await conn.update(
                {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_thought",
                        "content": [{"type": "text", "text": "群 A 机密思考"}],
                    },
                }
            )
            _started.set()
            await asyncio.wait_for(_release.wait(), timeout=3.0)
            return {"stopReason": "end_turn"}

        _install_fake_transport(monkeypatch, prompt_handler=handler)
        await service._reload()
        try:
            agent = service.require_agent()
            service.error = "全局敏感错误信息"
            await agent.enqueue("群 A 任务", reply_to="chat_a")
            await asyncio.wait_for(started.wait(), timeout=3.0)

            b_status = service.status(chat_id="chat_b")
            assert b_status["sessions"] == []
            assert b_status["active_tasks"] == []
            assert b_status["queued_tasks"] == []
            assert b_status["pending_permissions"] == []
            assert b_status["error"] == ""
            assert b_status["external_session_id"] is None
            assert b_status["active_turns_count"] == 0
            assert b_status["total_queued_count"] == 0
            assert "群 A 机密" not in json.dumps(b_status, ensure_ascii=False)

            a_status = service.status(chat_id="chat_a")
            assert len(a_status["active_tasks"]) == 1
            assert a_status["active_tasks"][0]["external_session_id"] is None
            assert a_status["sessions"] == []
            assert a_status["error"] == ""
            assert a_status["external_session_id"] is None

            await agent.enqueue("A 排队 2", reply_to="chat_a")
            await agent.enqueue("B 排队 1", reply_to="chat_b")
            b_queued = service.status(chat_id="chat_b")["queued_tasks"]
            assert len(b_queued) == 1
            assert b_queued[0]["queue_position"] == 1

            global_status = service.status()
            assert len(global_status["sessions"]) == 1
            assert global_status["sessions"][0]["plan"][0]["content"] == "群 A 机密计划"
            assert global_status["error"] == "全局敏感错误信息"

            release.set()
            for _ in range(50):
                if service.status()["active_turns_count"] == 0:
                    break
                await asyncio.sleep(0.02)
        finally:
            await service.stop()


@pytest.mark.asyncio
async def test_cancel_queued_during_connect_prevents_prompt_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_batch 在 connect() 等待期间，cancel_queued() 取消成功后绝不能再发送 session/prompt。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    connect_entered = asyncio.Event()
    allow_connect = asyncio.Event()

    class _SlowOpenConn(_FakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Optional[Dict[str, Any]],
            session_id: Optional[str],
            timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            connect_entered.set()
            await asyncio.wait_for(allow_connect.wait(), timeout=3.0)
            return await super().open_session(cwd, mount, session_id, timeout, resume_method=resume_method)

    conns: List[_SlowOpenConn] = []

    def factory(update: Any) -> _SlowOpenConn:
        conn = _SlowOpenConn(update)
        conns.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    task_id = await agent.enqueue("中途取消任务", reply_to="chat_a")
    selected = agent.select_next_runnable_batch(busy_scopes=set())
    assert selected is not None
    scope_key, batch = selected

    run_task = asyncio.create_task(agent.run_batch(scope_key, batch))
    await asyncio.wait_for(connect_entered.wait(), timeout=2.0)

    cancel_res = await agent.cancel_queued(task_id, chat_id="chat_a")
    assert cancel_res is not None and cancel_res["cancelled"] is True
    allow_connect.set()
    await asyncio.wait_for(run_task, timeout=2.0)

    assert conns[0].prompts == []
    tracked = agent.tracker.find_task(task_id)
    assert tracked is not None and tracked.status == "cancelled"
    await agent.close()


@pytest.mark.asyncio
async def test_unacked_cancel_clears_persisted_sid_and_rejects_late_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """多并发下未确认取消必须清除持久化 session_id、上报 acknowledged=False 并拒绝迟到权限。"""
    cfg = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        max_concurrent_turns=2,
        acp_timeout=0.08,
        acp_permission_policy="approval_required",
    )
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "失控群", "chat_b": "健康群"})

    started_a = asyncio.Event()
    started_b = asyncio.Event()
    release_b = asyncio.Event()

    async def handler(
        conn: _FakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        _ = (conn, prompt, cancel_event)
        if sid == "ext-sess-1":
            started_a.set()
            await asyncio.sleep(5.0)
            return {"stopReason": "end_turn"}
        if sid == "ext-sess-2":
            started_b.set()
            await asyncio.wait_for(release_b.wait(), timeout=3.0)
            return {"stopReason": "end_turn"}
        return {"stopReason": "end_turn"}

    conns = _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("A 卡死回合", reply_to="chat_a")
        await agent.enqueue("B 并发回合", reply_to="chat_b")
        await asyncio.wait_for(started_a.wait(), timeout=3.0)
        await asyncio.wait_for(started_b.wait(), timeout=3.0)

        res = await service.cancel_task(caller_chat_id="chat_a")
        assert res["cancelled"] is True
        assert res["acknowledged"] is False
        assert agent._open_session_id("chat_a") is None
        assert "session_id" not in agent.backend_state.get("sessions", {}).get("chat_a", {})

        perm_resp = await agent._handle_permission_request(
            {
                "sessionId": "ext-sess-1",
                "toolCall": {"kind": "execute", "title": "late_cmd"},
                "options": [{"optionId": "allow-1", "kind": "allow_once"}],
            }
        )
        assert perm_resp == {"outcome": {"outcome": "cancelled"}}
        assert service.status()["pending_permissions"] == []

        await agent.enqueue("A 新回合", reply_to="chat_a")
        release_b.set()
        for _ in range(80):
            if service.status()["active_turns_count"] == 0 and not agent.inbox:
                break
            await asyncio.sleep(0.02)
        assert ("new", "ext-sess-3") in conns[0].opened
        assert ("resume", "ext-sess-1") not in conns[0].opened
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_max_chat_sessions_enforced_and_lru_preserves_resumable_sid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发上限受 max_chat_sessions 约束，且支持恢复时 LRU 驱逐保留持久化 session_id。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=1, max_concurrent_turns=3)
    service = _make_service(tmp_path, monkeypatch, cfg)
    conns = _install_fake_transport(monkeypatch)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    assert agent.effective_max_concurrent_turns == 1

    await agent.enqueue("A1", reply_to="chat_a")
    await agent.run_turn()
    assert conns[0].opened == [("new", "ext-sess-1")]

    await agent.enqueue("B1", reply_to="chat_b")
    await agent.run_turn()
    assert conns[0].closed_sessions == ["ext-sess-1"]
    assert agent.backend_state["sessions"]["chat_a"]["session_id"] == "ext-sess-1"

    await agent.enqueue("A2", reply_to="chat_a")
    await agent.run_turn()
    assert ("resume", "ext-sess-1") in conns[0].opened

    agent._get_session("chat_a").active = True
    try:
        with pytest.raises(RuntimeError, match="max_chat_sessions"):
            await agent.connect("chat_c")
    finally:
        agent._get_session("chat_a").active = False
    await agent.close()


@pytest.mark.asyncio
async def test_select_model_failure_does_not_commit_session_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """select_model 失败后不得登记会话，重试必须重新校验选模。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_model="bad-model")
    service = _make_service(tmp_path, monkeypatch, cfg)
    select_calls = 0

    class _FailModelConn(_FakeACPConnection):
        async def select_model(self, *args: Any, **kwargs: Any) -> None:
            nonlocal select_calls
            select_calls += 1
            raise ValueError("外部 Agent 未提供 model 配置选项")

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", lambda update: _FailModelConn(update))
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    with pytest.raises(ValueError, match="model"):
        await agent.connect("chat_a")
    assert agent._open_session_id("chat_a") is None
    assert "session_id" not in agent.backend_state.get("sessions", {}).get("chat_a", {})

    with pytest.raises(ValueError, match="model"):
        await agent.connect("chat_a")
    assert select_calls == 2
    await agent.close()


@pytest.mark.asyncio
async def test_session_load_timeout_drops_late_replay_and_resume_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """session/load 超时后撤销临时映射丢弃迟到回放；resume 返回 -32601 时回退 session/load。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=1.0)
    service = _make_service(tmp_path, monkeypatch, cfg)

    class _FallbackConn(_FakeACPConnection):
        def __init__(self, update: Any) -> None:
            super().__init__(
                update,
                capabilities={
                    "mcpCapabilities": {"http": True},
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                },
            )
            self.calls: List[Tuple[str, Optional[str]]] = []
            self.fail_load_once = True

        async def open_session(
            self,
            cwd: str,
            mount: Optional[Dict[str, Any]],
            session_id: Optional[str],
            timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            self.calls.append((resume_method, session_id))
            if session_id == "sid-timeout" and resume_method == "load" and self.fail_load_once:
                self.fail_load_once = False
                raise asyncio.TimeoutError()
            if session_id == "sid-fallback" and resume_method == "resume":
                raise ACPRequestError({"code": -32601, "message": "Method not found"})
            if session_id == "sid-fallback" and resume_method == "load":
                await self.update(
                    {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "应被屏蔽的回放文本"},
                        },
                    }
                )
                return {"sessionId": session_id}
            return await super().open_session(cwd, mount, session_id, timeout)

    conns: List[_FallbackConn] = []

    def factory(update: Any) -> _FallbackConn:
        c = _FallbackConn(update)
        conns.append(c)
        return c

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.connect("chat_keep")

    agent.backend_state.setdefault("sessions", {})["chat_timeout"] = {"session_id": "sid-timeout"}
    agent.capabilities = {"mcpCapabilities": {"http": True}, "loadSession": True}
    with pytest.raises(asyncio.TimeoutError):
        await agent.connect("chat_timeout")
    assert agent._find_session_by_id("sid-timeout") is None
    await conns[0].update(
        {
            "sessionId": "sid-timeout",
            "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "迟到回放泄漏"}},
        }
    )
    await agent.history.flush()
    assert agent.history.events(0) == []

    agent.capabilities = {
        "mcpCapabilities": {"http": True},
        "loadSession": True,
        "sessionCapabilities": {"resume": {}, "close": {}},
    }
    agent.backend_state["sessions"]["chat_fb"] = {"session_id": "sid-fallback"}
    _conn_fb, sid = await agent.connect("chat_fb")
    assert sid == "sid-fallback"
    assert ("resume", "sid-fallback") in conns[0].calls
    assert ("load", "sid-fallback") in conns[0].calls
    await agent.history.flush()
    assert agent.history.events(0) == []
    await agent.close()


@pytest.mark.asyncio
async def test_history_cursor_continues_past_1000_events_and_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内存历史满 1,000 条后游标继续单调推进不卡死，且越界游标触发 history_reset。"""
    history = AgentHistory(tmp_path / "hist")
    history.load()
    for i in range(AgentHistory.MAX_IN_MEMORY_RECORDS + 3):
        history._append(
            {
                "id": f"rec-{i}",
                "time": "2026-12-10T00:00:00+08:00",
                "kind": "step",
                "items": [{"item_type": "AssistantMessageItem", "meta": {"logical_turn_id": "t"}, "parts": []}],
            }
        )
    assert history.base_index == 3
    assert history.next_index == AgentHistory.MAX_IN_MEMORY_RECORDS + 3
    tail = history.events(after=AgentHistory.MAX_IN_MEMORY_RECORDS)
    assert [ev["id"] for ev in tail] == [
        f"rec-{AgentHistory.MAX_IN_MEMORY_RECORDS}",
        f"rec-{AgentHistory.MAX_IN_MEMORY_RECORDS + 1}",
        f"rec-{AgentHistory.MAX_IN_MEMORY_RECORDS + 2}",
    ]
    assert [ev["index"] for ev in tail] == [
        AgentHistory.MAX_IN_MEMORY_RECORDS,
        AgentHistory.MAX_IN_MEMORY_RECORDS + 1,
        AgentHistory.MAX_IN_MEMORY_RECORDS + 2,
    ]

    service = _make_service(tmp_path / "svc", monkeypatch, AgentConfig(enabled=True))
    agent = AcpAgent(service)
    agent.history = history
    service.agent = agent
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _run_local(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
    resp = await agent_router.events(after=99999)
    assert resp["history_reset"] is True
    assert resp["history_base_index"] == 3
    assert resp["history_next_index"] == AgentHistory.MAX_IN_MEMORY_RECORDS + 3
    assert len(resp["events"]) == AgentHistory.MAX_IN_MEMORY_RECORDS


@pytest.mark.asyncio
async def test_duplicate_plan_idle_watchdog_multi_plan_id_utf8_truncation_and_stderr_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重复计划不续命 idle、多 planId 独立、used/size 用量、UTF-8 字节截断与 stderr 脱敏。"""
    cjk_out = _bound_tool_output({"text": "中" * 16384})
    assert len(cjk_out.encode("utf-8")) <= 16384
    assert "[truncated " in cjk_out
    surrogate_out = _bound_tool_output({"text": "bad-\ud800-tail"})
    assert "bad-" in surrogate_out

    redacted = sanitize_acp_stderr(
        '{"api_key": "secret with spaces \\"quote\\" tail"} https://user:pass@example.com/hook?token=abc999&ok=1 '
        + ("a" * 6000)
    )
    assert "secret" not in redacted
    assert "spaces" not in redacted
    assert "tail" not in redacted
    assert "user:pass" not in redacted
    assert "abc999" not in redacted
    assert "ok=1" in redacted
    assert len(redacted) <= 4200
    truncated_tail = sanitize_acp_stderr("x" * 4085 + '"token":"unterminated_secret_val')
    assert "unterminated_secret_val" not in truncated_tail

    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_p2", "ext-p2")
    agent.tracker.mark_running("chat_p2", "chat_p2", ["t-p2"], "ext-p2")
    activity = asyncio.Event()
    agent._get_session("chat_p2").activity_event = activity

    plan_payload = {
        "sessionId": "ext-p2",
        "update": {
            "sessionUpdate": "plan_update",
            "plan": {"planId": "p1", "type": "items", "entries": [{"content": "计划 1", "status": "in_progress"}]},
        },
    }
    await agent._update(plan_payload)
    assert activity.is_set() is True
    activity.clear()

    await agent._update(plan_payload)
    assert activity.is_set() is False

    await agent._update(
        {
            "sessionId": "ext-p2",
            "update": {
                "sessionUpdate": "plan_update",
                "plan": {"planId": "p2", "type": "items", "entries": [{"content": "计划 2", "status": "pending"}]},
            },
        }
    )
    await agent._update({"sessionId": "ext-p2", "update": {"sessionUpdate": "plan_removed", "planId": "p1"}})
    await agent._update(
        {"sessionId": "ext-p2", "update": {"sessionUpdate": "usage_update", "used": 8192, "size": 128000}}
    )
    await agent._update(
        {
            "sessionId": "ext-p2",
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "tc-inc-1",
                "title": "grep_code",
                "status": "in_progress",
            },
        }
    )
    await agent._update(
        {
            "sessionId": "ext-p2",
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc-inc-1",
                "rawOutput": {"partial": "line1"},
            },
        }
    )
    snap = agent.tracker.snapshot(inbox=[], scope_resolver=lambda x: x, chat_name_resolver=lambda c: c)
    assert [entry["content"] for entry in snap["sessions"][0]["plan"]] == ["计划 2"]
    assert snap["sessions"][0]["usage"] == {"context_used": 8192, "context_size": 128000}
    assert snap["sessions"][0]["active_tool"] == "grep_code"
    assert snap["active_tasks"][0]["tool_calls_count"] == 1


@pytest.mark.asyncio
async def test_concurrent_turn_failures_do_not_cross_deliver_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发双聊天失败时，A 的失败通知绝不会被 B 覆写的全局 self.error 串发。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg, chat_names={"chat_a": "群 A", "chat_b": "群 B"})
    a_entered_persist = asyncio.Event()
    b_finished_persist = asyncio.Event()
    orig_persist = service.persist
    persist_calls = 0

    async def slow_persist_for_a() -> None:
        nonlocal persist_calls
        persist_calls += 1
        call_no = persist_calls
        await orig_persist()
        if call_no == 1:
            a_entered_persist.set()
            await asyncio.wait_for(b_finished_persist.wait(), timeout=2.0)
        elif call_no == 2:
            b_finished_persist.set()

    service.persist = slow_persist_for_a  # type: ignore[method-assign]
    delivered: List[Tuple[str, str]] = []

    async def fake_report_failure(_svc: Any, target: str, _task_ids: List[str], error: str) -> None:
        delivered.append((target, error))

    monkeypatch.setattr("src.agent.messaging.report_failure", fake_report_failure)

    class _FailAgent:
        async def run_batch(self, scope_key: str, batch: List[Dict[str, Any]]) -> None:
            if scope_key == "chat_b":
                await asyncio.wait_for(a_entered_persist.wait(), timeout=2.0)
                raise AgentTurnError("CHAT_B_SECRET_ERROR", batch, scope_key=scope_key)
            raise AgentTurnError("CHAT_A_OWN_ERROR", batch, scope_key=scope_key)

    fake_agent = _FailAgent()
    await asyncio.gather(
        service._execute_scope_turn(fake_agent, "chat_a", [{"id": "t-a", "reply_to": "chat_a"}]),  # type: ignore[arg-type]
        service._execute_scope_turn(fake_agent, "chat_b", [{"id": "t-b", "reply_to": "chat_b"}]),  # type: ignore[arg-type]
    )
    by_target = dict(delivered)
    assert by_target["chat_a"] == "CHAT_A_OWN_ERROR"
    assert by_target["chat_b"] == "CHAT_B_SECRET_ERROR"


@pytest.mark.asyncio
async def test_history_reload_generation_triggers_reset_at_exact_1000_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """页面停在 after=1000 时若服务端重载出新记录，generation 变化必须强制 history_reset。"""
    hist_root = tmp_path / "hist_gen"
    h1 = AgentHistory(hist_root)
    h1.load()
    for i in range(AgentHistory.MAX_IN_MEMORY_RECORDS):
        h1._append(
            {
                "id": f"old-{i}",
                "time": "2026-12-10T00:00:00+08:00",
                "kind": "step",
                "items": [{"item_type": "AssistantMessageItem", "meta": {"logical_turn_id": "t"}, "parts": []}],
            }
        )
    gen1 = h1.generation
    assert h1.next_index == AgentHistory.MAX_IN_MEMORY_RECORDS

    h1._append(
        {
            "id": "brand-new-after-1000",
            "time": "2026-12-10T00:00:01+08:00",
            "kind": "step",
            "items": [{"item_type": "AssistantMessageItem", "meta": {"logical_turn_id": "t"}, "parts": []}],
        }
    )
    h2 = AgentHistory(hist_root)
    h2.load()
    assert h2.next_index == AgentHistory.MAX_IN_MEMORY_RECORDS
    assert h2.generation != gen1

    service = _make_service(tmp_path / "svc_gen", monkeypatch, AgentConfig(enabled=True))
    agent = AcpAgent(service)
    agent.history = h2
    service.agent = agent
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _run_local(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
    resp = await agent_router.events(after=AgentHistory.MAX_IN_MEMORY_RECORDS, generation=gen1)
    assert resp["history_reset"] is True
    assert resp["history_generation"] == h2.generation
    assert resp["events"][-1]["id"] == "brand-new-after-1000"


@pytest.mark.asyncio
async def test_duplicate_cancel_does_not_interrupt_cleanup_and_end_turn_not_acked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重复 cancel_task 不打断首次清理，且对端返回 end_turn 时 acknowledged 必须为 False。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=1.0)
    service = _make_service(tmp_path, monkeypatch, cfg)
    started = asyncio.Event()
    release_end = asyncio.Event()

    async def handler(
        _conn: _FakeACPConnection, _sid: str, _prompt: List[Dict[str, Any]], cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        started.set()
        await asyncio.wait_for(cancel_event.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        release_end.set()
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("竞态取消测试", reply_to="chat_a")
        await asyncio.wait_for(started.wait(), timeout=2.0)
        r1, r2 = await asyncio.gather(
            service.cancel_task(caller_chat_id="chat_a"),
            service.cancel_task(caller_chat_id="chat_a"),
        )
        assert release_end.is_set()
        assert r1["cancelled"] is True
        assert r1["acknowledged"] is False
        assert r1["session_detached"] is False
        assert r2["cancelled"] is True
        assert r2["acknowledged"] is False
        assert r2["session_detached"] is False
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_cancelled_image_task_during_context_does_not_pause_global_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """context() 等待期间被取消的图片任务不得触发图片能力报错和全局暂停。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    _install_fake_transport(
        monkeypatch,
        capabilities={"mcpCapabilities": {"http": True}, "promptCapabilities": {"image": False}},
    )
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    img_item = ContextItemBuilder().set_role(RoleType.User).add_image_content("png", "iVBORw0KGgo=").build()
    record = await agent.record("user", [img_item], scope_key="chat_img", chat_id="chat_img")
    record["reply_to"] = "chat_img"
    agent.inbox.append(record)
    agent.tracker.register_queued(record["id"], "chat_img", "chat_img", "[图片]")
    await agent.save()

    async def cancelling_context() -> str:
        await agent.cancel_queued(record["id"], chat_id="chat_img")
        return "ctx"

    service.context = cancelling_context  # type: ignore[method-assign]
    await service._execute_scope_turn(agent, "chat_img", [record])
    assert service.paused is False
    assert service.error == ""
    await agent.close()


@pytest.mark.asyncio
async def test_cancel_receipt_during_flush_and_single_turn_unacked_cancel_no_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刷盘期间二次取消仍返回一致回执；单活跃回合未确认取消摘除会话后不暂停全局队列。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=0.08)
    service = _make_service(tmp_path, monkeypatch, cfg)
    first_started = asyncio.Event()
    second_done = asyncio.Event()
    flush_entered = asyncio.Event()
    release_flush = asyncio.Event()
    prompt_count = 0

    async def handler(
        _conn: _FakeACPConnection, _sid: str, _prompt: List[Dict[str, Any]], _cancel_event: asyncio.Event
    ) -> Dict[str, Any]:
        nonlocal prompt_count
        prompt_count += 1
        if prompt_count == 1:
            first_started.set()
            await asyncio.sleep(5.0)
            return {"stopReason": "end_turn"}
        second_done.set()
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        orig_flush = agent.history.flush
        flush_blocked_once = False

        async def gated_flush() -> None:
            nonlocal flush_blocked_once
            if not flush_blocked_once:
                flush_blocked_once = True
                flush_entered.set()
                await asyncio.wait_for(release_flush.wait(), timeout=2.0)
            await orig_flush()

        agent.history.flush = gated_flush  # type: ignore[method-assign]
        await agent.enqueue("第一轮卡死任务", reply_to="chat_a")
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        cancel_first = asyncio.create_task(service.cancel_task(caller_chat_id="chat_a"))
        await asyncio.wait_for(flush_entered.wait(), timeout=2.0)
        cancel_second = asyncio.create_task(service.cancel_task(caller_chat_id="chat_a"))
        await asyncio.sleep(0.02)
        release_flush.set()
        r1, r2 = await asyncio.gather(cancel_first, cancel_second)

        assert r1["acknowledged"] is False and r1["session_detached"] is True
        assert r2["acknowledged"] is False and r2["session_detached"] is True
        assert service.paused is False

        await agent.enqueue("第二轮恢复任务", reply_to="chat_b")
        await asyncio.wait_for(second_done.wait(), timeout=2.0)
        assert service.paused is False
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_cancelled_reset_retains_unclosed_remote_session_and_reserves_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reset_scope 在 session/close 中途被取消时仍计入未关闭会话，且准入预留防止超收。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg)
    reset_close_started = asyncio.Event()

    class _SlowResetConn(_FakeACPConnection):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close":
                reset_close_started.set()
                await asyncio.sleep(5.0)
                return {}
            return await super().request(method, params, timeout)

    monkeypatch.setattr(
        "src.agent.acp_agent.ACPConnection",
        lambda update: _SlowResetConn(
            update,
            capabilities={
                "mcpCapabilities": {"http": True},
                "sessionCapabilities": {"close": {}},
                "loadSession": True,
            },
        ),
    )
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    _conn_a, sid_a = await agent.connect("chat_a")
    reset_task = asyncio.create_task(agent.reset_scope("chat_a"))
    await asyncio.wait_for(reset_close_started.wait(), timeout=2.0)
    reset_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reset_task
    assert sid_a in agent._unclosed_remote_sessions

    await agent.enqueue("task 1", reply_to="chat_x")
    await agent.enqueue("task 2", reply_to="chat_y")
    first_pick = agent.select_next_runnable_batch(busy_scopes=set())
    assert first_pick is not None and first_pick[0] == "chat_x"
    assert agent.select_next_runnable_batch(busy_scopes={"chat_x"}) is None
    await agent.close()


@pytest.mark.asyncio
async def test_full_capacity_without_close_prevents_starvation_of_older_queued_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无 session/close 能力且满容时，排在后面的已打开会话不得插队饿死更早排队的新会话。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    agent.connection = _FakeACPConnection(
        agent._update, capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {}}
    )  # type: ignore[assignment]
    agent.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {}}
    agent._bind_open_session("chat_a", "sid-open-a")
    agent._bind_open_session("chat_b", "sid-open-b")

    await agent.enqueue("older new scope", reply_to="chat_c")
    await agent.enqueue("newer open scope", reply_to="chat_b")
    assert agent.select_next_runnable_batch(busy_scopes={"chat_a"}) is None
    drained_pick = agent.select_next_runnable_batch(busy_scopes=set())
    assert drained_pick is not None and drained_pick[0] == "chat_c"


@pytest.mark.asyncio
async def test_interrupted_transport_recycle_preserves_ownership_until_close_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_recycle_transport_locked 在 close() 期间被外部取消，不得提前清空 connection 或提前建新连接。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, max_concurrent_turns=2)
    service = _make_service(tmp_path, monkeypatch, cfg)
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    created_conns: List[_FakeACPConnection] = []

    class _SlowCloseConn(_FakeACPConnection):
        async def close(self, timeout: float) -> None:
            close_started.set()
            await asyncio.wait_for(release_close.wait(), timeout=2.0)
            await super().close(timeout)

    def factory(update: Any) -> _SlowCloseConn:
        conn = _SlowCloseConn(update, capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {}})
        created_conns.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    _conn_a, sid_a = await agent.connect("chat_a")
    old_conn = agent.connection
    assert old_conn is not None

    recycle_caller = asyncio.create_task(agent._recycle_transport_locked())
    await asyncio.wait_for(close_started.wait(), timeout=2.0)
    recycle_caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await recycle_caller
    assert agent.connection is old_conn
    assert sid_a in agent._unclosed_remote_sessions
    assert len(created_conns) == 1

    reconnect_task = asyncio.create_task(agent.connect("chat_z"))
    await asyncio.sleep(0.03)
    assert len(created_conns) == 1
    release_close.set()
    await asyncio.wait_for(reconnect_task, timeout=2.0)
    assert len(created_conns) == 2
    assert agent._unclosed_remote_sessions == set()
    await agent.close()


@pytest.mark.asyncio
async def test_preclaim_scope_cancel_drops_original_batch_and_runs_followup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """准备上下文期按 scope_key 取消，原批次从 inbox 移除且不再执行，后续新入队任务正常执行。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    ctx_entered = asyncio.Event()
    prompts_seen: List[str] = []
    follow_done = asyncio.Event()

    async def handler(
        _conn: _FakeACPConnection, _sid: str, prompt: List[Dict[str, Any]], _cancel: asyncio.Event
    ) -> Dict[str, Any]:
        joined = "\n".join(str(part.get("text", "")) for part in prompt if part.get("type") == "text")
        prompts_seen.append(joined)
        if "后续保留任务" in joined:
            follow_done.set()
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        orig_ctx = service.context
        block_first = True

        async def slow_first_context() -> str:
            nonlocal block_first
            if block_first:
                block_first = False
                ctx_entered.set()
                await asyncio.sleep(5.0)
            return await orig_ctx()

        service.context = slow_first_context  # type: ignore[method-assign]
        t_cancelled = await agent.enqueue("应该被取消的原任务", reply_to="chat_a")
        await asyncio.wait_for(ctx_entered.wait(), timeout=2.0)
        t_follow = await agent.enqueue("后续保留任务", reply_to="chat_a")
        res = await service.cancel_task(scope_key="chat_a")
        assert res["cancelled"] is True
        await asyncio.wait_for(follow_done.wait(), timeout=2.0)
        assert all("应该被取消的原任务" not in text for text in prompts_seen)
        tracked_old = agent.tracker.find_task(t_cancelled)
        assert tracked_old is not None and tracked_old.status == "cancelled"
        tracked_new = agent.tracker.find_task(t_follow)
        assert tracked_new is not None and tracked_new.status in {"running", "completed"}
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_duplicate_task_id_cancel_during_flush_returns_consistent_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刷盘期间按同一 task_id 重复取消返回一致回执，绝不抛 ValueError/400。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=0.08)
    service = _make_service(tmp_path, monkeypatch, cfg)
    started = asyncio.Event()
    flush_entered = asyncio.Event()
    release_flush = asyncio.Event()

    async def handler(
        _conn: _FakeACPConnection, _sid: str, _prompt: List[Dict[str, Any]], _cancel: asyncio.Event
    ) -> Dict[str, Any]:
        started.set()
        await asyncio.sleep(5.0)
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        orig_flush = agent.history.flush
        blocked = False

        async def gated_flush() -> None:
            nonlocal blocked
            if not blocked:
                blocked = True
                flush_entered.set()
                await asyncio.wait_for(release_flush.wait(), timeout=2.0)
            await orig_flush()

        agent.history.flush = gated_flush  # type: ignore[method-assign]
        tid = await agent.enqueue("按 task_id 重复取消测试", reply_to="chat_a")
        await asyncio.wait_for(started.wait(), timeout=2.0)
        c1 = asyncio.create_task(service.cancel_task(task_id=tid, scope_key="chat_a"))
        await asyncio.wait_for(flush_entered.wait(), timeout=2.0)
        c2 = asyncio.create_task(service.cancel_task(task_id=tid, scope_key="chat_a"))
        await asyncio.sleep(0.02)
        release_flush.set()
        r1, r2 = await asyncio.gather(c1, c2)
        assert r1["acknowledged"] is False and r1["session_detached"] is True
        assert r2["acknowledged"] is False and r2["session_detached"] is True
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_cancelled_session_new_reaps_late_sid_and_model_retry_clears_unclosed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消 session/new 预留名额并在迟到返回后回收；saved_sid 选模失败同连接重试清空未关标记；reset 唤醒调度器。"""
    cfg = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        max_chat_sessions=2,
        max_concurrent_turns=2,
        acp_model="target-model",
    )
    service = _make_service(tmp_path, monkeypatch, cfg)
    open_b_entered = asyncio.Event()
    release_open_b = asyncio.Event()
    closed_sids: List[str] = []
    fail_model_once = True

    class _ReapConn(_FakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Optional[Dict[str, Any]],
            session_id: Optional[str],
            timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            _ = resume_method
            if session_id is None and self._seq == 1:
                open_b_entered.set()
                await asyncio.wait_for(release_open_b.wait(), timeout=2.0)
            res = await super().open_session(cwd, mount, session_id, timeout)
            res["configOptions"] = [{"id": "model", "category": "model", "type": "select", "currentValue": "base"}]
            return res

        async def select_model(self, config: AgentConfig, session: Dict[str, Any], session_id: str) -> None:
            nonlocal fail_model_once
            _ = (config, session)
            if session_id == "saved-sid-retry" and fail_model_once:
                fail_model_once = False
                raise RuntimeError("transient model switch failure")

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close":
                closed_sids.append(str(params.get("sessionId") or ""))
                return {}
            return await super().request(method, params, timeout)

    monkeypatch.setattr(
        "src.agent.acp_agent.ACPConnection",
        lambda update: _ReapConn(
            update,
            capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "resume": {}}},
        ),
    )
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    _conn_a, sid_a = await agent.connect("chat_a")
    agent._get_session("chat_a").active = True
    open_b_task = asyncio.create_task(agent.connect("chat_b"))
    await asyncio.wait_for(open_b_entered.wait(), timeout=2.0)
    open_b_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await open_b_task
    assert len(agent._pending_open_slots) == 1
    assert agent._can_schedule_scope("chat_c", {"chat_a"}) is False
    service._wake.clear()
    release_open_b.set()
    for _ in range(40):
        if not agent._pending_open_slots and not agent._unclosed_remote_sessions:
            break
        await asyncio.sleep(0.02)
    assert agent._pending_open_slots == set()
    assert agent._unclosed_remote_sessions == set()
    assert any(sid != sid_a for sid in closed_sids)
    assert service._wake.is_set() is True

    agent.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}}}
    agent._session_record("chat_retry")["session_id"] = "saved-sid-retry"
    with pytest.raises(RuntimeError, match="transient model switch failure"):
        await agent.connect("chat_retry")
    assert "saved-sid-retry" in agent._unclosed_remote_sessions
    assert "saved-sid-retry" not in agent._abandoned_sessions
    _conn_rebound, rebound_sid = await agent.connect("chat_retry")
    assert rebound_sid == "saved-sid-retry"
    assert agent._open_session_id("chat_retry") == "saved-sid-retry"
    assert "saved-sid-retry" not in agent._unclosed_remote_sessions
    assert "saved-sid-retry" not in agent._abandoned_sessions

    agent.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "resume": {}}}
    service._wake.clear()
    await agent.reset_scope("chat_retry")
    assert "saved-sid-retry" in closed_sids
    assert service._wake.is_set() is True
    agent._get_session("chat_a").active = False
    await agent.close()


@pytest.mark.asyncio
async def test_prestart_turn_cleanup_wakes_scheduler_for_next_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发上限为 1，A 在协程启动前被取消并由 _cleanup_finished_turn 释放槽位时必须唤醒调度器执行 B。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=1, max_chat_sessions=2)
    service = _make_service(tmp_path, monkeypatch, cfg)
    b_done = asyncio.Event()

    async def handler(
        _conn: _FakeACPConnection, _sid: str, prompt: List[Dict[str, Any]], _cancel: asyncio.Event
    ) -> Dict[str, Any]:
        joined = "\n".join(str(part.get("text", "")) for part in prompt if part.get("type") == "text")
        if "任务B" in joined:
            b_done.set()
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("任务A", reply_to="chat_a")
        await agent.enqueue("任务B", reply_to="chat_b")
        service._wake.clear()
        orig_turn = service._active_turns.get("chat_a")
        if orig_turn is not None:
            await service.cancel_task(scope_key="chat_a")
        else:
            dummy = asyncio.create_task(asyncio.sleep(10.0))
            dummy.cancel()
            await asyncio.gather(dummy, return_exceptions=True)
            service._active_turns["chat_a"] = _ActiveTurn(task=dummy, token="tok-prestart", batch_ids=[], chats=set())
            service._wake.clear()
            service._cleanup_finished_turn(agent, "chat_a", dummy, "tok-prestart")
            assert service._wake.is_set() is True
        await asyncio.wait_for(b_done.wait(), timeout=2.0)
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_repeated_queued_task_cancel_does_not_cancel_sibling_in_same_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同批 [A, B] 尚未认领时，重复取消 task_id=A 绝不能升级为整轮取消误删 B。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    ctx_entered = asyncio.Event()
    release_ctx = asyncio.Event()
    b_prompt_seen = asyncio.Event()
    prompts: List[str] = []

    async def handler(
        _conn: _FakeACPConnection, _sid: str, prompt: List[Dict[str, Any]], _cancel: asyncio.Event
    ) -> Dict[str, Any]:
        joined = "\n".join(str(part.get("text", "")) for part in prompt if part.get("type") == "text")
        prompts.append(joined)
        if "批次任务B" in joined:
            b_prompt_seen.set()
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=handler)
    await service._reload()
    try:
        agent = service.require_agent()
        orig_ctx = service.context
        blocked_once = False

        async def slow_ctx() -> str:
            nonlocal blocked_once
            if not blocked_once:
                blocked_once = True
                ctx_entered.set()
                await asyncio.wait_for(release_ctx.wait(), timeout=2.0)
            return await orig_ctx()

        service.context = slow_ctx  # type: ignore[method-assign]
        await service.control("pause")
        tid_a = await agent.enqueue("批次任务A", reply_to="chat_batch")
        tid_b = await agent.enqueue("批次任务B", reply_to="chat_batch")
        await service.control("resume")
        await asyncio.wait_for(ctx_entered.wait(), timeout=2.0)

        first_cancel = await service.cancel_task(task_id=tid_a, caller_chat_id="chat_batch")
        assert first_cancel["stage"] == "queued"
        with pytest.raises(ValueError, match="cancelled"):
            await service.cancel_task(task_id=tid_a, caller_chat_id="chat_batch")
        release_ctx.set()
        await asyncio.wait_for(b_prompt_seen.wait(), timeout=2.0)
        assert all("批次任务A" not in p for p in prompts)
        tb = agent.tracker.find_task(tid_b)
        assert tb is not None and tb.status in {"running", "completed"}
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_late_reap_close_serializes_before_next_connect_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """恢复 saved_sid 被取消后，迟到 session/close 尚未结束前，下一轮 connect 必须等待其关闭后再重绑。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2)
    service = _make_service(tmp_path, monkeypatch, cfg)
    resume_started = asyncio.Event()
    release_first_resume = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    events_order: List[str] = []
    resume_calls = 0

    class _SerialConn(_FakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Optional[Dict[str, Any]],
            session_id: Optional[str],
            timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal resume_calls
            _ = resume_method
            if session_id == "sid-serial":
                resume_calls += 1
                if resume_calls == 1:
                    events_order.append("resume-1-start")
                    resume_started.set()
                    await asyncio.wait_for(release_first_resume.wait(), timeout=2.0)
                    events_order.append("resume-1-done")
                    return {"sessionId": "sid-serial"}
                events_order.append("resume-2-start")
                return {"sessionId": "sid-serial"}
            return await super().open_session(cwd, mount, session_id, timeout)

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close" and params.get("sessionId") == "sid-serial":
                events_order.append("close-start")
                close_started.set()
                await asyncio.wait_for(release_close.wait(), timeout=2.0)
                events_order.append("close-done")
                return {}
            return await super().request(method, params, timeout)

    monkeypatch.setattr(
        "src.agent.acp_agent.ACPConnection",
        lambda update: _SerialConn(
            update,
            capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "resume": {}}},
        ),
    )
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.connect("chat_sib")
    agent._get_session("chat_sib").active = True
    agent._session_record("chat_ser")["session_id"] = "sid-serial"

    t_first = asyncio.create_task(agent.connect("chat_ser"))
    await asyncio.wait_for(resume_started.wait(), timeout=2.0)
    t_first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_first
    release_first_resume.set()
    await asyncio.wait_for(close_started.wait(), timeout=2.0)
    assert agent._can_schedule_scope("chat_ser", {"chat_sib"}) is False

    t_second = asyncio.create_task(agent.connect("chat_ser"))
    await asyncio.sleep(0.03)
    assert "resume-2-start" not in events_order
    release_close.set()
    _conn_final, sid_final = await asyncio.wait_for(t_second, timeout=2.0)
    assert sid_final == "sid-serial"
    assert events_order.index("close-done") < events_order.index("resume-2-start")
    assert agent._open_session_id("chat_ser") == "sid-serial"
    agent._get_session("chat_sib").active = False
    await agent.close()


@pytest.mark.asyncio
async def test_queued_cancel_save_race_with_pause_keeps_sibling_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同批 [A, B] 取消 A 写盘期间发生并发取消重试，绝不能误删同批任务 B。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    ctx_entered = asyncio.Event()
    save_entered = asyncio.Event()
    release_save = asyncio.Event()

    _install_fake_transport(monkeypatch)
    await service._reload()
    try:
        agent = service.require_agent()
        orig_ctx = service.context
        blocked_ctx = False

        async def slow_ctx() -> str:
            nonlocal blocked_ctx
            if not blocked_ctx:
                blocked_ctx = True
                ctx_entered.set()
                await asyncio.sleep(5.0)
            return await orig_ctx()

        service.context = slow_ctx  # type: ignore[method-assign]
        await service.control("pause")
        tid_a = await agent.enqueue("排队A", reply_to="chat_race")
        tid_b = await agent.enqueue("排队B", reply_to="chat_race")
        await service.control("resume")
        await asyncio.wait_for(ctx_entered.wait(), timeout=2.0)

        orig_save = agent.save
        gate_next_save = True

        async def gated_save() -> None:
            nonlocal gate_next_save
            if gate_next_save:
                gate_next_save = False
                save_entered.set()
                await asyncio.wait_for(release_save.wait(), timeout=2.0)
            await orig_save()

        agent.save = gated_save  # type: ignore[method-assign]
        first_cancel_task = asyncio.create_task(service.cancel_task(task_id=tid_a, caller_chat_id="chat_race"))
        await asyncio.wait_for(save_entered.wait(), timeout=2.0)
        service._active_turns["chat_race"].cancelled = True
        with pytest.raises(ValueError, match="cancelled"):
            await service.cancel_task(task_id=tid_a, caller_chat_id="chat_race")
        release_save.set()
        first_res = await first_cancel_task
        assert first_res["stage"] == "queued"
        assert any(rec["id"] == tid_b for rec in agent.inbox)
        tb = agent.tracker.find_task(tid_b)
        assert tb is not None and tb.status == "queued"
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_late_close_timeout_abandons_sid_until_transport_recycles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """迟到 session/close 超时后，必须将 saved_sid 标为已放弃，禁止同连接重绑直到兄弟排空并回收连接。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, acp_timeout=0.08)
    service = _make_service(tmp_path, monkeypatch, cfg)
    resume_entered = asyncio.Event()
    release_resume = asyncio.Event()
    close_timed_out = asyncio.Event()
    created_conns: List[_FakeACPConnection] = []

    class _CloseTimeoutConn(_FakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Optional[Dict[str, Any]],
            session_id: Optional[str],
            timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            _ = resume_method
            if session_id == "sid-close-to" and not resume_entered.is_set():
                resume_entered.set()
                await asyncio.wait_for(release_resume.wait(), timeout=2.0)
                return {"sessionId": "sid-close-to"}
            return await super().open_session(cwd, mount, session_id, timeout)

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close" and params.get("sessionId") == "sid-close-to":
                close_timed_out.set()
                raise asyncio.TimeoutError()
            return await super().request(method, params, timeout)

    def factory(update: Any) -> _CloseTimeoutConn:
        conn = _CloseTimeoutConn(
            update,
            capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "resume": {}}},
        )
        created_conns.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.connect("chat_sib")
    agent._get_session("chat_sib").active = True
    agent._session_record("chat_tc")["session_id"] = "sid-close-to"

    t_aborted = asyncio.create_task(agent.connect("chat_tc"))
    await asyncio.wait_for(resume_entered.wait(), timeout=2.0)
    t_aborted.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_aborted
    release_resume.set()
    await asyncio.wait_for(close_timed_out.wait(), timeout=2.0)
    for _ in range(40):
        if "sid-close-to" not in agent._reaping_saved_sids:
            break
        await asyncio.sleep(0.02)
    assert "sid-close-to" in agent._abandoned_sessions
    assert agent._can_schedule_scope("chat_tc", {"chat_sib"}) is False
    with pytest.raises(AgentCapacityDeferredError):
        await agent.connect("chat_tc")
    assert len(created_conns) == 1

    agent._get_session("chat_sib").active = False
    _conn_recovered, recovered = await agent.connect("chat_tc")
    assert recovered == "sid-close-to"
    assert len(created_conns) == 2
    assert "sid-close-to" not in agent._abandoned_sessions
    await agent.close()


@pytest.mark.asyncio
async def test_cancelled_lru_eviction_abandons_idle_sid_and_recycles_on_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LRU 淘汰发出 session/close 期间遭遇取消，必须标记为已放弃并禁止同连接直接复用。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=1)
    service = _make_service(tmp_path, monkeypatch, cfg)
    evict_close_started = asyncio.Event()
    conns: List[_FakeACPConnection] = []

    class _EvictCancelConn(_FakeACPConnection):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close":
                evict_close_started.set()
                await asyncio.sleep(5.0)
                return {}
            return await super().request(method, params, timeout)

    def factory(update: Any) -> _EvictCancelConn:
        c = _EvictCancelConn(
            update,
            capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}, "resume": {}}},
        )
        conns.append(c)
        return c

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    _conn_idle, sid_idle = await agent.connect("chat_idle")
    agent._get_session("chat_other_active").active = True
    evict_task = asyncio.create_task(agent.connect("chat_new"))
    await asyncio.wait_for(evict_close_started.wait(), timeout=2.0)
    evict_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await evict_task
    assert agent._open_session_id("chat_idle") is None
    assert sid_idle in agent._abandoned_sessions
    assert sid_idle in agent._unclosed_remote_sessions
    agent._get_session("chat_other_active").active = False
    _conn_reopened, reopened = await agent.connect("chat_idle")
    assert reopened == sid_idle
    assert len(conns) == 2
    await agent.close()


@pytest.mark.asyncio
async def test_concurrent_cancel_and_reset_uses_fresh_session_for_queued_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消收尾期间发起 reset_session()，同会话排队中的下一条任务必须使用重置后的全新 SID。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, cfg)
    first_started = asyncio.Event()
    cancel_in_progress = asyncio.Event()
    release_cancel = asyncio.Event()
    second_prompt_done = asyncio.Event()
    prompt_sids: List[str] = []

    async def handler(
        _conn: _FakeACPConnection, sid: str, _prompt: List[Dict[str, Any]], cancel_ev: asyncio.Event
    ) -> Dict[str, Any]:
        prompt_sids.append(sid)
        if len(prompt_sids) == 1:
            first_started.set()
            await asyncio.wait_for(cancel_ev.wait(), timeout=2.0)
            cancel_in_progress.set()
            await asyncio.wait_for(release_cancel.wait(), timeout=2.0)
            return {"stopReason": "cancelled"}
        second_prompt_done.set()
        return {"stopReason": "end_turn"}

    _install_fake_transport(
        monkeypatch,
        prompt_handler=handler,
        capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}}},
    )
    await service._reload()
    try:
        agent = service.require_agent()
        await agent.enqueue("第一轮任务", reply_to="chat_cr")
        await asyncio.wait_for(first_started.wait(), timeout=2.0)
        await agent.enqueue("第二轮排队任务", reply_to="chat_cr")
        cancel_t = asyncio.create_task(service.cancel_task(caller_chat_id="chat_cr"))
        await asyncio.wait_for(cancel_in_progress.wait(), timeout=2.0)
        reset_t = asyncio.create_task(service.reset_session(scope_key="chat_cr"))
        await asyncio.sleep(0.02)
        release_cancel.set()
        await asyncio.gather(cancel_t, reset_t)
        await asyncio.wait_for(second_prompt_done.wait(), timeout=2.0)
        assert len(prompt_sids) == 2
        assert prompt_sids[1] != prompt_sids[0]
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_concurrent_success_preserves_fault_pause_error_until_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """聊天 A 异常触发故障暂停，并发聊天 B 正常完成后不得清空 service.error。"""
    svc = _make_service(
        tmp_path,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2),
    )
    b_started = asyncio.Event()
    release_b = asyncio.Event()

    async def _fault_pause_handler(
        _conn: Any,
        _sid: str,
        prompt: List[Dict[str, Any]],
        _cancel_ev: asyncio.Event,
    ) -> Dict[str, Any]:
        text = " ".join(str(p.get("text", "")) for p in prompt)
        if "TASK_B" in text:
            b_started.set()
            await asyncio.wait_for(release_b.wait(), timeout=2.0)
            return {"stopReason": "end_turn"}
        raise RuntimeError("transport exploded on A")

    _install_fake_transport(monkeypatch, prompt_handler=_fault_pause_handler)
    await svc._reload()
    try:
        ag = svc.require_agent()
        await ag.enqueue("TASK_B", reply_to="chat_b")
        await asyncio.wait_for(b_started.wait(), timeout=2.0)
        await ag.enqueue("TASK_A", reply_to="chat_a")
        for _ in range(100):
            if svc.paused and svc.error:
                break
            await asyncio.sleep(0.01)
        assert svc.paused is True
        assert "transport exploded on A" in svc.error
        release_b.set()
        for _ in range(100):
            if "chat_b" not in svc._active_turns:
                break
            await asyncio.sleep(0.01)
        assert svc.paused is True
        assert "transport exploded on A" in svc.error
        await svc.resume_after_error()
        assert svc.paused is False
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_stop_prevents_dispatching_queued_turns_during_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop() 设置 _closing 后，先结束的回合唤醒调度器不得再派发排队任务。"""
    svc = _make_service(
        tmp_path,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", max_concurrent_turns=2),
    )
    started: List[str] = []
    both_running = asyncio.Event()
    allow_c2_exit = asyncio.Event()

    async def _shutdown_handler(
        _conn: Any,
        _sid: str,
        prompt: List[Dict[str, Any]],
        cancel_ev: asyncio.Event,
    ) -> Dict[str, Any]:
        text = " ".join(str(p.get("text", "")) for p in prompt)
        if "TURN_1" in text:
            started.append("TURN_1")
            if len(started) >= 2:
                both_running.set()
            await asyncio.wait_for(cancel_ev.wait(), timeout=2.0)
            return {"stopReason": "cancelled"}
        if "TURN_2" in text:
            started.append("TURN_2")
            if len(started) >= 2:
                both_running.set()
            await asyncio.wait_for(cancel_ev.wait(), timeout=2.0)
            await asyncio.wait_for(allow_c2_exit.wait(), timeout=2.0)
            return {"stopReason": "cancelled"}
        started.append("TURN_3_SHOULD_STAY_QUEUED")
        return {"stopReason": "end_turn"}

    _install_fake_transport(monkeypatch, prompt_handler=_shutdown_handler)
    await svc._reload()
    try:
        ag = svc.require_agent()
        await ag.enqueue("TURN_1", reply_to="chat_1")
        await ag.enqueue("TURN_2", reply_to="chat_2")
        await asyncio.wait_for(both_running.wait(), timeout=2.0)
        await ag.enqueue("TURN_3", reply_to="chat_3")
        stop_task = asyncio.create_task(svc.stop())
        await asyncio.sleep(0.05)
        allow_c2_exit.set()
        await asyncio.wait_for(stop_task, timeout=3.0)
        assert "TURN_3_SHOULD_STAY_QUEUED" not in started
    finally:
        if svc.agent is not None:
            await svc.stop()


@pytest.mark.asyncio
async def test_cancel_during_pre_prompt_save_clears_pending_turns_and_desktop_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """认领后在 save() 阶段收到取消清除 pending_turns 并标为 cancelled；dsh_desktop 有效作用域为 shared。"""
    svc = _make_service(tmp_path / "s3", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    _install_fake_transport(monkeypatch)
    await svc._reload()
    try:
        ag = svc.require_agent()
        orig_save = ag.save
        save_entered = asyncio.Event()
        release_save = asyncio.Event()
        intercept_once = {"armed": True}

        async def _slow_save() -> None:
            if intercept_once["armed"] and "chat_pre" in ag.pending_turns:
                intercept_once["armed"] = False
                save_entered.set()
                await release_save.wait()
            await orig_save()

        monkeypatch.setattr(ag, "save", _slow_save)
        tid = await ag.enqueue("PRE_PROMPT_CANCEL", reply_to="chat_pre")
        await asyncio.wait_for(save_entered.wait(), timeout=2.0)
        cancel_res = await svc.cancel_task(task_id=tid, scope_key="chat_pre")
        assert cancel_res["cancelled"] is True
        release_save.set()
        for _ in range(100):
            rec = ag.tracker.find_task(tid)
            if rec is not None and rec.status == "cancelled":
                break
            await asyncio.sleep(0.01)
        rec = ag.tracker.find_task(tid)
        assert rec is not None and rec.status == "cancelled"
        assert "chat_pre" not in ag.pending_turns
    finally:
        await svc.stop()

    svc_desktop = _make_service(
        tmp_path / "s4",
        monkeypatch,
        AgentConfig(enabled=True, connection="dsh_desktop", session_scope="per_chat"),
    )
    assert svc_desktop.status()["session_scope"] == "shared"
