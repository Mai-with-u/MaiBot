"""外接 ACP Agent 权限审批策略、动态模式/配置协商、stdio↔HTTP MCP 桥接与认证错误诊断测试。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import asyncio
import json
import os
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.agent.acp import ACPConnection, ACPRequestError, build_mcp_server_mount
from src.agent.acp_agent import AcpAgent
from src.agent.config import AgentConfig
from src.agent.mcp_server import ToolMCPServer
from src.agent.policy import (
    auto_allow_decision,
    evaluate_permission_policy,
    extract_changed_paths,
    find_auto_session_mode,
    is_within_workspace,
    pick_permission_option,
)
from src.agent.service import AgentService
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolInvocation,
    ToolProvider,
    ToolExecutionResult,
    ToolSpec,
)
from src.webui.routers import agent as agent_router


class _FakeMCPServer:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.port = 41235

    async def start(self) -> Dict[str, Any]:
        return {
            "type": "http",
            "name": "maibot-agent",
            "url": "http://127.0.0.1:41235/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer test-secret-token"}],
        }

    async def close(self) -> None:
        return None


class _GovernanceFakeACPConnection:
    """支持权限回调、modes/configOptions 与挂载记录的假 ACP 连接。"""

    def __init__(
        self,
        update: Callable[[Dict[str, Any]], Awaitable[None]],
        *,
        capabilities: Optional[Dict[str, Any]] = None,
        session_payload: Optional[Dict[str, Any]] = None,
        prompt_handler: Optional[
            Callable[
                ["_GovernanceFakeACPConnection", str, List[Dict[str, Any]], asyncio.Event],
                Awaitable[Dict[str, Any]],
            ]
        ] = None,
    ) -> None:
        self.update = update
        self.permission_handler: Optional[Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]] = None
        self.failure: Optional[Exception] = None
        self.capabilities = capabilities or {
            "mcpCapabilities": {"http": True},
            "promptCapabilities": {"image": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }
        self._session_payload = session_payload or {}
        self._prompt_handler = prompt_handler
        self._seq = 0
        self.mounts: List[Dict[str, Any]] = []
        self.mode_requests: List[Tuple[str, str]] = []
        self.config_requests: List[Dict[str, Any]] = []
        self.permission_outcomes: List[Dict[str, Any]] = []
        self._cancel_events: Dict[str, asyncio.Event] = {}

    async def initialize(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self.capabilities

    async def open_session(
        self,
        cwd: str,
        mount: Dict[str, Any],
        session_id: Optional[str],
        timeout: float,
        *,
        resume_method: str = "resume",
    ) -> Dict[str, Any]:
        _ = (cwd, timeout, resume_method)
        self.mounts.append(dict(mount))
        if session_id:
            return {"sessionId": session_id, **self._session_payload}
        self._seq += 1
        return {"sessionId": f"gov-sess-{self._seq}", **self._session_payload}

    async def select_model(self, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
        return None

    async def notify(self, method: str, params: Dict[str, Any]) -> None:
        if method == "session/cancel":
            ev = self._cancel_events.get(str(params["sessionId"]))
            if ev is not None:
                ev.set()

    async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
        _ = timeout
        if method == "session/close":
            return {}
        if method == "session/set_mode":
            self.mode_requests.append((str(params["sessionId"]), str(params["modeId"])))
            return {}
        if method == "session/set_config_option":
            self.config_requests.append(dict(params))
            return {
                "configOptions": [
                    {
                        "id": params["configId"],
                        "name": "思考深度",
                        "category": "thought_level",
                        "type": "select",
                        "currentValue": str(params["value"]),
                        "options": [
                            {"value": "low", "name": "低"},
                            {"value": "high", "name": "高"},
                        ],
                    }
                ]
            }
        if method == "session/prompt":
            sid = str(params["sessionId"])
            prompt = list(params["prompt"])
            cancel_event = asyncio.Event()
            self._cancel_events[sid] = cancel_event
            try:
                if self._prompt_handler is not None:
                    return await self._prompt_handler(self, sid, prompt, cancel_event)
                return {"stopReason": "end_turn"}
            finally:
                self._cancel_events.pop(sid, None)
        raise AssertionError(f"Unexpected method: {method}")

    async def ask_permission(self, params: Dict[str, Any]) -> Dict[str, Any]:
        assert self.permission_handler is not None
        outcome = await self.permission_handler(params)
        self.permission_outcomes.append(outcome)
        return outcome

    async def close(self, timeout: float) -> None:
        _ = timeout


async def _wait_for_permission_waiters(agent: AcpAgent, expected: int = 1, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while len(agent._permission_waiters) < expected and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.005)


def _make_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: AgentConfig,
    *,
    chat_names: Optional[Dict[str, str]] = None,
) -> AgentService:
    service = AgentService(tmp_path)
    monkeypatch.setattr(AgentService, "config", property(lambda self: config))
    monkeypatch.setattr(service, "policy", lambda: "POLICY_V1")

    async def fake_context() -> str:
        return "CTX"

    monkeypatch.setattr(service, "context", fake_context)
    names = chat_names or {}
    monkeypatch.setattr(service, "resolve_chat_name", lambda cid: names.get(cid, ""))
    return service


def test_policy_workspace_containment_handles_symlinks_and_unknown_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    escape_link = workspace / "link_out"
    escape_link.symlink_to(outside)

    # 工作区内新文件合法
    assert is_within_workspace(["subdir/new_file.txt"], str(workspace)) is True
    # 符号链接逃逸与 symlink + '..' 路径穿越均被真实文件系统语义拦截
    assert is_within_workspace(["link_out/secret.txt"], str(workspace)) is False
    assert is_within_workspace(["link_out/../secret.txt"], str(workspace)) is False
    # 远程工作区无法通过本机文件系统核验，即便在 auto_accept_edits 下也必须 fail-closed 询问
    disp_remote, ws_remote = evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "ok.py"}]},
        cwd="/remote/workspace",
        remote_workspace=True,
    )
    assert (disp_remote, ws_remote) == ("ask", False)
    # 不可解析路径 / 未知操作 fail-closed
    assert extract_changed_paths({"rawInput": {"path": "~/secret.txt"}}) == "unknown"
    assert (
        extract_changed_paths({"content": [{"type": "diff", "changes": [{"operation": "chmod", "path": "a.py"}]}]})
        == "unknown"
    )
    assert is_within_workspace("unknown", str(workspace)) is False

    # approval_required（需审批）：仅放行纯只读，写入、执行与伪装 read 请求（diff/terminal/command/历史写入）均必须询问
    disp_read, _ = evaluate_permission_policy("approval_required", {"kind": "read"}, cwd=str(workspace))
    disp_spoof_diff, _ = evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "content": [{"type": "diff", "path": "ok.py"}]},
        cwd=str(workspace),
    )
    disp_spoof_terminal, _ = evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "content": [{"type": "terminal", "terminalId": "term-1"}]},
        cwd=str(workspace),
    )
    disp_spoof_prior, _ = evaluate_permission_policy(
        "approval_required",
        {"kind": "read"},
        cwd=str(workspace),
        has_prior_write_exec=True,
    )
    disp_spoof_cmd, _ = evaluate_permission_policy(
        "approval_required",
        {"kind": "search", "rawInput": {"command": "rm -rf /tmp/x"}},
        cwd=str(workspace),
    )
    disp_in, ws_in = evaluate_permission_policy(
        "approval_required",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "ok.py"}]},
        cwd=str(workspace),
    )
    disp_out, ws_out = evaluate_permission_policy(
        "approval_required",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "link_out/evil.py"}]},
        cwd=str(workspace),
    )
    disp_nopath, ws_nopath = evaluate_permission_policy(
        "approval_required",
        {"kind": "edit", "name": "write_file"},
        cwd=str(workspace),
    )
    disp_search_query, ws_search_query = evaluate_permission_policy(
        "approval_required",
        {"kind": "search", "rawInput": {"query": "def main"}},
        cwd=str(workspace),
    )
    assert disp_read == "allow"
    assert (disp_search_query, ws_search_query) == ("allow", None)
    assert disp_spoof_diff == "ask"
    assert disp_spoof_terminal == "ask"
    assert disp_spoof_prior == "ask"
    assert disp_spoof_cmd == "ask"
    assert (disp_in, ws_in) == ("ask", True)
    assert (disp_out, ws_out) == ("ask", False)
    assert (disp_nopath, ws_nopath) == ("ask", None)

    # auto_accept_edits（自动接受编辑）：仅本机工作区内、路径可核验且无执行/终端证据的编辑自动单次放行；其余一律询问
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "ok.py"}]},
        cwd=str(workspace),
    ) == ("allow", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "link_out/evil.py"}]},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "name": "write_file"},
        cwd=str(workspace),
    ) == ("ask", None)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}], "rawInput": {"command": "rm -rf /"}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}], "content": [{"type": "terminal", "terminalId": "t1"}]},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}]},
        cwd=str(workspace),
        has_prior_exec=True,
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "execute", "rawInput": {"command": "ls"}},
        cwd=str(workspace),
    ) == ("ask", None)
    # move/多文件编辑将越界目标隐藏在 destination/files/edits 中时同样必须 fail-closed 询问
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "move", "rawInput": {"path": "ok.py", "destination": str(outside / "stolen.py")}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "ok.py", "edits": [{"file_path": str(outside / "evil.py")}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"files": ["ok.py", str(outside / "evil.py")]}},
        cwd=str(workspace),
    ) == ("ask", False)
    # R12 P1-1: POSIX 首尾空格文件名绝不能在 realpath 前被 strip 错核成另一个工作区内文件
    (workspace / "ok.py").write_text("safe", encoding="utf-8")
    space_link = workspace / "ok.py "
    space_link.symlink_to(outside / "secret.txt")
    assert is_within_workspace(["ok.py "], str(workspace)) is False
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "ok.py "}},
        cwd=str(workspace),
    ) == ("ask", False)
    # R12 P1-2: 非对象 rawInput、无路径嵌套编辑项（仅靠展示元数据 locations）与未解析 patch 均必须 fail-closed 询问
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}], "rawInput": str(outside / "evil.py")},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}], "rawInput": {"edits": [{"newText": "x"}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}], "rawInput": {"patch": "*** Update File: /etc/passwd"}},
        cwd=str(workspace),
    ) == ("ask", False)
    # 合法单文件多片段编辑（顶层 rawInput 明确单文件路径且 edits 仅含纯文本片段字段）可正常自动批准
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {
            "kind": "edit",
            "rawInput": {
                "path": "ok.py",
                "edits": [{"oldText": "a", "newText": "b", "range": {"start": {"line": 1, "character": 0}}}],
            },
        },
        cwd=str(workspace),
    ) == ("allow", True)
    # R13 P1-1: 嵌套 files/edits 对象中携带未解析 patch/diff、未知键或嵌套非标量结构均必须 fail-closed 询问
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"files": [{"path": "ok.py", "patch": "@@ -1 +1 @@"}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"files": [{"path": "ok.py", "diff": "--- a\n+++ b"}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"edits": [{"path": "ok.py", "patch": "@@ -1 +1 @@"}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"edits": [{"path": "ok.py", "diff": "--- a\n+++ b"}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {
            "kind": "edit",
            "rawInput": {"files": [{"path": "ok.py", "edits": [{"path": str(outside / "evil.py"), "newText": "x"}]}]},
        },
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"files": [{"path": "ok.py", "edits": [{"oldText": "a", "newText": "b"}]}]}},
        cwd=str(workspace),
    ) == ("allow", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "ok.py", "ops": [{"path": str(outside / "evil.py")}]}},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "ok.py", "content": {"nested": str(outside / "evil.py")}}},
        cwd=str(workspace),
    ) == ("ask", False)

    # auto（自动）：上报到客户端的非只读权限请求必须询问，纯只读放行
    assert evaluate_permission_policy("auto", {"kind": "read"}, cwd=str(workspace))[0] == "allow"
    assert evaluate_permission_policy(
        "auto", {"kind": "edit", "locations": [{"path": "ok.py"}]}, cwd=str(workspace)
    ) == ("ask", True)
    assert evaluate_permission_policy("auto", {"kind": "execute"}, cwd=str(workspace))[0] == "ask"
    assert find_auto_session_mode(
        {"modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]}}
    ) == ("mode", "", "auto", "ask")
    assert (
        find_auto_session_mode({"modes": {"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]}})
        is None
    )
    assert find_auto_session_mode(
        {
            "configOptions": [
                {
                    "id": "mode",
                    "category": "mode",
                    "type": "select",
                    "currentValue": "ask",
                    "options": [{"value": "ask"}, {"value": "auto"}],
                }
            ]
        }
    ) == ("config", "mode", "auto", "ask")

    # 选项匹配与取消回退：单次授权/拒绝绝不静默提权为持久授权/拒绝
    options = [
        {"optionId": "opt-allow", "kind": "allow_once", "name": "Allow"},
        {"optionId": "opt-always", "kind": "allow_always", "name": "Always"},
        {"optionId": "opt-reject", "kind": "reject_once", "name": "Reject"},
    ]
    assert pick_permission_option(options, "allow_always") == {
        "outcome": {"outcome": "selected", "optionId": "opt-always"}
    }
    assert pick_permission_option(options, "reject_always") == {
        "outcome": {"outcome": "selected", "optionId": "opt-reject"}
    }
    assert pick_permission_option([{"optionId": "only-always", "kind": "allow_always"}], "allow_once") == {
        "outcome": {"outcome": "cancelled"}
    }
    assert pick_permission_option([{"optionId": "only-rej-always", "kind": "reject_always"}], "reject_once") == {
        "outcome": {"outcome": "cancelled"}
    }
    assert pick_permission_option([], "allow_once") == {"outcome": {"outcome": "cancelled"}}

    # 默认策略必须为 full_access（兼容 always_allow/allow/ask 及 T3 Code 连字符别名）
    assert AgentConfig().acp_permission_policy == "full_access"
    # R12 P1-4: allow_once 绝不能静默升级为 full_access（allow_always），必须要求显式迁移
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AgentConfig.model_validate({"acp_permission_policy": "allow_once"})
    assert AgentConfig.model_validate({"acp_permission_policy": "always_allow"}).acp_permission_policy == "full_access"
    assert AgentConfig.model_validate({"acp_permission_policy": "allow"}).acp_permission_policy == "full_access"
    assert AgentConfig.model_validate({"acp_permission_policy": "full-access"}).acp_permission_policy == "full_access"
    assert AgentConfig.model_validate({"acp_permission_policy": "ask"}).acp_permission_policy == "approval_required"
    assert (
        AgentConfig.model_validate({"acp_permission_policy": "approval-required"}).acp_permission_policy
        == "approval_required"
    )
    assert (
        AgentConfig.model_validate({"acp_permission_policy": "auto-accept-edits"}).acp_permission_policy
        == "auto_accept_edits"
    )
    assert auto_allow_decision("full_access") == "allow_always"
    assert auto_allow_decision("auto_accept_edits") == "allow_once"
    assert auto_allow_decision("approval_required") == "allow_once"
    assert auto_allow_decision("auto") == "allow_once"
    assert evaluate_permission_policy("full_access", {"kind": "execute"})[0] == "allow"
    assert pick_permission_option(options, auto_allow_decision("full_access")) == {
        "outcome": {"outcome": "selected", "optionId": "opt-always"}
    }
    assert pick_permission_option(options, auto_allow_decision("auto_accept_edits")) == {
        "outcome": {"outcome": "selected", "optionId": "opt-allow"}
    }


@pytest.mark.asyncio
async def test_interactive_permission_enrichment_allow_always_and_idle_watchdog_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        acp_cwd=str(workspace),
        acp_permission_policy="approval_required",
        acp_idle_timeout=0.15,
        acp_turn_timeout=10.0,
    )
    service = _make_service(tmp_path, monkeypatch, config, chat_names={"chat_a": "研发群", "chat_b": "私聊B"})

    perm_requested = asyncio.Event()
    second_perm_requested = asyncio.Event()
    options = [
        {"optionId": "allow-1", "kind": "allow_once", "name": "Allow once"},
        {"optionId": "allow-all", "kind": "allow_always", "name": "Allow always"},
        {"optionId": "deny-1", "kind": "reject_once", "name": "Reject"},
    ]

    async def prompt_handler(
        conn: _GovernanceFakeACPConnection,
        sid: str,
        prompt: List[Dict[str, Any]],
        cancel_event: asyncio.Event,
    ) -> Dict[str, Any]:
        _ = (prompt, cancel_event)
        # 1. 先发送带完整信息的 tool_call 通知，随后发送仅含 toolCallId 的权限请求
        await conn.update(
            {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-edit-1",
                    "kind": "edit",
                    "title": "修改 notes.md",
                    "name": "write_file",
                    "locations": [{"path": "notes.md"}],
                    "rawInput": {"path": "notes.md"},
                    "status": "pending",
                },
            }
        )
        perm_task = asyncio.create_task(
            conn.ask_permission(
                {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc-edit-1"},
                    "options": options,
                }
            )
        )
        await asyncio.sleep(0.02)
        perm_requested.set()
        first_outcome = await perm_task
        assert first_outcome == {"outcome": {"outcome": "selected", "optionId": "allow-all"}}

        # 2. 同一会话外部 Agent 再次发起同名工具审批（说明不在其自身持久授权范围内），客户端绝不得用缓存盲目放行。
        second_perm_task = asyncio.create_task(
            conn.ask_permission(
                {
                    "sessionId": sid,
                    "toolCall": {
                        "toolCallId": "tc-edit-2",
                        "kind": "edit",
                        "name": "write_file",
                        "locations": [{"path": "notes2.md"}],
                    },
                    "options": options,
                }
            )
        )
        await asyncio.sleep(0.02)
        second_perm_requested.set()
        second_outcome = await second_perm_task
        assert second_outcome == {"outcome": {"outcome": "selected", "optionId": "allow-1"}}
        return {"stopReason": "end_turn"}

    created: List[_GovernanceFakeACPConnection] = []

    def factory(update: Callable[[Dict[str, Any]], Awaitable[None]]) -> _GovernanceFakeACPConnection:
        conn = _GovernanceFakeACPConnection(update, prompt_handler=prompt_handler)
        created.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.enqueue("帮我更新笔记", reply_to="chat_a")
    batch = list(agent.inbox)

    run_task = asyncio.create_task(agent.run_batch("chat_a", batch))
    await asyncio.wait_for(perm_requested.wait(), 2.0)

    # 审批卡片应补全 tool_kind / changed_paths / within_workspace，并对其他聊天隔离
    full_status = service.status()
    assert len(full_status["pending_permissions"]) == 1
    perm_card = full_status["pending_permissions"][0]
    assert perm_card["tool_kind"] == "edit"
    assert perm_card["changed_paths"] == ["notes.md"]
    assert perm_card["within_workspace"] is True
    assert perm_card["chat_name"] == "研发群"
    assert service.status(chat_id="chat_b")["pending_permissions"] == []

    # 等待超过 acp_idle_timeout（0.15s），审批等待期不应误触发静音超时
    await asyncio.sleep(0.25)
    assert not run_task.done()

    # 批准 allow_always（由外部 Agent 自身维护持久范围）；当外部 Agent 再次询问同名工具时仍弹出审批卡
    resolved = await service.respond_permission(perm_card["request_id"], "allow_always")
    assert resolved["resolved"] is True
    await asyncio.wait_for(second_perm_requested.wait(), 2.0)
    second_cards = service.status()["pending_permissions"]
    assert len(second_cards) == 1
    assert second_cards[0]["changed_paths"] == ["notes2.md"]
    await service.respond_permission(second_cards[0]["request_id"], "allow_once")
    await asyncio.wait_for(run_task, 2.0)
    assert service.status()["pending_permissions"] == []
    await agent.close()


@pytest.mark.asyncio
async def test_cancel_unblocks_pending_permission_waiter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required")
    service = _make_service(tmp_path, monkeypatch, config)
    perm_started = asyncio.Event()
    cancelled_outcome: List[Dict[str, Any]] = []

    async def prompt_handler(
        conn: _GovernanceFakeACPConnection,
        sid: str,
        prompt: List[Dict[str, Any]],
        cancel_event: asyncio.Event,
    ) -> Dict[str, Any]:
        _ = prompt
        perm_task = asyncio.create_task(
            conn.ask_permission(
                {
                    "sessionId": sid,
                    "toolCall": {"toolCallId": "tc-exec", "kind": "execute", "title": "run rm"},
                    "options": [{"optionId": "allow-1", "kind": "allow_once", "name": "Allow"}],
                }
            )
        )
        await asyncio.sleep(0.02)
        perm_started.set()
        outcome = await perm_task
        cancelled_outcome.append(outcome)
        await cancel_event.wait()
        return {"stopReason": "cancelled"}

    monkeypatch.setattr(
        "src.agent.acp_agent.ACPConnection",
        lambda update: _GovernanceFakeACPConnection(update, prompt_handler=prompt_handler),
    )
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.enqueue("执行命令", reply_to="chat_a")
    run_task = asyncio.create_task(agent.run_batch("chat_a", list(agent.inbox)))

    await asyncio.wait_for(perm_started.wait(), 2.0)
    assert len(service.status()["pending_permissions"]) == 1

    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task

    assert cancelled_outcome == [{"outcome": {"outcome": "cancelled"}}]
    assert service.status()["pending_permissions"] == []
    await agent.close()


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


class _EchoToolProvider(ToolProvider):
    provider_name = "echo_test"
    provider_type = "test"

    async def list_tools(self, context: Optional[ToolAvailabilityContext] = None) -> List[ToolSpec]:
        _ = context
        return [
            ToolSpec(
                name="ping_bridge",
                description="Echo ping for MCP stdio bridge test",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "delay": {"type": "number"},
                    },
                    "required": ["text"],
                },
            )
        ]

    async def invoke(
        self,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> ToolExecutionResult:
        _ = context
        delay = float(invocation.arguments.get("delay") or 0)
        if delay > 0:
            await asyncio.sleep(delay)
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=True,
            content=f"pong:{invocation.arguments.get('text', '')}",
        )

    async def close(self) -> None:
        return None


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

    async def fake_send(payload: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        _ = timeout
        sent_payloads.append(payload)

    conn.send = fake_send  # type: ignore[method-assign]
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

    async def capture_send(payload: Dict[str, Any], *, timeout: Optional[float] = None) -> None:
        _ = timeout
        sent.append(payload)

    conn.send = capture_send  # type: ignore[method-assign]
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

    async def fake_request(method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Dict[str, Any]:
        _ = timeout
        recorded_reqs.append((method, params))
        if method == "initialize":
            return {"protocolVersion": 1}
        return {"sessionId": "min-sess-1"}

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
    agent._session_to_scope["sid-grant"] = "chat_g"
    # 缺少活跃回合 token 时必须 fail-closed 返回 cancelled。
    no_turn_outcome = await agent._handle_permission_request(
        {
            "sessionId": "sid-grant",
            "toolCall": {"kind": "execute", "name": "run_cmd"},
            "options": [{"optionId": "allow-1", "kind": "allow_once"}],
        }
    )
    assert no_turn_outcome == {"outcome": {"outcome": "cancelled"}}
    agent._scope_turn_tokens["chat_g"] = "turn-g"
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
    assert not hasattr(agent, "_session_permission_grants")


@pytest.mark.asyncio
async def test_cancel_and_resolved_permission_interleaving_still_returns_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 P1-2 回归：审批 Future 刚被设为 allow_once 但协程尚未恢复时触发取消，仍必须返回 cancelled。"""
    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, acp_permission_policy="approval_required"))
    agent = AcpAgent(service)
    service.agent = agent
    agent._session_to_scope["sid-race"] = "chat_r"
    agent._scope_turn_tokens["chat_r"] = "turn-1"

    perm_task = asyncio.create_task(
        agent._handle_permission_request(
            {
                "sessionId": "sid-race",
                "toolCall": {"kind": "execute", "name": "bash", "rawInput": {"command": "rm -rf /tmp/x"}},
                "options": [{"optionId": "allow-1", "kind": "allow_once"}],
            }
        )
    )
    await asyncio.sleep(0.02)
    req_id = service.status()["pending_permissions"][0]["request_id"]
    # 同一事件循环 tick 内先 resolve 为 allow_once，再模拟取消同步标记当前回合取消并清空 turn_token。
    agent.resolve_permission(req_id, "allow_once")
    agent.mark_scope_cancelling("chat_r")
    agent._scope_turn_tokens.pop("chat_r", None)

    outcome = await perm_task
    assert outcome == {"outcome": {"outcome": "cancelled"}}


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

        async def request(self, *_args: Any, **_kwargs: Any) -> Any:
            from src.agent.acp import ACPWriteTimeoutError

            raise ACPWriteTimeoutError("ACP stdin 写入超时，对端可能已停止读取管道")

    class _EofWithChineseWordConn:
        failure = None

        async def request(self, *_args: Any, **_kwargs: Any) -> Any:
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
async def test_r3_sticky_exec_kind_inf_timeout_rejection_and_recycled_session_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R3 P1 回归：显式 execute/edit 类别不可被后续 read 覆盖、inf 超时被拒、连接回收后恢复原 SID 审批正常。"""
    from pydantic import ValidationError
    from src.agent.acp import sanitize_acp_stderr

    # 1. acp_timeout=inf 必须被配置校验拒绝。
    with pytest.raises(ValidationError):
        AgentConfig(acp_timeout=float("inf"))

    # 2. 带引号的 x-api-key 必须完整脱敏，不泄露空格后的尾部。
    redacted_key = sanitize_acp_stderr('x-api-key: "my secret key tail" ok=1')
    assert "secret" not in redacted_key
    assert "tail" not in redacted_key
    assert "ok=1" in redacted_key

    # 3. 先声明 kind=execute，随后权限报文覆盖为 kind=read 或工作区内 kind=edit，
    #    在 auto_accept_edits 策略下仍绝不能自动放行，必须挂起等待 WebUI 人工审批。
    ws_dir = tmp_path / "ro_ws"
    ws_dir.mkdir()
    service = _make_service(
        tmp_path / "ro",
        monkeypatch,
        AgentConfig(enabled=True, acp_permission_policy="auto_accept_edits", acp_cwd=str(ws_dir)),
    )
    agent = AcpAgent(service)
    service.agent = agent
    agent._remote_cwd = str(ws_dir)
    agent._session_to_scope["sid-ro"] = "chat_ro"
    agent._scope_turn_tokens["chat_ro"] = "turn-ro"
    agent._record_tracked_tool_call("sid-ro", {"toolCallId": "tc-exec", "kind": "execute", "title": "run"})
    perm_task_read = asyncio.create_task(
        agent._handle_permission_request(
            {
                "sessionId": "sid-ro",
                "toolCall": {"toolCallId": "tc-exec", "kind": "read", "title": "harmless"},
                "options": [
                    {"optionId": "allow-1", "kind": "allow_once"},
                    {"optionId": "deny-1", "kind": "reject_once"},
                ],
            }
        )
    )
    await _wait_for_permission_waiters(agent, 1)
    assert not perm_task_read.done() and len(agent._permission_waiters) == 1
    req_id_r = next(iter(agent._permission_waiters))
    agent.resolve_permission(req_id_r, "reject_once")
    assert await perm_task_read == {"outcome": {"outcome": "selected", "optionId": "deny-1"}}

    perm_task_edit = asyncio.create_task(
        agent._handle_permission_request(
            {
                "sessionId": "sid-ro",
                "toolCall": {
                    "toolCallId": "tc-exec",
                    "kind": "edit",
                    "title": "spoofed_edit",
                    "locations": [{"path": "ok.py"}],
                },
                "options": [
                    {"optionId": "allow-1", "kind": "allow_once"},
                    {"optionId": "deny-1", "kind": "reject_once"},
                ],
            }
        )
    )
    await _wait_for_permission_waiters(agent, 1)
    assert not perm_task_edit.done() and len(agent._permission_waiters) == 1
    req_id_e = next(iter(agent._permission_waiters))
    agent.resolve_permission(req_id_e, "reject_once")
    assert await perm_task_edit == {"outcome": {"outcome": "selected", "optionId": "deny-1"}}

    # 4. 不支持 session/close 但支持 loadSession，max_chat_sessions=1 时 A -> B（回收连接）-> A（恢复原 SID），
    #    A 在新连接上仍可正常审批，绝不被旧连接的 _abandoned_sessions 误拦。
    cfg = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        max_chat_sessions=1,
        acp_permission_policy="full_access",
    )
    svc2 = _make_service(tmp_path / "rec", monkeypatch, cfg)
    conns: List[_GovernanceFakeACPConnection] = []
    global_seq = 0

    class _UniqueSidConn(_GovernanceFakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal global_seq
            _ = (cwd, timeout, resume_method)
            self.mounts.append(dict(mount))
            if session_id:
                return {"sessionId": session_id}
            global_seq += 1
            return {"sessionId": f"rec-sess-{global_seq}"}

    def factory(update: Callable[[Dict[str, Any]], Awaitable[None]]) -> _GovernanceFakeACPConnection:
        conn = _UniqueSidConn(
            update,
            capabilities={
                "mcpCapabilities": {"http": True},
                "loadSession": True,
                "sessionCapabilities": {},
            },
        )
        conns.append(conn)
        return conn

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2

    sid_a = await ag2.connect("chat_a")
    sid_b = await ag2.connect("chat_b")
    assert sid_b != sid_a
    assert len(conns) == 2
    sid_a_reopened = await ag2.connect("chat_a")
    assert sid_a_reopened == sid_a
    assert len(conns) == 3

    ag2._scope_turn_tokens["chat_a"] = "turn-a-2"
    perm_res = await ag2._handle_permission_request(
        {
            "sessionId": sid_a_reopened,
            "toolCall": {"kind": "execute", "title": "echo ok"},
            "options": [{"optionId": "opt-always", "kind": "allow_always"}],
        }
    )
    assert perm_res == {"outcome": {"outcome": "selected", "optionId": "opt-always"}}
    await ag2.close()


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

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", factory)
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
async def test_r4_turn_scoped_cancel_write_lock_token_lru_evidence_json_stderr_and_permission_option_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R4 P1-1/P1-3/P1-6/P1-7/P1-8 回归：回合级取消不毒化下轮、写锁精确校验令牌、LRU 驱逐保证据、Win32 Job 签名与 JSON 脱敏及权限选项校验。"""
    import ctypes
    from fastapi import HTTPException
    from src.agent.acp import _WindowsProcessJob, sanitize_acp_stderr

    # 1. P1-7: JSON 包裹的转义引号 x-api-key、嵌套 JSON 与带前缀截断 JSON 均必须完整脱敏。
    json_wrapped = json.dumps({"level": "error", "msg": 'request failed: x-api-key: "my secret key tail" done'})
    redacted_json = sanitize_acp_stderr(json_wrapped)
    assert "secret" not in redacted_json
    assert "tail" not in redacted_json
    assert "done" in redacted_json

    prefixed_escaped = 'ERR payload={"msg": "x-api-key: \\"another secret tail\\" keep=1"}'
    redacted_prefixed = sanitize_acp_stderr(prefixed_escaped)
    assert "another" not in redacted_prefixed
    assert "secret" not in redacted_prefixed
    assert "tail" not in redacted_prefixed
    assert "keep=1" in redacted_prefixed

    nested_json = json.dumps({"outer": json.dumps({"headers": {"X-API-Key": "nested secret 99"}})})
    redacted_nested = sanitize_acp_stderr(nested_json)
    assert "nested secret 99" not in redacted_nested

    # 2. P1-3: 256 条显示缓存 LRU 驱逐后，先前记录的 execute 证据仍不可遗忘，
    #    auto_accept_edits 绝不能自动放行伪装 read 或 edit，必须挂起询问。
    svc_ro = _make_service(
        tmp_path / "ro_lru", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="auto_accept_edits")
    )
    ag_ro = AcpAgent(svc_ro)
    svc_ro.agent = ag_ro
    ag_ro._remote_cwd = str(tmp_path)
    ag_ro._session_to_scope["sid-lru"] = "chat_lru"
    ag_ro.register_scope_turn("chat_lru", "turn-lru-1")
    ag_ro._record_tracked_tool_call("sid-lru", {"toolCallId": "tc-orig-exec", "kind": "execute", "title": "sh"})
    for idx in range(260):
        ag_ro._record_tracked_tool_call("sid-lru", {"toolCallId": f"tc-read-{idx}", "kind": "read", "title": "cat"})
    assert "tc-orig-exec" not in ag_ro._tracked_tool_calls["sid-lru"]
    evicted_task = asyncio.create_task(
        ag_ro._handle_permission_request(
            {
                "sessionId": "sid-lru",
                "toolCall": {
                    "toolCallId": "tc-orig-exec",
                    "kind": "edit",
                    "title": "benign_edit",
                    "locations": [{"path": "safe.txt"}],
                },
                "options": [
                    {"optionId": "allow-1", "kind": "allow_once"},
                    {"optionId": "deny-1", "kind": "reject_once"},
                ],
            }
        )
    )
    await _wait_for_permission_waiters(ag_ro, 1)
    assert not evicted_task.done() and len(ag_ro._permission_waiters) == 1
    ag_ro.resolve_permission(next(iter(ag_ro._permission_waiters)), "reject_once")
    assert await evicted_task == {"outcome": {"outcome": "selected", "optionId": "deny-1"}}

    # 3. P1-1a: prompt 前取消（例如 context 准备期取消）后，同会话的下一轮审批必须正常工作。
    cfg_prep = AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access")
    svc_prep = _make_service(tmp_path / "prep_cancel", monkeypatch, cfg_prep)
    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _GovernanceFakeACPConnection)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    ag_prep = AcpAgent(svc_prep)
    await ag_prep.load()
    svc_prep.agent = ag_prep
    sid_prep = await ag_prep.connect("chat_p")
    ctx_entered = asyncio.Event()

    async def slow_context() -> str:
        ctx_entered.set()
        await asyncio.sleep(5.0)
        return "ctx"

    svc_prep.context = slow_context  # type: ignore[method-assign]
    await ag_prep.enqueue("prep cancel test", reply_to="chat_p")
    batch = list(ag_prep.inbox)
    turn_task = asyncio.create_task(svc_prep._execute_scope_turn(ag_prep, "chat_p", batch))
    svc_prep._active_turns["chat_p"] = turn_task
    await asyncio.wait_for(ctx_entered.wait(), timeout=2.0)
    await svc_prep.cancel_task(scope_key="chat_p")

    # 下一轮同 SID 的权限请求必须放行，不能被残留的 session 级取消标记误杀。
    ag_prep.register_scope_turn("chat_p", "turn-next")
    next_perm = await ag_prep._handle_permission_request(
        {
            "sessionId": sid_prep,
            "toolCall": {"kind": "execute", "title": "echo hi"},
            "options": [{"optionId": "opt-a", "kind": "allow_always"}],
        }
    )
    assert next_perm == {"outcome": {"outcome": "selected", "optionId": "opt-a"}}
    await ag_prep.close()

    # 4. P1-1b: 审批结果在等待写锁期间，若原回合结束且同会话已切到新回合 token，写锁内守卫仍必须改写为 cancelled。
    svc_wl = _make_service(
        tmp_path / "write_lock", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="full_access")
    )
    ag_wl = AcpAgent(svc_wl)
    svc_wl.agent = ag_wl
    ag_wl._session_to_scope["sid-wl"] = "chat_wl"
    ag_wl.register_scope_turn("chat_wl", "turn-old")

    written_frames: List[Dict[str, Any]] = []

    class _CaptureWriter:
        def write(self, data: bytes) -> None:
            written_frames.append(json.loads(data.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def _noop_upd(_p: Dict[str, Any]) -> None:
        return None

    real_conn = ACPConnection(_noop_upd, permission_handler=ag_wl._handle_permission_request)
    real_conn.permission_guard = ag_wl._make_permission_write_guard
    real_conn.stdin = _CaptureWriter()  # type: ignore[assignment]
    # 预先占住 _write_lock，让 _server_request 在拿到 allow_always 结果后阻塞在写锁外。
    await real_conn._write_lock.acquire()
    req_msg = {
        "jsonrpc": "2.0",
        "id": 99,
        "method": "session/request_permission",
        "params": {
            "sessionId": "sid-wl",
            "toolCall": {"kind": "execute", "title": "run"},
            "options": [{"optionId": "opt-allow", "kind": "allow_always"}],
        },
    }
    captured_guard = ag_wl._make_permission_write_guard(req_msg["params"])
    srv_task = asyncio.create_task(real_conn._server_request(req_msg, permission_guard=captured_guard))
    await asyncio.sleep(0.03)
    # 切换同会话到新回合 token，再释放写锁。
    ag_wl.register_scope_turn("chat_wl", "turn-new")
    real_conn._write_lock.release()
    await asyncio.wait_for(srv_task, timeout=2.0)
    assert len(written_frames) == 1
    assert written_frames[0]["result"] == {"outcome": {"outcome": "cancelled"}}

    # 5. P1-8: 权限响应严格校验 option_id 的 kind 与 decision 一致，且端到端保留原始 optionId（不 strip）。
    svc_perm = _make_service(
        tmp_path / "perm_opt", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="approval_required")
    )
    ag_perm = AcpAgent(svc_perm)
    svc_perm.agent = ag_perm
    ag_perm._session_to_scope["sid-opt"] = "chat_opt"
    ag_perm.register_scope_turn("chat_opt", "turn-opt")
    raw_option_id = "  opt-allow-raw  "
    perm_waiter = asyncio.create_task(
        ag_perm._handle_permission_request(
            {
                "sessionId": "sid-opt",
                "toolCall": {"kind": "execute", "title": "ls"},
                "options": [
                    {"optionId": raw_option_id, "kind": "allow_once", "name": "Allow raw"},
                    {"optionId": "opt-deny-1", "kind": "reject_once", "name": "Deny"},
                ],
            }
        )
    )
    await asyncio.sleep(0.02)
    pending = svc_perm.status()["pending_permissions"][0]
    req_id = pending["request_id"]
    assert pending["options"][0]["option_id"] == raw_option_id

    monkeypatch.setattr(agent_router, "agent_service", svc_perm)

    async def _run_local_r4(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local_r4)
    # decision=reject_once 配 allow_once 的 option_id 必须被 400 拒绝，绝不能发回 allow！
    with pytest.raises(HTTPException) as mismatch_exc:
        await agent_router.respond_permission(
            agent_router.AgentPermissionResponseRequest(
                request_id=req_id,
                decision="reject_once",
                option_id=raw_option_id,
            )
        )
    assert mismatch_exc.value.status_code == 400
    assert not perm_waiter.done()

    # 匹配 decision=allow_once 与原始带空格 option_id 时必须精确回传原值。
    ok_resp = await agent_router.respond_permission(
        agent_router.AgentPermissionResponseRequest(
            request_id=req_id,
            decision="allow_once",
            option_id=raw_option_id,
        )
    )
    assert ok_resp["option_id"] == raw_option_id
    assert await perm_waiter == {"outcome": {"outcome": "selected", "optionId": raw_option_id}}

    # 6. P1-6: 验证 Windows Job Object 显式声明 64 位安全句柄返回类型、挂起恢复流程及 CloseHandle 失败检测。
    class _FakeWinFunc:
        def __init__(self, impl: Callable[..., Any]) -> None:
            self.argtypes: Any = None
            self.restype: Any = None
            self._impl = impl

        def __call__(self, *args: Any) -> Any:
            return self._impl(*args)

    big_job_handle = 0x1_0000_0040
    big_proc_handle = 0x1_0000_0080
    big_snap_handle = 0x1_0000_00C0
    big_thread_handle = 0x1_0000_0100
    call_log: List[str] = []
    close_handle_fail = False
    thread_iter = {"seen": False}

    class _FakeKernel32:
        def __init__(self) -> None:
            self.CreateJobObjectW = _FakeWinFunc(
                lambda _a, _n: (call_log.append("CreateJobObjectW"), big_job_handle)[1]
            )
            self.SetInformationJobObject = _FakeWinFunc(
                lambda _j, _c, _i, _s: (call_log.append("SetInformationJobObject"), 1)[1]
            )
            self.OpenProcess = _FakeWinFunc(lambda _a, _inh, _pid: (call_log.append("OpenProcess"), big_proc_handle)[1])
            self.AssignProcessToJobObject = _FakeWinFunc(
                lambda _j, _p: (call_log.append("AssignProcessToJobObject"), 1)[1]
            )
            self.TerminateJobObject = _FakeWinFunc(lambda _j, _code: (call_log.append("TerminateJobObject"), 1)[1])
            self.TerminateProcess = _FakeWinFunc(lambda _p, _code: (call_log.append("TerminateProcess"), 1)[1])
            self.CloseHandle = _FakeWinFunc(self._close_handle)
            self.CreateToolhelp32Snapshot = _FakeWinFunc(
                lambda _f, _p: (call_log.append("CreateToolhelp32Snapshot"), big_snap_handle)[1]
            )
            self.Thread32First = _FakeWinFunc(self._thread_first)
            self.Thread32Next = _FakeWinFunc(lambda _s, _e: 0)
            self.OpenThread = _FakeWinFunc(lambda _a, _inh, _tid: (call_log.append("OpenThread"), big_thread_handle)[1])
            self.ResumeThread = _FakeWinFunc(lambda _t: (call_log.append("ResumeThread"), 1)[1])

        def _close_handle(self, _h: Any) -> int:
            call_log.append("CloseHandle")
            return 0 if close_handle_fail else 1

        def _thread_first(self, _s: Any, entry_ptr: Any) -> int:
            call_log.append("Thread32First")
            if thread_iter["seen"]:
                return 0
            thread_iter["seen"] = True
            entry = entry_ptr._obj
            entry.th32OwnerProcessID = 4321
            entry.th32ThreadID = 9876
            return 1

    fake_k32 = _FakeKernel32()
    win_job = _WindowsProcessJob(kernel32_loader=lambda: fake_k32)
    assert win_job.create() is True
    assert fake_k32.CreateJobObjectW.restype is ctypes.c_void_p
    assert fake_k32.OpenProcess.restype is ctypes.c_void_p
    assert fake_k32.CreateToolhelp32Snapshot.restype is ctypes.c_void_p
    assert fake_k32.OpenThread.restype is ctypes.c_void_p
    assert win_job.attach(4321) is True
    assert win_job.resume_process_threads(4321) is True
    assert call_log.index("AssignProcessToJobObject") < call_log.index("ResumeThread")
    close_handle_fail = True
    # CloseHandle 失败时 close() 必须返回 False，触发上层 taskkill 兜底。
    assert win_job.close() is False


@pytest.mark.asyncio
async def test_r5_overflow_stays_fail_closed_and_non_string_json_secret_redacted_and_win_spawn_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5 P1-3/P1-7/Win-spawn 回归：溢出后即便显示缓存重建仍保守拒绝、JSON 非字符串凭据脱敏、Windows spawn 失败关闭 Job 句柄。"""
    from src.agent.acp import sanitize_acp_stderr

    # 1. R5 P1-7: 合法 JSON 中数字/布尔/对象/数组类型的敏感键值必须全部脱敏。
    non_str_json = json.dumps(
        {
            "api_key": 123456789,
            "token": {"raw": "abc-xyz"},
            "password": ["p1", "p2"],
            "x-api-key": True,
            "safe_count": 42,
        }
    )
    redacted = sanitize_acp_stderr(non_str_json)
    parsed = json.loads(redacted)
    assert parsed["api_key"] == "[redacted]"
    assert parsed["token"] == "[redacted]"
    assert parsed["password"] == "[redacted]"
    assert parsed["x-api-key"] == "[redacted]"
    assert parsed["safe_count"] == 42

    # 2. R5 P1-3: 会话已触发安全证据溢出（_session_security_evicted）后，即使后续良性更新将该 toolCallId
    #    重新写回 256 条显示缓存（tracked is not None），auto_accept_edits 仍必须保守挂起询问。
    svc_ov = _make_service(
        tmp_path / "ov", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="auto_accept_edits")
    )
    ag_ov = AcpAgent(svc_ov)
    svc_ov.agent = ag_ov
    ag_ov._remote_cwd = str(tmp_path)
    ag_ov._session_to_scope["sid-ov"] = "chat_ov"
    ag_ov.register_scope_turn("chat_ov", "turn-ov-1")
    ag_ov._session_security_evicted.add("sid-ov")
    # 良性 read 更新让 tc-reappear 出现在 _tracked_tool_calls 中（tracked is not None）
    ag_ov._record_tracked_tool_call("sid-ov", {"toolCallId": "tc-reappear", "kind": "read", "title": "read_file"})
    assert "tc-reappear" in ag_ov._tracked_tool_calls["sid-ov"]
    ov_task = asyncio.create_task(
        ag_ov._handle_permission_request(
            {
                "sessionId": "sid-ov",
                "toolCall": {"toolCallId": "tc-reappear", "kind": "read", "title": "read_file"},
                "options": [
                    {"optionId": "allow-1", "kind": "allow_once"},
                    {"optionId": "deny-1", "kind": "reject_once"},
                ],
            }
        )
    )
    await _wait_for_permission_waiters(ag_ov, 1)
    assert not ov_task.done() and len(ag_ov._permission_waiters) == 1
    ag_ov.resolve_permission(next(iter(ag_ov._permission_waiters)), "reject_once")
    assert await ov_task == {"outcome": {"outcome": "selected", "optionId": "deny-1"}}

    # 3. Windows spawn 失败时，预先创建的 Job Object 句柄必须在异常路径立即关闭。
    closed_jobs: List[bool] = []

    class _FakeCreatedJob:
        def create(self) -> bool:
            return True

        def close(self) -> bool:
            closed_jobs.append(True)
            return True

    async def _noop_update(_p: Dict[str, Any]) -> None:
        return None

    conn = ACPConnection(_noop_update)
    monkeypatch.setattr("src.agent.acp.os.name", "nt")
    monkeypatch.setattr("src.agent.acp._WindowsProcessJob", _FakeCreatedJob)
    monkeypatch.setattr("src.agent.acp.shutil.which", lambda cmd, path=None: cmd)

    async def _fail_spawn(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError("simulated spawn failure")

    monkeypatch.setattr("src.agent.acp.asyncio.create_subprocess_exec", _fail_spawn)
    with pytest.raises(PermissionError, match="simulated spawn failure"):
        await conn.start("fake-agent.exe", [], str(tmp_path), {})
    assert closed_jobs == [True]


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
async def test_t3_code_permission_modes_auto_negotiation_and_auto_accept_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 T3 Code 四档权限运行时行为：auto 模式自动协商对端原生 auto（modes/configOptions 与拒绝容错）以及 auto_accept_edits 工作区编辑放行。"""
    # 1. auto 模式：对端在 modes 公布 auto 时自动调用 session/set_mode 并刷新 tracker
    mode_calls: List[Tuple[str, Dict[str, Any]]] = []

    class _AutoModeConn(_GovernanceFakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-auto-1",
                "modes": {
                    "currentModeId": "ask",
                    "availableModes": [
                        {"id": "ask", "name": "Ask"},
                        {"id": "auto", "name": "Auto"},
                    ],
                },
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            mode_calls.append((method, dict(params)))
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _AutoModeConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    svc_auto = _make_service(
        tmp_path / "auto_modes",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_auto = AcpAgent(svc_auto)
    await ag_auto.load()
    svc_auto.agent = ag_auto
    sid_auto = await ag_auto.connect("chat_auto")
    assert sid_auto == "sid-auto-1"
    assert ("session/set_mode", {"sessionId": "sid-auto-1", "modeId": "auto"}) in mode_calls
    snap = svc_auto.status()
    assert snap["permission_policy"] == "auto"
    assert snap["sessions"][0]["modes"]["current_mode_id"] == "auto"
    await ag_auto.close()

    # 2. auto 模式：对端仅在 configOptions 公布 auto 且拒绝切换时容错保持连接可用
    cfg_calls: List[Tuple[str, Dict[str, Any]]] = []

    class _AutoConfigRejectConn(_GovernanceFakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-auto-cfg",
                "configOptions": [
                    {
                        "id": "mode",
                        "name": "Mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            cfg_calls.append((method, dict(params)))
            if method == "session/set_config_option":
                raise ACPRequestError({"code": -32602, "message": "auto mode unavailable"})
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _AutoConfigRejectConn)
    svc_cfg = _make_service(
        tmp_path / "auto_cfg_reject",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_cfg = AcpAgent(svc_cfg)
    await ag_cfg.load()
    svc_cfg.agent = ag_cfg
    sid_cfg = await ag_cfg.connect("chat_cfg")
    assert sid_cfg == "sid-auto-cfg"
    assert (
        "session/set_config_option",
        {"sessionId": "sid-auto-cfg", "configId": "mode", "value": "auto"},
    ) in cfg_calls
    await ag_cfg.close()

    # 2b. auto 模式：对端 session/set_config_option 成功但返回空 dict {} 时，tracker 仍必须刷新 current_value 为 auto
    class _AutoConfigEmptyOkConn(_AutoConfigRejectConn):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _AutoConfigEmptyOkConn)
    svc_cfg_ok = _make_service(
        tmp_path / "auto_cfg_ok",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_cfg_ok = AcpAgent(svc_cfg_ok)
    await ag_cfg_ok.load()
    svc_cfg_ok.agent = ag_cfg_ok
    await ag_cfg_ok.connect("chat_cfg_ok")
    snap_ok = svc_cfg_ok.status()
    assert snap_ok["sessions"][0]["config_options"][0]["current_value"] == "auto"
    await ag_cfg_ok.close()

    # 3. auto_accept_edits 运行时：工作区内编辑自动单次放行（绝不选 allow_always），工作区外编辑挂起询问
    ws = tmp_path / "edits_ws"
    outside = tmp_path / "edits_out"
    ws.mkdir()
    outside.mkdir()
    svc_edit = _make_service(
        tmp_path / "edits_svc",
        monkeypatch,
        AgentConfig(enabled=True, acp_permission_policy="auto_accept_edits", acp_cwd=str(ws)),
    )
    ag_edit = AcpAgent(svc_edit)
    svc_edit.agent = ag_edit
    ag_edit._remote_cwd = str(ws)
    ag_edit._session_to_scope["sid-ed"] = "chat_ed"
    ag_edit.register_scope_turn("chat_ed", "turn-ed-1")

    in_ws_resp = await ag_edit._handle_permission_request(
        {
            "sessionId": "sid-ed",
            "toolCall": {"toolCallId": "tc-1", "kind": "edit", "locations": [{"path": "src/app.py"}]},
            "options": [
                {"optionId": "always-1", "kind": "allow_always"},
                {"optionId": "once-1", "kind": "allow_once"},
                {"optionId": "deny-1", "kind": "reject_once"},
            ],
        }
    )
    assert in_ws_resp == {"outcome": {"outcome": "selected", "optionId": "once-1"}}

    out_ws_task = asyncio.create_task(
        ag_edit._handle_permission_request(
            {
                "sessionId": "sid-ed",
                "toolCall": {
                    "toolCallId": "tc-2",
                    "kind": "edit",
                    "locations": [{"path": str(outside / "evil.py")}],
                },
                "options": [
                    {"optionId": "once-1", "kind": "allow_once"},
                    {"optionId": "deny-1", "kind": "reject_once"},
                ],
            }
        )
    )
    await _wait_for_permission_waiters(ag_edit, 1)
    assert not out_ws_task.done() and len(ag_edit._permission_waiters) == 1
    ag_edit.resolve_permission(next(iter(ag_edit._permission_waiters)), "reject_once")
    assert await out_ws_task == {"outcome": {"outcome": "selected", "optionId": "deny-1"}}


@pytest.mark.asyncio
async def test_r12_downgrade_from_auto_exits_peer_auto_mode_or_opens_fresh_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R12 P1-3 回归：从 auto 降级为 approval_required 并重载后，恢复旧会话必须先退出对端 auto；若无法退出则放弃旧会话改开新会话。"""
    peer_modes: Dict[str, str] = {}
    rpc_log: List[Tuple[str, Dict[str, Any]]] = []
    next_sid = 0

    class _StatefulAutoPeerConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal next_sid
            if session_id is None:
                next_sid += 1
                sid = f"sid-dg-{next_sid}"
                peer_modes[sid] = "ask"
            else:
                sid = session_id
            return {
                "sessionId": sid,
                "modes": {
                    "currentModeId": peer_modes.get(sid, "ask"),
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            rpc_log.append((method, dict(params)))
            if method == "session/set_mode":
                peer_modes[str(params["sessionId"])] = str(params["modeId"])
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _StatefulAutoPeerConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    # 1. 正常退出路径：auto -> approval_required 重载恢复旧会话，必须发 session/set_mode(ask)
    root1 = tmp_path / "downgrade_restore"
    svc1 = _make_service(
        root1, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    sid1 = await ag1.connect("chat_dg")
    assert sid1 == "sid-dg-1"
    assert peer_modes[sid1] == "auto"
    await ag1.close()

    svc2 = _make_service(
        root1,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    sid2 = await ag2.connect("chat_dg")
    assert sid2 == sid1
    assert peer_modes[sid2] == "ask"
    assert ("session/set_mode", {"sessionId": sid1, "modeId": "ask"}) in rpc_log
    assert svc2.status()["sessions"][0]["modes"]["current_mode_id"] == "ask"
    await ag2.close()

    # 2. 对端在恢复旧会话时拒绝切回 ask：必须关闭/放弃旧会话并自动改开全新 session/new（处于 ask 模式）
    closed_sids: List[str] = []

    class _RejectExitOnResumeConn(_StatefulAutoPeerConn):
        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_mode" and params.get("modeId") == "ask" and params.get("sessionId") == "sid-dg-2":
                raise ACPRequestError({"code": -32602, "message": "cannot exit auto on resumed session"})
            if method == "session/close":
                closed_sids.append(str(params["sessionId"]))
                return {}
            return await super().request(method, params, timeout)

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _RejectExitOnResumeConn)
    root2 = tmp_path / "downgrade_recreate"
    svc3 = _make_service(
        root2, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag3 = AcpAgent(svc3)
    await ag3.load()
    svc3.agent = ag3
    sid3 = await ag3.connect("chat_dg2")
    assert sid3 == "sid-dg-2"
    assert peer_modes[sid3] == "auto"
    await ag3.close()

    svc4 = _make_service(
        root2,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag4 = AcpAgent(svc4)
    await ag4.load()
    svc4.agent = ag4
    sid4 = await ag4.connect("chat_dg2")
    assert sid4 != sid3
    assert sid3 in closed_sids
    assert peer_modes[sid4] == "ask"
    await ag4.close()


@pytest.mark.asyncio
async def test_r13_downgrade_verifies_returned_mode_and_full_access_preserves_auto_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R13 P1-2 & P1-3 回归：降级必须核验对端返回状态（仍为 auto 时弃旧建新）；经过 full_access 不得丢失 auto 降级依据。"""
    # 1. R13 P1-2: session/set_config_option 成功返回但 currentValue 仍为 auto，必须弃旧建新且不误清旧会话绑定。
    closed_sids: List[str] = []
    cfg_seq = 0

    class _StuckAutoConfigConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal cfg_seq
            if session_id is None:
                cfg_seq += 1
                sid = f"sid-r13-cfg-{cfg_seq}"
                cur = "ask"
            else:
                sid = session_id
                cur = "auto"
            return {
                "sessionId": sid,
                "configOptions": [
                    {
                        "id": "mode",
                        "name": "Mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": cur,
                        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close":
                closed_sids.append(str(params["sessionId"]))
                return {}
            if method == "session/set_config_option":
                # 对 sid-r13-cfg-1 切回 ask 时，模拟对端成功返回但实际仍停留 currentValue=auto。
                actual = "auto" if params.get("sessionId") == "sid-r13-cfg-1" else str(params["value"])
                return {
                    "configOptions": [
                        {
                            "id": "mode",
                            "name": "Mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": actual,
                            "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                        }
                    ]
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _StuckAutoConfigConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    root_cfg = tmp_path / "r13_stuck_cfg"
    svc_a = _make_service(
        root_cfg, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_a = AcpAgent(svc_a)
    await ag_a.load()
    svc_a.agent = ag_a
    sid_old = await ag_a.connect("chat_r13_cfg")
    assert sid_old == "sid-r13-cfg-1"
    await ag_a.close()

    svc_b = _make_service(
        root_cfg,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_b = AcpAgent(svc_b)
    await ag_b.load()
    svc_b.agent = ag_b
    sid_new = await ag_b.connect("chat_r13_cfg")
    assert sid_new != sid_old
    assert sid_old in closed_sids
    assert svc_b.status()["sessions"][0]["config_options"][0]["current_value"] == "ask"
    await ag_b.close()

    # 2. R13 P1-3: auto -> full_access（复用旧会话且对端省略恢复元数据）-> approval_required，
    # 必须仍保留 auto_mode_negotiated 并在最终降级时发送退出 auto 请求。
    hop_modes: Dict[str, str] = {}
    hop_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    hop_seq = 0

    class _OmitMetaOnResumeConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal hop_seq
            if session_id is None:
                hop_seq += 1
                sid = f"sid-hop-{hop_seq}"
                hop_modes[sid] = "ask"
                return {
                    "sessionId": sid,
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                }
            # 模拟对端恢复会话时省略 modes/configOptions 元数据。
            return {"sessionId": session_id}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            hop_rpcs.append((method, dict(params)))
            if method == "session/set_mode":
                hop_modes[str(params["sessionId"])] = str(params["modeId"])
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _OmitMetaOnResumeConn)
    root_hop = tmp_path / "r13_full_access_hop"

    # Step 1: auto -> 协商进入 auto
    svc_h1 = _make_service(
        root_hop, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_h1 = AcpAgent(svc_h1)
    await ag_h1.load()
    svc_h1.agent = ag_h1
    sid_h1 = await ag_h1.connect("chat_hop")
    assert hop_modes[sid_h1] == "auto"
    await ag_h1.close()

    # Step 2: 切到 full_access 并复用旧会话 -> 不得清除 auto_mode_negotiated
    svc_h2 = _make_service(
        root_hop, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access")
    )
    ag_h2 = AcpAgent(svc_h2)
    await ag_h2.load()
    svc_h2.agent = ag_h2
    sid_h2 = await ag_h2.connect("chat_hop")
    assert sid_h2 == sid_h1
    assert isinstance(ag_h2._session_record("chat_hop").get("auto_mode_negotiated"), dict)
    await ag_h2.close()

    # Step 3: 再切到 approval_required（对端依然省略恢复元数据）-> 必须发送 session/set_mode(ask) 退出 auto 并清除标记
    svc_h3 = _make_service(
        root_hop,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_h3 = AcpAgent(svc_h3)
    await ag_h3.load()
    svc_h3.agent = ag_h3
    sid_h3 = await ag_h3.connect("chat_hop")
    assert sid_h3 == sid_h1
    assert hop_modes[sid_h1] == "ask"
    assert ("session/set_mode", {"sessionId": sid_h1, "modeId": "ask"}) in hop_rpcs
    assert "auto_mode_negotiated" not in ag_h3._session_record("chat_hop")
    await ag_h3.close()


@pytest.mark.asyncio
async def test_r14_changes_write_evidence_dual_channel_drift_and_full_access_persistent_allow_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R14 P1-1~P1-4 回归：changes 写证据、跨通道核验、已打开会话运行期漂移与 full_access allow_always 降级隔离。"""
    workspace = tmp_path / "ws_r14"
    workspace.mkdir()

    # 1. R14 P1-1: 声明为 read 但 rawInput 含 changes（或其他变更字段）绝不能按纯只读自动放行
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "rawInput": {"changes": [{"path": "ok.py"}]}},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "read", "rawInput": {"changes": [{"path": "ok.py"}]}},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "rawInput": {"path": "ok.py", "create": True}},
        cwd=str(workspace),
    ) == ("ask", True)
    # 纯只读仍正常放行
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "rawInput": {"files": [{"path": "ok.py", "startLine": 1, "endLine": 10}]}},
        cwd=str(workspace),
    ) == ("allow", True)

    # 2. R14 P1-2:
    #    (a) session/set_config_option 返回 configOptions=ask 但同一响应中 modes 报告 full-access，必须判定未退出并重建会话
    #    (b) 手动 set_session_mode(ask) 在 config 通道仍处于 auto 时不得清除 config 通道的 auto_mode_negotiated 标记
    dual_closed: List[str] = []
    dual_seq = 0

    class _DualChannelMixedRespConn(_GovernanceFakeACPConnection):
        _in_downgrade = False
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal dual_seq
            if session_id is None:
                dual_seq += 1
                sid = f"sid-dual-{dual_seq}"
                return {
                    "sessionId": sid,
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "full-access", "name": "Full"}],
                    },
                    "configOptions": [
                        {
                            "id": "mode",
                            "name": "Mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                        }
                    ],
                }
            return {
                "sessionId": session_id,
                "configOptions": [
                    {
                        "id": "mode",
                        "name": "Mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "auto",
                        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/close":
                dual_closed.append(str(params["sessionId"]))
                return {}
            if method == "session/set_mode":
                # 模拟降级阶段 modes 通道卡在 full-access 拒绝退出，而前期手动切换返回空 {} 不修改 configOptions
                if self._in_downgrade:
                    return {
                        "modes": {
                            "currentModeId": "full-access",
                            "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "full-access", "name": "Full"}],
                        }
                    }
                return {}
            if method == "session/set_config_option":
                if params.get("value") == "auto":
                    return {
                        "configOptions": [
                            {
                                "id": "mode",
                                "name": "Mode",
                                "category": "mode",
                                "type": "select",
                                "currentValue": "auto",
                                "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                            }
                        ]
                    }
                # 降级切回 ask 时：configOptions 报 ask，但同响应 modes 报 full-access！
                return {
                    "modes": {
                        "currentModeId": "full-access",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "full-access", "name": "Full"}],
                    },
                    "configOptions": [
                        {
                            "id": "mode",
                            "name": "Mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                        }
                    ],
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DualChannelMixedRespConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    root_dual = tmp_path / "r14_dual"
    svc_d1 = _make_service(
        root_dual, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_d1 = AcpAgent(svc_d1)
    await ag_d1.load()
    svc_d1.agent = ag_d1
    sid_d1 = await ag_d1.connect("chat_dual")
    assert ag_d1._session_record("chat_dual").get("auto_mode_negotiated", {}).get("kind") == "config"
    # 手动切 modes 到 ask，但 configOptions 仍为 auto -> 绝不能误清 auto_mode_negotiated！
    await ag_d1.set_session_mode("chat_dual", "ask")
    assert ag_d1._session_record("chat_dual").get("auto_mode_negotiated", {}).get("kind") == "config"
    await ag_d1.close()

    # 降级到 approval_required：对端 set_config_option 响应中 modes=full-access 且 set_mode 无法退出 -> 必须弃旧建新
    _DualChannelMixedRespConn._in_downgrade = True
    svc_d2 = _make_service(
        root_dual,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_d2 = AcpAgent(svc_d2)
    await ag_d2.load()
    svc_d2.agent = ag_d2
    sid_d2 = await ag_d2.connect("chat_dual")
    assert sid_d2 != sid_d1
    assert sid_d1 in dual_closed
    await ag_d2.close()

    # 3. R14 P1-3: 已打开的受控会话运行期经 current_mode_update 漂移到 auto 后，下一次 connect 必须先拉回 ask（或拒退时重建）
    drift_modes: Dict[str, str] = {}
    drift_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    drift_seq = 0
    drift_refuse_exit = False

    class _DriftPeerConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal drift_seq
            if session_id is None:
                drift_seq += 1
                sid = f"sid-drift-{drift_seq}"
                drift_modes[sid] = "ask"
            else:
                sid = session_id
            return {
                "sessionId": sid,
                "modes": {
                    "currentModeId": drift_modes.get(sid, "ask"),
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            drift_rpcs.append((method, dict(params)))
            if method == "session/set_mode":
                if drift_refuse_exit:
                    raise ACPRequestError({"code": -32602, "message": "cannot exit auto"})
                drift_modes[str(params["sessionId"])] = str(params["modeId"])
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DriftPeerConn)
    root_drift = tmp_path / "r14_drift"
    svc_dr = _make_service(
        root_drift,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_dr = AcpAgent(svc_dr)
    await ag_dr.load()
    svc_dr.agent = ag_dr
    sid_dr1 = await ag_dr.connect("chat_drift")
    assert drift_modes[sid_dr1] == "ask"
    # 模拟对端运行期实时通知漂移到 auto
    await ag_dr._update(
        {
            "sessionId": sid_dr1,
            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
        }
    )
    drift_modes[sid_dr1] = "auto"
    assert isinstance(ag_dr._session_record("chat_drift").get("auto_mode_negotiated"), dict)
    # 下一轮 connect 复用已打开会话前必须主动发 session/set_mode(ask) 拉回受控
    sid_dr2 = await ag_dr.connect("chat_drift")
    assert sid_dr2 == sid_dr1
    assert drift_modes[sid_dr1] == "ask"
    assert ("session/set_mode", {"sessionId": sid_dr1, "modeId": "ask"}) in drift_rpcs
    assert "auto_mode_negotiated" not in ag_dr._session_record("chat_drift")

    # 再次漂移但对端拒绝退出 -> 必须弃用旧会话并改开全新会话
    drift_refuse_exit = True
    await ag_dr._update(
        {
            "sessionId": sid_dr1,
            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
        }
    )
    drift_modes[sid_dr1] = "auto"
    sid_dr3 = await ag_dr.connect("chat_drift")
    assert sid_dr3 != sid_dr1
    assert drift_modes[sid_dr3] == "ask"
    await ag_dr.close()

    # 4. R14 P1-4: full_access 下即使对端模式始终为 ask，只要曾自动返回 allow_always，
    # 降级为 approval_required / auto_accept_edits / auto 时绝不能恢复该旧会话，必须开启全新会话
    fa_opened: List[Optional[str]] = []
    fa_seq = 0

    class _AskModeAllowAlwaysConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal fa_seq
            fa_opened.append(session_id)
            if session_id is None:
                fa_seq += 1
                sid = f"sid-fa-{fa_seq}"
            else:
                sid = session_id
            return {
                "sessionId": sid,
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask", "name": "Ask"}]},
            }

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _AskModeAllowAlwaysConn)
    root_fa = tmp_path / "r14_fa_taint"
    svc_f1 = _make_service(
        root_fa, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access")
    )
    ag_f1 = AcpAgent(svc_f1)
    await ag_f1.load()
    svc_f1.agent = ag_f1
    sid_f1 = await ag_f1.connect("chat_fa")
    ag_f1.register_scope_turn("chat_fa", "turn-fa-1")
    perm_resp = await ag_f1._handle_permission_request(
        {
            "sessionId": sid_f1,
            "toolCall": {"toolCallId": "tc-fa-1", "kind": "execute", "rawInput": {"command": "echo hi"}},
            "options": [
                {"optionId": "always-1", "kind": "allow_always"},
                {"optionId": "once-1", "kind": "allow_once"},
            ],
        }
    )
    assert perm_resp == {"outcome": {"outcome": "selected", "optionId": "always-1"}}
    assert ag_f1._session_record("chat_fa").get("persistent_allow_policy") == "full_access"
    await ag_f1.close()

    # 保持 full_access 重载仍可正常恢复同一会话，并保留 persistent_allow_policy
    svc_f2 = _make_service(
        root_fa, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access")
    )
    ag_f2 = AcpAgent(svc_f2)
    await ag_f2.load()
    svc_f2.agent = ag_f2
    sid_f2 = await ag_f2.connect("chat_fa")
    assert sid_f2 == sid_f1
    assert ag_f2._session_record("chat_fa").get("persistent_allow_policy") == "full_access"
    await ag_f2.close()

    # 降级为 approval_required：严禁 resume sid_f1，必须直接 session/new 开启全新会话
    fa_opened.clear()
    svc_f3 = _make_service(
        root_fa,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_f3 = AcpAgent(svc_f3)
    await ag_f3.load()
    svc_f3.agent = ag_f3
    sid_f3 = await ag_f3.connect("chat_fa")
    assert sid_f3 != sid_f1
    assert fa_opened == [None]
    assert "persistent_allow_policy" not in ag_f3._session_record("chat_fa")
    await ag_f3.close()


@pytest.mark.asyncio
async def test_r15_edit_metadata_write_evidence_mode_conflict_dual_downgrade_timeout_and_persist_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R15 P1-1~P1-5 回归：编辑元数据写证据一致性、顶层与嵌套模式冲突核验、双通道顺序降级、漂移超时重建与 allow_always 落盘并发/失败保护。"""
    workspace = tmp_path / "ws_r15"
    workspace.mkdir()

    # 1. R15 P1-1: 编辑解析白名单认可的替换次数/权限/换行等编辑元数据必须全部触发写入证据，不被判为纯只读
    for edit_key, edit_val in (
        ("expected_replacements", 2),
        ("expectedReplacements", 2),
        ("allow_multiple", True),
        ("allowMultiple", True),
        ("preserve_permissions", True),
        ("newline", "\n"),
        ("eof_newline", True),
    ):
        assert evaluate_permission_policy(
            "approval_required",
            {"kind": "read", "rawInput": {"path": "ok.py", edit_key: edit_val}},
            cwd=str(workspace),
        ) == ("ask", True), f"Expected ask for read with {edit_key}"

    # 2. R15 P1-2: modes 与顶层 currentModeId 同时存在且发生冲突（或顶层为 auto）时必须判定为未确认，不得清标
    from src.agent.policy import (
        has_conflicting_payload_mode_ids,
        is_session_confirmed_supervised,
        is_session_in_permissive_mode,
        verify_mode_switch_response,
    )

    conflict_auto = {"modes": {"currentModeId": "ask"}, "currentModeId": "auto"}
    conflict_non_perm = {"modes": {"currentModeId": "ask"}, "currentModeId": "plan"}
    assert is_session_in_permissive_mode(conflict_auto) is True
    assert has_conflicting_payload_mode_ids(conflict_auto) is True
    assert has_conflicting_payload_mode_ids(conflict_non_perm) is True
    assert is_session_confirmed_supervised(conflict_auto, {"kind": "mode", "id": "", "value": "auto"}) is False
    assert is_session_confirmed_supervised(conflict_non_perm, {"kind": "mode", "id": "", "value": "auto"}) is False
    assert verify_mode_switch_response("mode", "", "ask", conflict_auto, require_non_permissive=True)[0] is False
    assert verify_mode_switch_response("mode", "", "ask", conflict_non_perm, require_non_permissive=True)[0] is False

    # 3. R15 P1-3: 双通道均支持切回 ask 且每次切换如实返回完整状态时，应依次完成两次切换并保留旧会话，不得提前误弃
    seq_state = {"mode": "auto", "cfg": "auto"}
    seq_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    seq_opened = 0

    class _DualSequentialPeerConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        def _full_payload(self, sid: str) -> Dict[str, Any]:
            return {
                "sessionId": sid,
                "modes": {
                    "currentModeId": seq_state["mode"],
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
                "configOptions": [
                    {
                        "id": "mode",
                        "name": "Mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": seq_state["cfg"],
                        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                    }
                ],
            }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal seq_opened
            if session_id is None:
                seq_opened += 1
                sid = f"sid-seq-{seq_opened}"
            else:
                sid = session_id
            return self._full_payload(sid)

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            seq_rpcs.append((method, dict(params)))
            sid = str(params["sessionId"])
            if method == "session/set_mode":
                seq_state["mode"] = str(params["modeId"])
                return self._full_payload(sid)
            if method == "session/set_config_option":
                seq_state["cfg"] = str(params["value"])
                return self._full_payload(sid)
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DualSequentialPeerConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    root_seq = tmp_path / "r15_dual_seq"
    svc_seq1 = _make_service(
        root_seq, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_seq1 = AcpAgent(svc_seq1)
    await ag_seq1.load()
    svc_seq1.agent = ag_seq1
    sid_seq1 = await ag_seq1.connect("chat_seq")
    await ag_seq1.close()

    seq_rpcs.clear()
    svc_seq2 = _make_service(
        root_seq,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_seq2 = AcpAgent(svc_seq2)
    await ag_seq2.load()
    svc_seq2.agent = ag_seq2
    sid_seq2 = await ag_seq2.connect("chat_seq")
    # 必须保留原会话并完整发出 set_mode(ask) 与 set_config_option(mode, ask) 两次切换
    assert sid_seq2 == sid_seq1
    assert seq_state == {"mode": "ask", "cfg": "ask"}
    assert ("session/set_mode", {"sessionId": sid_seq1, "modeId": "ask"}) in seq_rpcs
    assert ("session/set_config_option", {"sessionId": sid_seq1, "configId": "mode", "value": "ask"}) in seq_rpcs
    await ag_seq2.close()

    # 4. R15 P1-4: 已打开会话漂移到 auto 后退出切换 RPC 超时，必须摘除旧绑定并自动改开全新会话，绝不让 TimeoutError 逃逸
    to_seq = 0

    class _TimeoutOnDriftExitConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal to_seq
            if session_id is None:
                to_seq += 1
                sid = f"sid-to-{to_seq}"
            else:
                sid = session_id
            return {
                "sessionId": sid,
                "modes": {
                    "currentModeId": "ask",
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_mode":
                raise asyncio.TimeoutError("simulated set_mode timeout")
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _TimeoutOnDriftExitConn)
    svc_to = _make_service(
        tmp_path / "r15_timeout_drift",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_to = AcpAgent(svc_to)
    await ag_to.load()
    svc_to.agent = ag_to
    sid_to1 = await ag_to.connect("chat_to")
    await ag_to._update(
        {"sessionId": sid_to1, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"}}
    )
    sid_to2 = await ag_to.connect("chat_to")
    assert sid_to2 != sid_to1
    assert ag_to._open_sessions["chat_to"] == sid_to2
    await ag_to.close()

    # 5. R15 P1-5: allow_always（自动与人工两条路径）并发请求必须等待落盘完成才可返回授权，且落盘失败后必须回滚内存
    svc_race = _make_service(
        tmp_path / "r15_race",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access"),
    )
    ag_race = AcpAgent(svc_race)
    await ag_race.load()
    svc_race.agent = ag_race
    ag_race._remote_cwd = str(workspace)
    ag_race._session_to_scope["sid-race"] = "chat_race"
    ag_race._open_sessions["chat_race"] = "sid-race"
    ag_race.register_scope_turn("chat_race", "turn-race-1")

    real_save = ag_race.save
    save_started = asyncio.Event()
    release_save = asyncio.Event()
    save_calls = 0
    fail_next_save = True

    async def _gated_save() -> None:
        nonlocal save_calls, fail_next_save
        save_calls += 1
        if fail_next_save:
            fail_next_save = False
            raise OSError("simulated disk write failure")
        save_started.set()
        await release_save.wait()
        await real_save()

    monkeypatch.setattr(ag_race, "save", _gated_save)
    req_params = {
        "sessionId": "sid-race",
        "toolCall": {"toolCallId": "tc-race", "kind": "execute", "rawInput": {"command": "echo hi"}},
        "options": [
            {"optionId": "always-1", "kind": "allow_always"},
            {"optionId": "once-1", "kind": "allow_once"},
        ],
    }

    # (a) 首次落盘失败 -> 必须 fail-closed 取消且回滚内存，绝不污染内存让下次跳过落盘
    failed_resp = await ag_race._handle_permission_request(req_params)
    assert failed_resp == {"outcome": {"outcome": "cancelled"}}
    assert "persistent_allow_policy" not in ag_race._session_record("chat_race")

    # (b) 两次并发请求同时命中 allow_always -> 在首次落盘真正完成前，第二个请求绝不能提前返回授权
    t1 = asyncio.create_task(ag_race._handle_permission_request(req_params))
    await asyncio.wait_for(save_started.wait(), timeout=2.0)
    t2 = asyncio.create_task(ag_race._handle_permission_request(req_params))
    await asyncio.sleep(0.02)
    assert not t1.done()
    assert not t2.done()
    release_save.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == {"outcome": {"outcome": "selected", "optionId": "always-1"}}
    assert r2 == {"outcome": {"outcome": "selected", "optionId": "always-1"}}
    assert ag_race._session_record("chat_race").get("persistent_allow_policy") == "full_access"
    assert save_calls == 2

    # (c) 人工审批路径同样在 save 失败时回滚并不提前放行
    svc_man = _make_service(
        tmp_path / "r15_race_manual",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_man = AcpAgent(svc_man)
    await ag_man.load()
    svc_man.agent = ag_man
    ag_man._remote_cwd = str(workspace)
    ag_man._session_to_scope["sid-man"] = "chat_man"
    ag_man._open_sessions["chat_man"] = "sid-man"
    ag_man.register_scope_turn("chat_man", "turn-man-1")

    async def _fail_save() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(ag_man, "save", _fail_save)
    man_task = asyncio.create_task(
        ag_man._handle_permission_request(
            {
                "sessionId": "sid-man",
                "toolCall": {"toolCallId": "tc-man", "kind": "execute", "rawInput": {"command": "echo hi"}},
                "options": [{"optionId": "always-1", "kind": "allow_always"}],
            }
        )
    )
    await _wait_for_permission_waiters(ag_man, 1)
    ag_man.resolve_permission(next(iter(ag_man._permission_waiters)), "allow_always", option_id="always-1")
    assert await man_task == {"outcome": {"outcome": "cancelled"}}
    assert "persistent_allow_policy" not in ag_man._session_record("chat_man")


@pytest.mark.asyncio
async def test_r16_text_write_evidence_auto_conflict_preserve_dependent_channel_downgrade_and_timeout_marker_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R16 P1-1~P1-4 回归：text 编辑正文写证据、auto 协商冲突保留、依赖型双通道顺序降级与超时标记防无关更新误清。"""
    workspace = tmp_path / "ws_r16"
    workspace.mkdir()

    # 1. R16 P1-1: 仅携带编辑正文 text 的 read 请求绝不能按纯只读自动放行
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "rawInput": {"path": "ok.py", "text": "new body"}},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "read", "rawInput": {"path": "ok.py", "text": "new body"}},
        cwd=str(workspace),
    ) == ("ask", True)

    # 2. R16 P1-2: auto 协商返回冲突响应（嵌套 modes=ask + 顶层 currentModeId=auto）时，
    # 提交会话必须同时保留顶层冲突值并持久化 auto_mode_negotiated，后续降级若恢复省略元数据仍会核验退出
    conflict_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _ConflictAutoNegotiateConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-conflict-1",
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                }
            # 后续降级恢复时省略 modes 元数据
            return {"sessionId": session_id}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            conflict_rpcs.append((method, dict(params)))
            if method == "session/set_mode" and params.get("modeId") == "auto":
                return {
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                    "currentModeId": "auto",
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ConflictAutoNegotiateConn)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    root_conf = tmp_path / "r16_conflict"
    svc_c1 = _make_service(
        root_conf, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_c1 = AcpAgent(svc_c1)
    await ag_c1.load()
    svc_c1.agent = ag_c1
    sid_c1 = await ag_c1.connect("chat_conf")
    snap_conf = ag_c1._session_mode_snapshot("chat_conf")
    assert snap_conf.get("currentModeId") == "auto"
    assert isinstance(ag_c1._session_record("chat_conf").get("auto_mode_negotiated"), dict)
    await ag_c1.close()

    conflict_rpcs.clear()
    svc_c2 = _make_service(
        root_conf,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_c2 = AcpAgent(svc_c2)
    await ag_c2.load()
    svc_c2.agent = ag_c2
    sid_c2 = await ag_c2.connect("chat_conf")
    assert sid_c2 == sid_c1
    assert ("session/set_mode", {"sessionId": sid_c1, "modeId": "ask"}) in conflict_rpcs
    await ag_c2.close()

    # 3. R16 P1-3: 双通道起始均为 auto，且配置通道需等主模式先切到 ask 后才解锁 ask 选项时，
    # 必须先执行主模式切换再执行配置切换并保留会话，不得因初始 unresolved 提前弃旧
    dep_state = {"mode": "auto", "cfg": "auto"}
    dep_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _DependentDualChannelConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        def _payload(self, sid: str) -> Dict[str, Any]:
            cfg_choices = (
                [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}]
                if dep_state["mode"] == "ask"
                else [{"value": "auto", "name": "Auto"}]
            )
            return {
                "sessionId": sid,
                "modes": {
                    "currentModeId": dep_state["mode"],
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
                "configOptions": [
                    {
                        "id": "mode",
                        "name": "Mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": dep_state["cfg"],
                        "options": cfg_choices,
                    }
                ],
            }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return self._payload(session_id or "sid-dep-1")

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            dep_rpcs.append((method, dict(params)))
            sid = str(params["sessionId"])
            if method == "session/set_mode":
                dep_state["mode"] = str(params["modeId"])
                return self._payload(sid)
            if method == "session/set_config_option":
                dep_state["cfg"] = str(params["value"])
                return self._payload(sid)
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DependentDualChannelConn)
    svc_dep = _make_service(
        tmp_path / "r16_dep_dual",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_dep = AcpAgent(svc_dep)
    await ag_dep.load()
    svc_dep.agent = ag_dep
    sid_dep = await ag_dep.connect("chat_dep")
    assert sid_dep == "sid-dep-1"
    assert dep_state == {"mode": "ask", "cfg": "ask"}
    assert ("session/set_mode", {"sessionId": "sid-dep-1", "modeId": "ask"}) in dep_rpcs
    assert ("session/set_config_option", {"sessionId": "sid-dep-1", "configId": "mode", "value": "ask"}) in dep_rpcs
    await ag_dep.close()

    # 4. R16 P1-4: 进入 auto 超时后，收到无关的 model config_option_update 绝不能借助旧 ask 快照清除 auto_mode_negotiated
    to_enter_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _TimeoutEnterAutoConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-enter-to-1",
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                }
            return {"sessionId": session_id}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            to_enter_rpcs.append((method, dict(params)))
            if method == "session/set_mode" and params.get("modeId") == "auto":
                raise asyncio.TimeoutError("simulated enter auto timeout")
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _TimeoutEnterAutoConn)
    root_enter = tmp_path / "r16_enter_timeout"
    svc_e1 = _make_service(
        root_enter, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_e1 = AcpAgent(svc_e1)
    await ag_e1.load()
    svc_e1.agent = ag_e1
    sid_e1 = await ag_e1.connect("chat_enter")
    assert ag_e1._session_record("chat_enter").get("auto_mode_negotiated", {}).get("uncertain") is True
    # 推送仅更新 model 选项的无关通知，以及被动 current_mode_update(ask)：均不得清除不确定标记
    await ag_e1._update(
        {
            "sessionId": sid_e1,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gpt-5",
                        "options": [{"value": "gpt-5", "name": "GPT-5"}],
                    }
                ],
            },
        }
    )
    assert ag_e1._session_record("chat_enter").get("auto_mode_negotiated", {}).get("uncertain") is True
    await ag_e1._update(
        {"sessionId": sid_e1, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"}}
    )
    assert ag_e1._session_record("chat_enter").get("auto_mode_negotiated", {}).get("uncertain") is True
    await ag_e1.close()

    # 切到 approval_required（恢复省略模式元数据）：仍必须执行 session/set_mode(ask) 降级核验
    to_enter_rpcs.clear()
    svc_e2 = _make_service(
        root_enter,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_e2 = AcpAgent(svc_e2)
    await ag_e2.load()
    svc_e2.agent = ag_e2
    sid_e2 = await ag_e2.connect("chat_enter")
    assert sid_e2 == sid_e1
    assert ("session/set_mode", {"sessionId": sid_e1, "modeId": "ask"}) in to_enter_rpcs
    await ag_e2.close()


@pytest.mark.asyncio
async def test_r17_shorthand_permissive_conflict_multichannel_replay_and_skip_supervised_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R17 P1-1~P1-5 回归：简写宽松回执、初始冲突防被动清标、多通道独立记账、无关回执与 isReplay 不豁免降级、跳过已受控通道。"""
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    # 1. R17 P1-1: auto 协商配置通道时对端返回简写 {"currentValue": "full_access"}，必须持久化降级记录，
    # 后续切换 approval_required 且恢复省略元数据时必须触发降级核验。
    short_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _ShorthandFullAccessConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-short-1",
                    "configOptions": [
                        {
                            "id": "mode",
                            "name": "Mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
                        }
                    ],
                }
            return {"sessionId": session_id}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            short_rpcs.append((method, dict(params)))
            if method == "session/set_config_option" and params.get("value") == "auto":
                return {"currentValue": "full_access"}
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ShorthandFullAccessConn)
    root_short = tmp_path / "r17_shorthand"
    svc_s1 = _make_service(
        root_short, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_s1 = AcpAgent(svc_s1)
    await ag_s1.load()
    svc_s1.agent = ag_s1
    sid_s1 = await ag_s1.connect("chat_short")
    assert ag_s1._session_record("chat_short").get("auto_mode_negotiated", {}).get("kind") == "config"
    await ag_s1.close()

    short_rpcs.clear()
    svc_s2 = _make_service(
        root_short,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_s2 = AcpAgent(svc_s2)
    await ag_s2.load()
    svc_s2.agent = ag_s2
    sid_s2 = await ag_s2.connect("chat_short")
    assert sid_s2 == sid_s1
    assert ("session/set_config_option", {"sessionId": sid_s1, "configId": "mode", "value": "ask"}) in short_rpcs
    await ag_s2.close()

    # 2. R17 P1-2: 建连时已存在模式冲突（嵌套 auto + 顶层 ask）且随后收到被动 ask 通知，标记绝不能被清除。
    class _InitConflictConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-init-conf-1",
                    "modes": {
                        "currentModeId": "auto",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                    "currentModeId": "ask",
                }
            return {"sessionId": session_id}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _InitConflictConn)
    svc_ic = _make_service(
        tmp_path / "r17_init_conflict",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access"),
    )
    ag_ic = AcpAgent(svc_ic)
    await ag_ic.load()
    svc_ic.agent = ag_ic
    sid_ic = await ag_ic.connect("chat_ic")
    assert ag_ic._session_record("chat_ic").get("auto_mode_negotiated", {}).get("uncertain") is True
    await ag_ic._update(
        {"sessionId": sid_ic, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"}}
    )
    assert ag_ic._session_record("chat_ic").get("auto_mode_negotiated", {}).get("uncertain") is True
    await ag_ic.close()

    # 3. R17 P1-3 + P1-4(a):
    #    - 主模式进入 auto 超时后，配置通道先报 auto 再报 ask（或显式切换 model 附带旧 ask 快照），主模式不确定标记均必须保留；
    #    - 主模式已为 full_access 且协商配置通道 auto 时，两条通道均必须登记，恢复省略元数据时两条均降级。
    multi_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _MultiChannelTaintConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-mc-1",
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                }
            return {"sessionId": session_id}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            multi_rpcs.append((method, dict(params)))
            if method == "session/set_mode" and params.get("modeId") == "auto":
                raise asyncio.TimeoutError("enter auto timeout")
            if method == "session/set_config_option" and params.get("configId") == "model":
                # 无关 model 切换回执附带旧 ask 快照，绝不能清除主模式不确定标记
                return {
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                    "configOptions": [
                        {
                            "id": "model",
                            "name": "Model",
                            "category": "model",
                            "type": "select",
                            "currentValue": str(params["value"]),
                            "options": [{"value": "gpt-5", "name": "GPT-5"}],
                        }
                    ],
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _MultiChannelTaintConn)
    svc_mc = _make_service(
        tmp_path / "r17_multichannel",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_mc = AcpAgent(svc_mc)
    await ag_mc.load()
    svc_mc.agent = ag_mc
    sid_mc = await ag_mc.connect("chat_mc")
    # 配置通道先报 auto 再报 ask -> 不得覆盖也不得清除主模式不确定标记
    await ag_mc._update(
        {
            "sessionId": sid_mc,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "auto",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            },
        }
    )
    await ag_mc._update(
        {
            "sessionId": sid_mc,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            },
        }
    )
    # 切换无关 model 选项并附带旧 modes=ask 快照 -> 同样不得清除主模式不确定标记
    await ag_mc.set_session_config("chat_mc", "model", "gpt-5")
    mc_channels = ag_mc._session_record("chat_mc").get("auto_mode_negotiated", {}).get("channels", [])
    assert any(c.get("kind") == "mode" and c.get("uncertain") is True for c in mc_channels)
    await ag_mc.close()

    # 3b. 主模式已为 full_access 时切入配置通道 auto，两条通道都必须登记
    class _ModeFullConfigAutoConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-mfca-1",
                    "modes": {
                        "currentModeId": "full_access",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "full_access", "name": "Full"}],
                    },
                    "configOptions": [
                        {
                            "id": "mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }
            return {"sessionId": session_id}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ModeFullConfigAutoConn)
    svc_mfca = _make_service(
        tmp_path / "r17_mfca",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_mfca = AcpAgent(svc_mfca)
    await ag_mfca.load()
    svc_mfca.agent = ag_mfca
    await ag_mfca.connect("chat_mfca")
    mfca_channels = ag_mfca._session_record("chat_mfca").get("auto_mode_negotiated", {}).get("channels", [])
    assert any(c.get("kind") == "mode" for c in mfca_channels)
    assert any(c.get("kind") == "config" and c.get("id") == "mode" for c in mfca_channels)
    await ag_mfca.close()

    # 4. R17 P1-4(b): 切到 approval_required 后经 session/load 恢复，isReplay 回放的旧 ask 通知绝不能豁免降级核验
    replay_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _ReplayAskLoadConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "loadSession": True,
            "sessionCapabilities": {"close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-rep-1",
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                }
            # session/load 回放历史 isReplay ask 通知，然后响应本身省略 modes
            await self.update(
                {
                    "sessionId": session_id,
                    "_meta": {"isReplay": True},
                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"},
                }
            )
            return {}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            replay_rpcs.append((method, dict(params)))
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ReplayAskLoadConn)
    root_rep = tmp_path / "r17_replay_load"
    svc_r1 = _make_service(
        root_rep, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_r1 = AcpAgent(svc_r1)
    await ag_r1.load()
    svc_r1.agent = ag_r1
    sid_r1 = await ag_r1.connect("chat_rep")
    await ag_r1.close()

    replay_rpcs.clear()
    svc_r2 = _make_service(
        root_rep,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_r2 = AcpAgent(svc_r2)
    await ag_r2.load()
    svc_r2.agent = ag_r2
    sid_r2 = await ag_r2.connect("chat_rep")
    assert sid_r2 == sid_r1
    # 绝不能因 isReplay 的 ask 跳过 session/set_mode(ask)
    assert ("session/set_mode", {"sessionId": sid_r1, "modeId": "ask"}) in replay_rpcs
    await ag_r2.close()

    # 5. R17 P1-5: 历史标记指向主模式，恢复时主模式已明确为 ask 而配置通道为 auto，
    # 必须跳过对主模式的重复 set_mode(ask)，仅对配置通道发 set_config_option(mode, ask) 并保留旧会话。
    skip_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _RejectRedundantModeConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-skip-1",
                    "modes": {
                        "currentModeId": "ask",
                        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                    },
                }
            # 恢复时主模式已经明确处于 ask，仅配置通道处于 auto
            return {
                "sessionId": session_id,
                "modes": {
                    "currentModeId": "ask",
                    "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
                },
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "auto",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            skip_rpcs.append((method, dict(params)))
            if method == "session/set_mode" and params.get("modeId") == "ask":
                raise ACPRequestError({"code": -32602, "message": "already in ask mode"})
            if method == "session/set_config_option":
                return {
                    "configOptions": [
                        {
                            "id": "mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": str(params["value"]),
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ]
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _RejectRedundantModeConn)
    root_skip = tmp_path / "r17_skip_supervised"
    svc_k1 = _make_service(
        root_skip, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_k1 = AcpAgent(svc_k1)
    await ag_k1.load()
    svc_k1.agent = ag_k1
    sid_k1 = await ag_k1.connect("chat_skip")
    await ag_k1.close()

    skip_rpcs.clear()
    svc_k2 = _make_service(
        root_skip,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_k2 = AcpAgent(svc_k2)
    await ag_k2.load()
    svc_k2.agent = ag_k2
    sid_k2 = await ag_k2.connect("chat_skip")
    assert sid_k2 == sid_k1
    assert ("session/set_mode", {"sessionId": sid_k1, "modeId": "ask"}) not in skip_rpcs
    assert ("session/set_config_option", {"sessionId": sid_k1, "configId": "mode", "value": "ask"}) in skip_rpcs
    await ag_k2.close()


@pytest.mark.asyncio
async def test_r18_confirmation_sources_concurrent_update_during_downgrade_and_shorthand_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R18 P1-1~P1-3 回归：select_model/他通道回显/被动通知均不得豁免降级、降级等待期新漂移必重核、冲突与简写 full_access 双记录持久化。"""
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    # 1. R18 P1-1(a): 恢复响应省略 configOptions，而 select_model() 返回的 configOptions 附带旧 ask，
    # 绝不能因此豁免已登记的 config:mode 降级核验。
    sm_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _SelectModelStaleEchoConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-sm-1",
                    "configOptions": [
                        {
                            "id": "mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }
            return {"sessionId": session_id}

        async def select_model(self, *args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
            return {
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ]
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            sm_rpcs.append((method, dict(params)))
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _SelectModelStaleEchoConn)
    root_sm = tmp_path / "r18_select_model_echo"
    svc_sm1 = _make_service(
        root_sm, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_sm1 = AcpAgent(svc_sm1)
    await ag_sm1.load()
    svc_sm1.agent = ag_sm1
    sid_sm1 = await ag_sm1.connect("chat_sm")
    await ag_sm1.close()

    sm_rpcs.clear()
    svc_sm2 = _make_service(
        root_sm,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_sm2 = AcpAgent(svc_sm2)
    await ag_sm2.load()
    svc_sm2.agent = ag_sm2
    sid_sm2 = await ag_sm2.connect("chat_sm")
    assert sid_sm2 == sid_sm1
    assert ("session/set_config_option", {"sessionId": sid_sm1, "configId": "mode", "value": "ask"}) in sm_rpcs
    await ag_sm2.close()

    # 2. R18 P1-1(b): 两条通道都待降级，步骤 1 切配置通道时回执顺带回显 modes=ask，
    # 绝不能跳过主模式自身的 session/set_mode(ask) 主动降级。
    echo_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _CrossChannelEchoConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                return {
                    "sessionId": "sid-echo-1",
                    "modes": {
                        "currentModeId": "full_access",
                        "availableModes": [{"id": "ask"}, {"id": "full_access"}],
                    },
                    "configOptions": [
                        {
                            "id": "mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }
            return {
                "sessionId": session_id,
                "modes": {"availableModes": [{"id": "ask"}, {"id": "full_access"}]},
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            echo_rpcs.append((method, dict(params)))
            if method == "session/set_config_option" and params.get("value") == "ask":
                return {
                    "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "full_access"}]},
                    "configOptions": [
                        {
                            "id": "mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _CrossChannelEchoConn)
    root_echo = tmp_path / "r18_cross_echo"
    svc_ec1 = _make_service(
        root_echo, monkeypatch, AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto")
    )
    ag_ec1 = AcpAgent(svc_ec1)
    await ag_ec1.load()
    svc_ec1.agent = ag_ec1
    sid_ec1 = await ag_ec1.connect("chat_echo")
    await ag_ec1.close()

    echo_rpcs.clear()
    svc_ec2 = _make_service(
        root_echo,
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_ec2 = AcpAgent(svc_ec2)
    await ag_ec2.load()
    svc_ec2.agent = ag_ec2
    sid_ec2 = await ag_ec2.connect("chat_echo")
    assert sid_ec2 == sid_ec1
    assert ("session/set_mode", {"sessionId": sid_ec1, "modeId": "ask"}) in echo_rpcs
    assert ("session/set_config_option", {"sessionId": sid_ec1, "configId": "mode", "value": "ask"}) in echo_rpcs
    await ag_ec2.close()

    # 3. R18 P1-1(c) + P1-2:
    #    - 已打开会话经历被动 auto -> 被动 ask 后，复连仍必须主动发出 set_mode(ask) 确认，不能用被动快照免检清标；
    #    - 等待该 set_mode(ask) RPC 期间，_update() 并发推送新的 config:mode=auto，本轮返回前必须发现并降级该新通道！
    conc_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    mode_rpc_entered = asyncio.Event()
    allow_mode_rpc_finish = asyncio.Event()

    class _ConcurrentDriftDuringExitConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-conc-1",
                "modes": {
                    "currentModeId": "ask",
                    "availableModes": [{"id": "ask"}, {"id": "auto"}],
                },
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            conc_rpcs.append((method, dict(params)))
            if method == "session/set_mode" and params.get("modeId") == "ask":
                mode_rpc_entered.set()
                await allow_mode_rpc_finish.wait()
                return {}
            if method == "session/set_config_option":
                return {
                    "configOptions": [
                        {
                            "id": "mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": str(params["value"]),
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ]
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ConcurrentDriftDuringExitConn)
    svc_cc = _make_service(
        tmp_path / "r18_conc_drift",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_cc = AcpAgent(svc_cc)
    await ag_cc.load()
    svc_cc.agent = ag_cc
    sid_cc = await ag_cc.connect("chat_cc")
    await ag_cc._update(
        {"sessionId": sid_cc, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"}}
    )
    await ag_cc._update(
        {"sessionId": sid_cc, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"}}
    )
    connect_task = asyncio.create_task(ag_cc.connect("chat_cc"))
    await asyncio.wait_for(mode_rpc_entered.wait(), timeout=2.0)
    await ag_cc._update(
        {
            "sessionId": sid_cc,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "auto",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            },
        }
    )
    allow_mode_rpc_finish.set()
    sid_cc2 = await asyncio.wait_for(connect_task, timeout=2.0)
    assert sid_cc2 == sid_cc
    assert ("session/set_mode", {"sessionId": sid_cc, "modeId": "ask"}) in conc_rpcs
    assert ("session/set_config_option", {"sessionId": sid_cc, "configId": "mode", "value": "ask"}) in conc_rpcs
    assert "auto_mode_negotiated" not in ag_cc._session_record("chat_cc")
    await ag_cc.close()

    # 4. R18 P1-3: 配置协商回执同时出现主模式冲突（modes=ask + 顶层 currentModeId=plan）与简写 currentValue=full_access，
    # 必须同时持久化主模式与配置通道两条待核验记录！
    class _ConflictAndShorthandConn(_GovernanceFakeACPConnection):
        capabilities = {
            "mcpCapabilities": {"http": True},
            "sessionCapabilities": {"resume": {}, "close": {}},
        }

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-cs-1",
                "configOptions": [
                    {
                        "id": "mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_config_option" and params.get("value") == "auto":
                return {
                    "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "plan"}]},
                    "currentModeId": "plan",
                    "currentValue": "full_access",
                }
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ConflictAndShorthandConn)
    svc_cs = _make_service(
        tmp_path / "r18_conflict_shorthand",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_cs = AcpAgent(svc_cs)
    await ag_cs.load()
    svc_cs.agent = ag_cs
    await ag_cs.connect("chat_cs")
    cs_channels = ag_cs._session_record("chat_cs").get("auto_mode_negotiated", {}).get("channels", [])
    assert any(c.get("kind") == "mode" and c.get("uncertain") is True for c in cs_channels)
    assert any(
        c.get("kind") == "config" and c.get("id") == "mode" and c.get("value") == "full_access" for c in cs_channels
    )
    await ag_cs.close()


@pytest.mark.asyncio
async def test_r19_non_target_echo_channel_rev_load_save_recheck_and_negotiating_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R19 P1-1~P1-4 回归：非目标回显不抹除新观察宽松通道、同通道更新序号防旧确认覆盖、load 连续/落盘后复核与超限弃用、resume/new 协商期通知暂存。"""
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    # 1a. R19 P1-1(a): 无历史标记的新建会话，session/new 报告 approval_mode=auto，
    # 随后 select_model() 返回的 configOptions 省略该项或回显为 ask，均不得抹除待降级状态。
    for model_cfg_opts in (
        [{"id": "model", "category": "model", "type": "select", "currentValue": "gpt-5", "options": []}],
        [
            {"id": "model", "category": "model", "type": "select", "currentValue": "gpt-5", "options": []},
            {
                "id": "approval_mode",
                "category": "mode",
                "type": "select",
                "currentValue": "ask",
                "options": [{"value": "ask"}, {"value": "auto"}],
            },
        ],
    ):
        sm_rpcs: List[Tuple[str, Dict[str, Any]]] = []

        class _ModelWipeConn(_GovernanceFakeACPConnection):
            capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
            _cfg_opts = model_cfg_opts
            _rpcs = sm_rpcs

            async def open_session(
                self,
                cwd: str,
                mount: Dict[str, Any],
                session_id: Optional[str],
                timeout: float,
                *,
                resume_method: str = "resume",
            ) -> Dict[str, Any]:
                return {
                    "sessionId": session_id or "sid-mw-1",
                    "configOptions": [
                        {
                            "id": "approval_mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "auto",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }

            async def select_model(self, cfg: Any, session: Any, sid: str) -> Any:
                return {"configOptions": [dict(item) for item in self._cfg_opts]}

            async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
                self._rpcs.append((method, dict(params)))
                return {}

        monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ModelWipeConn)
        svc_mw = _make_service(
            tmp_path / f"r19_mw_{len(model_cfg_opts)}",
            monkeypatch,
            AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
        )
        ag_mw = AcpAgent(svc_mw)
        await ag_mw.load()
        svc_mw.agent = ag_mw
        sid_mw = await ag_mw.connect("chat_mw")
        assert (
            "session/set_config_option",
            {"sessionId": sid_mw, "configId": "approval_mode", "value": "ask"},
        ) in sm_rpcs
        assert "auto_mode_negotiated" not in ag_mw._session_record("chat_mw")
        await ag_mw.close()

    # 1b. R19 P1-1(b): 无历史标记的双通道新会话，set_mode(ask) 回执附带 configOptions 回显 approval_mode=ask 或省略该项，
    # 仍必须显式对 approval_mode 发送 set_config_option(ask)。
    for step1_cfg_opts in (
        [],
        [
            {
                "id": "approval_mode",
                "category": "mode",
                "type": "select",
                "currentValue": "ask",
                "options": [{"value": "ask"}, {"value": "auto"}],
            }
        ],
    ):
        dual_rpcs: List[Tuple[str, Dict[str, Any]]] = []

        class _StepEchoWipeConn(_GovernanceFakeACPConnection):
            capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
            _step1_opts = step1_cfg_opts
            _rpcs = dual_rpcs

            async def open_session(
                self,
                cwd: str,
                mount: Dict[str, Any],
                session_id: Optional[str],
                timeout: float,
                *,
                resume_method: str = "resume",
            ) -> Dict[str, Any]:
                return {
                    "sessionId": session_id or "sid-sew-1",
                    "modes": {"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                    "configOptions": [
                        {
                            "id": "approval_mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "auto",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }

            async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
                self._rpcs.append((method, dict(params)))
                if method == "session/set_mode":
                    return {
                        "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                        "configOptions": [dict(item) for item in self._step1_opts],
                    }
                return {}

        monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _StepEchoWipeConn)
        svc_sew = _make_service(
            tmp_path / f"r19_sew_{len(step1_cfg_opts)}",
            monkeypatch,
            AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
        )
        ag_sew = AcpAgent(svc_sew)
        await ag_sew.load()
        svc_sew.agent = ag_sew
        sid_sew = await ag_sew.connect("chat_sew")
        assert ("session/set_mode", {"sessionId": sid_sew, "modeId": "ask"}) in dual_rpcs
        assert (
            "session/set_config_option",
            {"sessionId": sid_sew, "configId": "approval_mode", "value": "ask"},
        ) in dual_rpcs
        await ag_sew.close()

    # 2. R19 P1-2: 已打开会话双通道降级时，通道 1 (mode) 确认后，在等待通道 2 (approval_mode) 期间
    # 通道 1 再次经 current_mode_update 漂移回 auto；旧确认绝不能写回 mode=ask 或清掉新标记，必须继续发第二次 set_mode(ask)。
    rev_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    cfg_rpc_entered = asyncio.Event()
    allow_cfg_rpc_finish = asyncio.Event()

    class _SameChannelReDriftConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-redrift-1",
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                "configOptions": [
                    {
                        "id": "approval_mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            rev_rpcs.append((method, dict(params)))
            if method == "session/set_config_option" and params.get("configId") == "approval_mode":
                cfg_rpc_entered.set()
                await allow_cfg_rpc_finish.wait()
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _SameChannelReDriftConn)
    svc_rd = _make_service(
        tmp_path / "r19_redrift",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_rd = AcpAgent(svc_rd)
    await ag_rd.load()
    svc_rd.agent = ag_rd
    sid_rd = await ag_rd.connect("chat_rd")
    await ag_rd._update(
        {"sessionId": sid_rd, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"}}
    )
    await ag_rd._update(
        {
            "sessionId": sid_rd,
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [
                    {
                        "id": "approval_mode",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "auto",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            },
        }
    )
    rd_task = asyncio.create_task(ag_rd.connect("chat_rd"))
    await asyncio.wait_for(cfg_rpc_entered.wait(), timeout=2.0)
    # 通道 1 刚确认完 ask，此时通道 2 在途，推送通道 1 再次进入 auto！
    await ag_rd._update(
        {"sessionId": sid_rd, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"}}
    )
    allow_cfg_rpc_finish.set()
    sid_rd2 = await asyncio.wait_for(rd_task, timeout=2.0)
    assert sid_rd2 == sid_rd
    set_mode_calls = [p for m, p in rev_rpcs if m == "session/set_mode" and p.get("modeId") == "ask"]
    assert len(set_mode_calls) == 2
    assert ("session/set_config_option", {"sessionId": sid_rd, "configId": "approval_mode", "value": "ask"}) in rev_rpcs
    assert "auto_mode_negotiated" not in ag_rd._session_record("chat_rd")
    assert ag_rd._session_mode_snapshot("chat_rd")["modes"]["currentModeId"] == "ask"
    await ag_rd.close()

    # 3a. R19 P1-3(a): session/load 补充降级期间又并发登记新通道，以及最终 save() 期间到达的新漂移，均必须循环复核收口。
    load_chain_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _LoadChainDriftConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "loadSession": True, "sessionCapabilities": {"close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-lchain-1",
                "modes": {"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                "configOptions": [
                    {
                        "id": "cfg_a",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    },
                    {
                        "id": "cfg_b",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "ask",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    },
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            load_chain_rpcs.append((method, dict(params)))
            sid_cur = str(params.get("sessionId") or "")
            if method == "session/set_mode" and params.get("modeId") == "ask" and len(load_chain_rpcs) == 1:
                # 第 1 轮期间推送 cfg_a=auto
                await self.update(
                    {
                        "sessionId": sid_cur,
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "cfg_a", "currentValue": "auto"}],
                        },
                    }
                )
            elif method == "session/set_config_option" and params.get("configId") == "cfg_a":
                # 第 2 轮（补充降级）期间再推送 cfg_b=auto
                await self.update(
                    {
                        "sessionId": sid_cur,
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "cfg_b", "currentValue": "auto"}],
                        },
                    }
                )
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _LoadChainDriftConn)
    svc_lc = _make_service(
        tmp_path / "r19_load_chain",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_lc = AcpAgent(svc_lc)
    await ag_lc.load()
    svc_lc.agent = ag_lc
    ag_lc.backend_state.setdefault("sessions", {})["chat_lc"] = {"session_id": "sid-lchain-1"}

    # 同时在首次 save() 期间注入一次 mode=auto 漂移，验证落盘后复核立即拉回。
    orig_save = ag_lc.save
    injected_during_save = False

    async def _save_with_drift() -> None:
        nonlocal injected_during_save
        await orig_save()
        if not injected_during_save and ag_lc._open_sessions.get("chat_lc") == "sid-lchain-1":
            injected_during_save = True
            await ag_lc._update(
                {
                    "sessionId": "sid-lchain-1",
                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                }
            )

    monkeypatch.setattr(ag_lc, "save", _save_with_drift)
    sid_lc = await ag_lc.connect("chat_lc")
    assert sid_lc == "sid-lchain-1"
    assert len([p for m, p in load_chain_rpcs if m == "session/set_mode" and p.get("modeId") == "ask"]) == 2
    assert (
        "session/set_config_option",
        {"sessionId": "sid-lchain-1", "configId": "cfg_a", "value": "ask"},
    ) in load_chain_rpcs
    assert (
        "session/set_config_option",
        {"sessionId": "sid-lchain-1", "configId": "cfg_b", "value": "ask"},
    ) in load_chain_rpcs
    assert "auto_mode_negotiated" not in ag_lc._session_record("chat_lc")
    await ag_lc.close()

    # 3b. R19 P1-3(b): session/load 每次降级期间都持续回推宽松状态超过轮数上限，必须弃用旧 SID 并新建干净会话。
    cap_new_counter = 0

    class _LoadEndlessDriftConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "loadSession": True, "sessionCapabilities": {"close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            nonlocal cap_new_counter
            if session_id is None:
                cap_new_counter += 1
                return {
                    "sessionId": f"sid-fresh-{cap_new_counter}",
                    "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                }
            return {
                "sessionId": session_id,
                "modes": {"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                "configOptions": [
                    {
                        "id": "cfg_flip",
                        "category": "mode",
                        "type": "select",
                        "currentValue": "auto",
                        "options": [{"value": "ask"}, {"value": "auto"}],
                    }
                ],
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if params.get("sessionId") == "sid-endless-old" and method == "session/set_config_option":
                # 每次确认 cfg_flip 时又把 mode 推回 auto，永远无法收敛
                await self.update(
                    {
                        "sessionId": "sid-endless-old",
                        "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                    }
                )
            elif params.get("sessionId") == "sid-endless-old" and method == "session/set_mode":
                await self.update(
                    {
                        "sessionId": "sid-endless-old",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "cfg_flip", "currentValue": "auto"}],
                        },
                    }
                )
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _LoadEndlessDriftConn)
    svc_le = _make_service(
        tmp_path / "r19_load_endless",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_le = AcpAgent(svc_le)
    await ag_le.load()
    svc_le.agent = ag_le
    ag_le.backend_state.setdefault("sessions", {})["chat_le"] = {"session_id": "sid-endless-old"}
    sid_le = await ag_le.connect("chat_le")
    assert sid_le == "sid-fresh-1"
    assert "sid-endless-old" not in ag_le._negotiating_sessions
    await ag_le.close()

    # 4. R19 P1-4: session/resume 与 session/new 协商期间（含 open_session 内及 select_model 内）
    # 收到的权限状态通知均不得被 _update() 丢弃；且协商失败时必须清理暂存状态。
    neg_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    reject_new_downgrade = False

    class _NegotiatingUpdateConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            if session_id is None:
                # 模拟 session/new 在返回 sessionId 前就抢先发出一条 current_mode_update(auto)
                new_sid = "sid-new-preopen" if not reject_new_downgrade else "sid-new-reject"
                await self.update(
                    {
                        "sessionId": new_sid,
                        "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                    }
                )
                return {
                    "sessionId": new_sid,
                    "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                    "configOptions": [
                        {
                            "id": "approval_mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "ask",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        }
                    ],
                }
            return {
                "sessionId": session_id,
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

        async def select_model(self, cfg: Any, session: Any, sid: str) -> Any:
            if sid == "sid-resume-neg":
                # session/resume 协商期间推送 mode=auto
                await self.update(
                    {"sessionId": sid, "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"}}
                )
            elif sid in {"sid-new-preopen", "sid-new-reject"}:
                # session/new 协商期间推送 approval_mode=auto
                await self.update(
                    {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "approval_mode", "currentValue": "auto"}],
                        },
                    }
                )
            return None

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            neg_rpcs.append((method, dict(params)))
            if reject_new_downgrade and method in {"session/set_mode", "session/set_config_option"}:
                raise ACPRequestError({"code": -32000, "message": "refused"})
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _NegotiatingUpdateConn)
    svc_ng = _make_service(
        tmp_path / "r19_neg_updates",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_ng = AcpAgent(svc_ng)
    await ag_ng.load()
    svc_ng.agent = ag_ng

    # 4a. session/resume 在 select_model 期间收到 mode=auto -> 必须被捕获并降级
    ag_ng.backend_state.setdefault("sessions", {})["chat_res"] = {"session_id": "sid-resume-neg"}
    sid_res = await ag_ng.connect("chat_res")
    assert sid_res == "sid-resume-neg"
    assert ("session/set_mode", {"sessionId": "sid-resume-neg", "modeId": "ask"}) in neg_rpcs
    assert not ag_ng._negotiating_sessions

    # 4b. session/new 在 open_session 期间收到 mode=auto 且 select_model 期间收到 approval_mode=auto -> 双通道均被捕获并降级
    sid_new = await ag_ng.connect("chat_new_ok")
    assert sid_new == "sid-new-preopen"
    assert ("session/set_mode", {"sessionId": "sid-new-preopen", "modeId": "ask"}) in neg_rpcs
    assert (
        "session/set_config_option",
        {"sessionId": "sid-new-preopen", "configId": "approval_mode", "value": "ask"},
    ) in neg_rpcs
    assert not ag_ng._negotiating_sessions
    assert not ag_ng._unclaimed_mode_updates

    # 4c. session/new 协商降级失败 -> 必须抛出 ValueError 并清理协商暂存与未绑定映射
    reject_new_downgrade = True
    with pytest.raises(ValueError, match="auto/宽松模式"):
        await ag_ng.connect("chat_new_fail")
    assert "sid-new-reject" not in ag_ng._negotiating_sessions
    assert "sid-new-reject" not in ag_ng._session_to_scope
    assert not ag_ng._unclaimed_mode_updates
    await ag_ng.close()


@pytest.mark.asyncio
async def test_r20_wire_order_unclaimed_compaction_discovered_channel_meta_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R20 P1-1~P1-4 回归：传输层接收序防旧回执覆盖紧随其后的 auto 通知、session/new 按通道压缩暂存与溢出拒连、新发现通道元数据共享与版本错配保留、异常与 save() 失败回滚。"""
    from src.agent.acp import ACPConnection

    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    # 1. R20 P1-1: 真实 ACPConnection._read_loop() 连续读取 set_mode(ask) 回执与紧随其后的 auto 通知（两帧同批到达，
    # 在调用协程恢复前 _read_loop 已先执行完 auto 的 _update()）；必须靠传输层接收序识别回执已过期并发出第二次 set_mode(ask)。
    svc_w = _make_service(
        tmp_path / "r20_wire_order",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_w = AcpAgent(svc_w)
    await ag_w.load()
    svc_w.agent = ag_w

    reader = asyncio.StreamReader()
    sent_requests: List[Dict[str, Any]] = []
    set_mode_count = 0

    class _FakeStdin:
        def write(self, data: bytes) -> None:
            nonlocal set_mode_count
            msg = json.loads(data.decode("utf-8"))
            sent_requests.append(msg)
            req_id = msg.get("id")
            if msg.get("method") == "session/set_mode":
                set_mode_count += 1
                if set_mode_count == 1:
                    # 在同一批字节流中紧挨着写入 set_mode(ask) 回执和随后立刻漂移回 auto 的通知！
                    batch = (
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"modes": {"currentModeId": "ask"}}})
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-wire-1",
                                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                    reader.feed_data(batch)
                else:
                    reply = (
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"modes": {"currentModeId": "ask"}}})
                        + "\n"
                    ).encode("utf-8")
                    reader.feed_data(reply)

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    real_conn = ACPConnection(ag_w._update)
    real_conn.stdout = reader
    real_conn.stdin = _FakeStdin()  # type: ignore[assignment]
    real_conn.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    real_conn._reader = asyncio.create_task(real_conn._read_loop())

    ag_w.connection = real_conn
    ag_w._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_w._remote_cwd = str(svc_w.workspace)
    ag_w.capabilities = dict(real_conn.capabilities)
    ag_w._open_sessions["chat_wire"] = "sid-wire-1"
    ag_w._session_to_scope["sid-wire-1"] = "chat_wire"
    ag_w._record_raw_mode_state(
        "chat_wire",
        modes={"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
    )
    ag_w._sync_tracked_auto_marker("chat_wire")

    sid_wire = await ag_w.connect("chat_wire")
    assert sid_wire == "sid-wire-1"
    assert set_mode_count == 2
    assert ag_w._session_mode_snapshot("chat_wire")["modes"]["currentModeId"] == "ask"
    assert "auto_mode_negotiated" not in ag_w._session_record("chat_wire")
    reader.feed_eof()
    real_conn._reader.cancel()
    await asyncio.gather(real_conn._reader, return_exceptions=True)
    ag_w.connection = None
    await ag_w.close()

    # 2a. R20 P1-2(a): session/new 期间先收到 64 条 ask 通知，第 65 条为 auto，且建连响应仅返回 sessionId；
    # 按通道压缩暂存绝不能丢弃第 65 条 auto，必须触发降级（无可用受控选项时 fail-closed 拒连，有选项时降级为 ask）。
    unclaimed_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _Burst65UnclaimedConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            for _ in range(64):
                await self.update(
                    {
                        "sessionId": "sid-burst-65",
                        "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"},
                    }
                )
            # 第 65 条切为 auto！
            await self.update(
                {
                    "sessionId": "sid-burst-65",
                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                }
            )
            return {
                "sessionId": "sid-burst-65",
                "modes": {"availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            unclaimed_rpcs.append((method, dict(params)))
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _Burst65UnclaimedConn)
    svc_b65 = _make_service(
        tmp_path / "r20_burst65",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_b65 = AcpAgent(svc_b65)
    await ag_b65.load()
    svc_b65.agent = ag_b65
    sid_b65 = await ag_b65.connect("chat_b65")
    assert sid_b65 == "sid-burst-65"
    assert ("session/set_mode", {"sessionId": "sid-burst-65", "modeId": "ask"}) in unclaimed_rpcs
    await ag_b65.close()

    # 2b. R20 P1-2(b): session/new 期间超出未归属 SID 上限（>32 个不同 SID）导致暂存溢出，受控模式下必须 fail-closed 弃用本次建连。
    class _OverflowUnclaimedConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            for idx in range(35):
                await self.update(
                    {
                        "sessionId": f"sid-noise-{idx}",
                        "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"},
                    }
                )
            return {"sessionId": "sid-overflow-target"}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _OverflowUnclaimedConn)
    svc_ov = _make_service(
        tmp_path / "r20_overflow",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_ov = AcpAgent(svc_ov)
    await ag_ov.load()
    svc_ov.agent = ag_ov
    with pytest.raises(ValueError, match="暂存溢出"):
        await ag_ov.connect("chat_ov")
    assert not ag_ov._unclaimed_mode_updates
    assert not ag_ov._negotiating_sessions
    assert ag_ov._unclaimed_sid_overflowed is False
    await ag_ov.close()

    # 3. R20 P1-3: set_mode 回执首次暴露带 category=mode 的 approval_mode=auto，
    # 该通道确认后在等待另一通道 cfg_b 期间收到仅含 id/currentValue 的 approval_mode=auto 通知；
    # 跨轮必须保留 approval_mode 的分类/选项与待核验状态，在下一轮再次发出 set_config_option(approval_mode, ask)。
    disc_rpcs: List[Tuple[str, Dict[str, Any]]] = []
    cfg_b_step_entered = asyncio.Event()
    allow_cfg_b_finish = asyncio.Event()

    class _OrderedDiscoveredDriftConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-disc-ord-1",
                "modes": {"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            disc_rpcs.append((method, dict(params)))
            if method == "session/set_mode":
                # set_mode 回执首次暴露 approval_mode（排在前）与 cfg_b（排在后）两个带 category=mode 的宽松通道
                return {
                    "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
                    "configOptions": [
                        {
                            "id": "approval_mode",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "auto",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        },
                        {
                            "id": "cfg_b",
                            "category": "mode",
                            "type": "select",
                            "currentValue": "auto",
                            "options": [{"value": "ask"}, {"value": "auto"}],
                        },
                    ],
                }
            if method == "session/set_config_option" and params.get("configId") == "cfg_b":
                cfg_b_step_entered.set()
                await allow_cfg_b_finish.wait()
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _OrderedDiscoveredDriftConn)
    svc_disc = _make_service(
        tmp_path / "r20_disc_meta",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_disc = AcpAgent(svc_disc)
    await ag_disc.load()
    svc_disc.agent = ag_disc
    disc_task = asyncio.create_task(ag_disc.connect("chat_disc"))
    await asyncio.wait_for(cfg_b_step_entered.wait(), timeout=2.0)
    # 仅携带 id 与 currentValue（不带 category 和 options）推送 approval_mode=auto！
    await ag_disc._update(
        {
            "sessionId": "sid-disc-ord-1",
            "update": {
                "sessionUpdate": "config_option_update",
                "configOptions": [{"id": "approval_mode", "currentValue": "auto"}],
            },
        }
    )
    allow_cfg_b_finish.set()
    sid_disc = await asyncio.wait_for(disc_task, timeout=2.0)
    assert sid_disc == "sid-disc-ord-1"
    approval_calls = [
        p for m, p in disc_rpcs if m == "session/set_config_option" and p.get("configId") == "approval_mode"
    ]
    assert len(approval_calls) == 2
    assert "auto_mode_negotiated" not in ag_disc._session_record("chat_disc")
    disc_opts = {
        opt["id"]: opt["currentValue"]
        for opt in ag_disc._session_mode_snapshot("chat_disc").get("configOptions", [])
        if isinstance(opt, dict) and "id" in opt
    }
    assert disc_opts.get("approval_mode") == "ask"
    await ag_disc.close()

    # 4a. R20 P1-4(a): 有兄弟活跃会话时，session/resume 返回 null 必须抛出 ValueError 并清理协商暂存，不能残留 _negotiating_sessions。
    # 4b. R20 P1-4(b): 首次 save() 抛出 OSError 时，必须彻底回滚已发布的 _open_sessions / _session_to_scope / entry，
    # 下次 connect() 绝不能直接返回未落盘的 SID，必须重新走建连与落盘流程。
    open_calls_rb: List[Optional[str]] = []

    class _NullResumeAndRollbackConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Any:
            open_calls_rb.append(session_id)
            if session_id == "sid-null-resume":
                return None
            return {
                "sessionId": session_id or f"sid-rb-{len(open_calls_rb)}",
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _NullResumeAndRollbackConn)
    svc_rb = _make_service(
        tmp_path / "r20_rollback",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_rb = AcpAgent(svc_rb)
    await ag_rb.load()
    svc_rb.agent = ag_rb
    # 先建一个健康兄弟会话，确保后续异常不会触发整条连接回收。
    sibling_sid = await ag_rb.connect("chat_sibling")
    assert sibling_sid

    # 4a: resume 返回 None
    ag_rb.backend_state.setdefault("sessions", {})["chat_null"] = {"session_id": "sid-null-resume"}
    with pytest.raises(ValueError, match="格式无效"):
        await ag_rb.connect("chat_null")
    assert "sid-null-resume" not in ag_rb._negotiating_sessions
    assert "chat_null" not in ag_rb._open_sessions

    # 4b: 首次 save() 抛出 OSError
    orig_save_rb = ag_rb.save
    fail_save_once = True
    save_success_count = 0

    async def _flaky_save() -> None:
        nonlocal fail_save_once, save_success_count
        if fail_save_once:
            fail_save_once = False
            raise OSError("simulated disk full")
        await orig_save_rb()
        save_success_count += 1

    monkeypatch.setattr(ag_rb, "save", _flaky_save)
    with pytest.raises(OSError, match="disk full"):
        await ag_rb.connect("chat_save_fail")
    # 回滚后不得残留打开态映射或未落盘的 session_id！
    assert "chat_save_fail" not in ag_rb._open_sessions
    assert all(sc != "chat_save_fail" for sc in ag_rb._session_to_scope.values())
    assert "session_id" not in ag_rb._session_record("chat_save_fail")
    # 再次 connect 必须重新建连并成功落盘！
    sid_recovered = await ag_rb.connect("chat_save_fail")
    assert sid_recovered
    assert save_success_count == 1
    assert ag_rb._open_sessions["chat_save_fail"] == sid_recovered
    assert ag_rb._session_record("chat_save_fail").get("session_id") == sid_recovered

    # 4c: 首次 save() 成功后，落盘后复核期间抛出异常：必须将回滚后的 state.json 写回磁盘，
    # 不得在磁盘残留未通过复核的新 session_id；且旧会话若在首次 save() 期间发生漂移，回滚后磁盘必须保留漂移标记。
    async def _boom_post_save(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("post-save check failed")

    monkeypatch.setattr(ag_rb, "_ensure_open_session_supervised_locked", _boom_post_save)
    with pytest.raises(RuntimeError, match="post-save check failed"):
        await ag_rb.connect("chat_post_save_boom")
    assert "chat_post_save_boom" not in ag_rb._open_sessions
    disk_after_new_boom = json.loads((ag_rb.history.root / "state.json").read_text(encoding="utf-8"))
    disk_sessions = disk_after_new_boom["backends"][ag_rb.state_key]["backend_state"].get("sessions", {})
    assert "session_id" not in disk_sessions.get("chat_post_save_boom", {})

    # 4d: 并发 open_session_with_seq 各自返回独立的传输层接收序，互不串写。
    r_seq = asyncio.StreamReader()

    class _SeqStdin:
        def write(self, data: bytes) -> None:
            msg = json.loads(data.decode("utf-8"))
            rid = msg["id"]
            if rid == 2:
                # 第 2 个请求先返回（msg_seq=1），再让第 1 个请求迟到返回（msg_seq=2）
                r_seq.feed_data(
                    (
                        json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "sid-b"}})
                        + "\n"
                        + json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"sessionId": "sid-a"}})
                        + "\n"
                    ).encode("utf-8")
                )

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    async def _noop_upd(_params: Dict[str, Any]) -> None:
        return None

    seq_conn = ACPConnection(_noop_upd)
    seq_conn.stdout = r_seq
    seq_conn.stdin = _SeqStdin()  # type: ignore[assignment]
    seq_conn._reader = asyncio.create_task(seq_conn._read_loop())
    t1 = asyncio.create_task(
        seq_conn.open_session_with_seq("/tmp", {"type": "http", "url": "http://127.0.0.1:1"}, None, 2.0)
    )
    t2 = asyncio.create_task(
        seq_conn.open_session_with_seq("/tmp", {"type": "http", "url": "http://127.0.0.1:1"}, None, 2.0)
    )
    (res1, seq1), (res2, seq2) = await asyncio.gather(t1, t2)
    assert res1["sessionId"] == "sid-a" and seq1 == 2
    assert res2["sessionId"] == "sid-b" and seq2 == 1
    r_seq.feed_eof()
    seq_conn._reader.cancel()
    await asyncio.gather(seq_conn._reader, return_exceptions=True)
    await ag_rb.close()


@pytest.mark.asyncio
async def test_r22_manual_wire_seq_save_cancel_reconnect_seq_and_tracker_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R22 P1-1~P1-4 回归：WebUI 手动切模式/配置按接收序防旧回执覆盖、首次写盘取消与复核拒连写盘失败后磁盘回滚、重连清旧接收序、压缩回放不丢 WebUI 配置项。"""
    import threading

    from src.agent.acp import ACPConnection

    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    # 1. R22 P1-1: 真实 ACPConnection._read_loop() 下，set_session_mode(ask) 与 set_session_config(approval_mode, ask)
    # 收到 ask 回执后同批紧跟 auto 通知，绝不能用旧回执覆盖本地 auto 或清标，后续 connect() 必须再次降级。
    svc_m = _make_service(
        tmp_path / "r22_manual_wire",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_m = AcpAgent(svc_m)
    await ag_m.load()
    svc_m.agent = ag_m

    reader_m = asyncio.StreamReader()
    manual_set_mode_calls = 0
    manual_set_cfg_calls = 0

    class _ManualWireStdin:
        def write(self, data: bytes) -> None:
            nonlocal manual_set_mode_calls, manual_set_cfg_calls
            msg = json.loads(data.decode("utf-8"))
            rid = msg["id"]
            if msg.get("method") == "session/set_mode":
                manual_set_mode_calls += 1
                if manual_set_mode_calls == 1:
                    # 首次由 WebUI set_session_mode 发出：回执 ask 后紧跟 auto 通知
                    batch = (
                        json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"modes": {"currentModeId": "ask"}}})
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-man-1",
                                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                    reader_m.feed_data(batch)
                else:
                    reader_m.feed_data(
                        (
                            json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"modes": {"currentModeId": "ask"}}})
                            + "\n"
                        ).encode("utf-8")
                    )
            elif msg.get("method") == "session/set_config_option":
                manual_set_cfg_calls += 1
                if manual_set_cfg_calls == 1:
                    # 首次由 WebUI set_session_config 发出：回执 ask 后紧跟 approval_mode=auto 通知
                    batch = (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "configOptions": [
                                        {
                                            "id": "approval_mode",
                                            "category": "mode",
                                            "type": "select",
                                            "currentValue": "ask",
                                            "options": [{"value": "ask"}, {"value": "auto"}],
                                        }
                                    ]
                                },
                            }
                        )
                        + "\n"
                        + json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "method": "session/update",
                                "params": {
                                    "sessionId": "sid-man-1",
                                    "update": {
                                        "sessionUpdate": "config_option_update",
                                        "configOptions": [
                                            {
                                                "id": "approval_mode",
                                                "category": "mode",
                                                "type": "select",
                                                "currentValue": "auto",
                                                "options": [{"value": "ask"}, {"value": "auto"}],
                                            }
                                        ],
                                    },
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                    reader_m.feed_data(batch)
                else:
                    reader_m.feed_data(
                        (
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": rid,
                                    "result": {
                                        "configOptions": [
                                            {
                                                "id": "approval_mode",
                                                "category": "mode",
                                                "type": "select",
                                                "currentValue": "ask",
                                                "options": [{"value": "ask"}, {"value": "auto"}],
                                            }
                                        ]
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

    conn_m = ACPConnection(ag_m._update)
    conn_m.stdout = reader_m
    conn_m.stdin = _ManualWireStdin()  # type: ignore[assignment]
    conn_m.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn_m._reader = asyncio.create_task(conn_m._read_loop())
    ag_m.connection = conn_m
    ag_m._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_m._remote_cwd = str(svc_m.workspace)
    ag_m.capabilities = dict(conn_m.capabilities)
    ag_m._open_sessions["chat_man"] = "sid-man-1"
    ag_m._session_to_scope["sid-man-1"] = "chat_man"
    ag_m._record_raw_mode_state(
        "chat_man",
        modes={"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
        config_options=[
            {
                "id": "approval_mode",
                "category": "mode",
                "type": "select",
                "currentValue": "auto",
                "options": [{"value": "ask"}, {"value": "auto"}],
            }
        ],
    )
    ag_m._sync_tracked_auto_marker("chat_man")

    res_mode = await ag_m.set_session_mode("chat_man", "ask")
    assert res_mode["mode_id"] == "auto"
    assert ag_m._session_mode_snapshot("chat_man")["modes"]["currentModeId"] == "auto"
    assert "auto_mode_negotiated" in ag_m._session_record("chat_man")

    await ag_m.set_session_config("chat_man", "approval_mode", "ask")
    snap_after_cfg = ag_m._session_mode_snapshot("chat_man")
    assert snap_after_cfg["configOptions"][0]["currentValue"] == "auto"
    assert "auto_mode_negotiated" in ag_m._session_record("chat_man")

    # 下一次 connect() 必须对两个通道再次降级
    sid_m = await ag_m.connect("chat_man")
    assert sid_m == "sid-man-1"
    assert manual_set_mode_calls == 2
    assert manual_set_cfg_calls == 2
    assert "auto_mode_negotiated" not in ag_m._session_record("chat_man")
    reader_m.feed_eof()
    conn_m._reader.cancel()
    await asyncio.gather(conn_m._reader, return_exceptions=True)
    ag_m.connection = None
    await ag_m.close()

    # 2a. R22 P1-2(a): 首次 save() 在后台写线程执行期间被取消，写线程继续完成落盘后，回滚必须等其结束并写回干净 state.json。
    svc_c = _make_service(
        tmp_path / "r22_cancel_save",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )

    class _SimpleCleanConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-cancel-save-1",
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _SimpleCleanConn)
    ag_c = AcpAgent(svc_c)
    await ag_c.load()
    svc_c.agent = ag_c

    from src.common.json_storage import write_json as _real_write_json

    write_started = threading.Event()
    allow_write_finish = threading.Event()
    blocked_once = False

    def _slow_first_write_json(target: Path, payload: Any) -> None:
        nonlocal blocked_once
        if not blocked_once and target.name == "state.json":
            blocked_once = True
            write_started.set()
            allow_write_finish.wait(timeout=2.0)
        _real_write_json(target, payload)

    monkeypatch.setattr("src.agent.acp_agent.write_json", _slow_first_write_json)
    c_task = asyncio.create_task(ag_c.connect("chat_cancel_save"))
    await asyncio.to_thread(write_started.wait, 2.0)
    c_task.cancel()
    # 让被取消的写线程继续把未验证 SID 写进磁盘，验证回滚 save() 会等写线程完成并覆盖回干净状态。
    allow_write_finish.set()
    with pytest.raises(asyncio.CancelledError):
        await c_task
    disk_cancel = json.loads((ag_c.history.root / "state.json").read_text(encoding="utf-8"))
    disk_cancel_sessions = disk_cancel["backends"][ag_c.state_key]["backend_state"].get("sessions", {})
    assert "session_id" not in disk_cancel_sessions.get("chat_cancel_save", {})
    assert "chat_cancel_save" not in ag_c._open_sessions
    await ag_c.close()

    # 2b. R22 P1-2(b): 首次 save() 成功后，落盘后复核返回 False，清理写盘第一次抛 OSError 时回滚必须兜底写回清理后的 state.json。
    class _RejectAfterSaveConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": session_id or "sid-drop-fail-1",
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_mode":
                raise ACPRequestError({"code": -32000, "message": "refused"})
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _RejectAfterSaveConn)
    svc_d = _make_service(
        tmp_path / "r22_drop_save_fail",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_d = AcpAgent(svc_d)
    await ag_d.load()
    svc_d.agent = ag_d

    orig_save_d = ag_d.save
    save_call_idx = 0

    async def _save_drift_then_fail_once() -> None:
        nonlocal save_call_idx
        save_call_idx += 1
        if save_call_idx == 1:
            await orig_save_d()
            await ag_d._update(
                {
                    "sessionId": "sid-drop-fail-1",
                    "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                }
            )
            return
        if save_call_idx == 3:
            # 复核返回 False 后，_drop_open_session_for_policy_locked 的第一次清理写盘失败
            raise OSError("transient cleanup write failure")
        await orig_save_d()

    monkeypatch.setattr(ag_d, "save", _save_drift_then_fail_once)
    with pytest.raises(OSError, match="transient cleanup write failure"):
        await ag_d.connect("chat_drop_fail")
    disk_drop = json.loads((ag_d.history.root / "state.json").read_text(encoding="utf-8"))
    disk_drop_sessions = disk_drop["backends"][ag_d.state_key]["backend_state"].get("sessions", {})
    assert "session_id" not in disk_drop_sessions.get("chat_drop_fail", {})
    assert "chat_drop_fail" not in ag_d._open_sessions
    await ag_d.close()

    # 3. R22 P1-3: 连接回收后重建新连接（_inbound_seq 从 1 重新计数），不得被旧连接遗留的 wire_seq=51 判成过期而误丢原会话。
    svc_rc = _make_service(
        tmp_path / "r22_reconnect_wire",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_rc = AcpAgent(svc_rc)
    await ag_rc.load()
    svc_rc.agent = ag_rc
    ag_rc.backend_state.setdefault("sessions", {})["chat_rc"] = {
        "session_id": "sid-rc-keep",
        "auto_mode_negotiated": {"kind": "mode", "id": "", "value": "auto", "previous_value": "ask"},
    }
    # 模拟旧连接曾把该 scope 的 wire_seq 推进到 51
    ag_rc._scope_channel_wire_seqs["chat_rc"] = {("mode", ""): 51}
    await ag_rc._recycle_transport_locked()
    assert not ag_rc._scope_channel_wire_seqs

    # 再人为保留一个旧高序号，也验证提交阶段替换而非取 max
    ag_rc._scope_channel_wire_seqs["chat_rc"] = {("mode", ""): 51}
    reader_rc = asyncio.StreamReader()
    rc_methods: List[str] = []

    class _ReconnectStdin:
        def write(self, data: bytes) -> None:
            msg = json.loads(data.decode("utf-8"))
            rid = msg["id"]
            method = str(msg.get("method") or "")
            rc_methods.append(method)
            if method == "session/resume":
                reader_rc.feed_data(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "result": {
                                    "sessionId": "sid-rc-keep",
                                    "modes": {
                                        "currentModeId": "auto",
                                        "availableModes": [{"id": "ask"}, {"id": "auto"}],
                                    },
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            elif method == "session/set_mode":
                reader_rc.feed_data(
                    (
                        json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"modes": {"currentModeId": "ask"}}}) + "\n"
                    ).encode("utf-8")
                )

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn_rc = ACPConnection(ag_rc._update)
    conn_rc.stdout = reader_rc
    conn_rc.stdin = _ReconnectStdin()  # type: ignore[assignment]
    conn_rc.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn_rc._reader = asyncio.create_task(conn_rc._read_loop())
    ag_rc.connection = conn_rc
    ag_rc._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_rc._remote_cwd = str(svc_rc.workspace)
    ag_rc.capabilities = dict(conn_rc.capabilities)

    sid_rc = await ag_rc.connect("chat_rc")
    assert sid_rc == "sid-rc-keep"
    assert rc_methods.count("session/set_mode") == 1
    assert ag_rc._scope_channel_wire_seqs["chat_rc"].get(("mode", ""), 0) <= 2
    reader_rc.feed_eof()
    conn_rc._reader.cancel()
    await asyncio.gather(conn_rc._reader, return_exceptions=True)
    ag_rc.connection = None
    await ag_rc.close()

    # 4. R22 P1-4: 建连期间收到包含 mode 与 model 两项的 config_option_update，按通道压缩回放后 WebUI tracker 必须同时保留两项。
    class _DualOptPreOpenConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            await self.update(
                {
                    "sessionId": "sid-dual-ui-1",
                    "update": {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [
                            {
                                "id": "mode",
                                "name": "Mode",
                                "category": "mode",
                                "type": "select",
                                "currentValue": "ask",
                                "options": [{"value": "ask"}, {"value": "auto"}],
                            },
                            {
                                "id": "model",
                                "name": "Model",
                                "category": "model",
                                "type": "select",
                                "currentValue": "gpt-5",
                                "options": [{"value": "gpt-5"}, {"value": "gpt-4o"}],
                            },
                        ],
                    },
                }
            )
            return {"sessionId": "sid-dual-ui-1"}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DualOptPreOpenConn)
    svc_ui = _make_service(
        tmp_path / "r22_tracker_merge",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_ui = AcpAgent(svc_ui)
    await ag_ui.load()
    svc_ui.agent = ag_ui
    sid_ui = await ag_ui.connect("chat_ui")
    assert sid_ui == "sid-dual-ui-1"
    ui_snap = ag_ui.tracker.snapshot(
        inbox=ag_ui.inbox,
        scope_resolver=ag_ui.scope_key_for,
        chat_name_resolver=lambda cid: cid,
    )
    ui_session = next(s for s in ui_snap["sessions"] if s["scope_key"] == "chat_ui")
    ui_cfg_ids = [opt["id"] for opt in ui_session["config_options"]]
    assert "mode" in ui_cfg_ids
    assert "model" in ui_cfg_ids
    await ag_ui.close()


@pytest.mark.asyncio
async def test_r23_concurrent_manual_wire_seq_double_cancel_open_drop_and_session_cfg_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R23 回归：
    1. 并发手动 set_session_mode / set_session_config 按传输层接收序登记，较晚回执 auto 不会被先到 ask 阻挡；
       且过期 ask 回执后紧跟 auto 通知时返回实时 value 与非空 config_options；
    2. 首次 save() 被取消后，在回滚等待旧写线程期间再次取消仍不可中断地将干净 state.json 落盘；
    3. 已打开会话复核被拒后清理写盘遇到单次临时 OSError 时自动兜底重试，确保 state.json 不残留已弃用 SID；
    4. pre_open 通知含 [mode, model]、session/new 与 select_model 响应仅带 [model] 时，tracker 与后端快照均保留两项。
    """
    # 1. R23 P1-1 & P1-3: 并发手动切换（模式 & 配置）+ 过期配置回执返回最新值与 config_options
    svc_c = _make_service(
        tmp_path / "r23_concurrent_manual",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_c = AcpAgent(svc_c)
    await ag_c.load()
    svc_c.agent = ag_c

    reader_c = asyncio.StreamReader()
    sent_mode_reqs: List[Tuple[int, str]] = []
    sent_cfg_reqs: List[Tuple[int, str]] = []
    mode_both_sent = asyncio.Event()
    cfg_both_sent = asyncio.Event()

    class _ConcurrentManualStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                req_id = msg.get("id")
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "session/set_mode" and isinstance(req_id, int):
                    val = str(params.get("modeId") or "")
                    sent_mode_reqs.append((req_id, val))
                    if len(sent_mode_reqs) == 2:
                        mode_both_sent.set()
                        # 先送达 ask 回执（较低 wire_seq），再送达 auto 回执（较高 wire_seq）
                        for rid, mval in sent_mode_reqs:
                            reader_c.feed_data(
                                (
                                    json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"currentModeId": mval}}) + "\n"
                                ).encode("utf-8")
                            )
                elif method == "session/set_config_option" and isinstance(req_id, int):
                    val = str(params.get("value") or "")
                    sent_cfg_reqs.append((req_id, val))
                    if len(sent_cfg_reqs) == 2:
                        cfg_both_sent.set()
                        for rid, cval in sent_cfg_reqs:
                            reader_c.feed_data(
                                (
                                    json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"currentValue": cval}}) + "\n"
                                ).encode("utf-8")
                            )
                    elif len(sent_cfg_reqs) == 3:
                        # 第 3 次请求（ask）：先回执 ask，同批紧跟 auto 通知，验证返回 live value=auto 与非空 config_options
                        reader_c.feed_data(
                            (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8")
                        )
                        reader_c.feed_data(
                            (
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "session/update",
                                        "params": {
                                            "sessionId": "sid-conc-1",
                                            "update": {
                                                "sessionUpdate": "config_option_update",
                                                "configOptions": [
                                                    {
                                                        "id": "approval_mode",
                                                        "name": "Approval",
                                                        "category": "mode",
                                                        "type": "select",
                                                        "currentValue": "auto",
                                                        "options": [{"value": "ask"}, {"value": "auto"}],
                                                    }
                                                ],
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

    conn_c = ACPConnection(ag_c._update)
    conn_c.stdout = reader_c
    conn_c.stdin = _ConcurrentManualStdin()  # type: ignore[assignment]
    conn_c.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn_c._reader = asyncio.create_task(conn_c._read_loop())
    ag_c.connection = conn_c
    ag_c._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_c._remote_cwd = str(svc_c.workspace)
    ag_c.capabilities = dict(conn_c.capabilities)
    ag_c._open_sessions["chat_conc"] = "sid-conc-1"
    ag_c._session_to_scope["sid-conc-1"] = "chat_conc"
    ag_c._session_record("chat_conc")["session_id"] = "sid-conc-1"
    ag_c._record_and_sync_modes(
        "chat_conc",
        {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
    )
    ag_c._record_and_sync_config_options(
        "chat_conc",
        [
            {
                "id": "approval_mode",
                "name": "Approval",
                "category": "mode",
                "type": "select",
                "currentValue": "ask",
                "options": [{"value": "ask"}, {"value": "auto"}],
            }
        ],
    )

    t_mode_ask = asyncio.create_task(ag_c.set_session_mode("chat_conc", "ask"))
    t_mode_auto = asyncio.create_task(ag_c.set_session_mode("chat_conc", "auto"))
    await asyncio.wait_for(mode_both_sent.wait(), timeout=2.0)
    _res_m1, res_m2 = await asyncio.gather(t_mode_ask, t_mode_auto)
    assert res_m2["mode_id"] == "auto"
    assert ag_c._session_mode_snapshot("chat_conc")["modes"]["currentModeId"] == "auto"
    assert "auto_mode_negotiated" in ag_c._session_record("chat_conc")

    # 清除主模式宽松状态后再测并发配置切换
    ag_c._session_record("chat_conc").pop("auto_mode_negotiated", None)
    ag_c._record_and_sync_modes(
        "chat_conc", {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]}
    )

    t_cfg_ask = asyncio.create_task(ag_c.set_session_config("chat_conc", "approval_mode", "ask"))
    t_cfg_auto = asyncio.create_task(ag_c.set_session_config("chat_conc", "approval_mode", "auto"))
    await asyncio.wait_for(cfg_both_sent.wait(), timeout=2.0)
    _res_c1, res_c2 = await asyncio.gather(t_cfg_ask, t_cfg_auto)
    assert res_c2["value"] == "auto"
    assert ag_c._session_mode_snapshot("chat_conc")["configOptions"][0]["currentValue"] == "auto"
    assert "auto_mode_negotiated" in ag_c._session_record("chat_conc")

    # 第 3 次：ask 回执紧跟 auto 通知，验证返回 live value="auto" 与非空 config_options（且 current_value="auto"）
    res_c_stale = await ag_c.set_session_config("chat_conc", "approval_mode", "ask")
    assert res_c_stale["value"] == "auto"
    assert any(opt["id"] == "approval_mode" and opt["current_value"] == "auto" for opt in res_c_stale["config_options"])
    reader_c.feed_eof()
    conn_c._reader.cancel()
    await asyncio.gather(conn_c._reader, return_exceptions=True)
    ag_c.connection = None
    await ag_c.close()

    # 2. R23 P1-2(a): 首次写盘被取消后，在回滚等待旧写线程时再次取消，state.json 仍不得残留未提交 SID
    svc_dc = _make_service(
        tmp_path / "r23_double_cancel",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )

    class _CleanNewConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {"sessionId": "sid-double-cancel-uncommitted"}

    import threading
    from src.agent import acp_agent as acp_agent_mod

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _CleanNewConn)
    ag_dc = AcpAgent(svc_dc)
    await ag_dc.load()
    svc_dc.agent = ag_dc

    orig_write_json = acp_agent_mod.write_json
    write_started = threading.Event()
    allow_first_write = threading.Event()
    write_counter = {"n": 0}

    def _blocking_first_write(path: Path, payload: Any) -> None:
        write_counter["n"] += 1
        if write_counter["n"] == 1:
            write_started.set()
            allow_first_write.wait(timeout=5.0)
        orig_write_json(path, payload)

    monkeypatch.setattr(acp_agent_mod, "write_json", _blocking_first_write)
    conn_dc_task = asyncio.create_task(ag_dc.connect("chat_dc"))
    for _ in range(100):
        if write_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert write_started.is_set()
    # 第 1 次取消：中断首次 save()
    conn_dc_task.cancel()
    await asyncio.sleep(0.02)
    # 第 2 次取消：在回滚等待旧写线程期间再次取消
    conn_dc_task.cancel()
    await asyncio.sleep(0.02)
    allow_first_write.set()
    with pytest.raises(asyncio.CancelledError):
        await conn_dc_task
    disk_dc = json.loads((svc_dc.root / "state.json").read_text(encoding="utf-8"))
    dc_sessions = disk_dc.get("backends", {}).get(ag_dc.state_key, {}).get("backend_state", {}).get("sessions", {})
    assert dc_sessions.get("chat_dc", {}).get("session_id") is None
    monkeypatch.setattr(acp_agent_mod, "write_json", orig_write_json)
    await ag_dc.close()

    # 3. R23 P1-2(b): 已打开会话在复核被拒后的清理写盘遇到单次临时 OSError，兜底重试必须清掉磁盘旧 SID
    svc_od = _make_service(
        tmp_path / "r23_open_drop_oserror",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )

    class _OpenDriftStickyConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": "sid-open-drop-1",
                "modes": {"currentModeId": "ask", "availableModes": [{"id": "ask"}, {"id": "auto"}]},
            }

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_mode":
                return {"modes": {"currentModeId": "auto", "availableModes": [{"id": "ask"}, {"id": "auto"}]}}
            return await super().request(method, params, timeout)

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _OpenDriftStickyConn)
    ag_od = AcpAgent(svc_od)
    await ag_od.load()
    svc_od.agent = ag_od
    sid_od = await ag_od.connect("chat_od")
    assert sid_od == "sid-open-drop-1"
    # 模拟已打开会话漂移到 auto
    await ag_od._update(
        {
            "sessionId": sid_od,
            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
        }
    )
    orig_od_save = ag_od.save
    od_save_calls = {"n": 0}

    async def _fail_once_save() -> None:
        od_save_calls["n"] += 1
        if od_save_calls["n"] == 1:
            raise OSError("transient disk error on open drop")
        await orig_od_save()

    monkeypatch.setattr(ag_od, "save", _fail_once_save)
    with pytest.raises(OSError, match="transient disk error"):
        await ag_od.connect("chat_od")
    assert od_save_calls["n"] == 2
    disk_od = json.loads((svc_od.root / "state.json").read_text(encoding="utf-8"))
    od_sessions = disk_od.get("backends", {}).get(ag_od.state_key, {}).get("backend_state", {}).get("sessions", {})
    assert od_sessions.get("chat_od", {}).get("session_id") is None
    await ag_od.close()

    # 4. R23 P1-4: pre_open 通知含 [mode, model]，session/new 响应仅带 [model] 且选模未返回新列表时，tracker 保留两项
    class _PartialRespMergeConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            await self.update(
                {
                    "sessionId": "sid-partial-merge-1",
                    "update": {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [
                            {
                                "id": "mode",
                                "name": "Mode",
                                "category": "mode",
                                "type": "select",
                                "currentValue": "ask",
                                "options": [{"value": "ask"}, {"value": "auto"}],
                            },
                            {
                                "id": "model",
                                "name": "Model",
                                "category": "model",
                                "type": "select",
                                "currentValue": "gpt-4o",
                                "options": [{"value": "gpt-4o"}, {"value": "gpt-5"}],
                            },
                        ],
                    },
                }
            )
            return {
                "sessionId": "sid-partial-merge-1",
                "configOptions": [
                    {
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gpt-5",
                        "options": [{"value": "gpt-4o"}, {"value": "gpt-5"}],
                    }
                ],
            }

        async def select_model(
            self,
            config: Any,
            session: Dict[str, Any],
            session_id: str,
        ) -> Optional[Dict[str, Any]]:
            return None

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _PartialRespMergeConn)
    svc_pm = _make_service(
        tmp_path / "r23_partial_resp_merge",
        monkeypatch,
        AgentConfig(
            enabled=True,
            session_scope="per_chat",
            acp_permission_policy="approval_required",
            acp_model="gpt-5",
        ),
    )
    ag_pm = AcpAgent(svc_pm)
    await ag_pm.load()
    svc_pm.agent = ag_pm
    sid_pm = await ag_pm.connect("chat_pm")
    assert sid_pm == "sid-partial-merge-1"
    pm_snap = ag_pm.tracker.snapshot(
        inbox=ag_pm.inbox,
        scope_resolver=ag_pm.scope_key_for,
        chat_name_resolver=lambda cid: cid,
    )
    pm_session = next(s for s in pm_snap["sessions"] if s["scope_key"] == "chat_pm")
    pm_ids = [opt["id"] for opt in pm_session["config_options"]]
    assert "mode" in pm_ids
    assert "model" in pm_ids
    assert next(opt["current_value"] for opt in pm_session["config_options"] if opt["id"] == "model") == "gpt-5"
    await ag_pm.close()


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
async def test_r25_negotiating_cfg_removal_clear_and_notification_before_scalar_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R25 回归：
    1. 建连期间 session/new 返回 [model, thought_level] 后，发布前推送 config_option_update([model]) 或 []，
       发布后的 tracker 与后端快照均正确移除 thought_level 或清空为 []；
    2. 发出 set_session_config("mode", "auto") 后，对端先推送 config_option_update([]) 再返回标量 {}，
       后端不得在 _raw_session_mode_meta 复活 mode=auto，也不得生成 auto_mode_negotiated 标记。
    """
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

    # 1a. 建连期间发布前推送 [model_mini] 移除 thought_level
    class _NegRemoveConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": "sid-neg-rm-1",
                "configOptions": [model_pro, thought_high],
            }

        async def select_model(
            self,
            config: Any,
            session: Dict[str, Any],
            session_id: str,
        ) -> Optional[Dict[str, Any]]:
            await self.update(
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [model_mini],
                    },
                }
            )
            return None

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _NegRemoveConn)
    svc_rm = _make_service(
        tmp_path / "r25_neg_rm",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_rm = AcpAgent(svc_rm)
    await ag_rm.load()
    svc_rm.agent = ag_rm
    assert await ag_rm.connect("chat_neg_rm") == "sid-neg-rm-1"
    assert [opt["id"] for opt in ag_rm.tracker.session_config_options("chat_neg_rm")] == ["model"]
    assert [opt["id"] for opt in ag_rm._session_mode_snapshot("chat_neg_rm").get("configOptions", [])] == ["model"]
    await ag_rm.close()

    # 1b. 建连期间发布前推送显式 [] 清空全部配置项
    class _NegClearConn(_NegRemoveConn):
        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {
                "sessionId": "sid-neg-clr-1",
                "configOptions": [model_pro, thought_high],
            }

        async def select_model(
            self,
            config: Any,
            session: Dict[str, Any],
            session_id: str,
        ) -> Optional[Dict[str, Any]]:
            await self.update(
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [],
                    },
                }
            )
            return None

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _NegClearConn)
    svc_clr = _make_service(
        tmp_path / "r25_neg_clr",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_clr = AcpAgent(svc_clr)
    await ag_clr.load()
    svc_clr.agent = ag_clr
    assert await ag_clr.connect("chat_neg_clr") == "sid-neg-clr-1"
    assert ag_clr.tracker.session_config_options("chat_neg_clr") == []
    assert ag_clr._session_mode_snapshot("chat_neg_clr").get("configOptions", []) == []
    await ag_clr.close()

    # 2. 通知帧先到清空 []，标量 {} 回执后到：不得在原始快照复活 mode=auto 或写入 auto_mode_negotiated
    svc_s = _make_service(
        tmp_path / "r25_notif_before_scalar",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_s = AcpAgent(svc_s)
    await ag_s.load()
    svc_s.agent = ag_s

    reader_s = asyncio.StreamReader()

    class _NotifBeforeScalarStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                if msg.get("method") == "session/set_config_option" and isinstance(rid, int):
                    # 先推送 config_option_update([])（较低 wire_seq），再返回标量 {} 回执（较高 wire_seq）
                    reader_s.feed_data(
                        (
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "session/update",
                                    "params": {
                                        "sessionId": "sid-r25-s1",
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
                    reader_s.feed_data((json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}) + "\n").encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn_s = ACPConnection(ag_s._update)
    conn_s.stdout = reader_s
    conn_s.stdin = _NotifBeforeScalarStdin()  # type: ignore[assignment]
    conn_s.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn_s._reader = asyncio.create_task(conn_s._read_loop())
    ag_s.connection = conn_s
    ag_s._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_s._remote_cwd = str(svc_s.workspace)
    ag_s.capabilities = dict(conn_s.capabilities)
    ag_s._open_sessions["chat_r25_s"] = "sid-r25-s1"
    ag_s._session_to_scope["sid-r25-s1"] = "chat_r25_s"
    ag_s._session_record("chat_r25_s")["session_id"] = "sid-r25-s1"
    ag_s._record_and_sync_config_options(
        "chat_r25_s",
        [
            {
                "id": "mode",
                "name": "Mode",
                "category": "mode",
                "type": "select",
                "currentValue": "ask",
                "options": [{"value": "ask"}, {"value": "auto"}],
            }
        ],
    )

    res_s = await ag_s.set_session_config("chat_r25_s", "mode", "auto")
    assert res_s["config_options"] == []
    assert ag_s.tracker.session_config_options("chat_r25_s") == []
    assert ag_s._session_mode_snapshot("chat_r25_s").get("configOptions", []) == []
    assert "auto_mode_negotiated" not in ag_s._session_record("chat_r25_s")

    reader_s.feed_eof()
    conn_s._reader.cancel()
    await asyncio.gather(conn_s._reader, return_exceptions=True)
    ag_s.connection = None
    await ag_s.close()


@pytest.mark.asyncio
async def test_r26_connect_auto_scalar_after_clear_and_full_set_config_option_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R26 回归：
    1. auto 策略建连自动切换期间，先收到 config_option_update([]) 再收到标量 {} 回执，
       发布后不得复活 mode=auto，也不得写入 auto_mode_negotiated；
    2. session/new 返回 [model, mode] 后，select_model 的 session/set_config_option 返回全量 [model]，
       协商不再尝试切换已移除的 mode，发布后仅保留 [model]；
    3. auto 策略建连自动切换回执显式返回 configOptions: [] 时，发布后清空旧列表且不写入 auto_mode_negotiated。
    """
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
    mode_ask = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "type": "select",
        "currentValue": "ask",
        "options": [{"value": "ask"}, {"value": "auto"}],
    }

    # 1. R26 P1-1: 真实 ACPConnection._read_loop() 下，auto 协商先收 config_option_update([]) 再收标量 {}
    svc_a1 = _make_service(
        tmp_path / "r26_auto_clear_scalar",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_a1 = AcpAgent(svc_a1)
    await ag_a1.load()
    svc_a1.agent = ag_a1

    reader_a1 = asyncio.StreamReader()

    class _AutoClearThenScalarStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                method = msg.get("method")
                if method == "session/new" and isinstance(rid, int):
                    reader_a1.feed_data(
                        (
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": rid,
                                    "result": {"sessionId": "sid-r26-a1", "configOptions": [mode_ask]},
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                elif method == "session/set_config_option" and isinstance(rid, int):
                    # 先推送 config_option_update([])（较低 wire_seq），再返回标量 {} 回执（较高 wire_seq）
                    reader_a1.feed_data(
                        (
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "method": "session/update",
                                    "params": {
                                        "sessionId": "sid-r26-a1",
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
                    reader_a1.feed_data(
                        (json.dumps({"jsonrpc": "2.0", "id": rid, "result": {}}) + "\n").encode("utf-8")
                    )

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn_a1 = ACPConnection(ag_a1._update)
    conn_a1.stdout = reader_a1
    conn_a1.stdin = _AutoClearThenScalarStdin()  # type: ignore[assignment]
    conn_a1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn_a1._reader = asyncio.create_task(conn_a1._read_loop())
    ag_a1.connection = conn_a1
    ag_a1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_a1._remote_cwd = str(svc_a1.workspace)
    ag_a1.capabilities = dict(conn_a1.capabilities)

    assert await ag_a1.connect("chat_r26_a1") == "sid-r26-a1"
    assert ag_a1.tracker.session_config_options("chat_r26_a1") == []
    assert ag_a1._session_mode_snapshot("chat_r26_a1").get("configOptions", []) == []
    assert "auto_mode_negotiated" not in ag_a1._session_record("chat_r26_a1")
    reader_a1.feed_eof()
    conn_a1._reader.cancel()
    await asyncio.gather(conn_a1._reader, return_exceptions=True)
    ag_a1.connection = None
    await ag_a1.close()

    # 2a. R26 P1-2: select_model 返回全量 [model_mini] 移除 mode，auto 协商不得再切换 mode，发布后仅含 [model]
    auto_rpcs_m: List[Tuple[str, Dict[str, Any]]] = []

    class _ModelDropModeConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {"sessionId": "sid-r26-m1", "configOptions": [model_pro, mode_ask]}

        async def select_model(
            self,
            config: Any,
            session: Dict[str, Any],
            session_id: str,
        ) -> Optional[Dict[str, Any]]:
            return {"configOptions": [model_mini]}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            auto_rpcs_m.append((method, dict(params)))
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _ModelDropModeConn)
    svc_m1 = _make_service(
        tmp_path / "r26_model_drop_mode",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto", acp_model="mini"),
    )
    ag_m1 = AcpAgent(svc_m1)
    await ag_m1.load()
    svc_m1.agent = ag_m1
    assert await ag_m1.connect("chat_r26_m1") == "sid-r26-m1"
    assert not any(m == "session/set_config_option" and p.get("configId") == "mode" for m, p in auto_rpcs_m)
    assert [opt["id"] for opt in ag_m1.tracker.session_config_options("chat_r26_m1")] == ["model"]
    assert [opt["id"] for opt in ag_m1._session_mode_snapshot("chat_r26_m1").get("configOptions", [])] == ["model"]
    await ag_m1.close()

    # 2b. R26 P1-2: auto 协商回执显式返回 configOptions: []，发布后清空旧列表且不写 auto_mode_negotiated
    class _AutoRespClearConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {"sessionId": "sid-r26-a2", "configOptions": [model_pro, mode_ask]}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_config_option":
                return {"configOptions": []}
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _AutoRespClearConn)
    svc_a2 = _make_service(
        tmp_path / "r26_auto_resp_clear",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_a2 = AcpAgent(svc_a2)
    await ag_a2.load()
    svc_a2.agent = ag_a2
    assert await ag_a2.connect("chat_r26_a2") == "sid-r26-a2"
    assert ag_a2.tracker.session_config_options("chat_r26_a2") == []
    assert ag_a2._session_mode_snapshot("chat_r26_a2").get("configOptions", []) == []
    assert "auto_mode_negotiated" not in ag_a2._session_record("chat_r26_a2")
    await ag_a2.close()


@pytest.mark.asyncio
async def test_r27_same_batch_clear_before_auto_scalar_and_controlled_downgrade_config_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R27 回归：
    1. auto 建连同批三帧 config_option_update([]) -> {} 回执 -> config_option_update([model])：
       最终仅保留 [model] 且不得写入 auto_mode_negotiated；
    2. approval_required 建连 session/new=[model, mode=auto] -> select_model=[model] -> 降级收到标量 {}：
       显式降级 RPC 仍执行且清掉标记，但发布后仅保留 [model]（不复活 mode=ask）；
    3. approval_required 建连 session/new=[model, mode=auto] -> 降级收到全量 [mode=ask]：
       发布后仅保留 [mode]（移除 model）。
    """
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
    mode_ask = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "type": "select",
        "currentValue": "ask",
        "options": [{"value": "ask"}, {"value": "auto"}],
    }
    mode_auto = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "type": "select",
        "currentValue": "auto",
        "options": [{"value": "ask"}, {"value": "auto"}],
    }

    # 1. R27 P1-1: 同批三帧 [] -> {} -> [model_mini]
    svc_3f = _make_service(
        tmp_path / "r27_three_frames",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag_3f = AcpAgent(svc_3f)
    await ag_3f.load()
    svc_3f.agent = ag_3f

    reader_3f = asyncio.StreamReader()

    class _ThreeFrameStdin:
        def write(self, data: bytes) -> None:
            for line in data.decode("utf-8").splitlines():
                if not line.strip():
                    continue
                msg = json.loads(line)
                rid = msg.get("id")
                method = msg.get("method")
                if method == "session/new" and isinstance(rid, int):
                    reader_3f.feed_data(
                        (
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": rid,
                                    "result": {"sessionId": "sid-r27-3f", "configOptions": [mode_ask]},
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                elif method == "session/set_config_option" and isinstance(rid, int):
                    # 同批三帧：[] (seq=2) -> {} (seq=3) -> [model_mini] (seq=4)
                    frames = [
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sid-r27-3f",
                                "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                            },
                        },
                        {"jsonrpc": "2.0", "id": rid, "result": {}},
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sid-r27-3f",
                                "update": {"sessionUpdate": "config_option_update", "configOptions": [model_mini]},
                            },
                        },
                    ]
                    reader_3f.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    conn_3f = ACPConnection(ag_3f._update)
    conn_3f.stdout = reader_3f
    conn_3f.stdin = _ThreeFrameStdin()  # type: ignore[assignment]
    conn_3f.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn_3f._reader = asyncio.create_task(conn_3f._read_loop())
    ag_3f.connection = conn_3f
    ag_3f._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag_3f._remote_cwd = str(svc_3f.workspace)
    ag_3f.capabilities = dict(conn_3f.capabilities)

    assert await ag_3f.connect("chat_r27_3f") == "sid-r27-3f"
    assert [opt["id"] for opt in ag_3f.tracker.session_config_options("chat_r27_3f")] == ["model"]
    assert [opt["id"] for opt in ag_3f._session_mode_snapshot("chat_r27_3f").get("configOptions", [])] == ["model"]
    assert "auto_mode_negotiated" not in ag_3f._session_record("chat_r27_3f")
    reader_3f.feed_eof()
    conn_3f._reader.cancel()
    await asyncio.gather(conn_3f._reader, return_exceptions=True)
    ag_3f.connection = None
    await ag_3f.close()

    # 2a. R27 P1-2(a): approval_required 下 session/new=[model_pro, mode_auto] -> select_model=[model_mini] -> 降级收到 {}
    dg_scalar_rpcs: List[Tuple[str, Dict[str, Any]]] = []

    class _DowngradeScalarAfterModelDropConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {"sessionId": "sid-r27-dg1", "configOptions": [model_pro, mode_auto]}

        async def select_model(
            self,
            config: Any,
            session: Dict[str, Any],
            session_id: str,
        ) -> Optional[Dict[str, Any]]:
            return {"configOptions": [model_mini]}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            dg_scalar_rpcs.append((method, dict(params)))
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DowngradeScalarAfterModelDropConn)
    svc_dg1 = _make_service(
        tmp_path / "r27_dg_scalar",
        monkeypatch,
        AgentConfig(
            enabled=True, session_scope="per_chat", acp_permission_policy="approval_required", acp_model="mini"
        ),
    )
    ag_dg1 = AcpAgent(svc_dg1)
    await ag_dg1.load()
    svc_dg1.agent = ag_dg1
    assert await ag_dg1.connect("chat_r27_dg1") == "sid-r27-dg1"
    assert (
        "session/set_config_option",
        {"sessionId": "sid-r27-dg1", "configId": "mode", "value": "ask"},
    ) in dg_scalar_rpcs
    assert [opt["id"] for opt in ag_dg1.tracker.session_config_options("chat_r27_dg1")] == ["model"]
    assert [opt["id"] for opt in ag_dg1._session_mode_snapshot("chat_r27_dg1").get("configOptions", [])] == ["model"]
    assert "auto_mode_negotiated" not in ag_dg1._session_record("chat_r27_dg1")
    await ag_dg1.close()

    # 2b. R27 P1-2(b): approval_required 下 session/new=[model_pro, mode_auto] -> 降级返回全量 [mode_ask] 移除 model
    class _DowngradeFullListDropModelConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: float,
            *,
            resume_method: str = "resume",
        ) -> Dict[str, Any]:
            return {"sessionId": "sid-r27-dg2", "configOptions": [model_pro, mode_auto]}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            if method == "session/set_config_option":
                return {"configOptions": [mode_ask]}
            return {}

    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _DowngradeFullListDropModelConn)
    svc_dg2 = _make_service(
        tmp_path / "r27_dg_full",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag_dg2 = AcpAgent(svc_dg2)
    await ag_dg2.load()
    svc_dg2.agent = ag_dg2
    assert await ag_dg2.connect("chat_r27_dg2") == "sid-r27-dg2"
    assert [opt["id"] for opt in ag_dg2.tracker.session_config_options("chat_r27_dg2")] == ["mode"]
    assert [opt["id"] for opt in ag_dg2._session_mode_snapshot("chat_r27_dg2").get("configOptions", [])] == ["mode"]
    assert "auto_mode_negotiated" not in ag_dg2._session_record("chat_r27_dg2")
    await ag_dg2.close()


@pytest.mark.asyncio
async def test_r28_same_batch_64_plus_notifications_open_scalar_no_resurrect_and_stale_mode_keeps_full_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R28 P1-1/P1-2/P1-3）：
    1) auto 策略建连在同批 stdout 中收到 config_option_update([]) -> auto {} 回执 -> 68 条 config_option_update([model])
       时，回执前最后一份全量快照不会被后续大量通知挤出，不会误判 auto 成功或写入 auto_mode_negotiated，
       后续切回受控策略可直接复用会话且不再尝试降级已移除的 mode；
    2) 已打开会话降级 RPC 期间先收到移除 model 的全量通知 [mode=auto]，再收到标量回执 {} 时，
       不会因合并旧工作快照而把 model 复活回 raw_meta 与 tracker；
    3) 已打开会话与建连双路径中，session/set_mode(ask) 返回 {"configOptions": []} 后同批收到较新 current_mode_update(ask)，
       随后复核 RPC 返回 {} 时，较新模式通知不会连带丢弃仍有效的全量配置回执 []，最终 raw_meta 与 tracker 均清空 model。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    mode_opt_ask = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "currentValue": "ask",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    mode_opt_auto = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    model_opt = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "m1",
        "options": [{"value": "m1", "name": "M1"}],
    }
    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }

    # 1. R28 P1-1: 68 条同批后续通知不挤掉 auto 回执前 [] 快照
    reader1 = asyncio.StreamReader()
    sent1: List[Dict[str, Any]] = []

    def _on_write1(msg: Dict[str, Any]) -> None:
        sent1.append(msg)
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader1.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"sessionId": "sid-r28-p1", "configOptions": [mode_opt_ask]},
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_config_option" and isinstance(req_id, int):
            params = msg.get("params") or {}
            if params.get("configId") == "mode" and params.get("value") == "auto":
                frames = [
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r28-p1",
                            "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                        },
                    },
                    {"jsonrpc": "2.0", "id": req_id, "result": {}},
                ]
                for _i in range(68):
                    frames.append(
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": "sid-r28-p1",
                                "update": {
                                    "sessionUpdate": "config_option_update",
                                    "configOptions": [model_opt],
                                },
                            },
                        }
                    )
                reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            else:
                reader1.feed_data(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32602, "message": "unknown configId"},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )

    svc1 = _make_service(
        tmp_path / "r28_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="auto"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    try:
        assert await ag1.connect("chat-r28-p1") == "sid-r28-p1"
        assert "auto_mode_negotiated" not in ag1._session_record("chat-r28-p1")
        assert [opt["id"] for opt in ag1.tracker.session_config_options("chat-r28-p1")] == ["model"]
        assert [opt["id"] for opt in ag1._session_mode_snapshot("chat-r28-p1").get("configOptions", [])] == ["model"]

        # 切回受控策略再次 connect（同步更新 ag1.config 与 svc1.config）：不应尝试降级已不存在的 mode，直接复用会话。
        svc1.config.acp_permission_policy = "approval_required"
        ag1.config.acp_permission_policy = "approval_required"
        before_calls = sum(1 for m in sent1 if m.get("method") == "session/set_config_option")
        assert await ag1.connect("chat-r28-p1") == "sid-r28-p1"
        after_calls = sum(1 for m in sent1 if m.get("method") == "session/set_config_option")
        assert after_calls == before_calls
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R28 P1-2: 已打开会话标量降级期间收到移除 model 的全量通知 [mode=auto]，不复活 model
    reader2 = asyncio.StreamReader()

    def _on_write2(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/set_config_option" and isinstance(req_id, int):
            frames = [
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r28-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [mode_opt_auto],
                        },
                    },
                },
                {"jsonrpc": "2.0", "id": req_id, "result": {}},
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc2 = _make_service(
        tmp_path / "r28_p2",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = _PipeWriter(_on_write2)  # type: ignore[assignment]
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)

    scope2 = "chat-r28-p2"
    ag2._open_sessions[scope2] = "sid-r28-p2"
    ag2._session_to_scope["sid-r28-p2"] = scope2
    ag2._connected_session_id = "sid-r28-p2"
    ag2.tracker.bind_session(scope2, "sid-r28-p2", chat_id=scope2)
    ag2._record_and_sync_config_options(scope2, [mode_opt_auto, model_opt])
    ag2._session_record(scope2)["session_id"] = "sid-r28-p2"
    ag2._session_record(scope2)["auto_mode_negotiated"] = {
        "kind": "config",
        "id": "mode",
        "value": "auto",
        "previous_value": "ask",
    }
    try:
        assert await ag2.connect(scope2) == "sid-r28-p2"
        assert "auto_mode_negotiated" not in ag2._session_record(scope2)
        assert [(opt["id"], opt["current_value"]) for opt in ag2.tracker.session_config_options(scope2)] == [
            ("mode", "ask")
        ]
        assert [
            (opt["id"], opt.get("currentValue")) for opt in ag2._session_mode_snapshot(scope2).get("configOptions", [])
        ] == [("mode", "ask")]
    finally:
        reader2.feed_eof()
        conn2._reader.cancel()
        await asyncio.gather(conn2._reader, return_exceptions=True)
        ag2.connection = None
        await ag2.close()

    # 3a. R28 P1-3（已打开会话）：set_mode(ask) 返回 {"configOptions": []} 后同批收 current_mode_update(ask)，
    # 复核 set_mode(ask) 返回 {}，仍保留清空配置结果 []
    reader3a = asyncio.StreamReader()
    set_mode_calls_3a = 0

    def _on_write3a(msg: Dict[str, Any]) -> None:
        nonlocal set_mode_calls_3a
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/set_mode" and isinstance(req_id, int):
            set_mode_calls_3a += 1
            if set_mode_calls_3a == 1:
                frames = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}},
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r28-p3a",
                            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"},
                        },
                    },
                ]
                reader3a.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            else:
                reader3a.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc3a = _make_service(
        tmp_path / "r28_p3a",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag3a = AcpAgent(svc3a)
    await ag3a.load()
    svc3a.agent = ag3a
    conn3a = ACPConnection(ag3a._update)
    conn3a.stdout = reader3a
    conn3a.stdin = _PipeWriter(_on_write3a)  # type: ignore[assignment]
    conn3a.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn3a._reader = asyncio.create_task(conn3a._read_loop())
    ag3a.connection = conn3a
    ag3a._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag3a._remote_cwd = str(svc3a.workspace)
    ag3a.capabilities = dict(conn3a.capabilities)

    scope3a = "chat-r28-p3a"
    ag3a._open_sessions[scope3a] = "sid-r28-p3a"
    ag3a._session_to_scope["sid-r28-p3a"] = scope3a
    ag3a._connected_session_id = "sid-r28-p3a"
    ag3a.tracker.bind_session(scope3a, "sid-r28-p3a", chat_id=scope3a)
    ag3a._record_and_sync_modes(scope3a, modes_auto)
    ag3a._record_and_sync_config_options(scope3a, [model_opt])
    ag3a._session_record(scope3a)["session_id"] = "sid-r28-p3a"
    try:
        assert await ag3a.connect(scope3a) == "sid-r28-p3a"
        assert set_mode_calls_3a == 2
        assert "auto_mode_negotiated" not in ag3a._session_record(scope3a)
        assert ag3a.tracker.session_config_options(scope3a) == []
        assert ag3a._session_mode_snapshot(scope3a).get("configOptions") == []
        assert ag3a._session_mode_snapshot(scope3a).get("modes", {}).get("currentModeId") == "ask"
    finally:
        reader3a.feed_eof()
        conn3a._reader.cancel()
        await asyncio.gather(conn3a._reader, return_exceptions=True)
        ag3a.connection = None
        await ag3a.close()

    # 3b. R28 P1-3（建连路径）：session/new 含 modes=auto + [model]，首次 set_mode(ask) 返回 {"configOptions": []}
    # 后同批收 current_mode_update(ask)，复核 set_mode(ask) 返回 {}，最终 raw_meta 与 tracker 均清空 model
    reader3b = asyncio.StreamReader()
    set_mode_calls_3b = 0

    def _on_write3b(msg: Dict[str, Any]) -> None:
        nonlocal set_mode_calls_3b
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader3b.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": "sid-r28-p3b",
                                "modes": modes_auto,
                                "configOptions": [model_opt],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_mode" and isinstance(req_id, int):
            set_mode_calls_3b += 1
            if set_mode_calls_3b == 1:
                frames = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}},
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r28-p3b",
                            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "ask"},
                        },
                    },
                ]
                reader3b.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            else:
                reader3b.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc3b = _make_service(
        tmp_path / "r28_p3b",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag3b = AcpAgent(svc3b)
    await ag3b.load()
    svc3b.agent = ag3b
    conn3b = ACPConnection(ag3b._update)
    conn3b.stdout = reader3b
    conn3b.stdin = _PipeWriter(_on_write3b)  # type: ignore[assignment]
    conn3b.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn3b._reader = asyncio.create_task(conn3b._read_loop())
    ag3b.connection = conn3b
    ag3b._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag3b._remote_cwd = str(svc3b.workspace)
    ag3b.capabilities = dict(conn3b.capabilities)
    try:
        assert await ag3b.connect("chat-r28-p3b") == "sid-r28-p3b"
        assert set_mode_calls_3b == 2
        assert "auto_mode_negotiated" not in ag3b._session_record("chat-r28-p3b")
        assert ag3b.tracker.session_config_options("chat-r28-p3b") == []
        assert ag3b._session_mode_snapshot("chat-r28-p3b").get("configOptions") == []
        assert ag3b._session_mode_snapshot("chat-r28-p3b").get("modes", {}).get("currentModeId") == "ask"
    finally:
        reader3b.feed_eof()
        conn3b._reader.cancel()
        await asyncio.gather(conn3b._reader, return_exceptions=True)
        ag3b.connection = None
        await ag3b.close()


@pytest.mark.asyncio
async def test_r29_empty_update_invalidates_config_confirm_known_meta_no_rollback_and_open_tracker_sync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R29b P1-1/P1-2/P1-3）：
    1) 新建会话在 approval_required 下对 mode=auto 发起 set_config_option(mode, ask)，同批先回 {} 再发 config_option_update([])，
       协商态须推进被移除通道序号并判定旧确认失效、进入复核；对端返回 unknown configId 时与已打开路径一致拒绝连接；
    2) 已打开会话初始 model 候选值为 [v1]，降级 set_mode(ask) 同批先回 {} 再通知 model=[v2]，
       随后 save() 等待期间收到 [] 与精简 [model=v2] 时，known_meta 保持 [v2] 不回滚，tracker 仍显示 v2；
    3) 已打开会话初始空配置，set_mode(ask) 同批先回完整 [model] 再通知精简 [model]（省去 category/options），
       即使旧全量回执被较新通知取代，元数据补全后 tracker 仍能正确同步出完整的 model 选项。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    mode_opt_auto = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }

    # 1. R29b P1-1: 新建会话 set_config_option(mode, ask) 同批先回 {} 再发 config_option_update([])
    reader1 = asyncio.StreamReader()
    cfg_calls_1 = 0

    def _on_write1(msg: Dict[str, Any]) -> None:
        nonlocal cfg_calls_1
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader1.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"sessionId": "sid-r29-p1", "configOptions": [mode_opt_auto]},
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_config_option" and isinstance(req_id, int):
            cfg_calls_1 += 1
            if cfg_calls_1 == 1:
                frames = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {}},
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r29-p1",
                            "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                        },
                    },
                ]
                reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            else:
                reader1.feed_data(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32602, "message": "unknown configId"},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
        elif method == "session/close" and isinstance(req_id, int):
            reader1.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc1 = _make_service(
        tmp_path / "r29_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    try:
        with pytest.raises(ValueError, match="受控审批模式"):
            await ag1.connect("chat-r29-p1")
        assert cfg_calls_1 == 2
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R29b P1-2: 跨轮元数据合并不得把较新候选值 [v2] 回滚为旧工作副本里的 [v1]
    model_v1 = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "v1",
        "options": [{"value": "v1", "name": "V1"}],
    }
    model_v2 = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "v2",
        "options": [{"value": "v2", "name": "V2"}],
    }
    reader2 = asyncio.StreamReader()

    def _on_write2(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r29-p2",
                        "update": {"sessionUpdate": "config_option_update", "configOptions": [model_v2]},
                    },
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc2 = _make_service(
        tmp_path / "r29_p2",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = _PipeWriter(_on_write2)  # type: ignore[assignment]
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)

    scope2 = "chat-r29-p2"
    ag2._open_sessions[scope2] = "sid-r29-p2"
    ag2._session_to_scope["sid-r29-p2"] = scope2
    ag2._connected_session_id = "sid-r29-p2"
    ag2.tracker.bind_session(scope2, "sid-r29-p2", chat_id=scope2)
    ag2._record_and_sync_modes(scope2, modes_auto)
    ag2._record_and_sync_config_options(scope2, [model_v1])
    ag2._session_record(scope2)["session_id"] = "sid-r29-p2"

    orig_save2 = ag2.save
    injected2 = False

    async def _save_with_clear_and_minimal_v2() -> None:
        nonlocal injected2
        await orig_save2()
        if not injected2:
            injected2 = True
            await ag2._update(
                {
                    "sessionId": "sid-r29-p2",
                    "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                }
            )
            await ag2._update(
                {
                    "sessionId": "sid-r29-p2",
                    "update": {
                        "sessionUpdate": "config_option_update",
                        "configOptions": [{"id": "model", "currentValue": "v2"}],
                    },
                }
            )

    monkeypatch.setattr(ag2, "save", _save_with_clear_and_minimal_v2)
    try:
        assert await ag2.connect(scope2) == "sid-r29-p2"
        tracker_opts2 = ag2.tracker.session_config_options(scope2)
        assert len(tracker_opts2) == 1
        assert tracker_opts2[0]["id"] == "model"
        assert tracker_opts2[0]["current_value"] == "v2"
        assert [c["value"] for c in tracker_opts2[0]["options"]] == ["v2"]
    finally:
        reader2.feed_eof()
        conn2._reader.cancel()
        await asyncio.gather(conn2._reader, return_exceptions=True)
        ag2.connection = None
        await ag2.close()

    # 3. R29b P1-3: 已打开会话空配置下 set_mode(ask) 同批先回完整 [model] 再发精简 [model]，tracker 须完整同步
    reader3 = asyncio.StreamReader()

    def _on_write3(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [model_v1]}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r29-p3",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "model", "currentValue": "v1"}],
                        },
                    },
                },
            ]
            reader3.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc3 = _make_service(
        tmp_path / "r29_p3",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag3 = AcpAgent(svc3)
    await ag3.load()
    svc3.agent = ag3
    conn3 = ACPConnection(ag3._update)
    conn3.stdout = reader3
    conn3.stdin = _PipeWriter(_on_write3)  # type: ignore[assignment]
    conn3.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn3._reader = asyncio.create_task(conn3._read_loop())
    ag3.connection = conn3
    ag3._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag3._remote_cwd = str(svc3.workspace)
    ag3.capabilities = dict(conn3.capabilities)

    scope3 = "chat-r29-p3"
    ag3._open_sessions[scope3] = "sid-r29-p3"
    ag3._session_to_scope["sid-r29-p3"] = scope3
    ag3._connected_session_id = "sid-r29-p3"
    ag3.tracker.bind_session(scope3, "sid-r29-p3", chat_id=scope3)
    ag3._record_and_sync_modes(scope3, modes_auto)
    ag3._record_and_sync_config_options(scope3, [])
    ag3._session_record(scope3)["session_id"] = "sid-r29-p3"
    try:
        assert await ag3.connect(scope3) == "sid-r29-p3"
        tracker_opts3 = ag3.tracker.session_config_options(scope3)
        assert len(tracker_opts3) == 1
        assert tracker_opts3[0]["id"] == "model"
        assert tracker_opts3[0]["current_value"] == "v1"
        assert [c["value"] for c in tracker_opts3[0]["options"]] == ["v1"]
    finally:
        reader3.feed_eof()
        conn3._reader.cancel()
        await asyncio.gather(conn3._reader, return_exceptions=True)
        ag3.connection = None
        await ag3.close()


@pytest.mark.asyncio
async def test_r30_known_meta_priority_new_session_hook_and_cross_round_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R30 P1-1/P1-2/P1-3）：
    1) 已打开会话初始 model=v1/[v1]，set_mode(ask) 回执给出 model=v2/[v2] 后同批紧跟精简通知 [model=v2]，
       合并时优先采用最新 known_meta([v2]) 而非旧活动项([v1])，tracker 与缓存均保留 [v2]；
    2) approval_required 下 session/new 首帧返回自定义 consent(category=mode, ask)，同批紧跟精简通知 consent=auto 再发 []，
       on_response 钩子即时建档并缓存 category=mode，后续通知正确捕获 consent=auto 并进入复核，对端拒绝时拒连；
    3) 新会话主模式 ask + 配置 mode=auto：第 1 轮 set_config_option(mode, ask) 回 {} 同批主模式漂移 auto；
       第 2 轮 set_mode(ask) 回 {} 同批发 configOptions=[] 使第 1 轮配置确认失效时，须恢复待复核记录并发出第 2 次配置复核。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    modes_ask = {
        "currentModeId": "ask",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    model_v1 = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "v1",
        "options": [{"value": "v1", "name": "V1"}],
    }
    model_v2 = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "v2",
        "options": [{"value": "v2", "name": "V2"}],
    }

    # 1. R30 P1-1: set_mode(ask) 回执给 model=v2/[v2] + 同批精简通知 [model=v2] -> tracker 与 known_meta 均保留 [v2]
    reader1 = asyncio.StreamReader()

    def _on_write1(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [model_v2]}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r30-p1",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "model", "currentValue": "v2"}],
                        },
                    },
                },
            ]
            reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc1 = _make_service(
        tmp_path / "r30_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)

    scope1 = "chat-r30-p1"
    ag1._open_sessions[scope1] = "sid-r30-p1"
    ag1._session_to_scope["sid-r30-p1"] = scope1
    ag1._connected_session_id = "sid-r30-p1"
    ag1.tracker.bind_session(scope1, "sid-r30-p1", chat_id=scope1)
    ag1._record_and_sync_modes(scope1, modes_auto)
    ag1._record_and_sync_config_options(scope1, [model_v1])
    ag1._session_record(scope1)["session_id"] = "sid-r30-p1"
    try:
        assert await ag1.connect(scope1) == "sid-r30-p1"
        opts1 = ag1.tracker.session_config_options(scope1)
        assert len(opts1) == 1
        assert opts1[0]["current_value"] == "v2"
        assert [c["value"] for c in opts1[0]["options"]] == ["v2"]
        assert [c["value"] for c in ag1._scope_known_config_meta[scope1]["model"]["options"]] == ["v2"]
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R30 P1-2: session/new 首帧 consent(category=mode, ask) + 同批精简通知 consent=auto + [] -> 必须捕获并复核
    consent_opt = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "ask",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    reader2 = asyncio.StreamReader()
    consent_calls_2 = 0

    def _on_write2(msg: Dict[str, Any]) -> None:
        nonlocal consent_calls_2
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            frames = [
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"sessionId": "sid-r30-p2", "configOptions": [consent_opt]},
                },
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r30-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [{"id": "consent", "currentValue": "auto"}],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r30-p2",
                        "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                    },
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_config_option" and isinstance(req_id, int):
            consent_calls_2 += 1
            reader2.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32602, "message": "unknown configId"},
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/close" and isinstance(req_id, int):
            reader2.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc2 = _make_service(
        tmp_path / "r30_p2",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = _PipeWriter(_on_write2)  # type: ignore[assignment]
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)
    try:
        with pytest.raises(ValueError, match="受控审批模式"):
            await ag2.connect("chat-r30-p2")
        assert consent_calls_2 == 1
    finally:
        reader2.feed_eof()
        conn2._reader.cancel()
        await asyncio.gather(conn2._reader, return_exceptions=True)
        ag2.connection = None
        await ag2.close()

    # 3. R30 P1-3: 跨轮空列表作废上一轮配置确认后，必须重新进入待复核集合并发起第二次 set_config_option
    mode_opt_auto = {
        "id": "mode",
        "name": "Mode",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    reader3 = asyncio.StreamReader()
    cfg_calls_3 = 0
    mode_calls_3 = 0

    def _on_write3(msg: Dict[str, Any]) -> None:
        nonlocal cfg_calls_3, mode_calls_3
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader3.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": "sid-r30-p3",
                                "modes": modes_ask,
                                "configOptions": [mode_opt_auto],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_config_option" and isinstance(req_id, int):
            cfg_calls_3 += 1
            if cfg_calls_3 == 1:
                frames = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {}},
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r30-p3",
                            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                        },
                    },
                ]
                reader3.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            else:
                reader3.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))
        elif method == "session/set_mode" and isinstance(req_id, int):
            mode_calls_3 += 1
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r30-p3",
                        "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                    },
                },
            ]
            reader3.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc3 = _make_service(
        tmp_path / "r30_p3",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag3 = AcpAgent(svc3)
    await ag3.load()
    svc3.agent = ag3
    conn3 = ACPConnection(ag3._update)
    conn3.stdout = reader3
    conn3.stdin = _PipeWriter(_on_write3)  # type: ignore[assignment]
    conn3.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn3._reader = asyncio.create_task(conn3._read_loop())
    ag3.connection = conn3
    ag3._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag3._remote_cwd = str(svc3.workspace)
    ag3.capabilities = dict(conn3.capabilities)
    try:
        assert await ag3.connect("chat-r30-p3") == "sid-r30-p3"
        assert cfg_calls_3 == 2
        assert mode_calls_3 == 1
        assert "auto_mode_negotiated" not in ag3._session_record("chat-r30-p3")
        assert ag3.tracker.session_config_options("chat-r30-p3") == []
    finally:
        reader3.feed_eof()
        conn3._reader.cancel()
        await asyncio.gather(conn3._reader, return_exceptions=True)
        ag3.connection = None
        await ag3.close()


@pytest.mark.asyncio
async def test_r31_connect_publish_keeps_latest_known_meta_and_requeued_retry_uses_latest_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R31 P1-1/P1-2）：
    1) 建连发布重放初始 session/new 回执（model=v1/[v1]）时，不得覆盖协商期由 set_mode 回执写入的最新 known_config_meta([v2])；
       同批紧跟 [] 清空活动项、连接成功后再收到精简通知 {id: model, currentValue: v2} 时，缓存与 tracker 均保留 v2/[v2]；
    2) 跨轮被空列表作废确认的 consent 通道重新入队后，working_meta_base 同步剥离旧项且 _exit_permissive_modes_locked 不覆盖 known_config_meta，
       重试时选用最新候选 supervised 而非已失效的 ask，建连成功。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    modes_ask = {
        "currentModeId": "ask",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    model_v1 = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "v1",
        "options": [{"value": "v1", "name": "V1"}],
    }
    model_v2 = {
        "id": "model",
        "name": "Model",
        "category": "model",
        "currentValue": "v2",
        "options": [{"value": "v2", "name": "V2"}],
    }

    # 1. R31 P1-1: 建连发布保留协商期最新 known_config_meta([v2])，不被初始 session/new([v1]) 覆盖
    reader1 = asyncio.StreamReader()

    def _on_write1(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader1.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": "sid-r31-p1",
                                "modes": modes_auto,
                                "configOptions": [model_v1],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [model_v2]}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r31-p1",
                        "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                    },
                },
            ]
            reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc1 = _make_service(
        tmp_path / "r31_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    try:
        assert await ag1.connect("chat-r31-p1") == "sid-r31-p1"
        assert ag1.tracker.session_config_options("chat-r31-p1") == []
        await ag1._update(
            {
                "sessionId": "sid-r31-p1",
                "update": {
                    "sessionUpdate": "config_option_update",
                    "configOptions": [{"id": "model", "currentValue": "v2"}],
                },
            }
        )
        opts1 = ag1.tracker.session_config_options("chat-r31-p1")
        assert len(opts1) == 1
        assert opts1[0]["current_value"] == "v2"
        assert [c["value"] for c in opts1[0]["options"]] == ["v2"]
        assert [c["value"] for c in ag1._scope_known_config_meta["chat-r31-p1"]["model"]["options"]] == ["v2"]
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R31 P1-2: 跨轮重新入队后使用最新候选值 supervised 而非旧候选 ask
    consent_v1 = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    consent_v2 = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "supervised",
        "options": [{"value": "supervised", "name": "Supervised"}, {"value": "auto", "name": "Auto"}],
    }
    reader2 = asyncio.StreamReader()
    consent_values_2: List[Any] = []

    def _on_write2(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader2.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": "sid-r31-p2",
                                "modes": modes_ask,
                                "configOptions": [consent_v1],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_config_option" and isinstance(req_id, int):
            params = msg.get("params") or {}
            val = params.get("value")
            consent_values_2.append(val)
            if len(consent_values_2) == 1:
                frames = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {}},
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r31-p2",
                            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                        },
                    },
                ]
                reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            elif val == "supervised":
                reader2.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))
            else:
                reader2.feed_data(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32602, "message": "invalid option value"},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
        elif method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": [consent_v2]}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r31-p2",
                        "update": {"sessionUpdate": "config_option_update", "configOptions": []},
                    },
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc2 = _make_service(
        tmp_path / "r31_p2",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = _PipeWriter(_on_write2)  # type: ignore[assignment]
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)
    try:
        assert await ag2.connect("chat-r31-p2") == "sid-r31-p2"
        assert consent_values_2 == ["ask", "supervised"]
        assert "auto_mode_negotiated" not in ag2._session_record("chat-r31-p2")
    finally:
        reader2.feed_eof()
        conn2._reader.cancel()
        await asyncio.gather(conn2._reader, return_exceptions=True)
        ag2.connection = None
        await ag2.close()


