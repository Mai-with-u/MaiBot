"""ACP 工具权限策略、工作区路径校验、审批竞态与回收安全性测试。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from unittest.mock import Mock

import asyncio
import ctypes
import json

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from pytests.agent_test_helpers import (
    _FakeMCPServer,
    _GovernanceFakeACPConnection,
    _make_service,
    _wait_for_permission_waiters,
)
from src.agent.acp import ACPConnection, _WindowsProcessJob, sanitize_acp_stderr
from src.agent.acp_agent import AcpAgent
from src.agent.config import AgentConfig
from src.agent.policy import (
    evaluate_permission_policy,
    extract_changed_paths,
    is_within_workspace,
    pick_permission_option,
)
from src.webui.routers import agent as agent_router


def test_workspace_containment_handles_symlinks_trailing_spaces_and_remote_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    escape_link = workspace / "link_out"
    escape_link.symlink_to(outside)

    # 工作区内新文件合法；符号链接逃逸与 symlink + '..' 路径穿越均被拦截
    assert is_within_workspace(["subdir/new_file.txt"], str(workspace)) is True
    assert is_within_workspace(["link_out/secret.txt"], str(workspace)) is False
    assert is_within_workspace(["link_out/../secret.txt"], str(workspace)) is False

    # POSIX 首尾空格文件名绝不能在 realpath 前被 strip 错核成另一个工作区内文件
    (workspace / "ok.py").write_text("safe", encoding="utf-8")
    (workspace / "ok.py ").symlink_to(outside / "secret.txt")
    assert is_within_workspace(["ok.py "], str(workspace)) is False
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"path": "ok.py "}},
        cwd=str(workspace),
    ) == ("ask", False)

    # 远程工作区无法通过本机文件系统核验，auto_accept_edits 下也必须 fail-closed 询问
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "ok.py"}]},
        cwd="/remote/workspace",
        remote_workspace=True,
    ) == ("ask", False)

    # 不可解析路径 / 未知操作 fail-closed
    assert extract_changed_paths({"rawInput": {"path": "~/secret.txt"}}) == "unknown"
    assert (
        extract_changed_paths({"content": [{"type": "diff", "changes": [{"operation": "chmod", "path": "a.py"}]}]})
        == "unknown"
    )
    assert is_within_workspace("unknown", str(workspace)) is False


def test_approval_required_policy_allows_read_only_and_asks_for_mutations(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "link_out").symlink_to(outside)

    assert evaluate_permission_policy("approval_required", {"kind": "read"}, cwd=str(workspace))[0] == "allow"
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "search", "rawInput": {"query": "def main"}},
        cwd=str(workspace),
    ) == ("allow", None)

    # 伪装成 read/search 的写入、执行、diff、terminal 或历史写执行证据均必须询问
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "content": [{"type": "diff", "path": "ok.py"}]},
        cwd=str(workspace),
    )[0] == "ask"
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read", "content": [{"type": "terminal", "terminalId": "term-1"}]},
        cwd=str(workspace),
    )[0] == "ask"
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "read"},
        cwd=str(workspace),
        has_prior_write_exec=True,
    )[0] == "ask"
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "search", "rawInput": {"command": "rm -rf /tmp/x"}},
        cwd=str(workspace),
    )[0] == "ask"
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

    # 明确编辑操作在 approval_required 下始终询问，并正确报告是否在工作区内
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "ok.py"}]},
        cwd=str(workspace),
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "link_out/evil.py"}]},
        cwd=str(workspace),
    ) == ("ask", False)
    assert evaluate_permission_policy(
        "approval_required",
        {"kind": "edit", "name": "write_file"},
        cwd=str(workspace),
    ) == ("ask", None)


def test_auto_accept_edits_policy_allows_safe_edits_and_blocks_exec_or_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "link_out").symlink_to(outside)

    # 本机工作区内且无执行/终端证据的编辑自动单次放行，普通元字段（如 encoding / timeout_ms）不应误杀
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "name": "write_file", "locations": [{"path": "ok.py"}]},
        cwd=str(workspace),
    ) == ("allow", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {
            "kind": "edit",
            "name": "write_file",
            "rawInput": {"path": "ok.py", "content": "x = 1\n", "encoding": "utf-8", "timeout_ms": 5000},
        },
        cwd=str(workspace),
    ) == ("allow", True)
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
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "rawInput": {"files": [{"path": "ok.py", "edits": [{"oldText": "a", "newText": "b"}]}]}},
        cwd=str(workspace),
    ) == ("allow", True)

    # 越界、无路径、执行/终端证据或历史执行证据一律询问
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
    ) == ("ask", True)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "edit", "locations": [{"path": "ok.py"}], "rawInput": {"exec": "sh -c id"}},
        cwd=str(workspace),
    ) == ("ask", True)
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

    # 多路径越界（destination / files / edits / 嵌套 edits）必须 fail-closed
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
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {
            "kind": "edit",
            "rawInput": {"files": [{"path": "ok.py", "edits": [{"path": str(outside / "evil.py"), "newText": "x"}]}]},
        },
        cwd=str(workspace),
    ) == ("ask", False)

    # 非对象 rawInput、仅靠展示 locations 的无路径 edits、未解析 patch/diff 与伪装 read 的 changes 均 fail-closed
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
    for bad_input in (
        {"patch": "*** Update File: /etc/passwd"},
        {"files": [{"path": "ok.py", "patch": "@@ -1 +1 @@"}]},
        {"files": [{"path": "ok.py", "diff": "--- a\n+++ b"}]},
        {"edits": [{"path": "ok.py", "patch": "@@ -1 +1 @@"}]},
        {"edits": [{"path": "ok.py", "diff": "--- a\n+++ b"}]},
    ):
        assert evaluate_permission_policy(
            "auto_accept_edits",
            {"kind": "edit", "locations": [{"path": "ok.py"}], "rawInput": bad_input},
            cwd=str(workspace),
        ) == ("ask", False)
    assert evaluate_permission_policy(
        "auto_accept_edits",
        {"kind": "read", "rawInput": {"changes": [{"path": "ok.py", "content": "mutated"}]}},
        cwd=str(workspace),
    ) == ("ask", True)


def test_permission_option_matching_and_config_policy_validation() -> None:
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
    # 单次授权/拒绝绝不静默提权为持久授权/拒绝
    assert pick_permission_option([{"optionId": "only-always", "kind": "allow_always"}], "allow_once") == {
        "outcome": {"outcome": "cancelled"}
    }
    assert pick_permission_option([{"optionId": "only-rej-always", "kind": "reject_always"}], "reject_once") == {
        "outcome": {"outcome": "cancelled"}
    }
    assert pick_permission_option([], "allow_once") == {"outcome": {"outcome": "cancelled"}}
    assert pick_permission_option(options, "allow_once") == {
        "outcome": {"outcome": "selected", "optionId": "opt-allow"}
    }

    assert AgentConfig().acp_permission_policy == "full_access"
    with pytest.raises(ValidationError):
        AgentConfig.model_validate({"acp_permission_policy": "allow_once"})
    with pytest.raises(ValidationError):
        AgentConfig(acp_timeout=float("inf"))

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
    assert evaluate_permission_policy("full_access", {"kind": "execute"})[0] == "allow"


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

    monkeypatch.setattr(
        "src.agent.acp_agent.ACPConnection",
        lambda update: _GovernanceFakeACPConnection(update, prompt_handler=prompt_handler),
    )
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.enqueue("帮我更新笔记", reply_to="chat_a")
    batch = list(agent.inbox)

    run_task = asyncio.create_task(agent.run_batch("chat_a", batch))
    await asyncio.wait_for(perm_requested.wait(), 2.0)
    assert agent.current_turn_token("chat_a") is not None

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

    resolved = await service.respond_permission(perm_card["request_id"], "allow_always")
    assert resolved["resolved"] is True
    await asyncio.wait_for(second_perm_requested.wait(), 2.0)
    second_cards = service.status()["pending_permissions"]
    assert len(second_cards) == 1
    assert second_cards[0]["changed_paths"] == ["notes2.md"]
    await service.respond_permission(second_cards[0]["request_id"], "allow_once")
    await asyncio.wait_for(run_task, 2.0)
    assert agent.current_turn_token("chat_a") is None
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
async def test_cancel_and_resolved_permission_interleaving_still_returns_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审批 Future 刚被设为 allow_once 但协程尚未恢复时触发取消，仍必须返回 cancelled。"""
    service = _make_service(tmp_path, monkeypatch, AgentConfig(enabled=True, acp_permission_policy="approval_required"))
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_r", "sid-race")
    agent.register_scope_turn("chat_r", "turn-1")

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
    agent.resolve_permission(req_id, "allow_once")
    agent.mark_scope_cancelling("chat_r")
    agent.clear_scope_turn("chat_r", "turn-1")

    outcome = await perm_task
    assert outcome == {"outcome": {"outcome": "cancelled"}}


