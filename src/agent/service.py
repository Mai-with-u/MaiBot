"""外接 Agent 接口：多会话并发任务调度、执行记录、任务追踪与双向传话。"""

from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Union
from uuid import uuid4

import asyncio
import json

from src.chat.message_receive.chat_manager import chat_manager
from src.common.async_work import run_sync_work
from src.common.atomic_file import quarantine_file
from src.common.json_storage import read_json, write_json
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.prompt_i18n import load_prompt
from src.common.runtime_loop import run_on_main_loop
from src.config.config import config_manager, global_config

from .acp_agent import AcpAgent, AgentCapacityDeferredError, AgentTurnError
from .config import AgentConfig
from .policy import PermissionDecision
from .tracker import DIRECT_SCOPE_KEY, SHARED_SCOPE_KEY

logger = get_logger("agent")


async def _cancel_task(task: Optional[asyncio.Task[None]]) -> None:
    if task is not None and task is not asyncio.current_task():
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


class AgentService:
    name = "麦麦的 Agent"
    relay_tool = "agent_talk"
    relay_kind = "agent_relay"

    def __init__(self, root: Optional[Path] = None) -> None:
        instance = get_instance_root()
        self.root = root if root is not None else instance / "data" / "agent"
        self.agent: Optional[AcpAgent] = None
        self._pending_close_agent: Optional[AcpAgent] = None
        self._closing = False
        self.agent_id = "__maibot_agent__"
        self.paused = False
        self._manual_pause = False
        self.error = ""
        self._task: Optional[asyncio.Task[None]] = None
        self._reload_registered = False
        self._lifecycle_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._active_turns: Dict[str, asyncio.Task[None]] = {}
        self._active_turn_tokens: Dict[str, str] = {}
        self._active_turn_batches: Dict[str, List[str]] = {}
        self._active_turn_chats: Dict[str, Set[str]] = {}
        self._cancelled_scopes: Set[str] = set()
        self._resetting_scopes: Dict[str, int] = {}
        self._state_lock = asyncio.Lock()
        self._settings: Optional[Dict[str, Any]] = None

    @property
    def config(self) -> AgentConfig:
        return global_config.agent

    @property
    def workspace(self) -> Path:
        return Path(self.config.acp_cwd).expanduser().absolute() if self.config.acp_cwd else self.root / "workspace"

    def resolve_chat_name(self, chat_id: str) -> str:
        """通过 chat_manager 解析真实聊天名称；非聊天流返回空字符串。"""
        if not chat_id or chat_id not in chat_manager.sessions:
            return ""
        name = chat_manager.get_session_name(chat_id)
        return name if name is not None else ""

    def policy(self) -> str:
        profile = {"nickname": global_config.bot.nickname, "personality": global_config.personality.personality}
        return load_prompt("agent_acp", maibot_profile=json.dumps(profile, ensure_ascii=False))

    def image_path(self, reference: str) -> Path:
        workspace = self.workspace.resolve()
        path = (workspace / Path(reference).expanduser()).resolve()
        if not path.is_relative_to(workspace):
            raise ValueError("附图必须位于当前 Agent 工作目录。")
        return path

    async def persist(self) -> None:
        async with self._state_lock:
            state = {"paused": self.paused, "error": self.error, "manual_pause": self._manual_pause}

            def save() -> None:
                self.root.mkdir(parents=True, exist_ok=True)
                write_json(self.root / "runtime.json", state)

            await run_sync_work(save)

    async def start(self) -> None:
        if not self._reload_registered:
            config_manager.register_reload_callback(self.reload, sections=("agent",))
            self._reload_registered = True
        await self.reload()

    async def reload(self) -> None:
        await run_on_main_loop(self._reload())

    def _load_runtime_state(self) -> Optional[Dict[str, Any]]:
        state_path = self.root / "runtime.json"
        if not state_path.exists():
            return None
        try:
            state = read_json(state_path)
            if (
                not isinstance(state, dict)
                or not isinstance(state.get("paused"), bool)
                or not isinstance(state.get("error"), str)
                or ("manual_pause" in state and not isinstance(state["manual_pause"], bool))
            ):
                raise ValueError("Agent 运行状态必须包含布尔 paused、字符串 error 和可选布尔 manual_pause")
            return state
        except ValueError:
            backup = quarantine_file(state_path)
            logger.warning("Agent 运行状态损坏，已保留原文件：%s；Agent 暂停，等待手动恢复。", backup, exc_info=True)
            state = {"paused": True, "error": f"运行状态文件损坏，原文件已保留：{backup}", "manual_pause": True}
            write_json(state_path, state)
            return state

    async def _reload(self) -> None:
        async with self._lifecycle_lock:
            settings = self.config.model_dump()
            if self.agent is not None and self._pending_close_agent is None and self._settings == settings:
                return
            await self.stop()
            if not self.config.enabled:
                return
            state = await asyncio.to_thread(self._load_runtime_state)
            if state is not None:
                self.paused, self.error = state["paused"], state["error"]
                # 旧格式只有 paused/error；保留旧故障暂停，收到新请求时才继续。
                self._manual_pause = state.get("manual_pause", self.paused and not self.error)
            agent = AcpAgent(self)
            await agent.load()
            self.agent, self._settings = agent, settings
            if self.paused:
                if self.error:
                    logger.warning(
                        "Agent 恢复了上次的暂停状态：%s；故障暂停可由新请求或 WebUI 恢复，手动暂停须在 WebUI 恢复。",
                        self.error,
                    )
                else:
                    logger.warning("Agent 保持上次的手动暂停状态；需要继续处理排队任务时，请在 WebUI 恢复。")
            self._task = asyncio.create_task(self._run(), name="agent")

    def _cleanup_finished_turn(
        self,
        agent: Optional[AcpAgent],
        scope_key: str,
        turn_task: asyncio.Task[None],
        turn_token: Optional[str],
    ) -> None:
        released = False
        if self._active_turns.get(scope_key) is turn_task:
            self._active_turns.pop(scope_key, None)
            if self._active_turn_tokens.get(scope_key) == turn_token:
                self._active_turn_tokens.pop(scope_key, None)
                self._active_turn_batches.pop(scope_key, None)
                self._active_turn_chats.pop(scope_key, None)
            self._cancelled_scopes.discard(scope_key)
            released = True
        if agent is not None:
            agent.clear_scope_turn(scope_key, turn_token)
        if released:
            # 回合协程尚未进入 try/finally 即被取消时，必须显式唤醒调度器释放并发槽位。
            self._wake.set()

    async def _cancel_all_turns(self) -> None:
        current = asyncio.current_task()
        agent = self.agent
        active_items = [
            (scope_key, turn_task, self._active_turn_tokens.get(scope_key))
            for scope_key, turn_task in list(self._active_turns.items())
        ]
        for scope_key, turn_task, _turn_token in active_items:
            if turn_task is current:
                continue
            if agent is not None:
                agent.mark_scope_cancelling(scope_key)
            if scope_key not in self._cancelled_scopes:
                self._cancelled_scopes.add(scope_key)
                turn_task.cancel()
        active_tasks = [task for _, task, _ in active_items if task is not current]
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
        for scope_key, turn_task, turn_token in active_items:
            if turn_task is not current and turn_task.done():
                self._cleanup_finished_turn(agent, scope_key, turn_task, turn_token)

    async def stop(self) -> None:
        self._closing = True
        self._wake.set()
        active_agent = self.agent
        agent_to_close = active_agent if active_agent is not None else self._pending_close_agent
        close_confirmed = agent_to_close is None

        async def _close_tracked_agent() -> None:
            nonlocal close_confirmed
            assert agent_to_close is not None
            await agent_to_close.close()
            if agent_to_close.connection is None and not agent_to_close._recycle_pending:
                close_confirmed = True

        try:
            # 按依赖逆序清理；前一步失败时仍执行后续清理，异常继续向上传播。
            async with AsyncExitStack() as cleanup:
                if active_agent is not None:
                    cleanup.push_async_callback(self.persist)
                if agent_to_close is not None:
                    cleanup.push_async_callback(_close_tracked_agent)
                cleanup.push_async_callback(_cancel_task, self._task)
                await self._cancel_all_turns()
        finally:
            self.agent = None
            # 若旧连接进程退出未确认，保留仅用于清理重试的引用，阻止下次重载在旧进程未退时启动替代连接。
            self._pending_close_agent = None if close_confirmed else agent_to_close
            self._active_turns.clear()
            self._active_turn_tokens.clear()
            self._active_turn_batches.clear()
            self._active_turn_chats.clear()
            self._cancelled_scopes.clear()
            self._resetting_scopes.clear()
            self._task = None
            self._settings = None
            self._closing = False

    def require_agent(self) -> AcpAgent:
        if self.agent is None:
            raise RuntimeError("Agent 未启动，请在设置的“Agent连接”中启用连接。")
        return self.agent

    def require_owner(self, agent_id: str) -> None:
        self.require_agent()
        if agent_id != self.agent_id:
            raise PermissionError("跨聊天读取由独立 Agent 执行；普通聊天请使用 agent_talk。")

    async def context(self) -> str:
        """仅提供任务所需的目录信息；能力由接入说明声明，运行状态通过工具按需查询。"""

        def render() -> str:
            lines = load_prompt("agent_acp_environment").splitlines()
            # 本机连接只显示一次目录；远程连接必须保留麦麦侧附图路径的边界。
            if not self.config.acp_remote_cwd:
                lines = [line for line in lines if "{maibot_workspace}" not in line]
            return (
                "\n".join(lines).format(
                    workspace=self.config.acp_remote_cwd or str(self.workspace),
                    maibot_workspace=str(self.workspace),
                )
                + "\n\n"
            )

        return await asyncio.to_thread(render)

    async def _execute_scope_turn(
        self,
        agent: AcpAgent,
        scope_key: str,
        batch: List[Dict[str, Any]],
        *,
        turn_token: Optional[str] = None,
    ) -> None:
        resolved_token = turn_token or self._active_turn_tokens.get(scope_key) or uuid4().hex
        self._active_turn_tokens[scope_key] = resolved_token
        if scope_key not in self._active_turn_batches:
            self._active_turn_batches[scope_key] = [str(rec.get("id") or "") for rec in batch if rec.get("id")]
            self._active_turn_chats[scope_key] = {str(rec.get("reply_to") or "") for rec in batch}
        if hasattr(agent, "register_scope_turn"):
            agent.register_scope_turn(scope_key, resolved_token)
        try:
            await agent.run_batch(scope_key, batch)
            if not self.paused:
                self.error = ""
            await self.persist()
        except AgentCapacityDeferredError:
            # 远端会话容量因并发竞态暂时满额：批次尚未从 inbox 认领，静默留队等待空闲名额，绝不暂停全局队列。
            logger.debug("ACP 会话容量暂满，任务保留在队列等待空闲名额: scope=%s", scope_key)
        except asyncio.CancelledError:
            # 单会话主动取消或全局暂停均已由 run_batch 发送 session/cancel 并完成收口。
            if scope_key not in self._cancelled_scopes and not self.paused and not self._closing:
                raise
            await self.persist()
        except AgentTurnError as exc:
            turn_error = str(exc)
            if not self.paused:
                self.error = turn_error
            logger.exception("Agent 本轮执行失败，等待后续请求，不重发原任务")
            await self.persist()
            from .messaging import report_failure

            for target, task_ids in exc.reply_targets.items():
                try:
                    # 必须使用本轮局部错误文本，防止并发其他聊天在 persist() 期间覆写 self.error 导致跨聊串发。
                    await report_failure(self, target, task_ids, turn_error)
                except Exception:
                    # 通知失败必须可诊断，但不能覆盖原始执行错误或阻止其他来源收到通知。
                    logger.exception("Agent 失败通知未送达：target=%s tasks=%s", target, task_ids)
        except Exception as exc:
            self.error, self.paused = str(exc), True
            logger.exception("Agent 执行失败，已暂停")
            await self.persist()
        finally:
            self._active_turns.pop(scope_key, None)
            self._active_turn_tokens.pop(scope_key, None)
            self._active_turn_batches.pop(scope_key, None)
            self._active_turn_chats.pop(scope_key, None)
            self._cancelled_scopes.discard(scope_key)
            self._wake.set()

    async def _run(self) -> None:
        while True:
            try:
                self._wake.clear()
                if self._closing:
                    return
                agent = self.require_agent()
                if self.paused:
                    await self._wake.wait()
                    continue

                max_concurrent = agent.effective_max_concurrent_turns
                while not self.paused and not self._closing and len(self._active_turns) < max_concurrent:
                    selected = agent.select_next_runnable_batch(
                        busy_scopes=set(self._active_turns),
                        excluded_scopes=set(self._resetting_scopes),
                    )
                    if selected is None:
                        break
                    scope_key, batch = selected
                    turn_token = uuid4().hex
                    self._active_turn_tokens[scope_key] = turn_token
                    self._active_turn_batches[scope_key] = [str(rec.get("id") or "") for rec in batch if rec.get("id")]
                    self._active_turn_chats[scope_key] = {str(rec.get("reply_to") or "") for rec in batch}
                    agent.register_scope_turn(scope_key, turn_token)
                    turn_task = asyncio.create_task(
                        self._execute_scope_turn(agent, scope_key, batch, turn_token=turn_token),
                        name=f"agent.turn.{scope_key[:12]}",
                    )
                    self._active_turns[scope_key] = turn_task

                await self._wake.wait()
            except asyncio.CancelledError:
                await self._cancel_all_turns()
                raise
            except Exception as exc:
                self.error, self.paused = str(exc), True
                logger.exception("Agent 调度循环异常，已暂停")
                await self.persist()

    async def resume_after_error(self) -> None:
        """新用户输入可重新尝试故障连接，系统输入不能解除暂停。"""
        if self.paused and self.error and not self._manual_pause:
            self.paused = False
            try:
                await self.persist()
            except (Exception, asyncio.CancelledError):
                self.paused = True
                raise

    async def control(self, operation: str) -> Dict[str, Any]:
        self.require_agent()
        if operation not in {"pause", "resume"}:
            raise ValueError("Agent control 只接受 pause/resume，电脑控制请使用独立电脑接口。")
        if operation == "pause":
            self.paused = True
            self._manual_pause = True
            await self._cancel_all_turns()
        else:
            self.paused, self.error = False, ""
            self._manual_pause = False
        self._wake.set()
        await self.persist()
        return self.status()

    async def cancel_task(
        self,
        *,
        task_id: str = "",
        scope_key: str = "",
        caller_chat_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """取消单个排队任务或正在执行中的指定会话回合，不暂停全局 Agent 队列。"""
        agent = self.require_agent()
        cleaned_task_id = task_id.strip()
        cleaned_scope = scope_key.strip()

        if cleaned_task_id:
            queued_result = agent.pop_queued_task(cleaned_task_id, chat_id=caller_chat_id)
            if queued_result is not None:
                # 在任何 await save() 之前同步把独立取消的排队任务从在途批次移除，
                # 防止写盘期间与 pause/重试交错时把同批其他任务一并误删。
                for batch_ids in self._active_turn_batches.values():
                    if cleaned_task_id in batch_ids:
                        batch_ids[:] = [tid for tid in batch_ids if tid != cleaned_task_id]
                await agent.save()
                self._wake.set()
                queued_result["chat_name"] = self.resolve_chat_name(queued_result["chat_id"])
                return queued_result

            # 仅当目标任务已由当前活动回合实际认领（running 或正在取消刷盘收口）时才复用同回合回执，
            # 绝不把已独立取消的排队任务升级为整轮取消。
            active_scope_for_task: Optional[str] = None
            for active_sc, batch_ids in self._active_turn_batches.items():
                if cleaned_task_id not in batch_ids or active_sc not in self._active_turns:
                    continue
                active_tok = self._active_turn_tokens.get(active_sc) or agent.current_turn_token(active_sc)
                if cleaned_task_id in agent.turn_claimed_task_ids(active_tok):
                    active_scope_for_task = active_sc
                    break

            tracked = agent.tracker.find_task(cleaned_task_id)
            if active_scope_for_task is not None and (
                (tracked is not None and tracked.status == "running") or active_scope_for_task in self._cancelled_scopes
            ):
                if caller_chat_id is not None:
                    allowed_chats = self._active_turn_chats.get(active_scope_for_task, set())
                    if (tracked is not None and tracked.chat_id != caller_chat_id) or (
                        tracked is None and caller_chat_id not in allowed_chats
                    ):
                        raise PermissionError("普通聊天只能取消当前聊天发起的任务。")
                target_scope = active_scope_for_task
            else:
                if tracked is None:
                    raise ValueError(f"找不到任务：{cleaned_task_id}")
                if caller_chat_id is not None and tracked.chat_id != caller_chat_id:
                    raise PermissionError("普通聊天只能取消当前聊天发起的任务。")
                if tracked.status != "running":
                    raise ValueError(f"任务 {cleaned_task_id} 当前状态为 {tracked.status}，无法取消。")
                target_scope = tracked.scope_key
        else:
            if caller_chat_id is not None:
                target_scope = agent.scope_key_for(caller_chat_id)
                if cleaned_scope and cleaned_scope != target_scope:
                    raise PermissionError("普通聊天只能取消当前聊天正在执行的任务。")
            else:
                if cleaned_scope:
                    target_scope = cleaned_scope
                elif len(self._active_turns) == 1:
                    target_scope = next(iter(self._active_turns))
                elif not self._active_turns:
                    raise ValueError("当前没有正在执行的 ACP 任务。")
                else:
                    raise ValueError("当前有多个并发会话运行中，请指定 task_id 或 scope_key。")

        turn_task = self._active_turns.get(target_scope)
        if turn_task is None:
            raise ValueError("目标会话当前没有运行中的任务。")

        # 在全局共享会话模式下，普通聊天仅可取消由自己发起的在途任务（兼容尚未认领及刷盘收口阶段）。
        if caller_chat_id is not None and not agent.uses_per_chat_sessions:
            pending_entry = agent.pending_turns.get(target_scope)
            active_chats = self._active_turn_chats.get(target_scope, set())
            if pending_entry is not None:
                if pending_entry.get("chat_id") != caller_chat_id:
                    raise PermissionError("共享会话当前执行的不是本聊天的任务，无法取消。")
            elif caller_chat_id not in active_chats:
                raise PermissionError("共享会话当前执行的不是本聊天的任务，无法取消。")

        turn_token = (
            self._active_turn_tokens.get(target_scope)
            or agent.current_turn_token(target_scope)
            or agent.last_turn_token(target_scope)
        )
        turn_batch_ids = list(self._active_turn_batches.get(target_scope) or ())
        # 在调用 turn_task.cancel() 前同步标记回合取消，并同步移除本回合尚未从 inbox 认领的原批次任务（保留后来新入队任务）。
        agent.mark_scope_cancelling(target_scope)
        removed_unclaimed = agent.remove_unclaimed_batch(turn_batch_ids) if turn_batch_ids else []
        already_cancelling = target_scope in self._cancelled_scopes
        self._cancelled_scopes.add(target_scope)
        if already_cancelling:
            # 同一回合已有取消清理在途：等待原任务收口即可，禁止二次 task.cancel() 打断清理流程。
            await asyncio.gather(turn_task, return_exceptions=True)
        else:
            await _cancel_task(turn_task)
        if turn_task.done():
            self._cleanup_finished_turn(agent, target_scope, turn_task, turn_token)
        if removed_unclaimed:
            await agent.save()
        acknowledged, session_detached = agent.read_turn_cancel_outcome(turn_token)
        chat_id = agent.chat_id_for_scope(target_scope)
        return {
            "cancelled": True,
            "acknowledged": acknowledged,
            "session_detached": session_detached,
            "stage": "running",
            "task_id": cleaned_task_id,
            "scope_key": target_scope,
            "chat_id": chat_id,
            "chat_name": self.resolve_chat_name(chat_id),
        }

    async def reset_session(
        self,
        scope_key: str = "",
        *,
        caller_chat_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """重置指定聊天流的外部 ACP 会话（若正在运行则先中止本轮），下次请求重新建会话。"""
        agent = self.require_agent()
        cleaned_scope = scope_key.strip()
        if caller_chat_id is not None:
            if not agent.uses_per_chat_sessions:
                raise PermissionError("当前为全局共享会话模式，普通聊天不能重置共享会话。")
            resolved_scope = agent.scope_key_for(caller_chat_id)
            if cleaned_scope and cleaned_scope != resolved_scope:
                raise PermissionError("普通聊天只能重置当前聊天自己的 ACP 会话。")
        else:
            if cleaned_scope:
                resolved_scope = cleaned_scope
            else:
                resolved_scope = DIRECT_SCOPE_KEY if agent.uses_per_chat_sessions else SHARED_SCOPE_KEY

        # 在任何 await 之前先将该会话排除出调度器，防止取消收尾期间排队任务抢先拿到旧 SID。
        self._resetting_scopes[resolved_scope] = self._resetting_scopes.get(resolved_scope, 0) + 1
        try:
            turn_task = self._active_turns.get(resolved_scope)
            if turn_task is not None:
                turn_token = self._active_turn_tokens.get(resolved_scope) or agent.current_turn_token(resolved_scope)
                agent.mark_scope_cancelling(resolved_scope)
                already_cancelling = resolved_scope in self._cancelled_scopes
                self._cancelled_scopes.add(resolved_scope)
                if already_cancelling:
                    await asyncio.gather(turn_task, return_exceptions=True)
                else:
                    await _cancel_task(turn_task)
                if turn_task.done():
                    self._cleanup_finished_turn(agent, resolved_scope, turn_task, turn_token)

            result = await agent.reset_scope(resolved_scope)
            result["chat_name"] = self.resolve_chat_name(result["chat_id"])
            return result
        finally:
            remaining = self._resetting_scopes.get(resolved_scope, 1) - 1
            if remaining <= 0:
                self._resetting_scopes.pop(resolved_scope, None)
            else:
                self._resetting_scopes[resolved_scope] = remaining
            self._wake.set()

    async def respond_permission(
        self,
        request_id: str,
        decision: PermissionDecision,
        *,
        option_id: str = "",
    ) -> Dict[str, Any]:
        """响应一条挂起的 ACP 工具权限审批请求（支持指定精确 option_id）。"""
        agent = self.require_agent()
        result = agent.resolve_permission(request_id, decision, option_id=option_id)
        result["chat_name"] = self.resolve_chat_name(result.get("chat_id", ""))
        return result

    async def set_session_mode(
        self,
        scope_key: str,
        mode_id: str,
    ) -> Dict[str, Any]:
        """动态切换指定会话的外部 ACP 模式（session/set_mode）。"""
        agent = self.require_agent()
        resolved_scope = scope_key.strip() or (DIRECT_SCOPE_KEY if agent.uses_per_chat_sessions else SHARED_SCOPE_KEY)
        result = await agent.set_session_mode(resolved_scope, mode_id)
        result["chat_name"] = self.resolve_chat_name(result.get("chat_id", ""))
        return result

    async def set_session_config(
        self,
        scope_key: str,
        config_id: str,
        value: Union[str, bool],
    ) -> Dict[str, Any]:
        """动态修改指定会话的外部 ACP 配置选项（session/set_config_option）。"""
        agent = self.require_agent()
        resolved_scope = scope_key.strip() or (DIRECT_SCOPE_KEY if agent.uses_per_chat_sessions else SHARED_SCOPE_KEY)
        result = await agent.set_session_config(resolved_scope, config_id, value)
        result["chat_name"] = self.resolve_chat_name(result.get("chat_id", ""))
        return result

    def status(self, *, chat_id: Optional[str] = None) -> Dict[str, Any]:
        agent = self.agent
        is_scoped = chat_id is not None
        base: Dict[str, Any] = {
            "enabled": self.config.enabled,
            "name": self.name,
            "agent_id": self.agent_id,
            "backend": "acp",
            "external_session_id": None if is_scoped else (agent.external_session_id if agent is not None else None),
            "paused": self.paused,
            "error": "" if is_scoped else self.error,
            "agent_state": agent.state if agent is not None else "stopped",
            "session_scope": "shared" if self.config.connection == "dsh_desktop" else self.config.session_scope,
            "permission_policy": self.config.acp_permission_policy,
            "max_concurrent_turns": agent.effective_max_concurrent_turns
            if agent is not None
            else self.config.max_concurrent_turns,
            "acp_turn_timeout": self.config.acp_turn_timeout,
            "acp_approval_timeout": self.config.acp_approval_timeout,
            "active_turns_count": 0 if is_scoped else len(self._active_turns),
            "total_queued_count": 0 if is_scoped else (len(agent.inbox) if agent is not None else 0),
            "legacy_shared_session_present": False
            if is_scoped
            else (agent.has_legacy_shared_session if agent is not None else False),
        }
        if agent is None:
            base.update(active_tasks=[], queued_tasks=[], recent_tasks=[], sessions=[], pending_permissions=[])
            return base
        tracked = agent.tracker.snapshot(
            inbox=agent.inbox,
            scope_resolver=agent.scope_key_for,
            chat_name_resolver=self.resolve_chat_name,
            chat_id=chat_id,
            uses_per_chat=agent.uses_per_chat_sessions,
        )
        base.update(tracked)
        if is_scoped:
            own_sessions = tracked["sessions"]
            own_session = own_sessions[0] if own_sessions else None
            base["external_session_id"] = own_session["external_session_id"] if own_session is not None else None
            base["error"] = own_session["last_error"] if own_session is not None else ""
            base["active_turns_count"] = 1 if tracked["active_tasks"] else 0
            if own_session is not None:
                base["agent_state"] = own_session["state"]
            elif tracked["active_tasks"]:
                base["agent_state"] = (
                    "tool" if any(t.get("active_tool") for t in tracked["active_tasks"]) else "thinking"
                )
            else:
                base["agent_state"] = "idle"
        return base


agent_service = AgentService()
