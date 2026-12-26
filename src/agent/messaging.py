"""独立 Agent 与 IM 共用的适配层：真实会话查询、传话和图片引用。"""

from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence
from uuid import uuid4

import asyncio
import json
import time

from src.chat.message_receive.chat_manager import BotChatSession, chat_manager
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import ImageComponent, ReplyComponent
from src.common.prompt_i18n import load_prompt

if TYPE_CHECKING:
    from .service import AgentService

MAX_IMAGE_FALLBACK_SCAN_MESSAGES = 200


def resolve_chat(session_id: str) -> BotChatSession:
    session = chat_manager.sessions.get(session_id)
    if session is None:
        raise ValueError("找不到真实聊天流，请使用聊天列表工具查询。")
    return session


def chats() -> List[Dict[str, Any]]:
    return [
        {
            "session_id": session.session_id,
            "name": chat_manager.get_session_name(session.session_id),
            "platform": session.platform,
            "last_active": str(session.last_active_timestamp),
        }
        for session in sorted(
            chat_manager.sessions.values(),
            key=lambda item: (item.last_active_timestamp is not None, item.last_active_timestamp),
            reverse=True,
        )
    ]


async def recent(target: str, limit: int) -> Dict[str, Any]:
    resolve_chat(target)
    if limit < 0:
        raise ValueError("limit 不能为负数，0 表示全部。")

    def query() -> str:
        from src.services.message_service import build_readable_messages, get_messages_by_time_in_chat

        return build_readable_messages(get_messages_by_time_in_chat(target, 0, time.time(), limit=limit))

    return {"name": chat_manager.get_session_name(target), "messages": await asyncio.to_thread(query)}


def _extract_reply_target_ids(components: Sequence[object]) -> List[str]:
    targets: List[str] = []
    for component in components:
        if isinstance(component, ReplyComponent):
            target_id = component.target_message_id.strip()
            if target_id and target_id not in targets:
                targets.append(target_id)
    return targets


async def source_images(caller: str) -> Dict[str, List[ImageComponent]]:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager
    from src.maisaka.context.message_id_alias import to_display_message_id
    from src.maisaka.context.messages import ContentContextMessage
    from src.maisaka.visual.chat_history_refresher import collect_image_components

    runtime = await heartflow_manager.get_or_create_heartflow_chat(caller)
    available: Dict[str, List[ImageComponent]] = {}
    for message in runtime._chat_history:
        if not isinstance(message, ContentContextMessage):
            continue
        media = collect_image_components(message.media_sequence.components)
        if media and message.message_id:
            available[message.message_id] = media
            available[to_display_message_id(message.message_id)] = media
        for image in media:
            if image.binary_hash:
                available[image.binary_hash] = [image]
    return available


async def resolve_chat_source_image(caller: str, reference: str) -> List[ImageComponent]:
    """在当前聊天作用域内从持久化历史回溯图片，覆盖上下文压缩后离开内存历史的消息。"""
    chat_id = caller.strip()
    ref = reference.strip()
    if not chat_id or not ref:
        return []

    def _lookup_sync() -> List[ImageComponent]:
        from src.maisaka.context.message_id_alias import to_display_message_id
        from src.maisaka.visual.chat_history_refresher import collect_image_components
        from src.services import message_service

        def _images_from_session_message(msg: SessionMessage, *, follow_reply: bool = True) -> List[ImageComponent]:
            comps = msg.raw_message.components
            found = collect_image_components(comps)
            if found or not follow_reply:
                return found
            own_id = msg.message_id.strip()
            for reply_id in _extract_reply_target_ids(comps):
                if reply_id == own_id:
                    continue
                quoted = message_service.get_message_by_id(reply_id, chat_id=chat_id)
                if quoted is not None:
                    quoted_imgs = _images_from_session_message(quoted, follow_reply=False)
                    if quoted_imgs:
                        return quoted_imgs
            return []

        direct = message_service.get_message_by_id(ref, chat_id=chat_id)
        if direct is not None:
            return _images_from_session_message(direct, follow_reply=True)

        recent_msgs = message_service.get_messages_by_time_in_chat(
            chat_id,
            0.0,
            time.time(),
            limit=MAX_IMAGE_FALLBACK_SCAN_MESSAGES,
            limit_mode="latest",
        )
        for msg in reversed(recent_msgs):
            msg_id = msg.message_id.strip()
            if msg_id and to_display_message_id(msg_id) == ref:
                imgs = _images_from_session_message(msg, follow_reply=True)
                if imgs:
                    return imgs
            for img in _images_from_session_message(msg, follow_reply=False):
                if img.binary_hash and img.binary_hash == ref:
                    return [img]
        return []

    return await asyncio.to_thread(_lookup_sync)


