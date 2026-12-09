"""
模型列表获取API路由

提供从各个 AI 厂商 API 获取可用模型列表的代理接口
"""

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple, cast

import asyncio
import io
import math
import os
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from openai import APIConnectionError, APIStatusError, APITimeoutError
from PIL import Image
from pydantic import BaseModel, Field, SecretStr

import httpx

from src.chat.replyer.creative_language import GROUP_REPLY_GUIDANCE
from src.common.i18n import get_locale
from src.common.logger import get_logger
from src.common.runtime_loop import run_on_main_loop
from src.config.config import CONFIG_DIR
from src.config.shared_models import read_effective_config
from src.config.model_configs import APIProvider, TaskConfig
from src.llm_models.exceptions import RespNotOkException, RespParseException
from src.llm_models.model_client import ensure_client_type_loaded
from src.llm_models.model_client.anthropic_client import build_anthropic_endpoint, build_anthropic_http_options
from src.llm_models.model_client.base_client import BaseClient, SpeechAudio, client_registry
from src.llm_models.model_client.openai_client import STEP_TTS_DEFAULT_VOICES, OpenaiClient
from src.llm_models.openai_compat import build_openai_compatible_client_config, normalize_openai_base_url
from src.llm_models.payload_content.context_item import ContextItem, ContextItemBuilder, RoleType
from src.llm_models.payload_content.tool_option import ToolCall, ToolDefinitionInput
from src.llm_models.request_snapshot import format_request_snapshot_log_info
from src.llm_models.utils_model import LLMOrchestrator, LLMResponseResult
from src.webui.services.thinking_probe import ThinkingProbeRequest, ThinkingProbeResponse, probe_thinking
from src.common.http_client import get_shared_ssl_context_async
from src.common.network_security import validate_public_url
from src.common.prompt_i18n import load_prompt

logger = get_logger("webui")


class _ClosableClient(Protocol):
    async def close(self) -> None: ...


class _OpenAISpeechClient(Protocol):
    client: _ClosableClient

    async def synthesize_speech(self, model: str, text: str, voice_id: str | None) -> SpeechAudio: ...


router = APIRouter(prefix="/models", tags=["models"])
# 模型获取器配置
MODEL_FETCHER_CONFIG = {
    # OpenAI 兼容格式的提供商
    "openai": {
        "endpoint": "/models",
        "parser": "openai",
    },
    # OpenAI Responses API 与 Chat Completions 共用模型列表格式
    "openai_responses": {
        "endpoint": "/models",
        "parser": "openai",
    },
    "anthropic": {
        "endpoint": "/models",
        "parser": "openai",
    },
    # Gemini 格式
    "gemini": {
        "endpoint": "/models",
        "parser": "gemini",
    },
}

MODEL_TEST_IMAGE_BASE64 = (
    "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAAAXNSR0IArs4c6QAAAARn"
    "QU1BAACxjwv8YQUAAAAJcEhZcwAADsMAAA7DAcdvqGQAAABBSURBVFhH7c6hDQAgDEXB"
    "DstKjMkM4GsQBIq4Js9U/Fy0PmZlkR+vAwAA2AJOL+/lAAAAAAAAAP4H3A4AAKAcsAB+"
    "y6u1cyDAxAAAAABJRU5ErkJggg=="
)
MODEL_TEST_TOOL_NAME = "maibot_model_test_report"


class ModelTestRequest(BaseModel):
    """单个模型测试请求。"""

    model_name: str = Field(..., min_length=1, description="model_config.toml 中定义的模型名称")


class ModelTestToolCall(BaseModel):
    """模型测试返回的工具调用摘要。"""

    id: str
    name: str
    arguments: Dict[str, Any] = Field(default_factory=dict)


class ModelTestEmbeddingPair(BaseModel):
    """嵌入对比测试的单组相似度结果。"""

    label: str
    """对比说明，例如「相近文本」「不同图片」。"""

    similarity: float
    """两组向量的余弦相似度，保留 4 位小数。"""


class ModelTestResponse(BaseModel):
    """单个模型测试响应。"""

    success: bool
    model_name: str
    visual_tested: bool
    tool_call_ok: bool
    response: str = ""
    reasoning: str = ""
    tool_calls: List[ModelTestToolCall] = Field(default_factory=list)
    latency_ms: float | None = None
    error: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    test_kind: str = "chat"
    """测试类型：`chat` / `replyer` / `text_embedding` / `image_embedding`。"""
    embedding_dimension: int | None = None
    """嵌入向量维度；仅嵌入测试返回。"""
    embedding_pairs: List[ModelTestEmbeddingPair] = Field(default_factory=list)
    """嵌入对比相似度结果；仅嵌入测试返回。"""


class _SingleModelTestOrchestrator(LLMOrchestrator):
    """复用 LLM 调度器，但将 WebUI 测试请求限制到单个模型。"""

    def __init__(self, model_name: str, *, replyer_test: bool = False) -> None:
        self._model_test_task_config = TaskConfig(
            model_list=[model_name],
            max_tokens=512,
            temperature=0.7,
            selection_strategy="sequential",
            hard_timeout=90.0,
        )
        super().__init__(
            task_name="replyer" if replyer_test else "webui_model_test",
            request_type="webui_model_test",
        )

    def _get_task_config_or_raise(self) -> TaskConfig:
        return self._model_test_task_config