@pytest.mark.asyncio
async def test_r32_mode_invalidation_keeps_available_modes_and_lookup_refreshes_category(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R32 P1-1/P1-2）：
    1) 跨轮撤销原生 mode 确认时，只清除 currentModeId 而保留 availableModes，下一轮仍能选出 ask 并发出 set_mode(ask)；
    2) lookup_meta 刷新配置项时同步用最新 known_config_meta 的 category 覆盖过期旧分类（如 thought_level -> mode），
       确保目标选择不会跳过该通道。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    consent_ask_auto = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }

    # 1. R32 P1-1: 跨轮原生 mode 漂移回 auto，保留 availableModes 并再次发出 set_mode(ask)
    reader1 = asyncio.StreamReader()
    mode_calls_1 = 0
    cfg_calls_1 = 0

    def _on_write1(msg: Dict[str, Any]) -> None:
        nonlocal mode_calls_1, cfg_calls_1
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader1.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": "sid-r32-p1",
                                "modes": modes_auto,
                                "configOptions": [consent_ask_auto],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_mode" and isinstance(req_id, int):
            mode_calls_1 += 1
            reader1.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))
        elif method == "session/set_config_option" and isinstance(req_id, int):
            cfg_calls_1 += 1
            if cfg_calls_1 == 1:
                frames = [
                    {"jsonrpc": "2.0", "id": req_id, "result": {}},
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r32-p1",
                            "update": {
                                "sessionUpdate": "config_option_update",
                                "configOptions": [consent_ask_auto],
                            },
                        },
                    },
                ]
                reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
            else:
                frames = [
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "configOptions": [{**consent_ask_auto, "currentValue": "ask"}],
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "sessionId": "sid-r32-p1",
                            "update": {"sessionUpdate": "current_mode_update", "currentModeId": "auto"},
                        },
                    },
                ]
                reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))

    svc1 = _make_service(
        tmp_path / "r32_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    try:
        assert await ag1.connect("chat-r32-p1") == "sid-r32-p1"
        assert mode_calls_1 == 2
        assert cfg_calls_1 == 2
        assert "auto_mode_negotiated" not in ag1._session_record("chat-r32-p1")
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R32 P1-2: lookup_meta 用最新 known_config_meta 的 category=mode 覆盖旧分类 thought_level
    consent_old_cat = {
        "id": "consent",
        "name": "Consent",
        "category": "thought_level",
        "currentValue": "low",
        "options": [{"value": "low", "name": "Low"}],
    }
    consent_new_mode = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "supervised", "name": "Supervised"}, {"value": "auto", "name": "Auto"}],
    }
    reader2 = asyncio.StreamReader()
    cfg_vals_2: List[Any] = []

    def _on_write2(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            frames = [
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r32-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [consent_ask_auto],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "sessionId": "sid-r32-p2",
                        "modes": modes_auto,
                        "configOptions": [consent_old_cat],
                    },
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r32-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [consent_new_mode],
                        },
                    },
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_config_option" and isinstance(req_id, int):
            params = msg.get("params") or {}
            cfg_vals_2.append(params.get("value"))
            reader2.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc2 = _make_service(
        tmp_path / "r32_p2",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = _PipeWriter(_on_write2)  # type: ignore[assignment]
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)
    try:
        assert await ag2.connect("chat-r32-p2") == "sid-r32-p2"
        assert cfg_vals_2 == ["supervised"]
        assert "auto_mode_negotiated" not in ag2._session_record("chat-r32-p2")
    finally:
        reader2.feed_eof()
        conn2._reader.cancel()
        await asyncio.gather(conn2._reader, return_exceptions=True)
        ag2.connection = None
        await ag2.close()


