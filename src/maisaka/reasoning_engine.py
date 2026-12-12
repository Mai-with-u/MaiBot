"""Maisaka 推理引擎。"""

from base64 import b64decode
from binascii import Error as BinasciiError
from dataclasses import dataclass, field
from datetime import datetime
from html import escape
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, cast

import asyncio
import difflib
import json
import time
import uuid

from src.A_memorix.core.retrieval.dual_path import summarize_retrieval_logs
from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import (
    AtComponent,
    EmojiComponent,
    FileComponent,
    ImageComponent,
    MessageSequence,
    TextComponent,
    VoiceComponent,
)
from src.common.logger import get_logger
from src.common.prompt_i18n import load_prompt
from src.config.config import global_config
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolContentItem,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
)
from src.llm_models.exceptions import ReqAbortException, RespNotOkException
from src.llm_models.model_client.adapter_base import await_task_with_interrupt
from src.llm_models.request_privacy import suppress_request_snapshots
from src.llm_models.payload_content.context_item import (
    ContextImagePart,
    ContextItemBuilder,
    ContextItemMeta,
    ModelOutputItem,
    RoleType,
    UserMessageItem,
    replace_output_projection,
)
from src.llm_models.payload_content.tool_option import ToolCall, ToolDefinitionInput
from src.services import database_service as database_api
from src.services.bot_account_service import is_bot_self
from src.maisaka.display.display_utils import format_tool_call_for_display
from src.maisaka.display.prompt_cli_renderer import PromptCLIVisualizer
from src.maisaka.display.reasoning_steps import reasoning_trace_id
from src.maisaka.turn_trigger.gates import MessageTurnTrigger, TurnTrigger, WaitTimeoutTrigger
from src.maisaka.utils.tool_post_execution import handle_tool_post_execution_effects
from src.maisaka.utils.tool_record_payload import build_tool_record_payload, normalize_tool_record_value

from src.maisaka.builtin_tool import (
    build_builtin_tool_handlers as build_split_builtin_tool_handlers,
    get_blocked_builtin_tools,
    get_builtin_tool_visibility,
    is_builtin_tool_in_action_stage,
)
from .chat_loop_service import ChatResponse
from .mode_policy import build_consecutive_wait_reminders
from .reply_supplement import ReplySupplement, generate_reply_supplement
from .tool_result_condenser import condense_tool_result, should_condense_tool_result
from src.maisaka.visual.chat_history_refresher import (
    has_pending_image_recognition,
    log_pending_image_recognition_before_text_planner,
    refresh_chat_history_visual_placeholders,
    subscribe_image_recognition_wake,
    unsubscribe_image_recognition_wake,
)
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.builtin_tool.reply import execute_reply
from src.maisaka.context.messages import (
    ComplexSessionMessage,
    ContentContextMessage,
    LLMContextMessage,
    ModelOutputContextMessage,
    ReferenceMessage,
    SessionBackedMessage,
    ToolResultMediaMessage,
    ToolResultMessage,
    WaitCompletedMessage,
    contains_complex_message,
)
from src.maisaka.context.post_processor import process_chat_history_after_cycle
from src.maisaka.context.history import (
    build_prefixed_message_sequence,
    build_session_message_visible_text,
)
from src.maisaka.jargon_context_matcher import (
    build_jargon_reference_message,
    extract_jargon_reference_contents,
)
from src.maisaka.memory.heuristic_injector import heuristic_memory_injector
from src.maisaka.memory.image_injector import image_memory_injector
from src.maisaka.monitor.tool_media import build_tool_result_images
from src.maisaka.context.compaction import ContextSummaryMessage, build_context_summary
from src.maisaka.monitor.events import (
    emit_flow_step,
    emit_planner_snapshot,
)
from src.maisaka.memory.person_profile import build_person_profile_injection_messages
from src.maisaka.context.planner_messages import build_planner_user_prefix_from_session_message
from src.maisaka.visual.mode_utils import resolve_enable_visual_planner

if TYPE_CHECKING:
    from .runtime import MaisakaHeartFlowChatting
    from src.maisaka.builtin_tool.provider import BuiltinToolHandler

logger = get_logger("maisaka_reasoning_engine")

HISTORY_DEFERRED_TOOL_RESULT_NAMES = {"wait"}
TOOL_RESULT_MEDIA_TYPES = {"image", "audio", "resource_link", "resource", "binary"}
STOP_AFTER_EXECUTION_PAUSE_REASON = "stop_after_execution"
MAX_IDENTICAL_TOOL_CALLS_PER_TURN = 2
_FORCE_REPLY_TOOL_NAMES = {"reply", "wait"}


def _tool_definition_name(definition: ToolDefinitionInput) -> str:
    if isinstance(definition, dict):
        return str(definition.get("name") or "")
    return definition.name


def has_llm_context_content(
    messages: LLMContextMessage | Sequence[LLMContextMessage],
    *,
    enable_visual_message: bool = True,
) -> bool:
    """判断消息能否进入模型上下文。只检查文本和组件类型，不解码图片。"""

    del enable_visual_message
    if isinstance(messages, LLMContextMessage):
        return _message_has_llm_context_content(messages)
    return any(_message_has_llm_context_content(message) for message in messages)


def _message_has_llm_context_content(message: LLMContextMessage) -> bool:
    if isinstance(message, ComplexSessionMessage):
        return bool(message.prompt_text.strip())
    if isinstance(message, (ModelOutputContextMessage, ToolResultMessage)):
        return True
    if isinstance(message, ReferenceMessage):
        return bool(message.processed_plain_text.strip())
    if isinstance(message, ContentContextMessage):
        return _sequence_has_llm_context_content(message.raw_message, message.processed_plain_text)
    return bool(message.processed_plain_text.strip())


def _sequence_has_llm_context_content(message_sequence: MessageSequence, fallback_text: str) -> bool:
    for component in message_sequence.components:
        if isinstance(component, TextComponent):
            if component.text.strip():
                return True
            continue
        if isinstance(component, (EmojiComponent, ImageComponent, VoiceComponent, FileComponent)):
            return True
        if isinstance(component, AtComponent):
            target_name = (
                component.target_user_cardname or component.target_user_nickname or component.target_user_id
            )
            if f"@{target_name}".strip():
                return True
    return bool(fallback_text.strip())


def _canonical_tool_call_key(tool_name: str, arguments: Dict[str, Any]) -> Tuple[str, str]:
    """规范化工具名和参数，作为本轮重复调用计数的键。"""

    return tool_name, json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)


@dataclass(frozen=True, slots=True)
class CycleEnd:
    """内部循环结束原因。"""

    reason: str
    detail: str


@dataclass(frozen=True, slots=True)
class TurnStartContext:
    """一次内部循环触发的前置上下文。"""

    cached_messages: list[SessionMessage]
    trigger_message: Optional[SessionMessage]
    timeout_triggered: bool
    proactive_triggered: bool
    silent_reply_frequency: bool
    logical_turn_id: str | None = None
    caller_message: Optional[SessionMessage] = None


@dataclass(slots=True)
class CycleRuntimeState:
    """一轮内部循环中逐步积累的运行产物。"""

    planner_duration_ms: float = 0.0
    planner_started_at: Optional[float] = None
    planner_ended_at: Optional[float] = None
    current_stage_started_at: float = 0.0
    action_tool_count: int = 0
    response: Optional[ChatResponse] = None
    reply_target_message: Optional[SessionMessage] = None
    planner_extra_lines: list[str] = field(default_factory=list)
    planner_interrupted: bool = False
    private_screen: bool = False
    private_screen_tool_names: list[str] = field(default_factory=list)
    cycle_end: CycleEnd = field(default_factory=lambda: CycleEnd("continue", "本轮思考完成，继续后续内部轮次。"))
    tool_result_summaries: list[str] = field(default_factory=list)
    tool_monitor_results: list[dict[str, Any]] = field(default_factory=list)
    reply_delivery_notice: str = ""
    # 本轮调用者：触发本轮的真人消息，请求模型前固定，插件工具据此拿到 user_id；没有真人触发时为空。
    caller_message: Optional[SessionMessage] = None


@dataclass(frozen=True, slots=True)
class PlannerInterruptResult:
    """Planner 打断后的收尾信息。"""

    response: ChatResponse
    extra_lines: list[str]
    retry_messages: list[SessionMessage]
    caller_message: Optional[SessionMessage] = None


class PlannerMessageInterrupt(ReqAbortException):
    """携带成功打断当前 Planner 请求的消息。"""

    def __init__(self, error: ReqAbortException, message: SessionMessage) -> None:
        super().__init__(error.message, partial_output=error.partial_output)
        self.caller_message = message


