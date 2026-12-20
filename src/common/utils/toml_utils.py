"""通用 TOML 读写与格式化工具。

提供保留注释和格式的原地更新与多行数组持久化能力，不依赖 WebUI/FastAPI。
"""

from collections.abc import Collection, Set as AbstractSet
from pathlib import Path
from typing import Any, Dict, Tuple

from tomlkit import TOMLDocument
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.items import AoT, Array, InlineTable, Table

import re
import tomlkit

from src.common.atomic_file import write_private

BOT_CONFIG_SKIP_PATHS: frozenset[Tuple[str, ...]] = frozenset({("inner", "version")})


def _create_inline_table(data: Dict[str, Any]) -> InlineTable:
    """将嵌套字典转换为 TOML inline table，避免向其中插入普通 Table。"""
    inline_table = tomlkit.inline_table()
    for key, value in data.items():
        if isinstance(value, dict):
            inline_table[key] = _create_inline_table(value)
        else:
            inline_table[key] = tomlkit.item(value)
    return inline_table


def _create_toml_item(value: Any, parent: Any) -> Any:
    """按父节点类型创建 TOML 值。"""
    if isinstance(parent, InlineTable) and isinstance(value, dict):
        return _create_inline_table(value)
    return tomlkit.item(value)


def _format_toml_value(obj: Any, threshold: int, depth: int = 0) -> Any:
    """递归格式化 TOML 值，将数组转换为多行格式。"""
    if isinstance(obj, AoT):
        for item in obj:
            _format_toml_value(item, threshold, depth)
        return obj

    if isinstance(obj, (dict, Table)):
        for key, value in obj.items():
            obj[key] = _format_toml_value(value, threshold, depth)
        return obj

    if isinstance(obj, (list, Array)):
        if isinstance(obj, list) and not isinstance(obj, Array) and obj and isinstance(obj[0], (dict, Table)):
            for idx, item in enumerate(obj):
                obj[idx] = _format_toml_value(item, threshold, depth)
            return obj

        should_multiline = depth == 0 and len(obj) > threshold

        if isinstance(obj, Array):
            obj.multiline(should_multiline)
            for idx, item in enumerate(obj):
                obj[idx] = _format_toml_value(item, threshold, depth + 1)
            return obj

        arr = tomlkit.array()
        arr.multiline(should_multiline)
        for item in obj:
            arr.append(_format_toml_value(item, threshold, depth + 1))
        return arr

    return obj


def _has_descendant_path(paths: AbstractSet[Tuple[str, ...]], prefix: Tuple[str, ...]) -> bool:
    prefix_len = len(prefix)
    return any(len(path) > prefix_len and path[:prefix_len] == prefix for path in paths)


def _build_replaced_mapping_with_skips(
    source: Dict[str, Any],
    target_value: Dict[str, Any],
    skip_paths: AbstractSet[Tuple[str, ...]],
    current_path: Tuple[str, ...],
) -> Dict[str, Any]:
    """为 OutOfOrderTableProxy 整表替换构建映射，同时保留命中的 skip_paths。"""
    merged: Dict[str, Any] = {}
    for key, value in source.items():
        child_path = (*current_path, str(key))
        if child_path in skip_paths:
            if key in target_value:
                merged[key] = target_value[key]
            continue
        if isinstance(value, dict) and isinstance(target_value.get(key), dict):
            merged[key] = _build_replaced_mapping_with_skips(value, target_value[key], skip_paths, child_path)
        else:
            merged[key] = value

    for existing_key, existing_value in target_value.items():
        if existing_key not in source and (*current_path, str(existing_key)) in skip_paths:
            merged[existing_key] = existing_value
    return merged