@router.get("/client-types")
def get_registered_client_types():
    """返回当前主程序与插件已注册的 LLM Provider client_type。"""
    for client_type in MODEL_FETCHER_CONFIG:
        ensure_client_type_loaded(client_type)

    client_types = []
    for registration in client_registry.client_registry.copy().values():
        client_types.append(
            {
                "client_type": registration.client_type,
                "owner_plugin_id": registration.owner_plugin_id,
                "version": registration.version,
                "description": registration.description,
                "builtin": registration.builtin,
                "formats": registration.formats.model_dump(),
            }
        )

    client_types.sort(key=lambda item: (not item["builtin"], item["client_type"]))
    return {
        "success": True,
        "client_types": client_types,
        "count": len(client_types),
    }


@router.post("/probe-thinking", response_model=ThinkingProbeResponse)
async def probe_model_thinking(request: ThinkingProbeRequest, http_request: Request) -> ThinkingProbeResponse:
    """探测未保存模型的思考开关，凭证仅从已保存的厂商配置读取。"""
    provider_config = await asyncio.to_thread(_get_provider_config, request.api_provider)
    if provider_config is None:
        raise HTTPException(status_code=404, detail="未找到 API 提供商，请先保存厂商配置")
    if provider_config.get("client_type", "openai") not in {"openai", "openai_responses"}:
        raise HTTPException(status_code=400, detail="自动测试仅支持 OpenAI Chat Completions 和 Responses 兼容客户端")
    try:
        provider = APIProvider(**provider_config)
    except ValueError as error:
        raise HTTPException(status_code=400, detail="API 提供商配置无效，请检查厂商设置") from error
    if not provider.base_url:
        raise HTTPException(status_code=400, detail="API 提供商缺少基础地址")
    try:
        return await probe_thinking(provider, request, should_stop=http_request.is_disconnected)
    except ValueError as error:
        # URL 校验错误可能包含带密钥的查询参数，避免把配置原文返回浏览器。
        raise HTTPException(status_code=400, detail="无法测试此厂商地址或请求参数，请检查配置") from error


class SpeechPreviewRequest(BaseModel):
    model_identifier: str
    voice_id: str = ""
    api_provider: Optional[str] = Field(default=None, min_length=1)
    draft_api_key: Optional[SecretStr] = None


async def _preview_audio(provider: APIProvider, request: SpeechPreviewRequest) -> SpeechAudio:
    text = "你好，我是麦麦，很高兴和你聊天。"
    if provider.client_type in {"openai", "openai_responses"}:
        client = cast(_OpenAISpeechClient, await asyncio.to_thread(OpenaiClient, provider))
        try:
            return await client.synthesize_speech(request.model_identifier, text, request.voice_id)
        finally:
            await client.client.close()

    async def invoke_plugin() -> SpeechAudio:
        registration = client_registry.client_registry.get(provider.client_type)
        if registration is None or request.model_identifier not in registration.formats.tts:
            raise ValueError("插件未加载或没有声明此语音合成模板")
        plugin = await client_registry.get_client_class_instance_async(provider)
        return await plugin.synthesize_speech(request.model_identifier, text, request.voice_id)

    return await run_on_main_loop(invoke_plugin())


@router.post("/preview-speech", response_class=Response)
async def preview_speech(request: SpeechPreviewRequest) -> Response:
    """直接试听当前表单音色，新连接仅向模板的官方地址发送密钥。"""
    if (request.api_provider is None) == (request.draft_api_key is None):
        raise HTTPException(status_code=400, detail="请选择已有提供商，或填写新连接的 API Key")
    if request.draft_api_key is not None:
        if request.model_identifier == "deepseek-tts":
            official_url = "https://api.deepseek.com"
        elif request.model_identifier in STEP_TTS_DEFAULT_VOICES:
            official_url = "https://api.stepfun.com/v1"
        else:
            raise HTTPException(status_code=400, detail="插件模板请使用已保存的提供商连接")
        key = request.draft_api_key.get_secret_value().strip()
        if not key:
            raise HTTPException(status_code=400, detail="请填写 API Key")
        provider = APIProvider(name="语音试听", base_url=official_url, api_key=key)
    else:
        provider_name = request.api_provider
        if provider_name is None:
            raise HTTPException(status_code=400, detail="请选择已有提供商，或填写新连接的 API Key")
        saved = await asyncio.to_thread(_get_provider_config, provider_name)
        if saved is None:
            raise HTTPException(status_code=404, detail="找不到所选提供商")
        provider = APIProvider(**saved)
    try:
        async with asyncio.timeout(60):
            audio = await _preview_audio(provider, request)
    except RespParseException as exc:
        raise HTTPException(status_code=502, detail="插件语音合成失败，请查看插件日志") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (APITimeoutError, TimeoutError) as exc:
        raise HTTPException(status_code=504, detail="语音试听请求超时") from exc
    except APIStatusError as exc:
        raise HTTPException(status_code=502, detail=f"语音厂商返回 HTTP {exc.status_code}，请检查账号、模型及音色权限") from exc
    except APIConnectionError as exc:
        raise HTTPException(status_code=502, detail="无法连接语音厂商") from exc
    return Response(audio.data, media_type=audio.media_type, headers={"Cache-Control": "no-store"})


