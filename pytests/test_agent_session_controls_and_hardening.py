"""ACP 动态会话控制、WebUI 路由、模式防回跳、并发调度与协议边界回归测试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast

import asyncio
import json
import logging
import math

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from pytests.agent_test_helpers import (
    _FakeMCPServer,
    _GovernanceFakeACPConnection,
    _make_service,
)
from src.agent import messaging as agent_messaging
from src.agent.acp import ACPConnection, ACPWriteTimeoutError, sanitize_acp_stderr
from src.agent.acp_agent import AcpAgent, select_next_runnable_batch
from src.agent.config import AgentConfig
from src.agent.mcp_stdio_bridge import ENV_BRIDGE_TIMEOUT, ENV_BRIDGE_URL, main as bridge_main
from src.agent.policy import evaluate_permission_policy, extract_changed_paths, has_exec_evidence
from src.agent.provider import CHAT_TOOLS, AgentToolProvider
from src.agent.service import _ActiveTurn
from src.agent.tracker import (
    SHARED_SCOPE_KEY,
    AgentTaskTracker,
    deduplicate_modes_with_config_options,
    normalize_plan_entries,
)
from src.chat.heart_flow import heartflow_manager as hf_mod
from src.config.config_upgrade_hooks import apply_config_upgrade_hooks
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

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    _conn, sid = await agent.connect("chat_a")

    snap = service.status()
    session_info = next(item for item in snap["sessions"] if item["scope_key"] == "chat_a")
    assert session_info["modes"]["current_mode_id"] == "code"
    assert [opt["id"] for opt in session_info["config_options"]] == ["thought_level", "fast_mode"]
    assert [c["value"] for c in session_info["config_options"][0]["options"]] == ["low", "high"]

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

    # 收到带 category=mode 的 config_option_update 后，modes 自动去重隐藏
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

    mode_api = client.post("/api/webui/agent/sessions/mode", json={"scope_key": "chat_a", "mode_id": "code"})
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
    """无总超时的 session/prompt 仍受 _write_timeout 约束；写入超时映射 504，EOF 断连映射 502。"""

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

    blocked.stdin = cast(Any, _BlockedWriter())
    with pytest.raises(ConnectionError, match="写入超时"):
        await blocked.request("session/prompt", {"sessionId": "s1", "prompt": []}, timeout=None)

    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True))
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_w", "s1")

    class _TimeoutConn:
        failure = None

        async def request(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ACPWriteTimeoutError("ACP stdin 写入超时，对端可能已停止读取管道")

    class _EofWithChineseWordConn:
        failure = None

        async def request(self, *_args: Any, **_kwargs: Any) -> Any:
            raise ConnectionError("ACP 连接已关闭\nstderr: 外部工具提示 超时 重试")

    agent.connection = cast(Any, _TimeoutConn())
    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _run_local(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
    with pytest.raises(HTTPException) as exc_info:
        await agent_router.set_session_mode(agent_router.AgentSessionModeRequest(scope_key="chat_w", mode_id="plan"))
    assert exc_info.value.status_code == 504

    agent.connection = cast(Any, _EofWithChineseWordConn())
    with pytest.raises(HTTPException) as eof_exc:
        await agent_router.set_session_mode(agent_router.AgentSessionModeRequest(scope_key="chat_w", mode_id="plan"))
    assert eof_exc.value.status_code == 502


@pytest.mark.asyncio
async def test_set_mode_stale_session_guard_and_router_timeout_504(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """set_session_mode 在途期间会话变更拒绝覆写 tracker，超时路由返回 504。"""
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

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", lambda update: _RaceModeConn(update))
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
    agent._bind_open_session("chat_m", "gov-sess-new")
    release_mode.set()
    with pytest.raises(ValueError, match="已变更或重置"):
        await switch_task
    modes_state = agent.tracker.get_session_modes("chat_m")
    assert modes_state is not None and modes_state["current_mode_id"] == "code"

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
async def test_config_option_removal_clear_wire_order_and_concurrent_switch_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证配置项全量替换/清空、同批前后序更新按线序落定，以及并发切换由单调版本防旧响应回写。"""
    svc = _make_service(
        tmp_path,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    reader = asyncio.StreamReader()
    req_step = {"n": 0}
    pending_rids: List[int] = []
    model_pro = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "pro",
        "options": [{"value": "pro"}, {"value": "mini"}],
    }
    model_mini = {**model_pro, "currentValue": "mini"}
    thought_high = {
        "id": "thought_level",
        "name": "Thought",
        "category": "thought_level",
        "type": "select",
        "currentValue": "high",
        "options": [{"value": "low"}, {"value": "high"}],
    }

    class _OrderedConfigStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") != "session/set_config_option" or not isinstance(rid, int):
                    continue
                req_step["n"] += 1
                n = req_step["n"]
                if n == 1:
                    reader.feed_data(
                        (json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [model_mini]}}) + "\n").encode(
                            "utf-8"
                        )
                    )
                elif n == 2:
                    reader.feed_data(
                        (json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}}) + "\n").encode("utf-8")
                    )
                elif n == 3:
                    # 通知先到（pro），响应后到（mini）
                    batch = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-cfg-1",
                                    "update": {"sessionUpdate": "config_option_update", "configOptions": [model_pro]},
                                },
                            }
                        )
                        + "\n"
                        + json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [model_mini]}})
                        + "\n"
                    )
                    reader.feed_data(batch.encode("utf-8"))
                elif n == 4:
                    # 响应先到（含 thought_level），紧跟 config_option_update 移除 thought_level
                    batch = (
                        json.dumps(
                            {"jsonrpc": "2.0", "id": rid, "result": {"configOptions": [model_pro, thought_high]}}
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-cfg-1",
                                    "update": {"sessionUpdate": "config_option_update", "configOptions": [model_mini]},
                                },
                            }
                        )
                        + "\n"
                    )
                    reader.feed_data(batch.encode("utf-8"))
                elif n == 5:
                    # 标量空回执先到，紧跟 config_option_update([]) 清空列表
                    batch = (
                        json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}})
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-cfg-1",
                                    "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                                },
                            }
                        )
                        + "\n"
                    )
                    reader.feed_data(batch.encode("utf-8"))
                else:
                    # 并发切换：先记录请求 ID，由测试控制乱序返回
                    pending_rids.append(rid)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn = ACPConnection(ag._update)
    conn.stdout = reader
    conn.stdin = cast(Any, _OrderedConfigStdin())
    conn.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn._reader = asyncio.create_task(conn._read_loop())
    ag.connection = conn
    ag._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag._remote_cwd = str(svc.workspace)
    ag.capabilities = dict(conn.capabilities)
    ag._bind_open_session("chat_cfg", "sid-cfg-1")
    ag._session_record("chat_cfg")["session_id"] = "sid-cfg-1"
    ag.tracker.set_session_config_options("chat_cfg", [model_pro, thought_high])

    # 1. config_option_update 移除单项与清空列表
    await ag._update(
        {
            "sessionId": "sid-cfg-1",
            "update": {"sessionUpdate": "config_option_update", "configOptions": [model_mini]},
        }
    )
    assert [opt["id"] for opt in ag.tracker.get_session_config_options("chat_cfg")] == ["model"]

    await ag._update(
        {"sessionId": "sid-cfg-1", "update": {"sessionUpdate": "config_option_update", "configOptions": []}}
    )
    assert ag.tracker.get_session_config_options("chat_cfg") == []

    # 2. set_session_config 返回全量 [model_mini] 移除 thought_level，返回 [] 清空
    ag.tracker.set_session_config_options("chat_cfg", [model_pro, thought_high])
    res_rm = await ag.set_session_config("chat_cfg", "model", "mini")
    assert [opt["id"] for opt in res_rm["config_options"]] == ["model"]
    assert [opt["id"] for opt in ag.tracker.get_session_config_options("chat_cfg")] == ["model"]

    res_clr = await ag.set_session_config("chat_cfg", "model", "pro")
    assert res_clr["config_options"] == []
    assert ag.tracker.get_session_config_options("chat_cfg") == []

    # 3. 通知先到（pro）+ 响应后到（mini）-> 最终为 mini
    ag.tracker.set_session_config_options("chat_cfg", [model_pro])
    res_notify_first = await ag.set_session_config("chat_cfg", "model", "mini")
    assert res_notify_first["value"] == "mini"
    assert ag.tracker.get_session_config_options("chat_cfg")[0]["current_value"] == "mini"

    # 4. 响应先到 + 紧跟 config_option_update 移除单项 -> 读循环消费后保持移除后的 [model_mini]
    ag.tracker.set_session_config_options("chat_cfg", [model_pro, thought_high])
    await ag.set_session_config("chat_cfg", "thought_level", "high")
    await asyncio.sleep(0.01)
    assert [opt["id"] for opt in ag.tracker.get_session_config_options("chat_cfg")] == ["model"]

    # 5. 标量空回执 + 紧跟 config_option_update([]) -> 读循环消费后保持 []
    await ag.set_session_config("chat_cfg", "model", "pro")
    await asyncio.sleep(0.01)
    assert ag.tracker.get_session_config_options("chat_cfg") == []

    # 6. 并发切换乱序响应：先发请求 A（pro），再发请求 B（mini）；B 先回、A 后回时绝不回退为 pro
    ag.tracker.set_session_config_options("chat_cfg", [model_pro])
    t_slow = asyncio.create_task(ag.set_session_config("chat_cfg", "model", "pro"))
    await asyncio.sleep(0.01)
    t_fast = asyncio.create_task(ag.set_session_config("chat_cfg", "model", "mini"))
    await asyncio.sleep(0.01)
    assert len(pending_rids) == 2
    reader.feed_data(
        (json.dumps({"jsonrpc": "2.0", "id": pending_rids[1], "result": {"configOptions": [model_mini]}}) + "\n").encode(
            "utf-8"
        )
    )
    res_fast = await t_fast
    assert res_fast["value"] == "mini"
    reader.feed_data(
        (json.dumps({"jsonrpc": "2.0", "id": pending_rids[0], "result": {"configOptions": [model_pro]}}) + "\n").encode(
            "utf-8"
        )
    )
    res_slow = await t_slow
    assert res_slow["value"] == "mini"
    assert ag.tracker.get_session_config_options("chat_cfg")[0]["current_value"] == "mini"

    reader.feed_eof()
    conn._reader.cancel()
    await asyncio.gather(conn._reader, return_exceptions=True)
    ag.connection = None
    await ag.close()


