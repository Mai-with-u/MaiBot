"""reply 工具适配与共用回复执行服务。"""

from copy import deepcopy
from typing import TYPE_CHECKING, AbstractSet, Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast

import asyncio
import re

from src.chat.message_receive.message import SessionMessage
from src.chat.replyer.replyer_manager import replyer_manager
from src.chat.utils.utils import get_bot_account, is_bot_self
from src.cli.maisaka_cli_sender import CLI_PLATFORM_NAME, render_cli_message
from src.common.data_models.message_component_data_model import (
    AtComponent,
    MessageSequence,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)
from src.common.data_models.reply_generation_data_models import ReplyGenerationResult, build_reply_monitor_detail
from src.common.logger import get_logger
from src.config import config as config_module
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
)
from src.maisaka.context.message_adapter import build_visible_text_from_sequence, parse_speaker_content
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import InternalContextMessage, LLMContextMessage, SessionBackedMessage
from src.maisaka.context.planner_messages import extract_quote_ids_from_message_sequence
from src.maisaka.quote import decide_quote
from src.maisaka.scenes.factory import get_scene
from src.platform_io import DeliveryBatch
from src.plugin_runtime.host.hook_dispatcher import HookAbortedError, build_hook_abort_tool_result
from src.plugin_runtime.host.message_utils import PluginMessageUtils
from src.plugin_runtime.host.reply_extensions import (
    ReplyExtensionExecution,
    build_reply_extensions_schema,
    get_reply_extensions,
)
from src.services import send_service
from .context import BuiltinToolRuntimeContext, PostProcessedReplyMessage, ResolvedReplyAttachments
from .reply_voice import attach_reply_voice, voice_attachment_schema
from .wait import resolve_wait_seconds

if TYPE_CHECKING:
    from src.maisaka.reply_supplement import ReplySupplement

logger = get_logger("maisaka_builtin_reply")
_BLOCKED_DELIVERY_REASONS = {
    "bot_muted": (
        "本次发送时机器人被禁言，平台拒绝了这条消息。",
        "本轮不再重试。此回执不代表禁言仍在生效，收到新消息时请重新判断。",
    ),
    "proactive_send_not_allowed": (
        "本次主动发言被群权限设置拒绝。",
        "本轮不再重试。收到用户新消息后，仍可针对新消息进行被动回复。",
    ),
}
_REPLY_TOOL_INTERNAL_ARGUMENTS = {"msg_id", "_reply_id", "_plugin_reply_prompt", "after_reply", "wait_seconds"}
_DUPLICATE_TARGET_REPLY_REMINDER_ARG = "_duplicate_target_reply_reminder"
_DUPLICATE_TARGET_REPLY_REMINDER_TEMPLATE = (
    "你刚刚已经回复过这条消息，你刚刚的发言是：“{previous_reply}”\n"
    "你现在想再次回复这条消息，进行补充，注意请不要和之前你的发言重复。"
)

# 入站表情（message.py 的 _process_emoji_component）与出站表情组件
# （builtin_tool/context.py 的 load_emoji_attachment）都渲染为「[表情包: 描述]」，
# 模型会模仿这一形状在回复正文里自编同款标签文字（#2186，提示词层禁令拦不住）。
# 只做整行匹配剥离；部分包含标签的行（如「好呀[表情包: 开心]」）是正常正文，原样保留。
_EMOJI_LABEL_TEXT_PATTERN = re.compile(r"\[表情包(?::[^\]]*)?\]")


def _strip_model_emoji_label_lines(reply_text: str) -> Tuple[str, int]:
    """剥离整行都是模型自编表情包标签的回复文本行。

    Returns:
        Tuple[str, int]: 剥离后的文本与剥离的行数；未剥离时原文原样返回。
    """

    kept_lines: List[str] = []
    stripped_line_count = 0
    for line in reply_text.splitlines():
        line_text = line.strip()
        if line_text and _EMOJI_LABEL_TEXT_PATTERN.fullmatch(line_text):
            stripped_line_count += 1
            continue
        kept_lines.append(line)
    if not stripped_line_count:
        return reply_text, 0
    return "\n".join(kept_lines), stripped_line_count


def _use_expression_intent() -> bool:
    return config_module.global_config.expression.use_vector_expression


def _require_hook_bool(raw_value: Any, option_name: str) -> bool:
    """读取 Hook 返回的布尔值，并拒绝不符合协议的类型。"""

    if isinstance(raw_value, bool):
        return raw_value
    raise TypeError(f"Hook 返回的 {option_name} 必须是布尔值，实际为 {type(raw_value).__name__}")


async def _invoke_before_post_process_hook(
    tool_ctx: BuiltinToolRuntimeContext,
    reply_text: str,
    target_message_id: str,
    reply_tool_args: dict[str, Any],
) -> tuple[str, dict[str, bool]]:
    """调用最终回复文本后处理前 Hook，并返回本次回复的后处理策略。"""

    post_process_options = {
        "skip_post_process": False,
        "enable_splitter": True,
        "enable_chinese_typo": True,
    }
    before_post_process_result = await tool_ctx.get_runtime_manager().invoke_hook(
        "maisaka.reply.before_post_process",
        response=reply_text,
        session_id=tool_ctx.runtime.session_id,
        reply_message_id=target_message_id,
        reply_tool_args=dict(reply_tool_args),
        **post_process_options,
    )
    before_post_process_result.raise_if_aborted()
    before_post_process_kwargs = before_post_process_result.kwargs
    if "response" in before_post_process_kwargs:
        reply_text = str(before_post_process_kwargs["response"] or "").strip()
    for option_name in post_process_options:
        post_process_options[option_name] = _require_hook_bool(
            before_post_process_kwargs.get(option_name),
            option_name,
        )
    return reply_text, post_process_options


async def _run_expression_selector(tool_ctx: BuiltinToolRuntimeContext, system_prompt: str) -> str:
    """运行 replyer 侧表达方式选择子代理，并返回文本结果。"""
    response = await tool_ctx.runtime.run_sub_agent(
        context_message_limit=10,
        system_prompt=system_prompt,
        request_kind="expression_selector",
    )
    return (response.content or "").strip()