@router.post("/test-model", response_model=ModelTestResponse)
async def test_model_capability(request: ModelTestRequest):
    """测试单个模型的文本、tool call 与可选视觉能力。"""
    model_name = request.model_name.strip()
    model_config = await asyncio.to_thread(_get_model_config, model_name)
    if model_config is None:
        raise HTTPException(status_code=404, detail=f"未找到模型: {model_name}")

    # 按升级后持久化的显式类型选择测试接口，缺失或非法类型直接报错。
    model_type = model_config["model_type"]
    if model_type == "tts":
        raise HTTPException(status_code=400, detail="请在模型编辑卡片中试听音色")
    if model_type == "asr":
        raise HTTPException(status_code=400, detail="请在语音识别任务中选用该服务并发送语音消息验证转写")
    if model_type == "image_embedding":
        return await _test_image_embedding_model(model_name)
    if model_type == "embedding":
        return await _test_text_embedding_model(model_name)
    if model_type != "llm":
        raise ValueError(f"模型 {model_name} 的 model_type 无效: {model_type}")

    replyer_test = _is_replyer_test_model(model_config)
    visual_enabled = not replyer_test and bool(model_config.get("visual", False))
    start_time = time.time()
    try:
        orchestrator = (
            _SingleModelTestOrchestrator(model_name=model_name, replyer_test=True)
            if replyer_test
            else _SingleModelTestOrchestrator(model_name=model_name)
        )
        context_factory = (
            await asyncio.to_thread(_build_replyer_test_context_factory)
            if replyer_test
            else _build_model_test_context_factory(visual_enabled)
        )
        result = await orchestrator.generate_response_with_context_async(
            context_factory=context_factory,
            max_tokens=512,
            model_name=model_name,
            tools=None if replyer_test else _build_model_test_tools(),
        )
        latency_ms = round((time.time() - start_time) * 1000, 2)
        return _build_model_test_response(
            model_name=model_name,
            visual_tested=visual_enabled,
            latency_ms=latency_ms,
            result=result,
            test_kind="replyer" if replyer_test else "chat",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"模型测试失败: model={model_name}, error={e}", exc_info=True)
        latency_ms = round((time.time() - start_time) * 1000, 2)
        return _build_model_test_response(
            model_name=model_name,
            visual_tested=visual_enabled,
            latency_ms=latency_ms,
            error=_format_model_test_error(e),
            test_kind="replyer" if replyer_test else "chat",
        )


def _normalize_url(url: str) -> str:
    """规范化 URL（去掉尾部斜杠）。"""
    return normalize_openai_base_url(url) if url else ""


def _parse_openai_response(data: Dict) -> List[Dict]:
    """
    解析 OpenAI 格式的模型列表响应

    格式: { "data": [{ "id": "gpt-4", "object": "model", ... }] }
    """
    if "data" not in data or not isinstance(data["data"], list):
        return []

    return [
        {
            "id": model["id"],
            "name": model.get("name") or model.get("display_name") or model["id"],
            "owned_by": model.get("owned_by", ""),
        }
        for model in data["data"]
        if isinstance(model, dict) and "id" in model
    ]


def _parse_gemini_response(data: Dict) -> List[Dict]:
    """
    解析 Gemini 格式的模型列表响应

    格式: { "models": [{ "name": "models/gemini-pro", "displayName": "Gemini Pro", ... }] }
    """
    models = []
    if "models" in data and isinstance(data["models"], list):
        for model in data["models"]:
            if isinstance(model, dict) and "name" in model:
                # Gemini 的 name 格式是 "models/gemini-pro"，我们只取后面部分
                model_id = model["name"]
                if model_id.startswith("models/"):
                    model_id = model_id[7:]  # 去掉 "models/" 前缀
                models.append(
                    {
                        "id": model_id,
                        "name": model.get("displayName") or model_id,
                        "owned_by": "google",
                    }
                )
    return models


def _provider_models_url(base_url: str, endpoint: str, client_type: str) -> str | httpx.URL:
    if client_type != "anthropic":
        return f"{base_url}{endpoint}"

    base = httpx.URL(base_url)
    if (
        endpoint == "/models"
        and base.scheme == "https"
        and base.host == "api.deepseek.com"
        and base.port is None
        and base.path.rstrip("/") in {"/anthropic", "/anthropic/v1"}
    ):
        # DeepSeek 的 Messages 模型共用官方 /models 接口。
        return base.copy_with(path="/models")

    return build_anthropic_endpoint(base_url, endpoint)


