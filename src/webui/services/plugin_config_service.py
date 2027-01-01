"""插件目录扫描、已安装清单汇总与配置读写服务。"""

from collections.abc import Collection
from datetime import datetime
from fastapi import HTTPException
from pathlib import Path
from pydantic import TypeAdapter
from tomlkit.container import Container
from tomlkit.items import Item
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple, cast

import asyncio
import copy
import json
import os
import shutil
import stat
import tomlkit

from src.common.logger import get_logger
from src.common.paths import PACKAGE_ROOT, resolve_plugin_config_path
from src.common.runtime_loop import run_on_main_loop
from src.plugin_runtime.protocol.envelope import InspectPluginConfigResultPayload
from src.plugin_runtime.runner.manifest_validator import is_reserved_plugin_directory
from src.webui.utils.toml_utils import save_toml_with_format

logger = get_logger("webui.plugin_service")

_SDK_VIRTUAL_GENERAL_SECTION_NAME = "general"
_PLUGIN_RESERVED_SECTION_NAME = "plugin"
_PLUGIN_ENABLED_VALIDATOR = TypeAdapter(bool)


def remove_tree(path: Path) -> None:
    """递归删除目录树（含只读文件），拒绝删除符号链接。"""

    if path.is_symlink():
        raise ValueError(f"拒绝删除符号链接路径: {path}")

    def remove_readonly(func: Any, target_path: str, _: Any) -> None:
        os.chmod(target_path, stat.S_IWRITE)
        func(target_path)

    shutil.rmtree(path, onerror=remove_readonly)


def validate_safe_path(user_path: str, base_path: Path, *, log: Any = logger) -> Path:
    base_resolved = base_path.resolve()
    if any(pattern in user_path for pattern in ("..", "\x00")):
        log.warning(f"检测到可疑路径: {user_path}")
        raise HTTPException(status_code=400, detail="路径包含非法字符")

    if user_path.startswith("/") or user_path.startswith("\\") or (len(user_path) > 1 and user_path[1] == ":"):
        log.warning(f"检测到绝对路径: {user_path}")
        raise HTTPException(status_code=400, detail="不允许使用绝对路径")

    target_path = (base_path / user_path).resolve()
    try:
        target_path.relative_to(base_resolved)
    except ValueError as exc:
        log.warning(f"路径遍历攻击检测: {user_path} -> {target_path}")
        raise HTTPException(status_code=400, detail="路径超出允许范围") from exc

    return target_path


def resolve_safe_plugin_directory(
    plugin_path: Path,
    plugins_dir: Path,
    strict: bool,
    *,
    log: Any = logger,
) -> Optional[Path]:
    try:
        if plugin_path.is_symlink():
            raise HTTPException(status_code=400, detail="插件目录不能是符号链接")

        resolved_plugins_dir = plugins_dir.resolve()
        resolved_plugin_path = plugin_path.resolve()
        resolved_plugin_path.relative_to(resolved_plugins_dir)

        return resolved_plugin_path if resolved_plugin_path.is_dir() else None
    except HTTPException:
        if strict:
            raise
        log.warning(f"已跳过不安全的插件目录: {plugin_path}")
        return None
    except (OSError, RuntimeError, ValueError):
        if strict:
            raise HTTPException(status_code=400, detail="插件目录超出允许范围") from None
        log.warning(f"已跳过越界的插件目录: {plugin_path}")
        return None


def resolve_plugin_file_path(plugin_path: Path, relative_path: str, allow_missing: bool = True) -> Path:
    plugin_root = plugin_path.resolve()
    target_path = plugin_root / relative_path

    if target_path.exists() and target_path.is_symlink():
        raise HTTPException(status_code=400, detail=f"插件文件不能是符号链接: {relative_path}")

    try:
        resolved_target_path = target_path.resolve()
        resolved_target_path.relative_to(plugin_root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"插件文件超出允许范围: {relative_path}") from exc

    if not allow_missing and not resolved_target_path.exists():
        raise HTTPException(status_code=404, detail=f"插件文件不存在: {relative_path}")

    return resolved_target_path