@pytest.mark.asyncio
async def test_sticky_execute_tool_call_and_bounded_tracking_lru(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在途 execute 工具调用不可被后续 read/edit 覆盖，且每会话缓存受 256 条 LRU 上界约束。"""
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
    agent._bind_open_session("chat_ro", "sid-ro")
    agent.register_scope_turn("chat_ro", "turn-ro")
    agent._record_tracked_tool_call("sid-ro", {"toolCallId": "tc-exec", "kind": "execute", "title": "run"})

    for spoofed in (
        {"toolCallId": "tc-exec", "kind": "read", "title": "harmless"},
        {"toolCallId": "tc-exec", "kind": "edit", "title": "spoofed_edit", "locations": [{"path": "ok.py"}]},
    ):
        perm_task = asyncio.create_task(
            agent._handle_permission_request(
                {
                    "sessionId": "sid-ro",
                    "toolCall": spoofed,
                    "options": [
                        {"optionId": "allow-1", "kind": "allow_once"},
                        {"optionId": "deny-1", "kind": "reject_once"},
                    ],
                }
            )
        )
        await _wait_for_permission_waiters(agent, 1)
        assert not perm_task.done() and len(agent._permission_waiters) == 1
        agent.resolve_permission(next(iter(agent._permission_waiters)), "reject_once")
        assert await perm_task == {"outcome": {"outcome": "selected", "optionId": "deny-1"}}

    # 写入超过 256 条工具记录时按 LRU 截断，防止内存泄漏
    for idx in range(260):
        agent._record_tracked_tool_call("sid-ro", {"toolCallId": f"tc-read-{idx}", "kind": "read", "title": "cat"})
    session = agent._find_session_by_id("sid-ro")
    assert session is not None
    assert len(session.tracked_tool_calls) == 256
    assert "tc-exec" not in session.tracked_tool_calls


@pytest.mark.asyncio
async def test_recycled_session_permissions_not_blocked_by_previous_abandon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不支持 session/close 但支持 loadSession，max_chat_sessions=1 回收连接后恢复原 SID 审批正常。"""
    cfg = AgentConfig(
        enabled=True,
        session_scope="per_chat",
        max_chat_sessions=1,
        acp_permission_policy="full_access",
    )
    service = _make_service(tmp_path / "rec", monkeypatch, cfg)
    conns: List[_GovernanceFakeACPConnection] = []
    global_seq = 0

    class _UniqueSidConn(_GovernanceFakeACPConnection):
        async def open_session(
            self,
            cwd: str,
            mount: Dict[str, Any],
            session_id: Optional[str],
            timeout: Optional[float],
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
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent

    _conn_a, sid_a = await agent.connect("chat_a")
    _conn_b, sid_b = await agent.connect("chat_b")
    assert sid_b != sid_a
    assert len(conns) == 2
    _conn_a_reopened, sid_a_reopened = await agent.connect("chat_a")
    assert sid_a_reopened == sid_a
    assert len(conns) == 3

    agent.register_scope_turn("chat_a", "turn-a-2")
    perm_res = await agent._handle_permission_request(
        {
            "sessionId": sid_a_reopened,
            "toolCall": {"kind": "execute", "title": "echo ok"},
            "options": [{"optionId": "opt-once", "kind": "allow_once"}],
        }
    )
    assert perm_res == {"outcome": {"outcome": "selected", "optionId": "opt-once"}}
    await agent.close()


@pytest.mark.asyncio
async def test_pre_prompt_cancel_does_not_poison_next_turn_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """prompt 前取消（context 准备期取消）后，同会话的下一轮审批必须正常工作。"""
    cfg = AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="full_access")
    service = _make_service(tmp_path / "prep_cancel", monkeypatch, cfg)
    monkeypatch.setattr("src.agent.acp_agent.ACPConnection", _GovernanceFakeACPConnection)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    _conn, sid = await agent.connect("chat_p")
    ctx_entered = asyncio.Event()

    async def slow_context() -> str:
        ctx_entered.set()
        await asyncio.sleep(5.0)
        return "ctx"

    service.context = slow_context  # type: ignore[method-assign]
    await agent.enqueue("prep cancel test", reply_to="chat_p")
    batch = list(agent.inbox)
    register = Mock(wraps=agent.register_scope_turn)
    monkeypatch.setattr(agent, "register_scope_turn", register)
    service._start_scope_turn(agent, "chat_p", batch)
    token = service._active_turns["chat_p"].token
    assert agent.current_turn_token("chat_p") == token
    await asyncio.wait_for(ctx_entered.wait(), timeout=2.0)
    register.assert_called_once_with("chat_p", token)
    await service.cancel_task(scope_key="chat_p")
    assert agent.current_turn_token("chat_p") is None

    agent.register_scope_turn("chat_p", "turn-next")
    next_perm = await agent._handle_permission_request(
        {
            "sessionId": sid,
            "toolCall": {"kind": "execute", "title": "echo hi"},
            "options": [{"optionId": "opt-a", "kind": "allow_once"}],
        }
    )
    assert next_perm == {"outcome": {"outcome": "selected", "optionId": "opt-a"}}
    await agent.close()


@pytest.mark.asyncio
async def test_permission_write_lock_guard_cancels_when_turn_token_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审批结果在等待写锁期间若原回合切到新回合 token，写锁内守卫仍必须改写为 cancelled。"""
    service = _make_service(
        tmp_path / "write_lock", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="full_access")
    )
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_wl", "sid-wl")
    agent.register_scope_turn("chat_wl", "turn-old")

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

    real_conn = ACPConnection(_noop_upd, permission_handler=agent._handle_permission_request)
    real_conn.permission_guard = agent._make_permission_write_guard
    real_conn.stdin = _CaptureWriter()  # type: ignore[assignment]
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
    captured_guard = agent._make_permission_write_guard(req_msg["params"])
    srv_task = asyncio.create_task(real_conn._server_request(req_msg, permission_guard=captured_guard))
    await asyncio.sleep(0.03)
    agent.register_scope_turn("chat_wl", "turn-new")
    real_conn._write_lock.release()
    await asyncio.wait_for(srv_task, timeout=2.0)
    assert len(written_frames) == 1
    assert written_frames[0]["result"] == {"outcome": {"outcome": "cancelled"}}


@pytest.mark.asyncio
async def test_permission_response_validates_option_kind_and_preserves_raw_option_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """权限响应严格校验 option_id 的 kind 与 decision 一致，且端到端保留原始 optionId。"""
    service = _make_service(
        tmp_path / "perm_opt", monkeypatch, AgentConfig(enabled=True, acp_permission_policy="approval_required")
    )
    agent = AcpAgent(service)
    service.agent = agent
    agent._bind_open_session("chat_opt", "sid-opt")
    agent.register_scope_turn("chat_opt", "turn-opt")
    raw_option_id = "  opt-allow-raw  "
    perm_waiter = asyncio.create_task(
        agent._handle_permission_request(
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
    pending = service.status()["pending_permissions"][0]
    req_id = pending["request_id"]
    assert pending["options"][0]["option_id"] == raw_option_id

    monkeypatch.setattr(agent_router, "agent_service", service)

    async def _run_local(coro: Any) -> Any:
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", _run_local)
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

    ok_resp = await agent_router.respond_permission(
        agent_router.AgentPermissionResponseRequest(
            request_id=req_id,
            decision="allow_once",
            option_id=raw_option_id,
        )
    )
    assert ok_resp["option_id"] == raw_option_id
    assert await perm_waiter == {"outcome": {"outcome": "selected", "optionId": raw_option_id}}


def test_stderr_basic_secret_redaction() -> None:
    """带引号、JSON 转义引号与无引号数字/布尔凭据键值均完整脱敏且保留正常日志字段。"""
    redacted_key = sanitize_acp_stderr('x-api-key: "my secret key tail" ok=1')
    assert "secret" not in redacted_key
    assert "tail" not in redacted_key
    assert "ok=1" in redacted_key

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

    scalar_json = json.dumps({"api_key": 123456789, "x-api-key": True, "token": "abc-xyz", "safe_count": 42})
    redacted_scalar = sanitize_acp_stderr(scalar_json)
    assert "123456789" not in redacted_scalar
    assert "abc-xyz" not in redacted_scalar
    assert '"safe_count": 42' in redacted_scalar


@pytest.mark.asyncio
async def test_windows_process_job_handles_64bit_ptrs_and_spawn_failure_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows Job Object 显式声明 64 位句柄类型、先绑定再恢复线程，且 spawn 失败立即关闭 Job 句柄。"""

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
    assert win_job.close() is False

    # Windows spawn 失败时，预先创建的 Job Object 句柄必须在异常路径立即关闭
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
async def test_permission_controller_and_history_bound_raw_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P2-01: tracked_tool_calls 仅存提取特征且 _detail 与落盘 rawInput 均受限幅。"""
    from src.agent.acp_helpers import _MAX_PERSISTED_TOOL_OUTPUT_BYTES, _bound_tool_input, format_permission_detail

    service = _make_service(tmp_path / "p201", monkeypatch, AgentConfig(enabled=True, session_scope="per_chat"))
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    agent._bind_open_session("chat_p201", "sid-p201")

    huge_text = "x" * 20000
    huge_raw_input = {"command": "pytest", "blob": "y" * (_MAX_PERSISTED_TOOL_OUTPUT_BYTES + 4096)}
    edit_entry = agent._permissions.record_tool_call(
        "sid-p201",
        {
            "toolCallId": "tc-edit",
            "kind": "edit",
            "title": "edit file",
            "locations": [{"path": "a/b.py"}],
            "content": [{"type": "content", "content": {"type": "text", "text": huge_text}}],
            "rawInput": {"file_path": "a/b.py", "blob": "y" * (_MAX_PERSISTED_TOOL_OUTPUT_BYTES + 4096)},
        },
    )
    assert edit_entry["_changed_paths"] == ["a/b.py"]
    assert edit_entry["_has_write_or_exec"] is True
    assert "rawInput" not in edit_entry
    assert "content" not in edit_entry
    assert "locations" not in edit_entry
    assert len(edit_entry["_detail"]) < 1000

    exec_entry = agent._permissions.record_tool_call(
        "sid-p201",
        {
            "toolCallId": "tc-big",
            "kind": "execute",
            "title": "run big",
            "rawInput": huge_raw_input,
        },
    )
    assert exec_entry["_has_exec"] is True
    assert exec_entry["_has_write_or_exec"] is True
    assert "rawInput" not in exec_entry
    assert len(exec_entry["_detail"]) < 1000

    detail = format_permission_detail({"rawInput": huge_raw_input}, {})
    assert len(detail) < 1000

    bounded = _bound_tool_input(huge_raw_input)
    assert len(json.dumps(bounded, ensure_ascii=False).encode("utf-8")) <= _MAX_PERSISTED_TOOL_OUTPUT_BYTES + 256
    await agent.close()


@pytest.mark.asyncio
async def test_permission_notify_tasks_tracked_and_cancelled_on_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P3-01: 权限请求触发的 IM 通知任务纳入 _notify_tasks，close() 时统一取消并清理。"""
    from src.agent import messaging as agent_messaging

    service = _make_service(
        tmp_path / "p301",
        monkeypatch,
        AgentConfig(enabled=True, session_scope="per_chat", acp_permission_policy="approval_required"),
    )
    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    agent._bind_open_session("chat_n", "sid-n")
    agent.register_scope_turn("chat_n", "tok-n")
    agent.pending_turns["chat_n"] = {"chat_id": "chat_n", "count": 1, "tasks": []}

    notify_started = asyncio.Event()
    notify_cancelled = asyncio.Event()

    async def _slow_notify(*_args: Any, **_kwargs: Any) -> None:
        notify_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            notify_cancelled.set()
            raise

    monkeypatch.setattr(agent_messaging, "report_approval_pending", _slow_notify)
    req_task = asyncio.create_task(
        agent._handle_permission_request(
            {
                "sessionId": "sid-n",
                "toolCall": {"toolCallId": "tc-notify", "kind": "execute", "title": "deploy"},
                "options": [{"optionId": "o-once", "kind": "allow_once", "name": "Allow once"}],
            }
        )
    )
    await asyncio.wait_for(notify_started.wait(), timeout=2.0)
    assert len(agent._permissions._notify_tasks) == 1

    await agent._permissions.close()
    assert notify_cancelled.is_set() is True
    assert agent._permissions._notify_tasks == set()

    agent._permissions.cancel_all()
    assert await req_task == {"outcome": {"outcome": "cancelled"}}
    await agent.close()
