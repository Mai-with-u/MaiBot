from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, ClassVar, Dict, List, Literal, Mapping, Sequence, Set, Tuple, Type, TypeVar

import asyncio
import copy
import dataclasses
import json
import threading
import time
import uuid
import weakref

from src.common.logger import get_logger
from src.common.startup_diagnostics import diagnostic_stage
from src.config.config import config_manager
from src.config.model_configs import APIProvider, ModelInfo, validate_provider_for_request
from src.llm_models.openai_compat import build_openai_compatible_client_config, normalize_openai_relative_endpoint
from src.llm_models.payload_content.context_item import (
    ContextItem,
    ModelOutputItem,
    ProviderActivityItem,
    bind_output_items_to_turn,
    get_response_reasoning,
    get_response_text,
    get_response_tool_calls,
)
from src.llm_models.payload_content.native_tool import NativeToolCallSummary
from src.llm_models.payload_content.resp_format import RespFormat
from src.llm_models.payload_content.tool_option import ToolCall, ToolOption
from src.plugin_runtime.provider_formats import ProviderFormats

from .embedding_rate_limit import clear_embedding_rate_limits

logger = get_logger("model_client_registry")
ClientT = TypeVar("ClientT", bound="BaseClient")


@dataclass(slots=True)
class _ClientLifecycle:
    """跟踪单个客户端实例的在途请求数与延迟关闭状态。"""

    in_flight: int = 0
    close_requested: bool = False
    closed: bool = False
    loop: asyncio.AbstractEventLoop | None = None


_CLIENT_LIFECYCLES_LOCK = threading.Lock()
_CLIENT_LIFECYCLES: weakref.WeakKeyDictionary["BaseClient", _ClientLifecycle] = weakref.WeakKeyDictionary()
_PENDING_CLOSE_TASKS: Set[asyncio.Task[None]] = set()


def _track_close_task(task: asyncio.Task[None]) -> None:
    """保持关闭任务强引用直到完成，并记录后台关闭异常。"""
    with _CLIENT_LIFECYCLES_LOCK:
        _PENDING_CLOSE_TASKS.add(task)

    def _on_done(completed: asyncio.Task[None]) -> None:
        with _CLIENT_LIFECYCLES_LOCK:
            _PENDING_CLOSE_TASKS.discard(completed)
        if not completed.cancelled() and (error := completed.exception()) is not None:
            logger.warning("关闭已淘汰 LLM 客户端连接池失败", exc_info=(type(error), error, error.__traceback__))

    task.add_done_callback(_on_done)


async def _close_client_now(client: "BaseClient") -> None:
    close_task = asyncio.create_task(client.aclose())
    _track_close_task(close_task)
    await asyncio.shield(close_task)