async def _fetch_models_from_provider(
    base_url: str,
    api_key: str,
    endpoint: str,
    parser: str,
    client_type: str = "openai",
    auth_type: str = "bearer",
    auth_header_name: str = "Authorization",
    auth_header_prefix: str = "Bearer",
    auth_query_name: str = "api_key",
    default_headers: Optional[Dict[str, str]] = None,
    default_query: Optional[Dict[str, str]] = None,
) -> List[Dict]:
    """从提供商 API 获取模型列表。

    Args:
        base_url: 提供商的基础 URL。
        api_key: API 密钥。
        endpoint: 获取模型列表的端点。
        parser: 响应解析器类型。
        client_type: 客户端类型。
        auth_type: OpenAI 兼容接口的鉴权方式。
        auth_header_name: Header 鉴权时使用的请求头名称。
        auth_header_prefix: Header 鉴权时使用的请求头前缀。
        auth_query_name: Query 鉴权时使用的查询参数名称。
        default_headers: 默认附带的请求头。
        default_query: 默认附带的查询参数。

    Returns:
        List[Dict]: 解析后的模型列表。
    """
    try:
        base_url = validate_public_url(_normalize_url(base_url), require_public_network=False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    url = _provider_models_url(base_url, endpoint, client_type)

    # 根据客户端类型设置请求头
    headers = {}
    params = {}

    if client_type == "gemini":
        # Gemini 使用 URL 参数传递 API Key
        if api_key:
            params["key"] = api_key
    else:
        provider = APIProvider(
            name="webui-model-fetcher",
            base_url=base_url,
            api_key=api_key,
            client_type=client_type,
            auth_type=auth_type,
            auth_header_name=auth_header_name,
            auth_header_prefix=auth_header_prefix,
            auth_query_name=auth_query_name,
            default_headers=default_headers or {},
            default_query=default_query or {},
        )
        if client_type == "anthropic":
            headers, params = build_anthropic_http_options(provider)
        else:
            client_config = build_openai_compatible_client_config(provider)
            headers.update(client_config.default_headers)
            params.update(client_config.default_query)
            # httpx 不像 OpenAI SDK 自动注入默认 Bearer 认证头。
            if client_config.api_key and "Authorization" not in headers:
                headers["Authorization"] = f"Bearer {client_config.api_key}"

    try:
        # 复用共享 SSLContext，避免每次获取模型列表都重新加载整套 CA 证书（实测约 5s/次）
        async with httpx.AsyncClient(verify=await get_shared_ssl_context_async(), timeout=30.0) as client:
            response = await client.get(url, headers=headers, params=params)
            response.raise_for_status()
            data = response.json()
    except httpx.TimeoutException as e:
        raise HTTPException(status_code=504, detail="请求超时，请稍后重试") from e
    except httpx.HTTPStatusError as e:
        # 注意：使用 502 Bad Gateway 而不是原始的 401/403，
        # 因为前端的 fetchWithAuth 会把 401 当作 WebUI 认证失败处理
        if e.response.status_code == 401:
            raise HTTPException(status_code=502, detail="API Key 无效或已过期") from e
        elif e.response.status_code == 403:
            raise HTTPException(status_code=502, detail="没有权限访问模型列表，请检查 API Key 权限") from e
        elif e.response.status_code == 404:
            raise HTTPException(status_code=502, detail="该提供商不支持获取模型列表") from e
        else:
            raise HTTPException(
                status_code=502, detail=f"上游服务请求失败 ({e.response.status_code}): {e.response.text[:200]}"
            ) from e
    except Exception as e:
        logger.error(f"获取模型列表失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取模型列表失败: {str(e)}") from e

    # 根据解析器类型解析响应
    if parser == "openai":
        return _parse_openai_response(data)
    elif parser == "gemini":
        return _parse_gemini_response(data)
    else:
        raise HTTPException(status_code=400, detail=f"不支持的解析器类型: {parser}")


def _get_provider_config(provider_name: str) -> Optional[Dict]:
    """
    从 model_config.toml 获取指定提供商的配置

    Args:
        provider_name: 提供商名称

    Returns:
        提供商配置，如果未找到则返回 None
    """
    config_path = os.path.join(CONFIG_DIR, "model_config.toml")
    if not os.path.exists(config_path):
        return None

    try:
        config_data = read_effective_config(Path(config_path))

        providers = config_data.get("api_providers", [])
        provider = next((provider for provider in providers if provider.get("name") == provider_name), None)
        return dict(provider) if provider is not None else None
    except Exception as e:
        logger.error(f"读取提供商配置失败: {e}")
        return None


def _get_model_config(model_name: str) -> Optional[Dict]:
    """
    从 model_config.toml 获取指定模型的配置。

    Args:
        model_name: 模型名称。

    Returns:
        模型配置，如果未找到则返回 None。
    """
    config_path = os.path.join(CONFIG_DIR, "model_config.toml")
    if not os.path.exists(config_path):
        return None

    try:
        config_data = read_effective_config(Path(config_path))

        models = config_data.get("models", [])
        model = next((model for model in models if model.get("name") == model_name), None)
        return dict(model) if model is not None else None
    except Exception as e:
        logger.error(f"读取模型配置失败: {e}")
        return None


_EMBEDDING_TEST_TEXTS = ("今天天气真好", "今日天气十分晴朗", "猫在键盘上散步")
"""嵌入测试样例文本：前两句语义相近，用于对比相近/无关文本的相似度差异。"""


def _build_solid_png(color: Tuple[int, int, int]) -> bytes:
    """生成指定颜色的纯色 PNG 测试图片。"""
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _cosine_similarity(left: List[float], right: List[float]) -> float:
    """计算两个嵌入向量的余弦相似度，保留 4 位小数。"""
    if len(left) != len(right):
        raise ValueError(f"两次嵌入返回的向量维度不一致: {len(left)} vs {len(right)}")
    dot_product = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return round(dot_product / (left_norm * right_norm), 4)


async def _test_text_embedding_model(model_name: str) -> ModelTestResponse:
    """对文本嵌入模型执行嵌入测试，并对比相近/无关文本的相似度。"""
    start_time = time.time()
    try:
        orchestrator = _SingleModelTestOrchestrator(model_name=model_name)
        embeddings = []
        for text in _EMBEDDING_TEST_TEXTS:
            result = await orchestrator.get_embedding(text)
            embeddings.append(result.embedding)
        dimension = len(embeddings[0])
        return ModelTestResponse(
            success=True,
            model_name=model_name,
            visual_tested=False,
            tool_call_ok=False,
            response=f"嵌入向量维度: {dimension}",
            latency_ms=round((time.time() - start_time) * 1000, 2),
            test_kind="text_embedding",
            embedding_dimension=dimension,
            embedding_pairs=[
                ModelTestEmbeddingPair(
                    label=f"相近文本：「{_EMBEDDING_TEST_TEXTS[0]}」×「{_EMBEDDING_TEST_TEXTS[1]}」",
                    similarity=_cosine_similarity(embeddings[0], embeddings[1]),
                ),
                ModelTestEmbeddingPair(
                    label=f"无关文本：「{_EMBEDDING_TEST_TEXTS[0]}」×「{_EMBEDDING_TEST_TEXTS[2]}」",
                    similarity=_cosine_similarity(embeddings[0], embeddings[2]),
                ),
            ],
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"嵌入模型测试失败: model={model_name}, error={e}", exc_info=True)
        return ModelTestResponse(
            success=False,
            model_name=model_name,
            visual_tested=False,
            tool_call_ok=False,
            latency_ms=round((time.time() - start_time) * 1000, 2),
            error=_format_model_test_error(e),
            test_kind="text_embedding",
        )


async def _test_image_embedding_model(model_name: str) -> ModelTestResponse:
    """对图片嵌入模型发送测试图片，并对比相同/不同图片的相似度。"""
    start_time = time.time()
    try:
        orchestrator = _SingleModelTestOrchestrator(model_name=model_name)
        red_png = _build_solid_png((196, 42, 42))
        blue_png = _build_solid_png((42, 68, 196))
        red_first = await orchestrator.get_image_embedding(
            red_png,
            mime_type="image/png",
            preprocess_version="webui_model_test_v1",
        )
        red_second = await orchestrator.get_image_embedding(
            red_png,
            mime_type="image/png",
            preprocess_version="webui_model_test_v1",
        )
        blue = await orchestrator.get_image_embedding(
            blue_png,
            mime_type="image/png",
            preprocess_version="webui_model_test_v1",
        )
        dimension = len(red_first.embedding)
        return ModelTestResponse(
            success=True,
            model_name=model_name,
            visual_tested=False,
            tool_call_ok=False,
            response=f"图片嵌入向量维度: {dimension}",
            latency_ms=round((time.time() - start_time) * 1000, 2),
            test_kind="image_embedding",
            embedding_dimension=dimension,
            embedding_pairs=[
                ModelTestEmbeddingPair(
                    label="相同图片（一致性）",
                    similarity=_cosine_similarity(red_first.embedding, red_second.embedding),
                ),
                ModelTestEmbeddingPair(
                    label="不同图片（区分度）",
                    similarity=_cosine_similarity(red_first.embedding, blue.embedding),
                ),
            ],
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"图片嵌入模型测试失败: model={model_name}, error={e}", exc_info=True)
        return ModelTestResponse(
            success=False,
            model_name=model_name,
            visual_tested=False,
            tool_call_ok=False,
            latency_ms=round((time.time() - start_time) * 1000, 2),
            error=_format_model_test_error(e),
            test_kind="image_embedding",
        )


def _format_model_test_error(error: Exception) -> str:
    """格式化模型测试的完整诊断信息。

    常规 LLM 调用为了面向用户展示，会将 HTTP 错误映射为“参数不正确”等摘要。
    模型测试用于排查配置，因此需要同时保留 HTTP 状态、上游响应、
    底层异常与已脱敏的请求快照信息。
    """
    lines = [f"错误类型: {type(error).__name__}", f"错误摘要: {error}"]

    if isinstance(error, RespNotOkException):
        lines.insert(1, f"HTTP 状态码: {error.status_code}")
        upstream_detail = str(error.message or "").strip()
        if upstream_detail and upstream_detail != str(error):
            lines.append(f"上游返回:\n{upstream_detail}")

    cause = error.__cause__
    if cause is not None:
        lines.append(f"底层异常: {type(cause).__name__}: {cause}")

    snapshot_info = format_request_snapshot_log_info(error).strip()
    if snapshot_info:
        lines.append(snapshot_info)

    return "\n".join(lines)


def _is_replyer_test_model(model_config: Dict[str, Any]) -> bool:
    """按模型标识识别专用回复模型，允许修改显示名称或提供商名称。"""
    identifier = model_config["model_identifier"].lower().replace("-", "_")
    return identifier in {"v2p1_raw", "v2p1_contract"} or "mai_replier" in identifier


def _build_replyer_test_context_factory() -> Callable[[BaseClient], List[ContextItem]]:
    """用 Mai Replier 专用模板模拟一轮群聊，只验证文本回复。"""
    prompt = load_prompt(
        "reply_group_mai_replier",
        extra_info_block="",
        expression_habits_block="",
        bot_name="麦麦",
        time_block="现在是周末下午。",
        dialogue_prompt="小明：终于忙完了，准备出去散散步\n小红：今天阳光不错，正好出去透透气",
        reply_target_block="你准备参与这段聊天",
        planner_reasoning="跟着大家聊聊周末散步，轻松自然地回应一句。",
        reply_guidance=GROUP_REPLY_GUIDANCE.get(
            get_locale(), GROUP_REPLY_GUIDANCE["zh-CN"],
        )["简短表达"],
        reply_style="用日常口语简短回复。",
    )
    items: List[ContextItem] = [
        ContextItemBuilder().set_role(RoleType.System).add_text_content(
            "你叫麦麦，是一个说话自然、随和的群友。"
        ).build(),
        ContextItemBuilder().set_role(RoleType.User).add_text_content(prompt).build(),
    ]

    def context_factory(client: BaseClient) -> List[ContextItem]:
        return items

    return context_factory


def _build_model_test_prompt(visual_enabled: bool) -> str:
    """构造单模型测试提示词。"""
    image_instruction = (
        "本次消息还附带了一张测试图片，请在工具参数 saw_image 中填 true，并简要描述图片。"
        if visual_enabled
        else "本次消息没有附带图片，请在工具参数 saw_image 中填 false。"
    )
    return (
        "你正在执行 MaiBot WebUI 的单模型能力测试。\n"
        "测试目标：确认模型可以读取普通文本，并可以按工具定义发起 tool call。\n"
        f"{image_instruction}\n"
        f"请必须调用工具 {MODEL_TEST_TOOL_NAME}，不要只用普通文本回答。\n"
        "工具参数要求：status 填 ok，echo 填 maibot model test。"
    )


def _build_model_test_tools() -> List[ToolDefinitionInput]:
    """构造模型测试使用的工具定义。"""
    return [
        {
            "name": MODEL_TEST_TOOL_NAME,
            "description": "回报 MaiBot WebUI 模型测试结果。",
            "parameters_schema": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "测试状态，成功时填 ok。",
                        "enum": ["ok"],
                    },
                    "echo": {
                        "type": "string",
                        "description": "文本回显，固定填 maibot model test。",
                    },
                    "saw_image": {
                        "type": "boolean",
                        "description": "本次请求中是否包含并识别了测试图片。",
                    },
                    "image_summary": {
                        "type": "string",
                        "description": "如果包含图片，简短描述图片内容；未包含图片时留空。",
                    },
                },
                "required": ["status", "echo", "saw_image"],
            },
        }
    ]