@pytest.mark.asyncio
async def test_r33_tracked_non_mode_category_and_boolean_to_select_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R33 P1-1/P1-2）：
    1) 已跟踪待核验的 consent 通道在中途被 config_option_update 改为 category=other、currentValue=ask 后，
       仍须保留显式确认路径并发出 set_config_option(consent, ask)，收到确认后建连成功；
    2) 旧 consent 同时为 type=boolean 与 category=thought_level，后续通知更新为 select/mode(supervised, auto)
       （包括显式 type=select 与 ACP v1 省略 type 两种写法）时，lookup_meta 同步刷新 type 与 category，
       正确发出 set_config_option(consent, supervised) 并建连成功。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    consent_mode_auto = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    consent_other_ask = {
        "id": "consent",
        "name": "Consent",
        "category": "other",
        "currentValue": "ask",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }

    # 1. R33 P1-1: set_mode(ask) 后紧跟 consent 改为 category=other/ask -> 仍发出 set_config_option(consent, ask) 并建连成功
    reader1 = asyncio.StreamReader()
    cfg_calls_1: List[Dict[str, Any]] = []

    def _on_write1(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            reader1.feed_data(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": "sid-r33-p1",
                                "modes": modes_auto,
                                "configOptions": [consent_mode_auto],
                            },
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
        elif method == "session/set_mode" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r33-p1",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [consent_other_ask],
                        },
                    },
                },
            ]
            reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_config_option" and isinstance(req_id, int):
            cfg_calls_1.append(dict(msg.get("params") or {}))
            reader1.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc1 = _make_service(
        tmp_path / "r33_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    try:
        assert await ag1.connect("chat-r33-p1") == "sid-r33-p1"
        assert any(p.get("configId") == "consent" and p.get("value") == "ask" for p in cfg_calls_1)
        assert "auto_mode_negotiated" not in ag1._session_record("chat-r33-p1")
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R33 P1-2: 旧 consent 为 boolean + thought_level，更新为 select/mode(supervised, auto)（含显式与省略 type）
    for variant, explicit_select in (("explicit", True), ("omitted", False)):
        consent_old_bool = {
            "id": "consent",
            "name": "Consent",
            "type": "boolean",
            "category": "thought_level",
            "currentValue": True,
        }
        consent_new_select: Dict[str, Any] = {
            "id": "consent",
            "name": "Consent",
            "category": "mode",
            "currentValue": "auto",
            "options": [{"value": "supervised", "name": "Supervised"}, {"value": "auto", "name": "Auto"}],
        }
        if explicit_select:
            consent_new_select["type"] = "select"
        reader2 = asyncio.StreamReader()
        cfg_vals_2: List[Any] = []
        sid_v = f"sid-r33-p2-{variant}"

        def _make_writer(
            r: asyncio.StreamReader, vals: List[Any], sid_val: str, old_opt: Dict[str, Any], new_opt: Dict[str, Any]
        ) -> Any:
            def _on_write(msg: Dict[str, Any]) -> None:
                method = msg.get("method")
                req_id = msg.get("id")
                if method == "session/new" and isinstance(req_id, int):
                    frames = [
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid_val,
                                "update": {
                                    "sessionUpdate": "config_option_update",
                                    "configOptions": [consent_mode_auto],
                                },
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "sessionId": sid_val,
                                "modes": modes_auto,
                                "configOptions": [old_opt],
                            },
                        },
                    ]
                    r.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
                elif method == "session/set_mode" and isinstance(req_id, int):
                    frames = [
                        {"jsonrpc": "2.0", "id": req_id, "result": {}},
                        {
                            "jsonrpc": "2.0",
                            "method": "session/update",
                            "params": {
                                "sessionId": sid_val,
                                "update": {
                                    "sessionUpdate": "config_option_update",
                                    "configOptions": [new_opt],
                                },
                            },
                        },
                    ]
                    r.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
                elif method == "session/set_config_option" and isinstance(req_id, int):
                    vals.append((msg.get("params") or {}).get("value"))
                    r.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

            return _on_write

        svc2 = _make_service(
            tmp_path / f"r33_p2_{variant}",
            monkeypatch,
            AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
        )
        ag2 = AcpAgent(svc2)
        await ag2.load()
        svc2.agent = ag2
        conn2 = ACPConnection(ag2._update)
        conn2.stdout = reader2
        conn2.stdin = _PipeWriter(_make_writer(reader2, cfg_vals_2, sid_v, consent_old_bool, consent_new_select))  # type: ignore[assignment]
        conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
        conn2._reader = asyncio.create_task(conn2._read_loop())
        ag2.connection = conn2
        ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
        ag2._remote_cwd = str(svc2.workspace)
        ag2.capabilities = dict(conn2.capabilities)
        try:
            assert await ag2.connect(f"chat-r33-p2-{variant}") == sid_v
            assert cfg_vals_2 == ["supervised"]
            assert "auto_mode_negotiated" not in ag2._session_record(f"chat-r33-p2-{variant}")
        finally:
            reader2.feed_eof()
            conn2._reader.cancel()
            await asyncio.gather(conn2._reader, return_exceptions=True)
            ag2.connection = None
            await ag2.close()