def _provider_config_fingerprint(api_provider: APIProvider) -> str:
    """计算影响客户端实例行为的供应商配置指纹。"""
    return json.dumps(
        api_provider.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


@dataclass
class UsageRecord:
    """
    使用记录类
    """

    model_name: str
    """模型名称"""

    provider_name: str
    """提供商名称"""

    prompt_tokens: int
    """提示token数"""

    completion_tokens: int
    """完成token数"""

    total_tokens: int
    """总token数"""

    prompt_cache_hit_tokens: int = 0
    """输入中缓存命中的 token 数"""

    prompt_cache_miss_tokens: int = 0
    """输入中缓存未命中的 token 数"""

    prompt_cache_reported: bool = False
    """供应商本次响应是否上报了 Prompt 缓存用量字段。
    部分供应商（如 StepFun）只在命中时返回缓存字段，未命中时为 False；
    统计页据此自动探测模型是否支持 Prompt 缓存，不依赖任何价格配置。"""

    @classmethod
    def from_tuple(cls, model_info: ModelInfo, usage: "UsageTuple") -> "UsageRecord":
        """将 Provider 上报的 token 用量与实际请求的模型绑定。"""
        return cls(
            model_name=model_info.name,
            provider_name=model_info.api_provider,
            prompt_tokens=usage[0],
            completion_tokens=usage[1],
            total_tokens=usage[2],
            prompt_cache_hit_tokens=usage[3] if len(usage) > 3 else 0,
            prompt_cache_miss_tokens=usage[4] if len(usage) > 4 else 0,
            prompt_cache_reported=bool(usage[5]) if len(usage) > 5 else False,
        )


@dataclass(frozen=True, slots=True)
class GenerationTrace:
    """一次 Provider API 响应的诊断记录，不参与上下文或裁切。"""

    provider: str
    endpoint: str
    model: str
    response_id: str | None
    status: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_cache_hit_tokens: int
    prompt_cache_miss_tokens: int
    output_item_ids: Tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GenerationAttempt:
    """一次实际 Provider 调用的轻量诊断记录。"""

    attempt_id: str
    workflow_purpose: str
    workflow_attempt: int
    provider_attempt: int
    model_attempt: int
    status: str
    started_at: str
    duration_ms: float
    provider: str
    endpoint: str
    model: str
    client_type: str
    operation: str
    wire_protocol: str
    error: Dict[str, Any] | None = None


@dataclass
class APIResponse:
    """
    API响应类
    """

    output_items: Tuple[ModelOutputItem, ...] = ()
    """模型输出的不可变 Context Items，是响应内容的唯一事实来源。"""

    generation_trace: GenerationTrace | None = None
    """本次 Provider 响应的诊断记录，不参与模型上下文。"""

    generation_attempts: Tuple[GenerationAttempt, ...] = ()
    """一次逻辑请求内按实际调用顺序排列的 Provider 尝试。"""

    embedding: List[float] | None = None
    """嵌入向量"""

    rate_limit_wait_seconds: float = 0.0
    """本次逻辑请求累计的嵌入限速等待时间，不计入模型耗时。"""

    usage: UsageRecord | None = None
    """使用情况 (prompt_tokens, completion_tokens, total_tokens)"""

    raw_data: Any = None
    """响应原始数据"""

    provider_response: Dict[str, Any] | None = field(default=None, repr=False)
    """Provider 返回的完整结构化响应，仅用于诊断记录，不参与通用业务解析。"""

    wire_protocol: str = ""
    """本次成功请求实际使用的 Provider wire protocol。"""

    request_wire_payload: Any = field(default=None, repr=False)
    """本次成功请求的最终 wire 载荷，仅用于缓存诊断和可观测性。"""

    request_snapshot: "ResponseRequest | None" = field(default=None, repr=False)
    """实际成功请求的独立快照，不包含认证信息或运行中的回调。"""

    request_protocol_hash: str | None = None
    """图片嵌入客户端计算的协议指纹；自动适配图片嵌入协议时填充，
    编排器据此透传给上层，其余场景保持 None 并沿用默认指纹算法。"""

    truncation_reason: str | None = None
    """正文被截断时保留结束原因，禁止将片段恢复成工具调用。"""

    @property
    def content(self) -> str | None:
        """只读派生模型可见正文。"""

        return get_response_text(self.output_items) or None

    @property
    def reasoning_content(self) -> str | None:
        """只读派生可展示 reasoning。"""

        return get_response_reasoning(self.output_items) or None

    @property
    def tool_calls(self) -> List[ToolCall] | None:
        """只读派生通用工具调用。"""

        context_tool_calls = get_response_tool_calls(self.output_items)
        if not context_tool_calls:
            return None
        return [
            ToolCall(
                call_id=tool_call.call_id,
                func_name=tool_call.func_name,
                args=tool_call.materialize_args(),
                extra_content=tool_call.materialize_extra_content(),
            )
            for tool_call in context_tool_calls
        ]

    @property
    def native_tool_calls(self) -> List[NativeToolCallSummary]:
        """只读派生 Provider 原生活动摘要。"""

        return [
            NativeToolCallSummary(
                tool_type=item.provider_type,
                call_id=item.call_id,
                status=item.status,
                action_type=item.action_type,
                details=list(item.details),
                source_count=item.source_count,
            )
            for item in self.output_items
            if isinstance(item, ProviderActivityItem)
        ]

    def bind_logical_turn(self, logical_turn_id: str) -> None:
        """将本次输出 Items 绑定到调用方定义的完整逻辑工具轮次。"""

        if self.output_items:
            self.output_items = bind_output_items_to_turn(self.output_items, logical_turn_id)

    def attach_generation_trace(
        self,
        *,
        provider: str,
        endpoint: str,
        model: str,
        response_id: str | None = None,
        status: str = "completed",
    ) -> None:
        """补齐与刷新独立于上下文的 Provider 诊断信息。"""

        existing = self.generation_trace
        usage = self.usage
        self.generation_trace = GenerationTrace(
            provider=existing.provider if existing is not None else provider,
            endpoint=existing.endpoint if existing is not None else endpoint,
            model=existing.model if existing is not None else model,
            response_id=existing.response_id if existing is not None else response_id,
            status=existing.status if existing is not None else status,
            prompt_tokens=usage.prompt_tokens if usage is not None else 0,
            completion_tokens=usage.completion_tokens if usage is not None else 0,
            total_tokens=usage.total_tokens if usage is not None else 0,
            prompt_cache_hit_tokens=usage.prompt_cache_hit_tokens if usage is not None else 0,
            prompt_cache_miss_tokens=usage.prompt_cache_miss_tokens if usage is not None else 0,
            output_item_ids=tuple(item.meta.item_id for item in self.output_items),
        )


UsageTuple = Tuple[int, ...]
"""统一的使用量元组，顺序为 `(prompt_tokens, completion_tokens, total_tokens, prompt_cache_hit_tokens, prompt_cache_miss_tokens, prompt_cache_reported)`。
 Gemini 等不区分缓存的客户端可缩短元组，末位是否存在由消费方按长度判断。"""


@dataclass(frozen=True, slots=True)
class AttemptUsage:
    """一次实际请求的计费用量，保留本次开始时间以匹配分时单价。"""

    started_at: float
    time_cost: float
    usage: UsageRecord


@dataclass(slots=True)
class RequestTraceContext:
    """一次逻辑 LLM 请求在重试和切换模型期间共享的日志上下文。"""

    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    task_name: str = ""
    request_type: str = ""
    session_id: str = ""
    started_at: float = field(default_factory=time.time)
    attempt: int = 0
    model_attempt: int = 0
    snapshot_path: str = ""
    current_attempt_started_at: float = 0.0
    rate_limit_wait_seconds: float = 0.0
    generation_attempts: List[GenerationAttempt] = field(default_factory=list)
    # 解析器只保留当前请求最后一次上报的累计值，流中断或解析失败时仍可计费。
    reported_usage: UsageTuple | None = None
    pending_usage: List[AttemptUsage] = field(default_factory=list)
    snapshot_items_digest: str = field(default="", repr=False)

    def finish_attempt_usage(self, model_info: ModelInfo, usage: UsageRecord | None, wait_seconds: float) -> None:
        """每次调用只结算一次，成功时直接复用适配器生成的用量记录。"""
        reported, self.reported_usage = self.reported_usage, None
        if usage is None and reported is not None:
            usage = UsageRecord.from_tuple(model_info, reported)
        if usage is not None:
            elapsed = max(0.0, time.time() - self.current_attempt_started_at - wait_seconds)
            self.pending_usage.append(AttemptUsage(self.current_attempt_started_at, elapsed, usage))

    def replace_attempt_status(self, attempt_number: int, status: str) -> None:
        """更新指定 Provider 尝试的后续调度状态。"""

        for index in range(len(self.generation_attempts) - 1, -1, -1):
            attempt = self.generation_attempts[index]
            if attempt.provider_attempt != attempt_number:
                continue
            self.generation_attempts[index] = dataclasses.replace(attempt, status=status)
            return


@dataclass(slots=True)
class ResponseRequest:
    """统一的文本/多模态响应请求。"""

    model_info: ModelInfo
    context_items: List[ContextItem]
    tool_options: List[ToolOption] | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    response_format: RespFormat | None = None
    interrupt_flag: asyncio.Event | None = None
    extra_params: Dict[str, Any] = field(default_factory=dict)
    trace_context: RequestTraceContext | None = None
    logical_turn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    tool_choice: Literal["none"] | None = None

    def copy_with(self, **changes: Any) -> "ResponseRequest":
        """基于当前请求创建一个带局部变更的新请求。

        Args:
            **changes: 需要覆盖的字段值。

        Returns:
            ResponseRequest: 复制后的请求对象。
        """
        payload = {
            "model_info": self.model_info,
            "context_items": list(self.context_items),
            "tool_options": None if self.tool_options is None else list(self.tool_options),
            "tool_choice": self.tool_choice,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "response_format": self.response_format,
            "interrupt_flag": self.interrupt_flag,
            "extra_params": dict(self.extra_params),
            "trace_context": self.trace_context,
            "logical_turn_id": self.logical_turn_id,
        }
        payload.update(changes)
        return ResponseRequest(**payload)

    def detached_snapshot(self) -> "ResponseRequest":
        """冻结输入和模型设置，解除中断与诊断上下文的生命周期。"""
        snapshot = copy.deepcopy(
            self.copy_with(
                context_items=[],
                interrupt_flag=None,
                trace_context=None,
            )
        )
        snapshot.context_items = list(self.context_items)
        return snapshot


@dataclass(slots=True)
class EmbeddingRequest:
    """统一的嵌入请求。"""

    model_info: ModelInfo
    embedding_input: str
    extra_params: Dict[str, Any] = field(default_factory=dict)
    trace_context: RequestTraceContext | None = None
    retry_handled_externally: bool = False


@dataclass(slots=True)
class ImageEmbeddingRequest:
    """统一的图片嵌入请求，原始图片只在进程内传递。"""

    model_info: ModelInfo
    image_bytes: bytes
    mime_type: str
    preprocess_version: str
    extra_params: Dict[str, Any] = field(default_factory=dict)
    trace_context: RequestTraceContext | None = None


@dataclass(slots=True)
class AudioTranscriptionRequest:
    """统一的音频转录请求。"""

    model_info: ModelInfo
    audio_base64: str
    max_tokens: int | None = None
    extra_params: Dict[str, Any] = field(default_factory=dict)
    trace_context: RequestTraceContext | None = None


ClientRequest = ResponseRequest | EmbeddingRequest | ImageEmbeddingRequest | AudioTranscriptionRequest
"""统一客户端请求类型。"""


@dataclass(frozen=True)
class SpeechAudio:
    data: bytes
    media_type: str


@dataclass(frozen=True, slots=True)
class ModelListHttpRequest:
    """获取模型列表所需的 HTTP 请求描述。"""

    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)