async def tell(
    service: "AgentService",
    caller: str,
    text: str,
    target: str = "",
    images: Optional[List[str]] = None,
    files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    from .files import discard_registered_files, resolve_inbound_files
    from .images import resolve_images

    agent = service.require_agent()
    if not text.strip() and not images and not files:
        raise ValueError("传话内容不能为空。")
    from_agent = caller == service.agent_id
    runtime: Any = None
    if from_agent:
        resolve_chat(target)
        from src.chat.heart_flow.heartflow_manager import heartflow_manager

        # 先确认目标聊天运行实例可用，再落盘登记附件，避免会话被拒时先写入再回滚。
        runtime = await heartflow_manager.get_or_create_heartflow_chat(target)
    else:
        resolve_chat(caller)
        if target and target != service.agent_id:
            raise PermissionError("普通聊天只能向指定 Agent 传话。")
        if files:
            raise PermissionError("files 只能由外部 Agent 回传到聊天。")
        target = service.agent_id
    media, attachments = await resolve_images(service, caller, images if images is not None else [])
    registered_files = await resolve_inbound_files(service, target, files) if from_agent and files is not None else []
    relay_id = uuid4().hex
    name = service.name if from_agent else chat_manager.get_session_name(caller)
    relay_text = f"[传话 {relay_id}，来自 {name}，回复目标 {caller}]\n{text}\n"
    if attachments:
        relay_text += "附图：" + json.dumps(attachments, ensure_ascii=False) + "\n"
    if registered_files:
        relay_text += "附件（已登记，尚未发送到当前聊天）：" + json.dumps(registered_files, ensure_ascii=False) + "\n"
        relay_text += (
            "需要把附件交付到当前聊天时，请调用 files_send 并填写对应 file_ref；在调用成功前不要声称附件已发送。\n"
        )
    relay_text += f"这是传话内容，可通过 {service.relay_tool} 回复；按需要回复，不必礼貌性来回传话。"
    if from_agent:
        try:
            receipt = runtime.enqueue_internal_task(
                source_kind=service.relay_kind,
                text=relay_text,
                reason=service.name + "传话",
                images=media,
            )
        except BaseException:
            # 传话未入队：本次登记的附件尚未交接给聊天，清理后原样抛出，避免留下孤儿原件。
            await discard_registered_files([item["file_ref"] for item in registered_files])
            raise
    else:
        task_id = await agent.enqueue(relay_text, media, reply_to=caller)
        scope_key = agent.scope_key_for(caller)
        # 按当前 task_id 精确计算本聊天排队序号。
        own_queue_position = 0
        pos_counter = 0
        for rec in agent.inbox:
            if rec.get("reply_to") == caller:
                pos_counter += 1
                if rec.get("id") == task_id:
                    own_queue_position = pos_counter
                    break
        still_queued = own_queue_position > 0
        if agent.uses_per_chat_sessions:
            own_active = scope_key in service._active_turns
        else:
            pending_shared = agent.pending_turns.get(scope_key)
            own_active = bool(pending_shared is not None and pending_shared.get("chat_id") == caller)
        receipt = {
            "task_id": task_id,
            "queued": still_queued,
            "paused": service.paused,
            "scope_key": scope_key,
            "queue_position": own_queue_position,
            "active_in_scope": own_active,
        }
        if service.paused:
            receipt["notice"] = "Agent 已暂停，消息仅入队；请在 WebUI 恢复后执行。"
    return {
        "delivered": True,
        "relay_id": relay_id,
        "target": target,
        "name": chat_manager.get_session_name(target) if from_agent else service.name,
        "images": attachments,
        "files": registered_files,
        **receipt,
    }


async def report_failure(service: "AgentService", target: str, task_ids: List[str], error: str) -> None:
    """将失败事实回报给原聊天的 Planner，不冒充外部 Agent 的回复。"""
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    resolve_chat(target)
    message = await asyncio.to_thread(
        load_prompt,
        "agent_acp_failure",
        agent_name=service.name,
        task_ids=", ".join(task_ids),
        error=error,
    )
    runtime = await heartflow_manager.get_or_create_heartflow_chat(target)
    runtime.enqueue_internal_task(
        source_kind=service.relay_kind,
        text=message,
        reason=service.name + "执行失败",
    )


async def report_approval_pending(
    service: "AgentService",
    target: str,
    tool_title: str,
    *,
    request_id: str = "",
    scope_key: str = "",
    turn_token: str = "",
) -> None:
    """当来自 IM 的任务在非 full_access 模式下进入 WebUI 人工审批时，主动通知原聊天避免静默卡顿。"""
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    resolve_chat(target)
    clean_title = tool_title.strip() or "外部工具操作"
    approval_timeout = float(service.config.acp_approval_timeout)
    timeout_hint = (
        f"等待审批期间不计入单轮执行超时，但超过 {approval_timeout:g}s 未处理将自动取消本轮并释放队列"
        if approval_timeout > 0
        else "等待审批期间不计入单轮执行超时"
    )
    runtime = await heartflow_manager.get_or_create_heartflow_chat(target)
    if request_id:
        agent = service.agent
        if agent is None:
            return
        if scope_key and turn_token and agent.current_turn_token(scope_key) != turn_token:
            return
        waiter_entry = agent._permission_waiters.get(request_id)
        if waiter_entry is None or waiter_entry[1].done():
            if not scope_key:
                return
            fallback_req_id = next(
                (
                    pending_id
                    for pending_id, (pending_scope, pending_future, _opts) in agent._permission_waiters.items()
                    if pending_scope == scope_key and not pending_future.done()
                ),
                "",
            )
            if not fallback_req_id:
                return
            fallback_title = agent.tracker.pending_permission_title(fallback_req_id).strip()
            if fallback_title:
                clean_title = fallback_title
    message = (
        f"[审批等待] {service.name} 正在请求执行「{clean_title}」，"
        f"当前策略需要人工审批，请在 WebUI 的 Agent 页面批准或拒绝后继续执行（{timeout_hint}）。"
    )
    runtime.enqueue_internal_task(
        source_kind=service.relay_kind,
        text=message,
        reason=service.name + "等待人工审批",
    )
