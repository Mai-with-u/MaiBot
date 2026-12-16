"""ACP 传输超时/进程清理、stdio↔HTTP MCP 桥接、-32000 鉴权与 Planner 恢复测试。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import asyncio
import json
import os
import sys

import pytest

from pytests.agent_test_helpers import (
    _EchoToolProvider,
    _FakeMCPServer,
    _GovernanceFakeACPConnection,
    _make_service,
)
from src.agent import planner, planner_state
from src.agent.acp import ACPConnection, ACPRequestError, build_mcp_server_mount
from src.agent.acp_agent import AcpAgent
from src.agent.config import AgentConfig
from src.agent.mcp_server import ToolMCPServer
from src.llm_models.payload_content.context_item import ContextItemBuilder


class _CaptureWriter:
    def __init__(self, sent: List[Dict[str, Any]]) -> None:
        self.sent = sent

    def write(self, data: bytes) -> None:
        self.sent.append(json.loads(data))

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        pass


@pytest.mark.asyncio
async def test_mcp_transport_auto_adaptation_and_live_stdio_http_bridge(tmp_path: Path) -> None:
    http_mount = {
        "type": "http",
        "name": "maibot-agent",
        "url": "http://127.0.0.1:41235/mcp",
        "headers": [{"name": "Authorization", "value": "Bearer super-secret-tok"}],
    }

    # 1. 支持 HTTP MCP 时保持直连
    direct = build_mcp_server_mount({"mcpCapabilities": {"http": True}}, http_mount)
    assert direct["type"] == "http"

    # 2. 远程连接且不支持 HTTP MCP 时显式报错（不做静默失败）
    with pytest.raises(ValueError, match="远程工作目录"):
        build_mcp_server_mount({"mcpCapabilities": {"http": False}}, http_mount, remote_cwd="/remote/proj")

    # 3. 本机无 HTTP MCP 时自动构造 stdio 桥接，令牌只进环境变量不进 args
    stdio_mount = build_mcp_server_mount({"mcpCapabilities": {}}, http_mount)
    assert "command" in stdio_mount
    assert stdio_mount["args"] == ["-m", "src.agent.mcp_stdio_bridge"]
    assert "super-secret-tok" not in " ".join(stdio_mount["args"])
    env_map = {item["name"]: item["value"] for item in stdio_mount["env"]}
    assert env_map["MAIBOT_MCP_BRIDGE_URL"] == "http://127.0.0.1:41235/mcp"
    assert env_map["MAIBOT_MCP_BRIDGE_TOKEN"] == "super-secret-tok"

    # 4. 真实启动本机 ToolMCPServer + 独立 stdio 桥接子进程，完成完整 MCP 握手与 tools/call
    mcp_server = ToolMCPServer([_EchoToolProvider()], "__test_bridge__", timeout=10.0)
    real_http_mount = await mcp_server.start()
    try:
        real_stdio_mount = build_mcp_server_mount(
            {"mcpCapabilities": {"http": False}},
            real_http_mount,
            python_executable=sys.executable,
        )
        proc_env = {
            **os.environ,
            # 注入无效代理环境变量，验证 stdio↔HTTP 桥接强制直连本机回环不被代理劫持
            "HTTP_PROXY": "http://127.0.0.1:1",
            "HTTPS_PROXY": "http://127.0.0.1:1",
            "ALL_PROXY": "http://127.0.0.1:1",
            **{item["name"]: item["value"] for item in real_stdio_mount["env"]},
        }
        proc = await asyncio.create_subprocess_exec(
            real_stdio_mount["command"],
            *real_stdio_mount["args"],
            cwd=str(tmp_path),
            env=proc_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:

            async def rpc(payload: Dict[str, Any], expect_reply: bool = True) -> Optional[Dict[str, Any]]:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                await proc.stdin.drain()
                if not expect_reply:
                    return None
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
                return json.loads(line.decode("utf-8"))

            init_reply = await rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test-bridge-client", "version": "1.0"},
                    },
                }
            )
            assert init_reply is not None and "result" in init_reply
            await rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)

            list_reply = await rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            assert list_reply is not None
            tool_names = [tool["name"] for tool in list_reply["result"]["tools"]]
            assert "ping_bridge" in tool_names

            call_reply = await rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "ping_bridge", "arguments": {"text": "hello-acp"}},
                }
            )
            assert call_reply is not None
            assert call_reply["result"]["content"][0]["text"] == "pong:hello-acp"

            # 并发发出先慢后快两条 tools/call，验证桥接线程池并发转发无队头阻塞（快请求应先返回）
            slow_req = {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "ping_bridge", "arguments": {"text": "slow", "delay": 0.25}},
            }
            fast_req = {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "ping_bridge", "arguments": {"text": "fast", "delay": 0.0}},
            }
            proc.stdin.write((json.dumps(slow_req) + "\n" + json.dumps(fast_req) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            first_line = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))
            second_line = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))
            assert first_line["id"] == 11
            assert first_line["result"]["content"][0]["text"] == "pong:fast"
            assert second_line["id"] == 10
            assert second_line["result"]["content"][0]["text"] == "pong:slow"
        finally:
            if proc.stdin is not None:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)
    finally:
        await mcp_server.close()


def test_acp_auth_required_error_formatting() -> None:
    err = ACPRequestError(
        {
            "code": -32000,
            "message": "Authentication required",
            "data": {"hint": "run `claude login`"},
        },
        auth_methods=[
            {
                "id": "env",
                "name": "API 密钥",
                "type": "env_var",
                "vars": [{"name": "ANTHROPIC_API_KEY"}],
            }
        ],
    )
    assert err.is_auth_required is True
    assert "ACP -32000" in str(err)
    assert "run `claude login`" in str(err)
    assert "ANTHROPIC_API_KEY" in str(err)

    normal = ACPRequestError({"code": -32602, "message": "Invalid params"})
    assert normal.is_auth_required is False
    assert str(normal).startswith("ACP: ")


@pytest.mark.asyncio
async def test_acp_connection_dispatches_permission_without_blocking_read_loop() -> None:
    """确认 session/request_permission 在等待审批期间不会阻塞 _read_loop 处理后续响应。"""
    updates: List[Dict[str, Any]] = []
    release_perm = asyncio.Event()
    perm_entered = asyncio.Event()
    sent_payloads: List[Dict[str, Any]] = []

    async def on_update(params: Dict[str, Any]) -> None:
        updates.append(params)

    async def on_perm(params: Dict[str, Any]) -> Dict[str, Any]:
        _ = params
        perm_entered.set()
        await release_perm.wait()
        return {"outcome": {"outcome": "selected", "optionId": "allow-1"}}

    conn = ACPConnection(on_update, permission_handler=on_perm)
    reader = asyncio.StreamReader()
    conn.stdout = reader

    conn.stdin = _CaptureWriter(sent_payloads)  # type: ignore[assignment]
    conn._reader = asyncio.create_task(conn._read_loop())

    try:
        # 先推入一条挂起等待人工确认的权限请求
        reader.feed_data(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "session/request_permission",
                        "params": {"sessionId": "s1", "options": [{"optionId": "allow-1", "kind": "allow_once"}]},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        await asyncio.wait_for(perm_entered.wait(), 2.0)

        # 在权限尚未放行时，另一个并发会话的 session/update 必须立即被消费
        reader.feed_data(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {"sessionId": "s2", "update": {"sessionUpdate": "agent_message_chunk"}},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        await asyncio.sleep(0.05)
        assert len(updates) == 1
        assert updates[0]["sessionId"] == "s2"

        # 放行权限后，写出 JSON-RPC 审批回执
        release_perm.set()
        await asyncio.sleep(0.05)
        assert any(
            msg.get("id") == 99 and msg.get("result") == {"outcome": {"outcome": "selected", "optionId": "allow-1"}}
            for msg in sent_payloads
        )
    finally:
        reader.feed_eof()
        await conn.close(1.0)


@pytest.mark.asyncio
async def test_planner_default_permission_and_minimal_v1_handshake_and_grant_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-2/P1-7 回归：默认 Planner 保持 allow_once、最小 v1 握手省略 agentCapabilities、无效选项不写入授权缓存。"""
    sent: List[Dict[str, Any]] = []

    async def noop_update(_params: Dict[str, Any]) -> None:
        return None

    # 1. 无 permission_handler（Planner 路径）严格使用 allow_once，面对仅 allow_always 时返回 cancelled。
    conn = ACPConnection(noop_update)

    conn.stdin = _CaptureWriter(sent)  # type: ignore[assignment]
    await conn._server_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/request_permission",
            "params": {"options": [{"optionId": "always-1", "kind": "allow_always"}]},
        }
    )
    assert sent[-1]["result"] == {"outcome": {"outcome": "cancelled"}}
    await conn._server_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"optionId": "always-1", "kind": "allow_always"},
                    {"optionId": "once-1", "kind": "allow_once"},
                ]
            },
        }
    )
    assert sent[-1]["result"] == {"outcome": {"outcome": "selected", "optionId": "once-1"}}

    # 2. 最小 ACP v1 initialize 省略 agentCapabilities 不抛 KeyError，且 open_session 自动走 stdio MCP 桥接。
    min_conn = ACPConnection(noop_update)
    recorded_reqs: List[Tuple[str, Dict[str, Any]]] = []

    async def fake_start(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_request(
        method: str,
        params: Dict[str, Any],
        timeout: Optional[float] = None,
    ) -> Any:
        _ = timeout
        recorded_reqs.append((method, params))
        return {"protocolVersion": 1} if method == "initialize" else {"sessionId": "min-sess-1"}

    min_conn.start = fake_start  # type: ignore[method-assign]
    min_conn.request = fake_request  # type: ignore[method-assign]
    caps = await min_conn.initialize(AgentConfig(enabled=True), tmp_path, "test-client")
    assert caps == {}
    await min_conn.open_session(
        str(tmp_path),
        {"type": "http", "name": "maibot-agent", "url": "http://127.0.0.1:18766/mcp", "headers": []},
        None,
        5.0,
    )
    assert recorded_reqs[-1][0] == "session/new"
    mounted = recorded_reqs[-1][1]["mcpServers"][0]
    assert mounted["args"] == ["-m", "src.agent.mcp_stdio_bridge"]

    # 3. 缺失 sessionId 或无有效在途回合直接拒绝；无效选项审批与精确 option_id 校验。
    service = _make_service(
        tmp_path / "svc", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="approval_required")
    )
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_g", "sid-grant")
    # 缺少活跃回合 token 时必须 fail-closed 返回 cancelled。
    no_turn_outcome = await agent._handle_permission_request(
        {
            "sessionId": "sid-grant",
            "toolCall": {"kind": "execute", "name": "run_cmd"},
            "options": [{"optionId": "allow-1", "kind": "allow_once"}],
        }
    )
    assert no_turn_outcome == {"outcome": {"outcome": "cancelled"}}
    agent.register_scope_turn("chat_g", "turn-g")
    missing_sid_outcome = await agent._handle_permission_request(
        {
            "toolCall": {"kind": "execute", "name": "run_cmd"},
            "options": [{"optionId": "allow-1", "kind": "allow_once"}],
        }
    )
    assert missing_sid_outcome == {"outcome": {"outcome": "cancelled"}}
    perm_task = asyncio.create_task(
        agent._handle_permission_request(
            {
                "sessionId": "sid-grant",
                "toolCall": {"kind": "execute", "name": "run_cmd"},
                "options": [
                    {"optionId": "rej-1", "kind": "reject_once"},
                    {"optionId": "rej-all", "kind": "reject_always", "name": "Always deny"},
                ],
            }
        )
    )
    await asyncio.sleep(0.02)
    req_id = service.status()["pending_permissions"][0]["request_id"]
    with pytest.raises(ValueError, match="不存在"):
        agent.resolve_permission(req_id, "allow_once", option_id="bogus-opt")
    agent.resolve_permission(req_id, "reject_always", option_id="rej-all")
    outcome = await perm_task
    assert outcome == {"outcome": {"outcome": "selected", "optionId": "rej-all"}}