def get_tool_spec(context: Optional[ToolAvailabilityContext] = None) -> ToolSpec:
    """获取 reply 工具声明。"""

    properties: dict[str, Any] = {
        "after_reply": {
            "type": "string",
            "enum": ["continue", "wait"],
            "default": "wait",
            "description": "回复发送成功后的行为：continue 继续思考和调用工具；wait（默认）暂停，未填 wait_seconds 则结束本轮，填写 wait_seconds 则定时再判断。",
        },
        "wait_seconds": {
            "type": "integer",
            "minimum": 0,
            "description": "可选。after_reply=wait 时最多等待的秒数，普通群聊到期时按当前查看概率判断是否继续思考。不填表示结束本轮。",
        },
        "msg_id": {
            "type": "string",
            "description": "可选。要回复的真实聊天消息 msg_id；省略或留空表示向当前会话主动发言。",
        },
        "chat_anlyze": {
            "type": "string",
            "minLength": 1,
            "description": (
                "用一段话，约100-200字描述当前对话局面与查到的关键事实：如同转述一样梳理上文核心逻辑，"
                "提炼通过搜索或工具查证到的关键事实结论，不写入长段原文时间戳或者具体的消息ID。"
                "不要原文引用，不评价回复价值、不写回复原因、不构想或指导如何回复。"
            ),
        },
        "reply_intent": {
            "type": "string",
            "description": "可选。Planner 给出的本轮回复意图或要表达的核心内容方向；与 chat_anlyze（客观对话局面与关键事实）区分开。",
        },
        "reply_style": {
            "type": "string",
            "description": "控制本次回复的篇幅和表达方式，当其他人回复都偏短时使用正常回复或者简短表达。当需要解释说明复杂问题时使用长回复，其他情况视情况决定。",
            "enum": ["简短表达", "正常回复", "长回复"],
        },
    }
    if _use_expression_intent():
        properties["expression_intent"] = {
            "type": "object",
            "description": (
                "可选。给 replyer 表达方式选择使用的结构化意图，不是回复正文。"
                "当这次回复需要特定语气、场景或话术时填写，避免表达选择只按关键词匹配。"
            ),
            "properties": {
                "focus": {
                    "type": "string",
                    "description": "本次表达主要应该贴合的目标消息、片段或话题。",
                },
                "reply_act": {
                    "type": "string",
                    "description": "这次回复要完成的动作，例如澄清、安抚、调侃、追问、解释边界。",
                },
                "scene": {
                    "type": "string",
                    "description": "当前表达场景，例如技术排查、截图分享、撒娇玩笑、价格询问。",
                },
                "tone": {
                    "type": "string",
                    "description": "期望语气，例如轻松、可靠、吐槽、委婉、简短肯定。",
                },
                "prefer": {
                    "type": "array",
                    "description": "优先考虑的表达类型或话术倾向。",
                    "items": {"type": "string"},
                },
                "avoid": {
                    "type": "array",
                    "description": "需要避免的表达类型、误判方向或不该注入的具体结论。",
                    "items": {"type": "string"},
                },
            },
        }
    properties["attach_pic"] = {
        "type": "array",
        "description": (
            "可选。随本次回复附加一张或多张上下文图片；仅在需要实际发图（如工具产出的图或明确需转发的图）时填写，省略表示不发图。"
            "每项二选一：使用 msg_id（及可选的 0-based index）指向聊天图片，或使用 media_index=tool_result:<call_id>:<item_index> 指向工具返回媒体；不要填入 URL 或文件路径。"
        ),
        "items": {
            "type": "object",
            "properties": {
                "msg_id": {
                    "type": "string",
                    "description": "图片所在的消息编号。",
                    "default": "",
                },
                "media_index": {
                    "type": "string",
                    "description": "工具返回媒体索引，例如 tool_result:call_x:1；与 msg_id 二选一。",
                    "default": "",
                },
                "index": {
                    "type": "integer",
                    "description": "同一消息中的图片序号，从 0 开始。",
                    "default": 0,
                },
            },
        },
        "default": [],
    }
    properties["attach_emoji"] = {
        "description": (
            "可选。在文字后发送一张表情包。优先使用结构化对象，例如 {\"emotion\": \"害羞\", \"content\": \"捂脸偷看\"} "
            "或 {\"msg_id\": \"...\", \"index\": 0}。包含画面要求时必须用对象拆开 emotion 与 content，不要把对象序列化成字符串。"
            "可引用上下文表情，或按情绪、画面内容匹配。省略表示不发送表情包。"
        ),
        "anyOf": [
            {
                "type": "object",
                "description": "只填一项就按该项匹配，两项都填就合并分数。",
                "properties": {
                    "emotion": {"type": "string", "minLength": 1, "description": "想表达的情绪或语气。"},
                    "content": {"type": "string", "minLength": 1, "description": "期望图中出现的人物、物体、动作或文字。"},
                },
                "minProperties": 1,
                "additionalProperties": False,
            },
            {"type": "string", "minLength": 1, "description": "纯文本情绪或意图，例如轻松地自嘲。不要把对象序列化成字符串。"},
            {
                "type": "object",
                "properties": {
                    "msg_id": {"type": "string", "minLength": 1, "description": "含表情包的上下文消息编号。"},
                    "index": {"type": "integer", "minimum": 0, "description": "该消息中第几张表情包，从 0 开始。"},
                },
                "required": ["msg_id"],
                "additionalProperties": False,
            },
        ],
    }
    if context is not None and context.is_group_chat is not None and get_scene(context.is_group_chat).allow_reply_at:
        properties["attach_at"] = {
            "type": "array",
            "description": "可选。随回复 at 一人或多人。字符串填写消息 ID；使用日程记录的平台用户 ID 时填写 user_id 对象。",
            "items": {"anyOf": [
                {"type": "string"},
                {"type": "object", "properties": {"user_id": {"type": "string", "minLength": 1}},
                 "required": ["user_id"], "additionalProperties": False},
            ]},
            "default": [],
        }

    if voice_schema := voice_attachment_schema(context.platform if context else None):
        properties["attach_voice"] = voice_schema
    extension_schema = build_reply_extensions_schema(context)
    if extension_schema is not None:
        properties["plugin_options"] = extension_schema

    return ToolSpec(
        name="reply",
        description="根据当前思考生成并发送可见回复；可以使用参数附加回复内容。",
        parameters_schema={
            "type": "object",
            "properties": properties,
            "required": ["chat_anlyze"],
        },
        provider_name="maisaka_builtin",
        provider_type="builtin",
    )