class MaisakaReasoningEngine:
    """负责内部思考、推理与工具执行。"""

    def __init__(self, runtime: "MaisakaHeartFlowChatting") -> None:
        self._runtime = runtime
        self._last_reasoning_content: str = ""
        self._active_logical_turn_id: str | None = None

        self._turn_passive_replyer: Optional[bool] = None
        self._turn_tool_call_counts: Dict[Tuple[str, str], int] = {}
        self._force_reply_without_tools = False
        self._turn_has_visible_reply = False

    @property
    def passive_replyer_enabled(self) -> bool:
        """一轮思考内固定实验模式，避免热重载使 Prompt、工具与输出处理不一致。"""

        if self._turn_passive_replyer is not None:
            return self._turn_passive_replyer
        return global_config.experimental.passive_replyer

    @property
    def last_reasoning_content(self) -> str:
        """返回最近一轮思考文本。"""

        return self._last_reasoning_content

    @property
    def active_logical_turn_id(self) -> str | None:
        """返回当前完整模型—工具—模型循环的逻辑轮次 ID。"""

        return self._active_logical_turn_id

    def build_builtin_tool_handlers(self) -> dict[str, "BuiltinToolHandler"]:
        """构造 Maisaka 内置工具处理器映射。

        Returns:
            dict[str, BuiltinToolHandler]: 工具名到处理器的映射。
        """

        return build_split_builtin_tool_handlers(BuiltinToolRuntimeContext(self, self._runtime))

    async def _run_interruptible_planner(
        self,
        *,
        deferred_tools_reminder: str = "",
        injected_user_messages: Optional[list[str]] = None,
        tail_user_messages: Optional[list[str]] = None,
        tool_definitions: Optional[Sequence[ToolDefinitionInput]] = None,
        selected_history: Optional[list[LLMContextMessage]] = None,
        selection_reason: Optional[str] = None,
        on_private_screen: Callable[[], None] | None = None,
    ) -> Any:
        """运行一轮可被新消息打断的主 planner 请求。"""

        interrupt_flag = asyncio.Event()
        self._runtime._planner_interrupt.bind(interrupt_flag)
        self._runtime._chat_loop_service.set_interrupt_flag(interrupt_flag)
        try:
            if (
                not self._runtime.chat_stream.is_group_session
                or global_config.chat.reply_timing.planner_message_steering
            ) and self._runtime._has_pending_messages():
                # 覆盖整理上下文到绑定中断标记之间收到消息的窗口。
                self._runtime._planner_interrupt.request(self._runtime.message_cache[self._runtime._last_processed_index])
            planner_task = asyncio.create_task(
                self._runtime._chat_loop_service.chat_loop_step(
                    self._runtime._chat_history,
                    screen_observations=self._runtime.desktop_screen_observations,
                    on_private_screen=on_private_screen,
                    deferred_tools_reminder=deferred_tools_reminder,
                    injected_user_messages=injected_user_messages,
                    tail_user_messages=tail_user_messages,
                    tool_definitions=tool_definitions,
                    max_context_size=self._runtime._max_context_size,
                    logical_turn_id=self._active_logical_turn_id,
                    preselected_history=None
                    if selected_history is None
                    else (selected_history, selection_reason or ""),
                )
            )
            # 在完整请求期间监听中断，流暂时没有数据时也能取消，不采用迟到的输出。
            return await await_task_with_interrupt(planner_task, interrupt_flag)
        except ReqAbortException as exc:
            message = self._runtime._planner_interrupt.interrupting_message
            if message is not None:
                raise PlannerMessageInterrupt(exc, message) from exc
            raise
        finally:
            self._runtime._planner_interrupt.unbind(interrupt_flag)
            self._runtime._chat_loop_service.set_interrupt_flag(None)

    async def _build_action_tool_definitions(
        self,
        selected_history: Optional[list[LLMContextMessage]] = None,
    ) -> tuple[list[ToolDefinitionInput], str]:
        """构造 Action Loop 阶段可见的工具定义与 deferred tools 提示。"""

        if self._runtime._tool_registry is None:
            self._runtime.update_deferred_tool_specs([])
            self._runtime.set_current_action_tool_names([])
            return [], ""

        availability_context = self._build_tool_availability_context()
        tool_specs = await self._runtime._tool_registry.list_tools(availability_context)
        visible_builtin_tool_specs: list[ToolSpec] = []
        deferred_tool_specs: list[ToolSpec] = []
        passive_replyer = self.passive_replyer_enabled
        for tool_spec in tool_specs:
            if tool_spec.provider_name == "maisaka_builtin":
                if not is_builtin_tool_in_action_stage(tool_spec, passive_replyer=passive_replyer):
                    continue
                visibility = get_builtin_tool_visibility(tool_spec)
                if visibility == "visible":
                    visible_builtin_tool_specs.append(tool_spec)
                elif visibility == "deferred":
                    deferred_tool_specs.append(tool_spec)
                continue
            if str(tool_spec.metadata.get("visibility") or "").strip().lower() == "visible":
                visible_builtin_tool_specs.append(tool_spec)
                continue
            deferred_tool_specs.append(tool_spec)

        self._runtime.update_deferred_tool_specs(deferred_tool_specs)
        if global_config.capabilities.load_all_tools:
            active_specs = [*visible_builtin_tool_specs, *deferred_tool_specs]
            self._runtime.set_current_action_tool_names([spec.name for spec in active_specs])
            return [spec.to_llm_definition() for spec in active_specs], ""

        if selected_history is None:
            selected_history, _ = self._runtime._chat_loop_service.select_llm_context_messages(
                self._runtime._chat_history,
                request_kind="planner",
                max_context_size=self._runtime._max_context_size,
                is_group_chat=self._runtime.chat_stream.is_group_session,
            )
        self._runtime.sync_discovered_deferred_tools_with_context(selected_history)
        discovered_deferred_tool_specs = self._runtime.get_discovered_deferred_tool_specs()
        active_specs = [*visible_builtin_tool_specs, *discovered_deferred_tool_specs]
        self._runtime.set_current_action_tool_names([spec.name for spec in active_specs])
        if global_config.capabilities.tool_search_inject_top_level:
            definitions = [spec.to_llm_definition() for spec in active_specs]
        else:
            definitions = [spec.to_llm_definition() for spec in visible_builtin_tool_specs]
        return (
            definitions,
            self._runtime.build_deferred_tools_reminder(),
        )

    def _limit_tools_for_forced_reply(
        self, definitions: List[ToolDefinitionInput]
    ) -> List[ToolDefinitionInput]:
        """重复调用熔断或最后一轮时只留回复手段，避免继续空转。"""

        if not self._force_reply_without_tools:
            return definitions
        if self.passive_replyer_enabled:
            return []
        return [
            definition
            for definition in definitions
            if _tool_definition_name(definition) in _FORCE_REPLY_TOOL_NAMES
        ]

    async def _build_planner_injected_user_messages(
        self,
        *,
        profile_message: SessionMessage,
        source_messages: list[SessionMessage],
        round_text: Optional[str] = None,
        context_timings: Optional[Dict[str, float]] = None,
    ) -> list[str]:
        """构造本轮 planner 的一次性注入消息。"""

        injected_messages: list[str] = []

        async def build_heuristic_memory_message() -> str:
            try:
                return await heuristic_memory_injector.build_injection_message(
                    session_id=str(self._runtime.session_id or ""),
                )
            except Exception as exc:
                logger.debug(f"{self._runtime.log_prefix} 启发式记忆自然拉起失败，已跳过: {exc}")
                return ""

        async def build_profile_messages() -> list[str]:
            started = time.perf_counter()
            try:
                with summarize_retrieval_logs() as retrieval:
                    profile_messages = await build_person_profile_injection_messages(
                        anchor_message=profile_message,
                        pending_messages=source_messages,
                    )
            except Exception as exc:
                logger.debug(f"{self._runtime.log_prefix} 人物画像自动注入失败，已跳过: {exc}")
                return []
            if retrieval.query_count:
                logger.info(
                    f"{self._runtime.log_prefix} 人物画像自动注入准备完成，"
                    f"按别名检索 {retrieval.query_count} 次，耗时 {time.perf_counter() - started:.2f} 秒"
                )
            return profile_messages

        async def build_image_memory_message() -> str:
            try:
                return await image_memory_injector.build_injection_message(
                    session_id=str(self._runtime.session_id or ""),
                    source_messages=source_messages,
                )
            except Exception as exc:
                logger.debug(f"{self._runtime.log_prefix} 图片记忆自然拉起失败，已跳过: {exc}")
                return ""

        injection_names = ("启发式记忆", "人物画像", "图片记忆")
        pending = set(injection_names)
        elapsed_by_name: Dict[str, float] = {}
        if round_text is not None:
            self._runtime._update_stage_status("组织上下文", "正在准备：启发式记忆、人物画像、图片记忆", round_text=round_text)

        async def measure_injection(name: str, build: Callable[[], Awaitable[Any]]) -> Any:
            started = time.perf_counter()
            try:
                return await build()
            finally:
                elapsed_by_name[name] = time.perf_counter() - started
                pending.discard(name)
                if pending and round_text is not None:
                    remaining = "、".join(item for item in injection_names if item in pending)
                    self._runtime._update_stage_status("组织上下文", f"正在等待：{remaining}", round_text=round_text)

        heuristic_memory_message, profile_messages, image_memory_message = await asyncio.gather(
            measure_injection("启发式记忆", build_heuristic_memory_message),
            measure_injection("人物画像", build_profile_messages),
            measure_injection("图片记忆", build_image_memory_message),
        )
        if context_timings is None:
            details = "，".join(f"{name}={elapsed_by_name[name]:.2f}s" for name in injection_names)
            logger.info(f"{self._runtime.log_prefix} 上下文参考准备完成: {details}")
        else:
            context_timings.update((name, elapsed_by_name[name]) for name in injection_names)
        if global_config.debug.save_maisaka_reasoning:
            # 在宿主注入边界记录实际结果，不改动记忆实现，也不把检索步骤伪装成模型调用。
            def save_memory_steps() -> None:
                for category, name, content in (
                    ("memory_heuristic", "启发式记忆拉取", heuristic_memory_message),
                    ("memory_profile", "人物画像拉取", "\n\n".join(profile_messages)),
                    ("memory_image", "图片记忆拉取", image_memory_message),
                ):
                    PromptCLIVisualizer.build_text_preview_access(
                        f"记录{name}在本轮 Planner 中的实际注入内容。",
                        category=category, chat_id=self._runtime.session_id, request_kind=category,
                        subtitle=f"会话ID: {self._runtime.session_id}", output_title="实际注入内容",
                        output_items=[ContextItemBuilder().set_role(RoleType.User).add_text_content(
                            content or "本轮没有注入内容。",
                        ).build()], metadata={"request_source": "context_injection"},
                    )
            await asyncio.to_thread(save_memory_steps)
        if heuristic_memory_message:
            injected_messages.append(heuristic_memory_message)
        injected_messages.extend(profile_messages)
        if image_memory_message:
            injected_messages.append(image_memory_message)
        return injected_messages

    async def _refresh_jargon_reference_message(
        self,
        selected_history: Optional[list[LLMContextMessage]] = None,
    ) -> Optional[ReferenceMessage]:
        """基于当前 planner 上下文刷新黑话参考消息。"""

        existing_jargon_contents = extract_jargon_reference_contents(self._runtime._chat_history)
        if selected_history is None:
            selected_history, _ = self._runtime._chat_loop_service.select_llm_context_messages(
                self._runtime._chat_history,
                request_kind="planner",
                max_context_size=self._runtime._max_context_size,
                is_group_chat=self._runtime.chat_stream.is_group_session,
            )
        reference_message = await asyncio.to_thread(
            build_jargon_reference_message,
            session_id=str(self._runtime.session_id or ""),
            context_messages=selected_history,
            excluded_contents=existing_jargon_contents,
        )
        if reference_message is None:
            return None
        self._runtime._chat_history.append(reference_message)
        return reference_message

    def _end_planner_no_tool_cycle(
        self,
        planner_extra_lines: list[str],
        *,
        status_line: str,
    ) -> None:
        """结束当前思考轮并进入停止等待状态。"""

        self._runtime._end_planner_continuation()
        self._runtime._reset_consecutive_wait_count("planner_no_tool_end")
        self._runtime._enter_stop_state()
        planner_extra_lines.append(status_line)

    async def _handle_planner_response_actions(
        self,
        *,
        response: ChatResponse,
        cycle_detail: CycleDetail,
        state: CycleRuntimeState,
        planner_extra_lines: list[str],
    ) -> bool:
        """处理 Planner 响应中的工具调用，或无工具输出策略。"""

        # Planner 时间从防抖后的输入批次开始，包含上下文准备、模型请求，直到工具选定。
        # 这段时间内的新消息必须先穿过防抖；旧的等待/静默决策不能盖过已就绪的新输入。
        waiting_decision = not response.tool_calls and not (self.passive_replyer_enabled and self._get_planner_content(response))
        wait_calls = [call for call in response.tool_calls or [] if call.func_name == "wait"]
        wait_context = self._build_tool_availability_context() if wait_calls else None
        if wait_calls and "wait" in get_blocked_builtin_tools(wait_context):
            wait_calls = []
        waiting_decision = waiting_decision or bool(wait_calls)
        if waiting_decision and self._runtime._has_pending_messages():
            await self._runtime._wait_for_message_quiet_period()
            if self._runtime._has_pending_messages():
                # 不写入未执行的工具调用，避免留下没有回执的调用；下一轮统一接入新消息。
                reminder = ChatResponse(output_items=(
                    ContextItemBuilder().set_role(RoleType.User)
                    .set_meta(ContextItemMeta.create(logical_turn_id=self._active_logical_turn_id))
                    .add_text_content(load_prompt("planner_replan").strip()).build(),
                ), request_messages=[], selected_history_count=0, tool_count=0,
                    prompt_tokens=0, built_message_count=0, completion_tokens=0, total_tokens=0)
                self._runtime._chat_history.extend(reminder.raw_messages)
                state.cycle_end = CycleEnd("tool_continue", "新消息已就绪，跳过等待决策并重新规划。")
                return False

        # 无参数 wait 是终止信号，不是供下一轮参考的工具交互。
        # 在写入整段模型输出和执行同批工具前截断，避免留下孤立调用、
        # 参数错误或与终止意图冲突的正文；监控仍保留本轮 Planner 输出。
        if any(not call.args for call in wait_calls) and "wait" not in get_blocked_builtin_tools(wait_context):
            if response.private_screen:
                state.private_screen_tool_names.append("wait")
            self._end_planner_no_tool_cycle(planner_extra_lines, status_line="状态：已结束本轮思考")
            state.cycle_end = self._cycle_end_for_pause_tool("wait:end")
            state.tool_result_summaries = []
            state.tool_monitor_results = []
            await self._emit_planner_progress(cycle_detail, state, [], "")
            return True

        planner_content = self._get_planner_content(response)
        if (response.tool_calls or not self.passive_replyer_enabled) and self._should_replace_reasoning(planner_content):
            planner_content = "我应该根据我上面思考的内容进行反思，重新思考我下一步的行动，我需要分析当前场景，对话，然后直接输出我的想法："
            replaced_items = replace_output_projection(
                cast(Sequence[ModelOutputItem], response.output_items),
                content=planner_content,
                replace_content=True,
            )
            response.output_items = replaced_items
            logger.info(f"{self._runtime.log_prefix} 当前思考与上一轮过于相似，已替换为重新思考提示")

        self._last_reasoning_content = planner_content
        self._runtime._chat_history.extend(response.raw_messages)
        first_tool_call_id = response.tool_calls[0].call_id if response.tool_calls else ""
        await self._emit_planner_progress(cycle_detail, state, [], first_tool_call_id)

        if response.tool_calls:
            tool_started_at = time.time()
            (
                should_pause,
                pause_tool_name,
                tool_result_summaries,
                tool_monitor_results,
            ) = await self._handle_tool_calls(
                response.tool_calls,
                planner_content,
                cycle_detail,
                state,
            )
            cycle_detail.time_records["tool_calls"] = time.time() - tool_started_at
            state.tool_result_summaries = tool_result_summaries
            state.tool_monitor_results = tool_monitor_results
            if should_pause:
                state.cycle_end = self._cycle_end_for_pause_tool(pause_tool_name)
                return True
            state.cycle_end = CycleEnd("tool_continue", "Planner 工具执行完成，继续下一轮内部思考。")
            return False

        if self.passive_replyer_enabled and planner_content:
            await self._reply_from_planner_content(planner_content, cycle_detail, state)
            self._end_planner_no_tool_cycle(
                planner_extra_lines,
                status_line=f"状态：{state.cycle_end.detail}",
            )
            return True

        if self.passive_replyer_enabled:
            logger.warning(f"{self._runtime.log_prefix} Planner 未返回正文或工具调用，不启动回复")
        else:
            content_preview = " ".join(planner_content.split())
            if len(content_preview) > 120:
                content_preview = f"{content_preview[:119]}…"
            logger.warning(
                f"{self._runtime.log_prefix} 本轮 Planner 未返回工具调用: "
                f"content_preview={content_preview!r}"
            )
        self._end_planner_no_tool_cycle(
            planner_extra_lines,
            status_line="状态：已结束本轮思考",
        )
        logger.info(f"{self._runtime.log_prefix} Planner 已结束本轮思考")
        state.cycle_end = CycleEnd("planner_no_tool_end", "Planner本轮思考结束。")
        state.tool_result_summaries = []
        state.tool_monitor_results = []
        return True

    async def _reply_from_planner_content(
        self,
        content: str,
        cycle_detail: CycleDetail,
        state: CycleRuntimeState,
    ) -> None:
        """把最终正文作为指导执行一次回复，不追加虚构的工具调用或工具结果。"""

        started_at = time.time()
        execution_id = uuid.uuid4().hex
        target = state.reply_target_message
        arguments = {
            "msg_id": target.message_id if target is not None else "",
            "reply_intent": content,
        }
        private = state.response is not None and state.response.private_screen
        self._runtime._update_stage_status("Replyer", "根据 Planner 正文生成可见回复")
        tool_ctx = BuiltinToolRuntimeContext(self, self._runtime)
        if target is None:
            result = tool_ctx.build_failure_result("reply", "没有可回复的真实消息。")
        else:
            try:
                snapshot = (
                    state.response.private_reply_snapshot if state.response is not None and private
                    else self._runtime._chat_loop_service.planner_request_snapshot
                )

                async def supplement_runner() -> ReplySupplement:
                    if snapshot is None:
                        raise ValueError("缺少本轮 Planner 请求快照，无法生成回复补充内容")
                    return await generate_reply_supplement(
                        snapshot, content, self._runtime.session_id, self._runtime.chat_stream.is_group_session,
                    )

                if private:
                    state.private_screen_tool_names.append("reply")
                    await self._emit_planner_progress(cycle_detail, state, [])
                    with suppress_request_snapshots():
                        result = await execute_reply(
                            tool_ctx, arguments, call_id=execution_id, target_message=target,
                            supplement_runner=supplement_runner if snapshot is not None else None,
                        )
                else:
                    result = await execute_reply(
                        tool_ctx, arguments, call_id=execution_id, target_message=target,
                        supplement_runner=supplement_runner,
                    )
            except Exception as exc:
                # 直接执行不再经过 ToolRegistry 的异常边界；记录完整异常并结束，不能重新发送。
                logger.exception(f"{self._runtime.log_prefix} Planner 正文触发回复异常")
                result = tool_ctx.build_failure_result("reply", f"回复执行异常：{type(exc).__name__}: {exc}")
        if result.success:
            self._turn_has_visible_reply = True
        if not private:
            await self._record_tool_execution_effects(
                ToolInvocation(tool_name="reply", arguments=arguments, call_id=execution_id,
                               session_id=self._runtime.session_id, stream_id=self._runtime.session_id,
                               reasoning=content, metadata={"source": "planner_text"}),
                result, None,
            )
        ended_at = time.time()
        cycle_detail.time_records["replyer"] = ended_at - started_at
        # 正文触发没有 FunctionCallItem，显式保留来源供回复记录反向跳转。
        monitor_detail = result.metadata.get("monitor_detail")
        if isinstance(monitor_detail, dict) and state.response is not None and state.response.prompt_html_uri:
            monitor_detail["source_planner_uri"] = state.response.prompt_html_uri
        summary = result.get_history_content()
        if not result.success and any(receipt["success"] for receipt in result.metadata.get("send_results", [])):
            summary = f"部分消息已发送，本轮不再重试。{summary}"
        # 沿用现有回复详情展示与持久化字段，但标明它由正文触发，不进入模型的工具协议。
        state.tool_result_summaries = [summary]
        state.tool_monitor_results = [
            {
                "tool_call_id": execution_id,
                "tool_name": "reply",
                "tool_args": arguments,
                "reply_schedule": result.metadata.get("reply_schedule"),
                "reply_supplement": normalize_tool_record_value(result.metadata.get("reply_supplement")),
                "tool_call_source": "planner_text",
                "tool_call_source_label": "Planner 正文触发",
                "success": result.success,
                "summary": summary,
                "started_at": started_at,
                "ended_at": ended_at,
                "duration_ms": (ended_at - started_at) * 1000,
                "detail": normalize_tool_record_value(result.metadata.get("monitor_detail")),
            }
        ]
        if result.success:
            failed_items = result.metadata.get("reply_supplement", {}).get("failed_items", [])
            if failed_items:
                failed_content = "、".join(dict.fromkeys(failed_items))
                state.reply_delivery_notice = (
                    "上一轮回复正文已发送，部分补充内容未发送。" if private
                    else f"上一轮回复正文已发送，未发送的补充内容：{failed_content}。"
                )
            state.cycle_end = CycleEnd("planner_reply_end", "回复完成，已结束本轮思考。")
        else:
            logger.error(f"{self._runtime.log_prefix} Planner 正文触发回复失败：{summary}")
            state.cycle_end = CycleEnd("planner_reply_failed", f"回复失败，已结束本轮思考：{summary}")

    async def _emit_planner_progress(
        self,
        cycle_detail: CycleDetail,
        state: CycleRuntimeState,
        tools: list[dict[str, Any]],
        active_tool_call_id: str = "",
    ) -> None:
        """在工具执行前及每个工具结束后推送当前 Planner 快照。"""

        response = state.response
        assert response is not None
        inspect_content = not response.private_screen
        await emit_planner_snapshot(
            event_type="planner.progress",
            session_id=self._runtime.session_id,
            cycle_id=cycle_detail.cycle_id,
            planner_request_messages=None,
            planner_selected_history_count=None,
            planner_tool_count=None,
            planner_content=response.content if inspect_content else None,
            planner_reasoning=response.reasoning if inspect_content else None,
            planner_model_name=response.model_name,
            planner_tool_calls=response.tool_calls if inspect_content else None,
            planner_native_tool_calls=response.native_tool_calls if inspect_content else None,
            planner_prompt_tokens=response.prompt_tokens,
            planner_completion_tokens=response.completion_tokens,
            planner_total_tokens=response.total_tokens,
            planner_duration_ms=state.planner_duration_ms,
            planner_started_at=state.planner_started_at,
            planner_ended_at=state.planner_ended_at,
            planner_prompt_html_uri=response.prompt_html_uri,
            planner_prompt_cache_hit_tokens=response.prompt_cache_hit_tokens,
            planner_prompt_cache_miss_tokens=response.prompt_cache_miss_tokens,
            planner_context_sections=None,
            tools=tools if inspect_content else None,
            active_tool_call_id=active_tool_call_id if inspect_content else "",
            run_id=self._runtime._monitor_run_id,
            private_screen_tool_names=None if inspect_content else self._private_tool_names(state),
        )

    @staticmethod
    def _private_tool_names(state: CycleRuntimeState) -> list[str]:
        response = state.response
        native_names = [call.tool_type for call in response.native_tool_calls] if response is not None else []
        return [*native_names, *state.private_screen_tool_names]

    async def _emit_flow_step(
        self, step: str, title: str, detail: str, *, cycle_id: Optional[int] = None
    ) -> None:
        """使用当前真实会话与运行标识记录轻量流程节点。"""

        await emit_flow_step(
            session_id=self._runtime.session_id,
            run_id=self._runtime._monitor_run_id,
            cycle_id=cycle_id,
            step=step,
            title=title,
            detail=detail,
        )

    def _select_shared_planner_history(self) -> tuple[Optional[list[LLMContextMessage]], Optional[str]]:
        """本轮只选择一次上下文；测试用的未初始化运行时保持原路径。"""

        runtime = self._runtime
        if not hasattr(runtime, "_chat_loop_service") or not hasattr(runtime, "_chat_history"):
            return None, None
        chat_loop_service = runtime._chat_loop_service
        if not hasattr(chat_loop_service, "select_llm_context_messages"):
            return None, None
        is_group_chat = False
        if hasattr(runtime, "chat_stream"):
            is_group_chat = bool(runtime.chat_stream.is_group_session)
        max_context_size = runtime._max_context_size if hasattr(runtime, "_max_context_size") else None
        return chat_loop_service.select_llm_context_messages(
            runtime._chat_history,
            request_kind="planner",
            max_context_size=max_context_size,
            is_group_chat=is_group_chat,
        )

    async def _run_planner_request(
        self,
        *,
        trigger_message: SessionMessage,
        source_messages: list[SessionMessage],
        round_index: int,
        round_text: str,
        state: CycleRuntimeState,
    ) -> None:
        """准备上下文并执行一次 Planner 请求。"""

        planner_started_at = time.time()
        state.planner_started_at = planner_started_at
        context_started = time.perf_counter()
        context_timings: Dict[str, float] = {}
        selected_history, selection_reason = self._select_shared_planner_history()

        async def prepare_tools() -> tuple[list[ToolDefinitionInput], str]:
            self._runtime._update_stage_status("组织上下文", "正在准备：可用工具", round_text=round_text)
            started = time.perf_counter()
            try:
                return await self._build_action_tool_definitions(selected_history=selected_history)
            finally:
                context_timings["可用工具"] = time.perf_counter() - started

        async def prepare_jargon() -> Optional[ReferenceMessage]:
            self._runtime._update_stage_status("组织上下文", "正在准备：黑话参考", round_text=round_text)
            started = time.perf_counter()
            try:
                message = await self._refresh_jargon_reference_message(selected_history=selected_history)
                if message is not None:
                    logger.debug(f"{self._runtime.log_prefix} 已刷新黑话参考消息")
                return message
            except Exception as exc:
                logger.debug(f"{self._runtime.log_prefix} 黑话参考消息刷新失败，已跳过: {exc}")
                return None
            finally:
                context_timings["黑话参考"] = time.perf_counter() - started

        (action_tool_definitions, deferred_tools_reminder), jargon_reference_message = await asyncio.gather(
            prepare_tools(),
            prepare_jargon(),
        )
        action_tool_definitions = self._limit_tools_for_forced_reply(action_tool_definitions)
        if jargon_reference_message is not None and selected_history is not None:
            selected_history = [*selected_history, jargon_reference_message]
        injected_user_messages = await self._build_planner_injected_user_messages(
            profile_message=trigger_message,
            source_messages=source_messages,
            round_text=round_text,
            context_timings=context_timings,
        )
        if not resolve_enable_visual_planner():
            await asyncio.to_thread(
                log_pending_image_recognition_before_text_planner,
                self._runtime._chat_history,
                log_prefix=self._runtime.log_prefix,
            )
        context_elapsed = time.perf_counter() - context_started
        details = "，".join(f"{name}={elapsed:.2f}s" for name, elapsed in context_timings.items())
        logger.info(f"{self._runtime.log_prefix} 上下文准备完成: 总耗时={context_elapsed:.2f}s（{details}）")
        logger.info(
            f"{self._runtime.log_prefix} 开始思考 "
            f"轮次={round_index + 1} 历史消息={len(self._runtime._chat_history)}"
        )
        state.current_stage_started_at = planner_started_at
        state.action_tool_count = len(action_tool_definitions)
        self._runtime._update_stage_status("Planner", "等待模型响应", round_text=round_text)
        await self._emit_flow_step(
            "planner.requested",
            f"{round_text} · 请求模型",
            f"上下文已整理：历史 {len(self._runtime._chat_history)} 条，可用工具 {state.action_tool_count} 个。",
            cycle_id=self._runtime._cycle_counter,
        )
        try:
            # 通知也可能包装为 SessionBackedMessage；引用目标必须是当前会话的非通知消息。
            # 在请求前固定目标，避免生成期间的新消息改变本次回复的引用对象。
            state.reply_target_message = next(
                (
                    message.original_message for message in reversed(self._runtime._chat_history)
                    if isinstance(message, SessionBackedMessage)
                    and message.original_message.session_id == self._runtime.session_id
                    and not message.original_message.is_notify
                ),
                None,
            )
            def mark_private_screen() -> None:
                state.private_screen = True

            response = await self._run_interruptible_planner(
                on_private_screen=mark_private_screen,
                deferred_tools_reminder=deferred_tools_reminder,
                injected_user_messages=injected_user_messages or None,
                tail_user_messages=build_consecutive_wait_reminders(self._runtime._consecutive_wait_count),
                tool_definitions=action_tool_definitions,
                selected_history=selected_history,
                selection_reason=selection_reason,
            )
        finally:
            state.planner_ended_at = time.time()
            state.planner_duration_ms = (state.planner_ended_at - planner_started_at) * 1000
        state.response = response

    async def _handle_planner_interrupt(
        self,
        *,
        exc: ReqAbortException,
        round_index: int,
        round_text: str,
        current_stage_started_at: float,
        action_tool_count: int,
        private_screen: bool = False,
    ) -> PlannerInterruptResult:
        """处理 Planner 流式请求被新消息打断后的监控响应与重试消息。"""

        self._runtime._update_stage_status(
            "Planner 已打断",
            "收到外部中断信号" if private_screen else str(exc) or "收到外部中断信号",
            round_text=round_text,
        )
        interrupted_at = time.time()
        interrupted_text = "Planner 收到新消息，开始重新决策"
        partial_output = exc.partial_output
        partial_text = partial_output.display_text() if partial_output is not None and not private_screen else ""
        if partial_text:
            interrupted_text = f"[Planner 已被新消息打断，以下为未完成输出]\n\n{partial_text}"
        else:
            interrupted_text += "（中断前尚未收到可展示的输出片段）"
        interrupted_response = ChatResponse(
            output_items=(
                ContextItemBuilder()
                .set_role(RoleType.Assistant)
                .set_meta(ContextItemMeta.create(logical_turn_id=self._active_logical_turn_id))
                .add_text_content(interrupted_text)
                .build(),
            ),
            request_messages=[],
            selected_history_count=len(self._runtime._chat_history),
            tool_count=action_tool_count,
            prompt_tokens=0,
            built_message_count=0,
            completion_tokens=0,
            total_tokens=0,
            model_name=partial_output.model_name if partial_output is not None else "",
            prompt_section=None,
            private_screen=private_screen,
        )
        if partial_text:
            # 保留被打断的分析，并先于下面接入的新消息写入上下文。
            # 工具参数片段只作为文本保留，不创建可执行的 tool_call Item。
            self._runtime._chat_history.extend(interrupted_response.raw_messages)
        extra_lines = [
            "状态：已被新消息打断",
            "打断位置：Planner 请求流式响应阶段",
            f"打断耗时：{interrupted_at - current_stage_started_at:.3f} 秒",
        ]
        logger.info(
            f"{self._runtime.log_prefix} Planner 打断成功: "
            f"回合={round_index + 1} "
            f"开始时间={current_stage_started_at:.3f} "
            f"打断时间={interrupted_at:.3f} "
            f"耗时={interrupted_at - current_stage_started_at:.3f} 秒"
        )
        if not self._runtime._has_pending_messages() or round_index >= self._runtime._max_internal_rounds:
            return PlannerInterruptResult(interrupted_response, extra_lines, [])

        interrupted_messages, _ = await self._ingest_pending_messages()
        if not interrupted_messages:
            return PlannerInterruptResult(interrupted_response, extra_lines, [])

        logger.info(f"{self._runtime.log_prefix} 保持活跃状态，直接重试 Planner: 回合={round_index + 1}")
        caller_message = exc.caller_message if isinstance(exc, PlannerMessageInterrupt) else None
        return PlannerInterruptResult(
            interrupted_response, extra_lines, interrupted_messages, self._caller_anchor(caller_message)
        )

    @staticmethod
    def _get_planner_content(response: ChatResponse) -> str:
        """只提取 Planner 正文，不将 Provider 原生 reasoning 传给工具和 replyer。"""

        content = response.content
        return content.strip() if content is not None else ""

    @staticmethod
    def _cycle_end_for_pause_tool(pause_tool_name: Optional[str]) -> CycleEnd:
        """返回工具要求暂停时对应的结束原因。"""

        if pause_tool_name == STOP_AFTER_EXECUTION_PAUSE_REASON:
            return CycleEnd(
                "tool_stop_after_execution",
                "插件工具请求在当前批次执行完成后结束 Planner，并等待新消息。",
            )
        if pause_tool_name == "wait:end":
            return CycleEnd("planner_no_tool_end", "暂时不行动，等待新消息")
        if pause_tool_name == "wait":
            return CycleEnd("tool_pause:wait", "Planner 调用 wait，本轮暂停并在等待结束后继续判断。")
        if pause_tool_name == "reply:wait:end":
            return CycleEnd("planner_no_tool_end", "回复已发送，after_reply=wait 未指定时间，结束本轮思考。")
        if pause_tool_name == "reply:wait":
            return CycleEnd("tool_pause:wait", "回复已发送，after_reply=wait 等待后继续判断。")
        if pause_tool_name:
            return CycleEnd(f"tool_pause:{pause_tool_name}", f"工具 {pause_tool_name} 要求暂停当前思考循环。")
        return CycleEnd("tool_pause", "工具要求暂停当前思考循环。")

    @staticmethod
    def _cycle_end_for_max_rounds(max_internal_rounds: int) -> CycleEnd:
        """返回达到内部思考轮次上限时的结束原因。"""

        return CycleEnd("max_rounds", f"已达到内部思考轮次上限 {max_internal_rounds}，本轮处理结束。")

    async def _ingest_pending_messages(self) -> Tuple[List[SessionMessage], Optional[SessionMessage]]:
        """收齐并接入消息，同时保留本批选中的调用者来源。"""

        if not self._runtime._has_pending_messages():
            return [], None

        await self._runtime._wait_for_message_quiet_period()
        self._runtime._mark_message_turn_unscheduled()
        messages = self._runtime._collect_pending_messages()
        if not messages:
            return [], None

        forced_message = self._runtime._find_forced_turn_message(messages)
        if forced_message is not None:
            # 此消息已在当前思考接入，不能再强制放行后面的普通消息。
            self._runtime._consume_forced_turn_reason()

        await self._ingest_messages(messages)
        logger.info(f"{self._runtime.log_prefix} 已将 {len(messages)} 条新消息接入当前思考")
        await self._emit_flow_step(
            "messages.merged", "接入新消息", f"已将 {len(messages)} 条新消息接入当前思考，供下一轮判断。",
            cycle_id=self._runtime._cycle_counter,
        )
        return messages, forced_message if forced_message is not None else messages[-1]

    async def _start_cycle_round(self, round_index: int) -> tuple[CycleDetail, str]:
        """启动一轮内部循环。"""

        cycle_detail = self._start_cycle()
        round_text = f"第 {round_index + 1}/{self._runtime._max_internal_rounds} 轮"
        self._runtime._log_cycle_started(cycle_detail, round_index)
        self._runtime._update_stage_status("启动循环", f"循环 {cycle_detail.cycle_id}", round_text=round_text)
        await self._emit_flow_step(
            "cycle.started", f"开始{round_text}思考", "准备参考信息并整理本轮上下文。",
            cycle_id=cycle_detail.cycle_id,
        )
        return cycle_detail, round_text

    async def _refresh_visual_placeholders_for_cycle(self, cycle_detail: CycleDetail) -> None:
        """刷新本轮开始前可用的视觉占位消息。"""

        visual_refresh_started_at = time.time()
        refreshed_message_count = await self._refresh_chat_history_visual_placeholders()
        cycle_detail.time_records["visual_refresh"] = time.time() - visual_refresh_started_at
        if refreshed_message_count > 0:
            logger.info(f"{self._runtime.log_prefix} 本轮思考前已刷新 {refreshed_message_count} 条视觉占位历史消息")

    async def _prepare_turn_start_context(
        self,
        queued_trigger: TurnTrigger,
    ) -> TurnStartContext:
        """消费触发信号并准备本轮初始消息与触发消息。"""

        message_triggered, timeout_triggered, proactive_triggered, screen_trigger, queued_caller = (
            self._drain_ready_turn_triggers(queued_trigger)
        )
        proactive_triggered = proactive_triggered or screen_trigger is not None
        silence_triggered = self._runtime._message_turn_scheduler.consume_silence_trigger()
        silent_reply_frequency = self._runtime._is_reply_frequency_silent()

        # 定时信号入队后，最后一轮可能才完成记账。
        timeout_triggered = timeout_triggered and self._runtime._message_turn_scheduler.allows_timed_wakeup
        if not (message_triggered or timeout_triggered or proactive_triggered or silence_triggered):
            return TurnStartContext([], None, False, False, silent_reply_frequency)

        if (
            self._runtime._agent_state == self._runtime._STATE_WAIT
            and not (proactive_triggered or silence_triggered)
            and not (
                message_triggered
                and self._runtime._has_pending_messages()
                and self._runtime._message_turn_scheduler.accepted_wait_started_at == self._runtime._pending_wait_started_at
            )
        ):
            if timeout_triggered:
                if not self._runtime._message_turn_scheduler.accept_wait_timeout():
                    self._runtime._chat_history.append(
                        self._build_wait_completed_message(has_new_messages=self._runtime._has_pending_messages())
                    )
                    self._runtime._end_planner_continuation()
                    self._runtime._enter_stop_state()
                    self._runtime._update_stage_status("空闲", "定时等待结束，本次未唤醒思考")
                    if message_triggered:
                        self._runtime._mark_message_turn_unscheduled()
                    return TurnStartContext([], None, False, False, silent_reply_frequency)
            elif not silent_reply_frequency:
                self._runtime._mark_message_turn_unscheduled()
                logger.debug(f"{self._runtime.log_prefix} 当前仍处于 wait 状态，忽略消息触发并继续等待超时")
                return TurnStartContext([], None, False, False, silent_reply_frequency)

        if self._runtime._has_pending_messages():
            # 消息、timeout、主动任务都可能带走消息缓存，不能绕过当前批次的防抖等待。
            await self._runtime._wait_for_message_quiet_period()
        if message_triggered:
            self._runtime._mark_message_turn_unscheduled()

        cached_messages = self._runtime._collect_pending_messages() if self._runtime._has_pending_messages() else []
        # 与收批同步消费，避免上下文整理期间收到的新 @ 被本轮清除。
        if not silent_reply_frequency and (force_reason := self._runtime._consume_forced_turn_reason()):
            logger.info(f"{self._runtime.log_prefix} {force_reason}")
        continuation_logical_turn_id: str | None = None
        if cached_messages:
            self._runtime._enter_running_state()
            self._runtime._update_stage_status(
                "消息整理",
                f"待处理消息 {len(cached_messages)} 条",
            )
            if self._runtime._has_pending_wait_tool_call():
                wait_message = self._build_wait_completed_message(has_new_messages=True)
                continuation_logical_turn_id = wait_message.logical_turn_id
                self._runtime._chat_history.append(wait_message)
            await self._ingest_messages(cached_messages)
            trigger_message = cached_messages[-1]
        elif proactive_triggered:
            trigger_message = self._runtime._consume_proactive_trigger_message() or screen_trigger
            proactive_logical_turn_id = self._runtime._consume_proactive_logical_turn_id()
            if trigger_message is None:
                logger.warning(f"{self._runtime.log_prefix} 主动触发缺少对应的触发消息，跳过本轮")
                return TurnStartContext([], None, timeout_triggered, proactive_triggered, silent_reply_frequency)
            # 主动任务排队后，上一轮仍可能进入 wait；消费时必须再次恢复运行状态，
            # 避免补齐 wait 结果并取消超时任务后，残留等待状态阻止后续消息调度。
            self._runtime._enter_running_state()
            await self._runtime.restore_proactive_user_context()
            await self._emit_flow_step("turn.proactive", "主动思考触发", "按已安排的主动触发继续判断当前对话。")
            if self._runtime._has_pending_wait_tool_call():
                wait_message = self._build_wait_completed_message(has_new_messages=False)
                continuation_logical_turn_id = wait_message.logical_turn_id
                self._runtime._chat_history.append(wait_message)
            elif proactive_logical_turn_id:
                continuation_logical_turn_id = proactive_logical_turn_id
        elif silence_triggered:
            trigger_message = self._runtime.message_cache[-1] if self._runtime.message_cache else None
            if trigger_message is None:
                return TurnStartContext([], None, timeout_triggered, proactive_triggered, silent_reply_frequency)
            self._runtime._enter_running_state()
            if self._runtime._has_pending_wait_tool_call():
                wait_message = self._build_wait_completed_message(has_new_messages=False)
                continuation_logical_turn_id = wait_message.logical_turn_id
                self._runtime._chat_history.append(wait_message)
            await self._emit_flow_step("turn.silence", "静默查看触发", "预计消息到达时间已过，概率判定通过，查看当前对话。")
        elif timeout_triggered and self._runtime._has_pending_wait_tool_call():
            trigger_message = self._runtime.message_cache[-1] if self._runtime.message_cache else None
            if trigger_message is None:
                logger.warning(f"{self._runtime.log_prefix} wait 超时后没有可复用的触发消息，跳过本轮")
                return TurnStartContext([], None, timeout_triggered, proactive_triggered, silent_reply_frequency)
            logger.info(f"{self._runtime.log_prefix} 等待结束，再看一眼！")
            self._runtime._enter_running_state()
            wait_message = self._build_wait_completed_message(has_new_messages=False)
            continuation_logical_turn_id = wait_message.logical_turn_id
            self._runtime._chat_history.append(wait_message)
        else:
            logger.debug(f"{self._runtime.log_prefix} 消息已由当前内部轮次处理，忽略过期的轮次触发")
            return TurnStartContext([], None, timeout_triggered, proactive_triggered, silent_reply_frequency)

        return TurnStartContext(
            cached_messages,
            trigger_message,
            timeout_triggered,
            proactive_triggered,
            silent_reply_frequency,
            continuation_logical_turn_id,
            self._caller_anchor(queued_caller) if queued_caller in cached_messages else None,
        )

    async def _finalize_cycle(
        self,
        *,
        cycle_detail: CycleDetail,
        round_index: int,
        state: CycleRuntimeState,
    ) -> CycleEnd:
        """渲染并广播一次内部循环的收尾信息。"""

        completed_cycle = await self._end_cycle(cycle_detail)
        if state.reply_delivery_notice:
            self._runtime._chat_history.append(ReferenceMessage(
                content=state.reply_delivery_notice, timestamp=datetime.now(), display_prefix="[回复发送回执]",
            ))
        cycle_end = state.cycle_end
        if state.response is not None and not state.planner_interrupted and cycle_end.reason not in {
            "cycle_error", "cancelled",
        }:
            self._runtime._message_turn_scheduler.record_planner_run()
        if round_index + 1 >= self._runtime._max_internal_rounds:
            if (
                cycle_end.reason == "tool_pause:wait" and self._runtime.scene.is_group
                and self._runtime._has_pending_wait_tool_call()
            ):
                # 在最后一轮闭合 wait 回执，避免超时后重新领取一整回合的额度。
                self._runtime._chat_history.append(
                    self._build_wait_completed_message(has_new_messages=self._runtime._has_pending_messages())
                )
                self._runtime._end_planner_continuation()
                self._runtime._enter_stop_state()
                cycle_end = self._cycle_end_for_max_rounds(self._runtime._max_internal_rounds)
            elif cycle_end.reason in {"continue", "tool_continue"}:
                cycle_end = self._cycle_end_for_max_rounds(self._runtime._max_internal_rounds)

        response = state.response
        private = state.private_screen or (response is not None and response.private_screen)
        inspect_content = response is not None and not private
        visible_response = response if inspect_content else None
        tool_records = [] if private else state.tool_monitor_results
        # 记录先在线程中保存并回填监控数据，终端开关仅影响后续打印。
        tool_prompt_panels = await asyncio.to_thread(
            self._runtime._prepare_tool_prompt_records, tool_records
        )
        await asyncio.to_thread(
            self._runtime._render_context_usage_panel,
            tool_prompt_panels=tool_prompt_panels,
            cycle_id=cycle_detail.cycle_id,
            time_records=dict(completed_cycle.time_records),
            planner_selected_history_count=response.selected_history_count if response is not None else None,
            planner_prompt_tokens=response.prompt_tokens if response is not None else None,
            planner_model_name=response.model_name if response is not None else None,
            planner_response=(visible_response.content or "") if visible_response is not None else "",
            planner_tool_calls=visible_response.tool_calls if visible_response is not None else None,
            planner_tool_results=[] if private else state.tool_result_summaries,
            planner_tool_detail_results=tool_records,
            planner_prompt_section=response.prompt_section if response is not None else None,
            planner_extra_lines=state.planner_extra_lines,
        )
        await emit_planner_snapshot(
            event_type="planner.finalized",
            session_id=self._runtime.session_id,
            cycle_id=cycle_detail.cycle_id,
            run_id=self._runtime._monitor_run_id,
            planner_request_messages=visible_response.request_messages if visible_response is not None else None,
            planner_selected_history_count=response.selected_history_count if response is not None else None,
            planner_tool_count=response.tool_count if response is not None else None,
            planner_content=visible_response.content if visible_response is not None else None,
            planner_reasoning=visible_response.reasoning if visible_response is not None else None,
            planner_model_name=response.model_name if response is not None else None,
            planner_tool_calls=visible_response.tool_calls if visible_response is not None else None,
            planner_native_tool_calls=visible_response.native_tool_calls if visible_response is not None else None,
            planner_prompt_tokens=response.prompt_tokens if response is not None else None,
            planner_completion_tokens=response.completion_tokens if response is not None else None,
            planner_total_tokens=response.total_tokens if response is not None else None,
            planner_duration_ms=state.planner_duration_ms if response is not None else None,
            planner_started_at=state.planner_started_at,
            planner_ended_at=state.planner_ended_at,
            planner_prompt_html_uri=response.prompt_html_uri if response is not None else None,
            planner_prompt_cache_hit_tokens=response.prompt_cache_hit_tokens if response is not None else None,
            planner_prompt_cache_miss_tokens=response.prompt_cache_miss_tokens if response is not None else None,
            planner_context_sections=list(response.context_sections) if response is not None else None,
            tools=tool_records,
            time_records=dict(completed_cycle.time_records),
            agent_state=self._runtime._agent_state,
            planner_interrupted=state.planner_interrupted,
            end_reason=cycle_end.reason,
            end_detail="" if private else cycle_end.detail,
            private_screen_tool_names=self._private_tool_names(state) if private else None,
        )
        self._runtime._message_turn_scheduler.record_cycle_result(cycle_end.reason)
        return cycle_end

    async def run_loop(self) -> None:
        """独立消费消息批次，并执行对应的内部思考轮次。"""
        try:
            while self._runtime._running:
                queued_trigger = await self._runtime._internal_turn_queue.get()
                turn_start_context = await self._prepare_turn_start_context(queued_trigger)
                if turn_start_context.trigger_message is None:
                    continue

                cached_messages = turn_start_context.cached_messages
                trigger_message = turn_start_context.trigger_message
                caller_message = turn_start_context.caller_message
                # 启动及打断重试时已有选中的来源，随后接入的消息仍进入上下文。
                caller_selected_for_request = True

                if turn_start_context.silent_reply_frequency:
                    await self._handle_silent_turn(
                        cached_messages=cached_messages,
                        timeout_triggered=turn_start_context.timeout_triggered,
                        proactive_triggered=turn_start_context.proactive_triggered,
                    )
                    continue

                trace_token = reasoning_trace_id.set(uuid.uuid4().hex)
                try:
                    self._turn_passive_replyer = global_config.experimental.passive_replyer
                    self._runtime._chat_loop_service.passive_replyer_override = self._turn_passive_replyer
                    self._active_logical_turn_id = turn_start_context.logical_turn_id or uuid.uuid4().hex
                    round_index = self._runtime._message_turn_scheduler.start_planner_turn(self._active_logical_turn_id)
                    self._runtime._planner_interrupt.start_turn(is_group=self._runtime.chat_stream.is_group_session)
                    self._turn_tool_call_counts = {}
                    self._force_reply_without_tools = False
                    self._turn_has_visible_reply = False
                    while round_index < self._runtime._max_internal_rounds:
                        # 工具执行或整理上下文期间收到的消息，在下一次模型请求前补齐。
                        pending_round_messages, pending_caller = (
                            await self._ingest_pending_messages() if round_index > 0 else ([], None)
                        )
                        if pending_round_messages:
                            trigger_message = pending_round_messages[-1]
                            if caller_selected_for_request:
                                cached_messages = [*cached_messages, *pending_round_messages]
                            else:
                                cached_messages = pending_round_messages
                                caller_message = self._caller_anchor(pending_caller)
                        caller_selected_for_request = False
                        if (
                            round_index == self._runtime._max_internal_rounds - 1
                            and self._turn_tool_call_counts
                            and not self._turn_has_visible_reply
                        ):
                            self._force_reply_without_tools = True

                        cycle_detail, round_text = await self._start_cycle_round(round_index)
                        state = CycleRuntimeState(caller_message=caller_message)
                        try:
                            await self._refresh_visual_placeholders_for_cycle(cycle_detail)
                            await self._post_process_chat_history_after_cycle(cycle_detail, consume_references=False)

                            self._runtime._start_planner_continuation()
                            await self._run_planner_request(
                                trigger_message=trigger_message,
                                source_messages=cached_messages or [trigger_message],
                                round_index=round_index,
                                round_text=round_text,
                                state=state,
                            )
                            cycle_detail.time_records["planner"] = state.planner_duration_ms / 1000
                            # logger.info(
                            #     f"{self._runtime.log_prefix} 规划器执行完成: "
                            #     f"回合={round_index + 1} "
                            #     f"耗时={cycle_detail.time_records['planner']:.3f} 秒"
                            # )
                            planner_response = state.response
                            if planner_response is None:
                                raise RuntimeError("Planner 响应缺失")
                            should_break_after_action = await self._handle_planner_response_actions(
                                response=planner_response,
                                cycle_detail=cycle_detail,
                                state=state,
                                planner_extra_lines=state.planner_extra_lines,
                            )
                            if should_break_after_action:
                                break
                            continue
                        except ReqAbortException as exc:
                            state.planner_interrupted = True
                            state.cycle_end = CycleEnd("planner_interrupted", "Planner 被新消息打断，当前轮结束。")
                            interrupt_result = await self._handle_planner_interrupt(
                                exc=exc,
                                round_index=round_index,
                                round_text=round_text,
                                current_stage_started_at=state.current_stage_started_at,
                                action_tool_count=state.action_tool_count,
                                private_screen=state.private_screen,
                            )
                            state.response = interrupt_result.response
                            state.planner_extra_lines = interrupt_result.extra_lines
                            if not interrupt_result.retry_messages:
                                break

                            cached_messages = interrupt_result.retry_messages
                            trigger_message = interrupt_result.retry_messages[-1]
                            caller_message = interrupt_result.caller_message
                            caller_selected_for_request = True
                            continue
                        except asyncio.CancelledError:
                            state.cycle_end = CycleEnd("cancelled", "思考任务已取消，本轮结束。")
                            raise
                        except Exception as exc:
                            state.cycle_end = CycleEnd("cycle_error", f"本轮处理异常：{exc}")
                            raise
                        finally:
                            state.cycle_end = await self._finalize_cycle(
                                cycle_detail=cycle_detail,
                                round_index=round_index,
                                state=state,
                            )
                            if not state.planner_interrupted:
                                round_index += 1
                finally:
                    reasoning_trace_id.reset(trace_token)
                    self._turn_passive_replyer = None
                    self._runtime._chat_loop_service.passive_replyer_override = None
                    self._active_logical_turn_id = None
                    if self._runtime._agent_state == self._runtime._STATE_RUNNING:
                        self._runtime._enter_stop_state()
                    if self._runtime._running:
                        if self._runtime._agent_state == self._runtime._STATE_WAIT:
                            self._runtime._update_stage_status("等待", "等待后继续思考")
                        else:
                            self._runtime._update_stage_status("空闲", "本轮处理结束")
                    self._runtime._message_turn_scheduler.finish_planner_turn()
        except asyncio.CancelledError:
            self._runtime._log_internal_loop_cancelled()
            raise
        except RespNotOkException as exc:
            self._runtime._update_stage_status(
                "错误",
                f"模型响应异常 HTTP {exc.status_code} - {exc}",
            )
            logger.error(
                f"{self._runtime.log_prefix} Maisaka 内部循环发生异常: 模型响应异常 HTTP {exc.status_code} - {exc}"
            )
            raise
        except Exception as exc:
            self._runtime._update_stage_status("错误", str(exc))
            logger.exception(f"{self._runtime.log_prefix} Maisaka 内部循环发生异常")
            raise

    async def _handle_silent_turn(
        self,
        *,
        cached_messages: list[SessionMessage],
        timeout_triggered: bool,
        proactive_triggered: bool,
    ) -> None:
        """群聊频率为 0 或私聊暂停时只消费消息和维护历史，不进入 Planner。"""

        self._runtime._clear_forced_turn_state()
        if proactive_triggered:
            self._runtime._consume_proactive_trigger_message()
            self._runtime._consume_proactive_logical_turn_id()

        cycle_detail = CycleDetail(cycle_id=self._runtime._cycle_counter)
        await self._post_process_chat_history_after_cycle(
            cycle_detail,
            enable_compaction=False,
        )
        self._runtime._enter_stop_state()
        silent_reason = self._runtime.scene.silent_reason
        if self._runtime._running:
            self._runtime._update_stage_status("空闲", f"{silent_reason}，已静默接收消息")

        trigger_labels: list[str] = []
        if cached_messages:
            trigger_labels.append(f"消息={len(cached_messages)}")
        if timeout_triggered:
            trigger_labels.append("wait_timeout")
        if proactive_triggered:
            trigger_labels.append("proactive")
        trigger_text = " ".join(trigger_labels) if trigger_labels else "无新消息"
        logger.info(f"{self._runtime.log_prefix} {silent_reason}，静默接收并完成历史维护，不进入 Planner；{trigger_text}")
        await self._emit_flow_step("turn.silent", "本轮静默处理", f"{silent_reason}，已接收消息并维护历史，不进入思考。")

    def _drain_ready_turn_triggers(
        self,
        queued_trigger: TurnTrigger,
    ) -> tuple[bool, bool, bool, Optional[SessionMessage], Optional[SessionMessage]]:
        """合并当前已就绪的消息触发信号，并保留消息门控选中的来源。"""

        message_triggered = timeout_triggered = proactive_triggered = False
        screen_trigger = caller_message = None

        while True:
            if isinstance(queued_trigger, MessageTurnTrigger):
                message_triggered = True
                if caller_message is None:
                    caller_message = queued_trigger.caller_message
            elif queued_trigger == "proactive":
                proactive_triggered = True
            elif queued_trigger == "desktop_pet_screen":
                screen_trigger = self._runtime.consume_desktop_screen_wake()
            elif isinstance(queued_trigger, WaitTimeoutTrigger):
                # 已结束的 wait 即使还有信号排队，也不能唤醒或结束后来的 wait。
                if queued_trigger.tool_call_id == self._runtime._pending_wait_tool_call_id:
                    timeout_triggered = True
            try:
                queued_trigger = self._runtime._internal_turn_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        return message_triggered, timeout_triggered, proactive_triggered, screen_trigger, caller_message

    def _build_wait_completed_message(self, *, has_new_messages: bool) -> ToolResultMessage | WaitCompletedMessage:
        """独立 wait 补齐工具结果，reply 后的等待只追加上下文提醒。"""
        after_reply = self._runtime._pending_wait_after_reply
        tool_call_id, logical_turn_id, elapsed_seconds, requested_seconds = self._runtime._consume_pending_wait_state()
        content = load_prompt("planner_wait_completed", wait_state=json.dumps({
            "elapsed_seconds": round(elapsed_seconds, 1),
            "requested_seconds": requested_seconds,
            "has_new_messages": has_new_messages,
        }, ensure_ascii=False)).strip()
        if after_reply:
            return WaitCompletedMessage(
                content=content, timestamp=datetime.now(), logical_turn_id=logical_turn_id,
                remaining_uses_value=None, display_prefix="[回复后等待结束]",
            )
        return ToolResultMessage(
            content=content,
            timestamp=datetime.now(),
            tool_call_id=tool_call_id,
            logical_turn_id=logical_turn_id,
            tool_name="wait",
        )

    async def _ingest_messages(self, messages: list[SessionMessage]) -> None:
        """处理传入消息列表，将其转换为历史消息并加入聊天历史缓存。"""
        for message in messages:
            history_message = await self._build_history_message(message)
            if history_message is None:
                continue

            self._insert_chat_history_message(history_message)

    async def _build_history_message(
        self,
        message: SessionMessage,
        *,
        source_kind: str = "user",
    ) -> Optional[LLMContextMessage]:
        """根据真实消息构造对应的上下文消息。"""

        source_sequence = message.raw_message
        visible_text = self._build_legacy_visible_text(message, source_sequence, source_kind=source_kind)
        include_chat_id = self._runtime._is_focus_mode_active_for_current_chat()
        planner_prefix = build_planner_user_prefix_from_session_message(
            message,
            include_chat_id=include_chat_id,
            is_self_message=source_kind == "guided_reply",
        )
        if contains_complex_message(source_sequence):
            return ComplexSessionMessage.from_complex_session_message(
                message,
                planner_prefix=planner_prefix,
                visible_text=visible_text,
                source_kind=source_kind,
            )

        user_sequence = await self._build_message_sequence(message, planner_prefix=planner_prefix)
        if not user_sequence.components:
            return None

        return SessionBackedMessage.from_session_message(
            message,
            raw_message=user_sequence,
            visible_text=visible_text,
            source_kind=source_kind,
        )

    async def _build_message_sequence(
        self,
        message: SessionMessage,
        *,
        planner_prefix: str,
    ) -> MessageSequence:
        message_sequence = build_prefixed_message_sequence(message.raw_message, planner_prefix)
        if resolve_enable_visual_planner():
            await self._hydrate_visual_components(message_sequence.components)
        return message_sequence

    async def _hydrate_visual_components(self, planner_components: Sequence[object]) -> None:
        """历史组件保持 hash 与文本；保留下来的图片在编码时再按 64MB 预算读盘。"""

        del planner_components

    async def _refresh_chat_history_visual_placeholders(
        self,
        *,
        chat_history: Optional[List[LLMContextMessage]] = None,
        wait_for_text_model: bool = False,
    ) -> int:
        """规划或回复前刷新历史占位；纯文本回复器可复用规划器的识图等待。"""

        history = self._runtime._chat_history if chat_history is None else chat_history
        refreshed_count = await self._refresh_chat_history_visual_placeholders_once(history)
        wait_seconds = self._resolve_image_recognition_wait_seconds(wait_for_text_model=wait_for_text_model)
        if wait_seconds <= 0:
            return refreshed_count

        wake_event = asyncio.Event()
        subscribe_image_recognition_wake(wake_event)
        deadline = time.monotonic() + wait_seconds
        try:
            while True:
                if not await asyncio.to_thread(has_pending_image_recognition, history):
                    break
                remaining_seconds = deadline - time.monotonic()
                if remaining_seconds <= 0:
                    break
                wake_event.clear()
                if not await asyncio.to_thread(has_pending_image_recognition, history):
                    break
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=remaining_seconds)
                except TimeoutError:
                    break
                refreshed_count += await self._refresh_chat_history_visual_placeholders_once(history)
        finally:
            unsubscribe_image_recognition_wake(wake_event)

        refreshed_count += await self._refresh_chat_history_visual_placeholders_once(history)
        return refreshed_count

    def _resolve_image_recognition_wait_seconds(self, *, wait_for_text_model: bool = False) -> float:
        if not wait_for_text_model and resolve_enable_visual_planner():
            return 0.0

        try:
            wait_seconds = float(global_config.visual.wait_image_recognize_max_time)
        except (TypeError, ValueError):
            return 0.0

        return max(0.0, wait_seconds)

    async def _refresh_chat_history_visual_placeholders_once(self, chat_history: List[LLMContextMessage]) -> int:
        return await refresh_chat_history_visual_placeholders(
            chat_history=chat_history,
            build_history_message=lambda message, source_kind: self._build_history_message(
                message,
                source_kind=source_kind,
            ),
            build_visible_text=lambda message, source_kind: self._build_legacy_visible_text(
                message,
                message.raw_message,
                source_kind=source_kind,
            ),
        )

    def _build_legacy_visible_text(
        self,
        message: SessionMessage,
        source_sequence: MessageSequence,
        *,
        source_kind: str = "user",
    ) -> str:
        return build_session_message_visible_text(
            message,
            source_sequence,
            include_reply_components=source_kind != "guided_reply",
        )

    def _insert_chat_history_message(self, message: LLMContextMessage) -> int:
        """将消息按处理顺序追加到聊天历史末尾。"""
        self._runtime._chat_history.append(message)
        return len(self._runtime._chat_history) - 1

    def _start_cycle(self) -> CycleDetail:
        """开始一轮 Maisaka 思考循环。"""
        self._runtime._cycle_counter += 1
        self._runtime._current_cycle_detail = CycleDetail(cycle_id=self._runtime._cycle_counter)
        self._runtime._current_cycle_detail.thinking_id = f"maisaka_tid{round(time.time(), 2)}"
        return self._runtime._current_cycle_detail

    async def _end_cycle(self, cycle_detail: CycleDetail, only_long_execution: bool = True) -> CycleDetail:
        """结束并记录一轮 Maisaka 思考循环。"""
        await self._post_process_chat_history_after_cycle(cycle_detail)
        cycle_detail.end_time = time.time()

        timer_strings = [
            f"{name}: {duration:.2f}s"
            for name, duration in cycle_detail.time_records.items()
            if not only_long_execution or duration >= 0.1
        ]
        self._runtime._log_cycle_completed(cycle_detail, timer_strings)
        return cycle_detail

    async def _post_process_chat_history_after_cycle(
        self,
        cycle_detail: CycleDetail,
        *,
        enable_compaction: bool = True,
        consume_references: bool = True,
    ) -> None:
        """生成滚动状态后提交裁切；压缩失败也丢弃本批旧原文，继续处理近期消息。"""
        original_history = list(self._runtime._chat_history)
        process_result = process_chat_history_after_cycle(
            self._runtime._chat_history,
            max_context_size=self._runtime._max_context_size,
            max_context_tokens=self._runtime._max_context_tokens,
            prompt_tokens=self._runtime._chat_loop_service.last_planner_prompt_tokens,
            pending_call_ids=self._runtime._get_pending_wait_tool_call_ids(),
            consume_references=consume_references,
        )
        if process_result.changed_count <= 0:
            return

        trimmed_chat_count = sum(message.count_in_context for message in process_result.removed_messages)
        final_history = process_result.history
        if process_result.removed_messages and enable_compaction:
            planner_snapshot = self._runtime._chat_loop_service.planner_request_snapshot
            if planner_snapshot is None:
                # 冷启动或上次摘要提交后必须先完成一次 Planner 请求，才能复用真实前缀。
                return
            summary_started_at = time.time()
            previous_summary = next(
                (message for message in reversed(original_history) if isinstance(message, ContextSummaryMessage)), None
            )
            summary: ContextSummaryMessage | None = None
            try:
                summary = await build_context_summary(
                    process_result.removed_messages,
                    planner_snapshot=planner_snapshot,
                    previous_summary=previous_summary,
                    recent_messages=[message for message in final_history if not isinstance(message, ContextSummaryMessage)],
                    session_id=self._runtime.session_id,
                )
            except Exception:
                logger.exception(f"{self._runtime.log_prefix} 上下文压缩失败，将直接裁切本批旧原文，不再重试本批内容")
            finally:
                cycle_detail.time_records["context_compaction"] = time.time() - summary_started_at
            # /clear 或其他异步操作可能在模型请求期间改变历史，禁止用旧快照覆盖新状态。
            if len(self._runtime._chat_history) != len(original_history) or any(
                current is not original
                for current, original in zip(self._runtime._chat_history, original_history, strict=True)
            ):
                logger.info(f"{self._runtime.log_prefix} 压缩期间上下文已改变，取消提交旧快照")
                return
            if summary is not None:
                final_history = [summary, *[
                    message for message in final_history if not isinstance(message, ContextSummaryMessage)
                ]]
                logger.info(
                    f"{self._runtime.log_prefix} 上下文压缩完成: "
                    f"压缩={trimmed_chat_count} 保留原文={process_result.remaining_context_count} "
                    f"摘要字符={len(summary.content)}"
                )
            # 失败时直接提交已规划的裁切，保留上一份有效摘要；清除快照后不再尝试同一批旧原文。

        self._runtime._chat_history = final_history
        if process_result.removed_messages:
            self._runtime._chat_loop_service.planner_request_snapshot = None
            self._runtime._chat_loop_service.last_planner_prompt_tokens = 0
        if trimmed_chat_count <= 0:
            return
        # 常规收尾不单独展示，仅在确实裁切上下文后记录附加处理。
        # 捕获本次运行与轮次，后台学习结束时可能已进入下一轮。
        run_id = self._runtime._monitor_run_id
        cycle_id = cycle_detail.cycle_id

        async def report_learning(learning: Dict[str, Any]) -> None:
            await emit_flow_step(
                session_id=self._runtime.session_id,
                run_id=run_id,
                cycle_id=cycle_id,
                step="context.trimmed",
                title="上下文裁切",
                detail=f"已裁切 {trimmed_chat_count} 条，保留 {process_result.remaining_context_count} 条上下文。",
                trim={
                    "removed_count": trimmed_chat_count,
                    "remaining_count": process_result.remaining_context_count,
                    "learning": learning,
                },
            )

        await report_learning({"status": "pending", "detail": "准备学习", "learners": []})
        self._runtime._log_history_trimmed(
            trimmed_chat_count,
            process_result.remaining_context_count,
        )
        await self._runtime._trigger_trimmed_history_learning(
            process_result.removed_messages, on_progress=report_learning
        )

    @staticmethod
    def _calculate_similarity(text1: str, text2: str) -> float:
        """计算两个文本之间的相似度。

        Args:
            text1: 第一个文本
            text2: 第二个文本

        Returns:
            float: 相似度值，范围 0-1，1 表示完全相同
        """
        return difflib.SequenceMatcher(None, text1, text2).ratio()

    def _should_replace_reasoning(self, current_content: str) -> bool:
        """判断是否需要替换推理内容。

        当当前推理内容与上一次相似度大于90%时，返回True。

        Args:
            current_content: 当前的推理内容

        Returns:
            bool: 是否需要替换
        """
        if not self._last_reasoning_content or not current_content:
            logger.debug(
                f"{self._runtime.log_prefix} 跳过思考相似度判定: "
                f"上一轮为空={not bool(self._last_reasoning_content)} "
                f"当前为空={not bool(current_content)} 相似度=0.00"
            )
            return False

        similarity = self._calculate_similarity(current_content, self._last_reasoning_content)
        logger.debug(f"{self._runtime.log_prefix} 思考内容相似度: {similarity:.2f}")
        return similarity > 0.9

    def _build_tool_invocation(self, tool_call: ToolCall, latest_thought: str) -> ToolInvocation:
        """将模型输出的工具调用转换为统一调用对象。

        Args:
            tool_call: 模型返回的工具调用。
            latest_thought: 当前轮的最新思考文本。

        Returns:
            ToolInvocation: 统一工具调用对象。
        """

        return ToolInvocation(
            tool_name=tool_call.func_name,
            arguments=self._runtime.expand_message_id_aliases(dict(tool_call.args or {})),
            call_id=tool_call.call_id,
            session_id=self._runtime.session_id,
            stream_id=self._runtime.session_id,
            reasoning=latest_thought,
        )

    def _log_tool_call_source(self, tool_call: ToolCall, *, stage: str) -> None:
        """记录工具调用来自正文还是推理内容。"""

        normalized_tool_call = format_tool_call_for_display(tool_call)
        source = str(normalized_tool_call.get("source") or "").strip()
        source_label = str(normalized_tool_call.get("source_label") or "").strip() or "未知来源"
        if source == "reasoning":
            logger.info(
                f"{self._runtime.log_prefix} [推理中工具调用] {stage}: "
                f"工具={tool_call.func_name} 调用ID={tool_call.call_id}"
            )
            return
        if source == "response":
            logger.info(
                f"{self._runtime.log_prefix} [正文工具调用] {stage}: "
                f"工具={tool_call.func_name} 调用ID={tool_call.call_id}"
            )
            return
        logger.info(
            f"{self._runtime.log_prefix} [工具调用来源:{source_label}] {stage}: "
            f"工具={tool_call.func_name} 调用ID={tool_call.call_id}"
        )

    def _build_tool_availability_context(self) -> ToolAvailabilityContext:
        """构造当前聊天的工具暴露上下文。"""

        chat_stream = self._runtime.chat_stream
        return ToolAvailabilityContext(
            session_id=self._runtime.session_id,
            stream_id=self._runtime.session_id,
            is_group_chat=chat_stream.is_group_session,
            group_id=str(getattr(chat_stream, "group_id", "") or "").strip(),
            user_id=str(getattr(chat_stream, "user_id", "") or "").strip(),
            platform=str(getattr(chat_stream, "platform", "") or "").strip(),
        )

    def _build_tool_execution_context(
        self,
        latest_thought: str,
        caller_message: Optional[SessionMessage],
    ) -> ToolExecutionContext:
        """构造统一工具执行上下文。

        Args:
            latest_thought: 当前轮的最新思考文本。
            caller_message: 本轮调用者消息；插件参数组装从它补 user_id（群会话本身没有单一用户）。

        Returns:
            ToolExecutionContext: 统一工具执行上下文。
        """

        chat_stream = self._runtime.chat_stream
        return ToolExecutionContext(
            session_id=self._runtime.session_id,
            stream_id=self._runtime.session_id,
            reasoning=latest_thought,
            is_group_chat=chat_stream.is_group_session,
            group_id=(chat_stream.group_id or "").strip(),
            user_id=(chat_stream.user_id or "").strip(),
            platform=chat_stream.platform.strip(),
            metadata={"anchor_message": caller_message} if caller_message is not None else {},
        )

    def _caller_anchor(self, message: Optional[SessionMessage]) -> Optional[SessionMessage]:
        """判断消息能否作为本轮调用者：同一会话、不是通知、有用户 ID、不是机器人自己。

        Args:
            message: 本轮触发消息。

        Returns:
            Optional[SessionMessage]: 能作为调用者时返回该消息，否则返回 None。
        """

        if message is None or message.session_id != self._runtime.session_id or message.is_notify:
            return None
        user_id = message.message_info.user_info.user_id.strip()
        if not user_id or is_bot_self(message.platform, user_id):
            return None
        return message

    @staticmethod
    def _truncate_tool_record_text(text: str, max_length: int = 180) -> str:
        """截断工具记录中的展示文本。

        Args:
            text: 原始文本。
            max_length: 最长保留字符数。

        Returns:
            str: 截断后的文本。
        """

        normalized_text = text.strip()
        if len(normalized_text) <= max_length:
            return normalized_text
        return f"{normalized_text[: max_length - 1]}…"

    async def _store_tool_execution_record(
        self,
        invocation: ToolInvocation,
        result: ToolExecutionResult,
        tool_spec: Optional[ToolSpec],
    ) -> Optional[dict[str, Any]]:
        """将工具执行结果落库到统一工具记录表。

        Args:
            invocation: 工具调用对象。
            result: 工具执行结果。
            tool_spec: 对应的工具声明。

        Returns:
            数据库保存后的工具记录；保存失败时返回 None。
        """

        if self._runtime.chat_stream is None:
            logger.debug(
                f"{self._runtime.log_prefix} 当前没有 chat_stream，跳过工具记录存储: 工具={invocation.tool_name}"
            )
            return None

        try:
            tool_record_payload = build_tool_record_payload(invocation, result, tool_spec)
            saved_record = await database_api.store_tool_info(
                chat_stream=self._runtime.chat_stream,
                tool_id=invocation.call_id,
                tool_data=tool_record_payload,
                tool_name=invocation.tool_name,
                tool_reasoning=invocation.reasoning,
            )
        except Exception:
            logger.exception(
                f"{self._runtime.log_prefix} 写入工具记录失败: 工具={invocation.tool_name} 调用编号={invocation.call_id}"
            )
            return None

        return saved_record if isinstance(saved_record, dict) else None

    async def _record_tool_execution_effects(
        self,
        invocation: ToolInvocation,
        result: ToolExecutionResult,
        tool_spec: Optional[ToolSpec],
    ) -> None:
        """落库工具记录并执行工具后置副作用。"""

        saved_record = await self._store_tool_execution_record(invocation, result, tool_spec)
        await handle_tool_post_execution_effects(
            invocation=invocation,
            result=result,
            saved_record=saved_record,
            chat_stream=self._runtime.chat_stream,
            log_prefix=self._runtime.log_prefix,
        )

    def _append_tool_execution_result(
        self,
        tool_call: ToolCall,
        result: ToolExecutionResult,
        *,
        append_post_history: bool = True,
        condensed_content: str | None = None,
    ) -> None:
        """将统一工具执行结果写回 Maisaka 历史。

        Args:
            tool_call: 原始工具调用对象。
            result: 统一工具执行结果。
            condensed_content: 子代理整理后的结果文本；提供时代替原始结果文本写入历史。
        """

        if (
            tool_call.func_name in HISTORY_DEFERRED_TOOL_RESULT_NAMES
            and result.success
            and bool(result.metadata.get("pause_execution", False))
        ):
            return

        history_content = self._build_tool_result_history_content(
            tool_call,
            result,
            condensed_content=condensed_content,
        )
        if not history_content:
            history_content = "工具执行成功。" if result.success else f"工具 {tool_call.func_name} 执行失败。"

        normalized_metadata = normalize_tool_record_value(result.metadata)
        if not isinstance(normalized_metadata, dict):
            normalized_metadata = {}

        logical_turn_id = self._active_logical_turn_id
        if logical_turn_id is None:
            raise ValueError(f"工具结果必须具有 logical_turn_id: {tool_call.call_id}")
        self._runtime._chat_history.append(
            ToolResultMessage(
                content=history_content,
                timestamp=datetime.now(),
                tool_call_id=tool_call.call_id,
                logical_turn_id=logical_turn_id,
                tool_name=tool_call.func_name,
                success=result.success,
                metadata=normalized_metadata,
            )
        )
        self._append_tool_result_media_messages(tool_call, result)
        if append_post_history:
            self._append_tool_post_history_messages(result.post_history_messages)

    def _append_tool_post_history_messages(self, messages: list[Any]) -> None:
        """Append tool-provided normal user messages after tool results."""

        seen_message_ids = {
            str(getattr(history_message, "message_id", "") or "").strip()
            for history_message in self._runtime._chat_history
            if str(getattr(history_message, "message_id", "") or "").strip()
        }
        for message in messages:
            if not isinstance(message, LLMContextMessage):
                continue
            message_id = str(getattr(message, "message_id", "") or "").strip()
            if message_id and message_id in seen_message_ids:
                continue
            self._runtime._chat_history.append(message)
            if message_id:
                seen_message_ids.add(message_id)

    @staticmethod
    def _iter_tool_result_media_items(result: ToolExecutionResult) -> list[tuple[int, Any]]:
        """获取需要从 tool result 拆分成普通上下文消息的媒体内容。"""

        media_items: list[tuple[int, Any]] = []
        for index, item in enumerate(result.content_items, start=1):
            content_type = str(getattr(item, "content_type", "") or "").strip()
            if content_type not in TOOL_RESULT_MEDIA_TYPES:
                continue
            if not any(
                str(getattr(item, field_name, "") or "").strip()
                for field_name in ("data", "uri", "name", "description", "mime_type")
            ):
                continue
            media_items.append((index, item))
        return media_items

    @staticmethod
    def _build_tool_result_media_index(tool_call: ToolCall, item_index: int) -> str:
        """构造 tool result 与媒体 user message 对齐的稳定索引。"""

        call_id = str(tool_call.call_id or "").strip() or str(tool_call.func_name or "tool").strip() or "tool"
        return f"tool_result:{call_id}:{item_index}"

    @staticmethod
    def _get_tool_result_media_metadata_value(item: Any, key: str) -> str:
        """读取工具媒体 metadata 中适合展示的简单字符串值。"""

        metadata = getattr(item, "metadata", None)
        if not isinstance(metadata, dict):
            return ""
        value = metadata.get(key)
        if isinstance(value, (dict, list, tuple, set)):
            return ""
        return str(value or "").strip()

    @staticmethod
    def _build_xml_attrs(attrs: list[tuple[str, str]]) -> str:
        """构造 XML 标签属性串。"""

        attr_parts: list[str] = []
        for key, value in attrs:
            normalized_key = str(key or "").strip()
            normalized_value = str(value or "").strip()
            if not normalized_key or not normalized_value:
                continue
            attr_parts.append(f'{normalized_key}="{escape(normalized_value, quote=True)}"')
        return " ".join(attr_parts)

    @classmethod
    def _build_tool_result_media_xml_attrs(
        cls,
        tool_call: ToolCall,
        item_index: int,
        item: Any,
    ) -> str:
        """构造工具返回媒体的精简 XML 属性。"""

        media_index = cls._build_tool_result_media_index(tool_call, item_index)
        content_type = str(getattr(item, "content_type", "") or "unknown").strip() or "unknown"
        mime_type = str(getattr(item, "mime_type", "") or "").strip()
        name = str(getattr(item, "name", "") or "").strip()
        context_key = cls._get_tool_result_media_metadata_value(item, "context_key")
        source_url = cls._get_tool_result_media_metadata_value(item, "source_url")
        return cls._build_xml_attrs(
            [
                ("msg_id", media_index),
                ("type", content_type),
                ("mime", mime_type),
                ("name", name),
                ("context_key", context_key),
                ("source_url", source_url),
            ]
        )

    @classmethod
    def _describe_tool_result_media_item(cls, item: Any) -> str:
        """生成 tool result 中的媒体索引描述。"""

        content_type = str(getattr(item, "content_type", "") or "unknown").strip() or "unknown"
        mime_type = str(getattr(item, "mime_type", "") or "").strip()
        name = str(getattr(item, "name", "") or "").strip()
        context_key = cls._get_tool_result_media_metadata_value(item, "context_key")
        source_url = cls._get_tool_result_media_metadata_value(item, "source_url")
        label_parts = [content_type]
        if mime_type:
            label_parts.append(mime_type)
        if name:
            label_parts.append(name)
        if context_key:
            label_parts.append(f"context_key={context_key}")
        if source_url:
            label_parts.append(f"source_url={source_url}")
        return " / ".join(label_parts)

    def _build_tool_result_history_content(
        self,
        tool_call: ToolCall,
        result: ToolExecutionResult,
        *,
        condensed_content: str | None = None,
    ) -> str:
        """构造纯文本 tool result，并在其中引用拆分出去的媒体索引。"""

        history_content = result.get_history_content() if condensed_content is None else condensed_content
        media_items = self._iter_tool_result_media_items(result)
        if not media_items:
            return history_content

        media_lines = ["<tool_result_media_list>"]
        for item_index, item in media_items:
            attrs = self._build_tool_result_media_xml_attrs(tool_call, item_index, item)
            media_lines.append(f"  <media {attrs} />" if attrs else "  <media />")
        media_lines.append("</tool_result_media_list>")

        if not history_content.strip():
            return "\n".join(media_lines).strip()
        return f"{history_content.strip()}\n\n" + "\n".join(media_lines).strip()

    @staticmethod
    def _decode_tool_result_base64_data(raw_data: str) -> bytes:
        """解析 tool result content_item 中的 base64 或 data URL 数据。"""

        normalized_data = raw_data.strip()
        if not normalized_data:
            return b""
        if normalized_data.startswith("data:") and "," in normalized_data:
            normalized_data = normalized_data.split(",", 1)[1].strip()
        try:
            return b64decode(normalized_data, validate=True)
        except (BinasciiError, ValueError):
            padded_data = normalized_data + "=" * (-len(normalized_data) % 4)
            try:
                return b64decode(padded_data)
            except (BinasciiError, ValueError):
                return b""

    def _build_tool_result_media_message_sequence(
        self,
        tool_call: ToolCall,
        item_index: int,
        item: Any,
    ) -> MessageSequence:
        """将单个 tool result 媒体项转成普通 user message 的组件序列。"""

        content_type = str(getattr(item, "content_type", "") or "unknown").strip() or "unknown"
        mime_type = str(getattr(item, "mime_type", "") or "").strip()
        uri = str(getattr(item, "uri", "") or "").strip()
        raw_data = str(getattr(item, "data", "") or "").strip()
        if not raw_data and uri.startswith("data:"):
            raw_data = uri

        attrs = self._build_tool_result_media_xml_attrs(tool_call, item_index, item)
        header_text = f"<tool_result_media {attrs} />" if attrs else "<tool_result_media />"

        message_sequence = MessageSequence([TextComponent(header_text)])
        if content_type == "image" or (content_type == "binary" and mime_type.startswith("image/")):
            image_binary = self._decode_tool_result_base64_data(raw_data)
            if image_binary:
                message_sequence.image(image_binary, content="")
        return message_sequence

    def _build_tool_result_media_visible_text(
        self,
        tool_call: ToolCall,
        item_index: int,
        item: Any,
        media_sequence: MessageSequence,
    ) -> str:
        """构造媒体 user message 在历史/监控中的可读文本。"""

        media_index = self._build_tool_result_media_index(tool_call, item_index)
        visible_parts = [f'<tool_result_media msg_id="{escape(media_index, quote=True)}" />']
        media_description = self._describe_tool_result_media_item(item)
        if media_description:
            visible_parts.append(media_description)
        if any(isinstance(component, ImageComponent) for component in media_sequence.components):
            visible_parts.append("[图片]")
        return "\n".join(part for part in visible_parts if part).strip()

    def _append_tool_result_media_messages(self, tool_call: ToolCall, result: ToolExecutionResult) -> None:
        """将 tool result 中的媒体项拆分为紧跟其后的 user context message。"""

        for message in self._build_tool_result_media_messages(tool_call, result):
            media_index = message.message_id
            if not media_index:
                raise ValueError("工具媒体缺少消息编号")
            self._schedule_tool_result_media_image_recognition(message.raw_message, media_index)
            self._runtime._chat_history.append(message)

    def _build_tool_result_media_messages(
        self, tool_call: ToolCall, result: ToolExecutionResult,
    ) -> List[ToolResultMediaMessage]:
        """构造关联工具调用的媒体消息，主 Planner 和子 Agent 共用，调用方决定写入哪份历史。"""
        messages: List[ToolResultMediaMessage] = []
        for item_index, item in self._iter_tool_result_media_items(result):
            media_sequence = self._build_tool_result_media_message_sequence(tool_call, item_index, item)
            visible_text = self._build_tool_result_media_visible_text(tool_call, item_index, item, media_sequence)
            media_index = self._build_tool_result_media_index(tool_call, item_index)
            messages.append(
                ToolResultMediaMessage(
                    tool_call_id=tool_call.call_id,
                    session_id=self._runtime.session_id,
                    raw_message=media_sequence,
                    visible_text=visible_text,
                    timestamp=datetime.now(),
                    message_id=media_index,
                )
            )
        return messages

    def _schedule_tool_result_media_image_recognition(self, media_sequence: MessageSequence, media_index: str) -> None:
        """为 tool result 拆出的图片消息调度后台识图。"""

        images = [component for component in media_sequence.components if isinstance(component, ImageComponent)]
        readable_images = [image for image in images if image.binary_data]
        if not readable_images:
            return

        try:
            asyncio.get_running_loop().create_task(
                self._recognize_tool_result_media_images(readable_images, media_index)
            )
        except RuntimeError:
            runtime_log_prefix = self._runtime.log_prefix if hasattr(self._runtime, "log_prefix") else ""
            logger.debug(f"{runtime_log_prefix} 当前无运行中的事件循环，跳过 tool result 图片识别调度")

    async def _recognize_tool_result_media_images(self, images: list[ImageComponent], media_index: str) -> None:
        """后台触发 tool result 图片描述构建，不阻塞工具执行链路。"""

        from src.chat.image_system.image_manager import image_manager

        for image in images:
            try:
                await image_manager.get_image_description(
                    image_hash=image.binary_hash,
                    image_bytes=image.binary_data,
                    wait_for_build=False,
                )
            except Exception as exc:
                logger.debug(
                    f"{self._runtime.log_prefix} 调度 tool result 图片识别失败: "
                    f"media_index={media_index} image_hash={image.binary_hash} error={exc}"
                )

    def _build_tool_result_summary(
        self,
        tool_call: ToolCall,
        result: ToolExecutionResult,
        condensed_content: Optional[str] = None,
    ) -> str:
        """构建终端和监控共用的摘要，优先展示写入 Planner 历史的整理结果。"""

        normalized_tool_call = format_tool_call_for_display(tool_call)
        source_label = str(normalized_tool_call.get("source_label") or "").strip()
        source_text = f" [{source_label}]" if source_label else ""
        history_content = (result.get_history_content() if condensed_content is None else condensed_content).strip()
        if not history_content:
            history_content = result.error_message.strip()
        if not history_content:
            history_content = "执行成功" if result.success else "执行失败"

        summary_prefix = "[成功]" if result.success else "[失败]"
        normalized_content = self._truncate_tool_record_text(history_content, max_length=2000)
        return f"- {tool_call.func_name}{source_text} {summary_prefix}: {normalized_content}"

    @staticmethod
    def _append_deferred_tool_parameter_hint(result: ToolExecutionResult) -> ToolExecutionResult:
        """给未展开工具的失败结果补充参数查看提示。"""

        hint = "请通过 tool_search 查看具体的工具参数后再重试。"
        if result.success:
            return result
        if result.error_message:
            if hint not in result.error_message:
                result.error_message = f"{result.error_message}\n{hint}"
            return result
        if result.content:
            if hint not in result.content:
                result.content = f"{result.content}\n{hint}"
            return result
        result.error_message = hint
        return result

    def _build_tool_monitor_result(
        self,
        tool_call: ToolCall,
        invocation: ToolInvocation,
        result: ToolExecutionResult,
        duration_ms: float,
        tool_spec: Optional[ToolSpec] = None,
        condensed_content: Optional[str] = None,
    ) -> dict[str, Any]:
        """构建 planner.finalized 中单个工具的监控结果。"""

        monitor_detail = result.metadata.get("monitor_detail")
        normalized_detail = None
        if monitor_detail is not None:
            normalized_detail = normalize_tool_record_value(monitor_detail)

        monitor_card = result.metadata.get("monitor_card")
        normalized_card = None
        if monitor_card is not None:
            normalized_card = normalize_tool_record_value(monitor_card)

        monitor_sub_cards = result.metadata.get("monitor_sub_cards")
        normalized_sub_cards = None
        if monitor_sub_cards is not None:
            normalized_sub_cards = normalize_tool_record_value(monitor_sub_cards)

        normalized_tool_call = format_tool_call_for_display(tool_call)
        tool_call_source = str(normalized_tool_call.get("source") or "").strip()
        tool_call_source_label = str(normalized_tool_call.get("source_label") or "").strip()
        tool_monitor_result = {
            "tool_call_id": tool_call.call_id,
            "tool_name": tool_call.func_name,
            "tool_title": tool_spec.title.strip() if tool_spec is not None and tool_spec.title.strip() else "",
            "tool_args": normalize_tool_record_value(
                invocation.arguments if isinstance(invocation.arguments, dict) else {}
            ),
            "tool_call_source": tool_call_source,
            "tool_call_source_label": tool_call_source_label,
            "success": result.success,
            "error_message": result.error_message,
            "stop_after_execution": result.stop_after_execution,
            "duration_ms": round(duration_ms, 2),
            "summary": self._build_tool_result_summary(tool_call, result, condensed_content),
            "detail": normalized_detail,
            "card": normalized_card,
            "sub_cards": normalized_sub_cards,
        }
        if tool_call.func_name == "tool_search" and result.success:
            structured_content = result.structured_content
            assert isinstance(structured_content, dict)
            tool_monitor_result["matched_tool_names"] = structured_content["matched_tool_names"]
            tool_monitor_result["newly_discovered_tool_names"] = structured_content["newly_discovered_tool_names"]
        prompt_html_uri = str(result.metadata.get("prompt_html_uri") or "").strip()
        if not prompt_html_uri and isinstance(normalized_detail, dict):
            prompt_html_uri = str(normalized_detail.get("prompt_html_uri") or "").strip()
        if prompt_html_uri:
            tool_monitor_result["prompt_html_uri"] = prompt_html_uri
        return tool_monitor_result

    @staticmethod
    def _build_tool_monitor_images(result: ToolExecutionResult) -> List[Dict[str, str]]:
        """同时提取统一内容项和工具追加上下文中的图片。"""

        items = list(result.content_items)
        for message in result.post_history_messages:
            if not isinstance(message, LLMContextMessage):
                continue
            context_item = message.to_context_item(enable_visual_message=True)
            if isinstance(context_item, UserMessageItem):
                items.extend(
                    ToolContentItem(content_type="image", data=part.image_base64)
                    for part in context_item.parts
                    if isinstance(part, ContextImagePart)
                )
        return build_tool_result_images(items)

    async def _append_tool_display_results(
        self,
        *,
        tool_result_summaries: list[str],
        tool_monitor_results: list[dict[str, Any]],
        tool_call: ToolCall,
        invocation: ToolInvocation,
        result: ToolExecutionResult,
        duration_ms: float,
        tool_spec: Optional[ToolSpec],
        condensed_content: Optional[str] = None,
    ) -> None:
        """追加终端摘要和监控详情。"""

        tool_result_summaries.append(self._build_tool_result_summary(tool_call, result, condensed_content))
        monitor_result = self._build_tool_monitor_result(
            tool_call,
            invocation,
            result,
            duration_ms,
            tool_spec=tool_spec,
            condensed_content=condensed_content,
        )
        if result.content_items or result.post_history_messages:
            # 图片解码与缩放不能占用 bot 事件循环；每个工具结果只处理一次。
            images = await asyncio.to_thread(self._build_tool_monitor_images, result)
            if images:
                monitor_result["images"] = images
        tool_monitor_results.append(monitor_result)

    def _block_repeated_tool_call(self, invocation: ToolInvocation) -> Optional[ToolExecutionResult]:
        """同一轮次里，相同工具和参数最多真正执行两次。"""

        if not isinstance(invocation, ToolInvocation) or invocation.tool_name in _FORCE_REPLY_TOOL_NAMES:
            return None
        call_key = _canonical_tool_call_key(invocation.tool_name, invocation.arguments)
        count = self._turn_tool_call_counts.get(call_key, 0) + 1
        self._turn_tool_call_counts[call_key] = count
        if count <= MAX_IDENTICAL_TOOL_CALLS_PER_TURN:
            return None
        self._force_reply_without_tools = True
        logger.warning(
            f"{self._runtime.log_prefix} 相同参数重复调用已熔断: "
            f"工具={invocation.tool_name} 次数={count} 上限={MAX_IDENTICAL_TOOL_CALLS_PER_TURN}"
        )
        return ToolExecutionResult(
            tool_name=invocation.tool_name,
            success=False,
            content=(
                f"本轮已连续使用相同参数调用 {invocation.tool_name} 超过上限，"
                "请勿重复查询；请立即根据现有信息回复用户，或调用 wait 结束本轮。"
            ),
        )

    async def _handle_tool_calls(
        self,
        tool_calls: list[ToolCall],
        latest_thought: str,
        cycle_detail: CycleDetail,
        state: CycleRuntimeState,
    ) -> tuple[bool, str, list[str], list[dict[str, Any]]]:
        """执行一批统一工具调用。

        Args:
            tool_calls: 模型返回的工具调用列表。
            latest_thought: 当前轮的最新思考文本。

        Returns:
            tuple[bool, str, list[str], list[dict[str, Any]]]: 是否需要暂停当前思考循环、
            触发暂停的工具名、工具结果摘要列表，以及最终监控事件使用的工具详情列表。
        """

        tool_result_summaries: list[str] = []
        tool_monitor_results: list[dict[str, Any]] = []
        private = state.response is not None and state.response.private_screen
        deferred_post_history_messages: list[LLMContextMessage] = []
        should_stop_after_execution = False
        reply_pause = ""
        reply_wait_seconds: Optional[int] = None
        reply_pause_call_id = ""

        if self._runtime._tool_registry is None:
            total_tool_count = len(tool_calls)
            for tool_index, tool_call in enumerate(tool_calls, start=1):
                tool_started_at = time.time()
                self._log_tool_call_source(tool_call, stage=f"Planner {tool_index}/{total_tool_count}")
                invocation = self._build_tool_invocation(tool_call, latest_thought)
                result = ToolExecutionResult(
                    tool_name=tool_call.func_name,
                    success=False,
                    error_message="统一工具注册表尚未初始化。",
                )
                tool_ended_at = time.time()
                if not private:
                    await self._record_tool_execution_effects(invocation, result, None)
                self._append_tool_execution_result(tool_call, result)
                await self._append_tool_display_results(
                    tool_result_summaries=tool_result_summaries,
                    tool_monitor_results=tool_monitor_results,
                    tool_call=tool_call,
                    invocation=invocation,
                    result=result,
                    duration_ms=0.0,
                    tool_spec=None,
                )
                tool_monitor_results[-1].update(started_at=tool_started_at, ended_at=tool_ended_at)
                next_call_id = tool_calls[tool_index].call_id if tool_index < total_tool_count else ""
                await self._emit_planner_progress(cycle_detail, state, tool_monitor_results, next_call_id)
            return False, "", tool_result_summaries, tool_monitor_results

        execution_context = self._build_tool_execution_context(latest_thought, state.caller_message)
        availability_context = self._build_tool_availability_context()
        tool_spec_map = {
            tool_spec.name: tool_spec
            for tool_spec in await self._runtime._tool_registry.list_tools(availability_context)
        }
        total_tool_count = len(tool_calls)
        for tool_index, tool_call in enumerate(tool_calls, start=1):
            self._log_tool_call_source(tool_call, stage=f"Planner {tool_index}/{total_tool_count}")
            invocation = self._build_tool_invocation(tool_call, latest_thought)
            self._runtime._update_stage_status(
                f"工具执行 · {invocation.tool_name}",
                f"第 {tool_index}/{total_tool_count} 个工具",
            )
            tool_started_at = time.time()
            is_unexpanded_tool = not self._runtime.is_action_tool_currently_available(invocation.tool_name)
            repeat_block = self._block_repeated_tool_call(invocation) if not reply_pause else None
            if reply_pause:
                # 同批调用都必须有回执，但回复要求结束后不能再执行其余工具。
                result = ToolExecutionResult(
                    tool_name=invocation.tool_name, success=False,
                    error_message=f"未执行：前面的 reply 已选择 after_reply={reply_pause}。",
                )
            elif self.passive_replyer_enabled and invocation.tool_name == "reply":
                result = ToolExecutionResult(
                    tool_name="reply", success=False,
                    error_message="被动式 replyer 不调用 reply；决定发言时请直接输出回复指导，不要调用工具。",
                )
            elif repeat_block is not None:
                result = repeat_block
            else:
                if private:
                    if invocation.tool_name in tool_spec_map:
                        state.private_screen_tool_names.append(invocation.tool_name)
                        await self._emit_planner_progress(cycle_detail, state, [])
                    with suppress_request_snapshots():
                        result = await self._runtime._tool_registry.invoke(invocation, execution_context)
                else:
                    result = await self._runtime._tool_registry.invoke(invocation, execution_context)
            tool_ended_at = time.time()
            is_timed_reply_wait = (
                result.success
                and invocation.tool_name == "reply"
                and not self.passive_replyer_enabled
                and result.metadata.get("after_reply", "continue") == "wait"
                and result.metadata.get("wait_seconds") is not None
            )
            if not reply_pause and invocation.tool_name != "wait" and not is_timed_reply_wait:
                self._runtime._reset_consecutive_wait_count(f"tool:{invocation.tool_name}")
            if result.success and invocation.tool_name == "reply" and not self.passive_replyer_enabled:
                self._turn_has_visible_reply = True
                after_reply = result.metadata.get("after_reply", "continue")
                if after_reply == "wait":
                    reply_pause = after_reply
                    reply_pause_call_id = tool_call.call_id
                    reply_wait_seconds = result.metadata["wait_seconds"]
            if is_unexpanded_tool and not result.success:
                result = self._append_deferred_tool_parameter_hint(result)
            tool_duration_ms = (tool_ended_at - tool_started_at) * 1000
            if not private:
                await self._record_tool_execution_effects(
                    invocation,
                    result,
                    tool_spec_map.get(invocation.tool_name),
                )
            # 超长结果先交给子代理按当前意图整理，Planner 历史里只留整理后的结论
            condensed_content: str | None = None
            raw_history_content = result.get_history_content()
            if global_config.capabilities.tool_result_condense and should_condense_tool_result(
                invocation.tool_name,
                raw_history_content,
                success=result.success,
                # 统一联网工具已保存原文并生成预览；原始 MCP 工具仍沿用原来的整理逻辑。
                already_previewed=result.metadata.get("web_result_preview") is True,
            ):
                self._runtime._update_stage_status(
                    f"工具结果整理 · {invocation.tool_name}",
                    f"原始结果 {len(raw_history_content)} 字",
                )
                condensed_content = await condense_tool_result(
                    self._runtime,
                    tool_call,
                    raw_history_content,
                    latest_thought,
                )
            self._append_tool_execution_result(
                tool_call,
                result,
                append_post_history=False,
                condensed_content=condensed_content,
            )
            deferred_post_history_messages.extend(
                message for message in result.post_history_messages if isinstance(message, LLMContextMessage)
            )
            await self._append_tool_display_results(
                tool_result_summaries=tool_result_summaries,
                tool_monitor_results=tool_monitor_results,
                tool_call=tool_call,
                invocation=invocation,
                result=result,
                duration_ms=tool_duration_ms,
                tool_spec=tool_spec_map.get(invocation.tool_name),
                condensed_content=condensed_content,
            )
            tool_monitor_results[-1].update(started_at=tool_started_at, ended_at=tool_ended_at)
            next_call_id = tool_calls[tool_index].call_id if tool_index < total_tool_count and not reply_pause else ""
            await self._emit_planner_progress(cycle_detail, state, tool_monitor_results, next_call_id)

            if not result.success and tool_call.func_name == "reply":
                logger.warning(f"{self._runtime.log_prefix} 回复工具未生成可见消息，将继续下一轮循环")

            if result.success and result.stop_after_execution:
                should_stop_after_execution = True

            if bool(result.metadata.get("pause_execution", False)):
                self._append_tool_post_history_messages(deferred_post_history_messages)
                return True, invocation.tool_name, tool_result_summaries, tool_monitor_results

        self._append_tool_post_history_messages(deferred_post_history_messages)
        if reply_pause:
            if reply_wait_seconds is None:
                self._runtime._end_planner_continuation()
                self._runtime._enter_stop_state()
            else:
                # reply 的成功回执已即时闭合；等待到期只追加提醒，不重复生成工具结果。
                self._runtime._enter_counted_wait_state(
                    seconds=reply_wait_seconds,
                    tool_call_id=reply_pause_call_id,
                    logical_turn_id=self._active_logical_turn_id,
                    after_reply=True,
                )
            pause_reason = "reply:wait:end" if reply_wait_seconds is None else "reply:wait"
            return True, pause_reason, tool_result_summaries, tool_monitor_results
        if should_stop_after_execution:
            self._runtime._end_planner_continuation()
            self._runtime._reset_consecutive_wait_count("tool_stop_after_execution")
            self._runtime._enter_stop_state()
            return (
                True,
                STOP_AFTER_EXECUTION_PAUSE_REASON,
                tool_result_summaries,
                tool_monitor_results,
            )
        return False, "", tool_result_summaries, tool_monitor_results
