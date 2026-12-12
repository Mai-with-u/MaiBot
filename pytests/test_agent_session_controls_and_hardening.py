"""ACP 动态会话控制、WebUI 路由、并发调度与协议边界回归测试。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from pytests.agent_test_helpers import (
    _FakeMCPServer,
    _GovernanceFakeACPConnection,
    _SequencedFakeACPConnection,
    _make_service,
)
from src.agent.acp import ACPConnection
from src.agent.acp_agent import AcpAgent
from src.agent.config import AgentConfig
from src.core.tooling import ToolAvailabilityContext, ToolExecutionContext, ToolInvocation
from src.webui.routers import agent as agent_router


@pytest.mark.asyncio
async def test_dynamic_modes_config_options_dedup_and_webui_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = AgentConfig(enabled=True, session_scope="per_chat")
    service = _make_service(tmp_path, monkeypatch, config, chat_names={"chat_a": "测试群"})

    initial_session_payload = {
        "modes": {
            "currentModeId": "code",
            "availableModes": [
                {"id": "code", "name": "编码"},
                {"id": "plan", "name": "规划"},
            ],
        },
        "configOptions": [
            {
                "id": "thought_level",
                "name": "思考深度",
                "category": "thought_level",
                "type": "select",
                "currentValue": "low",
                "options": [
                    {
                        "groupId": "default",
                        "name": "默认分组",
                        "options": [
                            {"value": "low", "name": "低"},
                            {"value": "high", "name": "高"},
                        ],
                    }
                ],
            },
            {
                "id": "fast_mode",
                "name": "快速模式",
                "type": "boolean",
                "currentValue": False,
            },
        ],
    }

    created: List[_GovernanceFakeACPConnection] = []

    def factory(update: Callable[[Dict[str, Any]], Awaitable[None]]) -> _GovernanceFakeACPConnection:
        conn = _GovernanceFakeACPConnection(update, session_payload=initial_session_payload)
        created.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_session_pool.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    sid = await agent.connect("chat_a")

    snap = service.status()
    session_info = next(item for item in snap["sessions"] if item["scope_key"] == "chat_a")
    assert session_info["modes"]["current_mode_id"] == "code"
    assert [opt["id"] for opt in session_info["config_options"]] == ["thought_level", "fast_mode"]
    assert [c["value"] for c in session_info["config_options"][0]["options"]] == ["low", "high"]

    # 动态切换模式和配置项
    mode_resp = await service.set_session_mode("chat_a", "plan")
    assert mode_resp["mode_id"] == "plan"
    assert created[0].mode_requests == [(sid, "plan")]

    cfg_resp = await service.set_session_config("chat_a", "thought_level", "high")
    assert cfg_resp["value"] == "high"
    assert created[0].config_requests[-1] == {
        "sessionId": sid,
        "configId": "thought_level",
        "value": "high",
    }

    # 收到带 category=mode 的 config_option_update 后，modes 应自动去重隐藏，避免重复渲染
    await agent._update(
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "mode",
                        "name": "模式",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "plan",
                        "options": [
                            {"value": "code", "name": "编码"},
                            {"value": "plan", "name": "规划"},
                        ],
                    }
                ],
            },
        }
    )
    snap_after = service.status()
    session_after = next(item for item in snap_after["sessions"] if item["scope_key"] == "chat_a")
    assert session_after["modes"] is None
    assert any(opt["id"] == "mode" and opt["category"] == "mode" for opt in session_after["config_options"])

    # WebUI Router 路由验证
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _direct_run(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _direct_run)

    app = FastAPI()
    app.include_router(agent_router.router, prefix="/api/webui")
    client = TestClient(app)

    events_res = client.get("/api/webui/agent/events?after=0")
    assert events_res.status_code == 200
    assert events_res.json()["pending_permissions"] == []

    bad_perm = client.post(
        "/api/webui/agent/permissions/respond",
        json={"request_id": "missing", "decision": "allow_once"},
    )
    assert bad_perm.status_code == 400

    mode_api = client.post(
        "/api/webui/agent/sessions/mode",
        json={"scope_key": "chat_a", "mode_id": "code"},
    )
    assert mode_api.status_code == 200
    assert mode_api.json()["mode_id"] == "code"

    cfg_api = client.post(
        "/api/webui/agent/sessions/config",
        json={"scope_key": "chat_a", "config_id": "thought_level", "value": "low"},
    )
    assert cfg_api.status_code == 200
    assert cfg_api.json()["value"] == "low"
    await agent.close()


@pytest.mark.asyncio
async def test_prompt_write_timeout_and_router_connection_timeout_504(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1-6/P2-4 回归：无总超时的 session/prompt 仍受 _write_timeout 约束；写入超时在路由映射为 504。"""
    from fastapi import HTTPException

    async def noop_update(_params: Dict[str, Any]) -> None:
        return None

    blocked = ACPConnection(noop_update)
    blocked._write_timeout = 0.08

    class _BlockedWriter:
        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            await asyncio.sleep(10.0)

        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    blocked.stdin = _BlockedWriter()  # type: ignore[assignment]
    # timeout=None（如关闭双看门狗的 session/prompt 或 Planner）依然会在 _write_timeout 内熔断。
    with pytest.raises(ConnectionError, match="写入超时"):
        await blocked.request("session/prompt", {"sessionId": "s1", "prompt": []}, timeout=None)

    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True))
    agent = AcpAgent(service)
    service.agent = agent
    agent.connection = blocked
    agent._open_sessions["chat_w"] = "s1"

    class _TimeoutConn:
        failure = None

        async def request_with_seq(self, *_args: Any, **_kwargs: Any) -> Tuple[Any, int]:
            from src.agent.acp import ACPWriteTimeoutError

            raise ACPWriteTimeoutError("ACP stdin 写入超时，对端可能已停止读取管道")

    class _EofWithChineseWordConn:
        failure = None

        async def request_with_seq(self, *_args: Any, **_kwargs: Any) -> Tuple[Any, int]:
            raise ConnectionError("ACP 连接已关闭\nstderr: 外部工具提示 超时 重试")

    agent.connection = _TimeoutConn()  # type: ignore[assignment]
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _run_local(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
    with pytest.raises(HTTPException) as exc_info:
        await agent_router.set_session_mode(agent_router.AgentSessionModeRequest(scope_key="chat_w", mode_id="plan"))
    assert exc_info.value.status_code == 504

    # EOF 断连即便 stderr 含“超时”字样也必须返回 502，不误判 504。
    agent.connection = _EofWithChineseWordConn()  # type: ignore[assignment]
    with pytest.raises(HTTPException) as eof_exc:
        await agent_router.set_session_mode(agent_router.AgentSessionModeRequest(scope_key="chat_w", mode_id="plan"))
    assert eof_exc.value.status_code == 502


@pytest.mark.asyncio
async def test_set_mode_stale_session_guard_and_router_timeout_504(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-5 回归：set_session_mode/config 在途期间会话变更时拒绝覆写 tracker，超时路由返回 504。"""
    from fastapi import HTTPException
    from src.webui.routers import agent as agent_router

    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=0.1)
    service = _make_service(tmp_path, monkeypatch, cfg)
    mode_entered = asyncio.Event()
    release_mode = asyncio.Event()

    class _RaceModeConn(_GovernanceFakeACPConnection):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_mode":
                if params.get("modeId") == "timeout-mode":
                    raise asyncio.TimeoutError()
                mode_entered.set()
                await asyncio.wait_for(release_mode.wait(), timeout=2.0)
                return {}
            return await super().request(method, params, timeout)

    conns: List[_RaceModeConn] = []

    def factory(update: Any) -> _RaceModeConn:
        c = _RaceModeConn(update)
        conns.append(c)
        return c

    monkeypatch.setattr("src.agent.acp_session_pool.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.connect("chat_m")
    agent.tracker.set_session_modes(
        "chat_m",
        {"currentModeId": "code", "availableModes": [{"id": "code", "name": "Code"}, {"id": "plan", "name": "Plan"}]},
    )

    switch_task = asyncio.create_task(agent.set_session_mode("chat_m", "plan"))
    await asyncio.wait_for(mode_entered.wait(), timeout=2.0)
    # 模拟在途期间该会话已被重置并切换为新 SID。
    agent._open_sessions["chat_m"] = "gov-sess-new"
    release_mode.set()
    with pytest.raises(ValueError, match="已变更或重置"):
        await switch_task
    modes_state = agent.tracker._scopes["chat_m"].modes
    assert modes_state is not None and modes_state["current_mode_id"] == "code"

    # 验证 WebUI 路由将 RPC 超时映射为 HTTP 504。
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _run_local(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
    with pytest.raises(HTTPException) as exc_info:
        await agent_router.set_session_mode(
            agent_router.AgentSessionModeRequest(scope_key="chat_m", mode_id="timeout-mode")
        )
    assert exc_info.value.status_code == 504
    await agent.close()


@pytest.mark.asyncio
async def test_r6_stderr_fallback_structured_credentials_and_real_acp_timeout_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6 P1-3/P1-5 回归：超长与带前缀 JSON 中的对象/数组凭据脱敏、截断结构 fail-closed，以及真实 ACP 超时后迟到 SID 自动关闭。"""
    from src.agent.acp import sanitize_acp_stderr

    # 1. R6 P1-5: 超过 65,536 字符的合法 JSON、带 INFO 前缀的短 JSON，以及被截断未闭合的对象凭据均不得泄露。
    long_json = json.dumps(
        {
            "token": {"raw": "secret-in-long-obj", "nested": [1, 2]},
            "api_key": ["secret-in-long-arr"],
            "pad": "p" * 70000,
        }
    )
    redacted_long = sanitize_acp_stderr(long_json)
    assert "secret-in-long-obj" not in redacted_long
    assert "secret-in-long-arr" not in redacted_long

    prefixed = 'INFO {"token": {"raw": "secret-prefixed-obj"}, "ok": 1}'
    redacted_prefixed = sanitize_acp_stderr(prefixed)
    assert "secret-prefixed-obj" not in redacted_prefixed
    assert '"ok": 1' in redacted_prefixed

    truncated_obj = '{"token": {"raw": "' + ("s" * 70000) + '"}}'
    redacted_trunc = sanitize_acp_stderr(truncated_obj)
    assert "ssss" not in redacted_trunc
    assert "truncated structured credential" in redacted_trunc

    prefixed_trunc = 'INFO {"token": {"raw": "secret-cut-off'
    redacted_pref_trunc = sanitize_acp_stderr(prefixed_trunc)
    assert "secret-cut-off" not in redacted_pref_trunc
    assert "truncated structured credential" in redacted_pref_trunc

    # R7 P1-3: 带首尾空白键名、\uXXXX Unicode 转义键名、含嵌套转义引号的凭据对象均不得泄露。
    ws_key_prefixed = 'INFO {" api_key ": "secret-ws-1", "ok": 1}'
    r_ws = sanitize_acp_stderr(ws_key_prefixed)
    assert "secret-ws-1" not in r_ws
    assert '"ok": 1' in r_ws

    unicode_key_prefixed = 'INFO {"\\u0074oken": {"raw": "secret-uni-2"}, "ok": 1}'
    r_uni = sanitize_acp_stderr(unicode_key_prefixed)
    assert "secret-uni-2" not in r_uni
    assert '"ok": 1' in r_uni

    nested_quote_prefixed = 'INFO {"token": {"raw": "a \\"quoted\\" } secret-nested-3"}, "ok": 1}'
    r_nested = sanitize_acp_stderr(nested_quote_prefixed)
    assert "secret-nested-3" not in r_nested
    assert '"ok": 1' in r_nested

    long_unicode_nested = '{" \\u0074oken ": {"raw": "a \\"}\\" secret-long-4"}, "pad": "' + ("x" * 70000) + '"}'
    r_long_uni = sanitize_acp_stderr(long_unicode_nested)
    assert "secret-long-4" not in r_long_uni

    escaped_nested_ambig = 'INFO payload="{\\"token\\": {\\"raw\\": \\"a \\\\\\"}\\\\\\" secret-ambig-5\\"}}"'
    r_ambig = sanitize_acp_stderr(escaped_nested_ambig)
    assert "secret-ambig-5" not in r_ambig

    bare_escaped_ambig = 'INFO {\\"token\\": {\\"raw\\": \\"a \\\\\\"}\\\\\\" secret-bare-6\\"}}'
    r_bare_ambig = sanitize_acp_stderr(bare_escaped_ambig)
    assert "secret-bare-6" not in r_bare_ambig

    # R8 P1-2: 带前缀的两层嵌套 JSON 字符串凭据 + 超过递归深度的深层嵌套均必须完整脱敏。
    two_layer_prefixed = "INFO " + json.dumps(
        {"outer": json.dumps({"inner": json.dumps({"token": {"raw": "secret-2layer-7"}})})}
    )
    r_two_layer = sanitize_acp_stderr(two_layer_prefixed)
    assert "secret-2layer-7" not in r_two_layer

    # R8 P1-3: 数字开头的无引号凭据必须整段遮盖，绝不能只遮盖数字前缀而泄露尾部。
    digit_prefixed_kv = 'INFO "token": 123abcsecret-tail-8 ok=1'
    r_digit_kv = sanitize_acp_stderr(digit_prefixed_kv)
    assert "123abcsecret-tail-8" not in r_digit_kv
    assert "abcsecret-tail-8" not in r_digit_kv
    assert "ok=1" in r_digit_kv

    digit_prefixed_obj = 'INFO {"token": 123abcsecret-tail-9, "ok": 1}'
    r_digit_obj = sanitize_acp_stderr(digit_prefixed_obj)
    assert "abcsecret-tail-9" not in r_digit_obj
    assert '"ok": 1' in r_digit_obj

    # R9 P1-1: 深层嵌套 JSON 触发 RecursionError 时脱敏必须返回固定脱敏标记且不终止 _read_errors 读取下一行。
    deep_prefixed = "INFO " + ("[" * 2000) + ("]" * 2000)
    r_deep = sanitize_acp_stderr(deep_prefixed)
    assert "truncated structured credential" in r_deep or r_deep.startswith("INFO")

    stderr_stream = asyncio.StreamReader()
    stderr_stream.feed_data((deep_prefixed + "\n").encode("utf-8"))
    stderr_stream.feed_data(b"next-line-after-deep-json\n")
    stderr_stream.feed_eof()

    class _DummyStderrProc:
        stderr = stderr_stream
        returncode = 0

        async def wait(self) -> int:
            return 0

    async def _noop_upd_r9(_p: Dict[str, Any]) -> None:
        return None

    err_conn = ACPConnection(_noop_upd_r9)
    err_conn.process = _DummyStderrProc()  # type: ignore[assignment]
    err_conn._stderr = asyncio.create_task(err_conn._read_errors())
    await asyncio.wait_for(err_conn._stderr, timeout=2.0)
    assert "next-line-after-deep-json" in list(err_conn._errors)
    await err_conn.close(0.2)

    # R10 P1-1: 生产 16 MiB 上限的 StreamReader 收到超 16 MiB 单行 stderr（含尾部敏感凭据）时，
    # 不得触发 readline ValueError 中断读取或令 close() 重抛异常，必须丢弃超限行并继续读取下一行。
    oversized_stream = asyncio.StreamReader(limit=16 * 1024 * 1024)
    oversized_prefix = b'{"token": "' + (b"a" * (16 * 1024 * 1024 + 64)) + b'secret_tail_over_16m"}\n'
    oversized_stream.feed_data(oversized_prefix)
    oversized_stream.feed_data(b"next-line-after-oversized\n")
    oversized_stream.feed_eof()

    class _DummyOversizedStderrProc:
        stderr = oversized_stream
        returncode = 0

        async def wait(self) -> int:
            return 0

    over_conn = ACPConnection(_noop_upd_r9)
    over_conn.process = _DummyOversizedStderrProc()  # type: ignore[assignment]
    over_conn._stderr = asyncio.create_task(over_conn._read_errors())
    await asyncio.wait_for(over_conn._stderr, timeout=5.0)
    over_errors = list(over_conn._errors)
    assert any("oversized line discarded" in item for item in over_errors)
    assert all("secret_tail_over_16m" not in item for item in over_errors)
    assert "next-line-after-oversized" in over_errors
    await over_conn.close(0.2)

    # 无尾随换行即 EOF 的超限单行也必须以固定提示收尾，不抛异常也不泄漏尾部内容。
    eof_over_stream = asyncio.StreamReader(limit=16 * 1024 * 1024)
    eof_over_stream.feed_data(b"x" * (300 * 1024) + b"secret_eof_tail")
    eof_over_stream.feed_eof()

    class _DummyEofOversizedProc:
        stderr = eof_over_stream
        returncode = 0

        async def wait(self) -> int:
            return 0

    eof_over_conn = ACPConnection(_noop_upd_r9)
    eof_over_conn.process = _DummyEofOversizedProc()  # type: ignore[assignment]
    eof_over_conn._stderr = asyncio.create_task(eof_over_conn._read_errors())
    await asyncio.wait_for(eof_over_conn._stderr, timeout=2.0)
    assert list(eof_over_conn._errors) == ["[redacted stderr line: oversized line discarded]"]
    await eof_over_conn.close(0.2)

    # 防御性兜底：即便后台 stderr 读取任务因意外异常结束，close() 也不能重抛并阻断配置重载。
    failed_conn = ACPConnection(_noop_upd_r9)

    async def _fail_stderr() -> None:
        raise ValueError("simulated reader failure")

    failed_conn._stderr = asyncio.create_task(_fail_stderr())
    await asyncio.sleep(0)
    await failed_conn.close(0.2)

    # 2. R6 P1-3: 真实 ACPConnection 上 session/new 超时后，迟到响应仍能由 _read_loop 交给回收器并发出 session/close。
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, acp_timeout=0.08)
    svc = _make_service(tmp_path / "r6_timeout", monkeypatch, cfg)
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    sent_frames: List[Dict[str, Any]] = []
    close_sent = asyncio.Event()
    stdout_reader = asyncio.StreamReader()

    class _FakeWriter:
        def write(self, data: bytes) -> None:
            frame = json.loads(data.decode("utf-8"))
            sent_frames.append(frame)
            if frame.get("method") == "session/close":
                close_sent.set()
                reply = json.dumps({"jsonrpc": "2.0", "id": frame["id"], "result": {}}) + "\n"
                stdout_reader.feed_data(reply.encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    real_conn = ACPConnection(ag._update)
    real_conn.stdout = stdout_reader
    real_conn.stdin = _FakeWriter()  # type: ignore[assignment]
    real_conn.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}}}
    real_conn._reader = asyncio.create_task(real_conn._read_loop())

    ag.connection = real_conn
    ag.capabilities = dict(real_conn.capabilities)
    ag._mount = {"type": "http", "name": "maibot-agent", "url": "http://127.0.0.1:41234/mcp", "headers": []}
    ag._remote_cwd = str(tmp_path)
    # 留一个活跃兄弟，确保超时时不回收整条连接而是走迟到回收器。
    ag._open_sessions["chat_alive"] = "sid-alive"
    ag._session_to_scope["sid-alive"] = "chat_alive"
    ag._active_scopes.add("chat_alive")

    with pytest.raises(asyncio.TimeoutError):
        await ag.connect("chat_late")
    assert len(ag._pending_open_slots) == 1
    new_req = next(f for f in sent_frames if f.get("method") == "session/new")
    # 超时之后对端才返回迟到的 sessionId。
    svc._wake.clear()
    late_reply = json.dumps({"jsonrpc": "2.0", "id": new_req["id"], "result": {"sessionId": "sid-late-1"}}) + "\n"
    stdout_reader.feed_data(late_reply.encode("utf-8"))
    await asyncio.wait_for(close_sent.wait(), timeout=2.0)
    for _ in range(40):
        if not ag._pending_open_slots and not ag._unclosed_remote_sessions:
            break
        await asyncio.sleep(0.02)
    assert ag._pending_open_slots == set()
    assert ag._unclosed_remote_sessions == set()
    assert svc._wake.is_set() is True
    assert any(
        f.get("method") == "session/close" and f.get("params", {}).get("sessionId") == "sid-late-1" for f in sent_frames
    )
    ag._active_scopes.discard("chat_alive")
    stdout_reader.feed_eof()
    await ag.close()