def _build_model_test_context_factory(visual_enabled: bool):
    """构造可按客户端图片格式能力生成消息的工厂。"""

    def context_factory(client) -> List[ContextItem]:
        builder = ContextItemBuilder().add_text_content(_build_model_test_prompt(visual_enabled))
        if visual_enabled:
            builder.add_image_content(
                image_format="png",
                image_base64=MODEL_TEST_IMAGE_BASE64,
                support_formats=client.get_support_image_formats(),
            )
        message: ContextItem = builder.build()
        return [message]

    return context_factory


def _serialize_model_test_tool_calls(tool_calls: List[ToolCall] | None) -> List[ModelTestToolCall]:
    """将内部工具调用对象转换为 WebUI 响应结构。"""
    return [
        ModelTestToolCall(
            id=tool_call.call_id,
            name=tool_call.func_name,
            arguments=tool_call.args or {},
        )
        for tool_call in (tool_calls or [])
    ]


def _build_model_test_response(
    *,
    model_name: str,
    visual_tested: bool,
    latency_ms: float | None,
    result: LLMResponseResult | None = None,
    error: str | None = None,
    test_kind: str = "chat",
) -> ModelTestResponse:
    """根据 LLM 调用结果构造模型测试响应。"""
    tool_calls = _serialize_model_test_tool_calls(result.tool_calls if result is not None else None)
    tool_call_ok = any(tool_call.name == MODEL_TEST_TOOL_NAME for tool_call in tool_calls)
    replyer_ok = result is not None and bool(result.response.strip())
    success = result is not None and (replyer_ok if test_kind == "replyer" else tool_call_ok) and not error
    if test_kind == "replyer" and result is not None and not replyer_ok and not error:
        error = "模拟 replyer 任务未返回回复正文"
    elif test_kind != "replyer" and result is not None and not tool_call_ok and not error:
        error = f"模型未按要求调用测试工具 {MODEL_TEST_TOOL_NAME}"

    return ModelTestResponse(
        success=success,
        test_kind=test_kind,
        model_name=result.model_name if result is not None and result.model_name else model_name,
        visual_tested=visual_tested,
        tool_call_ok=tool_call_ok,
        response=result.response if result is not None else "",
        reasoning=result.reasoning if result is not None else "",
        tool_calls=tool_calls,
        latency_ms=latency_ms,
        error=error,
        prompt_tokens=result.prompt_tokens if result is not None else 0,
        completion_tokens=result.completion_tokens if result is not None else 0,
        total_tokens=result.total_tokens if result is not None else 0,
    )


