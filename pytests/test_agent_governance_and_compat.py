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

    # 伪装成 read 的结构化 changes / 编辑元数据 / 文本补丁证据不得在 auto_accept_edits/approval_required 下误判为纯只读
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "read", "rawInput": {"changes": [{"path": "ok.py", "content": "mutated"}]}},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "rawInput": {"path": "ok.py", "old_str": "a", "new_str": "b"}},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "rawInput": {"path": "ok.py", "text": "@@ -1 +1 @@\n-a\n+b"}},
        cwd=str(workspace),
    ) == ("ask", True)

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
    assert AgentConfig.model_validate({"acp_permission_policy": "auto"}).acp_permission_policy == "auto_accept_edits"
    assert auto_allow_decision("full_access") == "allow_once"
    assert auto_allow_decision("auto_accept_edits") == "allow_once"
    assert auto_allow_decision("approval_required") == "allow_once"
    assert evaluate_permission_policy("full_access", {"kind": "execute"})[0] == "allow"
    assert pick_permission_option(options, auto_allow_decision("full_access")) == {
        "outcome": {"outcome": "selected", "optionId": "opt-allow"}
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
            "options": [{"optionId": "opt-once", "kind": "allow_once"}],
        }
    )
    assert perm_res == {"outcome": {"outcome": "selected", "optionId": "opt-once"}}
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
            "options": [{"optionId": "opt-a", "kind": "allow_once"}],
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
    # 预先占住 _write_lock，让 _server_request 在拿到 allow_once 结果后阻塞在写锁外。
    await real_conn._write_lock.acquire()
    req_msg = {
        "jsonrpc": "2.0",
        "id": 99,
        "method": "session/request_permission",
        "params": {
            "sessionId": "sid-wl",
            "toolCall": {"kind": "execute", "title": "run"},
            "options": [{"optionId": "opt-allow", "kind": "allow_once"}],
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

    async def _fake_report_approval(_svc: Any, target: str, tool_title: str) -> None:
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

    class _NoAutoConn:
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
    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _NoAutoConn)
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

    async def _fake_report3(_svc: Any, target: str, tool_title: str) -> None:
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