def _update_toml_doc(
    target: Any,
    source: Any,
    *,
    replace_paths: Collection[Tuple[str, ...]] = (),
    skip_paths: Collection[Tuple[str, ...]] = (),
    _path: Tuple[str, ...] = (),
    _in_replaced_subtree: bool = False,
) -> None:
    """递归合并字典，将 source 的值更新到 target 中，保留 target 的注释和格式。

    Args:
        target: 目标 TOML 容器或字典。
        source: 待写入的配置字典。
        replace_paths: 需按 source 完整同步键值（删除已移除键）的路径集合。
        skip_paths: 需跳过不覆写的精确路径集合，例如 ``{("inner", "version")}``。
    """
    if not isinstance(source, dict) or not isinstance(target, dict):
        return

    replace_set: AbstractSet[Tuple[str, ...]] = (
        replace_paths if isinstance(replace_paths, AbstractSet) else frozenset(replace_paths)
    )
    skip_set: AbstractSet[Tuple[str, ...]] = (
        skip_paths if isinstance(skip_paths, AbstractSet) else frozenset(skip_paths)
    )
    sync_delete = _in_replaced_subtree or (_path in replace_set)

    for key, value in source.items():
        child_path = (*_path, str(key))
        if child_path in skip_set:
            continue
        if key in target:
            target_value = target[key]
            if isinstance(value, dict) and isinstance(target_value, dict):
                child_replace = sync_delete or (child_path in replace_set)
                # tomlkit 的 OutOfOrderTableProxy 在逐键删空时会触发内部索引越界，改用整体替换。
                if child_replace and isinstance(target_value, OutOfOrderTableProxy):
                    payload = (
                        _build_replaced_mapping_with_skips(value, target_value, skip_set, child_path)
                        if skip_set
                        else value
                    )
                    target[key] = _create_toml_item(payload, target)
                else:
                    _update_toml_doc(
                        target_value,
                        value,
                        replace_paths=replace_set,
                        skip_paths=skip_set,
                        _path=child_path,
                        _in_replaced_subtree=child_replace,
                    )
            elif isinstance(value, dict) and _has_descendant_path(skip_set, child_path):
                target[key] = tomlkit.inline_table() if isinstance(target, InlineTable) else tomlkit.table()
                _update_toml_doc(
                    target[key],
                    value,
                    replace_paths=replace_set,
                    skip_paths=skip_set,
                    _path=child_path,
                    _in_replaced_subtree=sync_delete or (child_path in replace_set),
                )
            else:
                target[key] = _create_toml_item(value, target)
        elif isinstance(value, dict) and _has_descendant_path(skip_set, child_path):
            target[key] = tomlkit.inline_table() if isinstance(target, InlineTable) else tomlkit.table()
            _update_toml_doc(
                target[key],
                value,
                replace_paths=replace_set,
                skip_paths=skip_set,
                _path=child_path,
                _in_replaced_subtree=sync_delete or (child_path in replace_set),
            )
        else:
            target[key] = _create_toml_item(value, target)

    if sync_delete:
        for existing_key in list(target.keys()):
            if existing_key not in source and (*_path, str(existing_key)) not in skip_set:
                del target[existing_key]


def save_toml_with_format(
    data: Any,
    file_path: str,
    multiline_threshold: int = 1,
    preserve_comments: bool = True,
    replace_paths: Collection[Tuple[str, ...]] = (),
    skip_paths: Collection[Tuple[str, ...]] = (),
) -> None:
    """格式化 TOML 数据并原子保存到文件。

    Args:
        data: 要保存的数据（dict 或 tomlkit 文档）。
        file_path: 保存路径。
        multiline_threshold: 数组多行格式化阈值，-1 表示不格式化。
        preserve_comments: 是否保留原文件的注释和格式。
        replace_paths: 保留注释合并时需同步删键的动态字典路径集合。
        skip_paths: 保留注释合并时需跳过覆写的精确路径集合。
    """
    path = Path(file_path).resolve()
    if preserve_comments and path.exists() and not isinstance(data, TOMLDocument):
        with path.open("r", encoding="utf-8") as f:
            doc = tomlkit.load(f)
        _update_toml_doc(
            doc,
            data,
            replace_paths=replace_paths,
            skip_paths=skip_paths,
        )
        data = doc

    formatted = _format_toml_value(data, multiline_threshold) if multiline_threshold >= 0 else data
    output = tomlkit.dumps(formatted)
    output = re.sub(r"\n{3,}", "\n\n", output)
    tomlkit.loads(output)
    write_private(path, output)
