from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple, cast

import asyncio
import random
import time

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.llm_service_data_models import LLMGenerationOptions, LLMResponseResult
from src.common.data_models.reply_generation_data_models import (
    GenerationMetrics,
    LLMCompletionResult,
    ReplyGenerationResult,
    build_reply_monitor_detail,
)
from src.common.i18n import use_locale
from src.common.logger import get_logger
from src.common.prompt_i18n import load_prompt
from src.common.utils.utils_config import ChatConfigUtils
from src.config.config import global_config
from src.config.model_configs import ModelInfo
from src.llm_models.exceptions import LLMRequestError
from src.llm_models.model_client.base_client import BaseClient, GenerationAttempt
from src.llm_models.payload_content.context_item import (
    CONTEXT_ITEM_SCHEMA_VERSION,
    AssistantMessageItem,
    ContextImagePart,
    ContextItem,
    ContextItemBuilder,
    ContextTextPart,
    ModelOutputItem,
    ReasoningItem,
    RoleType,
    SystemMessageItem,
    get_response_text,
    replace_output_projection,
)
from src.llm_models.payload_content.context_protocol import ContextProtocolMode
from src.llm_models.payload_content.context_snapshot import serialize_context_items_snapshot
from src.llm_models.request_privacy import request_snapshots_suppressed
from src.maisaka.context.history import build_session_message_visible_text
from src.maisaka.context.message_adapter import parse_speaker_content
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import ContentContextMessage, LLMContextMessage, SessionBackedMessage
from src.maisaka.display.prompt_cli_renderer import PromptCLIVisualizer
from src.maisaka.scenes.base import ChatScene
from src.maisaka.scenes.factory import get_scene, get_session_scene
from src.maisaka.visual.deferred_images import defer_context_image_encoding
from src.maisaka.visual.mode_utils import resolve_enable_visual_planner
from src.plugin_runtime.hook_payloads import deserialize_prompt_items, serialize_prompt_items
from src.plugin_runtime.host.hook_dispatcher import HookAbortedError
from src.services.llm_service import LLMServiceClient

from .creative_language import (
    CLASSICAL_TRANSLATION_INSTRUCTION,
    OUTPUT_LANGUAGE,
    TRANSLATION_INSTRUCTION,
    load_reply_prompt,
)
from .gemini_output import GeminiReplyFormatError, normalize_gemini_reply
from .maisaka_expression_selector import maisaka_expression_selector
from .prompt_profiles import get_reply_prompt_profile, resolve_reply_prompt_profile
from .reply_prompt import (
    build_expression_intent_guidance,
    build_reply_request_messages,
    build_reply_template_context,
    prepare_reply_visual_history,
    render_reply_history_line,
    select_reply_prompt_name,
)

if TYPE_CHECKING:
    from src.plugin_runtime.integration import PluginRuntimeManager

logger = get_logger("replyer")

REPLYER_MAX_HOOK_RETRIES = 3


def _select_context_items(items: List[ContextItem]) -> List[ContextItem]:
    return items


@dataclass
class MaisakaReplyContext:
    """Maisaka replyer 使用的回复上下文。"""

    expression_habits: str = ""
    selected_expression_ids: List[int] = field(default_factory=list)
    selected_expressions: List[Dict[str, Any]] = field(default_factory=list)
    hook_abort: Optional[Dict[str, Any]] = None