@pytest.mark.asyncio
async def test_acp_write_timeout_and_process_group_cleanup_after_parent_exit(tmp_path: Path) -> None:
    """P1-3/P1-9 回归：写管道背压超时快速熔断且不卡死 close()；父进程先退出后仍清理同组残留子进程。"""

    async def noop_update(_params: Dict[str, Any]) -> None:
        return None

    # 1. 模拟阻塞 drain()，验证 request() 总超时涵盖写入背压并标记连接失败。
    blocked = ACPConnection(noop_update)

    class _BlockedWriter:
        def __init__(self) -> None:
            self.closed = False

        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            await asyncio.sleep(10.0)

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            return None

    writer = _BlockedWriter()
    blocked.stdin = writer  # type: ignore[assignment]
    with pytest.raises(ConnectionError, match="写入超时"):
        await blocked.request("session/prompt", {}, timeout=0.08)
    assert blocked.failure is not None
    assert writer.closed is True
    await asyncio.wait_for(blocked.close(0.2), timeout=1.0)

    # 2. POSIX 进程组清理：覆盖（a）父进程已彻底退出（returncode is not None）仍留有同组子进程；
    #    （b）后代持有继承管道导致 process.wait() 阻塞时 close() 仍能超时并彻底清理整个进程组。
    if os.name != "nt":
        for inherit_pipes in (False, True):
            pid_file = tmp_path / f"child_{int(inherit_pipes)}.pid"
            stdio_args = (
                ""
                if inherit_pipes
                else ", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
            )
            script = (
                "import subprocess, sys, pathlib\n"
                f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']{stdio_args})\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
            )
            proc_conn = ACPConnection(noop_update)
            await proc_conn.start(sys.executable, ["-c", script], str(tmp_path), {})
            assert proc_conn.process is not None
            for _ in range(60):
                if pid_file.exists() and pid_file.read_text().strip():
                    break
                await asyncio.sleep(0.05)
            child_pid = int(pid_file.read_text().strip())
            if not inherit_pipes:
                await asyncio.wait_for(proc_conn.process.wait(), timeout=3.0)
                assert proc_conn.process.returncode == 0
            # 确认后代进程在父进程退出后确实还活着
            os.kill(child_pid, 0)
            await asyncio.wait_for(proc_conn.close(0.3), timeout=3.0)

            def _is_pid_running(pid: int) -> bool:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return False
                stat_path = Path(f"/proc/{pid}/stat")
                if stat_path.exists():
                    try:
                        stat_text = stat_path.read_text(encoding="utf-8", errors="ignore")
                        rparen = stat_text.rfind(")")
                        if rparen >= 0:
                            state = stat_text[rparen + 2 : rparen + 3]
                            if state == "Z":
                                return False
                    except OSError:
                        return False
                return True

            # 确认进程组已被彻底清理（在未及时回收孤儿的容器中也把僵尸态视为已退出）
            for _ in range(30):
                if not _is_pid_running(child_pid):
                    break
                await asyncio.sleep(0.05)
            assert not _is_pid_running(child_pid)