@router.get("/list")
async def get_provider_models(
    provider_name: str = Query(..., description="提供商名称"),
    parser: str = Query("openai", description="响应解析器类型 (openai | gemini)"),
    endpoint: str = Query("/models", description="获取模型列表的端点"),
):
    """获取指定提供商的可用模型列表。

    通过提供商名称查找配置，然后请求对应的模型列表端点。
    """
    # 获取提供商配置
    provider_config = _get_provider_config(provider_name)
    if not provider_config:
        raise HTTPException(status_code=404, detail=f"未找到提供商: {provider_name}")

    base_url = provider_config.get("base_url")
    api_key = provider_config.get("api_key", "")
    client_type = provider_config.get("client_type", "openai")

    if not base_url:
        raise HTTPException(status_code=400, detail="提供商配置缺少 base_url")

    resolved_endpoint = provider_config.get("model_list_endpoint", endpoint) if endpoint == "/models" else endpoint

    # 获取模型列表
    models = await _fetch_models_from_provider(
        base_url=base_url,
        api_key=api_key,
        endpoint=resolved_endpoint,
        parser=parser,
        client_type=client_type,
        auth_type=provider_config.get("auth_type", "bearer"),
        auth_header_name=provider_config.get("auth_header_name", "Authorization"),
        auth_header_prefix=provider_config.get("auth_header_prefix", "Bearer"),
        auth_query_name=provider_config.get("auth_query_name", "api_key"),
        default_headers=provider_config.get("default_headers", {}),
        default_query=provider_config.get("default_query", {}),
    )

    return {
        "success": True,
        "models": models,
        "provider": provider_name,
        "count": len(models),
    }