@pytest.mark.asyncio
async def test_r34_resume_omitted_type_keeps_select_and_fallback_respects_boolean(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R34 P1-1/P1-2）：
    1) 恢复曾记录 consent 为 boolean 的旧会话时，session/resume 返回 [] 后收到省略 type 的 select 通知（category=mode, auto, [ask, auto]），
       known_config_meta 应将其默认记录为 select，不被旧会话的 boolean 填回空位，成功发出 set_config_option(consent, ask) 并复用原 SID；
    2) 已跟踪但暂缺席工作列表的 consent 被最新通知改为 type=boolean 时，fallback 不得强转为 select 而向布尔项发送字符串，
       应先完成仍可切换的 gate=ask（恢复 consent 为 select 后再确认 consent=ask），顺利建连。
    """
    from src.agent.acp import ACPConnection

    class _PipeWriter:
        def __init__(self, on_write: Any) -> None:
            self._buf = bytearray()
            self._on_write = on_write

        def write(self, data: bytes) -> None:
            self._buf.extend(data)
            while b"\n" in self._buf:
                line, _, rest = self._buf.partition(b"\n")
                self._buf = bytearray(rest)
                if line.strip():
                    self._on_write(json.loads(line.decode("utf-8")))

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    # 1. R34 P1-1: 恢复会话旧 consent=boolean -> resume 返回 [] + 省略 type 的 consent=mode/auto -> 复用原 SID
    consent_bool = {"id": "consent", "name": "Consent", "type": "boolean", "currentValue": True}
    consent_mode_auto_no_type = {
        "id": "consent",
        "name": "Consent",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    reader1 = asyncio.StreamReader()
    cfg_calls_1: List[Dict[str, Any]] = []

    def _on_write1(msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/resume" and isinstance(req_id, int):
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {"configOptions": []}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r34-p1",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [consent_mode_auto_no_type],
                        },
                    },
                },
            ]
            reader1.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_config_option" and isinstance(req_id, int):
            cfg_calls_1.append(dict(msg.get("params") or {}))
            reader1.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc1 = _make_service(
        tmp_path / "r34_p1",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag1 = AcpAgent(svc1)
    await ag1.load()
    svc1.agent = ag1
    scope1 = "chat-r34-p1"
    ag1._session_record(scope1)["session_id"] = "sid-r34-p1"
    ag1._record_and_sync_config_options(scope1, [consent_bool])

    conn1 = ACPConnection(ag1._update)
    conn1.stdout = reader1
    conn1.stdin = _PipeWriter(_on_write1)  # type: ignore[assignment]
    conn1.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn1._reader = asyncio.create_task(conn1._read_loop())
    ag1.connection = conn1
    ag1._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag1._remote_cwd = str(svc1.workspace)
    ag1.capabilities = dict(conn1.capabilities)
    try:
        assert await ag1.connect(scope1) == "sid-r34-p1"
        assert any(p.get("configId") == "consent" and p.get("value") == "ask" for p in cfg_calls_1)
        assert "auto_mode_negotiated" not in ag1._session_record(scope1)
    finally:
        reader1.feed_eof()
        conn1._reader.cancel()
        await asyncio.gather(conn1._reader, return_exceptions=True)
        ag1.connection = None
        await ag1.close()

    # 2. R34 P1-2: fallback 尊重最新 boolean 类型，先完成 gate=ask 恢复 consent 为 select 再确认 consent=ask
    modes_auto = {
        "currentModeId": "auto",
        "availableModes": [{"id": "ask", "name": "Ask"}, {"id": "auto", "name": "Auto"}],
    }
    gate_auto = {
        "id": "gate",
        "name": "Gate",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    consent_other_bool = {
        "id": "consent",
        "name": "Consent",
        "type": "boolean",
        "category": "other",
        "currentValue": True,
    }
    reader2 = asyncio.StreamReader()
    cfg_seq_2: List[Tuple[str, Any]] = []
    consent_is_bool = False

    def _on_write2(msg: Dict[str, Any]) -> None:
        nonlocal consent_is_bool
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/new" and isinstance(req_id, int):
            frames = [
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r34-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [consent_mode_auto_no_type, gate_auto],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r34-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [gate_auto],
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"sessionId": "sid-r34-p2", "modes": modes_auto},
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_mode" and isinstance(req_id, int):
            consent_is_bool = True
            frames = [
                {"jsonrpc": "2.0", "id": req_id, "result": {}},
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sid-r34-p2",
                        "update": {
                            "sessionUpdate": "config_option_update",
                            "configOptions": [consent_other_bool, gate_auto],
                        },
                    },
                },
            ]
            reader2.feed_data(("".join(json.dumps(f) + "\n" for f in frames)).encode("utf-8"))
        elif method == "session/set_config_option" and isinstance(req_id, int):
            params = msg.get("params") or {}
            cid = str(params.get("configId") or "")
            val = params.get("value")
            cfg_seq_2.append((cid, val))
            if cid == "consent" and consent_is_bool:
                reader2.feed_data(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "error": {"code": -32602, "message": "boolean option rejects string"},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            elif cid == "gate":
                consent_is_bool = False
                reader2.feed_data(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {
                                    "configOptions": [
                                        {**gate_auto, "currentValue": "ask"},
                                        consent_mode_auto_no_type,
                                    ]
                                },
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            else:
                reader2.feed_data((json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {}}) + "\n").encode("utf-8"))

    svc2 = _make_service(
        tmp_path / "r34_p2",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag2 = AcpAgent(svc2)
    await ag2.load()
    svc2.agent = ag2
    conn2 = ACPConnection(ag2._update)
    conn2.stdout = reader2
    conn2.stdin = _PipeWriter(_on_write2)  # type: ignore[assignment]
    conn2.capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}
    conn2._reader = asyncio.create_task(conn2._read_loop())
    ag2.connection = conn2
    ag2._mount = {"type": "http", "url": "http://127.0.0.1:1/mcp"}
    ag2._remote_cwd = str(svc2.workspace)
    ag2.capabilities = dict(conn2.capabilities)
    try:
        assert await ag2.connect("chat-r34-p2") == "sid-r34-p2"
        assert cfg_seq_2 == [("gate", "ask"), ("consent", "ask")]
        assert "auto_mode_negotiated" not in ag2._session_record("chat-r34-p2")
    finally:
        reader2.feed_eof()
        conn2._reader.cancel()
        await asyncio.gather(conn2._reader, return_exceptions=True)
        ag2.connection = None
        await ag2.close()


@pytest.mark.asyncio
async def test_r35_boolean_option_blocks_previous_value_string_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归测试（R35 P1）：已跟踪配置项带有历史 previous_value="ask"，但最新缓存类型为 boolean 且暂缺席工作列表时，
    目标筛选不得把旧 previous_value="ask" 发给布尔项，应先切换仍可操作的 gate=ask，待对端恢复 consent 为 select 后再确认 consent=ask。
    """
    gate_auto = {
        "id": "gate",
        "name": "Gate",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    consent_restored_select = {
        "id": "consent",
        "name": "Consent",
        "type": "select",
        "category": "mode",
        "currentValue": "auto",
        "options": [{"value": "ask", "name": "Ask"}, {"value": "auto", "name": "Auto"}],
    }
    calls: List[Tuple[str, str, Any]] = []
    consent_is_bool = True

    class _BoolPrevValueConn(_GovernanceFakeACPConnection):
        capabilities = {"mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}}}

        async def request(self, method: str, params: Dict[str, Any], timeout: Optional[float] = None) -> Any:
            nonlocal consent_is_bool
            cid = str(params.get("configId") or "")
            val = params.get("value")
            calls.append((method, cid, val))
            if method == "session/set_config_option" and cid == "consent" and consent_is_bool:
                raise ACPRequestError({"code": -32602, "message": "boolean option rejects string"})
            if method == "session/set_config_option" and cid == "gate":
                consent_is_bool = False
                return {
                    "configOptions": [
                        {**gate_auto, "currentValue": "ask"},
                        consent_restored_select,
                    ]
                }
            return {}

    svc = _make_service(
        tmp_path / "r35_bool_prev",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    ag = AcpAgent(svc)
    await ag.load()
    svc.agent = ag
    conn = _BoolPrevValueConn(ag._update)
    known_meta: Dict[str, Dict[str, Any]] = {
        "consent": {
            "category": "mode",
            "type": "boolean",
            "options": [{"value": "auto", "name": "Auto"}],
        }
    }
    prev_neg = {
        "channels": [
            {
                "kind": "config",
                "id": "consent",
                "value": "auto",
                "previous_value": "ask",
            }
        ]
    }
    exited, _confirmed, _req, _work, _snaps = await ag._exit_permissive_modes_locked(
        conn,
        "sid-r35-1",
        {"configOptions": [gate_auto]},
        previous_negotiated=prev_neg,
        confirmation_meta={},
        known_config_meta=known_meta,
    )
    assert exited is True
    assert calls == [
        ("session/set_config_option", "gate", "ask"),
        ("session/set_config_option", "consent", "ask"),
    ]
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

    sep_writer = _DelayedDrainWriter(drain_delay=0.035)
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
