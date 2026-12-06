from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

import asyncio
import hashlib
import inspect
import json
import random
import re
import time
import traceback
import uuid

from openai import APITimeoutError
from rich.traceback import install

from src.common.logger import get_logger
from src.common.exceptions import OperationAbortedError
from src.common.data_models.llm_service_data_models import (
    LLMAudioTranscriptionResult,
    LLMEmbeddingResult,
    LLMResponseResult,
)
from src.config.config import config_manager
from src.config.model_configs import APIProvider, ModelInfo, TaskConfig
from src.llm_models.exceptions import (
    EmptyResponseException,
    LLMTaskTimeoutError,
    ModelAttemptFailed,
    NetworkConnectionError,
    ReqAbortException,
    RespNotOkException,
    RespParseException,
)
from src.llm_models.model_client.base_client import (
    APIResponse,
    AudioTranscriptionRequest,
    BaseClient,
    ClientRequest,
    EmbeddingRequest,
    GenerationAttempt,
    ImageEmbeddingRequest,
    RequestTraceContext,
    ResponseRequest,
    client_registry,
)
from src.llm_models.generation_diagnostics import sanitize_diagnostic_url
from src.llm_models.image_normalizer import normalize_context_images
from src.llm_models.request_snapshot import (
    attach_request_snapshot,
    format_request_snapshot_log_info,
    has_request_snapshot,
    mark_request_final_failure,
    mark_request_succeeded,
    save_failed_request_snapshot,
    serialize_client_request_snapshot,
    update_failed_request_attempt,
)
from src.llm_models.payload_content.context_item import ContextItem, ContextItemBuilder
from src.llm_models.payload_content.resp_format import RespFormat
from src.llm_models.payload_content.tool_option import (
    ToolDefinitionInput,
    ToolOption,
    normalize_tool_options,
)
from src.llm_models.utils import compress_messages, llm_usage_recorder
from src.services.model_task_usage_service import track_model_task_usage

from .text_tool_call import normalize_text_tool_response

install(extra_lines=3)

logger = get_logger("llm_models")

DATA_URI_LIMIT_PATTERN = re.compile(
    r"Exceeded limit on max bytes per data-uri item\s*:\s*(?P<limit>\d+)",
    re.IGNORECASE,
)
DATA_URI_RETRY_MARGIN_BYTES = 128 * 1024
MIN_COMPRESSED_IMAGE_TARGET_SIZE_BYTES = 512 * 1024
EMPTY_TASK_FALLBACKS = {
    "fast_model": "utils",
    "learner": "utils",
}
EMBEDDING_TASK_NAMES = {"embedding", "image_embedding"}
"""嵌入类任务：向量空间必须保持一致，因此忽略配置里的选择策略，始终按配置顺序取第一个可用模型"""


class RequestType(Enum):
    """请求类型枚举"""

    RESPONSE = "response"
    EMBEDDING = "embedding"
    IMAGE_EMBEDDING = "image_embedding"
    AUDIO = "audio"


@dataclass(slots=True)
class LLMExecutionResult:
    """单次模型执行结果。"""

    api_response: APIResponse
    model_info: ModelInfo
    request_started_at: datetime