@pytest.mark.asyncio
async def test_r24_full_config_option_removal_clear_and_stale_response_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R24 回归：
    1. config_option_update 发送 [model] 时移除已消失的 thought_level；发送 [] 时清空全部配置项；
    2. set_session_config 收到全量 [model] 移除 thought_level，收到 [] 清空并返回显式 []；
    3. 旧 set_session_config 回执（含已移除项或标量空回执）在较新 config_option_update（移除单项或清空 []）后晚到时，
       不得复活已移除选项，并返回实时 config_options。
    """
    svc = _make_service(
        tmp_path / "r24_cfg_replace",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    reader = asyncio.StreamReader()
    req_step = {"n": 0}

    model_pro = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "pro",
        "options": [{"value": "pro"}, {"value": "mini"}],
    }
    model_mini = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "mini",
        "options": [{"value": "pro"}, {"value": "mini"}],
    }
    thought_high = {
        "id": "thought_level",
        "name": "Thought",
        "category": "thought_level",
        "type": "select",
        "currentValue": "high",
        "options": [{"value": "low"}, {"value": "high"}],
    }

    class _FullListStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                method = msg.get("method")
                if method == "session/set_config_option" and isinstance(rid, int):
                    req_step["n"] += 1
                    n = req_step["n"]
                    if n == 1:
                        # 场景 A: set_session_config 返回 [model_mini]（移除 thought_level）
                        reader.feed_data(
                            (
                                json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [model_mini]}})
                                + "\n"
                            ).encode("utf-8")
                        )
                    elif n == 2:
                        # 场景 B: set_session_config 返回显式 []（清空全部）
                        reader.feed_data(
                            (json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}}) + "\n").encode(
                                "utf-8"
                            )
                        )
                    elif n == 3:
                        # 场景 C: 旧全量回执（含 thought_level）后同批紧跟 config_option_update([model_mini]) 移除 thought_level
                        reader.feed_data(
                            (
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": rid,
                                        "result": {"configOptions": [model_pro, thought_high]},
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                        reader.feed_data(
                            (
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "session/update",
                                        "params": {
                                            "sessionId": "sid-r24-1",
                                            "update": {
                                                "sessionUpdate": "config_option_update",
                                                "configOptions": [model_mini],
                                            },
                                        },
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )
                    elif n == 4:
                        # 场景 D: 旧标量回执 {} 后同批紧跟 config_option_update([]) 清空列表
                        reader.feed_data(
                            (json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}) + "\n").encode("utf-8")
                        )
                        reader.feed_data(
                            (
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "session/update",
                                        "params": {
                                            "sessionId": "sid-r24-1",
                                            "update": {
                                                "sessionUpdate": "config_option_update",
                                                "configOptions": [],
                                            },
                                        },
                                    }
                                )
                                + "\n"
                            ).encode("utf-8")
                        )

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn = ACPConnection(ag._update)
    conn.stdout = reader
    conn.stdin = _FullListStdin()  # type: ignore[assignment]
    conn.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn._reader = asyncio.create_task(conn._read_loop())
    ag.connection = conn
    ag._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag._remote_cwd = str(svc.workspace)
    ag.capabilities = dict(conn.capabilities)
    ag._open_sessions["chat_r24"] = "sid-r24-1"
    ag._session_to_scope["sid-r24-1"] = "chat_r24"
    ag._session_record("chat_r24")["session_id"] = "sid-r24-1"
    ag._record_and_sync_config_options("chat_r24", [model_pro, thought_high])

    # 1. config_option_update 移除单项与清空列表
    await ag._update(
        {
            "sessionId": "sid-r24-1",
            "update": {"sessionUpdate": "config_option_update", "configOptions": [model_mini]},
        }
    )
    assert [opt["id"] for opt in ag.tracker.session_config_options("chat_r24")] == ["model"]
    assert [opt["id"] for opt in ag._session_mode_snapshot("chat_r24").get("configOptions", [])] == ["model"]

    await ag._update(
        {
            "sessionId": "sid-r24-1",
            "update": {"sessionUpdate": "config_option_update", "configOptions": []},
        }
    )
    assert ag.tracker.session_config_options("chat_r24") == []
    assert ag._session_mode_snapshot("chat_r24").get("configOptions", []) == []

    # 2. set_session_config 返回 [model_mini] 移除 thought_level，返回 [] 清空
    ag._record_and_sync_config_options("chat_r24", [model_pro, thought_high])
    res_rm = await ag.set_session_config("chat_r24", "model", "mini")
    assert [opt["id"] for opt in res_rm["config_options"]] == ["model"]
    assert [opt["id"] for opt in ag.tracker.session_config_options("chat_r24")] == ["model"]

    res_clr = await ag.set_session_config("chat_r24", "model", "pro")
    assert res_clr["config_options"] == []
    assert ag.tracker.session_config_options("chat_r24") == []

    # 3. 旧全量回执晚到：不得复活已被 config_option_update([model_mini]) 移除的 thought_level
    ag._record_and_sync_config_options("chat_r24", [model_pro, thought_high])
    res_stale_full = await ag.set_session_config("chat_r24", "thought_level", "high")
    assert [opt["id"] for opt in res_stale_full["config_options"]] == ["model"]
    assert [opt["id"] for opt in ag.tracker.session_config_options("chat_r24")] == ["model"]

    # 4. 旧标量回执晚到：不得复活已被 config_option_update([]) 清空的选项
    res_stale_scalar = await ag.set_session_config("chat_r24", "model", "pro")
    assert res_stale_scalar["config_options"] == []
    assert ag.tracker.session_config_options("chat_r24") == []

    reader.feed_eof()
    conn._reader.cancel()
    await asyncio.gather(conn._reader, return_exceptions=True)
    ag.connection = None
    await ag.close()


@pytest.mark.asyncio
async def test_pr2627_protocol_policy_config_and_recycle_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #2627 评审回归：Authorization 整值脱敏、Desktop v1 鉴权回执、写锁排队超时隔离、进程退出未确认保留所有权、线程化路径校验、非字符串字段防护、配置迁移与 tracker 细节。"""
    import math
    from typing import cast
    from src.agent.acp import ACPConnection, ACPWriteTimeoutError, sanitize_acp_stderr
    from src.agent.mcp_stdio_bridge import ENV_BRIDGE_TIMEOUT, ENV_BRIDGE_URL, main as bridge_main
    from src.agent.policy import extract_changed_paths, has_exec_evidence
    from src.agent.tracker import AgentTaskTracker, deduplicate_modes_with_config_options, normalize_plan_entries
    from src.config.config_upgrade_hooks import apply_config_upgrade_hooks

    # 1. Major #6: Authorization 任意认证方案均完整脱敏并保留非凭据诊断
    redacted_apikey = sanitize_acp_stderr("HTTP 401 Authorization: ApiKey my_secret_key_999 status=401")
    assert "my_secret_key_999" not in redacted_apikey
    assert "Authorization: [redacted]" in redacted_apikey
    assert "status=401" in redacted_apikey

    redacted_basic_diag = sanitize_acp_stderr("Authorization: Basic dXNlcjpwYXNz, status=401")
    assert "dXNlcjpwYXNz" not in redacted_basic_diag
    assert "Authorization: [redacted], status=401" in redacted_basic_diag

    redacted_digest_semi = sanitize_acp_stderr(
        'Authorization: Digest username="alice", x-ext="v1", response="deadbeef1234"; status=401 retry=1'
    )
    assert "deadbeef1234" not in redacted_digest_semi
    assert "alice" not in redacted_digest_semi
    assert "v1" not in redacted_digest_semi
    assert "; status=401 retry=1" in redacted_digest_semi

    redacted_digest_ext = sanitize_acp_stderr(
        'Authorization: Digest username="alice", x-ext="opaque,val", response="deadbeef1234", unknown_tail=401 retry=1'
    )
    assert "deadbeef1234" not in redacted_digest_ext
    assert "alice" not in redacted_digest_ext
    assert "opaque" not in redacted_digest_ext
    assert "unknown_tail=401" not in redacted_digest_ext
    assert "retry=1" in redacted_digest_ext

    redacted_digest_unclosed = sanitize_acp_stderr('Authorization: Digest username="alice, response="deadbeef1234"')
    assert "deadbeef1234" not in redacted_digest_unclosed
    assert "alice" not in redacted_digest_unclosed

    redacted_quoted = sanitize_acp_stderr('Authorization: "ApiKey secret with spaces" ok=1')
    assert "secret" not in redacted_quoted
    assert "spaces" not in redacted_quoted
    assert "ok=1" in redacted_quoted

    # 2. Major #7: Desktop v1 {"authenticated": true} 必须通过，非布尔真值与非对象必须拒绝
    async def _serve_desktop_once(reply_payload: Any) -> Tuple[asyncio.AbstractServer, int]:
        async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readline()
                writer.write((json.dumps(reply_payload) + "\n").encode("utf-8"))
                await writer.drain()
            finally:
                writer.close()

        srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
        port = int(srv.sockets[0].getsockname()[1])
        return srv, port

    async def _noop_update(_params: Dict[str, Any]) -> None:
        return None

    for good_reply in ({"authenticated": True}, {"ok": True}):
        srv, port = await _serve_desktop_once(good_reply)
        try:
            manifest = tmp_path / f"desktop-{port}.json"
            manifest.write_text(json.dumps({"version": 1, "host": "127.0.0.1", "port": port, "token": "tok"}))
            conn = ACPConnection(_noop_update)
            await conn.connect_desktop(manifest, 2.0)
            await conn.close(0.2)
        finally:
            srv.close()
            await srv.wait_closed()

    for bad_reply in ({"authenticated": "yes"}, {"ok": 1}, {"authenticated": False, "error": "bad"}, ["ok"]):
        srv, port = await _serve_desktop_once(bad_reply)
        try:
            manifest = tmp_path / f"desktop-bad-{port}.json"
            manifest.write_text(json.dumps({"version": 1, "host": "127.0.0.1", "port": port, "token": "tok"}))
            conn = ACPConnection(_noop_update)
            with pytest.raises(PermissionError):
                await conn.connect_desktop(manifest, 2.0)
        finally:
            srv.close()
            await srv.wait_closed()

    # 3. Major #8: 写锁排队超时不能使共享传输失效；写出后 drain 超时才使传输失效
    class _ControlledWriter:
        def __init__(self) -> None:
            self.written: List[bytes] = []
            self.block_drain = asyncio.Event()
            self.drain_entered = asyncio.Event()
            self.closed = False

        def write(self, data: bytes) -> None:
            self.written.append(data)

        async def drain(self) -> None:
            self.drain_entered.set()
            await self.block_drain.wait()

        def close(self) -> None:
            self.closed = True

    conn_lock = ACPConnection(_noop_update)
    writer = _ControlledWriter()
    conn_lock.stdin = cast(Any, writer)
    holder = asyncio.create_task(conn_lock.send({"jsonrpc": "2.0", "method": "big"}, timeout=2.0))
    await asyncio.wait_for(writer.drain_entered.wait(), timeout=1.0)
    # 第二个发送等待写锁超时，不应关闭 stdin 或设置 failure
    with pytest.raises(ACPWriteTimeoutError):
        await conn_lock.send({"jsonrpc": "2.0", "id": 99, "result": {}}, timeout=0.05)
    assert conn_lock.failure is None
    assert writer.closed is False
    # 释放前一个 drain，原发送顺利完成
    writer.block_drain.set()
    await holder
    # 写出后 drain 背压超时则必须触发 _fail_transport
    writer.block_drain.clear()
    writer.drain_entered.clear()
    with pytest.raises(ACPWriteTimeoutError):
        await conn_lock.send({"jsonrpc": "2.0", "method": "stuck"}, timeout=0.05)
    assert isinstance(conn_lock.failure, ACPWriteTimeoutError)
    assert writer.closed is True

    # 4. Major #3: 旧 ACP 进程退出未确认时，_recycle_transport_locked 保留所有权并报错，待退出后重试成功释放
    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    class _StubbornProc:
        def __init__(self) -> None:
            self.returncode: Optional[int] = None

    class _StubbornConn:
        def __init__(self) -> None:
            self.process = _StubbornProc()
            self.failure: Optional[Exception] = RuntimeError("broken")
            self.close_calls = 0

        async def close(self, _timeout: float) -> None:
            self.close_calls += 1
            if self.process.returncode is None:
                raise RuntimeError("ACP 子进程退出未确认")

    stubborn = _StubbornConn()
    agent.connection = cast(Any, stubborn)
    agent._abandoned_sessions.add("sid-old")
    with pytest.raises(RuntimeError, match="退出未确认"):
        async with agent._connect_lock:
            await agent._recycle_transport_locked()
    assert agent.connection is stubborn
    assert agent._recycle_pending is True
    assert "sid-old" in agent._abandoned_sessions
    # 模拟旧进程最终退出，再次回收应确认退出并释放所有权
    stubborn.process.returncode = 0
    async with agent._connect_lock:
        await agent._recycle_transport_locked()
    assert agent.connection is None
    assert agent._recycle_pending is False
    assert not agent._abandoned_sessions

    # 5. Major #4: 权限检查在线程中运行，返回后若回合已失效必须 fail-closed 返回 cancelled
    agent._session_to_scope["sid-p4"] = "chat_p4"
    agent._open_sessions["chat_p4"] = "sid-p4"
    agent.register_scope_turn("chat_p4", "tok-p4")
    in_thread = asyncio.Event()
    release_thread = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _slow_eval(*_args: Any, **_kwargs: Any) -> Tuple[str, bool]:
        loop.call_soon_threadsafe(in_thread.set)
        fut = asyncio.run_coroutine_threadsafe(release_thread.wait(), loop)
        fut.result(timeout=2.0)
        return ("ask", True)

    monkeypatch.setattr("src.agent.acp_agent.evaluate_permission_policy", _slow_eval)
    perm_task = asyncio.create_task(
        agent._handle_permission_request(
            {
                "sessionId": "sid-p4",
                "toolCall": {"toolCallId": "tc-1", "kind": "edit", "title": "edit"},
                "options": [{"optionId": "allow_1", "kind": "allow_once", "name": "Allow"}],
            }
        )
    )
    await asyncio.wait_for(in_thread.wait(), timeout=2.0)
    # 在线程运行期间取消该回合，事件循环仍保持响应
    agent.mark_scope_cancelling("chat_p4")
    release_thread.set()
    outcome = await asyncio.wait_for(perm_task, timeout=2.0)
    assert outcome == {"outcome": {"outcome": "cancelled"}}
    assert not agent._permission_waiters
    assert not agent.tracker.has_pending_permissions("chat_p4")

    # 6. Major #9 + R2: 旧配置 agent.acp_timeout = inf 或带引号 "inf" / "+Infinity" 升级到 8.16.46 时均自动迁移，新版本仍拒绝
    for legacy_val in (float("inf"), "inf", " +Infinity "):
        legacy_data: Dict[str, Any] = {"agent": {"acp_timeout": legacy_val}}
        upgraded = apply_config_upgrade_hooks(legacy_data, "bot_config.toml", "8.16.45", "8.16.46")
        assert upgraded.migrated is True
        assert upgraded.data["agent"]["acp_timeout"] == 60.0
    neg_inf_data: Dict[str, Any] = {"agent": {"acp_timeout": "-inf"}}
    assert apply_config_upgrade_hooks(neg_inf_data, "bot_config.toml", "8.16.45", "8.16.46").migrated is False
    same_ver_data: Dict[str, Any] = {"agent": {"acp_timeout": float("inf")}}
    not_upgraded = apply_config_upgrade_hooks(same_ver_data, "bot_config.toml", "8.16.46", "8.16.46")
    assert not_upgraded.migrated is False
    assert math.isinf(not_upgraded.data["agent"]["acp_timeout"])

    # 7. Major #10 & #13: 非字符串/不可哈希 JSON 字段不能抛 TypeError
    bad_tool = {
        "kind": "edit",
        "content": [
            {"type": ["bad"]},
            {"type": "diff", "changes": [{"operation": {"nested": 1}, "path": "a.py"}]},
        ],
    }
    assert extract_changed_paths(bad_tool) == "unknown"
    assert has_exec_evidence(bad_tool, None) is True
    entries = normalize_plan_entries(
        [
            {"content": "Step A", "status": {"bad": 1}},
            {"content": "Step B", "status": "completed"},
        ]
    )
    assert entries == [
        {"content": "Step A", "status": "pending"},
        {"content": "Step B", "status": "completed"},
    ]

    # 8. Minor: bridge 非有限超时、tracker 思考换行边界、多活动工具与布尔 mode 配置不去重
    captured_timeouts: List[float] = []
    monkeypatch.setenv(ENV_BRIDGE_URL, "http://127.0.0.1:1/mcp")
    monkeypatch.setenv(ENV_BRIDGE_TIMEOUT, "nan")
    monkeypatch.setattr(
        "src.agent.mcp_stdio_bridge.run_bridge",
        lambda **kwargs: (captured_timeouts.append(kwargs["timeout"]), 0)[1],
    )
    assert bridge_main([]) == 0
    assert captured_timeouts == [60.0]

    tracker = AgentTaskTracker()
    tracker.mark_running("s1", "c1", ["t1"], "ext1")
    tracker.note_thought("s1", "line 1\n")
    tracker.note_thought("s1", "line 2")
    assert tracker._scopes["s1"].last_thought == "line 2"
    tracker.note_thought("s1", "\nline 3" + (" " * 2500))
    assert tracker._scopes["s1"].last_thought == "line 3"
    tracker.note_thought("s1", " " * 2500)
    assert tracker._scopes["s1"].last_thought == "line 3"
    tracker.note_thought("s1", "\nhello  ")
    tracker.note_thought("s1", "world")
    assert tracker._scopes["s1"].last_thought == "hello  world"
    tracker.note_tool_update("s1", title="Tool A", status="in_progress", call_id="a")
    tracker.note_tool_update("s1", title="Tool B", status="in_progress", call_id="b")
    tracker.note_tool_update("s1", title="Tool A", status="completed", call_id="a")
    assert tracker._scopes["s1"].state == "tool"
    assert tracker._scopes["s1"].active_tool == "Tool B"
    tracker.note_tool_update("s1", title="Tool B", status="completed", call_id="b")
    assert tracker._scopes["s1"].state == "thinking"
    assert tracker._scopes["s1"].active_tool is None

    modes_kept = deduplicate_modes_with_config_options(
        {
            "current_mode_id": "code",
            "available_modes": [{"id": "code", "name": "Code"}, {"id": "plan", "name": "Plan"}],
        },
        [{"id": "auto_toggle", "name": "Auto", "category": "mode", "type": "boolean", "current_value": False}],
    )
    assert modes_kept is not None and len(modes_kept["available_modes"]) == 2
    modes_not_hidden_by_empty = deduplicate_modes_with_config_options(
        {"current_mode_id": "low", "available_modes": [{"id": "low", "name": "Low"}, {"id": "high", "name": "High"}]},
        [
            {
                "id": "thought_level",
                "name": "Thought",
                "type": "select",
                "current_value": "low",
                "options": [
                    {"value": "", "name": "Default"},
                    {"value": "low", "name": "Low"},
                    {"value": "high", "name": "High"},
                ],
            }
        ],
    )
    assert modes_not_hidden_by_empty is not None and len(modes_not_hidden_by_empty["available_modes"]) == 2

    # 9. R2 Major #8: 审批回执等待写锁短暂超 1 个分片时有界重试成功送达；超过总预算则回调中止受影响回合而不杀健康传输
    retry_writer = _ControlledWriter()
    conn_perm = ACPConnection(_noop_update)
    conn_perm.stdin = cast(Any, retry_writer)
    conn_perm._permission_send_slice_timeout = 0.03
    conn_perm._permission_send_total_timeout = 0.25

    async def _allow_perm(_params: Dict[str, Any]) -> Dict[str, Any]:
        return {"outcome": {"outcome": "selected", "optionId": "allow-1"}}

    conn_perm.permission_handler = _allow_perm
    holder2 = asyncio.create_task(conn_perm.send({"jsonrpc": "2.0", "method": "big"}, timeout=2.0))
    await asyncio.wait_for(retry_writer.drain_entered.wait(), timeout=1.0)
    srv_req = asyncio.create_task(
        conn_perm._server_request(
            {"id": 55, "method": "session/request_permission", "params": {"sessionId": "sid-retry"}}
        )
    )
    await asyncio.sleep(0.05)
    retry_writer.block_drain.set()
    await asyncio.gather(holder2, srv_req)
    assert conn_perm.failure is None
    assert any(json.loads(raw.decode("utf-8")).get("id") == 55 for raw in retry_writer.written)

    retry_writer.block_drain.clear()
    retry_writer.drain_entered.clear()
    conn_perm._permission_send_slice_timeout = 0.03
    conn_perm._permission_send_total_timeout = 0.08
    failed_deliveries: List[Tuple[str, str]] = []

    async def _on_perm_fail(sid: str, reason: str) -> None:
        failed_deliveries.append((sid, reason))

    conn_perm.permission_delivery_failed = _on_perm_fail
    holder3 = asyncio.create_task(conn_perm.send({"jsonrpc": "2.0", "method": "stuck_big"}, timeout=2.0))
    await asyncio.wait_for(retry_writer.drain_entered.wait(), timeout=1.0)
    t_start = asyncio.get_running_loop().time()
    await conn_perm._server_request(
        {"id": 56, "method": "session/request_permission", "params": {"sessionId": "sid-stuck"}}
    )
    elapsed_stuck = asyncio.get_running_loop().time() - t_start
    assert len(failed_deliveries) == 1 and failed_deliveries[0][0] == "sid-stuck"
    assert elapsed_stuck >= 0.06  # 确认历经多个分片重试并耗尽总预算后才触发失败回调
    assert conn_perm.failure is None
    retry_writer.block_drain.set()
    await holder3

    # 10. R3 Major #5: 写锁等待预算与写后 drain 预算完全分离；锁在分片末获取仍可顺利 drain，真实 drain 超时则失败且不重发
    class _DelayedDrainWriter:
        def __init__(self, drain_delay: float) -> None:
            self.written: List[bytes] = []
            self.drain_delay = drain_delay
            self.closed = False

        def write(self, data: bytes) -> None:
            self.written.append(data)

        async def drain(self) -> None:
            await asyncio.sleep(self.drain_delay)

        def close(self) -> None:
            self.closed = True

    sep_writer = _DelayedDrainWriter(drain_delay=0.08)
    conn_sep = ACPConnection(_noop_update)
    conn_sep.stdin = cast(Any, sep_writer)
    conn_sep._permission_send_slice_timeout = 0.04
    conn_sep._permission_send_total_timeout = 0.25
    conn_sep._permission_send_drain_timeout = 0.20
    conn_sep.permission_handler = _allow_perm
    await conn_sep._write_lock.acquire()
    req_sep = asyncio.create_task(
        conn_sep._server_request({"id": 57, "method": "session/request_permission", "params": {"sessionId": "sid-sep"}})
    )
    # 在分片接近尾声（32ms / 40ms）才释放写锁；drain 需 35ms，旧版共享分片只剩 8ms 必炸传输，新版独立 drain 预算应成功
    await asyncio.sleep(0.032)
    conn_sep._write_lock.release()
    await req_sep
    assert conn_sep.failure is None
    assert len(sep_writer.written) == 1
    assert json.loads(sep_writer.written[0].decode("utf-8"))["id"] == 57

    # drain_timeout <= 0 时不得开始写入，也不破坏健康传输
    zero_drain_writer = _DelayedDrainWriter(drain_delay=0.0)
    conn_zero = ACPConnection(_noop_update)
    conn_zero.stdin = cast(Any, zero_drain_writer)
    conn_zero._permission_send_drain_timeout = 0.0
    conn_zero.permission_handler = _allow_perm
    zero_fails: List[str] = []

    async def _on_zero_fail(sid: str, _reason: str) -> None:
        zero_fails.append(sid)

    conn_zero.permission_delivery_failed = _on_zero_fail
    await conn_zero._server_request(
        {"id": 58, "method": "session/request_permission", "params": {"sessionId": "sid-zero"}}
    )
    assert zero_drain_writer.written == []
    assert conn_zero.failure is None
    assert zero_fails == ["sid-zero"]

    # 真实写后 drain 超时：仅写入一次、绝不重发，并清理传输
    slow_drain_writer = _DelayedDrainWriter(drain_delay=0.20)
    conn_bp = ACPConnection(_noop_update)
    conn_bp.stdin = cast(Any, slow_drain_writer)
    conn_bp._permission_send_slice_timeout = 0.05
    conn_bp._permission_send_total_timeout = 0.30
    conn_bp._permission_send_drain_timeout = 0.03
    conn_bp.permission_handler = _allow_perm
    await conn_bp._server_request({"id": 59, "method": "session/request_permission", "params": {"sessionId": "sid-bp"}})
    assert isinstance(conn_bp.failure, ACPWriteTimeoutError)
    assert len(slow_drain_writer.written) == 1

    # 11. R3 Major #1/#2/#3: 捕获回合令牌不误杀新回合、不二次 cancel 正在收尾的回合、摘除空闲会话保留 _unclosed_remote_sessions 计数
    cfg_r3 = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        max_chat_sessions=2,
        acp_permission_policy="approval_required",
    )
    svc_r3 = _make_service(tmp_path / "r3_perm_fail", monkeypatch, cfg_r3)
    agent_r3 = AcpAgent(svc_r3)
    svc_r3.agent = agent_r3
    fake_conn_r3 = ACPConnection(_noop_update)
    agent_r3.connection = fake_conn_r3
    agent_r3._open_sessions["chat_a"] = "sid-a"
    agent_r3._session_to_scope["sid-a"] = "chat_a"
    agent_r3._open_sessions["chat_b"] = "sid-b"
    agent_r3._session_to_scope["sid-b"] = "chat_b"
    agent_r3.backend_state["sessions"] = {
        "chat_a": {"session_id": "sid-a", "policy": "ask"},
        "chat_b": {"session_id": "sid-b", "policy": "ask"},
    }
    agent_r3.register_scope_turn("chat_a", "tok-a1")
    fail_handler_a1 = agent_r3._make_permission_delivery_failure_handler(fake_conn_r3, {"sessionId": "sid-a"})

    # Major #1: 回合 A1 已结束且同一 SID 启动了新回合 A2，A1 的陈旧失败回调不得取消 A2 或摘除 sid-a
    agent_r3.clear_scope_turn("chat_a", "tok-a1")
    agent_r3.register_scope_turn("chat_a", "tok-a2")
    turn_a2_cancelled = False

    async def _run_a2() -> None:
        nonlocal turn_a2_cancelled
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            turn_a2_cancelled = True
            raise

    task_a2 = asyncio.create_task(_run_a2())
    svc_r3._active_turns["chat_a"] = task_a2
    svc_r3._active_turn_tokens["chat_a"] = "tok-a2"
    await fail_handler_a1("stale-timeout")
    await asyncio.sleep(0)
    assert not task_a2.cancelled() and not turn_a2_cancelled
    assert agent_r3._open_sessions.get("chat_a") == "sid-a"

    # Major #2: 若同一回合 A2 已进入取消收尾（在 _cancelled_scopes / _cancelling_turn_tokens 中），失败回调不得二次 cancel()
    fail_handler_a2 = agent_r3._make_permission_delivery_failure_handler(fake_conn_r3, {"sessionId": "sid-a"})
    cancel_count = 0
    cleanup_gate = asyncio.Event()

    async def _run_a2_unwinding() -> None:
        nonlocal cancel_count
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancel_count += 1
            await cleanup_gate.wait()
            raise

    task_a2.cancel()
    await asyncio.gather(task_a2, return_exceptions=True)
    task_unwinding = asyncio.create_task(_run_a2_unwinding())
    svc_r3._active_turns["chat_a"] = task_unwinding
    svc_r3._active_turn_tokens["chat_a"] = "tok-a2"
    await asyncio.sleep(0)
    # 模拟用户先发起取消，回合进入收尾阶段
    agent_r3.mark_scope_cancelling("chat_a")
    svc_r3._cancelled_scopes.add("chat_a")
    task_unwinding.cancel()
    await asyncio.sleep(0)
    assert cancel_count == 1
    # 此时审批回执投递失败回调到达：不得触发第二次 cancel()
    await fail_handler_a2("timeout-during-unwind")
    await asyncio.sleep(0)
    assert cancel_count == 1 and not task_unwinding.done()
    cleanup_gate.set()
    await asyncio.gather(task_unwinding, return_exceptions=True)
    svc_r3._active_turns.pop("chat_a", None)
    svc_r3._active_turn_tokens.pop("chat_a", None)
    svc_r3._cancelled_scopes.discard("chat_a")
    agent_r3.clear_scope_turn("chat_a", "tok-a2")

    # 更早回合 A1 的回调在 A2 已完成后仍不得摘除 sid-a
    await fail_handler_a1("ancient-timeout")
    assert agent_r3._open_sessions.get("chat_a") == "sid-a"

    # Major #3: 当前最新回合 A2 已结束且无活跃回合时，摘除 A 必须复用 _detach_abandoned_session，保留 _unclosed_remote_sessions 计数并清持久化 SID
    await fail_handler_a2("idle-timeout")
    assert "sid-a" in agent_r3._abandoned_sessions
    assert "sid-a" in agent_r3._unclosed_remote_sessions
    assert "chat_a" not in agent_r3._open_sessions
    assert "sid-a" not in agent_r3._session_to_scope
    assert "session_id" not in agent_r3.backend_state["sessions"]["chat_a"]
    # max_chat_sessions=2 时 B 活跃 + A 未确认关闭 = 2，不得放行 C 建第 3 个远端会话
    assert not agent_r3._can_schedule_scope("chat_c", {"chat_b"})


