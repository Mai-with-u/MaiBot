"""共享供应商与模型目录的管理；宿主永不加载某个 Bot 的全局配置。"""

from pathlib import Path
from typing import Any, Dict, Set

import tomlkit

from src.common.process_lease import ProcessLease
from src.config.shared_models import (
    CATALOG_SECTIONS,
    catalog_revision,
    extract_bot_model_settings,
    extract_catalog,
    merge_catalog,
    missing_references,
    parse_catalog,
    read_catalog_bytes,
    validate_catalog,
)

from .config_transaction import commit_config_files, recover_config_transaction
from .layout import pending_import_error
from .registry import Registry


class CatalogRevisionConflict(ValueError):
    """提交的版本已被另一个实例更新。"""


def _remove_task_references(data: Dict[str, Any], removed_models: Set[str]) -> None:
    """只移除本次删除的模型引用；联网任务引用的是服务名称。"""
    def clean(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "model_list" and isinstance(value, list):
                    for index in range(len(value) - 1, -1, -1):
                        if value[index] in removed_models:
                            del value[index]
                else:
                    clean(value)

    for task_name, task in data.get("model_task_config", {}).items():
        if task_name != "web_search":
            clean(task)


def _prepare_bot_configs(
    registry: Registry,
    previous: Dict[str, Any],
    catalog: Dict[str, Any],
    selected_path: Path,
    submitted: Dict[str, Any],
    removed_models: Set[str],
) -> Dict[Path, str]:
    """公共目录变更时校验全部实例，只将当前实例及发生清理的文件纳入事务。"""
    selected = tomlkit.parse(selected_path.read_text(encoding="utf-8"))
    previous_selected = selected.unwrap()
    for section in CATALOG_SECTIONS:
        selected.pop(section, None)
    if "web" in selected:
        selected["web"].pop("services", None)
    for key, value in extract_bot_model_settings(submitted).items():
        selected[key] = value
    _remove_task_references(selected, removed_models)
    files = {selected_path: tomlkit.dumps(selected)}
    catalog_changed = catalog != previous
    selected_file = selected_path.resolve()
    for bot in registry.list_bots():
        local_path = bot.directory / "config" / "model_config.toml"
        if bot.initialization != "initialized":
            continue
        is_selected = local_path.resolve() == selected_file
        if not is_selected and not catalog_changed:
            continue
        if blocker := pending_import_error(bot):
            raise ValueError(blocker)
        if is_selected:
            current, local = selected, previous_selected
        else:
            current = tomlkit.parse(local_path.read_text(encoding="utf-8"))
            local = current.unwrap()
            _remove_task_references(current, removed_models)
        updated = current.unwrap()
        new_errors = missing_references(merge_catalog(updated, catalog)) - missing_references(
            merge_catalog(local, previous)
        )
        if new_errors:
            raise ValueError(f"{bot.name}: {'；'.join(sorted(new_errors))}")
        if not is_selected and updated != local:
            files[local_path] = tomlkit.dumps(current)
    return files


def save_effective_config(catalog_path: Path, local_path: Path, submitted: Dict[str, Any], revision: str | None) -> str:
    """模型定义与当前 Bot 设置按归属保存，删除引起的跨实例引用清理一并提交。"""
    host = catalog_path.parent
    with ProcessLease(host / "model-config.lock"):
        recover_config_transaction(host)
        content = read_catalog_bytes(catalog_path)
        current_revision = catalog_revision(content)
        if revision is not None and revision != current_revision:
            raise CatalogRevisionConflict("公共模型配置已改变，请重新加载后保存")
        previous = parse_catalog(content)
        catalog = extract_catalog(submitted)
        removed_providers = {item["name"] for item in previous.get("api_providers", [])} - {
            item["name"] for item in catalog["api_providers"]
        }
        catalog["models"] = [
            item for item in catalog["models"] if item["api_provider"] not in removed_providers
        ]
        removed_models = {item["name"] for item in previous.get("models", [])} - {
            item["name"] for item in catalog["models"]
        }
        validate_catalog(catalog)
        files = _prepare_bot_configs(Registry(host.parent), previous, catalog, local_path, submitted, removed_models)
        if catalog != previous:
            files = {catalog_path: tomlkit.dumps(catalog), **files}
            current_revision = catalog_revision(files[catalog_path].encode("utf-8"))
        commit_config_files(host, files)
        return current_revision