def test_mcp_stdio_bridge_handles_bad_utf8_and_http_errors() -> None:
    """P2-4 回归：非法 UTF-8 与未预期异常均返回规范 JSON-RPC 错误且不卡死退出。"""
    import io
    import threading
    from src.agent.mcp_stdio_bridge import run_bridge

    out_buf = io.BytesIO()
    done_ev = threading.Event()

    class _SyncOutBuf(io.BytesIO):
        def write(self, b: Any) -> int:
            written = super().write(b)
            if self.getvalue().count(b"\n") >= 2:
                done_ev.set()
            return written

    class _DelayedEofInBuf:
        def __init__(self, lines: List[bytes]) -> None:
            self._lines = list(lines)
            self._idx = 0

        def __iter__(self) -> Any:
            for line in self._lines:
                yield line
            done_ev.wait(timeout=2.0)

    sync_out = _SyncOutBuf()
    in_buf = _DelayedEofInBuf(
        [
            b"\xff\xfe invalid utf8\n",
            b'{"jsonrpc":"2.0","id":7,"method":"tools/list"}\n',
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n',
        ]
    )
    rc = run_bridge(
        url="http://127.0.0.1:1/unreachable",
        timeout=0.5,
        stdin_buffer=in_buf,
        stdout_buffer=sync_out,
        max_workers=2,
    )
    out_buf = sync_out
    assert rc == 0
    lines = [json.loads(line.decode("utf-8")) for line in out_buf.getvalue().splitlines() if line.strip()]
    codes = {(msg.get("id"), msg.get("error", {}).get("code")) for msg in lines}
    assert (None, -32700) in codes
    assert (7, -32000) in codes
    # 通知消息失败不应产生响应
    assert len(lines) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn", "idle", "reason", "ack"),
    [(0.04, 0, "单轮执行", True), (0, 0.04, "无进展", True), (0, 0.04, "无进展", False)],
)
async def test_planner_timeout_cancels_prompt_and_releases_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, turn: float, idle: float, reason: str, ack: bool
) -> None:
    monkeypatch.setattr(planner, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner_state, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner, "load_prompt", lambda name: name)
    monkeypatch.setattr(planner, "ToolMCPServer", _FakeMCPServer)
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    finished = asyncio.Event()
    prompts: List[List[Dict[str, Any]]] = []

    async def prompt_handler(
        conn: _GovernanceFakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel: asyncio.Event
    ) -> Dict[str, Any]:
        prompts.append(prompt)
        if len(prompts) > 1:
            assert finished.is_set()
            await conn.update(
                {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "完成"}},
                }
            )
            return {"stopReason": "end_turn"}
        entered.set()
        try:
            while not cancel.is_set():
                await conn.update({"sessionId": sid, "update": {"sessionUpdate": "usage_update"}})
                await asyncio.sleep(0.005)
            cancelled.set()
            if not ack:
                await asyncio.Event().wait()
            return {"stopReason": "cancelled"}
        finally:
            finished.set()

    monkeypatch.setattr(
        planner, "ACPConnection", lambda update: _GovernanceFakeACPConnection(update, prompt_handler=prompt_handler)
    )
    cfg = AgentConfig(enabled=True, acp_timeout=0.1, acp_turn_timeout=turn, acp_idle_timeout=idle)
    items = [ContextItemBuilder().add_text_content("第一轮").build()]
    async with asyncio.timeout(3):
        first = asyncio.create_task(planner.generate_planner_response(cfg, "chat", items, ()))
        await entered.wait()
        second = asyncio.create_task(planner.generate_planner_response(cfg, "chat", items, ()))
        try:
            with pytest.raises(TimeoutError, match=reason):
                await first
            assert cancelled.is_set()
            assert (await second).response == "完成"
        finally:
            second.cancel()
            await asyncio.gather(second, return_exceptions=True)
    assert prompts[1][0]["text"] == "agent_planner_resume"
    assert any("第一轮" in block["text"] for block in prompts[1]) is not ack