@pytest.mark.asyncio
async def test_pr2627_maintainer_review_points_and_r4_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """PR #2627 维护者 6 项评审意见 + CodeRabbit R4 全部修复点端到端回归测试。"""
    import logging
    from types import SimpleNamespace
    from src.agent import messaging as agent_messaging
    from src.agent.acp_agent import select_next_runnable_batch
    from src.agent.provider import AgentToolProvider, CHAT_TOOLS
    from src.agent.tracker import AgentTaskTracker
    from src.webui.routers import agent as agent_router_mod

    # ------------------------------------------------------------------
    # Point #1: WebUI 发送目标与 IM 回传解耦（默认仅 WebUI 显示，显式 reply_to_chat=True 才发回原聊天）
    # ------------------------------------------------------------------
    svc1 = _make_service(
        tmp_path / "p1_webui_decouple",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1

    fake_chat_a = SimpleNamespace(
        session_id="chat_a",
        is_group_session=True,
        group_name="测试群 Alpha",
        user_nickname="",
        user_id="",
        group_id="10001",
    )
    monkeypatch.setattr(agent_router_mod, "agent_service", svc1)
    monkeypatch.setattr(agent_router_mod.chat_manager, "sessions", {"chat_a": fake_chat_a})
    monkeypatch.setattr(svc1, "resolve_chat_name", lambda cid: "测试群 Alpha" if cid == "chat_a" else "")

    async def _run_local(coro: Awaitable[Any]) -> Any:
        return await coro

    # 直接测试路由函数（同事件循环）
    monkeypatch.setattr(agent_router_mod, "run_on_main_loop", _run_local)
    res_webui_only = await agent_router_mod.message(
        agent_router_mod.AgentMessage(text="WebUI 调试命令", scope_key="chat_a")
    )
    assert res_webui_only["scope_key"] == "chat_a"
    assert res_webui_only["chat_id"] == ""
    assert res_webui_only["chat_name"] == "测试群 Alpha"
    assert res_webui_only["reply_to_chat"] is False
    assert ag1.inbox[0].get("scope_key") == "chat_a"
    assert "reply_to" not in ag1.inbox[0]

    # 紧接着有一条真实 IM 消息来自 chat_a，不能与 WebUI-only 消息混批
    im_task_id = await ag1.enqueue("群里提问", reply_to="chat_a")
    selected1 = select_next_runnable_batch(
        ag1.inbox, busy_scopes=set(), scope_resolver=ag1.scope_key_for, uses_per_chat=True
    )
    assert selected1 is not None
    sel_scope1, sel_batch1 = selected1
    assert sel_scope1 == "chat_a"
    assert [r["id"] for r in sel_batch1] == [res_webui_only["id"]]

    # WebUI 取消队列里的 WebUI-only 任务时，返回正确的 scope_key="chat_a" 且不泄露给 chat_a 侧取消
    with pytest.raises(PermissionError):
        ag1.pop_queued_task(res_webui_only["id"], chat_id="chat_a")
    cancelled_q = ag1.pop_queued_task(res_webui_only["id"])
    assert cancelled_q is not None and cancelled_q["scope_key"] == "chat_a" and cancelled_q["chat_id"] == ""

    # 显式勾选 reply_to_chat=True 才会设置 reply_to="chat_a"
    res_reply = await agent_router_mod.message(
        agent_router_mod.AgentMessage(text="请发回群里", scope_key="chat_a", reply_to_chat=True)
    )
    assert res_reply["scope_key"] == "chat_a"
    assert res_reply["chat_id"] == "chat_a"
    assert res_reply["reply_to_chat"] is True
    assert any(r["id"] == res_reply["id"] and r.get("reply_to") == "chat_a" for r in ag1.inbox)
    assert im_task_id
    await ag1.close()

    # ------------------------------------------------------------------
    # Point #2: full_access 始终自动发 allow_once（不污染外部持久授权），仅 WebUI 显式点击才发 allow_always
    # ------------------------------------------------------------------
    svc2 = _make_service(
        tmp_path / "p2_allow_once",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    ag2._session_to_scope["sid-p2"] = "chat_p2"
    ag2._open_sessions["chat_p2"] = "sid-p2"
    ag2.register_scope_turn("chat_p2", "tok-p2")

    both_opts = [
        {"optionId": "o-once", "kind": "allow_once", "name": "Allow once"},
        {"optionId": "o-always", "kind": "allow_always", "name": "Allow always"},
    ]
    r_both = await ag2._handle_permission_request(
        {"sessionId": "sid-p2", "toolCall": {"kind": "execute", "title": "bash"}, "options": both_opts}
    )
    assert r_both == {"outcome": {"outcome": "selected", "optionId": "o-once"}}

    # 若对端只提供 allow_always，自动放行绝不静默升级，返回 cancelled
    r_only_always = await ag2._handle_permission_request(
        {
            "sessionId": "sid-p2",
            "toolCall": {"kind": "execute", "title": "bash"},
            "options": [{"optionId": "o-always", "kind": "allow_always", "name": "Allow always"}],
        }
    )
    assert r_only_always == {"outcome": {"outcome": "cancelled"}}
    await ag2.close()

    # ------------------------------------------------------------------
    # Point #3: 等待人工审批期间同时暂停 turn_timeout 与 idle_timeout，且 IM 触发审批每轮节流发送一次通知
    # ------------------------------------------------------------------
    paused_flag = True
    evt = asyncio.Event()

    async def _work() -> Dict[str, str]:
        await asyncio.sleep(0.14)
        return {"stopReason": "end_turn"}

    work_task = asyncio.create_task(_work())

    async def _unpause_later() -> None:
        nonlocal paused_flag
        await asyncio.sleep(0.12)
        paused_flag = False
        evt.set()

    unpauser = asyncio.create_task(_unpause_later())
    res_wd, reason_wd = await AcpAgent._await_prompt_with_watchdogs(
        work_task,
        activity_event=evt,
        turn_timeout=0.06,
        idle_timeout=0.04,
        idle_paused=lambda: paused_flag,
    )
    await unpauser
    assert reason_wd is None
    assert res_wd == {"stopReason": "end_turn"}

    # 未暂停时 turn_timeout 依然正常触发
    never_done = asyncio.create_task(asyncio.sleep(5.0))
    _res_to, reason_to = await AcpAgent._await_prompt_with_watchdogs(
        never_done,
        activity_event=asyncio.Event(),
        turn_timeout=0.04,
        idle_timeout=0.20,
        idle_paused=lambda: False,
    )
    never_done.cancel()
    await asyncio.gather(never_done, return_exceptions=True)
    assert reason_to == "turn"

    # IM 审批提示节流（每轮最多 1 次）与 WebUI-only 不发 IM 提示
    svc3 = _make_service(
        tmp_path / "p3_approval_notice",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag3 = AcpAgent(svc3)
    await ag3.load()
    svc3.agent = ag3
    ag3._session_to_scope["sid-p3"] = "chat_im"
    ag3._open_sessions["chat_im"] = "sid-p3"
    ag3.register_scope_turn("chat_im", "tok-im")
    svc3._active_turn_chats["chat_im"] = {"chat_im"}

    notices: List[Tuple[str, str]] = []

    async def _fake_report_approval(_svc: Any, target: str, tool_title: str, **_kwargs: Any) -> None:
        notices.append((target, tool_title))

    monkeypatch.setattr(agent_messaging, "report_approval_pending", _fake_report_approval)

    p_req1 = asyncio.create_task(
        ag3._handle_permission_request(
            {
                "sessionId": "sid-p3",
                "toolCall": {"toolCallId": "tc-1", "kind": "execute", "title": "run deploy"},
                "options": both_opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert notices == [("chat_im", "run deploy")]
    # 同回合第二个审批不重复刷屏
    p_req2 = asyncio.create_task(
        ag3._handle_permission_request(
            {
                "sessionId": "sid-p3",
                "toolCall": {"toolCallId": "tc-2", "kind": "execute", "title": "run test"},
                "options": both_opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert len(notices) == 1
    # 手动点击 allow_always 依然正常回传 o-always
    pending_ids = list(ag3._permission_waiters.keys())
    assert len(pending_ids) == 2
    await svc3.respond_permission(pending_ids[0], "allow_always")
    await svc3.respond_permission(pending_ids[1], "allow_once")
    assert await p_req1 == {"outcome": {"outcome": "selected", "optionId": "o-always"}}
    assert await p_req2 == {"outcome": {"outcome": "selected", "optionId": "o-once"}}
    await ag3.close()

    # ------------------------------------------------------------------
    # Point #4: 废弃 auto 映射为 auto_accept_edits，建连绝不暗中发 session/set_mode 或写 auto_mode_negotiated
    # ------------------------------------------------------------------
    sent_methods: List[str] = []

    class _NoAutoConn(_SequencedFakeACPConnection):
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.failure: Optional[Exception] = None
            self.capabilities: Dict[str, Any] = {
                "mcpCapabilities": {"http": True},
                "sessionCapabilities": {"resume": {}, "close": {}},
            }

        async def start(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def initialize(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return dict(self.capabilities)

        async def open_session(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return {
                "sessionId": "sid-no-auto",
                "modes": {
                    "currentModeId": "ask",
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
            }

        async def request(self, method: str, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            sent_methods.append(method)
            return {}

        async def close(self, *_a: Any, **_kw: Any) -> None:
            return None

    svc4 = _make_service(
        tmp_path / "p4_no_auto_neg",
        monkeypatch,
        AgentConfig.model_validate({"enabled": True, "session_scope": "per_chat", "acp_permission_policy": "auto"}),
    )
    assert svc4.config.acp_permission_policy == "auto_accept_edits"
    monkeypatch.setattr("src.agent.acp_session_pool.ACPConnection", _NoAutoConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    ag4 = AcpAgent(svc4)
    await ag4.load()
    svc4.agent = ag4
    sid4 = await ag4.connect("chat_p4")
    assert sid4 == "sid-no-auto"
    assert "session/set_mode" not in sent_methods
    assert "session/set_config_option" not in sent_methods
    assert "auto_mode_negotiated" not in ag4._session_record("chat_p4")
    # 原生模式仍正常同步到 tracker 供用户在 WebUI 手动切换
    assert ag4.tracker.session_mode_metadata("chat_p4")["modes"]["currentModeId"] == "ask"
    await ag4.close()

    # ------------------------------------------------------------------
    # Point #5: per_chat 升级检测到旧顶层共享 session_id 时打 WARNING 并在 status/events 暴露标记
    # ------------------------------------------------------------------
    svc5 = _make_service(
        tmp_path / "p5_legacy_shared",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag5 = AcpAgent(svc5)
    ag5.history.root.mkdir(parents=True, exist_ok=True)
    state_file = ag5.history.root / "state.json"
    state_file.write_text(
        json.dumps({"inbox": [], "backends": {"acp": {"backend_state": {"session_id": "legacy-shared-999"}}}}),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        await ag5.load()
    svc5.agent = ag5
    assert ag5.has_legacy_shared_session is True
    assert any("旧版全局共享 ACP 会话" in rec.message for rec in caplog.records)
    assert svc5.status()["legacy_shared_session_present"] is True
    assert svc5.status(chat_id="chat_a")["legacy_shared_session_present"] is False
    monkeypatch.setattr(agent_router_mod, "agent_service", svc5)
    ev5 = await agent_router_mod.events(after=0, generation="")
    assert ev5["legacy_shared_session_present"] is True
    await ag5.close()

    # ------------------------------------------------------------------
    # Point #6: agent_reset_session 严禁群聊可见/调用；仅 WebUI、受信任 Agent 自身、allow_users 白名单私聊可用
    # ------------------------------------------------------------------
    assert "agent_cancel" in CHAT_TOOLS
    assert "agent_reset_session" not in CHAT_TOOLS

    svc6 = _make_service(
        tmp_path / "p6_reset_guard",
        monkeypatch,
        AgentConfig(
            enabled=True,
            session_scope="per_chat",
            allow_groups=["qq:g-100"],
            allow_users=["qq:u-owner"],
        ),
    )
    ag6 = AcpAgent(svc6)
    await ag6.load()
    svc6.agent = ag6
    ag6._session_record("priv_owner")["session_id"] = "sid-owner"
    provider = AgentToolProvider(svc6)

    group_ctx = ToolAvailabilityContext(
        session_id="grp_100",
        platform="qq",
        group_id="g-100",
        user_id="u-random",
        is_group_chat=True,
    )
    group_tools = {t.name for t in await provider.list_tools(group_ctx)}
    assert "agent_cancel" in group_tools
    assert "agent_reset_session" not in group_tools
    grp_invoke = await provider.invoke(
        ToolInvocation(tool_name="agent_reset_session", arguments={}),
        ToolExecutionContext(
            session_id="grp_100",
            platform="qq",
            group_id="g-100",
            user_id="u-random",
            is_group_chat=True,
        ),
    )
    assert grp_invoke.success is False
    assert "群聊" in grp_invoke.error_message

    # allow_users 白名单私聊允许查看并调用 reset
    priv_owner_ctx = ToolAvailabilityContext(
        session_id="priv_owner", platform="qq", user_id="u-owner", is_group_chat=False
    )
    assert "agent_reset_session" in {t.name for t in await provider.list_tools(priv_owner_ctx)}
    priv_owner_res = await provider.invoke(
        ToolInvocation(tool_name="agent_reset_session", arguments={}),
        ToolExecutionContext(session_id="priv_owner", platform="qq", user_id="u-owner", is_group_chat=False),
    )
    assert priv_owner_res.success is True
    assert "session_id" not in ag6._session_record("priv_owner")

    # 受信任 Agent 自身始终允许
    self_ctx = ToolAvailabilityContext(session_id=svc6.agent_id)
    assert "agent_reset_session" in {t.name for t in await provider.list_tools(self_ctx)}
    await ag6.close()

    # 未配置白名单（默认开放）的普通私聊同样禁止 reset
    svc6_open = _make_service(
        tmp_path / "p6_reset_open",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag6_open = AcpAgent(svc6_open)
    await ag6_open.load()
    svc6_open.agent = ag6_open
    provider_open = AgentToolProvider(svc6_open)
    priv_other_ctx = ToolAvailabilityContext(
        session_id="priv_other", platform="qq", user_id="u-other", is_group_chat=False
    )
    assert "agent_cancel" in {t.name for t in await provider_open.list_tools(priv_other_ctx)}
    assert "agent_reset_session" not in {t.name for t in await provider_open.list_tools(priv_other_ctx)}
    priv_other_res = await provider_open.invoke(
        ToolInvocation(tool_name="agent_reset_session", arguments={}),
        ToolExecutionContext(session_id="priv_other", platform="qq", user_id="u-other", is_group_chat=False),
    )
    assert priv_other_res.success is False
    await ag6_open.close()

    # ------------------------------------------------------------------
    # CodeRabbit R4 #2/#3/#4/#5/#6 回归
    # ------------------------------------------------------------------
    svc_r4 = _make_service(
        tmp_path / "r4_fixes",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_r4 = AcpAgent(svc_r4)
    await ag_r4.load()
    svc_r4.agent = ag_r4

    async def _noop_u(_p: Dict[str, Any]) -> None:
        return None

    conn_r4 = ACPConnection(_noop_u)
    ag_r4.connection = conn_r4
    ag_r4._open_sessions["chat_r4"] = "sid-r4"
    ag_r4._session_to_scope["sid-r4"] = "chat_r4"
    ag_r4._session_record("chat_r4")["session_id"] = "sid-r4"

    # R4 #3: 空闲期捕获 (captured_token=None, seq=0)，之后有新回合跑完 (seq=1)，旧空闲回调不得摘除 sid-r4
    idle_handler = ag_r4._make_permission_delivery_failure_handler(conn_r4, {"sessionId": "sid-r4"})
    ag_r4.register_scope_turn("chat_r4", "tok-newer")
    ag_r4.clear_scope_turn("chat_r4", "tok-newer")
    await idle_handler("stale-idle-timeout")
    assert ag_r4._open_sessions.get("chat_r4") == "sid-r4"

    # R4 #2/#4/#5: prompt 已结束（_prompt_active_tokens 已清），run_batch 正处于 post-end_turn 落盘阶段时，
    # 不得 cancel turn_task，但会摘除 SID 并重试落盘成功
    ag_r4.register_scope_turn("chat_r4", "tok-finishing")
    post_handler = ag_r4._make_permission_delivery_failure_handler(conn_r4, {"sessionId": "sid-r4"})
    finishing_cancelled = False

    async def _finishing_turn() -> None:
        nonlocal finishing_cancelled
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            finishing_cancelled = True
            raise

    fin_task = asyncio.create_task(_finishing_turn())
    svc_r4._active_turns["chat_r4"] = fin_task
    svc_r4._active_turn_tokens["chat_r4"] = "tok-finishing"
    # 注意：_prompt_active_tokens 未包含 chat_r4（模拟 session/prompt 已结束进入 save/flush 阶段）
    save_calls = {"n": 0}
    orig_save = ag_r4.save

    async def _flaky_save() -> None:
        save_calls["n"] += 1
        if save_calls["n"] == 1:
            raise OSError("transient disk error")
        await orig_save()

    monkeypatch.setattr(ag_r4, "save", _flaky_save)
    await post_handler("post-prompt-timeout")
    await asyncio.sleep(0)
    assert not fin_task.cancelled() and not finishing_cancelled
    assert "chat_r4" not in ag_r4._open_sessions
    assert "session_id" not in ag_r4._session_record("chat_r4")
    assert save_calls["n"] == 2
    fin_task.cancel()
    await asyncio.gather(fin_task, return_exceptions=True)
    svc_r4._active_turns.pop("chat_r4", None)
    svc_r4._active_turn_tokens.pop("chat_r4", None)
    ag_r4.clear_scope_turn("chat_r4", "tok-finishing")
    ag_r4.connection = None
    await ag_r4.close()

    # R4 #6: note_thought 截断超长尾随空白时保留尾部后缀（如换行），确保后续 chunk 正确另起一行
    tr = AgentTaskTracker()
    tr.mark_running("s-ws", "c-ws", ["t-ws"], "ext-ws")
    tr.note_thought("s-ws", "old line" + (" " * 2500) + "\n")
    tr.note_thought("s-ws", "fresh line")
    assert tr._scopes["s-ws"].last_thought == "fresh line"


@pytest.mark.asyncio
async def test_pr2627_round4_review_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 Round-4 审查修复：
    1. WebUI reply_to_chat=True 附带 agent_talk 回传说明；reply_to_chat=False 时审批卡片不泄露到群聊 agent_status。
    2. 审批等待受独立 acp_approval_timeout 上限约束（避免并发 1 死锁），且审批前执行耗时不会漏扣 remaining_turn。
    3. 同轮第一次审批全部处理完后，后续再次进入审批阻塞会重新向 IM 发送提醒。
    4. 从 per_chat 切回 shared 时，tracker.restore_state() 与 tracker.snapshot() 均对齐 uses_per_chat。
    """
    from types import SimpleNamespace

    from src.agent import messaging as agent_messaging
    from src.agent.tracker import SHARED_SCOPE_KEY
    from src.webui.routers import agent as agent_router_mod

    # 1a. WebUI reply_to_chat=True 入队文本包含目标聊天与 agent_talk 回传提示，且 reply_to_chat=False 保留原文本
    svc1 = _make_service(
        tmp_path / "r4_reply_to_chat",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1

    fake_chat_a = SimpleNamespace(
        session_id="chat_a",
        is_group_session=True,
        group_name="测试群 Alpha",
        user_nickname="",
        user_id="",
        group_id="10001",
    )
    monkeypatch.setattr(agent_router_mod, "agent_service", svc1)
    monkeypatch.setattr(agent_router_mod.chat_manager, "sessions", {"chat_a": fake_chat_a})
    monkeypatch.setattr(svc1, "resolve_chat_name", lambda cid: "测试群 Alpha" if cid == "chat_a" else "")

    async def _run_local(coro: Awaitable[Any]) -> Any:
        return await coro

    monkeypatch.setattr(agent_router_mod, "run_on_main_loop", _run_local)

    res_private = await agent_router_mod.message(
        agent_router_mod.AgentMessage(text="私下巡检日志", scope_key="chat_a", reply_to_chat=False)
    )
    rec_private = next(r for r in ag1.inbox if r["id"] == res_private["id"])
    private_text = rec_private["items"][0]["parts"][0]["text"]
    assert private_text == "私下巡检日志"
    assert "reply_to" not in rec_private

    res_relay = await agent_router_mod.message(
        agent_router_mod.AgentMessage(text="把结果发回群里", scope_key="chat_a", reply_to_chat=True)
    )
    rec_relay = next(r for r in ag1.inbox if r["id"] == res_relay["id"])
    relay_text = rec_relay["items"][0]["parts"][0]["text"]
    assert "把结果发回群里" in relay_text
    assert svc1.relay_tool in relay_text
    assert "chat_a" in relay_text
    assert rec_relay.get("reply_to") == "chat_a"

    # 1b. reply_to_chat=False 私下指令触发权限审批时，chat_id 为空，群聊 agent_status() 看不到待审批卡片
    ag1._session_to_scope["sid-priv"] = "chat_a"
    ag1._open_sessions["chat_a"] = "sid-priv"
    ag1.register_scope_turn("chat_a", "tok-priv")
    ag1.pending_turns["chat_a"] = {"chat_id": "", "input_ids": [res_private["id"]]}
    svc1._active_turn_chats["chat_a"] = set()
    opts = [
        {"optionId": "o-once", "kind": "allow_once", "name": "Allow once"},
        {"optionId": "o-reject", "kind": "reject_once", "name": "Reject once"},
    ]
    priv_perm_task = asyncio.create_task(
        ag1._handle_permission_request(
            {
                "sessionId": "sid-priv",
                "toolCall": {"toolCallId": "tc-priv", "kind": "execute", "title": "secret shell cmd"},
                "options": opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    group_status = svc1.status(chat_id="chat_a")
    assert group_status["pending_permissions"] == []
    webui_status = svc1.status()
    assert len(webui_status["pending_permissions"]) == 1
    assert webui_status["pending_permissions"][0]["scope_key"] == "chat_a"
    assert webui_status["pending_permissions"][0]["chat_id"] == ""
    assert webui_status["pending_permissions"][0]["chat_name"] == "测试群 Alpha"
    req_id = webui_status["pending_permissions"][0]["request_id"]
    await svc1.respond_permission(req_id, "reject_once")
    assert await priv_perm_task == {"outcome": {"outcome": "selected", "optionId": "o-reject"}}
    await ag1.close()

    # 2a. 独立审批等待超时 acp_approval_timeout：即使 turn_timeout 暂停，审批超时也会触发 "approval"
    never_done_approval = asyncio.create_task(asyncio.sleep(5.0))
    _res_ap, reason_ap = await AcpAgent._await_prompt_with_watchdogs(
        never_done_approval,
        activity_event=asyncio.Event(),
        turn_timeout=10.0,
        idle_timeout=10.0,
        idle_paused=lambda: True,
        approval_timeout=0.06,
    )
    never_done_approval.cancel()
    await asyncio.gather(never_done_approval, return_exceptions=True)
    assert reason_ap == "approval"

    # 2b. 计时扣减：每次执行一段时间后进入审批（paused_before=False -> paused_after=True），必须扣减执行耗时
    paused_state = {"value": False}
    evt2 = asyncio.Event()

    async def _periodic_approval_driver() -> None:
        # 每轮跑 0.035s 就切入审批 0.015s 再恢复；如果漏扣执行耗时，turn_timeout=0.06 将永远不会触发
        for _ in range(6):
            await asyncio.sleep(0.035)
            paused_state["value"] = True
            evt2.set()
            await asyncio.sleep(0.015)
            paused_state["value"] = False
            evt2.set()

    long_prompt = asyncio.create_task(asyncio.sleep(5.0))
    driver = asyncio.create_task(_periodic_approval_driver())
    _res_leak, reason_leak = await AcpAgent._await_prompt_with_watchdogs(
        long_prompt,
        activity_event=evt2,
        turn_timeout=0.06,
        idle_timeout=1.0,
        idle_paused=lambda: paused_state["value"],
        approval_timeout=5.0,
    )
    driver.cancel()
    long_prompt.cancel()
    await asyncio.gather(driver, long_prompt, return_exceptions=True)
    assert reason_leak == "turn"

    # 3. 同轮二次审批提醒：第一波审批全部解决后，同轮后续再次审批阻塞必须重新提醒 IM
    svc3 = _make_service(
        tmp_path / "r4_renotify",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag3 = AcpAgent(svc3)
    await ag3.load()
    svc3.agent = ag3
    ag3._session_to_scope["sid-r4"] = "chat_im"
    ag3._open_sessions["chat_im"] = "sid-r4"
    ag3.register_scope_turn("chat_im", "tok-r4")
    svc3._active_turn_chats["chat_im"] = {"chat_im"}

    notices3: List[Tuple[str, str]] = []

    async def _fake_report3(_svc: Any, target: str, tool_title: str, **_kwargs: Any) -> None:
        notices3.append((target, tool_title))

    monkeypatch.setattr(agent_messaging, "report_approval_pending", _fake_report3)

    req_wave1 = asyncio.create_task(
        ag3._handle_permission_request(
            {
                "sessionId": "sid-r4",
                "toolCall": {"toolCallId": "tc-w1", "kind": "edit", "title": "edit file"},
                "options": opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert notices3 == [("chat_im", "edit file")]
    wave1_id = next(iter(ag3._permission_waiters.keys()))
    await svc3.respond_permission(wave1_id, "allow_once")
    assert await req_wave1 == {"outcome": {"outcome": "selected", "optionId": "o-once"}}

    # 同一回合继续运行后第二次触发审批，应重新发送提醒
    req_wave2 = asyncio.create_task(
        ag3._handle_permission_request(
            {
                "sessionId": "sid-r4",
                "toolCall": {"toolCallId": "tc-w2", "kind": "execute", "title": "run shell"},
                "options": opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert notices3 == [("chat_im", "edit file"), ("chat_im", "run shell")]
    wave2_id = next(iter(ag3._permission_waiters.keys()))
    await svc3.respond_permission(wave2_id, "allow_once")
    assert await req_wave2 == {"outcome": {"outcome": "selected", "optionId": "o-once"}}
    await ag3.close()

    # 4. per_chat 切回 shared：tracker.restore_state() 与 snapshot() 将遗留 scope_key 归入 __shared__
    svc4 = _make_service(
        tmp_path / "r4_shared_switch",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="shared", acp_permission_policy="full_access"),
    )
    ag4 = AcpAgent(svc4)
    ag4.inbox = [
        {
            "id": "legacy-queued-1",
            "time": "2026-12-11T10:00:00+08:00",
            "kind": "user",
            "scope_key": "chat_old",
            "reply_to": "chat_old",
            "items": [{"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "旧模式残留任务"}]}],
        }
    ]
    ag4.backend_state = {
        "session_id": "shared-sid-1",
        "sessions": {"chat_old": {"session_id": "per-chat-sid-old", "updated_at": 100.0}},
    }
    ag4.tracker.restore_state(
        ag4.inbox,
        ag4.backend_state,
        ag4.scope_key_for,
        uses_per_chat=ag4.uses_per_chat_sessions,
    )
    snap4 = ag4.tracker.snapshot(
        inbox=ag4.inbox,
        scope_resolver=ag4.scope_key_for,
        chat_name_resolver=lambda cid: cid,
        uses_per_chat=ag4.uses_per_chat_sessions,
    )
    assert [t["scope_key"] for t in snap4["queued_tasks"]] == [SHARED_SCOPE_KEY]
    assert [s["scope_key"] for s in snap4["sessions"]] == [SHARED_SCOPE_KEY]
    assert snap4["sessions"][0]["external_session_id"] == "shared-sid-1"
    assert snap4["sessions"][0]["queued_count"] == 1
    await ag4.close()


@pytest.mark.asyncio
async def test_acp_followup_wire_seq_opening_buffer_rollback_wake_and_stop_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #2627 follow-up 回归：
    1. _active_wire_update_seq 读取 _active_update_seq（通知先到、响应后到仍允许更新）；
    2. session/new 同批紧随的 config_option_update / current_mode_update 不丢失且未提交前不开审批；
    3. connect() 保存失败回滚同步恢复 tracker 绑定 SID；
    4. service.stop() 旧进程退出未确认时保留 _pending_close_agent，阻止下次重载启动替代连接并在退出后完成清理；
    5. cancel_task() 取消队首排队任务后立即唤醒调度器；
    6. report_approval_pending() 在等待运行时就绪后若审批已解决/取消则跳过入队；
    7. policy 单文件 edits 片段识别 old_str/new_str；
    8. tracker.note_thought 非换行超长尾随空白实际进入截断分支并保留尾部制表符。
    """
    from typing import cast
    from src.agent import messaging as agent_messaging
    from src.agent.policy import evaluate_permission_policy
    from src.agent.tracker import AgentTaskTracker

    # 1. Major #1: 通知先到（pro）、随后 set_session_config 响应后到（mini），必须按 _active_update_seq 正确更新为 mini
    svc1 = _make_service(
        tmp_path / "f1_wire_seq",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1

    reader1 = asyncio.StreamReader()
    model_pro = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "pro",
        "options": [{"value": "pro"}, {"value": "mini"}],
    }
    model_mini = {**model_pro, "currentValue": "mini"}

    class _NotifyBeforeResponseStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") == "session/set_config_option" and isinstance(rid, int):
                    # 同一批里先发旧值 pro 通知，再发确认 mini 响应
                    payload = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-f1",
                                    "update": {
                                        "sessionUpdate": "config_option_update",
                                        "configOptions": [model_pro],
                                    },
                                },
                            }
                        )
                        + "\n"
                        + json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [model_mini]}})
                        + "\n"
                    )
                    reader1.feed_data(payload.encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = cast(Any, _NotifyBeforeResponseStdin())
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    ag1._open_sessions["chat_f1"] = "sid-f1"
    ag1._session_to_scope["sid-f1"] = "chat_f1"
    ag1._session_record("chat_f1")["session_id"] = "sid-f1"
    ag1._record_and_sync_config_options("chat_f1", [model_pro])

    res_f1 = await ag1.set_session_config("chat_f1", "model", "mini")
    assert res_f1["value"] == "mini"
    assert ag1.tracker.session_config_options("chat_f1")[0]["current_value"] == "mini"

    # 2. Major #5: session/new 同批紧随 config_option_update 与 current_mode_update，必须在提交后完整保留
    reader2 = asyncio.StreamReader()
    mode_payload = {
        "currentModeId": "ask",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "code", "name": "Code"}],
    }

    class _OpenWithImmediateUpdateStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") == "session/new" and isinstance(rid, int):
                    batch = (
                        json.dumps(
                            {"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "sid-new-buf", "modes": mode_payload}}
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-new-buf",
                                    "update": {
                                        "sessionUpdate": "config_option_update",
                                        "configOptions": [model_mini],
                                    },
                                },
                            }
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-new-buf",
                                    "update": {
                                        "sessionUpdate": "current_mode_update",
                                        "currentModeId": "code",
                                    },
                                },
                            }
                        )
                        + "\n"
                    )
                    reader2.feed_data(batch.encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn2 = ACPConnection(ag1._update)
    conn2.stdout = reader2
    conn2.stdin = cast(Any, _OpenWithImmediateUpdateStdin())
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag1.connection = conn2
    ag1._open_sessions.clear()
    ag1._session_to_scope.clear()

    sid_new = await ag1.connect("chat_buf")
    assert sid_new == "sid-new-buf"
    assert [opt["id"] for opt in ag1.tracker.session_config_options("chat_buf")] == ["model"]
    assert ag1.tracker.session_config_options("chat_buf")[0]["current_value"] == "mini"
    assert ag1.tracker.session_mode_metadata("chat_buf")["modes"]["currentModeId"] == "code"
    assert not ag1._opening_control_updates

    # 3. Minor #3: connect() 保存失败回滚必须恢复 tracker 原 SID（原为空时清空）
    class _OneShotFailConn(_SequencedFakeACPConnection):
        failure: Optional[Exception] = None

        async def open_session(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return {"sessionId": "sid-will-fail-save"}

        async def request(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return {}

        async def close(self, *_a: Any, **_kw: Any) -> None:
            return None

    ag1.connection = cast(Any, _OneShotFailConn())
    ag1.tracker.bind_session("chat_rb", "sid-prev-bound")
    orig_save1 = ag1.save

    async def _boom_save() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ag1, "save", _boom_save)
    with pytest.raises(OSError, match="disk full"):
        await ag1.connect("chat_rb")
    assert ag1.tracker.bound_session_id("chat_rb") == "sid-prev-bound"
    monkeypatch.setattr(ag1, "save", orig_save1)

    reader1.feed_eof()
    reader2.feed_eof()
    conn1._reader.cancel()
    conn2._reader.cancel()
    await asyncio.gather(conn1._reader, conn2._reader, return_exceptions=True)
    ag1.connection = None
    await ag1.close()

    # 4. Outside-diff: service.stop() 关闭旧进程退出未确认时保留 _pending_close_agent，阻止重载启动替代连接并在退出后完成清理
    svc_stop = _make_service(
        tmp_path / "f4_stop_retry",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag_stubborn = AcpAgent(svc_stop)
    await ag_stubborn.load()

    class _StubbornProc4:
        returncode: Optional[int] = None

    class _StubbornConn4:
        def __init__(self) -> None:
            self.process = _StubbornProc4()
            self.failure: Optional[Exception] = None
            self.close_calls = 0

        async def close(self, _timeout: float) -> None:
            self.close_calls += 1
            if self.process.returncode is None:
                raise RuntimeError("ACP 子进程退出未确认")

    stub_conn4 = _StubbornConn4()
    ag_stubborn.connection = cast(Any, stub_conn4)
    svc_stop.agent = ag_stubborn
    svc_stop._settings = svc_stop.config.model_dump()

    # 第一次重载（修改配置触发重启）因旧进程未退出报错，必须保留 _pending_close_agent 且不启动新 agent
    monkeypatch.setattr(svc_stop.config, "acp_timeout", 99.0)
    with pytest.raises(RuntimeError, match="退出未确认"):
        await svc_stop._reload()
    assert svc_stop.agent is None
    assert svc_stop._pending_close_agent is ag_stubborn
    assert stub_conn4.close_calls == 1

    # 旧进程仍未退出时第二次重载仍必须阻断，不能悄悄启动第二个连接
    with pytest.raises(RuntimeError, match="退出未确认"):
        await svc_stop._reload()
    assert svc_stop.agent is None
    assert svc_stop._pending_close_agent is ag_stubborn
    assert stub_conn4.close_calls == 2

    # 模拟旧进程最终退出后，重载成功清理旧引用并启动新 Agent
    stub_conn4.process.returncode = 0
    await svc_stop._reload()
    assert svc_stop._pending_close_agent is None
    assert svc_stop.agent is not None and svc_stop.agent is not ag_stubborn
    await svc_stop.stop()

    # 5. Minor #2: cancel_task() 取消队首排队任务后必须设置 _wake 唤醒调度器
    svc_wake = _make_service(
        tmp_path / "f5_cancel_wake",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag_wake = AcpAgent(svc_wake)
    await ag_wake.load()
    svc_wake.agent = ag_wake
    tid_wake = await ag_wake.enqueue("队首阻塞任务", reply_to="chat_w")
    svc_wake._wake.clear()
    c_res = await svc_wake.cancel_task(task_id=tid_wake)
    assert c_res["cancelled"] is True
    assert svc_wake._wake.is_set() is True
    await ag_wake.close()

    # 6. Minor #5: report_approval_pending 在等待运行时就绪期间若审批已解决则跳过入队
    svc_msg = _make_service(
        tmp_path / "f6_approval_recheck",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag_msg = AcpAgent(svc_msg)
    await ag_msg.load()
    svc_msg.agent = ag_msg
    enqueued_notices: List[str] = []

    class _FakeRuntime:
        def enqueue_internal_task(self, *, source_kind: str, text: str, reason: str) -> None:
            _ = (source_kind, reason)
            enqueued_notices.append(text)

    async def _slow_get_runtime(target: str) -> _FakeRuntime:
        _ = target
        # 模拟等待 runtime 期间 WebUI 已批准该请求
        ag_msg._permission_waiters.pop("req-fast", None)
        return _FakeRuntime()

    from src.chat.heart_flow import heartflow_manager as hf_mod

    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda t: t)
    monkeypatch.setattr(hf_mod.heartflow_manager, "get_or_create_heartflow_chat", _slow_get_runtime)
    ag_msg._permission_waiters["req-fast"] = ("chat_m", asyncio.get_running_loop().create_future(), [])
    await agent_messaging.report_approval_pending(svc_msg, "chat_m", "run cmd", request_id="req-fast")
    assert enqueued_notices == []
    # 仍在等待中时正常入队
    ag_msg._permission_waiters["req-still"] = ("chat_m", asyncio.get_running_loop().create_future(), [])
    await agent_messaging.report_approval_pending(svc_msg, "chat_m", "run cmd", request_id="req-still")
    assert len(enqueued_notices) == 1
    ag_msg._permission_waiters.clear()
    await ag_msg.close()

    # 7. Minor #1: auto_accept_edits 下单文件 edits 片段包含 old_str/new_str 时正常自动放行
    ws7 = tmp_path / "ws7"
    ws7.mkdir()
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "notes.md", "edits": [{"old_str": "a", "new_str": "b"}]}},
        cwd=str(ws7),
    ) == ("allow", True)

    # 8. Minor #2-test: 非换行超长尾随空白截断实际进入 trailing_ws[-ws_keep:] 分支并保留尾部制表符
    tr8 = AgentTaskTracker()
    tr8.mark_running("s8", "c8", ["t8"], "ext8")
    tr8.note_thought("s8", "x" + (" " * 256) + ("\t" * 256))
    tr8.note_thought("s8", "y")
    assert tr8._scopes["s8"].last_thought.endswith("\ty")


@pytest.mark.asyncio
async def test_acp_opening_buffer_late_timeout_load_batch_and_approval_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #2629 合入后收尾加固：
    1. 存在活跃兄弟会话时开会话超时，宽限期内到达的迟到响应不再重建 _opening_control_updates 脏缓冲；
    2. session/load 同批紧随的 current_mode_update / config_option_update 在响应后立即退出回放态并按序生效；
    3. _opening_control_updates 按控件频道保留最新通知，大量 config_option_update 不会挤掉 current_mode_update；
    4. report_approval_pending 同步校验 future.done()、回合令牌一致性和同作用域剩余待审批请求回退。
    """
    from typing import cast
    from src.agent import messaging as agent_messaging

    # 1. 开会话超时（存在活跃兄弟会话不回收连接）-> 迟到响应与同批通知不能污染后续恢复
    svc1 = _make_service(
        tmp_path / "c1_late_open",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=0.05, max_chat_sessions=4),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1

    reader1 = asyncio.StreamReader()
    resume_ids: List[int] = []
    stale_opt = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "stale-old",
        "options": [{"value": "stale-old"}, {"value": "fresh"}],
    }

    class _LateResumeStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                method = msg.get("method")
                if not isinstance(rid, int):
                    continue
                if method == "session/resume":
                    resume_ids.append(rid)
                    if len(resume_ids) == 2:
                        # 第二次恢复：仅返回 modes，不再携带 configOptions，验证不会回放首次迟到的 stale-old
                        resp = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "sessionId": "sid-late-1",
                                    "modes": {"currentModeId": "code", "availableModes": [{"id": "code"}]},
                                },
                            }
                        )
                        reader1.feed_data((resp + "\n").encode("utf-8"))
                elif method == "session/close":
                    reader1.feed_data((json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}) + "\n").encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = cast(Any, _LateResumeStdin())
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    ag1._open_sessions["chat_sib"] = "sid-sib"
    ag1._session_to_scope["sid-sib"] = "chat_sib"
    ag1._active_scopes.add("chat_sib")
    ag1.backend_state["sessions"] = {"chat_late": {"session_id": "sid-late-1"}}

    with pytest.raises(asyncio.TimeoutError):
        await ag1.connect("chat_late")
    assert len(resume_ids) == 1
    reaper_task = ag1._reaping_saved_sids.get("sid-late-1")
    assert reaper_task is not None

    late_batch = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": resume_ids[0],
                "result": {
                    "sessionId": "sid-late-1",
                    "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "code"}]},
                },
            }
        )
        + "\n"
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "sid-late-1",
                    "update": {"sessionUpdate": "config_option_update", "configOptions": [stale_opt]},
                },
            }
        )
        + "\n"
    )
    reader1.feed_data(late_batch.encode("utf-8"))
    await reaper_task
    assert not ag1._opening_control_updates

    ag1._active_scopes.discard("chat_sib")
    sid_retry = await ag1.connect("chat_late")
    assert sid_retry == "sid-late-1"
    assert ag1.tracker.session_config_options("chat_late") == []

    # 2. session/load 响应与紧随控件通知同批到达：响应后即退出回放态，通知不被 response 覆盖
    svc2 = _make_service(
        tmp_path / "c2_load_batch",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2

    reader2 = asyncio.StreamReader()
    opt_mini = {**stale_opt, "currentValue": "mini", "options": [{"value": "pro"}, {"value": "mini"}]}

    class _LoadBatchStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") == "session/load" and isinstance(rid, int):
                    batch = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "sessionId": "sid-load-1",
                                    "modes": {
                                        "currentModeId": "ask",
                                        "availableModes": [{"id": "ask"}, {"id": "code"}],
                                    },
                                },
                            }
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-load-1",
                                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "code"},
                                },
                            }
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-load-1",
                                    "update": {"sessionUpdate": "config_option_update", "configOptions": [opt_mini]},
                                },
                            }
                        )
                        + "\n"
                    )
                    reader2.feed_data(batch.encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = cast(Any, _LoadBatchStdin())
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "loadSession": True, "sessionCapabilities": {}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)
    ag2.backend_state["sessions"] = {"chat_load": {"session_id": "sid-load-1"}}

    sid_loaded = await ag2.connect("chat_load")
    assert sid_loaded == "sid-load-1"
    assert ag2.tracker.session_mode_metadata("chat_load")["modes"]["currentModeId"] == "code"
    assert ag2.tracker.session_config_options("chat_load")[0]["current_value"] == "mini"
    assert not ag2._replaying_sessions
    assert not ag2._opening_control_updates

    # 3. 40 条 config_option_update 不挤掉同批的 current_mode_update
    reader3 = asyncio.StreamReader()

    class _BurstOpeningStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") == "session/new" and isinstance(rid, int):
                    lines = [
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "sessionId": "sid-burst-1",
                                    "modes": {
                                        "currentModeId": "ask",
                                        "availableModes": [{"id": "ask"}, {"id": "code"}],
                                    },
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-burst-1",
                                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "code"},
                                },
                            }
                        ),
                    ]
                    for idx in range(40):
                        val = f"v{idx}"
                        opt = {
                            "id": "model",
                            "name": "Model",
                            "category": "model",
                            "type": "select",
                            "currentValue": val,
                            "options": [{"value": val}],
                        }
                        lines.append(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "session/update",
                                    "params": {
                                        "sessionId": "sid-burst-1",
                                        "update": {"sessionUpdate": "config_option_update", "configOptions": [opt]},
                                    },
                                }
                            )
                        )
                    reader3.feed_data(("\n".join(lines) + "\n").encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn3 = ACPConnection(ag2._update)
    conn3.stdout = reader3
    conn3.stdin = cast(Any, _BurstOpeningStdin())
    conn3.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn3._reader = asyncio.create_task(conn3._read_loop())
    ag2.connection = conn3
    ag2._open_sessions.clear()
    ag2._session_to_scope.clear()
    ag2.capabilities = dict(conn3.capabilities)

    sid_burst = await ag2.connect("chat_burst")
    assert sid_burst == "sid-burst-1"
    assert ag2.tracker.session_mode_metadata("chat_burst")["modes"]["currentModeId"] == "code"
    assert ag2.tracker.session_config_options("chat_burst")[0]["current_value"] == "v39"
    assert not ag2._opening_control_updates

    for rd, cn in ((reader1, conn1), (reader2, conn2), (reader3, conn3)):
        rd.feed_eof()
        assert cn._reader is not None
        cn._reader.cancel()
        await asyncio.gather(cn._reader, return_exceptions=True)
    ag1.connection = None
    ag2.connection = None
    await ag1.close()
    await ag2.close()

    # 4. report_approval_pending：future.done() 拦截、同作用域剩余待审批回退、回合切换跳过
    svc4 = _make_service(
        tmp_path / "c4_approval_race",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat"),
    )
    ag4 = AcpAgent(svc4)
    await ag4.load()
    svc4.agent = ag4
    notices: List[str] = []

    class _FakeRuntime4:
        def enqueue_internal_task(self, *, source_kind: str, text: str, reason: str) -> None:
            _ = (source_kind, reason)
            notices.append(text)

    async def _get_runtime_hook(target: str) -> _FakeRuntime4:
        _ = target
        if hook_action is not None:
            hook_action()
        return _FakeRuntime4()

    from src.chat.heart_flow import heartflow_manager as hf_mod

    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda t: t)
    monkeypatch.setattr(hf_mod.heartflow_manager, "get_or_create_heartflow_chat", _get_runtime_hook)

    loop = asyncio.get_running_loop()
    ag4._scope_turn_tokens["chat_m"] = "turn-1"

    # 4a: req-done 仍在字典中，但等待 runtime 期间 Future 已完成（无剩余待审批）-> 跳过
    fut_done: asyncio.Future[Tuple[Any, str]] = loop.create_future()
    ag4._permission_waiters["req-done"] = ("chat_m", fut_done, [])

    def _complete_done() -> None:
        fut_done.set_result(("allow", ""))

    hook_action: Optional[Callable[[], None]] = _complete_done
    await agent_messaging.report_approval_pending(
        svc4, "chat_m", "命令A", request_id="req-done", scope_key="chat_m", turn_token="turn-1"
    )
    assert notices == []
    ag4._permission_waiters.clear()

    # 4b: 同回合并发 A/B，等待 runtime 期间 A 被解决但 B 仍等待 -> 不丢提醒，且展示 B 的标题
    fut_a: asyncio.Future[Tuple[Any, str]] = loop.create_future()
    fut_b: asyncio.Future[Tuple[Any, str]] = loop.create_future()
    ag4._permission_waiters["req-a"] = ("chat_m", fut_a, [])
    ag4._permission_waiters["req-b"] = ("chat_m", fut_b, [])
    ag4.tracker.add_pending_permission(
        request_id="req-a",
        scope_key="chat_m",
        chat_id="chat_m",
        session_id="sid-m",
        tool_call_id="tc-a",
        tool_kind="execute",
        title="命令A",
        detail="",
        changed_paths=[],
        paths_unknown=False,
        within_workspace=True,
        options=[],
    )
    ag4.tracker.add_pending_permission(
        request_id="req-b",
        scope_key="chat_m",
        chat_id="chat_m",
        session_id="sid-m",
        tool_call_id="tc-b",
        tool_kind="edit",
        title="编辑B",
        detail="",
        changed_paths=[],
        paths_unknown=False,
        within_workspace=True,
        options=[],
    )

    def _finish_a() -> None:
        fut_a.set_result(("allow", ""))
        ag4.tracker.remove_pending_permission("req-a")

    hook_action = _finish_a
    await agent_messaging.report_approval_pending(
        svc4, "chat_m", "命令A", request_id="req-a", scope_key="chat_m", turn_token="turn-1"
    )
    assert len(notices) == 1
    assert "编辑B" in notices[0]

    # 4c: 等待 runtime 期间回合已切换为 turn-2 -> 旧 turn-1 通知跳过
    def _switch_turn() -> None:
        ag4._scope_turn_tokens["chat_m"] = "turn-2"

    hook_action = _switch_turn
    await agent_messaging.report_approval_pending(
        svc4, "chat_m", "编辑B", request_id="req-b", scope_key="chat_m", turn_token="turn-1"
    )
    assert len(notices) == 1

    ag4._permission_waiters.clear()
    await ag4.close()