def deep_merge(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    for key, value in src.items():
        if key in dst and isinstance(dst[key], dict) and isinstance(value, dict):
            deep_merge(dst[key], value)
        else:
            dst[key] = value


def normalize_dotted_keys(obj: Dict[str, Any], *, log: Any = logger) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    dotted_items: List[Tuple[str, Any]] = []

    for key, value in obj.items():
        if "." in key:
            dotted_items.append((key, value))
        else:
            result[key] = normalize_dotted_keys(value, log=log) if isinstance(value, dict) else value

    for dotted_key, value in dotted_items:
        normalized_value = normalize_dotted_keys(value, log=log) if isinstance(value, dict) else value
        parts = dotted_key.split(".")
        if "" in parts:
            log.warning(f"键路径包含空段: '{dotted_key}'")
            parts = [part for part in parts if part]
        if not parts:
            log.warning(f"忽略空键路径: '{dotted_key}'")
            continue

        current = result
        for index, part in enumerate(parts[:-1]):
            if part in current and not isinstance(current[part], dict):
                path_ctx = ".".join(parts[: index + 1])
                log.warning(f"键冲突：{part} 已存在且非字典，覆盖为字典以展开 {dotted_key} (路径 {path_ctx})")
                current[part] = {}
            current = current.setdefault(part, {})

        last_part = parts[-1]
        if last_part in current and isinstance(current[last_part], dict) and isinstance(normalized_value, dict):
            deep_merge(current[last_part], normalized_value)
        else:
            current[last_part] = normalized_value

    return result


def get_plugins_dir() -> Path:
    plugins_dir = Path("plugins").resolve()
    plugins_dir.mkdir(exist_ok=True)
    return plugins_dir


def get_plugin_config_path(plugin_id: str, plugin_path: Path) -> Path:
    config_path = resolve_plugin_config_path(plugin_path)
    if config_path != plugin_path / "config.toml":
        return config_path
    return resolve_plugin_file_path(plugin_path, "config.toml")


def load_manifest_json(
    manifest_path: Path,
    *,
    log: Any = logger,
    json_load: Callable[[Any], Any] = json.load,
) -> Optional[Dict[str, Any]]:
    if not manifest_path.exists():
        return None

    if manifest_path.is_symlink():
        log.warning(f"已拒绝读取符号链接 manifest: {manifest_path}")
        return None

    try:
        manifest_path.resolve().relative_to(manifest_path.parent.resolve())
    except (OSError, RuntimeError, ValueError):
        log.warning(f"已拒绝读取越界 manifest: {manifest_path}")
        return None

    try:
        with open(manifest_path, "r", encoding="utf-8") as file_obj:
            manifest = json_load(file_obj)
    except (OSError, UnicodeError, json.JSONDecodeError):
        log.warning(f"读取插件 manifest 失败: {manifest_path}", exc_info=True)
        return None
    if not isinstance(manifest, dict):
        log.warning(f"插件 manifest 顶层必须是 JSON 对象: {manifest_path}")
        return None
    return manifest


def iter_plugin_directories(
    *,
    package_root: Path = PACKAGE_ROOT,
    get_plugins_dir_fn: Callable[[], Path] = get_plugins_dir,
    log: Any = logger,
) -> List[Path]:
    """枚举内置与外部插件；可见性和依赖解析使用相同的目录范围。"""

    roots = [package_root / "plugins" / "built_in", get_plugins_dir_fn()]
    plugin_directories: List[Path] = []
    for plugins_dir in roots:
        if not plugins_dir.is_dir():
            continue
        for path in plugins_dir.iterdir():
            if is_reserved_plugin_directory(path):
                continue
            safe_path = resolve_safe_plugin_directory(path, plugins_dir, strict=False, log=log)
            if safe_path is not None:
                plugin_directories.append(safe_path)
    return plugin_directories


def find_plugin_path_by_id(
    plugin_id: str,
    *,
    require_unique: bool = False,
    plugin_directories: Optional[List[Path]] = None,
    load_manifest_fn: Callable[[Path], Optional[Dict[str, Any]]] = load_manifest_json,
    log: Any = logger,
) -> Optional[Path]:
    exact_matches: List[Path] = []
    casefold_matches: List[Path] = []
    normalized_plugin_id = plugin_id.casefold()
    directories = iter_plugin_directories(log=log) if plugin_directories is None else plugin_directories

    for plugin_path in directories:
        manifest_path = resolve_plugin_file_path(plugin_path, "_manifest.json")
        manifest = load_manifest_fn(manifest_path)
        if manifest is None:
            continue

        manifest_id = str(manifest.get("id") or "").strip()
        if manifest_id == plugin_id:
            if not require_unique:
                return plugin_path
            exact_matches.append(plugin_path)
        elif manifest_id.casefold() == normalized_plugin_id:
            casefold_matches.append(plugin_path)

    matches = exact_matches or casefold_matches
    if not matches:
        return None
    if require_unique and len(matches) > 1:
        conflict_names = "、".join(sorted(path.name for path in matches))
        raise HTTPException(
            status_code=409,
            detail=f"插件 ID 重复，无法确定 {plugin_id} 的操作目录，冲突目录为 {conflict_names}",
        )
    if not exact_matches:
        log.warning(f"插件 ID 大小写不一致，已按大小写不敏感匹配: {plugin_id} -> {matches[0]}")
    return matches[0]


def backup_file(file_path: Path, action: str, move_file: bool = False) -> Optional[Path]:
    if not file_path.exists():
        return None

    backup_name = f"{file_path.name}.{action}.{datetime.now().strftime('%Y%m%d%H%M%S')}"
    backup_dir = file_path.parent / "config_back"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / backup_name
    if move_file:
        shutil.move(file_path, backup_path)
    else:
        shutil.copy(file_path, backup_path)
    return backup_path


def collect_installed_plugins(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """将静态索引与运行状态快照合并；不读取文件或重新校验插件。"""

    plugins: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    usage_seconds = snapshot["usage_seconds"]
    for entry in snapshot["plugins"]:
        plugin_id = entry.plugin_id
        if plugin_id in seen_ids:
            continue
        seen_ids.add(plugin_id)
        load_status = snapshot["statuses"].get(plugin_id, "not_loaded" if snapshot["running"] else "stopped")
        load_error = snapshot["failure_reasons"].get(plugin_id, "")
        if entry.metadata_error:
            load_status = "failed"
            load_error = entry.metadata_error
        # 扫描阶段的兼容性/依赖检查失败不代表禁用插件启动失败；
        # 仅保留实际运行或正在启停的状态，避免掩盖尚未完成的禁用操作。
        if (
            entry.enabled is False and not entry.metadata_error
            and load_status not in {"success", "loading", "timed_out", "stopping"}
        ):
            load_status = "disabled"
        plugin = {
            "id": plugin_id,
            "manifest": entry.manifest,
            "builtin": entry.builtin,
            "path": str(entry.path),
            "enabled": entry.enabled,
            "disabled": entry.enabled is False,
            "loaded": load_status == "success",
            "load_status": load_status,
            "status_badges": snapshot.get("status_badges", {}).get(plugin_id, []) if load_status == "success" else [],
            "load_error": load_error if load_status in {"failed", "timed_out"} else "",
            "circuit_status": snapshot["circuit_statuses"].get(plugin_id),
            "release": entry.release,
            "git": entry.git_info,
        }
        if usage_seconds is not None:
            plugin["usage_seconds"] = usage_seconds.get(plugin_id, 0.0)
        plugins.append(plugin)
    return {"success": True, "plugins": plugins, "total": len(plugins)}


async def get_installed_plugins_payload() -> Dict[str, Any]:
    """从插件运行时获取状态快照并整理为已安装插件列表。"""

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    snapshot = await run_on_main_loop(get_plugin_runtime_manager().get_plugin_state_snapshot())
    return collect_installed_plugins(snapshot)


def to_builtin_data(obj: Any) -> Any:
    """将 TOML 对象递归转换为内建 Python 数据。"""

    if isinstance(obj, (Container, Item)):
        obj = obj.unwrap()

    if isinstance(obj, dict):
        return {str(key): to_builtin_data(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [to_builtin_data(value) for value in obj]
    return obj


def merge_plugin_config_patch(
    base_config: Dict[str, Any],
    patch_config: Dict[str, Any],
    *,
    replace_paths: Collection[Tuple[str, ...]] = (),
) -> Dict[str, Any]:
    """以现有配置为基线合并本次插件配置改动，对动态映射路径同步删键。"""

    merged_config = cast(Dict[str, Any], to_builtin_data(base_config))
    replace_set = frozenset(replace_paths)
    if not replace_set:
        deep_merge(merged_config, patch_config)
        return merged_config

    def merge_into(dst: Dict[str, Any], src: Dict[str, Any], current_path: Tuple[str, ...]) -> None:
        for key, value in src.items():
            child_path = (*current_path, str(key))
            if child_path in replace_set:
                dst[key] = copy.deepcopy(value)
            elif key in dst and isinstance(dst[key], dict) and isinstance(value, dict):
                merge_into(dst[key], value, child_path)
            else:
                dst[key] = copy.deepcopy(value)

    merge_into(merged_config, patch_config, ())
    return merged_config


def collect_plugin_replace_paths(
    runtime_snapshot: InspectPluginConfigResultPayload,
    virtual_general_fields: List[str],
) -> Tuple[Tuple[str, ...], ...]:
    """从插件配置 Schema 收集动态字典映射字段在 config.toml 中的路径。"""

    sections = runtime_snapshot.config_schema.get("sections")
    if not isinstance(sections, dict):
        return ()

    virtual_general_set = set(virtual_general_fields)
    paths: List[Tuple[str, ...]] = []
    for section_key, section_schema in sections.items():
        if not isinstance(section_schema, dict):
            continue
        fields = section_schema.get("fields")
        if not isinstance(fields, dict):
            continue
        section_name = str(section_schema.get("name") or section_key)
        is_virtual_general = bool(virtual_general_set) and section_name == _SDK_VIRTUAL_GENERAL_SECTION_NAME
        section_prefix = () if is_virtual_general else tuple(part for part in section_name.split(".") if part)
        for field_key, field_schema in fields.items():
            if not isinstance(field_schema, dict):
                continue
            field_name = str(field_schema.get("name") or field_key)
            if field_schema.get("type") not in {"object", "dict"}:
                continue
            if is_virtual_general and field_name == _PLUGIN_RESERVED_SECTION_NAME:
                continue
            paths.append((*section_prefix, field_name))
    return tuple(dict.fromkeys(paths))


def build_config_apply_note(runtime_status: str) -> str:
    """将插件运行时应用状态转换为面向前端的说明文案。"""

    return {
        "pending_dependencies": "宿主正在准备插件依赖，完成后自动恢复",
        "config_error": "配置仍有错误，插件业务暂停",
        "stopped": "运行时尚未启动",
        "inactive": "插件已禁用，配置已保存",
    }.get(runtime_status, "配置已同步到插件运行时")


def get_virtual_general_field_names(runtime_snapshot: InspectPluginConfigResultPayload) -> List[str]:
    """获取 SDK 虚构 general 配置节中的字段名。"""

    sections = runtime_snapshot.config_schema.get("sections")
    if not isinstance(sections, dict):
        return []
    general_section = sections.get(_SDK_VIRTUAL_GENERAL_SECTION_NAME)
    if not isinstance(general_section, dict) or not isinstance(general_section.get("fields"), dict):
        return []
    if isinstance(runtime_snapshot.default_config.get(_SDK_VIRTUAL_GENERAL_SECTION_NAME), dict):
        return []
    if isinstance(runtime_snapshot.normalized_config.get(_SDK_VIRTUAL_GENERAL_SECTION_NAME), dict):
        return []
    general_field_names = list(general_section["fields"])
    # SDK 虚构节的字段都来自配置模型根级，默认配置会把它们全部导出到根级；自定义 Schema 声明的 general 节不满足这一点
    if not general_field_names or any(
        field_name not in runtime_snapshot.default_config for field_name in general_field_names
    ):
        return []
    return general_field_names


def fold_root_fields_into_virtual_general(config_data: Dict[str, Any], field_names: List[str]) -> Dict[str, Any]:
    """把根级扁平字段移入虚构 general 节，使配置形状与 Schema 一致。"""

    folded_config = dict(config_data)
    general_config: Dict[str, Any] = {}
    for field_name in field_names:
        if field_name not in folded_config:
            continue
        if field_name == _PLUGIN_RESERVED_SECTION_NAME:
            general_config[field_name] = folded_config[field_name]
        else:
            general_config[field_name] = folded_config.pop(field_name)
    folded_config[_SDK_VIRTUAL_GENERAL_SECTION_NAME] = general_config
    return folded_config


def unfold_virtual_general_into_root(config_patch: Dict[str, Any]) -> None:
    """把提交内容中虚构 general 节下的字段就地还原到根级。"""

    general_patch = config_patch.get(_SDK_VIRTUAL_GENERAL_SECTION_NAME)
    if not isinstance(general_patch, dict):
        return
    del config_patch[_SDK_VIRTUAL_GENERAL_SECTION_NAME]
    config_patch.update(general_patch)


def load_plugin_raw_config_from_disk(plugin_id: str, plugin_path: Path) -> str:
    """从磁盘读取插件原始 TOML 配置文本。"""

    config_path = get_plugin_config_path(plugin_id, plugin_path)
    if not config_path.exists():
        return ""

    with open(config_path, "r", encoding="utf-8") as file_obj:
        return file_obj.read()


async def set_plugin_enabled_on_disk(
    plugin_id: str,
    plugin_path: Path,
    config_path: Path,
    *,
    enabled: Optional[bool] = None,
    backup: bool = False,
) -> Tuple[bool, Dict[str, Any]]:
    """更新磁盘上的 plugin.enabled 开关，不触发冷导入。"""

    def save_enabled() -> Tuple[bool, Dict[str, Any]]:
        raw_config = load_plugin_raw_config_from_disk(plugin_id, plugin_path)
        document = tomlkit.parse(raw_config)
        plugin_section = document.get(_PLUGIN_RESERVED_SECTION_NAME)
        if plugin_section is None:
            document[_PLUGIN_RESERVED_SECTION_NAME] = tomlkit.table()
        elif not isinstance(plugin_section, dict):
            raise ValueError("插件配置 plugin 必须为 TOML 表")
        plugin_config = cast(Any, document[_PLUGIN_RESERVED_SECTION_NAME])
        current_enabled = _PLUGIN_ENABLED_VALIDATOR.validate_python(plugin_config.get("enabled", True))
        target_enabled = (not current_enabled) if enabled is None else enabled
        plugin_config["enabled"] = target_enabled
        if backup:
            backup_path = backup_file(config_path, "backup")
            if backup_path is not None:
                logger.info(f"已备份配置文件: {backup_path}")
        config_path.parent.mkdir(parents=True, exist_ok=True)
        save_toml_with_format(document, str(config_path))
        return target_enabled, cast(Dict[str, Any], to_builtin_data(document))

    return await asyncio.to_thread(save_enabled)


async def inspect_plugin_config_via_runtime(
    plugin_id: str,
    config_data: Optional[Dict[str, Any]] = None,
    *,
    use_provided_config: bool = False,
    run_main_loop: Callable[[Awaitable[Any]], Awaitable[Any]] = run_on_main_loop,
) -> InspectPluginConfigResultPayload:
    """通过插件运行时解析配置元数据。"""

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    runtime_manager = get_plugin_runtime_manager()
    try:
        result = await run_main_loop(
            runtime_manager.inspect_plugin_config(
                plugin_id,
                config_data,
                use_provided_config=use_provided_config,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=503, detail="插件配置运行时不可用，无法读取配置定义")
    return result


async def validate_plugin_config_via_runtime(
    plugin_id: str,
    config_data: Dict[str, Any],
    *,
    run_main_loop: Callable[[Awaitable[Any]], Awaitable[Any]] = run_on_main_loop,
) -> Dict[str, Any]:
    """通过插件运行时对配置进行校验。"""

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    runtime_manager = get_plugin_runtime_manager()
    result = await run_main_loop(runtime_manager.validate_plugin_config(plugin_id, config_data))
    if result is None:
        raise HTTPException(status_code=503, detail="插件配置运行时不可用，无法校验配置")
    return result


async def get_plugin_config_bundle_data(
    plugin_id: str,
    *,
    find_plugin_path: Callable[[str], Optional[Path]] = find_plugin_path_by_id,
    inspect_runtime: Callable[[str], Awaitable[InspectPluginConfigResultPayload]] = inspect_plugin_config_via_runtime,
) -> Dict[str, Any]:
    """读取插件 Schema、表单配置及原始 TOML 内容。"""

    plugin_path = await asyncio.to_thread(find_plugin_path, plugin_id)
    if plugin_path is None:
        raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

    config_path = get_plugin_config_path(plugin_id, plugin_path)
    runtime_snapshot = await inspect_runtime(plugin_id)
    raw_config = await asyncio.to_thread(load_plugin_raw_config_from_disk, plugin_id, plugin_path)
    if runtime_snapshot.config_error:
        return {
            "success": True,
            "schema": None,
            "config": {},
            "raw_config": raw_config,
            "config_error": runtime_snapshot.config_error,
        }
    current_config = dict(runtime_snapshot.normalized_config)
    # 表单按 Schema 的 general 节读写根级扁平字段，返回与 Schema 一致的形状
    if virtual_general_fields := get_virtual_general_field_names(runtime_snapshot):
        current_config = fold_root_fields_into_virtual_general(current_config, virtual_general_fields)
    schema = dict(runtime_snapshot.config_schema)
    if not schema:
        raise HTTPException(status_code=500, detail="插件未提供配置定义")
    message = "配置文件不存在，已返回默认配置" if not await asyncio.to_thread(config_path.exists) else ""

    return {
        "success": True,
        "schema": schema,
        "config": current_config,
        "raw_config": raw_config,
        "message": message,
    }


async def update_plugin_config_data(
    plugin_id: str,
    *,
    config: Optional[Dict[str, Any]] = None,
    enabled: Optional[bool] = None,
    find_plugin_path: Callable[[str], Optional[Path]] = find_plugin_path_by_id,
    inspect_runtime: Callable[[str], Awaitable[InspectPluginConfigResultPayload]] = inspect_plugin_config_via_runtime,
    validate_runtime: Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]] = validate_plugin_config_via_runtime,
    run_main_loop: Callable[[Awaitable[Any]], Awaitable[Any]] = run_on_main_loop,
) -> Dict[str, Any]:
    """校验并持久化插件结构化配置或启用状态，并同步到插件运行时。"""

    if enabled is None and config is None:
        raise ValueError("enabled 和 config 不能同时为空")

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    try:
        plugin_path = await asyncio.to_thread(find_plugin_path, plugin_id)
        if plugin_path is None:
            raise HTTPException(status_code=404, detail=f"未找到插件: {plugin_id}")

        config_path = get_plugin_config_path(plugin_id, plugin_path)
        replace_paths: Tuple[Tuple[str, ...], ...] = ()
        config_data: Dict[str, Any] = {}

        if config is not None:
            config_patch = normalize_dotted_keys(config)
            runtime_snapshot = await inspect_runtime(plugin_id)
            if runtime_snapshot.config_error:
                raise HTTPException(status_code=400, detail=runtime_snapshot.config_error)
            virtual_general_fields = get_virtual_general_field_names(runtime_snapshot)
            # 表单根级字段需还原回根级，否则会被模型校验丢弃。
            if virtual_general_fields:
                unfold_virtual_general_into_root(config_patch)
            if enabled is not None:
                plugin_patch = config_patch.get(_PLUGIN_RESERVED_SECTION_NAME)
                if plugin_patch is None:
                    config_patch[_PLUGIN_RESERVED_SECTION_NAME] = {"enabled": enabled}
                elif isinstance(plugin_patch, dict):
                    plugin_patch["enabled"] = enabled
                else:
                    raise ValueError("插件配置 plugin 必须为 TOML 表")
            replace_paths = collect_plugin_replace_paths(runtime_snapshot, virtual_general_fields)
            merged_config = merge_plugin_config_patch(
                dict(runtime_snapshot.normalized_config),
                config_patch,
                replace_paths=replace_paths,
            )
            config_data = await validate_runtime(plugin_id, merged_config)
            if enabled is not None:
                plugin_section = config_data.get(_PLUGIN_RESERVED_SECTION_NAME)
                if plugin_section is None:
                    config_data[_PLUGIN_RESERVED_SECTION_NAME] = {"enabled": enabled}
                elif isinstance(plugin_section, dict):
                    plugin_section["enabled"] = enabled

        async def write_config() -> None:
            nonlocal config_data
            if config is not None:
                def save_structured() -> None:
                    backup_path = backup_file(config_path, "backup")
                    if backup_path is not None:
                        logger.info(f"已备份配置文件: {backup_path}")
                    config_path.parent.mkdir(parents=True, exist_ok=True)
                    save_toml_with_format(config_data, str(config_path), replace_paths=replace_paths)

                await asyncio.to_thread(save_structured)
                return

            # 仅更新 enabled 时直接读写磁盘，避免启用缺包插件前先冷导入其代码。
            assert enabled is not None
            _, config_data = await set_plugin_enabled_on_disk(
                plugin_id,
                plugin_path,
                config_path,
                enabled=enabled,
                backup=True,
            )

        runtime_status = await run_main_loop(
            get_plugin_runtime_manager().apply_plugin_config(plugin_id, write_config)
        )
        logger.info(f"已更新插件配置: {plugin_id}，运行时状态：{runtime_status}")
        return {
            "success": True,
            "message": "配置已保存",
            "runtime_status": runtime_status,
            "note": build_config_apply_note(runtime_status),
            "config": config_data,
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=f"插件状态同步失败：{exc}") from exc
