"""
配置管理API路由
"""

from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Dict, List, Literal, Tuple, Union, get_args, get_origin

from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

import asyncio
import copy
import json
import os
import re
import time
import types
import tomlkit

from src.common.atomic_file import quarantine_file, write_private
from src.common.logger import get_logger
from src.common.prompt_i18n import (
    clear_prompt_cache,
    extract_prompt_placeholders,
    get_builtin_prompt_name,
    get_custom_prompt_storage_name,
    iter_prompt_files,
    list_prompt_templates,
)
from src.common.paths import resource_path
from src.common.runtime_loop import run_on_main_loop
from src.config.config import CONFIG_DIR, MODEL_CONFIG_VERSION, Config, ModelConfig, PROJECT_ROOT, config_manager
from src.config.config_base import AttributeData, ConfigBase
from src.config.config_utils import BOT_CONFIG_WRITE_LOCK
from src.config.shared_settings import shared_settings_path, strip_shared_settings
from src.config.shared_models import (
    CATALOG_SECTIONS,
    catalog_revision,
    merge_catalog,
    missing_references,
    model_config_warnings,
    model_reference_changes,
    parse_catalog,
    read_catalog,
    read_catalog_bytes,
    shared_models_path,
    task_revision,
    update_task_references,
)
from src.config.config_upgrade_hooks import apply_config_upgrade_hooks
from src.config.model_configs import (
    APIProvider,
    ModelInfo,
    ModelTaskConfig,
)
from src.config.official_configs import (
    AMemorixConfig,
    BotConfig,
    ChatConfig,
    DebugConfig,
    EmojiConfig,
    ExpressionConfig,
    JargonConfig,
    LogConfig,
    MaimMessageConfig,
    MCPConfig,
    MessageReceiveConfig,
    PersonalityConfig,
    PluginConfig,
    PluginRuntimeConfig,
    ResponsePostProcessConfig,
    ResponseSplitterConfig,
    TelemetryConfig,
    VisualConfig,
    VoiceConfig,
    WebUIConfig,
)
from src.webui.config_schema import ConfigSchemaGenerator
from src.webui.utils.toml_utils import _update_toml_doc, config_revision, edit_bot_config, save_toml_with_format

logger = get_logger("webui")
_MODEL_CONFIG_LOCK = Lock()

# 模块级别的类型别名（解决 B008 ruff 错误）
ConfigBody = Annotated[Dict[str, Any], Body()]
SectionBody = Annotated[Any, Body()]
RawContentBody = Annotated[str, Body(embed=True)]
PathBody = Annotated[Dict[str, str], Body()]

router = APIRouter(prefix="/config", tags=["config"])
compat_router = APIRouter(prefix="/api/config", tags=["config-compat"])

PROMPTS_DIR = resource_path("prompts")
CUSTOM_PROMPTS_DIR = PROJECT_ROOT / "data" / "custom_prompts"
MAISAKA_PROMPT_PREVIEW_DIR = (PROJECT_ROOT / "logs" / "maisaka_prompt").resolve()
_SCHEMA_CACHE: Dict[str, Dict[str, Any]] = {}
_PROMPT_VERSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
_LEGACY_CUSTOM_PROMPT_VERSION_ID = "legacy-current"
_MODEL_CONFIG_VERSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")


async def _reload_model_config_after_save() -> None:
    """将刚保存的模型配置同步到运行时。"""

    if await run_on_main_loop(config_manager.reload_config(changed_scopes=["model"])):
        return
    raise HTTPException(status_code=500, detail="模型配置已保存，但运行时热重载失败，请检查日志")


class PromptValidationResult(BaseModel):
    """Prompt 参数校验结果。"""

    valid: bool = True
    missing_placeholders: List[str] = Field(default_factory=list)
    extra_placeholders: List[str] = Field(default_factory=list)
    message: str = ""


class PromptFileInfo(BaseModel):
    """Prompt 文件信息。"""

    name: str = Field(..., description="Prompt 文件名")
    relative_path: str = Field(..., description="相对于语言目录的模板路径，包含根分类和文件夹")
    size: int = Field(..., description="文件大小")
    modified_at: float = Field(..., description="最后修改时间戳")
    display_name: str = Field(default="", description="Prompt 展示名称")
    advanced: bool = Field(default=False, description="是否为高级 Prompt")
    kind: Literal["main", "instruction"] = Field(default="main", description="主要 Prompt 或指令 Prompt")
    description: str = Field(default="", description="Prompt 描述")
    customized: bool = Field(default=False, description="是否存在用户自定义覆盖")
    custom_version_count: int = Field(default=0, description="用户自定义版本数量")
    validation: PromptValidationResult = Field(default_factory=PromptValidationResult)


class PromptVersionInfo(BaseModel):
    """Prompt 自定义版本信息。"""

    id: str
    label: str
    created_at: float
    modified_at: float
    size: int
    active: bool = False


class PromptCatalogResponse(BaseModel):
    """Prompt 目录响应。"""

    success: bool = True
    languages: List[str]
    files: Dict[str, List[PromptFileInfo]]


class PromptFileResponse(BaseModel):
    """Prompt 文件内容响应。"""

    success: bool = True
    language: str
    filename: str
    content: str
    customized: bool = False
    active_version_id: str | None = None
    versions: List[PromptVersionInfo] = Field(default_factory=list)
    validation: PromptValidationResult = Field(default_factory=PromptValidationResult)


class PromptVersionFileResponse(PromptFileResponse):
    """Prompt 自定义版本内容响应。"""

    version_id: str


class PromptVersionListResponse(BaseModel):
    """Prompt 自定义版本列表响应。"""

    success: bool = True
    language: str
    filename: str
    active_version_id: str | None = None
    versions: List[PromptVersionInfo] = Field(default_factory=list)


class DefaultPromptUpdateRequest(BaseModel):
    """源码默认 Prompt 保存请求。"""

    content: str


class PromptUpdateRequest(BaseModel):
    """Prompt 保存请求。"""

    content: str
    version_id: str | None = None
    label: str = ""
    create_version: bool = False


class ModelConfigVersionInfo(BaseModel):
    """模型配置文件副本信息。"""

    id: str
    label: str
    created_at: float
    modified_at: float
    size: int
    active: bool = False
    inner_config_version: str | None = None
    valid: bool = True
    error: str | None = None


class ModelConfigVersionListResponse(BaseModel):
    """模型配置文件副本列表响应。"""

    success: bool = True
    active_version: ModelConfigVersionInfo
    versions: List[ModelConfigVersionInfo] = Field(default_factory=list)


class ModelConfigVersionCreateRequest(BaseModel):
    """模型配置文件副本创建请求。"""

    label: str = Field(default="", max_length=80, description="副本展示名称")


class ModelConfigVersionUpdateRequest(BaseModel):
    """模型配置文件副本更新请求。"""

    label: str = Field(..., min_length=1, max_length=80, description="副本展示名称")


class ModelConfigVersionSwitchRequest(BaseModel):
    """模型配置文件副本切换请求。"""

    archive_current: bool = Field(default=True, description="切换前是否归档当前启用配置")
    archive_label: str = Field(default="", max_length=80, description="当前配置归档副本名")


class ModelConfigVersionResponse(BaseModel):
    """单个模型配置文件副本操作响应。"""

    success: bool = True
    version: ModelConfigVersionInfo
    message: str = ""


def _get_cached_schema(cache_key: str, config_class: type[ConfigBase], include_nested: bool = True) -> Dict[str, Any]:
    schema = _SCHEMA_CACHE.get(cache_key)
    if schema is None:
        schema = ConfigSchemaGenerator.generate_config_schema(config_class, include_nested=include_nested)
        _SCHEMA_CACHE[cache_key] = schema
    return copy.deepcopy(schema)