def _build_monitor_metadata(reply_result: ReplyGenerationResult, reply_id: str = "") -> Dict[str, object]:
    """从 reply 结果中提取统一监控详情。"""

    monitor_detail = reply_result.monitor_detail
    metadata: Dict[str, object] = {"reply_id": reply_id} if reply_id else {}
    metadata["reply_schedule"] = reply_result.metrics.extra.get("reply_schedule")
    supplement_detail = reply_result.metrics.extra.get("reply_supplement")
    if isinstance(supplement_detail, dict):
        metadata["reply_supplement"] = supplement_detail
        detail_copy = dict(monitor_detail) if isinstance(monitor_detail, dict) else {}
        detail_copy["reply_supplement"] = supplement_detail
        monitor_detail = detail_copy
    if isinstance(monitor_detail, dict):
        metadata["monitor_detail"] = monitor_detail
    return metadata


def _build_reply_failure(
    tool_ctx: BuiltinToolRuntimeContext,
    target_message_id: str,
    error_code: str,
    reason: str,
    metadata: Dict[str, Any],
    hook_abort: Optional[Dict[str, Any]] = None,
) -> ToolExecutionResult:
    """统一向 Planner 反馈回复失败类型；主动拦截同时携带来源和原因。"""
    content: Dict[str, Any] = {"msg_id": target_message_id, "error_code": error_code, "reason": reason}
    if hook_abort is not None:
        content["hook_abort"] = hook_abort
    if "send_results" in metadata:
        content["sent_message_ids"] = metadata["sent_message_ids"]
        content["send_results"] = metadata["send_results"]
    if hook_abort is not None:
        return build_hook_abort_tool_result("reply", hook_abort, structured_content=content, metadata=metadata)
    content["message"] = reason
    return tool_ctx.build_failure_result("reply", reason, structured_content=content, metadata=metadata)


def _build_send_result(
    *,
    index: int,
    segment: str,
    set_quote: bool,
    success: bool,
    message_id: str = "",
    post_delivery_errors: Tuple[str, ...] = (),
) -> dict[str, Any]:
    """构建分段回复的轻量发送结果。"""

    result: Dict[str, Any] = {
        "index": index,
        "segment": segment,
        "set_quote": set_quote,
        "success": success,
        "message_id": message_id,
    }
    if post_delivery_errors:
        result["post_delivery_errors"] = list(post_delivery_errors)
    return result


def _resolve_segment_reply_context(
    *,
    index: int,
    quote_previous: bool,
    set_quote: bool,
    target_message: Any,
    previous_sent_message: Any,
    first_reply_index: int = 0,
) -> tuple[bool, Any]:
    """确定当前分段是否引用，以及引用所使用的真实消息对象。"""

    if index == first_reply_index:
        return set_quote, target_message
    if quote_previous and previous_sent_message is not None:
        return True, previous_sent_message
    return False, target_message


async def _resolve_reply_quote(
    tool_ctx: BuiltinToolRuntimeContext,
    text: str,
    target_message: Optional[SessionMessage],
    bot_user_id: str,
) -> Tuple[bool, Optional[float]]:
    """群聊和私聊分别按固定公式及频率决定引用。"""
    if target_message is None:
        return False, 0.0
    stream = tool_ctx.runtime.chat_stream
    frequency = get_scene(stream.is_group_session).quote_frequency
    if frequency == "never" or stream.platform == CLI_PLATFORM_NAME:
        return False, 0.0
    return decide_quote(
        context=tool_ctx.runtime.get_reply_quote_context(target_message), bot_user_id=bot_user_id,
        text=text, frequency=frequency, is_group=stream.is_group_session,
    )


def _extract_guided_reply_text(message: SessionBackedMessage) -> str:
    """提取 bot 已发送 guided reply 的可见正文。"""

    plain_text = message.processed_plain_text.strip()
    _speaker, body = parse_speaker_content(plain_text)
    normalized_text = (body or plain_text).strip()
    if not normalized_text:
        normalized_text = build_visible_text_from_sequence(message.raw_message).strip()
    return " ".join(normalized_text.split())


def _find_recent_reply_to_target(
    chat_history: list[LLMContextMessage],
    target_message_id: str,
) -> str:
    """查找最近一次已经引用回复过目标消息的 bot 发言。"""

    normalized_target_message_id = target_message_id.strip()
    if not normalized_target_message_id:
        return ""

    for message in reversed(chat_history):
        if not isinstance(message, SessionBackedMessage):
            continue
        if message.source_kind != "guided_reply":
            continue
        quote_ids = extract_quote_ids_from_message_sequence(message.raw_message)
        if normalized_target_message_id not in quote_ids:
            continue
        reply_text = _extract_guided_reply_text(message)
        if reply_text:
            return reply_text
    return ""


def _with_duplicate_target_reply_reminder(
    reply_tool_args: dict[str, Any],
    previous_reply: str,
) -> dict[str, Any]:
    """把重复回复同一目标消息的提醒作为独立提示传给 replyer。"""

    normalized_previous_reply = " ".join(previous_reply.split()).strip()
    if not normalized_previous_reply:
        return reply_tool_args

    updated_args = dict(reply_tool_args)
    updated_args[_DUPLICATE_TARGET_REPLY_REMINDER_ARG] = _DUPLICATE_TARGET_REPLY_REMINDER_TEMPLATE.format(
        previous_reply=normalized_previous_reply
    )
    return updated_args