@pytest.mark.asyncio
async def test_session_load_replay_shielding_prevents_mode_bar_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """session/load 回放期内与 _meta.isReplay=True 的旧控制帧绝不回跳覆盖最新模式栏，响应后的实时更新按序生效。"""
    svc = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    reader = asyncio.StreamReader()
    opt_old = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "type": "select",
        "currentValue": "stale-replay",
        "options": [{"value": "stale-replay"}, {"value": "pro"}, {"value": "mini"}],
    }
    opt_mini = {**opt_old, "currentValue": "mini"}

    class _LoadReplayStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") == "session/load" and isinstance(rid, int):
                    # 响应前：历史回放控制帧（必须被屏蔽）
                    # 响应体：权威当前状态 ask
                    # 响应后同批：实时最新控制帧（code + mini，必须按序生效）
                    batch = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-load-1",
                                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "legacy-old"},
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
                                    "update": {"sessionUpdate": "config_option_update", "configOptions": [opt_old]},
                                },
                            }
                        )
                        + "\n"
                        + json.dumps(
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
                    reader.feed_data(batch.encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn = ACPConnection(ag._update)
    conn.stdout = reader
    conn.stdin = cast(Any, _LoadReplayStdin())
    conn.capabilities = {"mcpCapabilities": {"http": True}, "loadSession": True, "sessionCapabilities": {}}
    conn._reader = asyncio.create_task(conn._read_loop())
    ag.connection = conn
    ag._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag._remote_cwd = str(svc.workspace)
    ag.capabilities = dict(conn.capabilities)
    ag.backend_state["sessions"] = {"chat_load": {"session_id": "sid-load-1"}}

    _conn_loaded, sid_loaded = await ag.connect("chat_load")
    assert sid_loaded == "sid-load-1"
    modes = ag.tracker.get_session_modes("chat_load")
    assert modes is not None and modes["current_mode_id"] == "code"
    assert ag.tracker.get_session_config_options("chat_load")[0]["current_value"] == "mini"
    assert ag._get_session("chat_load").replaying_session_id is None

    # 显式标记 _meta.isReplay=True 的迟到历史控制帧也不得回跳覆盖当前模式与配置
    await ag._update(
        {
            "sessionId": "sid-load-1",
            "_meta": {"isReplay": True},
            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"},
        }
    )
    await ag._update(
        {
            "sessionId": "sid-load-1",
            "_meta": {"isReplay": True},
            "update": {"sessionUpdate": "config_option_update", "configOptions": [opt_old]},
        }
    )
    modes_after = ag.tracker.get_session_modes("chat_load")
    assert modes_after is not None and modes_after["current_mode_id"] == "code"
    assert ag.tracker.get_session_config_options("chat_load")[0]["current_value"] == "mini"

    reader.feed_eof()
    conn._reader.cancel()
    await asyncio.gather(conn._reader, return_exceptions=True)
    ag.connection = None
    await ag.close()


@pytest.mark.asyncio
async def test_session_new_immediate_and_burst_control_updates_apply_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """session/new 响应同批紧随的控件通知与突发 40 条配置更新按线序完整生效，不丢失模式变更。"""
    svc = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    reader = asyncio.StreamReader()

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
                    reader.feed_data(("\n".join(lines) + "\n").encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn = ACPConnection(ag._update)
    conn.stdout = reader
    conn.stdin = cast(Any, _BurstOpeningStdin())
    conn.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn._reader = asyncio.create_task(conn._read_loop())
    ag.connection = conn
    ag._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag._remote_cwd = str(svc.workspace)
    ag.capabilities = dict(conn.capabilities)

    _conn_burst, sid_burst = await ag.connect("chat_burst")
    assert sid_burst == "sid-burst-1"
    modes = ag.tracker.get_session_modes("chat_burst")
    assert modes is not None and modes["current_mode_id"] == "code"
    assert ag.tracker.get_session_config_options("chat_burst")[0]["current_value"] == "v39"

    reader.feed_eof()
    conn._reader.cancel()
    await asyncio.gather(conn._reader, return_exceptions=True)
    ag.connection = None
    await ag.close()


@pytest.mark.asyncio
async def test_late_open_timeout_reaps_sid_and_ignores_stale_control_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 ACPConnection 上 session/new 与 session/resume 超时后迟到 SID 自动关闭，且迟到控制帧不污染后续恢复。"""
    # 1. session/new 超时后迟到 sessionId 由后台回收器自动 session/close 并唤醒调度器
    cfg = AgentConfig(enabled=True, session_scope="per_chat", max_chat_sessions=2, acp_timeout=0.06)
    svc = _make_service(tmp_path / "late_new", monkeypatch, cfg)
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    sent_frames: List[Dict[str, Any]] = []
    close_sent = asyncio.Event()
    stdout_reader = asyncio.StreamReader()

    class _LateNewWriter:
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
    real_conn.stdin = cast(Any, _LateNewWriter())
    real_conn.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"close": {}}}
    real_conn._reader = asyncio.create_task(real_conn._read_loop())

    ag.connection = real_conn
    ag.capabilities = dict(real_conn.capabilities)
    ag._mount = {"type": "http", "name": "maibot-agent", "url": "http://127.0.0.1:41234/mcp", "headers": []}
    ag._remote_cwd = str(tmp_path)
    ag._bind_open_session("chat_alive", "sid-alive")
    ag._get_session("chat_alive").active = True

    with pytest.raises(asyncio.TimeoutError):
        await ag.connect("chat_late")
    assert len(ag._pending_open_slots) == 1
    new_req = next(f for f in sent_frames if f.get("method") == "session/new")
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
    ag._get_session("chat_alive").active = False
    stdout_reader.feed_eof()
    await ag.close()

    # 2. session/resume 超时后迟到响应与同批 config_option_update 不污染后续重试
    svc2 = _make_service(
        tmp_path / "late_resume",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_timeout=0.05, max_chat_sessions=4),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2

    reader2 = asyncio.StreamReader()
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
                        resp = json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "sessionId": "sid-late-r",
                                    "modes": {"currentModeId": "code", "availableModes": [{"id": "code"}]},
                                },
                            }
                        )
                        reader2.feed_data((resp + "\n").encode("utf-8"))
                elif method == "session/close":
                    reader2.feed_data((json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}) + "\n").encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = cast(Any, _LateResumeStdin())
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)
    ag2._bind_open_session("chat_sib", "sid-sib")
    ag2._get_session("chat_sib").active = True
    ag2.backend_state["sessions"] = {"chat_late": {"session_id": "sid-late-r"}}

    with pytest.raises(asyncio.TimeoutError):
        await ag2.connect("chat_late")
    reaper_task = ag2._reaping_saved_sids.get("sid-late-r")
    assert reaper_task is not None

    late_batch = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": resume_ids[0],
                "result": {
                    "sessionId": "sid-late-r",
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
                    "sessionId": "sid-late-r",
                    "update": {"sessionUpdate": "config_option_update", "configOptions": [stale_opt]},
                },
            }
        )
        + "\n"
    )
    reader2.feed_data(late_batch.encode("utf-8"))
    await reaper_task

    ag2._get_session("chat_sib").active = False
    _conn_retry, sid_retry = await ag2.connect("chat_late")
    assert sid_retry == "sid-late-r"
    assert ag2.tracker.get_session_config_options("chat_late") == []

    reader2.feed_eof()
    conn2._reader.cancel()
    await asyncio.gather(conn2._reader, return_exceptions=True)
    ag2.connection = None
    await ag2.close()


@pytest.mark.asyncio
async def test_stderr_redaction_and_oversized_line_discard() -> None:
    """stderr 脱敏覆盖常规凭据格式与超 16 MiB 单行安全丢弃，且后台读取异常不阻断 close()。"""
    redacted_apikey = sanitize_acp_stderr("HTTP 401 Authorization: ApiKey my_secret_key_999 status=401")
    assert "my_secret_key_999" not in redacted_apikey
    assert "Authorization: [redacted]" in redacted_apikey
    assert "status=401" in redacted_apikey

    redacted_basic = sanitize_acp_stderr("Authorization: Basic dXNlcjpwYXNz, status=401")
    assert "dXNlcjpwYXNz" not in redacted_basic
    assert "Authorization: [redacted], status=401" in redacted_basic

    redacted_quoted = sanitize_acp_stderr('Authorization: "ApiKey secret with spaces" ok=1')
    assert "secret" not in redacted_quoted
    assert "spaces" not in redacted_quoted
    assert "ok=1" in redacted_quoted

    r_digit_kv = sanitize_acp_stderr('INFO "token": 123abcsecret-tail-8 ok=1')
    assert "123abcsecret-tail-8" not in r_digit_kv
    assert "ok=1" in r_digit_kv

    r_digit_obj = sanitize_acp_stderr('INFO {"token": 123abcsecret-tail-9, "ok": 1}')
    assert "abcsecret-tail-9" not in r_digit_obj
    assert '"ok": 1' in r_digit_obj

    async def _noop_upd(_p: Dict[str, Any]) -> None:
        return None

    # 超过 16 MiB 单行（含尾部凭据）必须被安全丢弃并继续读取下一行
    oversized_stream = asyncio.StreamReader(limit=16 * 1024 * 1024)
    oversized_stream.feed_data(b'{"token": "' + (b"a" * (16 * 1024 * 1024 + 64)) + b'secret_tail_over_16m"}\n')
    oversized_stream.feed_data(b"next-line-after-oversized\n")
    oversized_stream.feed_eof()

    class _DummyProc:
        def __init__(self, stream: asyncio.StreamReader) -> None:
            self.stderr = stream
            self.returncode = 0

        async def wait(self) -> int:
            return 0

    over_conn = ACPConnection(_noop_upd)
    over_conn.process = cast(Any, _DummyProc(oversized_stream))
    over_conn._stderr = asyncio.create_task(over_conn._read_errors())
    await asyncio.wait_for(over_conn._stderr, timeout=5.0)
    over_errors = list(over_conn._errors)
    assert any("oversized line discarded" in item for item in over_errors)
    assert all("secret_tail_over_16m" not in item for item in over_errors)
    assert "next-line-after-oversized" in over_errors
    await over_conn.close(0.2)

    # 无尾随换行即 EOF 的超限单行也以固定提示收尾
    eof_stream = asyncio.StreamReader(limit=16 * 1024 * 1024)
    eof_stream.feed_data(b"x" * (300 * 1024) + b"secret_eof_tail")
    eof_stream.feed_eof()
    eof_conn = ACPConnection(_noop_upd)
    eof_conn.process = cast(Any, _DummyProc(eof_stream))
    eof_conn._stderr = asyncio.create_task(eof_conn._read_errors())
    await asyncio.wait_for(eof_conn._stderr, timeout=2.0)
    assert list(eof_conn._errors) == ["[redacted stderr line: oversized line discarded]"]
    await eof_conn.close(0.2)

    # 后台 stderr 任务意外抛错时 close() 不能重抛阻断重载
    failed_conn = ACPConnection(_noop_upd)

    async def _fail_stderr() -> None:
        raise ValueError("simulated reader failure")

    failed_conn._stderr = asyncio.create_task(_fail_stderr())
    await asyncio.sleep(0)
    await failed_conn.close(0.2)


@pytest.mark.asyncio
async def test_desktop_v1_strict_bool_auth_handshake(tmp_path: Path) -> None:
    """Desktop v1 {"authenticated": true} 与 {"ok": true} 通过，非布尔真值与非对象拒绝。"""

    async def _serve_once(reply_payload: Any) -> Tuple[asyncio.AbstractServer, int]:
        async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readline()
                writer.write((json.dumps(reply_payload) + "\n").encode("utf-8"))
                await writer.drain()
            finally:
                writer.close()

        srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
        return srv, int(srv.sockets[0].getsockname()[1])

    async def _noop_update(_params: Dict[str, Any]) -> None:
        return None

    for good_reply in ({"authenticated": True}, {"ok": True}):
        srv, port = await _serve_once(good_reply)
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
        srv, port = await _serve_once(bad_reply)
        try:
            manifest = tmp_path / f"desktop-bad-{port}.json"
            manifest.write_text(json.dumps({"version": 1, "host": "127.0.0.1", "port": port, "token": "tok"}))
            conn = ACPConnection(_noop_update)
            with pytest.raises(PermissionError):
                await conn.connect_desktop(manifest, 2.0)
        finally:
            srv.close()
            await srv.wait_closed()


@pytest.mark.asyncio
async def test_write_lock_timeout_isolates_transport_and_permission_delivery_timeout() -> None:
    """写锁排队超时隔离健康传输，写后 drain 超时触发断连；审批发送超时触发回调而不杀传输。"""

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

    async def _noop_update(_params: Dict[str, Any]) -> None:
        return None

    async def _allow_perm(_params: Dict[str, Any]) -> Dict[str, Any]:
        return {"outcome": {"outcome": "selected", "optionId": "allow-1"}}

    conn_lock = ACPConnection(_noop_update)
    writer = _ControlledWriter()
    conn_lock.stdin = cast(Any, writer)
    holder = asyncio.create_task(conn_lock.send({"jsonrpc": "2.0", "method": "big"}, timeout=2.0))
    await asyncio.wait_for(writer.drain_entered.wait(), timeout=1.0)
    with pytest.raises(ACPWriteTimeoutError):
        await conn_lock.send({"jsonrpc": "2.0", "id": 99, "result": {}}, timeout=0.05)
    assert conn_lock.failure is None
    assert writer.closed is False
    writer.block_drain.set()
    await holder

    writer.block_drain.clear()
    writer.drain_entered.clear()
    with pytest.raises(ACPWriteTimeoutError):
        await conn_lock.send({"jsonrpc": "2.0", "method": "stuck"}, timeout=0.05)
    assert isinstance(conn_lock.failure, ACPWriteTimeoutError)
    assert writer.closed is True

    # 审批回执在写锁短暂占用后成功送达
    retry_writer = _ControlledWriter()
    conn_perm = ACPConnection(_noop_update)
    conn_perm.stdin = cast(Any, retry_writer)
    conn_perm._permission_send_timeout = 0.25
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

    # 审批回执等待写锁超时：触发失败回调且不杀健康传输
    retry_writer.block_drain.clear()
    retry_writer.drain_entered.clear()
    conn_perm._permission_send_timeout = 0.06
    failed_deliveries: List[Tuple[str, str]] = []
    conn_perm.permission_delivery_failure_factory = lambda params: (
        lambda reason: _append_async(failed_deliveries, str(params.get("sessionId") or ""), reason)
    )
    holder3 = asyncio.create_task(conn_perm.send({"jsonrpc": "2.0", "method": "stuck_big"}, timeout=2.0))
    await asyncio.wait_for(retry_writer.drain_entered.wait(), timeout=1.0)
    await conn_perm._server_request(
        {"id": 56, "method": "session/request_permission", "params": {"sessionId": "sid-stuck"}}
    )
    assert len(failed_deliveries) == 1 and failed_deliveries[0][0] == "sid-stuck"
    assert conn_perm.failure is None
    retry_writer.block_drain.set()
    await holder3

    # 写后 drain 超时：仅写入一次绝不重发，并标记传输失败
    class _SlowDrainWriter:
        def __init__(self) -> None:
            self.written: List[bytes] = []
            self.closed = False

        def write(self, data: bytes) -> None:
            self.written.append(data)

        async def drain(self) -> None:
            await asyncio.sleep(0.20)

        def close(self) -> None:
            self.closed = True

    slow_writer = _SlowDrainWriter()
    conn_bp = ACPConnection(_noop_update)
    conn_bp.stdin = cast(Any, slow_writer)
    conn_bp._permission_send_timeout = 0.04
    conn_bp.permission_handler = _allow_perm
    await conn_bp._server_request({"id": 59, "method": "session/request_permission", "params": {"sessionId": "sid-bp"}})
    assert isinstance(conn_bp.failure, ACPWriteTimeoutError)
    assert len(slow_writer.written) == 1


async def _append_async(bucket: List[Tuple[str, str]], sid: str, reason: str) -> None:
    bucket.append((sid, reason))


@pytest.mark.asyncio
async def test_permission_delivery_failure_handler_staleness_unwind_and_post_prompt_detach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审批投递失败回调严格按回合令牌/序号防误杀、不二次取消收尾中回合，并在 prompt 后摘除会话保留容量计数。"""
    cfg = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        max_chat_sessions=2,
        acp_permission_policy="approval_required",
    )
    svc = _make_service(tmp_path, monkeypatch, cfg)
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    async def _noop_u(_p: Dict[str, Any]) -> None:
        return None

    conn = ACPConnection(_noop_u)
    ag.connection = conn
    ag._bind_open_session("chat_a", "sid-a")
    ag._bind_open_session("chat_b", "sid-b")
    ag.backend_state["sessions"] = {
        "chat_a": {"session_id": "sid-a", "policy": "ask"},
        "chat_b": {"session_id": "sid-b", "policy": "ask"},
    }

    # 1. 空闲期捕获 (seq=0)，之后新回合跑完 (seq=1)，旧空闲回调不得摘除 sid-a
    idle_handler = ag._make_permission_delivery_failure_handler(conn, {"sessionId": "sid-a"})
    ag.register_scope_turn("chat_a", "tok-a1")
    fail_handler_a1 = ag._make_permission_delivery_failure_handler(conn, {"sessionId": "sid-a"})
    ag.clear_scope_turn("chat_a", "tok-a1")
    await idle_handler("stale-idle-timeout")
    assert ag._open_session_id("chat_a") == "sid-a"

    # 2. A1 结束且同 SID 启动 A2，A1 失败回调不得取消 A2 或摘除 sid-a
    ag.register_scope_turn("chat_a", "tok-a2")
    turn_a2_cancelled = False

    async def _run_a2() -> None:
        nonlocal turn_a2_cancelled
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            turn_a2_cancelled = True
            raise

    task_a2 = asyncio.create_task(_run_a2())
    svc._active_turns["chat_a"] = _ActiveTurn(task=task_a2, token="tok-a2", batch_ids=[], chats=set())
    await fail_handler_a1("stale-timeout")
    await asyncio.sleep(0)
    assert not task_a2.cancelled() and not turn_a2_cancelled
    assert ag._open_session_id("chat_a") == "sid-a"

    # 3. 回合 A2 已进入取消收尾时，失败回调不得触发第二次 cancel()
    fail_handler_a2 = ag._make_permission_delivery_failure_handler(conn, {"sessionId": "sid-a"})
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
    svc._active_turns["chat_a"] = _ActiveTurn(task=task_unwinding, token="tok-a2", batch_ids=[], chats=set())
    await asyncio.sleep(0)
    ag.mark_scope_cancelling("chat_a")
    svc._active_turns["chat_a"].cancelled = True
    task_unwinding.cancel()
    await asyncio.sleep(0)
    assert cancel_count == 1
    await fail_handler_a2("timeout-during-unwind")
    await asyncio.sleep(0)
    assert cancel_count == 1 and not task_unwinding.done()
    cleanup_gate.set()
    await asyncio.gather(task_unwinding, return_exceptions=True)
    svc._active_turns.pop("chat_a", None)
    ag.clear_scope_turn("chat_a", "tok-a2")

    # 4. 更早回合 A1 的回调在 A2 完成后仍不得摘除 sid-a
    await fail_handler_a1("ancient-timeout")
    assert ag._open_session_id("chat_a") == "sid-a"

    # 5. prompt 已结束处于落盘阶段时，不 cancel turn_task，但摘除 SID 并重试落盘
    ag.register_scope_turn("chat_a", "tok-finishing")
    post_handler = ag._make_permission_delivery_failure_handler(conn, {"sessionId": "sid-a"})
    finishing_cancelled = False

    async def _finishing_turn() -> None:
        nonlocal finishing_cancelled
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            finishing_cancelled = True
            raise

    fin_task = asyncio.create_task(_finishing_turn())
    svc._active_turns["chat_a"] = _ActiveTurn(task=fin_task, token="tok-finishing", batch_ids=[], chats=set())
    save_calls = {"n": 0}
    orig_save = ag.save

    async def _flaky_save() -> None:
        save_calls["n"] += 1
        if save_calls["n"] == 1:
            raise OSError("transient disk error")
        await orig_save()

    monkeypatch.setattr(ag, "save", _flaky_save)
    await post_handler("post-prompt-timeout")
    await asyncio.sleep(0)
    assert not fin_task.cancelled() and not finishing_cancelled
    assert ag._open_session_id("chat_a") is None
    assert "sid-a" in ag._abandoned_sessions
    assert "sid-a" in ag._unclosed_remote_sessions
    assert "session_id" not in ag._session_record("chat_a")
    assert save_calls["n"] == 2
    assert not ag._can_schedule_scope("chat_c", {"chat_b"})

    fin_task.cancel()
    await asyncio.gather(fin_task, return_exceptions=True)
    svc._active_turns.pop("chat_a", None)
    ag.clear_scope_turn("chat_a", "tok-finishing")
    ag.connection = None
    await ag.close()


@pytest.mark.asyncio
async def test_stubborn_process_recycle_and_stop_blocks_reload_until_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧 ACP 进程退出未确认时保留连接所有权与 _pending_close_agent，阻止提前新建替代连接，待退出后释放。"""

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

    # 1. _recycle_transport_locked
    service = _make_service(tmp_path / "rec", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    stubborn = _StubbornConn()
    agent.connection = cast(Any, stubborn)
    agent._abandoned_sessions.add("sid-old")
    with pytest.raises(RuntimeError, match="退出未确认"):
        async with agent._connect_lock:
            await agent._recycle_transport_locked()
    assert agent.connection is stubborn
    assert agent._recycle_pending is True
    assert "sid-old" in agent._abandoned_sessions

    stubborn.process.returncode = 0
    async with agent._connect_lock:
        await agent._recycle_transport_locked()
    assert agent.connection is None
    assert agent._recycle_pending is False
    assert not agent._abandoned_sessions

    # 2. service._reload() 阻断直到旧进程确认退出
    svc_stop = _make_service(tmp_path / "stop", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag_stub = AcpAgent(svc_stop)
    await ag_stub.load()
    stub2 = _StubbornConn()
    stub2.failure = None
    ag_stub.connection = cast(Any, stub2)
    svc_stop.agent = ag_stub
    svc_stop._settings = svc_stop.config.model_dump()

    monkeypatch.setattr(svc_stop.config, "acp_timeout", 99.0)
    with pytest.raises(RuntimeError, match="退出未确认"):
        await svc_stop._reload()
    assert svc_stop.agent is None
    assert svc_stop._pending_close_agent is ag_stub
    assert stub2.close_calls == 1

    with pytest.raises(RuntimeError, match="退出未确认"):
        await svc_stop._reload()
    assert svc_stop.agent is None
    assert svc_stop._pending_close_agent is ag_stub
    assert stub2.close_calls == 2

    stub2.process.returncode = 0
    await svc_stop._reload()
    assert svc_stop._pending_close_agent is None
    assert svc_stop.agent is not None and svc_stop.agent is not ag_stub
    await svc_stop.stop()


@pytest.mark.asyncio
async def test_threaded_permission_eval_cancels_when_turn_aborts_mid_eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """权限策略在线程中执行期间回合被取消，返回后必须 fail-closed 返回 cancelled 且不入队。"""
    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    agent._bind_open_session("chat_p4", "sid-p4")
    agent.register_scope_turn("chat_p4", "tok-p4")
    in_thread = asyncio.Event()
    release_thread = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _slow_eval(*_args: Any, **_kwargs: Any) -> Tuple[str, bool]:
        loop.call_soon_threadsafe(in_thread.set)
        fut = asyncio.run_coroutine_threadsafe(release_thread.wait(), loop)
        fut.result(timeout=2.0)
        return ("ask", True)

    monkeypatch.setattr("src.agent.policy.evaluate_permission_policy", _slow_eval)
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
    agent.mark_scope_cancelling("chat_p4")
    release_thread.set()
    outcome = await asyncio.wait_for(perm_task, timeout=2.0)
    assert outcome == {"outcome": {"outcome": "cancelled"}}
    assert not agent._permission_waiters
    assert not agent.tracker.has_pending_permissions("chat_p4")


@pytest.mark.asyncio
async def test_config_upgrade_malformed_json_bridge_timeout_and_tracker_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """覆盖配置升级 inf 迁移、异常 JSON 类型防护、bridge nan 超时、tracker 思考截断与模式切回 shared。"""
    for legacy_val in (float("inf"), "inf", " +Infinity "):
        upgraded = apply_config_upgrade_hooks(
            {"agent": {"acp_timeout": legacy_val}}, "bot_config.toml", "8.16.45", "8.16.46"
        )
        assert upgraded.migrated is True
        assert upgraded.data["agent"]["acp_timeout"] == 60.0
    assert apply_config_upgrade_hooks({"agent": {"acp_timeout": "-inf"}}, "bot_config.toml", "8.16.45", "8.16.46").migrated is False
    not_upgraded = apply_config_upgrade_hooks(
        {"agent": {"acp_timeout": float("inf")}}, "bot_config.toml", "8.16.46", "8.16.46"
    )
    assert not_upgraded.migrated is False
    assert math.isinf(not_upgraded.data["agent"]["acp_timeout"])

    bad_tool = {
        "kind": "edit",
        "content": [
            {"type": ["bad"]},
            {"type": "diff", "changes": [{"operation": {"nested": 1}, "path": "a.py"}]},
        ],
    }
    assert extract_changed_paths(bad_tool) == "unknown"
    assert has_exec_evidence(bad_tool, None) is True
    assert normalize_plan_entries(
        [{"content": "Step A", "status": {"bad": 1}}, {"content": "Step B", "status": "completed"}]
    ) == [{"content": "Step A", "status": "pending"}, {"content": "Step B", "status": "completed"}]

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
    tracker.note_thought("s1", "old line" + (" " * 2500) + "\n")
    tracker.note_thought("s1", "fresh line")
    assert tracker._scopes["s1"].last_thought == "fresh line"
    tracker.note_thought("s1", "x" + (" " * 256) + ("\t" * 256))
    tracker.note_thought("s1", "y")
    assert tracker._scopes["s1"].last_thought.endswith("\ty")

    tracker.note_tool_update("s1", title="Tool A", status="in_progress", call_id="a")
    tracker.note_tool_update("s1", title="Tool B", status="in_progress", call_id="b")
    tracker.note_tool_update("s1", title="Tool A", status="completed", call_id="a")
    assert tracker._scopes["s1"].state == "tool" and tracker._scopes["s1"].active_tool == "Tool B"
    tracker.note_tool_update("s1", title="Tool B", status="completed", call_id="b")
    assert tracker._scopes["s1"].state == "thinking" and tracker._scopes["s1"].active_tool is None

    modes_kept = deduplicate_modes_with_config_options(
        {"current_mode_id": "code", "available_modes": [{"id": "code", "name": "Code"}, {"id": "plan", "name": "Plan"}]},
        [{"id": "auto_toggle", "name": "Auto", "category": "mode", "type": "boolean", "current_value": False}],
    )
    assert modes_kept is not None and len(modes_kept["available_modes"]) == 2
    modes_not_hidden = deduplicate_modes_with_config_options(
        {"current_mode_id": "low", "available_modes": [{"id": "low", "name": "Low"}, {"id": "high", "name": "High"}]},
        [
            {
                "id": "thought_level",
                "name": "Thought",
                "type": "select",
                "current_value": "low",
                "options": [{"value": "", "name": "Default"}, {"value": "low", "name": "Low"}, {"value": "high", "name": "High"}],
            }
        ],
    )
    assert modes_not_hidden is not None and len(modes_not_hidden["available_modes"]) == 2

    # per_chat 切回 shared：restore_state 与 snapshot 均归入 __shared__
    svc_sh = _make_service(
        tmp_path / "shared_switch",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="shared", acp_permission_policy="full_access"),
    )
    ag_sh = AcpAgent(svc_sh)
    ag_sh.inbox = [
        {
            "id": "legacy-queued-1",
            "time": "2026-12-11T10:00:00+08:00",
            "kind": "user",
            "scope_key": "chat_old",
            "reply_to": "chat_old",
            "items": [{"item_type": "UserMessageItem", "parts": [{"type": "text", "text": "旧模式残留任务"}]}],
        }
    ]
    ag_sh.backend_state = {
        "session_id": "shared-sid-1",
        "sessions": {"chat_old": {"session_id": "per-chat-sid-old", "updated_at": 100.0}},
    }
    ag_sh.tracker.restore_state(
        ag_sh.inbox, ag_sh.backend_state, ag_sh.scope_key_for, uses_per_chat=ag_sh.uses_per_chat_sessions
    )
    snap_sh = ag_sh.tracker.snapshot(
        inbox=ag_sh.inbox,
        scope_resolver=ag_sh.scope_key_for,
        chat_name_resolver=lambda cid: cid,
        uses_per_chat=ag_sh.uses_per_chat_sessions,
    )
    assert [t["scope_key"] for t in snap_sh["queued_tasks"]] == [SHARED_SCOPE_KEY]
    assert [s["scope_key"] for s in snap_sh["sessions"]] == [SHARED_SCOPE_KEY]
    assert snap_sh["sessions"][0]["external_session_id"] == "shared-sid-1"
    assert snap_sh["sessions"][0]["queued_count"] == 1
    await ag_sh.close()


@pytest.mark.asyncio
async def test_webui_reply_to_chat_decoupling_and_private_approval_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WebUI 默认私下指令与 IM 隔离（不混批、不向群聊泄露审批卡），显式 reply_to_chat=True 附带回传提示。"""
    svc = _make_service(
        tmp_path,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    fake_chat_a = SimpleNamespace(
        session_id="chat_a",
        is_group_session=True,
        group_name="测试群 Alpha",
        user_nickname="",
        user_id="",
        group_id="10001",
    )
    monkeypatch.setattr(agent_router, "agent_service", svc)
    monkeypatch.setattr(agent_router.chat_manager, "sessions", {"chat_a": fake_chat_a})
    monkeypatch.setattr(svc, "resolve_chat_name", lambda cid: "测试群 Alpha" if cid == "chat_a" else "")

    async def _run_local(coro: Awaitable[Any]) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)

    res_priv = await agent_router.message(agent_router.AgentMessage(text="私下巡检日志", scope_key="chat_a"))
    assert res_priv["scope_key"] == "chat_a"
    assert res_priv["chat_id"] == ""
    assert res_priv["chat_name"] == "测试群 Alpha"
    assert res_priv["reply_to_chat"] is False
    rec_priv = next(r for r in ag.inbox if r["id"] == res_priv["id"])
    assert rec_priv["items"][0]["parts"][0]["text"] == "私下巡检日志"
    assert "reply_to" not in rec_priv

    # 不与同 scope 的真实 IM 消息混批
    await ag.enqueue("群里提问", reply_to="chat_a")
    selected = select_next_runnable_batch(
        ag.inbox, busy_scopes=set(), scope_resolver=ag.scope_key_for, uses_per_chat=True
    )
    assert selected is not None and selected[0] == "chat_a" and [r["id"] for r in selected[1]] == [res_priv["id"]]

    # 群聊侧无权取消 WebUI-only 任务
    with pytest.raises(PermissionError):
        ag.pop_queued_task(res_priv["id"], chat_id="chat_a")
    cancelled_q = ag.pop_queued_task(res_priv["id"])
    assert cancelled_q is not None and cancelled_q["scope_key"] == "chat_a" and cancelled_q["chat_id"] == ""

    # reply_to_chat=True 附带 agent_talk 回传说明
    res_relay = await agent_router.message(
        agent_router.AgentMessage(text="把结果发回群里", scope_key="chat_a", reply_to_chat=True)
    )
    rec_relay = next(r for r in ag.inbox if r["id"] == res_relay["id"])
    relay_text = rec_relay["items"][0]["parts"][0]["text"]
    assert "把结果发回群里" in relay_text and svc.relay_tool in relay_text and "chat_a" in relay_text
    assert rec_relay.get("reply_to") == "chat_a"

    # reply_to_chat=False 触发审批时，群聊 agent_status() 看不到审批卡，全局 WebUI 可见
    ag._bind_open_session("chat_a", "sid-priv")
    ag.register_scope_turn("chat_a", "tok-priv")
    ag.pending_turns["chat_a"] = {"chat_id": "", "input_ids": [res_priv["id"]]}
    svc._active_turns["chat_a"] = _ActiveTurn(
        task=asyncio.create_task(asyncio.sleep(0)), token="tok-priv", batch_ids=[], chats=set()
    )
    opts = [{"optionId": "o-once", "kind": "allow_once"}, {"optionId": "o-reject", "kind": "reject_once"}]
    priv_perm_task = asyncio.create_task(
        ag._handle_permission_request(
            {
                "sessionId": "sid-priv",
                "toolCall": {"toolCallId": "tc-priv", "kind": "execute", "title": "secret shell cmd"},
                "options": opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert svc.status(chat_id="chat_a")["pending_permissions"] == []
    webui_perms = svc.status()["pending_permissions"]
    assert len(webui_perms) == 1
    assert webui_perms[0]["scope_key"] == "chat_a" and webui_perms[0]["chat_id"] == ""
    assert webui_perms[0]["chat_name"] == "测试群 Alpha"
    await svc.respond_permission(webui_perms[0]["request_id"], "reject_once")
    assert await priv_perm_task == {"outcome": {"outcome": "selected", "optionId": "o-reject"}}
    await ag.close()


@pytest.mark.asyncio
async def test_full_access_never_escalates_and_watchdog_approval_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """full_access 始终发 allow_once 不静默提权；审批看门狗暂停主超时、校验审批上限且准确扣减执行耗时。"""
    svc = _make_service(
        tmp_path,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access"),
    )
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag
    ag._bind_open_session("chat_p2", "sid-p2")
    ag.register_scope_turn("chat_p2", "tok-p2")

    both_opts = [
        {"optionId": "o-once", "kind": "allow_once", "name": "Allow once"},
        {"optionId": "o-always", "kind": "allow_always", "name": "Allow always"},
    ]
    assert await ag._handle_permission_request(
        {"sessionId": "sid-p2", "toolCall": {"kind": "execute", "title": "bash"}, "options": both_opts}
    ) == {"outcome": {"outcome": "selected", "optionId": "o-once"}}
    assert await ag._handle_permission_request(
        {
            "sessionId": "sid-p2",
            "toolCall": {"kind": "execute", "title": "bash"},
            "options": [{"optionId": "o-always", "kind": "allow_always", "name": "Allow always"}],
        }
    ) == {"outcome": {"outcome": "cancelled"}}
    await ag.close()

    ws = tmp_path / "ws_edits"
    ws.mkdir()
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "notes.md", "edits": [{"old_str": "a", "new_str": "b"}]}},
        cwd=str(ws),
    ) == ("allow", True)

    # 等待审批期间同时暂停 turn_timeout 与 idle_timeout
    paused_flag = True
    evt = asyncio.Event()

    async def _work() -> Dict[str, str]:
        await asyncio.sleep(0.14)
        return {"stopReason": "end_turn"}

    async def _unpause_later() -> None:
        nonlocal paused_flag
        await asyncio.sleep(0.12)
        paused_flag = False
        evt.set()

    work_task = asyncio.create_task(_work())
    unpauser = asyncio.create_task(_unpause_later())
    res_wd, reason_wd = await AcpAgent._await_prompt_with_watchdogs(
        work_task, activity_event=evt, turn_timeout=0.06, idle_timeout=0.04, idle_paused=lambda: paused_flag
    )
    await unpauser
    assert reason_wd is None and res_wd == {"stopReason": "end_turn"}

    # 未暂停时 turn_timeout 正常触发
    never_done = asyncio.create_task(asyncio.sleep(5.0))
    _r, reason_to = await AcpAgent._await_prompt_with_watchdogs(
        never_done, activity_event=asyncio.Event(), turn_timeout=0.04, idle_timeout=0.20, idle_paused=lambda: False
    )
    never_done.cancel()
    await asyncio.gather(never_done, return_exceptions=True)
    assert reason_to == "turn"

    # 独立审批等待上限 acp_approval_timeout
    never_ap = asyncio.create_task(asyncio.sleep(5.0))
    _r2, reason_ap = await AcpAgent._await_prompt_with_watchdogs(
        never_ap,
        activity_event=asyncio.Event(),
        turn_timeout=10.0,
        idle_timeout=10.0,
        idle_paused=lambda: True,
        approval_timeout=0.06,
    )
    never_ap.cancel()
    await asyncio.gather(never_ap, return_exceptions=True)
    assert reason_ap == "approval"

    # 反复切入审批不漏扣执行耗时
    paused_state = {"value": False}
    evt2 = asyncio.Event()

    async def _driver() -> None:
        for _ in range(6):
            await asyncio.sleep(0.035)
            paused_state["value"] = True
            evt2.set()
            await asyncio.sleep(0.015)
            paused_state["value"] = False
            evt2.set()

    long_prompt = asyncio.create_task(asyncio.sleep(5.0))
    driver = asyncio.create_task(_driver())
    _r3, reason_leak = await AcpAgent._await_prompt_with_watchdogs(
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


@pytest.mark.asyncio
async def test_im_approval_notice_throttling_renotify_and_race_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """IM 审批提醒在同波节流、下一波重新提醒，且等待 runtime 期间同步校验 future/剩余审批/回合令牌。"""
    svc = _make_service(
        tmp_path / "notice",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag
    ag._bind_open_session("chat_im", "sid-im")
    ag.register_scope_turn("chat_im", "tok-im")
    svc._active_turns["chat_im"] = _ActiveTurn(
        task=asyncio.create_task(asyncio.sleep(0)), token="tok-im", batch_ids=[], chats={"chat_im"}
    )

    notices: List[Tuple[str, str]] = []

    async def _fake_report(_svc: Any, target: str, tool_title: str, **_kwargs: Any) -> None:
        notices.append((target, tool_title))

    monkeypatch.setattr(agent_messaging, "report_approval_pending", _fake_report)
    both_opts = [
        {"optionId": "o-once", "kind": "allow_once", "name": "Allow once"},
        {"optionId": "o-always", "kind": "allow_always", "name": "Allow always"},
    ]

    p1 = asyncio.create_task(
        ag._handle_permission_request(
            {
                "sessionId": "sid-im",
                "toolCall": {"toolCallId": "tc-1", "kind": "execute", "title": "run deploy"},
                "options": both_opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert notices == [("chat_im", "run deploy")]
    p2 = asyncio.create_task(
        ag._handle_permission_request(
            {
                "sessionId": "sid-im",
                "toolCall": {"toolCallId": "tc-2", "kind": "execute", "title": "run test"},
                "options": both_opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert len(notices) == 1
    ids = list(ag._permission_waiters.keys())
    await svc.respond_permission(ids[0], "allow_always")
    await svc.respond_permission(ids[1], "allow_once")
    assert await p1 == {"outcome": {"outcome": "selected", "optionId": "o-always"}}
    assert await p2 == {"outcome": {"outcome": "selected", "optionId": "o-once"}}

    # 同轮第二波审批重新提醒
    p3 = asyncio.create_task(
        ag._handle_permission_request(
            {
                "sessionId": "sid-im",
                "toolCall": {"toolCallId": "tc-3", "kind": "execute", "title": "run shell"},
                "options": both_opts,
            }
        )
    )
    await asyncio.sleep(0.03)
    assert notices == [("chat_im", "run deploy"), ("chat_im", "run shell")]
    await svc.respond_permission(next(iter(ag._permission_waiters.keys())), "allow_once")
    assert await p3 == {"outcome": {"outcome": "selected", "optionId": "o-once"}}
    await ag.close()


@pytest.mark.asyncio
async def test_report_approval_pending_race_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """report_approval_pending 等待 runtime 期间同步校验移除、future.done()、同作用域回退与回合切换。"""
    svc_r = _make_service(tmp_path / "race", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag_r = AcpAgent(svc_r)
    await ag_r.load()
    svc_r.agent = ag_r
    enqueued: List[str] = []
    hook_action: Optional[Callable[[], Any]] = None

    class _FakeRuntime:
        def enqueue_internal_task(self, *, source_kind: str, text: str, reason: str) -> None:
            _ = (source_kind, reason)
            enqueued.append(text)

    async def _get_runtime(_target: str) -> _FakeRuntime:
        if hook_action is not None:
            hook_action()
        return _FakeRuntime()

    monkeypatch.setattr(agent_messaging, "resolve_chat", lambda t: t)
    monkeypatch.setattr(hf_mod.heartflow_manager, "get_or_create_heartflow_chat", _get_runtime)
    loop = asyncio.get_running_loop()
    ag_r.register_scope_turn("chat_m", "turn-1")

    # (a) 等待期间从 waiters 移除 -> 跳过
    ag_r._permission_waiters["req-pop"] = ("chat_m", loop.create_future(), [])
    hook_action = lambda: ag_r._permission_waiters.pop("req-pop", None)  # noqa: E731
    await agent_messaging.report_approval_pending(svc_r, "chat_m", "cmd", request_id="req-pop")
    assert enqueued == []

    # (b) 等待期间 future.done() 且无剩余待审批 -> 跳过
    fut_done: asyncio.Future[Tuple[Any, str]] = loop.create_future()
    ag_r._permission_waiters["req-done"] = ("chat_m", fut_done, [])
    hook_action = lambda: fut_done.set_result(("allow_once", ""))  # noqa: E731
    await agent_messaging.report_approval_pending(
        svc_r, "chat_m", "命令A", request_id="req-done", scope_key="chat_m", turn_token="turn-1"
    )
    assert enqueued == []
    ag_r._permission_waiters.clear()

    # (c) 并发 A/B 中 A 完成但 B 仍等待 -> 回退展示 B 标题
    fut_a: asyncio.Future[Tuple[Any, str]] = loop.create_future()
    fut_b: asyncio.Future[Tuple[Any, str]] = loop.create_future()
    ag_r._permission_waiters["req-a"] = ("chat_m", fut_a, [])
    ag_r._permission_waiters["req-b"] = ("chat_m", fut_b, [])
    for rid, title in (("req-a", "命令A"), ("req-b", "编辑B")):
        ag_r.tracker.add_pending_permission(
            request_id=rid,
            scope_key="chat_m",
            chat_id="chat_m",
            session_id="sid-m",
            tool_call_id=rid,
            tool_kind="edit",
            title=title,
            detail="",
            changed_paths=[],
            paths_unknown=False,
            within_workspace=True,
            options=[],
        )

    def _finish_a() -> None:
        fut_a.set_result(("allow_once", ""))
        ag_r.tracker.remove_pending_permission("req-a")

    hook_action = _finish_a
    await agent_messaging.report_approval_pending(
        svc_r, "chat_m", "命令A", request_id="req-a", scope_key="chat_m", turn_token="turn-1"
    )
    assert len(enqueued) == 1 and "编辑B" in enqueued[0]

    # (d) 等待期间回合切换为 turn-2 -> 旧 turn-1 跳过
    hook_action = lambda: ag_r.register_scope_turn("chat_m", "turn-2")  # noqa: E731
    await agent_messaging.report_approval_pending(
        svc_r, "chat_m", "编辑B", request_id="req-b", scope_key="chat_m", turn_token="turn-1"
    )
    assert len(enqueued) == 1
    ag_r._permission_waiters.clear()
    await ag_r.close()


@pytest.mark.asyncio
async def test_deprecated_auto_policy_legacy_shared_warning_and_reset_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """废弃 auto 映射不暗中协商模式；旧共享会话打 WARNING 并暴露标记；agent_reset_session 严禁群聊与非白名单私聊。"""
    sent_methods: List[str] = []

    class _NoAutoConn:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.failure: Optional[Exception] = None
            self.process: Any = None
            self.capabilities: Dict[str, Any] = {
                "mcpCapabilities": {"http": True},
                "sessionCapabilities": {"resume": {}, "close": {}},
            }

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
        tmp_path / "no_auto",
        monkeypatch,
        AgentConfig.model_validate({"enabled": True, "session_scope": "per_chat", "acp_permission_policy": "auto"}),
    )
    assert svc4.config.acp_permission_policy == "auto_accept_edits"
    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _NoAutoConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    ag4 = AcpAgent(svc4)
    await ag4.load()
    svc4.agent = ag4
    assert (await ag4.connect("chat_p4"))[1] == "sid-no-auto"
    assert "session/set_mode" not in sent_methods
    assert "session/set_config_option" not in sent_methods
    assert "auto_mode_negotiated" not in ag4._session_record("chat_p4")
    modes4 = ag4.tracker.get_session_modes("chat_p4")
    assert modes4 is not None and modes4["current_mode_id"] == "ask"
    await ag4.close()

    # 旧顶层共享 session_id 升级警告
    svc5 = _make_service(tmp_path / "legacy", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag5 = AcpAgent(svc5)
    ag5.history.root.mkdir(parents=True, exist_ok=True)
    (ag5.history.root / "state.json").write_text(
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
    monkeypatch.setattr(agent_router, "agent_service", svc5)

    async def _run_local(coro: Awaitable[Any]) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
    assert (await agent_router.events(after=0, generation=""))["legacy_shared_session_present"] is True
    await ag5.close()

    # agent_reset_session 权限边界
    assert "agent_cancel" in CHAT_TOOLS and "agent_reset_session" not in CHAT_TOOLS
    svc6 = _make_service(
        tmp_path / "reset_guard",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", allow_groups=["qq:g-100"], allow_users=["qq:u-owner"]),
    )
    ag6 = AcpAgent(svc6)
    await ag6.load()
    svc6.agent = ag6
    ag6._session_record("priv_owner")["session_id"] = "sid-owner"
    provider = AgentToolProvider(svc6)

    group_ctx = ToolAvailabilityContext(
        session_id="grp_100", platform="qq", group_id="g-100", user_id="u-random", is_group_chat=True
    )
    group_tools = {t.name for t in await provider.list_tools(group_ctx)}
    assert "agent_cancel" in group_tools and "agent_reset_session" not in group_tools
    grp_invoke = await provider.invoke(
        ToolInvocation(tool_name="agent_reset_session", arguments={}),
        ToolExecutionContext(
            session_id="grp_100", platform="qq", group_id="g-100", user_id="u-random", is_group_chat=True
        ),
    )
    assert grp_invoke.success is False and "群聊" in grp_invoke.error_message

    priv_owner_ctx = ToolAvailabilityContext(
        session_id="priv_owner", platform="qq", user_id="u-owner", is_group_chat=False
    )
    assert "agent_reset_session" in {t.name for t in await provider.list_tools(priv_owner_ctx)}
    priv_res = await provider.invoke(
        ToolInvocation(tool_name="agent_reset_session", arguments={}),
        ToolExecutionContext(session_id="priv_owner", platform="qq", user_id="u-owner", is_group_chat=False),
    )
    assert priv_res.success is True and "session_id" not in ag6._session_record("priv_owner")
    assert "agent_reset_session" in {
        t.name for t in await provider.list_tools(ToolAvailabilityContext(session_id=svc6.agent_id))
    }
    await ag6.close()

    svc_open = _make_service(tmp_path / "reset_open", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag_open = AcpAgent(svc_open)
    await ag_open.load()
    svc_open.agent = ag_open
    provider_open = AgentToolProvider(svc_open)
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
    await ag_open.close()


@pytest.mark.asyncio
async def test_connect_save_failure_rollback_and_cancel_task_wakes_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """connect() 保存失败回滚恢复 tracker 原绑定与控件；cancel_task() 取消队首任务唤醒调度器。"""
    svc = _make_service(tmp_path / "rb", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    class _OneShotConn:
        failure: Optional[Exception] = None
        process: Any = None

        async def open_session(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return {
                "sessionId": "sid-will-fail-save",
                "modes": {"currentModeId": "plan", "availableModes": [{"id": "plan"}]},
            }

        async def request(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return {}

        async def close(self, *_a: Any, **_kw: Any) -> None:
            return None

    ag.connection = cast(Any, _OneShotConn())
    ag._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag._remote_cwd = str(svc.workspace)
    ag.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    ag.tracker.bind_session("chat_rb", "sid-prev-bound")
    ag.tracker.set_session_modes("chat_rb", {"currentModeId": "code", "availableModes": [{"id": "code"}]})

    orig_save = ag.save

    async def _boom_save() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ag, "save", _boom_save)
    with pytest.raises(OSError, match="disk full"):
        await ag.connect("chat_rb")
    assert ag.tracker.bound_session_id("chat_rb") == "sid-prev-bound"
    restored_modes = ag.tracker.get_session_modes("chat_rb")
    assert restored_modes is not None and restored_modes["current_mode_id"] == "code"
    monkeypatch.setattr(ag, "save", orig_save)
    ag.connection = None
    await ag.close()

    svc_wake = _make_service(tmp_path / "wake", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag_wake = AcpAgent(svc_wake)
    await ag_wake.load()
    svc_wake.agent = ag_wake
    tid = await ag_wake.enqueue("队首阻塞任务", reply_to="chat_w")
    svc_wake._wake.clear()
    c_res = await svc_wake.cancel_task(task_id=tid)
    assert c_res["cancelled"] is True
    assert svc_wake._wake.is_set() is True
    await ag_wake.close()


@pytest.mark.asyncio
async def test_run_batch_stale_connection_rolls_back_and_skips_cancel_on_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P1-01: connect() 返回 (connection, session_id)；旧连接 prompt 异常时若连接已替换，回滚但不取消新连接。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    svc = _make_service(tmp_path / "p101", monkeypatch, cfg)
    created: List[_GovernanceFakeACPConnection] = []
    prompt_entered = asyncio.Event()
    release_prompt = asyncio.Event()

    class _ReplacingPromptConn(_GovernanceFakeACPConnection):
        def __init__(self, update: Callable[[Dict[str, Any]], Awaitable[None]], idx: int) -> None:
            super().__init__(update)
            self.idx = idx
            self.recorded_calls: List[str] = []

        async def notify(self, method: str, params: Dict[str, Any]) -> None:
            self.recorded_calls.append(method)
            await super().notify(method, params)

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            self.recorded_calls.append(method)
            if method == "session/prompt" and self.idx == 0:
                prompt_entered.set()
                await asyncio.wait_for(release_prompt.wait(), timeout=2.0)
                raise RuntimeError("old conn died")
            return await super().request(method, params, timeout)

    def factory(update: Callable[[Dict[str, Any]], Awaitable[None]]) -> _ReplacingPromptConn:
        conn = _ReplacingPromptConn(update, len(created))
        created.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag
    conn1, sid1 = await ag.connect("chat_s1")
    assert conn1 is created[0]

    await ag.enqueue("do work", reply_to="chat_s1")
    picked = ag.select_next_runnable_batch(busy_scopes=set())
    assert picked is not None
    run_task = asyncio.create_task(ag.run_batch(picked[0], picked[1]))
    await asyncio.wait_for(prompt_entered.wait(), timeout=2.0)

    conn2 = _ReplacingPromptConn(ag._update, 1)
    conn2.alive = True
    ag.connection = cast(Any, conn2)
    conn1.failure = RuntimeError("replaced")
    release_prompt.set()

    with pytest.raises(RuntimeError, match="old conn died"):
        await run_task

    snap = ag.tracker.snapshot(
        inbox=ag.inbox, scope_resolver=ag.scope_key_for, chat_name_resolver=svc.resolve_chat_name
    )
    assert ag.pending_turns == {}
    assert snap["active_tasks"] == []
    assert snap["total_queued_count"] == 0
    assert "session/cancel" not in conn2.recorded_calls
    assert sid1 not in ag._unclosed_remote_sessions
    ag.connection = None
    await ag.close()


@pytest.mark.asyncio
async def test_modes_and_config_versions_are_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P2-02: config_option_update 不得阻止同会话在途 set_session_mode 写入，且 clear_open_binding 清零双版本。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat")
    svc = _make_service(tmp_path / "p202", monkeypatch, cfg)
    mode_entered = asyncio.Event()
    release_mode = asyncio.Event()

    class _CrossChannelConn(_GovernanceFakeACPConnection):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_mode":
                mode_entered.set()
                await asyncio.wait_for(release_mode.wait(), timeout=2.0)
                return {
                    "modes": {
                        "currentModeId": str(params["modeId"]),
                        "availableModes": [{"id": "code", "name": "Code"}, {"id": "plan", "name": "Plan"}],
                    }
                }
            return await super().request(method, params, timeout)

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", lambda update: _CrossChannelConn(update))
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag
    _conn, sid = await ag.connect("chat_ind")

    switch_task = asyncio.create_task(ag.set_session_mode("chat_ind", "plan"))
    await asyncio.wait_for(mode_entered.wait(), timeout=2.0)
    await ag._update(
        {
            "sessionId": sid,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "thought_level",
                        "name": "思考",
                        "type": "select",
                        "currentValue": "high",
                        "options": [{"value": "low", "name": "低"}, {"value": "high", "name": "高"}],
                    }
                ],
            },
        }
    )
    release_mode.set()
    result = await switch_task
    assert result["mode_id"] == "plan"
    modes = ag.tracker.get_session_modes("chat_ind")
    assert modes is not None and modes["current_mode_id"] == "plan"
    assert ag.tracker.get_session_config_options("chat_ind")[0]["current_value"] == "high"

    session = ag._get_session("chat_ind")
    session.clear_open_binding()
    assert session.modes_version == 0
    assert session.config_version == 0
    assert session.modes_rpc_seq == 0
    assert session.config_rpc_seq == 0
    await ag.close()


@pytest.mark.asyncio
async def test_agent_service_stop_waits_for_lifecycle_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P2-06: AgentService.stop() 通过 _lifecycle_lock 与 reload() 串行化并清空 _task。"""
    svc = _make_service(tmp_path / "p206", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    svc._task = asyncio.create_task(asyncio.sleep(10))

    async with svc._lifecycle_lock:
        stop_task = asyncio.create_task(svc.stop())
        await asyncio.sleep(0.02)
        assert stop_task.done() is False

    await asyncio.wait_for(stop_task, timeout=2.0)
    assert svc._task is None


def test_agent_messaging_chats_sorts_with_multiple_none_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    """AGENT-P3-02: chats() 在多个会话 last_active_timestamp=None 时可稳定排序而不报 TypeError。"""
    sessions = {
        "s_none_1": SimpleNamespace(
            session_id="s_none_1",
            platform="qq",
            last_active_timestamp=None,
            is_group_session=False,
            group_id=None,
            user_id="u1",
        ),
        "s_active": SimpleNamespace(
            session_id="s_active",
            platform="qq",
            last_active_timestamp=123.0,
            is_group_session=False,
            group_id=None,
            user_id="u2",
        ),
        "s_none_2": SimpleNamespace(
            session_id="s_none_2",
            platform="qq",
            last_active_timestamp=None,
            is_group_session=False,
            group_id=None,
            user_id="u3",
        ),
    }
    monkeypatch.setattr(agent_messaging.chat_manager, "sessions", sessions)
    monkeypatch.setattr(agent_messaging.chat_manager, "get_session_name", lambda sid: f"chat:{sid}")

    result = agent_messaging.chats()
    assert result[0]["session_id"] == "s_active"
    assert {item["session_id"] for item in result[1:]} == {"s_none_1", "s_none_2"}


@pytest.mark.asyncio
async def test_agent_tool_provider_status_does_not_leak_payload_error_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P3-03: AgentToolProvider.invoke 成功执行 agent_status 时不得把 payload.error 当作工具调用失败。"""
    svc = _make_service(tmp_path / "p303", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag
    monkeypatch.setattr(svc, "status", lambda **_kw: {"running": False, "error": "previous crash"})
    provider = AgentToolProvider(svc)
    ctx = ToolExecutionContext(session_id="chat_ok", stream_id="chat_ok", is_group_chat=False)

    result = await provider.invoke(ToolInvocation(tool_name="agent_status", arguments={}), context=ctx)
    assert result.success is True
    assert result.error_message == ""
    assert "previous crash" in result.content


@pytest.mark.asyncio
async def test_acp_record_skips_to_thread_pack_without_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P2-03: record() 在无图片条目时直接同步构建历史记录，不再额外调度 asyncio.to_thread(history.pack)。"""
    from src.llm_models.payload_content.context_item import ContextItemBuilder

    svc = _make_service(tmp_path / "p203", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag

    to_thread_targets: List[Any] = []
    orig_to_thread = asyncio.to_thread

    async def _spy_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        to_thread_targets.append(func)
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("src.agent.acp_agent.asyncio.to_thread", _spy_to_thread)
    item = ContextItemBuilder().set_role("user").add_text_content("plain text").build()
    record = await ag.record("chat_turn", [item], scope_key="chat_p203", chat_id="chat_p203")
    assert record["kind"] == "chat_turn"
    assert ag.history.pack not in to_thread_targets
    await ag.close()