def _safe_prompt_path(language: str, filename: str) -> Path:
    """校验并解析 prompts 下的文件路径。"""

    normalized_language = language.strip()
    normalized_filename = filename.strip()

    if not normalized_language or any(part in normalized_language for part in ("..", "/", "\\")):
        raise HTTPException(status_code=400, detail="无效的 Prompt 语言目录")
    if not normalized_filename.endswith(".prompt") or any(part in normalized_filename for part in ("..", "/", "\\")):
        raise HTTPException(status_code=400, detail="无效的 Prompt 文件名")

    prompt_name = get_builtin_prompt_name(normalized_filename.removesuffix(".prompt"))
    info = list_prompt_templates(locale=normalized_language, prompts_root=PROMPTS_DIR).get(prompt_name)
    if info is None or info.path.relative_to(PROMPTS_DIR.resolve()).parts[0] != normalized_language:
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")
    prompt_path = info.path.resolve()
    prompts_root = PROMPTS_DIR.resolve()
    try:
        prompt_path.relative_to(prompts_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Prompt 路径越界") from exc
    return prompt_path


def _safe_custom_prompt_path(language: str, filename: str) -> Path:
    """校验并解析 data/custom_prompts 下的用户覆盖文件路径。"""

    normalized_language = language.strip()
    normalized_filename = filename.strip()

    if not normalized_language or any(part in normalized_language for part in ("..", "/", "\\")):
        raise HTTPException(status_code=400, detail="无效的 Prompt 语言目录")
    if not normalized_filename.endswith(".prompt") or any(part in normalized_filename for part in ("..", "/", "\\")):
        raise HTTPException(status_code=400, detail="无效的 Prompt 文件名")

    storage_name = get_custom_prompt_storage_name(normalized_filename.removesuffix(".prompt"))
    prompt_path = (CUSTOM_PROMPTS_DIR / normalized_language / f"{storage_name}.prompt").resolve()
    custom_prompts_root = CUSTOM_PROMPTS_DIR.resolve()
    try:
        prompt_path.relative_to(custom_prompts_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Prompt 路径越界") from exc
    return prompt_path


def _safe_prompt_version_id(version_id: str) -> str:
    """校验 Prompt 自定义版本 ID。"""

    normalized_version_id = version_id.strip()
    if (
        not normalized_version_id
        or normalized_version_id in {".", ".."}
        or not _PROMPT_VERSION_ID_PATTERN.fullmatch(normalized_version_id)
    ):
        raise HTTPException(status_code=400, detail="无效的 Prompt 版本 ID")
    return normalized_version_id


def _safe_custom_prompt_versions_dir(language: str, filename: str) -> Path:
    """解析指定 Prompt 的自定义版本目录。"""

    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    versions_dir = custom_prompt_path.parent / ".versions" / custom_prompt_path.stem
    custom_prompts_root = CUSTOM_PROMPTS_DIR.resolve()
    resolved_versions_dir = versions_dir.resolve()
    try:
        resolved_versions_dir.relative_to(custom_prompts_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Prompt 版本路径越界") from exc
    return resolved_versions_dir


def _prompt_version_manifest_path(language: str, filename: str) -> Path:
    return _safe_custom_prompt_versions_dir(language, filename) / "manifest.json"


def _prompt_version_file_path(language: str, filename: str, version_id: str) -> Path:
    normalized_version_id = _safe_prompt_version_id(version_id)
    version_path = _safe_custom_prompt_versions_dir(language, filename) / f"{normalized_version_id}.prompt"
    versions_dir = _safe_custom_prompt_versions_dir(language, filename).resolve()
    resolved_version_path = version_path.resolve()
    try:
        resolved_version_path.relative_to(versions_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Prompt 版本路径越界") from exc
    return resolved_version_path


def _read_prompt_version_manifest(language: str, filename: str) -> Dict[str, Any]:
    manifest_path = _prompt_version_manifest_path(language, filename)
    if not manifest_path.exists():
        return {"active_version_id": None, "versions": []}

    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail=f"Prompt 版本清单损坏: {manifest_path}") from exc

    if not isinstance(raw_manifest, dict):
        raise HTTPException(status_code=500, detail=f"Prompt 版本清单格式错误: {manifest_path}")

    versions = raw_manifest.get("versions", [])
    if not isinstance(versions, list):
        versions = []

    return {
        "active_version_id": raw_manifest.get("active_version_id")
        if isinstance(raw_manifest.get("active_version_id"), str)
        else None,
        "versions": [version for version in versions if isinstance(version, dict)],
    }


def _write_prompt_version_manifest(language: str, filename: str, manifest: Dict[str, Any]) -> None:
    manifest_path = _prompt_version_manifest_path(language, filename)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")


def _active_model_config_path() -> Path:
    """返回当前启用的模型配置文件路径。"""

    return (Path(CONFIG_DIR) / "model_config.toml").resolve()


def _model_config_versions_dir() -> Path:
    """返回模型配置文件副本目录。"""

    return (Path(CONFIG_DIR) / "versions" / "model").resolve()


def _model_config_version_manifest_path() -> Path:
    return _model_config_versions_dir() / "manifest.json"


def _safe_model_config_version_id(version_id: str) -> str:
    """校验模型配置文件副本 ID，避免目录穿越。"""

    normalized_version_id = version_id.strip()
    if (
        not normalized_version_id
        or normalized_version_id in {".", "..", "active"}
        or not _MODEL_CONFIG_VERSION_ID_PATTERN.fullmatch(normalized_version_id)
    ):
        raise HTTPException(status_code=400, detail="无效的模型配置副本 ID")
    return normalized_version_id


def _model_config_version_path(version_id: str) -> Path:
    normalized_version_id = _safe_model_config_version_id(version_id)
    versions_dir = _model_config_versions_dir()
    version_path = (versions_dir / f"{normalized_version_id}.toml").resolve()
    try:
        version_path.relative_to(versions_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="模型配置副本路径越界") from exc
    return version_path


def _read_model_version_manifest() -> Dict[str, Any]:
    manifest_path = _model_config_version_manifest_path()
    try:
        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(raw_manifest, dict):
            raise ValueError("模型配置副本清单必须为 JSON 对象")
    except FileNotFoundError:
        raw_manifest = {}
    except (ValueError, RecursionError):
        backup = quarantine_file(manifest_path)
        logger.warning(f"模型配置副本清单损坏，已保留原清单：{backup}", exc_info=True)
        raw_manifest = {}

    versions = raw_manifest.get("versions", [])
    if not isinstance(versions, list):
        versions = []

    active_label = raw_manifest.get("active_label")
    return {
        "active_label": active_label.strip() if isinstance(active_label, str) and active_label.strip() else "默认配置",
        "versions": [version for version in versions if isinstance(version, dict)],
    }


def _write_model_version_manifest(manifest: Dict[str, Any]) -> None:
    manifest_path = _model_config_version_manifest_path()
    if not isinstance(manifest.get("active_label"), str) or not manifest["active_label"].strip():
        manifest["active_label"] = "默认配置"
    write_private(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2))


def _model_version_metadata_by_id(manifest: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        version["id"]: version
        for version in manifest["versions"]
        if isinstance(version.get("id"), str)
    }


def _upsert_model_version_metadata(version_id: str, label: str, created_at: float | None = None) -> None:
    manifest = _read_model_version_manifest()
    versions = manifest.get("versions", [])
    now = time.time()
    normalized_label = label.strip() or _default_model_config_version_label()
    found = False

    for version in versions:
        if version.get("id") != version_id:
            continue
        version["label"] = normalized_label
        version["created_at"] = float(version.get("created_at") or created_at or now)
        found = True
        break

    if not found:
        versions.append(
            {
                "id": version_id,
                "label": normalized_label,
                "created_at": float(created_at or now),
            }
        )

    manifest["versions"] = versions
    _write_model_version_manifest(manifest)


def _remove_model_version_metadata(version_id: str, *, active_label: str | None = None) -> None:
    manifest = _read_model_version_manifest()
    manifest["versions"] = [
        version for version in manifest.get("versions", []) if version.get("id") != version_id
    ]
    if active_label is not None:
        manifest["active_label"] = active_label
    _write_model_version_manifest(manifest)


def _create_model_config_version_id() -> str:
    base_version_id = time.strftime("v%Y%m%d%H%M%S")
    version_id = base_version_id
    suffix = 2
    while _model_config_version_path(version_id).exists():
        version_id = f"{base_version_id}-{suffix}"
        suffix += 1
    return version_id


def _default_model_config_version_label() -> str:
    return f"分工方案 {time.strftime('%Y-%m-%d %H:%M:%S')}"


def _validate_model_config_version(data: Dict[str, Any], catalog: Dict[str, Any] | None = None) -> None:
    """旧副本先按同一升级钩子校验，切换后的实际写回由配置加载链路完成。"""
    data = _coerce_config_numeric_values(data, ModelConfig)
    upgraded = apply_config_upgrade_hooks(data, "model_config.toml", data["inner"]["version"], MODEL_CONFIG_VERSION)
    ModelConfig.from_dict(AttributeData(), merge_catalog(upgraded.data, catalog))


def _read_validated_model_config(config_path: Path, *, activating: bool = False) -> str:
    """读取并校验即将复制或切换的模型配置，保留原文及换行格式。"""

    try:
        content = config_path.read_bytes().decode("utf-8")
        config_data = tomlkit.parse(content).unwrap()
        if activating and shared_models_path() is not None and (
            "models" in config_data or "api_providers" in config_data or "services" in config_data.get("web", {})
        ):
            raise HTTPException(409, "旧模型配置副本尚未迁移，请重启宿主完成统一迁移后再激活")
        _validate_model_config_version(config_data)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"模型配置副本无效: {str(exc)}") from exc
    return content


def _build_model_config_version_info(
    *,
    version_id: str,
    label: str,
    config_path: Path,
    catalog: Dict[str, Any] | None = None,
    created_at: float | None = None,
    active: bool = False,
) -> ModelConfigVersionInfo:
    if not config_path.exists():
        raise HTTPException(status_code=404, detail="模型配置副本文件不存在")

    stat = config_path.stat()
    inner_version: str | None = None
    error: str | None = None
    try:
        data = tomlkit.parse(config_path.read_text(encoding="utf-8")).unwrap()
        version = data["inner"]["version"]
        if not isinstance(version, str):
            raise ValueError("inner.version 必须是字符串")
        inner_version = version
        _validate_model_config_version(data, catalog)
    except Exception as exc:
        error = f"模型配置副本无效: {exc}"

    return ModelConfigVersionInfo(
        id=version_id,
        label=label,
        created_at=float(created_at or stat.st_mtime),
        modified_at=stat.st_mtime,
        size=stat.st_size,
        active=active,
        inner_config_version=inner_version,
        valid=error is None,
        error=error,
    )


def _list_model_config_versions(
    manifest: Dict[str, Any], catalog: Dict[str, Any] | None
) -> List[ModelConfigVersionInfo]:
    versions_dir = _model_config_versions_dir()
    metadata_by_id = _model_version_metadata_by_id(manifest)
    versions: List[ModelConfigVersionInfo] = []
    for version_path in versions_dir.glob("*.toml"):
        version_id = version_path.stem
        metadata = metadata_by_id.get(version_id, {})
        versions.append(
            _build_model_config_version_info(
                version_id=version_id,
                label=str(metadata.get("label") or version_id),
                config_path=version_path,
                catalog=catalog,
                created_at=metadata.get("created_at") if isinstance(metadata.get("created_at"), (int, float)) else None,
            )
        )

    return sorted(versions, key=lambda version: version.modified_at, reverse=True)


def _copy_model_config_to_version(source_path: Path, label: str) -> ModelConfigVersionInfo:
    if not source_path.exists():
        raise HTTPException(status_code=404, detail="当前模型配置文件不存在")

    content = _read_validated_model_config(source_path)
    versions_dir = _model_config_versions_dir()
    versions_dir.mkdir(parents=True, exist_ok=True)
    version_id = _create_model_config_version_id()
    version_path = _model_config_version_path(version_id)
    write_private(version_path, content)
    created_at = time.time()
    _upsert_model_version_metadata(version_id, label, created_at)
    return _build_model_config_version_info(
        version_id=version_id,
        label=label.strip() or _default_model_config_version_label(),
        config_path=version_path,
        created_at=created_at,
    )


def _create_prompt_version_id(language: str, filename: str) -> str:
    base_version_id = time.strftime("v%Y%m%d%H%M%S")
    version_id = base_version_id
    suffix = 2
    while _prompt_version_file_path(language, filename, version_id).exists():
        version_id = f"{base_version_id}-{suffix}"
        suffix += 1
    return version_id


def _default_prompt_version_label(filename: str) -> str:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    prompt_name = filename.removesuffix(".prompt")
    return f"{prompt_name} 自定义版本 {timestamp}"


def _normalize_prompt_version_label(filename: str, label: str) -> str:
    normalized_label = label.strip()
    return normalized_label or _default_prompt_version_label(filename)


def _build_prompt_validation(default_content: str, custom_content: str) -> PromptValidationResult:
    try:
        default_placeholders = extract_prompt_placeholders(default_content)
        custom_placeholders = extract_prompt_placeholders(custom_content)
    except ValueError as exc:
        return PromptValidationResult(valid=False, message=f"Prompt 参数格式错误: {exc}")

    missing_placeholders = sorted(default_placeholders - custom_placeholders)
    extra_placeholders = sorted(custom_placeholders - default_placeholders)
    if not missing_placeholders and not extra_placeholders:
        return PromptValidationResult()

    message_parts: List[str] = []
    if missing_placeholders:
        message_parts.append(f"缺少参数: {', '.join(missing_placeholders)}")
    if extra_placeholders:
        message_parts.append(f"多余参数: {', '.join(extra_placeholders)}")
    return PromptValidationResult(
        valid=False,
        missing_placeholders=missing_placeholders,
        extra_placeholders=extra_placeholders,
        message="自定义 Prompt 参数必须与默认 Prompt 完全一致，" + "；".join(message_parts),
    )


def _ensure_prompt_parameters_match(prompt_path: Path, custom_content: str) -> PromptValidationResult:
    default_content = prompt_path.read_text(encoding="utf-8")
    validation = _build_prompt_validation(default_content, custom_content)
    if not validation.valid:
        raise HTTPException(status_code=400, detail=validation.message)
    return validation


def _list_prompt_versions(language: str, filename: str) -> List[PromptVersionInfo]:
    manifest = _read_prompt_version_manifest(language, filename)
    active_version_id = manifest.get("active_version_id")
    versions: List[PromptVersionInfo] = []
    for raw_version in manifest["versions"]:
        version_id = raw_version.get("id")
        if not isinstance(version_id, str):
            continue
        version_path = _prompt_version_file_path(language, filename, version_id)
        if not version_path.exists():
            continue
        stat = version_path.stat()
        versions.append(
            PromptVersionInfo(
                id=version_id,
                label=raw_version.get("label") if isinstance(raw_version.get("label"), str) else version_id,
                created_at=float(raw_version.get("created_at") or stat.st_ctime),
                modified_at=stat.st_mtime,
                size=stat.st_size,
                active=version_id == active_version_id,
            )
        )

    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    if custom_prompt_path.exists() and not active_version_id and not versions:
        stat = custom_prompt_path.stat()
        versions.append(
            PromptVersionInfo(
                id=_LEGACY_CUSTOM_PROMPT_VERSION_ID,
                label="当前自定义（旧格式）",
                created_at=stat.st_ctime,
                modified_at=stat.st_mtime,
                size=stat.st_size,
                active=True,
            )
        )
    return sorted(versions, key=lambda version: version.modified_at, reverse=True)


def _get_active_prompt_version_id(language: str, filename: str) -> str | None:
    manifest = _read_prompt_version_manifest(language, filename)
    active_version_id = manifest.get("active_version_id")
    if isinstance(active_version_id, str):
        return active_version_id
    if _safe_custom_prompt_path(language, filename).exists():
        return _LEGACY_CUSTOM_PROMPT_VERSION_ID
    return None


def _save_prompt_version(
    language: str,
    filename: str,
    content: str,
    version_id: str | None,
    label: str,
    create_version: bool,
) -> str:
    manifest = _read_prompt_version_manifest(language, filename)
    versions = manifest["versions"]
    existing_version_ids = {
        raw_version["id"] for raw_version in versions if isinstance(raw_version.get("id"), str)
    }

    normalized_version_id = version_id.strip() if isinstance(version_id, str) else ""
    if normalized_version_id:
        _safe_prompt_version_id(normalized_version_id)
    if (
        normalized_version_id
        and not create_version
        and normalized_version_id != _LEGACY_CUSTOM_PROMPT_VERSION_ID
        and normalized_version_id not in existing_version_ids
    ):
        raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")

    should_create_version = (
        create_version
        or not normalized_version_id
        or normalized_version_id == _LEGACY_CUSTOM_PROMPT_VERSION_ID
    )
    if should_create_version:
        normalized_version_id = _create_prompt_version_id(language, filename)
        now = time.time()
        versions.append(
            {
                "id": normalized_version_id,
                "label": _normalize_prompt_version_label(filename, label),
                "created_at": now,
            }
        )
    version_path = _prompt_version_file_path(language, filename, normalized_version_id)
    version_path.parent.mkdir(parents=True, exist_ok=True)
    version_path.write_text(content, encoding="utf-8", newline="\n")

    for raw_version in versions:
        if raw_version.get("id") != normalized_version_id:
            continue
        raw_version["label"] = _normalize_prompt_version_label(
            filename,
            label if label.strip() else str(raw_version.get("label") or ""),
        )
        raw_version["modified_at"] = time.time()
        break

    manifest["active_version_id"] = normalized_version_id
    manifest["versions"] = versions
    _write_prompt_version_manifest(language, filename, manifest)
    return normalized_version_id


def _set_active_prompt_version(language: str, filename: str, version_id: str | None) -> None:
    manifest = _read_prompt_version_manifest(language, filename)
    manifest["active_version_id"] = version_id
    _write_prompt_version_manifest(language, filename, manifest)


def _safe_maisaka_prompt_preview_path(relative_path: str) -> Path:
    """校验并解析 MaiSaka Prompt 预览路径。"""

    normalized_path = relative_path.strip().replace("\\", "/")
    if not normalized_path or normalized_path.startswith("/") or ".." in Path(normalized_path).parts:
        raise HTTPException(status_code=400, detail="无效的 Prompt 预览路径")

    preview_path = (MAISAKA_PROMPT_PREVIEW_DIR / normalized_path).resolve()
    try:
        preview_path.relative_to(MAISAKA_PROMPT_PREVIEW_DIR)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Prompt 预览路径越界") from exc

    if preview_path.suffix.lower() not in {".html", ".json", ".txt"}:
        raise HTTPException(status_code=400, detail="只允许打开 Prompt 预览文件")
    return preview_path


def _coerce_numeric_value(value: Any, target_type: Any) -> Any:
    """根据配置字段类型，把旧 WebUI 可能写入的数字字符串还原为数字。"""
    if target_type is str:
        if isinstance(value, (int, float)):
            return str(value)
        return value

    if target_type is int:
        if isinstance(value, str):
            try:
                parsed_value = float(value.strip())
            except ValueError:
                return value
            if parsed_value.is_integer():
                return int(parsed_value)
        return value

    if target_type is float:
        if isinstance(value, str):
            try:
                return float(value.strip())
            except ValueError:
                return value
        return value

    return value


def _coerce_value_by_annotation(value: Any, annotation: Any) -> Any:
    """递归按 ConfigBase 字段注解修正数据类型，避免保存时把数字写成字符串。"""
    value = _coerce_numeric_value(value, annotation)
    origin = get_origin(annotation)
    args = get_args(annotation)

    if origin in {Union, types.UnionType}:
        for candidate_type in args:
            if candidate_type is type(None):
                continue
            coerced_value = _coerce_value_by_annotation(value, candidate_type)
            if coerced_value != value or type(coerced_value) is not type(value):
                return coerced_value
        return value

    if origin in {list, List} and isinstance(value, list) and args:
        item_type = args[0]
        return [_coerce_value_by_annotation(item, item_type) for item in value]

    if origin in {dict, Dict} and isinstance(value, dict) and len(args) >= 2:
        value_type = args[1]
        return {key: _coerce_value_by_annotation(item, value_type) for key, item in value.items()}

    if isinstance(value, dict) and isinstance(annotation, type) and issubclass(annotation, ConfigBase):
        return _coerce_config_numeric_values(value, annotation)

    return value


def _coerce_config_numeric_values(data: Dict[str, Any], config_type: type[ConfigBase]) -> Dict[str, Any]:
    """按配置类 schema 统一修正所有数字字段类型。"""
    for field_name, field_info in config_type.model_fields.items():
        if field_name in data:
            data[field_name] = _coerce_value_by_annotation(data[field_name], field_info.annotation)
    return data


# ===== 架构获取接口 =====


@router.get("/prompt-blocks/{language}")
def get_prompt_block_instructions(language: str, filename: str = "") -> Dict[str, Dict[str, str]]:
    """返回与回复生成共用的短指令，预览不执行模型请求。"""
    from src.chat.replyer.creative_language import GROUP_REPLY_GUIDANCE, PRIVATE_REPLY_GUIDANCE

    _safe_prompt_path(language, "reply_group_system.prompt")
    guidance = PRIVATE_REPLY_GUIDANCE if filename in {
        "reply_private_system.prompt", "reply_private.prompt", "reply_private_followup.prompt",
        "reply_private_mai_replier.prompt", "reply_private_followup_mai_replier.prompt",
        "reply_mai_replier_private_system.prompt",
    } else GROUP_REPLY_GUIDANCE
    return {
        "reply_guidance": guidance[language],
    }


@router.get("/prompts", response_model=PromptCatalogResponse)
def list_prompt_files():
    """列出 prompts 目录下的语言和 Prompt 文件。"""

    try:
        if not PROMPTS_DIR.exists():
            return PromptCatalogResponse(languages=[], files={})

        languages: List[str] = []
        files: Dict[str, List[PromptFileInfo]] = {}
        for language_dir in sorted(PROMPTS_DIR.iterdir(), key=lambda item: item.name):
            if not language_dir.is_dir():
                continue

            language = language_dir.name
            prompt_template_infos = list_prompt_templates(locale=language, prompts_root=PROMPTS_DIR)
            prompt_files: List[PromptFileInfo] = []
            for prompt_file in sorted(iter_prompt_files(language_dir), key=lambda item: item.name):
                custom_prompt_file = _safe_custom_prompt_path(language, prompt_file.name)
                effective_prompt_file = custom_prompt_file if custom_prompt_file.exists() else prompt_file
                stat = effective_prompt_file.stat()
                template_info = prompt_template_infos.get(prompt_file.stem)
                metadata = template_info.metadata if template_info and template_info.path == prompt_file else None
                versions = _list_prompt_versions(language, prompt_file.name)
                default_content = prompt_file.read_text(encoding="utf-8")
                effective_content = (
                    custom_prompt_file.read_text(encoding="utf-8")
                    if custom_prompt_file.exists()
                    else default_content
                )
                prompt_files.append(
                    PromptFileInfo(
                        name=prompt_file.name,
                        relative_path=prompt_file.relative_to(language_dir).as_posix(),
                        size=stat.st_size,
                        modified_at=stat.st_mtime,
                        display_name=metadata.display_name if metadata else "",
                        advanced=metadata.advanced if metadata else False,
                        kind="instruction" if "instructions" in prompt_file.relative_to(language_dir).parts[:-1] else "main",
                        description=metadata.description if metadata else "",
                        customized=custom_prompt_file.exists(),
                        custom_version_count=len(versions),
                        validation=_build_prompt_validation(default_content, effective_content),
                    )
                )

            languages.append(language)
            files[language] = prompt_files

        return PromptCatalogResponse(languages=languages, files=files)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"列出 Prompt 文件失败: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"列出 Prompt 文件失败: {str(e)}") from e


@router.get("/prompts/{language}/{filename}", response_model=PromptFileResponse)
def get_prompt_file(language: str, filename: str):
    """读取指定语言下的 Prompt 文件内容。"""

    prompt_path = _safe_prompt_path(language, filename)
    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    try:
        effective_prompt_path = custom_prompt_path if custom_prompt_path.exists() else prompt_path
        content = effective_prompt_path.read_text(encoding="utf-8")
        default_content = prompt_path.read_text(encoding="utf-8")
        validation = _build_prompt_validation(default_content, content)
        return PromptFileResponse(
            language=language,
            filename=filename,
            content=content,
            customized=custom_prompt_path.exists(),
            active_version_id=_get_active_prompt_version_id(language, filename),
            versions=_list_prompt_versions(language, filename),
            validation=validation,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"读取 Prompt 文件失败: {prompt_path} {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"读取 Prompt 文件失败: {str(e)}") from e


@router.get("/prompts/{language}/{filename}/default", response_model=PromptFileResponse)
def get_default_prompt_file(language: str, filename: str):
    """只读获取内置 Prompt 模板内容，不读取或修改用户自定义覆盖。"""

    prompt_path = _safe_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    try:
        content = prompt_path.read_text(encoding="utf-8")
        return PromptFileResponse(
            language=language,
            filename=filename,
            content=content,
            customized=False,
            validation=_build_prompt_validation(content, content),
            active_version_id=_get_active_prompt_version_id(language, filename),
            versions=_list_prompt_versions(language, filename),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"读取默认 Prompt 文件失败: {prompt_path} {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"读取默认 Prompt 文件失败: {str(e)}") from e


@router.put("/prompts/{language}/{filename}/default", response_model=PromptFileResponse)
def update_default_prompt_file(language: str, filename: str, request: DefaultPromptUpdateRequest):
    """直接更新源码默认模板，保留现有自定义版本及其启用状态。"""

    prompt_path = _safe_prompt_path(language, filename)
    if not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    _ensure_prompt_parameters_match(prompt_path, request.content)
    try:
        prompt_path.write_text(request.content, encoding="utf-8", newline="\n")
        clear_prompt_cache()
    except OSError as exc:
        logger.error(f"保存默认 Prompt 文件失败: {prompt_path} {exc}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"保存默认 Prompt 文件失败: {exc}") from exc
    return get_default_prompt_file(language, filename)


@router.get("/prompts/{language}/{filename}/versions", response_model=PromptVersionListResponse)
def list_prompt_versions(language: str, filename: str):
    """列出指定 Prompt 的自定义版本。"""

    prompt_path = _safe_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    return PromptVersionListResponse(
        language=language,
        filename=filename,
        active_version_id=_get_active_prompt_version_id(language, filename),
        versions=_list_prompt_versions(language, filename),
    )


@router.get("/prompts/{language}/{filename}/versions/{version_id}", response_model=PromptVersionFileResponse)
def get_prompt_version_file(language: str, filename: str, version_id: str):
    """读取指定 Prompt 自定义版本内容。"""

    prompt_path = _safe_prompt_path(language, filename)
    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    normalized_version_id = _safe_prompt_version_id(version_id)
    if normalized_version_id == _LEGACY_CUSTOM_PROMPT_VERSION_ID:
        if not custom_prompt_path.exists():
            raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")
        content = custom_prompt_path.read_text(encoding="utf-8")
    else:
        version_path = _prompt_version_file_path(language, filename, normalized_version_id)
        if not version_path.exists() or not version_path.is_file():
            raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")
        content = version_path.read_text(encoding="utf-8")

    validation = _build_prompt_validation(prompt_path.read_text(encoding="utf-8"), content)
    return PromptVersionFileResponse(
        language=language,
        filename=filename,
        version_id=normalized_version_id,
        content=content,
        customized=True,
        active_version_id=_get_active_prompt_version_id(language, filename),
        versions=_list_prompt_versions(language, filename),
        validation=validation,
    )


@router.post("/prompts/{language}/{filename}/versions/{version_id}/activate", response_model=PromptFileResponse)
def activate_prompt_version(language: str, filename: str, version_id: str):
    """启用指定 Prompt 自定义版本。"""

    prompt_path = _safe_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    normalized_version_id = _safe_prompt_version_id(version_id)
    if normalized_version_id == _LEGACY_CUSTOM_PROMPT_VERSION_ID:
        custom_prompt_path = _safe_custom_prompt_path(language, filename)
        if not custom_prompt_path.exists():
            raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")
        content = custom_prompt_path.read_text(encoding="utf-8")
    else:
        version_path = _prompt_version_file_path(language, filename, normalized_version_id)
        if not version_path.exists() or not version_path.is_file():
            raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")
        content = version_path.read_text(encoding="utf-8")

    validation = _ensure_prompt_parameters_match(prompt_path, content)
    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    custom_prompt_path.parent.mkdir(parents=True, exist_ok=True)
    custom_prompt_path.write_text(content, encoding="utf-8", newline="\n")
    if normalized_version_id != _LEGACY_CUSTOM_PROMPT_VERSION_ID:
        _set_active_prompt_version(language, filename, normalized_version_id)
    clear_prompt_cache()
    return PromptFileResponse(
        language=language,
        filename=filename,
        content=content,
        customized=True,
        active_version_id=_get_active_prompt_version_id(language, filename),
        versions=_list_prompt_versions(language, filename),
        validation=validation,
    )


@router.delete("/prompts/{language}/{filename}/versions/{version_id}", response_model=PromptFileResponse)
def delete_prompt_version(language: str, filename: str, version_id: str):
    """删除指定 Prompt 自定义版本；删除当前启用版本时恢复默认 Prompt。"""

    prompt_path = _safe_prompt_path(language, filename)
    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    normalized_version_id = _safe_prompt_version_id(version_id)
    manifest = _read_prompt_version_manifest(language, filename)
    active_version_id = _get_active_prompt_version_id(language, filename)

    if normalized_version_id == _LEGACY_CUSTOM_PROMPT_VERSION_ID:
        if not custom_prompt_path.exists():
            raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")
        custom_prompt_path.unlink()
        if active_version_id == normalized_version_id:
            manifest["active_version_id"] = None
            _write_prompt_version_manifest(language, filename, manifest)
            clear_prompt_cache()
    else:
        version_path = _prompt_version_file_path(language, filename, normalized_version_id)
        version_exists = any(
            raw_version.get("id") == normalized_version_id for raw_version in manifest["versions"]
        )
        if not version_exists or not version_path.exists() or not version_path.is_file():
            raise HTTPException(status_code=404, detail="Prompt 自定义版本不存在")

        version_path.unlink()
        manifest["versions"] = [
            raw_version
            for raw_version in manifest["versions"]
            if raw_version.get("id") != normalized_version_id
        ]
        if active_version_id == normalized_version_id:
            manifest["active_version_id"] = None
            if custom_prompt_path.exists():
                custom_prompt_path.unlink()
            clear_prompt_cache()
        _write_prompt_version_manifest(language, filename, manifest)

    if custom_prompt_path.exists():
        content = custom_prompt_path.read_text(encoding="utf-8")
        customized = True
    else:
        content = prompt_path.read_text(encoding="utf-8")
        customized = False
    validation = _build_prompt_validation(prompt_path.read_text(encoding="utf-8"), content)
    return PromptFileResponse(
        language=language,
        filename=filename,
        content=content,
        customized=customized,
        active_version_id=_get_active_prompt_version_id(language, filename),
        versions=_list_prompt_versions(language, filename),
        validation=validation,
    )


@router.put("/prompts/{language}/{filename}", response_model=PromptFileResponse)
def update_prompt_file(language: str, filename: str, request: PromptUpdateRequest):
    """更新指定语言下的 Prompt 文件内容。"""

    prompt_path = _safe_prompt_path(language, filename)
    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    if not prompt_path.parent.exists() or not prompt_path.parent.is_dir():
        raise HTTPException(status_code=404, detail="Prompt 语言目录不存在")
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    try:
        validation = _ensure_prompt_parameters_match(prompt_path, request.content)
        custom_prompt_path.parent.mkdir(parents=True, exist_ok=True)
        active_version_id = _save_prompt_version(
            language=language,
            filename=filename,
            content=request.content,
            version_id=request.version_id,
            label=request.label,
            create_version=request.create_version,
        )
        custom_prompt_path.write_text(request.content, encoding="utf-8", newline="\n")
        clear_prompt_cache()
        return PromptFileResponse(
            language=language,
            filename=filename,
            content=request.content,
            customized=True,
            active_version_id=active_version_id,
            versions=_list_prompt_versions(language, filename),
            validation=validation,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存 Prompt 文件失败: {prompt_path} {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"保存 Prompt 文件失败: {str(e)}") from e


@router.delete("/prompts/{language}/{filename}", response_model=PromptFileResponse)
def reset_prompt_file(language: str, filename: str):
    """删除用户自定义覆盖，恢复使用内置 Prompt 模板。"""

    prompt_path = _safe_prompt_path(language, filename)
    custom_prompt_path = _safe_custom_prompt_path(language, filename)
    if not prompt_path.exists() or not prompt_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 文件不存在")

    try:
        if custom_prompt_path.exists():
            custom_prompt_path.unlink()
            _set_active_prompt_version(language, filename, None)
            clear_prompt_cache()
        content = prompt_path.read_text(encoding="utf-8")
        return PromptFileResponse(
            language=language,
            filename=filename,
            content=content,
            customized=False,
            active_version_id=None,
            versions=_list_prompt_versions(language, filename),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"恢复 Prompt 默认模板失败: {prompt_path} {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"恢复 Prompt 默认模板失败: {str(e)}") from e


@router.get("/maisaka-prompt-preview", response_class=FileResponse)
def get_maisaka_prompt_preview(path: str = Query(..., description="logs/maisaka_prompt 下的相对预览路径")):
    """打开 MaiSaka 监控中生成的 Prompt 预览。"""

    preview_path = _safe_maisaka_prompt_preview_path(path)
    if not preview_path.exists() or not preview_path.is_file():
        raise HTTPException(status_code=404, detail="Prompt 预览文件不存在")
    media_type = {
        ".html": "text/html",
        ".json": "application/json",
        ".txt": "text/plain",
    }.get(preview_path.suffix.lower(), "application/octet-stream")
    return FileResponse(preview_path, media_type=media_type)


@router.get("/schema/bot")
def get_bot_config_schema():
    """获取麦麦主程序配置架构"""
    try:
        # Config 类包含所有子配置
        schema = _get_cached_schema("bot", Config)
        return {"success": True, "schema": schema}
    except Exception as e:
        logger.error(f"获取配置架构失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取配置架构失败: {str(e)}") from e


@compat_router.get("/schema")
def get_compat_bot_config_schema():
    """兼容旧版 /api/config/schema，返回主程序配置架构。"""
    return get_bot_config_schema()


@compat_router.get("/schema/bot")
def get_compat_bot_config_schema_alias():
    """兼容旧版 /api/config/schema/bot。"""
    return get_bot_config_schema()


@router.get("/schema/model")
def get_model_config_schema():
    """获取模型配置架构（包含提供商和模型任务配置）"""
    try:
        schema = _get_cached_schema("model", ModelConfig)
        return {"success": True, "schema": schema}
    except Exception as e:
        logger.error(f"获取模型配置架构失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取模型配置架构失败: {str(e)}") from e


# ===== 子配置架构获取接口 =====


@router.get("/schema/section/{section_name}")
def get_config_section_schema(section_name: str):
    """
    获取指定配置节的架构

    支持的section_name:
    - bot: BotConfig
    - personality: PersonalityConfig
    - chat: ChatConfig
    - visual: VisualConfig
    - message_receive: MessageReceiveConfig
    - emoji: EmojiConfig
    - expression: ExpressionConfig
    - jargon: JargonConfig
    - response_post_process: ResponsePostProcessConfig
    - response_splitter: ResponseSplitterConfig
    - telemetry: TelemetryConfig
    - log: LogConfig
    - maim_message: MaimMessageConfig
    - webui: WebUIConfig
    - mcp: MCPConfig
    - plugin: PluginConfig
    - plugin_runtime: PluginRuntimeConfig
    - a_memorix: AMemorixConfig
    - debug: DebugConfig
    - voice: VoiceConfig
    - model_task_config: ModelTaskConfig
    - api_provider: APIProvider
    - model_info: ModelInfo
    """
    section_map = {
        "bot": BotConfig,
        "personality": PersonalityConfig,
        "chat": ChatConfig,
        "visual": VisualConfig,
        "message_receive": MessageReceiveConfig,
        "emoji": EmojiConfig,
        "expression": ExpressionConfig,
        "jargon": JargonConfig,
        "response_post_process": ResponsePostProcessConfig,
        "response_splitter": ResponseSplitterConfig,
        "telemetry": TelemetryConfig,
        "log": LogConfig,
        "maim_message": MaimMessageConfig,
        "webui": WebUIConfig,
        "mcp": MCPConfig,
        "plugin": PluginConfig,
        "plugin_runtime": PluginRuntimeConfig,
        "a_memorix": AMemorixConfig,
        "debug": DebugConfig,
        "voice": VoiceConfig,
        "model_task_config": ModelTaskConfig,
        "api_provider": APIProvider,
        "model_info": ModelInfo,
    }

    if section_name not in section_map:
        raise HTTPException(status_code=404, detail=f"配置节 '{section_name}' 不存在")

    try:
        config_class = section_map[section_name]
        schema = _get_cached_schema(f"section:{section_name}", config_class, include_nested=False)
        return {"success": True, "schema": schema}
    except Exception as e:
        logger.error(f"获取配置节架构失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取配置节架构失败: {str(e)}") from e


# ===== 配置读取接口 =====


def _section_revisions(document: Dict[str, Any]) -> Dict[str, str]:
    return {name: config_revision(data) for name, data in document.items()}


def _validate_bot_config(document: tomlkit.TOMLDocument) -> None:
    try:
        Config.from_dict(AttributeData(), document.unwrap())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"配置数据验证失败: {exc}") from exc


@router.get("/bot")
def get_bot_config():
    """获取麦麦主程序配置"""
    try:
        config_path = os.path.join(CONFIG_DIR, "bot_config.toml")
        if not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="配置文件不存在")

        with open(config_path, "r", encoding="utf-8") as f:
            config_data = tomlkit.load(f)

        return {"success": True, "config": config_data, "revisions": _section_revisions(config_data)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"读取配置文件失败: {e}")
        raise HTTPException(status_code=500, detail=f"读取配置文件失败: {str(e)}") from e


def _local_catalog_revision(local: Dict[str, Any]) -> str:
    """独立运行时，模型和分工存放在同一文件，按各自内容比较版本。"""
    return config_revision({name: local.get(name) for name in (*CATALOG_SECTIONS, "web")})


@router.get("/model")
def get_model_config():
    """模型定义来自公共目录，任务选择来自当前 Bot。"""
    with _MODEL_CONFIG_LOCK:
        path = Path(CONFIG_DIR) / "model_config.toml"
        if not path.exists():
            raise HTTPException(404, "配置文件不存在")
        local = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
        # 目录可能由其他 Bot 同时更新，版本号必须对应返回的那份内容。
        catalog_path = shared_models_path()
        content = read_catalog_bytes(catalog_path)
        catalog = parse_catalog(content) if catalog_path is not None else None
        effective = merge_catalog(local, catalog)
        # 空的 TOML 数组表可省略，接口始终返回完整列表。
        for section in CATALOG_SECTIONS:
            effective.setdefault(section, [])
        revision = catalog_revision(content) if catalog_path is not None else _local_catalog_revision(local)
        effective["_shared_catalog"] = {"revision": revision}
        effective["_task_revision"] = task_revision(local)
        effective["_warnings"] = model_config_warnings(effective)
        return {"success": True, "config": effective}


def _save_effective_model_config(data: Dict[str, Any], revision: str | None = None) -> Tuple[str, str]:
    with _MODEL_CONFIG_LOCK:
        catalog_path = shared_models_path()
        path = Path(CONFIG_DIR) / "model_config.toml"
        submitted = copy.deepcopy(data)
        shared = submitted.pop("_shared_catalog", {})
        expected_tasks = submitted.pop("_task_revision", None)
        renames = submitted.pop("_model_renames", {})
        if not isinstance(renames, dict):
            raise ValueError("模型改名需要指定旧名称和新名称")
        submitted.pop("_warnings", None)
        if "model_task_config" in submitted and not expected_tasks:
            raise HTTPException(400, "缺少模型分工版本，请重新加载后保存")
        if submitted.keys() == {"model_task_config"}:
            # 分工按自身版本保存，模型引用由事务内的最新目录校验。
            revision = None
        else:
            if revision is None and isinstance(shared, dict):
                revision = shared.get("revision")
            if not revision:
                raise HTTPException(400, "缺少模型目录版本，请重新加载后保存")
        submitted = _coerce_config_numeric_values(submitted, ModelConfig)
        ModelConfig.from_dict(AttributeData(), copy.deepcopy(submitted))
        if catalog_path is not None:
            from src.host.shared_models import CatalogRevisionConflict, save_effective_config

            try:
                return save_effective_config(
                    catalog_path, path, submitted, revision, renames=renames, expected_tasks=expected_tasks
                )
            except CatalogRevisionConflict as exc:
                raise HTTPException(409, str(exc)) from exc
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
        previous = document.unwrap()
        if revision is not None and revision != _local_catalog_revision(previous):
            raise HTTPException(409, "模型配置已改变，请重新加载后再保存")
        if expected_tasks is not None and expected_tasks != task_revision(previous):
            raise HTTPException(409, "当前 Bot 的模型分工已改变，请重新加载后保存")
        _update_toml_doc(document, submitted)
        # 联网服务整节替换，使删除或重命名的服务及时退出配置。
        if "web" in submitted:
            document["web"] = submitted["web"]
        update_task_references(document, model_reference_changes(previous, document, renames))
        new_errors = missing_references(document) - missing_references(previous)
        if new_errors:
            raise ValueError("；".join(sorted(new_errors)))
        save_toml_with_format(document, str(path))
        return _local_catalog_revision(document), task_revision(document)


@router.get("/model/versions", response_model=ModelConfigVersionListResponse)
def list_model_config_versions():
    """列出模型配置文件副本。"""

    with _MODEL_CONFIG_LOCK:
        active_path = _active_model_config_path()
        if not active_path.exists():
            raise HTTPException(status_code=404, detail="当前模型配置文件不存在")

        manifest = _read_model_version_manifest()
        catalog = read_catalog() if shared_models_path() is not None else None
        active_version = _build_model_config_version_info(
            version_id="active",
            label=manifest["active_label"],
            config_path=active_path,
            catalog=catalog,
            active=True,
        )
        return ModelConfigVersionListResponse(
            active_version=active_version,
            versions=_list_model_config_versions(manifest, catalog),
        )


@router.post("/model/versions", response_model=ModelConfigVersionResponse)
def create_model_config_version(request: ModelConfigVersionCreateRequest):
    """将当前启用的模型配置保存为一个未启用副本。"""

    with _MODEL_CONFIG_LOCK:
        active_path = _active_model_config_path()
        version = _copy_model_config_to_version(active_path, request.label)
        logger.info(f"已创建模型配置副本: {version.id} ({version.label})")
        return ModelConfigVersionResponse(version=version, message="模型配置副本已创建")


@router.patch("/model/versions/{version_id}", response_model=ModelConfigVersionResponse)
def update_model_config_version(version_id: str, request: ModelConfigVersionUpdateRequest):
    """更新模型配置文件副本展示名称。"""

    with _MODEL_CONFIG_LOCK:
        normalized_version_id = _safe_model_config_version_id(version_id)
        version_path = _model_config_version_path(normalized_version_id)
        if not version_path.exists():
            raise HTTPException(status_code=404, detail="模型配置副本不存在")

        _upsert_model_version_metadata(normalized_version_id, request.label)
        version = _build_model_config_version_info(
            version_id=normalized_version_id,
            label=request.label.strip(),
            config_path=version_path,
        )
        return ModelConfigVersionResponse(version=version, message="模型配置副本已更新")


@router.delete("/model/versions/{version_id}")
def delete_model_config_version(version_id: str):
    """删除未启用的模型配置文件副本。"""

    with _MODEL_CONFIG_LOCK:
        normalized_version_id = _safe_model_config_version_id(version_id)
        version_path = _model_config_version_path(normalized_version_id)
        if not version_path.exists():
            raise HTTPException(status_code=404, detail="模型配置副本不存在")

        version_path.unlink()
        _remove_model_version_metadata(normalized_version_id)
        logger.info(f"已删除模型配置副本: {normalized_version_id}")
        return {"success": True, "message": "模型配置副本已删除"}


def _activate_model_config_version(version_id: str, request: ModelConfigVersionSwitchRequest) -> ModelConfigVersionInfo:
    with _MODEL_CONFIG_LOCK:
        normalized_version_id = _safe_model_config_version_id(version_id)
        active_path = _active_model_config_path()
        version_path = _model_config_version_path(normalized_version_id)
        if not version_path.exists():
            raise HTTPException(status_code=404, detail="模型配置副本不存在")
        if not active_path.exists():
            raise HTTPException(status_code=404, detail="当前模型配置文件不存在")

        manifest = _read_model_version_manifest()
        selected_metadata = _model_version_metadata_by_id(manifest).get(normalized_version_id, {})
        selected_label = str(selected_metadata.get("label") or normalized_version_id).strip() or "默认配置"

        content = _read_validated_model_config(version_path, activating=True)
        if request.archive_current:
            archive_label = request.archive_label.strip() or manifest["active_label"]
            _copy_model_config_to_version(active_path, archive_label)

        write_private(active_path, content)
        _remove_model_version_metadata(normalized_version_id, active_label=selected_label)
        try:
            version_path.unlink()
        except OSError as exc:
            logger.warning(f"模型配置副本已切换，但删除已启用副本文件失败: {version_path}，原因: {exc}")

        active_version = _build_model_config_version_info(
            version_id="active",
            label=selected_label,
            config_path=active_path,
            active=True,
        )
        logger.info(f"已切换模型配置副本: {normalized_version_id}")
        return active_version


@router.post("/model/versions/{version_id}/activate", response_model=ModelConfigVersionResponse)
async def activate_model_config_version(version_id: str, request: ModelConfigVersionSwitchRequest):
    """切换当前启用的模型配置文件副本。"""
    active_version = await asyncio.to_thread(_activate_model_config_version, version_id, request)
    if _active_model_config_path() == config_manager.model_config_path.resolve():
        await _reload_model_config_after_save()
    return ModelConfigVersionResponse(version=active_version, message="模型配置副本已切换")


# ===== 配置更新接口 =====


@router.post("/bot")
def update_bot_config(config_data: ConfigBody):
    """更新麦麦主程序配置"""
    try:
        revisions = config_data.pop("_section_revisions", None)
        config_data = _coerce_config_numeric_values(config_data, Config)
        if shared_settings_path() is not None:
            strip_shared_settings(config_data)

        with edit_bot_config(Path(CONFIG_DIR) / "bot_config.toml") as document:
            if revisions is not None and revisions != _section_revisions(document):
                raise HTTPException(409, "配置已改变，请刷新后再保存")
            _update_toml_doc(document, config_data)
            _validate_bot_config(document)
            saved_revisions = _section_revisions(document)

        logger.info("麦麦主程序配置已更新")
        return {"success": True, "message": "配置已保存", "revisions": saved_revisions}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存配置文件失败: {e}")
        raise HTTPException(status_code=500, detail=f"保存配置文件失败: {str(e)}") from e


@router.post("/model")
async def update_model_config(config_data: ConfigBody, catalog_revision: str | None = None):
    """保存公共模型定义与当前 Bot 的任务配置。"""
    try:
        revision, saved_tasks = await asyncio.to_thread(_save_effective_model_config, config_data, catalog_revision)
    except ValidationError as exc:
        detail = "; ".join(item["msg"] for item in exc.errors(include_input=False, include_context=False, include_url=False))
        raise HTTPException(400, f"模型配置无效：{detail}") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    await _reload_model_config_after_save()
    saved = await asyncio.to_thread(get_model_config)
    return {
        "success": True, "message": "配置已保存", "catalog_revision": revision,
        "task_revision": saved_tasks, "warnings": saved["config"]["_warnings"],
    }


# ===== 配置节更新接口 =====


@router.post("/bot/section/desktop_pet")
async def update_desktop_pet_config(section_data: SectionBody, revision: str | None = None):
    result = await asyncio.to_thread(update_bot_config_section, "desktop_pet", section_data, revision)
    if not await run_on_main_loop(
        config_manager.reload_config(changed_scopes=["bot"], skip_if_unchanged=True)
    ):
        raise HTTPException(status_code=500, detail="桌宠配置已保存，但运行时热重载失败，请检查日志")
    return result


@router.post("/bot/section/emoji")
async def update_emoji_config(section_data: SectionBody, revision: str | None = None):
    result = await asyncio.to_thread(update_bot_config_section, "emoji", section_data, revision)
    if not await run_on_main_loop(
        config_manager.reload_config(changed_scopes=["bot"], skip_if_unchanged=True)
    ):
        raise HTTPException(status_code=500, detail="表情包设置已保存，但运行时重载失败，请检查日志")
    return result


@router.post("/bot/section/{section_name}")
def update_bot_config_section(section_name: str, section_data: SectionBody, revision: str | None = None):
    """更新麦麦主程序配置的指定节（保留注释和格式）"""
    try:
        patch = _coerce_config_numeric_values({section_name: section_data}, Config)
        if shared_settings_path() is not None:
            strip_shared_settings(patch)
        with edit_bot_config(Path(CONFIG_DIR) / "bot_config.toml") as document:
            if section_name not in document:
                raise HTTPException(status_code=404, detail=f"配置节 '{section_name}' 不存在")
            if revision is not None and revision != config_revision(document[section_name]):
                raise HTTPException(409, f"配置节 '{section_name}' 已改变，请刷新后再保存")

            # 字典递归合并，数组（如 platforms、aliases）整项替换。
            _update_toml_doc(document, patch)
            _validate_bot_config(document)
            saved_revision = config_revision(document[section_name])

        logger.info(f"配置节 '{section_name}' 已更新（保留注释）")
        return {"success": True, "message": f"配置节 '{section_name}' 已保存", "revision": saved_revision}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"更新配置节失败: {e}")
        raise HTTPException(status_code=500, detail=f"更新配置节失败: {str(e)}") from e


# ===== 原始 TOML 文件操作接口 =====


@router.get("/bot/raw")
def get_bot_config_raw():
    """获取麦麦主程序配置的原始 TOML 内容"""
    try:
        config_path = os.path.join(CONFIG_DIR, "bot_config.toml")
        if not os.path.exists(config_path):
            raise HTTPException(status_code=404, detail="配置文件不存在")

        with open(config_path, "r", encoding="utf-8") as f:
            raw_content = f.read()

        return {"success": True, "content": raw_content, "revision": config_revision(raw_content)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"读取配置文件失败: {e}")
        raise HTTPException(status_code=500, detail=f"读取配置文件失败: {str(e)}") from e


@router.post("/bot/raw")
def update_bot_config_raw(raw_content: RawContentBody, revision: str | None = None):
    """更新麦麦主程序配置（直接保存原始 TOML 内容，会先验证格式）"""
    try:
        # 验证 TOML 格式
        try:
            config_data = tomlkit.loads(raw_content)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"TOML 格式错误: {str(e)}") from e

        _validate_bot_config(config_data)
        config_path = Path(CONFIG_DIR) / "bot_config.toml"
        if shared_settings_path() is not None:
            strip_shared_settings(config_data)
            raw_content = tomlkit.dumps(config_data)
        with BOT_CONFIG_WRITE_LOCK:
            if revision is not None and revision != config_revision(config_path.read_text(encoding="utf-8")):
                raise HTTPException(409, "配置文件已改变，请刷新后再保存")
            write_private(config_path, raw_content)

        logger.info("麦麦主程序配置已更新（原始模式）")
        return {"success": True, "message": "配置已保存", "revision": config_revision(raw_content)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存配置文件失败: {e}")
        raise HTTPException(status_code=500, detail=f"保存配置文件失败: {str(e)}") from e


@compat_router.get("/raw")
def get_compat_bot_config_raw():
    """兼容旧版 /api/config/raw，读取主程序原始 TOML。"""
    return get_bot_config_raw()


@compat_router.post("/raw")
def update_compat_bot_config_raw(raw_content: RawContentBody, revision: str | None = None):
    """兼容旧版 /api/config/raw，写入主程序原始 TOML。"""
    return update_bot_config_raw(raw_content, revision)


@router.post("/model/section/{section_name}")
async def update_model_config_section(
    section_name: str, section_data: SectionBody, catalog_revision: str | None = None,
    task_revision: str | None = None,
):
    """小节编辑与整份保存共用校验、写入和重载流程。"""
    if section_name not in ModelConfig.model_fields or section_name in {"field_docs", "suppress_any_warning"}:
        raise HTTPException(404, f"配置节 '{section_name}' 不存在")
    config: Dict[str, Any] = {section_name: section_data}
    if section_name == "model_task_config":
        config["_task_revision"] = task_revision
    return await update_model_config(config, catalog_revision)


# ===== 适配器配置管理接口 =====


def _normalize_adapter_path(path: str) -> str:
    """将路径转换为绝对路径（如果是相对路径，则相对于项目根目录）"""
    if not path:
        return path

    # 如果已经是绝对路径，直接返回
    if os.path.isabs(path):
        return path

    # 相对路径，转换为相对于项目根目录的绝对路径
    return os.path.normpath(os.path.join(PROJECT_ROOT, path))


def _get_allowed_adapter_config_roots() -> Tuple[Path, ...]:
    project_root = Path(PROJECT_ROOT).resolve()
    return (
        project_root,
        (project_root.parent / "MaiBot-Napcat-Adapter").resolve(),
        Path("/MaiMBot/adapters-config").resolve(),
    )


def _resolve_safe_adapter_config_path(path: str) -> Path:
    normalized_path = _normalize_adapter_path(path)
    candidate_path = Path(normalized_path).expanduser().resolve()

    if candidate_path.suffix.lower() != ".toml":
        raise HTTPException(status_code=400, detail="只支持 .toml 格式的配置文件")

    for allowed_root in _get_allowed_adapter_config_roots():
        try:
            candidate_path.relative_to(allowed_root)
            return candidate_path
        except ValueError:
            continue

    raise HTTPException(status_code=400, detail="适配器配置路径超出允许范围")


def _to_relative_path(path: str) -> str:
    """尝试将绝对路径转换为相对于项目根目录的相对路径，如果无法转换则返回原路径"""
    if not path or not os.path.isabs(path):
        return path

    try:
        # 尝试获取相对路径
        rel_path = os.path.relpath(path, PROJECT_ROOT)
        # 如果相对路径不是以 .. 开头（说明文件在项目目录内），则返回相对路径
        if not rel_path.startswith(".."):
            return rel_path
    except (ValueError, TypeError):
        # 在 Windows 上，如果路径在不同驱动器，relpath 会抛出 ValueError
        pass

    # 无法转换为相对路径，返回绝对路径
    return path


@router.get("/adapter-config/path")
def get_adapter_config_path():
    """获取保存的适配器配置文件路径"""
    try:
        preference = PROJECT_ROOT / "data" / "adapter_config_path.txt"
        if not preference.is_file():
            return {"success": True, "path": None}

        adapter_config_path = preference.read_text(encoding="utf-8")
        if not adapter_config_path:
            return {"success": True, "path": None}

        try:
            abs_path = str(_resolve_safe_adapter_config_path(adapter_config_path))
        except HTTPException:
            logger.warning(f"已忽略不安全的适配器配置路径: {adapter_config_path}")
            return {"success": True, "path": None}

        # 检查文件是否存在并返回最后修改时间
        if os.path.exists(abs_path):
            import datetime

            mtime = os.path.getmtime(abs_path)
            last_modified = datetime.datetime.fromtimestamp(mtime).isoformat()
            # 返回相对路径（如果可能）
            display_path = _to_relative_path(abs_path)
            return {"success": True, "path": display_path, "lastModified": last_modified}
        else:
            # 文件不存在，返回原路径
            return {"success": True, "path": adapter_config_path, "lastModified": None}

    except Exception as e:
        logger.error(f"获取适配器配置路径失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取配置路径失败: {str(e)}") from e


@router.post("/adapter-config/path")
def save_adapter_config_path(data: PathBody):
    """保存适配器配置文件路径偏好"""
    try:
        path = data.get("path")
        if not path:
            raise HTTPException(status_code=400, detail="路径不能为空")

        abs_path = str(_resolve_safe_adapter_config_path(path))
        save_path = _to_relative_path(abs_path)
        write_private(PROJECT_ROOT / "data" / "adapter_config_path.txt", save_path)

        logger.info(f"适配器配置路径已保存: {save_path}（绝对路径: {abs_path}）")
        return {"success": True, "message": "路径已保存"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存适配器配置路径失败: {e}")
        raise HTTPException(status_code=500, detail=f"保存路径失败: {str(e)}") from e


@router.get("/adapter-config")
def get_adapter_config(path: str):
    """从指定路径读取适配器配置文件"""
    try:
        if not path:
            raise HTTPException(status_code=400, detail="路径参数不能为空")

        abs_path = str(_resolve_safe_adapter_config_path(path))

        # 检查文件是否存在
        if not os.path.exists(abs_path):
            raise HTTPException(status_code=404, detail=f"配置文件不存在: {path}")

        # 读取文件内容
        with open(abs_path, "r", encoding="utf-8") as f:
            content = f.read()

        logger.info(f"已读取适配器配置: {path} (绝对路径: {abs_path})")
        return {"success": True, "content": content}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"读取适配器配置失败: {e}")
        raise HTTPException(status_code=500, detail=f"读取配置失败: {str(e)}") from e


@router.post("/adapter-config")
def save_adapter_config(data: PathBody):
    """保存适配器配置到指定路径"""
    try:
        path = data.get("path")
        content = data.get("content")

        if not path:
            raise HTTPException(status_code=400, detail="路径不能为空")
        if content is None:
            raise HTTPException(status_code=400, detail="配置内容不能为空")

        abs_path = str(_resolve_safe_adapter_config_path(path))

        # 验证 TOML 格式
        try:
            tomlkit.loads(content)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"TOML 格式错误: {str(e)}") from e

        # 确保目录存在
        dir_path = os.path.dirname(abs_path)
        if dir_path:
            os.makedirs(dir_path, exist_ok=True)

        # 保存文件
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)

        logger.info(f"适配器配置已保存: {path} (绝对路径: {abs_path})")
        return {"success": True, "message": "配置已保存"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"保存适配器配置失败: {e}")
        raise HTTPException(status_code=500, detail=f"保存配置失败: {str(e)}") from e