async def handle_tool(
    tool_ctx: BuiltinToolRuntimeContext,
    invocation: ToolInvocation,
    context: Optional[ToolExecutionContext] = None,
) -> ToolExecutionResult:
    """执行 reply 内置工具。"""

    del context
    invocation_arguments = dict(invocation.arguments)
    after_reply = invocation_arguments.get("after_reply", "wait")
    if after_reply not in ("continue", "wait"):
        return tool_ctx.build_failure_result("reply", "after_reply 必须为 continue 或 wait。")
    try:
        wait_seconds = resolve_wait_seconds(invocation_arguments, seconds_key="wait_seconds")
    except ValueError as exc:
        return tool_ctx.build_failure_result("reply", str(exc))
    if after_reply == "continue" and wait_seconds is not None:
        return tool_ctx.build_failure_result("reply", "after_reply=continue 时不能填写等待时间。")
    result = await execute_reply(tool_ctx, invocation_arguments, call_id=invocation.call_id)
    if result.success:
        # 控制由各自的 Planner 循环执行，避免 Focus 意外暂停单个成员的普通循环。
        result.metadata["after_reply"] = after_reply
        if after_reply == "wait":
            result.metadata["wait_seconds"] = wait_seconds
    return result


async def execute_reply(
    tool_ctx: BuiltinToolRuntimeContext,
    arguments: Dict[str, Any],
    *,
    call_id: str,
    target_message: Optional[SessionMessage] = None,
    supplement_runner: Optional[Callable[[], Awaitable["ReplySupplement"]]] = None,
    supplement_target_ids: Optional[AbstractSet[str]] = None,
) -> ToolExecutionResult:
    """持有本轮附件任务，失败或取消时回收，禁止任务越过本轮回复。"""
    stream = tool_ctx.runtime.chat_stream
    # 与发送链路使用同一身份解析；有歧义时在生成正文及补充内容前暴露错误。
    bot_user_id = await asyncio.to_thread(get_bot_account, stream.platform, stream.account_id)
    if not bot_user_id:
        return tool_ctx.build_failure_result("reply", "无法确定 Bot 发送账号，请为聊天流明确指定 account_id。")
    supplement_awaitable = supplement_runner() if supplement_runner is not None else None

    async def _await_supplement() -> "ReplySupplement":
        if supplement_awaitable is None:
            raise RuntimeError("补充回复任务缺失")
        return await supplement_awaitable

    task = asyncio.create_task(_await_supplement()) if supplement_awaitable is not None else None
    attachment_task: Optional[asyncio.Task[ResolvedReplyAttachments]] = None

    async def resolve_supplement() -> "ReplySupplement":
        if task is None:
            raise RuntimeError("补充回复任务缺失")
        return await asyncio.shield(task)

    def start_attachment_resolution(attachments: Dict[str, Any]) -> asyncio.Task[ResolvedReplyAttachments]:
        nonlocal attachment_task
        attachment_task = asyncio.create_task(tool_ctx.resolve_reply_attachments(attachments))
        return attachment_task

    try:
        return await _execute_reply(
            tool_ctx, arguments, call_id=call_id, bot_user_id=bot_user_id, target_message=target_message,
            supplement_runner=resolve_supplement if task is not None else None,
            supplement_target_ids=supplement_target_ids,
            start_attachment_resolution=start_attachment_resolution,
        )
    finally:
        tasks = [pending for pending in (task, attachment_task) if pending is not None]
        for pending in tasks:
            if not pending.done():
                pending.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if task is not None and not task.cancelled() and task.exception() is None:
            supplement_attachments = task.result().attachments
            if not supplement_attachments.done():
                supplement_attachments.cancel()
            await asyncio.gather(supplement_attachments, return_exceptions=True)