class MaisakaReplyGenerator:
    """Maisaka replyer。"""

    def __init__(
        self,
        chat_stream: Optional[BotChatSession] = None,
        request_type: str = "maisaka.replyer",
        llm_client_cls: Optional[Any] = None,
        load_prompt_func: Optional[Callable[..., str]] = None,
    ) -> None:
        self.chat_stream = chat_stream
        self.request_type = request_type
        self._llm_client_cls = llm_client_cls or LLMServiceClient
        self._load_prompt_func = load_prompt_func or load_prompt
        self.express_model = self._llm_client_cls(
            task_name="replyer",
            request_type=request_type,
            session_id=chat_stream.session_id if chat_stream is not None else "",
        )

    def _load_prompt(self, name: str, **kwargs: Any) -> str:
        return load_reply_prompt(self._load_prompt_func, name, **kwargs)

    def _build_personality_prompt(self) -> str:
        """构建 replyer 使用的人设提示。"""
        bot_name = global_config.bot.nickname
        alias_names = global_config.bot.alias_names
        bot_aliases = f"，也有人叫你{','.join(alias_names)}" if alias_names else ""

        prompt_personality = global_config.personality.personality.strip()
        if not prompt_personality:
            prompt_personality = "是人类。"

        return f"你的名字是{bot_name}{bot_aliases}。\n{prompt_personality}"

    @staticmethod
    def _select_reply_style() -> str:
        """返回 replyer 使用的基础表达风格。"""
        return global_config.personality.reply_style

    @staticmethod
    def _select_temporary_reply_style() -> str:
        """按配置概率选择本次回复的一次性备用表达风格。"""
        personality_config = global_config.personality
        candidate_styles = [style.strip() for style in personality_config.multiple_reply_style if style.strip()]

        if not candidate_styles:
            return ""

        probability = personality_config.multiple_probability
        if probability <= 0:
            return ""
        if random.random() > probability:
            return ""

        return random.choice(candidate_styles)

    @staticmethod
    def _normalize_content(content: str, limit: int = 500) -> str:
        normalized = " ".join((content or "").split())
        if len(normalized) > limit:
            return normalized[:limit] + "..."
        return normalized

    @staticmethod
    def _normalize_attachment_items(raw_value: Any) -> List[Any]:
        """将 reply 附件参数统一为列表，供 prompt 提示渲染使用。"""

        if raw_value is None or raw_value == "":
            return []
        if isinstance(raw_value, list):
            return raw_value
        if isinstance(raw_value, (str, dict)):
            return [raw_value]
        return []

    @staticmethod
    def _join_chinese_items(items: List[str]) -> str:
        normalized_items = [item.strip() for item in items if item.strip()]
        if not normalized_items:
            return ""
        if len(normalized_items) == 1:
            return normalized_items[0]
        if len(normalized_items) == 2:
            return " 和 ".join(normalized_items)
        return "、".join(normalized_items[:-1]) + " 和 " + normalized_items[-1]

    @staticmethod
    def _find_message_by_id(
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
        message_id: str,
    ) -> Optional[SessionMessage]:
        normalized_message_id = str(message_id or "").strip()
        if not normalized_message_id:
            return None
        if reply_message is not None and str(reply_message.message_id or "").strip() == normalized_message_id:
            return reply_message

        for history_message in reversed(chat_history):
            if not isinstance(history_message, SessionBackedMessage):
                continue
            if str(history_message.message_id or "").strip() != normalized_message_id:
                continue
            return history_message.original_message
        return None

    def _format_attachment_image_target(
        self,
        raw_attachment: Any,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
    ) -> str:
        if isinstance(raw_attachment, dict):
            media_index = str(raw_attachment.get("media_index") or "").strip()
            message_id = str(
                raw_attachment.get("msg_id") or raw_attachment.get("message_id") or raw_attachment.get("source") or ""
            ).strip()
            raw_index = raw_attachment.get("index", raw_attachment.get("image_index", 0))
        else:
            media_index = ""
            message_id = str(raw_attachment or "").strip()
            raw_index = 0

        try:
            image_index = int(raw_index or 0)
        except (TypeError, ValueError):
            image_index = 0

        if media_index:
            return f"工具返回媒体 {media_index} 中的第 {image_index + 1} 张图片"

        target_message = self._find_message_by_id(chat_history, reply_message, message_id)
        if target_message is None:
            return f"msg_id={to_display_message_id(message_id)} 的第 {image_index + 1} 张图片"

        user_info = target_message.message_info.user_info
        sender_name = user_info.user_cardname or user_info.user_nickname or user_info.user_id
        return f"{sender_name} 的消息 msg_id={to_display_message_id(message_id)} 中的第 {image_index + 1} 张图片"

    def _build_reply_attachment_prompt(
        self,
        *,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
        reply_tool_args: Optional[Dict[str, Any]],
    ) -> str:
        """构建 replyer 正文之外的附件发送提示。"""

        if not isinstance(reply_tool_args, dict):
            return ""

        lines: List[str] = []
        image_targets = [
            self._format_attachment_image_target(raw_attachment, chat_history, reply_message)
            for raw_attachment in self._normalize_attachment_items(reply_tool_args.get("attach_pic"))
        ]
        if image_targets:
            lines.append(
                f"当前文字回复后还会另外发送图片{self._join_chinese_items(image_targets)}。"
            )

        if reply_tool_args.get("attach_emoji"):
            lines.append("当前文字回复后还会单独发送一张配套表情包，无需在正文中描写表情包或输出编号。")

        if not lines:
            return ""
        return self._load_prompt("reply_attachments", attachments="\n".join(lines))

    @staticmethod
    def _get_chat_prompt_for_chat(chat_id: str, is_group_chat: Optional[bool]) -> str:
        """根据聊天流 ID 获取匹配的额外 prompt。"""
        return ChatConfigUtils.get_chat_prompt_for_chat(chat_id, is_group_chat)

    def _get_reply_scene(self, session_id: str) -> ChatScene:
        if self.chat_stream is not None:
            return get_scene(self.chat_stream.is_group_session)
        return get_session_scene(session_id)

    def _build_chat_attention_block(self, session_id: str) -> str:
        """构建当前聊天场景下的额外注意事项块。"""
        if not session_id:
            return ""
        scene = self._get_reply_scene(session_id)
        return scene.prompts.replyer_attention_block(self._get_chat_prompt_for_chat(session_id, scene.is_group))

    @staticmethod
    def _extract_visible_message_content(message: SessionMessage) -> str:
        _, visible_content = parse_speaker_content(
            build_session_message_visible_text(message, include_reply_components=False)
        )
        return visible_content.strip() or (message.processed_plain_text or "").strip()

    def _extract_keyword_reaction_match_text(
        self,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
    ) -> str:
        if reply_message is not None:
            return self._extract_visible_message_content(reply_message)

        for message in reversed(chat_history):
            if not isinstance(message, SessionBackedMessage):
                continue
            if message.source_kind != "user":
                continue
            match_text = self._extract_visible_message_content(message.original_message)
            if not match_text:
                match_text = (message.processed_plain_text or "").strip()
            if match_text:
                return match_text
        return ""

    def _build_chat_anlyze_message(self, reply_reason: str, chat_anlyze: str) -> str:
        """优先使用对话分析，否则使用 Planner 正文，作为对话局面与关键事实注入。"""

        thought = chat_anlyze.strip() or reply_reason.strip()
        if not thought:
            return ""
        return self._load_prompt("reply_conversation_analysis", chat_anlyze=thought).strip()

    def _build_reply_intent_message(self, reply_intent: str) -> str:
        """把本轮回复意图格式化为独立参考段。"""

        intent = reply_intent.strip()
        if not intent:
            return ""
        return self._load_prompt("reply_intent_guidance", reply_intent=intent).strip()

    @staticmethod
    def _prepare_reply_visual_history(
        chat_history: List[LLMContextMessage],
    ) -> Tuple[List[LLMContextMessage], Dict[int, List[ContextImagePart]]]:
        return prepare_reply_visual_history(chat_history)

    @staticmethod
    def _build_expression_intent_guidance(expression_intent: Any) -> str:
        return build_expression_intent_guidance(expression_intent)

    @staticmethod
    def _render_reply_history_line(
        message: LLMContextMessage,
        history_by_id: Optional[Dict[str, ContentContextMessage]] = None,
    ) -> str:
        return render_reply_history_line(message, history_by_id)

    def _select_reply_prompt_name(
        self,
        *,
        reply_message: Optional[SessionMessage],
        stream_id: Optional[str],
        mai_replier: bool = False,
    ) -> str:
        scene = self._get_reply_scene(self._resolve_session_id(stream_id))
        return select_reply_prompt_name(
            scene=scene,
            reply_message=reply_message,
            mai_replier=mai_replier,
        )

    def _build_reply_template_context(
        self,
        *,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
        reply_reason: str,
        reply_tool_args: Dict[str, Any],
        expression_habits: str,
        reply_requirements: str,
        mai_replier: bool = False,
    ) -> Dict[str, str]:
        return build_reply_template_context(
            chat_history=chat_history,
            reply_message=reply_message,
            reply_reason=reply_reason,
            reply_tool_args=reply_tool_args,
            expression_habits=expression_habits,
            reply_requirements=reply_requirements,
            build_chat_anlyze_message=self._build_chat_anlyze_message,
            build_reply_intent_message=self._build_reply_intent_message,
            normalize_attachment_items=self._normalize_attachment_items,
            select_reply_style=self._select_reply_style,
            select_temporary_reply_style=self._select_temporary_reply_style,
            normalize_content=self._normalize_content,
            render_history_line=self._render_reply_history_line,
            mai_replier=mai_replier,
        )

    def _build_reply_request_messages(
        self,
        *,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
        reply_reason: str,
        expression_habits: str = "",
        reply_requirements: str = "",
        stream_id: Optional[str] = None,
        think_level: int = 1,
        reply_tool_args: Optional[Dict[str, Any]] = None,
        enable_visual_message: bool = False,
        mai_replier: bool = False,
    ) -> List[ContextItem]:
        return build_reply_request_messages(
            chat_history=chat_history,
            reply_message=reply_message,
            reply_reason=reply_reason,
            expression_habits=expression_habits,
            reply_requirements=reply_requirements,
            stream_id=stream_id,
            think_level=think_level,
            reply_tool_args=reply_tool_args,
            enable_visual_message=enable_visual_message,
            mai_replier=mai_replier,
            is_filtered_history_message=self._is_replyer_filtered_history_message,
            resolve_session_id=self._resolve_session_id,
            get_reply_scene=self._get_reply_scene,
            load_prompt=self._load_prompt,
            build_personality_prompt=self._build_personality_prompt,
            build_chat_attention_block=self._build_chat_attention_block,
            build_reply_attachment_prompt=self._build_reply_attachment_prompt,
            select_prompt_name=self._select_reply_prompt_name,
            build_template_context=self._build_reply_template_context,
            prepare_visual_history=self._prepare_reply_visual_history,
            render_history_line=self._render_reply_history_line,
        )

    def _resolve_prompt_profile(self, model_info: Optional[ModelInfo] = None) -> str:
        """按本次实际模型选适配；不修改会话实例状态，避免并发请求互相污染。"""
        return resolve_reply_prompt_profile(model_info).name

    @defer_context_image_encoding(_select_context_items)
    def _build_request_messages(
        self,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
        reply_reason: str,
        expression_habits: str = "",
        reply_requirements: str = "",
        stream_id: Optional[str] = None,
        enable_visual_message: bool = False,
        reply_tool_args: Optional[Dict[str, Any]] = None,
        think_level: int = 1,
        prompt_profile: Optional[str] = None,
    ) -> List[ContextItem]:
        profile_spec = get_reply_prompt_profile(prompt_profile or self._resolve_prompt_profile())
        return self._build_reply_request_messages(
            mai_replier=profile_spec.uses_mai_replier_templates,
            chat_history=chat_history,
            reply_message=reply_message,
            reply_reason=reply_reason,
            expression_habits=expression_habits,
            reply_requirements=reply_requirements,
            stream_id=stream_id,
            enable_visual_message=enable_visual_message,
            reply_tool_args=reply_tool_args,
            think_level=think_level,
        )

    async def _invoke_before_model_request_hook(
        self,
        *,
        request_messages: List[ContextItem],
        session_id: str,
        active_task_name: str,
        active_model_name: Optional[str],
        model_info: Optional[ModelInfo],
        attempt: int,
        retry_count: int,
        reply_message: Optional[SessionMessage],
        reply_reason: str,
        selected_expression_ids: List[int],
        reply_tool_args: Dict[str, Any],
        prompt_profile: Optional[str] = None,
    ) -> List[ContextItem]:
        """触发 replyer 模型请求前 Hook，允许插件按 Item 改写请求。"""

        runtime_manager = self._get_runtime_manager()
        if not runtime_manager.has_hook_handlers("maisaka.replyer.before_model_request"):
            return request_messages

        serialized_items = serialize_prompt_items(request_messages)
        hook_result = await runtime_manager.invoke_hook(
            "maisaka.replyer.before_model_request",
            items=serialized_items,
            item_schema_version=CONTEXT_ITEM_SCHEMA_VERSION,
            session_id=session_id,
            request_type=self.request_type,
            task_name=active_task_name,
            requested_model_name=active_model_name or "",
            selected_model_name=model_info.name if model_info is not None else "",
            selected_model_visual=model_info.visual if model_info is not None else False,
            attempt=attempt,
            retry_count=retry_count,
            max_retries=REPLYER_MAX_HOOK_RETRIES,
            reply_message_id=str(reply_message.message_id if reply_message is not None else ""),
            reply_reason=reply_reason or "",
            selected_expression_ids=list(selected_expression_ids),
            reply_tool_args={
                **reply_tool_args,
                "_replyer_prompt_profile": prompt_profile or self._resolve_prompt_profile(model_info),
            },
        )
        hook_result.raise_if_aborted()
        raw_items = hook_result.kwargs.get("items", serialized_items)
        if not hook_result.modified or raw_items == serialized_items:
            return request_messages
        return deserialize_prompt_items(
            raw_items,
            item_schema_version=hook_result.kwargs.get("item_schema_version"),
            mode=ContextProtocolMode.REQUEST_CONTEXT,
            original_items=request_messages,
        )

    def _resolve_enable_visual_message(self, model_info: Optional[ModelInfo] = None) -> bool:
        """根据本次实际选中的回复模型，自动决定是否发送图片。"""
        return bool(model_info.visual) if model_info is not None else False

    def _resolve_session_id(self, stream_id: Optional[str]) -> str:
        if stream_id:
            return stream_id
        if self.chat_stream is not None:
            return self.chat_stream.session_id
        return ""

    @staticmethod
    def _coerce_hook_bool(value: Any, default: bool = False) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        normalized_value = str(value).strip().lower()
        if normalized_value in {"1", "true", "yes", "on", "retry"}:
            return True
        if normalized_value in {"0", "false", "no", "off", "continue"}:
            return False
        return default

    @staticmethod
    def _normalize_reply_tool_args(raw_value: Any) -> Dict[str, Any]:
        """规范化 reply 工具透传给 replyer 的额外参数。"""

        return dict(raw_value) if isinstance(raw_value, dict) else {}

    @staticmethod
    def _build_reply_requirements(extra_prompt: str, retry_constraints: List[str]) -> str:
        """构建 replyer 本轮额外回复要求。"""

        blocks: List[str] = []
        normalized_extra_prompt = extra_prompt.strip()
        if normalized_extra_prompt:
            blocks.append(f"【额外回复要求】\n{normalized_extra_prompt}")
        if retry_constraints:
            retry_lines = ["【重生成约束】"]
            retry_lines.extend(retry_constraints[-REPLYER_MAX_HOOK_RETRIES:])
            blocks.append("\n".join(retry_lines))
        return "\n\n".join(blocks)

    @staticmethod
    def _build_retry_constraint_sentence(retry_reason: str, rejected_response: str) -> str:
        normalized_reason = " ".join((retry_reason or "").split()).rstrip("。！？!?；;，,")
        if not normalized_reason:
            return ""

        normalized_response = " ".join((rejected_response or "").split()).replace('"', '\\"')
        return f'由于{normalized_reason}，之前生成的回复"{normalized_response}"不符合要求，你需要重新生成回复。'

    @staticmethod
    def _is_reasoning_only_response(generation_result: LLMResponseResult) -> bool:
        """判断模型是否仅返回了可续接的推理内容。"""

        has_reasoning = any(isinstance(item, ReasoningItem) for item in generation_result.output_items)
        has_visible_message = any(
            isinstance(item, AssistantMessageItem) and get_response_text((item,)).strip()
            for item in generation_result.output_items
        )
        response_completed = (
            generation_result.generation_trace is not None
            and generation_result.generation_trace.status == "completed"
        )
        return has_reasoning and not has_visible_message and response_completed

    @staticmethod
    def _build_response_continuation_items(generation_result: LLMResponseResult) -> List[ContextItem]:
        """提取第一次 Responses 响应的全部输出 Items，保持原始顺序和 replay。"""

        if not any(isinstance(item, ReasoningItem) for item in generation_result.output_items):
            raise ValueError("无法构造 Replyer 推理续写上下文")
        return list(generation_result.output_items)

    @staticmethod
    def _build_attempt_trace_snapshot(generation_result: LLMResponseResult) -> Optional[Dict[str, Any]]:
        """把单次响应的 GenerationTrace 转换为可嵌入 attempt 的诊断字典。"""

        trace = generation_result.generation_trace
        if trace is None:
            return None

        from src.llm_models.request_snapshot import sanitize_diagnostic_url

        return {
            "provider": trace.provider,
            "endpoint": sanitize_diagnostic_url(trace.endpoint),
            "model": trace.model,
            "response_id": trace.response_id,
            "status": trace.status,
            "prompt_tokens": trace.prompt_tokens,
            "completion_tokens": trace.completion_tokens,
            "total_tokens": trace.total_tokens,
            "prompt_cache_hit_tokens": trace.prompt_cache_hit_tokens,
            "prompt_cache_miss_tokens": trace.prompt_cache_miss_tokens,
            "output_item_ids": list(trace.output_item_ids),
        }

    @classmethod
    def _record_attempt_snapshots(
        cls,
        attempt_snapshots: Dict[str, Dict[str, Any]],
        attempts: Sequence[GenerationAttempt],
        *,
        request_messages: Sequence[ContextItem],
        generation_result: LLMResponseResult,
    ) -> None:
        """按 attempt_id 保存本轮调用的请求、原始输出和 trace 快照。"""

        if not attempts:
            return

        snapshot: Dict[str, Any] = {
            "request_items": tuple(request_messages),
            "output_items": tuple(generation_result.output_items),
        }
        trace_snapshot = cls._build_attempt_trace_snapshot(generation_result)
        if trace_snapshot is not None:
            snapshot["trace"] = trace_snapshot

        for attempt in attempts:
            attempt_snapshots[attempt.attempt_id] = dict(snapshot)

    @staticmethod
    def _serialize_generation_attempts(
        generation_result: LLMResponseResult,
        attempt_snapshots: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """将完整 Provider 调用链转换为可进入监控详情的普通字典。"""

        from src.llm_models.request_snapshot import serialize_generation_attempt

        attempts = generation_result.generation_attempts
        # 仅在多轮/多 attempt 调用时内联单次快照，单轮调用复用顶层 request_items/output_items 避免重复膨胀。
        include_per_attempt_snapshots = bool(attempt_snapshots) and len(attempts) > 1
        serialized: List[Dict[str, Any]] = []
        serialized_request_cache: Dict[int, List[Dict[str, Any]]] = {}
        serialized_output_cache: Dict[int, List[Dict[str, Any]]] = {}

        for attempt in attempts:
            payload = serialize_generation_attempt(attempt)
            if include_per_attempt_snapshots and attempt_snapshots is not None:
                snapshot = attempt_snapshots.get(attempt.attempt_id)
                if snapshot is not None:
                    req_items = snapshot["request_items"]
                    req_cache_key = id(req_items)
                    if req_cache_key not in serialized_request_cache:
                        serialized_request_cache[req_cache_key] = serialize_context_items_snapshot(req_items)
                    payload["request_items"] = serialized_request_cache[req_cache_key]

                    out_items = snapshot["output_items"]
                    out_cache_key = id(out_items)
                    if out_cache_key not in serialized_output_cache:
                        serialized_output_cache[out_cache_key] = serialize_context_items_snapshot(out_items)
                    payload["output_items"] = serialized_output_cache[out_cache_key]

                    if "trace" in snapshot:
                        payload["trace"] = dict(snapshot["trace"])
            serialized.append(payload)

        return serialized

    async def _continue_reasoning_only_response(
        self,
        *,
        active_model: Any,
        request_messages: List[ContextItem],
        generation_result: LLMResponseResult,
        generation_options: LLMGenerationOptions,
    ) -> Tuple[LLMResponseResult, List[ContextItem]]:
        """将 reasoning-only 响应接回当前上下文，并使用同一模型续写一次。"""

        continuation_items = [
            *request_messages,
            *self._build_response_continuation_items(generation_result),
        ]

        async def continuation_context_factory(
            _client: object,
            _model_info: Optional[ModelInfo] = None,
        ) -> List[ContextItem]:
            return continuation_items

        continued_result = await active_model.generate_response_with_context(
            context_factory=continuation_context_factory,
            options=generation_options,
        )
        continued_result.generation_attempts = (
            *(
                replace(attempt, workflow_purpose="replyer.reasoning_initial")
                for attempt in generation_result.generation_attempts
            ),
            *(
                replace(attempt, workflow_purpose="replyer.reasoning_continuation")
                for attempt in continued_result.generation_attempts
            ),
        )
        return continued_result, continuation_items

    @staticmethod
    def _get_runtime_manager() -> "PluginRuntimeManager":
        from src.plugin_runtime.integration import get_plugin_runtime_manager

        return get_plugin_runtime_manager()

    async def _build_reply_context(
        self,
        chat_history: List[LLMContextMessage],
        reply_message: Optional[SessionMessage],
        reply_reason: str,
        stream_id: Optional[str],
        sub_agent_runner: Optional[Callable[[str], Awaitable[str]]],
        reply_tool_args: Optional[Dict[str, Any]] = None,
    ) -> MaisakaReplyContext:
        session_id = self._resolve_session_id(stream_id)
        if not session_id:
            logger.warning("构建 Maisaka 回复上下文失败：缺少会话标识")
            return MaisakaReplyContext()

        selection_result = await maisaka_expression_selector.select_for_reply(
            session_id=session_id,
            chat_history=chat_history,
            reply_message=reply_message,
            reply_reason=reply_reason,
            reply_tool_args=reply_tool_args or {},
            sub_agent_runner=sub_agent_runner,
        )
        return MaisakaReplyContext(
            expression_habits=selection_result.expression_habits,
            selected_expression_ids=selection_result.selected_expression_ids,
            selected_expressions=selection_result.selected_expressions,
            hook_abort=selection_result.hook_abort,
        )

    @staticmethod
    def _is_replyer_filtered_history_message(message: LLMContextMessage) -> bool:
        """判断 replyer 侧需要过滤掉的非真实聊天上下文。"""

        # user 角色不代表真实聊天：子代理结论、插件主动任务和焦点通知也使用该角色。
        # 只接收真实收发的 IM 消息（含复杂消息子类），避免新增内部消息类型时再次漏入。
        # 平台通知同样带有原始 IM 消息，必须根据原消息的通知标记统一排除。
        return not isinstance(message, SessionBackedMessage) or message.original_message.is_notify

    @classmethod
    def _should_keep_replyer_history_message(cls, message: LLMContextMessage) -> bool:
        """replyer 只接收真实聊天上下文，排除内部通知、模型输出、参考、工具结果和聊天回想。"""

        return not cls._is_replyer_filtered_history_message(message)

    def _persist_reply_preview(
        self, result: ReplyGenerationResult, *, stream_id: Optional[str], reply_reason: str
    ) -> bool:
        """在开启推理落盘时保存 HTML/JSON 预览，并同步写入脱敏后的图片引用。"""
        if not global_config.debug.save_maisaka_reasoning or request_snapshots_suppressed():
            return False
        if result.request_messages or result.output_items or result.generation_attempts:
            # 同一次保存收集请求和输出图片，监控结果只保留已提交保存的图片引用。
            preview = PromptCLIVisualizer.build_prompt_preview_access(
                result.request_messages,
                category="replyer",
                chat_id=self._resolve_session_id(stream_id),
                request_kind=self.request_type,
                selection_reason=reply_reason,
                output_items=result.output_items,
                generation_attempts=result.generation_attempts,
                keep_base64=False,
            )
            result.prompt_html_uri = preview.preview_web_uri
            result.request_messages = preview.payload["request_items"]
            result.output_items = preview.payload["output_items"]
            sanitized_attempts = preview.payload.get("generation_attempts")
            if isinstance(sanitized_attempts, list):
                result.generation_attempts = sanitized_attempts
            return True
        return False

    @staticmethod
    def _sanitize_reply_snapshots(result: ReplyGenerationResult) -> None:
        """在不落盘 HTML 的路径上独立脱敏回复快照，避免原始媒体编码进入监控详情。"""
        if result.request_messages:
            result.request_messages = PromptCLIVisualizer.build_structured_context_item_payload(
                result.request_messages,
                keep_base64=False,
                persist_image_assets=False,
            )
        if result.output_items:
            result.output_items = PromptCLIVisualizer.build_structured_context_item_payload(
                result.output_items,
                keep_base64=False,
                persist_image_assets=False,
            )
        if result.generation_attempts:
            result.generation_attempts = [
                PromptCLIVisualizer._build_generation_attempt_payload(
                    attempt,
                    keep_base64=False,
                    persist_image_assets=False,
                )
                for attempt in result.generation_attempts
            ]

    @staticmethod
    async def _persist_super_creative_stage(
        result: ReplyGenerationResult,
        *,
        stage: str,
        chat_id: str,
        selection_reason: str,
        request_messages: List[ContextItem],
        response: LLMResponseResult,
        duration_ms: float,
    ) -> None:
        """独立保存每个阶段的模型输入与输出，保留翻译失败或 Hook 重试前的记录。"""
        if not global_config.debug.save_maisaka_reasoning or request_snapshots_suppressed():
            return
        preview = await asyncio.to_thread(
            PromptCLIVisualizer.build_prompt_preview_access,
            request_messages,
            category=stage,
            chat_id=chat_id,
            request_kind=stage,
            selection_reason=selection_reason,
            output_items=response.output_items,
            generation_attempts=response.generation_attempts,
            metadata={
                "model_name": response.model_name,
                "duration_ms": duration_ms,
                "prompt_tokens": response.prompt_tokens,
                "completion_tokens": response.completion_tokens,
                "total_tokens": response.total_tokens,
            },
            keep_base64=False,
        )
        result.prompt_html_uri = preview.preview_web_uri

    def _build_generation_options(self, model_name: Optional[str]) -> LLMGenerationOptions:
        """构建本次请求选项，供长文等专用 Replyer 明确指定生成模型。"""
        return LLMGenerationOptions(model_name=model_name)

    def _build_generation_messages(
        self,
        *,
        super_creative_mode: bool,
        language: Optional[str] = None,
        **kwargs: Any,
    ) -> List[ContextItem]:
        """只在本次请求构建期间切换语言，避免影响 Planner、其他会话及全局配置。"""
        selected_profile = get_reply_prompt_profile(kwargs.get("prompt_profile") or self._resolve_prompt_profile())
        if not super_creative_mode or not selected_profile.allows_super_creative_mode:
            return self._build_request_messages(**kwargs)
        language = language or global_config.experimental.super_creative_language
        with use_locale("zh-CN" if language == "zh-classical" else language):
            # 沿用中文 Replyer 的构建链和占位符，只选择对应语言模板，不重新组织结构。
            items = self._build_request_messages(**kwargs)
            instruction = OUTPUT_LANGUAGE[language]
            items = [
                replace(item, parts=(*item.parts, ContextTextPart("\n" + instruction)))
                if isinstance(item, SystemMessageItem) else item
                for item in items
            ]
            return items

    async def _translate_super_creative_reply(
        self,
        *,
        active_model: Any,
        generation_result: LLMResponseResult,
        generation_options: LLMGenerationOptions,
        language: str = "ja-JP",
    ) -> Tuple[LLMResponseResult, List[ContextItem]]:
        """用实际生成正文的同一模型翻译；翻译失败时不返回原文。"""
        model_name = generation_result.model_name.strip()
        if not model_name:
            raise ValueError("超级创意模式缺少实际 Replyer 模型名称，无法锁定翻译模型")
        if generation_result.tool_calls or generation_result.native_tool_calls:
            raise ValueError("超级创意模式只允许回复正文，不接受工具调用")
        source_text = generation_result.response
        if global_config.debug.gemini_reply_compatibility:
            # 先剥离有明确边界的分析块，避免翻译改变边界后将其当作正式正文。
            source_text = normalize_gemini_reply(source_text)
        # 文言文本身属于中文，需明确译成白话，避免通用指令将其原样返回。
        instruction = CLASSICAL_TRANSLATION_INSTRUCTION if language == "zh-classical" else TRANSLATION_INSTRUCTION
        prompt = instruction + source_text
        items: List[ContextItem] = []
        items.append(ContextItemBuilder().set_role(RoleType.User).add_text_content(prompt).build())

        async def translation_context_factory(
            _client: object, _model_info: Optional[ModelInfo] = None,
        ) -> List[ContextItem]:
            return items

        translated = await active_model.generate_response_with_context(
            context_factory=translation_context_factory,
            options=replace(generation_options, model_name=model_name, tool_options=None),
        )
        return translated, items

    def generation_dependencies(self, model_info: Optional[ModelInfo]) -> Tuple[str, ...]:
        """按实际模型声明生成所需的输入。"""
        return get_reply_prompt_profile(self._resolve_prompt_profile(model_info)).generation_dependencies

    async def generate_reply_with_context(
        self,
        reply_reason: str = "",
        stream_id: Optional[str] = None,
        reply_message: Optional[SessionMessage] = None,
        resolve_reply_target: Optional[Callable[[], Awaitable[Optional[SessionMessage]]]] = None,
        think_level: int = 1,
        chat_history: Optional[List[LLMContextMessage]] = None,
        expression_habits: str = "",
        selected_expression_ids: Optional[List[int]] = None,
        selected_expressions: Optional[List[Dict[str, Any]]] = None,
        sub_agent_runner: Optional[Callable[[str], Awaitable[str]]] = None,
        reply_tool_args: Optional[Dict[str, Any]] = None,
        image_recognition_refresher: Optional[Callable[[List[LLMContextMessage]], Awaitable[int]]] = None,
        reply_history_builder: Optional[Callable[[], Awaitable[List[LLMContextMessage]]]] = None,
        tool_call_id: str = "",
        log_reply: bool = True,
    ) -> Tuple[bool, ReplyGenerationResult]:
        async def finalize(success_value: bool) -> Tuple[bool, ReplyGenerationResult]:
            if request_snapshots_suppressed():
                result.request_messages = []
                result.output_items = []
                result.generation_attempts = []
                result.prompt_html_uri = ""
                result.completion.request_prompt = ""
            else:
                persisted = False
                if not result.prompt_html_uri and global_config.debug.save_maisaka_reasoning:
                    persisted = (
                        await asyncio.to_thread(
                            self._persist_reply_preview,
                            result,
                            stream_id=stream_id,
                            reply_reason=reply_reason,
                        )
                    ) is True
                if not persisted and (result.request_messages or result.output_items or result.generation_attempts):
                    await asyncio.to_thread(self._sanitize_reply_snapshots, result)
            result.monitor_detail = build_reply_monitor_detail(result)
            return success_value, result

        async def finalize_abort(exc: HookAbortedError) -> Tuple[bool, ReplyGenerationResult]:
            result.error_code = "plugin_aborted"
            result.error_message = str(exc)
            result.error_details["hook_abort"] = exc.to_dict()
            result.metrics.overall_ms = round((time.perf_counter() - overall_started_at) * 1000, 2)
            return await finalize(False)

        del log_reply

        result = ReplyGenerationResult()
        overall_started_at = time.perf_counter()
        # 一轮生成（含 Hook 重试）固定超级创意的开关与生成语言。
        super_creative_mode = global_config.experimental.super_creative_mode
        creative_language = global_config.experimental.super_creative_language
        if self.express_model is None:
            logger.error("回复模型未初始化")
            result.error_message = "回复模型尚未初始化"
            return await finalize(False)

        active_reply_tool_args = self._normalize_reply_tool_args(reply_tool_args)
        plugin_reply_prompt = str(active_reply_tool_args.get("_plugin_reply_prompt", ""))
        if chat_history is None:
            result.error_message = "聊天历史为空"
            return await finalize(False)

        filtered_history = [message for message in chat_history if self._should_keep_replyer_history_message(message)]

        # 模型可能被插件改写或在请求内切换；选定模型后再召回表达，Mai 不产生无效调用。
        reply_context: Optional[MaisakaReplyContext] = None
        reply_history: Optional[List[LLMContextMessage]] = None
        merged_expression_habits = expression_habits.strip()
        result.selected_expression_ids = list(selected_expression_ids or [])
        result.selected_expression_details = list(selected_expressions or [])
        active_prompt_profile = self._resolve_prompt_profile()
        active_profile_spec = get_reply_prompt_profile(active_prompt_profile)
        active_expression_habits = ""

        preview_chat_id = self._resolve_session_id(stream_id)
        preview_reason = reply_reason
        if tool_call_id:
            preview_reason = f"{reply_reason}\n调用ID: {tool_call_id}".strip()
        retry_constraints: List[str] = []
        retry_reasons: List[str] = []
        retry_events: List[Dict[str, Any]] = []
        hook_rewrite_events: List[Dict[str, str]] = []
        retry_count = 0
        all_generation_attempts = []
        attempt_snapshots: Dict[str, Dict[str, Any]] = {}
        aggregate_prompt_tokens = 0
        aggregate_completion_tokens = 0
        aggregate_total_tokens = 0
        reasoning_continuation_count = 0
        translation_count = 0
        reasoning_regeneration_requested = False
        mai_period_regeneration_requested = False
        gemini_regeneration_requested = False
        default_task_name = self.express_model.task_name

        while True:
            try:
                from src.common.runtime_loop import run_on_main_loop
                from src.desktop_pet.service import desktop_pet_service

                await run_on_main_loop(desktop_pet_service.notify_thinking(preview_chat_id))
                before_request_result = await self._get_runtime_manager().invoke_hook(
                    "maisaka.replyer.before_request",
                    session_id=preview_chat_id,
                    request_type=self.request_type,
                    task_name=default_task_name,
                    model_name="",
                    extra_prompt=plugin_reply_prompt,
                    match_text=self._extract_keyword_reaction_match_text(chat_history, reply_message),
                    attempt=retry_count + 1,
                    retry_count=retry_count,
                    max_retries=REPLYER_MAX_HOOK_RETRIES,
                    reply_message_id=str(reply_message.message_id if reply_message is not None else ""),
                    reply_reason=reply_reason or "",
                    selected_expression_ids=list(result.selected_expression_ids),
                    reply_tool_args=dict(active_reply_tool_args),
                )
                before_request_kwargs = before_request_result.kwargs
                before_request_result.raise_if_aborted()
                if isinstance(before_request_kwargs.get("reply_tool_args"), dict):
                    active_reply_tool_args = dict(before_request_kwargs["reply_tool_args"])
            except HookAbortedError as exc:
                return await finalize_abort(exc)
            except Exception as exc:
                logger.warning(f"Maisaka 回复器 before_request Hook 调用失败，将继续使用当前请求参数: {exc}")
                before_request_kwargs = {"extra_prompt": plugin_reply_prompt}

            active_task_name = str(before_request_kwargs.get("task_name") or default_task_name).strip()
            if not active_task_name:
                active_task_name = default_task_name
            active_model_name = str(before_request_kwargs.get("model_name") or "").strip() or None
            active_reply_requirements = self._build_reply_requirements(
                str(before_request_kwargs.get("extra_prompt") or ""),
                retry_constraints,
            )

            # 提示词只能在模型确定后构建，避免预览误用通用模板或触发无效工作。
            prompt_ms = 0
            prompt_preview = ""
            request_messages: List[ContextItem] = []

            active_supports_reasoning_continuation = False

            async def context_factory(
                client: BaseClient,
                model_info: Optional[ModelInfo] = None,
                reply_requirements_for_attempt: str = active_reply_requirements,
                active_task_name_for_attempt: str = active_task_name,
                active_model_name_for_attempt: Optional[str] = active_model_name,
                retry_count_for_attempt: int = retry_count,
                reply_tool_args_for_attempt: Tuple[Tuple[str, Any], ...] = tuple(active_reply_tool_args.items()),
            ) -> List[ContextItem]:
                nonlocal reply_message
                nonlocal active_supports_reasoning_continuation, prompt_ms, prompt_preview, request_messages
                nonlocal reply_context, reply_history, active_prompt_profile, active_profile_spec, active_expression_habits
                active_supports_reasoning_continuation = client.supports_reasoning_continuation
                prompt_started_at = time.perf_counter()
                active_prompt_profile = self._resolve_prompt_profile(model_info)
                active_profile_spec = get_reply_prompt_profile(active_prompt_profile)
                if "reply_target" in self.generation_dependencies(model_info) and resolve_reply_target is not None:
                    reply_message = await resolve_reply_target()
                attempt_history = filtered_history
                if reply_history_builder is not None:
                    if reply_history is None:
                        reply_history = await reply_history_builder()
                    attempt_history = reply_history
                attempt_expression_habits = ""
                if active_profile_spec.uses_expression_habits:
                    if reply_context is None:
                        reply_context = await self._build_reply_context(
                            chat_history=attempt_history, reply_message=reply_message,
                            reply_reason=reply_reason or "", stream_id=stream_id,
                            sub_agent_runner=sub_agent_runner, reply_tool_args=dict(reply_tool_args_for_attempt),
                        )
                    attempt_expression_habits = merged_expression_habits or reply_context.expression_habits
                    result.selected_expression_ids = list(
                        selected_expression_ids if selected_expression_ids is not None else reply_context.selected_expression_ids
                    )
                    result.selected_expression_details = list(
                        selected_expressions if selected_expressions is not None else reply_context.selected_expressions
                    )
                else:
                    result.selected_expression_ids = []
                    result.selected_expression_details = []
                active_expression_habits = attempt_expression_habits
                enable_visual_message = self._resolve_enable_visual_message(model_info)
                # 视觉 planner 不等待识图；纯文本 replyer 在实际模型选定后补做相同的刷新和等待。
                if (
                    not enable_visual_message
                    and resolve_enable_visual_planner()
                    and image_recognition_refresher is not None
                ):
                    await image_recognition_refresher(attempt_history)
                    attempt_history = [
                        message for message in attempt_history if self._should_keep_replyer_history_message(message)
                    ]
                # 视觉请求构建会解码、缩放和编码图片，在工作线程中执行，避免阻塞聊天事件循环。
                prompt_reply_tool_args = dict(reply_tool_args_for_attempt)
                built_request_messages = await asyncio.to_thread(
                    self._build_generation_messages,
                    super_creative_mode=super_creative_mode,
                    language=creative_language,
                    chat_history=attempt_history,
                    reply_message=reply_message,
                    reply_reason=reply_reason or "",
                    expression_habits=attempt_expression_habits,
                    reply_requirements=reply_requirements_for_attempt,
                    stream_id=stream_id,
                    enable_visual_message=enable_visual_message,
                    reply_tool_args=prompt_reply_tool_args,
                    think_level=think_level,
                    prompt_profile=active_prompt_profile,
                )
                request_messages = await self._invoke_before_model_request_hook(
                    request_messages=built_request_messages,
                    session_id=preview_chat_id,
                    active_task_name=active_task_name_for_attempt,
                    active_model_name=active_model_name_for_attempt,
                    model_info=model_info,
                    attempt=retry_count_for_attempt + 1,
                    retry_count=retry_count_for_attempt,
                    reply_message=reply_message,
                    reply_reason=reply_reason or "",
                    selected_expression_ids=list(result.selected_expression_ids),
                    reply_tool_args=dict(reply_tool_args_for_attempt),
                    prompt_profile=active_prompt_profile,
                )
                prompt_ms = round((time.perf_counter() - prompt_started_at) * 1000, 2)
                prompt_preview = PromptCLIVisualizer.build_prompt_dump_text(request_messages)
                return request_messages

            llm_started_at = time.perf_counter()
            try:
                active_model = self.express_model
                if active_task_name != default_task_name:
                    active_model = self._llm_client_cls(
                        task_name=active_task_name,
                        request_type=self.request_type,
                        session_id=preview_chat_id,
                    )
                generation_options = self._build_generation_options(active_model_name)
                generation_result = await active_model.generate_response_with_context(
                    context_factory=context_factory,
                    options=generation_options,
                )
                aggregate_prompt_tokens += generation_result.prompt_tokens
                aggregate_completion_tokens += generation_result.completion_tokens
                aggregate_total_tokens += generation_result.total_tokens
                self._record_attempt_snapshots(
                    attempt_snapshots,
                    generation_result.generation_attempts,
                    request_messages=request_messages,
                    generation_result=generation_result,
                )

                if (
                    reasoning_continuation_count == 0
                    and active_supports_reasoning_continuation
                    and self._is_reasoning_only_response(generation_result)
                ):
                    reasoning_continuation_count = 1
                    continuation_reasoning = generation_result.reasoning.strip()
                    continuation_model_name = generation_result.model_name.strip() or active_model_name
                    logger.warning(
                        "Maisaka 回复器仅收到推理内容，将在本次上下文中续写一次: "
                        f"session={preview_chat_id} model={continuation_model_name or 'unknown'} "
                        f"reasoning={self._normalize_content(continuation_reasoning, limit=300)!r}"
                    )
                    generation_result, request_messages = await self._continue_reasoning_only_response(
                        active_model=active_model,
                        request_messages=request_messages,
                        generation_result=generation_result,
                        generation_options=replace(
                            generation_options,
                            model_name=generation_result.model_name.strip() or active_model_name,
                        ),
                    )
                    self._record_attempt_snapshots(
                        attempt_snapshots,
                        [
                            attempt
                            for attempt in generation_result.generation_attempts
                            if attempt.workflow_purpose == "replyer.reasoning_continuation"
                        ],
                        request_messages=request_messages,
                        generation_result=generation_result,
                    )
                    prompt_preview = PromptCLIVisualizer.build_prompt_dump_text(request_messages)
                    aggregate_prompt_tokens += generation_result.prompt_tokens
                    aggregate_completion_tokens += generation_result.completion_tokens
                    aggregate_total_tokens += generation_result.total_tokens
                    logger.info(
                        "Maisaka 回复器推理续写完成: "
                        f"session={preview_chat_id} response={self._normalize_content(generation_result.response, limit=300)!r}"
                    )
                is_super_creative_reply = super_creative_mode and active_profile_spec.allows_super_creative_mode
                generation_result.generation_attempts = tuple(
                    replace(
                        attempt,
                        workflow_attempt=retry_count + 1,
                        workflow_purpose=(
                            f"replyer.{creative_language}"
                            if is_super_creative_reply and attempt.workflow_purpose == self.request_type
                            else attempt.workflow_purpose
                        ),
                    )
                    for attempt in generation_result.generation_attempts
                )
                if is_super_creative_reply:
                    await self._persist_super_creative_stage(
                        result, stage="replyer_creative", chat_id=preview_chat_id, selection_reason=preview_reason,
                        request_messages=request_messages, response=generation_result,
                        duration_ms=round((time.perf_counter() - llm_started_at) * 1000, 2),
                    )
                all_generation_attempts.extend(generation_result.generation_attempts)
                if is_super_creative_reply and generation_result.response.strip():
                    # 在 after_response Hook 和正文校验前完成翻译，插件及发送端只处理中文结果。
                    result.error_code = "replyer_translation_failed"
                    translation_started_at = time.perf_counter()
                    translated, translation_messages = await self._translate_super_creative_reply(
                        active_model=active_model,
                        generation_result=generation_result,
                        generation_options=generation_options,
                        language=creative_language,
                    )
                    translated.generation_attempts = tuple(
                        replace(attempt, workflow_purpose="replyer.translation", workflow_attempt=retry_count + 1)
                        for attempt in translated.generation_attempts
                    )
                    self._record_attempt_snapshots(
                        attempt_snapshots,
                        translated.generation_attempts,
                        request_messages=translation_messages,
                        generation_result=translated,
                    )
                    await self._persist_super_creative_stage(
                        result, stage="replyer_translation", chat_id=preview_chat_id, selection_reason=preview_reason,
                        request_messages=translation_messages, response=translated,
                        duration_ms=round((time.perf_counter() - translation_started_at) * 1000, 2),
                    )
                    if translated.tool_calls or translated.native_tool_calls:
                        raise ValueError("超级创意模式翻译返回了工具调用，无法输出中文正文")
                    if not translated.response.strip():
                        raise ValueError("超级创意模式翻译未生成中文正文")
                    result.error_code = ""
                    translation_count += 1
                    aggregate_prompt_tokens += translated.prompt_tokens
                    aggregate_completion_tokens += translated.completion_tokens
                    aggregate_total_tokens += translated.total_tokens
                    request_messages = translation_messages
                    prompt_preview = await asyncio.to_thread(
                        PromptCLIVisualizer.build_prompt_dump_text, translation_messages,
                    )
                    all_generation_attempts.extend(translated.generation_attempts)
                    generation_result = translated
            except HookAbortedError as exc:
                return await finalize_abort(exc)
            except Exception as exc:
                if isinstance(exc, LLMRequestError):
                    logger.error(f"Maisaka 回复器调用失败: {exc}")
                else:
                    logger.exception("Maisaka 回复器调用失败")
                if all_generation_attempts:
                    failed_result = LLMResponseResult(generation_attempts=tuple(all_generation_attempts))
                    result.generation_attempts = self._serialize_generation_attempts(
                        failed_result,
                        attempt_snapshots=attempt_snapshots,
                    )
                result.error_message = str(exc)
                result.metrics = GenerationMetrics(
                    prompt_ms=prompt_ms,
                    llm_ms=round((time.perf_counter() - llm_started_at) * 1000, 2),
                    overall_ms=round((time.perf_counter() - overall_started_at) * 1000, 2),
                )
                return await finalize(False)

            result.completion.request_prompt = prompt_preview
            result.request_message_count = len(request_messages)
            # 内存中的结果只做序列化；图片引用在最终记录保存时统一生成。
            result.request_messages = serialize_context_items_snapshot(request_messages)
            llm_ms = round((time.perf_counter() - llm_started_at) * 1000, 2)
            response_text = (generation_result.response or "").strip()
            hook_original_response = response_text
            serialized_output_items = serialize_prompt_items(generation_result.output_items)

            try:
                after_response_result = await self._get_runtime_manager().invoke_hook(
                    "maisaka.replyer.after_response",
                    response=response_text,
                    output_items=serialized_output_items,
                    item_schema_version=CONTEXT_ITEM_SCHEMA_VERSION,
                    session_id=preview_chat_id,
                    request_type=self.request_type,
                    task_name=active_task_name,
                    requested_model_name=active_model_name or "",
                    attempt=retry_count + 1,
                    retry_count=retry_count,
                    max_retries=REPLYER_MAX_HOOK_RETRIES,
                    reply_message_id=str(reply_message.message_id if reply_message is not None else ""),
                    selected_expression_ids=list(result.selected_expression_ids),
                    reply_tool_args=dict(active_reply_tool_args),
                    prompt_tokens=generation_result.prompt_tokens,
                    completion_tokens=generation_result.completion_tokens,
                    total_tokens=generation_result.total_tokens,
                )
                after_response_kwargs = after_response_result.kwargs
            except Exception as exc:
                logger.warning(f"Maisaka 回复器 after_response Hook 调用失败，将继续使用当前回复: {exc}")
                after_response_kwargs = {}
            else:
                # 主动中止优先于正文改写和重生成，保留原因供 reply 工具反馈给 Planner。
                if after_response_result.aborted:
                    interruption = HookAbortedError(after_response_result)
                    result.error_code = "plugin_aborted"
                    result.error_message = str(interruption)
                    result.error_details["hook_abort"] = interruption.to_dict()
                    response_text = ""
                    break
            final_output_items = generation_result.output_items
            raw_output_items = after_response_kwargs.get("output_items")
            if isinstance(raw_output_items, list) and raw_output_items != serialized_output_items:
                try:
                    final_output_items = tuple(
                        cast(
                            Sequence[ModelOutputItem],
                            deserialize_prompt_items(
                                raw_output_items,
                                item_schema_version=after_response_kwargs.get("item_schema_version"),
                                mode=ContextProtocolMode.MODEL_OUTPUT,
                                original_items=generation_result.output_items,
                            ),
                        )
                    )
                    response_text = get_response_text(final_output_items).strip()
                except Exception as exc:
                    logger.warning(
                        f"Hook maisaka.replyer.after_response 返回的 output_items 无法反序列化，已忽略: {exc}"
                    )
            elif "response" in after_response_kwargs:
                hook_modified_response = str(after_response_kwargs.get("response") or "").strip()
                final_output_items = replace_output_projection(
                    generation_result.output_items,
                    content=hook_modified_response,
                    replace_content=hook_modified_response != response_text,
                )
                if hook_modified_response != response_text:
                    rewrite_event = {
                        "attempt": str(retry_count + 1),
                        "before": hook_original_response,
                        "after": hook_modified_response,
                    }
                    hook_rewrite_events.append(rewrite_event)
                    logger.warning(
                        "Maisaka 回复器回复被 Hook 改写: "
                        f"session={preview_chat_id} attempt={retry_count + 1} "
                        f"before={self._normalize_content(hook_original_response, limit=300)!r} "
                        f"after={self._normalize_content(hook_modified_response, limit=300)!r}"
                    )
                response_text = hook_modified_response
            generation_result.output_items = tuple(final_output_items)
            retry_requested = self._coerce_hook_bool(after_response_kwargs.get("retry"), default=False)
            matched_regex = str(after_response_kwargs.get("matched_regex") or "").strip()
            matched_regex_pattern = str(after_response_kwargs.get("matched_regex_pattern") or "").strip()
            matched_regex_description = str(after_response_kwargs.get("matched_regex_description") or "").strip()
            retry_reason = str(after_response_kwargs.get("retry_reason") or "").strip()
            if global_config.debug.gemini_reply_compatibility:
                try:
                    compatible_response = normalize_gemini_reply(response_text)
                except GeminiReplyFormatError as exc:
                    # 清空可见投影后复用有限重试，异常正文不进入发送及后续聊天历史。
                    response_text = ""
                    generation_result.output_items = replace_output_projection(
                        generation_result.output_items, content="", replace_content=True,
                    )
                    logger.warning(f"Gemini 回复兼容处理: session={preview_chat_id} {exc}")
                    if gemini_regeneration_requested or retry_count >= REPLYER_MAX_HOOK_RETRIES:
                        result.error_code = "gemini_reply_format_error"
                        result.error_message = str(exc)
                        break
                    gemini_regeneration_requested = True
                    retry_requested = True
                    retry_reason = "请重新生成正式聊天正文，不要输出思考过程、分析标题、草稿或思考标签。"
                else:
                    if compatible_response != response_text:
                        logger.info(
                            f"Gemini 回复兼容处理: session={preview_chat_id} "
                            f"正文长度={len(response_text)}->{len(compatible_response)}"
                        )
                        response_text = compatible_response
                        generation_result.output_items = replace_output_projection(
                            generation_result.output_items, content=response_text, replace_content=True,
                        )
            # 专用回复档位禁用特定异常句式；每次生成流程仅为该档位拦截词重生成一次。
            if (
                active_profile_spec.blocked_phrases
                and not mai_period_regeneration_requested
                and any(phrase in response_text for phrase in active_profile_spec.blocked_phrases)
                and retry_count < REPLYER_MAX_HOOK_RETRIES
            ):
                mai_period_regeneration_requested = True
                retry_requested = True
                retry_reason = "；".join(filter(None, (
                    retry_reason,
                    active_profile_spec.blocked_phrase_retry_reason,
                )))
            # 不支持原位续写的客户端遇到纯推理空正文时，复用重生成流程尝试一次。
            if (
                not active_supports_reasoning_continuation
                and not reasoning_regeneration_requested
                and not response_text
                and generation_result.output_items
                and all(isinstance(item, ReasoningItem) for item in generation_result.output_items)
                and retry_count < REPLYER_MAX_HOOK_RETRIES
            ):
                reasoning_regeneration_requested = True
                retry_requested = True
                retry_reason = "；".join(filter(None, (
                    retry_reason,
                    "上一次只返回了思考内容，正文为空。请生成要发送的回复正文，不要只输出思考过程。",
                )))
            if retry_requested and retry_count < REPLYER_MAX_HOOK_RETRIES:
                reason_parts = []
                if matched_regex:
                    reason_parts.append(f"命中规则: {matched_regex}")
                if matched_regex_description:
                    reason_parts.append(f"规则说明: {matched_regex_description}")
                if retry_reason:
                    reason_parts.append(retry_reason)
                if response_text:
                    reason_parts.append(f"被拦截回复: {response_text!r}")
                retry_log_reason = "；".join(reason_parts) or "Hook 请求重生成"
                retry_events.append(
                    {
                        "attempt": retry_count + 1,
                        "matched_regex": matched_regex,
                        "matched_regex_pattern": matched_regex_pattern,
                        "matched_regex_description": matched_regex_description,
                        "retry_reason": retry_reason,
                        "rejected_response": response_text,
                    }
                )
                retry_reasons.append(retry_log_reason)
                retry_constraint = self._build_retry_constraint_sentence(retry_reason, response_text)
                if retry_constraint:
                    retry_constraints.append(retry_constraint)
                retry_count += 1
                logger.warning(
                    "Maisaka 回复器触发重生成: "
                    f"session={preview_chat_id} attempt={retry_count} "
                    f"retry={retry_count}/{REPLYER_MAX_HOOK_RETRIES} "
                    f"constraint={'有' if retry_reason else '无'} "
                    f"rule={matched_regex or 'unknown'} "
                    f"pattern={matched_regex_pattern or 'unknown'} "
                    f"reason={retry_log_reason} "
                    f"rejected={self._normalize_content(response_text, limit=300)!r}"
                )
                continue
            if retry_requested:
                logger.warning(
                    f"Maisaka 回复器已达到重生成上限，将使用最后一次回复: "
                    f"session={preview_chat_id} retry={retry_count}/{REPLYER_MAX_HOOK_RETRIES} "
                    f"rule={matched_regex or 'unknown'} "
                    f"pattern={matched_regex_pattern or 'unknown'} "
                    f"response={self._normalize_content(response_text, limit=300)!r}"
                )
            if not response_text:
                result.error_code = "plugin_empty_response" if hook_original_response else "model_empty_response"
            break

        generation_result.generation_attempts = tuple(all_generation_attempts)
        result.success = bool(response_text)
        result.output_items = serialize_context_items_snapshot(generation_result.output_items)
        result.generation_attempts = self._serialize_generation_attempts(
            generation_result,
            attempt_snapshots=attempt_snapshots,
        )
        result.completion = LLMCompletionResult(
            request_prompt=prompt_preview,
            response_text=response_text,
            reasoning_text=generation_result.reasoning or "",
            model_name=generation_result.model_name or "",
            tool_calls=generation_result.tool_calls or [],
            prompt_tokens=generation_result.prompt_tokens,
            completion_tokens=generation_result.completion_tokens,
            total_tokens=generation_result.total_tokens,
        )
        result.metrics = GenerationMetrics(
            prompt_ms=prompt_ms,
            llm_ms=llm_ms,
            overall_ms=round((time.perf_counter() - overall_started_at) * 1000, 2),
            stage_logs=[
                f"prompt: {prompt_ms} ms",
                f"llm: {llm_ms} ms",
                f"reasoning_continuation: {reasoning_continuation_count}",
            ],
        )
        prompt_cache_hit_tokens = generation_result.prompt_cache_hit_tokens
        prompt_cache_miss_tokens = generation_result.prompt_cache_miss_tokens
        if prompt_cache_miss_tokens == 0 and prompt_cache_hit_tokens > 0:
            prompt_cache_miss_tokens = max(generation_result.prompt_tokens - prompt_cache_hit_tokens, 0)
        prompt_cache_total_tokens = prompt_cache_hit_tokens + prompt_cache_miss_tokens
        prompt_cache_hit_rate = (
            prompt_cache_hit_tokens / prompt_cache_total_tokens * 100 if prompt_cache_total_tokens > 0 else 0
        )
        result.metrics.extra["prompt_cache_hit_tokens"] = prompt_cache_hit_tokens
        result.metrics.extra["prompt_cache_miss_tokens"] = prompt_cache_miss_tokens
        result.metrics.extra["prompt_cache_hit_rate"] = round(prompt_cache_hit_rate, 2)
        result.metrics.extra["replyer_retry_count"] = retry_count
        result.metrics.extra["replyer_reasoning_continuation_count"] = reasoning_continuation_count
        result.metrics.extra["replyer_super_creative_mode"] = (
            super_creative_mode and active_profile_spec.allows_super_creative_mode
        )
        result.metrics.extra["replyer_translation_count"] = translation_count
        result.metrics.extra["replyer_generation_language"] = creative_language
        result.metrics.extra["replyer_attempt_count"] = retry_count + reasoning_continuation_count + translation_count + 1
        result.metrics.extra["replyer_aggregate_prompt_tokens"] = aggregate_prompt_tokens
        result.metrics.extra["replyer_aggregate_completion_tokens"] = aggregate_completion_tokens
        result.metrics.extra["replyer_aggregate_total_tokens"] = aggregate_total_tokens
        if reply_context is not None and reply_context.hook_abort is not None:
            result.metrics.extra["expression_selection_abort"] = reply_context.hook_abort
        if result.selected_expression_ids and active_expression_habits.strip():
            result.metrics.extra["selected_expression_habits"] = active_expression_habits.strip()
        if retry_reasons:
            result.metrics.extra["replyer_retry_reasons"] = list(retry_reasons)
        if retry_events:
            result.metrics.extra["replyer_retry_events"] = list(retry_events)
        if retry_constraints:
            result.metrics.extra["replyer_retry_constraints"] = list(retry_constraints)
        if hook_rewrite_events:
            result.metrics.extra["replyer_hook_rewrite_events"] = list(hook_rewrite_events)
        logger.info(
            f"Replyer缓存 输入={generation_result.prompt_tokens} "
            f"命中={prompt_cache_hit_tokens} 未命中={prompt_cache_miss_tokens} "
            f"命中率={prompt_cache_hit_rate:.2f}%"
        )

        if not result.success:
            if result.error_code not in {"plugin_aborted", "gemini_reply_format_error"}:
                result.error_message = (
                    "插件 Hook 将回复正文修改为空。请调整回复目标或停止本次回复，勿原样重复调用。"
                    if result.error_code == "plugin_empty_response"
                    else "模型未生成回复正文。"
                )
            logger.warning(result.error_message)
            return await finalize(False)

        elapsed_ms = result.metrics.overall_ms
        if elapsed_ms is None:
            raise RuntimeError("回复生成耗时缺失")
        logger.info(
            f"回复生成完成 耗时={elapsed_ms / 1000:.2f}s "
            f"重生成={retry_count} 续写={reasoning_continuation_count} "
            f"已选表达={result.selected_expression_ids!r}"
        )
        if retry_count > 0:
            logger.info(
                "Maisaka 回复器重生成完成: "
                f"session={preview_chat_id} attempts={retry_count + 1} "
                f"retry_count={retry_count} final={self._normalize_content(response_text, limit=300)!r}"
            )
        result.text_fragments = [response_text]
        return await finalize(True)