class BaseClient(ABC):
    """
    基础客户端
    """

    api_provider: APIProvider
    requires_base_url: ClassVar[bool] = True
    supports_reasoning_continuation: ClassVar[bool] = False

    async def synthesize_speech(
        self,
        model: str,
        text: str,
        voice_id: str | None,
        *,
        extra_params: Mapping[str, Any] | None = None,
    ) -> SpeechAudio:
        raise ValueError(f"客户端类型 {self.api_provider.client_type} 未实现语音合成")

    @classmethod
    def build_model_list_request(
        cls,
        api_provider: APIProvider,
        endpoint: str = "/models",
    ) -> ModelListHttpRequest:
        """构造 OpenAI 兼容模型列表探测 HTTP 请求；特殊协议由子类覆写。"""
        normalized_endpoint = normalize_openai_relative_endpoint(endpoint, param_name="endpoint")
        client_config = build_openai_compatible_client_config(api_provider)
        headers = dict(client_config.default_headers)
        params: Dict[str, Any] = dict(client_config.default_query)
        # httpx 不像 OpenAI SDK 自动注入默认 Bearer 认证头。
        if client_config.api_key and not any(key.lower() == "authorization" for key in headers):
            headers["Authorization"] = f"Bearer {client_config.api_key}"
        return ModelListHttpRequest(
            url=f"{client_config.base_url}{normalized_endpoint}",
            headers=headers,
            params=params,
        )

    @classmethod
    def parse_model_list_response(cls, data: Any) -> List[Dict[str, str]]:
        """解析模型列表响应 JSON；默认按 OpenAI `{data: [...]}` 格式解析。"""
        if not isinstance(data, Mapping):
            return []
        raw_models = data.get("data")
        if not isinstance(raw_models, list):
            return []
        return [
            {
                "id": str(model["id"]),
                "name": str(model.get("name") or model.get("display_name") or model["id"]),
                "owned_by": str(model.get("owned_by") or ""),
            }
            for model in raw_models
            if isinstance(model, Mapping) and "id" in model
        ]

    def __init__(self, api_provider: APIProvider) -> None:
        """初始化基础客户端。

        Args:
            api_provider: API 提供商配置。
        """
        self.api_provider = api_provider

    def prepare_sync_resources(self) -> None:
        """预加载 SDK 的同步资源；异步获取入口会在工作线程中调用此方法。

        此阶段不得发起异步请求或绑定事件循环。网络连接仍由调用方循环首次使用。
        """
        return None

    async def aclose(self) -> None:
        """释放客户端持有的连接。默认无连接可关。"""
        return None

    @asynccontextmanager
    async def use_request_slot(self) -> AsyncIterator[None]:
        """在途请求期间保活客户端，并在淘汰且在途归零后排空关闭连接池。"""
        loop = asyncio.get_running_loop()
        with _CLIENT_LIFECYCLES_LOCK:
            lifecycle = _CLIENT_LIFECYCLES.get(self)
            if lifecycle is None:
                lifecycle = _ClientLifecycle()
                _CLIENT_LIFECYCLES[self] = lifecycle
            lifecycle.in_flight += 1
            if lifecycle.loop is None:
                lifecycle.loop = loop
        try:
            yield
        finally:
            should_close = False
            with _CLIENT_LIFECYCLES_LOCK:
                lifecycle.in_flight = max(0, lifecycle.in_flight - 1)
                if lifecycle.close_requested and lifecycle.in_flight == 0 and not lifecycle.closed:
                    lifecycle.closed = True
                    should_close = True
            if should_close:
                await _close_client_now(self)

    @abstractmethod
    async def get_response(self, request: ResponseRequest) -> APIResponse:
        """获取对话响应。

        Args:
            request: 统一响应请求对象。

        Returns:
            APIResponse: 统一响应对象。
        """
        raise NotImplementedError("'get_response' method should be overridden in subclasses")

    @abstractmethod
    async def get_embedding(self, request: EmbeddingRequest) -> APIResponse:
        """获取文本嵌入。

        Args:
            request: 统一嵌入请求对象。

        Returns:
            APIResponse: 嵌入响应。
        """
        raise NotImplementedError("'get_embedding' method should be overridden in subclasses")

    async def get_image_embedding(self, request: ImageEmbeddingRequest) -> APIResponse:
        """获取图片嵌入；未实现该协议的 Provider 应明确报错。"""

        from src.llm_models.exceptions import ImageEmbeddingUnsupportedError

        raise ImageEmbeddingUnsupportedError(
            f"Provider 客户端 {type(self).__name__} 未实现图片嵌入协议"
        )

    @abstractmethod
    async def get_audio_transcriptions(self, request: AudioTranscriptionRequest) -> APIResponse:
        """获取音频转录。

        Args:
            request: 统一音频转录请求对象。

        Returns:
            APIResponse: 音频转录响应。
        """
        raise NotImplementedError("'get_audio_transcriptions' method should be overridden in subclasses")

    @abstractmethod
    def get_support_image_formats(self) -> List[str]:
        """获取支持的图片格式。

        Returns:
            List[str]: 支持的图片格式列表。
        """
        raise NotImplementedError("'get_support_image_formats' method should be overridden in subclasses")