class LLMOrchestrator:
    """LLM 编排调度器。"""

    def __init__(self, task_name: str, request_type: str = "", session_id: str = "") -> None:
        """初始化 LLM 请求调度器。

        Args:
            task_name: 任务配置名称，对应 `model_task_config` 下的字段名。
            request_type: 当前请求的业务类型标识。
            session_id: 当前请求归属的真实聊天流 ID；非聊天上下文为空。
        """
        self.task_name = task_name.strip()
        self.request_type = request_type
        self.session_id = str(session_id or "").strip()
        self.model_for_task = self._get_task_config_or_raise()
        self.model_usage: Dict[str, Tuple[int, int, int]] = {
            model: (0, 0, 0) for model in self.model_for_task.model_list
        }
        """模型使用量记录，用于进行负载均衡，对应为(total_tokens, penalty, usage_penalty)，惩罚值是为了能在某个模型请求不给力或正在被使用的时候进行调整"""
        self._explicit_model_usage: Dict[str, Tuple[int, int, int]] = {}
        """显式指定但不在任务 model_list 中的模型使用量；与 model_usage 分开存放，避免刷新时丢失且不参与自动选择"""

    def _resolve_effective_session_id(self, session_id: str = "") -> str:
        """解析本次请求用于统计归属的聊天流 ID。"""

        return str(session_id or self.session_id or "").strip()

    def _get_task_config_or_raise(self) -> TaskConfig:
        """获取当前任务名对应的最新任务配置。

        Returns:
            TaskConfig: 当前任务对应的最新任务配置对象。

        Raises:
            ValueError: 当任务名为空或对应配置不存在时抛出。
        """
        if not self.task_name:
            raise ValueError("任务配置名称不能为空")

        model_task_config = config_manager.get_model_config().model_task_config
        task_config = getattr(model_task_config, self.task_name, None)
        if not isinstance(task_config, TaskConfig):
            raise ValueError(f"未找到名为 '{self.task_name}' 的任务配置")
        effective_task_name = self.task_name
        # 按任务继用链解析，快速模型和学习模型留空时继用 utils。
        while not any(str(model_name).strip() for model_name in task_config.model_list):
            fallback_task_name = EMPTY_TASK_FALLBACKS.get(effective_task_name, "")
            if fallback_task_name:
                fallback_task_config = getattr(model_task_config, fallback_task_name, None)
                if isinstance(fallback_task_config, TaskConfig):
                    task_config = fallback_task_config
                    effective_task_name = fallback_task_name
                    continue
            if self.task_name == "image_embedding":
                raise ValueError("图片嵌入任务未配置模型，请在 image_embedding 中指定支持图片嵌入的模型")
            break
        return task_config

    def _refresh_task_config(self) -> TaskConfig:
        """刷新并同步任务配置缓存。

        Returns:
            TaskConfig: 刷新后的任务配置对象。
        """
        latest = self._get_task_config_or_raise()
        if latest is not self.model_for_task:
            self.model_for_task = latest
        if list(self.model_usage.keys()) != latest.model_list:
            # 不在新列表中的模型可能仍有进行中的请求，移入显式模型记录而不是丢弃
            merged_usage = {**self._explicit_model_usage, **self.model_usage}
            self.model_usage = {model: merged_usage.get(model, (0, 0, 0)) for model in latest.model_list}
            self._explicit_model_usage = {
                model: usage for model, usage in merged_usage.items() if model not in self.model_usage
            }
        return self.model_for_task

    def _adjust_model_usage(
        self,
        model_name: str,
        tokens_delta: int = 0,
        penalty_delta: int = 0,
        usage_penalty_delta: int = 0,
    ) -> None:
        """更新指定模型的使用量记录。"""
        usage_store = self.model_usage if model_name in self.model_usage else self._explicit_model_usage
        total_tokens, penalty, usage_penalty = usage_store[model_name]
        usage_store[model_name] = (
            total_tokens + tokens_delta,
            penalty + penalty_delta,
            usage_penalty + usage_penalty_delta,
        )

    @staticmethod
    def _can_retry_with_compressed_images(
        active_request: ClientRequest,
        original_response_request: ResponseRequest | None,
    ) -> bool:
        """判断当前请求是否还可以通过压缩图片进行一次兜底重试。"""
        return (
            isinstance(active_request, ResponseRequest)
            and bool(active_request.context_items)
            and original_response_request is not None
            and active_request.context_items == original_response_request.context_items
        )

    @staticmethod
    def _extract_data_uri_limit_bytes(error: RespNotOkException) -> int | None:
        """从兼容 OpenAI 的错误文本中提取 data URI 单项大小限制。"""
        candidate_messages = [error.message, str(error)]
        if error.__cause__ is not None:
            candidate_messages.append(str(error.__cause__))

        for candidate_message in candidate_messages:
            if not candidate_message:
                continue

            match = DATA_URI_LIMIT_PATTERN.search(candidate_message)
            if match is None:
                continue

            try:
                return int(match.group("limit"))
            except (TypeError, ValueError):
                return None

        return None

    @staticmethod
    def _build_data_uri_retry_target_size(limit_bytes: int) -> int:
        """根据上游返回的 data URI 上限，计算压缩重试的安全目标值。"""
        return max(
            MIN_COMPRESSED_IMAGE_TARGET_SIZE_BYTES,
            limit_bytes - DATA_URI_RETRY_MARGIN_BYTES,
        )

    def _schedule_llm_retry_event(
        self,
        *,
        model_name: str,
        attempt: int,
        max_attempts: int,
        reason: str,
        retry_interval: float,
    ) -> None:
        """异步广播模型重试进度；非聊天上下文没有 session_id 时跳过。"""

        session_id = self._resolve_effective_session_id()
        if not session_id:
            return

        try:
            from src.maisaka.monitor.events import emit_llm_retry

            asyncio.get_running_loop().create_task(
                emit_llm_retry(
                    session_id=session_id,
                    task_name=self.task_name,
                    request_type=self.request_type,
                    model_name=model_name,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    reason=reason,
                    retry_interval=retry_interval,
                )
            )
        except RuntimeError:
            return

    def _schedule_llm_error_event(
        self,
        *,
        model_name: str,
        message: str,
    ) -> None:
        """异步广播模型最终失败；非聊天上下文没有 session_id 时跳过。"""

        session_id = self._resolve_effective_session_id()
        if not session_id:
            return

        try:
            from src.maisaka.monitor.events import emit_llm_error

            asyncio.get_running_loop().create_task(
                emit_llm_error(
                    session_id=session_id,
                    task_name=self.task_name,
                    request_type=self.request_type,
                    model_name=model_name,
                    message=message,
                )
            )
        except RuntimeError:
            return

    @staticmethod
    def _build_generation_result(
        response: APIResponse,
        model_name: str,
    ) -> LLMResponseResult:
        """构建统一的文本响应结果。

        Args:
            response: 包含规范化输出 Items 的模型响应。
            model_name: 实际使用的模型名称。

        Returns:
            LLMResponseResult: 统一文本响应结果对象。
        """
        return LLMResponseResult(
            output_items=response.output_items,
            generation_trace=response.generation_trace,
            generation_attempts=response.generation_attempts,
            model_name=model_name,
            prompt_tokens=response.usage.prompt_tokens if response.usage is not None else 0,
            completion_tokens=response.usage.completion_tokens if response.usage is not None else 0,
            total_tokens=response.usage.total_tokens if response.usage is not None else 0,
            prompt_cache_hit_tokens=response.usage.prompt_cache_hit_tokens if response.usage is not None else 0,
            prompt_cache_miss_tokens=response.usage.prompt_cache_miss_tokens if response.usage is not None else 0,
            prompt_cache_reported=response.usage.prompt_cache_reported if response.usage is not None else False,
            provider_response=response.provider_response,
            wire_protocol=response.wire_protocol,
            request_wire_payload=response.request_wire_payload,
            request_snapshot=response.request_snapshot,
        )

    async def generate_response_for_image(
        self,
        prompt: str,
        image_base64: str,
        image_format: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        interrupt_flag: asyncio.Event | None = None,
        session_id: str = "",
        model_name: Optional[str] = None,
    ) -> LLMResponseResult:
        """为图像生成响应。

        Args:
            prompt: 文本提示词。
            image_base64: 图像的 Base64 编码字符串。
            image_format: 图像格式，例如 `png`、`jpeg`。
            temperature: 显式指定的温度参数。
            max_tokens: 显式指定的最大输出 token 数。
            interrupt_flag: 外部中断标记；被设置时会尽快终止请求。

        Returns:
            LLMResponseResult: 统一文本响应结果对象。
        """
        self._refresh_task_config()
        start_time = time.time()

        def context_factory(client: BaseClient) -> List[ContextItem]:
            item_builder = ContextItemBuilder()
            item_builder.add_text_content(prompt)
            item_builder.add_image_content(
                image_base64=image_base64, image_format=image_format, support_formats=client.get_support_image_formats()
            )
            return [item_builder.build()]

        execution_result = await self._execute_request(
            request_type=RequestType.RESPONSE,
            context_factory=context_factory,
            model_name=model_name,
            temperature=temperature,
            max_tokens=max_tokens,
            interrupt_flag=interrupt_flag,
            session_id=session_id,
        )
        response = execution_result.api_response
        model_info = execution_result.model_info
        time_cost = time.time() - start_time
        if usage := response.usage:
            await asyncio.to_thread(
                llm_usage_recorder.record_usage_to_database,
                request_started_at=execution_result.request_started_at,
                model_info=model_info,
                model_usage=usage,
                user_id="system",
                request_type=self.request_type,
                task_name=self.task_name,
                session_id=self._resolve_effective_session_id(session_id),
                time_cost=time_cost,
            )
        return self._build_generation_result(
            response,
            model_info.name,
        )

    async def generate_response_for_voice(
        self,
        voice_base64: str,
        *,
        session_id: str = "",
    ) -> LLMAudioTranscriptionResult:
        """为语音生成转录响应。

        Args:
            voice_base64: 语音的 Base64 编码字符串。

        Returns:
            LLMAudioTranscriptionResult: 语音转写结果对象。
        """
        self._refresh_task_config()
        execution_result = await self._execute_request(
            request_type=RequestType.AUDIO,
            audio_base64=voice_base64,
            session_id=session_id,
        )
        return LLMAudioTranscriptionResult(text=execution_result.api_response.content or None)

    async def generate_response_async(
        self,
        prompt: str,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        model_name: Optional[str] = None,
        tools: List[ToolDefinitionInput] | None = None,
        response_format: RespFormat | None = None,
        raise_when_empty: bool = True,
        interrupt_flag: asyncio.Event | None = None,
        session_id: str = "",
        force_stream_mode: bool = False,
    ) -> LLMResponseResult:
        """异步生成文本响应。

        Args:
            prompt: 提示词。
            temperature: 显式指定的温度参数。
            max_tokens: 显式指定的最大输出 token 数。
            tools: 原始工具定义列表。
            response_format: 响应格式约束。
            raise_when_empty: 保留字段，当前版本暂未单独使用。
            interrupt_flag: 外部中断标记；被设置时会尽快终止请求。
            force_stream_mode: 仅为当前请求强制流式，不修改共享模型配置。

        Returns:
            LLMResponseResult: 统一文本响应结果对象。
        """
        del raise_when_empty
        self._refresh_task_config()
        start_time = time.time()

        def context_factory(client: BaseClient) -> List[ContextItem]:
            item_builder = ContextItemBuilder()
            item_builder.add_text_content(prompt)
            return [item_builder.build()]

        tool_built = self._build_tool_options(tools)

        execution_result = await self._execute_request(
            request_type=RequestType.RESPONSE,
            context_factory=context_factory,
            temperature=temperature,
            max_tokens=max_tokens,
            model_name=model_name,
            tool_options=tool_built,
            response_format=response_format,
            interrupt_flag=interrupt_flag,
            force_stream_mode=force_stream_mode,
            session_id=session_id,
        )
        response = execution_result.api_response
        model_info = execution_result.model_info

        logger.debug(f"LLM请求总耗时: {time.time() - start_time}")

        if usage := response.usage:
            await asyncio.to_thread(
                llm_usage_recorder.record_usage_to_database,
                request_started_at=execution_result.request_started_at,
                model_info=model_info,
                model_usage=usage,
                user_id="system",
                request_type=self.request_type,
                task_name=self.task_name,
                session_id=self._resolve_effective_session_id(session_id),
                time_cost=time.time() - start_time,
            )
        return self._build_generation_result(
            response,
            model_info.name,
        )

    async def generate_response_with_context_async(
        self,
        context_factory: Callable[..., List[ContextItem] | Awaitable[List[ContextItem]]],
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        model_name: Optional[str] = None,
        tools: List[ToolDefinitionInput] | None = None,
        response_format: RespFormat | None = None,
        raise_when_empty: bool = True,
        interrupt_flag: asyncio.Event | None = None,
        session_id: str = "",
        force_stream_mode: bool = False,
    ) -> LLMResponseResult:
        """基于外部消息工厂异步生成响应。

        Args:
            context_factory: Context Item 工厂，会根据客户端能力构建上下文。
            temperature: 显式指定的温度参数。
            max_tokens: 显式指定的最大输出 token 数。
            tools: 原始工具定义列表。
            response_format: 响应格式约束。
            raise_when_empty: 保留字段，当前版本暂未单独使用。
            interrupt_flag: 外部中断标记；被设置时会尽快终止请求。
            force_stream_mode: 仅为当前请求强制流式，不修改共享模型配置。

        Returns:
            LLMResponseResult: 统一文本响应结果对象。
        """
        del raise_when_empty
        self._refresh_task_config()
        start_time = time.time()

        tool_built = self._build_tool_options(tools)

        execution_result = await self._execute_request(
            request_type=RequestType.RESPONSE,
            context_factory=context_factory,
            temperature=temperature,
            max_tokens=max_tokens,
            model_name=model_name,
            tool_options=tool_built,
            response_format=response_format,
            interrupt_flag=interrupt_flag,
            force_stream_mode=force_stream_mode,
            session_id=session_id,
        )
        response = execution_result.api_response
        model_info = execution_result.model_info

        time_cost = time.time() - start_time
        logger.debug(f"LLM请求总耗时: {time_cost}")

        if usage := response.usage:
            await asyncio.to_thread(
                llm_usage_recorder.record_usage_to_database,
                request_started_at=execution_result.request_started_at,
                model_info=model_info,
                model_usage=usage,
                user_id="system",
                request_type=self.request_type,
                task_name=self.task_name,
                session_id=self._resolve_effective_session_id(session_id),
                time_cost=time_cost,
            )
        return self._build_generation_result(
            response,
            model_info.name,
        )

    async def generate_response_from_snapshot_async(self, snapshot: ResponseRequest) -> LLMResponseResult:
        """固定实际模型与输入执行派生请求，保留统一重试、超时和用量统计。"""
        self._refresh_task_config()
        request = await asyncio.to_thread(snapshot.detached_snapshot)
        request.trace_context = RequestTraceContext(
            task_name=self.task_name, request_type=self.request_type, session_id=self.session_id,
        )
        request.logical_turn_id = uuid.uuid4().hex
        model_info = request.model_info
        api_provider = TempMethodsLLMUtils.get_provider_by_name(model_info.api_provider)
        client = await client_registry.get_client_class_instance_async(api_provider)
        started = time.time()
        response = await self._attempt_request_on_model_with_timeout(api_provider, client, request, model_info.name)
        if response.usage is not None:
            await asyncio.to_thread(
                llm_usage_recorder.record_usage_to_database,
                request_started_at=datetime.fromtimestamp(request.trace_context.current_attempt_started_at),
                model_info=model_info, model_usage=response.usage, user_id="system",
                request_type=self.request_type, task_name=self.task_name, session_id=self.session_id,
                time_cost=time.time() - started,
            )
        return self._build_generation_result(response, model_info.name)

    async def get_embedding(self, embedding_input: str, *, session_id: str = "") -> LLMEmbeddingResult:
        """获取嵌入向量。

        Args:
            embedding_input: 待编码的文本。

        Returns:
            LLMEmbeddingResult: 向量生成结果对象。
        """
        self._refresh_task_config()
        start_time = time.time()
        execution_result = await self._execute_request(
            request_type=RequestType.EMBEDDING,
            embedding_input=embedding_input,
            session_id=session_id,
        )
        response = execution_result.api_response
        model_info = execution_result.model_info
        embedding = response.embedding
        if usage := response.usage:
            await asyncio.to_thread(
                llm_usage_recorder.record_usage_to_database,
                request_started_at=execution_result.request_started_at,
                model_info=model_info,
                model_usage=usage,
                user_id="system",
                request_type=self.request_type,
                task_name=self.task_name,
                session_id=self._resolve_effective_session_id(session_id),
                time_cost=max(0.0, time.time() - start_time - response.rate_limit_wait_seconds),
            )
        if not embedding:
            raise RuntimeError("获取embedding失败")
        return LLMEmbeddingResult(
            embedding=embedding,
            model_name=model_info.name,
            model_identifier=model_info.model_identifier,
            api_provider=model_info.api_provider,
        )

    async def get_image_embedding(
        self,
        image_bytes: bytes,
        *,
        mime_type: str,
        preprocess_version: str,
        session_id: str = "",
    ) -> LLMEmbeddingResult:
        """通过专用图片协议生成嵌入向量。"""

        self._refresh_task_config()
        start_time = time.time()
        execution_result = await self._execute_request(
            request_type=RequestType.IMAGE_EMBEDDING,
            image_bytes=bytes(image_bytes),
            image_mime_type=mime_type,
            image_preprocess_version=preprocess_version,
            session_id=session_id,
        )
        response = execution_result.api_response
        model_info = execution_result.model_info
        if not response.embedding:
            raise RuntimeError("图片嵌入模型没有返回向量")
        if usage := response.usage:
            await asyncio.to_thread(
                llm_usage_recorder.record_usage_to_database,
                request_started_at=execution_result.request_started_at,
                model_info=model_info,
                model_usage=usage,
                user_id="system",
                request_type=self.request_type,
                task_name=self.task_name,
                session_id=self._resolve_effective_session_id(session_id),
                time_cost=time.time() - start_time,
            )
        # 原生图片嵌入协议分支由客户端提供精确指纹；其余场景沿用默认算法，
        # 避免旧模板/插件路径的既有图片索引失效
        protocol_hash = response.request_protocol_hash
        if not protocol_hash:
            protocol_hash = hashlib.sha256(
                json.dumps(
                    {
                        "input": model_info.extra_params.get("image_embedding_input", "{data_uri}"),
                        "body": model_info.extra_params.get("image_embedding_body"),
                        "task": model_info.extra_params.get("task"),
                        "dimensions": model_info.extra_params.get("dimensions"),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        return LLMEmbeddingResult(
            embedding=response.embedding,
            model_name=model_info.name,
            model_identifier=model_info.model_identifier,
            api_provider=model_info.api_provider,
            request_protocol_hash=protocol_hash,
        )

    def _resolve_effective_temperature(
        self,
        model_info: ModelInfo,
        temperature: Optional[float],
    ) -> Optional[float]:
        """解析响应请求最终使用的温度参数。

        Args:
            model_info: 当前模型信息。
            temperature: 调用方显式传入的温度。

        Returns:
            Optional[float]: 最终生效的温度参数。
        """
        if not model_info.send_temperature:
            return None
        if temperature is not None:
            return temperature
        if model_info.temperature is not None:
            return model_info.temperature
        if "temperature" in model_info.extra_params:
            return model_info.extra_params["temperature"]
        return self.model_for_task.temperature

    def _resolve_effective_max_tokens(
        self,
        model_info: ModelInfo,
        max_tokens: Optional[int],
    ) -> Optional[int]:
        """解析响应请求最终使用的最大输出 token 数。

        Args:
            model_info: 当前模型信息。
            max_tokens: 调用方显式传入的最大 token 数。

        Returns:
            Optional[int]: 最终生效的最大 token 数。
        """
        if max_tokens is not None:
            return max_tokens
        if model_info.max_tokens is not None:
            return model_info.max_tokens
        if "max_tokens" in model_info.extra_params:
            return model_info.extra_params["max_tokens"]
        return self.model_for_task.max_tokens

    def _build_response_request(
        self,
        model_info: ModelInfo,
        context_items: List[ContextItem],
        tool_options: List[ToolOption] | None,
        response_format: RespFormat | None,
        stream_response_handler: Optional[Callable[..., Any]],
        async_response_parser: Optional[Callable[..., Any]],
        interrupt_flag: asyncio.Event | None,
        temperature: Optional[float],
        max_tokens: Optional[int],
        trace_context: RequestTraceContext,
    ) -> ResponseRequest:
        """构建统一响应请求对象。

        Args:
            model_info: 当前模型信息。
            context_items: 请求 Context Items。
            tool_options: 工具定义列表。
            response_format: 输出格式定义。
            stream_response_handler: 流式响应处理函数。
            async_response_parser: 非流式响应解析函数。
            interrupt_flag: 外部中断标记。
            temperature: 调用方显式传入的温度。
            max_tokens: 调用方显式传入的最大 token 数。

        Returns:
            ResponseRequest: 统一响应请求对象。
        """
        return ResponseRequest(
            model_info=model_info,
            context_items=list(context_items),
            tool_options=None if tool_options is None else list(tool_options),
            max_tokens=self._resolve_effective_max_tokens(model_info, max_tokens),
            temperature=self._resolve_effective_temperature(model_info, temperature),
            response_format=response_format,
            stream_response_handler=stream_response_handler,
            async_response_parser=async_response_parser,
            interrupt_flag=interrupt_flag,
            extra_params=dict(model_info.extra_params),
            trace_context=trace_context,
        )

    @staticmethod
    def _build_embedding_request(
        model_info: ModelInfo,
        embedding_input: str,
        trace_context: RequestTraceContext,
    ) -> EmbeddingRequest:
        """构建统一嵌入请求对象。

        Args:
            model_info: 当前模型信息。
            embedding_input: 嵌入输入文本。

        Returns:
            EmbeddingRequest: 统一嵌入请求对象。
        """
        return EmbeddingRequest(
            model_info=model_info,
            embedding_input=embedding_input,
            extra_params=dict(model_info.extra_params),
            trace_context=trace_context,
        )

    @staticmethod
    def _build_audio_transcription_request(
        model_info: ModelInfo,
        audio_base64: str,
        trace_context: RequestTraceContext,
        max_tokens: Optional[int] = None,
    ) -> AudioTranscriptionRequest:
        """构建统一音频转录请求对象。

        Args:
            model_info: 当前模型信息。
            audio_base64: Base64 编码的音频数据。
            max_tokens: 调用方显式传入的最大 token 数。

        Returns:
            AudioTranscriptionRequest: 统一音频转录请求对象。
        """
        return AudioTranscriptionRequest(
            model_info=model_info,
            audio_base64=audio_base64,
            max_tokens=max_tokens,
            extra_params=dict(model_info.extra_params),
            trace_context=trace_context,
        )

    @staticmethod
    def _build_image_embedding_request(
        model_info: ModelInfo,
        image_bytes: bytes,
        mime_type: str,
        preprocess_version: str,
        trace_context: RequestTraceContext,
    ) -> ImageEmbeddingRequest:
        """构建只在进程内携带原始图片的嵌入请求。"""

        return ImageEmbeddingRequest(
            model_info=model_info,
            image_bytes=image_bytes,
            mime_type=mime_type,
            preprocess_version=preprocess_version,
            extra_params=dict(model_info.extra_params),
            trace_context=trace_context,
        )

    def _build_client_request(
        self,
        request_type: RequestType,
        model_info: ModelInfo,
        context_items: List[ContextItem],
        tool_options: List[ToolOption] | None,
        response_format: RespFormat | None,
        stream_response_handler: Optional[Callable[..., Any]],
        async_response_parser: Optional[Callable[..., Any]],
        interrupt_flag: asyncio.Event | None,
        temperature: Optional[float],
        max_tokens: Optional[int],
        embedding_input: str | None,
        image_bytes: bytes | None,
        image_mime_type: str | None,
        image_preprocess_version: str | None,
        audio_base64: str | None,
        trace_context: RequestTraceContext,
    ) -> ClientRequest:
        """按请求类型构建统一客户端请求对象。

        Args:
            request_type: 请求类型。
            model_info: 当前模型信息。
            context_items: 请求 Context Items。
            tool_options: 工具定义列表。
            response_format: 响应格式定义。
            stream_response_handler: 流式响应处理函数。
            async_response_parser: 非流式响应解析函数。
            interrupt_flag: 外部中断标记。
            temperature: 调用方显式传入的温度。
            max_tokens: 调用方显式传入的最大 token 数。
            embedding_input: 嵌入输入文本。
            audio_base64: Base64 编码的音频数据。

        Returns:
            ClientRequest: 对应请求类型的统一请求对象。

        Raises:
            ValueError: 请求类型未知或缺少必需字段时抛出。
        """
        if request_type == RequestType.RESPONSE:
            return self._build_response_request(
                model_info=model_info,
                context_items=context_items,
                tool_options=tool_options,
                response_format=response_format,
                stream_response_handler=stream_response_handler,
                async_response_parser=async_response_parser,
                interrupt_flag=interrupt_flag,
                temperature=temperature,
                max_tokens=max_tokens,
                trace_context=trace_context,
            )
        if request_type == RequestType.EMBEDDING:
            if embedding_input is None:
                raise ValueError("嵌入输入不能为空")
            return self._build_embedding_request(
                model_info=model_info,
                embedding_input=embedding_input,
                trace_context=trace_context,
            )
        if request_type == RequestType.IMAGE_EMBEDDING:
            if image_bytes is None or not image_mime_type or not image_preprocess_version:
                raise ValueError("图片嵌入请求缺少图片、MIME 类型或预处理版本")
            return self._build_image_embedding_request(
                model_info=model_info,
                image_bytes=image_bytes,
                mime_type=image_mime_type,
                preprocess_version=image_preprocess_version,
                trace_context=trace_context,
            )
        if request_type == RequestType.AUDIO:
            if audio_base64 is None:
                raise ValueError("音频 Base64 不能为空")
            return self._build_audio_transcription_request(
                model_info=model_info,
                audio_base64=audio_base64,
                trace_context=trace_context,
                max_tokens=max_tokens,
            )
        raise ValueError(f"不支持的请求类型: {request_type}")

    async def _select_model(
        self,
        exclude_models: Optional[Set[str]] = None,
        model_name: Optional[str] = None,
    ) -> Tuple[ModelInfo, APIProvider, BaseClient]:
        """根据策略选择一个可用模型。

        Args:
            exclude_models: 本次请求中需要排除的模型名称集合。

        Returns:
            Tuple[ModelInfo, APIProvider, BaseClient]: 选中的模型、提供商与客户端实例。
        """
        self._refresh_task_config()
        available_models = {
            model: scores
            for model, scores in self.model_usage.items()
            if not exclude_models or model not in exclude_models
        }
        requested_model_name = str(model_name or "").strip()
        if requested_model_name:
            if exclude_models and requested_model_name in exclude_models:
                raise RuntimeError(f"指定模型 '{requested_model_name}' 已在本次请求中尝试失败")
            TempMethodsLLMUtils.get_model_info_by_name(requested_model_name)
            if requested_model_name in self.model_usage:
                requested_usage = self.model_usage[requested_model_name]
            else:
                requested_usage = self._explicit_model_usage.setdefault(requested_model_name, (0, 0, 0))
            available_models = {requested_model_name: requested_usage}

        if not available_models:
            raise RuntimeError("没有可用的模型可供选择。所有模型均已尝试失败。")

        if self.task_name in EMBEDDING_TASK_NAMES:
            # 嵌入模型的向量空间必须保持一致，多模型间随机或均衡切换会污染向量库，
            # 因此这里忽略配置的选择策略，强行按配置顺序优先选择。
            strategy = "sequential"
        else:
            strategy = self.model_for_task.selection_strategy.strip().lower()

        if requested_model_name:
            selected_model_name = requested_model_name
        elif strategy == "random":
            # 随机选择策略
            selected_model_name = random.choice(list(available_models.keys()))
        elif strategy == "sequential":
            # 顺序优先策略：按照配置顺序选择第一个尚未失败的模型。
            selected_model_name = next(
                model_name for model_name in self.model_for_task.model_list if model_name in available_models
            )
        elif strategy == "balance":
            # 负载均衡策略：根据总tokens和惩罚值选择
            selected_model_name = min(
                available_models,
                key=lambda k: available_models[k][0] + available_models[k][1] * 300 + available_models[k][2] * 1000,
            )
        else:
            # 默认使用负载均衡策略
            logger.warning(f"未知的选择策略 '{strategy}'，使用默认的负载均衡策略")
            selected_model_name = min(
                available_models,
                key=lambda k: available_models[k][0] + available_models[k][1] * 300 + available_models[k][2] * 1000,
            )

        model_info = TempMethodsLLMUtils.get_model_info_by_name(selected_model_name)
        api_provider = TempMethodsLLMUtils.get_provider_by_name(model_info.api_provider)
        # 初始化现在会让出循环，先占用名额，避免冷启动的并发请求全部选中同一模型。
        self._adjust_model_usage(model_info.name, usage_penalty_delta=1)
        try:
            client = await client_registry.get_client_class_instance_async(api_provider)
        except BaseException:
            # 初始化失败或请求取消时，尚未发送请求，必须归还模型选择名额。
            self._adjust_model_usage(model_info.name, usage_penalty_delta=-1)
            raise
        logger.debug(f"选择请求模型: {model_info.name} (策略: {strategy})")
        return model_info, api_provider, client

    def _record_success_generation_attempt(
        self,
        *,
        api_provider: APIProvider,
        request: ClientRequest,
        response: APIResponse,
    ) -> None:
        """记录一次实际成功的 Provider 调用。"""

        trace_context = request.trace_context
        if trace_context is None:
            return
        started_timestamp = trace_context.current_attempt_started_at or time.time()
        operation = {
            ResponseRequest: "response",
            EmbeddingRequest: "embedding",
            ImageEmbeddingRequest: "image_embedding",
            AudioTranscriptionRequest: "audio_transcription",
        }[type(request)]
        attempt_number = trace_context.attempt or len(trace_context.generation_attempts) + 1
        attempt = GenerationAttempt(
            attempt_id=f"{trace_context.request_id}:{attempt_number}",
            workflow_purpose=trace_context.request_type or trace_context.task_name,
            workflow_attempt=1,
            provider_attempt=attempt_number,
            model_attempt=trace_context.model_attempt or 1,
            status="succeeded",
            started_at=datetime.fromtimestamp(started_timestamp).isoformat(timespec="milliseconds"),
            duration_ms=round(max(0.0, time.time() - started_timestamp) * 1000, 2),
            provider=api_provider.name,
            endpoint=sanitize_diagnostic_url(api_provider.base_url),
            model=request.model_info.model_identifier,
            client_type=api_provider.client_type,
            operation=operation,
            wire_protocol=response.wire_protocol or api_provider.client_type,
        )
        trace_context.generation_attempts.append(attempt)
        response.generation_attempts = tuple(trace_context.generation_attempts)

    async def _attempt_request_on_model(
        self,
        api_provider: APIProvider,
        client: BaseClient,
        request: ClientRequest,
        retry_limit: Optional[int] = None,
    ) -> APIResponse:
        """在单个模型上执行请求，并处理重试逻辑。

        Args:
            api_provider: 当前请求对应的 API 提供商配置。
            client: 已初始化的客户端实例。
            request: 统一客户端请求对象。
            retry_limit: 显式指定的重试次数；未指定时使用 Provider 配置。

        Returns:
            APIResponse: 统一响应对象。

        Raises:
            ModelAttemptFailed: 当当前模型重试耗尽或遇到硬错误时抛出。
        """
        retry_remain = retry_limit if retry_limit is not None else api_provider.max_retry
        retry_remain = max(1, retry_remain)
        max_attempts = retry_remain
        model_info = request.model_info
        original_response_request = request if isinstance(request, ResponseRequest) else None
        active_request: ClientRequest = request
        if isinstance(active_request, EmbeddingRequest):
            active_request.retry_handled_externally = True

        async def ensure_attempt_snapshot(error: Exception) -> None:
            """确保内置或插件 Provider 的每次失败都有统一快照记录。"""

            if has_request_snapshot(error):
                return
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=api_provider,
                client_type=api_provider.client_type,
                error=error,
                internal_request=serialize_client_request_snapshot(active_request),
                model_info=model_info,
                operation="client.request",
                provider_request={},
                trace_context=active_request.trace_context,
            )
            attach_request_snapshot(error, snapshot_path)

        while retry_remain > 0:
            if active_request.trace_context is not None:
                active_request.trace_context.attempt += 1
                active_request.trace_context.model_attempt += 1
                active_request.trace_context.current_attempt_started_at = time.time()
            try:
                async with track_model_task_usage(
                    self.task_name, model_info.name, model_info.model_identifier, api_provider.name,
                ):
                    if isinstance(active_request, ResponseRequest):
                        response = await client.get_response(active_request)
                        await asyncio.to_thread(normalize_text_tool_response, response, active_request)
                    elif isinstance(active_request, EmbeddingRequest):
                        response = await client.get_embedding(active_request)
                    elif isinstance(active_request, ImageEmbeddingRequest):
                        response = await client.get_image_embedding(active_request)
                    else:
                        response = await client.get_audio_transcriptions(active_request)
                self._record_success_generation_attempt(
                    api_provider=api_provider,
                    request=active_request,
                    response=response,
                )
                if active_request.trace_context is not None and active_request.trace_context.snapshot_path:
                    await asyncio.to_thread(mark_request_succeeded, active_request, response)
                if isinstance(active_request, ResponseRequest) and self.request_type in {
                    "maisaka.planner", "maisaka.context_compaction",
                }:
                    # 包括图片重试后的实际输入；禁止用初始请求冒充最终成功请求。
                    response.request_snapshot = await asyncio.to_thread(active_request.detached_snapshot)
                return response
            except EmptyResponseException as e:
                await ensure_attempt_snapshot(e)
                # 空回复：通常为临时问题，单独记录并重试
                original_error_info = self._get_original_error_info(e)
                retry_remain -= 1
                task_display = self.request_type or "未知任务"
                if retry_remain <= 0:
                    logger.error(
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 在多次出现空回复后仍然失败。{original_error_info}"
                    )
                    raise ModelAttemptFailed(f"模型 '{model_info.name}' 重试耗尽", original_exception=e) from e

                logger.warning(
                    f"任务 '{task_display}' 的模型 '{model_info.name}' 返回空回复(可重试){original_error_info}。剩余重试次数: {retry_remain}"
                )
                self._schedule_llm_retry_event(
                    model_name=model_info.name,
                    attempt=max_attempts - retry_remain + 1,
                    max_attempts=max_attempts,
                    reason="模型返回空回复",
                    retry_interval=api_provider.retry_interval,
                )
                await asyncio.to_thread(update_failed_request_attempt, e, status="retrying", retry_interval=api_provider.retry_interval)
                await asyncio.sleep(api_provider.retry_interval)

            except NetworkConnectionError as e:
                await ensure_attempt_snapshot(e)
                # 网络错误：单独记录并重试
                # 尝试从链式异常中获取原始错误信息以诊断具体原因
                original_error_info = self._get_original_error_info(e)

                retry_remain -= 1
                task_display = self.request_type or "未知任务"
                if isinstance(e.__cause__, APITimeoutError):
                    replay_command = getattr(e, "request_snapshot_replay_command", "")
                    timeout_log = (
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 遇到错误: 网络连接超时\n"
                        f"  底层异常: {type(e.__cause__).__name__} | {e.__cause__} | "
                        f"最大超时时间：{api_provider.timeout}s | 重试次数: {max_attempts - retry_remain - 1} | "
                        f"剩余重试次数: {retry_remain}"
                    )
                    if replay_command:
                        timeout_log += f"\n  调用完整信息: {replay_command}"
                    timeout_log += (
                        "\n  如此类型错误过多，请尝试调整模型配置中对应 API Provider 的 timeout 值"
                        "\n  其他可能原因: 网络波动、DNS 故障、连接超时、防火墙限制或代理问题"
                    )
                    if retry_remain <= 0:
                        logger.error(timeout_log)
                        raise ModelAttemptFailed(f"模型 '{model_info.name}' 重试耗尽", original_exception=e) from e
                    logger.warning(timeout_log)
                else:
                    if retry_remain <= 0:
                        logger.error(
                            f"任务 '{task_display}' 的模型 '{model_info.name}' 在网络错误重试用尽后仍然失败。{original_error_info}"
                        )
                        raise ModelAttemptFailed(f"模型 '{model_info.name}' 重试耗尽", original_exception=e) from e

                    logger.warning(
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 遇到网络错误(可重试): {str(e)}{original_error_info}\n"
                        f"  常见原因: 如请求的API正常但APITimeoutError类型错误过多，请尝试调整模型配置中对应API Provider的timeout值\n"
                        f"  其它可能原因: 网络波动、DNS 故障、连接超时、防火墙限制或代理问题\n"
                        f"  剩余重试次数: {retry_remain}"
                    )
                self._schedule_llm_retry_event(
                    model_name=model_info.name,
                    attempt=max_attempts - retry_remain + 1,
                    max_attempts=max_attempts,
                    reason="网络错误",
                    retry_interval=api_provider.retry_interval,
                )
                await asyncio.to_thread(update_failed_request_attempt, e, status="retrying", retry_interval=api_provider.retry_interval)
                await asyncio.sleep(api_provider.retry_interval)

            except RespNotOkException as e:
                await ensure_attempt_snapshot(e)
                original_error_info = self._get_original_error_info(e)
                task_display = self.request_type or "未知任务"

                # 可重试的HTTP错误
                can_retry_with_compression = self._can_retry_with_compressed_images(
                    active_request,
                    original_response_request,
                )

                if e.status_code == 429 or e.status_code >= 500:
                    retry_remain -= 1
                    if retry_remain <= 0:
                        logger.error(
                            f"任务 '{task_display}' 的模型 '{model_info.name}' 在遇到 {e.status_code} 错误并用尽重试次数后仍然失败。{original_error_info}"
                        )
                        raise ModelAttemptFailed(f"模型 '{model_info.name}' 重试耗尽", original_exception=e) from e

                    logger.warning(
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 遇到可重试的HTTP错误: {str(e)}{original_error_info}。剩余重试次数: {retry_remain}"
                    )
                    self._schedule_llm_retry_event(
                        model_name=model_info.name,
                        attempt=max_attempts - retry_remain + 1,
                        max_attempts=max_attempts,
                        reason=f"HTTP {e.status_code}",
                        retry_interval=api_provider.retry_interval,
                    )
                    await asyncio.to_thread(update_failed_request_attempt, e, status="retrying", retry_interval=api_provider.retry_interval)
                    await asyncio.sleep(api_provider.retry_interval)
                    continue

                # 特殊处理413，尝试压缩
                data_uri_limit_bytes = self._extract_data_uri_limit_bytes(e)
                if (
                    data_uri_limit_bytes is not None
                    and can_retry_with_compression
                    and isinstance(active_request, ResponseRequest)
                ):
                    target_size = self._build_data_uri_retry_target_size(data_uri_limit_bytes)
                    logger.warning(
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 返回 data URI 图片过大错误，"
                        f"检测到单项上限 {data_uri_limit_bytes} 字节，尝试压缩图片后重试..."
                    )
                    compressed_messages = await asyncio.to_thread(
                        compress_messages,
                        active_request.context_items,
                        target_size,
                    )
                    active_request = active_request.copy_with(context_items=compressed_messages)
                    await asyncio.to_thread(update_failed_request_attempt, e, status="retrying")
                    continue

                if e.status_code == 413 and can_retry_with_compression and isinstance(active_request, ResponseRequest):
                    logger.warning(
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 返回413请求体过大，尝试压缩后重试..."
                    )
                    # 压缩消息本身不消耗重试次数
                    compressed_messages = await asyncio.to_thread(
                        compress_messages,
                        active_request.context_items,
                    )
                    active_request = active_request.copy_with(context_items=compressed_messages)
                    await asyncio.to_thread(update_failed_request_attempt, e, status="retrying")
                    continue

                # 不可重试的HTTP错误
                logger.warning(
                    f"任务 '{task_display}' 的模型 '{model_info.name}' 遇到不可重试的HTTP错误: {str(e)}{original_error_info}"
                )
                raise ModelAttemptFailed(f"模型 '{model_info.name}' 遇到硬错误", original_exception=e) from e

            except RespParseException as e:
                await ensure_attempt_snapshot(e)
                original_error_info = self._get_original_error_info(e)
                retry_remain -= 1
                task_display = self.request_type or "未知任务"
                if retry_remain <= 0:
                    logger.error(
                        f"任务 '{task_display}' 的模型 '{model_info.name}' 在响应解析多次失败后仍然失败。{original_error_info}"
                    )
                    raise ModelAttemptFailed(f"模型 '{model_info.name}' 重试耗尽", original_exception=e) from e

                logger.warning(
                    f"任务 '{task_display}' 的模型 '{model_info.name}' 返回内容解析失败(可重试): {str(e)}{original_error_info}。"
                    f"剩余重试次数: {retry_remain}"
                )
                self._schedule_llm_retry_event(
                    model_name=model_info.name,
                    attempt=max_attempts - retry_remain + 1,
                    max_attempts=max_attempts,
                    reason="响应解析失败",
                    retry_interval=api_provider.retry_interval,
                )
                await asyncio.to_thread(update_failed_request_attempt, e, status="retrying", retry_interval=api_provider.retry_interval)
                await asyncio.sleep(api_provider.retry_interval)

            except ReqAbortException:
                raise

            except Exception as e:
                await ensure_attempt_snapshot(e)
                logger.error(traceback.format_exc())

                original_error_info = self._get_original_error_info(e)
                task_display = self.request_type or "未知任务"

                logger.warning(
                    f"任务 '{task_display}' 的模型 '{model_info.name}' 遇到未知的不可重试错误: {str(e)}{original_error_info}"
                )
                raise ModelAttemptFailed(f"模型 '{model_info.name}' 遇到硬错误", original_exception=e) from e

        raise ModelAttemptFailed(
            f"任务 '{self.request_type or '未知任务'}' 的模型 '{model_info.name}' 未被尝试，因为重试次数已配置为0或更少。"
        )

    async def _attempt_request_on_model_with_timeout(
        self,
        api_provider: APIProvider,
        client: BaseClient,
        request: ClientRequest,
        model_name: str,
    ) -> APIResponse:
        """对 `_attempt_request_on_model` 套一层任务级 hard_timeout。

        单次模型尝试超时时把 TimeoutError 转成 LLMTaskTimeoutError（继承 ModelAttemptFailed），
        由 `_execute_request` 内既有的 `except ModelAttemptFailed` 分支接住，按"切下一个模型"
        的既有语义处理（penalty +1、usage_penalty -1、failed_models_this_request 登记）。
        全部模型都触发 hard_timeout 时，最后一个 LLMTaskTimeoutError 上抛给调用方。
        """
        timeout_s = self.model_for_task.hard_timeout
        try:
            return await asyncio.wait_for(
                self._attempt_request_on_model(api_provider, client, request=request),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError as e:
            task_display = self.request_type or self.task_name or "未知任务"
            timeout_error = LLMTaskTimeoutError(
                task_name=task_display,
                model_name=model_name,
                timeout_s=timeout_s,
            )
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=api_provider,
                client_type=api_provider.client_type,
                error=timeout_error,
                internal_request=serialize_client_request_snapshot(request),
                model_info=request.model_info,
                operation="task.hard_timeout",
                provider_request={"hard_timeout": timeout_s},
                trace_context=request.trace_context,
            )
            attach_request_snapshot(timeout_error, snapshot_path)
            raise timeout_error from e

    async def _execute_request(
        self,
        request_type: RequestType,
        context_factory: Optional[Callable[..., List[ContextItem] | Awaitable[List[ContextItem]]]] = None,
        tool_options: List[ToolOption] | None = None,
        response_format: RespFormat | None = None,
        stream_response_handler: Optional[Callable[..., Any]] = None,
        async_response_parser: Optional[Callable[..., Any]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        model_name: Optional[str] = None,
        embedding_input: str | None = None,
        image_bytes: bytes | None = None,
        image_mime_type: str | None = None,
        image_preprocess_version: str | None = None,
        audio_base64: str | None = None,
        interrupt_flag: asyncio.Event | None = None,
        session_id: str = "",
        force_stream_mode: bool = False,
    ) -> LLMExecutionResult:
        """执行一次完整的模型调度请求。

        Args:
            request_type: 请求类型。
            context_factory: Context Item 工厂，仅在响应请求中使用。
            tool_options: 工具定义列表。
            response_format: 响应格式定义。
            stream_response_handler: 流式响应处理函数。
            async_response_parser: 非流式响应解析函数。
            temperature: 显式指定的温度参数。
            max_tokens: 显式指定的最大输出 token 数。
            embedding_input: 嵌入输入文本。
            audio_base64: Base64 编码的音频数据。
            interrupt_flag: 外部中断标记。
            force_stream_mode: 仅为当前响应请求强制流式。

        Returns:
            LLMExecutionResult: 单次模型执行结果对象。
        """
        failed_models_this_request: Set[str] = set()
        max_attempts = 1 if str(model_name or "").strip() else len(self.model_for_task.model_list)
        last_exception: Optional[Exception] = None
        last_model_name = ""
        trace_context = RequestTraceContext(
            task_name=self.task_name,
            request_type=self.request_type,
            session_id=self._resolve_effective_session_id(session_id),
        )

        for model_index in range(max_attempts):
            model_info, api_provider, client = await self._select_model(
                exclude_models=failed_models_this_request,
                model_name=model_name,
            )
            if request_type == RequestType.RESPONSE and force_stream_mode:
                # 请求级副本也覆盖重试及候选模型切换，避免改变其他任务的流式设置。
                model_info = model_info.model_copy(update={"force_stream_mode": True})
            last_model_name = model_info.name
            trace_context.model_attempt = 0
            context_items: List[ContextItem] = []
            request: ClientRequest | None = None
            try:
                if context_factory:
                    parameter_count = len(inspect.signature(context_factory).parameters)
                    if parameter_count >= 2:
                        context_result = context_factory(client, model_info)
                    else:
                        context_result = context_factory(client)
                    if inspect.isawaitable(context_result):
                        context_items = await context_result
                    else:
                        context_items = context_result
                if request_type == RequestType.RESPONSE and context_items:
                    # 图片解码、缩放及切图在线程池执行，避免阻塞 Bot 或 WebUI 事件循环。
                    context_items = await asyncio.to_thread(
                        normalize_context_images,
                        context_items,
                        max_images=model_info.max_images,
                        max_side=model_info.image_max_side,
                        min_side=model_info.image_min_side,
                    )
                request = self._build_client_request(
                    request_type=request_type,
                    model_info=model_info,
                    context_items=context_items,
                    tool_options=tool_options,
                    response_format=response_format,
                    stream_response_handler=stream_response_handler,
                    async_response_parser=async_response_parser,
                    interrupt_flag=interrupt_flag,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    embedding_input=embedding_input,
                    image_bytes=image_bytes,
                    image_mime_type=image_mime_type,
                    image_preprocess_version=image_preprocess_version,
                    audio_base64=audio_base64,
                    trace_context=trace_context,
                )
                if self.request_type.startswith("maisaka."):
                    logger.debug(
                        f"LLMOrchestrator[{self.request_type}] 正在向模型 model={model_info.name} 发送请求 "
                        f"(tool_options={len(tool_options or [])})"
                    )
                response = await self._attempt_request_on_model_with_timeout(
                    api_provider,
                    client,
                    request,
                    model_info.name,
                )
                if self.request_type.startswith("maisaka."):
                    logger.debug(f"LLMOrchestrator[{self.request_type}] 模型 model={model_info.name} 已返回 API 响应")
                response_tokens = response.usage.total_tokens if response.usage else 0
                self._adjust_model_usage(model_info.name, tokens_delta=response_tokens, usage_penalty_delta=-1)
                return LLMExecutionResult(
                    api_response=response,
                    model_info=model_info,
                    request_started_at=datetime.fromtimestamp(trace_context.current_attempt_started_at),
                )

            except (OperationAbortedError, asyncio.CancelledError) as e:
                self._adjust_model_usage(model_info.name, usage_penalty_delta=-1)
                if self.request_type.startswith("maisaka."):
                    logger.debug(
                        f"LLMOrchestrator[{self.request_type}] 模型 model={model_info.name} 的请求已被外部信号中断"
                    )
                raise e

            except ModelAttemptFailed as e:
                last_exception = e.original_exception or e
                if request is None:
                    raise
                if not has_request_snapshot(last_exception):
                    snapshot_path = await asyncio.to_thread(
                        save_failed_request_snapshot,
                        api_provider=api_provider,
                        client_type=api_provider.client_type,
                        error=last_exception,
                        internal_request=serialize_client_request_snapshot(request),
                        model_info=model_info,
                        operation="client.request",
                        provider_request={},
                        trace_context=trace_context,
                    )
                    attach_request_snapshot(last_exception, snapshot_path)
                logger.warning(f"模型 '{model_info.name}' 尝试失败，切换到下一个模型。原因: {e}")
                self._adjust_model_usage(model_info.name, penalty_delta=1, usage_penalty_delta=-1)
                failed_models_this_request.add(model_info.name)
                if model_index < max_attempts - 1:
                    await asyncio.to_thread(update_failed_request_attempt, last_exception, status="switching_model")

                if isinstance(last_exception, RespNotOkException) and last_exception.status_code == 400:
                    logger.warning("收到客户端错误 (400)，跳过当前模型并继续尝试其他模型。")
                    continue

        logger.error(f"所有 {max_attempts} 个模型均尝试失败。")
        if last_exception:
            await asyncio.to_thread(mark_request_final_failure, last_exception)
            self._schedule_llm_error_event(
                model_name=last_model_name,
                message=str(last_exception),
            )
            raise last_exception
        self._schedule_llm_error_event(
            model_name=last_model_name,
            message="请求失败，所有可用模型均已尝试失败。",
        )
        raise RuntimeError("请求失败，所有可用模型均已尝试失败。")

    def _build_tool_options(self, tools: List[ToolDefinitionInput] | None) -> List[ToolOption] | None:
        """将任意输入工具定义列表规范化为内部工具选项。

        Args:
            tools: 原始工具定义列表。

        Returns:
            List[ToolOption] | None: 规范化后的工具选项列表。
        """
        return normalize_tool_options(tools)

    @staticmethod
    def _extract_reasoning(content: str) -> Tuple[str, str]:
        """提取 `<think>` 思维链内容。

        Args:
            content: 原始模型输出文本。

        Returns:
            Tuple[str, str]: `(正文内容, 推理内容)`。
        """
        match = re.search(r"(?:<think>)?(.*?)</think>", content, re.DOTALL)
        content = re.sub(r"(?:<think>)?.*?</think>", "", content, flags=re.DOTALL, count=1).strip()
        reasoning = match[1].strip() if match else ""
        return content, reasoning

    @staticmethod
    def _get_original_error_info(e: Exception) -> str:
        """提取底层异常信息。

        Args:
            e: 当前捕获的异常对象。

        Returns:
            str: 可直接拼接到日志中的底层异常描述。
        """
        detail_lines: List[str] = []
        if e.__cause__:
            detail_lines.append(f"底层异常: {type(e.__cause__).__name__} | {e.__cause__}")

        snapshot_info = format_request_snapshot_log_info(e, include_snapshot_path=False)
        if detail_lines or snapshot_info:
            detail_text = "\n  " + "\n  ".join(detail_lines) if detail_lines else ""
            return f"{detail_text}{snapshot_info}"

        return ""


class TempMethodsLLMUtils:
    @staticmethod
    def get_model_info_by_name(model_name: str) -> ModelInfo:
        """根据模型名称获取模型信息。

        Args:
            model_name: 模型名称

        Returns:
            ModelInfo: 模型信息。

        Raises:
            ValueError: 未找到指定模型。
        """
        for model in config_manager.get_model_config().models:
            if model.name == model_name:
                return model
        raise ValueError(f"未找到名为 '{model_name}' 的模型")

    @staticmethod
    def get_provider_by_name(provider_name: str) -> APIProvider:
        """根据提供商名称获取提供商信息。

        Args:
            provider_name: 提供商名称

        Returns:
            APIProvider: API 提供商信息。

        Raises:
            ValueError: 未找到指定提供商。
        """
        for provider in config_manager.get_model_config().api_providers:
            if provider.name == provider_name:
                return provider
        raise ValueError(f"未找到名为 '{provider_name}' 的API提供商")


class LLMRequest(LLMOrchestrator):
    """兼容旧调用方的 LLM 请求入口。

    新代码应优先使用 ``LLMOrchestrator`` 或服务层 ``LLMServiceClient``；
    该类保留旧版 ``model_set=TaskConfig`` 的构造方式，并在运行时解析
    对应的最新任务配置名称。
    """

    def __init__(self, model_set: TaskConfig, request_type: str = "") -> None:
        """初始化旧版 LLM 请求对象。

        Args:
            model_set: 旧调用方传入的任务配置对象。
            request_type: 当前请求的业务类型标识。
        """
        self._task_config_name = self._resolve_task_config_name(model_set)
        super().__init__(task_name=self._task_config_name, request_type=request_type)

    @staticmethod
    def _build_task_config_signature(task_config: TaskConfig) -> Tuple[Any, ...]:
        """构造任务配置签名。

        Args:
            task_config: 任务配置对象。

        Returns:
            Tuple[Any, ...]: 可用于匹配热重载前后任务配置的签名。
        """
        return (
            tuple(task_config.model_list),
            task_config.max_tokens,
            task_config.temperature,
            task_config.selection_strategy,
            task_config.hard_timeout,
        )

    @classmethod
    def _resolve_task_config_name(cls, model_set: TaskConfig) -> str:
        """根据旧版 TaskConfig 对象解析任务配置名称。

        Args:
            model_set: 旧调用方传入的任务配置对象。

        Returns:
            str: 对应 ``model_task_config`` 下的字段名。

        Raises:
            ValueError: 未能找到匹配任务配置时抛出。
        """
        target_signature = cls._build_task_config_signature(model_set)
        model_task_config = config_manager.get_model_config().model_task_config
        for attr_name in dir(model_task_config):
            if attr_name.startswith("_"):
                continue
            attr_value = getattr(model_task_config, attr_name)
            if not isinstance(attr_value, TaskConfig):
                continue
            if attr_value is model_set or cls._build_task_config_signature(attr_value) == target_signature:
                return attr_name
        raise ValueError("无法根据旧版 model_set 解析任务配置名称")