@pytest.mark.asyncio
async def test_planner_progress_resets_idle_timer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(planner, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner_state, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner, "load_prompt", lambda name: name)
    monkeypatch.setattr(planner, "ToolMCPServer", _FakeMCPServer)

    async def prompt_handler(
        conn: _GovernanceFakeACPConnection, sid: str, prompt: List[Dict[str, Any]], cancel: asyncio.Event
    ) -> Dict[str, Any]:
        for part in "持续输出":
            await asyncio.sleep(0.04)
            await conn.update(
                {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}},
                }
            )
        assert not cancel.is_set()
        return {"stopReason": "end_turn"}

    monkeypatch.setattr(
        planner, "ACPConnection", lambda update: _GovernanceFakeACPConnection(update, prompt_handler=prompt_handler)
    )
    cfg = AgentConfig(enabled=True, acp_turn_timeout=1, acp_idle_timeout=0.12)
    items = [ContextItemBuilder().add_text_content("测试").build()]
    result = await planner.generate_planner_response(cfg, "chat", items, ())
    assert result.response == "持续输出"


@pytest.mark.asyncio
async def test_planner_supports_session_load_and_fallback_and_replay_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外接 Planner 对齐 session/load：支持仅声明 loadSession、-32601 回退与回放隔离。"""
    from src.agent import planner as planner_mod
    from src.agent import planner_state as planner_state_mod
    from src.llm_models.payload_content.context_item import ContextItemBuilder

    monkeypatch.setattr(planner_mod, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner_state_mod, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner_mod, "load_prompt", lambda name: f"PROMPT:{name}")
    monkeypatch.setattr(planner_mod, "ToolMCPServer", _FakeMCPServer)

    class _FakePlannerConn:
        scenario: str = "load_only"
        calls: List[Tuple[str, Optional[str], str]] = []

        def __init__(self, update: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
            self.update = update
            self.failure: Optional[Exception] = None
            self.capabilities: Dict[str, Any] = {}

        async def initialize(self, *_args: Any, **_kwargs: Any) -> Dict[str, Any]:
            if self.scenario == "load_only":
                self.capabilities = {
                    "loadSession": True,
                    "sessionCapabilities": {"close": {}},
                }
            elif self.scenario == "resume_fallback":
                self.capabilities = {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                }
            else:
                self.capabilities = {"sessionCapabilities": {}}
            return self.capabilities

        async def open_session(
            self,
            _cwd: str,
            _mount: Dict[str, Any],
            session_id: Optional[str],
            _timeout: Optional[float],
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            type(self).calls.append(("open_session", session_id, resume_method))
            if self.scenario == "resume_fallback" and session_id and resume_method == "resume":
                raise ACPRequestError({"code": -32601, "message": "Method not found"})
            if session_id and resume_method == "load":
                await self.update(
                    {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "[历史回放不应进入本轮]"},
                        },
                    }
                )
            return {"sessionId": session_id or "planner-sess-1"}

        async def select_model(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def request(
            self, method: str, params: Dict[str, Any], _timeout: Optional[float] = None
        ) -> Dict[str, Any]:
            if method == "session/prompt":
                sid = str(params["sessionId"])
                await self.update(
                    {
                        "sessionId": sid,
                        "_meta": {"isReplay": True},
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "[带 isReplay 的思考应丢弃]"},
                        },
                    }
                )
                await self.update(
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "本轮真实思考"},
                        },
                    }
                )
                await self.update(
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "本轮真实回复"},
                        },
                    }
                )
                return {"stopReason": "end_turn"}
            return {}

        async def notify(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def close(self, _timeout: float) -> None:
            return None

    monkeypatch.setattr(planner_mod, "ACPConnection", _FakePlannerConn)
    cfg = AgentConfig(enabled=True)
    user_item = ContextItemBuilder().add_text_content("你好 Planner").build()

    # 1. 仅声明 loadSession=True：首次建会话，后续通过 session/load 恢复且屏蔽回放内容
    _FakePlannerConn.scenario = "load_only"
    _FakePlannerConn.calls = []
    first = await planner_mod.generate_planner_response(cfg, "chat-load", [user_item], ())
    assert first.response == "本轮真实回复"
    assert first.reasoning == "本轮真实思考"
    assert _FakePlannerConn.calls == [("open_session", None, "resume")]

    second_item = ContextItemBuilder().add_text_content("继续下一步").build()
    second = await planner_mod.generate_planner_response(cfg, "chat-load", [user_item, second_item], ())
    assert second.response == "本轮真实回复"
    assert second.reasoning == "本轮真实思考"
    assert _FakePlannerConn.calls[-1] == ("open_session", "planner-sess-1", "load")

    # 2. 同时声明 resume 与 loadSession，但 session/resume 返回 -32601 时自动回退 session/load
    _FakePlannerConn.scenario = "resume_fallback"
    _FakePlannerConn.calls = []
    fallback_first = await planner_mod.generate_planner_response(cfg, "chat-fb", [user_item], ())
    assert fallback_first.response == "本轮真实回复"
    _FakePlannerConn.calls.clear()
    fallback_second = await planner_mod.generate_planner_response(cfg, "chat-fb", [user_item, second_item], ())
    assert fallback_second.response == "本轮真实回复"
    assert _FakePlannerConn.calls == [
        ("open_session", "planner-sess-1", "resume"),
        ("open_session", "planner-sess-1", "load"),
    ]

    # 3. 既未声明 resume 也未声明 loadSession 时明确报错
    _FakePlannerConn.scenario = "unsupported"
    with pytest.raises(ValueError, match="session/resume 或 session/load"):
        await planner_mod.generate_planner_response(cfg, "chat-unsupported", [user_item], ())


@pytest.mark.asyncio
async def test_tool_mcp_server_close_cancels_task_on_cancel_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGENT-P1-03 & AGENT-P2-05: ToolMCPServer.close() 在超时或被取消时设 force_exit 并等待 server.task 退出，非 Windows 设 SO_REUSEADDR。"""
    import socket

    bound_reuseaddr: List[int] = []
    if os.name != "nt":
        orig_socket = socket.socket

        class _SpySocket:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self._sock = orig_socket(*args, **kwargs)

            def setsockopt(self, level: int, optname: int, value: int) -> None:
                if level == socket.SOL_SOCKET and optname == socket.SO_REUSEADDR:
                    bound_reuseaddr.append(value)
                self._sock.setsockopt(level, optname, value)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._sock, name)

        monkeypatch.setattr("src.agent.mcp_server.socket.socket", _SpySocket)

    mcp = ToolMCPServer([], "sess-mcp-close", timeout=0.05)
    mount = await mcp.start()
    assert mount["url"].startswith("http://127.0.0.1:")
    if os.name != "nt":
        assert 1 in bound_reuseaddr
    await mcp.close()

    # 模拟 close() 在等待 graceful stop 时被外层取消，应置 force_exit 并完成取消 server.task 后再重抛 CancelledError
    mcp2 = ToolMCPServer([], "sess-mcp-cancel", timeout=0.05)
    task_finished = asyncio.Event()

    async def _stub_serve() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            task_finished.set()
            raise

    fake_server = type("_FakeUvicornServer", (), {"should_exit": False, "force_exit": False})()
    mcp2.server = fake_server  # type: ignore[assignment]
    mcp2.task = asyncio.create_task(_stub_serve())

    close_task = asyncio.create_task(mcp2.close())
    await asyncio.sleep(0.01)
    close_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close_task
    assert fake_server.force_exit is True
    assert task_finished.is_set() is True
    assert mcp2.task is None


