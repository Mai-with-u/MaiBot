from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from tomlkit.exceptions import ParseError
from typing import Any, Callable, List, Mapping, Sequence, TypeVar, cast

import asyncio
import copy
import hashlib
import inspect
import os
import shutil
import tomlkit
import tomllib

from src.agent.config import AgentConfig
from src.common.atomic_file import write_private
from src.common.i18n import t
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.runtime_loop import run_on_main_loop
from src.common.version import read_project_version
from src.desktop_pet.config import DesktopPetConfig
from src.files.config import FilesConfig
from src.web_search.config import WebConfig

from .config_base import AttributeData, ConfigBase, Field
from .builtin_typo_migration import migrate_builtin_keyword_reaction_config, migrate_builtin_typo_config
from .config_upgrade_hooks import apply_config_upgrade_hooks
from .config_utils import BOT_CONFIG_WRITE_LOCK, compare_versions, output_config_changes, recursive_parse_item_to_table
from .default_model_config import create_default_model_config
from .file_watcher import FileChange, FileWatcher
from .legacy_migration import (
    mark_legacy_config_migration_completed,
    migrate_legacy_bind_env_to_bot_config_dict,
    should_apply_legacy_migration,
    try_migrate_legacy_bot_config_dict,
)
from .model_configs import APIProvider, ModelInfo, ModelTaskConfig
from .shared_settings import merge_shared_settings, shared_settings_path, strip_shared_settings
from .shared_models import CATALOG_FILENAME, merge_catalog, model_config_warnings, parse_catalog, shared_models_path
from .versions import CONFIG_VERSION, MODEL_CONFIG_VERSION
from .official_configs import (
    AMemorixConfig,
    BotConfig,
    CapabilitiesConfig,
    ChatConfig,
    DebugConfig,
    EmojiConfig,
    ExperimentalConfig,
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

"""
如果你想要修改配置文件，请递增version的值

版本格式：主版本号.次版本号.修订号，版本号递增规则如下：
    主版本号：MMC版本更新
    次版本号：配置文件内容大更新
    修订号：配置文件内容小更新
"""

PROJECT_ROOT: Path = get_instance_root()
CONFIG_DIR: Path = PROJECT_ROOT / "config"
BOT_CONFIG_PATH: Path = (CONFIG_DIR / "bot_config.toml").resolve().absolute()
MODEL_CONFIG_PATH: Path = (CONFIG_DIR / "model_config.toml").resolve().absolute()
LEGACY_ENV_PATH: Path = (PROJECT_ROOT / ".env").resolve().absolute()
MMC_VERSION: str = read_project_version(PROJECT_ROOT)

logger = get_logger("config")

T = TypeVar("T", bound="ConfigBase")
ConfigReloadCallback = Callable[[Sequence[str]], object] | Callable[[], object]


class _ReloadCallbackRegistration:
    """热重载回调注册项。

    sections 为 None 表示不关心具体配置节，任何热重载都会通知；
    指定节名（如 ``("webui",)``）时，仅当变更命中所声明的配置节才通知。
    """

    __slots__ = ("callback", "pending_scopes", "sections")

    def __init__(self, callback: ConfigReloadCallback, sections: tuple[str, ...] | None) -> None:
        self.callback = callback
        self.sections = sections
        self.pending_scopes: tuple[str, ...] = ()


class Config(ConfigBase):
    """总配置类"""

    agent: AgentConfig = Field(default_factory=AgentConfig)
    """统一独立 Agent 配置"""

    desktop_pet: DesktopPetConfig = Field(default_factory=DesktopPetConfig)
    """内置桌宠配置"""

    files: FilesConfig = Field(default_factory=FilesConfig)
    """文件存储、传输和清理配置"""

    bot: BotConfig = Field(default_factory=BotConfig)
    """机器人配置类"""

    personality: PersonalityConfig = Field(default_factory=PersonalityConfig)
    """人格配置类"""

    chat: ChatConfig = Field(default_factory=ChatConfig)
    """聊天配置类"""

    capabilities: CapabilitiesConfig = Field(default_factory=CapabilitiesConfig)
    """能力配置类"""

    experimental: ExperimentalConfig = Field(default_factory=ExperimentalConfig)
    """实验性功能配置类"""

    visual: VisualConfig = Field(default_factory=VisualConfig)
    """视觉配置类"""

    expression: ExpressionConfig = Field(default_factory=ExpressionConfig)
    """表达配置类"""

    jargon: JargonConfig = Field(default_factory=JargonConfig)
    """黑话配置类"""

    a_memorix: AMemorixConfig = Field(default_factory=AMemorixConfig)
    """A_Memorix 长期记忆子系统配置"""

    message_receive: MessageReceiveConfig = Field(default_factory=MessageReceiveConfig)
    """消息接收配置类"""

    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    """语音配置类"""

    emoji: EmojiConfig = Field(default_factory=EmojiConfig)
    """表情包配置类"""

    """关键词反应配置类"""

    response_post_process: ResponsePostProcessConfig = Field(default_factory=ResponsePostProcessConfig)
    """回复后处理配置类"""

    response_splitter: ResponseSplitterConfig = Field(default_factory=ResponseSplitterConfig)
    """回复分割器配置类"""

    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    """遥测配置类"""

    log: LogConfig = Field(default_factory=LogConfig)
    """日志配置类"""

    debug: DebugConfig = Field(default_factory=DebugConfig)
    """调试配置类"""

    maim_message: MaimMessageConfig = Field(default_factory=MaimMessageConfig)
    """maim_message配置类"""

    webui: WebUIConfig = Field(default_factory=WebUIConfig)
    """WebUI配置类"""

    mcp: MCPConfig = Field(default_factory=MCPConfig)
    """MCP 配置类"""

    plugin: PluginConfig = Field(default_factory=PluginConfig)
    """插件管理配置类"""

    plugin_runtime: PluginRuntimeConfig = Field(default_factory=PluginRuntimeConfig)
    """插件运行时配置类"""


class ModelConfig(ConfigBase):
    """模型配置类"""

    web: WebConfig = Field(default_factory=WebConfig)
    """统一联网服务配置，与模型列表独立；默认关闭。"""

    models: list[ModelInfo] = Field(default_factory=list)
    """模型配置列表"""

    model_task_config: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    """模型任务配置"""

    api_providers: list[APIProvider] = Field(default_factory=list)
    """API提供商列表"""

    def model_post_init(self, context: Any = None) -> None:
        # 检查API提供商名称是否重复
        provider_names = [provider.name for provider in self.api_providers]
        if len(provider_names) != len(set(provider_names)):
            raise ValueError(t("config.api_provider_name_duplicate"))

        # 检查模型名称是否重复
        model_names = [model.name for model in self.models]
        if len(model_names) != len(set(model_names)):
            raise ValueError(t("config.model_name_duplicate"))

        return super().model_post_init(context)


def validate_model_references(config: ModelConfig) -> None:
    """在合并模型目录和任务分工后检查跨字段引用。"""
    provider_names = {provider.name for provider in config.api_providers}
    model_names = {model.name for model in config.models}
    for model in config.models:
        if model.api_provider and model.api_provider not in provider_names:
            raise ValueError(f"模型 {model.name} 引用了未定义的 API 服务商 {model.api_provider}")
    tasks = config.model_task_config
    for task, task_config in (("embedding", tasks.embedding), ("image_embedding", tasks.image_embedding)):
        for name in task_config.model_list:
            if name not in model_names:
                raise ValueError(f"{task} 引用了未定义的模型 {name}")


def _normalize_a_memorix_config(config_data: dict[str, Any]) -> dict[str, Any]:
    """将当前 TOML 中的 web.import 映射为 Python 属性 web.import_config。"""
    normalized = copy.deepcopy(config_data)
    web_config = normalized.get("web")
    if isinstance(web_config, dict) and "import" in web_config and "import_config" not in web_config:
        web_config["import_config"] = web_config.pop("import")
    return normalized


class ConfigManager:
    """总配置管理类"""

    VLM_NOT_CONFIGURED_WARNING: str = "未配置视觉识图模型，部分图片理解可能受限，请在webui或model_config中配置"

    def __init__(self):
        self.bot_config_path: Path = BOT_CONFIG_PATH
        self.model_config_path: Path = MODEL_CONFIG_PATH
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        self.global_config: Config | None = None
        self.model_config: ModelConfig | None = None
        self._reload_lock: asyncio.Lock = asyncio.Lock()
        self._reload_callbacks: list[_ReloadCallbackRegistration] = []
        self._file_watcher: FileWatcher | None = None
        self._file_watcher_subscription_id: str | None = None
        self._hot_reload_timeout_s: float = 20.0
        self._config_file_fingerprints: dict[str, str] = {}
        self.reload_revision: int = 0

    def initialize(self):
        logger.info(t("config.current_version", version=MMC_VERSION))
        logger.info(t("config.loading"))
        self.global_config, global_updated, bot_fingerprint = _load_config_snapshot(
            Config, self.bot_config_path, CONFIG_VERSION
        )
        self.model_config, model_updated, model_fingerprint = _load_config_snapshot(
            ModelConfig,
            self.model_config_path,
            MODEL_CONFIG_VERSION,
            True,
        )
        if global_updated or model_updated:
            logger.info("配置已自动升级，将继续使用更新后的配置启动")
        self._config_file_fingerprints = {"bot": bot_fingerprint, "model": model_fingerprint}
        if not self.is_vlm_task_configured():
            logger.warning(self.VLM_NOT_CONFIGURED_WARNING)
        for warning in model_config_warnings(self.model_config.model_dump()):
            logger.warning(f"模型配置：{warning}")
        logger.info(t("config.loaded"))

    def is_vlm_task_configured(self) -> bool:
        """判断当前视觉识别任务是否配置了模型。"""
        return any(name.strip() for name in self.get_model_config().model_task_config.vlm.model_list)

    def get_global_config(self) -> Config:
        if self.global_config is None:
            raise RuntimeError(t("config.global_not_initialized"))
        return self.global_config

    def get_model_config(self) -> ModelConfig:
        if self.model_config is None:
            raise RuntimeError(t("config.model_not_initialized"))
        return self.model_config

    def register_reload_callback(
        self,
        callback: ConfigReloadCallback,
        sections: Sequence[str] | None = None,
    ) -> None:
        """注册配置热重载回调。

        Args:
            callback: 配置热重载回调。允许无参回调，也允许接收
                ``Sequence[str]`` 类型的变更范围列表。
            sections: 回调关心的 bot 配置节名，如 ``("webui",)``、
                ``("a_memorix",)``，支持点号分隔的子节（如
                ``("chat.reply_timing",)``），按前缀匹配。为 None 时
                不区分配置节，任何热重载都会通知。
        """

        self._reload_callbacks.append(
            _ReloadCallbackRegistration(callback, self._normalize_changed_sections(sections) or None)
        )

    def unregister_reload_callback(self, callback: ConfigReloadCallback) -> None:
        """注销配置热重载回调。

        Args:
            callback: 先前注册过的回调对象。
        """

        self._reload_callbacks = [
            registration for registration in self._reload_callbacks if registration.callback != callback
        ]

    @staticmethod
    def _normalize_changed_scopes(changed_scopes: Sequence[str] | None) -> tuple[str, ...]:
        """规范化配置变更范围列表。

        Args:
            changed_scopes: 原始配置变更范围。

        Returns:
            tuple[str, ...]: 去重后的配置变更范围元组。
        """

        if not changed_scopes:
            return ("bot", "model")

        normalized_scopes: list[str] = []
        for scope in changed_scopes:
            normalized_scope = str(scope or "").strip().lower()
            if normalized_scope not in {"bot", "model"}:
                continue
            if normalized_scope not in normalized_scopes:
                normalized_scopes.append(normalized_scope)
        return tuple(normalized_scopes)

    @staticmethod
    def _resolve_changed_scopes(changes: Sequence[FileChange]) -> tuple[str, ...]:
        """根据文件变更列表推断配置变更范围。

        Args:
            changes: 文件监听器返回的变更列表。

        Returns:
            tuple[str, ...]: 命中的配置变更范围元组。
        """

        changed_scopes: list[str] = []
        shared_path = shared_settings_path()
        resolved_shared_path = shared_path.resolve() if shared_path is not None else None
        for change in changes:
            file_name = change.path.name
            if (
                file_name == "bot_config.toml"
                or (resolved_shared_path is not None and change.path.resolve() == resolved_shared_path)
            ) and "bot" not in changed_scopes:
                changed_scopes.append("bot")
            if file_name in {"model_config.toml", CATALOG_FILENAME} and "model" not in changed_scopes:
                changed_scopes.append("model")
        return tuple(changed_scopes)

    @staticmethod
    def _normalize_changed_sections(sections: Sequence[str] | None) -> tuple[str, ...]:
        """规范化配置节名列表。

        Args:
            sections: 原始配置节名列表。

        Returns:
            tuple[str, ...]: 规范化为小写点号路径的去重元组。
        """

        if sections is None:
            return ()
        normalized: list[str] = []
        for section in sections:
            parts = [part for part in str(section or "").strip().lower().split(".") if part]
            if not parts:
                continue
            dotted = ".".join(parts)
            if dotted not in normalized:
                normalized.append(dotted)
        return tuple(normalized)

    @staticmethod
    def _section_matches(declared: str, changed: str) -> bool:
        """判断两个配置节是否命中：按点号分段后，任一方为另一方的前缀即命中。"""

        declared_parts = declared.split(".")
        changed_parts = changed.split(".")
        common_length = min(len(declared_parts), len(changed_parts))
        return declared_parts[:common_length] == changed_parts[:common_length]

    @staticmethod
    def _diff_bot_config_sections(old_config: ConfigBase, new_config: ConfigBase) -> tuple[str, ...]:
        """只沿发生变化的配置节向下比较，区分同一节下的不同订阅路径。"""
        changes: List[str] = []
        for name in type(new_config).model_fields:
            previous = getattr(old_config, name)
            current = getattr(new_config, name)
            if previous == current:
                continue
            if isinstance(previous, ConfigBase) and type(previous) is type(current):
                nested = ConfigManager._diff_bot_config_sections(previous, current)
                changes.extend(f"{name}.{child}" for child in nested)
            else:
                changes.append(name)
        return tuple(changes)

    def _is_registration_interested(
        self,
        registration: _ReloadCallbackRegistration,
        changed_scopes: Sequence[str],
        changed_sections: tuple[str, ...] | None,
    ) -> bool:
        """判断回调注册项是否命中本次热重载。

        Args:
            registration: 回调注册项。
            changed_scopes: 本次热重载命中的配置范围。
            changed_sections: 本次变更的 bot 配置节名，None 表示未知。

        Returns:
            bool: 是否应通知该回调。
        """

        if registration.sections is None:
            return True
        # 注册的节都属于 bot 配置，model 范围的重载无需通知
        if "bot" not in changed_scopes:
            return False
        # 变更节未知时保守通知，避免漏掉固化了配置的组件
        if changed_sections is None:
            return True
        return any(
            self._section_matches(declared, changed)
            for declared in registration.sections
            for changed in changed_sections
        )

    def _get_config_file_path(self, scope: str) -> Path:
        """返回指定配置范围对应的文件路径。"""

        if scope == "bot":
            return self.bot_config_path
        if scope == "model":
            return self.model_config_path
        raise ValueError(f"未知配置范围: {scope}")

    def _config_files_match_loaded_fingerprints(self, scopes: Sequence[str]) -> bool:
        """判断指定配置文件是否与当前运行时已加载内容一致。"""

        for scope in scopes:
            loaded_fingerprint = self._config_file_fingerprints.get(scope)
            path = self._get_config_file_path(scope)
            if loaded_fingerprint is None or not path.exists():
                return False
            current_fingerprint = _config_fingerprint(path.read_bytes(), _read_shared_content(scope == "model"))
            if current_fingerprint != loaded_fingerprint:
                return False
        return True

    @staticmethod
    def _callback_accepts_scopes(callback: ConfigReloadCallback) -> bool:
        """判断回调是否接收配置变更范围参数。

        Args:
            callback: 待检测的回调对象。

        Returns:
            bool: 若回调可接收一个位置参数（且不与 ``suppression_token`` 冲突）或可变位置参数，则返回 ``True``。
        """

        try:
            parameters = inspect.signature(callback).parameters.values()
        except (TypeError, ValueError):
            return False

        first_param = next(iter(parameters), None)
        if first_param is None:
            return False
        if first_param.kind in {
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.POSITIONAL_ONLY,
        }:
            return True
        if first_param.kind == inspect.Parameter.POSITIONAL_OR_KEYWORD:
            return first_param.name != "suppression_token"
        return False

    @staticmethod
    def _callback_accepts_suppression_token(callback: ConfigReloadCallback) -> bool:
        """判断回调是否支持显式抑制令牌参数。"""

        try:
            parameters = inspect.signature(callback).parameters.values()
        except (TypeError, ValueError):
            return False

        for parameter in parameters:
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                return True
            if parameter.name == "suppression_token" and parameter.kind in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }:
                return True
        return False

    async def _invoke_reload_callback(
        self,
        callback: ConfigReloadCallback,
        changed_scopes: Sequence[str],
        *,
        suppression_token: str | None = None,
    ) -> None:
        """执行单个配置热重载回调。

        Args:
            callback: 要执行的回调对象。
            changed_scopes: 本次热重载命中的配置范围。
            suppression_token: 显式抑制令牌，透传给支持抑制的回调。
        """

        kwargs: dict[str, Any] = {}
        if suppression_token is not None and self._callback_accepts_suppression_token(callback):
            kwargs["suppression_token"] = suppression_token

        if self._callback_accepts_scopes(callback):
            callback_with_scopes = cast(Callable[..., object], callback)
            result = callback_with_scopes(changed_scopes, **kwargs)
        else:
            callback_without_scopes = cast(Callable[..., object], callback)
            result = callback_without_scopes(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        if result is False:
            raise RuntimeError("配置重载回调返回失败")

    async def _apply_pending_callbacks(
        self,
        scopes: Sequence[str],
        *,
        suppression_token: str | None = None,
    ) -> bool:
        """仅在回调执行成功后清除待生效范围，保留失败或因超时中断的通知。"""

        success = True
        for registration in list(self._reload_callbacks):
            if not any(scope in registration.pending_scopes for scope in scopes):
                continue
            try:
                await self._invoke_reload_callback(
                    registration.callback,
                    registration.pending_scopes,
                    suppression_token=suppression_token,
                )
            except Exception as exc:
                success = False
                logger.exception(
                    f"{t('config.reload_callback_failed', error=exc)} "
                    f"callback={registration.callback!r} scopes={registration.pending_scopes}"
                )
            else:
                registration.pending_scopes = ()
        return success

    async def reload_config(
        self,
        changed_scopes: Sequence[str] | None = None,
        *,
        skip_if_unchanged: bool = False,
        changed_sections: Sequence[str] | None = None,
        suppression_token: str | None = None,
    ) -> bool:
        """重新加载主配置和模型配置，统一收敛至主事件循环执行。

        Args:
            changed_scopes: 本次触发热重载的配置范围。
            skip_if_unchanged: 配置文件内容与已加载内容一致时，跳过重复重载。
            changed_sections: 显式请求通知的 bot 配置节名（如
                ``["chat.reply_timing"]``），与实际变更一起参与回调筛选。
            suppression_token: 显式回调抑制令牌，用于避免触发方重入自身回调。

        Returns:
            bool: 是否重载成功。
        """

        return await run_on_main_loop(
            self._reload_config_on_main_loop(
                changed_scopes=changed_scopes,
                skip_if_unchanged=skip_if_unchanged,
                changed_sections=changed_sections,
                suppression_token=suppression_token,
            )
        )

    async def _reload_config_on_main_loop(
        self,
        changed_scopes: Sequence[str] | None = None,
        *,
        skip_if_unchanged: bool = False,
        changed_sections: Sequence[str] | None = None,
        suppression_token: str | None = None,
    ) -> bool:
        normalized_scopes = self._normalize_changed_scopes(changed_scopes)
        if not normalized_scopes:
            logger.debug("配置热重载未命中有效范围，已跳过")
            return True

        async with self._reload_lock:
            previous_global_config = self.global_config
            try:
                if skip_if_unchanged and await asyncio.to_thread(
                    self._config_files_match_loaded_fingerprints, normalized_scopes
                ):
                    logger.debug("配置文件内容未变化，仅处理尚未生效的回调")
                    return await self._apply_pending_callbacks(
                        normalized_scopes,
                        suppression_token=suppression_token,
                    )

                global_config_new = self.global_config
                model_config_new = self.model_config
                fingerprints = self._config_file_fingerprints.copy()
                global_updated = False
                model_updated = False
                if "bot" in normalized_scopes or global_config_new is None:
                    global_config_new, global_updated, fingerprints["bot"] = await asyncio.to_thread(
                        _load_config_snapshot,
                        Config,
                        self.bot_config_path,
                        CONFIG_VERSION,
                    )
                if "model" in normalized_scopes or model_config_new is None:
                    model_config_new, model_updated, fingerprints["model"] = await asyncio.to_thread(
                        _load_config_snapshot,
                        ModelConfig,
                        self.model_config_path,
                        MODEL_CONFIG_VERSION,
                        True,
                    )
                sections_for_dispatch = None
                if "bot" in normalized_scopes:
                    from src.common.logger import apply_log_retention

                    # 同一份快照可能包含多次并发保存，不能只通知最后一次请求声明的配置节。
                    if previous_global_config is not None:
                        explicit = self._normalize_changed_sections(changed_sections)
                        actual = self._diff_bot_config_sections(previous_global_config, global_config_new)
                        sections_for_dispatch = tuple(dict.fromkeys((*explicit, *actual)))
                    await asyncio.to_thread(
                        apply_log_retention,
                        {
                            "log_file_max_bytes": global_config_new.log.log_file_max_bytes,
                            "max_log_files": global_config_new.log.max_log_files,
                            "log_cleanup_days": global_config_new.log.log_cleanup_days,
                        },
                    )
            except Exception as exc:
                logger.exception(t("config.reload_failed", error=exc))
                return False

            if global_updated or model_updated:
                logger.warning(t("config.version_update_detected"))

            self.global_config = global_config_new
            self.model_config = model_config_new
            self._config_file_fingerprints = fingerprints
            self.reload_revision += 1

            if sections_for_dispatch is not None:
                logger.debug(f"配置热重载命中的配置节: {list(sections_for_dispatch)}")

            # 在首次 await 前记下全部通知，超时后可继续派发尚未完成的回调。
            for registration in self._reload_callbacks:
                if self._is_registration_interested(registration, normalized_scopes, sections_for_dispatch):
                    registration.pending_scopes = tuple(
                        dict.fromkeys((*registration.pending_scopes, *normalized_scopes))
                    )
            if not await self._apply_pending_callbacks(
                normalized_scopes,
                suppression_token=suppression_token,
            ):
                return False
            logger.info(t("config.hot_reload_completed"))
            return True

    async def start_file_watcher(self) -> None:
        if self._file_watcher is not None and self._file_watcher.running:
            return
        from src.platform_io.adapter_policy import get_adapter_policy_manager

        policy_path = get_adapter_policy_manager().policy_path
        catalog_path = shared_models_path()
        watched = [self.bot_config_path, self.model_config_path, policy_path]
        retention_file = shared_settings_path()
        if retention_file is not None:
            watched.append(retention_file)
        if catalog_path is not None:
            watched.append(catalog_path)
        self._file_watcher = FileWatcher(
            # 监听父目录，覆盖策略文件首次创建以及编辑器的原子替换保存。
            paths=list({path.parent for path in watched}),
            debounce_ms=600,
            callback_timeout_s=self._hot_reload_timeout_s,
            callback_cooldown_s=0.0,
        )
        self._file_watcher_subscription_id = self._file_watcher.subscribe(
            self._handle_file_changes,
            paths=watched,
        )
        await self._file_watcher.start()
        logger.debug(t("config.file_watcher_started"))

    async def stop_file_watcher(self) -> None:
        if self._file_watcher is None:
            return
        if self._file_watcher_subscription_id is not None:
            self._file_watcher.unsubscribe(self._file_watcher_subscription_id)
            self._file_watcher_subscription_id = None
        watcher_stats = self._file_watcher.stats
        logger.info(
            t(
                "config.file_watcher_stop_stats",
                batches=watcher_stats.batches_seen,
                changes=watcher_stats.changes_seen,
                cooldown_skip=watcher_stats.callbacks_skipped_cooldown,
                failed=watcher_stats.callbacks_failed,
                ok=watcher_stats.callbacks_succeeded,
                restart=watcher_stats.restart_count,
                timeout=watcher_stats.callbacks_timed_out,
            )
        )
        await self._file_watcher.stop()
        self._file_watcher = None

    async def _handle_file_changes(self, changes: Sequence[FileChange]) -> None:
        """处理主配置、模型配置及适配器名单文件变更。

        Args:
            changes: 当前批次收集到的文件变更列表。
        """

        if not changes:
            return
        from src.platform_io.adapter_policy import get_adapter_policy_manager

        if any(change.path == get_adapter_policy_manager().policy_path.resolve() for change in changes):
            from src.chat.heart_flow.heartflow_manager import heartflow_manager

            await heartflow_manager.close_policy_blocked_chats()
        changed_scopes = self._resolve_changed_scopes(changes)
        if not changed_scopes:
            return
        # 文件监听器已合并连续事件，锁内按内容去重，不能按时间丢弃后一批变更。
        logger.info(t("config.file_change_detected"))
        if not await self.reload_config(changed_scopes=changed_scopes, skip_if_unchanged=True):
            raise RuntimeError(f"配置热重载失败，变更范围为 {changed_scopes}")


def generate_new_config_file(
    config_class: type[T], config_path: Path, inner_config_version: str, override_repr: bool = False
) -> None:
    """生成新的配置文件

    :param config_class: 配置类
    :param config_path: 配置文件路径
    :param inner_config_version: 配置文件版本号
    """
    if config_class is ModelConfig:
        config = create_default_model_config(config_class)
    else:
        config = config_class()
    write_config_to_file(config, config_path, inner_config_version, override_repr)


def remove_legacy_env_file(env_path: Path) -> None:
    """删除已完成迁移的旧版 `.env` 文件。"""

    if not env_path.exists():
        return

    try:
        env_path.unlink()
    except OSError as exc:
        logger.warning(f"旧版 .env 配置文件删除失败，请手动删除: {env_path}，原因: {exc}")
    else:
        logger.warning(f"检测到旧版环境变量绑定配置迁移成功，已删除旧版 .env 文件: {env_path}")


def load_config_from_file(
    config_class: type[T], config_path: Path, new_ver: str, override_repr: bool = False
) -> tuple[T, bool]:
    config, updated, _ = _load_config_snapshot(config_class, config_path, new_ver, override_repr)
    return config, updated


def _read_shared_content(is_model: bool) -> bytes | None:
    path = shared_models_path() if is_model else shared_settings_path()
    if path is None or (is_model and not path.exists()):
        return None
    return path.read_bytes()


def _config_fingerprint(content: bytes, shared: bytes | None) -> str:
    digest = hashlib.sha256(content)
    if shared is not None:
        digest.update(b"\x00shared\x00")
        digest.update(shared)
    return digest.hexdigest()


def _load_config_snapshot(
    config_class: type[T], config_path: Path, new_ver: str, override_repr: bool = False
) -> tuple[T, bool, str]:
    """用同一份文件内容完成解析和指纹计算，升级时记录实际写出的新版本。"""
    with BOT_CONFIG_WRITE_LOCK if config_class is Config else nullcontext():
        if not config_path.exists():
            logger.warning(f"配置文件缺失，正在生成默认配置: {config_path}")
            generate_new_config_file(config_class, config_path, new_ver, override_repr)
        content = config_path.read_bytes()
        shared = _read_shared_content(config_class is ModelConfig)
        config, rewritten = _parse_config(config_class, config_path, new_ver, override_repr, content, shared)
        return config, rewritten is not None, _config_fingerprint(content if rewritten is None else rewritten, shared)


def _parse_config(
    config_class: type[T], config_path: Path, new_ver: str, override_repr: bool, content: bytes, shared: bytes | None
) -> tuple[T, bytes | None]:
    attribute_data = AttributeData()
    try:
        config_data = tomlkit.loads(content.decode("utf-8"))
    except (UnicodeError, ParseError) as exc:
        raise ValueError(f"配置文件无法解析：{config_path}") from exc
    inner_table = config_data.get("inner")
    if not isinstance(inner_table, Mapping):
        raise TypeError(t("config.missing_inner_version"))
    inner_version = inner_table.get("version")
    if not isinstance(inner_version, str):
        raise TypeError(t("config.invalid_inner_version"))
    old_ver: str = inner_version
    env_migration_applied: bool = False
    legacy_config_migration_applied: bool = False
    upgrade_hook_applied: bool = False
    legacy_config_migration_reasons: list[str] = []
    config_data.remove("inner")  # 移除 inner 部分，避免干扰后续处理
    config_data = config_data.unwrap()  # 转换为普通字典，方便后续处理
    legacy_migration_enabled = config_class.__name__ == "Config" and should_apply_legacy_migration(config_path.name)
    if legacy_migration_enabled:
        env_migration = migrate_legacy_bind_env_to_bot_config_dict(config_data)
        env_migration_applied = env_migration.migrated
        if env_migration.migrated:
            logger.warning(f"检测到旧版环境变量绑定配置，已迁移到主配置: {env_migration.reason}")
            legacy_config_migration_reasons.append(env_migration.reason)
        config_data = env_migration.data
        legacy_migration = try_migrate_legacy_bot_config_dict(config_data)
        if legacy_migration.migrated:
            logger.warning(t("config.legacy_migrated", reason=legacy_migration.reason))
            legacy_config_migration_applied = True
            legacy_config_migration_reasons.append(legacy_migration.reason)
        config_data = legacy_migration.data
    if config_class is Config and isinstance(config_data.get("a_memorix"), dict):
        config_data["a_memorix"] = _normalize_a_memorix_config(config_data["a_memorix"])
    hook_result = apply_config_upgrade_hooks(config_data, config_path.name, old_ver, new_ver)
    upgrade_hook_applied = hook_result.migrated
    if hook_result.migrated:
        logger.warning(f"检测到配置升级钩子变更，已应用: {hook_result.reason}")
    config_data = hook_result.data
    try:
        rewritten: bytes | None = None
        if config_class is ModelConfig:
            catalog = parse_catalog(shared) if shared_models_path() is not None else None
            effective_data = merge_catalog(config_data, catalog)
        else:
            settings = tomllib.loads(shared.decode("utf-8")) if shared is not None else None
            effective_data = merge_shared_settings(config_data, settings)
        target_config = config_class.from_dict(attribute_data, effective_data)
        # 宿主首次创建公共目录前保留任务分工，缺失引用由启动警告及 WebUI 展示。
        if isinstance(target_config, ModelConfig) and (shared_models_path() is None or shared is not None):
            validate_model_references(target_config)
        legacy_typo = config_data.get("chinese_typo") if config_class is Config else None
        if legacy_typo is not None:
            if not isinstance(legacy_typo, Mapping):
                raise TypeError("旧错字配置 chinese_typo 必须是 TOML 表")
            migrate_builtin_typo_config(legacy_typo)
        legacy_keyword_reaction = config_data.get("keyword_reaction") if config_class is Config else None
        if legacy_keyword_reaction is not None:
            if not isinstance(legacy_keyword_reaction, Mapping):
                raise TypeError("旧关键词反应配置 keyword_reaction 必须是 TOML 表")
            migrate_builtin_keyword_reaction_config(legacy_keyword_reaction)
        if (
            compare_versions(old_ver, new_ver)
            or env_migration_applied
            or legacy_config_migration_applied
            or upgrade_hook_applied
            or legacy_typo is not None
            or legacy_keyword_reaction is not None
        ):
            output_config_changes(attribute_data, logger, old_ver, new_ver, config_path.name)
            rewritten = write_config_to_file(target_config, config_path, new_ver, override_repr)
            if env_migration_applied:
                remove_legacy_env_file(LEGACY_ENV_PATH)
        if legacy_migration_enabled:
            mark_legacy_config_migration_completed(
                migrated=env_migration_applied or legacy_config_migration_applied,
                reason=",".join(reason for reason in legacy_config_migration_reasons if reason),
            )
        return target_config, rewritten
    except Exception as e:
        logger.critical(t("config.parse_failed", file_name=config_path.name))
        raise e


def write_config_to_file(
    config: ConfigBase, config_path: Path, inner_config_version: str, override_repr: bool = False
) -> bytes:
    """将配置写入文件并返回实际写出的 UTF-8 内容。

    :param config: 配置对象
    :param config_path: 配置文件路径
    """
    # 创建空TOMLDocument
    full_config_data = tomlkit.document()

    # 首先写入配置文件版本信息
    version_table = tomlkit.table()
    version_table.add("version", inner_config_version)
    full_config_data.add("inner", version_table)

    # 递归解析配置项为表格
    for config_item_name, config_item in type(config).model_fields.items():
        if (
            isinstance(config, ModelConfig)
            and shared_models_path() is not None
            and config_item_name in {"models", "api_providers"}
        ):
            continue
        if not config_item.repr and not override_repr:
            continue
        config_field = getattr(config, config_item_name)
        if isinstance(config_field, ConfigBase):
            full_config_data.add(
                config_item_name, recursive_parse_item_to_table(config_field, override_repr=override_repr)
            )
        elif isinstance(config_field, list):
            aot = tomlkit.aot()
            for item in config_field:
                if not isinstance(item, ConfigBase):
                    raise TypeError(t("config.write_unsupported_type"))
                aot.append(recursive_parse_item_to_table(item, override_repr=override_repr))
            full_config_data.add(config_item_name, aot)
        else:
            raise TypeError(t("config.write_unsupported_type"))

    if isinstance(config, ModelConfig) and shared_models_path() is not None and "web" in full_config_data:
        full_config_data["web"].pop("services", None)

    if isinstance(config, Config):
        a_memorix_web = full_config_data["a_memorix"]["web"]
        if "import_config" in a_memorix_web and "import" not in a_memorix_web:
            a_memorix_web["import"] = a_memorix_web.pop("import_config")

    if isinstance(config, Config) and shared_settings_path() is not None:
        strip_shared_settings(full_config_data)

    # 先完成序列化，再备份旧文件；提交前正式路径始终保留原配置。
    content = tomlkit.dumps(full_config_data)
    if config_path.exists():
        backup_root = config_path.parent / "old"
        backup_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S%f")
        backup_path = backup_root / f"{config_path.stem}_{timestamp}.toml"
        shutil.copy2(config_path, backup_path)

    # 写入文件
    write_private(config_path, content)
    return content.encode("utf-8")


class _ConfigProxy:
    """稳定配置代理，确保热重载后旧导入也能读取最新配置。"""

    def __init__(self, getter: Callable[[], ConfigBase]) -> None:
        self._getter = getter

    def __getattr__(self, name: str) -> Any:
        return getattr(self._getter(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_getter":
            object.__setattr__(self, name, value)
            return
        setattr(self._getter(), name, value)

    def __repr__(self) -> str:
        return repr(self._getter())


# generate_new_config_file(Config, BOT_CONFIG_PATH, CONFIG_VERSION)
config_manager = ConfigManager()
# CLI 初始化只生成缺失文件；正常启动仍沿用原有加载和升级流程。
if os.environ.get("MAIBOT_INITIALIZE_ONLY") != "1":
    config_manager.initialize()
global_config: Config = cast(Config, _ConfigProxy(config_manager.get_global_config))
model_config: ModelConfig = cast(ModelConfig, _ConfigProxy(config_manager.get_model_config))