@router.get("/list-by-url")
async def get_models_by_url(
    base_url: str = Query(..., description="提供商的基础 URL"),
    api_key: str = Query("", description="API Key（无鉴权服务可留空）"),
    parser: str = Query("openai", description="响应解析器类型 (openai | gemini)"),
    endpoint: str = Query("/models", description="获取模型列表的端点"),
    client_type: str = Query("openai", description="客户端类型"),
    auth_type: str = Query("bearer", description="鉴权方式 (bearer | header | query | none)"),
    auth_header_name: str = Query("Authorization", description="Header 鉴权名称"),
    auth_header_prefix: str = Query("Bearer", description="Header 鉴权前缀"),
    auth_query_name: str = Query("api_key", description="Query 鉴权参数名"),
):
    """通过 URL 直接获取模型列表。"""
    models = await _fetch_models_from_provider(
        base_url=base_url,
        api_key=api_key,
        endpoint=endpoint,
        parser=parser,
        client_type=client_type,
        auth_type=auth_type,
        auth_header_name=auth_header_name,
        auth_header_prefix=auth_header_prefix,
        auth_query_name=auth_query_name,
    )

    return {
        "success": True,
        "models": models,
        "count": len(models),
    }


async def _test_provider_connection(
    base_url: str,
    api_key: Optional[str],
    client_type: str,
):
    """
    测试提供商连接状态

    分两步测试：
    1. 网络连通性测试：向 base_url 发送请求，检查是否能连接
    2. API Key 验证（可选）：如果提供了 api_key，尝试获取模型列表验证 Key 是否有效

    返回：
    - network_ok: 网络是否连通
    - api_key_valid: API Key 是否有效（仅在提供 api_key 时返回）
    - latency_ms: 响应延迟（毫秒）
    - error: 错误信息（如果有）
    """
    import time

    base_url = _normalize_url(base_url)
    if not base_url:
        raise HTTPException(status_code=400, detail="base_url 不能为空")

    try:
        base_url = validate_public_url(base_url, require_public_network=False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    result = {
        "network_ok": False,
        "api_key_valid": None,
        "latency_ms": None,
        "error": None,
        "http_status": None,
    }

    # 第一步：测试网络连通性
    try:
        start_time = time.time()
        # 复用共享 SSLContext，避免连接测试新建客户端时重新加载整套 CA 证书（实测约 5s/次）
        async with httpx.AsyncClient(
            verify=await get_shared_ssl_context_async(), timeout=10.0, follow_redirects=False
        ) as client:
            # 尝试 GET 请求 base_url（不需要 API Key）
            response = await client.get(base_url)
            latency = (time.time() - start_time) * 1000

            result["network_ok"] = True
            result["latency_ms"] = round(latency, 2)
            result["http_status"] = response.status_code

    except httpx.ConnectError as e:
        result["error"] = f"连接失败：无法连接到服务器 ({str(e)})"
        return result
    except httpx.TimeoutException:
        result["error"] = "连接超时：服务器响应时间过长"
        return result
    except httpx.RequestError as e:
        result["error"] = f"请求错误：{str(e)}"
        return result
    except Exception as e:
        result["error"] = f"未知错误：{str(e)}"
        return result

    # 第二步：如果提供了 API Key，验证其有效性
    if api_key:
        try:
            start_time = time.time()
            # 复用共享 SSLContext，避免校验 API Key 新建客户端时重新加载整套 CA 证书（实测约 5s/次）
            async with httpx.AsyncClient(
                verify=await get_shared_ssl_context_async(), timeout=15.0, follow_redirects=False
            ) as client:
                headers = {"Content-Type": "application/json"}
                params = {}

                if client_type == "gemini":
                    # Gemini 使用 URL 参数传递 API Key
                    params["key"] = api_key
                elif client_type == "anthropic":
                    headers, params = build_anthropic_http_options(
                        APIProvider(
                            name="webui-connection-test", base_url=base_url, api_key=api_key, client_type=client_type
                        )
                    )
                else:
                    # OpenAI 兼容格式使用 Authorization 头
                    headers["Authorization"] = f"Bearer {api_key}"

                # 尝试获取模型列表
                models_url = _provider_models_url(base_url, "/models", client_type)
                response = await client.get(models_url, headers=headers, params=params)

                if response.status_code == 200:
                    result["api_key_valid"] = True
                elif response.status_code in (401, 403):
                    result["api_key_valid"] = False
                    result["error"] = "API Key 无效或已过期"
                else:
                    # 其他状态码，可能是端点不支持，但 Key 可能是有效的
                    result["api_key_valid"] = None

        except Exception as e:
            # API Key 验证失败不影响网络连通性结果
            logger.warning(f"API Key 验证失败: {e}")
            result["api_key_valid"] = None

    return result


@router.get("/test-connection")
async def test_provider_connection(
    base_url: str = Query(..., description="提供商的基础 URL"),
    api_key: Optional[str] = Query(None, description="API Key（可选，用于验证 Key 有效性）"),
    client_type: str = Query("openai", description="客户端类型"),
):
    """测试指定厂商地址，支持本机与内网服务。"""
    return await _test_provider_connection(
        base_url=base_url,
        api_key=api_key,
        client_type=client_type,
    )


@router.post("/test-connection-by-name")
async def test_provider_connection_by_name(
    provider_name: str = Query(..., description="提供商名称"),
):
    """
    通过提供商名称测试连接（从配置文件读取信息）
    """
    # 配置文件读取交给线程，避免阻塞 WebUI 事件循环。
    def read_config() -> Dict[str, Any]:
        model_config_path = os.path.join(CONFIG_DIR, "model_config.toml")
        if not os.path.exists(model_config_path):
            raise HTTPException(status_code=404, detail="配置文件不存在")
        return read_effective_config(Path(model_config_path))

    config = await asyncio.to_thread(read_config)

    # 查找提供商
    providers = config.get("api_providers", [])
    provider = next((item for item in providers if item.get("name") == provider_name), None)

    if not provider:
        raise HTTPException(status_code=404, detail=f"未找到提供商: {provider_name}")

    base_url = provider.get("base_url", "")
    api_key = provider.get("api_key", "")
    client_type = provider.get("client_type", "openai")

    if not base_url:
        raise HTTPException(status_code=400, detail="提供商配置缺少 base_url")

    if _normalize_url(base_url).lower() == "https://openzako.ai/v1":
        # 专用回复服务通过实际生成验证连接，不依赖 /models 或工具调用能力。
        candidates = [
            model for model in config.get("models", [])
            if model.get("api_provider") == provider_name
            and model.get("model_type") == "llm"
            and _is_replyer_test_model(model)
        ]
        if not candidates:
            raise HTTPException(status_code=400, detail="请先为麦麦特调回复添加一个回复模型")
        model = next((item for item in candidates if item["model_identifier"] == "mai_replier"), candidates[0])
        result = await test_model_capability(ModelTestRequest(model_name=model["name"]))
        return {
            "network_ok": result.success,
            "api_key_valid": result.success,
            "latency_ms": result.latency_ms,
            "error": result.error,
            "http_status": None,
        }

    # 调用测试接口
    return await _test_provider_connection(
        base_url=base_url,
        api_key=api_key if api_key else None,
        client_type=client_type,
    )