@pytest.mark.asyncio
async def test_planner_returns_committed_response_on_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P2-07: state.save() 提交后若 session/close 或 connection.close 抛出异常，仍返回已生成的响应文本。"""
    monkeypatch.setattr(planner, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner_state, "get_instance_root", lambda: tmp_path)
    monkeypatch.setattr(planner, "load_prompt", lambda name: name)
    monkeypatch.setattr(planner, "ToolMCPServer", _FakeMCPServer)

    class _FailingCleanupConn(_GovernanceFakeACPConnection):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close":
                raise RuntimeError("session close boom")
            return await super().request(method, params, timeout)

        async def close(self, timeout: float) -> None:
            raise RuntimeError("conn close boom")

    async def prompt_handler(
        conn: _GovernanceFakeACPConnection, sid: str, _prompt: List[Dict[str, Any]], _cancel: asyncio.Event
    ) -> Dict[str, Any]:
        await conn.update(
            {
                "sessionId": sid,
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已提交答案"}},
            }
        )
        return {"stopReason": "end_turn"}

    monkeypatch.setattr(
        planner,
        "ACPConnection",
        lambda update: _FailingCleanupConn(
            update,
            capabilities={"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}},
            prompt_handler=prompt_handler,
        ),
    )
    cfg = AgentConfig(enabled=True, acp_timeout=1.0, acp_turn_timeout=5.0, acp_idle_timeout=5.0)
    items = [ContextItemBuilder().set_role("user").add_text_content("hello").build()]
    result = await planner.generate_planner_response(cfg, "chat-cleanup-err", items, ())
    assert result.response == "已提交答案"


@pytest.mark.asyncio
async def test_reset_planner_session_tolerates_task_error_and_select_delta_tracks_system_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P2-08 & AGENT-P3-04: reset_planner_session 在途任务抛异常仍 unlink 状态文件，且 select_delta 正确跟踪系统消息键。"""
    monkeypatch.setattr(planner_state, "get_instance_root", lambda: tmp_path)
    state = planner_state.PlannerState("chat-reset-err")
    await state.save()
    assert state.path.exists()

    async def _failing_on_cancel() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError as err:
            raise RuntimeError("cleanup boom") from err

    bad_task: asyncio.Task[None] = asyncio.create_task(_failing_on_cancel())
    planner_state._active[str(state.path)] = bad_task
    await asyncio.sleep(0.01)

    await planner_state.reset_planner_session("chat-reset-err")
    assert not state.path.exists()

    sys_1 = ContextItemBuilder().set_role("system").add_text_content("rule-a").build()
    sys_2 = ContextItemBuilder().set_role("system").add_text_content("rule-b").build()
    user_1 = ContextItemBuilder().set_role("user").add_text_content("hi").build()
    first_delta, seen, prev_sys, prev_transient = planner_state.select_delta([sys_1, sys_2, user_1], {})
    assert len(first_delta) == 3

    second_delta, _, _, _ = planner_state.select_delta(
        [sys_1, sys_2, user_1], seen, previous_system=prev_sys, previous_transient=prev_transient
    )
    assert second_delta == []


def test_mcp_stdio_bridge_clean_eof_without_dead_inflight() -> None:
    """AGENT-P3-05: mcp_stdio_bridge 在 stdin EOF 时干净退出，不保留死 inflight 状态追踪。"""
    import io
    from src.agent import mcp_stdio_bridge

    rc = mcp_stdio_bridge.run_bridge(
        url="http://127.0.0.1:9999/mcp",
        stdin_buffer=io.BytesIO(b""),
        stdout_buffer=io.BytesIO(),
    )
    assert rc == 0