ClientFactory = Callable[[APIProvider], BaseClient]
"""根据 APIProvider 创建客户端实例的工厂函数。"""


@dataclass(slots=True)
class ClientProviderRegistration:
    """LLM Provider 客户端类型注册信息。"""

    client_type: str
    """客户端类型标识，对应模型配置中的 `api_providers[].client_type`。"""

    factory: ClientFactory
    """客户端实例工厂。"""

    owner_plugin_id: str | None = None
    """拥有该客户端类型的插件 ID；主程序内置类型为 ``None``。"""

    version: str = "1.0.0"
    """Provider 实现版本。"""

    description: str = ""
    """Provider 描述文本。"""

    builtin: bool = False
    """是否为主程序内置 Provider。"""
    formats: ProviderFormats = field(default_factory=ProviderFormats)


class ClientRegistry:
    """客户端注册表。"""

    def __init__(self) -> None:
        """初始化注册表并绑定配置重载回调。"""
        self.client_registry: Dict[str, ClientProviderRegistration] = {}
        """APIProvider.client_type -> Provider 注册信息映射表。"""
        self.client_instance_cache: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, BaseClient]] = (
            weakref.WeakKeyDictionary()
        )
        """事件循环 -> (APIProvider.name -> BaseClient)。循环被回收后条目自动消失。"""
        self._sync_client_cache: Dict[str, BaseClient] = {}
        """没有运行中事件循环时创建的客户端，按 APIProvider.name 复用。"""
        self._owner_client_types: Dict[str, Set[str]] = {}
        """插件 ID -> 该插件拥有的 client_type 集合。"""
        self._cache_lock = threading.RLock()
        self._cache_generation = 0
        self._provider_generations: Dict[str, int] = {}
        self._provider_last_fingerprints: Dict[str, str] = {}
        self._client_fingerprints: weakref.WeakKeyDictionary[BaseClient, str] = weakref.WeakKeyDictionary()
        self._client_initializations: Dict[
            Tuple[asyncio.AbstractEventLoop, str, int, int, int], asyncio.Task[BaseClient]
        ] = {}
        # ConfigManager 仅将 sections 参数用于 bot 配置节并在 model 重载时跳过带 sections 的回调；
        # 因此不传 sections，改为在回调内部按 changed_scopes == "model" 过滤。
        config_manager.register_reload_callback(self.clear_client_instance_cache)

    def register_client_class(self, client_type: str) -> Callable[[Type[ClientT]], Type[ClientT]]:
        """注册主程序内置 API 客户端类。

        Args:
            client_type: 客户端类型标识。

        Returns:
            Callable[[Type[ClientT]], Type[ClientT]]: 装饰器函数。
        """

        def decorator(cls: Type[ClientT]) -> Type[ClientT]:
            """将内置客户端类注册到全局客户端注册表。

            Args:
                cls: 待注册的客户端类。

            Returns:
                Type[ClientT]: 原始客户端类。
            """
            if not issubclass(cls, BaseClient):
                raise TypeError(f"{cls.__name__} is not a subclass of BaseClient")
            self.register_provider(
                ClientProviderRegistration(
                    client_type=client_type,
                    factory=cls,
                    builtin=True,
                )
            )
            return cls

        return decorator

    @staticmethod
    def _normalize_client_type(client_type: str) -> str:
        """规范化客户端类型标识。

        Args:
            client_type: 原始客户端类型标识。

        Returns:
            str: 去除首尾空白后的客户端类型标识。

        Raises:
            ValueError: 当客户端类型为空时抛出。
        """
        normalized_client_type = str(client_type or "").strip()
        if not normalized_client_type:
            raise ValueError("client_type 不能为空")
        return normalized_client_type

    def register_provider(self, registration: ClientProviderRegistration) -> None:
        """注册单个客户端类型。

        Args:
            registration: Provider 注册信息。

        Raises:
            ValueError: 当客户端类型冲突时抛出。
        """
        client_type = self._normalize_client_type(registration.client_type)
        existing = self.client_registry.get(client_type)
        if existing is not None and existing.owner_plugin_id != registration.owner_plugin_id:
            raise ValueError(
                f"LLM Provider client_type 冲突: {client_type} 已由 {existing.owner_plugin_id or 'host'} 注册"
            )

        self.client_registry[client_type] = ClientProviderRegistration(
            client_type=client_type,
            factory=registration.factory,
            owner_plugin_id=registration.owner_plugin_id,
            version=registration.version,
            description=registration.description,
            builtin=registration.builtin,
            formats=registration.formats,
        )
        if registration.owner_plugin_id:
            self._owner_client_types.setdefault(registration.owner_plugin_id, set()).add(client_type)
        self.clear_client_instance_cache_by_client_type(client_type)

    def validate_plugin_provider_replacement(self, plugin_id: str, client_types: List[str]) -> None:
        """校验插件 Provider 替换是否会造成运行时冲突。

        Args:
            plugin_id: 目标插件 ID。
            client_types: 插件即将注册的客户端类型列表。

        Raises:
            ValueError: 当客户端类型为空、重复或与其他 owner 冲突时抛出。
        """
        normalized_plugin_id = str(plugin_id or "").strip()
        if not normalized_plugin_id:
            raise ValueError("plugin_id 不能为空")

        normalized_client_types = [self._normalize_client_type(client_type) for client_type in client_types]
        duplicate_client_types = sorted(
            {client_type for client_type in normalized_client_types if normalized_client_types.count(client_type) > 1}
        )
        if duplicate_client_types:
            raise ValueError(f"插件 {normalized_plugin_id} 重复声明 LLM Provider: {', '.join(duplicate_client_types)}")

        for client_type in normalized_client_types:
            existing = self.client_registry.get(client_type)
            if existing is None or existing.owner_plugin_id == normalized_plugin_id:
                continue
            raise ValueError(
                f"LLM Provider client_type 冲突: {client_type} 已由 {existing.owner_plugin_id or 'host'} 注册"
            )

    def replace_plugin_providers(
        self,
        plugin_id: str,
        registrations: List[ClientProviderRegistration],
    ) -> None:
        """原子替换一个插件拥有的全部 Provider 注册。

        Args:
            plugin_id: 目标插件 ID。
            registrations: 插件当前上报的 Provider 注册列表。

        Raises:
            ValueError: 当注册信息不合法或存在冲突时抛出。
        """
        normalized_plugin_id = str(plugin_id or "").strip()
        self.validate_plugin_provider_replacement(
            normalized_plugin_id,
            [registration.client_type for registration in registrations],
        )
        self.unregister_plugin_providers(normalized_plugin_id)
        for registration in registrations:
            self.register_provider(
                ClientProviderRegistration(
                    client_type=registration.client_type,
                    factory=registration.factory,
                    owner_plugin_id=normalized_plugin_id,
                    version=registration.version,
                    description=registration.description,
                    builtin=False,
                    formats=registration.formats,
                )
            )

    def unregister_plugin_providers(self, plugin_id: str) -> int:
        """注销一个插件拥有的全部 Provider 注册。

        Args:
            plugin_id: 目标插件 ID。

        Returns:
            int: 被注销的客户端类型数量。
        """
        normalized_plugin_id = str(plugin_id or "").strip()
        if not normalized_plugin_id:
            return 0

        client_types = self._owner_client_types.pop(normalized_plugin_id, set())
        removed_count = 0
        for client_type in client_types:
            registration = self.client_registry.get(client_type)
            if registration is None or registration.owner_plugin_id != normalized_plugin_id:
                continue
            self.client_registry.pop(client_type, None)
            self.clear_client_instance_cache_by_client_type(client_type)
            removed_count += 1
        return removed_count

    def _running_loop(self) -> asyncio.AbstractEventLoop | None:
        """返回当前运行中的事件循环；同步调用方没有循环。"""
        try:
            return asyncio.get_running_loop()
        except RuntimeError:
            return None

    def _lookup_cached_client(
        self,
        provider_name: str,
        expected_fingerprint: str | None = None,
    ) -> BaseClient | None:
        loop = self._running_loop()
        with self._cache_lock:
            if loop is None:
                cached = self._sync_client_cache.get(provider_name)
            else:
                bucket = self.client_instance_cache.get(loop)
                cached = None if bucket is None else bucket.get(provider_name)
            if cached is None:
                return None
            if expected_fingerprint is not None:
                cached_fingerprint = self._client_fingerprints.get(cached)
                if cached_fingerprint is not None and cached_fingerprint != expected_fingerprint:
                    return None
            return cached

    def _store_cached_client(
        self,
        provider_name: str,
        client: BaseClient,
        fingerprint: str | None = None,
    ) -> None:
        loop = self._running_loop()
        with self._cache_lock:
            if loop is None:
                self._sync_client_cache[provider_name] = client
            else:
                bucket = self.client_instance_cache.get(loop)
                if bucket is None:
                    bucket = {}
                    self.client_instance_cache[loop] = bucket
                bucket[provider_name] = client
            if fingerprint is not None:
                self._client_fingerprints[client] = fingerprint
                self._provider_last_fingerprints[provider_name] = fingerprint

    def _schedule_client_aclose(self, loop: asyncio.AbstractEventLoop | None, client: BaseClient) -> None:
        """只在循环仍在运行且未关闭时在循环线程内建协程，避免跨线程 TOCTOU 泄露未 await 协程。"""
        if loop is None:
            return
        if not loop.is_running() or loop.is_closed():
            return

        def _start_aclose() -> None:
            if loop.is_closed():
                return
            task = loop.create_task(client.aclose())
            _track_close_task(task)

        try:
            loop.call_soon_threadsafe(_start_aclose)
        except RuntimeError:
            return

    def _take_cached_clients_locked(
        self,
        predicate: Callable[[str, BaseClient], bool] | None = None,
    ) -> List[Tuple[asyncio.AbstractEventLoop | None, BaseClient]]:
        removed: List[Tuple[asyncio.AbstractEventLoop | None, BaseClient]] = []
        empty_loops: List[asyncio.AbstractEventLoop] = []
        evicted_providers: Set[str] = set()
        for loop, bucket in list(self.client_instance_cache.items()):
            stale_names = [
                provider_name
                for provider_name, client in list(bucket.items())
                if predicate is None or predicate(provider_name, client)
            ]
            for provider_name in stale_names:
                removed.append((loop, bucket.pop(provider_name)))
                evicted_providers.add(provider_name)
            if not bucket:
                empty_loops.append(loop)
        for loop in empty_loops:
            self.client_instance_cache.pop(loop, None)
        stale_sync_names = [
            provider_name
            for provider_name, client in list(self._sync_client_cache.items())
            if predicate is None or predicate(provider_name, client)
        ]
        for provider_name in stale_sync_names:
            removed.append((None, self._sync_client_cache.pop(provider_name)))
            evicted_providers.add(provider_name)
        for provider_name in evicted_providers:
            self._provider_generations[provider_name] = self._provider_generations.get(provider_name, 0) + 1
            self._provider_last_fingerprints.pop(provider_name, None)
        return removed

    def _is_client_stale_locked(
        self,
        provider_name: str,
        client: BaseClient,
        active_fingerprints: Mapping[str, str],
    ) -> bool:
        target_fingerprint = active_fingerprints.get(provider_name)
        if target_fingerprint is None:
            return True
        cached_fingerprint = self._client_fingerprints.get(client)
        if cached_fingerprint is None:
            provider = getattr(client, "api_provider", None)
            if not isinstance(provider, APIProvider):
                return True
            cached_fingerprint = _provider_config_fingerprint(provider)
        return cached_fingerprint != target_fingerprint

    def _release_cached_clients(
        self,
        clients: List[Tuple[asyncio.AbstractEventLoop | None, BaseClient]],
    ) -> None:
        for loop, client in clients:
            should_schedule = False
            with _CLIENT_LIFECYCLES_LOCK:
                lifecycle = _CLIENT_LIFECYCLES.get(client)
                if lifecycle is None:
                    lifecycle = _ClientLifecycle(loop=loop)
                    _CLIENT_LIFECYCLES[client] = lifecycle
                lifecycle.close_requested = True
                if lifecycle.in_flight == 0 and not lifecycle.closed:
                    lifecycle.closed = True
                    should_schedule = True
            if should_schedule:
                self._schedule_client_aclose(loop, client)

    def clear_client_instance_cache_by_client_type(self, client_type: str) -> None:
        """清理指定客户端类型对应的客户端实例缓存。

        Args:
            client_type: 需要清理缓存的客户端类型。
        """
        normalized_client_type = str(client_type or "").strip()
        if not normalized_client_type:
            return

        with self._cache_lock:
            removed = self._take_cached_clients_locked(
                lambda _name, client: client.api_provider.client_type == normalized_client_type
            )
        self._release_cached_clients(removed)

    def get_client_class(self, client_type: str) -> Type[BaseClient]:
        """解析并返回指定 `client_type` 对应的 `BaseClient` 类（必要时同步加载内置模块）。"""
        from . import ensure_client_type_loaded

        normalized_client_type = self._normalize_client_type(client_type)
        ensure_client_type_loaded(normalized_client_type)
        registration = self.client_registry.get(normalized_client_type)
        if registration is None:
            raise KeyError(f"'{normalized_client_type}' 类型的 Client 未注册")
        if isinstance(registration.factory, type) and issubclass(registration.factory, BaseClient):
            return registration.factory
        return BaseClient

    async def resolve_client_class_async(self, client_type: str) -> Type[BaseClient]:
        """异步解析 `client_type` 对应的 `BaseClient` 类；未加载的内置 SDK 交给工作线程导入。"""
        from . import ensure_client_type_loaded, is_client_type_loaded

        normalized_client_type = self._normalize_client_type(client_type)
        if not is_client_type_loaded(normalized_client_type):
            await asyncio.to_thread(ensure_client_type_loaded, normalized_client_type)
        return self.get_client_class(normalized_client_type)

    def get_client_class_instance(self, api_provider: APIProvider, force_new: bool = False) -> BaseClient:
        """获取注册的 API 客户端实例。

        此方法是兼容同步入口；协程应使用 get_client_class_instance_async。

        Args:
            api_provider: APIProvider 实例。
            force_new: 是否强制创建新实例。

        Returns:
            BaseClient: 注册的 API 客户端实例。
        """
        from . import ensure_client_type_loaded

        validate_provider_for_request(api_provider)
        ensure_client_type_loaded(api_provider.client_type)

        # 如果强制创建新实例，直接创建不使用缓存
        if force_new:
            if registration := self.client_registry.get(api_provider.client_type):
                return self._build_prepared_client(api_provider, registration)
            raise KeyError(f"'{api_provider.client_type}' 类型的 Client 未注册")

        # 异步 HTTP 连接在实际请求时绑定循环，同一调用方循环内按 Provider 复用。
        provider_fingerprint = _provider_config_fingerprint(api_provider)
        cached = self._lookup_cached_client(api_provider.name, expected_fingerprint=provider_fingerprint)
        if cached is not None:
            return cached
        with self._cache_lock:
            generation = self._cache_generation
            provider_generation = self._provider_generations.get(api_provider.name, 0)
            registration = self.client_registry.get(api_provider.client_type)
        if registration is not None:
            client = self._build_prepared_client(api_provider, registration)
            with self._cache_lock:
                if (
                    generation == self._cache_generation
                    and provider_generation == self._provider_generations.get(api_provider.name, 0)
                    and self.client_registry.get(api_provider.client_type) is registration
                ):
                    self._store_cached_client(api_provider.name, client, fingerprint=provider_fingerprint)
            return client
        raise KeyError(f"'{api_provider.client_type}' 类型的 Client 未注册")

    def clear_client_instance_cache(self, changed_scopes: Sequence[str] | None = None) -> None:
        """清空客户端实例缓存；按配置变更范围与供应商配置指纹精准淘汰。"""
        if changed_scopes is not None and "model" not in changed_scopes:
            return

        active_fingerprints: Dict[str, str] | None = None
        if changed_scopes is not None:
            model_config = getattr(config_manager, "model_config", None)
            api_providers = getattr(model_config, "api_providers", None) if model_config is not None else None
            if isinstance(api_providers, Sequence):
                active_fingerprints = {
                    provider.name: _provider_config_fingerprint(provider)
                    for provider in api_providers
                    if isinstance(provider, APIProvider)
                }

        with self._cache_lock:
            if active_fingerprints is None:
                # 正在初始化的旧配置实例仍可服务原请求，但不能重新填入新配置缓存。
                self._cache_generation += 1
                self._provider_last_fingerprints.clear()
                removed = self._take_cached_clients_locked()
            else:
                for provider_name, last_fp in list(self._provider_last_fingerprints.items()):
                    if active_fingerprints.get(provider_name) != last_fp:
                        self._provider_generations[provider_name] = (
                            self._provider_generations.get(provider_name, 0) + 1
                        )
                        self._provider_last_fingerprints.pop(provider_name, None)
                removed = self._take_cached_clients_locked(
                    lambda provider_name, client: self._is_client_stale_locked(
                        provider_name, client, active_fingerprints
                    )
                )

        clear_embedding_rate_limits()
        self._release_cached_clients(removed)
        if active_fingerprints is None or removed:
            logger.info(f"检测到配置重载，已清理LLM客户端实例缓存（淘汰 {len(removed)} 个）")

    @staticmethod
    def _build_prepared_client(api_provider: APIProvider, registration: ClientProviderRegistration) -> BaseClient:
        """一次完成客户端构造及 SDK 懒加载，不在工作线程中发起网络请求。"""
        with diagnostic_stage(f"llm.client_create:{api_provider.client_type}"):
            client = registration.factory(api_provider)
            client.prepare_sync_resources()
            return client

    async def get_client_class_instance_async(self, api_provider: APIProvider) -> BaseClient:
        """异步获取客户端：重初始化在线程中执行，缓存仍按调用方事件循环隔离。"""
        from . import ensure_client_type_loaded

        validate_provider_for_request(api_provider)
        loop = asyncio.get_running_loop()
        provider_fingerprint = _provider_config_fingerprint(api_provider)
        if cached := self._lookup_cached_client(api_provider.name, expected_fingerprint=provider_fingerprint):
            return cached

        # 新增供应商或配置热重载可能首次导入 SDK，不能在事件循环中导入。
        with self._cache_lock:
            generation = self._cache_generation
            provider_generation = self._provider_generations.get(api_provider.name, 0)
            self._provider_last_fingerprints.setdefault(api_provider.name, provider_fingerprint)

        await asyncio.to_thread(ensure_client_type_loaded, api_provider.client_type)
        with self._cache_lock:
            registration = self.client_registry.get(api_provider.client_type)
            if registration is None:
                raise KeyError(f"'{api_provider.client_type}' 类型的 Client 未注册")
            if (
                generation == self._cache_generation
                and provider_generation == self._provider_generations.get(api_provider.name, 0)
                and (cached := self._lookup_cached_client(api_provider.name, expected_fingerprint=provider_fingerprint))
            ):
                return cached

            initialization_key = (loop, api_provider.name, id(registration), generation, provider_generation)
            task = self._client_initializations.get(initialization_key)
            if task is None:

                async def initialize() -> BaseClient:
                    if registration.builtin:
                        client = await asyncio.to_thread(self._build_prepared_client, api_provider, registration)
                    else:
                        # 插件代理的工厂可能需要当前循环；宿主内不执行第三方 SDK 的构造。
                        client = registration.factory(api_provider)
                    with self._cache_lock:
                        if (
                            generation == self._cache_generation
                            and provider_generation == self._provider_generations.get(api_provider.name, 0)
                            and self.client_registry.get(api_provider.client_type) is registration
                        ):
                            self._store_cached_client(api_provider.name, client, fingerprint=provider_fingerprint)
                    return client

                task = asyncio.create_task(initialize(), name=f"llm.client_initialize:{api_provider.client_type}")
                self._client_initializations[initialization_key] = task

                def finish(completed: asyncio.Task[BaseClient]) -> None:
                    with self._cache_lock:
                        self._client_initializations.pop(initialization_key, None)
                    # 所有调用方均被取消时，也完整记录后台初始化异常。
                    if not completed.cancelled() and (error := completed.exception()) is not None:
                        logger.error("LLM 客户端初始化失败", exc_info=(type(error), error, error.__traceback__))

                task.add_done_callback(finish)

        # 同一循环的并发请求共享初始化；取消单个请求不能取消其他请求使用的客户端。
        return await asyncio.shield(task)


client_registry = ClientRegistry()


def client_type_requires_base_url(client_type: str) -> bool:
    """按已注册客户端类或内置能力表判断该类型是否要求配置 `base_url`（不阻塞导入 SDK）。"""
    from . import builtin_client_requires_base_url

    normalized_client_type = str(client_type or "").strip()
    if not normalized_client_type:
        return True
    registration = client_registry.client_registry.get(normalized_client_type)
    if (
        registration is not None
        and isinstance(registration.factory, type)
        and issubclass(registration.factory, BaseClient)
    ):
        return registration.factory.requires_base_url
    return builtin_client_requires_base_url(normalized_client_type)
