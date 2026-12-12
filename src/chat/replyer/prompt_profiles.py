"""Maisaka 回复器与 WebUI 模型测试共用的回复模板档位注册表。"""

from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Sequence, Tuple
from urllib.parse import urlsplit

from src.config.model_configs import ModelInfo
from src.llm_models.openai_compat import normalize_openai_base_url

REPLY_PROMPT_PROFILE = "reply"
"""默认通用聊天回复模板档位。"""

MAI_REPLIER_PROMPT_PROFILE = "mai_replier"
"""麦麦特调（专用回复模型）模板档位。"""

DOCUMENT_PROMPT_PROFILE = "document"
"""长文写作（DocumentReplyGenerator）模板档位。"""


@dataclass(frozen=True)
class ReplyPromptProfileSpec:
    """单个聊天回复模板档位的能力声明、模型匹配规则与连接测试策略。"""

    name: str
    uses_mai_replier_templates: bool = False
    allows_super_creative_mode: bool = True
    uses_expression_habits: bool = True
    generation_dependencies: Tuple[str, ...] = ()
    blocked_phrases: Tuple[str, ...] = ()
    blocked_phrase_retry_reason: str = ""
    matches_model: Callable[[str, str], bool] | None = None
    dedicated_connection_test_hosts: Tuple[str, ...] = ()
    dedicated_connection_test_empty_error: str = ""
    preferred_test_model_identifiers: Tuple[str, ...] = ()


_REPLY_PROMPT_PROFILES: Dict[str, ReplyPromptProfileSpec] = {}


def register_reply_prompt_profile(spec: ReplyPromptProfileSpec) -> None:
    """注册一个聊天回复模板档位。"""
    normalized_name = spec.name.strip().lower()
    if not normalized_name:
        raise ValueError("聊天回复模板档位名称不能为空")
    _REPLY_PROMPT_PROFILES[normalized_name] = spec


def get_reply_prompt_profile(name: str) -> ReplyPromptProfileSpec:
    """按名称获取已注册的聊天回复模板档位；未知档位直接报错。"""
    normalized_name = name.strip().lower() if isinstance(name, str) else ""
    spec = _REPLY_PROMPT_PROFILES.get(normalized_name)
    if spec is None:
        raise ValueError(f"不支持的聊天回复模板模式：{name}")
    return spec


def normalize_reply_model_token(value: str) -> str:
    """统一规范化模型名称/标识中的分隔符（`_` 与 `-` 等价）。"""
    return value.strip().lower().replace("_", "-")


def _extract_model_descriptor(model: ModelInfo | Mapping[str, Any]) -> Tuple[str, str, Mapping[str, Any]]:
    if isinstance(model, ModelInfo):
        return model.name, model.model_identifier, model.extra_params
    raw_extra = model.get("extra_params")
    extra_params = raw_extra if isinstance(raw_extra, Mapping) else {}
    return str(model.get("name") or ""), str(model.get("model_identifier") or ""), extra_params


def resolve_reply_prompt_profile(model: ModelInfo | Mapping[str, Any] | None) -> ReplyPromptProfileSpec:
    """按模型配置解析回复模板档位（显式 `extra_params.prompt_profile` 优先于名称匹配）。"""
    if model is None:
        return get_reply_prompt_profile(REPLY_PROMPT_PROFILE)

    name, model_identifier, extra_params = _extract_model_descriptor(model)
    explicit_profile = extra_params.get("prompt_profile")
    if explicit_profile is not None:
        if not isinstance(explicit_profile, str) or not explicit_profile.strip():
            raise ValueError("extra_params.prompt_profile 必须是非空字符串")
        return get_reply_prompt_profile(explicit_profile)

    for spec in _REPLY_PROMPT_PROFILES.values():
        if spec.matches_model is not None and spec.matches_model(name, model_identifier):
            return spec

    return get_reply_prompt_profile(REPLY_PROMPT_PROFILE)


def is_dedicated_replyer_model(model: ModelInfo | Mapping[str, Any] | None) -> bool:
    """判断给定模型是否属于专用聊天回复档位。"""
    return resolve_reply_prompt_profile(model).uses_mai_replier_templates


def select_dedicated_replyer_test_model(
    base_url: str,
    models: Sequence[Mapping[str, Any]],
) -> Tuple[ReplyPromptProfileSpec, Mapping[str, Any] | None] | None:
    """匹配采用实际回复测试的专用服务地址，并挑出最适合探测的模型配置。"""
    parsed = urlsplit(normalize_openai_base_url(str(base_url or "")).lower())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.path.rstrip("/") != "/v1":
        return None
    hostname = parsed.hostname.lower()

    matched_spec: ReplyPromptProfileSpec | None = None
    for spec in _REPLY_PROMPT_PROFILES.values():
        if spec.dedicated_connection_test_hosts and hostname in {
            host.lower() for host in spec.dedicated_connection_test_hosts
        }:
            matched_spec = spec
            break
    if matched_spec is None:
        return None

    candidates = [
        model
        for model in models
        if model.get("model_type") == "llm" and resolve_reply_prompt_profile(model).name == matched_spec.name
    ]
    if not candidates:
        return matched_spec, None

    preferred_tokens = {normalize_reply_model_token(token) for token in matched_spec.preferred_test_model_identifiers}
    for candidate in candidates:
        identifier = normalize_reply_model_token(str(candidate.get("model_identifier") or ""))
        if identifier in preferred_tokens:
            return matched_spec, candidate
    return matched_spec, candidates[0]


def _matches_mai_replier_model(name: str, model_identifier: str) -> bool:
    tokens = (normalize_reply_model_token(name), normalize_reply_model_token(model_identifier))
    return any("mai-replier" in token or token in {"v2p1-contract", "v2p1-raw"} for token in tokens if token)


register_reply_prompt_profile(
    ReplyPromptProfileSpec(
        name=REPLY_PROMPT_PROFILE,
        uses_mai_replier_templates=False,
        allows_super_creative_mode=True,
        uses_expression_habits=True,
    )
)
register_reply_prompt_profile(
    ReplyPromptProfileSpec(
        name=MAI_REPLIER_PROMPT_PROFILE,
        uses_mai_replier_templates=True,
        allows_super_creative_mode=False,
        uses_expression_habits=False,
        generation_dependencies=("reply_target",),
        blocked_phrases=("发个句号", "一个句号"),
        blocked_phrase_retry_reason="上一次回复出现了异常的句号问话，请根据实际聊天内容重新生成回复。",
        matches_model=_matches_mai_replier_model,
        dedicated_connection_test_hosts=("openzako.ai",),
        dedicated_connection_test_empty_error="请先为麦麦特调回复添加一个回复模型",
        preferred_test_model_identifiers=("mai_replier",),
    )
)
register_reply_prompt_profile(
    ReplyPromptProfileSpec(
        name=DOCUMENT_PROMPT_PROFILE,
        uses_mai_replier_templates=False,
        allows_super_creative_mode=True,
        uses_expression_habits=True,
    )
)
