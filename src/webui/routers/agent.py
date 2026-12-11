"""外接 Agent 状态、多会话观测、消息和队列控制。"""

from typing import Any, Dict, List, Literal, Union

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from src.agent.acp import ACPWriteTimeoutError
from src.agent.service import agent_service
from src.agent.tracker import DIRECT_SCOPE_KEY, SHARED_SCOPE_KEY, resolve_record_scope
from src.chat.message_receive.chat_manager import chat_manager
from src.common.runtime_loop import run_on_main_loop

router = APIRouter(prefix="/agent", tags=["agent"])


class AgentControl(BaseModel):
    operation: Literal["pause", "resume"]


class AgentCancelRequest(BaseModel):
    task_id: str = ""
    scope_key: str = ""


class AgentSessionResetRequest(BaseModel):
    scope_key: str = ""


class AgentMessage(BaseModel):
    text: str
    scope_key: str = ""
    reply_to_chat: bool = False


class AgentPermissionResponseRequest(BaseModel):
    request_id: str
    decision: Literal["allow_once", "allow_always", "reject_once", "reject_always"]
    option_id: str = ""


class AgentSessionModeRequest(BaseModel):
    scope_key: str = ""
    mode_id: str


class AgentSessionConfigRequest(BaseModel):
    scope_key: str = ""
    config_id: str
    value: Union[str, bool]


def _decorate_event_chat_names(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    decorated: List[Dict[str, Any]] = []
    for record in records:
        item = dict(record)
        chat_id = str(item.get("chat_id") or item.get("reply_to") or "")
        scope_key = str(item.get("scope_key") or "")
        if chat_id:
            item["chat_id"] = chat_id
        name_lookup_id = chat_id or (
            scope_key if scope_key and scope_key not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY} else ""
        )
        if name_lookup_id:
            chat_name = agent_service.resolve_chat_name(name_lookup_id)
            if chat_name:
                item["chat_name"] = chat_name
        decorated.append(item)
    return decorated


@router.get("")
async def status() -> Dict[str, Any]:
    async def snapshot() -> Dict[str, Any]:
        return agent_service.status()

    return await run_on_main_loop(snapshot())


@router.post("/control")
async def control(request: AgentControl) -> Dict[str, Any]:
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动，请先启用 agent.enabled。")
    return await run_on_main_loop(agent_service.control(request.operation))


@router.post("/cancel")
async def cancel_task(request: AgentCancelRequest) -> Dict[str, Any]:
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动，请先启用 agent.enabled。")
    try:
        return await run_on_main_loop(agent_service.cancel_task(task_id=request.task_id, scope_key=request.scope_key))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/sessions/reset")
async def reset_session(request: AgentSessionResetRequest) -> Dict[str, Any]:
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动，请先启用 agent.enabled。")
    try:
        return await run_on_main_loop(agent_service.reset_session(scope_key=request.scope_key))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/permissions/respond")
