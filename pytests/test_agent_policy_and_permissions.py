"""ACP 工具权限策略、工作区路径校验、审批竞态与回收安全性测试。"""

from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from unittest.mock import Mock

import asyncio
import json

import pytest

from pytests.agent_test_helpers import (
    _FakeMCPServer,
    _GovernanceFakeACPConnection,
    _make_service,
    _wait_for_permission_waiters,
)
from src.agent.acp import ACPConnection
from src.agent.acp_agent import AcpAgent
from src.agent.config import AgentConfig
from src.agent.policy import (
    auto_allow_decision,
    evaluate_permission_policy,
    extract_changed_paths,
    is_within_workspace,
    pick_permission_option,
)
from src.webui.routers import agent as agent_router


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

    monkeypatch.setattr("src.agent.acp_session_pool.ACPConnection", factory)
    monkeypatch.setattr("src.agent.acp_agent.ToolMCPServer", _FakeMCPServer)

    agent = AcpAgent(service)
    await agent.load()
    service.agent = agent
    await agent.enqueue("帮我更新笔记", reply_to="chat_a")
    batch = list(agent.inbox)

    run_task = asyncio.create_task(agent.run_batch("chat_a", batch))
    await asyncio.wait_for(perm_requested.wait(), 2.0)
    assert agent.current_turn_token("chat_a") is not None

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
        "src.agent.acp_session_pool.ACPConnection",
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

    monkeypatch.setattr("src.agent.acp_session_pool.ACPConnection", factory)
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
    monkeypatch.setattr("src.agent.acp_session_pool.ACPConnection", _GovernanceFakeACPConnection)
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
    register = Mock(wraps=ag_prep.register_scope_turn)
    monkeypatch.setattr(ag_prep, "register_scope_turn", register)
    svc_prep._start_scope_turn(ag_prep, "chat_p", batch)
    token = svc_prep._active_turn_tokens["chat_p"]
    assert ag_prep.current_turn_token("chat_p") == token
    await asyncio.wait_for(ctx_entered.wait(), timeout=2.0)
    register.assert_called_once_with("chat_p", token)
    await svc_prep.cancel_task(scope_key="chat_p")
    assert ag_prep.current_turn_token("chat_p") is None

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
