"""共享供应商与模型目录的管理；宿主永不加载某个 Bot 的全局配置。"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import tomlkit

from src.common.process_lease import ProcessLease
from src.config.shared_models import (
    CATALOG_SECTIONS,
    catalog_revision,
    extract_bot_model_settings,
    extract_catalog,
    merge_catalog,
    missing_references,
    model_config_warnings,
    model_reference_changes,
    parse_catalog,
    read_catalog_bytes,
    task_revision,
    update_task_references,
    validate_catalog,
)

from .config_transaction import commit_config_files, recover_config_transaction
from .layout import pending_import_error
from .registry import Registry


class CatalogRevisionConflict(ValueError):
    """提交的版本已被另一个实例更新。"""


def _prepare_bot_configs(
    registry: Registry,
    previous: Dict[str, Any],
    catalog: Dict[str, Any],
    selected_path: Path,
    submitted: Dict[str, Any],
    changes: Dict[str, Optional[str]],
    expected_tasks: str | None,
) -> Tuple[Dict[Path, str], str, List[str]]:
    """公共目录变更时校验全部实例，只将当前实例及发生清理的文件纳入事务。"""
    selected = tomlkit.parse(selected_path.read_text(encoding="utf-8"))
    previous_selected = selected.unwrap()
    if expected_tasks is not None and expected_tasks != task_revision(previous_selected):
        raise CatalogRevisionConflict("当前 Bot 的模型分工已改变，请重新加载后保存")
    for section in CATALOG_SECTIONS:
        selected.pop(section, None)
    if "web" in selected:
        selected["web"].pop("services", None)
    for key, value in extract_bot_model_settings(submitted).items():
        if key == "model_task_config" and key in selected:
            for task, settings in value.items():
                if task in selected[key]:
                    selected[key][task].update(settings)
                else:
                    selected[key][task] = settings
        else:
            selected[key] = value
    update_task_references(selected, changes)
    files = {selected_path: tomlkit.dumps(selected)} if selected != previous_selected else {}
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
            update_task_references(current, changes)
        updated = current.unwrap()
        new_errors = missing_references(merge_catalog(updated, catalog)) - missing_references(
            merge_catalog(local, previous)
        )
        if new_errors:
            raise ValueError(f"{bot.name}: {'；'.join(sorted(new_errors))}")
        if not is_selected and updated != local:
            files[local_path] = tomlkit.dumps(current)
    warnings = model_config_warnings(merge_catalog(selected.unwrap(), catalog))
    return files, task_revision(selected), warnings


def save_effective_config_with_warnings(
    catalog_path: Path,
    local_path: Path,
    submitted: Dict[str, Any],
    revision: str | None,
    *,
    renames: Optional[Dict[str, str]] = None,
    expected_tasks: str | None = None,
) -> Tuple[str, str, List[str]]:
    """在同一事务内保存变更的小节，迁移所有 Bot 的模型引用，并返回当前诊断告警。"""
    host = catalog_path.parent
    with ProcessLease(host / "model-config.lock"):
        recover_config_transaction(host)
        content = read_catalog_bytes(catalog_path)
        current_revision = catalog_revision(content)
        if revision is not None and revision != current_revision:
            raise CatalogRevisionConflict("公共模型配置已改变，请重新加载后保存")
        previous = parse_catalog(content)
        catalog = previous
        if any(key in submitted for key in (*CATALOG_SECTIONS, "web")):
            catalog = extract_catalog({**previous, **submitted})
            removed_providers = {item["name"] for item in previous.get("api_providers", [])} - {
                item["name"] for item in catalog["api_providers"]
            }
            catalog["models"] = [
                item for item in catalog["models"] if item["api_provider"] not in removed_providers
            ]
            validate_catalog(catalog)
        changes = model_reference_changes(previous, catalog, renames or {})
        files, saved_tasks, warnings = _prepare_bot_configs(
            Registry(host.parent), previous, catalog, local_path, submitted, changes, expected_tasks
        )
        if catalog != previous:
            files = {catalog_path: tomlkit.dumps(catalog), **files}
            current_revision = catalog_revision(files[catalog_path].encode("utf-8"))
        if files:
            commit_config_files(host, files)
        return current_revision, saved_tasks, warnings


def save_effective_config(
    catalog_path: Path,
    local_path: Path,
    submitted: Dict[str, Any],
    revision: str | None,
    *,
    renames: Optional[Dict[str, str]] = None,
    expected_tasks: str | None = None,
) -> Tuple[str, str]:
    """在同一事务内保存变更的小节，并迁移所有 Bot 的模型引用。"""
    current_revision, saved_tasks, _ = save_effective_config_with_warnings(
        catalog_path,
        local_path,
        submitted,
        revision,
        renames=renames,
        expected_tasks=expected_tasks,
    )
    return current_revision, saved_tasks