async def _execute_reply(
    tool_ctx: BuiltinToolRuntimeContext,
    arguments: Dict[str, Any],
    *,
    call_id: str,
    bot_user_id: str,
    start_attachment_resolution: Callable[[Dict[str, Any]], asyncio.Task[ResolvedReplyAttachments]],
    target_message: Optional[SessionMessage] = None,
    supplement_runner: Optional[Callable[[], Awaitable["ReplySupplement"]]] = None,
    supplement_target_ids: Optional[AbstractSet[str]] = None,
) -> ToolExecutionResult:
    """共用回复执行入口，保留附件、插件扩展、Hook 和发送统计。

    普通 Planner 直接调用；Focus 的 reply 工具经参数解包后调用同一入口。
    target_message 可传入请求前固定的真实消息，避免生成期间历史变化影响引用目标。
    正文与补充编排并行；Mai Replier 按实际模型等待补充器确定目标。
    """

    invocation_arguments = deepcopy(arguments)
    if type(invocation_arguments.get("attach_emoji")) is int and invocation_arguments["attach_emoji"] == 0:
        invocation_arguments.pop("attach_emoji")
    chat_anlyze_value = invocation_arguments.get("chat_anlyze")
    reply_intent_value = invocation_arguments.get("reply_intent")
    chat_anlyze = chat_anlyze_value.strip() if isinstance(chat_anlyze_value, str) else ""
    reply_intent = reply_intent_value.strip() if isinstance(reply_intent_value, str) else ""
    if not chat_anlyze and not reply_intent:
        return tool_ctx.build_failure_result(
            "reply",
            "reply 工具必须提供非空字符串 `chat_anlyze` 或 `reply_intent`，"
            "请精炼转述当前对话局面与查证到的关键事实，或给出本轮回复意图后重新调用。",
        )
    if chat_anlyze:
        invocation_arguments["chat_anlyze"] = chat_anlyze
    else:
        invocation_arguments.pop("chat_anlyze", None)
    if reply_intent:
        invocation_arguments["reply_intent"] = reply_intent
    else:
        invocation_arguments.pop("reply_intent", None)
    target_message_id = str(invocation_arguments.get("msg_id") or "").strip()
    if invocation_arguments.get("attach_at") and not config_module.global_config.chat.enable_reply_at:
        return tool_ctx.build_failure_result("reply", "回复时 @ 用户已关闭，不能使用 attach_at。")
    reply_tool_args = {
        key: value
        for key, value in invocation_arguments.items()
        if key not in _REPLY_TOOL_INTERNAL_ARGUMENTS
    }
    if not _use_expression_intent():
        reply_tool_args.pop("expression_intent", None)

    if target_message is not None:
        if target_message.message_id != target_message_id:
            raise ValueError("回复快照的消息 ID 与回复参数不一致")
    elif target_message_id:
        target_message = tool_ctx.runtime.find_source_message_by_id(target_message_id)
        if target_message is None:
            # 内部上下文可作为发言缘由，但不是可引用的真实聊天消息。
            if any(
                isinstance(message, InternalContextMessage) and message.message_id == target_message_id
                for message in tool_ctx.runtime._chat_history
            ):
                target_message_id = ""
            else:
                return tool_ctx.build_failure_result(
                    "reply",
                    f"未找到要回复的目标消息，msg_id={to_display_message_id(target_message_id)}",
                )
    invocation_arguments["msg_id"] = target_message_id

    context = ToolAvailabilityContext(
        session_id=tool_ctx.runtime.session_id, stream_id=tool_ctx.runtime.session_id,
        platform=tool_ctx.runtime.chat_stream.platform,
        is_group_chat=tool_ctx.runtime.chat_stream.is_group_session,
        group_id=tool_ctx.runtime.chat_stream.group_id or "",
        user_id=tool_ctx.runtime.chat_stream.user_id or "",
    )
    available_extensions = get_reply_extensions(context)
    dependencies: List[str] = []
    schedule: Dict[str, Any] = {"mode": "parallel", "dependencies": dependencies}
    # 条件式能力提示不依赖本轮参数，正文无需等待补充器选择插件。
    reply_tool_args["_plugin_reply_prompt"] = "\n\n".join(
        target.entry.generation_prompt for target in available_extensions.values()
        if supplement_runner is not None and target.entry.generation_prompt
    )
    supplement: Optional["ReplySupplement"] = None
    extension_execution = ReplyExtensionExecution(context=context, reply_message_id=target_message_id, call_id=call_id)
    preparation_metadata: Dict[str, Any] = {"reply_id": extension_execution.reply_id, "reply_schedule": schedule}

    async def collect_supplement() -> Optional[SessionMessage]:
        nonlocal supplement, target_message, target_message_id
        if supplement_runner is not None and "reply_supplement" not in preparation_metadata:
            try:
                supplement = await supplement_runner()
            except Exception as exc:
                logger.warning(
                    "%s 回复补充器执行失败，跳过补充附件并保留已生成回复正文: %s",
                    tool_ctx.runtime.log_prefix,
                    exc,
                    exc_info=True,
                )
                preparation_metadata["reply_supplement"] = {
                    "status": "failed", "error": str(exc), "failed_items": ["补充编排"],
                }
                return target_message
            if supplement.target_message is not None:
                target_message = supplement.target_message
                target_message_id = target_message.message_id
                invocation_arguments["msg_id"] = target_message_id
            invocation_arguments["plugin_options"] = supplement.plan.plugin_options
            if supplement.plan.attach_voice is not None:
                invocation_arguments["attach_voice"] = supplement.plan.attach_voice
            preparation_metadata["reply_supplement"] = {**supplement.metadata, "status": "completed"}
            extension_execution.reply_message_id = target_message_id
        return supplement.target_message if supplement is not None else target_message

    def record_attachment_failures(items: List[str]) -> None:
        if "reply_supplement" not in preparation_metadata:
            return
        detail = preparation_metadata["reply_supplement"]
        detail["status"] = "partial"
        detail.setdefault("failed_items", []).extend(items)

    async def resolve_reply_target() -> Optional[SessionMessage]:
        if "replyer:reply_target" not in dependencies:
            dependencies.append("replyer:reply_target")
        schedule["mode"] = "serial"
        return await collect_supplement()

    async def build_reply_history() -> List[LLMContextMessage]:
        # 并行生成正文时补充器还可能改选目标，同时保护初始目标和快照中的候选消息。
        if supplement_runner is not None and "reply_supplement" not in preparation_metadata:
            target_ids = None if supplement_target_ids is None else supplement_target_ids | {target_message_id}
        else:
            target_ids = {target_message_id}
        return await tool_ctx.runtime.build_reply_history(target_message_ids=target_ids)

    async def prepare_extensions() -> None:
        await extension_execution.prepare(invocation_arguments.get("plugin_options", {}))
        if extension_execution.targets:
            reply_tool_args["plugin_options"] = deepcopy(extension_execution.parameters)
            reply_tool_args["_reply_id"] = extension_execution.reply_id

    try:
        replyer = replyer_manager.get_replyer(
            chat_stream=tool_ctx.runtime.chat_stream,
            request_type="maisaka.replyer",
            replyer_type="maisaka",
        )
    except Exception:
        logger.exception(f"{tool_ctx.runtime.log_prefix} 获取回复生成器时发生异常: 目标消息编号={target_message_id}")
        return tool_ctx.build_failure_result(
            "reply",
            "获取 Maisaka 回复生成器时发生异常。",
            metadata=preparation_metadata,
        )

    if replyer is None:
        logger.error(f"{tool_ctx.runtime.log_prefix} 获取 Maisaka 回复生成器失败")
        return tool_ctx.build_failure_result(
            "reply",
            "Maisaka 回复生成器当前不可用。",
            metadata=preparation_metadata,
        )

    replyer_chat_history = list(tool_ctx.runtime._chat_history)
    # 并行编排的引用目标尚未确定，不能把请求快照的最后一条消息强制指定为正文回复对象。
    previous_target_reply = (
        _find_recent_reply_to_target(replyer_chat_history, target_message_id) if supplement_runner is None else ""
    )
    if previous_target_reply:
        reply_tool_args = _with_duplicate_target_reply_reminder(reply_tool_args, previous_target_reply)
    try:
        tool_ctx.runtime._update_stage_status("Replyer", "生成可见回复")
        if supplement_runner is None:
            # 原有 reply 工具先准备插件参数及正文要求，实验链路才等待并行编排。
            await prepare_extensions()
            reply_tool_args["_plugin_reply_prompt"] = extension_execution.extra_prompt
        resolved_attachments = None
        if supplement_runner is None and any(
            invocation_arguments.get(key) is not None for key in ("attach_at", "attach_pic", "attach_emoji")
        ):
            resolved_attachments = start_attachment_resolution(invocation_arguments)
        generation = replyer.generate_reply_with_context(
            reply_reason="",
            tool_call_id=call_id,
            stream_id=tool_ctx.runtime.session_id,
            reply_message=target_message if supplement_runner is None else None,
            resolve_reply_target=resolve_reply_target if supplement_runner is not None else None,
            chat_history=replyer_chat_history,
            reply_history_builder=build_reply_history,
            image_recognition_refresher=lambda history: (
                tool_ctx.runtime._reasoning_engine._refresh_chat_history_visual_placeholders(
                    chat_history=history,
                    wait_for_text_model=True,
                )
            ),
            reply_tool_args=reply_tool_args,
            sub_agent_runner=lambda system_prompt: _run_expression_selector(
                tool_ctx,
                system_prompt,
            ),
        )
        success, reply_result = await generation
        if supplement_runner is not None:
            await collect_supplement()
            await prepare_extensions()
            if extension_execution.extra_prompt:
                raise ValueError("平行补充器模式下请通过 generation_prompt 声明正文要求，prepare 不能在正文生成后追加要求")
            reply_result.metrics.extra["reply_schedule"] = schedule
            reply_result.metrics.extra["reply_supplement"] = preparation_metadata["reply_supplement"]
    except Exception as exc:
        logger.exception(
            f"{tool_ctx.runtime.log_prefix} 回复生成器执行异常: 目标消息编号={target_message_id} 异常={exc}"
        )
        return tool_ctx.build_failure_result(
            "reply",
            f"生成可见回复或补充内容时发生异常：{type(exc).__name__}: {exc}",
            metadata=preparation_metadata,
        )

    reply_text = reply_result.completion.response_text.strip() if success else ""

    if not reply_text:
        reply_result.monitor_detail = build_reply_monitor_detail(reply_result)
        reply_metadata = _build_monitor_metadata(reply_result, extension_execution.reply_id)
        logger.warning(
            f"{tool_ctx.runtime.log_prefix} 回复生成器返回空文本: "
            f"目标消息编号={target_message_id} 错误信息={reply_result.error_message!r}"
        )
        hook_abort = reply_result.error_details.get("hook_abort")
        return _build_reply_failure(
            tool_ctx, target_message_id, reply_result.error_code or "generation_failed",
            hook_abort["reason"] if hook_abort is not None else reply_result.error_message,
            reply_metadata, hook_abort,
        )

    if supplement is not None:
        reply_tool_args["reply_supplement"] = supplement.plan.model_dump()
        invocation_arguments["reply_supplement"] = supplement.plan.model_dump()

    try:
        reply_text, post_process_options = await _invoke_before_post_process_hook(
            tool_ctx,
            reply_text,
            target_message_id,
            reply_tool_args,
        )
    except HookAbortedError as exc:
        return build_hook_abort_tool_result(
            "reply", exc.to_dict(), structured_content={"msg_id": target_message_id},
            metadata=_build_monitor_metadata(reply_result, extension_execution.reply_id),
        )

    if not reply_text:
        reply_result.completion.response_text = ""
        reply_result.monitor_detail = build_reply_monitor_detail(reply_result)
        return _build_reply_failure(
            tool_ctx, target_message_id, "plugin_empty_response", "回复文本后处理前 Hook 将回复正文修改为空。",
            _build_monitor_metadata(reply_result, extension_execution.reply_id),
        )

    # 在正文进入断句 / 括号清理 / TTS 之前剥离整行匹配的表情包标签文本：
    # 下沉到发送层会因括号清理与断句改写而拦截不到，且标签会被语音朗读
    stripped_reply_text, stripped_label_lines = _strip_model_emoji_label_lines(reply_text)
    if stripped_label_lines:
        logger.info(
            f"{tool_ctx.runtime.log_prefix} 剥离模型自编的表情包标签文本 {stripped_label_lines} 行: "
            f"目标消息编号={target_message_id}"
        )
        reply_text = stripped_reply_text
    label_only_reply = not reply_text.strip()

    try:
        if label_only_reply:
            # 正文全部为模型自编的表情包标签：后处理与补充器的交错合并都
            # 要求非空正文，此处改为仅发送附件；@ 前缀并入首个附件消息
            resolved = (
                await resolved_attachments
                if resolved_attachments is not None
                else ResolvedReplyAttachments(mentions=[], images=[], emoji=None)
            )
            at_components: List[StandardMessageComponents] = list(resolved.mentions)
            media_components: List[StandardMessageComponents] = list(resolved.images)
            if resolved.emoji is not None:
                media_components.append(resolved.emoji)
            if supplement is not None:
                for component in await supplement.attachments:
                    if component is None:
                        continue
                    if isinstance(component, AtComponent):
                        at_components.append(component)
                    else:
                        media_components.append(cast(StandardMessageComponents, component))
                if supplement.attachment_failures:
                    record_attachment_failures(supplement.attachment_failures)
            if not media_components and not (
                supplement is not None and supplement.attachment_failures
            ):
                # 剥离后无正文也无可发送的媒体附件：直接返回剥离说明的成功回执
                reply_result.completion.response_text = ""
                reply_result.monitor_detail = build_reply_monitor_detail(reply_result)
                bot_name = config_module.global_config.bot.nickname.strip() or "MaiSaka"
                reply_metadata = _build_monitor_metadata(reply_result, extension_execution.reply_id)
                reply_metadata["sent_message_ids"] = []
                reply_metadata["send_results"] = []
                return tool_ctx.build_success_result(
                    "reply",
                    f'"{bot_name}"生成的回复正文均为模型自编的表情包标签，已剥离，未发送文本',
                    structured_content={
                        "msg_id": target_message_id,
                        "set_quote": False,
                        "reply_text": "",
                        "reply_segments": [],
                        "send_results": [],
                        "target_user_name": "",
                    },
                    metadata=reply_metadata,
                )
            reply_items = [
                PostProcessedReplyMessage(sequence=MessageSequence([component]))
                for component in media_components
            ]
            if at_components and reply_items:
                at_prefix: List[StandardMessageComponents] = []
                for at_component in at_components:
                    at_prefix.extend([at_component, TextComponent(" ")])
                reply_items[0].sequence.components = at_prefix + reply_items[0].sequence.components
        else:
            reply_items = await tool_ctx.post_process_reply_message_items_async(
                reply_text,
                resolved_attachments=resolved_attachments,
                skip_post_process=post_process_options["skip_post_process"],
                enable_splitter=post_process_options["enable_splitter"],
                enable_chinese_typo=post_process_options["enable_chinese_typo"],
            )
            if supplement is not None:
                reply_items = await supplement.compose(reply_items)
                if supplement.attachment_failures:
                    record_attachment_failures(supplement.attachment_failures)
    except Exception as exc:
        reply_result.completion.response_text = reply_text
        reply_result.monitor_detail = build_reply_monitor_detail(reply_result)
        reply_metadata = _build_monitor_metadata(reply_result, extension_execution.reply_id)
        logger.exception(f"{tool_ctx.runtime.log_prefix} 解析回复附件失败: {exc}")
        return tool_ctx.build_failure_result(
            "reply",
            f"解析回复附件失败：{exc}",
            metadata=reply_metadata,
        )
    if extension_execution.targets:
        try:
            # 序列化可能读取图片库和文件，放到线程中；整组消息只在发送前转换一次。
            serialized = await asyncio.to_thread(
                lambda: [
                    {
                        "segments": PluginMessageUtils._message_sequence_to_dict(item.sequence),
                        "quote_previous": item.quote_previous,
                    }
                    for item in reply_items
                ]
            )
            transformed = await extension_execution.transform(reply_text, serialized)
            reply_items = await asyncio.to_thread(
                lambda: [
                    PostProcessedReplyMessage(
                        sequence=PluginMessageUtils._message_sequence_from_dict(item["segments"]),
                        quote_previous=item["quote_previous"],
                    )
                    for item in transformed
                ]
            )
            extension_execution.ensure_active()
        except Exception as exc:
            logger.exception(f"{tool_ctx.runtime.log_prefix} 插件回复扩展处理失败: {exc}")
            return tool_ctx.build_failure_result(
                "reply", f"插件回复扩展处理失败：{exc}",
                metadata=_build_monitor_metadata(reply_result, extension_execution.reply_id),
            )
    voice_mode = invocation_arguments.get("attach_voice")
    if voice_mode is not None:
        try:
            schema = voice_attachment_schema(context.platform)
            if schema is None or voice_mode not in schema["enum"]:
                raise ValueError("当前回复不可使用指定的语音附件模式")
            reply_items = await attach_reply_voice(reply_items, reply_text, voice_mode)
        except Exception as exc:
            logger.exception(f"{tool_ctx.runtime.log_prefix} 生成语音附件失败: {exc}")
            if supplement is None:
                return tool_ctx.build_failure_result(
                    "reply", f"生成语音附件失败：{exc}",
                    metadata=_build_monitor_metadata(reply_result, extension_execution.reply_id),
                )
            record_attachment_failures(["语音附件"])
    reply_sequences = [item.sequence for item in reply_items]
    reply_segments = [build_visible_text_from_sequence(sequence) for sequence in reply_sequences]
    combined_reply_text = "".join(reply_segments)
    reply_result.completion.response_text = combined_reply_text
    reply_result.text_fragments = reply_segments
    reply_result.monitor_detail = build_reply_monitor_detail(reply_result)
    reply_metadata = _build_monitor_metadata(reply_result, extension_execution.reply_id)
    if extension_execution.targets:
        reply_metadata["reply_extensions"] = list(extension_execution.parameters)
    # 两条链路均按首段正文与当前聊天情境抽样一次；补充器只选择候选引用目标。
    first_reply_index, first_text = 0, ""
    for index, sequence in enumerate(reply_sequences):
        body = "".join(
            part.text if isinstance(part, TextComponent) else part.content
            for part in sequence.components if isinstance(part, (TextComponent, VoiceComponent))
        )
        if body.strip():
            first_reply_index, first_text = index, body
            break
    set_quote, quote_probability = await _resolve_reply_quote(tool_ctx, first_text, target_message, bot_user_id)
    if quote_probability is not None:
        reply_metadata["quote_probability"] = quote_probability
    sent_message_ids: list[str] = []
    send_results: list[dict[str, Any]] = []
    blocked_reason = ""
    partial_delivery = False

    def record_delivery_failure(batch: DeliveryBatch) -> None:
        nonlocal blocked_reason, partial_delivery
        if not batch.receipts:
            return
        # 任一路由部分送达都要保留，只有所有路由一致明确拒绝才能结束回合。
        partial_delivery = any(receipt.metadata.get("partial_delivery") is True for receipt in batch.receipts)
        reason = batch.receipts[0].metadata.get("failure_reason")
        if (
            isinstance(reason, str)
            and reason in _BLOCKED_DELIVERY_REASONS
            and all(receipt.metadata.get("failure_reason") == reason for receipt in batch.receipts)
        ):
            blocked_reason = reason

    index = 0
    segment = ""
    segment_set_quote = False
    # 逐段更新回执，后续发送抛错时也保留已经送达的消息，避免误判为完全未发送。
    reply_metadata["sent_message_ids"] = sent_message_ids
    reply_metadata["send_results"] = send_results
    try:
        primary_sent = False
        if tool_ctx.runtime.chat_stream.platform == CLI_PLATFORM_NAME:
            for index, segment in enumerate(reply_segments):
                render_cli_message(segment)
                segment_set_quote = set_quote if index == first_reply_index else False
                send_results.append(
                    _build_send_result(
                        index=index,
                        segment=segment,
                        set_quote=segment_set_quote,
                        success=True,
                    )
                )
            primary_sent = True
        else:
            previous_sent_message = None
            for index, reply_item in enumerate(reply_items):
                reply_sequence = reply_item.sequence
                segment = reply_segments[index]
                segment_set_quote, segment_reply_message = _resolve_segment_reply_context(
                    index=index,
                    quote_previous=reply_item.quote_previous and (
                        get_scene(tool_ctx.runtime.chat_stream.is_group_session).quote_frequency != "never"
                    ),
                    set_quote=set_quote,
                    target_message=target_message,
                    previous_sent_message=previous_sent_message,
                    first_reply_index=first_reply_index,
                )
                attachment_only = supplement is not None and not any(
                    isinstance(part, TextComponent) and part.text.strip()
                    or isinstance(part, VoiceComponent) and voice_mode != "with_text"
                    for part in reply_sequence.components
                )
                sent_message = await send_service._send_to_target_with_message(
                    message_sequence=reply_sequence,
                    stream_id=tool_ctx.runtime.session_id,
                    processed_plain_text=segment,
                    set_reply=segment_set_quote,
                    # 引用上一段只改变显示目标；所有分段仍回复原始入站消息，沿用其被动额度。
                    reply_message=target_message,
                    quote_message=segment_reply_message,
                    selected_expressions=reply_result.selected_expression_ids or None,
                    typing=index > 0,
                    sync_to_maisaka_history=True,
                    maisaka_source_kind="guided_reply",
                    raise_on_hook_abort=not attachment_only,
                    on_delivery_failure=record_delivery_failure,
                )
                if sent_message is None:
                    send_results.append(
                        _build_send_result(
                            index=index,
                            segment=segment,
                            set_quote=segment_set_quote,
                            success=False,
                        )
                    )
                    if attachment_only:
                        logger.warning(f"{tool_ctx.runtime.log_prefix} 回复附件发送失败: index={index}")
                        attachment_types = {"image": "图片", "emoji": "表情包", "voice": "语音附件", "at": "@"}
                        record_attachment_failures([
                            attachment_types[part.format_name] for part in reply_sequence.components
                            if part.format_name in attachment_types
                        ] or ["附件"])
                        if not blocked_reason:
                            continue
                    break
                if not attachment_only:
                    primary_sent = True
                sent_message_id = sent_message.message_id.strip()
                if sent_message_id:
                    sent_message_ids.append(sent_message_id)
                send_results.append(
                    _build_send_result(
                        index=index,
                        segment=segment,
                        set_quote=segment_set_quote,
                        success=True,
                        message_id=sent_message_id,
                        post_delivery_errors=sent_message.post_delivery_errors,
                    )
                )
                previous_sent_message = sent_message
    except HookAbortedError as exc:
        send_results.append(
            _build_send_result(index=index, segment=segment, set_quote=segment_set_quote, success=False)
        )
        return _build_reply_failure(
            tool_ctx, target_message_id, "plugin_aborted", exc.reason, reply_metadata, exc.to_dict(),
        )
    except Exception:
        logger.exception(f"{tool_ctx.runtime.log_prefix} 发送文字消息时发生异常，目标消息编号={target_message_id}")
        return tool_ctx.build_failure_result(
            "reply",
            "发送可见回复时发生异常。",
            metadata=reply_metadata,
        )

    # 部分送达时，监控只展示已发出的分段，send_results 仍保留每次投递的结果。
    delivered_segments = [receipt["segment"] for receipt in send_results if receipt["success"]]
    if delivered_segments and delivered_segments != reply_segments:
        reply_segments = delivered_segments
        combined_reply_text = "".join(reply_segments)
        reply_result.completion.response_text = combined_reply_text
        reply_result.text_fragments = reply_segments
        reply_result.monitor_detail = build_reply_monitor_detail(reply_result)
        reply_metadata.update(_build_monitor_metadata(reply_result, extension_execution.reply_id))

    # 前段正文已送达时，后续分段的明确拒绝仍需结束当前回合。
    if blocked_reason or not primary_sent:
        if label_only_reply and send_results and all(receipt["success"] for receipt in send_results):
            # 正文剥离为空且全部附件送达成功：不计为发送失败，落入成功回执；
            # 存在任何投递失败的分段时仍如实返回失败
            pass
        else:
            error_message = "可见回复生成成功，但发送失败。"
            content: Dict[str, Any] = {
                "msg_id": target_message_id,
                "set_quote": set_quote,
                "reply_segments": reply_segments,
                "send_results": send_results,
            }
            if blocked_reason:
                error_message, guidance = _BLOCKED_DELIVERY_REASONS[blocked_reason]
                reply_metadata["pause_execution"] = True
                content.update(error_code=blocked_reason, guidance=guidance)
            if partial_delivery or delivered_segments:
                content["partial_delivery"] = True
                reply_metadata["partial_delivery"] = True
                content["guidance"] = "已有部分内容送达，不要重复发送整条回复。"
            elif blocked_reason and target_message_id:
                reply_metadata["blocked_reply_target_id"] = target_message_id
            content["message"] = error_message
            return tool_ctx.build_failure_result(
                "reply",
                error_message,
                structured_content=content,
                metadata=reply_metadata,
            )

    bot_name = config_module.global_config.bot.nickname.strip() or "MaiSaka"
    if target_message is None or is_bot_self(
        tool_ctx.runtime.chat_stream.platform, target_message.message_info.user_info.user_id,
    ):
        # 无目标发言直接发送到会话；自身消息也只是引用锚点，不能把其作者当作实际收件人。
        target_user_name = ""
        reply_receipt = f'"{bot_name}"已生成并向当前会话发送了回复"{combined_reply_text}"'
    else:
        target_user_info = target_message.message_info.user_info
        target_user_name = target_user_info.user_cardname or target_user_info.user_nickname or target_user_info.user_id
        reply_receipt = f'"{bot_name}"已生成并向"{target_user_name}"发送了回复"{combined_reply_text}"'

    failed_items = preparation_metadata.get("reply_supplement", {}).get("failed_items", [])
    if failed_items:
        reply_receipt += f"。未发送的补充内容：{'、'.join(dict.fromkeys(failed_items))}。"

    if tool_ctx.runtime.chat_stream.platform == CLI_PLATFORM_NAME:
        tool_ctx.append_guided_reply_to_chat_history(combined_reply_text)
    return tool_ctx.build_success_result(
        "reply",
        reply_receipt,
        structured_content={
            "msg_id": target_message_id,
            "set_quote": set_quote,
            "reply_text": combined_reply_text,
            "reply_segments": reply_segments,
            "send_results": send_results,
            "target_user_name": target_user_name,
        },
        metadata=reply_metadata,
    )