async def respond_permission(request: AgentPermissionResponseRequest) -> Dict[str, Any]:
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动，请先启用 agent.enabled。")
    try:
        return await run_on_main_loop(
            agent_service.respond_permission(
                request_id=request.request_id,
                decision=request.decision,
                option_id=request.option_id,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/sessions/mode")
async def set_session_mode(request: AgentSessionModeRequest) -> Dict[str, Any]:
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动，请先启用 agent.enabled。")
    if not request.mode_id.strip():
        raise HTTPException(status_code=422, detail="mode_id 不能为空")
    try:
        return await run_on_main_loop(
            agent_service.set_session_mode(scope_key=request.scope_key, mode_id=request.mode_id.strip())
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (asyncio.TimeoutError, ACPWriteTimeoutError) as exc:
        raise HTTPException(status_code=504, detail="外部 Agent 模式切换响应超时。") from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/sessions/config")
async def set_session_config(request: AgentSessionConfigRequest) -> Dict[str, Any]:
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动，请先启用 agent.enabled。")
    if not request.config_id.strip():
        raise HTTPException(status_code=422, detail="config_id 不能为空")
    try:
        return await run_on_main_loop(
            agent_service.set_session_config(
                scope_key=request.scope_key,
                config_id=request.config_id.strip(),
                value=request.value,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (asyncio.TimeoutError, ACPWriteTimeoutError) as exc:
        raise HTTPException(status_code=504, detail="外部 Agent 配置项切换响应超时。") from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/events")
async def events(after: int = 0, generation: str = "") -> Dict[str, Any]:
    if after < 0:
        raise HTTPException(status_code=422, detail="after 不能为负数")

    async def snapshot() -> Dict[str, Any]:
        if agent_service.agent is None:
            return {
                "events": [],
                "queued": [],
                "state": "disabled",
                "error": agent_service.error,
                "pending": False,
                "backend": "acp",
                "history_generation": "",
                "history_base_index": 0,
                "history_next_index": 0,
                "history_reset": False,
                "session_scope": (
                    "shared" if agent_service.config.connection == "dsh_desktop" else agent_service.config.session_scope
                ),
                "permission_policy": agent_service.config.acp_permission_policy,
                "max_concurrent_turns": agent_service.config.max_concurrent_turns,
                "active_turns_count": 0,
                "sessions": [],
                "active_tasks": [],
                "queued_tasks": [],
                "recent_tasks": [],
                "pending_permissions": [],
            }
        agent = agent_service.require_agent()
        # 先取队列，再读原子历史快照；输入即使此时被消费，也只会重复而不会漏掉，前端按 ID 合并。
        queued = _decorate_event_chat_names(
            [
                {
                    "index": -1,
                    **record,
                    "scope_key": resolve_record_scope(
                        record, agent.scope_key_for, uses_per_chat=agent.uses_per_chat_sessions
                    ),
                }
                for record in agent.inbox
            ]
        )
        raw_events, base_idx, next_idx, history_reset, history_generation = await asyncio.to_thread(
            agent.history.snapshot_events, after, client_generation=generation
        )
        tracked = agent.tracker.snapshot(
            inbox=agent.inbox,
            scope_resolver=agent.scope_key_for,
            chat_name_resolver=agent_service.resolve_chat_name,
            uses_per_chat=agent.uses_per_chat_sessions,
        )
        return {
            "events": _decorate_event_chat_names(raw_events),
            "state": "paused" if agent_service.paused else agent.state,
            "error": agent_service.error,
            "backend": agent.backend,
            "pending": agent.pending is not None,
            "queued": queued,
            "history_generation": history_generation,
            "history_base_index": base_idx,
            "history_next_index": next_idx,
            "history_reset": history_reset,
            "session_scope": agent.effective_session_scope,
            "permission_policy": agent_service.config.acp_permission_policy,
            "max_concurrent_turns": agent.effective_max_concurrent_turns,
            "active_turns_count": len(agent_service._active_turns),
            "legacy_shared_session_present": agent.has_legacy_shared_session,
            "sessions": tracked["sessions"],
            "active_tasks": tracked["active_tasks"],
            "queued_tasks": tracked["queued_tasks"],
            "recent_tasks": tracked["recent_tasks"],
            "pending_permissions": tracked["pending_permissions"],
        }

    return await run_on_main_loop(snapshot())


@router.post("/message")
async def message(request: AgentMessage) -> Dict[str, Any]:
    if not request.text.strip():
        raise HTTPException(status_code=422, detail="消息不能为空")
    if agent_service.agent is None:
        raise HTTPException(status_code=409, detail="Agent 未启动")

    scope_key = request.scope_key.strip()
    target_scope = ""
    reply_to = ""
    if scope_key and scope_key not in {SHARED_SCOPE_KEY, DIRECT_SCOPE_KEY}:
        if scope_key not in chat_manager.sessions:
            raise HTTPException(status_code=400, detail="目标聊天流不存在或尚未加载。")
        target_scope = scope_key
        # 仅当用户在 WebUI 显式勾选“回传至原聊天”时才设置 reply_to，避免误向群聊发言。
        if request.reply_to_chat:
            reply_to = scope_key

    async def enqueue() -> Dict[str, Any]:
        agent = agent_service.require_agent()
        resolved_scope = (
            target_scope if (target_scope and agent.uses_per_chat_sessions) else agent.scope_key_for(reply_to)
        )
        chat_id_for_meta = target_scope if target_scope else reply_to
        chat_name = agent_service.resolve_chat_name(chat_id_for_meta) if chat_id_for_meta else ""
        enqueue_text = request.text
        if reply_to:
            target_label = chat_name or reply_to
            enqueue_text = (
                f"[传话 WebUI，目标聊天 {target_label}，回复目标 {reply_to}]\n"
                f"{request.text}\n"
                f"操作者在 WebUI 开启了回传：请通过 {agent_service.relay_tool} 向目标 {reply_to} 回复结果。"
            )
        return {
            "id": await agent.enqueue(enqueue_text, reply_to=reply_to, scope_key=target_scope),
            "backend": agent.backend,
            "scope_key": resolved_scope,
            "chat_id": reply_to,
            "chat_name": chat_name,
            "reply_to_chat": bool(reply_to),
        }

    return await run_on_main_loop(enqueue())
